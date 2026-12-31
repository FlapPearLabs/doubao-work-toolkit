# -*- coding: utf-8 -*-
"""豆包工作每日签到（每日免费积分 / 活动签到）与健康巡检。

接口来源（客户端 v2.43.5 biz.pak 内官方前端模块逆向确认）：
- 状态查询：POST /alice/ug/campaign/landing/get  body {scene?, target_card_group_id?, badge_counts:{incentive:1}}
- 签到领取：POST /alice/ug/campaign/landing/checkin  body {scene?: campaignGroupCode}
- 前端成功判据：code == 0 且 data.checked_in == true；data.need_retry == true 时有限重试。

所有请求在客户端自己的 https://www.doubao.com 页面上下文里通过 CDP 发起。
"""

import datetime
import json
import random
import time
from typing import Optional

from . import cdp, process
from .paths import DWTKError, find_first_json_scalar
from .vault import load_profiles, resolve_alias, update_checkin_result

STATUS_PATH = "/alice/ug/campaign/landing/get"
CHECKIN_PATH = "/alice/ug/campaign/landing/checkin"
# 客户端前端模块 ejR 中官方默认 campaignGroupCode（DailyCheckIn 的 scene 参数）
DEFAULT_SCENE = "pc_incentive_task_mvp_v1"
MAX_RETRY = 3


def _resp_ok(resp: dict) -> bool:
    if resp.get("http_status", 0) != 200:
        return False
    code = resp.get("code")
    if code is not None and code != 0 and code != "0":
        return False
    return True


def _err_msg(resp: dict) -> str:
    code = resp.get("code")
    msg = resp.get("msg") or resp.get("message") or resp.get("non_json_preview") or ""
    return f"http={resp.get('http_status')} code={code} {str(msg)[:100]}".strip()


def _find_value(obj, key: str, depth: int = 0):
    # 共享 JSON 树查找（J-02）：保持原行为——只接受 bool/int/str 标量
    return find_first_json_scalar(
        obj, [key], predicate=lambda v: isinstance(v, (bool, int, str)), max_depth=max(8 - depth, 0), max_list_items=30
    )


def _find_campaign_code(obj, depth: int = 0) -> str:
    # 注意：需在父字典内先检查两个候选键再下钻（与原逐键优先逻辑一致）
    def _walk(node, d):
        if d > max(8 - depth, 0):
            return None
        if isinstance(node, dict):
            for k in ("campaign_group_code", "campaignGroupCode"):
                v = node.get(k)
                if isinstance(v, str) and 0 < len(v.strip()) <= 80:
                    return v.strip()
            for v in node.values():
                if isinstance(v, (dict, list)):
                    r = _walk(v, d + 1)
                    if r:
                        return r
        elif isinstance(node, list):
            for item in node[:30]:
                r = _walk(item, d + 1)
                if r:
                    return r
        return None

    return _walk(obj, 0) or ""


def query_status(port: int, scene: Optional[str] = None) -> dict:
    body = {"badge_counts": {"incentive": 1}}
    if scene:
        body["scene"] = scene
    resp = cdp.fetch_in_page(port, STATUS_PATH, method="POST", body=body, timeout=25)
    # 官方前端对 need_retry 做有限退避重试
    for attempt in range(MAX_RETRY - 1):
        if isinstance(resp.get("data"), dict) and resp["data"].get("need_retry") is True:
            time.sleep(1.5 * (attempt + 1))
            resp = cdp.fetch_in_page(port, STATUS_PATH, method="POST", body=body, timeout=25)
        else:
            break
    return resp


def do_checkin(port: int, scene: Optional[str] = None) -> dict:
    body = {"scene": scene} if scene else {}
    resp = cdp.fetch_in_page(port, CHECKIN_PATH, method="POST", body=body, timeout=25)
    for attempt in range(MAX_RETRY - 1):
        if isinstance(resp.get("data"), dict) and resp["data"].get("need_retry") is True:
            time.sleep(1.5 * (attempt + 1))
            resp = cdp.fetch_in_page(port, CHECKIN_PATH, method="POST", body=body, timeout=25)
        else:
            break
    return resp


def classify_checkin_response(resp: dict) -> tuple:
    """纯函数：返回 (status, message)。status in success / already / failed。"""
    if not _resp_ok(resp):
        return "failed", _err_msg(resp)
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    checked = data.get("checked_in")
    already = _find_value(data, "already_checked_in")
    if already is True or checked is True:
        # 部分后端重复签到也返回 checked_in: true；文案不臆测区分，由 status 查询结果辅助
        return "success", "签到成功（接口返回 checked_in=true）"
    if checked is False:
        return "failed", f"接口返回 checked_in=false：{str(resp.get('msg') or '')[:80]}"
    # code == 0 但未显式返回 checked_in 字段时，保守标记 uncertain（只列字段名，绝不打印 data 原值以防含凭据）
    return "uncertain", f"接口 code=0，但未返回明确的 checked_in 字段（返回字段: {sorted(data.keys())[:10]}）"


def audit_profile_session(port: int) -> tuple:
    """只读检查会话是否有效，不执行签到写入。返回 (ok, detail)。"""
    from .login import SESSION_COOKIE_NAMES, fetch_identity

    cookies = cdp.get_cookie_names(port)
    has_ck = any((c.get("name") or "").lower() in SESSION_COOKIE_NAMES for c in cookies)
    if not has_ck:
        return False, "未发现 sessionid Cookie（登录态缺失或已退出）"
    uid, nick, ok = fetch_identity(port)
    if ok:
        return True, f"会话有效（uid={uid[:3]}***{uid[-3:] if len(uid) >= 6 else ''}）"
    return False, "会话已过期或返回 account_info_error，需要重新扫码"


def classify_official_result(res: dict) -> tuple:
    """分类官方 DailyCheckIn 包装函数返回的结果（status: success / already / failed / uncertain）。"""
    if not isinstance(res, dict):
        return "failed", "官方签到返回为空或结构异常"
    if not res.get("ok"):
        msg = str(res.get("message") or "未知错误")[:120]
        return "failed", f"官方签到接口报错: {msg}"
    d = res.get("data") if isinstance(res.get("data"), dict) else {}
    checked = d.get("checked_in")
    reward_status = d.get("reward_status")
    days = d.get("continuous_days")
    amount = d.get("reward_amount")
    idem = d.get("idempotent")
    # 官方枚举 ZrG.c：1=Pending, 2=Processing, 3=Succeeded, 4=Failed
    if checked is True:
        if reward_status == 4:
            return "failed", "签到状态已生效但奖励发放失败（reward_status=Failed）"
        if reward_status in (1, 2):
            return "uncertain", f"签到已受理，奖励处理中（reward_status={reward_status}），连续签到 {days} 天"
        if idem is True:
            return "already", f"今日已签到（后端幂等确认 idempotent=true），连续签到 {days} 天"
        bonus = f" +{amount}" if isinstance(amount, (int, float)) else ""
        return "success", f"签到成功，额度奖励发放{bonus}（{d.get('reward_type') or 'quota_grant'}），连续签到 {days} 天"
    return "failed", f"接口返回 checked_in={checked}"


def _run_official_daily_checkin(ws_url: str, scene: Optional[str]) -> dict:
    """在真实 https://www.doubao.com 页面上下文内，定位并调用官方前端签到函数。

    官方请求拦截器会自动附带 a_bogus 签名、agw-js-conv: str 请求头与公共参数；
    裸 fetch 因缺签名会被网关拒绝（code=710010702）。
    通过错误文案 'daily check-in did not complete' 定位模块，避免硬编码压缩后的模块 ID。
    """
    js = r"""
(async () => {
  try {
    const chunkKeys = Object.keys(window).filter(k => /^(rspackChunk|webpackChunk)/.test(k));
    if (!chunkKeys.length) return {ok: false, message: '页面未加载前端打包运行时（请确认已登录并进入聊天页）'};
    // 只捕获一次模块加载器 req，后续直接复用 window.__dwtkReq 读取 req.m
    let reqRef = window.__dwtkReq || null;
    if (!reqRef) {
      for (const ck of chunkKeys) {
        const got = await new Promise((resolve) => {
          try {
            window[ck].push([[Math.floor(Math.random() * 1e9)], {}, function(req) { resolve(req); }]);
          } catch (e) { resolve(null); }
        });
        if (got && got.m) { reqRef = got; try { window.__dwtkReq = reqRef; } catch (e) {} break; }
      }
    }
    if (!reqRef) return {ok: false, message: '无法获取前端模块加载器'};

    // 官方模块异步分块在页面加载后约 10~20 秒才陆续注入 req.m，这里轮询直到出现（最多 35 秒）
    let foundFn = null;
    const deadline = Date.now() + 35000;
    while (!foundFn && Date.now() < deadline) {
      for (const id of Object.keys(reqRef.m || {})) {
        let src = '';
        try { src = reqRef.m[id].toString(); } catch (e) { continue; }
        if (!src.includes('daily check-in did not complete')) continue;
        let ex = null;
        try { ex = reqRef(id); } catch (e) { continue; }
        for (const sc of [ex, ex && ex.default].filter(Boolean)) {
          for (const k of Object.keys(sc)) {
            const v = sc[k];
            if (typeof v === 'function' && v.toString().includes('daily check-in did not complete')) {
              foundFn = v;
              break;
            }
          }
          if (foundFn) break;
        }
        if (foundFn) break;
      }
      if (!foundFn) await new Promise(r => setTimeout(r, 500));
    }
    if (!foundFn) return {ok: false, message: '等待 35 秒后仍未找到官方 DailyCheckIn 函数模块'};
    const d = await Promise.race([
      foundFn({campaignGroupCode: SCENE_JS || undefined}),
      new Promise((_, rej) => setTimeout(() => rej(new Error('签到接口调用超时(20s)')), 20000))
    ]);
    return {ok: true, data: {
      checked_in: d && d.checked_in,
      idempotent: d && d.idempotent,
      continuous_days: d && d.continuous_days,
      reward_status: d && d.reward_status,
      reward_amount: d && d.reward_amount,
      checkin_date: d && d.checkin_date,
      reward_type: d && d.reward_type
    }};
  } catch (e) {
    return {ok: false, message: String((e && (e.message || e.msg)) || e || '调用失败').slice(0, 160)};
  }
})()
"""
    expr = js.replace("SCENE_JS", json.dumps(scene) if scene else "null")
    return cdp.evaluate_ws(ws_url, expr, await_promise=True, timeout=65)


def run_checkin_for_profile(profile: dict, visible: bool = False, scene: Optional[str] = None, do_write: bool = True) -> dict:
    alias = profile["alias"]
    udd = profile["user_data_dir"]
    ts = int(time.time())
    today = datetime.datetime.now().astimezone().strftime("%Y-%m-%d")
    owned_instance = False
    port = None

    def result(status, message):
        return {"alias": alias, "uid": profile.get("uid"), "status": status, "message": message, "ts": ts, "date": today}

    try:
        inst = process.find_running_instance(udd)
        if inst:
            port = inst.get("debug_port")
            if not port or not cdp.cdp_ready(port):
                return result("failed", "该账号 Profile 正在运行但未开放 CDP 调试端口；请先 dwtool stop 后再执行签到")
        else:
            info = process.launch_instance(udd, headless=not visible, startup_timeout=30)
            port = info["port"]
            owned_instance = not info.get("already_running")

        # 确保存在真正的 https://www.doubao.com 页面（绝不回退到 chrome://doubaowork-chat）
        before_ids = {x.get("id") for x in cdp.list_targets(port)}
        t = cdp.ensure_page_target(port, f"{cdp.ORIGIN_HTTPS}/chat/")
        if not isinstance(t, dict) or not t.get("webSocketDebuggerUrl"):
            raise DWTKError(f"未能在端口 {port} 获取 https://www.doubao.com 签到页面的 CDP WebSocket 目标（页面创建或导航失败）")
        target_id = t.get("id")
        opened_by_us = bool(target_id) and target_id not in before_ids
        # 先确认页面已进入 https://www.doubao.com 域；模块异步分块由 _run_official_daily_checkin 内部轮询等待
        ws_url = t["webSocketDebuggerUrl"]
        href_ok = False
        for _ in range(40):
            try:
                href = cdp.evaluate_ws(ws_url, "location.href", await_promise=False, timeout=5)
                if isinstance(href, str) and href.startswith(cdp.ORIGIN_HTTPS + "/"):
                    href_ok = True
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not href_ok:
            if opened_by_us:
                cdp.close_target(port, target_id)
            return result("failed", "https://www.doubao.com 页面加载超时")

        # 会话有效性检查（同源 fetch /passport/account/info/v2/）
        from .login import fetch_identity

        uid, _nick, sess_ok = fetch_identity(port)
        if not sess_ok:
            if opened_by_us:
                cdp.close_target(port, target_id)
            return result("need_login", "凭据失效或需重新扫码（account_info 未返回有效 user_id）")

        if not do_write:
            if opened_by_us:
                cdp.close_target(port, target_id)
            return result("ok", f"会话有效（uid={uid[:3]}***），只读巡检未触发领取")

        effective_scene = scene or DEFAULT_SCENE
        res = _run_official_daily_checkin(ws_url, effective_scene)
        status, message = classify_official_result(res)
        # 仅在网关/网络类错误时有限重试（后端接口本身幂等）
        for attempt in range(MAX_RETRY - 1):
            if status == "failed" and ("系统错误" in message or "timeout" in message.lower() or "network" in message.lower()):
                time.sleep(1.5 * (attempt + 1))
                res = _run_official_daily_checkin(ws_url, effective_scene)
                status, message = classify_official_result(res)
            else:
                break

        if opened_by_us:
            cdp.close_target(port, target_id)
        return result(status, message)
    except DWTKError as e:
        return result("failed", str(e))
    except Exception as e:
        return result("failed", f"执行异常: {type(e).__name__}: {e}")
    finally:
        if owned_instance and port is not None:
            # 自己临时拉起的实例负责收尾刷盘并释放 Profile 锁
            try:
                process.graceful_stop_instance(udd, timeout=12, force_after=not visible)
            except Exception:
                pass


def run_multi_checkin(target: Optional[str] = None, visible: bool = False, scene: Optional[str] = None, do_write: bool = True) -> list:
    profiles = load_profiles()
    if not profiles:
        raise DWTKError("尚未保存任何账号。请先运行 dwtool login <别名> 扫码录入。")
    if target:
        key = resolve_alias(target, profiles)
        selected = [profiles[key]]
    else:
        selected = sorted(profiles.values(), key=lambda p: p.get("created_at", 0))

    results = []
    for idx, p in enumerate(selected):
        if idx > 0:
            time.sleep(1.5 + random.uniform(0, 1.0))  # 串行错开，避免触发风控
        r = run_checkin_for_profile(p, visible=visible, scene=scene, do_write=do_write)
        if do_write:
            update_checkin_result(p["alias"], r)
        results.append(r)
    return results
