# -*- coding: utf-8 -*-
"""零第三方依赖的 WebSocket (RFC 6455) 与 Chrome DevTools Protocol 客户端。

所有页面请求都在目标客户端自身的 https://www.doubao.com 页面上下文里通过 fetch 发起，
由浏览器自动携带该 Profile 的 Cookie 与网页环境，不导出明文 Cookie 去外部拼请求。
"""

import base64
import json
import os
import socket
import struct
import time
import urllib.parse
import urllib.request
from typing import Optional

from .paths import DWTKError

ORIGIN_HTTPS = "https://www.doubao.com"


class CDPError(DWTKError):
    pass


def get_json(port: int, path: str, method: str = "GET", timeout: float = 3.0):
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cdp_ready(port: int) -> bool:
    try:
        get_json(port, "/json/version", timeout=1.2)
        return True
    except Exception:
        return False


def browser_version(port: int) -> dict:
    return get_json(port, "/json/version", timeout=2.0)


def list_targets(port: int) -> list:
    try:
        return get_json(port, "/json/list", timeout=2.0)
    except Exception:
        return []


class WebSocket:
    def __init__(self, url: str, timeout: float = 20.0):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise CDPError(f"不支持的 WS 地址: {url}")
        self.sock = socket.create_connection((parsed.hostname, parsed.port or 80), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        host_hdr = parsed.hostname if (parsed.port in (None, 80)) else f"{parsed.hostname}:{parsed.port}"
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(handshake.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CDPError("WebSocket 握手被关闭")
            resp += chunk
            if len(resp) > 65536:
                raise CDPError("WebSocket 握手响应异常过长")
        head, extra = resp.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0]
        if b"101" not in status_line:
            raise CDPError(f"WebSocket 握手失败: {status_line.decode('ascii', 'ignore')}")
        self._buf = bytearray(extra)

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CDPError("WebSocket 连接已断开")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text: str):
        payload = text.encode("utf-8")
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self):
        b0, b1 = self._read_exact(2)
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        if length > 64 * 1024 * 1024:
            raise CDPError("WebSocket 单帧超过 64MB 上限")
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(length)
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_text(self) -> str:
        parts = []
        msg_opcode = None
        while True:
            fin, opcode, payload = self._recv_frame()
            if opcode == 0x9:  # ping
                pong_hdr = bytearray([0x8A, 0x80 | len(payload)])
                mask = os.urandom(4)
                pong_hdr.extend(mask)
                masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                self.sock.sendall(bytes(pong_hdr) + masked)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:
                raise CDPError("收到 WebSocket Close 帧")
            if opcode in (0x1, 0x2):
                msg_opcode = opcode
                parts = [payload]
            elif opcode == 0x0:
                parts.append(payload)
            if fin and parts:
                data = b"".join(parts)
                return data.decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.sendall(b"\x88\x80\x00\x00\x00\x00")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class CDPClient:
    def __init__(self, ws_url: str, timeout: float = 20.0):
        self.ws = WebSocket(ws_url, timeout=timeout)
        self.next_id = 1

    def call(self, method: str, params: Optional[dict] = None, timeout: float = 20.0) -> dict:
        msg_id = self.next_id
        self.next_id += 1
        old_timeout = self.ws.sock.gettimeout()
        self.ws.sock.settimeout(timeout)
        try:
            self.ws.send_text(json.dumps({"id": msg_id, "method": method, "params": params or {}}, ensure_ascii=False))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                raw = self.ws.recv_text()
                msg = json.loads(raw)
                if msg.get("id") == msg_id:
                    if "error" in msg:
                        raise CDPError(f"CDP {method} 错误: {msg['error'].get('message', msg['error'])}")
                    return msg.get("result", {})
            raise CDPError(f"CDP {method} 超时")
        finally:
            self.ws.sock.settimeout(old_timeout)

    def close(self):
        self.ws.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def find_target(port: int, url_substr: str = "", target_type: str = "page") -> Optional[dict]:
    candidates = []
    for t in list_targets(port):
        if t.get("type") != target_type:
            continue
        u = t.get("url", "")
        if target_type == "page" and (u.startswith("devtools://") or u.startswith("chrome-extension://")):
            continue
        candidates.append(t)
    if url_substr:
        for t in candidates:
            if url_substr in t.get("url", ""):
                return t
    return candidates[0] if candidates else None


def create_background_target(port: int, url: str) -> str:
    ver = browser_version(port)
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        raise CDPError("未找到浏览器级 webSocketDebuggerUrl")
    with CDPClient(ws_url) as c:
        res = c.call("Target.createTarget", {"url": url, "background": True}, timeout=20)
        target_id = res.get("targetId")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        for t in list_targets(port):
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t["webSocketDebuggerUrl"]
        time.sleep(0.3)
    raise CDPError(f"新建后台页面超时: {url}")


def ensure_page_target(port: int, url: str = f"{ORIGIN_HTTPS}/chat/", navigate_if_other: bool = False) -> dict:
    """找到一个与目标 URL 同源的 page target；不存在则后台新建。绝不回退到 doubaowork:// 等非目标源页面。"""
    parsed = urllib.parse.urlparse(url)
    origin_root = f"{parsed.scheme}://{parsed.netloc}"

    def _same_origin(t: dict) -> bool:
        u = t.get("url") or ""
        return u == origin_root or u.startswith(origin_root + "/") or u.startswith(origin_root + "?")

    matches = [t for t in list_targets(port) if t.get("type") == "page" and _same_origin(t)]
    t = matches[0] if matches else None
    if t is None:
        ws_url = create_background_target(port, url)
        for _ in range(30):
            for cand in list_targets(port):
                if cand.get("webSocketDebuggerUrl") == ws_url:
                    return cand
            time.sleep(0.2)
        return {"webSocketDebuggerUrl": ws_url, "url": url}
    if navigate_if_other and origin_root not in t.get("url", ""):
        with CDPClient(t["webSocketDebuggerUrl"]) as c:
            c.call("Page.enable")
            c.call("Page.navigate", {"url": url})
        time.sleep(1.5)
    return t


def close_target(port: int, target_id: str) -> bool:
    """通过浏览器级 CDP Target.closeTarget 关闭指定 target（仅用于工具自己创建的后台页）。"""
    if not target_id:
        return False
    ver = browser_version(port)
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        return False
    try:
        with CDPClient(ws_url, timeout=5) as c:
            c.call("Target.closeTarget", {"targetId": target_id}, timeout=5)
        return True
    except Exception:
        return False


def evaluate_ws(ws_url: str, expression: str, await_promise: bool = True, timeout: float = 30.0):
    with CDPClient(ws_url, timeout=timeout) as c:
        res = c.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": await_promise, "returnByValue": True},
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            desc = (exc.get("exception") or {}).get("description") or exc.get("text")
            raise CDPError(f"页面脚本异常: {desc}")
        return (res.get("result") or {}).get("value")


def evaluate(port: int, expression: str, target_url_substr: str = "", await_promise: bool = True, timeout: float = 30.0):
    t = find_target(port, target_url_substr, "page")
    if not t or not t.get("webSocketDebuggerUrl"):
        raise CDPError(f"在端口 {port} 上找不到可用页面 target（url 过滤: {target_url_substr!r}）")
    return evaluate_ws(t["webSocketDebuggerUrl"], expression, await_promise=await_promise, timeout=timeout)


def browser_pid(port: int) -> Optional[int]:
    ver = browser_version(port)
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        return None
    try:
        with CDPClient(ws_url, timeout=5) as c:
            res = c.call("SystemInfo.getProcessInfo", {}, timeout=5)
        for info in res.get("processInfo", []):
            if info.get("type") == "browser":
                return int(info.get("id"))
    except Exception:
        return None
    return None


def fetch_in_page(
    port: int,
    path_or_url: str,
    method: str = "POST",
    body: Optional[dict] = None,
    timeout: float = 30.0,
) -> dict:
    """在 https://www.doubao.com 同源页面上下文里执行 fetch，返回 {http_status, code, data, msg, ...}。"""
    full_url = path_or_url if path_or_url.startswith("http") else f"{ORIGIN_HTTPS}{path_or_url}"
    payload_js = "null" if body is None else json.dumps(body, ensure_ascii=False)
    expr = (
        "(async () => {"
        f"const r = await fetch({json.dumps(full_url)}, {{"
        f"method: {json.dumps(method)}, credentials: 'include', mode: 'cors',"
        "headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},"
        f"body: {payload_js if method.upper() != 'GET' else 'undefined'}"
        "});"
        "const text = await r.text();"
        "let parsed = null; try { parsed = JSON.parse(text); } catch (e) {}"
        "return {http_status: r.status, ok: r.ok, json: parsed, non_json_preview: parsed === null ? text.slice(0, 160) : null};"
        "})()"
    )
    last_err = None
    for attempt in range(2):
        try:
            t = ensure_page_target(port, f"{ORIGIN_HTTPS}/chat/")
            ws_url = t["webSocketDebuggerUrl"]
            # 必须确认当前实际 location.href 在 https://www.doubao.com 源下，不在 doubaowork:// 或 chrome:// 下
            for _ in range(40):
                try:
                    href = evaluate_ws(ws_url, "location.href", await_promise=False, timeout=5)
                except Exception:
                    href = ""
                if isinstance(href, str) and (href == ORIGIN_HTTPS or href.startswith(ORIGIN_HTTPS + "/")):
                    break
                time.sleep(0.3)
            res = evaluate_ws(ws_url, expr, await_promise=True, timeout=timeout)
            break
        except Exception as e:
            last_err = e
            time.sleep(1.0)
    else:
        raise CDPError(f"页面 fetch 执行失败: {last_err}")
    if not isinstance(res, dict):
        raise CDPError("页面 fetch 返回结构异常")
    parsed = res.get("json")
    out = dict(res)
    if isinstance(parsed, dict):
        out.update(parsed)
    return out


def get_cookie_names(port: int, url: str = ORIGIN_HTTPS) -> list:
    """仅返回 Cookie 名称与域名，绝不返回或打印 Cookie 值。"""
    t = find_target(port, "doubao.com", "page") or find_target(port, "", "page")
    if not t or not t.get("webSocketDebuggerUrl"):
        return []
    names = []
    with CDPClient(t["webSocketDebuggerUrl"]) as c:
        c.call("Network.enable")
        res = c.call("Network.getCookies", {"urls": [url, f"{url}/", "https://accounts.doubao.com/"]})
        for ck in res.get("cookies", []):
            names.append({"name": ck.get("name"), "domain": ck.get("domain"), "expires": ck.get("expires")})
    return names


def export_all_cookies_encrypted(port: int) -> bytes:
    """通过浏览器级 Storage.getCookies 读取完整 Cookie 列表并立即 DPAPI 加密为字节。"""
    ver = browser_version(port)
    ws_url = ver.get("webSocketDebuggerUrl")
    raw = None
    if ws_url:
        try:
            with CDPClient(ws_url) as c:
                res = c.call("Storage.getCookies", {}, timeout=20)
                raw = res.get("cookies")
        except CDPError:
            raw = None
    if raw is None:
        t = find_target(port, "", "page")
        if not t:
            raise CDPError("无法连接页面以导出 Cookie 备份")
        with CDPClient(t["webSocketDebuggerUrl"]) as c:
            c.call("Network.enable")
            res = c.call("Network.getAllCookies", {}, timeout=20)
            raw = res.get("cookies", [])
    from .dpapi import protect_bytes

    return protect_bytes(json.dumps({"version": 1, "cookies": raw}, ensure_ascii=False).encode("utf-8"))


def close_browser(port: int, timeout: float = 5.0) -> bool:
    try:
        ver = browser_version(port)
        ws_url = ver.get("webSocketDebuggerUrl")
        if not ws_url:
            return False
        c = CDPClient(ws_url, timeout=timeout)
        try:
            c.call("Browser.close", {}, timeout=timeout)
        except Exception:
            # Browser.close 经常直接断开连接而不回包，属于正常行为
            pass
        finally:
            c.close()
        return True
    except Exception:
        return False


def bring_to_front(port: int, url_substr: str = "") -> bool:
    t = find_target(port, url_substr, "page")
    if not t:
        return False
    try:
        with CDPClient(t["webSocketDebuggerUrl"]) as c:
            c.call("Page.bringToFront")
        return True
    except Exception:
        return False
