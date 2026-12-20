set shell := ["/bin/bash", "-cu"]

default:
    @{{just_executable()}} --list

# 统一门禁（全程只读，不碰 /Applications 与 launchd）
check: lint test secrets

# 静态检查：Shell 脚本（shellcheck error 级）+ Python 致命错误（ruff）+ LaunchAgent plist 校验
lint:
    /opt/homebrew/bin/shellcheck -S error build.sh install.sh tools/冒烟检查.sh tools/sync_hamsa.sh 导入桌面端Qoder账号.command
    /opt/homebrew/bin/ruff check --isolated --select E9,F63,F7,F82 领积分.py xubei integrations/hamsa/xubei_quota.py tools/守卫.py tools/new_provider.py
    plutil -lint com.eric.agent-points.plist

# 同步 Hamsa 热插拔插件与悬浮微面板
sync-hamsa:
    bash tools/sync_hamsa.sh

# 仓库冒烟与回归闸门（Python 语法 + Swift -typecheck + 业务不变量）
test:
    bash tools/冒烟检查.sh

# Python 单元测试（使用仓库 .venv）
pytest:
    .venv/bin/python -m pytest -q

# 生成新平台插件与单测骨架（用法：just new-provider <key> <显示名> [可选参数...]）
new-provider *ARGS:
    .venv/bin/python tools/new_provider.py {{ARGS}}

# 编译、签名并部署到 /Applications/续杯.app
deploy:
    ./build.sh

# 查看已部署菜单栏 App 的运行态与菜单树（只读）
dump:
    /Applications/续杯.app/Contents/MacOS/AgentPoints --dump
    @echo "=== MENU ==="
    /Applications/续杯.app/Contents/MacOS/AgentPoints --dump-menu

# 密钥扫描（仅扫 staged，提交前防泄露）
secrets:
    /opt/homebrew/bin/gitleaks git --staged --no-banner .
