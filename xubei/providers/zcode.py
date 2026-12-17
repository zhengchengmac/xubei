# -*- coding: utf-8 -*-
"""ZCode 平台插件：双格式本机凭据解密、多模型实时额度盘查与夜间卡探测。"""
import base64
from datetime import datetime
import hashlib
import json
import os
import plistlib
import sqlite3
import subprocess
import time
import urllib.error

from Crypto.Cipher import AES

from .. import core
from ..registry import ProviderSpec, register_provider


ZCODE_CREDS = core.HOME / ".zcode" / "v2" / "credentials.json"
ZCODE_ONBOARD = core.HOME / ".zcode" / "v2" / "onboarding-record.json"
ZCODE_QUOTA_URL = "https://open.bigmodel.cn/api/monitor/usage/quota/limit"
ZCODE_BALANCE_URL = "https://zcode.z.ai/api/v1/zcode-plan/billing/balance"
ZCODE_APP = "/Applications/ZCode.app"
ZCODE_TASKS_DB = core.HOME / ".zcode" / "v2" / "tasks-index.sqlite"   # ZCode 的任务索引：模型是按任务存的
ZCODE_VERSION_FALLBACK = "3.14.3"

def zcode_secret():
    """ZCode 本机凭据的兜底密钥（抄 CreditDaddy）：SHA256("zcode-credential-fallback:<平台>:<home>:<用户名>")。"""
    user = os.environ.get("USER") or core.HOME.name
    return hashlib.sha256(f"zcode-credential-fallback:darwin:{core.HOME}:{user}".encode()).digest()


def _b64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


ZCODE_KEY_FILE = core.BASE_DIR / ".zcode-key"   # 钥匙串密钥的本地缓存（0600）：定时任务不碰钥匙串
ZCODE_KEYCHAIN = "ZCode Credential Encryption"


def zcode_os_key():
    """ZCode 新版（enc:v2:os:）的密钥：钥匙串条目解 base64url 得 32 字节。
    读一次就缓存在 .zcode-key（0600）——定时任务在无人值守时读钥匙串会弹窗卡住（2026-11-23 使用者换 BigModel 登录后格式变了）。"""
    try:
        cached = ZCODE_KEY_FILE.read_bytes()
        if len(cached) == 32:
            return cached
    except OSError:
        pass
    p = subprocess.run(["security", "find-generic-password", "-w", "-s", ZCODE_KEYCHAIN],
                       capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise RuntimeError("读不到 ZCode 在钥匙串里的加密密钥（授权被拒？）")
    key = _b64u(p.stdout.strip())
    if len(key) != 32:
        raise RuntimeError("ZCode 钥匙串密钥长度不对")
    core._write_bytes_atomic(ZCODE_KEY_FILE, key)
    return key


def zcode_creds():
    """解 ~/.zcode/v2/credentials.json。
    两种格式都支持：旧 enc:v1:<n>.<t>.<c>（兜底密钥）与 2026-11-23 起的新版
    enc:v2:os:<nonce-hex>:<nonce>.<tag>.<ct>（钥匙串密钥，ZCode 换成 BigModel 手机验证码登录后启用）。"""
    if not ZCODE_CREDS.exists():
        raise RuntimeError("没找到 ZCode 的登录文件，打开一次 ZCode")
    v1_key = zcode_secret()
    v2_key = None
    out = {}
    for k, v in json.loads(ZCODE_CREDS.read_text(encoding="utf-8")).items():
        if not isinstance(v, str):
            continue
        try:
            if v.startswith("enc:v1:"):
                nonce, tag, ct = v[7:].split(".")
                out[k] = AES.new(v1_key, AES.MODE_GCM, nonce=_b64u(nonce))                     .decrypt_and_verify(_b64u(ct), _b64u(tag)).decode("utf-8")
            elif v.startswith("enc:v2:"):
                parts = v.split(":")
                n, t2, c = parts[4].split(".")
                if v2_key is None:
                    v2_key = zcode_os_key()
                out[k] = AES.new(v2_key, AES.MODE_GCM, nonce=_b64u(n)) \
                    .decrypt_and_verify(_b64u(c), _b64u(t2)).decode("utf-8")
        except RuntimeError:
            raise
        except Exception:
            continue
    return out


def zcode_app_version():
    try:
        with open(f"{ZCODE_APP}/Contents/Info.plist", "rb") as f:
            return plistlib.load(f).get("CFBundleShortVersionString") or ZCODE_VERSION_FALLBACK
    except Exception:
        return ZCODE_VERSION_FALLBACK


def zcode_tokens(creds):
    """zcodejwttoken 排第一：zcode.z.ai 的计费口只认它（实测 oauth token 回 401）；
    bigmodel 的 coding plan 口要的是 oauth token。"""
    active = (creds.get("oauth:active_provider") or "zai").strip()
    out = []
    for k in ("zcodejwttoken", f"oauth:{active}:access_token",
              "oauth:bigmodel:access_token", "oauth:zai:access_token"):
        v = (creds.get(k) or "").strip()
        if len(v) > 20 and v not in out:
            out.append(v)
    if not out:
        raise RuntimeError("ZCode 登录文件里没有可用 token（兜底密钥解不出），打开一次 ZCode 重新登录")
    return out


def zcode_get(url, token, mid=None, version=None):
    """GET 一个 JSON。计费口缺 X-Device-Mid 会回 400 parameter error（实测），所以那个头是必需的。"""
    version = version or zcode_app_version()
    headers = {"Authorization": f"Bearer {token}", "User-Agent": f"ZCode/{version}",
               "Accept": "application/json", "x-request-id": os.urandom(16).hex()}
    if mid:
        headers.update({"X-Device-Mid": mid, "X-ZCode-App-Version": version, "X-Platform": "darwin",
                        "X-Release-Channel": "stable", "X-Os-Category": "macos",
                        "X-Client-Language": "zh-CN", "X-Client-Timezone": "Asia/Shanghai",
                        "HTTP-Referer": "https://zcode.z.ai", "X-Title": "Z Code@electron"})
    try:
        _, _, resp = core.http(url, headers=headers)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            resp = json.loads(raw)
        except ValueError:
            raise RuntimeError(f"HTTP {e.code}") from e
    if not isinstance(resp, dict):
        raise RuntimeError("返回不是 JSON")
    return resp


def _zcode_ok(resp):
    """业务成功：没有 code 或 code 是 0/200，且 success 不为 false。"""
    return resp.get("code") in (None, 0, 200) and resp.get("success") is not False


def _zcode_ms(v):
    """秒/毫秒混着来，统一成毫秒；拿不到返回 None。"""
    n = core._num_or_none(v)
    if not n or n <= 0:
        return None
    return int(n * 1000) if n < 1e12 else int(n)


def zcode_parts():
    """实时额度，返回 (额度项列表, 来源说明)。
    列表为空是接口给的实时结论「名下没有生效中的套餐」，不是读不到——不再回落到本地缓存充数。"""
    creds = zcode_creds()
    tokens = zcode_tokens(creds)
    version = zcode_app_version()
    errors = []
    for t in tokens:   # 1) bigmodel 的 coding plan 窗口额度
        try:
            resp = zcode_get(ZCODE_QUOTA_URL, t, version=version)
        except RuntimeError as e:
            errors.append(f"coding plan {e}")
            continue
        if not _zcode_ok(resp):
            errors.append(f"coding plan：{str(resp.get('msg'))[:40]}")
            continue
        parts = []
        for l in ((resp.get("data") or {}).get("limits") or []):
            # 这个接口的 usage 是配额总量、currentValue 是已用（抄 CreditDaddy，别按字面理解）
            total = core._num_or_none(l.get("usage")) or 0
            used = core._num_or_none(l.get("currentValue")) or 0
            parts.append({
                "name": {"TOKENS_LIMIT": "提示次数", "TIME_LIMIT": "使用时长"}.get(l.get("type"), str(l.get("type") or "额度")),
                "unit": {"TOKENS_LIMIT": "次", "TIME_LIMIT": "分钟"}.get(l.get("type"), ""),
                "total": total, "used": used,
                "remaining": core._num_or_none(l.get("remaining")) if l.get("remaining") is not None else max(0, total - used),
                "expires": _zcode_ms(l.get("nextResetTime")), "recurring": True,
            })
        if parts:
            return parts, f"bigmodel coding plan · ZCode {version}"
    mid = None
    try:
        mid = json.loads(ZCODE_ONBOARD.read_text(encoding="utf-8")).get("deviceMid")
    except Exception:
        pass
    for t in tokens:   # 2) zcode.z.ai 的 Start Plan / 活动余额
        try:
            resp = zcode_get(f"{ZCODE_BALANCE_URL}?app_version={version}", t, mid=mid, version=version)
        except RuntimeError as e:
            errors.append(f"计费余额 {e}")
            continue
        if not _zcode_ok(resp):
            errors.append(f"计费余额：{str(resp.get('msg'))[:40]}")
            continue
        data = resp.get("data") or {}
        parts = []
        for b in (data.get("balances") or []):
            total = core._num_or_none(b.get("total_units")) or 0
            used = core._num_or_none(b.get("used_units")) or 0
            remain = core._num_or_none(b.get("remaining_units") if b.get("remaining_units") is not None
                                 else b.get("available_units"))
            parts.append({"name": b.get("show_name") or b.get("name") or b.get("entitlement_id") or "额度",
                          "unit": "token" if b.get("unit_type") == "token" else str(b.get("unit_type") or ""),
                          "total": total, "used": used,
                          "remaining": remain if remain is not None else max(0, total - used),
                          "expires": _zcode_ms(b.get("expire_at") or b.get("period_end")),
                          "recurring": bool(b.get("period") and b.get("period") != "one_time")})
        # balances 会为空（活动权益还没到生效时间），这时从生效套餐的权益里派生，pending 的记 0
        now_ms = int(time.time() * 1000)
        for p in (data.get("plans") or []):
            if data.get("balances"):
                break
            if str(p.get("status") or "").lower() != "active":
                continue
            for e in (p.get("entitlements") or []):
                grant = core._num_or_none(e.get("grant_units")) or 0
                starts = _zcode_ms(e.get("effective_at") or p.get("starts_at"))
                if grant <= 0 or str(e.get("unit_type")) != "token":
                    continue
                parts.append({"name": e.get("show_name") or e.get("entitlement_id") or "活动额度",
                              "unit": "token", "total": grant, "used": 0,
                              "remaining": 0 if (starts and starts > now_ms) else grant,
                              "pending": bool(starts and starts > now_ms),
                              "expires": _zcode_ms(e.get("expire_at") or p.get("ends_at")), "recurring": False})
        return parts, (f"zcode.z.ai 计费余额 · ZCode {version}" + ("" if mid else "（缺设备号）")
                       + "；额度只给 Z.ai 的 GLM-5.4 / 5.3-Flash，ZCode 里选 BigModel 或别的模型时不走这份")
    raise RuntimeError("；".join(errors[:2]) or "两家接口都没返回额度")

def zcode_night_card(claim=False):
    """ZCode 每天 19:00 的免费 Token 卡（Global Build）。先只读：把 preview 的真实结构记进日志，
    确认字段后再开 claim——没见过真实返回就盲领，可能领错东西。
    19 点前直接跳过；失败只记一句，不影响别的家。"""
    if datetime.now(core.CST).hour < 19:
        return
    try:
        creds = zcode_creds()
        tok = (creds.get("zcodejwttoken") or creds.get("oauth:bigmodel:access_token")
               or creds.get("oauth:zai:access_token"))
        if not tok:
            return
        try:
            mid = json.loads(ZCODE_ONBOARD.read_text(encoding="utf-8")).get("deviceMid")
        except Exception:
            mid = None
        ver = zcode_app_version()
        r = zcode_get(f"https://zcode.z.ai/api/v1/zcode-plan/billing/preview"
                      f"?app_version={ver}&platform=darwin-arm64", tok, mid=mid, version=ver)
    except Exception as e:
        core.log(f"[ZCode] 夜间卡查询失败：{e}")
        return
    plans = (r.get("data") or {}).get("plans") or []
    if not plans:
        core.log("[ZCode] 夜间卡：现在没有可领的卡")
        return
    core.log(f"[ZCode] 夜间卡：{len(plans)} 个可领，结构 {json.dumps(plans[0], ensure_ascii=False)[:400]}")
    if not claim:
        return
    # TODO(2026-11-23)：看到真实 preview 结构后，在这里按 plan_id 领取（先确认是否需要验证码）


def zcode_current_model():
    """ZCode 最近一个任务在用的模型名（取 tasks.model 的最后一段，如 'GLM-5.3-Flash'）。
    ZCode 没有全局「当前模型」——选择器是按任务存的（tasks.model，形如
    'account:bigmodel-start-plan/GLM-5.3-Flash'），所以拿「最近更新的那个任务」近似「当前在用」。
    2026-11-26 使用者切到 5.3-Flash 后菜单栏还显示 5.4 的 0%，就是因为原来按「更紧张的那个」选行。
    只读打开；任何失败都返回 None——这个判断只决定菜单栏显示哪一行，不能拖累额度读取。"""
    if not ZCODE_TASKS_DB.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{ZCODE_TASKS_DB}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "select model from tasks where deleted is null or deleted = 0 "
                "order by updated_at desc limit 1").fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    return str(row[0]).rsplit("/", 1)[-1].strip() or None


def inventory_zcode():
    try:
        parts, source = zcode_parts()
    except Exception as e:
        core.inventory_add("zcode-0", "ZCode", ZCODE_APP, note=f"读不到（{e}）")
        return
    if not parts:
        # 不给数字：接口确认名下没有套餐，不是"额度已用完"，也不能当成读不到
        core.inventory_add("zcode-0", "ZCode", ZCODE_APP, unit="", quota_known=False,
                      expires="名下没有生效中的套餐",
                      note=f"实时读数（{source}）")
        return
    # 双模型套餐：给「当前在用」的那个模型那行做标记，菜单栏只显示它的百分比。
    # 匹配用套餐名（GLM-5.3-Flash）对任务模型名的最后一段，不分大小写、按结尾比，
    # 免得 GLM-5.3 误中 GLM-5.3-Flash；当前模型不在套餐里（或读不到）就一行都不标，菜单栏自己回退。
    current = (zcode_current_model() or "").lower()
    for n, p in enumerate(parts):
        total, used, remain = p["total"], p["used"], p["remaining"]
        name = f"ZCode {p['name']}" + ("（未生效）" if p.get("pending") else "")
        is_current = bool(current) and str(p["name"]).lower().endswith(current)
        if p["expires"]:
            when = datetime.fromtimestamp(p["expires"] / 1000)
            expired = when.timestamp() <= time.time()
            when_text = core._cn_date(when.strftime("%Y-%m-%d %H:%M"))
            expires = (f"{when_text} 重置" if p.get("recurring") else f"有效期到 {when_text}")
            if expired:
                expires = f"{when_text} 已到期"
            days = None if expired else (when.timestamp() - time.time()) / 86400
            if expired:          # 窗口已过：没用的额度作废，不再算成剩余
                total, used, remain = total, total, 0
            if p.get("pending"):   # 活动权益还没到生效时间，别报成"已用完"
                expires = f"{when_text} 起生效"
                days = (when.timestamp() - time.time()) / 86400
        else:
            expires, days, name = "接口未提供有效期", None, f"ZCode {p['name']}"
        core.inventory_add(f"zcode-{n}", name, ZCODE_APP,
                      unit=p["unit"] or "token",
                      total=total or None, remaining=remain,
                      purchased=0, gifted=p["total"], used=used,
                      expires=expires, expires_days=days,
                      note=f"{source}；已用 {core._token_amount(int(used))}，剩 {core._token_amount(int(remain))}",
                      current=is_current)


register_provider(ProviderSpec(
    key="zcode",
    name="ZCode",
    inventory=inventory_zcode,
    family="ZCode",
    balance_order=80,
    inventory_order=20,
    post_inventory=zcode_night_card,
))
