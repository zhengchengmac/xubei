# -*- coding: utf-8 -*-
"""阶跃 StepCode 平台插件：活动批次额度领取 + 三层额度（Step Plan / 活动 / 按量）盘查。"""
from datetime import datetime, timezone
import json
import urllib.error

from .. import core
from ..registry import ProviderSpec, register_provider


STEPCODE_DIR = core.HOME / ".stepcode"
STEPCODE_DASH = "https://platform.stepfun.com/api/step.openapi.devcenter.Dashboard/"
STEPCODE_API = "https://api.stepfun.com"
STEPCODE_UA = "StepCode/1.0.3"


def _stepcode_login():
    try:
        login = json.loads((STEPCODE_DIR / "step-login.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"没找到 StepCode 的登录态（{e}）：打开一次 StepCode 登录即可") from e
    if not login.get("accessToken") or not login.get("refreshToken"):
        raise RuntimeError("StepCode 登录态不完整：打开一次 StepCode 重新登录")
    return login


def _stepcode_dashboard(name, login):
    """打一次平台 dashboard RPC（Oasis 会话头照 StepCode 客户端拼）。"""
    token = f'{login.get("accessToken")}...{login.get("refreshToken")}'
    headers = {
        "content-type": "application/json", "connect-protocol-version": "1",
        "Oasis-Token": token, "cookie": f"Oasis-Token={token}",
        "Oasis-appID": str(login.get("appId") or ""), "Oasis-Platform": "web",
        "Oasis-Webid": str(login.get("deviceId") or ""),
        "x-step-client": "stepcode-desktop", "x-step-client-version": "1.0.3",
        "User-Agent": STEPCODE_UA,
    }
    try:
        code, _, data = core.http(STEPCODE_DASH + name, method="POST", headers=headers, body={}, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("StepCode 网页会话过期：打开一次 StepCode 会自动刷新，之后就恢复") from e
        raise RuntimeError(f"StepCode {name} 返回 HTTP {e.code}") from e
    if not isinstance(data, dict) or data.get("status") not in (1, None):
        desc = (data or {}).get("desc") if isinstance(data, dict) else ""
        raise RuntimeError(f"StepCode {name} 未确认{('：' + str(desc)) if desc else ''}")
    return data


def _stepcode_grants(login):
    """活动额度账单：返回 (total, residual, grants[])，照 ListMyCreditGrants 原样。"""
    d = _stepcode_dashboard("ListMyCreditGrants", login)
    t = d.get("total") or {}
    try:
        total = float(t.get("credit_total") or 0)
        residual = float(t.get("credit_residual") or 0)
    except (TypeError, ValueError):
        total = residual = 0.0
    grants = [g for g in (d.get("grants") or []) if isinstance(g, dict)]
    return total, residual, grants


def _stepcode_expiry(v):
    try:
        ts = float(v)
    except (TypeError, ValueError):
        return None
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _fmt_credits(n):
    """大数额度写人话：200000000 → 2 亿。"""
    if n >= 1e8:
        return f"{n / 1e8:g} 亿"
    if n >= 1e4:
        return f"{n / 1e4:g} 万"
    return f"{n:g}"


def record_stepcode_grant(amount, series="", expires=""):
    """记 StepCode 活动额度领取。grant_id 带批次号+日期防重；单位是 credits（不是分），
    不混进「今日实领（分）」口径。"""
    if amount <= 0:
        return
    day = f"{datetime.now():%Y-%m-%d}"
    gid = f"stepcode-{series or day}-{day}"
    if core.LEDGER_FILE.exists():
        for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    if any(line.get("grant_id") == gid for line in core.LEDGER_LINES):
        return
    line = {"type": "grant", "service": "StepCode", "amount": amount, "unit": "credits",
            "grant_id": gid,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "note": "StepCode 活动额度（批次掉落）"}
    if expires:
        line["expires_at"] = expires
    core.LEDGER_LINES.append(line)
    core.log(f"[StepCode] 活动额度入账 +{_fmt_credits(amount)} credits")


def collect_stepcode():
    """StepCode 活动额度领取：GetCreditCampaigns 说 has_available_activity 才领一次。
    领没领到以账单为准（重读 ListMyCreditGrants 对比前后新出现的 grant）。"""
    try:
        login = _stepcode_login()
    except RuntimeError as e:
        return {"name": "StepCode", "state": "error", "detail": str(e)}
    try:
        camps = _stepcode_dashboard("GetCreditCampaigns", login)
    except RuntimeError as e:
        return {"name": "StepCode", "state": "error", "detail": str(e)}
    if not camps.get("has_available_activity"):
        # 没有可领批次：若名下还有活动额度就报余额，否则如实说等下一批
        detail = "活动额度没有可领的（等下一批掉落）"
        try:
            _, residual, _ = _stepcode_grants(login)
            if residual > 0:
                detail = f"活动额度没有可领的（剩 {_fmt_credits(residual)} credits，等下一批）"
        except RuntimeError:
            pass
        # idle 不是异常：活动批次「领完等下一批」是常态，菜单栏不该因此常驻
        return {"name": "StepCode", "state": "idle", "detail": detail}
    try:
        before_series = {str(g.get("series_code") or "") for g in _stepcode_grants(login)[2]}
    except RuntimeError:
        before_series = None
    try:
        r = _stepcode_dashboard("ClaimCreditCampaign", login)
    except RuntimeError as e:
        return {"name": "StepCode", "state": "error", "detail": f"活动额度没领成：{e}"}
    fresh, claimed, expires = [], 0, ""
    try:
        _, _, after = _stepcode_grants(login)
        if before_series is not None:
            fresh = [g for g in after if str(g.get("series_code") or "") not in before_series]
        if not fresh:
            grant = r.get("grant") if isinstance(r.get("grant"), dict) else {}
            if grant:
                fresh = [grant]
        for g in fresh:
            try:
                claimed += int(float(g.get("credit_total") or 0))
            except (TypeError, ValueError):
                pass
            when = _stepcode_expiry(g.get("expire_at"))
            if when:
                text = when.astimezone().isoformat()
                if not expires or text < expires:
                    expires = text
    except RuntimeError:
        pass
    if claimed <= 0:
        return {"name": "StepCode", "state": "error",
                "detail": "提交领取了，但账单里没看到新额度（可能刚被抢完），下一轮再看"}
    series = str((fresh[0] if fresh else {}).get("series_code") or "")
    record_stepcode_grant(claimed, series, expires)
    return {"name": "StepCode", "state": "claimed", "detail": f"领到活动额度 +{_fmt_credits(claimed)} credits"}


def inventory_stepcode():
    """盘查行：Step Plan 积分桶 > 活动额度 > 按量付费余额，三层哪层有数显示哪层。
    余额口径与 Magpie 卡片一致；活动额度单位 credits，按量余额单位元。"""
    try:
        login = _stepcode_login()
    except RuntimeError as e:
        core.inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      quota_known=False, state_text="没登录", note=str(e))
        return
    # 1) Step Plan（静态 API key 读，不依赖网页会话）
    plan_note, plan_row = "", None
    try:
        auth = json.loads((STEPCODE_DIR / "auth.json").read_text(encoding="utf-8")).get("step") or {}
        key = str(auth.get("access") or "")
        if key:
            code, _, usage = core.http(STEPCODE_API + "/step_plan/v1/usage", headers={
                "Authorization": f"Bearer {key}", "Accept": "application/json",
                "x-step-client": "stepcode-desktop", "User-Agent": STEPCODE_UA}, timeout=20)
            if isinstance(usage, dict):
                quota = usage.get("quota") or {}
                buckets = [b for b in (quota.get("credit_buckets") or []) if isinstance(b, dict)]
                if buckets:
                    total = left = 0.0
                    earliest = None
                    for b in buckets:
                        try:
                            bt = float(b.get("total") or 0)
                            bl = float(b.get("remaining") if b.get("remaining") is not None
                                       else bt * (1 - float(b.get("used_percent") or 0) / 100))
                        except (TypeError, ValueError):
                            continue
                        total += bt
                        left += max(0.0, min(bl, bt))
                        ms = b.get("expires_at_ms")
                        when = _stepcode_expiry(float(ms) / 1000) if ms else None
                        if when and bl > 0 and (earliest is None or when < earliest):
                            earliest = when
                    if total > 0:
                        plan_row = (total, left, earliest)
                if not plan_row:
                    plan = usage.get("plan") or {}
                    if plan.get("subscription") and quota.get("windows"):
                        plan_note = "Step Plan 订阅在，但没给积分桶"
    except (OSError, ValueError, RuntimeError):
        pass
    # 2) 活动额度 + 3) 按量余额
    residual, total_c, credits_ok = 0.0, 0.0, False
    expires, days = "接口未提供有效期", None
    try:
        total_c, residual, grants = _stepcode_grants(login)
        credits_ok = True
        best = None
        for g in grants:
            try:
                gleft = float(g.get("credit_residual") or 0)
            except (TypeError, ValueError):
                continue
            when = _stepcode_expiry(g.get("expire_at"))
            if gleft > 0 and when and (best is None or when < best):
                best = when
        if best and residual > 0:
            expires = f"最早 {core._cn_date(f'{best.astimezone():%Y-%m-%d %H:%M}')} 到期"
            days = (best - datetime.now(timezone.utc)).total_seconds() / 86400
    except RuntimeError:
        pass
    balance = None
    try:
        auth = json.loads((STEPCODE_DIR / "auth.json").read_text(encoding="utf-8")).get("step") or {}
        key = str(auth.get("access") or "")
        if key:
            code, _, acc = core.http(STEPCODE_API + "/v1/accounts", headers={
                "Authorization": f"Bearer {key}", "Accept": "application/json",
                "x-step-client": "stepcode-desktop", "User-Agent": STEPCODE_UA}, timeout=20)
            if isinstance(acc, dict) and isinstance(acc.get("balance"), (int, float)):
                balance = float(acc["balance"])
    except (OSError, ValueError, RuntimeError):
        balance = None
    bal_text = f"按量余额 ¥{balance:.2f}" if balance is not None else ""
    if plan_row:
        pt, pl, pwhen = plan_row
        if pwhen:
            expires = f"最早 {core._cn_date(f'{pwhen.astimezone():%Y-%m-%d %H:%M}')} 到期"
            days = (pwhen - datetime.now(timezone.utc)).total_seconds() / 86400
        core.inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="credits", total=pt, remaining=pl,
                      purchased=0, gifted=pt, used=pt - pl,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"Step Plan 积分 · 剩 {pl:g} / {pt:g} credits"
                           + (f" · 活动额度剩 {residual:g}" if credits_ok else "")
                           + (f" · {bal_text}" if bal_text else ""))
        core.LEDGER_LINES.append(core._balance_line("StepCode", credits=pl))
    elif credits_ok and residual > 0:
        core.inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="credits", total=total_c, remaining=residual,
                      purchased=0, gifted=total_c, used=total_c - residual,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"活动额度 · 剩 {residual:g} / {total_c:g} credits"
                           + (f" · {bal_text}" if bal_text else ""))
        core.LEDGER_LINES.append(core._balance_line("StepCode", credits=residual))
    elif balance is not None and balance > 0:
        core.inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="元", remaining=balance, quota_known=False,
                      note=f"按量付费余额 · Step Plan 无订阅、活动额度 0"
                           + ("" if credits_ok else "（活动额度读不到：打开一次 StepCode）"))
        core.LEDGER_LINES.append(core._balance_line("StepCode", credits=balance))
    elif credits_ok and balance is not None:
        core.inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="元", remaining=0.0, quota_known=False,
                      note="Step Plan 无订阅、活动额度 0、按量余额 ¥0（等下一批掉落）")
    else:
        core.inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      quota_known=False, state_text="读不到",
                      note="StepCode 额度读不到：打开一次 StepCode 让会话刷新")


register_provider(ProviderSpec(
    key="stepcode",
    name="StepCode",
    inventory=inventory_stepcode,
    collect=collect_stepcode,
    collect_name="StepCode",
    family="StepCode",
    balance_order=140,
    collect_order=90,
    inventory_order=80,
))
