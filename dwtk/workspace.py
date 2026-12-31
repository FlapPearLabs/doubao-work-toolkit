# -*- coding: utf-8 -*-
"""工作区一致性：跨账号共享本地工作目录与 skills（目录联接 Junction），支持原样备份与回滚。

边界说明（与 WorkBuddy 的差异）：
- WorkBuddy 的历史会话存本地 SQLite，改 sessions.user_id 即可跨号可见。
- 豆包工作的云端会话列表跟随服务端账号身份；本工具不篡改会话归属、不伪造跨号云历史。
- 本工具实现的是“切号不换本地工作区”：共享 skills、统一 project_dir，并可用 Junction
  把各账号 Profile 下的 skills 指向同一份共享目录。修改前一律备份，可随时 rollback。
"""

import ctypes
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

from . import process
from .paths import DWTKError, atomic_write_json, file_lock, home_dir, read_json, workspace_meta_path

FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_junction(path: Path) -> bool:
    path = Path(path)
    if not path.exists() and not os.path.lexists(str(path)):
        return False
    if os.name == "nt":
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs == 0xFFFFFFFF:
            return False
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    return path.is_symlink()


def remove_link_only(path: Path):
    """只删除 Junction/符号链接本身，绝不删除目标目录内容。"""
    path = Path(path)
    if not is_junction(path):
        raise DWTKError(f"拒绝按链接删除普通目录/文件: {path}")
    if os.name == "nt":
        try:
            os.rmdir(str(path))  # 对目录 Junction / 目录符号链接，rmdir 只移除重解析点
        except NotADirectoryError:
            path.unlink()  # 文件符号链接/文件重解析点改用 unlink，绝不跟随目标
    else:
        path.unlink()


def create_junction(link: Path, target: Path):
    link = Path(link)
    target = Path(target).resolve()
    if '"' in str(link) or '"' in str(target):
        raise DWTKError("路径中不能包含双引号")
    target.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        r = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, timeout=20)
        if r.returncode != 0 or not is_junction(link):
            msg = (r.stdout or b"").decode("mbcs", "replace") + (r.stderr or b"").decode("mbcs", "replace")
            raise DWTKError(f"创建目录联接失败: {msg.strip()}")
    else:
        os.symlink(str(target), str(link), target_is_directory=True)


def _load_meta() -> dict:
    data = read_json(workspace_meta_path(), {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("shared_skills_dir", str(home_dir() / "shared_workspace" / "skills"))
    data.setdefault("shared_project_dir", str(home_dir() / "shared_workspace" / "project"))
    data.setdefault("bindings", {})
    return data


def _save_meta(data: dict):
    atomic_write_json(workspace_meta_path(), data)


def workspace_init(shared_dir=None, shared_skills_dir=None) -> dict:
    meta = _load_meta()
    if shared_dir:
        sdir = Path(shared_dir).expanduser().resolve()
        sdir.mkdir(parents=True, exist_ok=True)
        meta["shared_project_dir"] = str(sdir)
        meta["shared_skills_dir"] = str(sdir / "skills")
    if shared_skills_dir:
        meta["shared_skills_dir"] = str(Path(shared_skills_dir).expanduser().resolve())
    Path(meta["shared_skills_dir"]).mkdir(parents=True, exist_ok=True)
    Path(meta["shared_project_dir"]).mkdir(parents=True, exist_ok=True)
    _save_meta(meta)
    return meta


def link_path_for(profile: dict) -> Path:
    return Path(profile["user_data_dir"]) / "Default" / ".doubaowork" / "skills"


def apply_for_profile(profile: dict, shared_skills_dir=None) -> dict:
    with file_lock("workspace", timeout=30.0):
        meta = _load_meta()
        target = Path(shared_skills_dir or meta["shared_skills_dir"]).resolve()
        target.mkdir(parents=True, exist_ok=True)
        link = link_path_for(profile)
        udd = profile["user_data_dir"]
        if process.find_running_instance(udd):
            raise DWTKError(f"账号 '{profile['alias']}' 的实例正在运行；请先 dwtool stop {profile['alias']} 再调整工作区链接")

        alias = profile["alias"]
        binfo = meta["bindings"].get(alias, {"backups": []})
        binfo["link_path"] = str(link)
        binfo["target"] = str(target)
        binfo["backups"] = list(binfo.get("backups", []))
        meta["bindings"][alias] = binfo

        if os.path.lexists(str(link)):
            if is_junction(link):
                if os.path.normcase(os.path.realpath(str(link))) == os.path.normcase(str(target)):
                    binfo["applied_at"] = int(time.time())
                    _save_meta(meta)
                    return {"alias": alias, "link": str(link), "target": str(target), "changed": False}
                remove_link_only(link)
            else:
                # 原目录完整移入备份区，绝不删除
                bdir = home_dir() / "backups" / f"ws-{time.strftime('%Y%m%d-%H%M%S')}"
                bdir.mkdir(parents=True, exist_ok=True)
                bdest = bdir / f"{alias}_skills"
                suffix = 0
                while os.path.lexists(str(bdest)):
                    suffix += 1
                    bdest = bdir / f"{alias}_skills_{suffix}"
                shutil.move(str(link), str(bdest))
                binfo["backups"].append(str(bdest))

        # 关键顺序（P-104）：在 create_junction 之前先把含 backups 的绑定元数据落盘，保证任何失败现场都有据可查
        _save_meta(meta)

        try:
            create_junction(link, target)
        except Exception as e:
            restored_here = False
            rollback_err = None
            try:
                if os.path.lexists(str(link)) and is_junction(link):
                    remove_link_only(link)
                if binfo["backups"]:
                    latest = binfo["backups"][-1]
                    if os.path.isdir(latest) and not os.path.lexists(str(link)):
                        shutil.move(latest, str(link))
                        binfo["backups"].pop()
                        restored_here = True
                        if not binfo["backups"]:
                            meta["bindings"].pop(alias, None)
                _save_meta(meta)
            except Exception as rexc:
                rollback_err = rexc
                try:
                    # 自动还原未完成时保留 meta 中的 backups 记录，供 dwtool workspace rollback 再次找回
                    meta["bindings"][alias] = binfo
                    _save_meta(meta)
                except Exception:
                    pass
            msg = f"账号 '{alias}' 工作区绑定失败: {e}"
            if rollback_err is not None:
                msg += f"；原位自动恢复未完成，备份已保留在元数据（可执行 dwtool workspace rollback {alias} 找回）: {rollback_err}"
            elif restored_here:
                msg += "（已自动将原 skills 目录恢复到原位并回滚本次绑定记录）"
            else:
                msg += "（已回滚本次绑定记录）"
            raise DWTKError(msg) from e

        binfo["applied_at"] = int(time.time())
        _save_meta(meta)
        return {"alias": alias, "link": str(link), "target": str(target), "changed": True}


def rollback_profile(alias: str, profile: Optional[dict]) -> dict:
    with file_lock("workspace", timeout=30.0):
        meta = _load_meta()
        binfo = meta["bindings"].get(alias)
        if not binfo:
            return {"alias": alias, "rolled_back": False, "message": "没有工作区绑定记录"}
        udd = profile.get("user_data_dir") if profile else (binfo.get("link_path", ""))
        if profile and process.find_running_instance(profile["user_data_dir"]):
            raise DWTKError(f"账号 '{alias}' 实例正在运行，请先停止后再回滚")
        link = Path(binfo["link_path"])
        if os.path.lexists(str(link)) and is_junction(link):
            remove_link_only(link)
        backups = binfo.get("backups", [])
        restored = ""
        while backups:
            bpath = backups.pop()
            if os.path.isdir(bpath) and not os.path.lexists(str(link)):
                link.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(bpath, str(link))
                restored = bpath
                break
        binfo["rolled_back_at"] = int(time.time())
        if not backups and not restored:
            # 全部回滚完成，移除绑定记录
            meta["bindings"].pop(alias, None)
        else:
            meta["bindings"][alias] = binfo
        _save_meta(meta)
        return {"alias": alias, "rolled_back": True, "restored_from": restored, "message": "已恢复原目录" if restored else "已移除共享链接（应用前原本无 skills 目录）"}


def workspace_status(profiles: dict) -> list:
    meta = _load_meta()
    out = []
    for alias, p in sorted(profiles.items()):
        link = link_path_for(p)
        entry = meta["bindings"].get(alias, {})
        target = entry.get("target") or meta["shared_skills_dir"]
        out.append(
            {
                "alias": alias,
                "link": str(link),
                "is_junction": is_junction(link) if os.path.lexists(str(link)) else False,
                "shared_target": str(target),
                "consistent": bool(is_junction(link) and os.path.normcase(os.path.realpath(str(link))) == os.path.normcase(str(Path(target).resolve()))),
                "shared_project_dir": meta.get("shared_project_dir"),
            }
        )
    return out
