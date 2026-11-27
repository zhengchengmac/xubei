# 续杯 · AI 交接手册

用途：每天自动领各家 AI 编程工具免费额度，并在菜单栏盯住剩余额度和到期日的 macOS 小工具。

## 仓库定位（2026-11-24 起变了）

- 这个仓库是**唯一仓库**：生产跑的就是这里的代码，公开给下载者的也是这里。
- 以前拆成「生产仓库 `自动领积分(续杯)` + 开源导出仓库 `续杯-开源版`」两套，靠 `tools/导出开源版.sh` 单向导出。
  两套分叉到差 12 个版本（公开版还停在 v0.16.9、生产已 v0.28.16），所以合并了：**导出脚本和 `开源发布/` 目录一起退休**，
  以后改代码只改这里，不再有第二次复制。
- 合并没有把生产那份的 git 历史搬过来（它从来没推过远端）；本仓库历史从 v0.16.x 继续往上走。

## 本机数据不进 git

账号相关的东西全在工作目录里、全在 `.gitignore` 里：`.deepseek-key`、`.deepseek-expires`、`.qoder-pat`、
`.qoder-accounts.json`、`.qoder-wake-uid`、`.zcode-key`、`.codebuddy-auth.json`、`领积分台账.jsonl`、
`积分盘查.json`、`今日状态.json`、`最新状态.txt`、`活动提醒.json`、各类日志，以及打包产物和 Python 虚拟环境
（这两样跑过 `./build.sh` / `./install.sh` 才会出现，见 `.gitignore`）。

**提交前逐项确认没把上面任何一个带进 staged**；`git add -A` 一律禁止。

## 启动与验证

- 冒烟：`bash tools/冒烟检查.sh`（只查本仓库，不碰 `/Applications` / launchd）
- 构建：`./build.sh`（编译 → 从母版切 icns → 写 plist → 签名 → 同步 `/Applications/续杯.app` → 重载菜单栏常驻）
- 安装：`./install.sh`（建 venv、写两个 LaunchAgent、打包，需 Eric 确认；冒烟不跑它）
- 看运行态：`build/续杯.app/Contents/MacOS/AgentPoints --dump`（菜单该不该显示、每行写什么）
  和 `--dump-menu`（运行时菜单树，核对分组和入口）
- 版本：`git describe --tags --abbrev=0`，打包时由 `build.sh` 自动写进 Info.plist

## 禁止事项

- 冒烟/测试不许跑 `install.sh`、不许碰生产 `/Applications/续杯.app`、不许启停生产 launchd。
- 不要把任何 token、cookie、账号余额写进代码、日志或提交。

## 变更记录

### 2026-11-27 接入 AutoClaw 与 CodeArts（借 Magpie 已存凭据）

- **为什么借 Magpie**：两家的登录与令牌刷新都由 Magpie 插件独占，refresh token 是一次性的——续杯自己再登录一次就会把 Magpie 踢下线（插件 README 明写共享会互相签出）。所以续杯只读 `~/.config/magpie/plugin-auth.json` 里的 access，不登录、不刷新、不写回。
- **签到**：AutoClaw 走 `POST /autoclaw-proxy/proxy/autoclaw-task-complete {task_id: daily_signin}`（先查 task-list，已完成就跳过），+200 积分/天；CodeArts 走 `GET /v1/ops/delivery?channel=IDE` 找 `type=USER_LOGIN` 且标题含「签到/每日」的活动，`POST /v1/ops/claim {campaignId, channel:IDE}`，需要时再 `POST /v1/ops/confirm`，+100 积分/天。
- **余额**：取 Magpie 的 `GET http://127.0.0.1:3425/v1/magpie/quotas` 里对应窗口（AutoClaw「积分余额」、CodeArts「总积分」），口径与 Magpie 卡片一致；同时写 `balance` 快照进台账，消耗行能算日均。
- **踩过的坑**：华为签名必须补 URI 尾斜杠、查询串 RFC3986 排序编码、带 `x-sdk-content-sha256`/`x-security-token`；`host` 只参与签名不能显式发；snap-access 还要求未签名的 `Agent-Type: PromptCenter` 与 `X-Language: zh-cn`，缺一个就 400。urllib 会自动补未签名头，所以改用 `http.client` 精确控制。
- **边界**：CodeArts 的华为临时凭据约 2 小时过期，续杯无法自己续（也不能碰一次性 refresh token），过期时该行写「等 Magpie 刷新」；AutoClaw access 约 24 小时。CodeArts 签到接口是非官方接口（Magpie 插件 README 自己声明可能违反华为云服务条款）。
- **验证**：真实账号跑通——AutoClaw 签到 +200 积分、CodeArts 领取 +100 积分（当日第二次跑均正确回「已签到」）；余额 AutoClaw 20196 积分、CodeArts 899.38/900；`py_compile`、`swiftc -typecheck`、冒烟 14 项全过。
- **对应 commit**：见 git log；**版本**：`v0.32.0`。

### 2026-11-27 没打开任何 App 时也实时刷新额度

- **问题**：Swift 的 15 秒 tick 里 `guard activeKey != nil`，没打开任何受支持 App 时整段刷新停掉，额度只靠每天 10:01 / 15:01 / 20:01 三轮定时轮更新。使用者用 Magpie 在后台消耗模型额度，菜单要几小时后才反映。
- **改动**：`领积分.py` 新增 `--balance-all`，`refresh_balance(keys)` 改为接受多家、单家与整轮共用同一套盘查合并 / 失败保留 / 台账节流；Swift 新增 `refreshBalanceAll()` 与 `runBalanceTask()`，15 秒 tick 里所有家每 60 秒整轮刷一次，前台那家另外按 15 秒档单独刷，启动时先刷一轮；任一时刻最多一个余额进程。
- **口径**：前台 15 秒（Kimi 30 秒、装 Wake 时 Qoder 120 秒）不变；整轮 60 秒始终跑，不看前台有没有在用某家（只在前台时刷会让其他没打开的家停在每天 3 次）。整轮刷新是一个 Python 进程读完全部家，不是 9 个进程，只占一把 `.run.lock`；台账快照仍按同一家 10 分钟节流。
- **验证**：`py_compile`、`swiftc -typecheck`、冒烟 13 项全过；未打开任何受支持 App 时观察 `积分盘查.json` 的 `updated_at` 每分钟更新。
- **对应 commit**：见 git log；**版本**：`v0.31.0`。

### 2026-11-26 全面体检：修台账快照两处回归、Qoder 文案改「已领过（每天 10:00 刷新）」

- **快照只在 Wake 账号匹配时写**（`inventory_qoder_accounts()` 里 `if a["uid"] == _wake_uid()`）：卸载 QoderWake 后 `_wake_uid()` 恒空，**两个账号的余额快照一条都不落**，消耗行冻结在卸载当天。改为每个导入账号各记一条。
- **快照节流键只按 service**（`_flush_ledger_lines()` 的 `last_bal[service]`）：Qoder 双账号同一轮各写一条时，先写的更新键、后写的被 600 秒去重跳过——台账里 2770 的快照一条都没有。键改成 `service + "\0" + account`，同家不同账号各算各的节流。
- **「今日已领」文案误导**：活动场次每天 10:00（UTC+8）刷新，10 点前那笔 `CLAIMED` 是昨天的场次。文案改成「已领过（每天 10:00 刷新）」，`qoder_direct_verdict` 的判据词同步改成「已领过」；文档补上定时排程（10:01 / 15:01 / 20:01）与 10:00 刷新的对应关系。
- **清理最后一个 `datetime.utcfromtimestamp`**（MiniMax expires_at，1725 行）：换 `fromtimestamp(tz=timezone.utc)`，`py_compile -W error::DeprecationWarning` 全绿。
- **体检结论**：Qoder「今日已领」判据与排程自洽，没有漏领（今天场次 10:01 那轮正常领取）；8 家 `--balance` 实跑全过；台账 grant/bonus 的日期解析、分账号统计（`withTodayClaimed`）核对无误；菜单树 16 项分组无重复入口；渲染图「今日 +N 分」排版完整。

### 2026-11-26 ZCode 按当前在用的模型显示；菜单栏选行/文字收成唯一入口

- **报障**：使用者已在 ZCode 里切到 GLM-5.3-Flash，菜单栏还显示 5.4 的 `0%`。原因：11-25 的做法是取两个模型里「更紧张的那个」（`pcts.min()`），而 5.4 已用光、5.3-Flash 还剩九成，于是永远显示 5.4。
- **当前模型从哪读**：ZCode 没有全局「当前模型」，选择器是**按任务**存的——`~/.zcode/v2/tasks-index.sqlite` 的 `tasks.model`（形如 `account:bigmodel-start-plan/GLM-5.3-Flash`）。`zcode_current_model()` 只读打开，取「最近更新的、未删除的任务」的模型名最后一段。`setting.json`、`provider_config.json`、`dev.zcode.app.plist` 里都没有这个状态，别再去那儿找。
- **采集器**：`inventory_zcode()` 给套餐里对应的那行标 `current: true`（`inventory_add` 新增 `current` 参数）。匹配用套餐名对模型名**按结尾比、不分大小写**，`GLM-5.3` 不会误中 `GLM-5.3-Flash`。读不到就一行都不标；任何失败只返回 `None`，不拖累额度读取。
- **App**：`InvApp.current`；`zcodePrimary()` 认标记；`statusRows()` 把 ZCode 筛到这一行；该行第二行小字以「当前在用」开头（口径同 Qoder「桌面端在用」）；`notifyLowQuota` 对 ZCode 也只看这一行。**同日补充（使用者报「用完了为什么还显示」）**：`splitApps` 不再给 ZCode 当前行开折叠豁免——用光照常收进「已失效 / 读不到」，主区只留还能用的行；菜单栏 0% 警示保留（选行走 `statusRows`，与折叠无关）。。
- **唯一入口**：新抽出三个全局纯函数 `quotaPercent` / `statusRows` / `quotaTitle`，`refresh()` 和 `--dump` 共用——`--dump` 标题那行现在直接写出会显示的数字和取的是哪一行。新增 `--dump --as zcode`（按「前台是某家」核对，不用真切窗口）。删掉了 `App.percent` 实例方法。
- **回退**：读不到当前模型时仍显示「最紧张的那个」，和 11-25 行为一致。
- **验证**：真实数据 `--dump --as zcode` → ` 38% ← ZCode GLM-5.3-Flash`；`--as qoder` / 真实前台 WorkBuddy 不受影响；临时目录模拟「当前模型用光」→ `0%` 且该行留主区、「读不到当前模型」→ 回退 `20%`；`--render-rows` 的 ZCode 行第二行「今日 0 分 · 当前在用 · 有效期到…」完整未截断；冒烟新增闸门 ⑦。

### 2026-11-25 每家额度行显示今日实领积分

- **改动**：`InvApp` 增加运行时字段 `today_claimed`，`withTodayClaimed()` 每次刷新从台账汇总本机当天的 `grant` / `bonus`，只算单位「分」；Qoder 按 uid 前 8 位分账号，WorkBuddy 沿用 CodeBuddy 流水并在显示层映射。`AppBarRow` 第二行开头固定显示「今日 +N 分」/「今日 0 分」，原有有效期和异常原因接在后面；有效额度行、失效折叠行、`--dump`、`--render-rows` 共用这一口径。
- **顺带修正**：Trae 签到接口的 `credits` 是当日奖励，不是总余额；领前领后都是 100，旧逻辑只算差值会记成 0。现在先取签到奖励，差值放最后兜底。
- **验证**：真实台账 11 行全部带今日读数：Trae 100、MiniMax 400、WorkBuddy 109、Qoder 两账号各 100，其余 6 行为 0；`swiftc -typecheck`、Python 编译、冒烟 12 项全过；逐行渲染图确认今日数字在第二行最前且长名称不截断。
- **对应 commit**：`2ff9739`（tag `v0.30.0`）。
- **版本**：`v0.30.0`。

### 2026-11-25 菜单栏额度：自绘彻底放弃，改系统文字 + 只显示最紧张的一个

- **经过**：12:22 使用者要求「回滚，要图片，省空间」，回滚后 12:27 又报「也是看不见」。实测本机 `AppleInterfaceStyle` **未设**（系统外观偏好浅色）、`AppleInterfaceStyleSwitchesAutomatically=1`，但菜单栏实际是**黑色**（macOS 27 菜单栏自动样式跟壁纸走）→ 按 `AppleInterfaceStyle` 判断画出黑字，黑底看不见。
- **定性**：自绘三条路都试过了（手选黑白 / `labelColor`+`effectiveAppearance` / `AppleInterfaceStyle`），**没有任何公开 API 能拿到菜单栏真实底色**；`UIDesignRequiresCompatibility` 还把 App 外观锁死成浅色。只有系统 `button.title` 是按真实底色渲染的。
- **改动**：`refresh()` 所有额度输出统一 `button.title`；ZCode 双模型取 `pcts.min()`（最紧张的那个）显示 `N%`，菜单「额度」区两个模型仍各一行；删 `quotaImage()` / `stackedQuotaImage()` / 主题切换监听 / `themeChanged`；`--render-rows` 的堆叠预览换成文字预览；冒烟新增闸门 ⑥。
- **代价**：ZCode 从堆叠图 ~30pt 变为 `100%` 文字 ~42pt（宽约 12pt），换 100% 可见。
- **未做**：ZCode 没有全局「当前模型」状态（`~/.zcode/v2/setting.json` 无此键，日志显示 GLM-5.3-Flash 与 GLM-5.4 交替使用），所以用「更紧张的」代替「当前的」。

### 2026-11-25 卸载 QoderWake CN（已执行）+ 凭据自维护 + 菜单栏数字修复

- **背景**：使用者问「QoderWake CN 卸载了，有没有办法不影响两个账号积分的领取」。核实后答案是「本来就不影响」，但代码里还有几处会误导 / 残留的地方，一并修完。
- **账号**：`.qoder-accounts.json` 两个账号（2770 / 2775），`.qoder-wake-uid` 指向的正是 2775 —— **Wake 绑的就是两个账号之一，不是第三个**，卸载不会丢账号。
- **实证**：11-13 Wake 掉登录、11-25 11:12 Wake 通道故障，两轮都是两个直连账号各领 100 分。
- **改动**：
  - `wake_available()` 统一判据（二进制不在 / `XUPEI_NO_WAKE=1` 视为无 Wake）；`main()` 里「无 Wake」提升为**正常路径** `collect_qoder_direct_only()`，不再走异常兜底、不再出现「没装 / 下一轮自动重试」这类故障文案，也不再等桌面端刷活动编号。
  - 判据抽成唯一的 `qoder_direct_verdict()`，正常路径和异常兜底共用；`none`（活动结束没东西可领）不再误报 `error`。
  - `_wake_uid()` 在无 Wake 时返回空，不再往台账写已退役通道的 `balance` 僵尸行；`inventory_qoder()` 无 Wake 时直接读直连、不起守护进程、不留占位行。
  - `human_error()` 的 Qoder 401 提示改成「Qoder 桌面端登录 + 重新导入」，不再指向可能已卸载的 QoderWake CN。
  - Swift 前台 Qoder 余额改用 `qoderPrimary()` 这个同一入口选行，卸载后不会显示成「 —」；刷新档位按有没有 `qoder` 主行自适应 120 / 15 秒。
- **已执行卸载（2026-11-25，使用者明确要求不回滚）**：先停三个 QoderWake 进程，再 `rm -rf /Applications/QoderWake CN.app`（343M）与 `~/.qoderwake-cn`（3.7G），`wake_available()` 随之为假。Qoder CN 桌面端、续杯、`~/.qoder-cn` 都没动。
- **凭据自维护**：`maintain_qoder_credentials()` / `qoder_token_refresh()`。桌面端当前登录的账号**只从 `auth.v1.dat` 同步**（拿它的 refreshToken 去刷会把它踢下线）；其余账号调 `POST /api/v1/deviceToken/refresh`（`drt-` 设备令牌 → 新的 `dt-` / `drt-`，约 30 天，refresh 到 2027-11）。临近到期 10 天内才动、每账号 24 小时最多一次（`.qoder-refresh.json` 节流、0600、不进 git）。认不出桌面端账号时一律不刷，宁可晚一轮。
- **显示修复（「积分看不到」）**：额度**一律**不画进图片（自绘读不到菜单栏真实底色），统一用 `button.title`；ZCode 双模型只显示一个百分比，不再堆叠成图（11-25 先取「最紧张的那个」，11-26 起改成「当前在用的那个」，见 11-26 条目）。
- **验证**：实跑一轮两账号都「今日已领」且无故障文案、盘查只剩两行实时数；2775 用 refreshToken 续到 2026-12-25 并验证新令牌可读余额；2770 走桌面端登录文件同步成功（钥匙串无弹窗卡顿）；`swiftc -typecheck`、`py_compile`、冒烟全过。
- **边界**：桌面端账号的新鲜度取决于 Qoder 自己续期——使用者长期不开 Qoder 时，续杯会同步不到新令牌，届时打开一次 Qoder 即可（不是「重导凭据」）。另一账号只要 `drt-` 未过期（到 2027-11）就能一直自动续。

### 2026-11-25 卸载 CodeBuddy CN：凭据改为自持

- **背景**：使用者要求卸载 CodeBuddy CN（App 已移入废纸篓，`~/Library/Application Support/CodeBuddy CN`、`CodeBuddyExtension` 两个数据目录保留，可回滚）。
- **凭据**：`_wb_chain()` 增加一档——**App 不在时直接用项目根 `.codebuddy-auth.json`**（`--seed-workbuddy` 强制续期一次生成，之后每次续期落盘）。判断依据改成「App 在不在」，不是「登录库文件在不在」：数据目录还留着，只看文件会拿旧令牌撞续期接口、把链判死。
- **显示**：台账 `service` 仍是 `CodeBuddy`（改了会切断历史趋势），只在显示层映射成 `WorkBuddy`（`serviceDisplayName`）；盘查行名与图标路径改为 `/Applications/WorkBuddy.app`；前台识别去掉 `com.tencent.codebuddycn`、保留 `com.tencent.workbuddy.mac`。
- **恢复**：自持链若被服务端作废，本机没有第二源头了——失效提示改成「重装一次 CodeBuddy CN、登录后跑 `--seed-workbuddy`」。
- **验证**：`--seed-workbuddy` 成功（访问令牌到 12-23）；`XUPEI_WB_NO_IDE=1` 模拟无客户端，余额与签到均正常；真卸载后再跑一轮仍 `今日已签到`；菜单 `--dump` 显示「WorkBuddy 消耗」；`swiftc -typecheck`、`py_compile`、冒烟全过；App 重打包 build 23。

### 2026-11-25 菜单栅格按 macOS 27 实测重设
- 症状：「活动」的图标比「详情 / 操作 / 关于」靠右一格。
- 量法：临时写了个程序把真菜单弹出来，`cacheDisplay` 后按像素扫亮列——带图标的系统菜单项图标墨迹起于 **16.5pt**、标题墨迹起于 **36pt**；自绘行原来按 `GRID_ICON_X=18` / `GRID_TEXT_X=42` 画，所以整体右移 2–6pt。
- 改：`GRID_ICON_X 18→16`、`GRID_TEXT_X 42→36`，SF Symbol 帧另设 `ICON_INK_X=15`。改完实测自绘行图标 16.5pt、标题 36.5pt，和系统行差不到 0.5pt。
- 验证：`--render-rows` 出图逐行扫像素；`--dump-menu` 看层级；重新打包同步 `/Applications` 后冒烟通过。
