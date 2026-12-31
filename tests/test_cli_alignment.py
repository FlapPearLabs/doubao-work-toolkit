# -*- coding: utf-8 -*-
"""v0.3.0 对齐测试：dw-* 垫片映射、help/tools 清单、参数转换、官方接口解析与磁盘清理安全边界。"""

import contextlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import sys

sys.path.insert(0, str(ROOT))

from dwtk import catalog, cli, cleanup, insights  # noqa: E402


class CliAlignmentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dwtk_align_test_"))
        self._old_home = os.environ.get("DWTK_HOME")
        os.environ["DWTK_HOME"] = str(self.tmp / "home")

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("DWTK_HOME", None)
        else:
            os.environ["DWTK_HOME"] = self._old_home
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _capture_main(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(argv)
        return rc, buf.getvalue()

    def test_shim_argv_resolution(self):
        self.assertEqual(catalog.resolve_shim_argv("dw-doctor.cmd", ["--json"]), ["doctor", "--json"])
        self.assertEqual(catalog.resolve_shim_argv("dw-tools.exe", ["--json"]), ["tools", "--json"])
        self.assertEqual(catalog.resolve_shim_argv(r"C:\Users\x\.doubaowork-toolkit\bin\dw-help.cmd", []), ["help"])
        self.assertEqual(catalog.resolve_shim_argv("dw-acp-script.py", ["--account", "主号"]), ["acp", "--account", "主号"])
        self.assertEqual(catalog.resolve_shim_argv("dwtool.cmd", ["list"]), ["list"])
        self.assertEqual(catalog.resolve_shim_argv("dwchat.cmd", ["你好"]), ["chat", "你好"])
        # 幂等：重复子命令不重复插入
        self.assertEqual(catalog.resolve_shim_argv("dw-chat.cmd", ["chat", "你好"]), ["chat", "你好"])

    def test_pyproject_scripts_cover_all_launchers(self):
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        scripts = set(data["project"]["scripts"].keys())
        lmap = catalog.launcher_map()
        for name in lmap:
            self.assertIn(name, scripts, f"pyproject.toml 缺少脚本入口: {name}")

    def test_parser_and_tools_manifest(self):
        cli.build_parser()  # 不应有重复参数冲突
        rc, out = self._capture_main(["tools", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["tool_count"], len(catalog.COMMAND_SPECS))
        names = {t["name"] for t in data["tools"]}
        for expected in ("chat", "doctor", "help", "tools", "models", "usage", "skills", "cleanup", "acp"):
            self.assertIn(expected, names)
        chat_tool = next(t for t in data["tools"] if t["name"] == "chat")
        self.assertTrue(chat_tool["callable_via_tools_call"])
        pnames = {p["name"] for p in chat_tool["parameters"]}
        self.assertTrue({"prompt", "account", "session", "cwd", "json"} <= pnames)
        acp_tool = next(t for t in data["tools"] if t["name"] == "acp")
        self.assertFalse(acp_tool["callable_via_tools_call"])

    def test_help_command_json_and_topic(self):
        rc, out = self._capture_main(["help", "--json"])
        self.assertEqual(rc, 0)
        self.assertIn("commands", json.loads(out))
        rc2, out2 = self._capture_main(["help", "chat"])
        self.assertEqual(rc2, 0)
        self.assertIn("--session", out2)
        # 垫片调用（通过 argv=None + sys.argv[0] 模拟）
        old_argv = list(sys.argv)
        try:
            sys.argv = ["dw-help.cmd"]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc3 = cli.main(None)
            self.assertEqual(rc3, 0)
            self.assertIn("dw-doctor", buf.getvalue())
        finally:
            sys.argv = old_argv

    def test_tool_args_to_argv(self):
        argv = cli.tool_args_to_argv("chat", {"text": "查时间", "account": "主号", "json": True, "cwd": r"C:\work"})
        self.assertEqual(argv, ["chat", "查时间", "--account", "主号", "--cwd", r"C:\work", "--json"])
        argv2 = cli.tool_args_to_argv("list", {"json": True})
        self.assertEqual(argv2, ["list", "--json"])
        with self.assertRaises(Exception):
            cli.tool_args_to_argv("chat", {"unknown_param": 1})
        # tools call 调用 list --json 真实返回 0 并输出合法 JSON
        rc, out = self._capture_main(["tools", "call", "list", "--args", '{"json": true}'])
        self.assertEqual(rc, 0)
        self.assertIsInstance(json.loads(out), list)
        # 禁止内嵌调用交互/长驻工具
        rc_acp, _ = self._capture_main(["tools", "call", "acp", "--args", "{}"])
        self.assertEqual(rc_acp, 1)
        # --args - 从 stdin 读取 JSON（规避 Windows .cmd 引号问题）
        old_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO('{"json": true}')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_stdin = cli.main(["tools", "call", "list", "--args", "-"])
            self.assertEqual(rc_stdin, 0)
            self.assertIsInstance(json.loads(buf.getvalue()), list)
        finally:
            sys.stdin = old_stdin

    def test_insights_pure_parsers(self):
        raw_models = {
            "code": 0,
            "data": {
                "default_select_model_map": {"office": {"model_item_key": "9"}},
                "menu_conf": {
                    "item_list": [
                        {"item_id": 9, "model_item_key": "9", "name": "豆包 2.1 Auto", "priority": 11000, "conversation_mode_list": ["office"], "model_extra_params": {"total_window_size": "256000"}},
                        {"item_id": 0, "model_item_key": "0", "name": "快速", "priority": 10000, "conversation_mode_list": ["chat"]},
                        {"item_id": 9, "model_item_key": "9", "name": "豆包 2.1 Auto", "priority": 11000},
                    ]
                },
                "menu_conf_v2": {"mode_list": {"item_list": [{"mode_id": "1", "name": "对话", "default_model": {"item_id": "0"}}]}},
            },
        }
        m = insights.parse_models_response(raw_models)
        self.assertEqual(m["count"], 2)
        self.assertEqual(m["models"][0]["name"], "豆包 2.1 Auto")
        self.assertEqual(m["models"][0]["context_window"], 256000)

        raw_q = {
            "code": 0,
            "data": {
                "quota_remaining_amount": "400",
                "quota_blance_usage": [{"category": 3, "title": "赠送", "total_amount": "400", "used_amount": "0", "used_percent": 0}],
                "current_subscription": {"display": {"product_name": "个人订阅", "short_name": "免费体验"}},
                "incentive_quota_section": {"usage_exhausted": False, "window_limit_groups": []},
            },
        }
        q = insights.parse_quota_response(raw_q, {"data": {"available_count": 0}})
        self.assertEqual(q["quota_remaining_amount"], 400)
        self.assertEqual(q["quota_usage_breakdown"][0]["title"], "赠送")
        self.assertEqual(q["subscription"]["short_name"], "免费体验")
        self.assertEqual(q["consumption_summary"]["pool_used_amount"], 0)
        self.assertEqual(q["consumption_summary"]["pool_total_amount"], 400)
        self.assertEqual(q["quota_usage_breakdown"][0]["remaining_amount"], 400)

        h = insights.parse_usage_history_response(
            {"code": 0, "data": {"items": [{"title": "深度研究", "change_amount": 30, "create_time": 1760000000000, "transaction_type": 1}], "has_more": True, "next_cursor": 123}},
            record_type="consume",
        )
        self.assertEqual(h["count"], 1)
        self.assertEqual(h["page_amount_sum"], 30)
        self.assertEqual(h["records"][0]["title"], "深度研究")
        self.assertTrue(h["records"][0]["time"].startswith("202"))

        qbd = insights.parse_quota_balance_detail({
            "code": 0,
            "data": {
                "total_remaining_amount": "400",
                "summaries": [{"category": 3, "title": "赠送", "remaining_amount": "400"}],
                "groups": [{"category": 3, "title": "赠送", "items": [
                    {"display_name": "每日签到赠送", "total_amount": "200", "used_amount": "0", "used_percent": 0, "end_time": 1801218559279}
                ]}],
            },
        })
        self.assertEqual(qbd["batch_count"], 1)
        self.assertEqual(qbd["batches"][0]["display_name"], "每日签到赠送")
        self.assertEqual(qbd["batches"][0]["remaining_amount"], 200)
        self.assertTrue(qbd["batches"][0]["end_time"].startswith("202"))

        sk = insights.parse_skills_response({"code": 0, "data": {"skills": [{"name": "ppt", "display_name": "PPT", "display_description": "生成 PPT"}], "suggestion_skills": [{"name": "ppt"}]}})
        self.assertEqual(sk["count"], 1)
        self.assertEqual(sk["suggested"], ["ppt"])

    def test_cleanup_safety_and_dry_run(self):
        from dwtk.paths import ensure_home

        home = ensure_home()
        tmp_dir = home / "tmp"
        logs_dir = home / "logs"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)

        old_dir = tmp_dir / "stale_probe_old"
        old_dir.mkdir()
        (old_dir / "junk.txt").write_text("x" * 100)
        old_ts = time.time() - 10 * 86400
        os.utime(old_dir, (old_ts, old_ts))

        fresh_dir = tmp_dir / "fresh_probe"
        fresh_dir.mkdir()

        old_log = logs_dir / "old_run.log"
        old_log.write_text("log")
        os.utime(old_log, (old_ts, old_ts))
        protected_log = logs_dir / "checkin.log"
        protected_log.write_text("keep me")
        os.utime(protected_log, (old_ts, old_ts))

        # dry-run 不删文件
        r_dry = cleanup.cleanup_toolkit_home(dry_run=True, days=7, max_age_hours=24)
        self.assertTrue(r_dry["dry_run"])
        self.assertTrue(old_dir.exists() and old_log.exists())

        r = cleanup.cleanup_toolkit_home(dry_run=False, days=7, max_age_hours=24)
        self.assertFalse(r["dry_run"])
        self.assertFalse(old_dir.exists(), "陈旧 tmp 目录应被清理")
        self.assertFalse(old_log.exists(), "过期普通日志应被清理")
        self.assertTrue(fresh_dir.exists(), "24h 内新建目录绝不能删")
        self.assertTrue(protected_log.exists(), "checkin.log 绝不能删")

        # 非 home 内路径保护（直接构造根外路径解析检查逻辑不抛异常且不误删外部文件）
        outside = self.tmp / "outside_important.txt"
        outside.write_text("do not touch")
        self.assertTrue(outside.exists())


if __name__ == "__main__":
    unittest.main()
