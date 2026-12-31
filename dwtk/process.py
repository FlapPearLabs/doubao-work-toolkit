# -*- coding: utf-8 -*-
"""DoubaoWork.exe 定位、隔离实例启动、运行实例发现与优雅关闭。

安全原则：绝不按进程名一刀切结束 DoubaoWork.exe；所有停止/清理操作都必须先核对
目标进程的 --user-data-dir 属于 Toolkit 自己的 profile 目录。
"""

import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional

from . import cdp
from .paths import DWTKError, home_dir


def norm_path(p) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def find_doubaowork_exe() -> Path:
    env_exe = os.environ.get("DWTK_EXE", "").strip()
    if env_exe:
        p = Path(env_exe)
        if p.is_file():
            return p
        raise DWTKError(f"环境变量 DWTK_EXE 指向的文件不存在: {p}")

    # 1) 正在运行的主浏览器进程（排除 --type= 子进程）
    procs = query_processes()
    for info in procs:
        cl = info.get("CommandLine") or ""
        name = info.get("Name") or ""
        if name.lower() == "doubaowork.exe" and "--type=" not in cl and info.get("ExecutablePath"):
            p = Path(info["ExecutablePath"])
            if p.is_file():
                return p

    # 2) 常见安装位置
    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    candidates = []
    app_root = local_app / "DoubaoWork" / "Application"
    if app_root.is_dir():
        candidates.extend(sorted(app_root.glob("**/DoubaoWork.exe"), key=lambda x: len(x.parts)))
    candidates.extend(
        [
            local_app / "DoubaoWork" / "DoubaoWork.exe",
            Path(r"D:\豆包\DoubaoWork\app\DoubaoWork.exe"),
            Path(r"C:\Program Files\DoubaoWork\DoubaoWork.exe"),
            Path(r"C:\Program Files (x86)\DoubaoWork\DoubaoWork.exe"),
        ]
    )
    for p in candidates:
        if p.is_file():
            return p
    raise DWTKError("未找到 DoubaoWork.exe；请通过环境变量 DWTK_EXE 指定其完整路径")


def read_app_version(exe: Path) -> str:
    for d in (exe.parent, exe.parent.parent):
        mf = d / "manifest.json"
        if mf.is_file():
            try:
                return str(json.loads(mf.read_text(encoding="utf-8")).get("version", "unknown"))
            except Exception:
                pass
    return "unknown"


def main_user_data_dir() -> Path:
    procs = query_processes()
    for info in procs:
        cl = info.get("CommandLine") or ""
        if (info.get("Name") or "").lower() == "doubaowork.exe" and "--type=" not in cl:
            udd = extract_switch(cl, "user-data-dir")
            if udd:
                return Path(udd)
    local_app = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
    return Path(local_app) / "DoubaoWork" / "User Data"


def query_processes() -> list:
    if os.name != "nt":
        return []
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='DoubaoWork.exe'\" | "
        "Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True,
        timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = r.stdout
    for enc in ("utf-8", "mbcs"):
        try:
            text = raw.decode(enc).strip()
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace").strip()
    if not text:
        return []
    data = json.loads(text)
    if isinstance(data, dict):
        return [data]
    return data if isinstance(data, list) else []


def extract_switch(cmdline: str, key: str) -> Optional[str]:
    """兼容 Windows 命令行写法（含未加引号但带空格的 user-data-dir 路径）：
    "--user-data-dir=C:\\a b"   /  --user-data-dir="C:\\a b"   /  --user-data-dir=C:\\a b --next-flag
    """
    esc = re.escape(key)
    m2 = re.search(r'"--' + esc + r'=([^"]+)"', cmdline or "")
    if m2:
        return m2.group(1).strip()
    m3 = re.search(r'--' + esc + r'="([^"]+)"', cmdline or "")
    if m3:
        return m3.group(1).strip()
    if key.lower() == "user-data-dir":
        # 未加引号的路径在空格处可能被 Windows 命令行解析吞并后续非双横线开关（-no-first-run、-m、裸 --），
        # 因此终止边界必须同时识别单横线参数、双横线参数与裸 "--" 分隔符。
        m_ud = re.search(r'--' + esc + r'=([^\n]+?)(?:\s+-\S+|$)', cmdline or "", re.IGNORECASE)
        if m_ud:
            return m_ud.group(1).strip().strip('"').strip() or None
    m4 = re.search(r'--' + esc + r'=([^\s"]+)', cmdline or "")
    if m4:
        return m4.group(1).strip()
    return None


def command_line_matches_user_data_dir(cmdline: Optional[str], user_data_dir) -> bool:
    """判断进程命令行是否精确以指定 --user-data-dir 启动（拒绝裸子串包含误匹配）。"""
    if not cmdline or not user_data_dir:
        return False
    got = extract_switch(cmdline, "user-data-dir")
    if not got:
        return False
    return norm_path(got).lower() == norm_path(str(user_data_dir)).lower()


def select_pids_for_termination(procs: list, user_data_dir, exclude_pids: Optional[set] = None) -> list:
    """纯函数：从 Win32_Process 记录列表筛出可强杀的 PID（精确 Profile 匹配 + 排除自身祖先链）。"""
    exclude = {int(x) for x in (exclude_pids or set()) if x}
    out = []
    seen = set()
    for p in procs or []:
        pid = _to_int(p.get("ProcessId")) or 0
        if pid <= 0 or pid in exclude or pid in seen:
            continue
        if command_line_matches_user_data_dir(p.get("CommandLine"), user_data_dir):
            out.append(pid)
            seen.add(pid)
    return out


def _query_all_processes() -> list:
    """纯 CIM 查询全部进程（脚本内不拼接任何用户路径字符串，避免注入与编码问题）。"""
    ps = (
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
        "Select-Object ProcessId,ParentProcessId,Name,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return []
    raw = r.stdout or b""
    for enc in ("utf-8", "mbcs"):
        try:
            text = raw.decode(enc).strip()
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except Exception:
        return []
    if isinstance(data, dict):
        return [data]
    return data if isinstance(data, list) else []


def _ancestor_pids(all_procs: list, start_pid: int) -> set:
    """收集 start_pid 自身及沿 ParentProcessId 上溯的全部祖先 PID（防止强杀误伤自身调用链）。"""
    by_pid = {}
    for p in all_procs:
        pid = _to_int(p.get("ProcessId"))
        if pid:
            by_pid[pid] = _to_int(p.get("ParentProcessId")) or 0
    result = {start_pid}
    cur = by_pid.get(start_pid, 0)
    while cur and cur not in result:
        result.add(cur)
        cur = by_pid.get(cur, 0)
    return result


def is_under_toolkit_home(user_data_dir: str) -> bool:
    try:
        Path(user_data_dir).resolve().relative_to((home_dir() / "profiles").resolve())
        return True
    except ValueError:
        return False


def list_browser_instances() -> list:
    """列出主浏览器进程级别的实例（去重 user_data_dir）。"""
    seen = {}
    for info in query_processes():
        cl = info.get("CommandLine") or ""
        if "--type=" in cl:
            continue
        udd = extract_switch(cl, "user-data-dir")
        if not udd:
            udd = str(main_user_data_dir())
        key = norm_path(udd)
        if key not in seen:
            seen[key] = {
                "pid": info.get("ProcessId"),
                "user_data_dir": udd,
                "debug_port": _to_int(extract_switch(cl, "remote-debugging-port")),
                "is_toolkit": is_under_toolkit_home(udd),
            }
    # 对 toolkit 管理的 profile 补充运行时文件里记录的端口（子进程重启或参数继承差异时兜底）
    runtime = _read_runtime()
    for key, info in list(seen.items()):
        rec = runtime.get(key)
        if rec and not info.get("debug_port"):
            info["debug_port"] = rec.get("port")
    for info in seen.values():
        if info.get("is_toolkit") and info.get("debug_port") and not cdp.cdp_ready(info["debug_port"]):
            # 通过运行时反查端口
            rec = runtime.get(norm_path(info["user_data_dir"]))
            if rec and cdp.cdp_ready(int(rec.get("port", 0))):
                info["debug_port"] = int(rec["port"])
            else:
                info["debug_port"] = _probe_port_for_instance(info["user_data_dir"], rec)
    return list(seen.values())


def _pid_for_user_data_dir(pid: int, user_data_dir: str) -> bool:
    for info in _query_all_processes():
        if info.get("ProcessId") == pid:
            return command_line_matches_user_data_dir(info.get("CommandLine"), user_data_dir)
    return False


def _probe_port_for_instance(user_data_dir: str, rec: Optional[dict] = None) -> Optional[int]:
    if rec and rec.get("port"):
        p = int(rec["port"])
        if cdp.cdp_ready(p):
            bpid = cdp.browser_pid(p)
            if bpid and _pid_for_user_data_dir(bpid, user_data_dir):
                return p
    return None


def pid_alive(pid: int) -> bool:
    """Windows 下用 OpenProcess + GetExitCodeProcess 检查存活，绝不调用 os.kill(pid, 0)。"""
    if not pid:
        return False
    import ctypes

    SYNCHRONIZE = 0x00100000
    STILL_ACTIVE = 259
    h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not h:
        return False
    try:
        code = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        return bool(ok and code.value == STILL_ACTIVE)
    finally:
        ctypes.windll.kernel32.CloseHandle(h)


def find_running_instance(user_data_dir) -> Optional[dict]:
    target = norm_path(user_data_dir)
    for info in list_browser_instances():
        if norm_path(info["user_data_dir"]) == target:
            return info
    return None


def _to_int(v) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _read_runtime() -> dict:
    from .paths import read_json, runtime_meta_path

    data = read_json(runtime_meta_path(), {})
    return data if isinstance(data, dict) else {}


def _save_runtime_entry(user_data_dir: str, port: Optional[int], pid: Optional[int]):
    from .paths import atomic_write_json, file_lock, read_json, runtime_meta_path

    with file_lock("runtime", timeout=10):
        data = read_json(runtime_meta_path(), {})
        if not isinstance(data, dict):
            data = {}
        key = norm_path(user_data_dir)
        if port or pid:
            data[key] = {"port": port, "pid": pid, "user_data_dir": str(user_data_dir), "updated_at": int(time.time())}
        else:
            data.pop(key, None)
        atomic_write_json(runtime_meta_path(), data)


def alloc_free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def launch_instance(
    user_data_dir,
    headless: bool = False,
    port: Optional[int] = None,
    extra_args: Optional[list] = None,
    exe: Optional[Path] = None,
    startup_timeout: float = 30.0,
) -> dict:
    user_data_dir = Path(user_data_dir)
    user_data_dir.mkdir(parents=True, exist_ok=True)
    running = find_running_instance(user_data_dir)
    if running:
        if not running.get("debug_port") or not cdp.cdp_ready(running["debug_port"]):
            raise DWTKError(
                f"该 Profile 已在运行但无可用调试端口（pid={running['pid']}）。"
                "请先用 dwtool stop 关闭后再启动，不要强杀。"
            )
        return {"port": running["debug_port"], "pid": running["pid"], "already_running": True, "user_data_dir": str(user_data_dir)}

    exe = Path(exe) if exe else find_doubaowork_exe()
    port = port or alloc_free_port()
    cmd = [
        str(exe),
        f"--user-data-dir={user_data_dir}",
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-logging",
    ]
    if headless:
        cmd.extend(["--headless=new", "--disable-gpu"])
    if extra_args:
        cmd.extend(extra_args)

    # 固定工作目录到 Toolkit 自己的 tmp，并把 Chromium debug.log 重定向到 Toolkit logs，
    # 避免客户端向安装目录（DoubaoWork/app）写 debug.log 或临时文件触发宿主安全策略拦截。
    work_tmp = home_dir() / "tmp"
    work_tmp.mkdir(parents=True, exist_ok=True)
    log_dir = home_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    cmd.append(f"--log-file={log_dir / 'chrome_debug.log'}")
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags, cwd=str(work_tmp))
    _save_runtime_entry(str(user_data_dir), port, proc.pid)

    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if cdp.cdp_ready(port):
            return {"port": port, "pid": proc.pid, "already_running": False, "user_data_dir": str(user_data_dir)}
        time.sleep(0.4)

    # 启动失败兜底：只清理我们自己刚拉起的、且属于 toolkit 目录的实例
    if is_under_toolkit_home(str(user_data_dir)):
        _terminate_pids_matching(user_data_dir)
    raise DWTKError(f"实例启动后 {startup_timeout:.0f}s 内未开放调试端口: {user_data_dir}")


def _terminate_pids_matching(user_data_dir: Path):
    """结束所有 --user-data-dir 精确匹配该目录的进程（含 editor-server.exe 等子进程）。

    排除调用方自身及祖先链（powershell/python/cmd 终端）；PowerShell 脚本内不拼接路径。
    """
    target = norm_path(user_data_dir)
    if not is_under_toolkit_home(target):
        raise DWTKError(f"拒绝强制结束非 Toolkit 目录的进程: {target}")
    all_procs = _query_all_processes()
    exclude = _ancestor_pids(all_procs, os.getpid())
    pids = select_pids_for_termination(all_procs, user_data_dir, exclude_pids=exclude)
    if pids:
        args = ["taskkill", "/F", "/T"]
        for pid in pids:
            args.extend(["/PID", str(pid)])
        subprocess.run(args, capture_output=True, timeout=30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        time.sleep(1.5)


def _pid_matches_profile_instance(pid: int, udd) -> bool:
    """强杀/发送 WM_CLOSE 前复核 PID 当前真实命令行仍指向目标 Toolkit Profile（防 PID 复用误杀主客户端）。"""
    for info in _query_all_processes():
        if _to_int(info.get("ProcessId")) == int(pid):
            if str(info.get("Name") or "").lower() != "doubaowork.exe":
                return False
            return command_line_matches_user_data_dir(info.get("CommandLine"), udd)
    for info in query_processes():
        if _to_int(info.get("ProcessId")) == int(pid):
            if str(info.get("Name") or "").lower() != "doubaowork.exe":
                return False
            return command_line_matches_user_data_dir(info.get("CommandLine"), udd)
    return False


def _request_graceful_exit(inst: dict):
    """尝试优雅退出：先关页面触发 beforeunload/存储提交，再向主进程发 WM_CLOSE（taskkill 不带 /F）。"""
    udd = inst.get("user_data_dir")
    if not udd or not is_under_toolkit_home(udd):
        return
    port = inst.get("debug_port")
    if port and cdp.cdp_ready(port):
        try:
            cdp.close_browser(port, timeout=4)
        except Exception:
            pass
    pid = inst.get("pid")
    if pid and pid_alive(int(pid)) and os.name == "nt" and _pid_matches_profile_instance(int(pid), udd):
        subprocess.run(["taskkill", "/PID", str(int(pid))], capture_output=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def graceful_stop_instance(user_data_dir, timeout: float = 12.0, force_after: bool = False) -> bool:
    """先优雅退出并等待；force_after=True（仅限 Toolkit 自有目录）时超时后精确清理所有持有该目录的进程。"""
    user_data_dir = Path(user_data_dir)
    if not is_under_toolkit_home(str(user_data_dir)):
        raise DWTKError(f"安全护栏拒绝：只允许关闭 Toolkit Home/profiles 下的实例目录，收到: {user_data_dir}")
    target = norm_path(user_data_dir)
    inst = find_running_instance(user_data_dir)
    if not inst:
        # 可能主进程已退出但 helper 子进程仍驻留
        if force_after and is_under_toolkit_home(target):
            _terminate_pids_matching(user_data_dir)
        _save_runtime_entry(str(user_data_dir), None, None)
        return find_running_instance(user_data_dir) is None

    _request_graceful_exit(inst)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if find_running_instance(user_data_dir) is None:
            if force_after and is_under_toolkit_home(target):
                _terminate_pids_matching(user_data_dir)
            _save_runtime_entry(str(user_data_dir), None, None)
            return True
        time.sleep(0.8)

    if force_after and is_under_toolkit_home(target):
        _terminate_pids_matching(user_data_dir)
        gone = find_running_instance(user_data_dir) is None
        if gone:
            _save_runtime_entry(str(user_data_dir), None, None)
        return gone
    return False


def cleanup_temp_profile_dir(user_data_dir) -> bool:
    """关闭临时实例并删除其整个 profile 目录（严格限制在 Toolkit Home/profiles 下）。"""
    import shutil

    udd = Path(user_data_dir).resolve()
    profiles_root = (home_dir() / "profiles").resolve()
    if not is_under_toolkit_home(str(udd)) or udd == profiles_root:
        raise DWTKError(f"拒绝清理非临时 Toolkit Profile 目录: {udd}")
    graceful_stop_instance(udd, timeout=6, force_after=True)
    time.sleep(1.5)
    root = udd.parent  # <slug>/User Data -> 删除整个 <slug> 目录
    if not is_under_toolkit_home(str(root)) or root == profiles_root:
        return False
    for _ in range(4):
        try:
            shutil.rmtree(str(root), ignore_errors=False)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            _terminate_pids_matching(udd)
            time.sleep(1.5)
    return not root.exists()
