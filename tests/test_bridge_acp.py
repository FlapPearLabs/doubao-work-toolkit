# -*- coding: utf-8 -*-
import io
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dwtk import bridge  # noqa: E402
from dwtk.acp import ACPServer, _extract_prompt_text, build_client_config  # noqa: E402


class FakeBridge:
    def __init__(self, account=None):
        self.account = account

    def _resolve_profile(self):
        return self.account or "主号", {}

    def resolve_account(self):
        return self._resolve_profile()

    def prompt(self, text, session_id=None, conversation_id=None, timeout=None, cwd=None, on_chunk=None, on_status=None, cancel_event=None):
        self.last_cwd = cwd
        if on_status:
            on_status("工具/步骤: 查询本机时间")
        if on_chunk:
            on_chunk("收到")
            time.sleep(0.05)
            if cancel_event is not None and cancel_event.is_set():
                return {"account": self.account or "主号", "session_id": session_id, "conversation_id": "12345", "text": "收到", "steps": [], "duration_seconds": 0.1, "stop_reason": "cancelled", "timed_out": False}
            on_chunk("任务")
        return {
            "account": self.account or "主号",
            "session_id": session_id,
            "conversation_id": "12345",
            "text": "收到任务",
            "steps": ["查询本机时间"],
            "duration_seconds": 0.1,
            "stop_reason": "end_turn",
            "timed_out": False,
        }

    def close(self, stop_instance=False):
        pass


class _PipeIn:
    """队列支撑的 readline 流，模拟保持打开的 stdin。"""

    def __init__(self):
        self.q = queue.Queue()

    def push(self, obj: dict):
        self.q.put(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")

    def close_input(self):
        self.q.put(b"")

    def readline(self):
        return self.q.get(timeout=10)


def _read_ndjson_lines(buf: io.BytesIO):
    out = []
    for line in buf.getvalue().decode("utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


class BridgeAndACPTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dwtk_bridge_test_"))
        self._old_home = os.environ.get("DWTK_HOME")
        os.environ["DWTK_HOME"] = str(self.tmp / "home")

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("DWTK_HOME", None)
        else:
            os.environ["DWTK_HOME"] = self._old_home
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_common_delta(self):
        self.assertEqual(bridge.common_delta("", "你好"), "你好")
        self.assertEqual(bridge.common_delta("你好", "你好世界"), "世界")
        self.assertEqual(bridge.common_delta("abc", "xyz"), "xyz")

    def test_session_record_roundtrip(self):
        rec = bridge.create_session_record("主号", cwd="C:\\work")
        rec["conversation_id"] = "999888"
        bridge.save_session_record(rec)
        loaded = bridge.get_session_record(rec["session_id"])
        self.assertEqual(loaded["conversation_id"], "999888")
        self.assertEqual(loaded["cwd"], "C:\\work")

    def test_extract_prompt_text(self):
        blocks = [
            {"type": "text", "text": "第一段"},
            {"type": "text", "text": "第二段"},
            {"type": "resource", "resource": {"uri": "file:///a.txt", "text": "文件内容"}},
        ]
        self.assertEqual(_extract_prompt_text(blocks), "第一段\n\n第二段\n\n文件内容")

    def test_acp_end_to_end_ndjson_and_stdout_clean(self):
        pipe_in = _PipeIn()
        out = io.BytesIO()
        server = ACPServer(
            account="主号",
            in_stream=pipe_in,
            out_stream=out,
            bridge_factory=lambda acct: FakeBridge(acct),
        )
        t = threading.Thread(target=server.serve, daemon=True)
        t.start()

        pipe_in.push({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}})
        pipe_in.push({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "C:\\test", "mcpServers": []}})

        # 轮询直到拿到 session/new 响应
        deadline = time.time() + 5
        sid = None
        while time.time() < deadline and not sid:
            for m in _read_ndjson_lines(out):
                if m.get("id") == 2:
                    sid = m["result"]["sessionId"]
            if not sid:
                time.sleep(0.05)
        self.assertTrue(sid)

        pipe_in.push({"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "查一下时间"}]}})
        deadline = time.time() + 5
        prompt_done = False
        while time.time() < deadline and not prompt_done:
            for m in _read_ndjson_lines(out):
                if m.get("id") == 3:
                    prompt_done = True
                    self.assertEqual(m["result"]["stopReason"], "end_turn")
                    self.assertEqual(m["result"]["_meta"]["conversationId"], "12345")
            if not prompt_done:
                time.sleep(0.05)
        self.assertTrue(prompt_done)

        pipe_in.push({"jsonrpc": "2.0", "id": 4, "method": "nonexistent/method", "params": {}})
        deadline = time.time() + 3
        found_err = False
        while time.time() < deadline and not found_err:
            for m in _read_ndjson_lines(out):
                if m.get("id") == 4 and m.get("error", {}).get("code") == -32601:
                    found_err = True
            if not found_err:
                time.sleep(0.05)
        self.assertTrue(found_err)

        pipe_in.close_input()
        t.join(timeout=8)
        self.assertFalse(t.is_alive())

        msgs = _read_ndjson_lines(out)
        updates = [m for m in msgs if m.get("method") == "session/update"]
        answer_text = "".join(
            u["params"]["update"]["content"]["text"]
            for u in updates
            if u["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        )
        self.assertEqual(answer_text, "收到任务")

    def test_build_client_config(self):
        cfg = build_client_config(account="主号", python_exe=r"D:\python\python.exe")
        self.assertEqual(cfg["command"], r"D:\python\python.exe")
        self.assertIn("acp", cfg["args"])
        self.assertIn("--account", cfg["args"])
        self.assertIn("PYTHONPATH", cfg["env"])


if __name__ == "__main__":
    unittest.main()
