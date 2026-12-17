# AGENTS.md —— AI 接手须知（续杯）

每天自动领各家 AI 编程工具免费额度、并在菜单栏盯住剩余额度和到期日的 macOS 小工具。本仓库自 2026-11-24 起是生产与开源发放的**唯一仓库**（原导出脚本与 `开源发布/` 已退休，改代码只改这里）；机制细节见 [docs/工作原理.md](./docs/工作原理.md)。

## 常用命令

- **统一门禁（改完必跑）**：`/opt/homebrew/bin/just check`（跑 `shellcheck` + `ruff` 致命错检查 + `tools/冒烟检查.sh` + `gitleaks`，全程只读）
- **冒烟自检**：`bash tools/冒烟检查.sh`（只查本仓库语法与 37 项业务不变量闸门，不 build、不联网、不碰运行态）
- **单元测试**：`.venv/bin/pytest -q`（含既有回归测试 `tests/test_领积分.py` 与插件注册测试 `tests/test_registry.py`）

## 模块化代码结构（新增平台只需加 1 个文件）

- `领积分.py`：薄 CLI 入口与向后兼容门面（转发至 `xubei/runner.py`；供 `launchd`、Swift 菜单栏、`导入桌面端Qoder账号.command` 与单测直接调用）
- `xubei/core.py`：路径常量、运行锁、原子写、HTTP 直连、日志、台账落盘与历史归档压缩
- `xubei/magpie.py`：Magpie 本机只读集成（`/v1/magpie/quotas` 短缓存、`plugin-auth.json` 只读多账号凭据、`affinity.json` 最近模型映射）
- `xubei/registry.py`：`ProviderSpec` 与 `register_provider` / `discover_providers` 自动发现注册表
- `xubei/providers/*.py`：16 个平台独立插件（每个文件负责本家的签到 + 盘查，文件末尾调用 `register_provider(ProviderSpec(...))`）
- `xubei/campaigns.py`：活动页与免费模型活动监控
- `xubei/runner.py`：由注册表驱动的 `main()`、`refresh_balance()`、`write_inventory()` 与 `cli()`（零硬编码平台清单）
- **新增 AI 平台做法**：只需在 `xubei/providers/<平台名>.py` 新建一个模块实现 `inventory_<名>()`（以及可选 `collect_<名>()`）并调用 `register_provider(ProviderSpec(...))`，无需改动 `领积分.py` 或 `xubei/runner.py`。
- **健康守卫**：`/opt/homebrew/bin/python3 tools/守卫.py`（巡检常驻进程、数据新鲜度、台账与安装版本）
- **构建与部署**：平时跑构建目录测试版；验收通过、准备发正式版时再跑 `./build.sh`（编译 → 切 icns → 写 Info.plist → 固定证书签名 → 同步 `/Applications/续杯.app` 并清理 `build/续杯.app` → 注册定时任务 `com.eric.agent-points` → 重载菜单栏常驻 `com.eric.agent-points.menubar`）。正式版回退用 git tag / GitHub Releases / Time Machine。
- **首次安装**：`./install.sh`（建 `.venv`、装依赖、写 LaunchAgent、打包；需 Eric 单独确认，冒烟/测试禁止执行）
- **看运行态（只读）**：`/Applications/续杯.app/Contents/MacOS/AgentPoints --dump`（菜单可见性与文案）与 `--dump-menu`（运行时菜单树）
- **导入 Qoder 账号**：双击或运行 `./导入桌面端Qoder账号.command`（首次读钥匙串点「始终允许」，后续定时任务不再弹窗）
- **手动刷余额**：`.venv/bin/python 领积分.py --balance-all`（全量并发）或 `--balance <家>`；版本号只认 `git describe --tags --abbrev=0`

## 本机数据不进 git

- 凭据与运行态产物全在工作目录且已入 `.gitignore`：`.deepseek-key`、`.deepseek-expires`、`.qoder-pat`、`.qoder-accounts.json`、`.qoder-refresh.json`、`.qoder-wake-uid`、`.zcode-key`、`.codebuddy-auth.json`、`领积分台账.jsonl`（含 `.bak`）、`积分盘查.json`、`今日状态.json`、`最新状态.txt`、`活动提醒.json`、`*.log`、`.venv/`、`build/`。
- 提交前逐项确认上述文件无一进入 staged；严禁 `git add -A`，严禁把 token、cookie、账号余额写入代码、日志或提交。
## 核心红线与全局暗坑

- **冒烟/测试隔离**：不许跑 `install.sh`、不许碰生产 `/Applications/续杯.app`、不许启停生产 launchd。
- **常驻与定时架构**：
  - 定时领积分 `com.eric.agent-points`（每日 10:01 / 15:01 / 20:01）内置在 `续杯.app/Contents/Library/LaunchAgents/` 由 `SMAppService` 托管，不再另建独立 App。
  - 菜单栏常驻 `com.eric.agent-points.menubar` 由 `build.sh` 写入 `~/Library/LaunchAgents/`；同步到 `/Applications` 后自动删除 `build/续杯.app`，保证 Spotlight 只搜到唯一正式版。
- **环境与依赖**：`.venv` 必须位于本仓库根且安装 `requirements.txt`（含 `pycryptodome`），不要复用旧路径虚拟环境。
- **受限会话 `Bootstrap failed: 5`**：AI 终端会话无权向 gui 域注册 launchd 服务，这不是 plist 或签名错误；`build.sh` 已写好先停旧进程再 `open -a` 兜底，用户自开终端可执行 `launchctl bootstrap` 立刻恢复。
- **第三方只读边界**：
  - AutoClaw / CodeArts 只读 Magpie 已存凭据，绝不自己登录或刷新令牌（一次性 refresh token 会互踢下线）。
  - 豆包工作签到只走电脑版指纹直连（`device_platform=desktop` + 保管库 Cookie，不带 a_bogus 实测可过）；**先只读查状态、已签绝不写、未签才签一次、失败不重试**——网页指纹代签会被拒 710010702 并作废当天额度。
  - 腾讯 Marvis 仅限只读额度，无签到通道。
  - 商汤小浣熊签到只走 `setting_info`（官方客户端打开同款调用）+ 收入账单 daily_grant 核对；先读账单、未入账才触发，登录态只读 Magpie 存好的 access。
  - StepCode 活动额度：`GetCreditCampaigns` 说可领才调 `ClaimCreditCampaign`；领没领到以 `ListMyCreditGrants` 账单为准。会话只读 `~/.stepcode/step-login.json`，**不刷新、不写回**（那是 StepCode 桌面端的 refresh token）；请求必须带 `x-step-client: stepcode-desktop` 与 `StepCode/<版本>` UA（StepFun WAF 对含 magpie 的 UA 一律 403）。
  - 魔搭社区（ModelScope）**只读、绝不代签**：魔搭没有签到 API，代签=冒充网页登录、违反其用户协议且可能冻结实名账号（插件 README 明写）。续杯只读 Magpie 的魔粒卡片；代签开关属于 Magpie（Settings → Usage → Plugins → msmoli），代码里禁止出现 `login/info` 调用。
- **口径与显示红线**：
  - 接口未给总量时不编分母、不造假 100%（MiniMax 官方回退、AutoClaw 缺本轮峰值均 `total=None` 显绝对值）。
  - 菜单栏文字统一经 `setMenubarTitle` 走系统 `button.title`，禁止自绘字色（防浅色偏好 + 深色菜单栏黑字黑底）。
  - 每日/周期重置额度（Marvis / ZCode）不触发快到期常驻；已领结果必须在余额盘查前落盘并清空内存队列。
- **凭据与历史**：敏感凭据文件一律 `0600` 原子写；单点踩坑原因已下沉到 `领积分.py`、`Sources/main.swift`、`build.sh` 对应代码行上方的 `# 为什么：` / `// 为什么：` 注释，完整历史查 `git log`。
