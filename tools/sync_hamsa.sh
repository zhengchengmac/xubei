#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PLUGIN_SRC="${REPO_DIR}/integrations/hamsa/xubei_quota.py"
PANEL_SRC="${REPO_DIR}/integrations/hamsa/xubei.html"

PLUGIN_DIR="${HOME}/.config/hamsa/plugins"
PANEL_DIR="${HOME}/.cache/hamsa/ui"
PLUGIN_DST="${PLUGIN_DIR}/xubei_quota.py"
PANEL_DST="${PANEL_DIR}/xubei.html"

atomic_install() {
  local src="$1"
  local dst="$2"
  local dir
  dir="$(dirname "$dst")"
  mkdir -p "$dir"
  local tmp="${dst}.tmp.$$"
  cp "$src" "$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$dst"
}

atomic_install "$PLUGIN_SRC" "$PLUGIN_DST"
echo "已同步 Hamsa 热插拔插件 -> ${PLUGIN_DST}"

atomic_install "$PANEL_SRC" "$PANEL_DST"
echo "已同步 Hamsa 微面板 -> ${PANEL_DST}"

if [[ -x "/tmp/hamsa/hamsa" ]]; then
  if /tmp/hamsa/hamsa --ops-action plugins-reload --wait >/dev/null 2>&1; then
    echo "已通知 Hamzad 热重载插件 (plugins-reload)"
  else
    echo "提示: /tmp/hamsa/hamsa plugins-reload 未生效（可能处于受限会话或守护未启动），插件会在下次调用时自动按 mtime 重载"
  fi
fi
