# CONTEXT — 逆向依据、设计取舍与踩坑记录

本文件记录 Doubao Work Toolkit v0.2.0 的事实来源（来自本机安装与只读检查）以及明确不做的事。

## 1. 客户端与存储环境（实测）

- 安装路径：`D:\豆包\DoubaoWork\app\DoubaoWork.exe`（另一份在 `%LOCALAPPDATA%\DoubaoWork\Application`）
- 版本：`manifest.json` -> `2.43.5`（`lark_version` 8.13.0）
- 内核：Chromium `147.0.7727.149`，默认页面 target 为 `doubaowork://doubaowork-chat/chat`
- 主数据目录：`%LOCALAPPDATA%\DoubaoWork\User Data`（运行中的主进程通过 `--user-data-dir` 指定）
- 加密元数据：`User Data/Local State` 的 `os_crypt` 含 `encrypted_key`，不含 `app_bound_encrypted_key`（即仍是 DPAPI 保护的密钥，而非 Chrome 127+ 的 App-Bound Encryption）
- `aha/users` 下的哈希目录：实测为当前主账号派生的子浏览上下文（`profile_ai_explorer`、`profile_side_explorer` 等，见 `Local State` 的 `profile.info_cache`），不是多账号隔离目录。
- 直接读取运行中的 `Default/Network/Cookies` 在 agent 沙盒内返回 `PermissionError(13)`。本工具因此完全不读 SQLite Cookies 文件，改走 CDP。

## 2. 多实例与命令行

- 二进制中的 `"multi_instance": true` 出现在沙盒文件重定向规则 JSON 中（与 `multi_instance_compat_mode`、`net_rules` 相邻），**不是**客户端多开开关。
- `single_instance_checker.cc` 中的 `doubao_work_desktop` 字符串位于 `repair` 命名空间字符串附近。
- Chromium 标准 `ProcessSingleton` 基于每个 `user-data-dir` 的锁工作。实测 `DoubaoWork.exe --user-data-dir=<独立目录> --remote-debugging-port=<端口> --headless=new` 能与正在运行的主客户端同时运行，且 `/json/version`、`/json/list`、WebSocket `Runtime.evaluate`、`fetch` 全部正常。
- 参数开关必须用 `extract_switch` 正确解析三种写法：
  - `"--user-data-dir=C:\path with space\User Data"`（引号包整个开关——DoubaoWork 实际常见形式）
  - `--user-data-dir="C:\path with space\User Data"`（引号包值）
  - `--user-data-dir=C:\no_space`（无引号无空格）
  - 早期实现只写 `--key=(?:"..."|\S+)`，遇到第一种写法会把路径截断到空格前，导致 `find_running_instance` 永远返回 None。已有单元测试覆盖。

## 3. 关闭与清理行为（实测踩坑）

- CDP `Browser.close` 对豆包工作原生外壳**不可靠**：实测返回成功后 10 秒主进程和 `editor-server.exe` 等子进程仍在运行。
- 子进程（包括非 `DoubaoWork.exe` 的 `editor-server.exe`、以及 `--type=` 子进程）的命令行包含 `user-data-dir`，持有 SQLite/LevelDB 句柄。
- 可靠收尾顺序：
  1. `Browser.close` + 向主进程 `taskkill /PID <pid>`（不带 `/F`，发 WM_CLOSE）并等待退出；
  2. 若是 `force_after=True` 且路径严格位于 `<DWTK_HOME>/profiles/` 下，收集所有命令行包含该 `user_data_dir` 的 PID，单次批量执行 `taskkill /F /T /PID ...`；
  3. 临时目录删除用带重试的 `shutil.rmtree(..., ignore_errors=False)`，失败时再清理并等待重试。
- 安全底线：绝不执行 `taskkill /IM DoubaoWork.exe /F`（那会杀掉用户的主客户端）。可见窗口交互操作 `force_after=False`，不强迫关闭有未保存状态弹窗的窗口。

## 4. 账号登录态接口

- 接口：`GET https://www.doubao.com/passport/account/info/v2/`（客户端请求头携带 Cookie）
- **未登录实测响应**（HTTP 200，无顶层 `code` 字段）：

  ```json
  {
    "data": {
      "description": "会话过期，请重新登录",
      "error_code": 13,
      "name": "account_info_error",
      "session_key": "<匿名会话串，勿记录>",
      "user_id": 0
    },
    "message": "error"
  }
  ```

- 因此有效会话判据为：存在 `sessionid` 或 `sessionid_ss` Cookie，且接口 HTTP 200、`message != "error"`、`data.name != "account_info_error"`，并能提取到数字且 `> 0` 的 `user_id`。
- 安全规则：任何日志/错误信息都不输出 `session_key`、Cookie 值或完整 `data` 原值（只输出字段名或截断脱敏后的 msg）。

## 5. 签到接口出处（biz.pak）

`biz.pak` 是 Chromium PAK v5（头 12 字节，资源表在 offset 12 起每项 6 字节 `(id:uint16, offset:uint32)`，资源内容 gzip 压缩，内嵌 JSON manifest 映射 `id -> path`）。

从以下官方模块解压确认：

1. `static/js/async/async-business-input-engine-submit.f5cd7296d6.js`
   - `GetLandingPage(e)` -> `POST genBaseURL("/alice/ug/campaign/landing/get")`，body `{scene, target_card_group_id, AgwCommonParam}`
   - `DailyCheckIn(e)` -> `POST genBaseURL("/alice/ug/campaign/landing/checkin")`，body `{scene, biz_params, AgwCommonParam}`
2. `static/js/async/s2-ug-sidebar-popup-host.6277a3358a.js`（真实调用方）
   - `GetLandingPage` 调用时附加 `badge_counts: {incentive: 1}`，若 `data?.need_retry === true` 则按退避数组有限重试
   - `DailyCheckIn({scene: campaignGroupCode || void 0})`，成功判据 `code` 校验通过且 `data?.checked_in === true`
   - 因此 `scene` 参数的值就是活动组码 `campaignGroupCode`；本工具在未指定时先从 `landing/get` 响应里提取 `campaign_group_code` / `campaignGroupCode`。
3. `static/js/async/async-credit-content-block.d78a329b44.js` 显示该体系对应 UI 文案为“每日免费积分 - 电脑端登录”（已领取 / 待领取），另有邀新得积分与“任务已完成，快去领取奖励吧”的成长任务体系。不同账号/灰度是否命中签到活动以 `landing/get` 返回为准。

**为什么不能直接页面内裸 `fetch`（2026-12-30 真号实测踩坑）**：
1. 豆包工作桌面端原生界面是自定义协议页（`doubaowork://` -> 实际源 `chrome://doubaowork-chat`），`find_target` 若宽松兜底会返回 `doubaowork://` 页面，跨源 `fetch` 必然失败。
2. 即便在真实的 `https://www.doubao.com/chat/` 标签里直接 `fetch('/alice/ug/campaign/landing/checkin')`，由于缺少官方 XHR 拦截器计算的 **`a_bogus` URL 签名**以及 **`agw-js-conv: str`** 请求头和 `aid=497858` 等公共查询参数，服务端网关会返回 HTTP 200、`code=710010702`、`msg="系统错误"`。
3. 无 `scene` 时 `landing/get` 返回空 `landing_cards`（只有卡片落地页配置，不含签到状态）；侧边栏签到按钮（模块 `f16`）实际直接把卡片按钮参数里的 `campaignGroupCode` 交给 `DailyCheckIn({scene})`。
4. 官方默认 `campaignGroupCode` 常量定义在 `ejR` 模块中（`a="pc_incentive_task_mvp_v1"`，另有 v2/v3）。

**最终采用的可靠方案（已实测通过）**：
- 严格在 URL 以 `https://www.doubao.com` 开头的真实页面 target 上执行（不存在则创建后台 target，用完只关闭自建 target；原生 `doubaowork://` target 一律不用）。
- 从页面的 `window.rspackChunkapp_flow_chat` 获取 Rspack 模块加载器 `req`，轮询等待异步分块注入（实测页面加载后 **约 13~25 秒**工厂表才包含签到模块，`req.m` 约 9000 个工厂）。
- 以错误文案 `'daily check-in did not complete'` 定位官方签到包装函数（源码即 `DailyCheckIn({scene: campaignGroupCode || void 0})` 并校验 `n.code` 与 `n.data.checked_in`），直接 `await` 调用。这样请求由客户端自己的拦截器自动附带 `a_bogus` 签名、`agw-js-conv: str` 和全部公共参数。
- 实测真实账号返回：`checked_in: true`、`reward_status: 3`（枚举 `ZrG.c`：`1=Pending, 2=Processing, 3=Succeeded, 4=Failed`）、`reward_type: "quota_grant"`、`reward_amount: 200`、`continuous_days: 1`、`checkin_date: "2026-12-30"`。二次调用返回 `idempotent: true`，确认后端原生幂等、不会重复发奖。

## 6. 凭据存储与工作区

- **凭据持久化**：直接依赖各 Profile 自身的 Chromium Cookie 库（`os_crypt` DPAPI 加密）。切号 = 启动目标 `user-data-dir`，不做凭据文件覆盖，因此天然不存在 WorkBuddy 的“旧 Token 覆盖新 Token”问题。
- **DPAPI 额外备份**：登录成功时用浏览器级 `Storage.getCookies`（或 `Network.getAllCookies`）读取后立即用 `CryptProtectData`（`CRYPTPROTECT_UI_FORBIDDEN`）加密写入 `.cookies.dpapi`，明文只存在进程内存中，不落盘。
- **工作区一致性**：本地文件/skills 用 Junction 共享（原目录先备份到 `backups/` 再 `mklink /J`）；云端历史会话在服务端按 uid 隔离，不做伪造归属的修改。

## 7. 自包含运行与登录联网自动签到（2026-12-30 实测）

- **运行目录解耦**：`schedule.sync_runtime_package()` 把 `dwtk` 包复制到 `<DWTK_HOME>/lib/dwtk` 并生成 `lib/scheduled_entry.py`；启动器 `dwtool.cmd` 和计划任务都指向该 `lib` 目录，不再引用项目源码路径。`run_scheduled_main` 会在日志里打印 `dwtk.__file__` 以便核验确实从 `lib` 加载。
- **非管理员注册 ONLOGON 的坑**：实测本机非管理员用户下 `schtasks /Create /SC ONLOGON`（无论是否带 `/RU` `/IT`）均返回 `ERROR: Access is denied.`。改用 PowerShell `ScheduledTasks` 模块（底层走 Task Scheduler COM `RegisterTaskDefinition`）：`New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME` + `New-ScheduledTaskPrincipal -UserId <当前用户SID> -LogonType Interactive -RunLevel Limited` 在**非管理员**下注册成功，生成带当前用户 `<UserId>` 的 `<LogonTrigger>`，DPAPI 用户密钥可用。Python 侧通过 `powershell -EncodedCommand <base64(utf-16-le)>` 调用，避免命令行中文/引号转义问题。
- **电池与补跑设置**：`New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30)`，确保笔记本拔电时也跑、错过时补跑、最长 30 分钟不卡死。
- **网络门控**：`wait_for_network` 用 `socket.create_connection(("www.doubao.com", 443))` 循环等待真实 TCP 连通（默认最长 15 分钟），比单纯定时触发更适配开机后网络尚未就绪的场景。

## 8. 原生任务桥（CLI `chat` / ACP `acp`）实测依据（v0.2.0）

### 8.1 为什么不走豆包网页版聊天

- `https://www.doubao.com/chat/` 页面 DOM 可以发消息并读取回复，但**非可见（headless）模式下 `/chat/completion` 必返回 SSE `STREAM_ERROR`**：`error_code=710022004, error_msg="rate limited"`，`extra.decision` 为 `from: "shark_admin", type: "verify", subtype: "semantic_reasoning", verify_scene: "doubao_message_web"`。加 `--disable-blink-features=AutomationControlled` 和 CDP UA override 均无效。
- 更关键的是：用户要的是**让豆包工作本体接受任务并操作电脑设备**，网页版聊天并不是本地运行的工作 Agent。因此彻底放弃网页版路线。

### 8.2 原生界面定位与输入输出选择器（实测通过）

- 隔离 Profile 启动后，`/json/list` 里同时存在 `https://www.doubao.com/chat/` 和 `doubaowork://doubaowork-chat/chat` 两个 page target。后者就是豆包工作原生工作面板（`document.title == "豆包工作"`，`location.href` 为 `chrome://doubaowork-chat/chat`，底部有 `本地运行` 徽标与权限模式标识如 `按需确认`）。
- 该页面内 `window.saman` / `window.JSBridge` / `Native2JSBridge` 实测为 `null` 或 `undefined`（注入上下文不同），因此不依赖私有 JSBridge，直接用 CDP `Runtime.evaluate` + `Input` 域可信事件驱动 DOM：
  - 新工作任务按钮：`[data-testid="create_office_task_button"]`（点击后回到干净的 `chrome://doubaowork-chat/chat`）。
  - 输入框：`div.tiptap.ProseMirror`（ProseMirror 编辑器，页面加载约 6~10s 后出现，需轮询等待）。
  - 输入文本：`Input.insertText`（可信插入，React/ProseMirror 正常感知）；发送：Enter 的 `Input.dispatchKeyEvent`（`keyDown` + `keyUp`，`key="Enter"`, `code="Enter"`, `windowsVirtualKeyCode=13`, `nativeVirtualKeyCode=13`）。
  - 发送后页面跳转为 `chrome://doubaowork-chat/chat/<数字会话ID>`，该数字即原生 `conversation_id`。
- 回复气泡与完成判据：
  - 助手气泡容器：`[data-testid="receive_message"]`（用户气泡为 `send_message`）。
  - 干净正文：拼接气泡内所有 `[data-testid="message_text_content"]` 的 `innerText`（不要用气泡整体 `innerText`，里面混有工具步骤名和 `共用时 N 秒`）。
  - 完成标志：气泡内出现 `[data-testid="message_action_copy"]` 且正文非空、不含 `正在工作`、连续 2 次轮询（间隔约 2s）文本一致。计时器文本在执行中显示 `已处理 N 秒` 或 `正在工作中`，完成后变为 `共用时 N 秒`。

### 8.3 多轮会话与并发控制

- 多轮追问：直接在当前原生界面已处于目标 `conversation_id` 时原地输入（省去 `Page.navigate` 整页重载约 15~20s 开销）；跨会话或重启后通过 `Page.navigate` 到 `chrome://doubaowork-chat/chat/<id>` 续接，已实测多轮记忆正常。
- 历史加载基线：进入已有会话后必须等 `receive_message` 数量连续稳定且最后一条 `hasCopy` 后再记录 `before_recv`，否则会把稍后加载出来的旧回复误判为本次新回复。
- 同一 Profile 同一时刻只允许一个桥接任务在输入，使用 `paths.file_lock("bridge_prompt_<slug>")` 做跨进程互斥；ACP 内同一 `session_id` 另有线程锁防止并发 prompt。

### 8.4 电脑工具调用与宿主安全策略（实测）

- 已实测在**隔离 Profile headless 模式**下让豆包工作本体执行：
  - PowerShell `Get-Date`（返回 `2026 年 12 月 30 日 19:52:06`，气泡步骤 `查询本机当前时间`）；
  - `hostname`（返回真实主机名 `songshiyao`，步骤 `查询主机名`）；
  - C 盘可用空间查询（返回 `约 25.10 GB`，ACP 流式 `session/update` 正确拼接出完整文本，`stopReason: end_turn`）。
- 当前账号权限模式为 `按需确认`：上述只读命令**没有弹出确认卡片直接执行**。若未来执行写文件/高危命令触发确认按钮，桥接按 `--permission` 策略匹配精确按钮文案（`allow` 只点 `允许 / 允许本次 / 允许执行 / 本次会话允许` 等，**不含“始终允许”**；`deny` 点 `拒绝`；`manual` 不点）。具体写操作的卡片按钮文案随客户端版本可能变化，如遇未覆盖文案可在 `_STATE_JS` 的 `confirmBtns` 正则中扩展。

### 8.5 安装目录写入拦截规避（agent 沙盒宿主约束）

- 本机沙盒宿主内置安全策略禁止向 `D:\豆包\DoubaoWork\app\` 写文件。非 headless 启动时客户端外壳仍往 exe 目录写 `debug.log`（以及随机 `.tmp` 文件），导致触发策略拒绝；`--disable-logging` 单独加不能阻止外壳写 `debug.log`。
- 实测可靠规避（`process.py` 已固化）：**默认 headless 启动** + `--disable-logging` + `--log-file=<DWTK_HOME>/logs/chrome_debug.log`，并将 `subprocess.Popen` 的 `cwd` 固定为 `<DWTK_HOME>/tmp`。该组合在多次原生任务实测中 0 拦截。

### 8.6 ACP stdio 协议实现要点

- 传输为换行分隔的 JSON-RPC 2.0（NDJSON）。`ACPServer` 直接读写二进制 `stdin.buffer` / `stdout.buffer` 并加写锁，且将 `sys.stdout` 重定向到 `_StderrProxy(sys.stderr)`，保证任何模块的 `print` 都不会污染协议流（已用真实子进程验证 stdout 逐行都是合法 JSON）。
- `session/prompt` 放到独立工作线程执行，主循环持续读 stdin，从而能实时处理客户端发来的 `session/cancel` 通知（设置 `threading.Event`，轮询循环检测到后点击界面“停止”按钮并以 `stopReason: "cancelled"` 收尾）。

## 9. v0.3.0 对齐 workbuddy 与官方签名接口查询（实测记录）

### 9.1 单一数据源驱动 dw-* 启动器 / help / tools / pyproject

- `dwtk/catalog.py` 的 `COMMAND_SPECS`（22 个规范命令）与 `BASE_LAUNCHERS`/`LEGACY_LAUNCHERS` 是唯一数据源：
  - `install.py` 据此在 `<HOME>\bin` 生成 26 个 `.cmd`，内容统一为设置 `PYTHONPATH=<HOME>\lib` 后调用 `"<python>" -m dwtk.cli <预置子命令> %*`；
  - `pyproject.toml` 的全部 script 也统一指向 `dwtk.cli:main`，靠 `catalog.resolve_shim_argv(sys.argv[0], sys.argv[1:])` 解析启动器文件名补出子命令前缀（并有幂等保护，不会重复插入子命令）；
  - `help`、`tools --json`（直接遍历 argparse 子解析器动作提取参数 Schema）、`uninstall.py` 清理清单和 `doctor` 的 `dw_launchers` / `self_contained_lib` 检查项全部同源，避免 workbuddy 注释里提到的“别名漂移”问题。
- `search_code` 检索 workbuddy 仓库未发现独立 `wb-tools`（只有交互控制台 `wb-tool`，0/q/Esc 面包屑返回、退出输出审计报告）。豆包 Toolkit 同时实现：`dw-tool`（交互控制台）与 `dw-tools`（Schema 清单 + `tools call`）。

### 9.2 官方 AGW 签名方法查询模型 / 额度 / 技能（`insights.py`）

- 网页版裸 `fetch` 不带 `a_bogus` 会返回 `code=710010702 系统错误`；即便在已打开的 `www.doubao.com` 页面上下文直接 `fetch` 也会报 710010702。正确做法是在已加载前端 Rspack 运行时（`window.__dwtkReq`）的页面里找到官方服务实例方法并调用 `await obj[method](args)`，内部走 `this.request` 自动附带签名与请求头。
- 模块定位：`window.__dwtkReq.m` 是模块工厂表，`window.__dwtkReq.c` 是已缓存模块 `{exports}` 表；在前端代码里模型菜单方法为 `AGWGetModeModelMenu`（实测在 `req.c` 某模块导出的服务实例属性上），额度与重置卡为 `AGWGetSubscriptionQuotaSummary` / `AGWGetCardBalance`（同一服务模块），技能列表为 `AGWListUserAndFeaturedSkills`。
- 实测结果（客户端 2.43.5）：模型菜单 22 个（含“豆包 2.1 Auto” `model_item_key=9` 上下文 256000、“豆包 2.2 Turbo” 等，含 `menu_conf` 与 `menu_conf_v2`）；额度返回 `quota_remaining_amount=400`、`quota_blance_usage` 赠送明细、`current_subscription.display`（个人订阅/免费体验）、`incentive_quota_section` 活动窗口；技能列表 28 个。
- 踩坑与注意点：
  1. 新 `ensure_page_target` 创建的后台标签 3 秒内 `__dwtkReq` 尚未注入；`web_session` 会等待注入，必要时显式 `Page.navigate` 到 `https://www.doubao.com/chat/` 并轮询 `__dwtkReq` 就绪（只关闭本上下文新建的标签页，只停止本上下文拉起的实例）。
  2. 递归清洗返回 JSON 的辅助函数 `cleanMedia` 第一版误把 `typeof v !== 'object'` 的字符串/数字返回成 `null`，导致模型名/ID 全变成 null；已修正为先判 `typeof v !== 'object'` 原样返回原语，并限制递归深度 ≤16。`AGWGetPoints({is_preload:true})` 实测返回 `code=710010202`，已弃用不调用。
  3. 原生 `chrome://doubaowork-chat/chat` 页面没有 Rspack chunk，且新任务欢迎页没有模型切换 DOM，因此 `chat` 不伪造 `--model` 参数，`models` 作为只读官方模型清单命令提供。
- `bridge.prompt` 新增可选 `cwd` 参数（新会话注入 `[工作目录: ...]` 前缀、续聊继承并保存进会话记录），并在完成时向 `<HOME>\logs\bridge_usage.jsonl` 写入纯元数据（时间戳、账号、耗时、stop_reason、是否超时；不记 prompt/回复正文），供 `dw-usage --local` 离线统计。
- `tools call` 的 `--args` 在 Windows 经 `.cmd` 的 `%*` 转发时内层双引号会被批处理解析破坏；因此额外支持 `--args -`（从 stdin 读 JSON）与 `--args-file <path>`，并已实测经 `dw-tools.cmd call chat --args -` 驱动豆包工作执行 PowerShell `(Get-Date).DayOfWeek.ToString()` 返回 `Thursday`（耗时约 20s）。

### 9.3 `usage` 查看额度消耗明细（v0.3.0 补充，本地 biz.pak 逆向 + 实号验证）

- 离线只读解析客户端 `local_webcontents\biz\biz.pak`（Chromium PAK v5，头 12 字节，资源表 6 字节/项，内容 gzip）中的 `AGW*` 与 `/alice/*` 字符串，定位到以下消耗相关接口（无需新起非必要进程，纯文件解析）：
  - `AGWGetQuotaBalanceDetail({product_line: "membership"})` → `POST /alice/commerce/sale/subscription/quota_balance/detail/`。实测返回 `data.groups[].items[]` **逐批次额度消耗**：如两笔 `display_name="每日签到赠送"` 各 `total_amount="200"`、`used_amount="0"`、`used_percent=0`、`end_time`（各自到期时间戳 ms），以及 `summaries`、`total_remaining_amount`。前端 `product_line` 字面量值为 `"membership"`。
  - `ListIncentiveQuotaRecords({page_size})`（非 `AGW` 前缀方法名，同样挂在服务实例上直接 `obj[method](args)` 调用）→ `POST /alice/ug/campaign/quota/records/`。实测返回每日签到入账记录：`amount="200"`, `task_code="daily_signin"`, `task_name="每日签到"`, `unit="POINT"`, `source_platform="pc"`, `create_time_ms`。这是赠送额度的发放流水，不包含任务扣减流水（消耗去向直接看各池/各批次的 `used_amount`）。
  - `AGWGetCreditUsageHistory({size, transaction_type})` → `POST /commerce/benefit_supply/credit/get_credit_usage_history`。`transaction_type` 枚举实测出处：`ALL=0, USE=1(消耗), RECEIVE=2(领取)`。当前赠送额度测试号在该接口下返回 `items=[]`（code=0），说明它对应另一套积分账户体系；代码已做 best-effort 容错（失败/为空不影响主额度与批次明细展示）。
  - `AGWGetActivityRewardQuota({})` → `POST /alice/commerce/sale/subscription/activity_reward_quota/`，本号实测仅返回 `service_current_time`，作为附加 `activity_reward_quota.summary_fields` 保留。
- 注意：新增额度批次 `end_time` 示例 `1801218559279`（epoch 毫秒）转换本地时间字符串已实测正确；沙盒环境内尽量避免在 PowerShell 管道里用 `python -` 直接冷启动客户端（偶发触发客户端外壳尝试写安装目录 `debug.log`/`*.tmp` 被宿主策略拦截），改用正式 `.cmd` 入口 `dw-usage.cmd` 实测冷启动稳定通过。

## 10. v0.3.1 对抗式审查修复与根因复盘（diagnosing-bugs 闭环）

### 10.1 修复前确认的真实根因假设（均先跑出红灯回归测试再改代码）
1. **浅层遍历 + 双套闸门（H1）**：`_build_tools_manifest` 与 `tool_args_to_argv` 跳过 `argparse._SubParsersAction`，导致 `bridge/trash/workspace/schedule` 在 `tools --json` 中无子命令参数、经 `tools call` 转换 100% 失败，缺参触发的 argparse `SystemExit(2)` 被当成超时取消退出码返回；同时 manifest 用 `interactive/long_running/name=="tools"` 判可调用，而 `cmd_tools` 硬编码只拦 `tools/tool/acp`，使 `login` 可被 `tools call` 拉起扫码、`tools` 可自嵌套。
2. **先 `resolve()` 跟随链接 + 先记账后删除（H2）**：`cleanup._try_remove` 先 `resolve()` 把 Junction 解引用成真实目标目录再做 `is_symlink()`（恒为 False）和 `rmtree(resolved)`，实测会删掉 Home 内被链接指向的真实工作区目录；且非 dry-run 在 `try` 之前就 append `removed`、dry-run 不累加 `freed_bytes`。
3. **会话记录缺账号归属校验（H3）**：`bridge.prompt` 按全局 `session_id` 命中 `bridge_sessions.json` 后直接取出另一账号的 `conversation_id` 并覆盖记录 `account`，`acp` 的 `session/load` 亦不校验服务端默认账号。
4. **裸子串匹配与杀前未复核归属（H4）**：`_terminate_pids_matching` 用 PowerShell `.Contains(user_data_dir)` 全量扫进程（仅排除 `powershell*`，漏 `pwsh`），会把脚本参数/路径里提到该目录的无关进程一起 `/F /T` 杀掉，且不排除调用方祖先链；`_request_graceful_exit` 只查 `pid_alive` 不查命令行，PID 复用时会给主客户端发 WM_CLOSE；`extract_switch` 对无引号路径遇空格即断。
5. **计划任务单通道依赖 + 退出码/文档契约分散（H5）**：COM 注册失败直接抛错无登录启动项兜底，计划任务已存在时重复降级可能造成双跑；`checkin`/`usage` 把业务失败返成 `2` 或 `0`；文档手写的 `27 个 script`、`bridge stop`、`-s`、`init <路径>` 等与代码漂移。

### 10.2 架构与工程防再发措施
- **单一谓词/单一 schema 源**：`catalog.is_tools_callable(spec)` 同时驱动 manifest 的 `callable_via_tools_call` 与 `cmd_tools` 闸门；`tool_args_to_argv` 统一递归遍历顶层与子命令作用域，并在返回前用真实 `parser.parse_args` 预校验（把 `SystemExit` 转成 `DWTKError`），测试断言 manifest 标为不可调用的工具运行时 100% 拒绝。
- **“不跟随链接”优先于“事后检查”**：文件删除 API 一律先走词法路径边界（直接子项白名单），先判 reparse point/链接分支再处理普通文件；删除普通目录前先剥离内部嵌套重解析点；写台账在操作成功之后。
- **凭证/会话/进程都绑定归属上下文**：会话记录不可变归属账号 `account` 在每次续聊/加载时强制校验；进程操作统一走 `command_line_matches_user_data_dir`（解析 `--user-data-dir` 后比较规范化路径）并排除 `os.getpid()` 祖先链。
- **回归测试文件**：`tests/test_review_regressions.py` 22 个测试覆盖上述全部根因与边界（所有测试隔离 `DWTK_HOME` 与 `APPDATA`）；文档一致性断言（`pyproject` script 数 vs README、`llms.txt` 命令名与参数）直接写入测试，防止后续改代码不同步文档。
- **经核实不采纳/部分采纳的审查项**：`dpapi.unprotect_bytes` 被 `doctor` 使用保留；仅删除纯测试引用的 `read_encrypted_file` 与生产未用的 `schedule.build_task_tr`（对应测试改为直接测 `install_task` 产出的真实命令参数）；`cmd_acp` 含 `--print-config` JSON 配置生成逻辑并非纯转发，保留该 handler 包装；账号/权限/超时等显式 kwargs 边界清晰，不为了消 Data Clumps 而引入隐式 context 对象。Windows `.cmd` `%*` 的元字符风险属批处理解释器固有限制，提供 stdin / `--args-file` / 直调 `python -m dwtk.cli` 的安全通道并在文档显著位置警示。

## 11. v0.3.2 第二轮独立审查修复与根因复盘（diagnosing-bugs 闭环）

### 11.1 范围与方法
- 对象：对 `7a0640c`（v0.3.1）fresh clone 独立 Code Review 报告中的 **22 项新发现**（6 Medium：`S-101`、`S-102`、`P-101`、`P-102`、`P-103`、`P-104`；16 Low：`S-103`~`S-108`、`D-101`、`J-101`~`J-103`、`P-105`~`P-110`）与 5 项旧发现的部分修复残余（`S-03/P-05 → S-101`、`P-03 → P-103`、`J-03 → J-102`）。
- 方法：先写 `tests/test_review_v032_regressions.py`（23 个测试方法，修复前跑出 22 红 1 对照通过、38 处断言/异常红灯），按 H1–H5 根因假设分模块分批实施并逐批验证预测，再全量跑 71 项测试（48 旧 + 23 新，全部通过），最后复跑审查负责人 9 个原始复现脚本的隔离副本（仅改被测路径与对预期拒绝加 `try/except`，修正 `owner_probe2.py` 自带的 `ACPServer(default_account=...)` 参数名笔误）确认症状全部消失。版本升至 `0.3.2`。

### 11.2 根因假设 H1–H5（已证实）与防再发不变量
1. **H1 回收站与链接剥离缺统一的“词法直接子项 + 非重解析点 + 成功后才删记录”前置不变量**（S-101/S-102/S-103/S-106）：
   - `_strip_nested_reparse_points` 原用 `topdown=False` 且不裁剪 `dirs`——Windows Junction 的 `islink` 为 False，`os.walk` 会下钻进链接目标目录把外部目标内部的嵌套链接删掉；且 `remove_link_only` 抛的 `DWTKError` 不在 `except OSError` 内而逃逸中止清理。
   - `purge_trash` 用 `is_inside` 只查“位于 `.trash-data` 内”，放行 `archived_to == .trash-data` 根目录、父目录等；`ignore_errors=True` 静默删不掉归档仍删 JSON 造成孤儿目录；`restore_from_trash` 对 Junction 目录的 `os.path.isdir` 为 True 会 `shutil.move` 移走链接真实目标留下悬空链接，且不查 `uid` 与大小写变体别名冲突。
   - 防再发：统一 `_trash_archive_entry()` 前置校验（词法 `at_lex.parent == tdata_lex` 排除根本身/父级/深层、`is_reparse_point` 拒绝链接、`resolve` 父级复核、非普通目录拒绝）；`purge` 去掉 `ignore_errors=True` 并在删净归档后才删 JSON；`restore` 先查 `uid` 与 `k.lower()` 别名冲突再做任何移动；`cleanup` 改为 `topdown=True` 原地剪枝链接目录永不 `continue` 下钻，捕获 `(OSError, DWTKError)`，删除后复核 `not os.path.lexists` 才计入 `removed`。`resolve_alias` 多条同 uid 或大小写变体命中时报“存在多个匹配”而非误导性的“找不到”。
2. **H2 CLI 与 `tools call` 双入口契约只收口了一半**（P-101/P-108/P-109/P-110/J-103/S-105）：
   - 根因：`argparse` 原生 `error()` 抛 `SystemExit(2)` 且 `parse_args` 位于 `main` 的 `try` 之外；`read_json` 让 `JSONDecodeError` 裸抛；`stop` 忽略 `graceful_stop_instance` 返回值；`tool_args_to_argv` 未重定向 `stdout` 且把以 `-` 开头位置参数放在选项前；manifest 未披露互斥；`canonical_name` 不认 `shims`。
   - 防再发：`paths.CLIArgumentParser` 重写 `error()` 抛 `DWTKError`（根与子 parser 统一继承，`acp.main` 同样使用且只写 stderr 保护协议 stdout）；`cli.main` 把 `parse_args` 纳入 `try`，`SystemExit` 归一为 `0`（`--help/--version`）或 `1`，`DWTKError` 返回 `1` 并在 `--json` 模式下向 stdout 输出 `{"ok": false, "error": ...}`；预校验 `stdout`/`stderr` 双重重定向，位置参数含 `-` 开头项时生成 `opt + ["--"] + pos`、选项值含前导 `-` 时用 `--opt=value`；`remove` 四动作放入 `add_mutually_exclusive_group()` 并在 manifest `mutex_with` 中披露；`canonical_name` 支持 `shims` 反查（大小写不敏感）。
3. **H3 会话归属缺唯一共享谓词，ACP 默认账号与 `_meta.account` 语义未闭环**（J-101/P-103，P-102 同批）：
   - 根因：Bridge 只判 `rec_account and rec_account != alias`（空串放行并随后覆盖成当前账号），ACP 另写一套 `if not self.default_account or not rec_account: return True`（`default_account=None` 恒真）且未走 `uid` 归一，`session/new` 直接用 `_meta.account` 建 bridge 而 `session/load` 与 `handle_prompt` 又拿服务端账号拦它，形成“建得出来但跑不了”的半接通 session。
   - 防再发：`vault.session_belongs_to_account(rec, target_account, target_uid)` 作为唯一归属判定（空归属拒绝、双方 uid 优先严格比较、否则 `canonical_account_identity` 经 `resolve_alias` 归一）；Bridge 在打开会话与加锁前调用且持久化不改写非空 `account`/`uid`；ACP 以 `_resolved_server_account()`（`--account` 或 `select_profile(None)` 默认账号）为唯一服务账号，`session/new` 的 `_meta.account` 与绑定账号不一致当场 `-32602` 拒绝且不写入 `self.sessions`，落库记录带 `account`（和已知 `uid`）。`bridge` 超时分支补调 `_try_cancel_task()` 并返回 `cancel_confirmed`，超时/取消时尽力终止页面内仍在跑的原生任务。
4. **H4 外部接口解析与状态判定的边界假设错误**（S-104/S-107/S-108）：
   - `extract_switch` 无引号路径终止正则只认 `\s+--`（漏 `-no-first-run`、`-m`、裸 `--`）→ 改为 `\s+-\S+`（兼顾无后续开关时 `$` 行尾）。
   - `schtasks /Query /XML` 输出 UTF-16 而代码按 `utf-8` 解码 → 新增 `_decode_task_bytes` 按 UTF-16LE/BE BOM、UTF-8 BOM、无 BOM UTF-16 NUL 比例自适应解码，`_parse_task_xml` 返回 `xml_parse_error` 字段。
   - `remove_task` 把所有 `/Query` 非零退出都当 `task_absent` → 仅明确命中 `not found`/`cannot find`/`找不到` 等特征时幂等返回 `task_absent=True`；其他错误回退 PowerShell 注销，注销仍失败则抛 `DWTKError`。
5. **H5 破坏性变更“先执行后落账”与安装上下文/运行模式脱节**（P-104/P-105/P-106/P-107/D-101/J-102）：
   - `workspace.apply_for_profile` 原先在 `create_junction` 成功后才 `_save_meta`，`mklink` 失败时原 `skills` 已移走但元数据无绑定记录导致 `rollback` 找不到 → 改为持有 `file_lock("workspace")`，先写含 `backups` 的元数据再建链，`except` 内立即原位恢复，若自动恢复也失败则保留 `backups` 台账供 `rollback_profile` 找回。
   - `scheduled_entry.py` 固化 `<HOME>`（按 `Path(__file__).resolve().parent.parent` 推导 Home 并写入 `DWTK_HOME`），镜像同步 `_mirror_sync_package` 先删源端已删除的旧 `.py`/子目录与 `__pycache__` 再复制；`run_scheduled_task_now` 在 VBS 兜底模式回退本地 `run_interactive()` 并返回实际 `exit_code`（`cli` 透传）；`install._encode_launcher_bytes` 严格编码（`errors="strict"`）不用 `?` 替换；删除 `dpapi.write_encrypted_file`（测试改为直接写 `dpapi.protect_bytes` 密文文件，测同一真实磁盘加密格式）；`checkin` 对 `ensure_page_target` 返回空 target 做显式 `DWTKError` 拦截。

### 11.3 经独立判断对审查报告/观察项的取舍说明（非盲从）
- **修正 S-102 报告建议片段笔误**：报告代码片段写的 `at_p.parent != trash_data_root` 若直接照抄会拒绝合法的直接子项（语义相反/不一致），正确不变量是“词法直接子项且不等于根本身”，本实现用 `at_lex == tdata_lex or at_lex.parent != tdata_lex` 与 `at_lex.resolve().parent != tdata_root` 双重保证，覆盖根本身、父目录、深层子目录与外部路径。
- **拒绝观察 3“手动签到共用 `scheduled_checkin` 锁”**：`schedule.run_scheduled_main` 已持有 `scheduled_checkin` 锁并调用 `cli.main(["checkin"])`，若 `cli.main` 再获取同名锁会因 Windows `msvcrt.locking` 跨文件描述符不可重入而**自死锁**（等满超时后误报跳过）。手动签到维持 `checkin` 内已有保护（运行检测与接口幂等），不加该重入锁。
- **不改观察 1 `resolve_shim_argv` 单词 `chat` 碰撞**：现有测试 `test_cli_alignment.py` 明确断言 `resolve_shim_argv("dw-chat.cmd", ["chat", ...]) == ["chat", ...]`，这是 `dw-chat chat ...` 幂等去重契约，保留。
- **观察 4（ACP cwd/超时）与观察 5（记录加 uid）**：不动 ACP 架构大改；但记录侧已补 `uid` 并在 `session_belongs_to_account` 支持 `target_uid` 优先比较，持久化记录不覆盖已有 `uid`。
- **声明保留项维持原取舍**：`J-06` 的 `acp --print-config`（封装客户端 JSON 生成）、`S-07` `.cmd %*` 元字符风险（已提供 stdin/`--args-file`/直调 Python 并文档警示）、`J-05` Data Clumps（显式参数优于隐式大对象）保持原状并在文档说明。
- `catalog.find_spec("dwtool")` 抛 `KeyError` 属预期设计：`dwtool`/`dwtk`/`dw` 是多路复用器，对应多个子命令，不能映射到单一工具。



