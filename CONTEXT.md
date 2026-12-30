# CONTEXT — 逆向依据、设计取舍与踩坑记录

本文件记录 Doubao Work Toolkit v0.1.0 的事实来源（来自本机安装与只读检查）以及明确不做的事。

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
