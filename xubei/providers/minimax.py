# -*- coding: utf-8 -*-
"""MiniMax Code 平台插件：OAuth 凭据锁内续期、每日签到与 Magpie 优先的余额盘查。"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


MINIMAX_AUTH = core.HOME / ".minimax" / "auth" / "prod" / "cn" / "mcode-public" / "auth.json"
MINIMAX_STATE = MINIMAX_AUTH.parent / "auth-state.json"
MINIMAX_CONFIG = core.HOME / "Library" / "Application Support" / "MiniMax" / "minimax-agent-cn-config.json"
MINIMAX_API = "https://agent.minimax.cn"
MINIMAX_TOKEN_URL = "https://account.minimax.cn/oauth2/token"
MINIMAX_UA = ("MiniMaxAgent Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) MiniMax/3.1.4 "
              "Chrome/148.0.7778.280 Safari/537.36")
MINIMAX_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "User-Agent": MINIMAX_UA,
    "Origin": "https://agent.minimax.cn",
    "Referer": "https://agent.minimax.cn/",
}

@contextmanager
def _minimax_lock(timeout=15):
    """MiniMax 自己用 proper-lockfile：锁是 auth.lock 旁边的同名目录。照它的方式排队。"""
    lockdir = Path(str(MINIMAX_AUTH.parent / "auth.lock") + ".lock")
    end = time.time() + timeout
    while True:
        try:
            lockdir.mkdir(mode=0o700)
            break
        except FileExistsError:
            stale = False
            try:
                stale = time.time() - lockdir.stat().st_mtime > 30
            except OSError:
                pass
            if stale:
                try:
                    lockdir.rmdir()   # 过期锁：删掉再占坑，和旧行为一致
                    continue
                except OSError:
                    # 受限环境下删不掉空目录也别把整家卡死：手册本来就规定
                    # 「30 秒没动静视为 stale」，按无人持有继续即可。
                    core.log("[MiniMax] 过期锁目录删不掉，按无人持有继续")
                    break
            if time.time() > end:
                raise RuntimeError("MiniMax 登录文件被占用（App 正在写入），稍后再试")
            time.sleep(0.2)
    try:
        yield
    finally:
        try:
            lockdir.rmdir()
        except OSError:
            pass


def minimax_token():
    """读本地 OAuth 凭据。快过期就在锁内续期，并先把凭据和状态一起写回再返回。"""
    if not MINIMAX_AUTH.exists():
        raise RuntimeError("没找到 MiniMax Code 登录文件，打开一次它登录")
    with _minimax_lock():
        try:
            data = json.loads(MINIMAX_AUTH.read_text(encoding="utf-8"))
        except ValueError as e:
            raise RuntimeError("MiniMax Code 登录文件损坏，打开它重新登录") from e
        records = data.get("records") or {}
        if not records:
            raise RuntimeError("MiniMax Code 没有已登录账号")
        key, rec = next(iter(records.items()))
        if rec.get("expiresAtMs", 0) - time.time() * 1000 > 5 * 60 * 1000:
            return rec["accessToken"]

        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": rec.get("refreshToken", ""),
            "client_id": "mcode-public",
            "scope": "agent.default",
            "audience": "agent-backend",
        }).encode()
        req = urllib.request.Request(
            MINIMAX_TOKEN_URL, data=form, method="POST",
            headers={"Accept": "application/json",
                     "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with core.NO_PROXY.open(req, timeout=25) as resp:
                grant = json.loads(resp.read() or b"{}")
        except (urllib.error.HTTPError, ValueError):
            raise RuntimeError("MiniMax Code 登录态失效，打开 App 重新登录")
        if not grant.get("access_token") or not grant.get("expires_in"):
            raise RuntimeError("MiniMax Code 续期没拿到新 token")

        try:
            state = json.loads(MINIMAX_STATE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        generation = max(int(rec.get("generation") or 0), int(state.get("generation") or 0)) + 1
        rec.update({
            "accessToken": grant["access_token"],
            "refreshToken": grant.get("refresh_token") or rec["refreshToken"],
            "tokenType": "Bearer",
            "generation": generation,
            "expiresAtMs": int(time.time() * 1000) + int(grant["expires_in"]) * 1000,
        })
        data["records"][key] = rec
        core._write_private(MINIMAX_AUTH, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        state.update({"status": "authenticated", "generation": generation,
                      "expiresAtMs": rec["expiresAtMs"]})
        core._write_private(MINIMAX_STATE, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        core.log("[MiniMax] 登录态快过期，已续期并把新凭据写回")
        return rec["accessToken"]


def minimax_query():
    uid = ""
    try:
        uid = (json.loads(MINIMAX_CONFIG.read_text(encoding="utf-8")).get("sharedUser") or {}).get("realUserID") or ""
    except (OSError, ValueError):
        pass
    q = {
        "device_platform": "web", "biz_id": 3, "app_id": 3001, "version_code": 22201,
        "unix": int(time.time() * 1000), "timezone_offset": 28800, "is_desktop": 1,
        "desktop_version": "3.1.4", "sys_language": "zh", "lang": "zh", "client": "desktop",
    }
    if uid:
        q["user_id"] = uid
    return urllib.parse.urlencode(q)


def minimax_call(token, method, path, body=None, raw=False):
    code, _, data = core.http(f"{MINIMAX_API}{path}?{minimax_query()}", method=method,
                         headers={"Authorization": f"Bearer {token}", **MINIMAX_HEADERS},
                         body=body)
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"{path} 返回 HTTP {code}")
    base = data.get("base_resp") or {}
    if base.get("status_code") not in (0, None):
        raise RuntimeError(f"{path} 失败：{base.get('status_msg')}")
    return data if raw else (data.get("data") or {})


# 为什么：MiniMax 优先读 Magpie「Credits」窗口（limit=总量、amount=已用；remaining 字段是百分比绝不能当额度），Magpie 不可用才回退官方接口（只给剩余、不编分母）
def magpie_minimax_inventory():
    """MiniMax 的额度以 Magpie 的 Credits 窗口为准——和它卡片同一笔账。
    limit=总量、amount=已用；Magpie 的 remaining 字段是百分比，不是额度，别拿它当数。
    返回 True 表示已写入盘查行。"""
    try:
        win = magpie.magpie_quota_window("minimax-code", "Credits")
    except Exception as e:
        core.log(f"[MiniMax] Magpie 额度读不到：{e}")
        return False
    if not win:
        return False
    limit, used = win.get("limit"), win.get("amount")
    if not isinstance(limit, (int, float)) or limit <= 0 or not isinstance(used, (int, float)):
        return False
    remain = max(0.0, float(limit) - float(used))
    core.inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=used, basis=limit,
                  quota_known=True,
                  note=f"与 Magpie 同步 · 已用 {used:.2f} / {limit:.0f} 分")
    core.LEDGER_LINES.append(core._balance_line("MiniMax", credits=remain))
    return True


def minimax_inventory(token):
    """盘查行 + 余额快照；返回剩余总分（拿不到返回 None）。
    优先用 Magpie 的口径（有总量），Magpie 不可用才回退官方接口（只给剩余，不编分母）。"""
    if magpie_minimax_inventory():
        return None
    try:
        info = minimax_call(token, "POST", "/matrix/api/v1/commerce/get_membership_info",
                            body={}, raw=True)
        s = info.get("op_credit_summary") or {}
        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        # 为什么：MiniMax 官方接口只返回 total_remaining_amount（剩余），把它同时当 total 会造出假 100%，因此必须传 total=None 不编分母
        core.inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      unit="分", total=None,
                      remaining=num(s.get("total_remaining_amount")),
                      purchased=num(s.get("purchased_remaining_amount")),
                      gifted=num(s.get("free_remaining_amount")), used=0,
                      quota_known=False,
                      note=f"购买剩余 {s.get('purchased_remaining_amount', '—')} · "
                           f"免费剩余 {s.get('free_remaining_amount', '—')}"
                           "（接口只给剩余、不给总量，不编百分比）")
        remain = num(s.get("total_remaining_amount"))
        if remain is not None:
            core.LEDGER_LINES.append(core._balance_line("MiniMax", credits=remain))
        return remain
    except Exception:
        core.inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app", note="余额读不到")
        return None


def inventory_minimax():
    """给菜单栏实时刷新用：只读余额，不签到。Magpie 优先，官方接口兜底。"""
    if magpie_minimax_inventory():
        return
    try:
        token = minimax_token()
    except Exception as e:
        core.inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      note=str(e), state_text=core.short_state(str(e)))
        return
    minimax_inventory(token)


def collect_minimax():
    """MiniMax Code 每日签到，返回 {name, state, detail}。"""
    try:
        token = minimax_token()
    except RuntimeError as e:
        core.inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      note=str(e), state_text=core.short_state(str(e)))
        return {"name": "MiniMax", "state": "error", "detail": str(e)}
    try:
        panel = minimax_call(token, "GET", "/minimax-cloud/api/v1/signin/status")
    except Exception as e:
        core.inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      note=f"网络错误({e})", state_text="网络")
        return {"name": "MiniMax", "state": "error", "detail": f"网络错误({e})"}
    minimax_inventory(token)   # 快照在盘查函数里记（领完会再读一次覆盖）

    today = next((d for d in panel.get("days") or [] if d.get("is_today")), None)
    if not today:
        return {"name": "MiniMax", "state": "error", "detail": "签到面板里没有今天"}
    day_no = today.get("day_no")
    if today.get("status") == 3:
        core.log(f"[MiniMax] 今日已签到（第 {day_no} 天）")
        return {"name": "MiniMax", "state": "already", "detail": f"今日已签到（第 {day_no} 天）"}
    # 状态 2 实测也能领（2026-10-25 第 2 天状态 2，claim 返回 400 分）；只有 1/2 才去请求
    if today.get("status") not in (1, 2):
        return {"name": "MiniMax", "state": "none", "detail": f"今天不可领（第 {day_no} 天，状态 {today.get('status')}）"}

    try:
        claim = minimax_call(token, "POST", "/minimax-cloud/api/v1/signin/claim", body={})
    except Exception as e:
        return {"name": "MiniMax", "state": "error", "detail": f"领取失败({e})"}
    if claim.get("claim_result") == 2:
        return {"name": "MiniMax", "state": "already", "detail": "今天已经签过"}
    if claim.get("claim_result") != 1:
        return {"name": "MiniMax", "state": "error", "detail": f"领取失败：{str(claim)[:100]}"}

    points = claim.get("points")
    core.log(f"[MiniMax] 第 {claim.get('day_no')} 天签到成功，+{points} 分")
    magpie._magpie_cache_clear()
    minimax_inventory(token)   # 领完重读，快照在盘查函数里记新值
    exp = claim.get("expire_at_ms")
    gid = f"minimax-{claim.get('claim_id')}" if claim.get("claim_id") else f"minimax-{datetime.now():%Y-%m-%d}"
    grant_row = {
        "type": "grant", "service": "MiniMax", "amount": points,
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
    }
    if exp:
        grant_row["expires_at"] = datetime.fromtimestamp(exp / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    core.LEDGER_LINES.append(grant_row)
    return {"name": "MiniMax", "state": "claimed", "detail": f"签到成功（第 {claim.get('day_no')} 天 +{points} 分）"}


def _minimax_error_fallback(say):
    core.inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                       note=f"余额读不到（{say}）")


register_provider(ProviderSpec(
    key="minimax",
    name="MiniMax Code",
    inventory=inventory_minimax,
    collect=collect_minimax,
    collect_name="MiniMax",
    family="MiniMax",
    ledger_name="MiniMax",
    balance_order=30,
    collect_order=30,
    run_inventory_in_main=False,
    collect_error_fallback=_minimax_error_fallback,
    no_expiry_note="暂无未过期的领取记录",
    magpie_affinity=("minimax-code",),
))
