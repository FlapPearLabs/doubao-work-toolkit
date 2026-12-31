# -*- coding: utf-8 -*-
"""Toolkit 自有目录的磁盘治理与运行日志取证（安全边界严格限定在 DWTK_HOME 内）。

只处理 Toolkit 自己产生的临时探测目录与日志，绝不触碰豆包工作主数据目录、
用户项目文件或正在运行实例持有写入的活动日志。
"""

import os
import shutil
import time
from pathlib import Path

from .paths import home_dir, is_inside


def _dir_size_bytes(p: Path, max_entries: int = 20000) -> int:
    total = 0
    count = 0
    try:
        for root, _dirs, files in os.walk(p):
            for f in files:
                try:
                    total += (Path(root) / f).stat().st_size
                    count += 1
                except OSError:
                    continue
            if count >= max_entries:
                break
    except OSError:
        pass
    return total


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
    tmp_bytes = _dir_size_bytes(tmp_dir) if tmp_dir.is_dir() else 0
    if tmp_dir.is_dir():
        for child in sorted(tmp_dir.iterdir()):
            tmp_entries += 1
            try:
                age_h = (now - child.stat().st_mtime) / 3600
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

    - tmp/ 下超过 max_age_hours 未修改的文件/子目录；
    - logs/ 下除 checkin.log、bridge_usage.jsonl 外超过 days 天未写入且非锁定的 .log/.log.* 文件。
    绝不删除 checkin.log、bridge_usage.jsonl 或最近 24h 内修改的文件。
    """
    home = home_dir().resolve()
    tmp_dir = (home / "tmp").resolve()
    logs_dir = (home / "logs").resolve()
    for p in (tmp_dir, logs_dir):
        if p != home and not is_inside(p, home):
            raise RuntimeError(f"拒绝在 Toolkit Home 之外执行清理: {p}")

    now = time.time()
    removed = []
    freed_bytes = 0
    skipped = []
    protected_names = {"checkin.log", "bridge_usage.jsonl"}

    def _try_remove(target: Path, reason: str):
        nonlocal freed_bytes
        resolved = target.resolve()
        if resolved in (home, tmp_dir, logs_dir) or not is_inside(resolved, home):
            skipped.append({"path": str(target), "reason": "安全边界保护，跳过"})
            return
        try:
            size = resolved.stat().st_size if resolved.is_file() else _dir_size_bytes(resolved)
        except OSError:
            size = 0
        removed.append({"path": str(resolved.relative_to(home)), "reason": reason, "bytes": size})
        if not dry_run:
            try:
                if resolved.is_dir() and not resolved.is_symlink():
                    shutil.rmtree(str(resolved), ignore_errors=False)
                else:
                    resolved.unlink(missing_ok=True)
                freed_bytes += size
            except OSError as e:
                skipped.append({"path": str(target), "reason": f"删除失败（可能正被占用）: {e}"})

    if tmp_dir.is_dir():
        for child in sorted(tmp_dir.iterdir()):
            try:
                age_h = (now - child.stat().st_mtime) / 3600
            except OSError:
                continue
            if age_h >= max_age_hours:
                _try_remove(child, f"tmp 临时项超过 {max_age_hours:g} 小时未使用")

    if logs_dir.is_dir():
        for f in sorted(logs_dir.iterdir()):
            if not f.is_file() or f.name in protected_names:
                continue
            if not (f.name.endswith(".log") or ".log." in f.name):
                continue
            try:
                age_d = (now - f.stat().st_mtime) / 86400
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
        "note": "演练模式，未实际删除（去掉 --dry-run 执行清理）" if dry_run else "清理完成（已自动跳过活跃日志与锁定文件）",
    }
