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
