# -*- coding: utf-8 -*-
"""Kimi 平台插件：只读订阅额度盘查（不签到）。"""
import base64
from datetime import datetime, timezone
import json
import time
import urllib.error
import urllib.request

from .. import core
from ..registry import ProviderSpec, register_provider


KIMI_CFG = core.HOME / "Library" / "Application Support" / "kimi-desktop" / "daimon-share" / "daimon" / "config.json"
KIMI_REFRESH_URL = "https://auth.kimi.com/api/account.gateway.v1.AuthService/RefreshToken"
KIMI_API = "https://www.kimi.com/apiv2/kimi.gateway.membership.v2.MembershipService"

def http_kimi(url, method="GET", headers=None, body=None, timeout=20):
    """先走系统代理，不通再直连：Kimi 直连偶尔 TLS 超时。"""
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for opener in (core.PROXIED, core.NO_PROXY):
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                code = resp.status
            try:
                return code, json.loads(raw)
            except ValueError:
                return code, raw
        except urllib.error.HTTPError:
            raise          # 401/403 是掉登录，别当成网络问题吞掉
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
    raise RuntimeError(f"连不上 Kimi（{last}）")


def _jwt_exp(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0)
    except (IndexError, ValueError):
        return 0


def kimi_token():
    """Kimi Code 的凭据是明文 JSON。access token 只有 15 分钟，快过期就续期并写回。"""
    if not KIMI_CFG.exists():
        raise RuntimeError("没找到 Kimi 的登录文件，打开一次 Kimi")
    cfg = json.loads(KIMI_CFG.read_text(encoding="utf-8"))
    cred = (cfg.get("credentials") or {}).get("kimiWeb") or {}
    if not cred.get("accessToken"):
        raise RuntimeError("Kimi Code 没有登录凭据")
    if _jwt_exp(cred["accessToken"]) - time.time() > 300:
        return cred["accessToken"]
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
               "x-msh-platform": "mac", "x-msh-version": "3.2.20",
               "R-Timezone": "Asia/Shanghai", "x-language": "zh-CN"}
    code, data = http_kimi(KIMI_REFRESH_URL, method="POST", headers=headers,
                           body={"refreshToken": cred.get("refreshToken", "")})
    if code != 200 or not isinstance(data, dict) or not data.get("accessToken"):
        raise RuntimeError("Kimi 掉登录了：打开 Kimi 重新登录一次，之后自动恢复")
    cred["accessToken"] = data["accessToken"]
    if data.get("refreshToken"):
        cred["refreshToken"] = data["refreshToken"]
    cred["updatedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    cfg.setdefault("credentials", {})["kimiWeb"] = cred
    core._write_private(KIMI_CFG, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    core.log("[Kimi] 登录态快过期，已续期并写回")
    return cred["accessToken"]


def kimi_call(token, name):
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
               "Authorization": f"Bearer {token}", "x-msh-platform": "mac",
               "x-msh-version": "3.2.20", "R-Timezone": "Asia/Shanghai", "x-language": "zh-CN"}
    code, data = http_kimi(f"{KIMI_API}/{name}", method="POST", headers=headers, body={})
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"{name} 返回 HTTP {code}")
    return data


def inventory_kimi():
    try:
        token = kimi_token()
        stats = kimi_call(token, "GetSubscriptionStats")
        sub = kimi_call(token, "GetSubscription")
        bal = stats.get("subscriptionBalance") or {}
        plan = ((sub.get("subscription") or {}).get("goods") or {}).get("title") or "?"
        end = ((sub.get("subscription") or {}).get("currentEndTime") or "")[:10]
        ratio = bal.get("amountUsedRatio")
        used_pct = round(ratio * 100) if isinstance(ratio, (int, float)) else None
        if used_pct is None:
            core.inventory_add("kimi", "Kimi", "/Applications/Kimi.app",
                          expires=f"套餐到 {core._cn_date(end)}" if end else "接口未提供有效期",
                          expires_days=(core._days_until(end) if end else None),
                          note=f"{plan} 套餐；接口没给使用比例")
        else:
            core.inventory_add("kimi", "Kimi", "/Applications/Kimi.app",
                          unit="%", total=100, remaining=100 - used_pct,
                          purchased=0, gifted=100, used=used_pct,
                          expires=f"套餐到 {core._cn_date(end)}" if end else "接口未提供有效期",
                          expires_days=(core._days_until(end) if end else None),
                          note=f"{plan} 套餐；接口只给已用比例，没有绝对分数")
    except Exception as e:
        msg = core.human_error(e, "Kimi")
        core.inventory_add("kimi", "Kimi", "/Applications/Kimi.app",
                      note=f"读不到（{msg}）", state_text=core.short_state(msg))


register_provider(ProviderSpec(
    key="kimi",
    name="Kimi",
    inventory=inventory_kimi,
    family="Kimi",
    balance_order=50,
    inventory_order=10,
    retry_on_fail=True,
))
