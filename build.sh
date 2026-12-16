#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

APP="build/续杯.app"
BIN="Contents/MacOS/AgentPoints"
INSTALLED="/Applications/续杯.app"
AGENT="com.eric.agent-points.menubar"
# 版本号只认 git 标签，不手改这里
VERSION=$(git describe --tags --abbrev=0 --match 'v*' 2>/dev/null | tr -d 'v')
BUILD=$(git rev-list --count HEAD 2>/dev/null || echo 1)
VERSION=${VERSION:-0.1}

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$APP/Contents/Library/LaunchAgents"

swiftc -O Sources/main.swift -o "$APP/$BIN" -framework Cocoa -framework ServiceManagement

# 图标由母版产出：母版内容哈希变了才重切（按时间戳跳过会静默沿用旧图）
ICON_SRC="图标资源/icon-1024.png"
ICON_STAMP="Resources/AppIcon.母版哈希"
if [ ! -f Resources/AppIcon.icns ] || [ ! -f "$ICON_STAMP" ] || \
   [ "$(shasum -a 256 "$ICON_SRC" | cut -d' ' -f1)" != "$(cat "$ICON_STAMP")" ]; then
  mkdir -p Resources
  rm -rf /tmp/AppIcon.iconset && mkdir -p /tmp/AppIcon.iconset
  for s in 16 32 128 256 512; do
    sips -z $s $s "$ICON_SRC" --out /tmp/AppIcon.iconset/icon_${s}x${s}.png >/dev/null
    d=$((s * 2))
    sips -z $d $d "$ICON_SRC" --out /tmp/AppIcon.iconset/icon_${s}x${s}@2x.png >/dev/null
  done
  iconutil -c icns /tmp/AppIcon.iconset -o Resources/AppIcon.icns
  rm -rf /tmp/AppIcon.iconset
  shasum -a 256 "$ICON_SRC" | cut -d' ' -f1 > "$ICON_STAMP"
  echo "已从 $ICON_SRC 重新生成 Resources/AppIcon.icns"
fi
cp Resources/AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>AgentPoints</string>
  <key>CFBundleIdentifier</key><string>com.eric.agent-points</string>
  <key>CFBundleName</key><string>AgentPoints</string>
  <key>CFBundleDisplayName</key><string>续杯</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundleShortVersionString</key><string>${VERSION}</string>
  <key>CFBundleVersion</key><string>${BUILD}</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <!-- UIDesignRequiresCompatibility 在 macOS 26 能让 App 退回不透明菜单；macOS 27 起
       Liquid Glass 强制生效、这个开关被系统忽略，磨砂菜单只能靠系统「辅助功能 → 显示 →
       减少透明度」关掉。保留它只为老系统兼容，别指望它在 27 上起作用。 -->
  <key>UIDesignRequiresCompatibility</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

# 数据目录指针：App 靠它找到 领积分.py 写的状态文件，不再把绝对路径写死在二进制里
PROJ=$(pwd)
echo "$PROJ" > "$APP/Contents/Resources/project.path"

# 为什么：定时领积分 LaunchAgent 内置到本 App 由 SMAppService 托管，不再另建独立的 ~/Applications/续杯领积分.app
AGENT_PLIST="$APP/Contents/Library/LaunchAgents/com.eric.agent-points.plist"
if [ -f com.eric.agent-points.plist ]; then
  sed "s|__PROJECT__|$PROJ|g" com.eric.agent-points.plist > "$AGENT_PLIST"
  if [ -x "$HOME/bin/续杯领积分" ]; then
    /usr/libexec/PlistBuddy -c "Delete :ProgramArguments" "$AGENT_PLIST"
    /usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$AGENT_PLIST"
    /usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $HOME/bin/续杯领积分" "$AGENT_PLIST"
  fi
fi

# 用固定的签名身份，授权才不会每次编译都掉；没有这张证书时退回临时签名
IDENTITY="Apple Development: zhengcheng_mac@icloud.com (229R44BZP8)"
if security find-identity -v -p codesigning 2>/dev/null | grep -q "zhengcheng_mac@icloud.com"; then
  codesign --force --deep --sign "$IDENTITY" "$APP" >/dev/null 2>&1 && echo "已用固定证书签名：$IDENTITY"
else
  codesign --force --sign - "$APP" >/dev/null 2>&1 && echo "（没找到固定证书，先用临时签名）"
fi

if [ -w /Applications ]; then
  rm -rf "$INSTALLED"
  ditto "$APP" "$INSTALLED" && echo "已同步到 $INSTALLED"
  # 为什么：同步到 /Applications 后清理工作区内的 build/续杯.app，聚焦搜索（Spotlight）才只留唯一正式版、不出重复图标
  rm -rf "$APP"
  "$INSTALLED/Contents/MacOS/AgentPoints" --register-agent || true
else
  echo "（/Applications 不可写，只有项目里这一份）"
fi

# 菜单栏常驻：登录就起来；崩了自动再起；使用者手动点「退出」就不再回来
cat > ~/Library/LaunchAgents/$AGENT.plist <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$AGENT</string>
  <key>ProgramArguments</key>
  <array>
    <string>$INSTALLED/Contents/MacOS/AgentPoints</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key>
  <dict><key>SuccessfulExit</key><false/></dict>
</dict>
</plist>
PLIST
# bootout 是异步的，紧接着 bootstrap 偶尔会撞上 "Bootstrap failed: 5: Input/output error"，所以退一次不够就等一下再来
launchctl bootout "gui/$(id -u)/$AGENT" 2>/dev/null || true
MENUBAR_OK=0
for delay in 0 2 4; do
  sleep "$delay"
  if launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/$AGENT.plist 2>/dev/null; then
    MENUBAR_OK=1
    echo "已装菜单栏常驻 $AGENT"
    break
  fi
done

if [ "$MENUBAR_OK" = 1 ]; then
  # 新实例可能撞上还没退干净的旧实例：单实例守卫会直接 exit 0，KeepAlive 就不再拉
  sleep 2
  if ! pgrep -f "$INSTALLED/Contents/MacOS/AgentPoints" >/dev/null; then
    echo "（新实例撞上旧实例退出了，补拉一次）"
    launchctl kickstart "gui/$(id -u)/$AGENT" 2>/dev/null || true
  fi
else
  # 有些执行会话（例如 AI 助手起的终端）没有往 gui 域注册服务的权限：
  # 连一个跑 /usr/bin/true 的全新探针 plist 都会报 Bootstrap failed: 5，
  # 这不是 plist 写错，也不是签名问题。plist 仍在，下次登录 launchd 会自己加载。
  # 本轮先把 App 直接拉起来，别让菜单栏空着，也别静默假装装上了。
  echo "注意：菜单栏常驻没装上（当前会话 launchd 拒绝注册新服务，Bootstrap failed: 5）"
  echo "  plist 已写入 ~/Library/LaunchAgents/$AGENT.plist，下次登录会自动生效"
  echo "  想立刻恢复，在自己的终端执行：launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/$AGENT.plist"
  # 旧实例还在跑时 open -a 只会把它唤到前台，不会换成新二进制：先停再拉
  pkill -f "$INSTALLED/Contents/MacOS/AgentPoints" 2>/dev/null || true
  sleep 1
  open -a "$INSTALLED" 2>/dev/null || true
  echo "  已直接启动 ${INSTALLED}（本次不走 KeepAlive，从菜单点退出后要等下次登录才回来）"
fi

echo "已生成 ${INSTALLED}（版本 ${VERSION}，build ${BUILD}）"
