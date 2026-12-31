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
    if query in profiles:
        return query
    low = query.lower()
    ci = [k for k in profiles if k.lower() == low]
    if len(ci) == 1:
        return ci[0]
    uid_matches = [k for k, p in profiles.items() if str(p.get("uid") or "") == query and query]
    if len(uid_matches) == 1:
        return uid_matches[0]
    raise DWTKError(f"找不到账号 '{query}'；可用 `dwtool list` 查看已保存账号")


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


def restore_from_trash(trash_name: str) -> str:
    safe_name = Path(trash_name).name
    if safe_name != trash_name or not safe_name.endswith(".json"):
        raise DWTKError("非法的回收站文件名")
    trash_path = trash_dir() / safe_name
    with file_lock("vault"):
        rec = read_json(trash_path, None)
        if not rec:
            raise DWTKError(f"回收站记录不存在: {safe_name}")
        tmeta = rec.pop("_trash", {})
        alias = sanitize_alias(rec.get("alias") or "restored")
        profiles = load_profiles()
        if alias in profiles:
            raise DWTKError(f"当前账号库已存在同名别名 '{alias}'，请先改名或移除后再恢复")
        archived_from = tmeta.get("archived_from") or ""
        archived_to = tmeta.get("archived_to") or ""
        # 与 purge_trash 同级并更严格的路径白名单：所有移动前先完成校验，避免篡改回收站 JSON 任意搬移目录
        profiles_root = (home_dir() / "profiles").resolve()
        trash_data_root = (home_dir() / "vault" / ".trash-data").resolve()

        if archived_from:
            af_p = Path(archived_from).resolve()
            if not is_inside(af_p, profiles_root) or af_p == profiles_root or af_p.parent != profiles_root:
                raise DWTKError(f"回收站记录归档来源路径非法（必须位于 profiles 下的一级目录）: {archived_from}")
        if archived_to:
            at_p = Path(archived_to).resolve()
            if not is_inside(at_p, trash_data_root) or at_p == trash_data_root or at_p.parent != trash_data_root:
                raise DWTKError(f"回收站记录归档目标路径非法（必须位于 vault/.trash-data 下的一级目录）: {archived_to}")

        restored_from_archive = False
        if archived_to and archived_from and os.path.isdir(archived_to):
            if os.path.exists(archived_from):
                raise DWTKError(f"原目录已被占用，无法原位恢复: {archived_from}")
            os.makedirs(str(Path(archived_from).parent), exist_ok=True)
            shutil.move(str(Path(archived_to).resolve()), str(Path(archived_from).resolve()))
            rec["user_data_dir"] = str(Path(archived_from).resolve() / "User Data")
            restored_from_archive = True

        udd_final = rec.get("user_data_dir") or ""
        if not udd_final or not is_inside(udd_final, profiles_root):
            raise DWTKError(f"回收站记录中的 user_data_dir 不在 Toolkit profiles 目录内，拒绝恢复: {udd_final}")
        rec["user_data_dir"] = str(Path(udd_final).resolve()) if restored_from_archive else udd_final
        profiles[alias] = rec
        save_profiles(profiles)
        tomb = load_tombstones()
        uid = str(rec.get("uid") or "")
        tomb["uids"] = [u for u in tomb["uids"] if str(u) != uid]
        tomb["aliases"] = [a for a in tomb["aliases"] if a != alias]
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
        if not rec:
            raise DWTKError(f"回收站记录不存在: {safe_name}")
        archived_to = ((rec.get("_trash") or {}).get("archived_to")) or ""
        if archived_to and is_inside(archived_to, home_dir() / "vault" / ".trash-data"):
            shutil.rmtree(archived_to, ignore_errors=True)
        trash_path.unlink()
