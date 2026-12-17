# -*- coding: utf-8 -*-
"""LobsterAI（有道龙虾）平台插件：只读 Magpie 凭据，slot → context → check_in 签到与多账号盘查。"""
from datetime import datetime, timedelta, timezone
import json
import re
import urllib.error
import urllib.parse
import uuid

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


LOBSTERAI_SERVER_BASE = "https://lobsterai-server.youdao.com"
LOBSTERAI_APP = "/Applications/LobsterAI.app"   # 本机装的龙虾桌面端，借它的图标
LOBSTERAI_KEYFROM = "magpie"
LOBSTERAI_CLIENT_VERSION = "2026.11.16"
LOBSTERAI_CLIENT_CAPABILITIES = (
    "virtual-models-v1,kimi-k3-agentic-v1,thinking-level-control-v1,"
    "upstream-error-details-v1,context-window-selection-v1"
)


def _lobsterai_request(rec, path, method="GET", body=None):
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {rec['access']}",
        "X-LobsterAI-Client-Version": LOBSTERAI_CLIENT_VERSION,
        "X-LobsterAI-Client-Capabilities": LOBSTERAI_CLIENT_CAPABILITIES,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    if rec.get("enterpriseId"):
        headers["X-LobsterAI-Account-Mode"] = "enterprise"
        headers["X-LobsterAI-Enterprise-Id"] = str(rec["enterpriseId"])
    try:
        _, _, resp = core.http(f"{LOBSTERAI_SERVER_BASE}{path}", method=method,
                          headers=headers, body=body, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("LobsterAI 登录已过期，等 Magpie 刷新或重登") from e
        raw = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        raise RuntimeError(f"LobsterAI 接口返回 HTTP {e.code}") from e
    if not isinstance(resp, dict):
        raise RuntimeError("LobsterAI 接口返回不是 JSON")
    return resp


def record_lobsterai_grant(amount, rec=None, primary=True):
    """记今天这个账号的 LobsterAI 签到到账。grant_id 带日期和账号，同一天同一账号只记一条。"""
    try:
        val = float(amount or 0)
    except (TypeError, ValueError):
        return
    if val <= 0:
        return
    amt = int(val) if val.is_integer() else val
    acct = "" if (primary or rec is None) else magpie.magpie_account_id(rec)
    gid = f"lobsterai-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}"
    if core.LEDGER_FILE.exists():
        for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    if any(line.get("grant_id") == gid for line in core.LEDGER_LINES):
        return
    line = {"type": "grant", "service": "LobsterAI", "amount": amt, "unit": "分",
            "grant_id": gid,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "note": "LobsterAI 每日签到"}
    if acct:
        line["account"], line["account_name"] = acct, magpie.magpie_account_label(rec)
    core.LEDGER_LINES.append(line)
    core.log(f"[LobsterAI] 签到入账 +{amt} 分" + (f"（{line['account_name']}）" if acct else ""))


def _collect_lobsterai_one(rec, primary=True):
    """一个账号的 LobsterAI 每日签到（只读 Magpie 凭据，走官方客户端活动 slot → context → check_in）。"""
    label = magpie.magpie_account_label(rec) or "LobsterAI"

    def _load_context(act_code, rev):
        q = urllib.parse.urlencode({"keyfrom": LOBSTERAI_KEYFROM, "configRevision": rev})
        resp = _lobsterai_request(
            rec, f"/api/client-activities/{urllib.parse.quote(act_code, safe='')}/context?{q}"
        )
        code = resp.get("code")
        if code == 51102:
            raise RuntimeError("LobsterAI 登录已过期，等 Magpie 刷新或重登")
        if code != 0:
            raise RuntimeError(f"签到上下文读不到（code={code}）")
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    def _already_result(ctx_data):
        st = ctx_data.get("state") if isinstance(ctx_data.get("state"), dict) else {}
        credit = st.get("claimedCredits") or st.get("rewardCredits") or 0
        streak = st.get("claimedDays")
        record_lobsterai_grant(credit, rec, primary)
        bits = []
        try:
            cval = float(credit)
            if cval > 0:
                bits.append(f"+{cval:g} 分")
        except (TypeError, ValueError):
            pass
        if streak:
            bits.append(f"连签 {streak} 天")
        tail = f"（{'，'.join(bits)}）" if bits else ""
        return {"name": label, "state": "already", "detail": f"今日已签到{tail}"}

    try:
        slot_q = urllib.parse.urlencode({
            "keyfrom": LOBSTERAI_KEYFROM,
            "placement": "desktop_sidebar",
            "clientVersion": LOBSTERAI_CLIENT_VERSION,
            "containerApiVersion": 2,
            "platform": "darwin",
        })
        slot_resp = _lobsterai_request(rec, f"/api/client-activities/slot?{slot_q}")
        if slot_resp.get("code") == 51102:
            return {"name": label, "state": "error", "detail": "LobsterAI 登录已过期，等 Magpie 刷新或重登"}
        if slot_resp.get("code") != 0:
            return {"name": label, "state": "error",
                    "detail": f"签到入口读不到（code={slot_resp.get('code')}）"}
        slot_data = slot_resp.get("data") if isinstance(slot_resp.get("data"), dict) else {}
        activity = slot_data.get("activity") if isinstance(slot_data.get("activity"), dict) else None
        act_type = str((activity or {}).get("activityType") or "")
        if (slot_data.get("slotState") != "available" or not activity
                or (act_type and act_type != "daily_check_in")):
            return {"name": label, "state": "idle", "detail": "今天没有可领取的签到活动"}
        act_code = str(activity.get("activityCode") or "").strip()
        if not act_code:
            return {"name": label, "state": "idle", "detail": "今天没有可领取的签到活动"}
        revision = int(activity.get("configRevision") or 0)
        ctx = _load_context(act_code, revision)
        lifecycle = str(ctx.get("lifecycleState") or "")
        if lifecycle and lifecycle != "active":
            return {"name": label, "state": "idle", "detail": "签到活动不在进行中"}
        if ctx.get("loginRequired") and ctx.get("authenticated") is False:
            return {"name": label, "state": "error", "detail": "LobsterAI 登录已过期，等 Magpie 刷新或重登"}
        st = ctx.get("state") if isinstance(ctx.get("state"), dict) else {}
        if st.get("claimedToday") or st.get("completed"):
            return _already_result(ctx)

        cur_rev = int(ctx.get("configRevision") or revision)
        for attempt in (1, 2):
            res = _lobsterai_request(
                rec,
                f"/api/client-activities/{urllib.parse.quote(act_code, safe='')}/actions/check_in?keyfrom={LOBSTERAI_KEYFROM}",
                method="POST",
                body={"configRevision": cur_rev, "idempotencyKey": str(uuid.uuid4()), "payload": {}},
            )
            code = res.get("code")
            if code == 0:
                d = res.get("data") if isinstance(res.get("data"), dict) else {}
                result = d.get("result") if isinstance(d.get("result"), dict) else {}
                new_ctx = d.get("context") if isinstance(d.get("context"), dict) else {}
                new_st = new_ctx.get("state") if isinstance(new_ctx.get("state"), dict) else st
                credit = result.get("creditsGranted") or new_st.get("claimedCredits") or 0
                streak = result.get("claimedDays") or new_st.get("claimedDays")
                record_lobsterai_grant(credit, rec, primary)
                magpie._magpie_cache_clear()
                bits = []
                try:
                    cval = float(credit)
                    if cval > 0:
                        bits.append(f"+{cval:g} 分")
                except (TypeError, ValueError):
                    pass
                if streak:
                    bits.append(f"连签 {streak} 天")
                tail = f"（{'，'.join(bits)}）" if bits else ""
                return {"name": label, "state": "claimed", "detail": f"签到成功{tail}"}
            if code == 51104:
                ctx2 = _load_context(act_code, cur_rev)
                return _already_result(ctx2)
            if code == 51106 and attempt == 1:
                ctx = _load_context(act_code, cur_rev)
                st = ctx.get("state") if isinstance(ctx.get("state"), dict) else {}
                if st.get("claimedToday") or st.get("completed"):
                    return _already_result(ctx)
                cur_rev = int(ctx.get("configRevision") or cur_rev)
                continue
            if code == 51101:
                return {"name": label, "state": "idle", "detail": "签到活动不在进行中"}
            if code == 51102:
                return {"name": label, "state": "error", "detail": "LobsterAI 登录已过期，等 Magpie 刷新或重登"}
            msg = str(res.get("message") or res.get("msg") or "")[:60]
            return {"name": label, "state": "error",
                    "detail": f"签到失败（code={code}{('：' + msg) if msg else ''}）"}
        return {"name": label, "state": "error", "detail": "签到版本冲突，下一轮自动重试"}
    except RuntimeError as e:
        return {"name": label, "state": "error", "detail": str(e)}


def collect_lobsterai():
    """Magpie 里每个 LobsterAI 账号各签一次，汇总成一条 {name, state, detail}。"""
    try:
        recs = magpie.magpie_auth_all("lobsterai")
    except RuntimeError as e:
        return {"name": "LobsterAI", "state": "error", "detail": str(e)}
    return magpie._merge_account_items("LobsterAI", [_collect_lobsterai_one(rec, primary=(i == 0))
                                              for i, rec in enumerate(recs)])


def _lobsterai_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = magpie.magpie_account_label(rec)
    acct = "" if primary else magpie.magpie_account_id(rec)
    return ("lobsterai" if primary else f"lobsterai-{acct}"), acct, (f"LobsterAI（{label}）" if label else "LobsterAI")


def _inventory_lobsterai_one(rec, entry, primary=True):
    """一个账号的额度行：entry 是 Magpie /v1/magpie/quotas 里这个账号那条，口径与 Magpie 卡片一致。"""
    key, acct, name = _lobsterai_ids(rec, primary)
    if not entry:
        core.inventory_add(key, name, LOBSTERAI_APP, quota_known=False,
                      note="读不到（Magpie 没给出这个账号的额度）", state_text="读不到")
        return
    windows = [w for w in (entry.get("windows") or []) if isinstance(w, dict)]
    bal_text = str(entry.get("balance") or "")
    m = re.search(r"([\d,.]+)", bal_text)
    remaining = float(m.group(1).replace(",", "")) if m else None
    if remaining is None and windows:
        vals = []
        for w in windows:
            if isinstance(w.get("balance"), (int, float)):
                vals.append(float(w["balance"]))
            elif isinstance(w.get("limit"), (int, float)) and isinstance(w.get("amount"), (int, float)):
                vals.append(max(0.0, float(w["limit"]) - float(w["amount"])))
        if vals:
            remaining = sum(vals)
    # 只有接口给出真实 limit 与 amount 时才写分母，绝不把 remaining 当 total 编出假 100%
    total, used = None, None
    limit_wins = [w for w in windows if isinstance(w.get("limit"), (int, float))
                  and w["limit"] > 0 and isinstance(w.get("amount"), (int, float))]
    if limit_wins and len(limit_wins) == len(windows):
        total = sum(float(w["limit"]) for w in limit_wins)
        used = sum(float(w["amount"]) for w in limit_wins)
        if remaining is None:
            remaining = max(0.0, total - used)
    best_pos, best_any = None, None
    for w in windows:
        raw_exp = w.get("resetsAt") or w.get("runsOutAt")
        if not raw_exp:
            continue
        try:
            s = str(raw_exp).strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
                when = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=core.CST) + timedelta(days=1)
            else:
                when = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=core.CST)
        except (ValueError, TypeError):
            continue
        if best_any is None or when < best_any:
            best_any = when
        w_rem = w.get("balance")
        if w_rem is None and isinstance(w.get("limit"), (int, float)) and isinstance(w.get("amount"), (int, float)):
            w_rem = float(w["limit"]) - float(w["amount"])
        if w_rem is None or (isinstance(w_rem, (int, float)) and w_rem > 0):
            if best_pos is None or when < best_pos:
                best_pos = when
    exp_dt = best_pos or best_any
    expires, days = "接口未提供有效期", None
    if exp_dt is not None:
        local_exp = exp_dt.astimezone()
        expires = f"最早 {core._cn_date(f'{local_exp:%Y-%m-%d %H:%M}')} 到期"
        days = (exp_dt - datetime.now(timezone.utc)).total_seconds() / 86400
    bits = ["Magpie 同一账号"]
    for w in windows:
        wname = str(w.get("name") or "").strip()
        wdisp = str(w.get("display") or "").strip()
        if wname and wdisp:
            bits.append(f"{wname} {wdisp}")
        elif wdisp:
            bits.append(wdisp)
    if remaining is not None:
        core.inventory_add(key, name, LOBSTERAI_APP,
                      unit="分", total=total, remaining=remaining,
                      purchased=0 if total is not None else None,
                      gifted=total, used=used,
                      quota_known=False, expires=expires, expires_days=days,
                      note=" · ".join(bits))
        line = core._balance_line("LobsterAI", credits=remaining)
        if acct:
            line["account"], line["account_name"] = acct, magpie.magpie_account_label(rec)
        core.LEDGER_LINES.append(line)
    else:
        core.inventory_add(key, name, LOBSTERAI_APP,
                      quota_known=False, state_text="读不到",
                      note="Magpie 没给出 LobsterAI 余额 · " + " · ".join(bits))


def inventory_lobsterai():
    """LobsterAI 额度：Magpie 里每个账号一行，口径与 Magpie 卡片一致。"""
    try:
        recs = magpie.magpie_auth_all("lobsterai")
    except RuntimeError as e:
        core.inventory_add("lobsterai", "LobsterAI", LOBSTERAI_APP,
                      quota_known=False, note=str(e), state_text="没登录")
        return
    try:
        entries = magpie.magpie_providers("lobsterai")
    except Exception as e:
        for i, rec in enumerate(recs):
            key, _, name = _lobsterai_ids(rec, i == 0)
            core.inventory_add(key, name, LOBSTERAI_APP, quota_known=False,
                          note=f"读不到（Magpie 没在运行：{e}）"[:120], state_text="Magpie 没开")
        return
    for i, rec in enumerate(recs):
        label = magpie.magpie_account_label(rec)
        entry = next((it for it in entries if str(it.get("user") or "") == label), None)
        _inventory_lobsterai_one(rec, entry, primary=(i == 0))


register_provider(ProviderSpec(
    key="lobsterai",
    name="LobsterAI",
    inventory=inventory_lobsterai,
    collect=collect_lobsterai,
    collect_name="LobsterAI",
    family="LobsterAI",
    ledger_name="LobsterAI",
    multi_account=True,
    balance_order=160,
    collect_order=100,
    inventory_order=100,
    magpie_affinity=("lobsterai",),
))
