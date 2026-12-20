# -*- coding: utf-8 -*-
"""百度搭子（DuMate）平台插件：只读 Magpie 凭据，loginBonusInfo → loginBonus 签到与多账号盘查。"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import plistlib
import re
import urllib.error
import urllib.request

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


DUMATE_CONSOLE_BASE = "https://console.bce.baidu.com"
DUMATE_CONSOLE_HOST = "console.bce.baidu.com"
DUMATE_ICON = str(core.BASE_DIR / "图标资源" / "dumate.png")
DUMATE_APP_PLIST = Path("/Applications/DuMate.app/Contents/Info.plist")
DUMATE_FALLBACK_VERSION = "1.0.102"


def _dumate_app_version():
    """读取本机 DuMate.app 版本号（与官方客户端 bceConsoleRequest 的 dumate-version 对齐），读不到回退兜底版本。"""
    try:
        if DUMATE_APP_PLIST.is_file():
            with DUMATE_APP_PLIST.open("rb") as f:
                ver = str(plistlib.load(f).get("CFBundleShortVersionString") or "").strip()
            if ver:
                return ver
    except Exception:
        pass
    return DUMATE_FALLBACK_VERSION


def _dumate_ua(version):
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) DuMate/{version} Chrome/130.0.0.0 Electron/33.0.0 Safari/537.36"
    )


DUMATE_UA = _dumate_ua(DUMATE_FALLBACK_VERSION)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止携带百度 Cookie 自动跟随 3xx 跳转（过期会话常 302 跳登录页）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def _parse_cookie_string(raw):
    out = []
    for part in re.split(r";\s*", str(raw or "")):
        idx = part.find("=")
        if idx <= 0:
            continue
        name = part[:idx].strip()
        value = part[idx + 1:].strip()
        if not name:
            continue
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        out.append({"name": name, "value": value, "domain": ".baidu.com"})
    return out


def _dumate_cookies(rec):
    cookies = rec.get("cookies")
    if isinstance(cookies, list) and cookies:
        return [c for c in cookies if isinstance(c, dict) and c.get("name")]
    access = str(rec.get("access") or "")
    if access.startswith("cookie:"):
        return _parse_cookie_string(access[len("cookie:"):])
    return []


def _cookie_header_raw(cookies):
    return "; ".join(f"{c['name']}={c.get('value', '')}" for c in cookies if c.get("name"))


def _domain_matches(cookie_domain, hostname):
    if not cookie_domain:
        return True
    dom = str(cookie_domain).lstrip(".")
    return hostname == dom or hostname.endswith("." + dom)


def _build_cookie_header(cookies, hostname=DUMATE_CONSOLE_HOST):
    """按 DuMate 客户端规则拼 POST Cookie 头：按域名过滤、去外层引号、含特殊字符重新加引号。"""
    parts = []
    for c in cookies:
        if not _domain_matches(c.get("domain"), hostname):
            continue
        val = re.sub(r'^["\']+|["\']+$', "", str(c.get("value") or ""))
        if re.search(r"[:|;=\s]", val):
            val = f'"{val}"'
        parts.append(f"{c['name']}={val}")
    return "; ".join(parts)


def _extract_csrftoken(cookies, hostname=DUMATE_CONSOLE_HOST):
    """POST 接口必需的 csrftoken 来自目标域名对应的 bce-user-info Cookie。"""
    for c in cookies:
        if c.get("name") != "bce-user-info":
            continue
        if not hostname or not c.get("domain"):
            continue
        if _domain_matches(c.get("domain"), hostname):
            return re.sub(r'^["\']+|["\']+$', "", str(c.get("value") or ""))
    return ""


def _dumate_console_request(cookies, path, method="GET", body=None):
    url = f"{DUMATE_CONSOLE_BASE}{path}"
    ver = _dumate_app_version()
    ua = _dumate_ua(ver)
    if method == "POST":
        headers = {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": DUMATE_CONSOLE_BASE,
            "Referer": f"{DUMATE_CONSOLE_BASE}/",
            "Cookie": _build_cookie_header(cookies, DUMATE_CONSOLE_HOST),
            "csrftoken": _extract_csrftoken(cookies, DUMATE_CONSOLE_HOST),
            "User-Agent": ua,
            "dumate-version": ver,
            "X-Dumate-Client-Type": "desktop",
            "Accept": "application/json",
        }
        data = json.dumps(body if body is not None else {}).encode("utf-8")
    else:
        headers = {
            "Cookie": _cookie_header_raw(cookies),
            "User-Agent": ua,
            "dumate-version": ver,
            "X-Dumate-Client-Type": "desktop",
            "Accept": "application/json",
            "Referer": f"{DUMATE_CONSOLE_BASE}/",
        }
        data = None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=20) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400 or e.code in (401, 403):
            raise RuntimeError("百度搭子登录态已失效，请在 Magpie 重新登录") from e
        raw = e.read().decode("utf-8", "replace")
        if re.search(r"登录|login|<!DOCTYPE|<html", raw[:500], re.I):
            raise RuntimeError("百度搭子登录态已失效，请在 Magpie 重新登录") from e
        raise RuntimeError(f"百度搭子接口返回 HTTP {e.code}") from e
    if 300 <= status < 400:
        raise RuntimeError("百度搭子登录态已失效，请在 Magpie 重新登录")
    try:
        payload = json.loads(raw)
    except ValueError as e:
        if re.search(r"登录|login|<!DOCTYPE|<html", raw[:500], re.I):
            raise RuntimeError("百度搭子登录态已失效，请在 Magpie 重新登录") from e
        raise RuntimeError(f"百度搭子接口返回非 JSON（HTTP {status}）") from e
    if not isinstance(payload, dict):
        raise RuntimeError("百度搭子接口返回格式异常")
    if payload.get("code") != 0 or payload.get("success") is False:
        msg = payload.get("message")
        msg_str = msg if isinstance(msg, str) else json.dumps(msg, ensure_ascii=False)
        if re.search(r"登录凭证|重新登录|login", msg_str, re.I):
            raise RuntimeError("百度搭子登录态已失效，请在 Magpie 重新登录")
        err_code = payload.get("code")
        raise RuntimeError(f"百度搭子接口报错（{msg_str or f'code={err_code}'}）")
    return payload.get("result")


def _safe_float(v, default=0.0):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _is_issued(v):
    return v is True or str(v).strip().lower() in ("true", "1")


def record_dumate_grant(amount, rec=None, primary=True):
    """记今天这个账号的百度搭子签到到账。grant_id 按北京时间带日期和账号，同一天同一账号只记一条。"""
    val = _safe_float(amount, default=0.0)
    if val <= 0:
        return
    amt = int(val) if val.is_integer() else val
    acct = "" if (primary or rec is None) else magpie.magpie_account_id(rec)
    gid = f"dumate-{acct + '-' if acct else ''}{datetime.now(core.CST):%Y-%m-%d}"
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
        "type": "grant",
        "service": "DuMate",
        "amount": amt,
        "unit": "分",
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "note": "百度搭子每日签到",
    }
    if acct:
        line["account"], line["account_name"] = acct, _dumate_label(rec)
    core.LEDGER_LINES.append(line)
    core.log(f"[百度搭子] 签到入账 +{amt} 分" + (f"（{line['account_name']}）" if acct else ""))


def _dumate_label(rec):
    return str(rec.get("name") or rec.get("accountId") or "").strip()


def _dumate_ids(rec, primary):
    label = _dumate_label(rec)
    acct = "" if primary else magpie.magpie_account_id(rec)
    return ("dumate" if primary else f"dumate-{acct}"), acct, (f"百度搭子（{label}）" if label else "百度搭子")


def _collect_dumate_one(rec, primary=True):
    """一个账号的百度搭子每日签到（只读 Magpie Cookie，先查 loginBonusInfo，未签才 POST loginBonus）。"""
    label = _dumate_label(rec) or "百度搭子"
    cookies = _dumate_cookies(rec)
    if not cookies:
        return {"name": label, "state": "error", "detail": "Magpie 里缺少百度搭子 Cookie，请重新登录"}
    try:
        before = _dumate_console_request(cookies, "/api/dumate/points/loginBonusInfo", method="GET") or {}
        if _is_issued(before.get("hasIssued")):
            times = before.get("totalTimes")
            tail = f"（累计 {times} 天）" if times else ""
            return {"name": label, "state": "already", "detail": f"今日已签到{tail}"}
        before_pts = _safe_float(before.get("totalPoints"), default=0.0)
        _dumate_console_request(cookies, "/api/dumate/points/loginBonus", method="POST", body={})
        after = {}
        try:
            after = _dumate_console_request(cookies, "/api/dumate/points/loginBonusInfo", method="GET") or {}
        except Exception:
            pass
        finally:
            magpie._magpie_cache_clear()
        if _is_issued(after.get("hasIssued")):
            after_pts = _safe_float(after.get("totalPoints"), default=before_pts)
            delta = max(0, round(after_pts - before_pts))
            if delta > 0:
                record_dumate_grant(delta, rec, primary)
            bits = []
            if delta > 0:
                bits.append(f"+{delta} 分")
            times = after.get("totalTimes")
            if times:
                bits.append(f"累计 {times} 天")
            tail = f"（{'，'.join(bits)}）" if bits else ""
            return {"name": label, "state": "claimed", "detail": f"签到成功{tail}"}
        return {"name": label, "state": "idle", "detail": "签到请求已提交，但今日积分尚未到账"}
    except RuntimeError as e:
        return {"name": label, "state": "error", "detail": str(e)}


def collect_dumate():
    """Magpie 里每个百度搭子账号各签一次，汇总成一条 {name, state, detail}。"""
    try:
        recs = magpie.magpie_auth_all("dumate")
    except RuntimeError as e:
        return {"name": "百度搭子", "state": "error", "detail": str(e)}
    return magpie._merge_account_items(
        "百度搭子",
        [_collect_dumate_one(rec, primary=(i == 0)) for i, rec in enumerate(recs)],
    )


def _inventory_dumate_one(rec, entry, primary=True):
    """一个账号的百度搭子额度行：直接对齐 Magpie /v1/magpie/quotas 卡片口径。"""
    key, acct, name = _dumate_ids(rec, primary)
    if not entry:
        core.inventory_add(
            key, name, DUMATE_ICON, quota_known=False,
            note="读不到（Magpie 没给出这个账号的额度）", state_text="读不到",
        )
        return
    windows = [w for w in (entry.get("windows") or []) if isinstance(w, dict)]
    bal_text = str(entry.get("balance") or "")
    m = re.search(r"([\d,.]+)", bal_text)
    remaining = float(m.group(1).replace(",", "")) if m else None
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
    best_exp, best_runs_out = None, None
    for w in windows:
        raw_exp = w.get("runsOutAt") or w.get("resetsAt")
        if not raw_exp:
            continue
        try:
            s = str(raw_exp).strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
                when = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=core.CST) + timedelta(days=1)
            else:
                when = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=core.CST)
        except (ValueError, TypeError):
            continue
        if best_exp is None or when < best_exp:
            best_exp = when
            best_runs_out = w.get("runsOut")
    expires, days = "接口未提供有效期", None
    if best_exp is not None:
        raw_days = (best_exp - datetime.now(timezone.utc)).total_seconds() / 86400
        # 为什么：runsOutAt 只是最早到期子包的时间，跨零点刚过期但账户仍有大额剩余积分时，
        # 不能写入负数 expires_days，否则 Swift 菜单栏会把整行误判为「已过期」折叠进失效区
        if raw_days >= 0 or (remaining is not None and remaining <= 0):
            local_exp = best_exp.astimezone()
            expires = f"最早 {core._cn_date(f'{local_exp:%Y-%m-%d %H:%M}')} 到期"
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
            key, name, DUMATE_ICON,
            unit="分", total=total, remaining=remaining,
            purchased=0 if total is not None else None,
            gifted=total, used=used,
            quota_known=False, expires=expires, expires_days=days,
            note=" · ".join(bits),
        )
        line = core._balance_line("DuMate", credits=remaining)
        if acct:
            line["account"], line["account_name"] = acct, _dumate_label(rec)
        core.LEDGER_LINES.append(line)
    else:
        core.inventory_add(
            key, name, DUMATE_ICON,
            quota_known=False, state_text="读不到",
            note="Magpie 没给出百度搭子余额 · " + " · ".join(bits),
        )


def inventory_dumate():
    """百度搭子额度：Magpie 里每个账号一行，口径与 Magpie 卡片一致。"""
    try:
        recs = magpie.magpie_auth_all("dumate")
    except RuntimeError as e:
        core.inventory_add(
            "dumate", "百度搭子", DUMATE_ICON,
            quota_known=False, note=str(e), state_text="没登录",
        )
        return
    try:
        entries = magpie.magpie_providers("dumate")
    except Exception as e:
        for i, rec in enumerate(recs):
            key, _, name = _dumate_ids(rec, i == 0)
            core.inventory_add(
                key, name, DUMATE_ICON, quota_known=False,
                note=f"读不到（Magpie 没在运行：{e}）"[:120], state_text="Magpie 没开",
            )
        return
    for i, rec in enumerate(recs):
        acct_id = str(rec.get("accountId") or "").strip()
        uid = str(rec.get("uid") or "").strip()
        label = _dumate_label(rec)
        candidates = {v for v in (acct_id, uid, label) if v}
        entry = next(
            (
                it for it in entries
                if str(it.get("user") or "").strip() in candidates
                or str(it.get("accountId") or "").strip() in candidates
            ),
            None,
        )
        if entry is None and len(recs) == 1 and len(entries) == 1:
            entry = entries[0]
        _inventory_dumate_one(rec, entry, primary=(i == 0))


register_provider(ProviderSpec(
    key="dumate",
    name="百度搭子",
    inventory=inventory_dumate,
    collect=collect_dumate,
    collect_name="百度搭子",
    family="DuMate",
    ledger_name="DuMate",
    multi_account=True,
    balance_order=170,
    collect_order=110,
    inventory_order=110,
    magpie_affinity=("dumate",),
))
