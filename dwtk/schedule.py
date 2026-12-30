# -*- coding: utf-8 -*-
"""Windows 自动签到计划任务管理（集成在 CLI `dwtool schedule ...` 中）。

设计原则：
1. 运行库自包含：dwtk 包被同步到 <DWTK_HOME>/lib/dwtk 下，计划任务直接运行 lib 下的入口脚本，
   不依赖项目源码目录、不依赖 PYTHONPATH 环境变量。
2. 默认触发方式为“用户登录时（ONLOGON）+ 等待网络连通后执行”，适配电脑不常开机的场景；
   后端签到接口原生幂等（idempotent=true），重复触发不会重复发奖。
3. 使用 pythonw.exe 运行入口脚本，不弹出黑色命令行窗口；日志直接以 UTF-8 写入 logs/checkin.log。
4. 默认不自动创建；只有显式执行 `dwtool schedule install` 或 `install.py --with-checkin` 才注册。
"""

import contextlib
import datetime
import io
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

from .paths import DWTKError, ensure_home, file_lock, home_dir, stable_python_exe

TASK_NAME = "DoubaoWorkDailyCheckin"


def _validate_hhmm(s: str) -> str:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (s or "").strip())
    if not m:
        raise DWTKError(f"时间格式应为 HH:MM（24小时制），收到: {s!r}")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _pythonw_exe() -> Path:
    py = stable_python_exe()
    pyw = py.with_name("pythonw.exe")
    return pyw if pyw.is_file() else py


def runtime_lib_dir() -> Path:
    return home_dir() / "lib"


def sync_runtime_package() -> Path:
    """把当前 dwtk 包同步到独立的运行目录 <home>/lib/dwtk，并写好独立入口脚本。

    返回 lib 目录路径。之后启动器和计划任务都可以脱离项目源码目录独立运行。
    """
    home = ensure_home()
    lib = runtime_lib_dir()
    lib.mkdir(parents=True, exist_ok=True)
    src_pkg = Path(__file__).resolve().parent
    dst_pkg = lib / "dwtk"
    shutil.copytree(
        str(src_pkg),
        str(dst_pkg),
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        dirs_exist_ok=True,
    )
    entry = lib / "scheduled_entry.py"
    entry_content = (
        "# -*- coding: utf-8 -*-\n"
        "# 独立计划任务入口：只把自身所在 lib 目录加入 sys.path，不依赖项目源码目录\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent))\n\n"
        "from dwtk.schedule import run_scheduled_main\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(run_scheduled_main())\n"
    )
    entry.write_text(entry_content, encoding="utf-8")
    return lib


def _entry_script() -> Path:
    return runtime_lib_dir() / "scheduled_entry.py"


def build_task_tr() -> str:
    """构造 schtasks /TR 参数：pythonw.exe + lib/scheduled_entry.py（均带引号）。"""
    return f'"{_pythonw_exe()}" "{_entry_script()}"'


def _parse_task_xml(xml_text: str) -> dict:
    info = {"trigger_type": "unknown", "trigger_detail": "", "command": "", "arguments": "", "working_directory": ""}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return info
    # 兼容带命名空间和不带命名空间的 XML
    def local(tag):
        return tag.split("}", 1)[-1] if "}" in tag else tag

    for el in root.iter():
        t = local(el.tag)
        if t in ("LogonTrigger", "CalendarTrigger", "BootTrigger"):
            info["trigger_type"] = {"LogonTrigger": "logon", "CalendarTrigger": "daily_time", "BootTrigger": "boot"}[t]
            st = next((c.text for c in el.iter() if local(c.tag) == "StartBoundary"), None)
            info["trigger_detail"] = st or ""
    cmd_el = next((el for el in root.iter() if local(el.tag) == "Command"), None)
    arg_el = next((el for el in root.iter() if local(el.tag) == "Arguments"), None)
    wd_el = next((el for el in root.iter() if local(el.tag) == "WorkingDirectory"), None)
    info["command"] = cmd_el.text or "" if cmd_el is not None else ""
    info["arguments"] = arg_el.text or "" if arg_el is not None else ""
    info["working_directory"] = wd_el.text or "" if wd_el is not None else ""
    return info


def task_status() -> dict:
    r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/XML"], capture_output=True, timeout=15)
    installed = r.returncode == 0
    detail = (r.stdout or r.stderr).decode("mbcs", "replace").strip() if not installed else ""
    parsed = _parse_task_xml(r.stdout.decode("utf-8", "replace")) if installed else {}
    next_info = {}
    if installed:
        q = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"], capture_output=True, timeout=15)
        text = (q.stdout or "").decode("mbcs", "replace")
        for line in text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip() in ("Next Run Time", "下次运行时间"):
                    next_info["next_run"] = v.strip()
                if k.strip() in ("Status", "状态"):
                    next_info["status"] = v.strip()
    return {
        "installed": installed,
        "task_name": TASK_NAME,
        "detail": detail[:400] if not installed else "",
        "next_run": next_info.get("next_run", ""),
        "status": next_info.get("status", ""),
        **parsed,
    }


def _run_powershell(script: str) -> subprocess.CompletedProcess:
    import base64

    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
        capture_output=True,
        timeout=30,
    )


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def install_task(time_hhmm: Optional[str] = None) -> dict:
    """通过 Windows Task Scheduler 官方 COM 接口注册计划任务（普通用户非管理员权限即可）。

    注意：schtasks /SC ONLOGON 即便带 /RU /IT 在非管理员下也常报 Access denied；
    改用 Register-ScheduledTask 并以当前用户 SID 作为交互令牌主体，普通权限实测可成功。

    - 默认（time_hhmm=None）：用户登录时（LogonTrigger，限定当前用户）+ 脚本内部等待网络连通。
    - 显式传 time_hhmm：每日固定时间触发（带 StartWhenAvailable 错过补跑 + 网络连通检查）。
    """
    if sys.platform != "win32":
        raise DWTKError("定时任务注册当前实现面向 Windows 任务计划程序")
    lib = sync_runtime_package()
    entry = _entry_script()
    pyw = str(_pythonw_exe())
    args_str = f'"{entry}"'
    cur = task_status()

    if time_hhmm is None:
        mode = "logon_online"
        trigger_ps = "New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME"
        trigger_desc = "当前用户登录 Windows 时（自动等待网络连通后执行，不常开机时每次开机联网自动补签）"
    else:
        time_hhmm = _validate_hhmm(time_hhmm)
        mode = "daily_time"
        trigger_ps = f"New-ScheduledTaskTrigger -Daily -At {_ps_quote(time_hhmm)}"
        trigger_desc = f"每天 {time_hhmm}（支持错过补跑，且执行前先检查网络连通）"

    script = "\n".join([
        "$ErrorActionPreference = 'Stop'",
        f"$action = New-ScheduledTaskAction -Execute {_ps_quote(pyw)} -Argument {_ps_quote(args_str)}",
        f"$trigger = {trigger_ps}",
        "$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value) -LogonType Interactive -RunLevel Limited",
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30)",
        f"Register-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null",
    ])
    r = _run_powershell(script)
    if r.returncode != 0:
        err = (r.stderr or r.stdout).decode("mbcs", "replace").strip()[:300]
        raise DWTKError(f"注册计划任务失败: {err}")

    return {
        "installed": True,
        "task_name": TASK_NAME,
        "mode": mode,
        "trigger": trigger_desc,
        "time": time_hhmm or "",
        "command": f'"{pyw}" {args_str}',
        "runtime_lib": str(lib),
        "entry": str(entry),
        "log": str(home_dir() / "logs" / "checkin.log"),
        "replaced_existing": cur["installed"],
    }


def remove_task() -> dict:
    r = _run_powershell(
        f"Unregister-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Confirm:$false -ErrorAction Stop"
    )
    if r.returncode != 0:
        raise DWTKError(f"注销定时任务失败（可能本来就不存在）: {(r.stderr or r.stdout).decode('mbcs', 'replace').strip()[:200]}")
    return {"removed": TASK_NAME}


def run_scheduled_task_now() -> dict:
    """让 Windows 任务计划程序立即触发一次已注册的任务（后台独立运行，与调用终端无关）。"""
    st = task_status()
    if not st["installed"]:
        raise DWTKError("计划任务尚未安装。请先运行 dwtool schedule install")
    r = subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME], capture_output=True, timeout=15)
    if r.returncode != 0:
        raise DWTKError(f"触发计划任务失败: {(r.stderr or r.stdout).decode('mbcs', 'replace').strip()}")
    return {"triggered": TASK_NAME, "log": str(home_dir() / "logs" / "checkin.log")}


def is_network_reachable(host: str = "www.doubao.com", port: int = 443, timeout: float = 8.0) -> bool:
    """TCP 直连目标站点 443 端口测试真实网络连通性（比 ping 公网 IP 更贴近签到网络环境）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wait_for_network(timeout_s: float = 900.0, interval_s: float = 15.0, log_fn=print) -> bool:
    """开机/唤醒后网络尚未连上时循环等待（默认最长 15 分钟）。返回是否已连通。"""
    if is_network_reachable():
        return True
    deadline = time.monotonic() + timeout_s
    waited = 0
    log_fn(f"当前网络尚未就绪（无法连接 www.doubao.com:443），开始等待网络连接，最长等待 {int(timeout_s)} 秒...")
    while time.monotonic() < deadline:
        time.sleep(interval_s)
        waited += int(interval_s)
        if is_network_reachable():
            log_fn(f"网络已连通（等待约 {waited} 秒），再稳定 3 秒后执行签到。")
            time.sleep(3.0)
            return True
        log_fn(f"仍在等待网络...（已等待 {waited} 秒）")
    return False


def run_scheduled_main() -> int:
    """计划任务专用入口：写 UTF-8 日志、防并发、等待联网、执行全部已保存账号的幂等签到。

    不设置也不依赖 PYTHONPATH，模块实际加载位置会写入日志以便核验自包含运行。
    """
    from . import cli
    from .vault import load_profiles
    import dwtk

    home = ensure_home()
    logs = home / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / "checkin.log"

    with open(log_path, "a", encoding="utf-8", buffering=1) as f, \
         contextlib.redirect_stdout(f), contextlib.redirect_stderr(f):
        now = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n======== [{now}] 自动签到开始 (pid={os.getpid()}) ========")
        print(f"运行库位置: {dwtk.__file__}（应位于 Toolkit Home/lib 下，独立于项目源码目录）")

        try:
            with file_lock("scheduled_checkin", timeout=1.0):
                profiles = load_profiles()
                if not profiles:
                    print("尚未保存任何账号，本次跳过。请先运行 dwtool login <别名> 扫码录入。")
                    return 0
                if not wait_for_network(timeout_s=900, interval_s=15, log_fn=print):
                    print("[失败] 等待 15 分钟后网络仍未连通，本次跳过（下次开机登录或手动 schedule run 再试）。")
                    return 3
                rc = cli.main(["checkin"])
                print(f"自动签到结束，退出码={rc}")
                return int(rc or 0)
        except DWTKError as e:
            print(f"[跳过] {e}")
            return 0
        except Exception as e:
            print(f"[异常] {type(e).__name__}: {e}")
            return 1


def run_interactive() -> int:
    """前台立即执行自动签到逻辑（先查网络再签到），结果直接打印到当前终端。"""
    from .checkin import run_multi_checkin

    print("正在检查网络连通性...")
    if not wait_for_network(timeout_s=600, interval_s=10, log_fn=print):
        print("[失败] 网络未连通，未执行签到。")
        return 3
    if not load_profiles_safe():
        print("尚未保存任何账号，请先运行 dwtool login <别名> 扫码录入。")
        return 1
    results = run_multi_checkin()
    print("\n=== 自动签到执行结果 ===")
    for r in results:
        print(f"  • {r['alias']:<12} [{r['status']}] {r['message']}")
    bad = {"failed", "need_login", "uncertain"}
    return 2 if any(r["status"] in bad for r in results) else 0


def load_profiles_safe() -> dict:
    from .vault import load_profiles

    return load_profiles()
