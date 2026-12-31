# -*- coding: utf-8 -*-
"""安装 dwtool / dw-* 全套启动器、自包含运行库与 ACP 配置。

默认行为：
- 把 `dwtk` 包同步到自包含运行库 `<DWTK_HOME>/lib`（安装后删除源码目录也不受影响）；
- 生成 `dwtool.cmd`、`dwtk.cmd`、`dw.cmd` 以及全部 `dw-*.cmd` 垫片（对齐 workbuddy-toolkit 的 `wb-*` 体系）；
- 生成 `acp-config.json` 供支持 ACP 的外部 Agent 直接接入；
- 不改注册表 PATH、不注册任何后台任务，除非显式传参开启。

用法：
  python install.py --no-input          # 非交互安装（AI Agent 安装推荐；等价于默认行为）
  python install.py --add-path          # 额外把启动器目录加入当前用户 PATH
  python install.py --init-workspace    # 额外初始化跨账号 skills 工作区共享（可用 dwtool workspace rollback 回滚）
  python install.py --with-checkin      # 额外注册“登录后联网自动签到”计划任务（默认登录触发，不依赖项目目录）
  python install.py --with-checkin --checkin-time 09:30  # 或指定每天固定时间执行
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dwtk import catalog  # noqa: E402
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


def remove_user_path(bin_dir: Path) -> bool:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            val, vtype = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            return False
        parts = [p for p in str(val).split(";") if p.strip()]
        new_parts = [p for p in parts if Path(p).expanduser() != Path(bin_dir).resolve()]
        if len(new_parts) == len(parts):
            return False
        winreg.SetValueEx(key, "Path", 0, vtype, ";".join(new_parts))
    return True


def _encode_launcher_bytes(content: str, codec: str = "mbcs") -> bytes:
    """严格编码 .cmd 启动器：遇到系统代码页无法无损表示的字符直接报错，绝不用 '?' 静默替换生成损坏脚本（D-101）。"""
    try:
        return content.encode(codec, errors="strict")
    except UnicodeEncodeError as e:
        raise RuntimeError(
            f"启动器路径包含当前系统代码页（{codec}）无法表示的字符，已拒绝以 '?' 有损替换：{e}。"
            "请改用代码页可表示的安装路径，或先将系统区域设置切换为 UTF-8。"
        ) from e


def main(argv=None):
    ap = argparse.ArgumentParser(description="安装 Doubao Work Toolkit 启动器与自包含运行库")
    ap.add_argument("--no-input", action="store_true", help="非交互模式（不询问可选项，只装显式传参开启的功能；兼容 AI Agent 安装惯例）")
    ap.add_argument("--add-path", action="store_true", help="将启动器目录加入当前用户 PATH（修改注册表）")
    ap.add_argument("--init-workspace", action="store_true", help="安装时初始化跨账号 skills 共享工作区（默认关闭，可用 workspace rollback 回滚）")
    ap.add_argument("--with-checkin", action="store_true", help="显式注册自动签到计划任务（默认登录+联网模式）")
    ap.add_argument("--checkin-time", default=None, help="可选：改为每天固定时间 HH:MM 执行（默认登录后等联网自动执行）")
    args = ap.parse_args(argv)

    home = ensure_home()
    lib_dir = sync_runtime_package()
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = str(stable_python_exe())
    print(f"使用解释器: {py}")
    print(f"自包含运行库: {lib_dir}")

    # 统一从 catalog.launcher_map() 生成，保证 help 宣传的 dw-* 与实际安装完全对应
    lmap = catalog.launcher_map()
    for name, pre_argv in lmap.items():
        content = (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "PYTHONPATH={lib_dir};%PYTHONPATH%"\r\n'
            + (f'"{py}" -m dwtk.cli {" ".join(pre_argv)} %*\r\n' if pre_argv else f'"{py}" -m dwtk.cli %*\r\n')
        )
        (bin_dir / f"{name}.cmd").write_bytes(_encode_launcher_bytes(content))

    # 为外部 ACP 客户端生成不依赖 .cmd 直接启动的配置（部分 ACP 客户端不经 shell 启动子进程）
    acp_json = {
        "command": py,
        "args": ["-m", "dwtk.cli", "acp"],
        "env": {"PYTHONPATH": str(lib_dir), "PYTHONIOENCODING": "utf-8"},
    }
    (bin_dir / "acp-config.json").write_text(json.dumps(acp_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    shim_names = [k for k in lmap if k not in catalog.BASE_LAUNCHERS]
    print(f"已生成 {len(lmap)} 个启动器: {bin_dir}")
    print(f"  主命令: dwtool / dwtk / dw；dw-* 快捷命令共 {len(shim_names)} 个（含 dw-doctor / dw-help / dw-tools / dw-chat / dw-acp 等）")
    print("外部 Agent 指挥豆包工作:")
    print(f'  & "{bin_dir / "dw-chat.cmd"}" "帮我查询本机当前时间" --json')
    print(f'  & "{bin_dir / "dw-tools.cmd"}" --json')
    print(f"ACP 接入配置: {bin_dir / 'acp-config.json'}")
    if args.add_path:
        changed = add_user_path(bin_dir)
        print("用户 PATH " + ("已追加启动器目录（重开终端生效）" if changed else "中已包含该目录"))
    else:
        print("未修改用户 PATH（如需直接敲 dw-help 可加 --add-path，或手动运行上面的 .cmd）")

    if args.init_workspace:
        from dwtk import workspace

        meta = workspace.workspace_init()
        print(f"已初始化共享工作区: {meta['shared_project_dir']}（可用 dwtool workspace apply / rollback）")
    else:
        print("工作区共享：未开启（需要时运行 dwtool workspace init && dwtool workspace apply）")

    if args.with_checkin:
        r = install_task(args.checkin_time)
        print(f"已开启自动签到任务: {r['trigger']} -> {r['command']}")
    else:
        print("自动签到计划任务：本次未变更（如需开启运行 dwtool schedule install 或 install.py --with-checkin）。")


if __name__ == "__main__":
    main()
