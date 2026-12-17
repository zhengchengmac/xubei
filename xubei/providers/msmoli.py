# -*- coding: utf-8 -*-
"""魔搭社区（ModelScope 魔粒）平台插件：只读 Magpie 卡片，绝不代签。"""
from datetime import datetime, timezone
import json
import re

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


def inventory_msmoli():
    """魔搭社区魔粒：只读 Magpie 的额度卡片。
    为什么续杯不代签：魔搭没有签到 API，Magpie 插件是靠每天调一次 login/info 冒充网页登录
    的副作用来领，插件 README 自己写明这违反魔搭用户协议、平台有权冻结权益或拉黑实名账号。
    所以代签开关留在 Magpie（Settings → Usage → Plugins → msmoli），续杯只如实显示余额与今日领取。"""
    MSMOLI_ICON = str(core.BASE_DIR / "图标资源" / "msmoli.png")   # 魔搭没有桌面 App，用仓库里的官方图标
    try:
        rec = magpie.magpie_provider("msmoli")
    except Exception as e:
        core.inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
                      quota_known=False, note=f"读不到（Magpie 没在运行：{e}）"[:120],
                      state_text="Magpie 没开")
        return
    if not rec:
        core.inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
                      quota_known=False, note="读不到（Magpie 里还没登录魔搭社区）",
                      state_text="没登录")
        return
    w = next((x for x in (rec.get("windows") or [])
              if isinstance(x, dict) and x.get("name") == "魔粒"), None) or {}
    bal_text = str(rec.get("balance") or "")
    m = re.search(r"([\d.]+)", bal_text)
    balance = float(m.group(1)) if m else None
    # 窗口里没有 amount 字段，今日用/领的数字在 display 文本里（「今日用 0 / 领 250 · 余额 600」）
    dm = re.search(r"今日用\s*([\d.]+)\s*/\s*领\s*([\d.]+)", str(w.get("display") or ""))
    used = float(dm.group(1)) if dm else None
    earned = float(dm.group(2)) if dm else None
    expires, days = "", None
    if w.get("resetsAt"):
        try:
            when = datetime.fromisoformat(str(w["resetsAt"]).replace("Z", "+00:00")).astimezone()
            expires = f"{core._cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置（每日签到）"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    bits = []
    if used is not None and earned is not None:
        bits.append(f"今日用 {used:g} / 领 {earned:g}")
    # 签到由 Magpie 领，但到账的魔粒记进台账，菜单「今日实领」才不是空话；按日防重
    if earned and earned > 0:
        gid = f"msmoli-{datetime.now():%Y-%m-%d}"
        if not any(l.get("grant_id") == gid for l in core.LEDGER_LINES) and not (
                core.LEDGER_FILE.exists() and any(
                    json.loads(raw).get("grant_id") == gid
                    for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines()
                    if raw.strip().startswith("{"))):
            core.LEDGER_LINES.append({
                "type": "grant", "service": "ModelScope", "amount": earned, "unit": "魔粒",
                "grant_id": gid,
                "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                "note": "魔搭每日签到（Magpie 领取，续杯只记账）",
            })
    bits.append("每日签到由 Magpie 领（续杯不代签）")
    if balance is not None:
        core.inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
                      unit="魔粒", remaining=balance, quota_known=False,
                      expires=expires, expires_days=days,
                      note=" · ".join(bits))
        core.LEDGER_LINES.append(core._balance_line("ModelScope", credits=balance))
    else:
        core.inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
                      quota_known=False, state_text="读不到",
                      note="Magpie 没给出魔粒余额 · " + " · ".join(bits))


register_provider(ProviderSpec(
    key="msmoli",
    name="魔搭社区",
    inventory=inventory_msmoli,
    family="ModelScope",
    balance_order=150,
    inventory_order=90,
))
