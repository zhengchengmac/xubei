# -*- coding: utf-8 -*-
"""腾讯 Marvis 平台插件：只读 Magpie 令牌用量，无签到通道。"""
from datetime import datetime, timezone
import re

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


def inventory_marvis():
    """腾讯 Marvis 令牌：只读 Magpie 报的额度（每天 0 点重置），没有签到通道。
    Magpie 的窗口只有 limit/display，没给 amount/used，所以按 display 解析已用量；
    解析不出来就只报剩余（不编百分比）。"""
    try:
        magpie.magpie_auth("marvis")
    except RuntimeError as e:
        core.inventory_add("marvis", "Marvis", "/Applications/Marvis.app",
                      unit="token", quota_known=False, state_text="没登录", note=str(e))
        return
    try:
        win = magpie.magpie_quota_window("marvis", "令牌用量")
    except Exception as e:
        win = None
        core.log(f"[Marvis] Magpie 额度读不到：{e}")
    if not win:
        core.inventory_add("marvis", "Marvis", "/Applications/Marvis.app",
                      unit="token", quota_known=False, note="余额读不到（Magpie 没给出令牌用量）",
                      state_text="读不到")
        return
    limit = win.get("limit")
    used = win.get("amount")
    if not isinstance(used, (int, float)):
        # Magpie 只给 display「10,000,000 可用 / 共 10,000,000」：解析「可用」那个数
        m = re.match(r"\s*([\d,]+)\s*可用", str(win.get("display") or ""))
        if m and isinstance(limit, (int, float)):
            used = limit - float(m.group(1).replace(",", ""))
    remain = (limit - used) if isinstance(limit, (int, float)) and isinstance(used, (int, float)) else None
    expires, days = "接口未提供有效期", None
    reset = win.get("resetsAt")
    if reset:
        try:
            when = datetime.fromisoformat(str(reset).replace("Z", "+00:00")).astimezone()
            expires = f"每日 {core._cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    core.inventory_add("marvis", "Marvis", "/Applications/Marvis.app",
                  unit="token", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=used,
                  quota_known=False, expires=expires, expires_days=days,
                  note=f"Magpie 同一账号 · 腾讯 Marvis 令牌"
                       + (f" · 剩 {core._token_amount(int(remain))} token" if remain is not None else ""))
    if remain is not None:
        core.LEDGER_LINES.append(core._balance_line("Marvis", credits=remain))


register_provider(ProviderSpec(
    key="marvis",
    name="Marvis",
    inventory=inventory_marvis,
    family="Marvis",
    ledger_name="Marvis",
    balance_order=120,
    inventory_order=60,
))
