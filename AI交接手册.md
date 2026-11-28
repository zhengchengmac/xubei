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

### 2026-11-27 豆包工作改为只读：显示额度与今日签没签，绝不代签

- **结论先记**：豆包签到接口从网页侧调不通，而且**失败的那一下会作废当天额度**（Magpie 豆包插件 2026-11-20 实测：`POST /alice/ug/campaign/landing/checkin` 回 `710010702`，表面状态不变，之后客户端里点签到弹「当前暂不符合领取条件」，不可回滚）。所以续杯不代签，以后也不要加「试着签一下」的代码。
- **改动**：`inventory_doubao()` 从「读不到（没找到接口）」改成只读 Magpie 的 `/v1/magpie/quotas`（`provider=doubao`）：`unit=积分` 的窗口当额度，名字以「每日签到」开头的窗口当签到状态。新增 `magpie_quota_windows()` 取全部窗口，原 `magpie_quota_window()` 改为在它之上取单个（同名窗口豆包有多张额度卡，只取第一个会漏）。未签时那一行标「待签到」。台账写 `balance` 快照，消耗行能算日均；`serviceDisplayName` 把 `Doubao` 显示成「豆包工作」。
- **签过之后自动入账**：`record_doubao_grant()` 只在 Magpie 说「今日已签」、且台账里没有 `doubao-<日期>` 这条时记一条 `grant`。金额 Magpie 不透出（窗口只有 `name/used/remaining/text`），按官方规则记：**周一 400、其余 200**。`grant_id` 带日期，刷新多少次都不重复；同一天先手动补过也不会再记第二条。
- **口径坑**：Magpie 窗口的 `amount` 是已用、`limit` 是总量（`display` 写的是「107 / 400 积分」），和续杯盘查行的 `remaining` 方向相反，要先 `limit - amount`。`quota_reset_card` 那几条单位是「次」，不进盘查行。
- **验证**：真实读数——活动赠送额度剩 293/400 分（已用 107），12月25日 16:52 到期，「今日已签 · 连续 1 天」；入账四个场景（已记过不重复 / 周五记 200 / 周一记 400 / 同日再调不重复）+ 真实 `--balance doubao` 刷新后台账仍只有 1 笔；`py_compile`、`swiftc -typecheck`、冒烟 16 项全过。
- **2026-11-28 修复空签到窗口崩溃**：Magpie 偶尔不返回「每日签到」窗口（10:01 实际发生），旧代码直接对 `None` 调 `get`，抛 `AttributeError`，导致**已经领到的积分没写进今日状态**，顶部一直显示「今天还没跑」。现在缺窗口时显示「状态未知（Magpie 没读到签到状态）」并继续写完状态；冒烟加入这个回归场景的断言。对应 commit `51c9c72`（tag `v0.33.2`）。
- **2026-11-28 连带修复领取落盘时机**：10:01 的领取其实全部成功，但崩在余额盘查阶段，`LEDGER_LINES` 里 7 笔已领 grant 一直没落盘，菜单「今日实领」全变 0。现在 `main()` 在所有领取之后、余额盘查之前先 `_flush_ledger_lines()`；落盘后清空内存，避免 `write_status()` 再刷一次时把同一批 grant/balance 写两遍。当天 7 笔已按真实日志补回（Qoder 两账号、Trae、MiniMax、WorkBuddy、AutoClaw、CodeArts），重跑验证没有重复。对应 commit `fb633ea`（tag `v0.33.3`）。
- **未做**：模拟点客户端（路线一）要辅助功能权限、豆包改版就失效、还有被风控的风险，使用者选了先不做。
- **对应 commit**：`513df86`（tag `v0.33.0`）；入账逻辑 `0e23ba2`（tag `v0.33.1`）；空窗口修复 `51c9c72`（tag `v0.33.2`）；领取落盘时机 `fb633ea`（tag `v0.33.3`）。

### 2026-11-27 接入 AutoClaw 与 CodeArts（借 Magpie 已存凭据）

- **为什么借 Magpie**：两家的登录与令牌刷新都由 Magpie 插件独占，refresh token 是一次性的——续杯自己再登录一次就会把 Magpie 踢下线（插件 README 明写共享会互相签出）。所以续杯只读 `~/.config/magpie/plugin-auth.json` 里的 access，不登录、不刷新、不写回。
- **签到**：AutoClaw 走 `POST /autoclaw-proxy/proxy/autoclaw-task-complete {task_id: daily_signin}`（先查 task-list，已完成就跳过），+200 积分/天；CodeArts 走 `GET /v1/ops/delivery?channel=IDE` 找 `type=USER_LOGIN` 且标题含「签到/每日」的活动，`POST /v1/ops/claim {campaignId, channel:IDE}`，需要时再 `POST /v1/ops/confirm`，+100 积分/天。
- **余额**：取 Magpie 的 `GET http://127.0.0.1:3425/v1/magpie/quotas` 里对应窗口（AutoClaw「积分余额」、CodeArts「总积分」），口径与 Magpie 卡片一致；同时写 `balance` 快照进台账，消耗行能算日均。
- **踩过的坑**：华为签名必须补 URI 尾斜杠、查询串 RFC3986 排序编码、带 `x-sdk-content-sha256`/`x-security-token`；`host` 只参与签名不能显式发；snap-access 还要求未签名的 `Agent-Type: PromptCenter` 与 `X-Language: zh-cn`，缺一个就 400。urllib 会自动补未签名头，所以改用 `http.client` 精确控制。
- **边界**：CodeArts 的华为临时凭据约 2 小时过期，续杯无法自己续（也不能碰一次性 refresh token），过期时该行写「等 Magpie 刷新」；AutoClaw access 约 24 小时。CodeArts 签到接口是非官方接口（Magpie 插件 README 自己声明可能违反华为云服务条款）。
- **验证**：真实账号跑通——AutoClaw 签到 +200 积分、CodeArts 领取 +100 积分（当日第二次跑均正确回「已签到」）；余额 AutoClaw 20196 积分、CodeArts 899.38/900；`py_compile`、`swiftc -typecheck`、冒烟 14 项全过。
- **对应 commit**：`5da8c24`（tag `v0.32.0`）。

### 2026-11-27 没打开任何 App 时也实时刷新额度

- **问题**：Swift 的 15 秒 tick 里 `guard activeKey != nil`，没打开任何受支持 App 时整段刷新停掉，额度只靠每天 10:01 / 15:01 / 20:01 三轮定时轮更新。使用者用 Magpie 在后台消耗模型额度，菜单要几小时后才反映。
- **改动**：`领积分.py` 新增 `--balance-all`，`refresh_balance(keys)` 改为接受多家、单家与整轮共用同一套盘查合并 / 失败保留 / 台账节流；Swift 新增 `refreshBalanceAll()` 与 `runBalanceTask()`，15 秒 tick 里所有家每 60 秒整轮刷一次，前台那家另外按 15 秒档单独刷，启动时先刷一轮；任一时刻最多一个余额进程。
- **口径**：前台 15 秒（Kimi 30 秒、装 Wake 时 Qoder 120 秒）不变；整轮 60 秒始终跑，不看前台有没有在用某家（只在前台时刷会让其他没打开的家停在每天 3 次）。整轮刷新是一个 Python 进程读完全部家，不是 9 个进程，只占一把 `.run.lock`；台账快照仍按同一家 10 分钟节流。
- **验证**：`py_compile`、`swiftc -typecheck`、冒烟 13 项全过；未打开任何受支持 App 时观察 `积分盘查.json` 的 `updated_at` 每分钟更新。
- **对应 commit**：`d3aee68`（tag `v0.31.0`）。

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
- **2026-11-28 修正不足 1% 误显示成 0%**：ZCode GLM-5.3-Flash 实际还剩 `86502 / 3 亿 token`（约 `0.0288%`），旧显示四舍五入成 `0%`，让使用者误以为已经用光。现在 `quotaRatio()` + `quotaPercentText()` 统一处理菜单栏和额度行：**正数不足 1% 显示 `<1%`，真正剩余 0 才显示 `0%`**。折叠判据不变，仍只在 `remaining <= 0` 时收起来。对应 commit `9a1299b`（tag `v0.33.4`）。
- **回退**：读不到当前模型时仍显示「最紧张的那个」，和 11-25 行为一致。
- **验证**：真实数据 `--dump --as zcode` → ` 38% ← ZCode GLM-5.3-Flash`；`--as qoder` / 真实前台 WorkBuddy 不受影响；临时目录模拟「当前模型用光」→ `0%` 且该行留主区、「读不到当前模型」→ 回退 `20%`；`--render-rows` 的 ZCode 行第二行「今日 0 分 · 当前在用 · 有效期到…」完整未截断；冒烟新增闸门 ⑦。

<!-- 变更记录只留最近 5 条，更早的查 git log -->
