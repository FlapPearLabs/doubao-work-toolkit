# -*- coding: utf-8 -*-
"""扫码登录自动保存凭据：官方客户端内扫码 -> CDP 检测会话 Cookie 与账号信息 -> 入库 + DPAPI 备份。

不拦截明文 Token，不落盘未加密的 Cookie；凭据主体就是隔离 Profile 自身的 Chromium 加密存储。
"""

import random
import time
from pathlib import Path
from typing import Optional

from . import cdp, process
from .paths import DWTKError, home_dir
from .vault import (
    add_or_update_profile,
    cookie_backup_dir,
    profile_user_data_dir,
    slug_for_alias,
)


SESSION_COOKIE_NAMES = {"sessionid", "sessionid_ss"}


def has_session_cookie(port: int) -> bool:
    try:
        cookies = cdp.get_cookie_names(port)
        return any((c.get("name") or "").lower() in SESSION_COOKIE_NAMES for c in cookies)
    except Exception:
        return False


def _walk_keys(obj, wanted: set, depth: int = 0, max_depth: int = 6):
    if depth > max_depth:
        return []
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in wanted:
                found.append((str(k).lower(), v))
            if isinstance(v, (dict, list)):
                found.extend(_walk_keys(v, wanted, depth + 1, max_depth))
    elif isinstance(obj, list):
        for item in obj[:20]:
            found.extend(_walk_keys(item, wanted, depth + 1, max_depth))
    return found


def extract_identity(info_resp: dict) -> tuple:
    """从 /passport/account/info/v2/ 响应中尽力提取 (uid, nickname)。兼容多种包装层级。"""
    if not isinstance(info_resp, dict):
        return None, ""
    # 优先顶层/常见 data.user_info 里的字段，避免误拿设备 id
    candidates = [info_resp, info_resp.get("data"), (info_resp.get("data") or {}).get("user_info") if isinstance(info_resp.get("data"), dict) else None]
    for scope in candidates:
        if isinstance(scope, dict):
            for k in ("user_id", "uid", "user_id_str", "doubao_user_id"):
                v = scope.get(k)
                if isinstance(v, (int, str)) and str(v).strip().isdigit() and len(str(v).strip()) >= 4:
                    uid = str(v).strip()
                    nick = ""
                    for nk in ("name", "nickname", "screen_name", "nick_name", "user_name"):
                        nv = scope.get(nk)
                        if isinstance(nv, str) and nv.strip() and len(nv) < 80:
                            nick = nv.strip()
                            break
                    return uid, nick
    # 递归兜底（排除 sec_id / open_id / session_key 等非用户 ID 字段）
    uid_hits = _walk_keys(info_resp, {"user_id", "user_id_str"})
    for _, v in uid_hits:
        if isinstance(v, (int, str)) and str(v).strip().isdigit() and int(str(v).strip()) > 0:
            uid = str(v).strip()
            nick_hits = _walk_keys(info_resp, {"nickname", "screen_name", "name"})
            nick = ""
            for _, nv in nick_hits:
                if isinstance(nv, str) and 0 < len(nv.strip()) < 60:
                    nick = nv.strip()
                    break
            return uid, nick
    return None, ""


def fetch_identity(port: int) -> tuple:
    res = cdp.fetch_in_page(port, "/passport/account/info/v2/", method="GET", timeout=20)
    http_status = res.get("http_status")
    if http_status != 200:
        return None, "", False
    # 实测未登录响应为 HTTP 200: {"data":{"error_code":13,"name":"account_info_error","user_id":0,...},"message":"error"}
    # 因此必须要求明确且 > 0 的 user_id，且 data.name 不是错误标记
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    if str(res.get("message", "")).lower() == "error" or data.get("name") == "account_info_error":
        return None, "", False
    uid, nick = extract_identity(res)
    if uid and int(uid) > 0:
        return uid, nick, True
    return None, "", False


def login_by_qr(
    alias: str,
    timeout_s: float = 300.0,
    close_after: bool = False,
    allow_tombstone: bool = False,
    export_cookies: bool = True,
    reuse_profile_dir: bool = True,
) -> dict:
    from .vault import load_profiles, sanitize_alias

    alias = sanitize_alias(alias)
    profiles = load_profiles()
    existing = profiles.get(alias)
    slug = slug_for_alias(alias)
    if existing and existing.get("user_data_dir") and reuse_profile_dir:
        udd = Path(existing["user_data_dir"])
    else:
        udd = profile_user_data_dir(slug)
        if udd.parent.exists() and not existing:
            # slug 目录残留但不在账号库里，换一个干净目录避免串号
            udd = udd.parent.parent / f"{slug}_{int(time.time()) % 100000}" / "User Data"

    print(f"[1/4] 启动隔离登录实例（不碰主客户端）: {udd}")
    info = process.launch_instance(udd, headless=False, startup_timeout=35)
    port = info["port"]
    cdp.ensure_page_target(port, f"{cdp.ORIGIN_HTTPS}/chat/")
    cdp.bring_to_front(port, "doubao.com")

    print(f"[2/4] 请在打开的豆包工作窗口或内置网页标签中扫码登录（超时 {int(timeout_s)} 秒，Ctrl+C 取消）")
    print("      凭据只会留在该独立 Profile 的 Chromium 加密存储中，不会打印或导出明文。")
    t0 = time.monotonic()
    last_notice = 0
    while time.monotonic() - t0 < timeout_s:
        try:
            if has_session_cookie(port):
                uid, nick, ok = fetch_identity(port)
                if ok:
                    # 先校验墓碑与档案冲突，不被下面的通用重试 catch 吞掉
                    from .vault import is_tombstoned_uid
                    if uid and is_tombstoned_uid(uid) and not allow_tombstone:
                        raise DWTKError(f"该账号 (uid={uid[:3]}***) 曾执行过 remove；确认要重新录入请显式加 --allow-tombstone。")
                    print(f"\n[3/4] 检测到登录成功（uid={ (uid[:3] + '***' + uid[-3:]) if uid else '已获取会话' }）")
                    cookie_backup_path = ""
                    if export_cookies:
                        try:
                            blob = cdp.export_all_cookies_encrypted(port)
                            import os, tempfile
                            cbp = cookie_backup_dir() / f"{udd.parent.name}.cookies.dpapi"
                            cbp.parent.mkdir(parents=True, exist_ok=True)
                            fd, tmp = tempfile.mkstemp(prefix=cbp.name + ".", dir=str(cbp.parent))
                            with os.fdopen(fd, "wb") as f:
                                f.write(blob)
                                f.flush()
                                os.fsync(f.fileno())
                            os.chmod(tmp, 0o600)
                            os.replace(tmp, str(cbp))
                            cookie_backup_path = str(cbp)
                        except Exception as e:
                            print(f"      （Cookie 加密备份未完成，但 Profile 本地凭据仍然有效: {e}）")
                    final_alias, prof = add_or_update_profile(
                        alias,
                        udd,
                        uid=uid,
                        nickname=nick,
                        cookie_backup_path=cookie_backup_path,
                        allow_tombstone=allow_tombstone,
                    )
                    print(f"[4/4] 已保存账号档案: '{final_alias}' (昵称: {prof.get('nickname')})，DPAPI 凭据备份: {'有' if prof.get('has_cookie_backup') else '无'}")
                    if close_after:
                        process.graceful_stop_instance(udd, timeout=12, force_after=True)
                        print("      登录实例已关闭，凭据已随 Profile 刷盘。")
                    return prof
        except KeyboardInterrupt:
            print("\n已取消扫码录入（实例保持打开，可手动关闭）。")
            raise
        except DWTKError:
            # 墓碑保护等明确业务拒绝：立即向上抛出，不空等到超时
            raise
        except Exception:
            # 页面尚未加载完成或临时网络抖动：继续下一轮轮询
            pass
        now = int(time.monotonic() - t0)
        if now - last_notice >= 20 and now > 0:
            last_notice = now
            print(f"      仍在等待扫码... ({now}s)")
        time.sleep(2.5 + random.uniform(0, 0.4))

    raise DWTKError(f"扫码等待超时（{int(timeout_s)}s）。账号未入库；窗口保留，可重新执行 dwtool login {alias}（会复用同一 Profile 目录）")
