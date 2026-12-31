# -*- coding: utf-8 -*-
"""dwtool / dw-* 统一命令行入口。

外部 Agent 可通过以下任一方式调用豆包工作本体（非网页版聊天）：
1. 单次/多轮 CLI：`dwtool chat "任务" --json`（别名 `run`/`exec`/`ask` 或 `dw-chat`）
2. 统一工具清单与调用：`dwtool tools --json` / `dwtool tools call chat --args '{...}'`
3. 标准 ACP stdio 服务：`dwtool acp`（或 `dw-acp`，`--print-config` 输出客户端配置）
"""

import argparse
import json
import os
import sys
import unicodedata

from . import VERSION, catalog, cdp, process, schedule
from .paths import CLIArgumentParser, DWTKError, ensure_home, mask_uid, read_json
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


def _subparsers_action(parser):
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def _mutex_map(parser) -> dict:
    """从 argparse 互斥组构建 action -> 同组其他选项 flag 列表 的映射（J-103，供 manifest 如实披露）。"""
    out = {}
    for grp in parser._mutually_exclusive_groups:
        acts = list(grp._group_actions)
        for a in acts:
            others = []
            for o in acts:
                if o is a:
                    continue
                others.extend(o.option_strings or [o.dest])
            cur = out.setdefault(id(a), [])
            for flag in others:
                if flag not in cur:
                    cur.append(flag)
    return out


def _action_param_schema(act: argparse.Action, mutex_with=None) -> dict:
    if isinstance(act, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
        ptype = "boolean"
    elif act.type is int:
        ptype = "integer"
    elif act.type is float:
        ptype = "number"
    else:
        ptype = "string"
    opt = next((o for o in act.option_strings if o.startswith("--")), None)
    if not opt and act.option_strings:
        opt = act.option_strings[0]
    default = act.default if isinstance(act.default, (str, int, float, bool, type(None))) else None
    return {
        "name": act.dest,
        "flag": opt,
        "positional": not bool(act.option_strings),
        "type": ptype,
        "required": bool(act.required or (not act.option_strings and act.nargs != "?")),
        "default": default,
        "choices": list(act.choices) if act.choices else None,
        "help": act.help or "",
        "mutex_with": list(mutex_with or []),
    }


def _build_tools_manifest() -> list:
    """从 argparse 实时解析器生成工具与参数 Schema 清单（含子命令参数详情，供 tools --json 与 help --json 共用）。"""
    parser = build_parser()
    sub_action = _subparsers_action(parser)
    manifest = []
    for spec in catalog.COMMAND_SPECS:
        subp = sub_action.choices[spec["name"]]
        top_mutex = _mutex_map(subp)
        params = []
        subcommands = []
        subcommands_detail = []
        subcommand_dest = None
        for act in subp._actions:
            if isinstance(act, argparse._HelpAction):
                continue
            if isinstance(act, argparse._SubParsersAction):
                subcommand_dest = act.dest
                seen_canon = set()
                for sname in sorted(set(act.choices.keys())):
                    child = act.choices[sname]
                    canon_sname = child.prog.split()[-1]
                    if canon_sname in seen_canon:
                        continue
                    seen_canon.add(canon_sname)
                    subcommands.append(canon_sname)
                    child_mutex = _mutex_map(child)
                    subcommands_detail.append(
                        {
                            "name": canon_sname,
                            "help": child.description or "",
                            "parameters": [
                                _action_param_schema(ca, child_mutex.get(id(ca)))
                                for ca in child._actions
                                if not isinstance(ca, (argparse._HelpAction, argparse._SubParsersAction))
                            ],
                        }
                    )
                subcommands.sort()
                continue
            params.append(_action_param_schema(act, top_mutex.get(id(act))))
        item = {
            "name": spec["name"],
            "shim": spec["shims"][0],
            "shims": list(spec["shims"]),
            "aliases": list(spec.get("aliases") or []),
            "category": spec["category"],
            "summary": spec["summary"],
            "interactive": bool(spec["interactive"]),
            "long_running": bool(spec["long_running"]),
            "callable_via_tools_call": catalog.is_tools_callable(spec),
            "parameters": params,
            "subcommands": subcommands,
            "examples": list(spec.get("examples") or []),
        }
        if subcommand_dest:
            item["subcommand_parameter"] = "subcommand"
            item["subcommand_dest"] = subcommand_dest
            item["subcommands_detail"] = subcommands_detail
        manifest.append(item)
    return manifest


def _scope_action_map(p: argparse.ArgumentParser):
    by_key = {}
    positionals = []
    for act in p._actions:
        if isinstance(act, (argparse._HelpAction, argparse._SubParsersAction)):
            continue
        by_key[act.dest] = act
        by_key[act.dest.replace("_", "-")] = act
        for opt in act.option_strings:
            by_key[opt.lstrip("-")] = act
            by_key[opt] = act
        if not act.option_strings:
            positionals.append(act)
    return by_key, positionals


def _as_bool(val) -> bool:
    if isinstance(val, str):
        return val.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(val)


def _scope_to_tokens(p: argparse.ArgumentParser, remaining: dict) -> list:
    """把作用域 parser 的参数键值转换为位置参数在前、选项参数按定义顺序在后的 token 列表（原地消费 remaining）。"""
    by_key, positionals = _scope_action_map(p)
    matched = {}
    for k in list(remaining.keys()):
        act = by_key.get(k)
        if act is not None:
            matched[act.dest] = remaining.pop(k)
    pos_args = []
    for act in positionals:
        if act.dest in matched and matched[act.dest] is not None:
            val = matched[act.dest]
            if isinstance(val, list):
                pos_args.extend(str(x) for x in val)
            else:
                pos_args.append(str(val))
    opt_args = []
    for act in p._actions:
        if isinstance(act, (argparse._HelpAction, argparse._SubParsersAction)) or not act.option_strings or act.dest not in matched:
            continue
        val = matched[act.dest]
        opt = next((o for o in act.option_strings if o.startswith("--")), act.option_strings[0])
        if isinstance(act, argparse._StoreTrueAction):
            if _as_bool(val):
                opt_args.append(opt)
        elif isinstance(act, argparse._StoreFalseAction):
            if not _as_bool(val):
                opt_args.append(opt)
        elif val is not None:
            items = val if isinstance(val, list) else [val]
            for item in items:
                sval = str(item)
                # 选项值若以 '-' 开头（如 --xxx 或 -m），用 --opt=value 连接防止被 argparse 误判为新选项
                if sval.startswith("-") and len(sval) > 1 and not sval.isdigit():
                    opt_args.append(f"{opt}={sval}")
                else:
                    opt_args.extend([opt, sval])
    # 位置参数若以 '-' 开头，需先给选项、再用 '--' 结束选项解析并放位置参数，避免被当作选项或触发 --help（P-109）
    if any(len(t) > 1 and t.startswith("-") for t in pos_args):
        return opt_args + ["--"] + pos_args
    return pos_args + opt_args


def tool_args_to_argv(tool_name: str, arg_dict: dict) -> list:
    """纯转换：把 JSON 参数字典转换为子命令 CLI argv（支持带子命令的工具，转换后用真实 parser 预校验）。"""
    import contextlib
    import io

    if not isinstance(arg_dict, dict):
        raise DWTKError("tools call 的 --args 必须是 JSON 对象（如 '{\"text\":\"你好\"}'）")
    parser = build_parser()
    sub_action = _subparsers_action(parser)
    cn = catalog.canonical_name(tool_name)
    if cn not in sub_action.choices or cn not in [s["name"] for s in catalog.COMMAND_SPECS]:
        raise DWTKError(f"未知工具/命令: {tool_name}")
    subp = sub_action.choices[cn]
    remaining = dict(arg_dict)
    if cn == "chat" and "text" in remaining and "prompt" not in remaining:
        remaining["prompt"] = remaining.pop("text")

    top_tokens = _scope_to_tokens(subp, remaining)
    child_tokens = []
    sp_acts = [a for a in subp._actions if isinstance(a, argparse._SubParsersAction)]
    if sp_acts:
        sp_act = sp_acts[0]
        canonical_sub_names = sorted(set(c.prog.split()[-1] for c in sp_act.choices.values()))
        v_generic = remaining.pop("subcommand", None)
        v_dest = remaining.pop(sp_act.dest, None)
        if v_generic is not None and v_dest is not None and v_generic != v_dest:
            raise DWTKError(f"参数冲突: 'subcommand'={v_generic!r} 与 '{sp_act.dest}'={v_dest!r} 不一致")
        sub_name = v_generic if v_generic is not None else v_dest
        if not sub_name:
            raise DWTKError(f"命令 '{cn}' 需要指定子命令：传参数 'subcommand'（可选: {', '.join(canonical_sub_names)}）")
        sub_name = str(sub_name)
        if sub_name not in sp_act.choices or sub_name not in canonical_sub_names:
            mapped = sp_act.choices.get(sub_name)
            if mapped is not None:
                sub_name = mapped.prog.split()[-1]
            else:
                raise DWTKError(f"命令 '{cn}' 不支持子命令 '{sub_name}'（可选: {', '.join(canonical_sub_names)}）")
        child_p = sp_act.choices[sub_name]
        child_tokens = [sub_name] + _scope_to_tokens(child_p, remaining)

    if remaining:
        keys = "、".join(sorted(str(k) for k in remaining.keys()))
        raise DWTKError(f"命令 '{cn}' 不支持参数: {keys}（可运行 dwtool help {cn} 查看参数名与子命令参数）")

    out = [cn] + top_tokens + child_tokens
    err_buf = io.StringIO()
    help_guard_buf = io.StringIO()
    try:
        # 同时重定向 stdout/stderr：预校验绝不把 usage / 帮助文本泄漏给调用方（P-109）
        with contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(help_guard_buf):
            parser.parse_args(list(out))
    except DWTKError as e:
        raise DWTKError(f"命令 '{cn}' 参数缺失或不合法：{e}") from None
    except SystemExit as e:
        lines = [
            ln.strip()
            for ln in (err_buf.getvalue() + "\n" + help_guard_buf.getvalue()).splitlines()
            if ln.strip()
        ]
        detail = lines[-1] if lines else f"argparse 退出码 {e.code}"
        raise DWTKError(f"命令 '{cn}' 参数缺失或不合法：{detail}") from None
    return out


# ---------- 各子命令实现 ----------

def cmd_doctor(args) -> int:
    from .doctor import run_doctor

    rep = run_doctor(probe=args.probe)
    if args.inspect_logs:
        from .cleanup import inspect_runtime_hygiene

        rep["hygiene"] = inspect_runtime_hygiene()
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"Doubao Work Toolkit doctor (v{rep['version']}) — Toolkit Home: {rep['home']}")
        for c in rep["checks"]:
            tag = "[OK]" if c["ok"] else ("[FAIL]" if c["critical"] else "[WARN]")
            print(f"  {tag:7s} {c['name']:<24} {c['detail']}")
        print(f"\n总体关键项: {'通过' if rep['ok'] else '未通过（请查看 [FAIL] 项）'}")
        if args.inspect_logs:
            h = rep["hygiene"]
            print("\n=== 日志与临时文件取证 (--inspect-logs) ===")
            print(f"logs/ 文件数: {h['logs']['files']}，总体积: {h['logs']['total_mb']} MB；超大日志(≥50MB): {len(h['logs']['large_logs'])} 个")
            for lg in h["logs"]["large_logs"]:
                print(f"  [WARN] 超大日志: {lg['path']} ({lg['size_mb']} MB)")
            print(f"tmp/ 条目: {h['tmp']['entries']}（总体积 {h['tmp']['total_mb']} MB），超过 24h 未使用的陈旧项: {len(h['tmp']['stale_items_over_24h'])} 个")
            print(f"锁文件: {', '.join(h['vault_lock_files']) or '无'}")
            if h["recent_checkin_log_errors"]:
                print("签到日志近期错误行（最后 8 条）:")
                for ln in h["recent_checkin_log_errors"]:
                    print(f"  {ln[:160]}")
            else:
                print("签到日志近期未见错误关键字。")
            print("如需清理陈旧临时目录与旧日志，可运行: dwtool cleanup --dry-run")
    return 0 if rep["ok"] else 1


def cmd_cleanup(args) -> int:
    from .cleanup import cleanup_toolkit_home

    r = cleanup_toolkit_home(dry_run=args.dry_run, days=args.days, max_age_hours=args.max_age_hours)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0
    print(("=== 清理预览（未实际删除） ===" if args.dry_run else "=== 清理结果 ==="))
    print(f"范围: {r['home']}（仅 Toolkit 自有目录）")
    print(f"将清理/已清理: {r['removed_count']} 项" + (f"，释放 {r['freed_mb']} MB" if not args.dry_run else f"（预计 {r['freed_mb']} MB）"))
    for item in r["removed"][:20]:
        print(f"  - {item['path']}  ({item['reason']})")
    if len(r["removed"]) > 20:
        print(f"  ... 其余 {len(r['removed']) - 20} 项省略（可加 --json 查看完整列表）")
    for s in r["skipped"]:
        print(f"  [跳过] {s['path']}: {s['reason']}")
    if args.dry_run:
        print("确认无误后执行: dwtool cleanup（不带 --dry-run）")
    return 0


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
    trash_count = len(list_trash())
    data = {
        "main_instance": {"running": bool(main_inst), "pid": main_inst.get("pid") if main_inst else None, "user_data_dir": str(main_udd)},
        "saved_profiles": len(profiles),
        "running_profiles": [a for a, p in profiles.items() if process.find_running_instance(p["user_data_dir"])],
        "trash_count": trash_count,
        "schedule": {k: v for k, v in schedule.task_status().items() if k != "detail"},
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    else:
        print(f"主客户端（系统默认 Profile）: {'运行中 pid=' + str(data['main_instance']['pid']) if main_inst else '未运行'}")
        print(f"已保存账号: {data['saved_profiles']} 个；Toolkit 实例当前运行: {', '.join(data['running_profiles']) or '无'}；回收站: {trash_count} 条")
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
    target = args.target
    if not target:
        profiles = load_profiles()
        if not profiles:
            raise DWTKError("尚未保存任何账号。先运行: dwtool login <别名>")
        keys = sorted(profiles.keys(), key=lambda k: profiles[k].get("created_at", 0))
        if not sys.stdin.isatty():
            cmd_list(argparse.Namespace(json=False))
            raise DWTKError("非交互终端请显式指定别名：dw-switch <别名>")
        print("\n请选择要切换的账号：")
        for idx, k in enumerate(keys, 1):
            print(f"  [{idx}] {k}  ({profiles[k].get('nickname') or '-'})")
        print("  [0] 取消")
        choice = input("请输入编号: ").strip()
        if choice in ("0", "q", ""):
            return 0
        if choice.isdigit() and 1 <= int(choice) <= len(keys):
            target = keys[int(choice) - 1]
        else:
            target = choice
    r = switch_profile(target, only=args.only)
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
    results = []
    all_ok = True
    for p in targets:
        inst = process.find_running_instance(p["user_data_dir"])
        if not inst:
            results.append({"alias": p["alias"], "ok": True, "running": False, "message": "未在运行"})
            if not getattr(args, "json", False):
                print(f"  {p['alias']}: 未在运行")
            continue
        ok = bool(process.graceful_stop_instance(p["user_data_dir"], timeout=15, force_after=args.force))
        all_ok = all_ok and ok
        msg = "已关闭并刷盘" if ok else "优雅关闭未完成（可能存在未确认弹窗；未强杀，可加 --force）"
        results.append({"alias": p["alias"], "ok": ok, "running": not ok, "message": msg})
        if not getattr(args, "json", False):
            print(f"  {p['alias']}: {msg}")
    if getattr(args, "json", False):
        print(json.dumps({"ok": all_ok, "results": results}, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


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
    return 0 if all(r["status"] in good for r in results) else 1


def cmd_audit(args) -> int:
    args.status_only = True
    return cmd_checkin(args)


def cmd_remove(args) -> int:
    # 兼容 wb-remove 风格的回收站快捷参数
    if args.list_trash:
        return cmd_trash(argparse.Namespace(trash_cmd="list"))
    if args.restore:
        return cmd_trash(argparse.Namespace(trash_cmd="restore", name=args.restore))
    if args.purge:
        return cmd_trash(argparse.Namespace(trash_cmd="purge", name=args.purge, yes=args.yes))
    if args.empty_trash:
        items = list_trash()
        if not items:
            print("回收站已为空。")
            return 0
        if not args.yes:
            if not sys.stdin.isatty():
                raise DWTKError("清空回收站必须加 -y/--yes")
            if input(f"将彻底销毁回收站全部 {len(items)} 条归档（不可恢复）？输入 y 确认: ").strip().lower() != "y":
                print("已取消")
                return 1
        for t in items:
            purge_trash(t["trash_name"])
        print(f"已清空回收站（彻底销毁 {len(items)} 条）。")
        return 0

    if not args.target:
        raise DWTKError("请指定要删除的账号别名，或使用 --list-trash 查看回收站")
    profiles = load_profiles()
    key = resolve_alias(args.target, profiles)
    if process.find_running_instance(profiles[key]["user_data_dir"]):
        raise DWTKError(f"账号 '{key}' 正在运行，请先 `dwtool stop {key}` 再删除。")
    if not args.yes and not args.force:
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
            meta = read_json(workspace_meta_path(), {})

            for key in list((meta.get("bindings") or {}).keys()):
                r = workspace.rollback_profile(key, profiles.get(key))
                print(f"  {r['alias']}: {r['message']}")
        return 0
    raise DWTKError("未知 workspace 子命令（可用 init / apply / status / rollback）")


def cmd_schedule(args) -> int:
    if args.schedule_cmd == "install":
        r = schedule.install_task(args.time)
        if r.get("trigger_kind") == "startup_vbs_fallback":
            print(f"已启用自动签到兜底触发器 '{r['task_name']}'（登录启动文件夹模式）")
        else:
            print(f"已注册 Windows 自动签到任务 '{r['task_name']}'")
        if r.get("warning"):
            print(f"提示: {r['warning']}")
        print(f"触发方式: {r['trigger']}")
        print(f"独立运行目录: {r['runtime_lib']}（不依赖项目源码目录，不弹命令行黑窗）")
        print(f"执行命令: {r['command']} {r.get('arguments') or ''}".strip())
        print(f"日志文件: {r['log']}")
        print("提醒：多账号自动访问可能受平台风控或服务条款约束；如需取消运行 dwtool schedule remove。")
        return 0
    if args.schedule_cmd == "remove":
        schedule.remove_task()
        print("已删除自动签到定时任务及登录启动项兜底（若原本不存在则视为已完成）。")
        return 0
    if args.schedule_cmd == "run":
        if args.via_task:
            r = schedule.run_scheduled_task_now()
            if r.get("mode") == "inline_fallback":
                print("当前自动签到处于登录启动项（VBS）兜底模式，Windows 计划任务未在册；已直接执行一次前台签到。")
                print(f"日志文件: {r['log']}")
                return int(r.get("exit_code", 0))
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
    if st.get("trigger_kind") == "startup_vbs_fallback":
        trigger_label = "登录 Windows 时（启动文件夹兜底）"
    else:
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

    as_json = bool(args.json or getattr(args, "output_format", None) == "json")
    session_id = None if args.new else args.session
    bridge = BridgeClient(account=args.account, permission=args.permission, visible=args.visible, timeout=args.timeout)
    stream_mode = args.stream and not as_json and not getattr(args, "print_mode", False)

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
            cwd=getattr(args, "cwd", None),
            on_chunk=_on_chunk,
            on_status=_on_status,
        )
    except KeyboardInterrupt:
        print("\n已取消任务。", file=sys.stderr)
        return 130
    finally:
        if args.close_after:
            bridge.close(stop_instance=True)

    if as_json:
        print(json.dumps({"ok": not res["timed_out"] and res["stop_reason"] == "end_turn", **res}, ensure_ascii=False, indent=2))
    else:
        if stream_mode:
            print(flush=True)
        else:
            print(res["text"])
        print(
            f"[dwtool] 完成: account={res['account']} session_id={res.get('session_id') or '-'} conversation_id={res['conversation_id'] or '-'} "
            f"耗时={res['duration_seconds']}s stopReason={res['stop_reason']}",
            file=sys.stderr,
            flush=True,
        )
    ok = not res["timed_out"] and res["stop_reason"] == "end_turn"
    if ok:
        return 0
    return 2 if (res.get("timed_out") or res.get("stop_reason") == "cancelled") else 1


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
        sorted_items = sorted(store.items(), key=lambda kv: kv[1].get("updated_at", 0), reverse=True)[: (args.limit or 30)]
        if args.json:
            out = [{"session_id": sid, **r} for sid, r in sorted_items]
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        rows = []
        for sid, r in sorted_items:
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


def cmd_help(args) -> int:
    if args.topic:
        parser = build_parser()
        sub_action = _subparsers_action(parser)
        cn = catalog.canonical_name(args.topic)
        if cn not in sub_action.choices:
            raise DWTKError(f"未知命令: {args.topic}（运行 dw-help 查看全部命令）")
        try:
            parser.parse_args([cn, "--help"])
        except SystemExit as e:
            return int(e.code or 0)
        return 0

    manifest = _build_tools_manifest()
    if args.json:
        print(json.dumps({"version": VERSION, "commands": manifest}, ensure_ascii=False, indent=2))
        return 0

    print(f"豆包工作 Toolkit v{VERSION} — 统一命令与 dw-* 快捷命令总览")
    print(f"启动器目录: {ensure_home() / 'bin'}（含 dwtool.cmd、dw.cmd 与全部 dw-*.cmd）")
    for cat_key, cat_title in catalog.CATEGORIES:
        print(f"\n【{cat_title}】")
        for m in manifest:
            if m["category"] != cat_key:
                continue
            alias_str = f"（别名: {', '.join(m['aliases'])}）" if m["aliases"] else ""
            print(f"  {m['shim']:<14} {('dwtool ' + m['name']):<22} {m['summary']}{alias_str}")

    print("\n【外部 Agent 指挥豆包工作干活（非网页版）—— 三种标准方式】")
    print('  1. 单次/多轮 CLI:  dw-chat "任务内容" --json    |  多轮追问加 --session <返回的 session_id>')
    print('  2. 工具统一调用:   dw-tools --json 查看参数 Schema；')
    print('                    dwtool tools call chat --args \'{"text":"查询时间","json":true}\'')
    print("  3. ACP 协议接入:   dw-acp --print-config 查看配置；dw-acp --account 主号 启动 stdio 服务")
    print("\n查看指定子命令详细参数: dwtool help <子命令>（例如 dwtool help chat 或 dw-help chat）")
    return 0


def _print_skills_result(parsed: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return
    print(f"\n=== 账号 '{parsed['account']}' 可用原生技能 ({parsed['count']} 个) ===")
    rows = [[s["name"], s["display_name"], s["description"][:40]] for s in parsed["skills"]]
    if rows:
        _print_table(["技能标识 name", "显示名称", "用途说明"], rows)
    if parsed.get("suggested"):
        print("推荐/最近使用: " + ", ".join(parsed["suggested"]))


def cmd_skills(args) -> int:
    from .insights import query_skills
    from .vault import load_profiles as _lp

    acct = args.account or args.target
    if args.all:
        profiles = _lp()
        all_res = [query_skills(account=k, visible=args.visible) for k in sorted(profiles.keys())]
        if args.json:
            print(json.dumps(all_res, ensure_ascii=False, indent=2))
        else:
            for item in all_res:
                _print_skills_result(item, False)
        return 0
    parsed = query_skills(account=acct, visible=args.visible)
    _print_skills_result(parsed, args.json)
    return 0


def _print_models_result(parsed: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return
    print(f"\n=== 账号 '{parsed['account']}' 可用模型 ({parsed['count']} 个) ===")
    modes = ", ".join(f"{m['name']}({m['mode_id']})" for m in parsed.get("modes") or [] if m.get("name"))
    print(f"模式: {modes}")
    rows = [
        [
            m["name"],
            m["model_item_key"],
            str(m["context_window"] // 1000) + "K" if m.get("context_window") else "-",
            ",".join(m.get("conversation_modes") or []),
        ]
        for m in parsed["models"]
    ]
    _print_table(["模型名称", "model_item_key", "上下文窗口", "适用模式"], rows)


def cmd_models(args) -> int:
    from .insights import query_models
    from .vault import load_profiles as _lp

    acct = args.account or args.target
    if args.all:
        profiles = _lp()
        all_res = [query_models(account=k, visible=args.visible) for k in sorted(profiles.keys())]
        if args.json:
            print(json.dumps(all_res, ensure_ascii=False, indent=2))
        else:
            for item in all_res:
                _print_models_result(item, False)
        return 0
    parsed = query_models(account=acct, visible=args.visible)
    _print_models_result(parsed, args.json)
    return 0


def cmd_usage(args) -> int:
    from .insights import query_usage

    acct = args.account or args.target
    rep = query_usage(
        account=acct,
        visible=args.visible,
        local_only=args.local,
        days=args.days,
        records=args.records,
        record_type=args.record_type,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        if rep.get("local_only"):
            return 0
        return 0 if all(a.get("ok") for a in rep.get("accounts") or []) else 1
    lb = rep["local_bridge_tasks"]
    print("=== 本地桥接任务用量统计 ===")
    print(f"今日任务: {lb['tasks_today']} 次；近 {lb['window_days']} 天任务: {lb['tasks_in_window']} 次（正常完成 {lb['completed_end_turn']}，超时 {lb['timed_out']}）")
    print(f"平均耗时: {lb['avg_duration_seconds'] if lb['avg_duration_seconds'] is not None else '-'} 秒；已保存会话映射: {lb['session_mappings_saved']} 条")
    if lb["by_account"]:
        print("按账号分布: " + ", ".join(f"{k}={v}" for k, v in lb["by_account"].items()))
    if rep.get("local_only"):
        return 0

    def _bar(pct_str: str) -> str:
        try:
            val = float(str(pct_str).replace("<", "").replace("%", "").strip())
        except (TypeError, ValueError):
            return "[" + "?" * 10 + "]"
        filled = max(0, min(10, round(val / 10)))
        return "[" + "#" * filled + "-" * (10 - filled) + "]"

    print("\n=== 账号额度与消耗（官方签名接口实时查询） ===")
    for acc in rep["accounts"]:
        if not acc.get("ok"):
            print(f"  [WARN] {acc['account']}: 查询失败（{acc.get('error', '未知原因')}）")
            continue
        sub = acc.get("subscription") or {}
        cs = acc.get("consumption_summary") or {}
        used_tot = cs.get("pool_used_amount")
        pool_tot = cs.get("pool_total_amount")
        summary_part = f"额度池合计已消耗 {used_tot} / {pool_tot}" if pool_tot is not None else ""
        print(f"  {acc['account']}: 当前剩余额度={acc.get('quota_remaining_amount')} | 订阅={sub.get('product_name') or '-'}({sub.get('short_name') or '-'})")
        if summary_part:
            print(f"      {summary_part}（含各额度池，具体扣减池见下）")
        for b in acc.get("quota_usage_breakdown") or []:
            pdisp = b.get("percent_display") or f"{b.get('used_percent')}%"
            print(
                f"      [{b.get('title') or b.get('category')}] 已用 {b.get('used_amount')} / 总量 {b.get('total_amount')}"
                f"（剩余约 {b.get('remaining_amount')}，{pdisp}） {_bar(pdisp)}"
            )
        for w in cs.get("windows") or []:
            pdisp = w.get("percent_display") or "-"
            end_txt = f"，窗口截止 {w['end_time']}" if w.get("end_time") else ""
            print(
                f"      [窗口·{w.get('group_name') or '活动额度'}] 已用 {w.get('used_amount')} / 总量 {w.get('used_amount') if w.get('total_amount') is None else w.get('total_amount')}"
                f"（{pdisp}）{_bar(pdisp)}{end_txt}"
            )
        rc = acc.get("reset_cards")
        if rc and rc.get("available_count"):
            print(f"      可用额度重置卡: {rc.get('available_count')} 张")

        qbd = acc.get("quota_balance_detail")
        if qbd and qbd.get("ok") and qbd.get("batches"):
            print(f"      --- 各批次额度消耗与有效期（共 {qbd.get('batch_count')} 笔，剩余合计 {qbd.get('total_remaining_amount')}） ---")
            for idx, b in enumerate(qbd["batches"][: max(args.records, 1) if args.records else 10], 1):
                pdisp = b.get("percent_display") or "-"
                exp = f"有效期至 {b['end_time']}" if b.get("end_time") else "长期/按订阅周期"
                print(
                    f"          {idx:2d}. {b.get('display_name') or b.get('group_title') or '额度批次'}: "
                    f"已用 {b.get('used_amount')} / {b.get('total_amount')}，剩 {b.get('remaining_amount')}（{pdisp}）{_bar(pdisp)} | {exp}"
                )

        ir = acc.get("incentive_quota_records")
        if ir is not None and args.records != 0:
            print(f"      --- 赠送额度发放/入账记录（最近 {ir.get('count') or 0} 条，含每日签到等） ---")
            if not ir.get("ok"):
                print(f"          （发放记录暂未返回：{ir.get('error')}）")
            elif ir.get("records"):
                for idx, rec in enumerate(ir["records"], 1):
                    amt = rec.get("amount_value", rec.get("amount", "-"))
                    unit = rec.get("unit") or ""
                    tname = rec.get("task_name") or rec.get("title") or rec.get("source_desc") or rec.get("task_code") or "额度发放"
                    tstr = rec.get("time_text") or "-"
                    print(f"          {idx:2d}. {tstr} | +{amt} {unit} | {tname} | 来源 {rec.get('source_platform') or '-'}")
            else:
                print("          （暂无入账记录）")

        hist = acc.get("usage_history")
        if hist is not None and hist.get("count"):
            label_map = {"consume": "消耗", "receive": "领取/到账", "all": "全部变动"}
            kind_label = label_map.get(hist.get("record_type"), hist.get("record_type") or "")
            print(f"      --- 积分账户{kind_label}流水（本页 {hist.get('count', 0)} 条） ---")
            if hist.get("page_amount_sum") is not None:
                print(f"          本页记录额度数值合计：{hist.get('page_amount_sum')}")
            for idx, rec in enumerate(hist.get("records") or [], 1):
                amt_str = rec.get("amount")
                if amt_str is not None and hist.get("record_type") == "consume" and isinstance(amt_str, (int, float)):
                    amt_str = f"-{abs(amt_str)}"
                print(f"          {idx:2d}. {rec.get('time') or '-'} | {amt_str if amt_str is not None else '-'} | {rec.get('title') or '-'}")
        elif used_tot and used_tot > 0 and not (qbd and qbd.get("batches")):
            print("      （说明：该账号赠送池已产生消耗，消耗去向见上方各额度池 used_amount 汇总）")
    return 0 if all(a.get("ok") for a in rep["accounts"]) else 1


def cmd_tools(args) -> int:
    if args.skills:
        args.target = None
        args.all = False
        return cmd_skills(args)

    if args.tools_action:
        if args.tools_action != "call" or not args.name:
            raise DWTKError("tools 子操作格式：dwtool tools call <工具名> --args '<JSON对象>'")
        try:
            spec = catalog.find_spec(args.name)
        except KeyError:
            raise DWTKError(f"未知工具 '{args.name}'（运行 dwtool tools 查看全部工具）") from None
        if not catalog.is_tools_callable(spec):
            raise DWTKError(
                f"'{spec['name']}' 是交互式命令（如扫码登录/控制台）或长驻服务，不支持内嵌 tools call，"
                "请在终端直接作为独立命令运行"
            )
        raw_args = args.args
        if args.args_file:
            try:
                with open(args.args_file, "r", encoding="utf-8-sig") as f:
                    raw_args = f.read()
            except OSError as e:
                raise DWTKError(f"读取 --args-file 失败: {e}")
        elif args.args == "-":
            raw_args = sys.stdin.read()
        try:
            payload = json.loads(raw_args) if raw_args else {}
        except json.JSONDecodeError as e:
            raise DWTKError(f"--args 不是合法 JSON: {e}（Windows 下含双引号的 JSON 建议用管道传入，如 --args -）")
        argv = tool_args_to_argv(args.name, payload)
        try:
            return int(main(argv) or 0)
        except SystemExit as e:
            # argparse 参数错误的 SystemExit(2) 属于调用参数错误，统一映射为 1（2 只保留给超时/取消）
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            return 1 if code == 2 else code

    manifest = _build_tools_manifest()
    if args.json:
        print(json.dumps({"version": VERSION, "tool_count": len(manifest), "tools": manifest}, ensure_ascii=False, indent=2))
        return 0
    rows = []
    for m in manifest:
        mode = "内嵌可调用" if m["callable_via_tools_call"] else ("交互/长驻" if (m["interactive"] or m["long_running"]) else "子命令")
        rows.append([m["name"], m["shim"], mode, m["summary"][:28]])
    _print_table(["工具名", "快捷命令", "调用方式", "说明"], rows)
    print("\n调用方式示例:")
    print("  dw-tools --json                       # 输出含完整参数 Schema 的 JSON 清单（供 AI Agent 自动发现工具）")
    print('  dwtool tools call chat --args \'{"text":"查询本机时间","json":true}\'')
    print("  dw-tools --skills                     # 查看豆包工作账号内可用的原生技能（Skills）")
    return 0


# ---------- 参数解析器与入口 ----------

def build_parser() -> argparse.ArgumentParser:
    p = CLIArgumentParser(prog="dwtool", description=f"豆包工作多账号 Toolkit v{VERSION}（旁路隔离 Profile，不改客户端本体）")
    p.add_argument("--version", action="version", version=f"doubao-work-toolkit {VERSION}")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("doctor", help="环境与兼容性诊断")
    s.add_argument("--probe", action="store_true", help="额外做一次真实隔离 headless 实例 + CDP 探测（不碰主客户端）")
    s.add_argument("--inspect-logs", action="store_true", help="额外输出日志体积、超大日志与陈旧临时目录取证报告（只读）")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("cleanup", help="清理 Toolkit 自有临时目录与过期日志")
    s.add_argument("--dry-run", action="store_true", help="只列出将清理的内容，不实际删除")
    s.add_argument("--days", type=float, default=7.0, help="旧日志未修改天数阈值（默认 7 天，始终保护 checkin.log 与 bridge_usage.jsonl）")
    s.add_argument("--max-age-hours", type=float, default=24.0, help="tmp/ 临时目录闲置小时数阈值（默认 24 小时）")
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
    s.add_argument("target", nargs="?", help="账号别名或 UID（终端下省略时显示菜单）")
    s.add_argument("--only", action="store_true", help="切换到该账号前优雅关闭其他 Toolkit 实例（绝不强杀，不碰主实例）")

    s = sub.add_parser("stop", help="优雅关闭 Toolkit 账号实例并刷盘")
    s.add_argument("target", nargs="?", help="账号别名")
    s.add_argument("--all", action="store_true", help="关闭所有 Toolkit 账号实例（不影响主客户端）")
    s.add_argument("--force", action="store_true", help="超时后对 Toolkit 自有 Profile 进程兜底结束（可能有未保存弹窗丢失风险）")
    s.add_argument("--json", action="store_true", help="以 JSON 输出每个账号关闭结果与总体 ok 状态；有账号未完成时退出码为 1")

    s = sub.add_parser("checkin", help="执行多账号签到（默认 headless 后台执行）")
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

    s = sub.add_parser("remove", aliases=["rm"], help="将账号移入回收站（也可直接操作回收站参数）")
    s.add_argument("target", nargs="?", help="账号别名")
    s.add_argument("-y", "--yes", action="store_true")
    s.add_argument("--force", action="store_true", help="跳过普通确认（移入回收站仍可恢复）")
    mutex_rm = s.add_mutually_exclusive_group()
    mutex_rm.add_argument("--list-trash", action="store_true", help="等价于 dwtool trash list（列出回收站；与恢复/销毁互斥）")
    mutex_rm.add_argument("--restore", default=None, metavar="NAME", help="恢复指定回收站文件名（与 --purge 等互斥）")
    mutex_rm.add_argument("--purge", default=None, metavar="NAME", help="彻底销毁指定回收站条目（需 -y；与其他动作互斥）")
    mutex_rm.add_argument("--empty-trash", action="store_true", help="清空回收站（不可恢复，需 -y；与其他动作互斥）")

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
    sp_run = ssub.add_parser("run", help="立即执行一次自动签到（默认前台可见；--via-task 在计划任务在册时后台触发、VBS 兜底时直接执行）")
    sp_run.add_argument("--via-task", action="store_true", help="通过 schtasks /Run 后台触发已安装的计划任务（若为登录启动项 VBS 兜底则直接执行一次）")

    s = sub.add_parser("chat", aliases=["ask", "run", "exec"], help="直接指挥豆包工作原生 Agent 执行任务（支持本地工具/电脑操作，非网页版聊天）")
    s.add_argument("prompt", nargs="?", help="任务指令；省略或传 - 则从标准输入读取")
    s.add_argument("--account", "-a", default=None, help="指定已保存账号别名（默认主号或唯一账号）")
    s.add_argument("--session", "--session-id", dest="session", default=None, help="续聊会话：可传桥接 Session ID 或原生数字 conversation_id")
    s.add_argument("--new", action="store_true", help="忽略 --session 关联的历史，强制新建工作任务")
    s.add_argument("--cwd", default=None, help="指定本次工作目录上下文（新建会话时作为上下文提示注入并随会话记录保存）")
    s.add_argument("--timeout", type=float, default=300.0, help="任务最长等待秒数（默认 300）")
    s.add_argument("--permission", choices=["allow", "deny", "manual"], default="allow", help="工具权限确认策略：allow 自动点允许本次/允许（默认），deny 自动拒绝，manual 不处理")
    s.add_argument("--visible", action="store_true", help="使用可见窗口执行（默认 headless 无头后台运行）")
    s.add_argument("--stream", action="store_true", help="流式输出回复文本到 stdout（默认一次性输出最终结果）")
    s.add_argument("-p", "--print", dest="print_mode", action="store_true", help="纯文本打印输出（兼容外部 Agent 的 print 模式习惯）")
    s.add_argument("--output-format", dest="output_format", choices=["text", "json"], default=None, help="输出格式：text（默认）或 json（等价于 --json）")
    s.add_argument("--json", action="store_true", help="以 JSON 输出完整结果（含 session_id、conversation_id、耗时、步骤等）")
    s.add_argument("--close-after", action="store_true", help="本次任务完成后关闭由本次启动的豆包工作后台实例")

    s = sub.add_parser("bridge", help="原生任务桥状态与历史会话映射查询")
    bsub = s.add_subparsers(dest="bridge_cmd", required=True)
    bst = bsub.add_parser("status", help="查看账号实例运行状态与桥接会话数量")
    bst.add_argument("--account", "-a", default=None)
    bst.add_argument("--json", action="store_true")
    bsess = bsub.add_parser("sessions", help="查看已保存的 Session ID 与豆包工作原生会话映射")
    bsess.add_argument("--limit", type=int, default=30)
    bsess.add_argument("--json", action="store_true")

    s = sub.add_parser("acp", help="以标准 ACP (Agent Client Protocol) stdio 服务运行，供其他 Agent 调用")
    s.add_argument("--account", "-a", default=None, help="固定绑定的已保存账号别名（默认主号/唯一/最早账号；_meta.account 仅允许与该账号一致）")
    s.add_argument("--permission", choices=["allow", "deny", "manual"], default="allow")
    s.add_argument("--timeout", type=float, default=600.0, help="单次任务最长执行秒数（默认 600）")
    s.add_argument("--visible", action="store_true", help="使用可见窗口而非 headless")
    s.add_argument("--keep-alive", action="store_true", help="ACP 服务退出时不关闭它拉起的后台豆包工作实例")
    s.add_argument("--print-config", action="store_true", help="打印外部 ACP 客户端的配置 JSON 后退出（不启动服务）")
    s.add_argument("--python", default=None, help="配合 --print-config：指定配置里使用的 Python 解释器路径")

    s = sub.add_parser("models", help="查询豆包工作可用模型清单、上下文窗口与默认模型（官方签名接口）")
    s.add_argument("target", nargs="?", help="账号别名（默认主号或首个账号）")
    s.add_argument("--account", "-a", default=None, help="指定账号别名（等价于位置参数）")
    s.add_argument("--all", action="store_true", help="查询全部已保存账号")
    s.add_argument("--visible", action="store_true", help="使用可见窗口查询")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("skills", help="查询账号在豆包工作里可用的原生技能列表（官方签名接口）")
    s.add_argument("target", nargs="?", help="账号别名（默认主号或首个账号）")
    s.add_argument("--account", "-a", default=None, help="指定账号别名（等价于位置参数）")
    s.add_argument("--all", action="store_true", help="查询全部已保存账号")
    s.add_argument("--visible", action="store_true", help="使用可见窗口查询")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("usage", help="查询账号额度余量、消耗明细流水、时间窗口进度、订阅状态与本地桥接任务统计")
    s.add_argument("target", nargs="?", help="只查询某个账号额度（默认查询全部已保存账号）")
    s.add_argument("--account", "-a", default=None, help="只查询指定账号（等价于位置参数）")
    s.add_argument("--records", type=int, default=10, help="拉取最近 N 条额度变动/消耗明细（默认 10，设为 0 只查余量不查明细）")
    s.add_argument("--record-type", choices=["consume", "receive", "all"], default="consume", help="明细类型：consume=只看消耗（默认），receive=领取/到账，all=全部变动")
    s.add_argument("--local", action="store_true", help="只看本地桥接任务统计（离线秒回，不启动浏览器）")
    s.add_argument("--days", type=int, default=30, help="本地任务统计窗口天数（默认 30 天）")
    s.add_argument("--visible", action="store_true", help="使用可见窗口查询")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("help", help="查看当前版本命令帮助或指定子命令帮助")
    s.add_argument("topic", nargs="?", help="子命令名（例如 chat、schedule）")
    s.add_argument("--json", action="store_true", help="以 JSON 输出全部命令清单")

    s = sub.add_parser("tools", help="列出 Toolkit 可调用的工具与参数 Schema，或按 JSON 参数统一调用工具")
    s.add_argument("tools_action", nargs="?", help="传 call 表示调用指定工具")
    s.add_argument("name", nargs="?", help="call 模式下的工具名（如 chat、status、checkin）")
    s.add_argument("--args", default=None, help="call 模式下传入 JSON 参数字典；传 '-' 表示从标准输入读取 JSON（避免 Windows 引号转义）")
    s.add_argument("--args-file", default=None, help="call 模式下从 UTF-8 JSON 文件读取参数（与 --args 二选一）")
    s.add_argument("--json", action="store_true", help="输出机器可读的工具与参数 Schema 清单")
    s.add_argument("--skills", action="store_true", help="改为查询豆包工作账号原生可用技能（等价于 skills 命令）")
    s.add_argument("--account", "-a", default=None)
    s.add_argument("--visible", action="store_true")

    sub.add_parser("tool", help="中文交互式控制台（菜单式操作）")
    return p


HANDLERS = {
    "doctor": cmd_doctor,
    "cleanup": cmd_cleanup,
    "login": cmd_login,
    "list": cmd_list,
    "status": cmd_status,
    "switch": cmd_switch,
    "stop": cmd_stop,
    "checkin": cmd_checkin,
    "audit": cmd_audit,
    "remove": cmd_remove,
    "trash": cmd_trash,
    "workspace": cmd_workspace,
    "schedule": cmd_schedule,
    "chat": cmd_chat,
    "bridge": cmd_bridge,
    "acp": cmd_acp,
    "models": cmd_models,
    "skills": cmd_skills,
    "usage": cmd_usage,
    "help": cmd_help,
    "tools": cmd_tools,
}


def main(argv=None):
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")

    # argv=None 时自动识别 dw-* 垫片调用（例如 dw-doctor -> doctor，dw-tools -> tools）
    argv = catalog.resolve_shim_argv(sys.argv[0], sys.argv[1:]) if argv is None else list(argv)

    # 参数解析阶段的 --json 标志也参与错误结构化输出判定（S-105）：CLI 与 tools call 统一“业务退出码 0/1，2 仅保留给超时/取消”
    wants_json = any(
        isinstance(a, str) and (a == "--json" or (a.startswith("--json=") and a.split("=", 1)[1].lower() not in ("0", "false", "no")))
        for a in argv
    )

    known = catalog.all_cli_tokens() | {"-h", "--help", "-v", "--version"}
    if argv and argv[0] not in known and not argv[0].startswith("-"):
        try:
            resolve_alias(argv[0])
            argv = ["switch", argv[0]] + argv[1:]
        except DWTKError:
            pass

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return 0 if code == 0 else 1
    except DWTKError as e:
        print(f"[错误] {e}", file=sys.stderr)
        if wants_json:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        return 1
    if not args.cmd:
        parser.print_help()
        return 0

    cn = catalog.canonical_name(args.cmd)
    try:
        if cn == "tool":
            from .tool import run_console

            return run_console()
        fn = HANDLERS.get(cn)
        if not fn:
            parser.print_help()
            return 1
        rc = fn(args)
    except DWTKError as e:
        print(f"[错误] {e}", file=sys.stderr)
        if wants_json:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        rc = 1
    except KeyboardInterrupt:
        print("\n已取消操作。", file=sys.stderr)
        rc = 130
    return int(rc) if rc is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
