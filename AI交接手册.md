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

### 2026-11-28 续杯守卫：可判定的健康自检 + 修复白名单 + Qoder 定时自动化

- **机制**：`tools/守卫.py` 做九项机械判定（进程、数据新鲜度、消耗数据过期、图标源、今日状态、台账完整性、版本与 tag、launchd、冒烟），输出 `OK/WARN/FIX_NEEDED` 行；FIX 行带白名单修复动作（restart/rescan/rebuild/icon/backfill/fixcode）。配套 Qoder 定时任务「续杯守卫」（ID `b9cc3f86`，每 30 分钟、Auto Approval、独立会话）：跑守卫 → 退出码 0 一句话汇报；2 就照 FIX 行逐条修复并复跑确认；1 只报告。铁律写死在提示词：不删盘查行、不碰 Magpie 凭据、不跑 install.sh、不动 launchd 定时任务、修复成功才允许 commit+tag。
- **模型**：任务模型走 Magpie 新分组 `group/free-zero-guard`（0倍免费池 → 便宜优先兜底，order 路由；Qoder 目录键 `byok:magpie/group%2Ffree-zero-guard`）。
- **验证**：全绿退出码 0；向 `积分盘查.json` 注入假图标路径后正确报 `[FIX_NEEDED]` 退出码 2 并给出修复动作，还原后复跑全绿。
- **对应 commit**：见 git log（tag `v0.36.0`）。

### 2026-11-28 AutoClaw 登录活跃奖励自动入账（使用者在客户端看到每日 +300）

- **发现**：流水里有两笔不同的每日发放——任务签到 200（`daily_signin`，annual 钱包）和「每日签到奖励」300（`activity_id=autoclaw_checkin_daily`，campaign 钱包）。300 之前由使用者每晚在客户端登录时领到；触发点是 `POST /userapi/v1/user-info`（device_id 取 token 的 JWT claim）。
- **关键坑**：user-info **必须带官方桌面端指纹**——`AutoClaw20` 渠道 / `2.2.0` / `win-x64`——否则 `code=0` 但服务端不发奖励（Magpie 插件作者五账号实测）。金额不写死，按 `GET /agent-assetmgr/api/v1/ledgers_std?...wallet_scope=campaign` 流水里当天北京时间、`credit`、`wallet_scope=campaign` 的条目逐条入台账（`grant_id=autoclaw-ledger-<流水id>`）；任务签到的 annual 流水不在其中，不会重复记账。user-info 幂等。
- **验证**：今天真实入账 +1800（300 每日奖励 + 1500 新用户第 2/7 天）；重复跑两次流水条目不重复；`py_compile`、冒烟 18 项、手册体检全过。
- **对应 commit**：`2ffd38f`（tag `v0.35.0`）。

### 2026-11-28 正在消耗额度的 Agent 名称按速度闪烁

- **需求**：菜单里正在消耗积分/额度的那一家，名称闪烁；消耗越快，闪得越快。
- **判定**：`refresh_balance()` 给每个盘查行写 `observed_at`，和同一 key 的上一次剩余额度比较。只有剩余真实下降、且间隔在 30~120 秒内才算消耗中；`burn_ratio = (上次剩余 − 本次剩余) / 上次剩余 / 间隔秒数 × 3600`，即“当前余额每小时下降比例”。额度上涨、刷新中断、读数缺失都返回 0。
- **显示**：`InvApp.burn_ratio/burn_at`；`AppBarRow` 只让名称标签做透明度脉冲，`blinkPeriod()` 随速度从 2.4 秒一轮缩到 0.3 秒一轮；`isBurning()` 只认 120 秒内的读数，过期自动停闪。图标和数字不闪。
- **边界**：这是余额差分，不是模型请求级监听；后台整轮 60 秒一次，所以发现“正在消耗”的延迟最多约一分钟。
- **验证**：Python 四个场景（下降/不降/上涨/隔 5 分钟）通过；真实连刷两次无消耗时 `burn_ratio=0`；Swift 类型检查、冒烟 17 项全过。
- **对应 commit**：`0d227ed`（tag `v0.34.0`）。

<!-- 变更记录只留最近 5 条，更早的查 git log -->
