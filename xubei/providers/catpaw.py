# -*- coding: utf-8 -*-
"""妙手（CatPaw）平台插件：只读 Magpie 凭据（多账号额度盘查，无签到）。"""
from datetime import datetime, timedelta, timezone
import re

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


CATPAW_APP_PATH = "/Applications/CatPaw.app"
CATPAW_ICON_PNG = core.BASE_DIR / "图标资源" / "catpaw.png"


def _catpaw_icon():
    if CATPAW_ICON_PNG.exists():
        return str(CATPAW_ICON_PNG)
    return CATPAW_APP_PATH


def _catpaw_label(rec):
    return str(rec.get("name") or rec.get("accountId") or rec.get("uid") or "").strip()


def _catpaw_ids(rec, primary):
    label = _catpaw_label(rec)
    acct = "" if primary else magpie.magpie_account_id(rec)
    return ("catpaw" if primary else f"catpaw-{acct}"), acct, (f"妙手（{label}）" if label else "妙手")


def _extract_number(text):
    if text is None or isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text)
    m = re.search(r"(?<![A-Za-z0-9.])(\d[\d,]*(?:\.\d+)?)\s*(?:credits?\b|分|积分)", s, re.I)
    if not m:
        m = re.search(r"(?<![A-Za-z0-9.])(\d[\d,]*(?:\.\d+)?)", s)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _parse_iso_time(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=core.CST) + timedelta(days=1)
        when = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=core.CST)
        return when
    except (ValueError, TypeError):
        return None


def _extract_remaining(entry, windows):
    rem = _extract_number(entry.get("balance"))
    if rem is not None:
        return rem
    # CatPaw 卡片无顶层 balance，可用积分写在 windows[*]["display"]（如 "1200.00 credit"）
    preferred = [
        w for w in windows
        if any(k in str(w.get("name") or "").lower() for k in ("可用", "积分", "credit"))
    ]
    for w in preferred + windows:
        val = _extract_number(w.get("display"))
        if val is not None:
            return val
    return None


def _inventory_catpaw_one(rec, entry, primary=True):
    """一个账号的妙手额度行：直接对齐 Magpie /v1/magpie/quotas 卡片口径。"""
    key, acct, name = _catpaw_ids(rec, primary)
    icon = _catpaw_icon()
    if not entry:
        core.inventory_add(
            key, name, icon, quota_known=False,
            note="读不到（Magpie 没给出这个账号的额度）", state_text="读不到",
        )
        return
    windows = [w for w in (entry.get("windows") or []) if isinstance(w, dict)]
    remaining = _extract_remaining(entry, windows)
    total, used = None, None
    limit_wins = [
        w for w in windows
        if isinstance(w.get("limit"), (int, float)) and w["limit"] > 0
        and isinstance(w.get("amount"), (int, float))
    ]
    if limit_wins and len(limit_wins) == len(windows):
        total = sum(float(w["limit"]) for w in limit_wins)
        used = sum(float(w["amount"]) for w in limit_wins)
        if remaining is None:
            remaining = max(0.0, total - used)

    now_utc = datetime.now(timezone.utc)
    parsed_windows = []
    for w in windows:
        if w.get("runsOutAt"):
            when = _parse_iso_time(w.get("runsOutAt"))
            is_reset = False
        elif w.get("resetsAt"):
            when = _parse_iso_time(w.get("resetsAt"))
            is_reset = True
        else:
            continue
        if when is None:
            continue
        parsed_windows.append((when, is_reset, w.get("runsOut")))

    # 总余额 > 0 时优先从尚未过期的未来窗口中取最早时间，避免已过期旧窗口遮蔽活跃重置时间
    future_windows = [pw for pw in parsed_windows if pw[0] >= now_utc]
    pool = future_windows if (remaining is not None and remaining > 0 and future_windows) else parsed_windows
    best_exp, best_is_reset, best_runs_out = min(pool, key=lambda item: item[0]) if pool else (None, False, None)

    expires, days = "接口未提供有效期", None
    if best_exp is not None:
        raw_days = (best_exp - now_utc).total_seconds() / 86400
        # 跨零点刚过重置/子包到期但总余额仍 > 0 时，不能写负数 expires_days，
        # 避免 Swift 菜单栏把有余额的账号误折进失效区。
        if raw_days >= 0 or (remaining is not None and remaining <= 0):
            local_exp = best_exp.astimezone()
            date_str = core._cn_date(f"{local_exp:%Y-%m-%d %H:%M}")
            expires = f"{date_str} 重置" if best_is_reset else f"最早 {date_str} 到期"
            days = raw_days

    bits = ["Magpie 同一账号"]
    plan = str(entry.get("plan") or "").strip()
    if plan and plan != "Free":
        bits.append(plan)
    if isinstance(best_runs_out, (int, float)) and best_runs_out > 0:
        bits.append(f"最早到期 {best_runs_out:g} 分")
    for w in windows:
        wname = str(w.get("name") or "").strip()
        wdisp = str(w.get("display") or "").strip()
        if wname and wdisp:
            bits.append(f"{wname} {wdisp}")
        elif wdisp:
            bits.append(wdisp)

    if remaining is not None:
        core.inventory_add(
            key, name, icon,
            unit="分", total=total, remaining=remaining,
            purchased=0 if total is not None else None,
            gifted=total, used=used,
            quota_known=False, expires=expires, expires_days=days,
            note=" · ".join(bits),
        )
        line = core._balance_line("CatPaw", credits=remaining)
        if acct:
            line["account"], line["account_name"] = acct, _catpaw_label(rec)
        core.LEDGER_LINES.append(line)
    else:
        core.inventory_add(
            key, name, icon,
            quota_known=False, state_text="读不到",
            note="Magpie 没给出妙手余额 · " + " · ".join(bits),
        )


def inventory_catpaw():
    """妙手额度：Magpie 里每个账号一行，口径与 Magpie 卡片一致。"""
    icon = _catpaw_icon()
    try:
        recs = magpie.magpie_auth_all("catpaw")
    except RuntimeError as e:
        core.inventory_add(
            "catpaw", "妙手", icon,
            quota_known=False, note=str(e), state_text="没登录",
        )
        return
    try:
        entries = magpie.magpie_providers("catpaw")
    except Exception as e:
        for i, rec in enumerate(recs):
            key, _, name = _catpaw_ids(rec, i == 0)
            core.inventory_add(
                key, name, icon, quota_known=False,
                note=f"读不到（Magpie 没在运行：{e}）"[:120], state_text="Magpie 没开",
            )
        return

    used_idx = set()
    for i, rec in enumerate(recs):
        acct_id = str(rec.get("accountId") or "").strip().lower()
        uid = str(rec.get("uid") or "").strip().lower()
        label = _catpaw_label(rec).lower()
        primary_ids = {v for v in (acct_id, uid) if v}
        matched_idx = next(
            (
                idx for idx, it in enumerate(entries)
                if idx not in used_idx and (
                    str(it.get("user") or "").strip().lower() in primary_ids
                    or str(it.get("accountId") or "").strip().lower() in primary_ids
                )
            ),
            None,
        )
        if matched_idx is None and label:
            matched_idx = next(
                (
                    idx for idx, it in enumerate(entries)
                    if idx not in used_idx and (
                        str(it.get("user") or "").strip().lower() == label
                        or str(it.get("accountId") or "").strip().lower() == label
                    )
                ),
                None,
            )
        if matched_idx is None and len(recs) == 1 and len(entries) == 1 and 0 not in used_idx:
            matched_idx = 0
        entry = None
        if matched_idx is not None:
            used_idx.add(matched_idx)
            entry = entries[matched_idx]
        _inventory_catpaw_one(rec, entry, primary=(i == 0))


register_provider(ProviderSpec(
    key="catpaw",
    name="妙手",
    inventory=inventory_catpaw,
    collect=None,
    family="CatPaw",
    ledger_name="CatPaw",
    multi_account=True,
    balance_order=180,
    collect_order=200,
    inventory_order=120,
    magpie_affinity=("catpaw",),
))
