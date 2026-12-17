# -*- coding: utf-8 -*-
"""商汤小浣熊平台插件：只读 Magpie 凭据，setting_info 触发签到 + 收入账单核对与多账号盘查。"""
from datetime import datetime, timedelta, timezone
import json
import urllib.error
import urllib.parse

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


RACCOON_BASE = "https://www.xiaohuanxiong.com"
RACCOON_CLIENT_HEADERS = {"X-Client-Platform": "desktop-mac", "X-Client-Version": "v1.0.0",
                          "X-Raccoon-Language": "zh"}


def _raccoon_get(path, token):
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}",
               **RACCOON_CLIENT_HEADERS}
    try:
        code, _, data = core.http(RACCOON_BASE + path, headers=headers, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("小浣熊登录已过期，等 Magpie 刷新（或重新登录一次）") from e
        raise RuntimeError(f"小浣熊接口返回 HTTP {e.code}") from e
    if not isinstance(data, dict):
        raise RuntimeError("小浣熊接口返回不是 JSON")
    if data.get("code") not in (0, None):
        raise RuntimeError(f"小浣熊接口回 code={data.get('code')}（{data.get('message') or data.get('msg') or ''}）")
    return data.get("data") if isinstance(data.get("data"), dict) else data


def _raccoon_income_bills(token):
    """收入账单：客户端读的 /points/v2/bills（v1 对 oauth 登录一律 403），翻页取全。"""
    items, cursor, seen = [], "", set()
    for _ in range(5):
        q = "?type=income&paging.limit=100" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        d = _raccoon_get("/api/web/points/v2/bills" + q, token)
        page = d.get("items")
        if not isinstance(page, list):
            raise RuntimeError("小浣熊积分账单没有 items")
        items.extend(x for x in page if isinstance(x, dict))
        cursor = str(d.get("next_cursor") or "")
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    return items


def _raccoon_today_grant(bills):
    """今天（北京日）签到类入账合计：daily_grant / reward_grant（或空 biz_type）的正积分。"""
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    total = 0
    for it in bills:
        if not str(it.get("created_at") or "").startswith(today):
            continue
        if str(it.get("biz_type") or "") not in ("", "daily_grant", "reward_grant"):
            continue
        pts = int(it.get("points") or 0)
        if pts > 0:
            total += pts
    return total


def _raccoon_label(rec):
    """行名用打码手机号（Magpie 存的是 cardName/phone）；没有就退回账号 id。"""
    return str(rec.get("cardName") or rec.get("phone") or magpie.magpie_account_label(rec) or "")[:24]


def _raccoon_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = _raccoon_label(rec)
    acct = "" if primary else magpie.magpie_account_id(rec)
    return ("raccoon" if primary else f"raccoon-{acct}"), acct, (f"商汤小浣熊（{label}）" if label else "商汤小浣熊")


def record_raccoon_grant(amount, rec=None, primary=True):
    """记今天这个账号的小浣熊签到到账。grant_id 带日期和账号，同一天同一账号只记一条；金额以账单为准。"""
    day = f"{datetime.now():%Y-%m-%d}"
    acct = "" if (primary or rec is None) else magpie.magpie_account_id(rec)
    gid = f"raccoon-{acct + '-' if acct else ''}{day}"
    if amount <= 0:
        return
    if core.LEDGER_FILE.exists():
        for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    if any(line.get("grant_id") == gid for line in core.LEDGER_LINES):
        return
    line = {
        "type": "grant", "service": "Raccoon", "amount": amount, "unit": "分",
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "note": "商汤小浣熊每日签到（setting_info 触发，收入账单核对）",
    }
    if acct:
        line["account"], line["account_name"] = acct, _raccoon_label(rec)
    core.LEDGER_LINES.append(line)
    core.log(f"[Raccoon] 签到入账 +{amount}" + (f"（{line['account_name']}）" if acct else ""))


def _collect_raccoon_one(rec, primary=True):
    """一个账号的每日签到（+300/天）。先读账单：今天已有 daily_grant 就只记账；
    没有才调一次 setting_info（官方客户端打开同款调用）触发发放，并识别 daily_point_claim
    （2026-12-09 起部分/全部账号改为需过阿里云人机验证码手动领取，plugins#2211）。"""
    label = _raccoon_label(rec) or "商汤小浣熊"
    token = str(rec.get("access") or "")
    if not token:
        return {"name": label, "state": "error", "detail": "Magpie 里没有商汤小浣熊的登录，先在 Magpie 里登录一次"}
    try:
        before = _raccoon_today_grant(_raccoon_income_bills(token))
        if before > 0:
            record_raccoon_grant(before, rec, primary)
            return {"name": label, "state": "already", "detail": f"今日已签到（+{before}）"}
        info = _raccoon_get("/api/web/office/v3/setting_info", token)
        after = _raccoon_today_grant(_raccoon_income_bills(token))
        if after > 0:
            record_raccoon_grant(after, rec, primary)
            return {"name": label, "state": "claimed", "detail": f"签到 +{after}"}
        dpc = info.get("daily_point_claim") if isinstance(info, dict) else None
        if isinstance(dpc, dict) and dpc.get("enabled") is True:
            st = str(dpc.get("status") or "")
            if st == "claimed":
                return {"name": label, "state": "already", "detail": "今日每日积分已领取"}
            if st == "claimable":
                return {"name": label, "state": "none", "detail": "今日每日积分需过阿里云验证码（https://www.xiaohuanxiong.com/work）"}
        return {"name": label, "state": "none", "detail": "今日每日积分未入账（下一轮再查）"}
    except RuntimeError as e:
        return {"name": label, "state": "error", "detail": str(e)}


def collect_raccoon():
    """Magpie 里每个小浣熊账号各签一次，汇总成一条 {name, state, detail}。"""
    try:
        recs = magpie.magpie_auth_all("raccoon")
    except RuntimeError as e:
        return {"name": "商汤小浣熊", "state": "error", "detail": str(e)}
    return magpie._merge_account_items("商汤小浣熊", [_collect_raccoon_one(rec, primary=(i == 0))
                                               for i, rec in enumerate(recs)])


def _inventory_raccoon_one(rec, entry, primary=True):
    """一个账号的盘查行：额度取 Magpie 报的同一份（Credits 窗口是主口径，Daily pool 只是明细）。
    窗口口径与 Magpie 插件卡片一致：amount=已用、limit=总量。"""
    key, acct, name = _raccoon_ids(rec, primary)
    if not entry:
        core.inventory_add(key, name, "/Applications/商汤小浣熊.app",
                      quota_known=False, note="读不到（Magpie 没给出这个账号的额度）", state_text="读不到")
        return
    windows = [w for w in (entry.get("windows") or []) if isinstance(w, dict)]
    credits = next((w for w in windows if w.get("name") == "Credits"), None)
    daily = next((w for w in windows if w.get("name") == "Daily pool"), None)
    if credits is None:
        core.inventory_add(key, name, "/Applications/商汤小浣熊.app",
                      quota_known=False, note="Magpie 没给出 Credits 余额", state_text="读不到")
        return
    amount, limit = credits.get("amount"), credits.get("limit")
    remain = (limit - amount) if isinstance(limit, (int, float)) and isinstance(amount, (int, float)) else None
    expires, days = "接口未提供有效期", None
    if credits.get("runsOutAt"):
        try:
            when = datetime.fromisoformat(str(credits["runsOutAt"]).replace("Z", "+00:00")).astimezone()
            expires = f"最早 {core._cn_date(f'{when:%Y-%m-%d %H:%M}')} 到期"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    pool = ""
    if daily is not None:
        da, dl = daily.get("amount"), daily.get("limit")
        if isinstance(da, (int, float)) and isinstance(dl, (int, float)):
            pool = f" · 每日池 {da:g}/{dl:g}"
    core.inventory_add(key, name, "/Applications/商汤小浣熊.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=amount,
                  quota_known=False, expires=expires, expires_days=days,
                  note=f"Magpie 同一账号 · 已用 {amount or 0} / {limit or '?'} credits{pool}")
    if remain is not None:
        line = core._balance_line("Raccoon", credits=remain)
        if acct:
            line["account"], line["account_name"] = acct, _raccoon_label(rec)
        core.LEDGER_LINES.append(line)


def inventory_raccoon():
    """盘查行：Magpie 里每个小浣熊账号一行。"""
    try:
        recs = magpie.magpie_auth_all("raccoon")
    except RuntimeError as e:
        core.inventory_add("raccoon", "商汤小浣熊", "/Applications/商汤小浣熊.app",
                      quota_known=False, note=str(e), state_text="没登录")
        return
    try:
        entries = magpie.magpie_providers("raccoon")
    except Exception as e:
        for i, rec in enumerate(recs):
            key, _, name = _raccoon_ids(rec, i == 0)
            core.inventory_add(key, name, "/Applications/商汤小浣熊.app", quota_known=False,
                          note=f"读不到（Magpie 没在运行：{e}）"[:120], state_text="Magpie 没开")
        return
    for i, rec in enumerate(recs):
        acct_id = str(rec.get("accountId") or "")
        entry = next((it for it in entries if str(it.get("user") or "") == acct_id), None)
        _inventory_raccoon_one(rec, entry, primary=(i == 0))


register_provider(ProviderSpec(
    key="raccoon",
    name="商汤小浣熊",
    inventory=inventory_raccoon,
    collect=collect_raccoon,
    collect_name="商汤小浣熊",
    family="Raccoon",
    ledger_name="Raccoon",
    multi_account=True,
    balance_order=130,
    collect_order=80,
    inventory_order=70,
))
