#!/bin/bash
# ============================================================
#  冒烟检查.sh —— 续杯：只查这个仓库自己
# ============================================================
#  这个仓库既是生产代码也是发给外人的那份（2026-11-24 合并）。冒烟仍然只查本仓库：
#  查生产 launchd、跑 /Applications/续杯.app --dump 属于运行态检查，按硬规矩不许由
#  冒烟去碰（还会因为没装/没跑过而每天必红）。要核对运行态就手动跑 --dump / --dump-menu。
#
#  只做本仓库的只读检查：Python 语法、Swift 语法、两个 .sh 语法、关键文件。
#  不 build、不装 /Applications、不碰 launchd、不启动 App、不发通知、不联网。
#  退出码 0 = 全过；1 = 有文件/语法坏了。
# ============================================================
set -u
cd "$(dirname "$0")/.." || { echo "冒烟失败：进不去项目根目录"; exit 1; }

PY=/opt/homebrew/bin/python3
[ -x "$PY" ] || PY="$(command -v python3 || true)"
if [ -z "$PY" ]; then
  echo "冒烟失败：找不到 python3"
  exit 1
fi
FAIL=0
ok()  { echo "  [OK] $1"; }
bad() { echo "  [FAIL] $1"; FAIL=$((FAIL + 1)); }
py_has()  { grep -rq "$1" 领积分.py xubei; }
py_hasf() { grep -rFq "$1" 领积分.py xubei; }

echo "【续杯 冒烟检查】$(date '+%Y-%m-%d %H:%M:%S')"

# ① Python 主程序、xubei 模块包与守卫脚本语法（只 compile，不执行、不写 __pycache__）
for pf in 领积分.py tools/守卫.py; do
  if [ -f "$pf" ]; then
    if "$PY" - "$pf" <<'PY'
import sys
p = sys.argv[1]
compile(open(p, encoding="utf-8").read(), p, "exec")
PY
    then
      ok "$pf 语法通过（$(wc -l < "$pf" | tr -d ' ') 行）"
    else
      bad "$pf 语法不过"
    fi
  else
    bad "缺 $pf"
  fi
done
if [ -d xubei ]; then
  if "$PY" - <<'PY'
from pathlib import Path
files = sorted(Path("xubei").rglob("*.py"))
assert files, "xubei 目录下没有 .py 文件"
for p in files:
    compile(p.read_text(encoding="utf-8"), str(p), "exec")
PY
  then
    ok "xubei/ 模块包全部语法通过（$(find xubei -name '*.py' | wc -l | tr -d ' ') 个文件）"
  else
    bad "xubei/ 模块包存在语法错误"
  fi
else
  bad "缺 xubei/ 目录"
fi

# ② Swift 菜单栏主程序语法与类型检查（-typecheck 不产出二进制、不签名）
if [ -f Sources/main.swift ]; then
  if swiftc -typecheck Sources/main.swift >/tmp/xubei-smoke-parse.err 2>&1; then
    ok "Sources/main.swift 语法与类型检查通过"
  else
    bad "Sources/main.swift 语法或类型检查不过：$(head -3 /tmp/xubei-smoke-parse.err | tr '\n' ' ')"
  fi
  rm -f /tmp/xubei-smoke-parse.err
else
  bad "缺 Sources/main.swift"
fi

# ③ 安装/构建/导入脚本的 bash 语法（只 -n，不执行）
for f in build.sh install.sh 导入桌面端Qoder账号.command; do
  if [ -f "$f" ]; then
    if bash -n "$f"; then ok "$f 语法通过"; else bad "$f 语法不过"; fi
  else
    bad "缺 $f"
  fi
done

# ④ 关键文件与 LaunchAgent 模板
for f in requirements.txt com.eric.agent-points.plist 图标资源/icon-1024.png Resources/AppIcon.icns README.md; do
  [ -f "$f" ] && ok "在：$f" || bad "缺：$f"
done
if [ -f com.eric.agent-points.plist ]; then
  plutil -lint com.eric.agent-points.plist >/dev/null 2>&1 && ok "LaunchAgent plist 合法" || bad "LaunchAgent plist 不合法"
fi

# ⑤ 没装 QoderWake 时 Qoder 仍走直连正常路径；凭据能自己续期
if py_has "def wake_available" && \
   py_has "def collect_qoder_direct_only" && \
   py_has "def qoder_direct_verdict" && \
   py_has "def maintain_qoder_credentials" && \
   py_has "def qoder_token_refresh" && \
   py_has "if not wake_available():"; then
  ok "无 QoderWake 的直连正常路径在，Qoder 凭据自维护在"
else
  bad "无 QoderWake 的直连正常路径或凭据自维护缺失"
fi

# ⑥ 菜单栏额度一律交给系统 button.title，不许自绘（自绘拿不到菜单栏真实底色：
#    系统偏好可能是浅色、菜单栏却是黑色，画出来就是黑字黑底看不见，2026-11-25 两次报障）
if ! grep -q "func quotaImage(" Sources/main.swift && \
   ! grep -q "func stackedQuotaImage(" Sources/main.swift && \
   ! grep -qE "= (quotaImage|stackedQuotaImage)\(" Sources/main.swift && \
   ! grep -q "AppleInterfaceThemeChangedNotification" Sources/main.swift && \
   grep -Fq "func setMenubarTitle" Sources/main.swift && \
   grep -Fq 'status?.button?.title = iconOnlyEnabled ? "" : text' Sources/main.swift; then
  ok "额度统一走系统 button.title，无自绘字色的旧逻辑"
else
  bad "额度仍有自绘逻辑，或 button.title 缺失"
fi

# ⑦ 每家菜单行都要显示今天实领积分；读数由台账按本地日期现算，不依赖盘查缓存
if grep -Fq "func withTodayClaimed(" Sources/main.swift && \
   grep -Fq "row.today_claimed" Sources/main.swift && \
   grep -Fq "今日 +" Sources/main.swift; then
  ok "每家菜单行都有今日实领积分读数"
else
  bad "今日实领积分读数缺失"
fi

# ⑧ ZCode 双模型只显示「当前在用」的那个（2026-11-26 使用者切到 5.3-Flash 后，菜单栏还显示 5.4 的 0%）
#    采集器按最近任务的模型给那行标 current，App 用 zcodePrimary 选行；读不到才回退「更紧张的那个」
if py_has "def zcode_current_model" && \
   py_has "current=is_current" && \
   grep -q "func zcodePrimary" Sources/main.swift && \
   grep -q "func statusRows" Sources/main.swift && \
   grep -q "func quotaTitle" Sources/main.swift && \
   [ "$(grep -c 'quotaTitle(rows: rows)' Sources/main.swift)" -ge 2 ]; then
  ok "ZCode 按当前在用的模型显示；选行与文字是唯一入口，refresh 和 --dump 共用"
else
  bad "ZCode 当前行识别缺失，或菜单栏选行/文字不再是唯一入口"
fi

# ⑨ 没打开任何受支持 App 时也要实时读额度：后台 60 秒整轮刷一次（2026-11-27）
#    额度是接口读的，App 没开也照扣；只靠每天 3 次定时轮会晚几小时才发现被消耗
if py_hasf 'if "--balance-all" in' && \
   py_hasf "def refresh_balance(keys)" && \
   grep -Fq "func refreshBalanceAll()" Sources/main.swift && \
   grep -Fq 'runBalanceTask(["--balance-all"])' Sources/main.swift && \
   grep -Fq '>= 60' Sources/main.swift; then
  ok "后台 60 秒整轮余额刷新在（App 没开也实时读）"
else
  bad "后台整轮余额刷新缺失，没打开的 App 会停在每天 3 次定时轮"
fi

# ⑩ AutoClaw / CodeArts 只读 Magpie 已存凭据，不许自己登录或刷新（一次性 refresh token 会互相踢下线）
if py_hasf "def collect_autoclaw" && \
   py_hasf "def collect_codearts" && \
   py_hasf "def magpie_auth" && \
   ! py_hasf "refreshShared" && \
   py_hasf 'inventory=inventory_autoclaw' && \
   py_hasf 'inventory=inventory_codearts'; then
  ok "AutoClaw / CodeArts 走 Magpie 已存凭据（不登录、不刷新令牌）"
else
  bad "AutoClaw / CodeArts 采集器缺失，或出现了自己刷新令牌的代码"
fi

# ⑪ 豆包自动签到（2026-12-08 起）：活动只放行 PC 客户端指纹，所以用 Magpie 保管库的 Cookie +
#    桌面端参数（device_platform=desktop）直连代签，不带 a_bogus 也能过。三层安全闸必须都在：
#    先只读查状态、已签绝不写、未签才签一次且失败不重试（代签失败会作废当天额度）。
if py_hasf "def collect_doubao" && \
   py_hasf "def _doubao_signin_state" && \
   py_hasf "def _doubao_vault_credential" && \
   py_hasf '"doubao_device_platform": "desktop"' && \
   py_hasf 'if st.get("claimed"):' && \
   py_hasf 'if not st.get("claimable"):' && \
   py_hasf 'if _doubao_attempted_today():' && \
   py_hasf '/alice/ug/campaign/landing/checkin' && \
   py_hasf 'collect=collect_doubao' && \
   grep -Fq '"Doubao": return "豆包工作"' Sources/main.swift; then
  ok "豆包自动签到（桌面端指纹直连）：先查后签、已签不写、一天只签一次不重试"
else
  bad "豆包自动签到缺失，或缺「先查后签 / 已签不写 / 一天一次不重试」安全闸"
fi

# ⑫ 豆包签到到账记进台账（今日实领靠它显示）。金额优先用服务端实发，兜底周一 400、其余 200；
#    grant_id 带日期，同一天只记一条。
if py_hasf "def record_doubao_grant" && \
   py_hasf "if signed:" && \
   py_hasf "record_doubao_grant()" && \
   py_hasf 'now.isoweekday() == 1 else 200' && \
   py_hasf 'gid = f"doubao-{day}"'; then
  ok "豆包签到后自动记当日奖励（服务端实发优先，兜底周一 400 / 其余 200，同日一条）"
else
  bad "豆包签到入账逻辑缺失，今日实领会一直显示 0"
fi

# ⑬ 已领结果必须在余额盘查前落盘：否则盘查一崩，领取成功也会丢台账。
#    落盘后还要清空内存，后面 write_status 再刷一次不能把同一批写两遍。
if "$PY" - <<'PY'
from pathlib import Path
core_s = Path("xubei/core.py").read_text(encoding="utf-8")
runner_s = Path("xubei/runner.py").read_text(encoding="utf-8")
flush = core_s[core_s.index("def _flush_ledger_lines"):]
flush = flush[:flush.index("\ndef ", 1)] if "\ndef " in flush[1:] else flush
main = runner_s[runner_s.index("def main():"):]
assert "LEDGER_LINES.clear()" in flush, "落盘后没有清空内存，会重复写"
assert main.index("_flush_ledger_lines()") < main.index("get_inventory_providers"), "领取结果没有在余额盘查前落盘"
PY
then
  ok "领取结果先落盘、落盘后清空内存（盘查再崩也不丢已领积分）"
else
  bad "领取结果落盘时机或内存清理缺失，会重现已领积分丢台账"
fi

# ⑭ 正数但不足 1% 显示「<1%」，不能四舍五入成 0% 让使用者误以为已经用光。
if grep -Fq "func quotaPercentText" Sources/main.swift && \
   grep -Fq 'return "<1%"' Sources/main.swift && \
   grep -Fq "func addPercent" Sources/main.swift; then
  ok "不足 1% 显示为 <1%（真正的 0 才显示 0%）"
else
  bad "不足 1% 仍会被四舍五入成 0%，误导为已经用光"
fi

# ⑮ 正在消耗的整行闪烁：图标 + 名称 + 数值同步闪，相位挂全局时钟（行重建不归零）；
#    前台那家正在消耗时菜单栏图标也同步闪。数据过期 120 秒自动停。
if py_hasf "def _recent_burn_ratio" && \
   py_hasf 'new["burn_ratio"] = burn' && \
   grep -Fq "func isBurning" Sources/main.swift && \
   grep -Fq "func blinkPeriod" Sources/main.swift && \
   grep -Fq "func blinkPhase" Sources/main.swift && \
   grep -Fq "private var blinkViews" Sources/main.swift && \
   grep -Fq "blinkViews.append(label)" Sources/main.swift && \
   grep -Fq "blinkViews.append(value)" Sources/main.swift && \
   grep -Fq "blinkViews.append(detailField)" Sources/main.swift && \
   grep -Fq "blinkViews.append(bar)" Sources/main.swift && \
   grep -Fq "func updateMenubarBlink" Sources/main.swift; then
  ok "消耗中整行（图标+名称+数值+小字+进度条）同步闪烁，菜单栏图标同步；过期自动停"
else
  bad "整行闪烁缺少小字或进度条，或菜单栏同步缺失"
fi

# ⑯ AutoClaw 活跃奖励：user-info 触发必须带官方桌面端指纹；活动流水只认 campaign 钱包，
#    任务签到（annual 钱包）的 200 由独立的 grant_id 记账，不会在活动流水里重复入账。
if py_hasf "def _autoclaw_active_call" && \
   py_hasf '"X-Channel": "AutoClaw20"' && \
   py_hasf 'AutoClaw/2.2.0 (win-x64)' && \
   py_hasf 'e.get("wallet_scope") != "campaign"' && \
   py_hasf 'f"autoclaw-ledger-{e'; then
  ok "AutoClaw 登录活跃奖励带官方指纹触发，campaign 流水去重入账"
else
  bad "AutoClaw 活跃奖励触发或去重缺失：指纹不对不发奖励，annual 流水会重复记账"
fi

# ⑰ 菜单栏轮播开关：操作菜单里有勾选项，开=前台没在用时轮播消耗中的 Agent（UserDefaults 记忆）
if grep -Fq "func rotateBurningAgent" Sources/main.swift && \
   grep -Fq "func toggleCarousel" Sources/main.swift && \
   grep -Fq '菜单栏轮播消耗中的 Agent' Sources/main.swift && \
   grep -Fq 'carousel.state = carouselEnabled ? .on : .off' Sources/main.swift; then
  ok "菜单栏轮播开关在（勾选项 + 轮播消耗中的 Agent）"
else
  bad "菜单栏轮播开关缺失"
fi

# ⑱ AutoClaw 百分比用「本轮峰值」做分母；行内“最近模型/模型”来自 Magpie affinity（只读）
if py_hasf 'magpie_quota_window("autoclaw-cn", "本轮消耗")' && \
   py_hasf 'def attach_recent_models' && \
   py_hasf 'MAGPIE_AFFINITY' && \
   grep -Fq '最近模型' Sources/main.swift && \
   grep -Fq 'burning ? "模型" : "最近模型"' Sources/main.swift; then
  ok "AutoClaw 百分比按本轮峰值；行内显示最近模型（消耗中变“模型”）"
else
  bad "AutoClaw 百分比分母或模型字段缺失"
fi

# ⑲ 操作菜单可开关「隐藏剩余 ≤1% 的额度行」（默认关=照常显示；开=收进失效区）
if grep -Fq "func toggleHideTiny" Sources/main.swift && \
   grep -Fq '隐藏剩余 ≤1% 的额度行' Sources/main.swift && \
   grep -Fq 'hideOnePercent' Sources/main.swift && \
   grep -Fq 'ratio <= 0.01' Sources/main.swift; then
  ok "≤1% 额度行显示开关在（默认显示，可收进失效区）"
else
  bad "≤1% 显示开关缺失"
fi

# ⑳ Qoder 桌面端在用账号：读不到时保留在主区（身份标识），但真的用完（剩余<=0）照常折叠
if grep -Fq 'let exhausted = a.remaining.map { $0 <= 0 } ?? false' Sources/main.swift && \
   grep -Fq 'appIsDead(a) && !(a.key == keep && !exhausted)' Sources/main.swift; then
  ok "Qoder 在用账号用完会折叠（读不到仍保留）"
else
  bad "Qoder 在用账号用完仍占主区"
fi

# ㉑ WorkBuddy 周期包按本周期剩余（CycleCapacityRemain）算，不能拿整包生命周期 CapacityRemain 虚报
if py_hasf 'def pkg_remain(p):' && \
   py_hasf 'p.get("CycleCapacityRemain")' && \
   py_hasf 'return min(vals) if vals else 0'; then
  ok "WorkBuddy 周期包按本周期剩余算（与 Magpie 口径一致）"
else
  bad "WorkBuddy 仍按整包 CapacityRemain 加总，周期包会虚报"
fi

# ㉒ 没有真实分母时不许编百分比（MiniMax 只给剩余、AutoClaw 拿不到本轮峰值都要显示绝对值）
if py_hasf 'total=None,' && \
   py_hasf 'base = peak if (peak or 0) > 0 and amount is not None and amount <= peak else None' && \
   py_hasf 'if new.get("remaining") is not None and new.get("total") is None:'; then
  ok "无分母时不编百分比（MiniMax / AutoClaw 只显示绝对值）"
else
  bad "仍有把剩余当总量、编出假 100% 的路径"
fi

# ㉓ 腾讯 Marvis 只读接入：额度取自 Magpie「令牌用量」，没有签到通道
if py_hasf "def inventory_marvis" && \
   py_hasf 'magpie_quota_window("marvis", "令牌用量")' && \
   py_hasf 'inventory=inventory_marvis' && \
   grep -Fq '"com.tencent.mac.marvis": ("marvis"' Sources/main.swift && \
   ! grep -rqE "def collect_marvis|marvis.*checkin" 领积分.py xubei; then
  ok "Marvis 只读接入（额度取自 Magpie，无签到）"
else
  bad "Marvis 接入缺失，或出现了不该有的签到代码"
fi

# ㉔ 消耗行的单位跟各家自己走（Marvis=token、DeepSeek=元），不再写死「分」
if grep -Fq "func unitForService" Sources/main.swift && \
   grep -Fq "func amountWithUnit" Sources/main.swift && \
   grep -Fq 'let unit = unitForService(svc, apps: apps)' Sources/main.swift; then
  ok "消耗行按各家单位显示（分/积分/元/token）"
else
  bad "消耗行单位仍写死为「分」"
fi

# ㉕ MiniMax 与 Magpie 同步：优先读 minimax-code 的 Credits 窗口；百分比一位小数、金额两位小数
if py_hasf "def magpie_minimax_inventory" && \
   py_hasf 'magpie_quota_window("minimax-code", "Credits")' && \
   py_hasf 'basis=limit' && \
   grep -Fq 'String(format: "%.1f%%", pct)' Sources/main.swift && \
   grep -Fq 'String(format: "%.2f", n)' Sources/main.swift; then
  ok "MiniMax 与 Magpie 同步；百分比一位小数、金额两位小数"
else
  bad "MiniMax 未按 Magpie 口径同步，或缺小数精度"
fi

# ㉖ AutoClaw 2.6 连签卡片：纯接口领取（不打开桌面端）；卡片钱按 biz_date 统一记账，
#    活跃奖励链只认 user_active 流水，两套不重复入账（2026-12-08 实测卡片 300 也进活动流水）
if py_hasf "def _collect_autoclaw_checkin" && \
   py_hasf 'X-Channel": "official"' && \
   py_hasf "client_request_id" && \
   py_hasf 'f"autoclaw-card-{biz_date}"' && \
   py_hasf '"user_active" in'; then
  ok "AutoClaw 连签卡片纯接口领取；卡片钱按日期记账，活跃奖励链不重复入账"
else
  bad "AutoClaw 连签卡片缺失，或与活跃奖励链重复记账"
fi

# ㉗ 商汤小浣熊：签到靠 setting_info（官方客户端打开同款调用），到没到账只认收入账单里的
#    daily_grant/reward_grant（setting_info 返回不代表发了，插件 #1809）；额度取 Magpie 同份。
if py_hasf "def collect_raccoon" && \
   py_hasf "def _collect_raccoon_one" && \
   py_hasf "def _raccoon_income_bills" && \
   py_hasf '/api/web/office/v3/setting_info' && \
   py_hasf '/api/web/points/v2/bills' && \
   py_hasf 'if before > 0:' && \
   py_hasf 'collect=collect_raccoon' && \
   grep -Fq '"Raccoon": return "商汤小浣熊"' Sources/main.swift; then
  ok "商汤小浣熊签到（setting_info 触发 + 收入账单核对，先读后签）"
else
  bad "商汤小浣熊签到缺失，或没走「先读账单、未入账才触发」"
fi

# ㉘ WorkBuddy「今天已签到」（别处签过）也要补记当日台账：金额问 WorkBuddy 自己的签到状态
#    （today_credit），读不到就只报已签不记数——不许硬编 100 冒充，也不许按「当天最大的包」猜
#    （新账号当天还会建 15000 的赠送包，猜错会把赠送记成签到）
if py_hasf "def _workbuddy_today_credit" && \
   py_hasf 'checkin-activity-status' && \
   py_hasf '_workbuddy_today_credit(rec)' && \
   py_hasf '按 WorkBuddy 自己报的今日签到分补记'; then
  ok "WorkBuddy 已签补记（金额问 WorkBuddy 自己的今日签到分，读不到不编数）"
else
  bad "WorkBuddy 已签补记缺失——今日实领会一直是 0"
fi

# ㉙ StepCode 活动额度：GetCreditCampaigns 说可领才调 ClaimCreditCampaign 领一次；
#    领没领到以重读 ListMyCreditGrants 账单为准。会话只读 ~/.stepcode/step-login.json，不刷新不写回。
if py_hasf "def collect_stepcode" && \
   py_hasf 'GetCreditCampaigns' && \
   py_hasf 'ClaimCreditCampaign' && \
   py_hasf 'has_available_activity' && \
   py_hasf 'ListMyCreditGrants' && \
   py_hasf 'collect=collect_stepcode' && \
   grep -Fq '"com.stepfun.stepcode"' Sources/main.swift; then
  ok "StepCode 活动额度领取（先查可领、领后按账单核对）"
else
  bad "StepCode 采集缺失，或没走「先查 GetCreditCampaigns、领后账单核对」"
fi

# ㉚ 魔搭社区只读：魔搭没有签到 API，代签靠冒充网页登录、违反用户协议（插件 README 明写），
#    所以续杯绝不代签——只读 Magpie 的魔粒卡片；代码里不许出现 login/info 的真实调用
if py_hasf "def inventory_msmoli" && \
   py_hasf 'inventory=inventory_msmoli' && \
   ! py_hasf '"/api/v1/users/login/info"' && \
   ! grep -rqE "def collect_msmoli|collect=collect_msmoli" 领积分.py xubei; then
  ok "魔搭社区只读（不代签），代签开关留在 Magpie"
else
  bad "魔搭社区出现了代签调用，或只读盘查缺失——代签违反魔搭用户协议"
fi

# ㉛ 菜单栏图标闪烁开关：默认必须是开的（键不存在时按开算，不能用 bool 直接读，
#    否则一升级就把闪烁悄悄关没了）；关掉后要立刻常亮、不留定时器
if grep -Fq 'let BLINK_KEY = "menubarBlinkEnabled"' Sources/main.swift && \
   grep -Fq 'UserDefaults.standard.object(forKey: BLINK_KEY) as? Bool ?? true' Sources/main.swift && \
   grep -Fq 'func toggleMenubarBlink' Sources/main.swift && \
   grep -Fq 'guard menubarBlinkEnabled else {' Sources/main.swift && \
   grep -Fq '菜单栏图标闪烁提醒' Sources/main.swift; then
  ok "菜单栏图标闪烁开关在（默认开，关掉立刻常亮）"
else
  bad "菜单栏闪烁开关缺失，或默认值不是「开」——升级会把闪烁悄悄关没"
fi

# ㉜ LobsterAI（有道龙虾）：只读 Magpie 已存凭据签到（rotating refresh token 绝不自己刷新），
#    走 slot → context → check_in 链路，额度取 Magpie 同份，不编分母
if py_hasf "def collect_lobsterai" && \
   py_hasf "def inventory_lobsterai" && \
   py_hasf 'magpie_auth_all("lobsterai")' && \
   py_hasf 'collect=collect_lobsterai' && \
   py_hasf 'inventory=inventory_lobsterai' && \
   grep -Fq '"LobsterAI": "lobsterai"' Sources/main.swift; then
  ok "LobsterAI 签到与额度盘查接入（只读 Magpie 凭据，不刷新令牌）"
else
  bad "LobsterAI 签到或额度盘查接入缺失"
fi

# ㉝ 多账号：LobsterAI / WorkBuddy 都按 Magpie 里的全部账号枚举（主账号键就是 provider，
#    多出来的是 provider#<后缀>），每个账号各签一次、各出一行；台账 grant_id 必须带账号，
#    否则两个账号同一天会互相顶掉（第二个账号的入账被去重吞掉）
if py_hasf "def magpie_auth_all" && \
   py_hasf "def magpie_providers" && \
   py_hasf 'f"codebuddy-{acct}"' && \
   py_hasf 'f"lobsterai-{acct}"' && \
   py_hasf 'f"raccoon-{acct}"' && \
   py_hasf 'f"trae-{acct}"' && \
   py_hasf "workbuddy-checkin-{acct + '-' if acct else ''}" && \
   py_hasf "lobsterai-{acct + '-' if acct else ''}" && \
   py_hasf "raccoon-{acct + '-' if acct else ''}" && \
   py_hasf "trae-checkin-{acct + '-' if acct else ''}"; then
  ok "LobsterAI / WorkBuddy / 小浣熊 / Trae 多账号各签一次各出一行（grant_id 带账号，不互相顶掉）"
else
  bad "多账号枚举缺失，或台账 grant_id 没带账号——第二个账号的入账会被去重吞掉"
fi

# ㉞ WorkBuddy 只读 Magpie 令牌：登录与续期都由 Magpie 独占，续杯不许再自己续期，
#    桌面端那条自持链（IDE 登录库 / .codebuddy-auth.json / --seed-workbuddy）必须已经删干净
if py_hasf "def workbuddy_call(rec" && \
   py_hasf "def _workbuddy_accounts" && \
   py_hasf '"workbuddy-ai"' && \
   ! py_hasf '_wb_refresh' && \
   ! py_hasf 'seed-workbuddy' && \
   ! py_hasf '.codebuddy-auth.json'; then
  ok "WorkBuddy 只读 Magpie 令牌（国内版 + 国际版，桌面端自持续期链已删干净）"
else
  bad "WorkBuddy 仍在自己续期，或没走 Magpie 凭据——refresh token 一次性，会把 Magpie 踢下线"
fi

# ㉟ 菜单栏认多账号家族：codebuddy-<账号> / lobsterai-<账号> / raccoon-<账号> / trae-<账号> / dumate-<账号> 归到各自家族，
#    今日实领与消耗行按账号分开算；两行以上的家收进一个「家 ▸」子菜单（照方案 A 折叠分组），
#    父行同样展示合计今日实领，不把多账号家的今日实领藏进子菜单
if grep -Fq 'for base in ["zcode", "qoder", "trae", "codebuddy", "lobsterai", "raccoon", "dumate", "catpaw"]' Sources/main.swift && \
   grep -Fq 'let MULTI_ACCOUNT_SERVICES: Set<String> = ["LobsterAI", "CodeBuddy", "Raccoon", "Trae", "DuMate", "CatPaw"]' Sources/main.swift && \
   grep -Fq 'let GROUPED_FAMILIES: Set<String> = ["qoder", "trae", "codebuddy", "lobsterai", "raccoon", "dumate", "catpaw"]' Sources/main.swift && \
   grep -Fq 'let MENU_SEATS: [String] = ["qoder", "trae", "codebuddy", "raccoon", "lobsterai",' Sources/main.swift && \
   grep -Fq 'func familyAggregate' Sources/main.swift && \
   grep -Fq 'agg.today_claimed = sibs.reduce(0.0)' Sources/main.swift && \
   grep -Fq 'final class FamilyRow' Sources/main.swift && \
   grep -Fq 'static func subtitleText' Sources/main.swift && \
   grep -Fq 'multiAccounts[service' Sources/main.swift && \
   grep -Fq 'MULTI_ACCOUNT_SERVICES.contains(svc)' Sources/main.swift; then
  ok "菜单栏按方案 A 座次 + 多账号家收进子菜单（父行与子行均显示今日实领）"
else
  bad "菜单栏座次或分组没按方案 A 实现，或家族父行缺少今日实领"
fi

# ㊱ WorkBuddy 的资源点（point）是另一种单位，不能当「分」加进余额——新账号名下有 15000 资源点包，
#    加进去会让那一行虚高 15000 分；note 里要如实提一句
if py_hasf "def _wb_credit_packages" && \
   py_hasf 'p.get("CapacityUnit") != "point"' && \
   py_hasf '另有资源点'; then
  ok "WorkBuddy 资源点不算进分（note 里如实提一句）"
else
  bad "WorkBuddy 把资源点当分加进余额了——那一行会虚高"
fi

# ㊲ 模块化插件注册架构：新增平台只需在 xubei/providers/ 加一个文件并 register_provider
if [ -f xubei/registry.py ] && \
   grep -Fq "def discover_providers" xubei/registry.py && \
   grep -Fq "def register_provider" xubei/registry.py && \
   [ "$(find xubei/providers -maxdepth 1 -name '*.py' ! -name '__init__.py' | wc -l | tr -d ' ')" -ge 18 ]; then
  ok "模块化插件注册架构完整（xubei/registry.py + 18 个独立 provider 插件）"
else
  bad "模块化插件注册架构不完整"
fi

# ㊳ 百度搭子（DuMate）：只读 Magpie Cookie，先查 loginBonusInfo，未签才 POST loginBonus，额度取 Magpie 同份
if py_hasf "def collect_dumate" && \
   py_hasf "def inventory_dumate" && \
   py_hasf 'magpie_auth_all("dumate")' && \
   py_hasf '/api/dumate/points/loginBonusInfo' && \
   py_hasf '/api/dumate/points/loginBonus' && \
   py_hasf 'collect=collect_dumate' && \
   py_hasf 'inventory=inventory_dumate' && \
   [ -f 图标资源/dumate.png ] && \
   grep -Fq '"DuMate": "dumate"' Sources/main.swift && \
   grep -Fq '"DuMate": return "百度搭子"' Sources/main.swift; then
  ok "百度搭子 DuMate 签到与额度盘查接入（只读 Magpie Cookie，先查后签）"
else
  bad "百度搭子 DuMate 签到或额度盘查接入缺失"
fi

# ㊴ 妙手（CatPaw）：只读 Magpie 凭据（多账号额度盘查，无签到）
if py_hasf "def inventory_catpaw" && \
   py_hasf 'magpie_auth_all("catpaw")' && \
   py_hasf 'inventory=inventory_catpaw' && \
   [ -f 图标资源/catpaw.png ] && \
   ! grep -rqE "def collect_catpaw|collect=collect_catpaw" 领积分.py xubei && \
   grep -Fq '"CatPaw": "catpaw"' Sources/main.swift && \
   grep -Fq '"CatPaw": return "妙手"' Sources/main.swift; then
  ok "妙手 CatPaw 只读多账号接入（额度取自 Magpie，无签到）"
else
  bad "妙手 CatPaw 只读多账号接入缺失，或出现了不该有的签到代码"
fi

if [ "$FAIL" -eq 0 ]; then
  echo "冒烟通过：本仓库的 Python/Swift/安装脚本语法和关键文件都在"
  exit 0
fi
echo "冒烟不通过：上面标 [FAIL] 的先修"
exit 1
