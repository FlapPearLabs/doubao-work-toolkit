# 命令参考（v0.3.1）

本工具箱与 `workbuddy-toolkit` 的 `wb-*` 体系对齐：所有功能都可以通过主命令 `dwtool`（别名 `dwtk`、`dw`）调用，也有对应的独立启动器 `dw-<子命令>.cmd`（例如 `dw-doctor` = `dwtool doctor`，`dw-help` = `dwtool help`，`dw-tools` = `dwtool tools`）。

所有命令的权威单一数据源是 `dwtk/catalog.py`。运行 `dwtool tools --json` 或 `dwtool help --json` 可直接获得机器可读的工具/参数清单。

> 说明：`workbuddy-toolkit` 中的交互控制台入口是 `wb-tool`（仓库内未检索到 `wb-tools` 独立程序）。豆包 Toolkit 同时提供两者：`dw-tool` 是中文交互控制台，`dw-tools` 是机器可读工具 Schema 与统一 `tools call` 入口。

## 1. 外部 Agent 指挥豆包工作

### 1.1 `dwtool chat`（别名 `ask`、`run`、`exec`；垫片 `dw-chat`）

```powershell
# 单轮派活：JSON 输出到 stdout，进度与摘要输出到 stderr
dwtool chat "帮我查看当前时间和主机名" --account 主号 --json

# 带工作目录提示与自定义会话 ID（同 --session 名再次调用即续聊追问）
dwtool chat "看看当前目录下有哪些文件" --cwd "D:\work" --session proj-a --json

# 管道输入（适合与其他 Agent 串联）
echo "查询 C 盘剩余空间" | dw-chat - --json
```

参数：
- `prompt`（位置参数，单值；传 `-` 或不传时从 stdin 读取）
- `--account, -a`：账号别名（默认主号，即已保存的第一个或标记为主号的账号）
- `--session, --session-id`：自定义会话标识、`session_id` 或原生 `conversation_id`
- `--new`：忽略旧映射，强制新建原生任务
- `--cwd`：工作目录提示（新建任务时以 `[工作目录: ...]` 前缀告知豆包工作，续聊自动继承会话 cwd）
- `--permission`：`allow`（默认，只点“允许/允许本次”）/ `deny`（点拒绝）/ `manual`（不点，等人处理）
- `--timeout`：最长等待秒数（默认见 `--help`）
- `--visible`：显示客户端窗口（默认 headless 后台运行）
- `--json` / `--output-format json` / `-p, --print`：JSON 结果或纯文本输出模式

JSON 返回字段：`session_id`、`conversation_id`、`text`、`steps`（工具步骤摘要）、`duration_seconds`、`stop_reason`、`timed_out`。
退出码：`0` 正常结束（`end_turn`）；`2` 超时或取消；`1` 运行错误。

### 1.2 `dwtool tools` / `tools call`（垫片 `dw-tools`）

```powershell
# 输出全部 22 个命令的参数 Schema（含 required/default/choices/type/help/subcommands/callable_via_tools_call）
dwtool tools --json

# 用 JSON 调用工具（Linux/macOS 或直连 python -m dwtk.cli 时）
dwtool tools call list --args '{"json":true}'

# 推荐：经标准输入传 JSON（彻底规避 Windows .cmd %* 吞双引号问题）
# Python 示例：subprocess.run([".../dw-tools.cmd", "call", "chat", "--args", "-"], input=json.dumps(payload), text=True, capture_output=True, encoding="utf-8")
dwtool tools call chat --args - < payload.json
dwtool tools call chat --args-file payload.json
```

安全限制：`login`（交互扫码）、`tool`（交互控制台）、`acp`（长驻 stdio 服务）、`tools`（嵌套自调用）不支持内嵌 `tools call`（请直接以子命令启动）。`tools --json` 中的 `callable_via_tools_call` 与实际运行闸门使用同一判定函数（`catalog.is_tools_callable`）。

带子命令的工具（`trash`、`workspace`、`schedule`、`bridge`）在 JSON 中通过 `"subcommand"` 指定子命令（也兼容原生 dest 键如 `"bridge_cmd"`），子命令自身的参数放在同一 JSON 对象内：
```powershell
# 等价于 dwtool bridge status --json
'{"subcommand":"status","json":true}' | dwtool tools call bridge --args -
# 等价于 dwtool trash restore <文件名>
'{"subcommand":"restore","name":"alias_xxx.json"}' | dwtool tools call trash --args -
# 等价于 dwtool workspace init --dir <路径>
'{"subcommand":"init","dir":"D:\\dw\\shared"}' | dwtool tools call workspace --args -
```
`tools --json` 的每个工具项中，`subcommands` 列出子命令名，`subcommands_detail` 给出每个子命令的完整参数 Schema，`subcommand_dest` 标出内部 dest 名称。参数缺失、子命令未知或不支持的键在转换阶段即报参数错误（返回退出码 `1`），不会误报为超时退出码 `2`。

特殊字符安全提示：`.cmd` 启动器通过 `%*` 透传命令行参数时，Windows `cmd.exe` 会解释 `&`、`|`、`^`、`%VAR%` 或双引号配对。凡是包含这些字符、复杂引号或换行的任务 prompt / JSON 参数，一律走标准输入（`dw-chat - --json` 或 `dw-tools call <工具> --args -`）或 `--args-file`，或直接调用 `python -m dwtk.cli`（设置 `PYTHONPATH=<HOME>\lib`）而不经 `.cmd` 转发，确保参数按字面值传递、不被 shell 拆拼。

统一退出码约定：`0` 成功；`1` 业务失败（如签到 `need_login`/`failed`、`usage` 查询失败）、参数校验错误、未知命令/工具或一般运行错误；`2` 任务超时或被取消（`chat` 及桥接执行场景）；`3` 网络不可达（`schedule run` / 计划任务入口等待网络超时仍未连通）；`130` Ctrl+C 手动取消。

### 1.3 `dwtool acp`（垫片 `dw-acp`）

- `dwtool acp --print-config`：输出 ACP 客户端配置 JSON（形如 `{command: python, args: [-m, dwtk.cli, acp], env: {PYTHONPATH: <HOME>/lib}}`，与本机已生成 `<HOME>\bin\acp-config.json` 一致）。
- `dwtool acp [--account 主号]`：以换行分隔 JSON-RPC 2.0 在 stdio 上提供 ACP 服务，支持 `initialize`、`session/new`、`session/prompt`、`session/cancel` 与 `session/update` 流式通知。

### 1.4 `dwtool models` / `skills` / `usage`（垫片 `dw-models` / `dw-skills` / `dw-usage`）

```powershell
dw-models --json          # 官方模型菜单（含 model_item_key、context_window、支持的模式列表）
dw-skills --json          # 当前账号可用原生技能（Skills）
dw-usage                  # 默认输出：剩余额度 + 各类/窗口/每批次额度消耗量与进度条（含到期时间）+ 入账流水
dw-usage --records 20     # 拉取最近 20 条赠送额度发放记录和积分账户流水（--records 0 关闭流水查询）
dw-usage --record-type all --json   # 流水类型：consume=消耗（默认），receive=领取/到账，all=全部变动
dw-usage --json           # 完整 JSON：quota_remaining_amount、quota_usage_breakdown、consumption_summary（含 windows 窗口消耗）、quota_balance_detail（含 batches 每批次消耗/有效期）、incentive_quota_records（签到等入账流水）、usage_history、local_bridge_tasks
dw-usage --local          # 只统计本地桥接任务记录（不发起网络请求，离线秒回）
dw-tools --skills         # 与 dw-skills 等价
```

`usage` 涉及以下官方签名接口（由前端请求器自动附带 `a_bogus`）：
- `AGWGetSubscriptionQuotaSummary({})`：总剩余额度、各分类额度总量/已用量、活动窗口（起止时间、窗口消耗量与百分比）。
- `AGWGetQuotaBalanceDetail({product_line: "membership"})`：**逐批次额度消耗明细**（`batches` 数组，每一笔赠送/订阅额度一条，含 `display_name`、`total_amount`、`used_amount`、`remaining_amount`、`used_percent`、`end_time` 精确到期时间）。这是查看“我的额度具体消耗在哪、哪笔快过期”最直接的来源。
- `ListIncentiveQuotaRecords({page_size})`（POST `/alice/ug/campaign/quota/records/`）：赠送额度发放/入账记录（例如每日签到 `task_name="每日签到"`、每次 `+200`、`unit="POINT"`、`create_time_ms` 时间戳）。
- `AGWGetCreditUsageHistory({size, transaction_type})`：积分账户流水（`transaction_type`：`0`=全部、`1`=消耗、`2`=领取；部分纯赠送额度账号此接口列表为空，属正常情况，消耗请以上方的池/批次 `used_amount` 为准）。

说明：`models` 只读查询官方模型菜单，不硬给原生 `chat` 加未验证生效的 `--model` 开关（原生新任务默认模型由客户端侧策略决定）。

## 2. 账号管理

- `dw-login` / `dwtool login <别名> [--timeout 秒] [--close] [--allow-tombstone]`：打开独立官方窗口供扫码，检测到登录成功后入库并 DPAPI 加密备份 Cookie；`--close` 登录完成后顺手关闭登录窗口。
- `dw-list` / `dwtool list [--json]`（别名 `ls`）：列出所有已保存账号。
- `dw-status` / `dwtool status [--json]`：详细状态（含运行实例、DPAPI 备份、回收站数量 `trash_count`）。
- `dw-switch` / `dwtool switch [target]`（别名 `open`）：不带别名在终端弹菜单；指定别名直接打开对应独立 Profile。
- `dw-stop` / `dwtool stop [target] [--all] [--force]`：只关闭指定 Toolkit Profile 实例（`--all` 关闭全部 Toolkit 实例；绝不触碰主客户端）。
- `dw-remove` / `dwtool remove <别名> [--force] [-y]`（别名 `rm`）：移入回收站并写入墓碑防止自动签到复活。
  - 回收站子操作：`--list-trash`、`--restore <文件名>`、`--purge <文件名>`、`--empty-trash`。
- `dw-trash` / `dwtool trash {list,restore,purge}`：回收站查看、恢复与彻底删除管理。
- `dw-audit` / `dwtool audit [target] [--scene SCENE] [--visible] [--json]`：只查询各账号当日签到/状态结果而不实际执行签到（内部等价于给 `checkin` 传 `--status-only` 巡检）。
- `dw-cleanup` / `dwtool cleanup [--dry-run] [--days 7] [--max-age-hours 24] [--json]`：治理 Toolkit 自有日志与临时目录；严格限制在 `<HOME>\logs` 与 `<HOME>\tmp` 内，保护 `checkin.log` 与 `bridge_usage.jsonl`。

## 3. 自动签到与计划任务

- `dw-checkin` / `dwtool checkin [别名] [--visible] [--status-only] [--json]`：手动对指定单个别名或全部账号签到（后端原生幂等）。全部账号状态属于 `success`/`already`/`ok`（巡检为 `ok`）时退出码为 `0`，任一账号 `need_login`/`failed`/`uncertain` 时退出码为 `1`。
- `dw-schedule` / `dwtool schedule <action>`：
  - `install [--time HH:MM]`：安装 Windows 计划任务 `DoubaoWorkDailyCheckin`，默认触发器为“用户登录时”（无需固定时刻，电脑不常开也能在下次登录联网后签到），程序自包含在 `<HOME>\lib\scheduled_entry.py` 中，启动后先等待 `www.doubao.com:443` 可连通再逐个账号签到；`--time HH:MM` 额外指定每日触发时刻。若计划任务 COM 注册被系统策略拒绝（如非管理员策略限制），会自动降级为在当前用户「登录启动文件夹」写入 `DoubaoWorkDailyCheckin.vbs`（UTF-16LE+BOM 编码，隐藏窗口调用同一自包含 `scheduled_entry.py`），保证开机/登录联网后仍能签到；计划任务注册恢复成功时自动删除该 VBS 兜底避免双跑（已有计划任务在册而重装失败时不重复写兜底）。
  - `status [--json]`：查看触发器类型（计划任务 / 登录启动文件夹兜底 `trigger_kind: startup_vbs_fallback`）、Ready 状态、执行命令与自包含库位置。
  - `remove`：同时注销计划任务并删除登录启动项兜底；若计划任务本来就不存在也幂等成功返回 `0`。
  - `run [--via-task]`：立即运行一次计划任务签到逻辑（`--via-task` 通过计划任务通道触发；前台模式业务失败返回 `1`，网络等待超时返回 `3`）。

## 4. 工作区一致性

- `dw-workspace` / `dwtool workspace init [--dir <根目录>] [--skills-dir <skills路径>]`：设定共享工作区（共享 `skills`）。
- `dwtool workspace apply`：在账号实例停止的前提下创建 NTFS Junction，将各 Profile 的 `.doubaowork/skills` 指向共享目录，原目录自动备份。
- `dwtool workspace rollback`：移除联接并原位恢复备份目录。
- `dwtool workspace status`：查看各 Profile 联接状态。

## 5. 诊断与帮助

- `dw-doctor` / `dwtool doctor [--probe] [--inspect-logs] [--json]`：
  - 默认检查 Python 版本、客户端 exe、DPAPI 加解密回环、Junction 安全、主 Profile 只读观察（含正在运行进程数与加密存储类型）、入库档案完整性、`dw-*` 启动器齐全度、自包含 `lib` 模块齐全度。
  - `--probe`：额外做一次真实 CDP 连通性/接口探测。
  - `--inspect-logs`：附加计划任务日志尾部与错误摘要（对应 `wb-doctor --inspect-*` 类取证需求）。
- `dw-help` / `dwtool help [主题] [--json]`：按五组（Agent / 账号 / 自动化 / 工作区 / 系统）列出全部命令、垫片名与三种外部 Agent 调用入口；`dw-help chat` 等价于 `dwtool chat --help`。
- `dw-tool` / `dwtool tool`：交互控制台，主菜单涵盖账号、签到、查询、连续自然语言派活（自动维护会话 ID 实现追问）、模型/技能/用量、工作区、计划任务与磁盘清理、doctor 与回收站；所有执行过的命令记入会话审计，退出时输出审计报告。
