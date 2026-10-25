# 续杯-开源版 · AI 交接手册

用途：自动领积分工具（续杯）的开源导出版。

这是 效率工具/自动领积分 的开源导出版；生产运行、账号、领积分逻辑以 自动领积分 项目的手册为准，本仓库只维护导出代码与安装脚本。

## 启动与验证

- 冒烟：`bash tools/冒烟检查.sh`（只查本仓库，不碰 /Applications / launchd）
- 构建：`./build.sh`（组 App，不安装）
- 安装：`./install.sh`（会写 LaunchAgent 并装 /Applications，需你确认；冒烟不跑它）

## 禁止事项

- 冒烟/测试不许跑 install.sh、不许碰生产 `/Applications/续杯.app`、不许启停生产 launchd。

## 变更记录

### 2026-10-25 冒烟重写
- 旧冒烟是生产脚本的复制品，查生产 `/Applications/续杯.app` 和生产 launchd，本仓库缺 .venv/状态/日志必红；改成只查本仓库 Python/Swift/安装脚本语法与关键文件，顺带修 `build.sh` 3 处中文变量雷。
- 验证：冒烟直接跑通过；脚本体检 0 处；手册体检以收工输出为准。
- 对应 commit：49ac44a（tag v0.16.10）
