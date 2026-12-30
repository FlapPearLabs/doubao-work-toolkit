# -*- coding: utf-8 -*-
"""Windows DPAPI（CryptProtectData / CryptUnprotectData）封装。

凭据备份只以 DPAPI 密文落盘，绝不持久化明文 Cookie / Token。
CRYPTPROTECT_UI_FORBIDDEN 保证后台定时任务运行时不会弹窗卡死。
"""

import ctypes
import ctypes.wintypes as wt
from pathlib import Path

from .paths import DWTKError

CRYPTPROTECT_UI_FORBIDDEN = 0x1


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _check_windows():
    import sys

    if sys.platform != "win32":
        raise DWTKError("当前凭据备份加密仅支持 Windows DPAPI；在非 Windows 系统不会写入明文备份")


def protect_bytes(raw: bytes, entropy: bytes = b"doubao-work-toolkit/v1") -> bytes:
    _check_windows()
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError("raw must be bytes")
    buf = ctypes.create_string_buffer(bytes(raw)) if raw else ctypes.create_string_buffer(1)
    ent_buf = ctypes.create_string_buffer(entropy) if entropy else None
    in_blob = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    ent_blob = DATA_BLOB(len(entropy), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_byte))) if entropy else None
    out_blob = DATA_BLOB(0, None)
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "DoubaoWork Toolkit credential backup",
        ctypes.byref(ent_blob) if ent_blob else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def unprotect_bytes(enc: bytes, entropy: bytes = b"doubao-work-toolkit/v1") -> bytes:
    _check_windows()
    if not isinstance(enc, (bytes, bytearray)) or not enc:
        raise DWTKError("空的 DPAPI 密文")
    buf = ctypes.create_string_buffer(bytes(enc))
    ent_buf = ctypes.create_string_buffer(entropy) if entropy else None
    in_blob = DATA_BLOB(len(enc), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    ent_blob = DATA_BLOB(len(entropy), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_byte))) if entropy else None
    out_blob = DATA_BLOB(0, None)
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob) if ent_blob else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def write_encrypted_file(path: Path, plaintext: bytes) -> None:
    import os
    import tempfile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = protect_bytes(plaintext)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_encrypted_file(path: Path) -> bytes:
    path = Path(path)
    return unprotect_bytes(path.read_bytes())
