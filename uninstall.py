# -*- coding: utf-8 -*-
"""卸载启动器、自包含运行库与可选计划任务；默认保留账号凭据库与 Profile，不擅自销毁。"""

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dwtk import catalog  # noqa: E402
from dwtk.paths import ensure_home  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description="卸载 Doubao Work Toolkit")
    ap.add_argument("--remove-task", action="store_true", help="同时注销 DoubaoWorkDailyCheckin 计划任务")
    ap.add_argument("--remove-path", action="store_true", help="同时从当前用户 PATH 中移除 Toolkit bin 目录")
    ap.add_argument("--purge-data", action="store_true", help="同时删除 Toolkit Home 下的凭据库与 Profile（危险，需确认）")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认")
    args = ap.parse_args(argv)

    home = ensure_home()
    bin_dir = home / "bin"
    removed_count = 0
    for name in catalog.launcher_map().keys():
        p = bin_dir / f"{name}.cmd"
        if p.is_file():
            p.unlink()
            removed_count += 1
    acp_cfg = bin_dir / "acp-config.json"
    if acp_cfg.is_file():
        acp_cfg.unlink()
    print(f"已移除 {removed_count} 个命令启动器及 ACP 配置文件（目录: {bin_dir}）")

    lib_dir = home / "lib"
    if lib_dir.is_dir():
        shutil.rmtree(str(lib_dir), ignore_errors=True)
        print(f"已移除自包含运行库: {lib_dir}")

    from dwtk.schedule import TASK_NAME, task_status, remove_task

    st = task_status()
    if st.get("installed") or st.get("fallback_installed"):
        if args.remove_task:
            remove_task()
            print("已注销计划任务并清理登录启动项兜底:", TASK_NAME)
        else:
            kind = "计划任务" if st.get("task_scheduler_installed") else "登录启动文件夹 VBS 兜底"
            print(f"提示：{kind} {TASK_NAME} 仍存在（注意 lib 运行库已移除，建议加 --remove-task 一并清理）")

    if args.remove_path and sys.platform == "win32":
        from install import remove_user_path

        if remove_user_path(bin_dir):
            print("已从当前用户 PATH 移除:", bin_dir)

    if args.purge_data:
        home_resolved = home.resolve()
        if home_resolved == Path(home_resolved.anchor):
            raise SystemExit("拒绝清理非法路径")
        if not args.yes:
            if not sys.stdin.isatty():
                raise SystemExit("非交互环境彻底删除数据必须加 --yes")
            if input(f"将彻底删除 {home}（含所有账号 Profile 和 DPAPI 备份，不可恢复）！输入 DELETE 确认: ").strip() != "DELETE":
                print("已取消删除数据。")
                return
        shutil.rmtree(str(home), ignore_errors=True)
        print(f"已删除 Toolkit Home: {home}")
    else:
        print(f"已保留账号凭据与数据目录: {home}")


if __name__ == "__main__":
    main()
