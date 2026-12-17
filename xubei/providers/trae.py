# -*- coding: utf-8 -*-
"""Trae CN 平台插件：只读 Magpie 凭据，支持多账号签到与总余额盘查。"""
from datetime import datetime, timezone

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


TRAE_API = "https://api.trae.cn/trae/api/v2/ug/checkin_credits"
TRAE_USAGE_API = "https://api.trae.cn/trae/api/v2/pay/ide_user_ent_usage"


def _trae_label(rec):
    return str(rec.get("accountId") or "").strip() or "Trae"


def _trae_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = _trae_label(rec)
    acct = "" if primary else magpie.magpie_account_id(rec)
    return ("trae" if primary else f"trae-{acct}"), acct, (f"Trae CN（{label}）" if label else "Trae CN")


def _trae_api(rec, url, payload=None):
    headers = {"Authorization": f"Cloud-IDE-JWT {rec['access']}",
               "Content-Type": "application/json",
               "x-device-id": str(rec.get("deviceId") or "")}
    _, _, body = core.http(url, method="POST", headers=headers,
                      body={"req_source": 1} if payload is None else payload)
    if not isinstance(body, dict):
        raise RuntimeError("Trae 接口返回不是 JSON")
    return body.get("data", body) if "data" in body else body


def _trae_usage(rec):
    """账户总余额（含每月登录赠送、签到奖励等所有还在账上的分）。
    签到接口的 credits 只是「签到那一份额外」，不代表账户余额——
    2026-11-24 使用者反馈菜单显示 100、实际应该是四千左右，才找到这个接口。"""
    st = _trae_api(rec, TRAE_USAGE_API, {"require_usage": True, "req_source": 1})
    return st if isinstance(st, dict) else {}


def _trae_inventory(key, name, acct, rec, st, usage=None):
    extra = st.get("credits") or 0
    bal = (usage or {}).get("total_balance")
    summary = (usage or {}).get("usage_summary") or {}
    if isinstance(bal, (int, float)):
        core.inventory_add(key, name, "/Applications/Trae CN.app",
                      unit="分", total=summary.get("total_amount") or bal,
                      remaining=bal, used=summary.get("consumed_amount"),
                      quota_known=False, expires="接口未提供有效期",
                      note=f"账户总余额（含每月赠送和签到那份额外 {extra} 分）")
        # combined=true = 合计口径：App 只跟同口径快照比日均，别拿旧的「签到那份额外」
        # 当起点，否则 100 → 4068 会被算成"余额变多"，日均那行永远出不来
        line = core._balance_line("Trae", credits=bal, combined=True)
        if acct:
            line["account"], line["account_name"] = acct, _trae_label(rec)
        core.LEDGER_LINES.append(line)
        return
    # 总额度接口失败：这一轮只报签到那份，不写余额快照，免得把台账口径搅乱
    core.inventory_add(key, name, "/Applications/Trae CN.app",
                  unit="分", total=extra, remaining=extra, purchased=0,
                  gifted=extra, used=0, quota_known=False,
                  expires="接口未提供有效期",
                  note=f"只读到签到那份额外 {st.get('extra_credits', 0)}，总额度接口没返回")


def _inventory_trae_one(rec, primary=True):
    """一个账号的盘查行：只读余额，不签到。"""
    key, acct, name = _trae_ids(rec, primary)
    try:
        st = _trae_api(rec, f"{TRAE_API}/status")
    except RuntimeError as e:
        core.inventory_add(key, name, "/Applications/Trae CN.app", note=f"读不到（{e}）")
        return
    usage = {}
    try:
        usage = _trae_usage(rec)
    except Exception as e:
        core.log(f"[Trae] 总余额接口读不到（签到接口正常）: {e}")
    _trae_inventory(key, name, acct, rec, st, usage)


def inventory_trae():
    """给菜单栏实时刷新用：Magpie 里每个 Trae 账号各一行，只读余额，不签到。"""
    try:
        recs = magpie.magpie_auth_all("trae-cn")
    except RuntimeError as e:
        core.inventory_add("trae", "Trae CN", "/Applications/Trae CN.app", note=f"读不到（{e}）")
        return
    for i, rec in enumerate(recs):
        _inventory_trae_one(rec, primary=(i == 0))


def _collect_trae_one(rec, primary=True):
    """一个账号的每日签到，返回 {name, state, detail}。"""
    label = _trae_label(rec)
    key, acct, name = _trae_ids(rec, primary)
    try:
        st = _trae_api(rec, f"{TRAE_API}/status")
    except RuntimeError as e:
        core.inventory_add(key, name, "/Applications/Trae CN.app", note=f"网络错误({e})")
        return {"name": label, "state": "error", "detail": f"网络错误({e})"}
    usage = {}
    try:
        usage = _trae_usage(rec)
    except Exception as e:
        core.log(f"[Trae] 总余额接口读不到（签到接口正常）: {e}")
    _trae_inventory(key, name, acct, rec, st, usage)   # 快照在盘查函数里记
    before = st.get("credits") or 0

    if st.get("checked_in"):
        core.log(f"[Trae] {label} 今日已签到，积分 {st.get('credits')}")
        return {"name": label, "state": "already", "detail": f"今日已签到（{st.get('credits')} 分）"}
    if not st.get("enable"):
        if st.get("code") == 1001:
            return {"name": label, "state": "error", "detail": "登录已过期，等 Magpie 刷新或重登"}
        return {"name": label, "state": "none", "detail": "签到不可用"}
    try:
        claim = _trae_api(rec, f"{TRAE_API}/claim")
    except Exception as e:
        return {"name": label, "state": "error", "detail": f"领取失败({e})"}
    if claim.get("code") != 0:
        return {"name": label, "state": "error",
                "detail": f"领取失败：{claim.get('message') or str(claim)[:100]}"}
    try:
        st2 = _trae_api(rec, f"{TRAE_API}/status")
        try:
            usage2 = _trae_usage(rec)
        except Exception:
            usage2 = {}
        _trae_inventory(key, name, acct, rec, st2, usage2)   # 领完重读，快照在盘查函数里记新值
        after = st2.get("credits")
    except Exception:
        after = "?"
    # Trae 签到接口不给到期时间：只记"领过多少分"，不写 expires_at，就不会进到期看板。
    # 发放额先从 claim 返回里找，找不到用签到接口返回的当日奖励，最后才用余额差兜底。
    # status.credits 是"签到那份额外"，不是账户总余额；2026-11-25 实测领前领后都是 100，
    # 只看差值会错误记成 0。
    cd = claim.get("data") if isinstance(claim.get("data"), dict) else {}
    got = 0
    for v in (claim.get("amount"), claim.get("credits"), cd.get("amount"),
              after, before, (after - before) if isinstance(after, (int, float)) else None):
        try:
            n = float(v) if v is not None else 0
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            got = int(n)
            break
    gid = f"trae-checkin-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}"
    line = {"type": "grant", "service": "Trae", "grant_id": gid, "amount": got,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"}
    if acct:
        line["account"], line["account_name"] = acct, label
    core.LEDGER_LINES.append(line)
    core.log(f"[Trae] {label} 签到成功，积分 {after}（本轮记 {got} 分进台账）")
    return {"name": label, "state": "claimed",
            "detail": f"签到成功（+{got} 分，余额 {after}）" if got else f"签到成功（余额 {after}）"}


def collect_trae():
    """Magpie 里每个 Trae 账号各签一次，汇总成一条 {name, state, detail}。"""
    try:
        recs = magpie.magpie_auth_all("trae-cn")
    except RuntimeError as e:
        return {"name": "Trae", "state": "error", "detail": str(e)}
    return magpie._merge_account_items("Trae", [_collect_trae_one(rec, primary=(i == 0))
                                         for i, rec in enumerate(recs)])


def _trae_error_fallback(say):
    core.inventory_add("trae", "Trae CN", "/Applications/Trae CN.app",
                       note=f"余额读不到（{say}）", state_text=core.short_state(say))


register_provider(ProviderSpec(
    key="trae",
    name="Trae CN",
    inventory=inventory_trae,
    collect=collect_trae,
    collect_name="Trae",
    family="Trae",
    ledger_name="Trae",
    multi_account=True,
    balance_order=20,
    collect_order=20,
    run_inventory_in_main=False,
    collect_error_fallback=_trae_error_fallback,
    magpie_affinity=("trae-cn",),
))
