# AGENTS.md —— AI 接手须知（续杯）

每天自动领各家 AI 编程工具免费额度、并在菜单栏盯住剩余额度和到期日的 macOS 小工具。本仓库自 2026-11-24 起是生产与开源发放的**唯一仓库**（原导出脚本与 `开源发布/` 已退休，改代码只改这里）；机制细节见 [docs/工作原理.md](./docs/工作原理.md)。

## 常用命令

- **统一门禁（改完必跑）**：`/opt/homebrew/bin/just check`（跑 `shellcheck` + `ruff` 致命错检查 + `tools/冒烟检查.sh` + `gitleaks`，全程只读）
- **冒烟自检**：`bash tools/冒烟检查.sh`（只查本仓库 33 项语法与回归闸门，不 build、不联网、不碰运行态）
- **健康守卫**：`/opt/homebrew/bin/python3 tools/守卫.py`（巡检常驻进程、数据新鲜度、台账与安装版本）
- **构建与部署**：先跑 `快照.sh 续杯`，再跑 `./build.sh`（编译 → 切 icns → 写 Info.plist → 固定证书签名 → 同步 `/Applications/续杯.app` 并清理 `build/续杯.app` → 注册定时任务 `com.eric.agent-points` → 重载菜单栏常驻 `com.eric.agent-points.menubar`）
- **首次安装**：`./install.sh`（建 `.venv`、装依赖、写 LaunchAgent、打包；需 Eric 单独确认，冒烟/测试禁止执行）
- **看运行态（只读）**：`/Applications/续杯.app/Contents/MacOS/AgentPoints --dump`（菜单可见性与文案）与 `--dump-menu`（运行时菜单树）
- **导入 Qoder 账号**：双击或运行 `./导入桌面端Qoder账号.command`（首次读钥匙串点「始终允许」，后续定时任务不再弹窗）
- **手动刷余额**：`.venv/bin/python 领积分.py --balance-all`（全量并发）或 `--balance <家>`；版本号只认 `git describe --tags --abbrev=0`

## 本机数据不进 git

- 凭据与运行态产物全在工作目录且已入 `.gitignore`：`.deepseek-key`、`.deepseek-expires`、`.qoder-pat`、`.qoder-accounts.json`、`.qoder-refresh.json`、`.qoder-wake-uid`、`.zcode-key`、`.codebuddy-auth.json`、`领积分台账.jsonl`（含 `.bak`）、`积分盘查.json`、`今日状态.json`、`最新状态.txt`、`活动提醒.json`、`*.log`、`.venv/`、`build/`。
- 提交前逐项确认上述文件无一进入 staged；严禁 `git add -A`，严禁把 token、cookie、账号余额写入代码、日志或提交。

<!-- 硬规矩 起（自动生成，别手改这一段） -->
## 硬规矩（跨工具：换一个 AI 接手也一样生效）

- 讲人话；只有业务方向、不可逆操作、个人偏好、费用隐私四类事才问你；需求有歧义也归业务方向。
- 只改当前工作区；区外只报路径 + 一句话，不动手；跨区查重只读并先说明。
- 只 `git add` 自己改过的文件，**禁止 `git add -A`**；禁止破坏性 git（`reset --hard`／强推／删分支／`--no-verify`），不改 git config；不提交别人 staged 的改动。
- 工程规范：中大型改动先开独立分支，双开改同一仓库用 `git worktree` 物理隔离；提交前跑 `gitleaks` 扫密钥，规范 commit 前缀（`feat:`/`fix:`/`refactor:`）；替换正式版前先跑 快照.sh。
- 钱的写操作（下单、退款、退货、绑卡）永远由你自己点，AI 只提醒、备清单。
- 当前项目的 App 改完自动打包、重签名、同步 `/Applications`；装前先跑 `快照.sh <应用名>`；只碰本项目自己的 app，绕 Gatekeeper 仍单独问。
- 不引入要注册、要 API key、要付费的服务；能不申请系统权限就不申请（优先用 App 自己画的横幅）。
- 一个需求只留一套机制；你否掉的实现要整块删干净，不许留"以后可能用得上"。
- 防撞隔离：多会话改同一仓库用 `git worktree` 隔离，单目录只改本次任务相关文件，**绝不覆盖别的会话正在写的文件**。
- 改完自证：有 `justfile` 跑 `just check`（含正式单测与 `shellcheck`/`ruff`），老项目跑项目验证命令；踩坑原因直接写代码旁 `# 为什么：` 注释，带日期的历史条目不许顺手改。
- 界面必须系统原生：灰色不透明，禁磨砂／毛玻璃／vibrancy；同类选项分组、一个功能一个入口；交付前逐项过外观清单。
- 打包是硬闸门：语法／类型／构建／冒烟／文档一致性全跑，修完本次改动影响面的 bug；全做好再打包，不许先打包再修。
- 工具路径：快照.sh／回滚.sh／新项目.py 在 `/Users/eric/软件开发/开发环境/AI工具箱/`；标准工程工具 `gitleaks`／`shellcheck`／`just`／`ruff`／`uv`／`xcodegen` 在 `/opt/homebrew/bin/`。
<!-- 硬规矩 止 -->

## 核心红线与全局暗坑

- **冒烟/测试隔离**：不许跑 `install.sh`、不许碰生产 `/Applications/续杯.app`、不许启停生产 launchd。
- **常驻与定时架构**：
  - 定时领积分 `com.eric.agent-points`（每日 10:01 / 15:01 / 20:01）内置在 `续杯.app/Contents/Library/LaunchAgents/` 由 `SMAppService` 托管，不再另建独立 App。
  - 菜单栏常驻 `com.eric.agent-points.menubar` 由 `build.sh` 写入 `~/Library/LaunchAgents/`；同步到 `/Applications` 后自动删除 `build/续杯.app`，保证 Spotlight 只搜到唯一正式版。
- **环境与依赖**：`.venv` 必须位于本仓库根且安装 `requirements.txt`（含 `pycryptodome`），不要复用旧路径虚拟环境。
- **受限会话 `Bootstrap failed: 5`**：AI 终端会话无权向 gui 域注册 launchd 服务，这不是 plist 或签名错误；`build.sh` 已写好先停旧进程再 `open -a` 兜底，用户自开终端可执行 `launchctl bootstrap` 立刻恢复。
- **第三方只读边界**：
  - AutoClaw / CodeArts 只读 Magpie 已存凭据，绝不自己登录或刷新令牌（一次性 refresh token 会互踢下线）。
  - 豆包工作严格只读、绝不代签（网页侧调签到接口会被拒 710010702 并作废当天额度），只读 Magpie 状态并在已签后记当日奖励。
  - 腾讯 Marvis 仅限只读额度，无签到通道。
- **口径与显示红线**：
  - 接口未给总量时不编分母、不造假 100%（MiniMax 官方回退、AutoClaw 缺本轮峰值均 `total=None` 显绝对值）。
  - 菜单栏文字统一经 `setMenubarTitle` 走系统 `button.title`，禁止自绘字色（防浅色偏好 + 深色菜单栏黑字黑底）。
  - 每日/周期重置额度（Marvis / ZCode）不触发快到期常驻；已领结果必须在余额盘查前落盘并清空内存队列。
- **凭据与历史**：敏感凭据文件一律 `0600` 原子写；单点踩坑原因已下沉到 `领积分.py`、`Sources/main.swift`、`build.sh` 对应代码行上方的 `# 为什么：` / `// 为什么：` 注释，完整历史查 `git log`。

<!-- 硬规矩块由 手册体检/同步硬规矩.py 生成，跑一次同步脚本注入；不要手写副本。 -->
