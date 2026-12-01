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

### 2026-12-01 全量审计：没有分母就不编百分比（MiniMax / AutoClaw）

- **起因**：WorkBuddy 修完周期包口径后，按要求把其余各家也审一遍。
- **查出两处假 100%**：① MiniMax 接口只给 `total_remaining_amount`（剩余），旧代码把它同时当 `total` 和 `remaining`，永远 100%；② AutoClaw 拿不到 Magpie「本轮消耗」峰值时，兜底 `max(peak, 余额)` 又变成 `total = remaining`，同样 100%。
- **改法**：两处都不再编分母——MiniMax `total=None`；AutoClaw 只有真拿到峰值才用百分比。`_merge_last_numbers()` 增加一条：本次给了余额但没有分母时**不抄回旧 total**（否则上一轮的假 100% 会被一直保留）。
- **核对结果**：续杯与 Magpie 逐家对照——WorkBuddy 83/8846 ✓、Trae 3245/3500（差 6 分是刷新时点不同）、CodeArts 1.36/900 ✓、豆包 2/1400 ✓；MiniMax 剩余数两边一致（4600.32），但总量 16400 只有 Magpie 有（续杯只读官方接口，拿不到总量，所以只显示绝对值）。
- **验证**：全量 `--balance-all` 后审计脚本无“总量=剩余”行；冒烟 27 项全过。
- **对应 commit**：见 git log。

### 2026-12-01 WorkBuddy 积分与 Magpie 不一致：周期包按本周期剩余算

- **报障**：续杯显示 WorkBuddy 589 分，Magpie 卡片 89.45。查下来续杯虚报了 500。
- **根因**：资源包有两个剩余字段——`CapacityRemain`（整包生命周期）、`CycleCapacityRemain`（本周期）。每月刷新的体验版 500 包本周期用光时 `CycleCapacityRemain=0` 而 `CapacityRemain=500`（下周期重置），续杯按前者加总就把这 500 当成现在可用。实测该包 `CycleCapacityUsed=500 / CycleCapacityRemain=0`，Magpie 的口径是对的。
- **改法**：`pkg_remain()` 取 `CapacityRemain` 与 `CycleCapacityRemain` 的较小值（一次性包两者相等不受影响）。修后续杯 89/8841，与 Magpie 89.45/8841 一致（0.45 是接口取整）。
- **验证**：`--balance codebuddy` 实跑；冒烟 26 项全过。
- **对应 commit**：见 git log。

### 2026-12-01 Qoder 桌面端在用账号用完也折叠

- **报障**：`Qoder (2775) 0% · 0/2000 分 · 额度已用完` 还留在主区。原因：`splitApps` 对“桌面端在用账号”有折叠豁免（当初为“读不到也要看见当前登录是谁”），把用完也一起豁免了。
- **改法**：豁免收窄——`读不到`仍保留在主区；`真的用完`（`remaining <= 0`）照常折进「已失效 / 读不到」，菜单栏那行仍显示它（身份标识不丢）。
- **验证**：真实数据渲染——2775（0/5100）进失效区、2770 留在主区；`swiftc -typecheck`、冒烟 25 项全过。
- **对应 commit**：见 git log。

### 2026-12-01 操作菜单新增「隐藏剩余 ≤1% 的额度行」开关

- **需求**：剩余 ≤1% 的行默认照常显示，但要能一键收起来。做成勾选项而不是写死：默认关（保持原样），勾上后主区隐藏、收进「已失效 / 读不到」。
- **实现**：`splitApps()` 读 `hideOnePercent`（`UserDefaults`，另支持 `XUPEI_HIDE_1PCT=1` 环境变量，供 `--render-rows` 一次性进程测试）；判据 `quotaRatio(a) > 0 && <= 0.01`，正好 0% 本来就走 `appIsDead`。Qoder 桌面端在用那行不隐藏（身份标识）。
- **验证**：注入 0.029% 的 ZCode 行——开关关主区显示、开则主区消失且进失效区；`swiftc -typecheck`、冒烟 24 项全过。
- **对应 commit**：见 git log。

### 2026-11-29 AutoClaw 显示百分比 + 每家显示最近用的模型

- **AutoClaw 百分比**：它没有月度总量，原来只能显示绝对值。改用 Magpie「本轮消耗」窗口的 `limit` 当分母（= 自上次入账以来的峰值余额，和插件卡片同一笔账），`total=max(峰值, 余额)` 保证 ≤100%，实测 11137/12788=87%。**不要**拿“近 7 天活动入账”当分母：活动流水接口只留最近约 200 条，消耗多时覆盖不到 7 天，分母会偏小。
- **最近模型**：只读 `~/.config/magpie/affinity.json`（`provider/model|session` 最新一条，12 小时内才认），按 provider 映射到盘查行 `model/model_at`；菜单第二行显示「最近模型 X」，正在消耗时橙色「模型 X」。覆盖 AutoClaw/CodeArts/豆包/WorkBuddy/Trae/MiniMax；Qoder 自选模型不在 affinity 里，ZCode 模型已在行名上，都不重复。
- **验证**：真实数据渲染——AutoClaw「87% · 11137/12788 积分 · 最近模型 Auto」，注入燃烧数据后变橙色「模型 Auto」；WorkBuddy 显示「最近模型 deepseek-v4.1-flash」；`py_compile`、`swiftc -typecheck`、冒烟 23 项、手册体检全过。
- **对应 commit**：`46accc2`（tag `v0.38.0`）。

<!-- 变更记录只留最近 5 条，更早的查 git log -->
