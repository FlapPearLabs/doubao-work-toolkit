# -*- coding: utf-8 -*-
"""命令与 `dw-*` 启动器垫片的唯一数据源（参考 workbuddy-toolkit 的单源别名表设计）。

cli.py 的 help/tools、install.py 生成的 .cmd、uninstall.py 清理清单、doctor.py 的完整性检查
全部从本模块读取，避免多处手写漂移。
"""

CATEGORIES = [
    ("agent", "指挥豆包工作干活（外部 Agent 入口）"),
    ("account", "多账号与凭据管理"),
    ("automation", "自动签到与计划任务"),
    ("workspace", "工作区一致性与磁盘维护"),
    ("system", "帮助、工具清单与交互控制台"),
]

COMMAND_SPECS = [
    # ---- 外部 Agent 指挥入口 ----
    {
        "name": "chat", "aliases": ["ask", "run", "exec"], "shims": ["dw-chat"],
        "category": "agent", "summary": "直接指挥豆包工作原生 Agent 执行电脑/办公任务（支持多轮续聊、JSON 输出）",
        "interactive": False, "long_running": False,
        "examples": [
            'dwtool chat "查询本机 C 盘剩余空间" --json',
            'dw-chat "把桌面 a.txt 改名为 b.txt" --account 主号',
            'dwtool run "接着上面的任务继续" --session <session_id>',
        ],
    },
    {
        "name": "bridge", "aliases": [], "shims": ["dw-bridge"],
        "category": "agent", "summary": "原生任务桥状态与历史会话映射查询（支持 --json）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool bridge status", "dwtool bridge sessions --json"],
    },
    {
        "name": "acp", "aliases": [], "shims": ["dw-acp"],
        "category": "agent", "summary": "以标准 ACP (stdio JSON-RPC) 服务运行，供其他 Agent 接入；--print-config 输出客户端配置",
        "interactive": False, "long_running": True,
        "examples": ["dwtool acp --account 主号", "dwtool acp --print-config"],
    },
    {
        "name": "models", "aliases": [], "shims": ["dw-models"],
        "category": "agent", "summary": "查看豆包工作可用模型清单、上下文窗口、默认模型与模式（官方签名接口）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool models", "dwtool models --json"],
    },
    {
        "name": "skills", "aliases": [], "shims": ["dw-skills"],
        "category": "agent", "summary": "查看账号在豆包工作里可用的原生技能/Skills 列表（官方签名接口）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool skills", "dw-skills --json"],
    },
    {
        "name": "usage", "aliases": [], "shims": ["dw-usage"],
        "category": "agent", "summary": "查看多额度池/时间窗口/逐批次额度消耗与进度、到期时间、签到入账与积分流水及本地任务统计",
        "interactive": False, "long_running": False,
        "examples": ["dwtool usage", "dwtool usage --local", "dw-usage --json"],
    },
    # ---- 多账号 ----
    {
        "name": "login", "aliases": [], "shims": ["dw-login"],
        "category": "account", "summary": "打开隔离窗口扫码登录，成功后自动保存凭据并用 DPAPI 加密备份 Cookie",
        "interactive": True, "long_running": False,
        "examples": ["dwtool login 主号", "dwtool login 副号 --close"],
    },
    {
        "name": "list", "aliases": ["ls"], "shims": ["dw-list"],
        "category": "account", "summary": "查看已保存的账号列表、运行状态、最近签到与备份状态",
        "interactive": False, "long_running": False,
        "examples": ["dwtool list", "dw-list --json"],
    },
    {
        "name": "status", "aliases": [], "shims": ["dw-status"],
        "category": "account", "summary": "查看主客户端、Toolkit 运行中实例与自动签到计划任务状态",
        "interactive": False, "long_running": False,
        "examples": ["dwtool status", "dw-status --json"],
    },
    {
        "name": "switch", "aliases": ["open"], "shims": ["dw-switch"],
        "category": "account", "summary": "秒切/打开指定账号（独立 Profile 免重登；省略别名时在终端显示菜单）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool switch 主号", "dwtool 主号"],
    },
    {
        "name": "stop", "aliases": [], "shims": ["dw-stop"],
        "category": "account", "summary": "优雅关闭 Toolkit 账号实例（只动 Toolkit Profile，绝不影响主客户端）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool stop 主号", "dwtool stop --all"],
    },
    {
        "name": "remove", "aliases": ["rm"], "shims": ["dw-remove"],
        "category": "account", "summary": "删除账号（移入本地回收站可恢复；支持 --list-trash / --restore / --purge / --empty-trash）",
        "interactive": False, "long_running": False,
        "examples": ["dw-remove 副号 -y", "dw-remove --list-trash", "dw-remove --restore <回收站文件名>"],
    },
    {
        "name": "trash", "aliases": [], "shims": ["dw-trash"],
        "category": "account", "summary": "回收站管理：list / restore / purge",
        "interactive": False, "long_running": False,
        "examples": ["dwtool trash list"],
    },
    {
        "name": "audit", "aliases": [], "shims": ["dw-audit"],
        "category": "account", "summary": "只读凭据健康巡检（检查登录态是否有效，不触发领取）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool audit", "dw-audit --json"],
    },
    # ---- 自动化 ----
    {
        "name": "checkin", "aliases": [], "shims": ["dw-checkin"],
        "category": "automation", "summary": "执行多账号每日签到（默认后台 headless，后端幂等）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool checkin", "dwtool checkin 主号", "dw-checkin --json"],
    },
    {
        "name": "schedule", "aliases": [], "shims": ["dw-schedule"],
        "category": "automation", "summary": "管理 Windows 自动签到计划任务（默认登录+联网后执行，不依赖项目目录）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool schedule install", "dwtool schedule status", "dwtool schedule run --via-task"],
    },
    # ---- 工作区与维护 ----
    {
        "name": "workspace", "aliases": [], "shims": ["dw-workspace"],
        "category": "workspace", "summary": "跨账号工作区一致性（skills 目录共享链接与回滚）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool workspace status", "dwtool workspace apply", "dwtool workspace rollback"],
    },
    {
        "name": "doctor", "aliases": [], "shims": ["dw-doctor"],
        "category": "workspace", "summary": "环境/凭据/运行时兼容性诊断；--probe 隔离实例实测；--inspect-logs 日志与异常取证",
        "interactive": False, "long_running": False,
        "examples": ["dw-doctor", "dw-doctor --probe", "dw-doctor --inspect-logs"],
    },
    {
        "name": "cleanup", "aliases": [], "shims": ["dw-cleanup"],
        "category": "workspace", "summary": "清理 Toolkit 自有的过期临时目录与旧日志（严格限定在 Toolkit Home 内）",
        "interactive": False, "long_running": False,
        "examples": ["dwtool cleanup --dry-run", "dwtool cleanup --days 7"],
    },
    # ---- 系统入口 ----
    {
        "name": "help", "aliases": [], "shims": ["dw-help"],
        "category": "system", "summary": "查看当前版本完整命令帮助、dw-* 垫片对照表或指定子命令帮助",
        "interactive": False, "long_running": False,
        "examples": ["dw-help", "dwtool help chat", "dwtool help --json"],
    },
    {
        "name": "tools", "aliases": [], "shims": ["dw-tools"],
        "category": "system", "summary": "机器可读的 Toolkit 工具与参数 Schema 清单，或用 JSON 参数统一调用工具",
        "interactive": False, "long_running": False,
        "examples": [
            "dw-tools --json",
            'dwtool tools call chat --args "{\\"text\\":\\"查询当前时间\\",\\"json\\":true}"',
        ],
    },
    {
        "name": "tool", "aliases": [], "shims": ["dw-tool"],
        "category": "system", "summary": "中文交互式控制中心（免记命令、菜单回退、退出时输出操作审计）",
        "interactive": True, "long_running": False,
        "examples": ["dw-tool", "dwtool tool"],
    },
]

# 无子命令前缀的主启动器（安装到 <home>/bin 的 .cmd 文件名 -> 预置 argv 列表）
BASE_LAUNCHERS = {
    "dwtool": [],
    "dwtk": [],
    "dw": [],
}

# 历史版本兼容启动器（v0.2.0 曾提供）
LEGACY_LAUNCHERS = {
    "dwchat": ["chat"],
}


def launcher_map() -> dict:
    """返回 {启动器名(不含.cmd): 预置 argv 列表}，供 install/uninstall/doctor 统一使用。"""
    out = dict(BASE_LAUNCHERS)
    for spec in COMMAND_SPECS:
        for shim in spec["shims"]:
            out[shim] = [spec["name"]]
    for name, argv in LEGACY_LAUNCHERS.items():
        out.setdefault(name, list(argv))
    return out


def shim_map() -> dict:
    """返回 {可执行名 stem(小写): 预置 argv 列表}，用于 main() 按调用名自动分发。"""
    m = {}
    for name, argv in launcher_map().items():
        m[name.lower()] = list(argv)
    return m


def resolve_shim_argv(prog: str, argv) -> list:
    """根据 sys.argv[0] 的文件名识别 dw-* 垫片，自动补上对应子命令。"""
    import os

    stem = os.path.basename(str(prog or "")).lower()
    changed = True
    while changed:
        changed = False
        for suffix in (".exe", ".cmd", ".bat", ".py", "-script"):
            if stem.endswith(suffix) and len(stem) > len(suffix):
                stem = stem[: -len(suffix)]
                changed = True
    mapping = shim_map()
    if stem in mapping:
        prefix = mapping[stem]
        rest = list(argv)
        # 若用户通过垫片再显式传了同名子命令，则不重复插入
        if prefix and rest and rest[0] == prefix[0]:
            return rest
        return list(prefix) + rest
    return list(argv)


def all_cli_tokens() -> set:
    tokens = set()
    for spec in COMMAND_SPECS:
        tokens.add(spec["name"])
        tokens.update(spec.get("aliases") or [])
    return tokens


def is_tools_callable(spec: dict) -> bool:
    """tools call 是否允许内嵌调用该命令（manifest 展示与运行时闸门共用的单一判定，S-01）。"""
    return not (spec.get("interactive") or spec.get("long_running") or spec.get("name") == "tools")


def canonical_name(name: str) -> str:
    q = str(name or "")
    for spec in COMMAND_SPECS:
        if spec["name"] == q or q in (spec.get("aliases") or []):
            return spec["name"]
    # 支持按快捷垫片名（如 dw-chat / DW-STATUS）反查对应规范命令名（P-110）
    low = q.lower()
    for spec in COMMAND_SPECS:
        pool = [spec["name"]] + list(spec.get("aliases") or []) + list(spec.get("shims") or [])
        if low in [str(x).lower() for x in pool]:
            return spec["name"]
    return q


def find_spec(name: str) -> dict:
    cn = canonical_name(name)
    for spec in COMMAND_SPECS:
        if spec["name"] == cn:
            return spec
    raise KeyError(name)
