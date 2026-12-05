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
- 看运行态：`/Applications/续杯.app/Contents/MacOS/AgentPoints --dump`（菜单该不该显示、每行写什么）
  和 `--dump-menu`（运行时菜单树，核对分组和入口）
- 版本：`git describe --tags --abbrev=0`，打包时由 `build.sh` 自动写进 Info.plist

## 禁止事项

- 冒烟/测试不许跑 `install.sh`、不许碰生产 `/Applications/续杯.app`、不许启停生产 launchd。
- 不要把任何 token、cookie、账号余额写进代码、日志或提交。

## 变更记录

### 2026-12-06 全量 Bug 修复、性能优化与环境收尾

- **环境**：重建 `.venv`（清掉旧路径 `自动领积分/.venv`，装 `pycryptodome`）；将 `com.eric.agent-points.plist` 合并进 `/Applications/续杯.app/Contents/Library/LaunchAgents/` 由本 App 自身 `SMAppService` 托管，删除独立 `~/Applications/续杯领积分.app` 与多余 `build/续杯.app`，`build.sh` 同步到 `/Applications` 后自动清理 `build/续杯.app`（聚焦搜索只留唯一正式版）。
- **P0/P1 修复**：修 OpenCode Go `http()` 三元组解包、前台 15s 刷新 `_recent_burn_ratio` 归零、台账 `累计已领` 漏算 Qoder 7,200 分（Swift 直接从台账汇总，盘查按账号挂 `claimed`）、到期日期 UTC 转本地时区与自然日差、AutoClaw 签到失败状态与实际奖励、每日重置额度（Marvis/ZCode）不触发快到期常驻、Qoder 消耗行按账号分列、菜单栏轮播 3 秒定时器与可见/闪烁联动；补齐 WorkBuddy 0 余额、DeepSeek 无分母、Marvis 占位单位、`_merge_last_numbers` 字段、Qoder 直连异常处理与 `CREDITS` 区分、ZCode 多套餐循环、MiniMax 缺 `expire_at_ms` 记账、AutoClaw/CodeArts 去重、凭据过期文案、敏感文件 `0600` 原子写、Magpie 模型匹配、`SUPPORTED` 豆包工作、闪烁首帧/调频/释放、`importQoderNow` 失败文案、`--dump` 无分母余额，以及 `导入桌面端Qoder账号.command`、`tools/守卫.py`、`tools/冒烟检查.sh`。
- **性能优化**：台账历史余额按日归档压缩（7,848 → 560 行，1.3 MB → 93 KB，先备 `.bak`）、Swift 台账 mtime/size 缓存 + 图标缓存 + 复用 decoder/formatter、Magpie `/v1/magpie/quotas` 进程内短缓存与 `--balance-all` 并发（2.75 秒完成全量 12 家）、近 7 天含入账日均消耗、日志超 1 MB 轮转 `.1`。
- **验证**：`tools/冒烟检查.sh` 33 项全过、`swiftc -typecheck` / `py_compile` 全过、Python 单元测试全过、`tools/守卫.py` 全 OK、`快照.sh 续杯` + `./build.sh` 同步 `/Applications/续杯.app` 并重载常驻、`--dump` / `--dump-menu` 核对通过。

### 2026-12-03 MiniMax 与 Magpie 同步；百分比/金额保留小数

- **需求**：MiniMax 的积分要以 Magpie 卡片为准（16,400 分母），并让进度条不再是满格。
- **改法**：新增 `magpie_minimax_inventory()`，优先读 Magpie `minimax-code` 的「Credits」窗口（`limit`=总量、`amount`=已用，`remaining` 字段是百分比不能当额度）；`inventory_minimax()` 和签到后重读都走它，Magpie 不可用才回退官方接口（只给剩余、不编分母）。`quotaPercentText` 10% 以下保留一位小数（3.5% 不写成 4%），`fmtAmount` 有小数保留两位（581.68 不写成 582）。
- **验证**：真实数据 `--balance minimax` → 15,916.95 / 16,400，渲染 `2.9% · 483.05 / 16400 分`，进度条一小截；`py_compile`、`swiftc -typecheck`、冒烟 31 项全过。
- **对应 commit**：见 git log（tag `v0.42.0`）。

### 2026-12-02 操作菜单新增「菜单栏只显示图标」开关

- **需求**：菜单栏空间紧张时只留 Agent 图标，不写百分比/积分。
- **实现**：`menubarIconOnly`（`UserDefaults`）；菜单栏文字的四处写入统一收进 `setMenubarTitle()`，只显图标模式下统一置空——以后新增写入点也自动生效，不会漏改。图标本身（含前台识别、轮播、闪烁）不受影响。
- **验证**：真实运行态用 AX 读菜单栏标题——默认 `4577分`，开关打开后标题为空、只剩图标，还原后恢复 `77%`；冒烟 30 项全过（闸门⑥判据同步改成检查 `setMenubarTitle` 这个唯一出口）。
- **对应 commit**：见 git log（tag `v0.41.0`）。

### 2026-12-01 接入腾讯 Marvis（只读额度，无签到）

- **为什么之前没显示**：续杯代码里根本没有 Marvis，Magpie 里有（腾讯 Marvis 令牌，1000 万 token，每日 0 点重置）。
- **接入**：照 CodeArts 的模式只读 Magpie 的「令牌用量」窗口（`limit` + `display`；窗口没给 `amount`，从 `display`「10,000,000 可用 / 共 10,000,000」解析已用量）。`inventory_marvis()` + `BALANCE_REFRESH["marvis"]` + `SUPPORTED["com.tencent.mac.marvis"]` + 排序/今日实领映射。
- **没有签到**：Marvis 插件只有额度查询，无 checkin 模块，所以只显示额度，不做领取。
- **验证**：真实数据渲染 `100% · 1000 万 / 1000 万 token · 每日 12月2日 00:00 重置`；`py_compile`、`swiftc -typecheck`、冒烟 28 项全过。
- **对应 commit**：见 git log。

### 2026-12-01 全量审计：没有分母就不编百分比（MiniMax / AutoClaw）

- **起因**：WorkBuddy 修完周期包口径后，按要求把其余各家也审一遍。
- **查出两处假 100%**：① MiniMax 接口只给 `total_remaining_amount`（剩余），旧代码把它同时当 `total` 和 `remaining`，永远 100%；② AutoClaw 拿不到 Magpie「本轮消耗」峰值时，兜底 `max(peak, 余额)` 又变成 `total = remaining`，同样 100%。
- **改法**：两处都不再编分母——MiniMax `total=None`；AutoClaw 只有真拿到峰值才用百分比。`_merge_last_numbers()` 增加一条：本次给了余额但没有分母时**不抄回旧 total**（否则上一轮的假 100% 会被一直保留）。
- **核对结果**：续杯与 Magpie 逐家对照——WorkBuddy 83/8846 ✓、Trae 3245/3500（差 6 分是刷新时点不同）、CodeArts 1.36/900 ✓、豆包 2/1400 ✓；MiniMax 剩余数两边一致（4600.32），但总量 16400 只有 Magpie 有（续杯只读官方接口，拿不到总量，所以只显示绝对值）。
- **验证**：全量 `--balance-all` 后审计脚本无“总量=剩余”行；冒烟 27 项全过。
- **对应 commit**：见 git log。

<!-- 变更记录只留最近 5 条，更早的查 git log -->
