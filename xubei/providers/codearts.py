# -*- coding: utf-8 -*-
"""CodeArts 平台插件：只读 Magpie 临时凭据，华为云 SDK-HMAC-SHA256 签名每日领取与余额盘查。"""
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import urllib.parse

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


def inventory_codearts():
    """盘查行：CodeArts 总积分取 Magpie 报的同一个数。"""
    try:
        rec = magpie.magpie_auth("codearts")
    except RuntimeError as e:
        core.inventory_add("codearts", "CodeArts", "/Applications/CodeArts Agent.app",
                      quota_known=False, state_text="没登录", note=str(e))
        return
    try:
        total = magpie.magpie_quota_window("codearts", "总积分")
    except Exception as e:
        total = None
        core.log(f"[CodeArts] Magpie 额度读不到：{e}")
    left = magpie.magpie_access_left(rec)
    if total is None:
        core.inventory_add("codearts", "CodeArts", "/Applications/CodeArts Agent.app",
                      quota_known=False, note="余额读不到（Magpie 没给出总积分）",
                      state_text="读不到")
        return
    amount = total.get("amount")
    limit = total.get("limit")
    expires, days = "接口未提供有效期", None
    reset = total.get("resetsAt")
    if reset:
        try:
            when = datetime.fromisoformat(str(reset).replace("Z", "+00:00")).astimezone()
            expires = f"本月额度 {core._cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    remain = (limit - amount) if isinstance(limit, (int, float)) and isinstance(amount, (int, float)) else None
    cred_text = ("" if left is None else
                 (" · 凭据已过期，等 Magpie 刷新" if left <= 0 else f" · 凭据剩 {left:.1f} 小时"))
    core.inventory_add("codearts", "CodeArts", "/Applications/CodeArts Agent.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=amount,
                  quota_known=False, expires=expires, expires_days=days,
                  note=f"Magpie 同一账号 · 已用 {amount or 0} / {limit or '?'} 分{cred_text}")
    if remain is not None:
        core.LEDGER_LINES.append(core._balance_line("CodeArts", credits=remain))

def _codearts_cred(rec):
    """Magpie 存的 CodeArts access 是一个 JSON 串（AK/SK/security token）。"""
    raw = rec.get("access")
    cred = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(cred, dict) or not cred.get("access_key_id"):
        raise RuntimeError("Magpie 存的 CodeArts 凭据格式不对，在 Magpie 里重新登录一次")
    return cred


def _codearts_snap_host(cred):
    # Magpie 插件按凭据里的 station 选接入点，国内站就是 snap-access 那个域名
    station = str(cred.get("station") or "mainland")
    return "https://snap-access.cn-north-4.myhuaweicloud.com" if station == "mainland" \
        else "https://snap-access.ap-southeast-1.myhuaweicloud.com"


def _codearts_signed_headers(cred, method, url, body):
    """华为云 AK/SK 签名（SDK-HMAC-SHA256），照 Magpie 插件的 signRequestHuawei 逐行复刻：
    URI 结尾补斜杠、查询串按 RFC3986 排序编码、签名头含 x-sdk-content-sha256 与 x-security-token。"""
    import urllib.parse
    parsed = urllib.parse.urlsplit(url)
    uri = parsed.path or "/"
    if not uri.endswith("/"):
        uri += "/"

    def rfc3986(s):
        return urllib.parse.quote(s, safe="~") \
            .replace("!", "%21").replace("'", "%27").replace("(", "%28") \
            .replace(")", "%29").replace("*", "%2A")

    pairs = sorted(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    query = "&".join(f"{rfc3986(k)}={rfc3986(v)}" for k, v in pairs)

    stamp = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    payload_hash = hashlib.sha256(body or b"").hexdigest()

    signed = {"host": parsed.netloc, "x-sdk-date": stamp,
              "x-sdk-content-sha256": payload_hash,
              "x-security-token": cred.get("security_token") or ""}
    if method.upper() != "GET":
        signed["content-type"] = "application/json"
    names = sorted(signed)
    canonical_headers = "\n".join(f"{k}:{signed[k]}" for k in names)
    canonical_request = "\n".join([method.upper(), uri, query, canonical_headers, "",
                                   ";".join(names), payload_hash])
    string_to_sign = "SDK-HMAC-SHA256\n" + stamp + "\n" + \
        hashlib.sha256(canonical_request.encode()).hexdigest()
    signature = hmac.new(cred["secret_access_key"].encode(),
                         string_to_sign.encode(), hashlib.sha256).hexdigest()

    headers = {k: v for k, v in signed.items() if k != "host"}   # host 只参与签名，不显式发送
    headers["Authorization"] = (f"SDK-HMAC-SHA256 Access={cred['access_key_id']},"
                                f"SignedHeaders={';'.join(names)},Signature={signature}")
    # snap-access 路由要求的固定头（不参与签名，缺了服务端回 400）
    headers["Agent-Type"] = "PromptCenter"
    headers["X-Language"] = "zh-cn"
    return headers


def _codearts_request(cred, method, path, payload=None):
    """用 http.client 精确控制请求头：只发签名里列出的那几个。
    urllib 会自动补 User-Agent / Content-Type / Accept-Encoding，华为会因「未签名头」拒签。"""
    import http.client
    body = json.dumps(payload).encode() if payload is not None else b""
    host = _codearts_snap_host(cred)
    parsed = urllib.parse.urlsplit(host)
    url = f"{host}{path}"
    headers = _codearts_signed_headers(cred, method, url, body)
    conn = http.client.HTTPSConnection(parsed.netloc, timeout=20)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", parsed.netloc)
        for k, v in headers.items():
            conn.putheader(k, v)
        if body:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body if body else None)
        resp = conn.getresponse()
        code = resp.status
        raw = resp.read().decode("utf-8", "replace")
    finally:
        conn.close()
    if code in (401, 403):
        raise RuntimeError("Magpie 的 CodeArts 临时凭据过期了，等 Magpie 刷新（或打开 Magpie 刷新一次额度）")
    if code != 200:
        raise RuntimeError(f"{path} 返回 HTTP {code}")
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError(f"{path} 返回的不是 JSON")


def collect_codearts():
    """CodeArts 每日签到：列出活动 → 领取 USER_LOGIN → 需要时确认。"""
    try:
        rec = magpie.magpie_auth("codearts")
        cred = _codearts_cred(rec)
        listed = _codearts_request(cred, "GET", "/v1/ops/delivery?channel=IDE")
    except RuntimeError as e:
        return {"name": "CodeArts", "state": "error", "detail": str(e)}
    except Exception as e:
        return {"name": "CodeArts", "state": "error", "detail": core.human_error(e, "CodeArts")}
    items = (listed.get("data") or {}).get("items") or []
    daily = [it for it in items if isinstance(it, dict)
             and str(it.get("type") or "") == "USER_LOGIN"
             and re.search(r"签到|每日", str(it.get("title") or ""))]
    if not daily:
        return {"name": "CodeArts", "state": "none", "detail": "当前没有每日领取活动"}
    claimed, got = 0, 0
    for it in daily:
        status = str(it.get("status") or "")
        if status in ("CLAIMED", "CONFIRMED", "CONSUMED"):
            continue
        if it.get("claimable") is False:
            continue
        cid = it.get("campaignId") or it.get("campaign_id") or it.get("id")
        if cid in (None, ""):
            continue
        try:
            r = _codearts_request(cred, "POST", "/v1/ops/claim",
                                  {"campaignId": cid, "channel": "IDE"})
        except RuntimeError as e:
            return {"name": "CodeArts", "state": "error", "detail": str(e)}
        except Exception as e:
            return {"name": "CodeArts", "state": "error", "detail": core.human_error(e, "CodeArts")}
        data = r.get("data") or {}
        if data.get("id") is not None:
            try:
                _codearts_request(cred, "POST", "/v1/ops/confirm", {"campaignId": cid})
            except Exception as e:
                core.log(f"[CodeArts] 领取确认失败：{e}")
        credit = data.get("benefitAmount") or it.get("benefitAmount") or 0
        claimed += 1
        got += int(credit or 0)
        if credit:
            core.LEDGER_LINES.append({
                "type": "grant", "service": "CodeArts", "amount": int(credit),
                "unit": "分", "grant_id": f"codearts-{cid}-{datetime.now():%Y-%m-%d}",
                "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            })
    if claimed == 0:
        core.log("[CodeArts] 今日已签到")
        return {"name": "CodeArts", "state": "already", "detail": "今日已领取"}
    core.log(f"[CodeArts] 领取成功 {claimed} 项 +{got} 分")
    magpie._magpie_cache_clear()
    inventory_codearts()
    return {"name": "CodeArts", "state": "claimed", "detail": f"领取成功 +{got} 分"}


register_provider(ProviderSpec(
    key="codearts",
    name="CodeArts",
    inventory=inventory_codearts,
    collect=collect_codearts,
    collect_name="CodeArts",
    family="CodeArts",
    ledger_name="CodeArts",
    balance_order=110,
    collect_order=60,
    inventory_order=50,
    skip_inventory_if_present=True,
    magpie_affinity=("codearts",),
))
