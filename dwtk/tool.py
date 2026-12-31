# -*- coding: utf-8 -*-
"""交互式中文控制中心（`dw-tool` / `dwtool tool`）。

设计参考 wb-tool：顶栏实时状态卡、面包屑级联回退（0 / q / Esc 返回上一级）、
连续操作闭环与退出时输出本次会话操作审计报告。
"""

import time

from . import VERSION, process, schedule
from .paths import DWTKError
from .vault import load_profiles


def _fmt_ts(ts: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _header(audit: list) -> None:
    profiles = load_profiles()
    running = sum(1 for p in profiles.values() if process.find_running_instance(p["user_data_dir"]))
    st = schedule.task_status()
    sch = "已启用" if st.get("installed") else "未启用"
    print("\n──────────────────────────────────────────────────────────")
    print(f"  豆包工作工具箱 (dw-tool v{VERSION})  |  已存账号 {len(profiles)}  |  运行实例 {running}  |  自动签到 {sch}")
    print(f"  本次会话已执行操作: {len(audit)} 项")
    print("──────────────────────────────────────────────────────────")


def _back_prompt(prompt: str = "输入 0 / q 返回上一级") -> bool:
    """返回 True 表示用户要求返回。"""
    try:
        val = input(f"\n{prompt}：").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return True
    return val in ("0", "q", "quit", "exit")


def run_console() -> int:
    from .cli import main as cli_main

    print("\n=== 豆包工作 Toolkit 交互控制台 (dw-tool / dwtool tool) ===")
    print("原则：只操作独立的 Toolkit Profile，绝不擅自关闭或修改你的主豆包工作客户端。")

    audit = []

    def run_cmd(argv: list) -> int:
        print(f"\n> dwtool {' '.join(argv)}")
        try:
            rc = cli_main(list(argv))
        except Exception as e:
            print(f"[操作未完成] {type(e).__name__}: {e}")
            rc = 1
        audit.append({"time": _fmt_ts(time.time()), "argv": list(argv), "exit_code": rc})
        print(f"\n（命令结束，退出码 {rc}）")
        try:
            input("按回车继续...")
        except (EOFError, KeyboardInterrupt):
            pass
        return rc

    def chat_loop():
        print("\n--- 直接指挥豆包工作干活（原生本地 Agent，可执行电脑操作） ---")
        print("输入自然语言任务后回车发送；输入 0 / q 结束连续对话并返回主菜单。")
        alias = input("指定账号别名（留空默认主号）: ").strip() or None
        session_id = None
        while True:
            try:
                text = input("\n任务> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if text.lower() in ("0", "q", "quit", "exit"):
                break
            if not text:
                continue
            argv = ["chat", text, "--json"]
            if alias:
                argv += ["--account", alias]
            if session_id:
                argv += ["--session", session_id]
            t0 = time.time()
            import io
            import json
            import contextlib

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run_cmd_quiet(argv)
            out = buf.getvalue()
            session_note = ""
            try:
                obj = json.loads(out[out.index("{"):])
                session_id = obj.get("session_id") or session_id
                reply = obj.get("text") or "(无文本回复)"
            except Exception:
                reply = out.strip()
            print(f"\n豆包工作回复（耗时 {round(time.time() - t0, 1)}s）：\n{reply}")
            print(f"[会话已记录 session_id={session_id or '-'}，继续输入可直接追问；输入 0 返回]")
            audit.append({"time": _fmt_ts(time.time()), "argv": ["chat", text[:20] + "…"], "exit_code": rc})

    def run_cmd_quiet(argv: list) -> int:
        try:
            return cli_main(list(argv)) or 0
        except Exception as e:
            print(f"[错误] {e}")
            return 1

    while True:
        try:
            _header(audit)
            print("  [1] 账号清单与状态      [2] 扫码添加 / 更新账号   [3] 切换 / 打开账号")
            print("  [4] 每日签到            [5] 凭据只读健康巡检     [6] 直接指挥豆包工作干活")
            print("  [7] 模型 / 技能 / 用量  [8] 工作区一致性         [9] 计划任务 / 磁盘清理")
            print(" [10] 环境诊断 doctor    [11] 回收站管理         [0] 退出控制台")
            choice = input("\n请选择 [0-11]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出控制台。")
            break

        if choice in ("0", "q", "quit", "exit"):
            break
        elif choice == "1":
            run_cmd(["list"])
        elif choice == "2":
            alias = input("新账号别名（0 返回）: ").strip()
            if alias and alias != "0":
                run_cmd(["login", alias])
        elif choice == "3":
            cli_main(["list"])
            alias = input("输入要打开的别名（0 返回）: ").strip()
            if alias and alias != "0":
                only = input("关闭其他 Toolkit 实例（仅切此号）？[y/N]: ").strip().lower() == "y"
                run_cmd(["switch", alias] + (["--only"] if only else []))
        elif choice == "4":
            target = input("只给某个账号签到（留空全部）: ").strip()
            run_cmd(["checkin"] + ([target] if target else []))
        elif choice == "5":
            run_cmd(["audit"])
        elif choice == "6":
            chat_loop()
        elif choice == "7":
            print("  [1] 模型清单   [2] 可用原生技能   [3] 额度与用量（含本地任务统计）   [0] 返回")
            sub = input("请选择: ").strip()
            if sub == "1":
                run_cmd(["models"])
            elif sub == "2":
                run_cmd(["skills"])
            elif sub == "3":
                run_cmd(["usage"])
        elif choice == "8":
            print("  [1] 查看状态   [2] 应用共享链接   [3] 回滚   [0] 返回")
            sub = input("请选择: ").strip()
            if sub == "1":
                run_cmd(["workspace", "status"])
            elif sub == "2":
                run_cmd(["workspace", "apply"])
            elif sub == "3":
                run_cmd(["workspace", "rollback"])
        elif choice == "9":
            print("  [1] 计划任务状态   [2] 预览磁盘清理   [3] 执行磁盘清理   [0] 返回")
            sub = input("请选择: ").strip()
            if sub == "1":
                run_cmd(["schedule", "status"])
            elif sub == "2":
                run_cmd(["cleanup", "--dry-run"])
            elif sub == "3":
                run_cmd(["cleanup"])
        elif choice == "10":
            probe = input("额外做一次真实隔离实例探测（约 15s）？[y/N]: ").strip().lower() == "y"
            run_cmd(["doctor", "--inspect-logs"] + (["--probe"] if probe else []))
        elif choice == "11":
            print("  [1] 查看回收站   [2] 恢复条目   [0] 返回")
            sub = input("请选择: ").strip()
            if sub == "1":
                run_cmd(["remove", "--list-trash"])
            elif sub == "2":
                name = input("回收站文件名（0 返回）: ").strip()
                if name and name != "0":
                    run_cmd(["remove", "--restore", name])

    print("\n=== 本次控制台会话操作审计报告 ===")
    if not audit:
        print("  本次未执行写操作或查询命令。")
    for idx, item in enumerate(audit, 1):
        print(f"  {idx:>2}. [{item['time']}] exit={item['exit_code']}  dwtool {' '.join(item['argv'])}")
    return 0
