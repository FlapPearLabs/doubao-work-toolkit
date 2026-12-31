# -*- coding: utf-8 -*-
"""路径、原子写入、跨平台互斥锁与安全目录约束。"""

import argparse
import contextlib
import json
import os
import re
import tempfile
import time
from pathlib import Path


class DWTKError(Exception):
    pass


class CLIArgumentParser(argparse.ArgumentParser):
    """参数错误抛 DWTKError（由顶层统一映射为退出码 1）而非 SystemExit(2)。

    argparse 在 add_subparsers() 时会将 parser_class 继承为当前 parser 的类型，
    因此只需根解析器使用本类，所有子命令参数错误同样统一抛出 DWTKError。
    """

    def error(self, message):
        raise DWTKError(f"参数错误: {message}")


def home_dir() -> Path:
    override = os.environ.get("DWTK_HOME", "").strip()
    p = Path(override).expanduser() if override else Path.home() / ".doubaowork-toolkit"
    return p.resolve()


def ensure_home() -> Path:
    p = home_dir()
    for sub in (p, p / "vault", p / "vault" / ".trash", p / "profiles", p / "backups", p / "tmp"):
        sub.mkdir(parents=True, exist_ok=True)
    return p


def profiles_meta_path() -> Path:
    return home_dir() / "vault" / "profiles.json"


def tombstones_path() -> Path:
    return home_dir() / "vault" / "tombstones.json"


def workspace_meta_path() -> Path:
    return home_dir() / "workspace.json"


def runtime_meta_path() -> Path:
    return home_dir() / "vault" / "runtime.json"


def trash_dir() -> Path:
    return home_dir() / "vault" / ".trash"


def backups_dir() -> Path:
    return home_dir() / "backups"


def sanitize_alias(alias: str) -> str:
    s = (alias or "").strip()
    s = re.sub(r"[^\w\-.一-鿿]", "_", s)
    s = s.strip("._-")
    if not s:
        raise DWTKError("账号别名不能为空（可用中文、字母、数字、下划线、短横线）")
    if s.lower() in ("all", "list", "status", "help"):
        raise DWTKError(f"别名与保留字冲突: {s}")
    return s[:48]


def atomic_write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, str(path))
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def read_json(path: Path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise DWTKError(f"本地配置文件已损坏（非合法 JSON）: {path}（{e}）。请检查或从备份恢复，切勿强行覆盖。") from e
    except OSError as e:
        raise DWTKError(f"读取本地配置文件失败: {path}（{e}）") from e


def is_inside(child: Path, parent: Path) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def is_reparse_point(path: Path) -> bool:
    """是否为符号链接或 NTFS 重解析点（含 Junction），不跟随链接目标。"""
    try:
        if Path(path).is_symlink():
            return True
        if os.name == "nt":
            attrs = getattr(os.lstat(str(path)), "st_file_attributes", 0)
            return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False
    return False


@contextlib.contextmanager
def file_lock(name: str = "vault", timeout: float = 30.0):
    """跨进程文件锁，防止并发签到/切号互相覆盖 profiles.json。"""
    ensure_home()
    lock_path = home_dir() / "vault" / f"{name}.lock"
    f = open(lock_path, "a+b")
    try:
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            f.write(b"\0")
            f.flush()
        deadline = time.monotonic() + timeout
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise DWTKError(f"获取锁超时: {lock_path}（可能有另一个 dwtool 正在运行）")
                    time.sleep(0.15)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise DWTKError(f"获取锁超时: {lock_path}")
                    time.sleep(0.15)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


def walk_json_by_keys(obj, wanted_keys, max_depth: int = 6, max_list_items: int = 20, case_insensitive: bool = True):
    """递归遍历 JSON 字典/列表，产出 (命中的键名, 值) 列表（供身份/接口字段提取共用，J-02）。"""
    wanted = {str(k).lower() for k in wanted_keys} if case_insensitive else set(wanted_keys)
    out = []

    def _walk(node, depth: int):
        if depth > max_depth:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                ks = str(k).lower() if case_insensitive else str(k)
                key_cmp = ks if case_insensitive else ks
                if key_cmp in wanted:
                    out.append((ks, v))
                if isinstance(v, (dict, list)):
                    _walk(v, depth + 1)
        elif isinstance(node, list):
            for item in node[:max_list_items]:
                _walk(item, depth + 1)

    _walk(obj, 0)
    return out


def find_first_json_scalar(obj, keys, predicate=None, max_depth: int = 8, max_list_items: int = 30):
    """在 JSON 树中按给定候选键名顺序（字典内优先）查找第一个满足 predicate 的值，找不到返回 None。"""
    key_list = list(keys)

    def _walk(node, depth):
        if depth > max_depth:
            return None
        if isinstance(node, dict):
            for k in key_list:
                if k in node:
                    v = node[k]
                    if predicate is None or predicate(v):
                        return v
            for v in node.values():
                if isinstance(v, (dict, list)):
                    r = _walk(v, depth + 1)
                    if r is not None:
                        return r
        elif isinstance(node, list):
            for item in node[:max_list_items]:
                r = _walk(item, depth + 1)
                if r is not None:
                    return r
        return None

    return _walk(obj, 0)


def mask_uid(uid: str) -> str:
    s = str(uid or "")
    if len(s) <= 6:
        return s[:2] + "***" if s else "-"
    return f"{s[:3]}***{s[-3:]}"


def stable_python_exe() -> Path:
    """优先选择稳定的系统 Python（避开豆包沙盒运行时目录，防止升级后启动器失效）。"""
    import shutil
    import subprocess
    import sys

    candidates = []
    py_launcher = shutil.which("py")
    if py_launcher:
        try:
            r = subprocess.run([py_launcher, "-3", "-c", "import sys; print(sys.executable)"], capture_output=True, timeout=10)
            if r.returncode == 0:
                candidates.append(Path(r.stdout.decode("utf-8", "replace").strip().splitlines()[0]))
        except Exception:
            pass
    candidates.append(Path(sys.executable))
    for c in candidates:
        s = str(c)
        if c.is_file() and "sandbox_runtime" not in s.lower() and "WindowsApps" not in s:
            return c
    return Path(sys.executable)
