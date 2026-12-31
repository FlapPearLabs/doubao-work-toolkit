# -*- coding: utf-8 -*-
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dwtk import checkin, dpapi, login, process, vault, workspace  # noqa: E402
from dwtk.paths import DWTKError, sanitize_alias  # noqa: E402


class ToolkitTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dwtk_test_"))
        self._old_home = os.environ.get("DWTK_HOME")
        os.environ["DWTK_HOME"] = str(self.tmp / "home")
        from dwtk.paths import ensure_home

        ensure_home()

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("DWTK_HOME", None)
        else:
            os.environ["DWTK_HOME"] = self._old_home
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _mk_profile_dir(self, slug: str, with_skills: bool = False) -> Path:
        udd = self.tmp / "home" / "profiles" / slug / "User Data"
        (udd / "Default").mkdir(parents=True, exist_ok=True)
        (udd / "Default" / "marker.txt").write_text(f"profile-{slug}", encoding="utf-8")
        if with_skills:
            s = udd / "Default" / ".doubaowork" / "skills"
            s.mkdir(parents=True, exist_ok=True)
            (s / "my_skill.md").write_text("original-skill", encoding="utf-8")
        return udd


class TestDPAPI(ToolkitTestBase):
    def test_roundtrip_and_no_plaintext_on_disk(self):
        secret = "sessionid=机密token_123456789; Domain=.doubao.com".encode("utf-8")
        enc = dpapi.protect_bytes(secret)
        self.assertIsInstance(enc, bytes)
        self.assertNotIn(b"123456789", enc)
        self.assertEqual(dpapi.unprotect_bytes(enc), secret)

        f = self.tmp / "vault" / "test.dpapi"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(dpapi.protect_bytes(secret))
        self.assertNotIn(b"123456789", f.read_bytes())
        self.assertEqual(dpapi.unprotect_bytes(f.read_bytes()), secret)


class TestVaultAndTombstones(ToolkitTestBase):
    def test_same_uid_smooth_update_and_alias_conflict(self):
        udd1 = self._mk_profile_dir("slug1")
        udd2 = self._mk_profile_dir("slug2")
        a1, p1 = vault.add_or_update_profile("主号", udd1, uid="10001", nickname="甲")
        self.assertEqual(a1, "主号")
        # 同一 uid 换别名录入 -> 更新原档案而不是新建重复档案
        a2, p2 = vault.add_or_update_profile("副别名", udd1, uid="10001", nickname="甲更新")
        self.assertEqual(a2, "主号")
        self.assertEqual(vault.load_profiles()[ "主号" ]["nickname"], "甲更新")

        # 不同 uid 抢占同别名 -> 自动改名，不覆盖原账号
        a3, p3 = vault.add_or_update_profile("主号", udd2, uid="20002", nickname="乙")
        self.assertNotEqual(a3, "主号")
        self.assertEqual(vault.load_profiles()["主号"]["uid"], "10001")
        self.assertEqual(p3["uid"], "20002")

    def test_remove_tombstone_and_restore(self):
        udd = self._mk_profile_dir("accA")
        vault.add_or_update_profile("A号", udd, uid="30003", nickname="A")
        # 假装修改后的 profile 目录进入回收站
        alias = vault.remove_to_trash("A号")
        self.assertIsNotNone(alias)
        self.assertFalse(udd.exists(), "remove 后原 Profile 目录应已整体归档移动")
        self.assertTrue(vault.is_tombstoned_uid("30003"))

        with self.assertRaises(DWTKError):
            vault.add_or_update_profile("A号", self._mk_profile_dir("newA"), uid="30003")
        # 显式允许墓碑才能入库
        vault.add_or_update_profile("A号", self._mk_profile_dir("newA"), uid="30003", allow_tombstone=True)
        # 清理掉刚加的以便测试 restore
        vault.load_profiles()
        vault.save_profiles({})

        trash_list = vault.list_trash()
        self.assertEqual(len(trash_list), 1)
        restored_alias = vault.restore_from_trash(trash_list[0]["trash_name"])
        self.assertEqual(restored_alias, "A号")
        self.assertFalse(vault.is_tombstoned_uid("30003"))
        self.assertTrue((udd / "Default" / "marker.txt").is_file())


class TestScheduleModule(ToolkitTestBase):
    def test_parse_task_xml_logon(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Triggers>'
            '<LogonTrigger><StartBoundary>2026-12-30T00:00:00</StartBoundary></LogonTrigger></Triggers>'
            '<Actions><Exec><Command>C:\\Python312\\pythonw.exe</Command>'
            '<Arguments>"C:\\Users\\x\\.doubaowork-toolkit\\lib\\scheduled_entry.py"</Arguments></Exec></Actions></Task>'
        )
        from dwtk import schedule
        info = schedule._parse_task_xml(xml)
        self.assertEqual(info["trigger_type"], "logon")
        self.assertEqual(info["command"], "C:\\Python312\\pythonw.exe")
        self.assertIn("scheduled_entry.py", info["arguments"])

    def test_install_task_targets_lib_not_repo(self):
        from dwtk import schedule
        fake_lib = Path("C:/Users/x/.doubaowork-toolkit/lib")
        with mock.patch.object(schedule, "runtime_lib_dir", return_value=fake_lib), \
             mock.patch.object(schedule, "_entry_script", return_value=fake_lib / "scheduled_entry.py"), \
             mock.patch.object(schedule, "sync_runtime_package", return_value=fake_lib), \
             mock.patch.object(schedule, "_pythonw_exe", return_value=Path("C:/Python312/pythonw.exe")), \
             mock.patch.object(schedule, "_run_powershell", return_value=type("R", (), {"returncode": 0, "stderr": b"", "stdout": b""})()), \
             mock.patch.object(schedule.subprocess, "run", return_value=type("R", (), {"returncode": 1, "stderr": b"", "stdout": b""})()):
            r = schedule.install_task()
        cmdline = f"{r['command']} {r['arguments']}"
        self.assertIn("scheduled_entry.py", cmdline)
        self.assertIn("pythonw.exe", cmdline)
        self.assertNotIn("chats\\", cmdline)

    def test_wait_for_network_retries(self):
        from dwtk import schedule
        seq = [False, False, True]
        with mock.patch.object(schedule, "is_network_reachable", side_effect=lambda **kw: seq.pop(0)), \
             mock.patch("time.sleep", return_value=None):
            ok = schedule.wait_for_network(timeout_s=10, interval_s=1, log_fn=lambda *a: None)
        self.assertTrue(ok)


class TestCheckinLogic(ToolkitTestBase):
    def test_classify_official_result(self):
        st, msg = checkin.classify_official_result({"ok": True, "data": {"checked_in": True, "idempotent": False, "reward_status": 3, "reward_amount": 200, "continuous_days": 1, "reward_type": "quota_grant"}})
        self.assertEqual(st, "success")
        self.assertIn("200", msg)
        st2, _ = checkin.classify_official_result({"ok": True, "data": {"checked_in": True, "idempotent": True, "reward_status": 3, "continuous_days": 1}})
        self.assertEqual(st2, "already")
        st3, _ = checkin.classify_official_result({"ok": True, "data": {"checked_in": True, "reward_status": 4}})
        self.assertEqual(st3, "failed")
        st4, msg4 = checkin.classify_official_result({"ok": False, "message": "系统错误"})
        self.assertEqual(st4, "failed")
        self.assertIn("系统错误", msg4)

    def test_classify_checkin_response(self):
        self.assertEqual(checkin.classify_checkin_response({"http_status": 200, "code": 0, "data": {"checked_in": True}})[0], "success")
        self.assertEqual(checkin.classify_checkin_response({"http_status": 200, "code": 0, "data": {"checked_in": False}})[0], "failed")
        self.assertEqual(checkin.classify_checkin_response({"http_status": 403, "code": 100, "msg": "forbidden"})[0], "failed")
        self.assertEqual(checkin.classify_checkin_response({"http_status": 200, "code": 0, "data": {}})[0], "uncertain")

    def test_find_campaign_code(self):
        data = {"cards": [{"extra": {"campaignGroupCode": "pc_daily_credit_2026"}}]}
        self.assertEqual(checkin._find_campaign_code(data), "pc_daily_credit_2026")


class TestLoginIdentity(ToolkitTestBase):
    def test_extract_identity_nested_and_fallback(self):
        r1 = {"code": 0, "data": {"user_info": {"user_id": "987654321", "nickname": "小明"}}}
        self.assertEqual(login.extract_identity(r1), ("987654321", "小明"))
        # 无数字 user_id 时不应把 sec_uid 字符串误当 uid
        r2 = {"code": 0, "data": {"sec_user_id": "MS4wLjABAAAA1234567890"}}
        uid, _ = login.extract_identity(r2)
        self.assertIsNone(uid)

    def test_alias_sanitize(self):
        self.assertEqual(sanitize_alias("工作号-A"), "工作号-A")
        with self.assertRaises(DWTKError):
            sanitize_alias("all")
        with self.assertRaises(DWTKError):
            sanitize_alias("---")

    def test_extract_switch_quoting_variants(self):
        path = r"C:\Users\test name\.doubaowork-toolkit\profiles\acc1\User Data"
        variants = [
            f'D:\\豆包\\DoubaoWork.exe "--user-data-dir={path}" --remote-debugging-port=12345',
            f'D:\\豆包\\DoubaoWork.exe --user-data-dir="{path}" --remote-debugging-port=12345',
        ]
        path_nospace = r"C:\Users\test\.doubaowork-toolkit\profiles\acc1\User"
        variants.append(f'D:\\DoubaoWork.exe --user-data-dir={path_nospace} --remote-debugging-port=12345')
        self.assertEqual(process.extract_switch(variants[0], "user-data-dir"), path)
        self.assertEqual(process.extract_switch(variants[1], "user-data-dir"), path)
        self.assertEqual(process.extract_switch(variants[2], "user-data-dir"), path_nospace)
        for v in variants:
            self.assertEqual(process.extract_switch(v, "remote-debugging-port"), "12345")

    def test_unauth_user_id_zero_rejected(self):
        # 实测未登录响应形状：user_id=0, name=account_info_error，不应被误判为已登录
        fake_resp = {
            "http_status": 200,
            "json": {"data": {"error_code": 13, "name": "account_info_error", "user_id": 0}, "message": "error"},
        }
        fake_resp.update(fake_resp["json"])
        self.assertEqual(login.extract_identity(fake_resp), (None, ""))


class TestWorkspaceJunction(ToolkitTestBase):
    def test_apply_backup_and_rollback_no_data_loss(self):
        udd = self._mk_profile_dir("ws1", with_skills=True)
        prof = {"alias": "ws1", "user_data_dir": str(udd)}
        meta = workspace.workspace_init(shared_dir=str(self.tmp / "shared_ws"))
        shared_skills = Path(meta["shared_skills_dir"])
        (shared_skills / "shared_skill.md").write_text("shared", encoding="utf-8")

        # 运行中拒绝改链接
        with mock.patch.object(process, "find_running_instance", return_value={"pid": 999}):
            with self.assertRaises(DWTKError):
                workspace.apply_for_profile(prof)

        with mock.patch.object(process, "find_running_instance", return_value=None):
            r = workspace.apply_for_profile(prof)
            link = workspace.link_path_for(prof)
            self.assertTrue(r["changed"])
            self.assertTrue(workspace.is_junction(link))
            # 链接内能看到共享目录内容，而原文件在备份中完整保留
            self.assertTrue((link / "shared_skill.md").is_file())
            # 再 apply 一次应幂等
            r2 = workspace.apply_for_profile(prof)
            self.assertFalse(r2["changed"])
            rb = workspace.rollback_profile("ws1", prof)
            self.assertTrue(rb["rolled_back"])

        # 回滚后原目录内容恢复，且未被删除
        self.assertFalse(workspace.is_junction(link))
        self.assertEqual((link / "my_skill.md").read_text(encoding="utf-8"), "original-skill")
        self.assertTrue((shared_skills / "shared_skill.md").is_file())


if __name__ == "__main__":
    unittest.main()
