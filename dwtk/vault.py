# -*- coding: utf-8 -*-
"""账号档案库：原子写入、墓碑防复活、回收站可恢复删除、同账号平滑更新。"""

import os
import shutil
import time
from pathlib import Path
from typing import Optional

from .paths import (
    DWTKError,
    atomic_write_json,
    backups_dir,
    file_lock,
    home_dir,
    is_inside,
    is_reparse_point,
    profiles_meta_path,
    read_json,
    sanitize_alias,
    tombstones_path,
    trash_dir,
)


def load_profiles() -> dict:
    data = read_json(profiles_meta_path(), {})
    if not isinstance(data, dict):
        return {}
    profs = data.get("profiles", {})
    return profs if isinstance(profs, dict) else {}


def save_profiles(profiles: dict):
    atomic_write_json(profiles_meta_path(), {"version": 1, "profiles": profiles})


def load_tombstones() -> dict:
    data = read_json(tombstones_path(), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("uids", [])
    data.setdefault("aliases", [])
    return data


def save_tombstones(data: dict):
    atomic_write_json(tombstones_path(), data)


def is_tombstoned_uid(uid) -> bool:
    if not uid:
        return False
    return str(uid) in {str(u) for u in load_tombstones()["uids"]}


def resolve_alias(query: str, profiles: Optional[dict] = None) -> str:
    profiles = load_profiles() if profiles is None else profiles
    query = str(query or "").strip()
    if query in profiles:
        return query
    low = query.lower()
    ci = [k for k in profiles if k.lower() == low]
    if len(ci) == 1:
        return ci[0]
    if len(ci) > 1:
        raise DWTKError(f"账号 '{query}' 同时匹配多个仅大小写不同的别名（{', '.join(ci)}），请使用精确大小写别名")
    uid_matches = [k for k, p in profiles.items() if str(p.get("uid") or "") == query and query]
    if len(uid_matches) == 1:
        return uid_matches[0]
    if len(uid_matches) > 1:
        raise DWTKError(f"UID '{query}' 同时绑定到多个别名（{', '.join(uid_matches)}），账号档案存在冲突，请先检查 profiles")
    raise DWTKError(f"找不到账号 '{query}'；可用 `dwtool list` 查看已保存账号")


def canonical_account_identity(account_ref, profiles: Optional[dict] = None) -> str:
    """把别名/UID/大小写变体归一化为稳定的账号身份键（优先 uid，其次规范别名小写）。"""
    q = str(account_ref or "").strip()
    if not q:
        return ""
    profs = profiles
    if profs is None:
        try:
            profs = load_profiles()
        except Exception:
            profs = {}
    try:
        key = resolve_alias(q, profs)
        prof = profs.get(key) or {}
        uid = str(prof.get("uid") or "").strip()
        if uid:
            return f"uid:{uid}"
        return f"alias:{key.lower()}"
    except Exception:
        return f"alias:{q.lower()}"


def session_record_identity(rec: dict, profiles: Optional[dict] = None) -> str:
    """会话记录自身的归属身份键（记录里有 uid 优先用 uid，否则按 account 归一）。"""
    if not isinstance(rec, dict):
        return ""
    ru = str(rec.get("uid") or "").strip()
    if ru:
        return f"uid:{ru}"
    return canonical_account_identity(rec.get("account"), profiles)


def session_belongs_to_account(
    rec: dict,
    target_account: Optional[str],
    target_uid: Optional[str] = None,
    profiles: Optional[dict] = None,
) -> tuple:
    """全工具箱唯一的会话归属判定谓词（供 Bridge、ACP 等所有入口共用，J-101）。

    规则：
    1. 会话记录既无 uid 又无 account（空归属）一律视为归属不可信，拒绝续接/加载，绝不事后改写归属；
    2. 双方都有 uid 时严格比较 uid（不一致即拒绝）；其余情况比较归一化身份键；
    3. 返回 (ok, reason)。
    """
    if not isinstance(rec, dict):
        return False, "会话记录不是有效的对象，归属不可信"
    rec_uid = str(rec.get("uid") or "").strip()
    rec_acct = str(rec.get("account") or "").strip()
    if not rec_uid and not rec_acct:
        return False, "会话记录未标注归属账号（account 为空），为防跨账号污染拒绝续接/加载；请为该账号换用新的 --session 名称"

    tu = str(target_uid or "").strip()
    ta = str(target_account or "").strip()
    if not tu and not ta:
        return False, "未能确定当前目标账号身份，拒绝访问会话"

    rec_ident = session_record_identity(rec, profiles)
    tgt_ident = f"uid:{tu}" if tu else canonical_account_identity(ta, profiles)
    if rec_ident and tgt_ident and rec_ident == tgt_ident:
        return True, ""

    # 记录只有 alias、而目标显式给了 uid：再尝试用目标账号档案中的 uid 与 account 归一结果对齐
    if not rec_uid and rec_acct and tu:
        target_alias_ident = canonical_account_identity(ta, profiles)
        if target_alias_ident and rec_ident == target_alias_ident:
            return True, ""

    shown_rec = rec_acct or f"uid={rec_uid}"
    return (
        False,
        f"会话归属（{shown_rec}）与当前账号（{ta or tu}）不一致，多账号会话隔离已拒绝；请换用新的 --session 名称",
    )


def select_profile(account_query: Optional[str] = None, profiles: Optional[dict] = None) -> tuple:
    """统一选择默认/指定账号档案：显式别名/UID -> 主号 -> 唯一账号 -> 最早创建账号。

    供 BridgeClient 与 web_session 共用（J-01），避免多处回退规则漂移。
    """
    profiles = load_profiles() if profiles is None else profiles
    if not profiles:
        raise DWTKError("尚未保存任何豆包工作账号，请先运行: dwtool login <别名>")
    if account_query:
        key = resolve_alias(account_query, profiles)
    elif "主号" in profiles:
        key = "主号"
    elif len(profiles) == 1:
        key = next(iter(profiles.keys()))
    else:
        key = sorted(profiles.keys(), key=lambda k: profiles[k].get("created_at", 0))[0]
    return key, profiles[key]


def cookie_backup_dir() -> Path:
    p = home_dir() / "vault" / "cookies"
    p.mkdir(parents=True, exist_ok=True)
    return p


def slug_for_alias(alias: str) -> str:
    safe = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "-_")) else "_" for ch in alias).strip("_")
    import hashlib

    if safe and len(safe) >= 2:
        return safe[:32]
    return "acc_" + hashlib.sha1(alias.encode("utf-8")).hexdigest()[:10]


def profile_user_data_dir(slug: str) -> Path:
    return home_dir() / "profiles" / slug / "User Data"


def add_or_update_profile(
    alias: str,
    user_data_dir,
    uid: Optional[str] = None,
    nickname: str = "",
    cookie_backup_path: str = "",
    allow_tombstone: bool = False,
) -> tuple:
    """返回 (最终 alias, profile dict)。uid 已存在时平滑更新原档案；alias 被别的 uid 占用时自动加后缀。"""
    alias = sanitize_alias(alias)
    user_data_dir = str(Path(user_data_dir).resolve())
    uid_str = str(uid or "").strip() or None
    if uid_str and not allow_tombstone and is_tombstoned_uid(uid_str):
        raise DWTKError(f"该账号 (uid={uid_str[:4]}***) 曾被你执行过 remove，处于删除墓碑保护中。确认要重新录入请加 --allow-tombstone。")

    with file_lock("vault"):
        profiles = load_profiles()
        now = int(time.time())
        existing_key = None
        if uid_str:
            for k, p in profiles.items():
                if str(p.get("uid") or "") == uid_str:
                    existing_key = k
                    break

        if existing_key and existing_key != alias:
            # 同一账号换名重新登录：保留原别名，更新其登录目录（旧目录归档备份，不直接删）
            old_dir = profiles[existing_key].get("user_data_dir", "")
            if old_dir and os.path.normcase(os.path.abspath(old_dir)) != os.path.normcase(os.path.abspath(user_data_dir)):
                _archive_old_profile_dir(old_dir, tag=f"superseded_{existing_key}")
            target_alias = existing_key
            prof = dict(profiles[target_alias])
        elif alias in profiles:
            cur_uid = str(profiles[alias].get("uid") or "")
            if uid_str and cur_uid and cur_uid != uid_str:
                base = alias
                idx = 2
                while f"{base}_{idx}" in profiles:
                    idx += 1
                target_alias = f"{base}_{idx}"
                prof = {}
            else:
                target_alias = alias
                prof = dict(profiles[alias])
        else:
            target_alias = alias
            prof = {}

        prof.update(
            {
                "alias": target_alias,
                "uid": uid_str or prof.get("uid"),
                "nickname": nickname or prof.get("nickname") or target_alias,
                "user_data_dir": user_data_dir,
                "updated_at": now,
                "last_login_at": now,
                "created_at": prof.get("created_at", now),
            }
        )
        if cookie_backup_path:
            prof["cookie_backup_path"] = cookie_backup_path
            prof["has_cookie_backup"] = True
        profiles[target_alias] = prof
        save_profiles(profiles)
        return target_alias, prof


def update_checkin_result(alias: str, result: dict):
    with file_lock("vault"):
        profiles = load_profiles()
        if alias in profiles:
            profiles[alias]["last_checkin"] = {
                "date": result.get("date"),
                "status": result.get("status"),
                "message": result.get("message", ""),
                "ts": result.get("ts", int(time.time())),
            }
            save_profiles(profiles)


def _archive_old_profile_dir(old_user_data_dir: str, tag: str) -> Optional[str]:
    p = Path(old_user_data_dir)
    if not p.exists() or not is_inside(p, home_dir() / "profiles"):
        return None
    # p = <home>/profiles/<slug>/User Data -> 归档整个 <slug> 目录
    root = p.parent if p.name.lower() == "user data" else p
    if not is_inside(root, home_dir() / "profiles") or root == (home_dir() / "profiles"):
        return None
    dest_root = backups_dir() / f"{tag}-{time.strftime('%Y%m%d-%H%M%S')}"
    dest_root.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(root), str(dest_root))
    return str(dest_root)


def remove_to_trash(alias: str) -> Path:
    with file_lock("vault"):
        profiles = load_profiles()
        key = resolve_alias(alias, profiles)
        prof = profiles.pop(key)
        ts = time.strftime("%Y%m%d-%H%M%S") + f"_{time.time_ns() % 1_000_000:06d}"
        trash_name = f"{key}.{ts}.json"
        trash_path = trash_dir() / trash_name

        archived_from = ""
        archived_to = ""
        udd = prof.get("user_data_dir")
        if udd and is_inside(udd, home_dir() / "profiles"):
            p = Path(udd)
            root = p.parent if p.name.lower() == "user data" else p
            if root.is_dir():
                tdata = home_dir() / "vault" / ".trash-data"
                tdata.mkdir(parents=True, exist_ok=True)
                dest = tdata / f"{root.name}.{ts}"
                shutil.move(str(root), str(dest))
                archived_from = str(root)
                archived_to = str(dest)

        record = dict(prof)
        record["_trash"] = {"archived_from": archived_from, "archived_to": archived_to, "trashed_at": int(time.time())}
        fd = os.open(str(trash_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                import json

                json.dump(record, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            raise

        tomb = load_tombstones()
        if prof.get("uid") and str(prof["uid"]) not in [str(x) for x in tomb["uids"]]:
            tomb["uids"].append(str(prof["uid"]))
        if key not in tomb["aliases"]:
            tomb["aliases"].append(key)
        save_tombstones(tomb)
        save_profiles(profiles)
        return trash_path


def list_trash() -> list:
    out = []
    for fp in sorted(trash_dir().glob("*.json")):
        rec = read_json(fp, {})
        if isinstance(rec, dict):
            out.append({"trash_name": fp.name, "alias": rec.get("alias"), "nickname": rec.get("nickname"), "uid": rec.get("uid"), "trashed_at": (rec.get("_trash") or {}).get("trashed_at")})
    return out


def _trash_archive_entry(archived_to: str) -> tuple:
    """恢复与彻底销毁共用的归档路径前置校验（H1 / S-102 / S-103）。

    强制 archived_to 是 <home>/vault/.trash-data 的【词法直接子项】（根目录本身、父目录、
    深层子目录、外部路径一律拒绝），拒绝符号链接/Junction 重解析点，并做 resolve 二次确认。
    返回 (at_lex, tdata_root_resolved)。任何前置失败均在触碰磁盘或 JSON 记录前抛 DWTKError。
    """
    tdata_lex = Path(os.path.abspath(str(home_dir() / "vault" / ".trash-data")))
    tdata_root = tdata_lex.resolve()
    raw = str(archived_to or "").strip()
    if not raw:
        raise DWTKError("回收站记录缺少归档目录路径 archived_to，拒绝处理")
    at_lex = Path(os.path.abspath(raw))
    if at_lex == tdata_lex or at_lex.parent != tdata_lex:
        raise DWTKError(
            f"回收站归档路径越界（必须是 {tdata_lex} 的直接子目录，不能是 .trash-data 根目录、父目录或深层路径）: {archived_to}"
        )
    if not is_inside(at_lex, tdata_root):
        raise DWTKError(f"回收站归档路径解析后越界: {archived_to}")
    if os.path.lexists(str(at_lex)):
        if is_reparse_point(at_lex):
            raise DWTKError(f"回收站归档项是符号链接或 Junction 重解析点，拒绝按普通归档目录移动或删除: {at_lex}")
        if not at_lex.is_dir():
            raise DWTKError(f"回收站归档路径不是普通目录: {at_lex}")
        if at_lex.resolve().parent != tdata_root:
            raise DWTKError(f"回收站归档解析后不是 .trash-data 直接子项，拒绝处理: {at_lex}")
    return at_lex, tdata_root


def restore_from_trash(trash_name: str) -> str:
    safe_name = Path(trash_name).name
    if safe_name != trash_name or not safe_name.endswith(".json"):
        raise DWTKError("非法的回收站文件名")
    trash_path = trash_dir() / safe_name
    with file_lock("vault"):
        rec = read_json(trash_path, None)
        if not isinstance(rec, dict) or not rec:
            raise DWTKError(f"回收站记录不存在或内容非法: {safe_name}")
        rec = dict(rec)
        tmeta = dict(rec.get("_trash") or {})
        alias = sanitize_alias(rec.get("alias") or "restored")
        profiles = load_profiles()
        profiles_lex = Path(os.path.abspath(str(home_dir() / "profiles")))
        profiles_root = profiles_lex.resolve()

        # 1) 冲突预检（S-106）：精确/大小写变体别名冲突、uid 已被其他在线账号占用均在任何移动前拒绝
        ci_conflicts = [k for k in profiles if k.lower() == alias.lower()]
        if ci_conflicts:
            raise DWTKError(
                f"当前账号库已存在相同（或仅大小写不同）的别名 '{ci_conflicts[0]}'，请先移除现有账号或修改回收站记录别名后再恢复"
            )
        uid_val = str(rec.get("uid") or "").strip()
        if uid_val:
            uid_conflicts = [k for k, p in profiles.items() if str(p.get("uid") or "").strip() == uid_val]
            if uid_conflicts:
                raise DWTKError(
                    f"当前账号库已存在相同 uid（{uid_val}）的账号 '{uid_conflicts[0]}'，拒绝恢复重复账号档案；请先处理现有账号"
                )

        # 2) 路径与链接预检（S-102 / S-103）
        archived_from = str(tmeta.get("archived_from") or "").strip()
        archived_to = str(tmeta.get("archived_to") or "").strip()
        af_lex = None
        if archived_from:
            af_lex = Path(os.path.abspath(archived_from))
            if af_lex == profiles_lex or af_lex.parent != profiles_lex or not is_inside(af_lex, profiles_root):
                raise DWTKError(f"回收站记录归档来源路径非法（必须是 profiles 下的一级子目录，不能是根或外部目录）: {archived_from}")
            if os.path.lexists(str(af_lex)) and is_reparse_point(af_lex):
                raise DWTKError(f"回收站原位置路径已是链接/重解析点，拒绝覆盖: {af_lex}")

        at_lex = None
        if archived_to:
            at_lex, _ = _trash_archive_entry(archived_to)
        elif af_lex is not None and not os.path.lexists(str(af_lex)):
            raise DWTKError("回收站记录没有可恢复的归档目录 archived_to，且原位置目录已不存在，拒绝恢复空档案")

        # 3) 预检全部通过后才执行目录搬移
        restored_from_archive = False
        if at_lex is not None and os.path.lexists(str(at_lex)) and af_lex is not None:
            if os.path.lexists(str(af_lex)):
                raise DWTKError(f"原目录已被占用，无法原位恢复: {af_lex}")
            af_lex.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(at_lex), str(af_lex))
            rec["user_data_dir"] = str(af_lex / "User Data")
            restored_from_archive = True

        if restored_from_archive and not rec.get("user_data_dir"):
            rec["user_data_dir"] = str(af_lex / "User Data")

        udd_final = rec.get("user_data_dir") or ""
        if not udd_final or not is_inside(udd_final, profiles_root):
            raise DWTKError(f"回收站记录中的 user_data_dir 不在 Toolkit profiles 目录内，拒绝恢复: {udd_final}")

        rec.pop("_trash", None)
        profiles[alias] = rec
        save_profiles(profiles)
        tomb = load_tombstones()
        tomb["uids"] = [u for u in tomb["uids"] if str(u) != uid_val]
        tomb["aliases"] = [a for a in tomb["aliases"] if a != alias and a.lower() != alias.lower()]
        save_tombstones(tomb)
        trash_path.unlink()
        return alias


def purge_trash(trash_name: str) -> None:
    safe_name = Path(trash_name).name
    if safe_name != trash_name or not safe_name.endswith(".json"):
        raise DWTKError("非法的回收站文件名")
    with file_lock("vault"):
        trash_path = trash_dir() / safe_name
        rec = read_json(trash_path, None)
        if not isinstance(rec, dict) or not rec:
            raise DWTKError(f"回收站记录不存在或内容非法: {safe_name}")
        archived_to = str(((rec.get("_trash") or {}).get("archived_to")) or "").strip()
        if archived_to:
            at_lex, _ = _trash_archive_entry(archived_to)
            if os.path.lexists(str(at_lex)):
                try:
                    shutil.rmtree(str(at_lex), ignore_errors=False)
                except OSError as e:
                    raise DWTKError(f"彻底删除回收站归档目录失败，已保留回收站记录以便重试: {at_lex}（{e}）") from e
                if os.path.lexists(str(at_lex)):
                    raise DWTKError(f"回收站归档目录未完全删除，已保留回收站记录以便重试: {at_lex}")
        # 只有归档目录确认已不存在（或记录本就无归档目录）时才删除 JSON 记录，杜绝孤儿化残留目录
        trash_path.unlink()
