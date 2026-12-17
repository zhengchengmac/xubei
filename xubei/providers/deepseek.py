# -*- coding: utf-8 -*-
"""DeepSeek 平台插件：只读官方 /user/balance 余额盘查。"""
from .. import core
from ..registry import ProviderSpec, register_provider


DEEPSEEK_KEY_FILE = core.BASE_DIR / ".deepseek-key"
# 官方 /user/balance 不给有效期；这份文件里填你在后台看到的到期时间，没有就如实写"接口未提供有效期"
DEEPSEEK_EXPIRES_FILE = core.BASE_DIR / ".deepseek-expires"


def deepseek_granted_expires():
    try:
        return DEEPSEEK_EXPIRES_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def inventory_deepseek():
    """DeepSeek 余额（官方接口，API Key 存在本机 .deepseek-key，0600、不进 git）。"""
    if not DEEPSEEK_KEY_FILE.exists():
        core.inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                      note="余额读不到（没有 API Key）")
        return
    key = DEEPSEEK_KEY_FILE.read_text(encoding="utf-8").strip()
    try:
        code, _, data = core.http("https://api.deepseek.com/user/balance",
                             headers={"Authorization": f"Bearer {key}",
                                      "Accept": "application/json"})
    except Exception as e:
        core.inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                      note=f"余额读不到（{e}）")
        return
    if code != 200 or not isinstance(data, dict):
        core.inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                      note=f"余额读不到（HTTP {code}）")
        return
    infos = data.get("balance_infos") or []
    if not infos:
        core.inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                      note="余额读不到（接口没给余额）")
        return

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    info = next((i for i in infos if i.get("currency") == "CNY"), infos[0])
    total = num(info.get("total_balance"))
    unit = "元" if info.get("currency") == "CNY" else (info.get("currency") or "")
    granted = num(info.get("granted_balance"))
    granted_expires = deepseek_granted_expires() if (granted or 0) > 0 else ""
    core.inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                  unit=unit, total=None, remaining=total,
                  purchased=num(info.get("topped_up_balance")),
                  gifted=granted, used=None, quota_known=False,
                  expires=(f"赠送到 {core._cn_date(granted_expires)}" if granted_expires
                           else ("赠送余额已用完" if (granted or 0) <= 0 else "接口未提供有效期")),
                  expires_days=core._days_until(granted_expires),
                  note=f"充值 {info.get('topped_up_balance')} · "
                       f"赠送 {info.get('granted_balance')}（{info.get('currency')}）")


register_provider(ProviderSpec(
    key="deepseek",
    name="DeepSeek",
    inventory=inventory_deepseek,
    family="DeepSeek",
    balance_order=90,
    inventory_order=30,
    retry_on_fail=True,
))
