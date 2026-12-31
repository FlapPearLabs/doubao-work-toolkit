# -*- coding: utf-8 -*-
"""豆包工作模型清单、额度用量与可用技能的官方签名接口查询。

所有请求都在隔离 Profile 的 `https://www.doubao.com` 页面上下文里，通过客户端自带的
AGW 服务类方法调用（内部自带 a_bogus 签名与 agw-js-conv: str 请求头），不走裸 fetch，
避免 710010702 网关风控拒绝；不读取、不打印任何 Cookie/Token。

实测确认的服务方法（豆包工作 v2.43.x）：
- `AGWGetModeModelMenu({})` → 22 个模型菜单项（名称、model_item_key、上下文窗口、模式、默认模型映射）
- `AGWGetSubscriptionQuotaSummary({})` → 剩余额度 quota_remaining_amount、分类型用量、订阅状态
- `AGWGetCardBalance({})` → 额度重置卡可用数量
- `AGWListUserAndFeaturedSkills({})` → 当前账号可用的技能列表
"""

import contextlib
import datetime
import json
import time
from pathlib import Path
from typing import Optional

from . import cdp, process, vault
from .paths import DWTKError, home_dir, read_json

WEB_ORIGIN = "https://www.doubao.com"


def parse_models_response(raw: dict) -> dict:
    """纯函数：从 AGWGetModeModelMenu 返回中提取精简模型清单与默认模型映射。"""
    if not isinstance(raw, dict) or raw.get("code") not in (0, "0", None):
        msg = (raw or {}).get("message") or (raw or {}).get("msg") or "返回为空或结构异常"
        raise DWTKError(f"查询模型清单失败: {msg}")
    d = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    items_raw = ((d.get("menu_conf") or {}).get("item_list")) or []
    seen = set()
    models = []
    for it in items_raw:
        if not isinstance(it, dict):
            continue
        key = str(it.get("model_item_key") or it.get("item_id") or "")
        name = str(it.get("name") or "").strip()
        dedup = (key, name)
        if not name or dedup in seen:
            continue
        seen.add(dedup)
        extra = it.get("model_extra_params") if isinstance(it.get("model_extra_params"), dict) else {}
        win = extra.get("total_window_size") or extra.get("memory_profile")
        try:
            win_int = int(win) if win is not None and str(win).isdigit() else None
        except Exception:
            win_int = None
        models.append(
            {
                "name": name,
                "model_item_key": key,
                "item_id": it.get("item_id"),
                "context_window": win_int,
                "conversation_modes": it.get("conversation_mode_list") or [],
                "priority": it.get("priority"),
                "need_login": bool(it.get("need_login", False)),
            }
        )
    models.sort(key=lambda m: -(m.get("priority") or 0))

    modes = []
    v2 = ((d.get("menu_conf_v2") or {}).get("mode_list") or {}).get("item_list") or []
    for m in v2:
        if isinstance(m, dict):
            modes.append(
                {
                    "mode_id": str(m.get("mode_id") or ""),
                    "name": m.get("name"),
                    "default_model": m.get("default_model"),
                }
            )
    return {
        "count": len(models),
        "modes": modes,
        "default_select_model_map": d.get("default_select_model_map") or {},
        "models": models,
    }


def _num(v) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        s = v.strip().lstrip("+")
        try:
            f = float(s)
            return int(f) if f.is_integer() else f
        except ValueError:
            return None
    return None


def _fmt_epoch_ms(ms) -> Optional[str]:
    n = _num(ms)
    if not n or n <= 0:
        return None
    sec = n / 1000.0 if n > 1e11 else n
    try:
        return datetime.datetime.fromtimestamp(sec).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return str(ms)


def _percent_label(used_percent, less_than_one: bool = False) -> str:
    p = _num(used_percent)
    if less_than_one and (p is None or p < 1):
        return "<1%"
    if p is None:
        return "-"
    return f"{int(p) if float(p).is_integer() else round(p, 1)}%"


def parse_quota_response(raw: dict, raw_card: Optional[dict] = None) -> dict:
    """纯函数：从订阅额度与重置卡返回中提取额度余量、消耗分段、窗口消耗进度与订阅信息。"""
    out = {
        "quota_remaining_amount": None,
        "quota_usage_breakdown": [],
        "consumption_summary": {"pool_total_amount": None, "pool_used_amount": None, "pool_remaining_sum": None, "windows": []},
        "subscription": None,
        "usage_exhausted": None,
        "incentive_windows": [],
        "reset_cards": None,
    }
    if isinstance(raw, dict):
        d = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        out["quota_remaining_amount"] = _num(d.get("quota_remaining_amount"))
        sum_total = 0
        sum_used = 0
        got_totals = False
        for u in d.get("quota_blance_usage") or []:
            if isinstance(u, dict):
                tot = _num(u.get("total_amount"))
                used = _num(u.get("used_amount"))
                rem_sum = round(tot - used, 4) if (tot is not None and used is not None) else None
                up = _num(u.get("used_percent"))
                if tot is not None:
                    sum_total += tot
                    got_totals = True
                if used is not None:
                    sum_used += used
                lt1 = bool(u.get("less_than_one_percent")) or (used is not None and used > 0 and (up == 0 or up is None))
                out["quota_usage_breakdown"].append(
                    {
                        "category": u.get("category"),
                        "title": u.get("title"),
                        "total_amount": tot if tot is not None else u.get("total_amount"),
                        "used_amount": used if used is not None else u.get("used_amount"),
                        "remaining_amount": rem_sum,
                        "used_percent": u.get("used_percent"),
                        "percent_display": _percent_label(u.get("used_percent"), lt1),
                    }
                )
        if got_totals:
            out["consumption_summary"]["pool_total_amount"] = sum_total
            out["consumption_summary"]["pool_used_amount"] = sum_used
            out["consumption_summary"]["pool_remaining_sum"] = round(sum_total - sum_used, 4)
        cur = d.get("current_subscription") if isinstance(d.get("current_subscription"), dict) else {}
        disp = cur.get("display") if isinstance(cur.get("display"), dict) else {}
        out["subscription"] = {
            "product_name": disp.get("product_name") or disp.get("short_name"),
            "short_name": disp.get("short_name"),
            "end_time": cur.get("end_time"),
        }
        inc = d.get("incentive_quota_section") if isinstance(d.get("incentive_quota_section"), dict) else {}
        if inc:
            out["usage_exhausted"] = inc.get("usage_exhausted")
        for grp in inc.get("window_limit_groups") or []:
            if not isinstance(grp, dict):
                continue
            limits = []
            for w in grp.get("window_limits") or []:
                if isinstance(w, dict):
                    clean_w = {
                        k: v
                        for k, v in w.items()
                        if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) < 40 and not v.startswith("http"))
                    }
                    limits.append(clean_w)
                    wt = _num(w.get("total_amount"))
                    wu = _num(w.get("used_amount"))
                    lt1 = bool(w.get("less_than_one_percent")) or (wu is not None and wu > 0 and not _num(w.get("used_percent")))
                    out["consumption_summary"]["windows"].append(
                        {
                            "group_name": grp.get("feature_group_name") or grp.get("feature_group"),
                            "total_amount": wt if wt is not None else w.get("total_amount"),
                            "used_amount": wu if wu is not None else w.get("used_amount"),
                            "remaining_amount": round(wt - wu, 4) if (wt is not None and wu is not None) else None,
                            "percent_display": _percent_label(w.get("used_percent"), lt1),
                            "start_time": _fmt_epoch_ms(w.get("start_time")),
                            "end_time": _fmt_epoch_ms(w.get("end_time")),
                            "window_type": w.get("window_type"),
                        }
                    )
            out["incentive_windows"].append(
                {
                    "feature_group": grp.get("feature_group"),
                    "feature_group_name": grp.get("feature_group_name"),
                    "window_limits": limits,
                }
            )
    if isinstance(raw_card, dict) and isinstance(raw_card.get("data"), dict):
        out["reset_cards"] = {
            "available_count": raw_card["data"].get("available_count"),
            "has_available_card": raw_card["data"].get("has_available_card"),
        }
    return out


def parse_skills_response(raw: dict) -> dict:
    """纯函数：从 AGWListUserAndFeaturedSkills 返回中提取可用技能列表。"""
    if not isinstance(raw, dict) or raw.get("code") not in (0, "0", None):
        msg = (raw or {}).get("message") or (raw or {}).get("msg") or "返回为空或结构异常"
        raise DWTKError(f"查询技能列表失败: {msg}")
    d = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    skills = []
    for s in d.get("skills") or []:
        if not isinstance(s, dict):
            continue
        name = s.get("name") or ""
        if not name:
            continue
        desc = s.get("display_description") or s.get("description") or ""
        skills.append(
            {
                "name": name,
                "display_name": s.get("display_name") or name,
                "description": str(desc)[:120],
            }
        )
    suggestions = [x.get("name") for x in (d.get("suggestion_skills") or []) if isinstance(x, dict) and x.get("name")]
    return {"count": len(skills), "suggested": suggestions, "skills": skills}


def _clean_record_fields(d: dict, max_depth: int = 3) -> dict:
    """清洗一条额度记录/详情字段：保留基础类型和浅层字典，剔除 URL/icon/token 等无关大字段，并附 time_text。"""
    out = {}
    for k, v in d.items():
        kl = k.lower()
        if any(s in kl for s in ("icon", "image", "avatar", "token", "cookie", "secret")) or kl.endswith("_url") or kl in ("url", "uri"):
            continue
        if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, str) and len(v) <= 200 and not v.startswith("http"):
            out[k] = v
        elif isinstance(v, dict) and max_depth > 0:
            out[k] = _clean_record_fields(v, max_depth - 1)
        elif isinstance(v, list) and max_depth > 0 and len(v) <= 20:
            out[k] = [_clean_record_fields(x, max_depth - 1) if isinstance(x, dict) else x for x in v if isinstance(x, (dict, str, int, float, bool)) or x is None]
    # 自动找时间字段附加可读字符串
    for tk in ("create_time_ms", "create_time", "created_at", "occur_time", "grant_time", "use_time"):
        if tk in out and isinstance(out[tk], (int, float)) and out[tk] > 0:
            out["time_text"] = _fmt_epoch_ms(out[tk])
            break
    if "end_time" in out and isinstance(out["end_time"], (int, float)) and out["end_time"] > 0:
        out["end_time_text"] = _fmt_epoch_ms(out["end_time"])
    if "start_time" in out and isinstance(out["start_time"], (int, float)) and out["start_time"] > 0:
        out["start_time_text"] = _fmt_epoch_ms(out["start_time"])
    if "amount" in out and _num(out["amount"]) is not None:
        out["amount_value"] = _num(out["amount"])
    return out


def parse_quota_balance_detail(raw: dict) -> dict:
    """纯函数：解析 AGWGetQuotaBalanceDetail({product_line:'membership'}) 的逐批次额度明细。

    返回 flat batches 列表，便于 Agent 和人类查看每一笔额度的总量、已消耗、剩余、有效期截止时间。
    """
    if not isinstance(raw, dict) or raw.get("code") not in (0, "0", None):
        msg = (raw or {}).get("message") or (raw or {}).get("msg") or "返回结构异常"
        raise DWTKError(f"查询批次额度明细失败: {msg}")
    d = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    summaries = []
    for s in d.get("summaries") or []:
        if isinstance(s, dict):
            summaries.append(
                {
                    "category": s.get("category"),
                    "title": s.get("title"),
                    "remaining_amount": _num(s.get("remaining_amount")) if _num(s.get("remaining_amount")) is not None else s.get("remaining_amount"),
                }
            )
    batches = []
    for g in d.get("groups") or []:
        if not isinstance(g, dict):
            continue
        gtitle = g.get("title")
        for it in g.get("items") or []:
            if not isinstance(it, dict):
                continue
            tot = _num(it.get("total_amount"))
            used = _num(it.get("used_amount"))
            rem = round(tot - used, 4) if (tot is not None and used is not None) else None
            up = _num(it.get("used_percent"))
            lt1 = bool(it.get("less_than_one_percent")) or (used is not None and used > 0 and (up == 0 or up is None))
            batches.append(
                {
                    "category": it.get("category", g.get("category")),
                    "group_title": gtitle,
                    "display_name": it.get("display_name") or it.get("title") or gtitle,
                    "total_amount": tot if tot is not None else it.get("total_amount"),
                    "used_amount": used if used is not None else it.get("used_amount"),
                    "remaining_amount": rem,
                    "used_percent": it.get("used_percent"),
                    "percent_display": _percent_label(it.get("used_percent"), lt1),
                    "time_type": it.get("time_type"),
                    "start_time": _fmt_epoch_ms(it.get("start_time")),
                    "end_time": _fmt_epoch_ms(it.get("end_time")),
                }
            )
    return {
        "ok": True,
        "total_remaining_amount": _num(d.get("total_remaining_amount")) if _num(d.get("total_remaining_amount")) is not None else d.get("total_remaining_amount"),
        "summaries": summaries,
        "batches": batches,
        "batch_count": len(batches),
    }


def parse_incentive_records_response(raw: dict) -> dict:
    """解析 ListIncentiveQuotaRecords 或 AGWGetActivityRewardQuota 返回，保留可读字段列表。"""
    if not isinstance(raw, dict) or raw.get("code") not in (0, "0", None):
        msg = (raw or {}).get("message") or (raw or {}).get("msg") or "返回结构异常"
        raise DWTKError(msg)
    d = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    records_raw = None
    for k in ("records", "items", "list", "record_list", "details"):
        if isinstance(d.get(k), list):
            records_raw = d[k]
            break
    summary = {k: v for k, v in d.items() if not isinstance(v, (list, dict)) and isinstance(v, (str, int, float, bool))}
    summary = _clean_record_fields(summary)
    records = [_clean_record_fields(x) for x in (records_raw or []) if isinstance(x, dict)]
    return {
        "ok": True,
        "count": len(records) if records_raw is not None else None,
        "summary_fields": summary,
        "records": records,
        "has_more": d.get("has_more"),
        "next_cursor": d.get("next_cursor") if d.get("next_cursor") is not None else d.get("cursor"),
    }


_RECORD_TYPE_MAP = {"all": 0, "consume": 1, "receive": 2}


def parse_usage_history_response(raw: dict, record_type: str = "consume") -> dict:
    """纯函数：解析 AGWGetCreditUsageHistory 返回的额度/积分流水（消耗或领取）。

    字段兼容：保留常见命名字段，同时附带 fields（剔除 URL/token/超长文本后的原始短字段），
    方便其他 Agent 直接读取不同灰度版本下的字段。
    """
    if not isinstance(raw, dict) or raw.get("code") not in (0, "0", None):
        msg = (raw or {}).get("message") or (raw or {}).get("msg") or "返回为空或结构异常"
        raise DWTKError(f"查询额度消耗明细失败: {msg}")
    d = raw.get("data") if isinstance(raw.get("data"), dict) else {}
    items_raw = d.get("items") if isinstance(d.get("items"), list) else []
    items = []
    sum_delta = 0
    got_delta = False
    for it in items_raw:
        if not isinstance(it, dict):
            continue
        title = (
            it.get("title") or it.get("name") or it.get("description") or it.get("desc")
            or it.get("reason_text") or it.get("remark") or it.get("biz_desc") or it.get("label") or ""
        )
        amt = None
        for k in ("change_amount", "amount", "credit_amount", "delta", "count", "num", "value", "point_amount"):
            if k in it and _num(it[k]) is not None:
                amt = _num(it[k])
                break
        ts = None
        for k in ("create_time", "created_at", "timestamp", "createTime", "occur_time", "time", "update_time"):
            if k in it and _num(it[k]) is not None:
                ts = _fmt_epoch_ms(it[k]) or str(it[k])
                break
        ttype = it.get("transaction_type", it.get("type", it.get("biz_type")))
        balance_after = None
        for k in ("balance_after", "remaining_amount", "balance", "after_balance"):
            if k in it and _num(it[k]) is not None:
                balance_after = _num(it[k])
                break
        fields = {}
        for k, v in it.items():
            if isinstance(v, bool) or isinstance(v, (int, float)):
                fields[k] = v
            elif isinstance(v, str) and len(v) <= 120 and not v.startswith("http") and not any(s in k.lower() for s in ("token", "icon", "image", "avatar", "url", "uri")):
                fields[k] = v
        items.append(
            {
                "title": str(title),
                "amount": amt,
                "time": ts,
                "transaction_type": ttype,
                "balance_after": balance_after,
                "fields": fields,
            }
        )
        if amt is not None:
            sum_delta += abs(amt) if record_type == "consume" else amt
            got_delta = True
    return {
        "ok": True,
        "record_type": record_type,
        "count": len(items),
        "page_amount_sum": sum_delta if got_delta else None,
        "has_more": bool(d.get("has_more")),
        "next_cursor": d.get("next_cursor"),
        "records": items,
    }


def summarize_local_bridge_usage(events: list, days: int = 30) -> dict:
    """纯函数：汇总本地桥接任务元数据（不含 prompt 或回复内容）。"""
    now = time.time()
    today_str = datetime.datetime.now().astimezone().strftime("%Y-%m-%d")
    cutoff = now - days * 86400
    recent = [e for e in events if isinstance(e, dict) and (e.get("ts") or 0) >= cutoff]
    today = [e for e in recent if e.get("date") == today_str]
    by_account = {}
    durations = []
    ok_count = 0
    timeout_count = 0
    for e in recent:
        acct = e.get("account") or "(未知)"
        by_account[acct] = by_account.get(acct, 0) + 1
        if isinstance(e.get("duration_seconds"), (int, float)):
            durations.append(float(e["duration_seconds"]))
        if e.get("stop_reason") == "end_turn" and not e.get("timed_out"):
            ok_count += 1
        if e.get("timed_out"):
            timeout_count += 1
    return {
        "window_days": days,
        "tasks_today": len(today),
        "tasks_in_window": len(recent),
        "by_account": by_account,
        "avg_duration_seconds": round(sum(durations) / len(durations), 2) if durations else None,
        "completed_end_turn": ok_count,
        "timed_out": timeout_count,
        "session_mappings_saved": len(read_json(home_dir() / "bridge_sessions.json", {}) or {}),
    }


# ---------- 运行时与官方签名方法调用 ----------

_ENSURE_REQ_JS = r"""
(async () => {
  if (window.__dwtkReq && window.__dwtkReq.m && Object.keys(window.__dwtkReq.m).length > 200) {
    return {ok: true, cached: true};
  }
  const chunkKeys = Object.keys(window).filter(k => /^(rspackChunk|webpackChunk)/.test(k));
  for (const ck of chunkKeys) {
    const got = await new Promise(resolve => {
      try { window[ck].push([[Math.floor(Math.random() * 1e9)], {}, function(req) { resolve(req); }]); }
      catch (e) { resolve(null); }
    });
    if (got && got.m && Object.keys(got.m).length > 200) {
      try { window.__dwtkReq = got; } catch (e) {}
      return {ok: true, cached: false, modules: Object.keys(got.m).length};
    }
  }
  return {ok: false, chunkKeys: chunkKeys.length};
})()
"""


_CALL_AGW_JS = r"""
(async () => {
  const method = __METHOD__;
  const args = __ARGS__;
  const timeoutMs = __TIMEOUT_MS__;
  let req = window.__dwtkReq;
  if (!req || !req.m) return {ok: false, error: '前端打包运行时未就绪（window.__dwtkReq 不存在）'};

  const found = [];
  const visit = (obj, depth) => {
    if (!obj || (typeof obj !== 'object' && typeof obj !== 'function') || depth > 2 || found.length >= 4) return;
    try {
      if (typeof obj[method] === 'function' && !found.includes(obj)) found.push(obj);
      const keys = Object.keys(obj).slice(0, 60);
      for (const k of keys) {
        let v; try { v = obj[k]; } catch (e) { continue; }
        if (v && (typeof v === 'object' || typeof v === 'function')) visit(v, depth + 1);
      }
    } catch (e) {}
  };

  for (const cid of Object.keys(req.c || {})) {
    const mod = req.c[cid];
    if (mod && mod.exports) visit(mod.exports, 0);
    if (found.length) break;
  }

  // 兜底：若目标方法所属模块尚未实例化，扫描模块源码定位并 require
  if (!found.length) {
    const needle = method + '(';
    const ids = [];
    for (const id of Object.keys(req.m || {})) {
      let src = '';
      try { src = req.m[id].toString(); } catch (e) { continue; }
      if (src.includes(needle)) ids.push(id);
      if (ids.length >= 12) break;
    }
    for (const id of ids) {
      try { visit(req(id), 0); } catch (e) {}
      if (found.length) break;
    }
  }

  if (!found.length) return {ok: false, error: '客户端运行时未找到官方方法 ' + method + '（上游模块结构可能已变更）'};

  // 递归剔除图标/图片 URL 等大字段，减小 CDP 传输体积
  const cleanMedia = (d, depth) => {
    if (d === null || typeof d !== 'object') return d === undefined ? null : d;
    if (depth > 16) return null;
    if (Array.isArray(d)) return d.map(x => cleanMedia(x, depth + 1));
    const out = {};
    for (const k of Object.keys(d)) {
      if (/icon|image|avatar|_url$|^url$|uri$|token|cookie|secret/i.test(k)) continue;
      try { out[k] = cleanMedia(d[k], depth + 1); } catch (e) {}
    }
    return out;
  };

  let lastErr = '';
  for (const obj of found) {
    try {
      const r = await Promise.race([
        obj[method](args),
        new Promise((_, rej) => setTimeout(() => rej(new Error('官方接口调用超时(' + Math.round(timeoutMs / 1000) + 's)')), timeoutMs)),
      ]);
      return {ok: true, data: cleanMedia(r, 0)};
    } catch (e) {
      lastErr = String((e && (e.message || e.msg)) || e || '调用失败').slice(0, 160);
    }
  }
  return {ok: false, error: lastErr || '官方接口调用失败'};
})()
"""


@contextlib.contextmanager
def web_session(account: Optional[str] = None, visible: bool = False):
    """在隔离 Profile 的 `https://www.doubao.com/chat/` 页面就绪打包运行时后产出 (port, ws_url, alias)。

    只关闭本上下文新建的标签页；实例仅当由本上下文临时拉起时才在退出时优雅停止。
    """
    profiles = vault.load_profiles()
    if not profiles:
        raise DWTKError("尚未保存任何豆包工作账号，请先运行: dwtool login <别名>")
    key, prof = vault.select_profile(account, profiles)
    udd = prof["user_data_dir"]

    owned_instance = False
    port = None
    opened_target_id = None
    try:
        inst = process.find_running_instance(udd)
        if inst and inst.get("debug_port") and cdp.cdp_ready(inst["debug_port"]):
            port = inst["debug_port"]
        else:
            info = process.launch_instance(udd, headless=not visible, startup_timeout=35)
            port = info["port"]
            owned_instance = not info.get("already_running")

        before_ids = {t.get("id") for t in cdp.list_targets(port)}
        t = cdp.ensure_page_target(port, f"{WEB_ORIGIN}/chat/")
        target_id = t.get("id")
        if target_id not in before_ids:
            opened_target_id = target_id
        ws_url = t.get("webSocketDebuggerUrl") if isinstance(t, dict) else None
        if not ws_url:
            fallback_t = cdp.find_target(port, "doubao.com", "page")
            ws_url = fallback_t.get("webSocketDebuggerUrl") if isinstance(fallback_t, dict) else None
        if not ws_url:
            raise DWTKError("未找到可连接的豆包网页 target（无 webSocketDebuggerUrl），请稍后重试或重新运行")

        # 确保页面真正完成加载（有的新后台页最初只是 about:blank 或 pending url）
        href_ok = False
        for _ in range(30):
            try:
                href = cdp.evaluate_ws(ws_url, "location.href", await_promise=False, timeout=5) or ""
                if href.startswith(WEB_ORIGIN + "/"):
                    href_ok = True
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not href_ok:
            with cdp.CDPClient(ws_url, timeout=20) as c:
                c.call("Page.enable", {}, timeout=10)
                c.call("Page.navigate", {"url": f"{WEB_ORIGIN}/chat/"}, timeout=15)
            time.sleep(3)

        # 轮询直到 Rspack 模块表注入（首次导航后约 5~20 秒）
        ready = False
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            try:
                r = cdp.evaluate_ws(ws_url, _ENSURE_REQ_JS, await_promise=True, timeout=15)
                if isinstance(r, dict) and r.get("ok"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(1.0)
        if not ready:
            # 强制整页导航一次再试
            with cdp.CDPClient(ws_url, timeout=20) as c:
                c.call("Page.enable", {}, timeout=10)
                c.call("Page.navigate", {"url": f"{WEB_ORIGIN}/chat/"}, timeout=15)
            time.sleep(5)
            for _ in range(25):
                r = cdp.evaluate_ws(ws_url, _ENSURE_REQ_JS, await_promise=True, timeout=15)
                if isinstance(r, dict) and r.get("ok"):
                    ready = True
                    break
                time.sleep(1.0)
        if not ready:
            raise DWTKError("豆包工作前端模块运行时加载超时，无法发起官方签名请求")

        yield port, ws_url, key
    finally:
        if opened_target_id:
            try:
                cdp.close_target(port, opened_target_id)
            except Exception:
                pass
        if owned_instance and port is not None:
            try:
                process.graceful_stop_instance(udd, timeout=12, force_after=not visible)
            except Exception:
                pass


def call_agw_method(ws_url: str, method: str, args: Optional[dict] = None, timeout: float = 35.0) -> dict:
    expr = (
        _CALL_AGW_JS.replace("__METHOD__", json.dumps(method))
        .replace("__ARGS__", json.dumps(args or {}, ensure_ascii=False))
        .replace("__TIMEOUT_MS__", str(int(min(timeout - 5, 25) * 1000)))
    )
    res = cdp.evaluate_ws(ws_url, expr, await_promise=True, timeout=timeout)
    if not isinstance(res, dict) or not res.get("ok"):
        raise DWTKError((res or {}).get("error") if isinstance(res, dict) else "官方接口返回格式异常")
    return res.get("data") or {}


def query_models(account: Optional[str] = None, visible: bool = False) -> dict:
    with web_session(account=account, visible=visible) as (_port, ws_url, alias):
        raw = call_agw_method(ws_url, "AGWGetModeModelMenu", {})
        parsed = parse_models_response(raw)
        parsed["account"] = alias
        return parsed


def query_skills(account: Optional[str] = None, visible: bool = False) -> dict:
    with web_session(account=account, visible=visible) as (_port, ws_url, alias):
        raw = call_agw_method(ws_url, "AGWListUserAndFeaturedSkills", {})
        parsed = parse_skills_response(raw)
        parsed["account"] = alias
        return parsed


def load_local_usage_events(limit: int = 2000) -> list:
    p = home_dir() / "logs" / "bridge_usage.jsonl"
    if not p.is_file():
        return []
    out = []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
        for line in lines:
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:
                continue
    except OSError:
        return []
    return out


def record_local_usage_event(event: dict) -> None:
    """追加一条桥接任务元数据到 logs/bridge_usage.jsonl（不含 prompt/回复内容），文件超限时裁剪。"""
    p = home_dir() / "logs" / "bridge_usage.jsonl"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        # 粗略容量上限保护：超过 2MB 时保留最后 2000 行
        if p.stat().st_size > 2 * 1024 * 1024:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-2000:]
            tmp = p.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(p)
    except OSError:
        pass


def query_usage(
    account: Optional[str] = None,
    visible: bool = False,
    local_only: bool = False,
    days: int = 30,
    records: int = 10,
    record_type: str = "consume",
) -> dict:
    if record_type not in _RECORD_TYPE_MAP:
        raise DWTKError("record_type 只能是 all / consume / receive")
    local_stats = summarize_local_bridge_usage(load_local_usage_events(), days=days)
    if local_only:
        return {"local_only": True, "local_bridge_tasks": local_stats, "accounts": []}

    profiles = vault.load_profiles()
    if not profiles:
        raise DWTKError("尚未保存任何豆包工作账号，请先运行: dwtool login <别名>")
    if account:
        targets = [vault.resolve_alias(account, profiles)]
    else:
        targets = sorted(profiles.keys(), key=lambda k: profiles[k].get("created_at", 0))

    results = []
    for idx, alias in enumerate(targets):
        if idx > 0:
            time.sleep(1.0)
        entry = {"account": alias, "ok": False}
        try:
            history_block = None
            incentive_records_block = None
            activity_reward_block = None
            quota_balance_detail = None
            with web_session(account=alias, visible=visible) as (_port, ws_url, _a):
                try:
                    raw_q = call_agw_method(ws_url, "AGWGetSubscriptionQuotaSummary", {})
                except Exception as e:
                    raw_q = {"message": str(e)}
                try:
                    raw_card = call_agw_method(ws_url, "AGWGetCardBalance", {}, timeout=20)
                except Exception:
                    raw_card = None
                try:
                    raw_act = call_agw_method(ws_url, "AGWGetActivityRewardQuota", {}, timeout=20)
                    activity_reward_block = parse_incentive_records_response(raw_act)
                except Exception as e:
                    activity_reward_block = {"ok": False, "error": str(e)}
                try:
                    raw_qbd = call_agw_method(ws_url, "AGWGetQuotaBalanceDetail", {"product_line": "membership"}, timeout=20)
                    quota_balance_detail = parse_quota_balance_detail(raw_qbd)
                except Exception as e:
                    quota_balance_detail = {"ok": False, "error": str(e)}
                if records and records > 0:
                    try:
                        raw_h = call_agw_method(
                            ws_url,
                            "AGWGetCreditUsageHistory",
                            {"size": min(max(int(records), 1), 100), "transaction_type": _RECORD_TYPE_MAP[record_type]},
                            timeout=25,
                        )
                        history_block = parse_usage_history_response(raw_h, record_type=record_type)
                    except Exception as e:
                        history_block = {"ok": False, "record_type": record_type, "count": 0, "records": [], "error": str(e)}
                    # 活动额度（签到/任务赠送额度）发放与消耗流水：Doubao Work 赠送池对应的明细源
                    try:
                        try:
                            raw_ir = call_agw_method(ws_url, "ListIncentiveQuotaRecords", {"page_size": min(max(int(records), 1), 100)}, timeout=25)
                        except Exception:
                            raw_ir = call_agw_method(ws_url, "ListIncentiveQuotaRecords", {"cursor": 0, "page_size": min(max(int(records), 1), 100)}, timeout=25)
                        incentive_records_block = parse_incentive_records_response(raw_ir)
                    except Exception as e:
                        incentive_records_block = {"ok": False, "count": 0, "records": [], "error": str(e)}
            entry.update(parse_quota_response(raw_q, raw_card))
            entry["usage_history"] = history_block
            entry["incentive_quota_records"] = incentive_records_block
            entry["activity_reward_quota"] = activity_reward_block
            entry["quota_balance_detail"] = quota_balance_detail
            entry["ok"] = entry.get("quota_remaining_amount") is not None or bool(entry.get("quota_usage_breakdown"))
            if not entry["ok"]:
                entry["error"] = raw_q.get("message") or raw_q.get("msg") or "额度接口返回异常"
        except Exception as e:
            entry["error"] = str(e)
        results.append(entry)

    return {"local_only": False, "local_bridge_tasks": local_stats, "accounts": results}
