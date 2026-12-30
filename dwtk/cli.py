# -*- coding: utf-8 -*-
"""dwtool 命令行入口。"""

import argparse
import json
import os
import sys
import unicodedata

from . import VERSION, cdp, process, schedule
from .paths import DWTKError, ensure_home, mask_uid, read_json, trash_dir
from .vault import load_profiles, list_trash, remove_to_trash, resolve_alias, restore_from_trash, purge_trash


def _w(s) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(s))


def _pad(s, width: int) -> str:
    s = str(s)
    return s + " " * max(0, width - _w(s))


def _print_table(headers, rows):
    widths = [max(_w(h), *[_w(r[i]) for r in rows]) if rows else _w(h) for i, h in enumerate(headers)]
    print("  ".join(_pad(h, widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for r in rows:
        print("  ".join(_pad(r[i], widths[i]) for i in range(len(headers))))


def cmd_doctor(args) -> int:
    from .doctor import run_doctor

    rep = run_doctor(probe=args.probe)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"Doubao Work Toolkit doctor (v{rep['version']}) — Toolkit Home: {rep['home']}")
        for c in rep["checks"]:
            tag = "[OK]" if c["ok"] else ("[FAIL]" if c["critical"] else "[WARN]")
            print(f"  {tag:7s} {c['name']:<24} {c['detail']}")
        print(f"\n总体关键项: {'通过' if rep['ok'] else '未通过（请查看 [FAIL] 项）'}")
    return 0 if rep["ok"] else 1


def cmd_login(args) -> int:
    from .login import login_by_qr

    prof = login_by_qr(
        args.alias,
        timeout_s=args.timeout,
        close_after=args.close,
        allow_tombstone=args.allow_tombstone,
    )
    print(f"完成。后续可用 `dwtool switch {prof['alias']}` 一键切换，或 `dwtool checkin {prof['alias']}` 签到。")
    return 0


def cmd_list(args) -> int:
    profiles = load_profiles()
    if args.json:
        # JSON 输出不暴露本机绝对路径以外的敏感字段；uid 原样输出供脚本使用（不含 Cookie/Token）
        print(json.dumps(list(profiles.values()), ensure_ascii=False, indent=2))
        return 0
    if not profiles:
        print("尚未保存任何账号。先运行: dwtool login <别名>")
        return 0
    rows = []
    for alias, p in sorted(profiles.items(), key=lambda kv: kv[1].get("created_at", 0)):
        inst = process.find_running_instance(p["user_data_dir"])
        running = f"运行中({inst['pid']})" if inst else "未运行"
        lc = p.get("last_checkin") or {}
        chk = f"{lc.get('status', '-')} {lc.get('date', '')}".strip() if lc else "未签到"
        rows.append([alias, p.get("nickname") or "-", mask_uid(p.get("uid")), running, chk, "是" if p.get("has_cookie_backup") else "否"])
    _print_table(["别名", "昵称", "UID", "状态", "最近签到", "DPAPI备份"], rows)
    return 0


def cmd_status(args) -> int:
    main_udd = process.main_user_data_dir()
    main_inst = process.find_running_instance(main_udd)
    profiles = load_profiles()
    data = {
        "main_instance": {"running": bool(main_inst), "pid": main_inst.get("pid") if main_inst else None, "user_data_dir": str(main_udd)},
        "saved_profiles": len(profiles),
        "running_profiles": [a for a, p in profiles.items() if process.find_running_instance(p["user_data_dir"])],
        "schedule": {k: v for k, v in schedule.task_status().items() if k != "detail"},
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    else:
        print(f"主客户端（系统默认 Profile）: {'运行中 pid=' + str(data['main_instance']['pid']) if main_inst else '未运行'}")
        print(f"已保存账号: {data['saved_profiles']} 个；Toolkit 实例当前运行: {', '.join(data['running_profiles']) or '无'}")
        tr_map = {"logon": "已启用（登录后联网自动执行）", "daily_time": "已启用（每日定时）"}
        tr_desc = tr_map.get(data["schedule"].get("trigger_type"), "已启用") if data["schedule"]["installed"] else "未启用"
        print(f"自动签到计划任务: {tr_desc}")
    return 0


def switch_profile(alias_or_query: str, only: bool = False) -> dict:
    profiles = load_profiles()
    key = resolve_alias(alias_or_query, profiles)
    p = profiles[key]
    info = process.launch_instance(p["user_data_dir"], headless=False, startup_timeout=35)
    port = info["port"]
    if only:
        for other_alias, other_p in profiles.items():
            if other_alias == key:
                continue
            if process.find_running_instance(other_p["user_data_dir"]):
                ok = process.graceful_stop_instance(other_p["user_data_dir"], timeout=15, force_after=False)
                print(f"  旧实例 '{other_alias}' 优雅关闭: {'成功' if ok else '未完成（可能有未保存弹窗，未强杀）'}")
    brought = cdp.bring_to_front(port, "doubaowork") or cdp.bring_to_front(port, "doubao.com")
    return {"alias": key, "pid": info["pid"], "port": port, "already_running": info.get("already_running"), "foreground": brought}


def cmd_switch(args) -> int:
    r = switch_profile(args.target, only=args.only)
    print(f"已切换到 '{r['alias']}'：{'已在运行并置前' if r['already_running'] else '已启动隔离窗口'} (pid={r['pid']}, port={r['port']})")
    return 0


def cmd_stop(args) -> int:
    profiles = load_profiles()
    if args.all:
        targets = list(profiles.values())
    elif args.target:
        key = resolve_alias(args.target, profiles)
        targets = [profiles[key]]
    else:
        raise DWTKError("请指定要停止的账号别名，或使用 --all（只停止 Toolkit 账号实例，不影响主客户端）")
    for p in targets:
        inst = process.find_running_instance(p["user_data_dir"])
        if not inst:
            print(f"  {p['alias']}: 未在运行")
            continue
        ok = process.graceful_stop_instance(p["user_data_dir"], timeout=15, force_after=args.force)
        print(f"  {p['alias']}: {'已关闭并刷盘' if ok else '优雅关闭未完成（可能存在未确认弹窗；未强杀，可加 --force）'}")
    return 0


def cmd_checkin(args) -> int:
    from .checkin import run_multi_checkin

    results = run_multi_checkin(target=args.target, visible=args.visible, scene=args.scene, do_write=not args.status_only)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print("\n=== 豆包工作多账号签到结果 ===" if not args.status_only else "\n=== 豆包工作多账号状态巡检 ===")
        icon_map = {"success": "✔", "already": "•", "ok": "✔", "need_login": "⚠", "failed": "✖", "uncertain": "⚠"}
        for r in results:
            print(f"  {icon_map.get(r['status'], '-')} {r['alias']:<12} [{r['status']}] {r['message']}")
    good = {"success", "already", "ok"}
    return 0 if all(r["status"] in good for r in results) else 2


def cmd_audit(args) -> int:
    args.status_only = True
    return cmd_checkin(args)


def cmd_remove(args) -> int:
    profiles = load_profiles()
    key = resolve_alias(args.target, profiles)
    if process.find_running_instance(profiles[key]["user_data_dir"]):
        raise DWTKError(f"账号 '{key}' 正在运行，请先 `dwtool stop {key}` 再删除。")
    if not args.yes:
        if not sys.stdin.isatty():
            raise DWTKError("非交互环境下删除账号必须显式加 -y/--yes")
        print(f"将账号 '{key}' 移入本地回收站并加入防自动复活墓碑？（可用 dwtool trash restore 恢复）")
        if input("输入 y 确认: ").strip().lower() != "y":
            print("已取消")
            return 1
    p = remove_to_trash(key)
    print(f"已移入回收站: {p.name}。Profile 目录也已完整归档，未销毁。")
    return 0


def cmd_trash(args) -> int:
    if args.trash_cmd == "list":
        rows = [[t["trash_name"], t["alias"], t["nickname"] or "-", mask_uid(t["uid"])] for t in list_trash()]
        if not rows:
            print("回收站为空。")
            return 0
        _print_table(["回收站文件名", "别名", "昵称", "UID"], rows)
        return 0
    if args.trash_cmd == "restore":
        alias = restore_from_trash(args.name)
        print(f"已恢复账号 '{alias}'（含原 Profile 目录与登录态），并已解除其墓碑。")
        return 0
    if args.trash_cmd == "purge":
        if not args.yes:
            if not sys.stdin.isatty():
                raise DWTKError("彻底销毁回收站条目必须加 -y")
            if input(f"彻底销毁 {args.name} 的 Profile 归档（不可恢复）？输入 y 确认: ").strip().lower() != "y":
                print("已取消")
                return 1
        purge_trash(args.name)
        print("已彻底销毁回收站条目。")
        return 0
    raise DWTKError("未知 trash 子命令（可用 list / restore / purge）")


def cmd_workspace(args) -> int:
    from . import workspace
    from .paths import workspace_meta_path

    profiles = load_profiles()
    if args.ws_cmd == "init":
        meta = workspace.workspace_init(shared_dir=args.dir, shared_skills_dir=args.skills_dir)
        print(f"共享工作区已初始化：项目目录={meta['shared_project_dir']}，共享 skills={meta['shared_skills_dir']}")
        print("下一步运行 `dwtool workspace apply` 将各账号的 skills 通过目录联接指向共享目录（原目录自动备份）。")
        return 0
    if args.ws_cmd == "apply":
        if args.dir or not os.path.isfile(workspace_meta_path()):
            workspace.workspace_init(shared_dir=args.dir)
        targets = [profiles[resolve_alias(args.target, profiles)]] if args.target else list(profiles.values())
        if not targets:
            raise DWTKError("账号库为空")
        for p in targets:
            r = workspace.apply_for_profile(p)
            print(f"  {r['alias']}: {'已链接到共享目录' if r['changed'] else '已是共享链接'} -> {r['target']}")
        return 0
    if args.ws_cmd == "status":
        rows = [[s["alias"], "一致" if s["consistent"] else "未链接", s["shared_project_dir"], s["link"]] for s in workspace.workspace_status(profiles)]
        _print_table(["别名", "skills共享状态", "共享项目目录", "链接位置"], rows)
        return 0
    if args.ws_cmd == "rollback":
        if args.target:
            key = resolve_alias(args.target, profiles)
            r = workspace.rollback_profile(key, profiles[key])
            print(f"  {r['alias']}: {r['message']}")
        else:
            from .paths import read_json as _rj

            meta = _rj(workspace_meta_path(), {})
            for key in list((meta.get("bindings") or {}).keys()):
                r = workspace.rollback_profile(key, profiles.get(key))
                print(f"  {r['alias']}: {r['message']}")
        return 0
    raise DWTKError("未知 workspace 子命令（可用 init / apply / status / rollback）")


def cmd_schedule(args) -> int:
    if args.schedule_cmd == "install":
        r = schedule.install_task(args.time)
        print(f"已注册 Windows 自动签到任务 '{r['task_name']}'")
        print(f"触发方式: {r['trigger']}")
        print(f"独立运行目录: {r['runtime_lib']}（不依赖项目源码目录，不弹命令行黑窗）")
        print(f"执行命令: {r['command']}")
        print(f"日志文件: {r['log']}")
        print("提醒：多账号自动访问可能受平台风控或服务条款约束；如需取消运行 dwtool schedule remove。")
        return 0
    if args.schedule_cmd == "remove":
        schedule.remove_task()
        print("已删除自动签到定时任务。")
        return 0
    if args.schedule_cmd == "run":
        if args.via_task:
            r = schedule.run_scheduled_task_now()
            print(f"已通过 Windows 任务计划触发 '{r['triggered']}'，在后台独立执行（不依赖本终端）。")
            print(f"稍后查看日志: Get-Content -Encoding UTF8 {r['log']} -Tail 20")
        else:
            return schedule.run_interactive()
        return 0
    st = schedule.task_status()
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    if not st["installed"]:
        print("自动签到计划任务: 未安装（可用 dwtool schedule install 开启）")
        return 0
    trigger_label = {"logon": "登录 Windows 时触发", "daily_time": f"每日定时（{st.get('trigger_detail') or ''}）", "boot": "系统启动时", "unknown": "未知"}.get(st.get("trigger_type"), st.get("trigger_type"))
    lib_str = str(schedule.runtime_lib_dir())
    self_contained = lib_str in (st.get("arguments") or "") or lib_str in (st.get("command") or "")
    print(f"自动签到计划任务: 已安装 ({st['task_name']})")
    print(f"触发类型: {trigger_label}，当前状态: {st.get('status') or '-'}，下次运行: {st.get('next_run') or '-'}")
    print(f"执行程序: {st.get('command')} {st.get('arguments')}".strip())
    print(f"是否使用自包含运行库: {'是（不依赖项目目录）' if self_contained else '否（指向外部脚本，建议重新运行 schedule install）'}")
    return 0


def cmd_chat(args) -> int:
    from .bridge import BridgeClient

    text = args.prompt
    if text is None or text == "-":
        text = sys.stdin.read()
    text = (text or "").strip()
    if not text:
        raise DWTKError("请提供任务内容：dwtool chat \"任务描述\"，或用管道传入（如 echo 任务 | dwtool chat -）")

    session_id = None if args.new else args.session
    bridge = BridgeClient(account=args.account, permission=args.permission, visible=args.visible, timeout=args.timeout)
    stream_mode = args.stream and not args.json

    def _on_chunk(delta: str):
        if stream_mode:
            print(delta, end="", flush=True)

    def _on_status(msg: str):
        # 进度/工具步骤/权限提示只写 stderr，保证 stdout 可干净地管道给其他 Agent
        print(f"[dwtool] {msg}", file=sys.stderr, flush=True)

    try:
        res = bridge.prompt(
            text,
            session_id=session_id,
            timeout=args.timeout,
            on_chunk=_on_chunk,
            on_status=_on_status,
        )
    except KeyboardInterrupt:
        print("\n已取消任务。", file=sys.stderr)
        return 130
    finally:
        if args.close_after:
            bridge.close(stop_instance=True)

    if args.json:
        print(json.dumps({"ok": not res["timed_out"] and res["stop_reason"] == "end_turn", **res}, ensure_ascii=False, indent=2))
    else:
        if stream_mode:
            print(flush=True)
        else:
            print(res["text"])
        print(
            f"[dwtool] 完成: account={res['account']} conversation_id={res['conversation_id'] or '-'} "
            f"耗时={res['duration_seconds']}s stopReason={res['stop_reason']}",
            file=sys.stderr,
            flush=True,
        )
    return 0 if (not res["timed_out"] and res["stop_reason"] == "end_turn") else 2


def cmd_bridge(args) -> int:
    from .bridge import bridge_status, load_session_store

    if args.bridge_cmd == "status":
        st = bridge_status(account=args.account)
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            for ins in st["instances"]:
                state = f"运行中 (pid={ins['pid']}, port={ins['port']})" if ins["running"] else "未运行"
                print(f"  {ins['account']}: {state}")
            print(f"已保存的桥接会话映射: {st['saved_bridge_sessions']} 条（停止实例用 dwtool stop <别名>）")
        return 0

    if args.bridge_cmd == "sessions":
        store = load_session_store()
        rows = []
        for sid, r in sorted(store.items(), key=lambda kv: kv[1].get("updated_at", 0), reverse=True)[: (args.limit or 30)]:
            rows.append([sid[:18] + ("…" if len(sid) > 18 else ""), r.get("account") or "-", r.get("conversation_id") or "-", (r.get("title") or "")[:24]])
        if rows:
            _print_table(["Session ID", "账号", "原生会话ID", "最近任务摘要"], rows)
        else:
            print("暂无桥接会话记录。")
        return 0

    raise DWTKError("未知 bridge 子命令")


def cmd_acp(args) -> int:
    from . import acp

    if args.print_config:
        cfg = acp.build_client_config(account=args.account, python_exe=args.python)
        out = {
            "acp_agent_server_entry": cfg,
            "zed_style_config_example": {
                "agent_servers": {
                    "doubao-work": {
                        "type": "custom",
                        "command": cfg["command"],
                        "args": cfg["args"],
                        "env": cfg["env"],
                    }
                }
            },
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    acp_argv = ["--permission", args.permission, "--timeout", str(args.timeout)]
    if args.account:
        acp_argv += ["--account", args.account]
    if args.visible:
        acp_argv.append("--visible")
    if args.keep_alive:
        acp_argv.append("--keep-alive")
    return acp.main(acp_argv)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dwtool", description=f"豆包工作多账号 Toolkit v{VERSION}（旁路隔离 Profile，不改客户端本体）")
    p.add_argument("--version", action="version", version=f"doubao-work-toolkit {VERSION}")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("doctor", help="环境与兼容性诊断")
    s.add_argument("--probe", action="store_true", help="额外做一次真实隔离 headless 实例 + CDP 探测（不碰主客户端）")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("login", help="打开隔离窗口扫码登录，成功后自动保存凭据与加密备份")
    s.add_argument("alias", help="账号别名（支持中文）")
    s.add_argument("--timeout", type=float, default=300.0, help="扫码最长等待秒数（默认 300）")
    s.add_argument("--close", action="store_true", help="录入成功后自动关闭该登录实例")
    s.add_argument("--allow-tombstone", action="store_true", help="允许重新录入此前被 remove 的同一 uid")

    s = sub.add_parser("list", aliases=["ls"], help="查看已保存账号")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("status", help="查看主客户端、Toolkit 实例与计划任务状态")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("switch", aliases=["open"], help="秒切/打开指定账号（免重登；默认不关其他实例）")
    s.add_argument("target", help="账号别名或 UID")
    s.add_argument("--only", action="store_true", help="切换到该账号前优雅关闭其他 Toolkit 实例（绝不强杀，不碰主实例）")

    s = sub.add_parser("stop", help="优雅关闭 Toolkit 账号实例并刷盘")
    s.add_argument("target", nargs="?", help="账号别名")
    s.add_argument("--all", action="store_true", help="关闭所有 Toolkit 账号实例（不影响主客户端）")
    s.add_argument("--force", action="store_true", help="超时后对 Toolkit 自有 Profile 进程兜底结束（可能有未保存弹窗丢失风险）")

    s = sub.add_parser("checkin", help="执行多账号签到（默认 headless 后台执行，未启用定时任务）")
    s.add_argument("target", nargs="?", help="只给某个账号签到（默认全部已保存账号）")
    s.add_argument("--visible", action="store_true", help="使用可见窗口执行而非 headless")
    s.add_argument("--scene", default=None, help="可选 campaignGroupCode（默认从落地页状态自动识别）")
    s.add_argument("--status-only", action="store_true", help="只查询状态与签到动作预检，不发送领取")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("audit", help="只读健康巡检（会话有效性 + 签到状态查询，不做领取）")
    s.add_argument("target", nargs="?", help="只巡检某个账号")
    s.add_argument("--visible", action="store_true")
    s.add_argument("--scene", default=None)
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("remove", help="将账号移入回收站并加入墓碑（Profile 归档可恢复）")
    s.add_argument("target")
    s.add_argument("-y", "--yes", action="store_true")

    s = sub.add_parser("trash", help="回收站管理：list / restore / purge")
    tsub = s.add_subparsers(dest="trash_cmd", required=True)
    tsub.add_parser("list")
    sp2 = tsub.add_parser("restore")
    sp2.add_argument("name", help="list 中显示的回收站文件名")
    sp2 = tsub.add_parser("purge")
    sp2.add_argument("name")
    sp2.add_argument("-y", "--yes", action="store_true")

    s = sub.add_parser("workspace", help="工作区一致性：共享目录/skills 链接与回滚")
    wsub = s.add_subparsers(dest="ws_cmd", required=True)
    sp2 = wsub.add_parser("init")
    sp2.add_argument("--dir", default=None, help="共享工作区根目录（其下 skills 子目录用于共享）")
    sp2.add_argument("--skills-dir", default=None)
    sp2 = wsub.add_parser("apply")
    sp2.add_argument("target", nargs="?", help="只应用到某个账号（默认全部）")
    sp2.add_argument("--dir", default=None, help="临时指定共享目录（不覆盖已初始化配置的默认目标）")
    wsub.add_parser("status")
    sp2 = wsub.add_parser("rollback")
    sp2.add_argument("target", nargs="?")

    s = sub.add_parser("schedule", help="自动签到计划任务（默认登录后联网自动执行；显式 install 才注册）")
    ssub = s.add_subparsers(dest="schedule_cmd", required=True)
    sp2 = ssub.add_parser("install", help="安装自动签到计划任务（默认登录+联网模式；--time 可切固定时间）")
    sp2.add_argument("--time", default=None, help="可选：每日固定时间 HH:MM；不填则使用“用户登录后等联网自动执行”")
    ssub.add_parser("remove", help="删除自动签到计划任务")
    sp_st = ssub.add_parser("status", help="查看计划任务触发方式、执行命令与状态")
    sp_st.add_argument("--json", action="store_true")
    sp_run = ssub.add_parser("run", help="立即执行一次自动签到（默认前台可见；--via-task 走任务计划后台触发）")
    sp_run.add_argument("--via-task", action="store_true", help="通过 schtasks /Run 后台触发已安装的计划任务")

    s = sub.add_parser("chat", aliases=["ask"], help="直接调用豆包工作原生 Agent 执行任务（支持本地工具/电脑操作，非网页版聊天）")
    s.add_argument("prompt", nargs="?", help="任务指令；省略或传 - 则从标准输入读取")
    s.add_argument("--account", "-a", default=None, help="指定已保存账号别名（默认主号或唯一账号）")
    s.add_argument("--session", "--session-id", dest="session", default=None, help="续聊会话：可传桥接 Session ID 或原生数字 conversation_id")
    s.add_argument("--new", action="store_true", help="忽略 --session 关联的历史，强制新建工作任务")
    s.add_argument("--timeout", type=float, default=300.0, help="任务最长等待秒数（默认 300）")
    s.add_argument("--permission", choices=["allow", "deny", "manual"], default="allow", help="工具权限确认策略：allow 自动点允许本次/允许（默认），deny 自动拒绝，manual 不处理")
    s.add_argument("--visible", action="store_true", help="使用可见窗口执行（默认 headless 无头后台运行）")
    s.add_argument("--stream", action="store_true", help="流式输出回复文本到 stdout（默认一次性输出最终结果）")
    s.add_argument("--json", action="store_true", help="以 JSON 输出完整结果（含 conversation_id、耗时、步骤等）")
    s.add_argument("--close-after", action="store_true", help="本次任务完成后关闭由本次启动的豆包工作后台实例")

    s = sub.add_parser("bridge", help="原生任务桥状态与历史会话映射查询")
    bsub = s.add_subparsers(dest="bridge_cmd", required=True)
    bst = bsub.add_parser("status", help="查看账号实例运行状态与桥接会话数量")
    bst.add_argument("--account", "-a", default=None)
    bst.add_argument("--json", action="store_true")
    bsess = bsub.add_parser("sessions", help="查看已保存的 Session ID 与豆包工作原生会话映射")
    bsess.add_argument("--limit", type=int, default=30)

    s = sub.add_parser("acp", help="以标准 ACP (Agent Client Protocol) stdio 服务运行，供其他 Agent 调用")
    s.add_argument("--account", "-a", default=None, help="固定使用的已保存账号别名（也可在 session/new 的 _meta.account 指定）")
    s.add_argument("--permission", choices=["allow", "deny", "manual"], default="allow")
    s.add_argument("--timeout", type=float, default=600.0, help="单次任务最长执行秒数（默认 600）")
    s.add_argument("--visible", action="store_true", help="使用可见窗口而非 headless")
    s.add_argument("--keep-alive", action="store_true", help="ACP 服务退出时不关闭它拉起的后台豆包工作实例")
    s.add_argument("--print-config", action="store_true", help="打印外部 ACP 客户端的配置 JSON 后退出（不启动服务）")
    s.add_argument("--python", default=None, help="配合 --print-config：指定配置里使用的 Python 解释器路径")

    sub.add_parser("tool", help="中文交互式控制台（菜单式操作）")
    return p


def main(argv=None):
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")

    argv = list(sys.argv[1:] if argv is None else argv)
    # 支持 `dwtool <已保存别名>` 快捷切换
    known = {
        "doctor", "login", "list", "ls", "status", "switch", "open", "stop", "checkin", "audit",
        "remove", "trash", "workspace", "schedule", "chat", "ask", "bridge", "acp", "tool",
        "-h", "--help", "-v", "--version",
    }
    if argv and argv[0] not in known and not argv[0].startswith("-"):
        try:
            resolve_alias(argv[0])
            argv = ["switch", argv[0]] + argv[1:]
        except DWTKError:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0

    handlers = {
        "doctor": cmd_doctor,
        "login": cmd_login,
        "list": cmd_list,
        "ls": cmd_list,
        "status": cmd_status,
        "switch": cmd_switch,
        "open": cmd_switch,
        "stop": cmd_stop,
        "checkin": cmd_checkin,
        "audit": cmd_audit,
        "remove": cmd_remove,
        "trash": cmd_trash,
        "workspace": cmd_workspace,
        "schedule": cmd_schedule,
        "chat": cmd_chat,
        "ask": cmd_chat,
        "bridge": cmd_bridge,
        "acp": cmd_acp,
    }
    if args.cmd == "tool":
        from .tool import run_console

        return run_console()
    fn = handlers.get(args.cmd)
    if not fn:
        parser.print_help()
        return 1
    try:
        rc = fn(args)
    except DWTKError as e:
        print(f"[错误] {e}", file=sys.stderr)
        rc = 1
    except KeyboardInterrupt:
        print("\n已取消操作。", file=sys.stderr)
        rc = 130
    return rc if rc is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
