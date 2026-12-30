# -*- coding: utf-8 -*-
"""卸载启动器与可选计划任务；默认保留账号凭据库与 Profile，不擅自销毁。"""

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dwtk.paths import ensure_home, is_inside  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="卸载 Doubao Work Toolkit")
    ap.add_argument("--remove-task", action="store_true", help="同时注销 DoubaoWorkDailyCheckin 计划任务")
    ap.add_argument("--purge-data", action="store_true", help="同时删除 Toolkit Home 下的凭据库与 Profile（危险，需确认）")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认")
    args = ap.parse_args()

    home = ensure_home()
    bin_dir = home / "bin"
    for name in ("dwtool.cmd", "dwtk.cmd"):
        p = bin_dir / name
        if p.is_file():
            p.unlink()
            print(f"已移除启动器: {p}")

    lib_dir = home / "lib"
    if lib_dir.is_dir():
        shutil.rmtree(str(lib_dir), ignore_errors=True)
        print(f"已移除自包含运行库: {lib_dir}")

    from dwtk.schedule import TASK_NAME, task_status, remove_task

    st = task_status()
    if st["installed"]:
        if args.remove_task:
            remove_task()
            print("已注销计划任务:", TASK_NAME)
        else:
            print(f"提示：计划任务 {TASK_NAME} 仍存在，如需移除请加 --remove-task 重新执行 uninstall.py")

    if args.purge_data:
        if not is_inside(home, Path(home.anchor) / "") or home == Path(home.anchor):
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
