# Doubao Work Toolkit（豆包工作 Toolkit）

参考 [`workbuddy-toolkit`](https://github.com/FlapPearLabs/workbuddy-toolkit) 的旁路设计原则，为**豆包工作（DoubaoWork 桌面客户端）**实现的多账号本地工具箱：

- **多账户切换 / 多开并存**：一号一个独立 `--user-data-dir` Profile 目录，切换免重登，互不覆盖 Token；还支持多个账号同时在线。
- **扫码自动保存凭据**：打开独立的官方客户端窗口扫码，工具自动检测登录成功并入库；凭据主体留在 Chromium 加密存储中，额外导出备份一律用 **Windows DPAPI 加密**，绝不落明文 Cookie。
- **自动多账户签到**：使用豆包工作自己的签到接口（`DailyCheckIn`，参数 `scene` = `campaignGroupCode`），在客户端自己的 `https://www.doubao.com` 页面上下文里通过 CDP **调用官方前端签到函数模块**（由官方请求拦截器自动附带 `a_bogus` 签名与 `agw-js-conv: str` 请求头），默认 headless 后台串行执行，后端原生幂等不重复发奖。
- **工作区一致性**：统一共享项目目录，并可用 NTFS 目录联接（Junction）让各账号共享同一份 `skills`；修改前自动备份原目录，支持一键 `rollback`。
- **原生任务桥（CLI / ACP，v0.2.0 新增）**：把**豆包工作本体的本地运行 Agent**（不是网页版聊天）封装成 `dwtool chat` 命令行接口和 `dwtool acp`（标准 ACP stdio 服务），让 Claude Code、Zed、OpenCode 或任何外部脚本/Agent 直接下发任务、让豆包工作去调用本机工具与命令并流式返回结果。
- **对齐 workbuddy 的 `wb-*` 命令体系（v0.3.0 新增）**：单一数据源 `dwtk/catalog.py` 统一驱动 **22 个 `dw-*` 快捷命令**（`dw-doctor` ↔ `wb-doctor`、`dw-help` ↔ `wb-help`、`dw-tools`/`dw-tool` ↔ `wb-tool` 等）与 `dwtool` 子命令；新增工具 Schema 清单与统一调用 `dwtool tools --json` / `dwtool tools call <name> --args -`（stdin 传 JSON，跨 Agent 最稳）、官方签名只读查询 `models` / `skills` / `usage`（额度、订阅、重置卡与本地桥接任务统计）、自带运行目录治理 `cleanup`、取证版 `doctor --inspect-logs`，以及交互控制台 `dw-tool`（会话结束输出操作审计报告）。面向 AI Agent 的入口说明见 [`llms.txt`](llms.txt)，完整参数手册见 [`docs/command-reference.md`](docs/command-reference.md)。
- **安全可回退**：纯旁路集成，不修改 `DoubaoWork.exe` 或应用包；默认不碰你正在使用的主客户端 Profile，不自动改 PATH、不自动建后台定时任务；删除账号进回收站并带墓碑防“自动签到又把它加回来”。

---

## 0. 可行性结论（已在你的电脑上实测验证）

| 能力 | 状态 | 说明 |
|---|---|---|
| 与主客户端并存的隔离多实例 | ✅ 已实测通过 | 独立 `--user-data-dir` + `--remote-debugging-port` 同时运行不冲突，主客户端不受影响 |
| CDP 连接与页面上下文请求 | ✅ 已实测通过 | 零依赖 WebSocket 客户端可连上并执行 `fetch`（未登录请求实测 HTTP 200 返回 JSON） |
| 凭据加密与防明文落盘 | ✅ 已实测通过 | Windows DPAPI 回环测试通过；Profile 自身使用 `os_crypt.encrypted_key`（非 App-Bound） |
| 目录联接共享与无损回滚 | ✅ 已实测通过 | Junction 创建、原目录备份、回滚后原文件完整恢复均有自动化测试覆盖 |
| 扫码入库 / 多号真实签到 / 定时任务 | ✅ 单账号已实测通过 | 已在真实账号（别名 `主号`）上完成扫码入库、可见/无头实例真实签到（发放 200 额度，`quota_grant`）与幂等复跑验证；多号轮换逻辑与单号相同 |
| 原生豆包工作任务桥（CLI / ACP 调用电脑工具） | ✅ 已实测通过 | 在隔离 Profile **headless** 模式下驱动原生界面（`doubaowork-chat`）执行 `hostname`、PowerShell `Get-Date`、`Get-PSDrive C` 等本机查询，返回真实结果；ACP 子进程握手、流式 `session/update`、多轮 `session_id` 续接与优雅退出全部通过 |
| `dw-*` 垫片体系与 `models`/`skills`/`usage`/`tools call` | ✅ v0.3.0 已实测通过 | `bin` 下 26 个 `.cmd` 启动器全部就位，`dw-doctor` 8 项全绿；`dw-models` 实查返回 22 个官方模型、`dw-skills` 返回 28 个原生技能、`dw-usage` 实查剩余额度/订阅/重置卡；`dw-chat --json` 与 `dw-tools call chat --args -` 均已实测驱动豆包工作执行 PowerShell 并返回正确结果 |

> 版本参考：实测客户端 `DoubaoWork.exe` 2.43.5（Chromium `147.0.7727.149`）。运行 `dwtool doctor --probe` 可随时复查当前版本是否仍兼容。

---

## 1. 架构：为什么不照搬 WorkBuddy 的“复制 Token + 改 SQLite user_id”

WorkBuddy Toolkit 的核心是把活跃凭据复制到多个 `.info` 档案、切换前回写最新 Token，再通过 SQLite 触发器置空 `sessions.user_id` 打通本地会话可见性。

豆包工作的情况不同：

1. **技术栈不同**：豆包工作是原生客户端（`DoubaoWork.exe` + Chromium 内核 + Lark 外壳），不是 Electron asar 结构。
2. **凭据就在每个 Chromium Profile 里**：把每个账号放进独立的 `User Data` 目录，浏览器自己负责加密（`os_crypt`）、自动刷新与持久化 Cookie。切号时只是启动目标 Profile，**根本不需要互相覆盖 Cookie**，从根上消除了“旧档案覆盖新 Token”的问题。
3. **关闭时必须处理驻留**：实测发现豆包工作外壳会忽略或驻留 CDP `Browser.close`，并派生 `editor-server.exe` 等持有 Profile 文件句柄的子进程。因此本工具采用“先尝试优雅关闭并等待 → 超时后仅对 Toolkit 自有 Profile 目录的进程做精确批量清理（绝不按进程名一刀切）”。可见窗口模式默认不强杀，避免丢你未保存的弹窗。
4. **云端会话与本地工作区要分开看**：
   - **本地工作区/Skills 可以跨号一致**：本工具用共享目录 + Junction 实现。
   - **云端历史会话列表跟账号 uid 绑定在服务端**：改本地 SQLite 或 JSON 不能让 B 账号看到 A 账号的云端会话列表，强行合并只会造成串号。本工具明确不做这种假共享。

---

## 2. 安装与快速开始

要求：**Windows 10/11**，Python **3.9+**（安装器会自动优先选系统稳定的 `py -3` 解释器，避开豆包沙盒运行时目录里的临时 Python）。

在仓库根目录执行（源码仓库：`https://github.com/FlapPearLabs/doubao-work-toolkit`，默认私有）：

```powershell
# 如果你是通过 git clone 获取的源码：
# git clone https://github.com/FlapPearLabs/doubao-work-toolkit.git
# Set-Location doubao-work-toolkit

python install.py
# 一条命令同时安装自包含运行库 + 启动器 + 开启登录联网自动签到：
# python install.py --with-checkin
# 如需直接敲 dwtool 命令而不用全路径，可显式加 --add-path（重开终端生效）：
# python install.py --add-path
```

安装器会把 `dwtk` 运行库同步到 `~/.doubaowork-toolkit/lib/dwtk`，并在 `~/.doubaowork-toolkit/bin` 下生成 `dwtool.cmd`、`dwtk.cmd`、`dwchat.cmd`、`dw-acp.cmd` 启动器及 ACP 配置 `acp-config.json`（全部指向 `lib` 运行库，不绑定项目目录）。默认**不改 PATH、不建定时任务、不碰主客户端**。

如果想一条命令同时装好启动器并开启登录联网自动签到：

```powershell
python install.py --with-checkin
```

假设启动器路径为 `C:\Users\<你>\.doubaowork-toolkit\bin\dwtool.cmd`（下面统一简写为 `dwtool`）：

### 第 1 步：自检环境

```powershell
dwtool doctor --probe
```

关键项应全部 `[OK]`，包含 `isolated_cdp_probe` 和 `probe_cleanup`。

### 第 2 步：扫码添加多个账号（自动保存凭据）

```powershell
dwtool login 主号
dwtool login 副号A
```

- 每次会弹出一个独立的豆包工作窗口（带独立 Profile），在窗口里用手机扫码登录即可。
- 工具自动轮询检测 `sessionid` Cookie + `/passport/account/info/v2/` 返回有效 `user_id`（实测未登录返回 `user_id: 0` / `error_code: 13`，不会被误判）。
- 成功后自动入库并生成 DPAPI 加密备份 `~/.doubaowork-toolkit/vault/cookies/<slug>.cookies.dpapi`，全程不打印 Cookie 值。
- 默认窗口留在桌面方便你直接开始使用；如想录入完自动关掉窗口加 `--close`。
- 同一账号换别名重新扫码会**平滑更新原档案**（旧目录移入 `backups/` 归档）；不同账号抢同别名会自动加后缀 `_2` 防止覆盖。

### 第 3 步：查看与切换

```powershell
dwtool list
dwtool switch 主号        # 启动或把已运行实例置前；默认不关其他实例（支持多号同开）
dwtool 主号               # 快捷方式：等价于 switch 主号
dwtool switch 主号 --only # 切号时优雅关闭其他 Toolkit 实例（不碰你的主客户端）
dwtool status
dwtool stop 副号A         # 优雅关闭指定 Toolkit 实例
dwtool stop --all         # 关闭所有 Toolkit 实例（主客户端不动）
```

### 第 4 步：签到与健康巡检

```powershell
dwtool audit              # 只读巡检：会话是否有效 + 查询签到状态，不做领取写入
dwtool checkin            # 给全部已保存账号串行签到（未运行的账号自动用 headless 拉起，签完关闭）
dwtool checkin 副号A      # 只签一个号
dwtool checkin --visible  # 调试用：用可见窗口执行，便于观察页面或验证码
dwtool checkin --scene <campaignGroupCode>   # 如默认场景未命中可手动指定活动场景码
```

签到幂等与风控策略（已按真实账号实测校正）：

- 直接调用客户端前端 Rspack 模块里的**官方签到函数**（内部执行 `DailyCheckIn({scene: campaignGroupCode})`），由客户端自己的请求拦截器自动完成 `a_bogus` 签名、公共参数和 `agw-js-conv: str` 请求头。裸 `fetch` 因缺少 `a_bogus` 会被网关拒绝（`code=710010702 系统错误`），工具已绕开此坑。
- 默认活动组码为官方常量 `pc_incentive_task_mvp_v1`（也可用 `--scene` 指定其他活动组码）。
- 后端接口原生幂等：重复调用返回 `checked_in: true` 且 `idempotent: true`，工具据此显示“今日已签到”，绝不重复发奖。奖励状态码 `reward_status` 含义：`1=Pending, 2=Processing, 3=Succeeded, 4=Failed`。
- 执行时会临时打开一个后台 `https://www.doubao.com` 标签页加载前端模块（模块异步注入约需 15~25 秒），用完自动关闭该自建标签；如果账号实例本来没开，则用 `--headless=new` 拉起并在结束后关闭清理，全程不弹窗。
- 若某账号返回 `need_login`，说明凭据已失效，重新执行 `dwtool login <别名>` 扫码即可（会复用原 Profile 目录）。

#### 开机/登录联网后自动签到（集成在 CLI `schedule` 命令中）

专为**电脑不常开、随时开关机**的场景设计，不需要电脑一直开机，也不依赖固定钟点：

```powershell
dwtool schedule install          # 安装“登录后等联网自动签到”（默认模式，普通权限即可，无需管理员）
dwtool schedule status           # 查看触发方式、执行命令、运行库路径与任务状态
dwtool schedule run              # 前台立即执行一次（先检查网络，再幂等签到，结果直接显示）
dwtool schedule run --via-task   # 计划任务在册时后台触发一次；若为登录启动项 VBS 兜底模式则直接执行一次签到
dwtool schedule remove           # 随时移除自动签到任务（账号凭据与数据不受影响）
# 如果你更想要每天固定时间（例如 09:30）：
dwtool schedule install --time 09:30
```

工作方式与安全保证：

1. **触发时机 = 当前用户登录 Windows 时**（`LogonTrigger` 限定当前用户 SID，非管理员即可注册）。只要电脑开机登录，即使错过了固定时间也会自动补签；每天只开一次机就在每次开机联网后自动完成当天签到。
2. **先等联网再签到**：任务启动后先探测 `www.doubao.com:443` TCP 连通性，未联网时循环等待（最长 15 分钟，每 15 秒重试），联网后再执行，避免开机瞬间 Wi-Fi 还没连上就失败。
3. **自包含运行，和项目源码目录完全脱钩**：
   - 安装时自动把 `dwtk` 运行库复制到 `~/.doubaowork-toolkit/lib/dwtk`；
   - 计划任务直接用 `pythonw.exe`（不弹黑色命令行窗口）执行 `~/.doubaowork-toolkit/lib/scheduled_entry.py`；
   - 不写 `PYTHONPATH` 环境变量，**即使删掉项目源码文件夹也能照常运行**（每次 `schedule install` 会自动同步最新运行库到 `lib`）。
4. **并发互斥与原生幂等**：带跨进程文件锁避免重复并发；签到接口本身幂等（`idempotent=true`），当天已签过会直接跳过，开机重启多次也不会重复发奖。
5. 日志统一以 UTF-8 追加写入 `~/.doubaowork-toolkit/logs/checkin.log`。由于登录触发器没有固定时间，`schedule status` 里“下次运行”显示 `N/A` 是 Windows 的正常表现。
6. **权限受限兜底**：若当前 Windows 组策略禁止普通用户注册计划任务（COM 返回拒绝访问），`schedule install` 会自动在当前用户「启动」文件夹写入 `DoubaoWorkDailyCheckin.vbs`（UTF-16LE+BOM，支持中文用户名路径），同样隐藏窗口运行 `lib\scheduled_entry.py` 先等联网再签到。计划任务之后注册成功时会自动删掉该 VBS 防止双跑；`schedule remove` 会同时清理两者。

> 提醒：多账号自动领取可能触发平台风控或受服务条款约束，请自行评估频率与账号数量。

---

## 3. 外部 Agent 调用豆包工作本体：CLI `chat` 与 ACP 服务（v0.2.0 新增）

这一节解决的是：**让外部 Agent 直接调用“豆包工作”本体去接收任务、操作电脑/执行本地工具，再把结果拿回去**。

- **不是**走 `https://www.doubao.com/chat/` 网页版聊天（网页版 headless 会被 `shark_admin` 风控拦截 `rate limited / verify`，且网页聊天不会替你执行电脑工具）。
- **而是**直接驱动隔离 Profile 里的豆包工作原生界面 `doubaowork://doubaowork-chat/chat`（本地运行 Agent，和桌面客户端里点“新工作任务”是同一套链路），默认在 **headless 无头模式**下运行，全程后台静默执行。
- 不修改客户端二进制、不碰你正在使用的主客户端默认 Profile；用完可用 `dwtool stop <别名>` 关闭后台实例。

### 3.1 命令行方式（适合任何脚本、Python/Node 进程或 Claude Code 等 Shell 型 Agent）

```powershell
# 1. 下发一个本机任务（默认使用主号，headless 后台运行，结果打印到 stdout，进度写 stderr）
dwtool chat "请用 PowerShell 查询本机当前时间和主机名，汇总成两行告诉我" --account 主号 --timeout 180

# 2. 要 JSON 结果（方便外部程序解析 conversation_id / session_id / 工具步骤）
dwtool chat "查询 C 盘剩余空间，只读操作" --account 主号 --json

# 3. 流式输出（边生成边打印）
dwtool chat "检查一下 D 盘有哪些大目录，给个简要清单" --stream

# 4. 从标准输入读取任务（管道友好，适合与其他 Agent 串联）
Get-Content .\task.txt | dwtool chat - --json

# 5. 多轮追问：把第一次返回的 session_id（或原生数字 conversation_id）传回 --session
dwtool chat "把刚才查到的结果整理成三行摘要" --session <session_id>

# 6. 查看桥接状态与已保存的会话映射；关闭后台无头实例
dwtool bridge status
dwtool bridge sessions
dwtool stop 主号
```

常用参数说明：

| 参数 | 说明 |
|---|---|
| `--account / -a` | 指定已保存的账号别名（默认 `主号` 或唯一保存的账号） |
| `--session / --session-id` | 传入上次返回的 `session_id`（或豆包工作原生数字会话 ID）进行多轮续聊；默认不传则新建会话并自动分配 `session_id` |
| `--timeout` | 单次任务最长等待秒数（默认 300；外部 Agent 调电脑操作建议设 300~600） |
| `--permission` | 客户端内工具权限确认策略：`allow`（默认，自动点击「允许 / 允许本次」等单次许可，**不点“始终允许”**，不改全局信任设置）、`deny`（自动拒绝）、`manual`（不处理，留给人工或超时） |
| `--visible` | 用可见窗口执行（默认 headless；调试想看豆包工作桌面动作时可加） |
| `--json` / `--stream` | `--json` 输出结构化 JSON；`--stream` 把回复文本实时写入 stdout（两者同时用时优先 JSON） |
| `--close-after` | 本次执行完后自动关闭由本次拉起的后台豆包工作实例 |

退出码：`0` 正常完成；`2` 任务超时或被取消（仅 `chat` 等任务执行场景）；`1` 执行/业务/参数错误（含直接 CLI 的未知参数、未知命令、参数类型错误与互斥参数冲突，统一返回 `1` 而非 `2`）；`3` 网络不可达（自动签到等待网络超时）；`130` Ctrl+C 手动取消。（签到 `checkin`/`audit`、`usage` 查询在任一账号失败时同样返回 `1` 而非 `2`。`--help` / `--version` 返回 `0`；带 `--json` 的调用遇到参数或本地配置损坏错误时，`stdout` 输出合法 JSON 错误对象 `{"ok": false, "error": "..."}`，成功时 `list --json` 等原有返回结构不变。`stop` 支持 `--json` 且任一账号优雅关闭未完成时返回 `1`；`acp` 参数错误只写 stderr 并返回 `1`，绝不污染协议 stdout。）

### 3.2 ACP 协议方式（Agent Client Protocol，适合 Zed / OpenCode / 支持 ACP 的客户端）

`dwtool acp` 在标准输入/输出上运行**标准 ACP stdio 服务**（NDJSON JSON-RPC 2.0，协议版本 `1`）：

- 支持方法：`initialize`、`authenticate`、`session/new`、`session/load`、`session/resume`、`session/prompt`、`session/cancel`、`session/set_mode`、`session/set_model`。
- `session/prompt` 执行期间实时发送 `session/update`：
  - `agent_message_chunk`：豆包工作回复正文的增量流；
  - `agent_thought_chunk`：工具执行步骤、权限处理与进度状态。
- 完成后响应 `{stopReason: "end_turn", _meta: {conversationId, durationSeconds, account}}`（超时或取消为 `"cancelled"`）。
- 支持客户端中途发 `session/cancel` 打断正在运行的电脑任务。
- 默认在 ACP 服务退出时自动关闭由它自己拉起的后台豆包工作实例；加 `--keep-alive` 可保留实例以便下次秒连。

**一键生成外部客户端配置**（避免 `.cmd` 包装器在无 shell 启动方式下的兼容问题，直接用 `python.exe -m dwtk.cli acp`）：

```powershell
dwtool acp --print-config --account 主号
```

也可以直接查看安装器生成的现成配置：`C:\Users\<你>\.doubaowork-toolkit\bin\acp-config.json`。

在 Zed 的 `settings.json` 中接入示例（路径以本机实际为准）：

```json
{
  "agent_servers": {
    "doubao-work": {
      "type": "custom",
      "command": "D:\\python\\python.exe",
      "args": ["-m", "dwtk.cli", "acp", "--account", "主号", "--permission", "allow"],
      "env": {
        "PYTHONPATH": "C:\\Users\\<你>\\.doubaowork-toolkit\\lib",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

在其他支持自定义 ACP Agent 的工具（如部分 OpenCode / 通用 ACP 客户端）里，直接填它的 `command / args / env` 即可；也可以在 `session/new` 的 `_meta` 中传 `{"account": "副号A"}` 动态指定某个会话用哪个豆包工作账号。

### 3.3 为什么原生桥接稳定可用（与网页版方案的区别）

- 网页版聊天在 headless 下走 `/chat/completion` 必被服务端风控判为 `rate limited`（`shark_admin` 要求 `verify`），强行绕过容易触发账号风险，且它不是操作电脑的工作 Agent。
- 原生 `doubaowork-chat` 界面是豆包工作桌面端内置的本地面板，headless 下提交任务走的是豆包工作自己的本地 Agent 运行时（`agent_infra`），不会触发上述网页风控，也不会写安装目录日志（桥接启动参数已把 `--log-file` 与工作目录固定到 `~/.doubaowork-toolkit/` 内）。
- 会话持久化：桥接 `session_id`（UUID）与豆包工作原生数字 `conversation_id` 的映射保存在 `~/.doubaowork-toolkit/bridge_sessions.json`，跨 CLI 进程、跨 ACP 服务重启都能恢复上下文。

---

## 4. 工作区一致性用法

```powershell
# 1. 指定一个所有账号共用的工作区根目录（其下 skills 子目录作为共享 skills）
dwtool workspace init --dir "D:\dw-workspace\shared"

# 2. 确保要操作的账号实例已停止（工具会检查，运行中会拒绝并提示）
dwtool stop --all

# 3. 应用目录联接：把各 Profile 的 Default/.doubaowork/skills 指向共享 skills
dwtool workspace apply
dwtool workspace status

# 4. 不满意随时回滚：移除链接并原位恢复被备份的原 skills 目录
dwtool workspace rollback
```

安全保证：

- 原 `skills` 目录若真实存在，会被**整体移动**到 `~/.doubaowork-toolkit/backups/` 下备份，绝不删除原文件。
- 回滚只删除 Junction 重解析点本身（`os.rmdir(link)`），不会顺着链接删除共享目录里的内容。

---

## 5. 回收站、墓碑与数据目录

```powershell
dwtool remove 副号A            # 先 dwtool stop 副号A；Profile 目录整体移入回收站，UID 加入墓碑
dwtool trash list
dwtool trash restore <回收站文件名>   # 原位恢复 Profile 目录和登录态，并移除墓碑
dwtool trash purge <回收站文件名> -y  # 彻底销毁归档（不可恢复）
```

墓碑机制沿用 WorkBuddy Toolkit 的思路：被 `remove` 的账号 uid 会被记录，之后即便重新扫码检测到同一个 uid，也会拒绝自动入库，除非你显式加 `--allow-tombstone`。

所有数据都在用户目录下（可通过环境变量 `DWTK_HOME` 改位置；`scheduled_entry.py` 会自动固化 `<HOME>` 路径，自定义 `DWTK_HOME` 下计划任务即使不继承该环境变量也能读写正确的 `Home`。注意 `.cmd` 启动器按系统 ANSI 代码页**严格编码**：若 `DWTK_HOME` 或 Python 安装路径包含系统代码页无法表示的字符，安装会直接报错而不以 `?` 替换，请改用代码页支持的字符或开启系统 UTF-8 区域设置）：

```text
~/.doubaowork-toolkit/
├── bin/                  # dwtool.cmd / dwtk.cmd / dwchat.cmd / dw-acp.cmd / acp-config.json
├── bridge_sessions.json  # 桥接 session_id <-> 豆包工作原生 conversation_id 映射
├── lib/                  # 自包含运行库（dwtk 包 + scheduled_entry.py）
├── vault/
│   ├── profiles.json     # 非敏感元数据（别名、昵称、uid、Profile 路径、最近签到状态）
│   ├── cookies/          # *.cookies.dpapi（DPAPI 加密的 Cookie 备份，密文落盘）
│   ├── .trash/           # 回收站元数据 JSON
│   └── .trash-data/      # 回收站里的 Profile 目录归档
├── profiles/             # 每个账号独立的 Chromium User Data（浏览器自行加密凭据）
├── backups/              # 被替换的旧 Profile / 原 skills 目录备份
└── logs/                 # 定时签到日志
```

卸载：

```powershell
python uninstall.py                          # 只删启动器；默认保留凭据库，定时任务需加 --remove-task
python uninstall.py --remove-task            # 连计划任务一起注销
# 确认不要任何账号数据时才加：
# python uninstall.py --remove-task --purge-data
```

---

## 6. 安全边界与已知限制

1. **不解密 Cookie 到明文**：工具的请求都在客户端自身的页面上下文里执行 `fetch(credentials='include')`，由浏览器自己带 Cookie 与网页环境，绕开外部裸请求缺失签名参数的问题。
2. **DPAPI 绑定当前 Windows 用户**：`.cookies.dpapi` 只能在生成它的同一台机器、同一个 Windows 用户账户下解开，拷贝到别的电脑解不开。
3. **不要和同一个 Profile 的第二个窗口强开**：Chromium 对同一个 `user-data-dir` 有单实例锁。若某个 Toolkit 实例是在本工具之外手动双击打开的（没有带 `--remote-debugging-port`），`checkin` 会提示“正在运行但无可用调试端口”，请先 `dwtool stop <别名>` 再用本工具启动。
4. **主客户端隔离**：Toolkit 默认不把你的主客户端（`User Data` 默认目录）导入或关闭。如果你想把主号也纳入 Toolkit 管理，建议直接用 `dwtool login 主号` 在 Toolkit 的独立 Profile 里扫码一次。
5. **平台风控**：自动签到、多账号频繁切换都可能受到服务端风控或协议限制；本工具已做串行、随机间隔与有限重试，但不承诺绕过任何验证码或风控。若遇到滑块验证，请用 `--visible` 人工处理。
6. **原生任务桥的权限与安全边界**：`chat` / `acp` 通过豆包工作原生 Agent 调用本机工具，能力等同于你在客户端里手动给豆包工作下指令。默认权限策略 `allow` 只自动点击单次「允许 / 允许本次」类按钮（绝不自动勾选“始终允许”），不会让外部调用方永久修改你的客户端权限设置；外部 Agent 下达什么指令、允许它执行多高风险的本机命令，应由接入方自行控制（不可信场景建议用 `--permission deny` 或 `--permission manual`）。若 Profile 的客户端权限模式被改为「始终询问」之外的全放行模式，豆包工作会按该模式自行执行。

---

## 7. 开发与测试

纯 Python 标准库实现，零第三方依赖。运行测试：

```powershell
python -m unittest discover -s tests -v
```

逆向依据、接口参数出处与踩坑记录见 [`CONTEXT.md`](CONTEXT.md)。

---

## 8. 面向 AI Agent 的 `dw-*` 命令与工具入口（v0.3.0）

安装后 `<HOME>\bin` 下会生成 26 个启动器（`dwtool` / `dwtk` / `dw` + 22 个 `dw-*` + 兼容入口 `dwchat`）。常用对照：

| WorkBuddy | 豆包工作 Toolkit（子命令 / 快捷命令） | 作用 |
|---|---|---|
| `wb` / `workbuddy` | `dwtool` / `dwtk` / `dw` | 主命令入口 |
| `wb-doctor` | `dw-doctor`（`dwtool doctor`） | 环境/启动器/自包含库自检，`--probe` 深度探测，`--inspect-logs` 取证 |
| `wb-help` | `dw-help`（`dwtool help`） | 分组命令帮助，`help <cmd>` 查看单命令参数，`--json` 输出清单 |
| `wb-tool` | `dw-tool`（`dwtool tool`） | 中文交互控制台，带会话操作审计报告 |
| —（仓库无独立 `wb-tools`） | `dw-tools`（`dwtool tools`） | 机器可读工具 Schema（`--json`）、统一工具调用（`tools call`）、`--skills` 查原生技能 |
| `wb-login` / `wb-list` / `wb-switch` / `wb-remove` | `dw-login` / `dw-list` / `dw-switch` / `dw-remove` | 多账号登录、列表、切换、删除（含回收站恢复/清空） |
| `dw-checkin` / `dw-usage` / `dw-models` | `dw-checkin` / `dw-usage` / `dw-models`（另有 `dw-skills`） | 签到、额度与消耗查询（`dw-usage` 展示各类/窗口/各批次消耗进度与到期时间、签到入账流水，`--records N`、`--record-type` 可调）、官方模型与原生技能查询 |
| `wb-chat` | `dw-chat`（`dwtool chat`，别名 `ask/run/exec`） | 直接调用豆包工作本体 Agent 操作电脑 |

外部脚本或其他 Agent 最简调用（无需安装 PATH）：

```powershell
# 1) 直接派活给豆包工作（返回 JSON，含 text / session_id / conversation_id / duration_seconds / stop_reason）
& "$env:USERPROFILE\.doubaowork-toolkit\bin\dw-chat.cmd" "查询本机主机名和当前时间" --session my-agent --json

# 2) 统一工具调用：通过标准输入传 JSON，避免 Windows .cmd 转发参数时吞双引号
'{"text":"查询 C 盘剩余空间","session":"my-agent","json":true}' | & "$env:USERPROFILE\.doubaowork-toolkit\bin\dw-tools.cmd" call chat --args -

# 3) 带子命令的工具传 subcommand 键（等价于 dwtool bridge status --json）
'{"subcommand":"status","json":true}' | & "$env:USERPROFILE\.doubaowork-toolkit\bin\dw-tools.cmd" call bridge --args -
```

> **特殊字符安全提示（Windows `.cmd` `%*` 限制）**：批处理启动器用 `%*` 透传参数时，`cmd.exe` 会把 `&`、`|`、`^`、`%`、未配对的双引号或换行当作批处理语法解释。凡 prompt 或 JSON 中包含这些字符或复杂多行内容，请务必走标准输入（`dw-chat - --json` 或 `dw-tools call <工具> --args -`，或用 `--args-file`），或不经 `.cmd` 而直接运行 `python -m dwtk.cli ...`（环境变量 `PYTHONPATH` 设为 `<HOME>\lib`，参数用列表传递）——`cmd.exe` 层无法靠 `%*` 转义完全消除该风险，stdin / 直调 Python 才是按字面值传递的确定安全通道。`tools call` 不支持内嵌调用交互式 `login`、`tool` 控制台和长驻 `acp` 服务。

`tools call` 的工具名支持**规范名、别名及对应的 `dw-*` 垫片名**（如 `chat`/`ask`/`dw-chat` 均等价；`dwtool`/`dwtk`/`dw` 是多路复用器不对应单一子命令）；参数 Schema 中以 `mutex_with` 字段披露互斥参数，`remove` 的 `--list-trash` / `--restore` / `--purge` / `--empty-trash` 四者互斥（同时指定在参数转换预校验阶段即报错返回 `1`）。预校验不会把 `--help` 帮助文本泄漏到 `stdout`；以 `-` 开头的位置参数（如 `prompt="--help"`）也能按原字面量传递。

也可以 `pip install -e .` 或 `python install.py --add-path`，让 Python `scripts` 或用户 PATH 直接暴露 `dw-*` 命令（`pyproject.toml` 中全部 26 个 script 均指向 `dwtk.cli:main`，由 `catalog.resolve_shim_argv` 自动按启动器文件名分发子命令）。

> **v0.3.1 修复说明**：本版本针对对抗式 Code Review 报告完成了完整修复与回归加固，包括：`tools call` 完整支持带子命令的工具（`bridge`/`trash`/`workspace`/`schedule`）及参数预校验；manifest 的 `callable_via_tools_call` 与实际执行闸门统一（禁止经 `tools call` 拉起交互扫码登录）；多账号会话严格隔离（禁止跨账号续接同一 `session_id` 或在 ACP 跨账号加载会话）；`cleanup` 遇到 Junction/符号链接只解除链接本身绝不删目标目录，且失败项不再计入已删除数；回收站恢复路径白名单校验；实例停止与强杀改为精确 `--user-data-dir` 匹配并排除自身进程链、防 PID 复用误杀主客户端；计划任务权限被拒时自动降级登录启动文件夹 VBS 兜底（恢复后自动互斥清理），`schedule remove` 幂等；退出码与文档/Schema 漂移全面校准。

> **v0.3.2 修复说明**：在 v0.3.1 独立二轮审查基础上完成全部 22 项新发现及 5 项旧发现残余修复（新增 `tests/test_review_v032_regressions.py` 23 个回归测试，全量 71 项测试全绿，审查负责人 9 个原复现脚本副本复跑通过）。重点变化：
> - **会话归属统一谓词**：`vault.session_belongs_to_account` 成为 Bridge 与 ACP 唯一归属判定（空 `account` 归属一律拒绝续接/加载、归属字段不可变、优先按 `uid` 否则按归一化别名比较）。ACP 未指定 `--account` 时按默认主号/唯一/最早账号绑定服务（不再因 `default_account=None` 放行跨号加载）；`session/new` 的 `_meta.account` 仅允许与绑定账号一致，不一致当场返回 `-32602` 且不产生不可用 `sessionId`。
> - **超时真取消与停止退出码**：`chat` 超时分支与手动取消一样调用页面停止按钮，并在 `--json` 结果中返回 `cancel_confirmed`；`stop` 优雅关闭失败返回退出码 `1`（新增 `--json`）。
> - **回收站与链接安全**：`purge`/`restore` 共用前置校验——强制 `archived_to` 是 `.trash-data` 的词法直接子目录（排除根本身/父目录/深层路径）、拒绝 Junction/符号链接归档，`purge` 彻底删干净归档才删 JSON 记录（失败保留记录防孤儿化）；`restore` 预检在线账号的 `uid` 与大小写变体别名冲突；`resolve_alias` 遇到多条同 uid 或大小写变体冲突时报明确歧义错误；`cleanup` 嵌套链接剥离改为自顶向下剪枝（绝不下钻链接目标）并兜底 `DWTKError`。
> - **计划任务加固**：`schedule status --json` 正确解码 `/XML` 的 UTF-16 输出并在解析失败时给出 `xml_parse_error`；`schedule remove` 区分“任务不存在”（幂等返回 `0`）与权限/查询失败（报错返回 `1`）；VBS 兜底模式 `schedule run --via-task` 自动回退本地直接执行签到并返回其实际退出码；`lib/dwtk` 同步改为镜像清理旧 `.py` 与 `__pycache__`；`scheduled_entry.py` 固化自定义 Home。
> - **工作区、CLI 与编码细节**：`workspace apply` 在创建 Junction 前先落盘含备份路径的元数据并持有 `workspace` 文件锁，建链失败立即原位恢复（即使自动恢复失败也可经 `workspace rollback` 找回）；`read_json` 损坏文件包装为 `DWTKError`；`extract_switch` 无引号路径正确识别 `-no-first-run`/`-m` 等单横线开关与裸 `--` 边界；启动器 `.cmd` 编码严格拒绝有损 `?` 替换。
