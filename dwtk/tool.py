# -*- coding: utf-8 -*-
"""极简中文交互控制台（参考 wb-tool 的“主菜单循环 + 0 返回/退出”）。"""

from . import process
from .paths import DWTKError
from .vault import load_profiles


def run_console() -> int:
    print("\n=== 豆包工作 Toolkit 控制台 (dwtool tool) ===")
    print("说明：本工具只操作独立的 Toolkit Profile，不会擅自关闭或修改你的主豆包工作客户端。\n")
    while True:
        profiles = load_profiles()
        running = sum(1 for p in profiles.values() if process.find_running_instance(p["user_data_dir"]))
        print("────────────────────────────────────────────")
        print(f"  已保存账号: {len(profiles)} 个  |  Toolkit 运行中实例: {running} 个")
        print("  [1] 查看已保存账号与签到状态")
        print("  [2] 扫码添加 / 更新账号凭据")
        print("  [3] 切换 / 打开账号（免重登）")
        print("  [4] 执行多账号签到")
        print("  [5] 只读健康巡检（不领取）")
        print("  [6] 工作区一致性状态查看")
        print("  [7] 环境诊断 doctor（含隔离实例探测）")
        print("  [0] 退出")
        try:
            choice = input("\n请选择 [0-7]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出控制台。")
            return 0

        try:
            if choice in ("0", "q", "quit", "exit"):
                return 0
            elif choice == "1":
                from .cli import main as cli_main

                cli_main(["list"])
            elif choice == "2":
                alias = input("请输入新账号别名（留空自动生成）: ").strip() or f"acc_{len(profiles)+1}"
                from .cli import main as cli_main

                cli_main(["login", alias])
            elif choice == "3":
                from .cli import main as cli_main

                cli_main(["list"])
                alias = input("输入要打开/切换的别名（0 返回）: ").strip()
                if alias and alias != "0":
                    only = input("是否关闭其他 Toolkit 实例（仅切此号）？[y/N]: ").strip().lower() == "y"
                    cli_main(["switch", alias] + (["--only"] if only else []))
            elif choice == "4":
                from .cli import main as cli_main

                cli_main(["checkin"])
            elif choice == "5":
                from .cli import main as cli_main

                cli_main(["audit"])
            elif choice == "6":
                from .cli import main as cli_main

                cli_main(["workspace", "status"])
            elif choice == "7":
                from .cli import main as cli_main

                cli_main(["doctor", "--probe"])
            else:
                print("无效选项，请输入 0-7。")
        except Exception as e:
            print(f"[操作未完成] {type(e).__name__}: {e}")
