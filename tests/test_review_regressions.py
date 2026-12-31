# -*- coding: utf-8 -*-
"""对抗式 Code Review 发现的回归测试（先红灯复现，再修复转绿）。

覆盖：
- tools call 对子命令（subparsers）命令的转换、Schema 参数披露与退出码（P-02 / V-1）
- tools call 内嵌闸门与 manifest callable_via_tools_call 一致（S-01）
- 跨账号 session_id 串号防护（Bridge 与 ACP）（P-03 / V-3）
- cleanup Junction 目标不被删除、失败项不计入 removed_count、dry-run 预估体积准确（P-05 / S-03 / V-2）
- 回收站恢复路径白名单校验（S-02 / V-4）
- 进程匹配防子串误伤、防杀自身进程链、优雅退出前复核 PID 归属、extract_switch 未加引号含空格路径（S-04 / S-05 / P-07）
- 计划任务注册失败 VBS 启动项兜底、互斥清理、remove 幂等与降级状态可见（P-01）
- 退出码语义：业务/查询失败返回 1，超时/取消返回 2，网络不可达返回 3（P-04 / V-5 / D-04）
- 文档与 Schema 一致性、web_session target 判空（S-06 / D-01~D-03 / P-06）
- 配置文件选择共享逻辑与公开 resolve_account 接口（J-01 / J-04）
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dwtk import acp, bridge, catalog, checkin, cleanup, cli, insights, login, process, schedule, vault, workspace  # noqa: E402
from dwtk.paths import DWTKError, ensure_home  # noqa: E402


class ReviewRegressionBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dwtk_review_test_"))
        self._old_env = {k: os.environ.get(k) for k in ("DWTK_HOME", "APPDATA")}
        os.environ["DWTK_HOME"] = str(self.tmp / "home")
        os.environ["APPDATA"] = str(self.tmp / "appdata")
        Path(os.environ["APPDATA"]).mkdir(parents=True, exist_ok=True)
        ensure_home()

    def tearDown(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _capture_main(self, argv, stdin_text=None):
        out, err = io.StringIO(), io.StringIO()
        old_stdin = sys.stdin
        if stdin_text is not None:
            sys.stdin = io.StringIO(stdin_text)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = cli.main(argv)
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
        finally:
            sys.stdin = old_stdin
        return int(rc or 0), out.getvalue(), err.getvalue()

    def _mk_profile(self, alias, uid, slug):
        udd = Path(os.environ["DWTK_HOME"]) / "profiles" / slug / "User Data"
        (udd / "Default").mkdir(parents=True, exist_ok=True)
        vault.add_or_update_profile(alias, udd, uid=uid, nickname=alias)
        return udd


class TestToolsCallSubparsers(ReviewRegressionBase):
    def test_subcommand_argv_conversion(self):
        cases = [
            ("trash", {"subcommand": "list"}, ["trash", "list"]),
            ("trash", {"trash_cmd": "restore", "name": "a.json"}, ["trash", "restore", "a.json"]),
            ("workspace", {"subcommand": "init", "dir": r"D:\dw\shared"}, ["workspace", "init", "--dir", r"D:\dw\shared"]),
            ("schedule", {"subcommand": "status", "json": True}, ["schedule", "status", "--json"]),
            ("bridge", {"subcommand": "status", "json": True}, ["bridge", "status", "--json"]),
            ("bridge", {"subcommand": "sessions", "limit": 5, "json": True}, ["bridge", "sessions", "--limit", "5", "--json"]),
        ]
        for name, payload, expected in cases:
            with self.subTest(name=name, payload=payload):
                self.assertEqual(cli.tool_args_to_argv(name, payload), expected)

    def test_subcommand_invalid_or_missing_raises_dwtk_error(self):
        for payload in ({}, {"subcommand": "nope"}, {"subcommand": "restore"}):
            with self.subTest(payload=payload):
                with self.assertRaises(DWTKError):
                    cli.tool_args_to_argv("trash", payload)
        with self.assertRaises(DWTKError):
            cli.tool_args_to_argv("bridge", {"subcommand": "status", "not_a_param": 1})

    def test_tools_call_end_to_end_subcommands(self):
        # 这些命令全部只读本地状态，不启动客户端
        for name, payload in [
            ("trash", {"subcommand": "list"}),
            ("bridge", {"subcommand": "status", "json": True}),
            ("bridge", {"subcommand": "sessions", "json": True}),
            ("workspace", {"subcommand": "status"}),
            ("schedule", {"subcommand": "status", "json": True}),
        ]:
            with self.subTest(name=name, payload=payload):
                with mock.patch.object(schedule.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"not found")):
                    rc, out, err = self._capture_main(["tools", "call", name, "--args", json.dumps(payload)])
                self.assertEqual(rc, 0, f"{name} 转换或执行失败: rc={rc} err={err}")
        # 缺少必填子命令时也必须返回 1（执行错误）而不是伪装成 2（超时取消）
        rc_missing, _o, _e = self._capture_main(["tools", "call", "bridge", "--args", "{}"])
        self.assertEqual(rc_missing, 1, "tools call 缺少子命令参数不应返回超时退出码 2")

    def test_manifest_describes_subcommand_parameters(self):
        manifest = cli._build_tools_manifest()
        bridge_m = next(m for m in manifest if m["name"] == "bridge")
        self.assertTrue(bridge_m["callable_via_tools_call"])
        self.assertIn("subcommands_detail", bridge_m)
        by_sub = {s["name"]: s for s in bridge_m["subcommands_detail"]}
        self.assertIn("status", by_sub)
        st_params = {p["name"] for p in by_sub["status"]["parameters"]}
        self.assertIn("json", st_params, "子命令 status 的 --json 必须在工具 Schema 中暴露给 Agent")

    def test_stdin_args_preserve_special_chars_exactly(self):
        captured = {}

        class _FakeBridge:
            def __init__(self, **kw):
                pass

            def prompt(self, text, **kw):
                captured["text"] = text
                return {
                    "account": "主号", "session_id": "s1", "conversation_id": "1", "text": "ok",
                    "steps": [], "duration_seconds": 0.1, "stop_reason": "end_turn", "timed_out": False,
                }

            def close(self, stop_instance=False):
                pass

        special = '改名 a & b | 100% "quoted" ^ 内容'
        with mock.patch("dwtk.bridge.BridgeClient", _FakeBridge):
            rc, _o, _e = self._capture_main(
                ["tools", "call", "chat", "--args", "-"],
                stdin_text=json.dumps({"text": special, "json": True}),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured.get("text"), special)


class TestToolsCallGateConsistency(ReviewRegressionBase):
    def test_login_and_noncallable_tools_blocked_consistently(self):
        manifest = cli._build_tools_manifest()
        for m in manifest:
            with self.subTest(tool=m["name"], callable=m["callable_via_tools_call"]):
                if m["callable_via_tools_call"]:
                    continue
                payload = json.dumps({"alias": "测试"})
                # 1) 直接调用 cmd_tools 入口，验证内部闸门在调用任何 HANDLERS 之前抛 DWTKError
                called = {"hit": False}
                fake_fn = lambda args: called.__setitem__("hit", True) or 0
                ns = argparse.Namespace(
                    skills=False, tools_action="call", name=m["name"],
                    args=payload, args_file=None, json=False, account=None, visible=False,
                )
                with mock.patch.dict(cli.HANDLERS, {m["name"]: fake_fn}):
                    with self.assertRaises(DWTKError):
                        cli.cmd_tools(ns)
                    self.assertFalse(called["hit"], f"{m['name']} 处理函数在闸门前被错误触发")

                # 2) 端到端走 cli.main（不替换外层 tools 分发器本身）
                if m["name"] != "tools":
                    with mock.patch.dict(cli.HANDLERS, {m["name"]: fake_fn}):
                        rc, _o, _err = self._capture_main(["tools", "call", m["name"], "--args", payload])
                    self.assertEqual(rc, 1)
                    self.assertFalse(called["hit"])
                else:
                    rc, _o, _err = self._capture_main(["tools", "call", "tools", "--args", '{"subcommand":"list"}'])
                    self.assertEqual(rc, 1, "嵌套调用 tools 自身必须返回退出码 1")


class TestCrossAccountSessionIsolation(ReviewRegressionBase):
    def setUp(self):
        super().setUp()
        self._mk_profile("A号", "100001", "slug_a")
        self._mk_profile("B号", "200002", "slug_b")
        self.rec_a = {
            "session_id": "sess-shared-1",
            "account": "A号",
            "conversation_id": "555111",
            "cwd": None,
            "title": "A的任务",
            "created_at": time.time(),
        }
        bridge.save_session_record(dict(self.rec_a))

    def test_bridge_rejects_cross_account_session_without_touching_target(self):
        opened = []
        with mock.patch.object(bridge.BridgeClient, "_ensure_native_target", return_value=(1234, "ws://fake")), \
             mock.patch.object(bridge.BridgeClient, "_open_conversation", side_effect=lambda cid: opened.append(cid) or 0), \
             mock.patch.object(bridge.BridgeClient, "_send_prompt"), \
             mock.patch.object(bridge.BridgeClient, "_eval", return_value={}):
            with self.assertRaises(DWTKError):
                bridge.BridgeClient(account="B号", timeout=5).prompt("串号任务", session_id="sess-shared-1")
        self.assertEqual(opened, [], "B 账号绝不能打开 A 账号的 conversation_id")
        after = bridge.get_session_record("sess-shared-1")
        self.assertEqual(after["account"], "A号")
        self.assertEqual(after["conversation_id"], "555111")

    def test_bridge_same_account_continues_session(self):
        # 模拟同一个账号用同一个 session_id 正常续聊成功
        t_counter = {"t": 100.0}

        def fake_mono():
            t_counter["t"] += 0.25
            return t_counter["t"]

        with mock.patch.object(bridge.BridgeClient, "_ensure_native_target", return_value=(1234, "ws://fake")), \
             mock.patch.object(bridge.BridgeClient, "_open_conversation", return_value=0) as open_mock, \
             mock.patch.object(bridge.BridgeClient, "_send_prompt"), \
             mock.patch.object(bridge.BridgeClient, "_eval", return_value={
                 "href": "chrome://doubaowork-chat/chat/555111", "recvCount": 1, "text": "完成",
                 "hasCopy": True, "busy": False, "steps": [], "confirmBtns": [],
             }), \
             mock.patch.object(bridge.time, "monotonic", side_effect=fake_mono), \
             mock.patch.object(bridge.time, "sleep", return_value=None):
            res = bridge.BridgeClient(account="A号", timeout=30).prompt("继续", session_id="sess-shared-1")
        self.assertEqual(open_mock.call_args_list[0][0][0], "555111")
        self.assertEqual(res["account"], "A号")
        self.assertEqual(res["conversation_id"], "555111")

    def test_acp_session_load_rejects_mismatched_server_account(self):
        out = io.BytesIO()
        server = acp.ACPServer(
            account="B号",
            in_stream=io.BytesIO(),
            out_stream=out,
            bridge_factory=lambda acct: mock.MagicMock(),
        )
        with mock.patch.object(vault, "select_profile", side_effect=lambda q=None: ("B号", {}) if q in (None, "B号") else ("A号", {})):
            ok = server.handle_request("session/load", {"sessionId": "sess-shared-1"}, 42)
        self.assertTrue(ok)
        msg = json.loads(out.getvalue().decode("utf-8").strip().splitlines()[-1])
        self.assertIn("error", msg, f"ACP session/load 跨号加载应返回错误，实际返回: {msg}")


class TestCleanupJunctionAndCounts(ReviewRegressionBase):
    def test_junction_in_tmp_does_not_delete_target(self):
        home = Path(os.environ["DWTK_HOME"])
        victim = home / "shared_workspace" / "skills"
        victim.mkdir(parents=True)
        (victim / "important.md").write_text("precious", encoding="utf-8")
        old_ts = time.time() - 3 * 86400
        os.utime(victim, (old_ts, old_ts))
        link = home / "tmp" / "stale_link_to_skills"
        workspace.create_junction(link, victim)

        # home 外目录联接也不应被波及
        ext_dir = self.tmp / "external_keep"
        ext_dir.mkdir()
        (ext_dir / "keep.txt").write_text("keep", encoding="utf-8")
        os.utime(ext_dir, (old_ts, old_ts))
        link_out = home / "tmp" / "stale_link_outside"
        workspace.create_junction(link_out, ext_dir)

        r = cleanup.cleanup_toolkit_home(dry_run=False, days=7, max_age_hours=24)
        self.assertTrue(victim.is_dir(), f"Junction 目标目录被误删！返回: {r}")
        self.assertTrue((victim / "important.md").is_file(), "共享 skills 目录内的文件被误删")
        self.assertTrue((ext_dir / "keep.txt").is_file(), "Toolkit Home 外部目标被误删")
        # 同一个路径绝不能同时出现在 removed 和 skipped
        removed_strs = {str(x["path"]) for x in r["removed"]}
        skipped_strs = {str(x["path"]) for x in r["skipped"]}
        self.assertFalse(removed_strs & skipped_strs, f"同一路径既算已删除又算跳过: {removed_strs & skipped_strs}")

    def test_failed_delete_not_counted_in_removed(self):
        home = Path(os.environ["DWTK_HOME"])
        stuck = home / "tmp" / "locked_dir"
        stuck.mkdir()
        (stuck / "f.txt").write_text("abc", encoding="utf-8")
        old_ts = time.time() - 3 * 86400
        os.utime(stuck, (old_ts, old_ts))

        with mock.patch.object(cleanup.shutil, "rmtree", side_effect=OSError("simulated lock")):
            r = cleanup.cleanup_toolkit_home(dry_run=False, days=7, max_age_hours=24)
        self.assertEqual(r["removed_count"], 0, f"删除失败却计入 removed_count: {r}")
        self.assertTrue(any("locked_dir" in s["path"] for s in r["skipped"]))

    def test_dry_run_estimates_bytes_without_deleting(self):
        home = Path(os.environ["DWTK_HOME"])
        f = home / "tmp" / "old_blob.log"
        f.write_bytes(b"x" * 65536)
        old_ts = time.time() - 3 * 86400
        os.utime(f, (old_ts, old_ts))
        r = cleanup.cleanup_toolkit_home(dry_run=True, days=7, max_age_hours=24)
        self.assertTrue(f.exists())
        self.assertTrue(r["dry_run"])
        self.assertEqual(r["skipped"], [])
        self.assertGreaterEqual(r["freed_mb"], 0.001, f"dry-run 预计释放空间不应恒为 0: {r}")


class TestTrashRestoreValidation(ReviewRegressionBase):
    def test_restore_rejects_outside_paths_and_tampered_user_data_dir(self):
        home = Path(os.environ["DWTK_HOME"])
        outside_src = self.tmp / "outside_arbitrary_dir"
        outside_src.mkdir()
        (outside_src / "marker.txt").write_text("x", encoding="utf-8")

        trash_dir = home / "vault" / ".trash"
        trash_dir.mkdir(parents=True, exist_ok=True)
        rec1 = {
            "alias": "evil1",
            "user_data_dir": str(outside_src / "User Data"),
            "_trash": {"archived_from": str(home / "profiles" / "evil1"), "archived_to": str(outside_src), "trashed_at": 1},
        }
        (trash_dir / "evil1.json").write_text(json.dumps(rec1), encoding="utf-8")
        with self.assertRaises(DWTKError):
            vault.restore_from_trash("evil1.json")
        self.assertTrue(outside_src.exists(), "外部任意目录不应被恢复操作移动")

        # archived_to 合法但 archived_from 指向 home 外目录
        tdata = home / "vault" / ".trash-data"
        tdata.mkdir(parents=True, exist_ok=True)
        inside_src = tdata / "legit_ts"
        inside_src.mkdir()
        (inside_src / "a.txt").write_text("x", encoding="utf-8")
        rec2 = {
            "alias": "evil2",
            "user_data_dir": str(self.tmp / "outside_dest" / "User Data"),
            "_trash": {"archived_from": str(self.tmp / "outside_dest"), "archived_to": str(inside_src), "trashed_at": 1},
        }
        (trash_dir / "evil2.json").write_text(json.dumps(rec2), encoding="utf-8")
        with self.assertRaises(DWTKError):
            vault.restore_from_trash("evil2.json")
        self.assertTrue(inside_src.exists())
        self.assertNotIn("evil2", vault.load_profiles())


class TestProcessSafety(ReviewRegressionBase):
    def test_extract_switch_unquoted_path_with_spaces(self):
        cl = r"D:\DoubaoWork.exe --user-data-dir=C:\Users\test name\dwtk\profiles\a\User Data --remote-debugging-port=23456 --no-first-run"
        self.assertEqual(process.extract_switch(cl, "user-data-dir"), r"C:\Users\test name\dwtk\profiles\a\User Data")
        self.assertEqual(process.extract_switch(cl, "remote-debugging-port"), "23456")

    def test_terminate_pids_matching_exact_switch_and_excludes_self_tree(self):
        udd = Path(os.environ["DWTK_HOME"]) / "profiles" / "acc_x" / "User Data"
        self_pid = os.getpid()
        fake_procs = [
            {"ProcessId": 101, "ParentProcessId": 50, "Name": "DoubaoWork.exe", "ExecutablePath": r"D:\DoubaoWork.exe",
             "CommandLine": f'"D:\\DoubaoWork.exe" --user-data-dir={udd} --type=browser'},
            {"ProcessId": 102, "ParentProcessId": 101, "Name": "editor-server.exe", "ExecutablePath": r"D:\editor-server.exe",
             "CommandLine": f'editor-server.exe --user-data-dir="{udd}"'},
            # 只是命令行里提到该路径，不是用该 Profile 启动的进程——绝不能杀
            {"ProcessId": 201, "ParentProcessId": 50, "Name": "pwsh.exe", "ExecutablePath": r"C:\pwsh.exe",
             "CommandLine": f"pwsh.exe -File {udd.parent}\\scripts\\run.ps1"},
            {"ProcessId": 202, "ParentProcessId": 50, "Name": "Code.exe", "ExecutablePath": r"C:\Code.exe",
             "CommandLine": f'Code.exe "{udd.parent}"'},
            # 当前 Python 测试进程祖先（即使命令行含参数也不能自杀）
            {"ProcessId": self_pid, "ParentProcessId": 1, "Name": "python.exe", "ExecutablePath": r"D:\python\python.exe",
             "CommandLine": f'python.exe harness.py {udd}'},
        ]
        taskkills = []

        def fake_run(args, **kw):
            cmd_str = " ".join(str(a) for a in args)
            if str(args[0]).lower().startswith("powershell"):
                ps_script = cmd_str
                if "Select-Object -ExpandProperty ProcessId" in ps_script:
                    # 模拟旧版 PowerShell 子串匹配行为（会把 201/202 等也返回）
                    pids = [p["ProcessId"] for p in fake_procs if str(udd.parent) in p["CommandLine"] or str(udd) in p["CommandLine"]]
                    pids = [p for p in fake_procs if p["ProcessId"] in pids and not p["Name"].startswith("powershell")]
                    return subprocess.CompletedProcess(args, 0, ("\n".join(str(p["ProcessId"]) for p in pids)).encode("utf-8"), b"")
                # 新实现的全量进程查询（JSON）或按 Name 过滤查询
                data = fake_procs
                if "Name='DoubaoWork.exe'" in ps_script:
                    data = [p for p in fake_procs if p["Name"] == "DoubaoWork.exe"]
                return subprocess.CompletedProcess(args, 0, json.dumps(data).encode("utf-8"), b"")
            if args and args[0] == "taskkill":
                taskkills.append(list(args))
            return subprocess.CompletedProcess(args, 0, b"", b"")

        with mock.patch.object(process.subprocess, "run", side_effect=fake_run):
            process._terminate_pids_matching(udd)

        killed_pids = set()
        for tk in taskkills:
            for i, a in enumerate(tk):
                if a == "/PID" and i + 1 < len(tk):
                    killed_pids.add(int(tk[i + 1]))
        self.assertNotIn(201, killed_pids, "仅命令行子串提到目标路径的 pwsh 进程被误杀")
        self.assertNotIn(202, killed_pids, "仅命令行子串提到目标路径的编辑器进程被误杀")
        self.assertNotIn(self_pid, killed_pids, "绝不能杀掉调用方自身进程")
        self.assertIn(101, killed_pids, "目标 Profile 主进程应被正确清理")
        self.assertIn(102, killed_pids, "命令行精确携带 --user-data-dir 的子进程应被清理")

    def test_graceful_exit_skips_taskkill_when_pid_reused(self):
        home = Path(os.environ["DWTK_HOME"])
        udd = home / "profiles" / "acc_p" / "User Data"
        udd.mkdir(parents=True)
        inst = {"pid": 43210, "debug_port": 0, "user_data_dir": str(udd)}
        reused_proc = [{
            "ProcessId": 43210, "Name": "DoubaoWork.exe",
            "CommandLine": r'"D:\DoubaoWork.exe" --user-data-dir=C:\Users\ssy\AppData\Local\DoubaoWork\User Data',
        }]
        taskkills = []

        def fake_run(args, **kw):
            if args and args[0] == "taskkill":
                taskkills.append(list(args))
            return subprocess.CompletedProcess(args, 0, b"", b"")

        with mock.patch.object(process, "find_running_instance", return_value=inst), \
             mock.patch.object(process, "pid_alive", return_value=True), \
             mock.patch.object(process, "query_processes", return_value=reused_proc), \
             mock.patch.object(process, "_query_all_processes", return_value=reused_proc, create=True), \
             mock.patch.object(process.subprocess, "run", side_effect=fake_run):
            process.graceful_stop_instance(udd, timeout=0.3, force_after=False)
        self.assertEqual(taskkills, [], f"PID 已被主客户端复用却仍发出 taskkill: {taskkills}")


class TestScheduleFallbackAndExitCodes(ReviewRegressionBase):
    def test_com_failure_falls_back_to_startup_vbs_and_recovers(self):
        appdata = Path(os.environ["APPDATA"])
        startup_dir = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        startup_dir.mkdir(parents=True, exist_ok=True)
        vbs_path = startup_dir / f"{schedule.TASK_NAME}.vbs"

        # 阶段 1：schtasks 查询不存在 + COM 注册返回非零 -> 应降级写入 VBS 而不是抛错
        with mock.patch.object(schedule.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"not found")), \
             mock.patch.object(schedule, "_run_powershell", return_value=subprocess.CompletedProcess([], 1, b"Access denied", b"Access denied")):
            r = schedule.install_task()
            self.assertTrue(r["installed"])
            self.assertEqual(r.get("trigger_kind"), "startup_vbs_fallback")
            self.assertTrue(vbs_path.is_file(), "COM 失败后应生成登录启动文件夹 VBS 兜底")
            raw = vbs_path.read_bytes()
            self.assertTrue(raw.startswith(b"\xff\xfe"), "VBS 必须写 UTF-16LE + BOM 以防中文路径乱码")
            txt = raw.decode("utf-16")
            self.assertIn("scheduled_entry.py", txt)
            self.assertNotIn(str(ROOT), txt, "兜底入口也不能依赖项目源码目录")

            st = schedule.task_status()
            self.assertTrue(st["installed"], "仅兜底 VBS 生效时 task_status 也应报告已启用")
            self.assertTrue(st.get("fallback_installed"))

            # remove_task 在计划任务不存在时也应幂等成功并删掉 VBS
            rm = schedule.remove_task()
            self.assertFalse(vbs_path.exists(), "remove_task 应同时清理 VBS 兜底")
            self.assertIsNotNone(rm)

            # 计划任务本来就不存在时 remove_task 也不应报错
            schedule.remove_task()

        # 阶段 2：先放好一个旧 VBS，COM 成功注册时必须删除旧 VBS 实现互斥
        vbs_path.write_bytes(b"\xff\xfe")
        with mock.patch.object(schedule.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"")), \
             mock.patch.object(schedule, "_run_powershell", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            r2 = schedule.install_task()
            self.assertEqual(r2.get("trigger_kind"), "task_scheduler")
            self.assertFalse(vbs_path.exists(), "计划任务恢复后旧 VBS 兜底必须清除以防双跑")

    def test_existing_scheduled_task_preserved_when_reinstall_fails(self):
        fake_task = {
            "installed": True, "task_scheduler_installed": True, "fallback_installed": False,
            "trigger_type": "logon", "trigger_detail": "", "command": "pythonw.exe", "arguments": '"entry"',
        }
        with mock.patch.object(schedule, "task_status", return_value=fake_task), \
             mock.patch.object(schedule, "_run_powershell", return_value=subprocess.CompletedProcess([], 1, b"policy denied", b"policy denied")), \
             mock.patch.object(schedule, "sync_runtime_package", return_value=Path(os.environ["DWTK_HOME"]) / "lib"):
            with self.assertRaises(DWTKError):
                schedule.install_task()

    def test_checkin_and_usage_exit_codes(self):
        # checkin 未登录/失败 -> 1（不是超时取消的 2）
        bad = [{"alias": "A", "status": "need_login", "message": "expired"}]
        with mock.patch("dwtk.checkin.run_multi_checkin", return_value=bad):
            rc, _o, _e = self._capture_main(["checkin", "--json"])
            self.assertEqual(rc, 1)
        ok = [{"alias": "A", "status": "already", "message": "已签"}]
        with mock.patch("dwtk.checkin.run_multi_checkin", return_value=ok):
            rc2, _o, _e = self._capture_main(["checkin", "--json"])
            self.assertEqual(rc2, 0)

        # usage --json 失败 -> 非 0（1），与文本模式一致
        usage_bad = {"local_only": False, "local_bridge_tasks": {"tasks_today": 0, "window_days": 30, "tasks_in_window": 0, "completed_end_turn": 0, "timed_out": 0, "avg_duration_seconds": None, "session_mappings_saved": 0, "by_account": {}}, "accounts": [{"account": "A", "ok": False, "error": "need_login"}]}
        with mock.patch("dwtk.insights.query_usage", return_value=usage_bad):
            rcj, outj, _e = self._capture_main(["usage", "--json"])
            self.assertNotEqual(rcj, 0, f"usage --json 查询失败却返回退出码 0: {outj[:120]}")
            self.assertEqual(rcj, 1)
            rct, _ot, _et = self._capture_main(["usage"])
            self.assertEqual(rct, 1)

        # schedule run 业务失败 -> 1
        with mock.patch.object(schedule, "wait_for_network", return_value=True), \
             mock.patch.object(schedule, "load_profiles_safe", return_value={"A": {}}), \
             mock.patch("dwtk.checkin.run_multi_checkin", return_value=[{"alias": "A", "status": "failed", "message": "x"}]):
            self.assertEqual(schedule.run_interactive(), 1)


class TestDocsAndSmallBugs(ReviewRegressionBase):
    def test_docs_consistent_with_cli_and_pyproject(self):
        import tomllib

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        cmdref = (ROOT / "docs" / "command-reference.md").read_text(encoding="utf-8")
        llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
        scripts_count = len(tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"])

        self.assertNotIn("bridge`  | `dw-bridge` | `status` / `sessions [--json]` / `stop`", llms)
        self.assertNotIn("dwtk-scheduled-checkin.cmd", llms)
        self.assertNotIn("--session, -s`", cmdref)
        self.assertNotIn("workspace init <", cmdref)
        self.assertNotIn("workspace init <", llms)
        self.assertIn(str(scripts_count), readme, "README 中的 script 数量必须与 pyproject 一致")
        self.assertIn("网络不可达", cmdref, "退出码 3（网络不可达）必须在命令参考中说明")

        usage_summary = catalog.find_spec("usage")["summary"]
        self.assertNotIn("赠送额度消耗、订阅状态及本地桥接任务统计", usage_summary)

    def test_web_session_none_target_raises_dwtk_error_not_type_error(self):
        udd = self._mk_profile("主号", "100001", "slug_m")
        with mock.patch.object(process, "find_running_instance", return_value={"pid": 1, "debug_port": 12345, "user_data_dir": str(udd)}), \
             mock.patch.object(insights.cdp, "cdp_ready", return_value=True), \
             mock.patch.object(insights.cdp, "list_targets", return_value=[]), \
             mock.patch.object(insights.cdp, "ensure_page_target", return_value={"id": "t1", "url": "about:blank"}), \
             mock.patch.object(insights.cdp, "find_target", return_value=None), \
             mock.patch.object(insights.cdp, "close_target", return_value=None):
            with self.assertRaises(DWTKError):
                with insights.web_session(account="主号", visible=True):
                    pass

    def test_public_profile_selection_and_bridge_resolve_account(self):
        # J-01: 共享档案选择函数
        self.assertTrue(hasattr(vault, "select_profile"), "vault 应提供共享的 select_profile 档案选择函数")
        self._mk_profile("副号", "200002", "slug_sub")
        key_sub, _ = vault.select_profile("副号")
        self.assertEqual(key_sub, "副号")
        # J-04: BridgeClient 公开 resolve_account
        with mock.patch.object(vault, "select_profile", return_value=("主号", {"alias": "主号"})):
            alias, _prof = bridge.BridgeClient(account="主号").resolve_account()
            self.assertEqual(alias, "主号")


if __name__ == "__main__":
    unittest.main()
