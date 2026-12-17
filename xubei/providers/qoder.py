# -*- coding: utf-8 -*-
"""Qoder 系平台插件：QoderWake 通道 + 桌面端导入账号直连 + 凭据自维护与切换。"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.error

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from .. import core
from ..registry import ProviderSpec, register_provider


QODER_DONE = {"CLAIMED", "ACHIEVEMENT_NOT_COMPLETED", "EXPIRED", "NOT_ELIGIBLE",
              "UNAVAILABLE", "INELIGIBLE", "ENDED", "FINISHED"}

WAKE_DIR = core.HOME / ".qoderwake-cn"
WAKE_DEFAULT_PORT = 19830
QODER_LOG_DIR = core.HOME / "Library" / "Application Support" / "com.qodercn.app.stable" / "logs"
QODER_AUTH_DAT = core.HOME / "Library" / "Application Support" / "com.qodercn.app.stable" / "auth.v1.dat"
QODER_KEYCHAIN = "Qoder CN App Safe Storage"
QODER_OPENAPI = "https://openapi.qoder.com.cn"
QODER_STORE = core.BASE_DIR / ".qoder-accounts.json"
QODER_WAKE_UID = core.BASE_DIR / ".qoder-wake-uid"   # Wake 通道当前是哪个账号（它掉线时直连要替它记台账）
QODER_REFRESH_LOG = core.BASE_DIR / ".qoder-refresh.json"  # 账号续期节流：uid → 上次动作时间（0600，不进 git）


def wake_port():
    info = WAKE_DIR / "run" / "daemon.info.json"
    if info.exists():
        try:
            return int(json.loads(info.read_text())["port"])
        except Exception:
            pass
    pf = WAKE_DIR / "run" / "daemon.port"
    if pf.exists():
        try:
            return int(pf.read_text().strip())
        except ValueError:
            pass
    return WAKE_DEFAULT_PORT

WAKE_BIN = WAKE_DIR / "qoderwake-cn"


def wake_available():
    """Qoder 是否该走 QoderWake 通道。

    QoderWake 只是可选通道之一：二进制不在（卸载了）时走导入账号的 openapi 直连，
    这是正常路径而不是故障，不抛异常、不写「没装」的报错占位行。
    XUPEI_NO_WAKE=1 只用于本机验证「卸载后」的行为，绝不动用户机器上的 Wake。
    """
    return WAKE_BIN.exists() and os.environ.get("XUPEI_NO_WAKE") != "1"


def ensure_wake():
    """确保 QoderWake 本机服务可用，返回 (端口, 是否本次任务启动)。

    直接起它背后的无头守护进程，不开 QoderWake CN.app——那个菜单栏外壳启动时
    会把控制台页在默认浏览器里打开（维护者明确要求不许看到浏览器）。
    """
    port = wake_port()
    if core.port_open(port):
        return port, False
    if not wake_available():
        raise RuntimeError("本机没装 QoderWake，不影响直连账号领取")
    proc = subprocess.Popen([str(WAKE_BIN), "__daemon", "--host", "127.0.0.1", "--port", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    for _ in range(20):
        time.sleep(1)
        if core.port_open(port):
            core.STARTED_PIDS["wake"] = [proc.pid]
            return port, True
        if proc.poll() is not None:
            break
    proc.kill()
    proc.wait()
    raise RuntimeError(f"QoderWake 守护进程起不来（退出码 {proc.poll()}）")


def wake_cookie(port):
    """用 QoderWake 给本机 CLI 留下的明文 token 换一个临时会话。"""
    token_file = WAKE_DIR / ".auth" / "token"
    if not token_file.exists():
        raise RuntimeError("缺少 ~/.qoderwake-cn/.auth/token，请先打开 QoderWake CN 并登录")
    try:
        _, hdrs, _ = core.http(
            f"http://127.0.0.1:{port}/api/frontend-auth/session/bootstrap",
            method="POST", body={},
            headers={"Authorization": f"Bearer {token_file.read_text().strip()}",
                     "X-QoderWake-Frontend-Session-Client": "cli",
                     "Content-Type": "application/json"})
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("QoderWake 掉登录了：打开 QoderWake CN 重新登录一次，之后自动恢复") from e
        raise RuntimeError(f"QoderWake 会话接口 HTTP {e.code}：下一轮会自动重试") from e
    cookie = hdrs.get("set-cookie", "").split(";")[0]
    if not cookie:
        raise RuntimeError("Qoder 自动领掉登录了：打开 QoderWake CN 重新登录一次，之后自动恢复")
    return cookie


def _wake_retry(fn, label, tries=3):
    """QoderWake 偶发 502/504（上游网关抖动，2026-10-24 起出现过）：
    当场退避重试，别把"当天领到"押到 4 小时后的下一轮。5xx 和连不上都重试，最多 3 次。"""
    for i in range(tries):
        try:
            return fn()
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == tries - 1:
                if e.code in (401, 403):
                    raise RuntimeError("QoderWake 掉登录了：打开 QoderWake CN 重新登录一次，之后自动恢复") from e
                raise RuntimeError(f"QoderWake 接口拒绝（HTTP {e.code}）：{e.read().decode('utf-8', 'ignore')[:80]}") from e
            wait = 2 * (i + 1)
            core.log(f"{label} HTTP {e.code}，{wait} 秒后重试（第 {i + 1}/{tries - 1} 次）")
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError) as e:
            if i == tries - 1:
                raise RuntimeError(f"{label} 连不上（{e}）") from e
            wait = 2 * (i + 1)
            core.log(f"{label} 连不上（{e}），{wait} 秒后重试")
            time.sleep(wait)


def wake_get(port, cookie, path):
    def once():
        code, _, body = core.http(f"http://127.0.0.1:{port}{path}", headers={"Cookie": cookie})
        if code != 200:
            raise RuntimeError(f"{path} 返回 HTTP {code}: {str(body)[:160]}")
        if isinstance(body, dict) and not body.get("success", True):
            raise RuntimeError(f"{path} 失败: {str(body)[:160]}")
        return body.get("data", body) if isinstance(body, dict) else body
    return _wake_retry(once, f"Wake GET {path}")


def wake_post(port, cookie, path):
    def once():
        code, _, body = core.http(f"http://127.0.0.1:{port}{path}", method="POST",
                             body={}, headers={"Cookie": cookie, "Content-Type": "application/json"})
        return code, body if isinstance(body, dict) else {"raw": str(body)[:200]}
    code, body = _wake_retry(once, f"Wake POST {path}")
    # 502 重试完还是失败：返回给调用方按"领取未成功"记，不炸整家
    return code, body

def qoder_inventory(usage):
    q = usage.get("qoderUsage") or {}
    add, plan = q.get("addOnQuota") or {}, q.get("userQuota") or {}
    wake_id = q.get("userId") or usage.get("userId") or ""

    def add_desktop_row():
        try:
            inventory_qoder_accounts(wake_id)
        except Exception as e:
            core.log(f"[Qoder] 导入账号读数跳过: {e}")

    if not add:
        core.inventory_add("qoder", "Qoder", "/Applications/Qoder CN.app",
                      note="余额读不到（接口没给加油包）")
        add_desktop_row()
        return
    # 余额要把「套餐（买的）」和「加油包（领的）」加在一起：Qoder 自己也是这么算的
    # （totalUsagePercentage = (套餐用量 + 加油包用量) / (套餐总量 + 加油包总量)）
    add_total = add.get("total") or 0
    plan_total = plan.get("total") or 0
    total = add_total + plan_total
    remain = (add.get("remaining") or 0) + (plan.get("remaining") or 0)
    used = (add.get("used") or 0) + (plan.get("used") or 0)
    if wake_id:
        try:
            QODER_WAKE_UID.write_text(wake_id, encoding="utf-8")
        except OSError:
            pass
    wake_row = next((a for a in qoder_accounts_load() if a.get("uid") == wake_id), None)
    tail = (_qoder_phone_tail(wake_row) if wake_row else "")
    core.inventory_add("qoder", f"Qoder（自动领{' ' + tail if tail else ''}）", "/Applications/Qoder CN.app",
                  unit="分", uid8=wake_id[:8], switchable=bool((wake_row or {}).get("snapshot")),
                  total=total, remaining=remain,
                  purchased=plan_total, gifted=add_total, used=used,
                  purchased_remaining=plan.get("remaining") or 0,
                  gifted_remaining=add.get("remaining") or 0,
                  basis=(plan_total + (add.get("remaining") or 0)) if plan_total > 0 else add_total,
                  note=f"套餐 {plan.get('remaining') or 0}/{plan_total} · 加油包 {add.get('remaining') or 0}/{add_total}")
    add_desktop_row()
    # 台账快照记「套餐+加油包」的合计（旧的只有加油包）。combined 标记让 App 只跟同口径的历史比，
    # 否则买套餐那天会被当成"用掉变少"，日均和够用天数全错
    merged = {"total": total, "used": used, "remaining": remain,
              "percentage": add.get("percentage"), "unit": add.get("unit")}
    who = {"account": wake_id[:8]} if wake_id else {}
    if tail:
        who["account_name"] = tail
    core.LEDGER_LINES.append(core._balance_line("Qoder", add_on=merged, plan=plan, combined=True, **who))


def _when_text(ts):
    if ts is None:
        return "时间未知"
    local, today = ts.astimezone(), datetime.now().astimezone().date()
    return (f"今天 {local:%H:%M}" if local.date() == today
            else f"{local.month}月{local.day}日 {local:%H:%M}")


def qoder_desktop_account():
    """桌面端最近一次在用的账号 id 和那行的时间。只读日志，不碰钥匙串。
    余额改走接口（qoder_direct_usage），这里只回答"现在切到哪个账号了"。"""
    if not QODER_LOG_DIR.exists():
        return None
    try:
        files = sorted((p for p in QODER_LOG_DIR.glob("*/main.log")),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:3]
    except OSError:
        return None
    for f in files:
        try:
            if f.stat().st_size > 12_000_000:
                continue
            lines = f.read_text(errors="ignore").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            a = re.search(r'"accountId":"([^"]+)"', line)
            if not a:
                continue
            t = re.match(r"\[([^\]]+)\]", line)
            ts = None
            try:
                ts = datetime.fromisoformat(t.group(1).replace("Z", "+00:00")) if t else None
                if ts is not None and ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
            except ValueError:
                ts = None
            return {"uid": a.group(1), "at": _when_text(ts)}
    return None


def qoder_desktop_credential(timeout=180):
    """解桌面端登录文件 auth.v1.dat：Electron safeStorage（v10 + AES-128-CBC），
    密钥 = PBKDF2(钥匙串 "Qoder CN App Safe Storage", 'saltysalt', 1003, 16)。
    读钥匙串可能弹系统授权窗：显式导入时给足 180 秒；后台同步用短超时（没授权就跳过，
    绝不把定时任务卡住）。"""
    if not QODER_AUTH_DAT.exists():
        raise RuntimeError("没找到 Qoder 桌面端的登录文件 auth.v1.dat，打开一次 Qoder 登录")
    p = subprocess.run(["security", "find-generic-password", "-w", "-s", QODER_KEYCHAIN],
                       capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError("读不到钥匙串里的 Qoder 口令（授权被拒？再导入一次并点「始终允许」）")
    key = hashlib.pbkdf2_hmac("sha1", p.stdout.strip().encode(), b"saltysalt", 1003, 16)
    raw = QODER_AUTH_DAT.read_bytes()
    if raw[:3] != b"v10":
        raise RuntimeError(f"登录文件前缀不是 v10（{raw[:3]!r}），加密格式变了")
    d = json.loads(unpad(AES.new(key, AES.MODE_CBC, b" " * 16).decrypt(raw[3:]), 16).decode("utf-8"))
    user = d.get("user") or {}
    if not (d.get("token") and user.get("id")):
        raise RuntimeError("登录文件里没有 token 或用户 ID")
    phone = str(user.get("phone") or "")
    return {"uid": user["id"], "name": user.get("name") or "", "token": d["token"],
            "refreshToken": d.get("refreshToken") or "", "expiresAt": d.get("expiresAt") or "",
            # 只存后四位：菜单要靠它分清是哪个手机号登的，全号不进这份文件
            "phoneTail": phone[-4:] if len(phone) >= 4 else "",
            # 切换账号要写回的就是这几个字节：存原始密文（没解开的原文），不额外多一份明文
            "snapshot": base64.b64encode(raw).decode("ascii"),
            "snapshotAt": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"}


def qoder_accounts_load():
    try:
        rows = json.loads(QODER_STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return rows if isinstance(rows, list) else []


# ---------------------------------------------------------------- Qoder 凭据自维护
# 2026-11-25 起续杯自己续期，不再需要每月双击导入：
#   - 桌面端当前登录的账号：只从 auth.v1.dat 同步（桌面端自己会续期；拿它的 refreshToken
#     去刷会把桌面端那条链轮换掉、把使用者踢下线）；
#   - 其它导入账号：用 drt- 设备刷新令牌调 /api/v1/deviceToken/refresh 换新（不碰桌面端）。
# 只有临近到期（默认 10 天内）才动，且每个账号 24 小时最多一次。

def qoder_token_refresh(refresh_token):
    """用 drt- 设备刷新令牌换一对新的 dt-/drt-（新令牌约 30 天，refresh 约一年）。"""
    if not refresh_token:
        raise RuntimeError("账号表里没有 refreshToken")
    _, _, resp = core.http(f"{QODER_OPENAPI}/api/v1/deviceToken/refresh", method="POST",
                      body={"refresh_token": refresh_token},
                      headers={"Accept": "application/json", "Content-Type": "application/json",
                               "User-Agent": "Qoder", "Cosy-ClientType": "10"})
    if not isinstance(resp, dict) or not (resp.get("device_token") and resp.get("refresh_token")):
        raise RuntimeError("刷新接口没返回新令牌")
    return resp


def _qoder_days_left(iso):
    try:
        dt = datetime.fromisoformat(str(iso or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - datetime.now(timezone.utc)).total_seconds() / 86400
    except ValueError:
        return None


def _qoder_refresh_state():
    try:
        d = json.loads(QODER_REFRESH_LOG.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _qoder_refresh_mark(uid):
    st = _qoder_refresh_state()
    st[uid] = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    try:
        core._write_atomic(QODER_REFRESH_LOG, json.dumps(st, ensure_ascii=False, indent=1), mode=0o600)
    except OSError:
        pass


def _qoder_throttled(uid, hours=24):
    last = _qoder_refresh_state().get(uid)
    if not last:
        return False
    try:
        then = datetime.fromisoformat(last.replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - then).total_seconds() < hours * 3600
    except ValueError:
        return False


def maintain_qoder_credentials(min_days=10, desktop_timeout=8):
    """续杯自己维护导入账号的登录态，不再要人工重导。返回人话清单（写日志用）。

    桌面端账号读不到登录文件时**不刷新**它——宁可这条晚点续，也不能把使用者踢下线。
    任何一步失败都不抛异常：本轮照常用旧凭据领取，下一轮再试。
    """
    rows = qoder_accounts_load()
    if not rows:
        return []
    desktop_uid = (qoder_desktop_account() or {}).get("uid") or ""
    notes, changed = [], False
    for a in rows:
        uid = a.get("uid") or ""
        if not uid:
            continue
        left = _qoder_days_left(a.get("expiresAt"))
        if left is not None and left > min_days:
            continue
        if _qoder_throttled(uid):
            continue
        name = _qoder_name_of(uid)
        if uid == desktop_uid:
            try:
                c = qoder_desktop_credential(timeout=desktop_timeout)
            except Exception as e:
                notes.append(f"{name} 桌面端登录文件读不到（{core.human_error(e, 'Qoder')}），这轮先不续")
                continue
            if c.get("uid") != uid:
                continue
            if c.get("token") == a.get("token") and c.get("expiresAt") == a.get("expiresAt"):
                _qoder_refresh_mark(uid)
                continue
            a["token"] = c["token"]
            a["refreshToken"] = c.get("refreshToken") or a.get("refreshToken") or ""
            a["expiresAt"] = c.get("expiresAt") or a.get("expiresAt") or ""
            a["phoneTail"] = c.get("phoneTail") or a.get("phoneTail") or ""
            a["snapshot"] = c.get("snapshot") or a.get("snapshot") or ""
            a["snapshotAt"] = c.get("snapshotAt") or a.get("snapshotAt") or ""
            notes.append(f"{name} 已从桌面端同步（到 {str(a.get('expiresAt'))[:10]}）")
            changed = True
            _qoder_refresh_mark(uid)
            continue
        if not desktop_uid:
            # 认不出桌面端正在用哪个账号时，绝不去刷任何 refreshToken，免得误踢
            notes.append(f"{name} 桌面端账号未知，这轮先不续期")
            continue
        try:
            d = qoder_token_refresh(a.get("refreshToken") or "")
        except Exception as e:
            notes.append(f"{name} 续期失败（{core.human_error(e, 'Qoder')}），这轮先用旧凭据")
            continue
        a["token"] = d["device_token"]
        a["refreshToken"] = d["refresh_token"]
        a["expiresAt"] = d.get("expires_at") or a.get("expiresAt") or ""
        a["refreshExpiresAt"] = d.get("refresh_token_expires_at") or ""
        notes.append(f"{name} 已续期到 {str(a.get('expiresAt'))[:10]}")
        changed = True
        _qoder_refresh_mark(uid)
    if changed:
        core._write_atomic(QODER_STORE, json.dumps(rows, ensure_ascii=False, indent=1), mode=0o600)
    return notes


def import_qoder_desktop():
    """把桌面端当前登录的账号存进本地账号表（0600）。切到另一个账号后再跑一次，两家就都在表里。"""
    c = qoder_desktop_credential()
    rows = [r for r in qoder_accounts_load() if r.get("uid") != c["uid"]]
    rows.append(c)
    core._write_atomic(QODER_STORE, json.dumps(rows, ensure_ascii=False, indent=1), mode=0o600)
    return c


def qoder_api_headers(token):
    return {"Authorization": f"Bearer {token}", "User-Agent": "Qoder", "Accept": "application/json",
            "Cosy-ClientType": "10", "Cosy-Version": "0.3.3", "Cosy-MachineOS": "macos"}


def qoder_direct_get(token, path):
    try:
        _, _, resp = core.http(f"{QODER_OPENAPI}{path}", headers=qoder_api_headers(token))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("凭据已失效，重新导入一次（切到该账号登录再跑导入）") from e
        raise RuntimeError(f"HTTP {e.code}") from e
    except Exception as e:
        raise RuntimeError(f"网络错误({e})") from e
    if not isinstance(resp, dict):
        raise RuntimeError("返回不是 JSON")
    return resp


def qoder_direct_usage(token):
    """GET openapi /api/v2/quota/usage：账号的实时额度，接口原样返回。"""
    return qoder_direct_get(token, "/api/v2/quota/usage")


QODER_APP_NAME = "Qoder CN"
QODER_APP_BIN = "/Applications/Qoder CN.app/Contents/MacOS/"


def qoder_running():
    out = subprocess.run(["pgrep", "-f", QODER_APP_BIN], capture_output=True, text=True)
    return bool(out.stdout.strip())


def quit_qoder(timeout=25):
    """让 Qoder 自己退出（它会在这一步把内存里的登录写回文件，所以必须等它退完再写快照）。"""
    subprocess.run(["osascript", "-e", f'tell application "{QODER_APP_NAME}" to quit'],
                   capture_output=True, text=True, timeout=20)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not qoder_running():
            return True
        time.sleep(0.5)
    return not qoder_running()


def switch_qoder_account(uid_prefix, close_client=False):
    """把 Qoder 桌面端的登录换成账号表里那个：写回导入时存的原始密文快照。
    写之前备份现文件；Qoder 在跑就先让它退干净，否则它退出时会把旧登录覆盖回来。"""
    acct = next((r for r in qoder_accounts_load()
                 if str(r.get("uid", "")).startswith(uid_prefix)), None)
    if not acct:
        raise RuntimeError(f"账号表里没有 uid 以 {uid_prefix} 开头的账号")
    snap = acct.get("snapshot")
    if not snap:
        raise RuntimeError("这个账号没有登录快照：登进它再双击一次导入，就能切换了")
    if not QODER_AUTH_DAT.exists():
        raise RuntimeError("没找到 Qoder 的登录文件，先打开一次 Qoder 登录")
    data = base64.b64decode(snap)
    if data == QODER_AUTH_DAT.read_bytes():
        return {"switched": False, "already": True, "name": acct.get("name") or acct["uid"][:8]}
    if qoder_running():
        if not close_client:
            raise RuntimeError("Qoder 正在运行——它退出时会把旧登录写回去，必须先退出再切（选「退出并切换」我来退它）")
        if not quit_qoder():
            raise RuntimeError("Qoder 没能正常退出，为安全起见没有改写登录文件")
    bak = QODER_AUTH_DAT.with_name(f"{QODER_AUTH_DAT.name}.切换前-{datetime.now():%Y%m%d-%H%M%S}.bak")
    bak.write_bytes(QODER_AUTH_DAT.read_bytes())
    os.chmod(bak, 0o600)
    core._write_bytes_atomic(QODER_AUTH_DAT, data)
    core.log(f"[Qoder] 登录已切换到 {acct.get('name') or acct['uid'][:8]}（原文件备份在 {bak.name}）")
    return {"switched": True, "name": acct.get("name") or acct["uid"][:8],
            "backup": bak.name, "snapshotAt": acct.get("snapshotAt")}


def qoder_accounts_for_switch():
    """给菜单用：账号表里能切的目标（只报 uid 前 8 位、显示名和有没有快照，不外传令牌）。"""
    return [{"uid8": str(r.get("uid", ""))[:8],
             "label": _qoder_label(r),
             "hasSnapshot": bool(r.get("snapshot")),
             "snapshotAt": r.get("snapshotAt") or ""}
            for r in qoder_accounts_load()]


def qoder_direct_claim(token, cid):
    """POST 领取某个活动。4xx 也解析 body（今天已领就是 4xx + 状态），别当网络错误炸掉。"""
    try:
        code, _, resp = core.http(f"{QODER_OPENAPI}/sash/api/v1/me/campaigns/{cid}/claim", method="POST",
                             body={}, headers=qoder_api_headers(token))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        if e.code in (401, 403):
            raise RuntimeError("凭据已失效，重新导入一次") from e
        try:
            resp = json.loads(raw)
        except ValueError:
            raise RuntimeError(f"HTTP {e.code}") from e
        code = e.code
    except Exception as e:
        raise RuntimeError(f"网络错误({e})") from e
    if not isinstance(resp, dict):
        raise RuntimeError("领取返回不是 JSON")
    return code, resp


def collect_qoder_accounts(wake_uid):
    """导入的桌面端账号各自领一遍当天的活动积分（只领 CLAIMABLE 那几条）。
    和「自动领」同一个账号的跳过——那条走 QoderWake，本轮已经领过了。"""
    lines = []
    for a in qoder_accounts_load():
        uid = a.get("uid") or ""
        if not uid or uid == wake_uid:
            continue
        label = _qoder_label(a)
        try:
            camps = qoder_direct_get(a["token"], "/sash/api/v1/me/campaigns?clientType=10")
        except RuntimeError as e:
            lines.append(f"{label} {e}")
            continue
        items = camps.get("campaigns") or []
        todo = [c for c in items if c.get("actionType") == "CLAIM_BENEFIT"
                and str(c.get("claimStatus") or "").upper() == "CLAIMABLE" and c.get("campaignId")]
        if not todo:
            # 文案说「已领过」不说「今日已领」：活动每天 10:00（UTC+8）才刷新，10 点前那笔
            # CLAIMED 是昨天的场次，说「今日已领」会让人以为今天领过了（2026-11-26 核对定时排程后改）
            lines.append(f"{label} {'已领过（每天 10:00 刷新）' if any(c.get('actionType') == 'CLAIM_BENEFIT' for c in items) else '今天没有可领的活动'}")
            continue
        got, failed = 0, []
        for c in todo:
            benefit = c.get("benefit") or {}
            kind, amount = benefit.get("kind"), benefit.get("amount") or 0
            try:
                code, resp = qoder_direct_claim(a["token"], c["campaignId"])
            except RuntimeError as e:
                failed.append(f"{kind} 领取没发出去（{e}）")
                continue
            d = resp.get("data") if isinstance(resp.get("data"), dict) else resp
            status = str(d.get("status") or "").upper()
            core.log(f"[Qoder] 导入账号 {label} 领取 {c.get('campaignKey')} → HTTP {code} {str(resp)[:150]}")
            # 这个接口的成功写法没实测到过（本机没有可领的第二账号）：按 CreditDaddy 的口径
            # 「2xx 且没说失败」算成功，金额从 data.benefit / benefit / 活动列表三处依次找
            amount = ((d.get("benefit") or {}).get("amount")
                      or (resp.get("benefit") or {}).get("amount") or amount)
            ok = (200 <= code < 300 and resp.get("success") is not False
                  and status not in ("FAILED", "REJECTED"))
            if ok:
                kind_upper = str(kind or "").upper()
                claimed_at = d.get("claimedAt") or f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
                acct_name = a.get("phoneTail") or _qoder_phone_tail(a) or uid[:8]
                if not kind_upper or kind_upper == "CREDITS":
                    got += amount or 0
                    core.LEDGER_LINES.append({"type": "grant", "service": "Qoder",
                                         "grant_id": d.get("grantId") or f"openapi-{uid[:8]}-{c['campaignId']}",
                                         "amount": amount,
                                         "claimed_at": claimed_at,
                                         "expires_at": d.get("expiresAt") or (d.get("benefit") or {}).get("expiresAt"),
                                         "account": uid[:8],
                                         "account_name": acct_name})
                else:
                    core.LEDGER_LINES.append({"type": "bonus", "service": "Qoder",
                                         "grant_id": f"openapi-bonus-{uid[:8]}-{d.get('grantId') or c['campaignId']}",
                                         "amount": amount, "unit": "次",
                                         "claimed_at": claimed_at,
                                         "account": uid[:8],
                                         "account_name": acct_name,
                                         "note": f"{kind} 权益"})
            else:
                failed.append(f"{kind} 领取被拒（{str(resp.get('msg') or resp)[:80]}）")
        if got:
            lines.append(f"{label} 领到 {got} 分")
        lines.extend(failed)
    return lines


def _qoder_phone_tail(acct):
    """手机后四位：导入时从登录文件带出来；老记录没存过就查一次 userinfo 并回写账号表（只查一次）。"""
    if acct.get("phoneTail"):
        return acct["phoneTail"]
    try:
        u = qoder_direct_get(acct["token"], "/api/v1/userinfo")
    except RuntimeError:
        return ""
    tail = str(u.get("security_mobile") or "")[-4:]
    if len(tail) == 4:
        acct["phoneTail"] = tail
        rows = [dict(r, phoneTail=tail) if r.get("uid") == acct.get("uid") else r
                for r in qoder_accounts_load()]
        core._write_atomic(QODER_STORE, json.dumps(rows, ensure_ascii=False, indent=1), mode=0o600)
    return tail


def _qoder_name_of(uid):
    """uid → 账号短名（手机后四位优先），台账分账号显示用。"""
    row = next((a for a in qoder_accounts_load() if a.get("uid") == uid), None)
    if not row:
        return (uid or "")[:8]
    return row.get("phoneTail") or (row.get("name") or "")[:12] or uid[:8]


def _qoder_label(acct):
    """行名要短又要分得清：邮箱账号只留 @ 前面那段，没名字用 uid 前 8 位，后面跟上手机后四位。"""
    name = (acct.get("name") or "").strip()
    if "@" in name:
        name = name.split("@")[0]
    tail = acct.get("phoneTail") or ""
    return f"Qoder（{name or str(acct.get('uid', ''))[:8]}{' ' + tail if tail else ''}）"


def _wake_uid():
    """Wake 通道当前是哪个账号。

    装着但掉线时仍返回旧 uid，让直连账号替它补写余额快照（消耗行不冻结）；
    已经卸载 / 禁用时返回空，别再往台账写「自动领通道」这条已退役通道的僵尸余额行。
    """
    if not wake_available():
        return ""
    try:
        return QODER_WAKE_UID.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def inventory_qoder_accounts(wake_id=""):
    """导入过的桌面端账号各一行，额度直连接口实时读（不再用日志里的上次读数）。
    桌面端就在「自动领」那个账号上时不出第二行；在另一个账号但还没导入，才占一行告诉你怎么导。"""
    try:
        for line in maintain_qoder_credentials():
            core.log(f"[Qoder] {line}")
    except Exception as e:
        core.log(f"[Qoder] 凭据续期跳过: {e}")
    active = qoder_desktop_account()
    rows = [a for a in qoder_accounts_load() if a.get("uid") and a["uid"] != wake_id]
    if not rows:
        if active and wake_id and active["uid"] != wake_id:
            core.inventory_add("qoder-hint", "Qoder（桌面端）", "/Applications/Qoder CN.app",
                          quota_known=False, expires=f"桌面端在用 {active['at']}",
                          note="这个账号还没导入：登着它的时候双击项目里的「导入桌面端Qoder账号.command」，之后就能实时看余额")
        return
    for a in rows:
        uid8 = a["uid"][:8]
        a["phoneTail"] = _qoder_phone_tail(a)   # 老记录没存过后四位时查一次并回写，之后不再查
        key, name = f"qoder-{uid8}", _qoder_label(a)
        try:
            u = qoder_direct_usage(a["token"])
        except RuntimeError as e:
            core.inventory_add(key, name, "/Applications/Qoder CN.app",
                          uid8=uid8, switchable=bool(a.get("snapshot")), note=f"读不到（{e}）")
            continue
        add, plan = u.get("addOnQuota") or {}, u.get("userQuota") or {}
        if not add:
            core.inventory_add(key, name, "/Applications/Qoder CN.app", quota_known=False,
                          uid8=uid8, switchable=bool(a.get("snapshot")),
                          note="接口没给加油包额度")
            continue
        add_total, plan_total = add.get("total") or 0, plan.get("total") or 0
        total, remain = add_total + plan_total, (add.get("remaining") or 0) + (plan.get("remaining") or 0)
        used = (add.get("used") or 0) + (plan.get("used") or 0)
        cred = core._cn_date((a.get("expiresAt") or "")[:10]) if a.get("expiresAt") else ""
        # 台账快照：每个导入账号各记一条（2026-11-26 修——原来只记 Wake 绑定的那个，
        # 卸载 Wake 后 _wake_uid() 返回空，一条都不写，消耗行冻结在卸载当天；
        # 配套把 _flush_ledger_lines 的节流键改成 service+account，两账号互不顶掉）
        merged = {"total": total, "used": used, "remaining": remain,
                  "percentage": add.get("percentage"), "unit": add.get("unit")}
        who = {"account": a["uid"][:8]}
        if a.get("phoneTail"):
            who["account_name"] = a["phoneTail"]
        core.LEDGER_LINES.append(core._balance_line("Qoder", add_on=merged, plan=plan, combined=True, **who))
        core.inventory_add(key, name, "/Applications/Qoder CN.app", unit="分",
                      uid8=uid8, switchable=bool(a.get("snapshot")),
                      total=total, remaining=remain,
                      purchased=plan_total, gifted=add_total, used=used,
                      purchased_remaining=plan.get("remaining") or 0,
                      gifted_remaining=add.get("remaining") or 0,
                      basis=(plan_total + (add.get("remaining") or 0)) if plan_total > 0 else add_total,
                      expires=("桌面端在用" if active and active["uid"] == a["uid"] else "桌面端当前不在这个账号")
                              + (f" · 凭据到 {cred}" if cred else ""),
                      note=f"导入账号（直连接口，实时）· 套餐 {plan.get('remaining') or 0}/{plan_total}"
                           f" · 加油包 {add.get('remaining') or 0}/{add_total}")


def inventory_qoder():
    """给菜单栏实时刷新用：只读余额，不领取。"""
    if not wake_available():
        # 卸载 QoderWake 后余额全部来自导入账号的直连接口：不必起停守护进程，
        # 也不留「自动领通道」的读不到占位行。
        inventory_qoder_accounts()
        return
    try:
        port, started = ensure_wake()
        try:
            cookie = wake_cookie(port)
            usage = wake_get(port, cookie, "/api/user/usage")
        finally:
            if started:
                quit_wake()
        qoder_inventory(usage)
    except Exception as e:
        # 不给数字：旧余额抄回来会让人以为"买了积分没到账"（2026-11-13 就是这么被误会的）
        if wake_available():   # 没装 Wake 就不留这张占位行（没装就没得修，留着只会误导）
            msg = core.human_error(e, "Qoder")
            core.inventory_add("qoder", "Qoder（自动领通道）", "/Applications/Qoder CN.app",
                          quota_known=False, note=f"余额读不到（{msg}）",
                          state_text=core.short_state(msg))
        # QoderWake 起不来也要把导入账号的实时额度刷出来（那条链路不依赖 Wake）
        try:
            inventory_qoder_accounts()
        except Exception as e2:
            core.log(f"[Qoder] 导入账号读数跳过: {e2}")


def collect_qoder(port, cookie):
    """领 Qoder 活动积分，返回这一家的结果条目 {name, state, detail}。"""
    fresh, replay, notes, extra = [], [], [], []

    def claim(cid, key, source):
        try:
            code, body = wake_post(port, cookie, f"/api/user/campaigns/{cid}/claim")
        except RuntimeError as e:
            # 重试也救不回来的网关抖动：只记这一笔失败，不炸整家
            core.log(f"[Qoder] {key}（{source}）领取没发出去: {e}")
            notes.append(f"{key} 领取没发出去")
            return False
        d = body.get("data") or {}
        benefit = d.get("benefit") or {}
        kind, amount = benefit.get("kind"), benefit.get("amount")
        if body.get("success") and d.get("status") == "CLAIMED":
            word = "已领过" if d.get("replayed") else "补领"
            (replay if d.get("replayed") else fresh).append(f"{kind}×{amount}")
            core.log(f"[Qoder] {key}（{source}）→ {word} {kind} {amount}")
            # CREDITS 进积分台账（有到期时间才进到期看板）；其它权益（免费调用次数等）
            # 记 bonus 行：查得到领过什么，但单位不是分，不混进"累计已领多少分"。
            if d.get("expiresAt") or kind == "CREDITS":
                core.LEDGER_LINES.append({"type": "grant", "service": "Qoder",
                                     "grant_id": d.get("grantId") or f"qoder-{key}-{datetime.now():%Y-%m-%d}",
                                     "amount": amount, "claimed_at": d.get("claimedAt"),
                                     "expires_at": d.get("expiresAt"),
                                     "account": (wake_uid or "")[:8],
                                     "account_name": _qoder_name_of(wake_uid)})
            if kind and kind != "CREDITS":
                core.LEDGER_LINES.append({"type": "bonus", "service": "Qoder",
                                     "grant_id": f"qoder-bonus-{d.get('grantId') or key}-{datetime.now():%Y-%m-%d}",
                                     "amount": amount, "unit": "次",
                                     "claimed_at": d.get("claimedAt"), "note": f"{kind} 权益"})
            return True
        core.log(f"[Qoder] {key}（{source}）领取未成功: {str(body)[:180]}")
        notes.append(f"{key} 领取被拒")
        return False

    data = wake_get(port, cookie, "/api/user/campaigns")
    campaigns = data.get("campaigns") or []
    wake_uid = str(data.get("uid") or "")   # 台账分账号要用：这是谁领的
    for c in campaigns:
        status = str(c.get("claimStatus") or "").upper()
        cid = c.get("campaignId")
        if cid and status not in QODER_DONE:
            claim(cid, c.get("campaignKey"), "Wake 列表")
    # Wake 的列表按客户端类型把每日 100 积分那条藏起来了（实测），只能从桌面端日志拿当天编号
    if not any((c.get("benefit") or {}).get("kind") == "CREDITS" for c in campaigns):
        hit = qoder_round_fresh() or qoder_round_after_waking_app()
        if not hit:
            notes.append("没拿到当天活动编号")
        else:
            # 即使显示已领过也请求一次：幂等（实测 replayed:true 不重复发放），
            # 为的是把到期时间记进台账——你手动领的那几天也要能看到
            claim(hit[0], hit[1], "桌面端")

    # 另一套活动（如周年庆送免费调用），今天查是空的，有货就顺手领
    try:
        acts = (wake_get(port, cookie, "/api/user/activity") or {}).get("activities") or []
    except Exception as e:
        core.log(f"[Qoder] 活动列表跳过: {e}")
        acts = []
    for a in acts:
        if str(a.get("grantStatus") or a.get("status") or "").upper() in QODER_DONE:
            continue
        aid = a.get("activityId") or a.get("id")
        if aid:
            code, body = wake_post(port, cookie, f"/api/user/activity/claim?activityId={aid}")
            core.log(f"[Qoder] 额外活动 {aid} → HTTP {code} {str(body)[:160]}")
            if body.get("success"):
                ad = body.get("data") or {}
                b = ad.get("benefit") or a.get("benefit") or {}
                kind = str(b.get("kind") or ad.get("kind") or "额外权益")
                amount = b.get("amount") or ad.get("amount") or 0
                fresh.append(f"{kind}×{amount}" if amount else kind)
                core.LEDGER_LINES.append({"type": "grant" if kind.upper() == "CREDITS" else "bonus",
                                     "service": "Qoder",
                                     "grant_id": f"qoder-activity-{aid}-{datetime.now():%Y-%m-%d}",
                                     "amount": amount, "unit": "分" if kind.upper() == "CREDITS" else "次",
                                     "claimed_at": ad.get("claimedAt") or f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                                     "expires_at": ad.get("expiresAt"),
                                     "note": f"活动 {aid}"})

    try:
        usage = wake_get(port, cookie, "/api/user/usage")
        add = (usage.get("qoderUsage") or {}).get("addOnQuota") or {}
        if add:
            notes.append(f"余额 {add.get('remaining')}/{add.get('total')}")
        qoder_inventory(usage)   # 快照在盘查函数里记
        # 导入过的其他 Qoder 账号也领一遍（要知道 Wake 是哪个账号才不会重复领）
        wake_uid = (usage.get("qoderUsage") or {}).get("userId") or usage.get("userId") or ""
        if wake_uid:
            extra = collect_qoder_accounts(wake_uid)
    except RuntimeError as e:
        notes.append(f"余额读不到({e})")
        core.inventory_add("qoder", "Qoder", "/Applications/Qoder CN.app", note=f"余额读不到({e})")

    balance = next((n for n in notes if n.startswith("余额")), "")
    if fresh:
        state, detail = "claimed", "、".join(fresh)
    elif replay:
        state, detail = "already", "、".join(replay)
    else:
        state, detail = "none", "、".join(n for n in notes if not n.startswith("余额"))
    if balance:
        detail = f"{detail}（{balance}）" if detail else balance
    if extra:
        detail = f"{detail}｜其他账号 {'、'.join(extra)}" if detail else f"其他账号 {'、'.join(extra)}"
    return {"name": "Qoder", "state": state, "detail": detail or "今天没有可领的活动"}


# 没装 QoderWake 时，Qoder 这一家的结论只由导入账号的直连结果决定。
# 判据集中在这里：main() 的正常路径和异常兜底共用，别两处各写一套。
QODER_BAD_WORDS = ("失败", "读不到", "被拒", "没发出去", "凭据已失效", "错误")


def qoder_direct_verdict(lines):
    """把各导入账号的直连结果归纳成 (state, detail)。只有真失败才报 error。"""
    if not lines:
        return "error", "没有导入 Qoder 账号：在 Qoder 桌面端登录该账号后双击「导入桌面端Qoder账号.command」"
    bad = any(any(w in s for w in QODER_BAD_WORDS) for s in lines)
    if not bad and any(("领到" in s or "已领过" in s) for s in lines):
        return ("claimed" if any("领到" in s for s in lines) else "already"), "、".join(lines)
    if not bad:
        # 活动结束或还没开：接口正常、只是没东西可领，按「没有可领」算，不报故障
        return "none", "、".join(lines)
    return "error", "、".join(lines)


def collect_qoder_direct_only():
    """没装 QoderWake 的正常路径：两个导入账号各走直连领一遍，只报领没领到。

    不等桌面端刷活动编号（那个编号只给 Wake 列表补漏用），不起停任何守护进程，
    不写「自动领通道」的占位行。这就是卸载 QoderWake CN 后每天走的那条路。
    """
    lines = collect_qoder_accounts("")   # 空 uid = 一个都不跳过，两个账号都领
    try:
        inventory_qoder_accounts()
    except Exception as e:
        core.log(f"[Qoder] 导入账号读数跳过: {e}")
    state, detail = qoder_direct_verdict(lines)
    return {"name": "Qoder", "state": state, "detail": detail}


QODER_APP = Path("/Applications/Qoder CN.app")
QODER_MAIN_BIN = "/Applications/Qoder CN.app/Contents/MacOS/Qoder CN"


def qoder_main_pid():
    """只认桌面端主进程（参数里带 app.asar 的那个），插件宿主和 Helper 不算。"""
    out = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if QODER_MAIN_BIN in line and "app.asar" in line:
            return int(line.split()[0])
    return None


def qoder_credits_round():
    """桌面端日志里当天领取窗口内的积分活动，返回 (id, key) 或 None。"""
    log_root = core.APP_BASE / "com.qodercn.app.stable" / "logs"
    if not log_root.exists():
        return None
    now = time.time()
    runs = sorted((p for p in log_root.iterdir() if p.is_dir()),
                  key=lambda p: p.name, reverse=True)[:2]
    for run in runs:
        for name in ("main.log", "main.1.log"):
            f = run / name
            if not f.exists():
                continue
            try:
                lines = f.read_text(errors="ignore").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                i = line.find("活动状态请求返回")
                if i < 0:
                    continue
                j = line.find("{", i)
                try:
                    payload = json.loads(line[j:]).get("payload") or {}
                except (ValueError, TypeError):
                    continue
                for c in payload.get("campaigns") or []:
                    if (c.get("benefit") or {}).get("kind") != "CREDITS":
                        continue
                    if not (c.get("startAt", 0) <= now < c.get("endAt", 9e18)):
                        continue
                    return c.get("campaignId"), c.get("campaignKey")
                break
    return None


def qoder_cache_round():
    """桌面端 2026-10-23 起不再把活动请求写进 main.log（与版本无关，0.4.9 起就这样），
    但 /me/campaigns 的响应仍留在 Chromium 磁盘缓存里。只看这一轮开始之后写过的缓存文件，不翻历史。"""
    cache = core.APP_BASE / "com.qodercn.app.stable" / "Cache" / "Cache_Data"
    if not cache.exists():
        return None
    now = time.time()
    start = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    if start.timestamp() > now:
        start -= timedelta(days=1)
    try:
        files = sorted((p for p in cache.iterdir() if p.is_file()),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for f in files:
        try:
            if f.stat().st_mtime < start.timestamp() - 60 or f.stat().st_size > 8_000_000:
                continue
            raw = f.read_bytes().decode("utf-8", "ignore")
        except OSError:
            continue
        i = raw.find("/sash/api/v1/me/campaigns{")
        if i < 0:
            continue
        j = raw.find("{", i)
        try:
            payload = json.JSONDecoder().raw_decode(raw[j:])[0]
        except ValueError:
            continue
        for c in payload.get("campaigns") or []:
            if (c.get("benefit") or {}).get("kind") != "CREDITS":
                continue
            if c.get("startAt", 0) <= now < c.get("endAt", 9e18):
                return c.get("campaignId"), c.get("campaignKey")
    return None


def qoder_round_fresh():
    """日志优先（老版本还有），其次新版留下的 Chromium 缓存。"""
    return qoder_credits_round() or qoder_cache_round()


def wait_for_round(timeout=720, step=20):
    """桌面端刷新活动是慢的，10:01 常比它早；在跑就等它写进日志或缓存，没跑就立刻返回。"""
    if not qoder_main_pid():
        return None
    started = time.time()
    deadline = started + timeout
    announced = False
    while True:
        hit = qoder_round_fresh()
        if hit:
            if announced:
                core.log(f"[Qoder] 等了 {int(time.time() - started)} 秒，桌面端刷新出了 {hit[1]}")
            return hit
        if time.time() >= deadline:
            core.log(f"[Qoder] 等满 {timeout // 60} 分钟，桌面端仍没刷新出今天的活动")
            return None
        if not announced:
            core.log(f"[Qoder] 桌面端还没刷新出今天的活动，最多等 {timeout // 60} 分钟")
            announced = True
        time.sleep(step)


def qoder_round_after_waking_app():
    """桌面端今天没跑过时，静默拉起它等它把当天活动写进日志，用完再退出。

    先试 -j 完全隐藏启动；20 秒没等到再试 -g（窗口会出现一下）。
    使用者自己在用的时候绝不开也绝不关。
    """
    if not QODER_APP.exists():
        core.log("[Qoder] 没找到 Qoder CN.app，无法补拿活动编号")
        return None
    if qoder_main_pid():
        core.log("[Qoder] 桌面端正在运行，但日志里没有当天窗口内的积分活动")
        return None
    for flags in (["-g", "-j"], ["-g"]):
        subprocess.run(["open", *flags, str(QODER_APP)], check=False)
        pid = qoder_main_pid()
        for _ in range(10):
            time.sleep(2)
            hit = qoder_round_fresh()
            if hit:
                core.log(f"[Qoder] 用 open {' '.join(flags)} 静默拉起桌面端拿到了当天活动")
                break
        else:
            hit = None
        if hit:
            if pid and pid == qoder_main_pid():
                core.STARTED_PIDS["qoder"] = [pid] + core.pids_matching("Qoder CN.app/Contents/")
                core.quit_app(core.STARTED_PIDS["qoder"], "Qoder 桌面端")
            else:
                core.log("[Qoder] 桌面端进程号变了（使用者可能自己开了），不动它")
            return hit
    core.log("[Qoder] 拉起桌面端 40 秒仍没拿到当天活动")
    return None

def quit_wake():
    """用完就走，不弹确认、不需人工确认后才做。"""
    core.quit_app(core.STARTED_PIDS["wake"], "QoderWake")


def qoder_credentials_health():
    """只读能确切知道到期的 Qoder 导入账号凭据，提前提醒。"""
    out = []
    try:
        accounts = qoder_accounts_load()
    except Exception:
        accounts = []
    for a in accounts:
        raw = str(a.get("expiresAt") or "")
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        days = (dt - datetime.now(timezone.utc)).total_seconds() / 86400
        label = a.get("phoneTail") or (a.get("name") or "账号")[:12]
        out.append({"name": f"Qoder（{label}）", "expires_at": dt.isoformat(),
                    "days": round(days, 1),
                    "hint": "续杯会自动续期；长期没续上就在 Qoder 桌面端登录该账号一次"})
    return out


def collect_qoder_main():
    """main() 调度入口：没装 QoderWake 走直连正常路径；装着时起停 Wake，故障时自动回退直连账号。"""
    started_wake = False
    try:
        if not wake_available():
            # 没装 / 已卸载 QoderWake：两个导入账号各自直连领，是正常路径不是故障。
            # 也不用等桌面端刷活动编号，那条只给 Wake 列表补漏用。
            return collect_qoder_direct_only()
        wait_for_round()   # 放在起 QoderWake 之前：等的这几分钟不用一直占着它的守护进程
        port, started_wake = ensure_wake()
        return collect_qoder(port, wake_cookie(port))
    except Exception as e:
        say = core.human_error(e, "Qoder")
        core.log(f"[Qoder] {say}（原始：{e}）")
        item = {"name": "Qoder", "state": "error", "detail": say}
        # Wake 掉登录不该把健康的直连账号一起拖死：它们照领照读
        try:
            lines = collect_qoder_accounts("")
            inventory_qoder_accounts()
        except Exception as e2:
            core.log(f"[Qoder] 直连账号也读不到: {e2}")
            lines = []
        # 领取通道（QoderWake）坏了、但积分已由直连账号领齐：结论按"已领到"算，
        # 不把整家报成异常；故障本身仍写在明细里，去「今日明细」能看见该做什么。
        # 一条链坏了不许把同一家其它健康链一起报死（手册第六节）。
        # 判据只有一处：qoder_direct_verdict，正常路径和这里共用，别两处各写一套。
        state, direct_detail = qoder_direct_verdict(lines)
        if state in ("claimed", "already"):
            item["state"] = state
            item["detail"] = f"已由直连账号领齐（{say}）｜{direct_detail}"
        elif state == "none":
            item["state"] = "none"
            item["detail"] = direct_detail
        elif lines:
            item["detail"] = say + "｜直连不受影响：" + direct_detail
        # 不给 quota_known 默认 True：否则 _merge_last_numbers 会把几天前的旧余额抄回来当成"上次读数"，
        # 而现在两个导入账号各有实时行，旧数字只会让人以为余额没变（2026-11-13 买积分后看不到就是这类错觉）
        if wake_available():   # 没装 Wake 就不留这张占位行
            core.inventory_add("qoder", "Qoder（自动领通道）", "/Applications/Qoder CN.app",
                               quota_known=False, note=f"余额读不到（{say}）",
                               state_text=core.short_state(say))
        return item
    finally:
        if started_wake:
            quit_wake()


register_provider(ProviderSpec(
    key="qoder",
    name="Qoder",
    inventory=inventory_qoder,
    collect=collect_qoder_main,
    collect_name="Qoder",
    family="Qoder",
    ledger_name="Qoder",
    key_prefix_match=True,
    balance_order=10,
    collect_order=10,
    run_inventory_in_main=False,
    credentials_check=qoder_credentials_health,
    no_expiry_note="暂无未过期的领取记录",
))
