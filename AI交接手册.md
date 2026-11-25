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
- **显示修复（「积分看不到」）**：额度**一律**不画进图片（自绘读不到菜单栏真实底色），统一用 `button.title`；ZCode 双模型只显示最紧张的那个百分比（`pcts.min()`），不再堆叠成图。详见下一条。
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

### 2026-11-25 结论行补图标，图标列统一
- `HeaderRow` 现在按状态在图标列画 SF Symbol：还没跑 `clock`、已领齐 `checkmark.circle`、有异常 `exclamationmark.triangle`、正在领 `hourglass`、没记录 `questionmark.circle`；文字仍从 42pt 起，和 `详情`/`活动`/`操作`/`关于` 同一列。
- `--dump-menu` 给带图的菜单项打 `[图标]` 标记，核对「哪一行漏了图标」不用肉眼数。
- 验证：`--render-rows` 出 `/tmp/row-header.png` 看图标与文字对齐；`--dump-menu` 里详情/操作/关于/退出都带 `[图标]`；重新打包同步 `/Applications` 后冒烟通过。

### 2026-11-25 活动撤下后不再显示；菜单行对齐
- `scan_campaigns()` 原来只追加、从不删除，页面换活动后旧标题会一直挂着（Qoduck 那条 11-07 抓的，页面早改成「已结束」并下架，菜单里还在）。现在每次抓取把该页**当前**文案存进 `活动提醒.json` 的 `current`，写入前把「不在当前文案里的」和「含已结束」的条目都剔掉；抓取失败时不动 `current`，不会因为断网把活动全清空。
- 菜单错位：`详情` / `操作` 是系统菜单项且没有图标，系统把标题画在左边（约 20pt），自绘的「活动」按 42pt 画，差了一整列。现在这两个挂子菜单的项都带 SF Symbol（`list.bullet` / `bolt`），标题统一落在 42pt；「活动」行也画了 `gift` 图标占住图标列。
- 验证：`scan_campaigns()` 重跑后活动只剩 HungerG 一条（Qoduck、两条【已结束】都清掉），并把结果同步进 `积分盘查.json`；`--render-rows` 核对活动行排版；重新打包同步 `/Applications` 后冒烟通过。

### 2026-11-25 「活动」条数改成右侧药丸徽标
- 原来菜单项标题是「活动 2」，数字和中文同字号同色紧挨着，看着像两个句子拼在一起。
- 现在这一行换成自绘视图 `ActivityRow`：左边「活动」，右边一个蓝色圆角药丸徽标写条数（`NSColor.controlAccentColor` + 白色等宽数字，16pt 高），右边留 14pt 给系统自己画的子菜单箭头。
- 备选方案（蓝底白字 pill 靠右 / 紧贴文字的小胶囊 / 礼物图标 + 「2 条」/ 橙点 / 整行蓝色 / 括号）做过模拟页对比，选的是第一种。
- 验证：`--render-rows` 出 `/tmp/row-activity.png` 核对；重新打包同步 `/Applications` 后冒烟通过。

### 2026-11-24 新增「活动」菜单；结论行小字删掉
- 「今天已领齐」下面那行小字（Qoder 余额 + 到期 + 新活动）整段删掉：余额和到期在「额度」里已经有一条，重复显示没意义。
- 详情和操作中间新增「活动 N」菜单：有活动才出现，标题带条数；每条 `来源：活动文字`，24 小时内抓到的标「新 · 」，点一下用默认浏览器打开活动页（`openCampaign`，只有使用者亲手点才会开，定时任务不弹网页）；没抓到链接的条目禁用并提示去客户端看。
- 活动不再混在「详情 → 到期与活动」里（`campaignLines()` 退休，改用 `campaignItems()`），一个信息只留一个入口；正文里那句「新活动 N 条」也去掉了，只剩菜单栏标题的 `★`。
- 验证：`--dump-menu` 看到「详情 ▸ / 活动 2 ▸ / 操作 ▸」层级与条目；`--dump` 确认结论行没有补充文字；重新打包同步 `/Applications` 后冒烟通过。

### 2026-11-24 菜单头补充行拆成两行
- 原来余额、到期、新活动挤成一行，窄宽度下折成三行，「（MiniMax）」「新活动」被甩到末尾独成一截，最后一行还贴着底边。
- 现在补充行固定分两段：第一行余额（`Qoder 剩 521 / 2100（25%）`），第二行到期 + 新活动（`11月25日 最早到期 400 分（MiniMax） · 新活动 1 条`）；`HeaderRow` 本来就按实际行数算高度，最多 4 行。
- 验证：`--dump` 看两行文案；`--render-rows` 出 `/tmp/row-header.png` 核对排版；重新打包同步 `/Applications` 后冒烟通过。

### 2026-11-24 「详情」「操作」改成能点开的子菜单
- 原来这两处是 10pt 灰色分组标题（`SectionRow`，没有 action），点下去毫无反应，使用者以为坏了。
- 现在主菜单是：结论 → 额度（仍是分组标题）→ `详情 ▸`（已失效 / 读不到 ▸、到期与活动 ▸、今日与统计 ▸）→ `操作 ▸`（立即领一次 / 切换 Qoder 登录账号 ▸ / 看今天的记录）→ 关于 / 退出。`--dump-menu` 能看到层级。
- 验证：`swiftc -O` 编译通过；`--dump-menu` 核对层级；重新打包同步 `/Applications` 后冒烟通过。

### 2026-11-24 合并成一个仓库
- 生产仓库（v0.28.16）和开源导出仓库（v0.16.9）合成一个：代码、`build.sh`、plist、图标全部取生产那份最新，
  公开文档（`README.md` / `LICENSE` / `install.sh` / `requirements.txt`）保持原样，`docs/工作原理.md` 重新从生产交接文档生成。
- 退役：`tools/导出开源版.sh`、`开源发布/`、以及「生产 / 导出」双份维护。脱敏不再是脚本自动做，而是**写代码时就不写账号数据**。
- 验证：`swiftc -O` 编译通过；用生产数据目录跑 `--dump` / `--dump-menu` 核对；`tools/冒烟检查.sh` 通过。

### 2026-11-24 到期显示补分数 + 悬停看后续
- 菜单头补充行和每家那行小字原来只有「最早某月某日到期」，看不到分数；现在写「最早 某月某日 N 分到期」，N 是最早那一笔自己的分数。
- 台账里所有未过期 grant 由 `upcomingExpiries()` 按时间排好，`menuRow()` / `expiryTooltip()` 生成悬停提示：鼠标停在这家那行、菜单头、或「到期与活动」第一行，依次列出最近 6 笔（日期 + 分数 + 还有几天），余下的折成「后面还有 N 笔共 M 分」。
- 验证：`swiftc -O` 编译通过；用真实台账跑 `--dump` 核对文案；`tools/冒烟检查.sh` 通过。

### 2026-10-25 冒烟重写
- 旧冒烟是生产脚本的复制品，查生产 `/Applications/续杯.app` 和生产 launchd，本仓库缺 .venv/状态/日志必红；改成只查本仓库 Python/Swift/安装脚本语法与关键文件，顺带修 `build.sh` 3 处中文变量雷。
- 验证：冒烟直接跑通过；脚本体检 0 处；手册体检以收工输出为准。
- 对应 commit：49ac44a（tag v0.16.10）
