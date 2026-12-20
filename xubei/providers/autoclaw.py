# -*- coding: utf-8 -*-
"""AutoClaw 平台插件：只读 Magpie 凭据，覆盖每日签到 + 活跃奖励 + 2.6 连签卡片与本轮峰值盘查。"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import time
import urllib.error
import uuid

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


AUTOCLAW_CN_HOST = "https://autoglm-api.zhipuai.cn"
AUTOCLAW_GLOBAL_HOST = "https://autoglm-api.autoglm.ai"
AUTOCLAW_APP_ID = "100003"
AUTOCLAW_APP_KEY = "38d2391985e2369a5fb8227d8e6cd5e5"  # gitleaks:allow — 客户端公开签名常量，非个人凭据
AUTOCLAW_PRODUCT = "autoclaw"
AUTOCLAW_CN_CHANNEL = "AutoClaw26"
AUTOCLAW_CN_VERSION = "2.1.0"
# AutoClaw 2.6 客户端「连续签到卡片」（+300/天，连签 3/7 天有加成）：走 identity_gateway，
# 请求头照官方 2.6.0 客户端（X-Channel: official + zwork UA）。国内主域名是加速域名，
# autoglm-api.zhipuai.cn 也有这条路由、只作备用。
AUTOCLAW_CHECKIN_HOSTS = ("https://autoglm-acceleration-api.zhipuai.cn",
                          "https://autoglm-api.zhipuai.cn")
AUTOCLAW_CHECKIN_VERSION = "2.6.0"
AUTOCLAW_CHECKIN_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) zwork/2.6.0 Chrome/152.0.7977.130 "
                       "Electron/44.7.0 Safari/537.36")

def autoclaw_headers(token):
    """AutoClaw 桌面端的业务头：X-Auth-Sign 是 md5(APP_ID&时间戳&APP_KEY)。"""
    ts = str(int(time.time()))
    sign = hashlib.md5(f"{AUTOCLAW_APP_ID}&{ts}&{AUTOCLAW_APP_KEY}".encode()).hexdigest()
    return {
        "Content-Type": "application/json", "Accept": "*/*",
        "User-Agent": f"AutoClaw/{AUTOCLAW_CN_VERSION} (mac-arm64)",
        "X-Version": AUTOCLAW_CN_VERSION, "X-Tm": "mac",
        "X-Product": AUTOCLAW_PRODUCT, "X-Auth-Appid": AUTOCLAW_APP_ID,
        "X-Auth-TimeStamp": ts, "X-Auth-Sign": sign,
        "X-Lang": "zh-CN", "X-Channel": AUTOCLAW_CN_CHANNEL,
        "Authorization": f"Bearer {token}",
    }


class _AutoClawEndpointGone(RuntimeError):
    """上游接口已下线（HTTP 404），不应误报为网络断开或阻断其余独立领取链。"""


def autoclaw_api(host, path, token, method="GET", body=None):
    try:
        code, _, data = core.http(f"{host}{path}", method=method,
                             headers=autoclaw_headers(token), body=body, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）") from e
        if e.code == 404:
            raise _AutoClawEndpointGone(f"{path} 返回 HTTP 404") from e
        raise RuntimeError(f"{path} 返回 HTTP {e.code}") from e
    if code in (401, 403):
        raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）")
    if code == 404:
        raise _AutoClawEndpointGone(f"{path} 返回 HTTP 404")
    if code != 200:
        raise RuntimeError(f"{path} 返回 HTTP {code}")
    return data if isinstance(data, dict) else {}


def _jwt_claim(token, name):
    """不校验签名，只取自己账号 JWT 里的字段（device_id 在登录时写进 token）。"""
    try:
        payload = str(token).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get(name)
    except (IndexError, ValueError):
        return None


def _autoclaw_active_call(token, device_id):
    """触发「登录领积分」类活跃奖励。服务端只在官方桌面端指纹下记录活跃事件：
    AutoClaw20 / 2.2.0 / win-x64，缺这个指纹 code=0 但不发奖励（插件作者实测）。"""
    ts = str(int(time.time()))
    headers = {
        "Content-Type": "application/json", "Accept": "*/*",
        "User-Agent": "AutoClaw/2.2.0 (win-x64)", "X-Version": "2.2.0",
        "X-Tm": "win-x64", "X-Product": AUTOCLAW_PRODUCT,
        "X-Auth-Appid": AUTOCLAW_APP_ID, "X-Auth-TimeStamp": ts,
        "X-Auth-Sign": hashlib.md5(f"{AUTOCLAW_APP_ID}&{ts}&{AUTOCLAW_APP_KEY}".encode()).hexdigest(),
        "X-Lang": "zh-CN", "X-Channel": "AutoClaw20",
        "Authorization": f"Bearer {token}",
    }
    code, _, data = core.http("https://autoglm-api.zhipuai.cn/userapi/v1/user-info",
                         method="POST", headers=headers,
                         body={"source_id": AUTOCLAW_PRODUCT, "device_id": device_id},
                         timeout=20)
    if code in (401, 403):
        raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）")
    if code != 200:
        raise RuntimeError(f"user-info 返回 HTTP {code}")
    env = data if isinstance(data, dict) else {}
    if env.get("code") not in (0, None):
        raise RuntimeError(f"user-info 未确认（code={env.get('code')}）")
    return env


def _autoclaw_campaign_credits(token):
    """活动钱包流水里的当日 credit（>0）。返回 [{id, amount, occurred_at, activity_id, event_type}]；
    读不到时抛 RuntimeError，不把「查不到」伪装成「没有奖励」。"""
    code, _, data = core.http(
        "https://autoglm-api.zhipuai.cn/agent-assetmgr/api/v1/ledgers_std"
        f"?biz_app_id={AUTOCLAW_PRODUCT}&page_size=200&wallet_scope=campaign",
        headers=autoclaw_headers(token), timeout=20)
    if code in (401, 403):
        raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）")
    if code != 200:
        raise RuntimeError(f"活动流水返回 HTTP {code}")
    env = data if isinstance(data, dict) else {}
    if env.get("code") not in (0, None) or not isinstance(env.get("data"), dict):
        raise RuntimeError(f"活动流水未确认（code={env.get('code')}）")
    entries = env["data"].get("entries") or []
    tz = timezone(timedelta(hours=8))          # 服务端按北京时间发奖励
    today = datetime.now(tz).date()
    out = []
    for e in entries:
        if not isinstance(e, dict) or e.get("mutation_type") != "credit":
            continue
        if e.get("wallet_scope") != "campaign":   # 任务签到的钱包是 annual，只有活动钱包才是活跃奖励
            continue
        try:
            amount = int(float(e.get("amount") or 0))
        except (TypeError, ValueError):
            continue
        if amount <= 0:
            continue
        occurred = e.get("occurred_at") or ""
        try:
            day = datetime.fromisoformat(occurred).astimezone(tz).date()
        except ValueError:
            continue
        if day != today:
            continue
        md = e.get("metadata") or {}
        eid = str(e.get("id") or md.get("activity_id") or occurred)
        out.append({"id": eid, "amount": amount, "occurred_at": occurred,
                    "activity_id": str(md.get("activity_id") or ""),
                    "event_type": str(md.get("event_type") or "")})
    return out


def _collect_autoclaw_active(rec, token):
    """触发并核对「登录领积分」类活跃奖励，并把当日流水中台账还没有的条目补记进台账。
    返回 (detail_suffix, state_hint)；state_hint 是 claimed / already / none。"""
    device_id = _jwt_claim(token, "device_id") or _jwt_claim(rec.get("refresh"), "device_id") or ""
    _autoclaw_active_call(token, device_id)
    entries = _autoclaw_campaign_credits(token)
    # 只认「登录领积分」类（user_active）条目：2.6 连签卡片的每日奖励（autoclaw_checkin_daily）
    # 也会进同一批活动流水，那笔钱由 _collect_autoclaw_checkin 按 biz_date 统一记账，
    # 这里再记就是同一笔入两次（2026-12-08 实测卡片 300 出现在此流水里发现）
    entries = [e for e in entries
               if "user_active" in (e.get("activity_id") or "")
               or "user_active" in (e.get("event_type") or "")]
    # 去重基准是台账里已有的 grant_id：流水里"已领过"的条目也要补进台账，否则今日实领算不准
    existing = set()
    if core.LEDGER_FILE.exists():
        for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            existing.add(d.get("grant_id"))
    fresh, day_sum = [], 0
    for e in entries:
        day_sum += e["amount"]
        gid = f"autoclaw-ledger-{e['id']}"
        if gid in existing or any(line.get("grant_id") == gid for line in core.LEDGER_LINES):
            continue
        fresh.append(e)
        core.LEDGER_LINES.append({
            "type": "grant", "service": "AutoClaw", "amount": e["amount"], "unit": "分",
            "grant_id": gid,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "note": "AutoClaw 活跃奖励（活动流水自动入账）",
        })
        core.log(f"[AutoClaw] 活跃奖励入账 +{e['amount']}（{e['activity_id'] or e['event_type'] or 'campaign'}）")
    if fresh:
        return f"｜活跃奖励 +{sum(e['amount'] for e in fresh)}", "claimed"
    if day_sum > 0:
        return f"｜活跃奖励已领过（今日累计 +{day_sum}）", "already"
    return "｜活跃奖励没有可领", "none"


def _autoclaw_checkin_headers(token):
    ts = str(int(time.time()))
    return {
        "Accept": "application/json", "User-Agent": AUTOCLAW_CHECKIN_UA,
        "X-Version": AUTOCLAW_CHECKIN_VERSION, "X-Tm": "mac",
        "X-Product": AUTOCLAW_PRODUCT, "X-Auth-Appid": AUTOCLAW_APP_ID,
        "X-Auth-TimeStamp": ts,
        "X-Auth-Sign": hashlib.md5(f"{AUTOCLAW_APP_ID}&{ts}&{AUTOCLAW_APP_KEY}".encode()).hexdigest(),
        "X-Lang": "zh-CN", "X-Channel": "official",
        "X-Request-ID": str(uuid.uuid4()), "x-trace-id": str(uuid.uuid4()),
        "Authorization": f"Bearer {token}",
    }


def _autoclaw_checkin_call(path, token, method="GET", body=None):
    """identity_gateway：主域名不通/5xx 就换备用域名；返回带 code 的 envelope。"""
    last = ""
    for host in AUTOCLAW_CHECKIN_HOSTS:
        try:
            code, _, data = core.http(f"{host}{path}", method=method,
                                 headers=_autoclaw_checkin_headers(token), body=body, timeout=15)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）") from e
            last = f"HTTP {e.code}"
            continue
        except Exception as e:
            raise RuntimeError(f"连签奖励接口没连上（{core.human_error(e, 'AutoClaw')}）") from e
        if code >= 500 or not isinstance(data, dict) or "code" not in data:
            last = f"HTTP {code}"
            continue
        return data
    raise RuntimeError(f"连签奖励接口没有响应（{last or '无响应'}）")


def _autoclaw_card_streak(card):
    return ((card.get("daily") or {}).get("streak") or {}).get("current_streak_days")


def _autoclaw_card_ledger(biz_date, amount):
    """把连签卡片「今天到账」补记进台账——不论谁领的（续杯领的、或使用者自己打开
    桌面端点的，都进同一笔账）。按 biz_date 防重，金额以服务端 claimed_amount 为准。"""
    if amount <= 0 or not biz_date:
        return
    gid = f"autoclaw-card-{biz_date}"
    if any(line.get("grant_id") == gid for line in core.LEDGER_LINES):
        return
    if core.LEDGER_FILE.exists():
        for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    core.LEDGER_LINES.append({
        "type": "grant", "service": "AutoClaw", "amount": amount, "unit": "分",
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "note": "AutoClaw 连签奖励（2.6 客户端每日签到卡片）",
    })
    core.log(f"[AutoClaw] 连签奖励入账 +{amount}（{biz_date}）")


def _collect_autoclaw_checkin(token):
    """领 AutoClaw 2.6 客户端的「连续签到卡片」（+300/天，连签 3/7 天有加成）——
    使用者 2026-12-08 说的「打开桌面端还能领的额外积分」就是这张卡片。接口纯服务端
    可调（Magpie 插件已实测），不用真的打开桌面端，续杯每天自己领。
    返回 (detail_suffix, state_hint)；卡片对本账号隐藏时返回 ("", None) 不占位。"""
    env = _autoclaw_checkin_call("/asset-operation/api/v1/checkin/card", token)
    if env.get("code") != 0:
        raise RuntimeError(f"连签卡片读不到（code={env.get('code')}，{env.get('msg') or '未知'}）")
    card = env.get("data") if isinstance(env.get("data"), dict) else {}
    if card.get("card_visible") is not True:
        return "", None                     # 实验组外：这个账号没有这张卡片，只算任务那套
    biz = str(card.get("biz_date") or "")

    def done_tail(c, amount):
        streak = _autoclaw_card_streak(c)
        _autoclaw_card_ledger(biz, amount)
        if streak:
            return f"｜连签奖励今日已领（+{amount}，连签 {streak} 天）"
        return f"｜连签奖励今日已领（+{amount}）" if amount else "｜连签奖励今日已领"

    if card.get("claim_status") == "claimed":
        return done_tail(card, int(card.get("claimed_amount") or 0)), "already"
    if card.get("claim_status") == "processing":
        return "｜连签奖励发放中（下一轮再查）", None
    res = _autoclaw_checkin_call("/asset-operation/api/v1/checkin/claim", token,
                                 method="POST", body={"client_request_id": str(uuid.uuid4())})
    code = res.get("code")
    if code == 650301:
        return "｜连签奖励今天不可领", None
    if code == 650304:                      # 官方客户端/上一轮已领过：再读一次拿金额
        again = _autoclaw_checkin_call("/asset-operation/api/v1/checkin/card", token)
        now = again.get("data") if isinstance(again.get("data"), dict) else {}
        return done_tail(now or card, int(now.get("claimed_amount") or 0)), "already"
    if code != 0:
        raise RuntimeError(f"连签奖励领取失败（code={code}，{res.get('msg') or '未知'}）")
    d = res.get("data") if isinstance(res.get("data"), dict) else {}
    amount = int(d.get("claimed_amount") or 0)
    result = d.get("result")
    if result == "partial_success":         # 部分到账：已发的记账，其余下轮幂等重试
        _autoclaw_card_ledger(biz, amount)
        return f"｜连签奖励部分到账 +{amount}（其余稍后自动补）", "claimed"
    if result != "success":
        raise RuntimeError(f"连签奖励领取失败（{result or '无结果'}）")
    items = [x for x in (d.get("items") or []) if isinstance(x, dict)]
    if items and all(x.get("replayed") for x in items):
        return done_tail(card, amount)
    streak = ((d.get("streak") or {}).get("current_streak_days")) or _autoclaw_card_streak(card)
    _autoclaw_card_ledger(biz, amount)
    tail = f"（连签 {streak} 天）" if streak else ""
    return f"｜连签奖励 +{amount}{tail}", "claimed"


def inventory_autoclaw():
    """盘查行：积分余额取 Magpie 报的同一个数，口径和它的卡片一致。"""
    try:
        rec = magpie.magpie_auth("autoclaw-cn")
    except RuntimeError as e:
        core.inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      quota_known=False, state_text="没登录", note=str(e))
        return
    try:
        bal = magpie.magpie_quota_window("autoclaw-cn", "积分余额")
    except Exception as e:
        bal = None
        core.log(f"[AutoClaw] Magpie 额度读不到：{e}")
    left = magpie.magpie_access_left(rec)
    if bal is None:
        core.inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      quota_known=False, note="余额读不到（Magpie 没给出积分余额）",
                      state_text="读不到")
        return
    amount = bal.get("balance")
    unit = bal.get("unit") or "积分"
    runs_out = bal.get("runsOutAt")
    expires, days = "接口未提供有效期", None
    if runs_out:
        try:
            when = datetime.fromisoformat(str(runs_out).replace("Z", "+00:00")).astimezone()
            expires, days = f"最低余额 {core._cn_date(f'{when:%Y-%m-%d %H:%M}')} 到期", \
                            (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    # 分母用 Magpie 的「本轮消耗」峰值：它是自上次入账以来的最高余额，
    # 和插件卡片上的「本轮消耗」是同一笔账；AutoClaw 本身没有月度总量。
    # 拿不到这个窗口时**不要**拿余额当分母（那会永远显示 100%），退回纯绝对值。
    peak = None
    try:
        win = magpie.magpie_quota_window("autoclaw-cn", "本轮消耗")
        v = (win or {}).get("limit")
        if isinstance(v, (int, float)) and v > 0:
            peak = int(v)
    except Exception:
        pass
    # 为什么：AutoClaw 拿不到 Magpie「本轮消耗」峰值时禁止用 max(peak, 余额) 兜底，否则 total=remaining 会变成假 100%，只能退回绝对值
    base = peak if (peak or 0) > 0 and amount is not None and amount <= peak else None
    cred_text = ("" if left is None else
                 (" · 凭据已过期，等 Magpie 刷新" if left <= 0 else f" · 凭据剩 {left:.0f} 小时"))
    if base and base > 0:
        core.inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      unit=unit, total=base, remaining=amount,
                      purchased=0, gifted=base, used=base - amount, basis=base,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"Magpie 同一账号 · 本轮峰值 {core._token_amount(base)} {unit}{cred_text}")
    else:
        core.inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      unit=unit, total=None, remaining=amount,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"Magpie 同一账号 · 余额 {core._token_amount(int(amount)) if amount else 0} {unit}{cred_text}")
    if amount is not None:
        core.LEDGER_LINES.append(core._balance_line("AutoClaw", credits=amount))


def collect_autoclaw():
    """AutoClaw 每日两笔：task-complete 的每日签到（+200），加 user-info 触发的
    登录活跃奖励（每日签到奖励 + 新用户 1~7 天，金额按活动流水实际到账）。"""
    try:
        rec = magpie.magpie_auth("autoclaw-cn")
        token = rec["access"]
    except RuntimeError as e:
        return {"name": "AutoClaw", "state": "error", "detail": str(e)}
    sign_detail, sign_state, sign_got = "", "already", 0
    try:
        tasks = autoclaw_api(AUTOCLAW_CN_HOST, "/autoclaw-proxy/proxy/autoclaw-task-list", token)
        items = tasks.get("data") or []
        task = next((t for t in items if isinstance(t, dict) and t.get("task_id") == "daily_signin"), None)
        if str((task or {}).get("status") or "") == "completed":
            core.log("[AutoClaw] 每日签到已签过")
        else:
            r = autoclaw_api(AUTOCLAW_CN_HOST, "/autoclaw-proxy/proxy/autoclaw-task-complete",
                             token, method="POST",
                             body={"task_id": "daily_signin", "source_id": AUTOCLAW_PRODUCT})
            data = r.get("data") or {}
            if not data.get("success") and not data.get("already_completed"):
                sign_detail = f"每日签到没成功（{str(r)[:40]}）"
                sign_state = "error"
            elif data.get("already_completed"):
                core.log("[AutoClaw] 每日签到已签过")
            else:
                sign_got = int(data.get("reward_points") or 0)
                streak = data.get("continuous_days")
                core.log(f"[AutoClaw] 每日签到成功 +{sign_got} 积分" + (f"，连续 {streak} 天" if streak else ""))
                sign_state = "claimed"
                core.LEDGER_LINES.append({
                    "type": "grant", "service": "AutoClaw", "amount": sign_got,
                    "unit": "分", "grant_id": f"autoclaw-{datetime.now():%Y-%m-%d}",
                    "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                })
    except _AutoClawEndpointGone as e:
        core.log(f"[AutoClaw] 旧签到列表接口已下线（{e}），跳过并继续其余领取链")
        sign_state = None
    except RuntimeError as e:
        return {"name": "AutoClaw", "state": "error", "detail": str(e)}
    except Exception as e:
        return {"name": "AutoClaw", "state": "error", "detail": core.human_error(e, "AutoClaw")}
    # 活跃奖励独立于签到：签到已签过也要触发（服务端幂等，重复调用不重复发放）
    try:
        active_detail, active_state = _collect_autoclaw_active(rec, token)
    except RuntimeError as e:
        return {"name": "AutoClaw", "state": "error", "detail": str(e)}
    except Exception as e:
        return {"name": "AutoClaw", "state": "error", "detail": core.human_error(e, "AutoClaw")}
    # 连签卡片是第三条链：失败只写进明细，不把已签到的这轮一起报成异常（一条链坏不连坐）
    card_detail, card_state = "", None
    try:
        card_detail, card_state = _collect_autoclaw_checkin(token)
    except RuntimeError as e:
        card_detail = f"｜连签奖励没领成（{e}）"
    except Exception as e:
        card_detail = f"｜连签奖励没领成（{core.human_error(e, 'AutoClaw')}）"
    if "claimed" in (sign_state, active_state, card_state):
        magpie._magpie_cache_clear()
    inventory_autoclaw()
    states = [s for s in (sign_state, active_state, card_state) if s is not None]
    if "error" in states:
        state = "error"
    elif "claimed" in states:
        state = "claimed"
    elif "already" in states:
        state = "already"
    else:
        state = "none"
    if sign_state == "claimed":
        sign_text = f"每日签到 +{sign_got}"
    elif sign_state == "error":
        sign_text = sign_detail or "每日签到失败"
    elif sign_state is None:
        sign_text = ""
    else:
        sign_text = "每日签到已签过"
    combined_detail = (sign_text + active_detail + card_detail).lstrip("｜")
    return {"name": "AutoClaw", "state": state, "detail": combined_detail or "今日无可用领取"}


register_provider(ProviderSpec(
    key="autoclaw",
    name="AutoClaw",
    inventory=inventory_autoclaw,
    collect=collect_autoclaw,
    collect_name="AutoClaw",
    family="AutoClaw",
    ledger_name="AutoClaw",
    balance_order=100,
    collect_order=50,
    inventory_order=40,
    skip_inventory_if_present=True,
    magpie_affinity=("autoclaw-cn",),
))
