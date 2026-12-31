# -*- coding: utf-8 -*-
"""v0.3.2 独立审查（commit 7a0640c 之后）发现的回归测试（diagnosing-bugs：先红灯后转绿）。

覆盖 v0.3.1 独立审查报告的 22 项新发现与旧项残余：
- S-101/S-102/S-103 链接剥离越界、purge 根白名单、Junction 归档处理
- S-104~S-108 参数边界、损坏 JSON、恢复冲突、schtasks XML 编码与注销误判
- D-101/J-101~J-103 启动器编码严格校验、统一会话归属谓词、清理测试专用写函数、remove 互斥
- P-101~P-110 直接 CLI/ACP 退出码、超时取消、会话隔离三残余、工作区回滚、自定义 Home 计划任务、
  lib 镜像同步、VBS 模式 --via-task、stop 退出码、位置参数 - 开头转换、shim 名称反查
"""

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

from dwtk import acp, bridge, catalog, cli, dpapi, process, schedule, vault, workspace  # noqa: E402
from dwtk.paths import DWTKError, ensure_home, trash_dir  # noqa: E402


class V032RegressionBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dwtk_v032_test_"))
        self._old_env = {
            k: os.environ.get(k) for k in ("DWTK_HOME", "APPDATA", "LOCALAPPDATA", "USERPROFILE")
        }
        os.environ["DWTK_HOME"] = str(self.tmp / "home")
        os.environ["APPDATA"] = str(self.tmp / "appdata")
        os.environ["LOCALAPPDATA"] = str(self.tmp / "localappdata")
        os.environ["USERPROFILE"] = str(self.tmp / "userprofile")
        for k in ("APPDATA", "LOCALAPPDATA", "USERPROFILE"):
            Path(os.environ[k]).mkdir(parents=True, exist_ok=True)
        ensure_home()
        self._links = []

    def tearDown(self):
        # 先用无 /s 的 rmdir 只解除链接本身，绝不递归删链接目标
        for p in list(self._links) + [p for p in self.tmp.rglob("*") if self._is_reparse(p)]:
            try:
                if os.path.lexists(str(p)):
                    subprocess.run(["cmd.exe", "/d", "/c", "rmdir", str(p)], capture_output=True, timeout=10)
            except Exception:
                pass
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    @staticmethod
    def _is_reparse(p: Path) -> bool:
        if not os.path.lexists(str(p)):
            return False
        try:
            return bool(os.lstat(str(p)).st_file_attributes & 0x400)
        except (OSError, AttributeError):
            return False

    def _mklink(self, link: Path, target: Path):
        link.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=True)
        self._links.append(link)
        return link

    def _mk_profile(self, alias, uid, slug):
        udd = Path(os.environ["DWTK_HOME"]) / "profiles" / slug / "User Data"
        (udd / "Default").mkdir(parents=True, exist_ok=True)
        vault.add_or_update_profile(alias, udd, uid=uid, nickname=alias)
        return udd

    def _run_cli_subprocess(self, args, drop_dwtk_home=False, extra_env=None):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env["PYTHONIOENCODING"] = "utf-8"
        if drop_dwtk_home:
            env.pop("DWTK_HOME", None)
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return subprocess.run(
            [sys.executable, "-B", "-m", "dwtk.cli"] + list(args),
            cwd=str(self.tmp), env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )


class TestCleanupAndVaultLinks(V032RegressionBase):
    def test_s101_nested_junction_stripping_never_touches_external_target_links_or_escapes_dwtk_error(self):
        from dwtk import cleanup

        target = self.tmp / "target_dir"
        (target / "inner_sub").mkdir(parents=True)
        (target / "keep.txt").write_text("important", encoding="utf-8")
        victim2 = self.tmp / "victim2"
        victim2.mkdir()
        (victim2 / "v2.txt").write_text("v2", encoding="utf-8")
        link_in_target = self._mklink(target / "junc_to_victim2", victim2)

        stale = Path(os.environ["DWTK_HOME"]) / "tmp" / "stale_dir"
        (stale / "normal_sub").mkdir(parents=True)
        (stale / "normal_sub" / "f.txt").write_text("x", encoding="utf-8")
        self._mklink(stale / "link_to_target", target)
        old_ts = time.time() - 3 * 86400
        os.utime(stale, (old_ts, old_ts))

        res = cleanup.cleanup_toolkit_home(dry_run=False, max_age_hours=1)
        self.assertFalse(os.path.lexists(str(stale)), f"陈旧目录本体应被清理: {res}")
        self.assertTrue((target / "keep.txt").is_file(), "外部目标普通文件被删")
        self.assertTrue(os.path.lexists(str(link_in_target)), "外部目标目录内部的链接被越界剥离了！")
        self.assertTrue((victim2 / "v2.txt").is_file(), "外部链接指向的二级目标文件受影响")
        self.assertFalse(self._is_reparse(link_in_target) and not Path(str(link_in_target) + "\\").exists(), "链接变成了悬空链接")

        # b) remove_link_only 抛 DWTKError（重解析点竞态）不得逃逸中止整次 cleanup
        stale2 = Path(os.environ["DWTK_HOME"]) / "tmp" / "stale_race"
        (stale2 / "sub").mkdir(parents=True)
        os.utime(stale2, (old_ts, old_ts))
        orig_j = cleanup.is_junction

        with mock.patch.object(cleanup, "is_junction", side_effect=lambda p: str(p).endswith("sub") or orig_j(p)), \
             mock.patch.object(cleanup, "remove_link_only", side_effect=DWTKError("simulated non-junction race")):
            r2 = cleanup.cleanup_toolkit_home(dry_run=False, max_age_hours=1)  # 不应抛出 DWTKError
        self.assertIsInstance(r2, dict)

    def test_s102_purge_trash_rejects_root_or_non_direct_child_archived_to(self):
        tdata = Path(os.environ["DWTK_HOME"]) / "vault" / ".trash-data"
        for name in ("archA", "archB"):
            (tdata / name).mkdir(parents=True)
            (tdata / name / "keep.txt").write_text(name, encoding="utf-8")

        for tag, bad_path in [
            ("root", str(tdata)),
            ("parent", str(tdata.parent)),
            ("outside", str(self.tmp)),
            ("deep_child", str(tdata / "archA" / "nested")),
        ]:
            with self.subTest(tag=tag):
                fp = trash_dir() / f"forged_{tag}.json"
                fp.write_text(json.dumps({
                    "alias": f"forged_{tag}", "uid": "999",
                    "user_data_dir": str(Path(os.environ["DWTK_HOME"]) / "profiles" / "p" / "User Data"),
                    "_trash": {"archived_from": "", "archived_to": bad_path},
                }), encoding="utf-8")
                with self.assertRaises(DWTKError):
                    vault.purge_trash(fp.name)
                self.assertTrue(tdata.is_dir())
                self.assertTrue((tdata / "archA" / "keep.txt").is_file())
                self.assertTrue((tdata / "archB" / "keep.txt").is_file())
                self.assertTrue(fp.exists(), "拒绝销毁的路径也不应静默删掉回收站 JSON 记录")

    def test_s103_junction_archived_to_rejected_without_moving_target_or_orphaning_record(self):
        tdata = Path(os.environ["DWTK_HOME"]) / "vault" / ".trash-data"
        real = tdata / "real_archive"
        (real / "User Data").mkdir(parents=True)
        (real / "keep.txt").write_text("x", encoding="utf-8")
        link = self._mklink(tdata / "junc_archive", real)

        udd_dest = Path(os.environ["DWTK_HOME"]) / "profiles" / "p_j" 
        fp = trash_dir() / "j1.json"
        fp.write_text(json.dumps({
            "alias": "fromJ", "uid": "555", "user_data_dir": str(udd_dest / "User Data"),
            "_trash": {"archived_from": str(udd_dest), "archived_to": str(link)},
        }), encoding="utf-8")

        with self.assertRaises(DWTKError):
            vault.restore_from_trash("j1.json")
        self.assertTrue(real.is_dir(), "restore 移走了 Junction 的真实目标")
        self.assertTrue(os.path.lexists(str(link)), "restore 留下了悬空链接")
        self.assertFalse(udd_dest.exists())
        self.assertNotIn("fromJ", vault.load_profiles())
        self.assertTrue(fp.exists())

        with self.assertRaises(DWTKError):
            vault.purge_trash("j1.json")
        self.assertTrue((real / "keep.txt").is_file(), "purge 删了 Junction 目标内容")
        self.assertTrue(fp.exists(), "purge 归档还在盘上却删掉了 JSON 记录，造成永久孤儿化")

    def test_s106_restore_uid_case_conflicts_and_resolve_alias_ambiguity(self):
        self._mk_profile("onlineA", "777", "oa")
        self._mk_profile("Delta", "888", "d1")

        for nm, al, uid in [("t_uid.json", "otherAlias", "777"), ("t_case.json", "delta", "999")]:
            fp = trash_dir() / nm
            fp.write_text(json.dumps({
                "alias": al, "uid": uid,
                "user_data_dir": str(Path(os.environ["DWTK_HOME"]) / "profiles" / ("p_" + al) / "User Data"),
                "_trash": {"archived_from": "", "archived_to": ""},
            }), encoding="utf-8")
            with self.subTest(nm=nm), self.assertRaises(DWTKError):
                vault.restore_from_trash(nm)
            self.assertTrue(fp.exists(), "恢复被拒后回收站记录应保留供用户处理")
            self.assertNotIn(al, vault.load_profiles())

        with self.assertRaises(DWTKError) as ctx1:
            vault.resolve_alias("1", {"a": {"uid": "1"}, "b": {"uid": "1"}})
        self.assertNotIn("找不到", str(ctx1.exception), "存在多条同 uid 档案却报'找不到'，错误信息误导")

    def test_s102_s103_normal_purge_and_restore_still_work(self):
        udd = self._mk_profile("正常号", "6001", "normal_slug")
        (udd / "marker.txt").write_text("keep-me", encoding="utf-8")
        trash_fp = vault.remove_to_trash("正常号")
        self.assertTrue(trash_fp.exists())
        ra = vault.restore_from_trash(trash_fp.name)
        self.assertEqual(ra, "正常号")
        self.assertTrue((Path(os.environ["DWTK_HOME"]) / "profiles" / "normal_slug" / "User Data" / "marker.txt").is_file())

        trash_fp2 = vault.remove_to_trash("正常号")
        vault.purge_trash(trash_fp2.name)
        self.assertFalse(trash_fp2.exists())
        tdata = Path(os.environ["DWTK_HOME"]) / "vault" / ".trash-data"
        leftovers = [p for p in tdata.iterdir()] if tdata.is_dir() else []
        self.assertEqual(leftovers, [], "正常 purge 后归档目录应被彻底清理")


class TestProcessAndScheduleRobustness(V032RegressionBase):
    def test_s104_extract_switch_single_dash_and_bare_double_dash_boundary(self):
        expected = r"C:\path with space\User Data"
        for cl in [
            rf"--user-data-dir={expected} -no-first-run",
            rf"--user-data-dir={expected} -m dwtk.bridge",
            rf"--user-data-dir={expected} -- --some-after",
            rf"--user-data-dir={expected} -X",
        ]:
            with self.subTest(cl=cl):
                self.assertEqual(process.extract_switch(cl, "user-data-dir"), expected)
                self.assertTrue(process.command_line_matches_user_data_dir(cl, expected))

    def test_s107_task_xml_utf16_bom_and_utf8_bom_decoding_and_error_field(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
            "<Triggers><LogonTrigger><StartBoundary>2026-01-01T00:00:00</StartBoundary></LogonTrigger></Triggers>"
            "<Actions><Exec><Command>D:\\python\\pythonw.exe</Command>"
            "<Arguments>\"C:\\用户\\lib\\scheduled_entry.py\"</Arguments></Exec></Actions></Task>"
        )
        raw_u16 = b"\xff\xfe" + xml.encode("utf-16-le")

        def fake_run(args, **kw):
            if "/XML" in args:
                return subprocess.CompletedProcess(args, 0, raw_u16, b"")
            return subprocess.CompletedProcess(args, 0, b"Status: Ready\r\n", b"")

        with mock.patch.object(schedule.subprocess, "run", side_effect=fake_run):
            st = schedule.task_status()
        self.assertTrue(st["task_scheduler_installed"])
        self.assertEqual(st.get("command"), r"D:\python\pythonw.exe")
        self.assertEqual(st.get("arguments"), '"C:\\用户\\lib\\scheduled_entry.py"')
        self.assertEqual(st.get("trigger_type"), "logon")
        self.assertFalse(st.get("xml_parse_error"))

        bad_info = schedule._parse_task_xml("not <valid xml")
        self.assertTrue(bad_info.get("xml_parse_error"), "XML 解析失败时静默置空字段且不给错误说明")

    def test_s108_remove_task_distinguishes_not_found_from_permission_error(self):
        # 1) 权限拒绝 + PowerShell 注销也失败 -> 必须抛 DWTKError，不能假装 task_absent 成功
        with mock.patch.object(schedule.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"ERROR: Access is denied.")), \
             mock.patch.object(schedule, "_run_powershell", return_value=subprocess.CompletedProcess([], 1, b"Access is denied", b"")):
            with self.assertRaises(DWTKError):
                schedule.remove_task()

        # 2) schtasks 查询非权限错误失败，但 PowerShell 注销成功 -> 返回成功且 task_absent=False
        with mock.patch.object(schedule.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, b"", b"Service temporarily unavailable")), \
             mock.patch.object(schedule, "_run_powershell", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            r = schedule.remove_task()
            self.assertFalse(r["task_absent"])

        # 3) 明确任务不存在 -> 幂等返回 task_absent=True，不调用 PowerShell 注销
        with mock.patch.object(schedule.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"ERROR: The system cannot find the file specified.")), \
             mock.patch.object(schedule, "_run_powershell") as ps:
            r2 = schedule.remove_task()
            self.assertTrue(r2["task_absent"])
            ps.assert_not_called()

    def test_p106_sync_runtime_package_removes_stale_modules_and_pycache(self):
        h = Path(os.environ["DWTK_HOME"])
        lib_dwtk = h / "lib" / "dwtk"
        (lib_dwtk / "__pycache__").mkdir(parents=True)
        (lib_dwtk / "obsolete_module_xyz.py").write_text("x=1", encoding="utf-8")
        (lib_dwtk / "__pycache__" / "obsolete.pyc").write_bytes(b"x")
        (lib_dwtk / "old_sub").mkdir()
        (lib_dwtk / "old_sub" / "stale.py").write_text("x=1", encoding="utf-8")

        schedule.sync_runtime_package()
        self.assertFalse((lib_dwtk / "obsolete_module_xyz.py").exists(), "lib 残留源端已删除的旧 .py 模块")
        self.assertFalse((lib_dwtk / "__pycache__").exists(), "lib 残留 __pycache__ 旧字节码")
        self.assertFalse((lib_dwtk / "old_sub").exists(), "lib 残留旧子目录")
        self.assertTrue((lib_dwtk / "bridge.py").is_file(), "镜像同步误删了正常模块")

    def test_p105_scheduled_entry_embeds_custom_home_when_env_absent(self):
        # 自定义 DWTK_HOME（当前为空账号库，run_scheduled_main 会在联网前直接返回 0，不碰网络与浏览器）
        h = Path(os.environ["DWTK_HOME"])
        lib = schedule.sync_runtime_package()
        entry = lib / "scheduled_entry.py"
        text = entry.read_text(encoding="utf-8")
        self.assertIn("DWTK_HOME", text, "scheduled_entry.py 未固化安装时的自定义 DWTK_HOME")
        self.assertIn("parent.parent", text)

        env = dict(os.environ)
        env.pop("DWTK_HOME", None)
        env.pop("PYTHONPATH", None)
        env["USERPROFILE"] = str(self.tmp / "clean_profile_no_env")
        env["HOMEDRIVE"] = ""
        env["HOMEPATH"] = ""
        Path(env["USERPROFILE"]).mkdir(parents=True, exist_ok=True)

        r = subprocess.run([sys.executable, "-B", str(entry)], env=env, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0, f"scheduled_entry 执行失败: {r.stderr!r}")
        custom_log = h / "logs" / "checkin.log"
        default_home_log = Path(env["USERPROFILE"]) / ".doubaowork-toolkit" / "logs" / "checkin.log"
        self.assertTrue(custom_log.is_file(), "无 DWTK_HOME 环境变量时计划任务入口把日志/数据读到了默认 Home 而非自定义 Home")
        log_txt = custom_log.read_text(encoding="utf-8")
        self.assertIn(str(h), log_txt)
        self.assertFalse(default_home_log.exists(), "自定义 Home 的签到任务错误地写到了默认 Home")

    def test_p107_via_task_under_vbs_fallback_does_not_call_schtasks_run(self):
        fb = schedule.startup_fallback_path()
        fb.parent.mkdir(parents=True, exist_ok=True)
        fb.write_bytes(b"\xff\xfe" + "'vbs\r\n".encode("utf-16-le"))

        run_cmds = []

        def fake_run(cmd, **kw):
            run_cmds.append(list(cmd))
            if cmd[:2] == ["schtasks", "/Query"]:
                return subprocess.CompletedProcess(cmd, 1, b"", b"not found")
            if cmd[:2] == ["schtasks", "/Run"]:
                return subprocess.CompletedProcess(cmd, 1, b"", b"ERROR: cannot find task")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(schedule.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(schedule, "run_interactive", return_value=0) as m_inline:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["schedule", "run", "--via-task"])
        self.assertEqual(rc, 0, "VBS 兜底模式下 --via-task 不应失败")
        self.assertFalse(any(c[:2] == ["schtasks", "/Run"] for c in run_cmds), "VBS 兜底模式不应调用 schtasks /Run")
        self.assertEqual(m_inline.call_count, 1, "VBS 兜底模式应回退直接执行一次签到逻辑")


class TestBridgeAndACPSessionOwnership(V032RegressionBase):
    def test_j101_shared_session_ownership_predicate_used_by_bridge_and_acp(self):
        self.assertTrue(hasattr(vault, "session_belongs_to_account"), "vault 应提供唯一的会话归属判定谓词")
        self._mk_profile("主号", "1001", "m")
        calls = []
        orig = vault.session_belongs_to_account

        def spy(*a, **kw):
            calls.append(1)
            return orig(*a, **kw)

        with mock.patch.object(vault, "session_belongs_to_account", side_effect=spy):
            srv = acp.ACPServer(account="主号", in_stream=io.BytesIO(), out_stream=io.BytesIO(), bridge_factory=lambda a: mock.MagicMock())
            srv._session_matches_server_account({"account": "主号"})
            self.assertGreaterEqual(len(calls), 1, "ACP 未走 vault.session_belongs_to_account 统一谓词")

            calls.clear()
            b = bridge.BridgeClient(account="主号")
            with mock.patch("dwtk.bridge.get_session_record", return_value={"account": "别的账号", "conversation_id": "1"}):
                with self.assertRaises(DWTKError):
                    b.prompt("hi", session_id="s1")
            self.assertGreaterEqual(len(calls), 1, "Bridge 未走 vault.session_belongs_to_account 统一谓词")

    def test_p102_bridge_timeout_attempts_page_cancel_and_sets_cancel_confirmed(self):
        b = bridge.BridgeClient(account="主号", timeout=5)
        with mock.patch.object(b, "resolve_account", return_value=("主号", {"user_data_dir": "x"})), \
             mock.patch("dwtk.bridge.file_lock", return_value=contextlib.nullcontext()), \
             mock.patch.object(b, "_ensure_native_target"), \
             mock.patch.object(b, "_open_conversation", return_value=0), \
             mock.patch.object(b, "_send_prompt"), \
             mock.patch.object(b, "_eval", return_value={"text": "partial", "steps": [], "href": "chrome://doubaowork-chat/chat/123", "hasCopy": False, "confirmBtns": []}), \
             mock.patch.object(b, "_try_cancel_task", return_value=True) as m_cancel:
            res = b.prompt("run forever", timeout=0.25)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["stop_reason"], "cancelled")
        self.assertGreaterEqual(m_cancel.call_count, 1, "超时分支未尝试点击页面停止按钮")
        self.assertIn("cancel_confirmed", res)
        self.assertTrue(res["cancel_confirmed"])

    def test_p103a_bridge_rejects_empty_account_record_without_overwriting_or_opening(self):
        self._mk_profile("B", "222", "pb")
        p = Path(os.environ["DWTK_HOME"]) / "bridge_sessions.json"
        p.write_text(json.dumps({
            "legacy1": {"session_id": "legacy1", "account": "", "conversation_id": "999888", "cwd": None, "created_at": 1}
        }), encoding="utf-8")

        with mock.patch.object(bridge.BridgeClient, "resolve_account", return_value=("B", {})), \
             mock.patch.object(bridge.BridgeClient, "_open_conversation") as m_open:
            with self.assertRaises(DWTKError):
                bridge.BridgeClient(account="B").prompt("hi", session_id="legacy1")
        m_open.assert_not_called()
        after = json.loads(p.read_text(encoding="utf-8"))["legacy1"]
        self.assertEqual(after.get("account"), "", "空归属记录被 B 接管并改写了归属字段")
        self.assertEqual(after.get("conversation_id"), "999888")

    def test_p103b_unbound_acp_server_load_rejects_session_of_non_default_account(self):
        self._mk_profile("B", "222", "pb")
        self._mk_profile("主号", "111", "pm")  # select_profile(None) 应解析到 '主号'

        created = []
        srv = acp.ACPServer(account=None, in_stream=io.BytesIO(), out_stream=io.BytesIO(), bridge_factory=lambda a: created.append(a) or mock.MagicMock())
        replies = []
        srv._reply_ok = lambda rid, res: replies.append(("ok", rid, res))
        srv._reply_err = lambda rid, code, msg: replies.append(("err", rid, code, msg))

        with mock.patch("dwtk.acp.get_session_record", return_value={"session_id": "sB", "account": "B", "conversation_id": "cB", "cwd": None}):
            srv.handle_request("session/load", {"sessionId": "sB"}, 1)
        self.assertEqual(replies[-1][0], "err", f"未绑定 --account 的 ACP 服务默认归属主号，不应跨号加载 B 的会话: {replies[-1]}")

        # 加载主号自己的会话应允许
        with mock.patch("dwtk.acp.get_session_record", return_value={"session_id": "sM", "account": "主号", "conversation_id": "cM", "cwd": None}):
            srv.handle_request("session/load", {"sessionId": "sM"}, 2)
        self.assertEqual(replies[-1][0], "ok", f"加载默认主号自己的会话不应被误拒: {replies[-1]}")

    def test_p103c_acp_session_new_rejects_meta_account_mismatch_and_matching_works(self):
        self._mk_profile("A", "101", "pa")
        self._mk_profile("B", "202", "pb")

        class FakeB:
            def __init__(self, account=None):
                self.account = account

            def resolve_account(self):
                a = self.account or "A"
                return a, {"uid": "101" if a == "A" else "202"}

            def prompt(self, *a, **kw):
                return {"stop_reason": "end_turn", "conversation_id": "c1", "account": self.account or "A"}

        srv = acp.ACPServer(account="A", in_stream=io.BytesIO(), out_stream=io.BytesIO(), bridge_factory=lambda a: FakeB(a))
        replies = []
        srv._reply_ok = lambda rid, res: replies.append(("ok", rid, res))
        srv._reply_err = lambda rid, code, msg: replies.append(("err", rid, code, msg))

        srv.handle_request("session/new", {"_meta": {"account": "B"}}, 1)
        self.assertEqual(replies[-1][0], "err", "服务绑定 A 时 session/new _meta.account=B 不应返回可用 sessionId")

        srv.handle_request("session/new", {"_meta": {"account": "A"}}, 2)
        self.assertEqual(replies[-1][0], "ok")
        sid = replies[-1][2]["sessionId"]
        # 后续 prompt 必须通过归属检查并真正执行（验证不再半接通）
        srv.handle_prompt(3, {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]})
        for t in list(srv.workers):
            t.join(timeout=3)
        ok_replies = [r for r in replies if r[0] == "ok" and r[1] == 3]
        self.assertEqual(len(ok_replies), 1, f"同号 _meta.account 创建的 session 后续 prompt 应成功: {replies}")


class TestWorkspaceBackupAndCliContracts(V032RegressionBase):
    def test_p104_workspace_apply_mklink_failure_restores_original_and_persists_meta_under_lock(self):
        udd = Path(os.environ["DWTK_HOME"]) / "profiles" / "accA" / "User Data"
        skills = udd / "Default" / ".doubaowork" / "skills"
        skills.mkdir(parents=True)
        (skills / "mine.txt").write_text("user-data", encoding="utf-8")
        prof = {"alias": "A", "user_data_dir": str(udd)}

        lock_names = []
        orig_lock = workspace.file_lock

        @contextlib.contextmanager
        def spy_lock(name="vault", timeout=30.0):
            lock_names.append(name)
            with orig_lock(name, timeout=timeout):
                yield

        with mock.patch.object(workspace, "file_lock", spy_lock), \
             mock.patch.object(process, "find_running_instance", return_value=None), \
             mock.patch("dwtk.workspace.create_junction", side_effect=DWTKError("mklink failed")):
            with self.assertRaises(Exception):
                workspace.apply_for_profile(prof)

        self.assertTrue((skills / "mine.txt").is_file(), f"mklink 失败后原 skills 目录未恢复到原位: {skills}")
        self.assertEqual((skills / "mine.txt").read_text(encoding="utf-8"), "user-data")
        self.assertIn("workspace", lock_names, "apply_for_profile 未持有 workspace 文件锁")

        # 即使自动还原也失败，meta 也必须已记录 backup 路径使 rollback 可找回
        udd2 = Path(os.environ["DWTK_HOME"]) / "profiles" / "accB" / "User Data"
        skills2 = udd2 / "Default" / ".doubaowork" / "skills"
        skills2.mkdir(parents=True)
        (skills2 / "b.txt").write_text("B-data", encoding="utf-8")
        prof_b = {"alias": "B", "user_data_dir": str(udd2)}

        orig_move = shutil.move
        calls = {"n": 0}

        def flaky_move(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated restore move failure")
            return orig_move(src, dst)

        with mock.patch.object(process, "find_running_instance", return_value=None), \
             mock.patch("dwtk.workspace.create_junction", side_effect=DWTKError("mklink failed")), \
             mock.patch.object(shutil, "move", side_effect=flaky_move):
            with self.assertRaises(Exception):
                workspace.apply_for_profile(prof_b)

        with mock.patch.object(process, "find_running_instance", return_value=None):
            rb = workspace.rollback_profile("B", prof_b)
        self.assertTrue(rb.get("rolled_back"), f"即使自动还原失败，meta 已落盘也应允许 rollback 找回: {rb}")
        self.assertTrue((skills2 / "b.txt").is_file(), "rollback 未能把备份还原回原 skills 位置")

    def test_p101_direct_cli_argparse_errors_return_1_and_help_version_return_0(self):
        for args in (
            ["list", "--unknown-flag"],
            ["usage", "--records", "abc", "--json"],
            ["nonexistent_cmd_xyz"],
            ["remove", "--restore", "a.json", "--purge", "b.json"],
        ):
            with self.subTest(args=args):
                r = self._run_cli_subprocess(args)
                self.assertEqual(r.returncode, 1, f"{args} 退出码应为 1（参数/未知命令错误），实际 {r.returncode}: {r.stderr[-200:]}")
                self.assertNotIn("Traceback", r.stderr)
        rj = self._run_cli_subprocess(["usage", "--records", "abc", "--json"])
        self.assertIsInstance(json.loads(rj.stdout), dict, "带 --json 的参数错误应在 stdout 输出可解析的 JSON 错误对象")

        for ok_args in (["--help"], ["list", "--help"], ["--version"]):
            r_ok = self._run_cli_subprocess(ok_args)
            self.assertEqual(r_ok.returncode, 0, f"{ok_args} 应返回 0: {r_ok.stderr}")

        # acp.main 直接入口同样：参数错误 1，--help 0
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(acp.main(["--unknown-xyz"]), 1)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(acp.main(["--help"]), 0)

    def test_p108_stop_unfinished_returns_1_and_supports_json(self):
        with mock.patch("dwtk.cli.load_profiles", return_value={"A": {"alias": "A", "user_data_dir": "C:\\fake"}}), \
             mock.patch("dwtk.process.find_running_instance", return_value={"pid": 1}), \
             mock.patch("dwtk.process.graceful_stop_instance", return_value=False):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["stop", "A", "--json"])
            self.assertEqual(rc, 1)
            self.assertFalse(json.loads(out.getvalue())["ok"])

            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc2 = cli.main(["stop", "A"])
            self.assertEqual(rc2, 1)

        with mock.patch("dwtk.cli.load_profiles", return_value={"A": {"alias": "A", "user_data_dir": "C:\\fake"}}), \
             mock.patch("dwtk.process.find_running_instance", return_value={"pid": 1}), \
             mock.patch("dwtk.process.graceful_stop_instance", return_value=True):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["stop", "A"]), 0)

    def test_p109_positional_dash_values_keep_stdout_clean_and_parse_exact(self):
        cases = [
            ("chat", {"prompt": "--help", "json": True}, "prompt", "--help"),
            ("switch", {"target": "--help"}, "target", "--help"),
            ("switch", {"target": "-x"}, "target", "-x"),
            ("workspace", {"subcommand": "apply", "target": "--help"}, "target", "--help"),
        ]
        parser = cli.build_parser()
        for cn, payload, dest, expected in cases:
            with self.subTest(cn=cn, payload=payload):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    argv = cli.tool_args_to_argv(cn, payload)
                self.assertEqual(out.getvalue(), "", f"预校验泄漏了帮助文本到 stdout: {out.getvalue()[:60]!r}")
                ns = parser.parse_args(argv)
                self.assertEqual(getattr(ns, dest), expected)
                if cn == "chat":
                    self.assertTrue(ns.json)

    def test_p110_shim_names_supported_in_find_spec_and_tools_call(self):
        self.assertEqual(catalog.find_spec("dw-chat")["name"], "chat")
        self.assertEqual(catalog.find_spec("dw-list")["name"], "list")
        self.assertEqual(catalog.find_spec("DW-STATUS")["name"], "status")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["tools", "call", "dw-list", "--args", '{"json": true}'])
        self.assertEqual(rc, 0)
        self.assertIsInstance(json.loads(buf.getvalue()), list)

    def test_s105_corrupt_local_json_wrapped_dwtk_error_and_json_stdout(self):
        hp = Path(os.environ["DWTK_HOME"]) / "vault"
        hp.mkdir(parents=True, exist_ok=True)
        (hp / "profiles.json").write_text("{bad json", encoding="utf-8")
        with self.assertRaises(DWTKError):
            vault.load_profiles()
        r = self._run_cli_subprocess(["list", "--json"])
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr, f"损坏 JSON 不应输出裸 traceback: {r.stderr[-200:]}")
        parsed = json.loads(r.stdout)
        self.assertIsInstance(parsed, dict)
        self.assertIn("error", parsed)

    def test_d101_launcher_encoding_strict_and_j102_write_encrypted_file_removed_and_j103_mutex(self):
        import install

        self.assertFalse(hasattr(dpapi, "write_encrypted_file"), "J-102: 仅测试引用的 write_encrypted_file 应已删除")
        self.assertTrue(hasattr(install, "_encode_launcher_bytes"), "install.py 应提供 _encode_launcher_bytes 编码校验函数")
        with self.assertRaises(Exception):
            install._encode_launcher_bytes("set X=中文\n", codec="ascii")
        raw = install._encode_launcher_bytes("set PYTHONPATH=D:\\工具\\lib\n")
        self.assertTrue(isinstance(raw, bytes) and len(raw) > 0)

        with self.assertRaises(DWTKError):
            cli.tool_args_to_argv("remove", {"restore": "a.json", "purge": "b.json"})
        m = next(x for x in cli._build_tools_manifest() if x["name"] == "remove")
        by_name = {p["name"]: p for p in m["parameters"]}
        self.assertTrue(by_name.get("restore", {}).get("mutex_with") or by_name.get("restore", {}).get("mutually_exclusive"), "remove manifest 未披露互斥关系")


if __name__ == "__main__":
    unittest.main()
