# -*- coding: utf-8 -*-
"""豆包工作原生工作任务桥接（CLI / ACP 共用核心）。

不走豆包网页版聊天，而是直接驱动隔离 Profile 内的豆包工作原生界面
（doubaowork://doubaowork-chat/chat，原生本地运行 Agent，支持调用电脑工具执行命令）。

核心能力：
- 复用或拉起隔离 Profile 的 headless（或可见）实例，自动把日志与工作目录限定在 Toolkit Home 下；
- 会话 ID（桥接 session_id）与豆包工作原生会话 ID（conversation_id）双向映射并持久化；
- 发送 prompt、流式增量文本回调（供 ACP session/update 推送）、工具权限确认卡片策略、取消与超时；
- 并发安全：同一账号跨进程串行执行 prompt（文件锁），绝不抢占正在输入的其他调用方。
"""

import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from . import VERSION, cdp, process, vault
from .paths import DWTKError, atomic_write_json, ensure_home, file_lock, home_dir, read_json

NATIVE_CHAT_ROOT = "chrome://doubaowork-chat/chat"
NATIVE_CHAT_SCHEME_URL = "doubaowork://doubaowork-chat/chat"
EDITOR_SELECTOR = "div.tiptap.ProseMirror"


class BridgeError(DWTKError):
    """桥接执行失败。"""


def _sessions_path() -> Path:
    return home_dir() / "bridge_sessions.json"


def load_session_store() -> dict:
    data = read_json(_sessions_path(), {})
    return data if isinstance(data, dict) else {}


def get_session_record(session_id: str) -> Optional[dict]:
    rec = load_session_store().get(session_id)
    return rec if isinstance(rec, dict) else None


def save_session_record(rec: dict) -> None:
    with file_lock("bridge_sessions", timeout=15):
        data = load_session_store()
        rec = dict(rec)
        rec["updated_at"] = time.time()
        data[rec["session_id"]] = rec
        atomic_write_json(_sessions_path(), data)


def create_session_record(account: str, cwd: Optional[str] = None, title: Optional[str] = None) -> dict:
    rec = {
        "session_id": str(uuid.uuid4()),
        "account": account,
        "conversation_id": None,
        "cwd": cwd,
        "title": title or "",
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    save_session_record(rec)
    return rec


def common_delta(old: str, new: str) -> str:
    """返回 new 相对 old 的新增部分（若前缀不一致则返回完整 new）。"""
    if not old:
        return new
    if new.startswith(old):
        return new[len(old):]
    return new


_STATE_JS = r"""
(() => {
  const recvs = Array.from(document.querySelectorAll('[data-testid="receive_message"]'));
  const last = recvs[recvs.length - 1];
  let text = '';
  if (last) {
    const ttc = Array.from(last.querySelectorAll('[data-testid="message_text_content"]'));
    if (ttc.length) text = ttc.map(e => (e.innerText || '').trim()).filter(Boolean).join('\n\n');
    if (!text) {
      const md = last.querySelector('.md-box-root');
      if (md) text = (md.innerText || '').trim();
    }
  }
  const lastRaw = last ? (last.innerText || '') : '';
  const hasCopy = last ? !!last.querySelector('[data-testid="message_action_copy"]') : false;
  const busy = lastRaw.indexOf('正在工作') >= 0 || lastRaw.indexOf('已处理') >= 0 || (last && !hasCopy);
  const steps = [];
  if (last) {
    const pre = last.querySelector('[data-testid="preamble-elapsed"]');
    if (pre) {
      pre.innerText.split('\n').map(s => s.trim()).filter(Boolean).slice(0, 8).forEach(s => steps.push(s));
    }
  }
  const confirmBtns = [];
  for (const b of document.querySelectorAll('button')) {
    const t = (b.innerText || '').trim();
    if (!t || t.length > 24) continue;
    const r = b.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    if (/^(允许|允许本次|允许执行|允许运行|确认执行|确认允许|同意|本次会话允许|拒绝|不允许|取消执行)$/.test(t)) {
      confirmBtns.push(t);
    }
  }
  return {
    href: location.href,
    recvCount: recvs.length,
    text: text.trim(),
    hasCopy,
    busy,
    steps,
    confirmBtns
  };
})()
"""

_CLICK_PERMISSION_JS = r"""
(() => {
  const wanted = __WANTED__;
  const btns = Array.from(document.querySelectorAll('button'));
  for (const label of wanted) {
    for (const b of btns) {
      if ((b.innerText || '').trim() === label) {
        const r = b.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        b.click();
        return label;
      }
    }
  }
  return '';
})()
"""


class BridgeClient:
    """面向单个豆包工作账号的原生任务桥接客户端。"""

    def __init__(
        self,
        account: Optional[str] = None,
        permission: str = "allow",
        visible: bool = False,
        timeout: float = 300.0,
    ):
        if permission not in ("allow", "deny", "manual"):
            raise BridgeError(f"不支持的权限策略: {permission}（可选 allow / deny / manual）")
        self.account_query = account
        self.permission = permission
        self.visible = visible
        self.default_timeout = float(timeout)
        self._port: Optional[int] = None
        self._ws_url: Optional[str] = None
        self._target_id: Optional[str] = None
        self._owns_runtime = False

    # ---------- 基础信息 ----------

    def resolve_account(self) -> tuple:
        """公开接口：返回当前桥接客户端绑定的 (alias, profile_dict)。"""
        try:
            return vault.select_profile(self.account_query)
        except DWTKError as e:
            raise BridgeError(str(e)) from e

    def _resolve_profile(self):
        # 兼容内部旧调用，统一委托公开接口
        return self.resolve_account()

    def _ensure_native_target(self, force_navigate_url: Optional[str] = None) -> tuple:
        """确保隔离实例运行并定位原生 doubaowork-chat 页面 target，返回 (port, ws_url)。"""
        alias, prof = self._resolve_profile()
        udd = prof["user_data_dir"]
        extra = ["--disable-blink-features=AutomationControlled", "--window-size=1440,960"]
        info = process.launch_instance(udd, headless=not self.visible, startup_timeout=35, extra_args=extra)
        port = int(info["port"])
        if not info.get("already_running"):
            self._owns_runtime = True
        self._port = port

        # 若当前复用的是已存在的实例，且目标 target 已失效，重新查找
        ws_url = None
        targets = [t for t in cdp.list_targets(port) if t.get("type") == "page" and "doubaowork-chat" in (t.get("url") or "")]
        if self._target_id:
            for t in targets:
                if t.get("id") == self._target_id and t.get("webSocketDebuggerUrl"):
                    ws_url = t["webSocketDebuggerUrl"]
                    break
        if not ws_url and targets:
            # 优先选已在 chat 下的 target
            targets.sort(key=lambda t: 0 if "/chat" in (t.get("url") or "") else 1)
            t0 = targets[0]
            self._target_id = t0.get("id")
            ws_url = t0.get("webSocketDebuggerUrl")

        if not ws_url:
            target_url = force_navigate_url or NATIVE_CHAT_SCHEME_URL
            ws_url = cdp.create_background_target(port, target_url)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                for t in cdp.list_targets(port):
                    if t.get("webSocketDebuggerUrl") == ws_url:
                        self._target_id = t.get("id")
                        break
                if self._target_id:
                    break
                time.sleep(0.3)

        if force_navigate_url and ws_url:
            with cdp.CDPClient(ws_url, timeout=20) as c:
                c.call("Page.enable", {}, timeout=10)
                c.call("Page.navigate", {"url": force_navigate_url}, timeout=15)
            time.sleep(1.0)
            # 导航后 target id 不变，但部分客户端会替换 target，刷新一次
            for t in cdp.list_targets(port):
                if t.get("id") == self._target_id and t.get("webSocketDebuggerUrl"):
                    ws_url = t["webSocketDebuggerUrl"]
                    break

        self._ws_url = ws_url
        return port, ws_url

    def _eval(self, expr: str, timeout: float = 12.0):
        if not self._ws_url:
            self._ensure_native_target()
        return cdp.evaluate_ws(self._ws_url, expr, await_promise=False, timeout=timeout)

    def _wait_ready(self, expected_conv: Optional[str] = None, timeout_s: float = 45.0) -> None:
        deadline = time.monotonic() + timeout_s
        last_err = None
        while time.monotonic() < deadline:
            try:
                ok = self._eval(
                    "!!(document.querySelector(" + repr(EDITOR_SELECTOR) + ") && document.body && document.body.innerText.length > 10)",
                    timeout=8,
                )
                href = self._eval("location.href", timeout=8) or ""
                if ok and "doubaowork-chat" in href:
                    if expected_conv:
                        if str(expected_conv) in href:
                            return
                    else:
                        return
            except Exception as e:
                last_err = e
            time.sleep(1.0)
        raise BridgeError(f"豆包工作原生聊天界面加载超时: {last_err or '未找到输入框'}")

    def _open_conversation(self, conv_id: Optional[str]) -> int:
        """打开新工作任务或既有会话，并返回当前已渲染的 receive_message 基线数量。

        若界面已停留在目标会话则原地复用（避免 SPA 整页重载拖慢多轮追问）。
        """
        port, ws_url = self._ensure_native_target()
        try:
            cur_href = self._eval("location.href", timeout=6) or ""
        except Exception:
            cur_href = ""
        already_there = False
        if conv_id:
            already_there = f"/chat/{conv_id}" in cur_href
        else:
            already_there = cur_href.rstrip("/").endswith("/chat")

        if not already_there:
            url = f"{NATIVE_CHAT_ROOT}/{conv_id}" if conv_id else NATIVE_CHAT_ROOT
            with cdp.CDPClient(ws_url, timeout=25) as c:
                c.call("Page.enable", {}, timeout=10)
                c.call("Page.navigate", {"url": url}, timeout=15)
            self._wait_ready(expected_conv=conv_id, timeout_s=50)

        if not conv_id:
            # 点一次“新工作任务”确保干净上下文（与客户端快捷键 Ctrl+N 一致）
            self._eval(
                "const b=document.querySelector('[data-testid=\"create_office_task_button\"]'); if(b){b.click(); true;} else false;",
                timeout=8,
            )
            time.sleep(2.0)
            self._wait_ready(expected_conv=None, timeout_s=30)

        # 等待历史消息加载稳定（避免历史尚未加载时把旧回复当新回复）
        deadline = time.monotonic() + 25
        prev_count = -1
        stable_rounds = 0
        baseline = 0
        while time.monotonic() < deadline:
            s = self._eval(_STATE_JS, timeout=10) or {}
            cnt = int(s.get("recvCount") or 0)
            has_copy = bool(s.get("hasCopy"))
            if cnt == prev_count:
                stable_rounds += 1
            else:
                stable_rounds = 0
                prev_count = cnt
            baseline = cnt
            if stable_rounds >= 2 and (cnt == 0 or (has_copy and not s.get("busy"))):
                break
            time.sleep(1.0)
        return baseline

    def _send_prompt(self, text: str) -> None:
        # 确保输入框为空
        cur = self._eval("(document.querySelector(" + repr(EDITOR_SELECTOR) + ")?.innerText || '').trim()", timeout=8) or ""
        with cdp.CDPClient(self._ws_url, timeout=20) as c:
            self._eval("document.querySelector(" + repr(EDITOR_SELECTOR) + ").focus(); true;", timeout=8)
            if cur:
                for et in ("keyDown", "keyUp"):
                    c.call(
                        "Input.dispatchKeyEvent",
                        {
                            "type": et,
                            "key": "a",
                            "code": "KeyA",
                            "modifiers": 2,  # Ctrl
                            "windowsVirtualKeyCode": 65,
                            "nativeVirtualKeyCode": 65,
                        },
                        timeout=5,
                    )
                for et in ("keyDown", "keyUp"):
                    c.call(
                        "Input.dispatchKeyEvent",
                        {"type": et, "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8},
                        timeout=5,
                    )
            c.call("Input.insertText", {"text": text}, timeout=15)
            time.sleep(0.6)
            typed = self._eval("(document.querySelector(" + repr(EDITOR_SELECTOR) + ")?.innerText || '').trim()", timeout=8) or ""
            if not typed:
                raise BridgeError("文本未能写入豆包工作输入框（页面尚未就绪或编辑器不可编辑）")
            for et in ("keyDown", "keyUp"):
                c.call(
                    "Input.dispatchKeyEvent",
                    {
                        "type": et,
                        "key": "Enter",
                        "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                        "nativeVirtualKeyCode": 13,
                    },
                    timeout=5,
                )

    def _try_click_permission(self, policy: str) -> str:
        if policy == "allow":
            wanted = ["允许", "允许本次", "允许执行", "允许运行", "确认允许", "本次会话允许", "确认执行", "同意"]
        elif policy == "deny":
            wanted = ["拒绝", "不允许", "取消执行"]
        else:
            return ""
        js = _CLICK_PERMISSION_JS.replace("__WANTED__", "[" + ",".join(repr(x) for x in wanted) + "]")
        try:
            return self._eval(js, timeout=8) or ""
        except Exception:
            return ""

    def _try_cancel_task(self) -> bool:
        try:
            return bool(
                self._eval(
                    r"""
(() => {
  const b = Array.from(document.querySelectorAll('button')).find(x => /停止|取消任务/.test((x.innerText||'').trim()) && (x.innerText||'').trim().length <= 8);
  if (b) { b.click(); return true; }
  return false;
})()
""",
                    timeout=5,
                )
            )
        except Exception:
            return False

    # ---------- 对外主接口 ----------

    def prompt(
        self,
        text: str,
        session_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        timeout: Optional[float] = None,
        permission: Optional[str] = None,
        cwd: Optional[str] = None,
        on_chunk: Optional[Callable[[str], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict:
        """执行一次豆包工作任务，返回 {session_id, conversation_id, text, steps, duration_seconds, stop_reason, timed_out}。"""
        text = (text or "").strip()
        if not text:
            raise BridgeError("任务内容不能为空")

        alias, _prof = self.resolve_account()
        prof_uid = str((_prof or {}).get("uid") or "").strip() if isinstance(_prof, dict) else ""
        rec = None
        if session_id:
            rec = get_session_record(session_id)
            if rec is not None:
                # 统一委托 vault.session_belongs_to_account：空归属拒绝、优先 uid/规范别名，绝不改写原归属
                ok_own, own_reason = vault.session_belongs_to_account(rec, alias, target_uid=prof_uid or None)
                if not ok_own:
                    raise BridgeError(
                        f"会话 '{session_id}' 归属校验失败：{own_reason}。不能在当前账号 '{alias}' 下续接"
                        f"（多账号会话隔离），或改用归属账号继续该会话。"
                    )
                if not conversation_id:
                    conversation_id = rec.get("conversation_id") or None
                if not cwd:
                    cwd = rec.get("cwd") or None

        if not conversation_id and session_id and session_id.isdigit():
            # 调用方直接传入原生数字会话 ID 续聊
            conversation_id = session_id
            rec = {
                "session_id": str(uuid.uuid4()),
                "account": alias,
                "conversation_id": conversation_id,
                "title": text[:40],
                "cwd": cwd or None,
                "created_at": time.time(),
            }
            session_id = rec["session_id"]
        elif not session_id:
            # 未显式指定 session_id 时自动生成并持久化，方便外部 Agent 用返回的 session_id 多轮追问
            session_id = str(uuid.uuid4())
            rec = {
                "session_id": session_id,
                "account": alias,
                "conversation_id": conversation_id or None,
                "title": text[:40],
                "cwd": cwd or None,
                "created_at": time.time(),
            }
        elif rec is not None and cwd:
            rec["cwd"] = cwd

        timeout_s = float(timeout or self.default_timeout)
        policy = permission or self.permission

        # 跨进程文件锁：同一账号 Profile 同一时刻只允许一个桥接任务在跑
        lock_name = "bridge_prompt_" + re.sub(r"[^A-Za-z0-9_.-]", "_", vault.slug_for_alias(alias))

        with file_lock(lock_name, timeout=max(timeout_s, 60.0)):
            t_start = time.monotonic()
            is_new_conv = not bool(conversation_id)
            self._ensure_native_target()
            baseline = self._open_conversation(conversation_id)
            send_text = f"[工作目录: {cwd}]\n{text}" if (cwd and is_new_conv) else text
            self._send_prompt(send_text)

            emitted = ""
            last_text = ""
            stable = 0
            conv_id = str(conversation_id or "")
            steps_seen = []
            stop_reason = "end_turn"
            timed_out = False
            cancel_confirmed = None
            next_poll = time.monotonic() + 2.0
            next_hb = time.monotonic() + 20.0

            while True:
                now = time.monotonic()
                if cancel_event is not None and cancel_event.is_set():
                    stop_reason = "cancelled"
                    try:
                        cancel_confirmed = bool(self._try_cancel_task())
                    except Exception:
                        cancel_confirmed = False
                    if cancel_confirmed:
                        # 给页面停止动作一点生效时间，但不无限阻塞返回
                        time.sleep(min(0.8, max(0.1, float(timeout_s or 0))))
                    break

                if now >= t_start + timeout_s:
                    timed_out = True
                    stop_reason = "cancelled"
                    # 超时也必须真正尝试终止页面里仍在执行的原生任务，避免返回后后台继续执行未授权命令
                    try:
                        cancel_confirmed = bool(self._try_cancel_task())
                    except Exception:
                        cancel_confirmed = False
                    if cancel_confirmed:
                        time.sleep(min(0.8, max(0.1, float(timeout_s or 0))))
                    elif on_status:
                        try:
                            on_status("任务超时且页面停止按钮未确认点击，请留意该账号后台任务是否仍在运行")
                        except Exception:
                            pass
                    break

                if now < next_poll:
                    time.sleep(min(0.4, max(0.05, next_poll - now)))
                    continue
                next_poll = now + 2.0

                try:
                    s = self._eval(_STATE_JS, timeout=10) or {}
                except Exception as e:
                    if on_status:
                        on_status(f"轮询状态暂时失败，重试中: {e}")
                    continue

                href = s.get("href") or ""
                m = re.search(r"/chat/(\d+)", href)
                if m:
                    conv_id = m.group(1)

                for st in s.get("steps") or []:
                    if st not in steps_seen and not st.startswith("已处理") and not st.startswith("共用时"):
                        steps_seen.append(st)
                        if on_status:
                            on_status(f"工具/步骤: {st}")

                cur_text = (s.get("text") or "").strip()
                if cur_text and "正在工作中" not in cur_text and cur_text != last_text:
                    delta = common_delta(emitted, cur_text)
                    if delta and on_chunk:
                        on_chunk(delta)
                    emitted = cur_text
                    last_text = cur_text

                confirm = s.get("confirmBtns") or []
                if confirm:
                    clicked = self._try_click_permission(policy) if policy != "manual" else ""
                    if clicked:
                        msg = f"权限请求已按策略({policy})处理：点击了「{clicked}」"
                    else:
                        msg = f"出现权限确认提示（按钮：{', '.join(confirm)}），当前策略为 {policy}，等待处理"
                    if on_status:
                        on_status(msg)
                    stable = 0
                    continue

                done_like = (
                    int(s.get("recvCount") or 0) > baseline
                    and bool(s.get("hasCopy"))
                    and bool(cur_text)
                    and "正在工作" not in cur_text
                )
                if done_like:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0

                if now >= next_hb:
                    if on_status:
                        status_tail = (s.get("lastRaw") or "") if not cur_text else cur_text[-80:]
                        on_status(f"豆包工作仍在执行（已用时 {int(now - t_start)}s）：{status_tail[:80]}")
                    next_hb = now + 20.0

            if timed_out:
                # 超时也把已有干净文本作为部分结果返回给上层，由上层决定如何呈现
                pass

            # 持久化会话映射
            if session_id:
                base_rec = dict(rec) if rec else {
                    "session_id": session_id,
                    "account": alias,
                    "created_at": time.time(),
                    "title": "",
                    "cwd": None,
                }
                base_rec["account"] = str(base_rec.get("account") or "").strip() or alias
                if prof_uid and not str(base_rec.get("uid") or "").strip():
                    base_rec["uid"] = prof_uid
                base_rec["conversation_id"] = conv_id or base_rec.get("conversation_id")
                if cwd:
                    base_rec["cwd"] = cwd
                if not base_rec.get("title"):
                    base_rec["title"] = text[:40]
                try:
                    save_session_record(base_rec)
                except Exception:
                    pass

            duration_s = round(time.monotonic() - t_start, 2)
            try:
                import datetime as _dt

                from .insights import record_local_usage_event

                record_local_usage_event(
                    {
                        "ts": time.time(),
                        "date": _dt.datetime.now().astimezone().strftime("%Y-%m-%d"),
                        "account": alias,
                        "session_id": session_id,
                        "conversation_id": conv_id,
                        "duration_seconds": duration_s,
                        "stop_reason": stop_reason,
                        "timed_out": timed_out,
                    }
                )
            except Exception:
                pass

            return {
                "account": alias,
                "session_id": session_id,
                "conversation_id": conv_id,
                "text": (emitted or last_text or "").strip(),
                "steps": steps_seen,
                "duration_seconds": duration_s,
                "stop_reason": stop_reason,
                "timed_out": timed_out,
                "cancel_confirmed": cancel_confirmed,
            }

    def close(self, stop_instance: bool = False) -> None:
        if stop_instance and self._owns_runtime:
            try:
                _alias, prof = self._resolve_profile()
                process.graceful_stop_instance(prof["user_data_dir"], timeout=8, force_after=True)
            except Exception:
                pass
        self._ws_url = None
        self._port = None


def bridge_status(account: Optional[str] = None) -> dict:
    """返回各账号 Toolkit 实例运行状态及桥接会话统计。"""
    profiles = vault.load_profiles()
    if account:
        alias = vault.resolve_alias(account, profiles)
        profiles = {alias: profiles[alias]}
    out = []
    for alias, p in sorted(profiles.items()):
        inst = process.find_running_instance(p["user_data_dir"])
        out.append(
            {
                "account": alias,
                "running": bool(inst),
                "pid": inst.get("pid") if inst else None,
                "port": inst.get("debug_port") if inst else None,
            }
        )
    store = load_session_store()
    return {"instances": out, "saved_bridge_sessions": len(store), "home": str(ensure_home())}
