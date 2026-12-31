# -*- coding: utf-8 -*-
"""ACP (Agent Client Protocol) stdio Server：把豆包工作原生任务桥接成标准 ACP Agent。

传输：标准输入/标准输出，按行分隔的 JSON-RPC 2.0（NDJSON，UTF-8）。
注意：stdout 只写协议帧；任何日志或第三方输出一律重定向到 stderr。

支持方法：
- initialize / authenticate / ping
- session/new、session/load、session/resume
- session/prompt（并发工作线程执行，流式推送 session/update 的 agent_message_chunk）
- session/cancel（通知，中断对应会话正在执行的任务）
- session/set_mode、session/set_model（兼容空响应）
"""

import json
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from . import VERSION, vault
from .bridge import BridgeClient, BridgeError, create_session_record, get_session_record, save_session_record
from .paths import CLIArgumentParser, DWTKError, home_dir

PROTOCOL_VERSION = 1


def _extract_prompt_text(blocks) -> str:
    parts = []
    if not isinstance(blocks, list):
        return ""
    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type")
        if btype == "text":
            parts.append(str(b.get("text") or ""))
        elif btype == "resource":
            res = b.get("resource") or {}
            if isinstance(res, dict) and res.get("text"):
                parts.append(str(res.get("text")))
            elif isinstance(b.get("text"), str):
                parts.append(b["text"])
        elif btype == "resource_link":
            uri = b.get("uri")
            if uri:
                parts.append(f"[资源] {uri}")
    return "\n\n".join(p for p in parts if p.strip()).strip()


class _StderrProxy:
    """把意外写到 sys.stdout 的内容改道到 stderr，确保 stdout 只输出协议帧。"""

    encoding = "utf-8"

    def __init__(self, err_stream):
        self._err = err_stream

    def write(self, s):
        self._err.write(s)
        self._err.flush()
        return len(s)

    def flush(self):
        self._err.flush()

    def isatty(self):
        return False


class ACPServer:
    def __init__(
        self,
        account: Optional[str] = None,
        permission: str = "allow",
        visible: bool = False,
        timeout: float = 600.0,
        keep_alive: bool = False,
        in_stream=None,
        out_stream=None,
        bridge_factory=None,
    ):
        self.default_account = account
        self.permission = permission
        self.visible = visible
        self.timeout = timeout
        self.keep_alive = keep_alive

        # 优先使用二进制流，避免 Windows 文本模式编码/换行干扰 NDJSON
        self.in_bin = getattr(in_stream or sys.stdin, "buffer", None) or (in_stream or sys.stdin)
        self.out_bin = getattr(out_stream or sys.stdout, "buffer", None) or (out_stream or sys.stdout)
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()

        self.sessions = {}          # session_id -> {"record": dict, "bridge": BridgeClient, "lock": threading.Lock()}
        self.cancel_events = {}     # session_id -> threading.Event
        self.workers = []           # 正在运行的 prompt 线程
        self.bridge_factory = bridge_factory or self._default_bridge_factory

    def _resolved_server_account(self) -> Optional[str]:
        """解析本 ACP 服务实际服务的默认账号别名：显式 --account 优先，未指定时按主号/唯一/最早账号解析。"""
        if self.default_account:
            try:
                return vault.select_profile(self.default_account)[0]
            except Exception:
                return self.default_account
        try:
            return vault.select_profile(None)[0]
        except Exception:
            return None

    def _session_matches_server_account(self, rec_or_account) -> bool:
        """统一走 vault.session_belongs_to_account 判定会话是否属于本 ACP 服务的账号（J-101 / P-103）。"""
        rec = rec_or_account if isinstance(rec_or_account, dict) else {"account": rec_or_account}
        srv_alias = self._resolved_server_account() or self.default_account
        return bool(vault.session_belongs_to_account(rec, srv_alias)[0])

    def _default_bridge_factory(self, account: Optional[str]) -> BridgeClient:
        return BridgeClient(
            account=account or self.default_account,
            permission=self.permission,
            visible=self.visible,
            timeout=self.timeout,
        )

    # ---------- 协议帧收发 ----------

    def send(self, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with self._write_lock:
            self.out_bin.write(raw)
            self.out_bin.flush()

    def _reply_ok(self, req_id, result: dict) -> None:
        self.send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _reply_err(self, req_id, code: int, message: str, data=None) -> None:
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self.send({"jsonrpc": "2.0", "id": req_id, "error": err})

    def _notify_update(self, session_id: str, update: dict) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": session_id, "update": update},
            }
        )

    def _send_chunk(self, session_id: str, text: str, thought: bool = False) -> None:
        if not text:
            return
        self._notify_update(
            session_id,
            {
                "sessionUpdate": "agent_thought_chunk" if thought else "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        )

    # ---------- 方法处理 ----------

    def handle_request(self, method: str, params: dict, req_id) -> bool:
        """处理非 prompt 类请求（同步）。返回 True 表示已识别方法。"""
        if method in ("initialize", "ping"):
            self._reply_ok(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "agentCapabilities": {
                        "loadSession": True,
                        "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                        "mcpCapabilities": {"http": False, "sse": False},
                    },
                    "agentInfo": {"name": "doubao-work-toolkit", "title": "Doubao Work (豆包工作)", "version": VERSION},
                    "authMethods": [],
                },
            )
            return True

        if method == "authenticate":
            self._reply_ok(req_id, {})
            return True

        if method == "session/new":
            _meta = params.get("_meta") or {}
            meta_acct = str(_meta.get("account") or "").strip()
            srv_acct = self._resolved_server_account()
            # 一个 ACP 进程只绑定一个服务账号：_meta.account 若显式指定其他账号，当场明确拒绝，不产生半接通的 sessionId
            if meta_acct and srv_acct and vault.canonical_account_identity(meta_acct) != vault.canonical_account_identity(srv_acct):
                self._reply_err(
                    req_id,
                    -32602,
                    f"session/new 的 _meta.account（'{meta_acct}'）与当前 ACP 服务绑定账号（'{srv_acct}'）不一致；"
                    f"当前服务固定服务 '{srv_acct}'，如需使用 '{meta_acct}' 请以 --account {meta_acct} 启动新的 ACP 服务",
                )
                return True
            acct = meta_acct or self.default_account or srv_acct
            bridge = self.bridge_factory(acct)
            try:
                alias, bprof = bridge.resolve_account()
            except Exception:
                alias, bprof = (acct or srv_acct or ""), {}
            alias = str(alias or srv_acct or "").strip()
            if not alias:
                self._reply_err(req_id, -32602, "未能解析会话所属账号（账号库为空且未指定 --account），请先登录账号或指定 --account")
                return True
            rec = create_session_record(alias, cwd=params.get("cwd"), title="")
            b_uid = str((bprof or {}).get("uid") or "").strip() if isinstance(bprof, dict) else ""
            if b_uid:
                rec["uid"] = b_uid
            try:
                save_session_record(rec)
            except Exception:
                pass
            with self._state_lock:
                self.sessions[rec["session_id"]] = {"record": rec, "bridge": bridge, "lock": threading.Lock()}
            self._reply_ok(req_id, {"sessionId": rec["session_id"]})
            return True

        if method in ("session/load", "session/resume"):
            sid = params.get("sessionId") or ""
            rec = get_session_record(sid)
            if rec is None:
                self._reply_err(req_id, -32602, f"未知 sessionId: {sid}")
                return True
            if not self._session_matches_server_account(rec):
                srv_show = self._resolved_server_account() or self.default_account or "(未解析)"
                self._reply_err(
                    req_id, -32602,
                    f"会话 {sid} 属于账号 '{rec.get('account') or rec.get('uid')}'，与当前 ACP 服务账号 '{srv_show}' 不一致或归属为空，拒绝加载",
                )
                return True
            with self._state_lock:
                if sid not in self.sessions:
                    self.sessions[sid] = {
                        "record": rec,
                        "bridge": self.bridge_factory(rec.get("account") or self.default_account),
                        "lock": threading.Lock(),
                    }
            self._reply_ok(req_id, {})
            return True

        if method in ("session/set_mode", "session/set_model"):
            self._reply_ok(req_id, {})
            return True

        return False

    def handle_prompt(self, req_id, params: dict) -> None:
        sid = params.get("sessionId") or ""
        prompt_blocks = params.get("prompt") or []
        text = _extract_prompt_text(prompt_blocks)
        if not text:
            self._reply_err(req_id, -32602, "prompt 中未包含可识别的文本内容")
            return

        with self._state_lock:
            entry = self.sessions.get(sid)
            if entry is None:
                rec = get_session_record(sid)
                if rec is None:
                    self._reply_err(req_id, -32602, f"未知 sessionId（请先调用 session/new 或 session/load）: {sid}")
                    return
                entry = {
                    "record": rec,
                    "bridge": self.bridge_factory(rec.get("account") or self.default_account),
                    "lock": threading.Lock(),
                }
                self.sessions[sid] = entry
            if not self._session_matches_server_account(entry["record"]):
                srv_show = self._resolved_server_account() or self.default_account or "(未解析)"
                self._reply_err(
                    req_id, -32602,
                    f"会话 {sid} 属于账号 '{entry['record'].get('account') or entry['record'].get('uid')}'，与当前 ACP 服务账号 '{srv_show}' 不一致或归属为空",
                )
                return
            if not entry["lock"].acquire(blocking=False):
                self._reply_err(req_id, -32000, "该会话已有正在执行的任务，请等待完成或先取消")
                return
            cancel_ev = threading.Event()
            self.cancel_events[sid] = cancel_ev

        def _run():
            bridge: BridgeClient = entry["bridge"]
            last_status = [""]

            def _on_status(m: str):
                m = (m or "").strip()
                if m and m != last_status[0]:
                    last_status[0] = m
                    self._send_chunk(sid, f"{m}\n", thought=True)

            try:
                rec = entry["record"]
                res = bridge.prompt(
                    text,
                    session_id=sid,
                    conversation_id=rec.get("conversation_id"),
                    timeout=self.timeout,
                    cwd=rec.get("cwd"),
                    on_chunk=lambda d: self._send_chunk(sid, d, thought=False),
                    on_status=_on_status,
                    cancel_event=cancel_ev,
                )
                # 更新本地缓存的 conversation_id
                rec["conversation_id"] = res.get("conversation_id") or rec.get("conversation_id")

                self._reply_ok(
                    req_id,
                    {
                        "stopReason": res.get("stop_reason") or "end_turn",
                        "_meta": {
                            "conversationId": res.get("conversation_id") or "",
                            "durationSeconds": res.get("duration_seconds") or 0,
                            "timedOut": bool(res.get("timed_out")),
                            "account": res.get("account") or "",
                        },
                    },
                )
            except (DWTKError, BridgeError) as e:
                self._reply_err(req_id, -32603, str(e))
            except Exception as e:
                self._reply_err(req_id, -32603, f"豆包工作任务执行异常: {type(e).__name__}: {e}")
            finally:
                entry["lock"].release()
                with self._state_lock:
                    self.cancel_events.pop(sid, None)

        t = threading.Thread(target=_run, name=f"acp-prompt-{sid[:8]}", daemon=True)
        with self._state_lock:
            self.workers.append(t)
        t.start()

    def dispatch(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        method = msg.get("method")
        req_id = msg.get("id")
        has_id = "id" in msg
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if not method:
            # 客户端对我们发出的请求（如 session/request_permission）的响应，暂不需要处理
            return

        if method == "session/cancel":
            sid = params.get("sessionId") or ""
            with self._state_lock:
                ev = self.cancel_events.get(sid)
            if ev is not None:
                ev.set()
            if has_id:
                self._reply_ok(req_id, {})
            return

        if method == "session/prompt" and has_id:
            self.handle_prompt(req_id, params)
            return

        if has_id:
            try:
                if self.handle_request(method, params, req_id):
                    return
            except Exception as e:
                self._reply_err(req_id, -32603, f"{type(e).__name__}: {e}")
                return
            self._reply_err(req_id, -32601, f"Method not found: {method}")

    def shutdown(self) -> None:
        with self._state_lock:
            events = list(self.cancel_events.values())
            bridges = [e["bridge"] for e in self.sessions.values()]
            workers = list(self.workers)
        for ev in events:
            ev.set()
        deadline = time.monotonic() + 6.0
        for t in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(timeout=remaining)
        if not self.keep_alive:
            for b in bridges:
                try:
                    b.close(stop_instance=True)
                except Exception:
                    pass

    def serve(self) -> int:
        # 把 sys.stdout 重定向到 stderr，杜绝任何模块 print 污染协议流
        real_stdout = sys.stdout
        sys.stdout = _StderrProxy(sys.stderr)
        try:
            while True:
                line = self.in_bin.readline()
                if not line:
                    break
                if isinstance(line, str):
                    line = line.encode("utf-8", "replace")
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except Exception as e:
                    self._reply_err(None, -32700, f"JSON 解析失败: {e}")
                    continue
                self.dispatch(msg)
            self.shutdown()
            return 0
        finally:
            sys.stdout = real_stdout


def build_client_config(command: Optional[str] = None, args=None, account: Optional[str] = None, python_exe: Optional[str] = None) -> dict:
    """生成 ACP 客户端（如 Zed / OpenCode / 其他支持 ACP 的 Agent）配置示例。"""
    from .paths import home_dir as _hd
    from .paths import stable_python_exe

    lib_dir = _hd() / "lib"
    if not (lib_dir / "dwtk" / "acp.py").is_file():
        lib_dir = Path(__file__).resolve().parent.parent

    if command and args is not None:
        cmd = command
        full_args = list(args)
    else:
        cmd = str(python_exe or stable_python_exe())
        full_args = ["-m", "dwtk.cli", "acp"]
        if account:
            full_args += ["--account", account]

    return {
        "command": cmd,
        "args": full_args,
        "env": {"PYTHONPATH": str(lib_dir), "PYTHONIOENCODING": "utf-8"},
    }


def main(argv=None) -> int:
    # ACP 的 stdout 是 NDJSON 协议通道：任何参数错误只能写 stderr 并返回退出码 1，绝不向 stdout 打 usage 或 JSON
    ap = CLIArgumentParser(prog="dwtool acp", description="以 ACP stdio 服务方式启动豆包工作原生任务桥")
    ap.add_argument("--account", "-a", default=None, help="绑定的已保存账号别名（默认主号或唯一账号；session/new 的 _meta.account 仅允许与该绑定账号一致）")
    ap.add_argument("--permission", default="allow", choices=["allow", "deny", "manual"], help="遇到客户端内工具权限确认时的策略")
    ap.add_argument("--visible", action="store_true", help="使用可见窗口（默认 headless 后台运行）")
    ap.add_argument("--timeout", type=float, default=600.0, help="单次任务最长执行秒数（默认 600）")
    ap.add_argument("--keep-alive", action="store_true", help="ACP 服务退出时保留后台豆包工作实例")
    try:
        args = ap.parse_args(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return 0 if code == 0 else 1
    except DWTKError as e:
        print(f"[dwtool-acp] 参数错误: {e}", file=sys.stderr, flush=True)
        return 1

    # 日志写 stderr
    print(f"[dwtool-acp] 启动 ACP stdio 服务，账号={args.account or '(自动选择)'}，权限策略={args.permission}", file=sys.stderr, flush=True)
    server = ACPServer(
        account=args.account,
        permission=args.permission,
        visible=args.visible,
        timeout=args.timeout,
        keep_alive=args.keep_alive,
    )
    try:
        return server.serve()
    except KeyboardInterrupt:
        server.shutdown()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
