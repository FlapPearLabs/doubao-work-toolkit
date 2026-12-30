# -*- coding: utf-8 -*-
"""安装 dwtool / dwtk 启动器与自包含运行库（默认不改系统 PATH、不注册任何后台任务）。

启动器与计划任务统一从 <DWTK_HOME>/lib 下的自包含运行库运行，安装后即使删除源码目录也不受影响。

用法：
  python install.py                    # 同步运行库并生成启动器到 ~/.doubaowork-toolkit/bin
  python install.py --add-path         # 额外把启动器目录追加到当前用户 PATH
  python install.py --with-checkin     # 额外注册“登录后联网自动签到”计划任务（默认登录触发）
  python install.py --with-checkin --checkin-time 09:30  # 或指定每天固定时间执行
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dwtk.paths import ensure_home, stable_python_exe  # noqa: E402
from dwtk.schedule import install_task, sync_runtime_package  # noqa: E402


def add_user_path(bin_dir: Path) -> bool:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            val, vtype = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            val, vtype = "", winreg.REG_EXPAND_SZ
        parts = [p for p in str(val).split(";") if p.strip()]
        if any(Path(p).expanduser() == Path(bin_dir).resolve() for p in parts):
            return False
        parts.append(str(bin_dir))
        new_val = ";".join(parts)
        winreg.SetValueEx(key, "Path", 0, vtype, new_val)
    return True


def main():
    ap = argparse.ArgumentParser(description="安装 Doubao Work Toolkit 启动器与自包含运行库")
    ap.add_argument("--add-path", action="store_true", help="将启动器目录加入当前用户 PATH（修改注册表）")
    ap.add_argument("--with-checkin", action="store_true", help="显式注册自动签到计划任务（默认登录+联网模式）")
    ap.add_argument("--checkin-time", default=None, help="可选：改为每天固定时间 HH:MM 执行（默认登录后等联网自动执行）")
    args = ap.parse_args()

    home = ensure_home()
    lib_dir = sync_runtime_package()
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = str(stable_python_exe())
    print(f"使用解释器: {py}")
    print(f"自包含运行库: {lib_dir}")
    # 启动器只指向 <home>/lib，不再引用源码项目目录
    content = (
        "@echo off\r\n"
        f'set "PYTHONPATH={lib_dir};%PYTHONPATH%"\r\n'
        f'"{py}" -m dwtk.cli %*\r\n'
    )
    for name in ("dwtool.cmd", "dwtk.cmd"):
        (bin_dir / name).write_bytes(content.encode("mbcs", "replace"))

    chat_content = (
        "@echo off\r\n"
        f'set "PYTHONPATH={lib_dir};%PYTHONPATH%"\r\n'
        f'"{py}" -m dwtk.cli chat %*\r\n'
    )
    (bin_dir / "dwchat.cmd").write_bytes(chat_content.encode("mbcs", "replace"))

    acp_content = (
        "@echo off\r\n"
        f'set "PYTHONPATH={lib_dir};%PYTHONPATH%"\r\n'
        f'"{py}" -m dwtk.cli acp %*\r\n'
    )
    (bin_dir / "dw-acp.cmd").write_bytes(acp_content.encode("mbcs", "replace"))

    # 为外部 ACP 客户端生成不依赖 .cmd 直接启动的配置（避免部分客户端不经过 shell 导致 .cmd 无法执行）
    import json

    acp_json = {
        "command": py,
        "args": ["-m", "dwtk.cli", "acp"],
        "env": {"PYTHONPATH": str(lib_dir), "PYTHONIOENCODING": "utf-8"},
    }
    (bin_dir / "acp-config.json").write_text(json.dumps(acp_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"已生成启动器: {bin_dir / 'dwtool.cmd'}（另含 dwchat.cmd / dw-acp.cmd / acp-config.json）")
    print(f"外部 Agent 调用任务示例: & \"{bin_dir / 'dwchat.cmd'}\" \"帮我查询本机当前时间\" --json")
    print(f"ACP 接入配置: {bin_dir / 'acp-config.json'}")
    print(f"立即可用: & \"{bin_dir / 'dwtool.cmd'}\" doctor")
    if args.add_path:
        changed = add_user_path(bin_dir)
        print("用户 PATH " + ("已追加启动器目录（重开终端生效）" if changed else "中已包含该目录"))
    else:
        print("未修改系统/用户 PATH（如需自动加入可加 --add-path，或手动运行上面的 .cmd）")

    if args.with_checkin:
        r = install_task(args.checkin_time)
        print(f"已开启自动签到任务: {r['trigger']} -> {r['command']}")
    else:
        print("自动签到计划任务：未开启（如需开启运行 dwtool schedule install）。")


if __name__ == "__main__":
    main()
