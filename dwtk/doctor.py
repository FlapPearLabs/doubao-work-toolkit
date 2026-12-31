# -*- coding: utf-8 -*-
"""环境与运行时兼容性诊断（doctor）。"""

import json
import platform
import shutil
import sys
import time
from pathlib import Path

from . import VERSION, catalog, cdp, process, workspace
from .paths import ensure_home, home_dir, is_inside
from .vault import load_profiles


def run_doctor(probe: bool = False) -> dict:
    ensure_home()
    checks = []
    hard_ok = True

    def add(name: str, ok: bool, detail: str, critical: bool = False):
        nonlocal hard_ok
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "critical": critical})
        if critical and not ok:
            hard_ok = False

    py_ok = sys.version_info >= (3, 9)
    add("python_version", py_ok, f"{platform.python_version()} ({sys.executable})", critical=True)

    exe = None
    try:
        exe = process.find_doubaowork_exe()
        add("client_exe", True, f"{exe} (version={process.read_app_version(exe)})", critical=True)
    except Exception as e:
        add("client_exe", False, str(e), critical=True)

    # DPAPI 加解密回环（只在内存中进行，不写文件）
    try:
        from .dpapi import protect_bytes, unprotect_bytes

        marker = b"dwtool-doctor-dpapi-selftest"
        assert unprotect_bytes(protect_bytes(marker)) == marker
        add("dpapi_roundtrip", True, "Windows DPAPI 加密/解密回环正常（不落明文）", critical=True)
    except Exception as e:
        add("dpapi_roundtrip", False, f"DPAPI 自测失败: {e}", critical=True)

    # Junction 创建 + 仅删链接不伤目标 自测
    tmp_root = home_dir() / "tmp" / f"doctor_junction_{int(time.time() * 1000)}"
    try:
        target_dir = tmp_root / "target"
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "probe.txt").write_text("ok", encoding="utf-8")
        link = tmp_root / "link"
        workspace.create_junction(link, target_dir)
        visible = (link / "probe.txt").is_file()
        workspace.remove_link_only(link)
        target_still_there = (target_dir / "probe.txt").is_file()
        shutil.rmtree(tmp_root, ignore_errors=True)
        ok = visible and target_still_there
        add("junction_safe", ok, "目录联接创建成功，且移除联接未删除目标文件" if ok else "Junction 自测未通过")
    except Exception as e:
        shutil.rmtree(tmp_root, ignore_errors=True)
        add("junction_safe", False, f"目录联接自测异常: {e}")

    # 主实例与 Cookie 加密元数据（只读键名，不读密钥值、不读 Cookies 文件）
    main_udd = process.main_user_data_dir()
    main_info = process.find_running_instance(main_udd)
    ls_path = main_udd / "Local State"
    crypt_info = {}
    if ls_path.is_file():
        try:
            ls = json.loads(ls_path.read_text(encoding="utf-8"))
            crypt_info = {k: ("存在" if k in ls.get("os_crypt", {}) else "缺失") for k in ("encrypted_key", "app_bound_encrypted_key")}
        except Exception:
            pass
    add(
        "main_profile_observed",
        True,
        f"主数据目录={main_udd}；主实例={'运行中 pid=' + str(main_info['pid']) if main_info else '未运行'}；os_crypt={crypt_info}；Toolkit 默认只读观察、不修改主目录",
    )

    profiles = load_profiles()
    bad_dirs = [a for a, p in profiles.items() if not Path(p.get("user_data_dir", "")).is_dir()]
    add("vault_profiles", not bad_dirs, f"已保存 {len(profiles)} 个账号档案" + (f"；目录缺失: {bad_dirs}" if bad_dirs else "，目录均存在"))

    # 启动器与自包含运行库完整性检查
    bin_dir = home_dir() / "bin"
    expected_cmds = list(catalog.launcher_map().keys())
    missing_launchers = [f"{name}.cmd" for name in expected_cmds if not (bin_dir / f"{name}.cmd").is_file()]
    add(
        "dw_launchers",
        not missing_launchers,
        f"{bin_dir} 下已有 {len(expected_cmds) - len(missing_launchers)}/{len(expected_cmds)} 个启动器（含 dw-* 垫片）"
        + (f"；缺失: {missing_launchers[:5]}（重新运行 install.py 补齐）" if missing_launchers else "（含 dw-help / dw-tools / dw-doctor）"),
    )
    lib_pkg = home_dir() / "lib" / "dwtk"
    required_mods = ("cli.py", "bridge.py", "acp.py", "catalog.py", "insights.py", "cleanup.py")
    missing_mods = [m for m in required_mods if not (lib_pkg / m).is_file()]
    add(
        "self_contained_lib",
        not missing_mods,
        f"自包含运行库 {lib_pkg} " + ("模块齐全（不依赖项目源码目录）" if not missing_mods else f"缺少模块: {missing_mods}（请运行 install.py）"),
    )

    if probe:
        probe_root = home_dir() / "profiles" / f"_doctor_probe_{int(time.time())}"
        udd = probe_root / "User Data"
        launched = False
        try:
            info = process.launch_instance(udd, headless=True, startup_timeout=30)
            launched = True
            port = info["port"]
            ver = cdp.browser_version(port)
            t = cdp.ensure_page_target(port, "about:blank")
            val = cdp.evaluate(port, "1+1", await_promise=False, timeout=10)
            ok = val == 2 and bool(ver.get("Browser"))
            add("isolated_cdp_probe", ok, f"隔离 headless 多实例并存 + CDP 正常（Browser={ver.get('Browser')}）")
        except Exception as e:
            add("isolated_cdp_probe", False, f"隔离实例探测失败: {type(e).__name__}: {e}")
        finally:
            try:
                cleaned = process.cleanup_temp_profile_dir(udd)
            except Exception:
                cleaned = False
            add("probe_cleanup", cleaned, "探测临时 Profile 已完全清理" if cleaned else f"临时目录仍残留（可手动删除）: {probe_root}")

    return {
        "version": VERSION,
        "ok": hard_ok,
        "home": str(home_dir()),
        "checks": checks,
    }
