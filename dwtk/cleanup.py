# -*- coding: utf-8 -*-
"""Toolkit 自有目录的磁盘治理与运行日志取证（安全边界严格限定在 DWTK_HOME 内）。

只处理 Toolkit 自己产生的临时探测目录与日志，绝不触碰豆包工作主数据目录、
用户项目文件或正在运行实例持有写入的活动日志。
"""

import os
import shutil
import time
from pathlib import Path

from .paths import DWTKError, home_dir, is_inside
from .workspace import is_junction, remove_link_only


def _is_link_or_junction(p: Path) -> bool:
    return is_junction(p) or p.is_symlink()


def _dir_size_bytes(p: Path, max_entries: int = 20000) -> int:
    """统计目录体积时不跟随任何符号链接或目录 Junction，避免跨目录重复计量或越界扫描。"""
    total = 0
    count = 0
    try:
        for root, dirs, files in os.walk(p, followlinks=False):
            # 原地剔除链接/联接目录，阻止 os.walk 下钻进目标目录
            dirs[:] = [d for d in dirs if not _is_link_or_junction(Path(root) / d)]
            for f in files:
                fp = Path(root) / f
                if _is_link_or_junction(fp):
                    continue
                try:
                    total += fp.stat().st_size
                    count += 1
                except OSError:
                    continue
            if count >= max_entries:
                break
    except OSError:
        pass
    return total


def _strip_nested_reparse_points(root_dir: Path) -> None:
    """在删除普通目录前，先剥离其内部所有嵌套的链接/Junction（只删链接本身，绝不下钻目标）。

    注意：Windows 下 Junction 的 os.path.islink() 为 False 而 is_junction() 为 True，
    os.walk(followlinks=False) 不会阻止下钻 Junction；因此必须自顶向下原地裁剪 dirs。
    """
    try:
        for root, dirs, files in os.walk(str(root_dir), topdown=True, followlinks=False):
            kept_dirs = []
            for d in dirs:
                dp = Path(root) / d
                if _is_link_or_junction(dp):
                    try:
                        if is_junction(dp):
                            remove_link_only(dp)
                        else:
                            dp.unlink(missing_ok=True)
                    except (OSError, DWTKError):
                        pass
                    # 无论链接是否成功解除都不下钻，防止越界删目标目录内部内容
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs
            for f in files:
                fp = Path(root) / f
                if _is_link_or_junction(fp):
                    try:
                        fp.unlink(missing_ok=True)
                    except (OSError, DWTKError):
                        pass
    except (OSError, DWTKError):
        pass


def inspect_runtime_hygiene(large_log_mb: int = 50) -> dict:
    """只读巡检：统计 logs/ 与 tmp/ 体积、超大日志、陈旧临时目录及最近异常事件。"""
    home = home_dir()
    logs_dir = home / "logs"
    tmp_dir = home / "tmp"
    now = time.time()

    large_logs = []
    log_files = 0
    log_bytes = 0
    if logs_dir.is_dir():
        for f in sorted(logs_dir.rglob("*")):
            if not f.is_file():
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            log_files += 1
            log_bytes += st.st_size
            if st.st_size >= large_log_mb * 1024 * 1024:
                large_logs.append(
                    {
                        "path": str(f.relative_to(home)),
                        "size_mb": round(st.st_size / 1024 / 1024, 2),
                        "age_hours": round((now - st.st_mtime) / 3600, 1),
                    }
                )

    stale_tmp = []
    tmp_entries = 0
    tmp_bytes = _dir_size_bytes(tmp_dir) if tmp_dir.is_dir() and not _is_link_or_junction(tmp_dir) else 0
    if tmp_dir.is_dir() and not _is_link_or_junction(tmp_dir):
        for child in sorted(tmp_dir.iterdir()):
            tmp_entries += 1
            try:
                age_h = (now - child.lstat().st_mtime) / 3600
            except OSError:
                continue
            if age_h >= 24:
                stale_tmp.append({"name": child.name, "age_hours": round(age_h, 1)})

    lock_files = []
    vdir = home / "vault"
    if vdir.is_dir():
        for lf in vdir.glob("*.lock"):
            lock_files.append(lf.name)

    # 签到日志尾部错误摘要（仅读取最后 40 行并筛出失败关键字行）
    recent_checkin_errors = []
    chk_log = logs_dir / "checkin.log"
    if chk_log.is_file():
        try:
            lines = chk_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
            recent_checkin_errors = [ln for ln in lines if any(k in ln for k in ("失败", "错误", "failed", "need_login", "Traceback"))][-8:]
        except OSError:
            pass

    return {
        "home": str(home),
        "logs": {"files": log_files, "total_mb": round(log_bytes / 1024 / 1024, 2), "large_logs": large_logs},
        "tmp": {"entries": tmp_entries, "total_mb": round(tmp_bytes / 1024 / 1024, 2), "stale_items_over_24h": stale_tmp},
        "vault_lock_files": lock_files,
        "recent_checkin_log_errors": recent_checkin_errors,
    }


def cleanup_toolkit_home(dry_run: bool = False, days: float = 7.0, max_age_hours: float = 24.0) -> dict:
    """清理 Toolkit Home 下的陈旧临时文件与过期日志。

    - tmp/ 下超过 max_age_hours 未修改的直属文件/子目录/目录联接（联接只解除自身，绝不删目标）；
    - logs/ 下除 checkin.log、bridge_usage.jsonl 外超过 days 天未写入且非锁定的 .log/.log.* 直属文件。
    绝不删除 checkin.log、bridge_usage.jsonl 或最近 24h 内修改的文件。
    removed 与 skipped 互斥：只有真实删除成功（dry-run 下为计划删除）的项才进入 removed。
    """
    home = home_dir().resolve()
    tmp_dir = home / "tmp"
    logs_dir = home / "logs"
    for p in (tmp_dir, logs_dir):
        if os.path.lexists(str(p)) and _is_link_or_junction(p):
            raise DWTKError(f"拒绝清理：目标目录本身是链接/联接，可能导致越界: {p}")

    now = time.time()
    removed = []
    freed_bytes = 0
    skipped = []
    protected_names = {"checkin.log", "bridge_usage.jsonl"}

    def _try_remove(target: Path, reason: str):
        nonlocal freed_bytes
        # 词法绝对路径校验：不先 resolve()，避免 Junction 被解引用成目标目录
        target_abs = Path(os.path.abspath(str(target)))
        if target_abs.parent not in (tmp_dir, logs_dir) or target_abs in (home, tmp_dir, logs_dir):
            skipped.append({"path": str(target), "reason": "安全边界保护（仅允许 tmp/logs 直属子项），跳过"})
            return

        rel_str = str(target_abs.relative_to(home))
        is_link = _is_link_or_junction(target_abs)
        if is_link:
            # 链接/联接本体：只解除链接本身，目标体积不计入释放空间
            if dry_run:
                removed.append({"path": rel_str, "reason": reason + "（仅计划解除链接本身）", "bytes": 0})
                return
            try:
                if is_junction(target_abs):
                    remove_link_only(target_abs)
                else:
                    target_abs.unlink()
                if os.path.lexists(str(target_abs)):
                    raise OSError("链接解除后路径仍然存在")
                removed.append({"path": rel_str, "reason": reason + "（仅解除链接，目标未动）", "bytes": 0})
            except (OSError, DWTKError) as e:
                skipped.append({"path": str(target_abs), "reason": f"解除链接失败: {e}"})
            return

        try:
            if target_abs.is_dir():
                size = _dir_size_bytes(target_abs)
            elif target_abs.is_file():
                size = target_abs.stat().st_size
            else:
                size = 0
        except OSError:
            size = 0

        if dry_run:
            removed.append({"path": rel_str, "reason": reason, "bytes": size})
            freed_bytes += size
            return

        try:
            if target_abs.is_dir():
                _strip_nested_reparse_points(target_abs)
                shutil.rmtree(str(target_abs), ignore_errors=False)
            else:
                target_abs.unlink(missing_ok=True)
            if os.path.lexists(str(target_abs)):
                raise OSError("删除后路径仍然存在（可能有占用或残留文件）")
        except (OSError, DWTKError) as e:
            skipped.append({"path": str(target_abs), "reason": f"删除失败（可能正被占用）: {e}"})
            return

        # 仅在删除成功后登记 removed 与释放字节数
        removed.append({"path": rel_str, "reason": reason, "bytes": size})
        freed_bytes += size

    if tmp_dir.is_dir():
        for child in sorted(tmp_dir.iterdir()):
            try:
                age_h = (now - child.lstat().st_mtime) / 3600
            except OSError:
                continue
            if age_h >= max_age_hours:
                _try_remove(child, f"tmp 临时项超过 {max_age_hours:g} 小时未使用")

    if logs_dir.is_dir():
        for f in sorted(logs_dir.iterdir()):
            if f.name in protected_names:
                continue
            # 只对文件或文件链接做扩展名筛选，跳过目录
            if not is_junction(f) and not f.is_file():
                continue
            if not (f.name.endswith(".log") or ".log." in f.name):
                continue
            try:
                age_d = (now - f.lstat().st_mtime) / 86400
            except OSError:
                continue
            if age_d >= days:
                _try_remove(f, f"旧日志超过 {days:g} 天未写入")

    return {
        "dry_run": bool(dry_run),
        "home": str(home),
        "removed_count": len(removed),
        "removed": removed,
        "freed_mb": round(freed_bytes / 1024 / 1024, 2),
        "skipped": skipped,
        "note": (
            "演练模式：removed 为计划删除清单，未实际删除（去掉 --dry-run 执行清理）"
            if dry_run
            else "清理完成（removed 均为实际删除成功项，失败与受保护项见 skipped）"
        ),
    }
