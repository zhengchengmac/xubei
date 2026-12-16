#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每天自动领取 AI 编程工具的免费积分：Qoder 系 + Trae CN + MiniMax Code + CodeBuddy。

Qoder 有两条互不依赖的领取通道：QoderWake CN 的本机服务（装着时才走），
以及桌面端导入账号走 openapi 直连（两个账号各领一遍，不依赖 Qoder 桌面端开着）。
没装 / 卸载 QoderWake CN 也照领，走的是同一套直连接口（2026-11-25 核实）。
Trae 读本地登录态换 token 直连接口。
MiniMax Code 读本地 OAuth 凭据；token 快过期时续期，先写回再领。
WorkBuddy 只读 Magpie 存好的登录令牌直连签到接口（登录与续期都由 Magpie 独占，续杯绝不刷新）。
凭证只在内存中使用，绝不打印、绝不进 git。
"""
import base64
import concurrent.futures
import fcntl
import hashlib
import hmac
import gzip
import html as html_lib
import json
import os
import plistlib
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "领积分.log"
STATUS_FILE = BASE_DIR / "最新状态.txt"
STATUS_JSON = BASE_DIR / "今日状态.json"
LEDGER_FILE = BASE_DIR / "领积分台账.jsonl"
INV_FILE = BASE_DIR / "积分盘查.json"
WORDS = {"claimed": "已领到", "already": "已领过", "none": "没有可领", "idle": "没可领", "error": "失败"}
LEDGER_LINES = []          # 本次运行攒下的台账行，main 结束时一次性落盘
INVENTORY = []             # 积分盘查：每家一条，main 结束时写 积分盘查.json
QUIET = False              # --balance 单家刷新时不写日志
LOCK_FILE = BASE_DIR / ".run.lock"
_lock_handle = None
_STATE_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()
_MAGPIE_LOCK = threading.Lock()
_MAGPIE_QUOTAS_CACHE = {"ts": 0.0, "data": None, "err": None}
LOG_MAX_BYTES = 1_000_000


def acquire_run_lock(wait_seconds=0):
    """同一时间只允许一轮采集：并发跑会抢 QoderWake 端口，后一轮会把 Qoder 记成失败。"""
    global _lock_handle
    deadline = time.time() + wait_seconds
    while True:
        try:
            handle = open(LOCK_FILE, "w")
        except OSError:
            return True          # 锁文件都建不了，别把主流程挡死
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _lock_handle = handle
            return True
        except OSError:
            handle.close()
            if time.time() >= deadline:
                return False
            time.sleep(0.5)
HOME = Path.home()
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PROXIED = urllib.request.build_opener()   # 走系统代理（macOS 会从网络设置里读）

# 已经领过、或本来就没资格领的状态：跳过，不重复请求
QODER_DONE = {"CLAIMED", "ACHIEVEMENT_NOT_COMPLETED", "EXPIRED", "NOT_ELIGIBLE",
              "UNAVAILABLE", "INELIGIBLE", "ENDED", "FINISHED"}

# 余额还剩、但实际跑不了任务的家：菜单折进「已失效 / 读不到」并写明原因。
# 2026-11-24 使用者确认 Kimi「开始任务后不运行」；Kimi 恢复后把这一行删掉即可。
UNUSABLE = {"kimi": "用不了"}


def _cn_date(text):
    """2026-11-15T… 或 10-26 09:00 → 11月15日 / 10月26日 09:00。"""
    m = re.match(r"(?:(\d{4})-)?(\d{1,2})-(\d{1,2})(?:[T ](\d{2}:\d{2}))?", text or "")
    if not m:
        return text or ""
    out = f"{int(m.group(2))}月{int(m.group(3))}日"
    if m.group(4):
        out += f" {m.group(4)}"
    return out


def _days_until(text):
    """把日期/时间字符串换成"还有几天"，解析不了就返回 None。"""
    if not text:
        return None
    s = str(text).strip()
    local_tz = datetime.now().astimezone().tzinfo
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=local_tz)
            return (dt - datetime.now(timezone.utc)).total_seconds() / 86400
        except ValueError:
            continue
    return None


def _rotate_log_if_needed():
    """领积分.log 超过阈值（1 MB）时滚存一份 .1，避免无限增长。"""
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            os.replace(LOG_FILE, LOG_FILE.with_name(f"{LOG_FILE.name}.1"))
    except OSError:
        pass


def log(msg):
    if QUIET:
        return
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    with _LOG_LOCK:
        print(line, flush=True)
        _rotate_log_if_needed()
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# 各家掉登录时该打开哪个软件重登（报错只许说人话 + 怎么办，不许把 HTTP 原文塞进菜单）
RELOGIN_APP = {"Qoder": "Qoder CN", "Trae": "Trae CN",
               "MiniMax": "MiniMax Code", "CodeBuddy": "WorkBuddy", "WorkBuddy": "WorkBuddy"}


def human_error(e, family):
    """把异常翻成一句人话：出了什么事 + 你该做什么。菜单/结论行只出现这种句子。"""
    s = str(e)
    code = getattr(e, "code", None)
    if code is None:
        m = re.search(r"HTTP (?:Error )?(\d{3})", s)
        code = int(m.group(1)) if m else None
    if code in (401, 403) or "Unauthorized" in s or "invalid_grant" in s:
        if family == "Qoder":
            # 直连凭据失效时正确动作是重新导入桌面端登录态，不是去点一个可能已卸载的 Wake
            return "Qoder 直连凭据失效：在 Qoder 桌面端登录该账号，再双击「导入桌面端Qoder账号.command」"
        app = RELOGIN_APP.get(family, family)
        lead = f"{family} 自动领" if app != family else family
        return f"{lead} 掉登录了：打开 {app} 重新登录一次，之后自动恢复"
    if isinstance(e, (urllib.error.URLError, TimeoutError, socket.timeout)) or \
            any(k in s for k in ("timed out", "timeout", "Connection", "连不上", "网络错误")):
        return "网络没连上：不用管，下一轮会自动重试"
    if "不是 JSON" in s or "JSONDecode" in s or "Expecting value" in s:
        return "接口回了看不懂的内容：不用管，下一轮会自动重试"
    # 没匹配上任何已知故障：我们自己抛的 RuntimeError 本来就是中文人话，原样用；
    # 英文 / errno / 技术串一律翻成人话，绝不把 [Errno 1] 这种原文塞进菜单（手册第六节）。
    if not any("\u4e00" <= ch <= "\u9fff" for ch in s):
        return "出了点问题：不用管，下一轮会自动重试（明细看领积分.log）"
    return s[:90]


def short_state(msg):
    """菜单里那一列只放 4~6 个字的短原因；详细原因在 note/日志里。"""
    if "掉登录" in msg:
        return "掉登录"
    if "网络" in msg or "连不上" in msg:
        return "网络"
    return ""


def _write_atomic(path, text, mode=None):
    """先写临时文件再替换：定时任务和手动运行可能同时写，别让菜单栏读到半截 JSON。
    敏感文件传 mode=0o600，建临时文件时就设权限，不留 0644 瞬间窗口。"""
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    if mode is not None:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
    else:
        tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _write_bytes_atomic(path, data, mode=0o600):
    """二进制版原子写（登录文件是密文，不能按文本写）。"""
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _num_or_none(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


FAILED_READS = set()   # 本轮哪些盘查只写到「读不到」；main() 末尾对纯只读的家重试一次


def inventory_add(key, name, app, unit="", total=None, remaining=None,
                  purchased=None, gifted=None, used=None, claimed=None,
                  quota_known=True, expires="", expires_days=None, note="",
                  stale=False, uid8="", switchable=None,
                  purchased_remaining=None, gifted_remaining=None, basis=None,
                  state_text="", current=False):
    row = {"key": key, "name": name, "app": app, "unit": unit,
           "total": _num_or_none(total), "remaining": _num_or_none(remaining),
           "purchased": _num_or_none(purchased), "gifted": _num_or_none(gifted),
           "used": _num_or_none(used), "claimed": _num_or_none(claimed),
           "quota_known": quota_known, "expires": expires,
           "expires_days": _num_or_none(expires_days), "note": note}
    if stale:
        row["stale"] = True
    if current:
        row["current"] = True            # 一家多行里「当前在用」的那个：菜单栏显示这一行（ZCode 双模型）
    if state_text:
        row["state_text"] = state_text     # 菜单直接显示「掉登录/没接口/没接 Go」这种短原因
    if key in UNUSABLE:
        # 余额还有但实际用不了：App 认 usable=false，折进失效区并显示短原因
        row["usable"] = False
        row["state_text"] = row.get("state_text") or UNUSABLE[key]
    # 记下本轮只读盘查失败的 key，让 main() 末尾有机会重试一次；成功写回时清掉
    is_failed = note.startswith("读不到") or note.startswith("余额读不到")
    if uid8:
        row["uid8"] = uid8                 # 菜单栏「切换 Qoder 登录账号」靠它认目标
    if switchable is not None:
        row["switchable"] = switchable     # 有没有登录快照（没快照就切不过去）
    # 两个池子各自的剩余：进度条要分别画蓝（买的）和绿（送的），不能靠 total 反推
    if purchased_remaining is not None:
        row["purchased_remaining"] = _num_or_none(purchased_remaining)
    if gifted_remaining is not None:
        row["gifted_remaining"] = _num_or_none(gifted_remaining)
    # 百分比/进度条的分母：有套餐时 = 套餐总量 + 加油包「还剩的」，
    # 用光的加油包不再计入（否则刚买完套餐会显示只剩三成，2026-11-13 使用者提的）
    if basis is not None:
        row["basis"] = _num_or_none(basis)
    # 同一个 key 只留一行：Trae / MiniMax 领完会重读一次余额，
    # 追加会变成菜单里两行重复（2026-10-29 修）；ZCode 双桶用的是不同 key。
    with _STATE_LOCK:
        if is_failed:
            FAILED_READS.add(key)
        else:
            FAILED_READS.discard(key)
        for i, old in enumerate(INVENTORY):
            if old.get("key") == key:
                INVENTORY[i] = row
                return
        INVENTORY.append(row)


def http(url, method="GET", headers=None, body=None, timeout=25):
    """返回 (状态码, 响应头, 解析后的 body)。强制直连，不走系统代理。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with NO_PROXY.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        code = resp.status
    try:
        return code, hdrs, json.loads(raw)
    except ValueError:
        return code, hdrs, raw


# ---------------------------------------------------------------- Qoder 系
WAKE_DIR = HOME / ".qoderwake-cn"
WAKE_DEFAULT_PORT = 19830
QODER_LOG_DIR = HOME / "Library" / "Application Support" / "com.qodercn.app.stable" / "logs"
QODER_AUTH_DAT = HOME / "Library" / "Application Support" / "com.qodercn.app.stable" / "auth.v1.dat"
QODER_KEYCHAIN = "Qoder CN App Safe Storage"
QODER_OPENAPI = "https://openapi.qoder.com.cn"
QODER_STORE = BASE_DIR / ".qoder-accounts.json"
QODER_WAKE_UID = BASE_DIR / ".qoder-wake-uid"   # Wake 通道当前是哪个账号（它掉线时直连要替它记台账）
QODER_REFRESH_LOG = BASE_DIR / ".qoder-refresh.json"  # 账号续期节流：uid → 上次动作时间（0600，不进 git）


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


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


STARTED_PIDS = {"wake": [], "qoder": []}   # 只记我们自己拉起的进程号


def pids_matching(pattern):
    out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.split()
    return [int(x) for x in out]


def alive_pids(pids):
    if not pids:
        return []
    out = subprocess.run(["ps", "-o", "pid=", "-p", ",".join(map(str, pids))],
                         capture_output=True, text=True).stdout.split()
    return [int(x) for x in out]


def quit_app(pids, label):
    """先 SIGTERM 让它自己收尾，10 秒没退就 SIGKILL。
    只动我们自己拉起的进程号，使用者自己在用的实例不在名单里。
    不用 AppleScript quit：对无界面 App 会卡到 AppleEvent 超时（实测 120 秒）。"""
    for pid in alive_pids(pids):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    for _ in range(5):
        time.sleep(2)
        if not alive_pids(pids):
            log(f"{label} 已退出")
            return
    hard = alive_pids(pids)
    for pid in hard:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    log(f"{label} 没响应 SIGTERM，已强制结束进程 {hard}")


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
    if port_open(port):
        return port, False
    if not wake_available():
        raise RuntimeError("本机没装 QoderWake，不影响直连账号领取")
    proc = subprocess.Popen([str(WAKE_BIN), "__daemon", "--host", "127.0.0.1", "--port", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    for _ in range(20):
        time.sleep(1)
        if port_open(port):
            STARTED_PIDS["wake"] = [proc.pid]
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
        _, hdrs, _ = http(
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
            log(f"{label} HTTP {e.code}，{wait} 秒后重试（第 {i + 1}/{tries - 1} 次）")
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError) as e:
            if i == tries - 1:
                raise RuntimeError(f"{label} 连不上（{e}）") from e
            wait = 2 * (i + 1)
            log(f"{label} 连不上（{e}），{wait} 秒后重试")
            time.sleep(wait)


def wake_get(port, cookie, path):
    def once():
        code, _, body = http(f"http://127.0.0.1:{port}{path}", headers={"Cookie": cookie})
        if code != 200:
            raise RuntimeError(f"{path} 返回 HTTP {code}: {str(body)[:160]}")
        if isinstance(body, dict) and not body.get("success", True):
            raise RuntimeError(f"{path} 失败: {str(body)[:160]}")
        return body.get("data", body) if isinstance(body, dict) else body
    return _wake_retry(once, f"Wake GET {path}")


def wake_post(port, cookie, path):
    def once():
        code, _, body = http(f"http://127.0.0.1:{port}{path}", method="POST",
                             body={}, headers={"Cookie": cookie, "Content-Type": "application/json"})
        return code, body if isinstance(body, dict) else {"raw": str(body)[:200]}
    code, body = _wake_retry(once, f"Wake POST {path}")
    # 502 重试完还是失败：返回给调用方按"领取未成功"记，不炸整家
    return code, body


def _balance_line(service, credits=None, **extra):
    """台账的每日余额快照行。at 是当天时刻（HH:MM）：前台高频刷新也要写快照时，
    靠它做间隔节流，别把台账刷爆。"""
    line = {"type": "balance", "service": service,
            "date": f"{datetime.now():%Y-%m-%d}", "at": f"{datetime.now():%H:%M}"}
    if credits is not None:
        line["credits"] = credits
    line.update(extra)
    return line


def qoder_inventory(usage):
    q = usage.get("qoderUsage") or {}
    add, plan = q.get("addOnQuota") or {}, q.get("userQuota") or {}
    wake_id = q.get("userId") or usage.get("userId") or ""

    def add_desktop_row():
        try:
            inventory_qoder_accounts(wake_id)
        except Exception as e:
            log(f"[Qoder] 导入账号读数跳过: {e}")

    if not add:
        inventory_add("qoder", "Qoder", "/Applications/Qoder CN.app",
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
    inventory_add("qoder", f"Qoder（自动领{' ' + tail if tail else ''}）", "/Applications/Qoder CN.app",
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
    LEDGER_LINES.append(_balance_line("Qoder", add_on=merged, plan=plan, combined=True, **who))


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
    _, _, resp = http(f"{QODER_OPENAPI}/api/v1/deviceToken/refresh", method="POST",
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
        _write_atomic(QODER_REFRESH_LOG, json.dumps(st, ensure_ascii=False, indent=1), mode=0o600)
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
                notes.append(f"{name} 桌面端登录文件读不到（{human_error(e, 'Qoder')}），这轮先不续")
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
            notes.append(f"{name} 续期失败（{human_error(e, 'Qoder')}），这轮先用旧凭据")
            continue
        a["token"] = d["device_token"]
        a["refreshToken"] = d["refresh_token"]
        a["expiresAt"] = d.get("expires_at") or a.get("expiresAt") or ""
        a["refreshExpiresAt"] = d.get("refresh_token_expires_at") or ""
        notes.append(f"{name} 已续期到 {str(a.get('expiresAt'))[:10]}")
        changed = True
        _qoder_refresh_mark(uid)
    if changed:
        _write_atomic(QODER_STORE, json.dumps(rows, ensure_ascii=False, indent=1), mode=0o600)
    return notes


def import_qoder_desktop():
    """把桌面端当前登录的账号存进本地账号表（0600）。切到另一个账号后再跑一次，两家就都在表里。"""
    c = qoder_desktop_credential()
    rows = [r for r in qoder_accounts_load() if r.get("uid") != c["uid"]]
    rows.append(c)
    _write_atomic(QODER_STORE, json.dumps(rows, ensure_ascii=False, indent=1), mode=0o600)
    return c


def qoder_api_headers(token):
    return {"Authorization": f"Bearer {token}", "User-Agent": "Qoder", "Accept": "application/json",
            "Cosy-ClientType": "10", "Cosy-Version": "0.3.3", "Cosy-MachineOS": "macos"}


def qoder_direct_get(token, path):
    try:
        _, _, resp = http(f"{QODER_OPENAPI}{path}", headers=qoder_api_headers(token))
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
    _write_bytes_atomic(QODER_AUTH_DAT, data)
    log(f"[Qoder] 登录已切换到 {acct.get('name') or acct['uid'][:8]}（原文件备份在 {bak.name}）")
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
        code, _, resp = http(f"{QODER_OPENAPI}/sash/api/v1/me/campaigns/{cid}/claim", method="POST",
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
            log(f"[Qoder] 导入账号 {label} 领取 {c.get('campaignKey')} → HTTP {code} {str(resp)[:150]}")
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
                    LEDGER_LINES.append({"type": "grant", "service": "Qoder",
                                         "grant_id": d.get("grantId") or f"openapi-{uid[:8]}-{c['campaignId']}",
                                         "amount": amount,
                                         "claimed_at": claimed_at,
                                         "expires_at": d.get("expiresAt") or (d.get("benefit") or {}).get("expiresAt"),
                                         "account": uid[:8],
                                         "account_name": acct_name})
                else:
                    LEDGER_LINES.append({"type": "bonus", "service": "Qoder",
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
        _write_atomic(QODER_STORE, json.dumps(rows, ensure_ascii=False, indent=1), mode=0o600)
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
            log(f"[Qoder] {line}")
    except Exception as e:
        log(f"[Qoder] 凭据续期跳过: {e}")
    active = qoder_desktop_account()
    rows = [a for a in qoder_accounts_load() if a.get("uid") and a["uid"] != wake_id]
    if not rows:
        if active and wake_id and active["uid"] != wake_id:
            inventory_add("qoder-hint", "Qoder（桌面端）", "/Applications/Qoder CN.app",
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
            inventory_add(key, name, "/Applications/Qoder CN.app",
                          uid8=uid8, switchable=bool(a.get("snapshot")), note=f"读不到（{e}）")
            continue
        add, plan = u.get("addOnQuota") or {}, u.get("userQuota") or {}
        if not add:
            inventory_add(key, name, "/Applications/Qoder CN.app", quota_known=False,
                          uid8=uid8, switchable=bool(a.get("snapshot")),
                          note="接口没给加油包额度")
            continue
        add_total, plan_total = add.get("total") or 0, plan.get("total") or 0
        total, remain = add_total + plan_total, (add.get("remaining") or 0) + (plan.get("remaining") or 0)
        used = (add.get("used") or 0) + (plan.get("used") or 0)
        cred = _cn_date((a.get("expiresAt") or "")[:10]) if a.get("expiresAt") else ""
        # 台账快照：每个导入账号各记一条（2026-11-26 修——原来只记 Wake 绑定的那个，
        # 卸载 Wake 后 _wake_uid() 返回空，一条都不写，消耗行冻结在卸载当天；
        # 配套把 _flush_ledger_lines 的节流键改成 service+account，两账号互不顶掉）
        merged = {"total": total, "used": used, "remaining": remain,
                  "percentage": add.get("percentage"), "unit": add.get("unit")}
        who = {"account": a["uid"][:8]}
        if a.get("phoneTail"):
            who["account_name"] = a["phoneTail"]
        LEDGER_LINES.append(_balance_line("Qoder", add_on=merged, plan=plan, combined=True, **who))
        inventory_add(key, name, "/Applications/Qoder CN.app", unit="分",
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
            msg = human_error(e, "Qoder")
            inventory_add("qoder", "Qoder（自动领通道）", "/Applications/Qoder CN.app",
                          quota_known=False, note=f"余额读不到（{msg}）",
                          state_text=short_state(msg))
        # QoderWake 起不来也要把导入账号的实时额度刷出来（那条链路不依赖 Wake）
        try:
            inventory_qoder_accounts()
        except Exception as e2:
            log(f"[Qoder] 导入账号读数跳过: {e2}")


def collect_qoder(port, cookie):
    """领 Qoder 活动积分，返回这一家的结果条目 {name, state, detail}。"""
    fresh, replay, notes, extra = [], [], [], []

    def claim(cid, key, source):
        try:
            code, body = wake_post(port, cookie, f"/api/user/campaigns/{cid}/claim")
        except RuntimeError as e:
            # 重试也救不回来的网关抖动：只记这一笔失败，不炸整家
            log(f"[Qoder] {key}（{source}）领取没发出去: {e}")
            notes.append(f"{key} 领取没发出去")
            return False
        d = body.get("data") or {}
        benefit = d.get("benefit") or {}
        kind, amount = benefit.get("kind"), benefit.get("amount")
        if body.get("success") and d.get("status") == "CLAIMED":
            word = "已领过" if d.get("replayed") else "补领"
            (replay if d.get("replayed") else fresh).append(f"{kind}×{amount}")
            log(f"[Qoder] {key}（{source}）→ {word} {kind} {amount}")
            # CREDITS 进积分台账（有到期时间才进到期看板）；其它权益（免费调用次数等）
            # 记 bonus 行：查得到领过什么，但单位不是分，不混进"累计已领多少分"。
            if d.get("expiresAt") or kind == "CREDITS":
                LEDGER_LINES.append({"type": "grant", "service": "Qoder",
                                     "grant_id": d.get("grantId") or f"qoder-{key}-{datetime.now():%Y-%m-%d}",
                                     "amount": amount, "claimed_at": d.get("claimedAt"),
                                     "expires_at": d.get("expiresAt"),
                                     "account": (wake_uid or "")[:8],
                                     "account_name": _qoder_name_of(wake_uid)})
            if kind and kind != "CREDITS":
                LEDGER_LINES.append({"type": "bonus", "service": "Qoder",
                                     "grant_id": f"qoder-bonus-{d.get('grantId') or key}-{datetime.now():%Y-%m-%d}",
                                     "amount": amount, "unit": "次",
                                     "claimed_at": d.get("claimedAt"), "note": f"{kind} 权益"})
            return True
        log(f"[Qoder] {key}（{source}）领取未成功: {str(body)[:180]}")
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
        log(f"[Qoder] 活动列表跳过: {e}")
        acts = []
    for a in acts:
        if str(a.get("grantStatus") or a.get("status") or "").upper() in QODER_DONE:
            continue
        aid = a.get("activityId") or a.get("id")
        if aid:
            code, body = wake_post(port, cookie, f"/api/user/activity/claim?activityId={aid}")
            log(f"[Qoder] 额外活动 {aid} → HTTP {code} {str(body)[:160]}")
            if body.get("success"):
                ad = body.get("data") or {}
                b = ad.get("benefit") or a.get("benefit") or {}
                kind = str(b.get("kind") or ad.get("kind") or "额外权益")
                amount = b.get("amount") or ad.get("amount") or 0
                fresh.append(f"{kind}×{amount}" if amount else kind)
                LEDGER_LINES.append({"type": "grant" if kind.upper() == "CREDITS" else "bonus",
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
        inventory_add("qoder", "Qoder", "/Applications/Qoder CN.app", note=f"余额读不到({e})")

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
        log(f"[Qoder] 导入账号读数跳过: {e}")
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
    log_root = APP_BASE / "com.qodercn.app.stable" / "logs"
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
    cache = APP_BASE / "com.qodercn.app.stable" / "Cache" / "Cache_Data"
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
                log(f"[Qoder] 等了 {int(time.time() - started)} 秒，桌面端刷新出了 {hit[1]}")
            return hit
        if time.time() >= deadline:
            log(f"[Qoder] 等满 {timeout // 60} 分钟，桌面端仍没刷新出今天的活动")
            return None
        if not announced:
            log(f"[Qoder] 桌面端还没刷新出今天的活动，最多等 {timeout // 60} 分钟")
            announced = True
        time.sleep(step)


def qoder_round_after_waking_app():
    """桌面端今天没跑过时，静默拉起它等它把当天活动写进日志，用完再退出。

    先试 -j 完全隐藏启动；20 秒没等到再试 -g（窗口会出现一下）。
    使用者自己在用的时候绝不开也绝不关。
    """
    if not QODER_APP.exists():
        log("[Qoder] 没找到 Qoder CN.app，无法补拿活动编号")
        return None
    if qoder_main_pid():
        log("[Qoder] 桌面端正在运行，但日志里没有当天窗口内的积分活动")
        return None
    for flags in (["-g", "-j"], ["-g"]):
        subprocess.run(["open", *flags, str(QODER_APP)], check=False)
        pid = qoder_main_pid()
        for _ in range(10):
            time.sleep(2)
            hit = qoder_round_fresh()
            if hit:
                log(f"[Qoder] 用 open {' '.join(flags)} 静默拉起桌面端拿到了当天活动")
                break
        else:
            hit = None
        if hit:
            if pid and pid == qoder_main_pid():
                STARTED_PIDS["qoder"] = [pid] + pids_matching("Qoder CN.app/Contents/")
                quit_app(STARTED_PIDS["qoder"], "Qoder 桌面端")
            else:
                log("[Qoder] 桌面端进程号变了（使用者可能自己开了），不动它")
            return hit
    log("[Qoder] 拉起桌面端 40 秒仍没拿到当天活动")
    return None


# ---------------------------------------------------------------- Trae CN
APP_BASE = HOME / "Library" / "Application Support"
# 登录与令牌刷新由 Magpie 的 trae 插件独占，续杯只读 plugin-auth.json 里的 access token
# （请求照官方客户端：Cloud-IDE-JWT + x-device-id），绝不登录、不刷新、不写回。
TRAE_API = "https://api.trae.cn/trae/api/v2/ug/checkin_credits"
TRAE_USAGE_API = "https://api.trae.cn/trae/api/v2/pay/ide_user_ent_usage"


def _trae_label(rec):
    return str(rec.get("accountId") or "").strip() or "Trae"


def _trae_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = _trae_label(rec)
    acct = "" if primary else magpie_account_id(rec)
    return ("trae" if primary else f"trae-{acct}"), acct, (f"Trae CN（{label}）" if label else "Trae CN")


def _trae_api(rec, url, payload=None):
    headers = {"Authorization": f"Cloud-IDE-JWT {rec['access']}",
               "Content-Type": "application/json",
               "x-device-id": str(rec.get("deviceId") or "")}
    _, _, body = http(url, method="POST", headers=headers,
                      body={"req_source": 1} if payload is None else payload)
    if not isinstance(body, dict):
        raise RuntimeError("Trae 接口返回不是 JSON")
    return body.get("data", body) if "data" in body else body


def _trae_usage(rec):
    """账户总余额（含每月登录赠送、签到奖励等所有还在账上的分）。
    签到接口的 credits 只是「签到那一份额外」，不代表账户余额——
    2026-11-24 使用者反馈菜单显示 100、实际应该是四千左右，才找到这个接口。"""
    st = _trae_api(rec, TRAE_USAGE_API, {"require_usage": True, "req_source": 1})
    return st if isinstance(st, dict) else {}


def _trae_inventory(key, name, acct, rec, st, usage=None):
    extra = st.get("credits") or 0
    bal = (usage or {}).get("total_balance")
    summary = (usage or {}).get("usage_summary") or {}
    if isinstance(bal, (int, float)):
        inventory_add(key, name, "/Applications/Trae CN.app",
                      unit="分", total=summary.get("total_amount") or bal,
                      remaining=bal, used=summary.get("consumed_amount"),
                      quota_known=False, expires="接口未提供有效期",
                      note=f"账户总余额（含每月赠送和签到那份额外 {extra} 分）")
        # combined=true = 合计口径：App 只跟同口径快照比日均，别拿旧的「签到那份额外」
        # 当起点，否则 100 → 4068 会被算成"余额变多"，日均那行永远出不来
        line = _balance_line("Trae", credits=bal, combined=True)
        if acct:
            line["account"], line["account_name"] = acct, _trae_label(rec)
        LEDGER_LINES.append(line)
        return
    # 总额度接口失败：这一轮只报签到那份，不写余额快照，免得把台账口径搅乱
    inventory_add(key, name, "/Applications/Trae CN.app",
                  unit="分", total=extra, remaining=extra, purchased=0,
                  gifted=extra, used=0, quota_known=False,
                  expires="接口未提供有效期",
                  note=f"只读到签到那份额外 {st.get('extra_credits', 0)}，总额度接口没返回")


def _inventory_trae_one(rec, primary=True):
    """一个账号的盘查行：只读余额，不签到。"""
    key, acct, name = _trae_ids(rec, primary)
    try:
        st = _trae_api(rec, f"{TRAE_API}/status")
    except RuntimeError as e:
        inventory_add(key, name, "/Applications/Trae CN.app", note=f"读不到（{e}）")
        return
    usage = {}
    try:
        usage = _trae_usage(rec)
    except Exception as e:
        log(f"[Trae] 总余额接口读不到（签到接口正常）: {e}")
    _trae_inventory(key, name, acct, rec, st, usage)


def inventory_trae():
    """给菜单栏实时刷新用：Magpie 里每个 Trae 账号各一行，只读余额，不签到。"""
    try:
        recs = magpie_auth_all("trae-cn")
    except RuntimeError as e:
        inventory_add("trae", "Trae CN", "/Applications/Trae CN.app", note=f"读不到（{e}）")
        return
    for i, rec in enumerate(recs):
        _inventory_trae_one(rec, primary=(i == 0))


def _collect_trae_one(rec, primary=True):
    """一个账号的每日签到，返回 {name, state, detail}。"""
    label = _trae_label(rec)
    key, acct, name = _trae_ids(rec, primary)
    try:
        st = _trae_api(rec, f"{TRAE_API}/status")
    except RuntimeError as e:
        inventory_add(key, name, "/Applications/Trae CN.app", note=f"网络错误({e})")
        return {"name": label, "state": "error", "detail": f"网络错误({e})"}
    usage = {}
    try:
        usage = _trae_usage(rec)
    except Exception as e:
        log(f"[Trae] 总余额接口读不到（签到接口正常）: {e}")
    _trae_inventory(key, name, acct, rec, st, usage)   # 快照在盘查函数里记
    before = st.get("credits") or 0

    if st.get("checked_in"):
        log(f"[Trae] {label} 今日已签到，积分 {st.get('credits')}")
        return {"name": label, "state": "already", "detail": f"今日已签到（{st.get('credits')} 分）"}
    if not st.get("enable"):
        if st.get("code") == 1001:
            return {"name": label, "state": "error", "detail": "登录已过期，等 Magpie 刷新或重登"}
        return {"name": label, "state": "none", "detail": "签到不可用"}
    try:
        claim = _trae_api(rec, f"{TRAE_API}/claim")
    except Exception as e:
        return {"name": label, "state": "error", "detail": f"领取失败({e})"}
    if claim.get("code") != 0:
        return {"name": label, "state": "error",
                "detail": f"领取失败：{claim.get('message') or str(claim)[:100]}"}
    try:
        st2 = _trae_api(rec, f"{TRAE_API}/status")
        try:
            usage2 = _trae_usage(rec)
        except Exception:
            usage2 = {}
        _trae_inventory(key, name, acct, rec, st2, usage2)   # 领完重读，快照在盘查函数里记新值
        after = st2.get("credits")
    except Exception:
        after = "?"
    # Trae 签到接口不给到期时间：只记"领过多少分"，不写 expires_at，就不会进到期看板。
    # 发放额先从 claim 返回里找，找不到用签到接口返回的当日奖励，最后才用余额差兜底。
    # status.credits 是"签到那份额外"，不是账户总余额；2026-11-25 实测领前领后都是 100，
    # 只看差值会错误记成 0。
    cd = claim.get("data") if isinstance(claim.get("data"), dict) else {}
    got = 0
    for v in (claim.get("amount"), claim.get("credits"), cd.get("amount"),
              after, before, (after - before) if isinstance(after, (int, float)) else None):
        try:
            n = float(v) if v is not None else 0
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            got = int(n)
            break
    gid = f"trae-checkin-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}"
    line = {"type": "grant", "service": "Trae", "grant_id": gid, "amount": got,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"}
    if acct:
        line["account"], line["account_name"] = acct, label
    LEDGER_LINES.append(line)
    log(f"[Trae] {label} 签到成功，积分 {after}（本轮记 {got} 分进台账）")
    return {"name": label, "state": "claimed",
            "detail": f"签到成功（+{got} 分，余额 {after}）" if got else f"签到成功（余额 {after}）"}


def collect_trae():
    """Magpie 里每个 Trae 账号各签一次，汇总成一条 {name, state, detail}。"""
    try:
        recs = magpie_auth_all("trae-cn")
    except RuntimeError as e:
        return {"name": "Trae", "state": "error", "detail": str(e)}
    return _merge_account_items("Trae", [_collect_trae_one(rec, primary=(i == 0))
                                         for i, rec in enumerate(recs)])


# ---------------------------------------------------------------- MiniMax Code
MINIMAX_AUTH = HOME / ".minimax" / "auth" / "prod" / "cn" / "mcode-public" / "auth.json"
MINIMAX_STATE = MINIMAX_AUTH.parent / "auth-state.json"
MINIMAX_CONFIG = HOME / "Library" / "Application Support" / "MiniMax" / "minimax-agent-cn-config.json"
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


def _write_private(path, text):
    """同目录临时文件 + 原子替换，权限保持 0600（App 会检查权限，松了它就不认）。
    写之前先把原文件备份成 .bak（同样 0600）：这些是登录凭据，写坏了账号就掉线，
    2026-10-24 MiniMax 那次 refresh 事故就是这么来的——留一份旧凭据至少能救回来。"""
    if path.exists():
        bak = path.with_name(path.name + ".bak")
        try:
            _copy_private(path, bak)
        except OSError:
            pass          # 备份失败不拦着写：原文件可能本来就不在（首次运行）
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _copy_private(src, dst):
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out, open(src, "rb") as inn:
        out.write(inn.read())
    os.chmod(dst, 0o600)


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
                    log("[MiniMax] 过期锁目录删不掉，按无人持有继续")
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
            with NO_PROXY.open(req, timeout=25) as resp:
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
        _write_private(MINIMAX_AUTH, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        state.update({"status": "authenticated", "generation": generation,
                      "expiresAtMs": rec["expiresAtMs"]})
        _write_private(MINIMAX_STATE, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        log("[MiniMax] 登录态快过期，已续期并把新凭据写回")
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
    code, _, data = http(f"{MINIMAX_API}{path}?{minimax_query()}", method=method,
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
        win = magpie_quota_window("minimax-code", "Credits")
    except Exception as e:
        log(f"[MiniMax] Magpie 额度读不到：{e}")
        return False
    if not win:
        return False
    limit, used = win.get("limit"), win.get("amount")
    if not isinstance(limit, (int, float)) or limit <= 0 or not isinstance(used, (int, float)):
        return False
    remain = max(0.0, float(limit) - float(used))
    inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=used, basis=limit,
                  quota_known=True,
                  note=f"与 Magpie 同步 · 已用 {used:.2f} / {limit:.0f} 分")
    LEDGER_LINES.append(_balance_line("MiniMax", credits=remain))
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
        inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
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
            LEDGER_LINES.append(_balance_line("MiniMax", credits=remain))
        return remain
    except Exception:
        inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app", note="余额读不到")
        return None


def inventory_minimax():
    """给菜单栏实时刷新用：只读余额，不签到。Magpie 优先，官方接口兜底。"""
    if magpie_minimax_inventory():
        return
    try:
        token = minimax_token()
    except Exception as e:
        inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      note=str(e), state_text=short_state(str(e)))
        return
    minimax_inventory(token)


def collect_minimax():
    """MiniMax Code 每日签到，返回 {name, state, detail}。"""
    try:
        token = minimax_token()
    except RuntimeError as e:
        inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      note=str(e), state_text=short_state(str(e)))
        return {"name": "MiniMax", "state": "error", "detail": str(e)}
    try:
        panel = minimax_call(token, "GET", "/minimax-cloud/api/v1/signin/status")
    except Exception as e:
        inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      note=f"网络错误({e})", state_text="网络")
        return {"name": "MiniMax", "state": "error", "detail": f"网络错误({e})"}
    minimax_inventory(token)   # 快照在盘查函数里记（领完会再读一次覆盖）

    today = next((d for d in panel.get("days") or [] if d.get("is_today")), None)
    if not today:
        return {"name": "MiniMax", "state": "error", "detail": "签到面板里没有今天"}
    day_no = today.get("day_no")
    if today.get("status") == 3:
        log(f"[MiniMax] 今日已签到（第 {day_no} 天）")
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
    log(f"[MiniMax] 第 {claim.get('day_no')} 天签到成功，+{points} 分")
    _magpie_cache_clear()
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
    LEDGER_LINES.append(grant_row)
    return {"name": "MiniMax", "state": "claimed", "detail": f"签到成功（第 {claim.get('day_no')} 天 +{points} 分）"}


# ---------------------------------------------------------------- WorkBuddy（只读 Magpie 凭据签到 + 额度）
# 登录与令牌刷新由 Magpie 的 workbuddy 插件独占，续杯只读 ~/.config/magpie/plugin-auth.json 里的
# access token，绝不登录、不刷新、不写回。Magpie 里接了几个账号就几个账号各签一次、各出一行。
WB_API = "https://copilot.tencent.com"
WB_GROWTH = "https://www.workbuddy.cn"   # 成长计划（猫猫旅行）只在这个域名，令牌三个域名通用（实测）
WB_UA = "WorkBuddy/5.13.1"               # 不带 UA 会被 WAF 拒 403
# 国际版（WorkBuddy AI）是另一套站点：主机和客户端版本都不同，接口路径一样
WB_HOSTS = {"workbuddy": WB_API, "workbuddy-ai": "https://www.workbuddy.ai"}
WB_UAS = {"workbuddy": WB_UA, "workbuddy-ai": "WorkBuddy/5.12.4"}
WB_APPS = {"workbuddy": "/Applications/WorkBuddy.app",
           "workbuddy-ai": "/Applications/WorkBuddy AI.app"}


def _workbuddy_accounts():
    """Magpie 里全部 WorkBuddy 账号：国内版（workbuddy）+ 国际版（workbuddy-ai），国内在前。
    每条记录带一个 _prov 字段，后面的接口按它选主机、UA 和图标。"""
    out = []
    for prov in ("workbuddy", "workbuddy-ai"):
        try:
            out.extend(dict(r, _prov=prov) for r in magpie_auth_all(prov))
        except RuntimeError:
            continue      # 这一家没登录就跳过
    return out


def workbuddy_call(rec, path, body=None, method="POST", host=None):
    """用 Magpie 存的那份登录打 WorkBuddy 接口，返回 (code, data)。
    接口同时用 HTTP 状态码和 body 里的 code 表达结果（今天已签到就是 HTTP 400 + code 10001），
    所以 4xx 也要把 body 解出来。令牌只读：过期就如实说等 Magpie 刷新，绝不自己续期。"""
    prov = rec.get("_prov") or "workbuddy"
    base = host or WB_HOSTS.get(prov, WB_API)
    try:
        code, _, resp = http(base + path, method=method, body=(None if method == "GET" else body or {}),
                             headers={"Authorization": f"Bearer {rec['access']}",
                                      "User-Agent": WB_UAS.get(prov, WB_UA),
                                      "X-User-Id": str(rec.get("uid") or ""),
                                      "X-Domain": str(rec.get("domain") or "www.workbuddy.cn"),
                                      "X-Product": "SaaS", "X-IDE-Type": "WorkBuddy",
                                      "Content-Type": "application/json",
                                      "Accept": "application/json"})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        if e.code in (401, 403):
            # 403 带业务 msg 的是「这家不让你做这件事」（如没领养猫猫），不是登录过期，别混为一谈
            msg = ""
            try:
                msg = str(json.loads(raw).get("msg") or "")
            except ValueError:
                pass
            if e.code == 401 or not msg:
                raise RuntimeError("WorkBuddy 登录已过期，等 Magpie 刷新或重登") from e
            raise RuntimeError(f"WorkBuddy 拒绝：{msg}") from e
        try:
            return e.code, json.loads(raw)
        except ValueError:
            # 接口偶尔回 HTML 错误页，去掉标签再截短，别把整段 HTML 写进菜单
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)).strip()
            raise RuntimeError(f"HTTP {e.code}：{(text or '接口返回空内容')[:80]}") from e
    except Exception as e:
        raise RuntimeError(f"网络错误({e})") from e
    if isinstance(resp, dict):
        return code, resp
    raise RuntimeError(f"返回不是 JSON（HTTP {code}）")


def workbuddy_packages(rec):
    """这个账号名下所有积分资源包（免费包/积分包，各有周期）。"""
    now = datetime.now()
    payload = {
        "PageNumber": 1, "PageSize": 100, "ProductCode": "p_tcaca", "Status": [0, 3],
        "PackageEndTimeRangeBegin": f"{now:%Y-%m-%d %H:%M:%S}",
        "PackageEndTimeRangeEnd": f"{now + timedelta(days=101 * 365):%Y-%m-%d %H:%M:%S}",
    }
    code, resp = workbuddy_call(rec, "/billing/meter/get-user-resource", payload)
    accounts = (((resp.get("data") or {}).get("Response") or {}).get("Data") or {}).get("Accounts")
    if code != 200 or accounts is None:
        raise RuntimeError(f"额度接口异常（HTTP {code} {str(resp.get('msg'))[:60]}）")
    return accounts


def _workbuddy_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = magpie_account_label(rec)
    acct = "" if primary else magpie_account_id(rec)
    prefix = "WorkBuddy AI" if rec.get("_prov") == "workbuddy-ai" else "WorkBuddy"
    return ("codebuddy" if primary else f"codebuddy-{acct}"), acct, (f"{prefix}（{label}）" if label else prefix)


def _wb_credit_packages(pkgs):
    """只留单位是「分」的资源包。资源点（point）是另一种单位，不能当分加进去
    （2026-12-16 实测：新账号名下有 15000 资源点包，加进去会让余额虚高 15000 分）。
    单位写法有 credits（国内版）/ credit（国际版）两种，都算分。"""
    return [p for p in pkgs if p.get("CapacityUnit") != "point"]


def _inventory_workbuddy_one(rec, primary=False):
    """一个账号的盘查行 + 返回剩余积分合计（拿不到返回 None，给台账快照用）。"""
    key, acct, name = _workbuddy_ids(rec, primary)
    app = WB_APPS.get(rec.get("_prov") or "workbuddy", "/Applications/WorkBuddy.app")
    try:
        all_pkgs = workbuddy_packages(rec)
    except RuntimeError as e:
        inventory_add(key, name, app,
                      note=f"读不到（{e}）", state_text=short_state(str(e)))
        return None
    pkgs = _wb_credit_packages(all_pkgs)
    points = sum(int(p.get("CapacityRemain") or 0) for p in all_pkgs if p.get("CapacityUnit") == "point")
    # 周期包（每月刷新的体验版 500 等）：本周期可用量在 CycleCapacityRemain，
    # CapacityRemain 是整包生命周期剩余——本周期已用光但整包还有余额时，
    # 拿 CapacityRemain 会虚报（2026-12-01 实测：500 的包 CapacityRemain=500、
    # CycleCapacityRemain=0，Magpie 显示 89.45、续杯却显示 589）。
    # 取两者较小值：周期包按本周期算，一次性包两者相等、不受影响。
    def pkg_remain(p):
        vals = [v for v in (p.get("CapacityRemain"), p.get("CycleCapacityRemain"))
                if isinstance(v, (int, float))]
        return min(vals) if vals else 0

    total = sum(p.get("CapacitySize") or 0 for p in pkgs)
    remain = sum(pkg_remain(p) for p in pkgs)
    active = [p for p in pkgs if pkg_remain(p) > 0]
    expires = min((p.get("CycleEndTime") or "" for p in active), default="") if active else ""
    # 「签到 100 分/天进 30 天包」是国内版的口径，国际版每日 25 分，别硬套
    daily = "" if rec.get("_prov") == "workbuddy-ai" else "（签到 100 分/天进 30 天包）"
    inventory_add(key, name, app,
                  unit="分",
                  total=(total if pkgs else None),
                  remaining=(remain if pkgs else None),
                  purchased=0,
                  gifted=(total if pkgs else None),
                  used=(total - remain if pkgs and total else None),
                  expires=f"最早 {_cn_date(expires)} 到期" if expires else "接口未提供有效期",
                  expires_days=(_days_until(expires) if expires else None),
                  note=(f"Magpie 同一账号 · {len(pkgs)} 个资源包{daily}；最早到期 {_cn_date(expires) or '无'}"
                        if pkgs else "名下没有积分资源包")
                       + (f"；另有资源点 {points}（另一种单位，不算进分）" if points else ""))
    line = _balance_line("CodeBuddy", credits=remain)
    if acct:
        line["account"], line["account_name"] = acct, magpie_account_label(rec)
    LEDGER_LINES.append(line)
    return remain if pkgs else None


def inventory_workbuddy():
    """盘查行：Magpie 里每个 WorkBuddy 账号各一行（国内版 + 国际版）。"""
    recs = _workbuddy_accounts()
    if not recs:
        inventory_add("codebuddy", "WorkBuddy", "/Applications/WorkBuddy.app",
                      note="Magpie 里没有 WorkBuddy 的登录，先在 Magpie 里登录一次", state_text="没登录")
        return
    for i, rec in enumerate(recs):
        _inventory_workbuddy_one(rec, primary=(i == 0))


def workbuddy_travel(rec, acct=""):
    """WorkBuddy 成长计划·派猫猫旅行：到站就领礼物，空闲且没到今日上限就再派一趟（上限由服务端判）。
    一趟 1~4 小时、5~10 分；每天三轮各跑一次，到站当天就能领。返回一句人话，坏了也不影响签到。"""
    try:
        _, st = workbuddy_call(rec, "/activity/growth/buddy/travel/status", method="GET", host=WB_GROWTH)
        if st.get("code") != 0:
            return f"旅行读不到（{str(st.get('msg'))[:40]}）"
        d = st.get("data") or {}
        state = str(d.get("state") or "")
        if state == "arrived":
            _, r = workbuddy_call(rec, "/activity/growth/buddy/travel/claim", host=WB_GROWTH)
            if r.get("code") != 0:
                return f"旅行礼物被拒（{str(r.get('msg'))[:40]}）"
            got = (r.get("data") or {}).get("credit") or d.get("reward_credit") or 0
            log(f"[CodeBuddy] 猫猫旅行到站，领到 {got} 分")
            # 旅行礼物没有到期时间：记 bonus 行，只进累计、不进到期看板，
            # 不写成 grant 免得污染「哪笔先作废」的判断（手册第四节）。
            if got:
                line = {"type": "bonus", "service": "CodeBuddy",
                        "grant_id": f"workbuddy-travel-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}",
                        "amount": got, "unit": "分",
                        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                        "note": "猫猫旅行"}
                if acct:
                    line["account"], line["account_name"] = acct, magpie_account_label(rec)
                LEDGER_LINES.append(line)
            return f"旅行领到 {got} 分"
        if state == "idle":
            if d.get("daily_limit_reached"):
                return "今日旅行次数已用完"
            _, cfg = workbuddy_call(rec, "/v2/activity/growth/buddy/travel/config",
                                    method="GET", host=WB_GROWTH)
            locs = (cfg.get("data") or {}).get("locations") or []
            if not locs:
                return "暂无可用旅行地点"
            loc = locs[0]
            _, r = workbuddy_call(rec, "/v2/activity/growth/buddy/travel/depart",
                                  body={"location_id": loc.get("id")}, host=WB_GROWTH)
            if r.get("code") != 0:
                return f"派出被拒（{str(r.get('msg'))[:40]}）"
            log(f"[CodeBuddy] 猫猫已派往 {loc.get('name')}")
            return (f"已派往{loc.get('name')}"
                    f"（{loc.get('duration_hours_min')}~{loc.get('duration_hours_max')} 小时、"
                    f"{loc.get('reward_credit_min')}~{loc.get('reward_credit_max')} 分）")
        if state == "traveling":
            return "猫猫在路上，到站那轮自动领"
        return f"旅行状态看不懂（{state or '空'}）：下一轮再试"
    except RuntimeError as e:
        if "no active buddy" in str(e):
            return "这个账号还没领养猫猫，旅行跳过（领养要在 WorkBuddy 官网自己同意）"
        return f"旅行失败（{e}）"


def _workbuddy_today_credit(rec):
    """今天实际签到发了多少分：问 WorkBuddy 自己的签到状态（today_credit）。
    读不到或今天没签就返回 0，不编数。"""
    try:
        code, resp = workbuddy_call(rec, "/v2/billing/meter/checkin-activity-status")
    except RuntimeError:
        return 0
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    if code != 200 or not data.get("today_checked_in"):
        return 0
    try:
        return int(float(data.get("today_credit") or 0))
    except (TypeError, ValueError):
        return 0


def _workbuddy_package_end(rec, size):
    """今天新建、面值正好是这个数的资源包的周期结束时间（拿不到就空，不编）。"""
    try:
        pkgs = _wb_credit_packages(workbuddy_packages(rec))
    except RuntimeError:
        return ""
    today = datetime.now().date()
    for p in pkgs:
        try:
            created = datetime.fromtimestamp((p.get("CreateTime") or 0) / 1000)
        except (ValueError, OSError, OverflowError):
            continue
        if created.date() != today:
            continue
        try:
            if int(p.get("CapacitySizePrecise") or p.get("CapacitySize") or 0) == size:
                return str(p.get("CycleEndTime") or "")
        except (TypeError, ValueError):
            continue
    return ""


def _collect_workbuddy_one(rec, primary=False):
    """一个账号的每日签到（+ 猫猫旅行），返回 {name, state, detail}。重复调用回 400/10001，不重复发放。"""
    key, acct, name = _workbuddy_ids(rec, primary)
    label = magpie_account_label(rec) or "WorkBuddy"
    app = WB_APPS.get(rec.get("_prov") or "workbuddy", "/Applications/WorkBuddy.app")
    gid = f"workbuddy-checkin-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}"
    try:
        code, resp = workbuddy_call(rec, "/billing/meter/daily-checkin")
    except RuntimeError as e:
        inventory_add(key, name, app,
                      note=str(e), state_text=short_state(str(e)))
        return {"name": label, "state": "error", "detail": str(e)}
    _inventory_workbuddy_one(rec, primary)   # 签到已发生在上面；快照在盘查函数里记，领完的数
    if rec.get("_prov") == "workbuddy-ai":
        travel = ""      # 猫猫旅行是国内版成长计划的接口，国际版没接过，不去碰
    else:
        try:
            travel = workbuddy_travel(rec, acct)
        except Exception as e:      # 旅行是额外零头，坏了不能把签到整家打成失败
            travel = f"旅行异常（{e}）"
    if code == 200 and resp.get("code") == 0:
        data = resp.get("data") or {}
        credit = data.get("credit") or 0
        streak = data.get("streak_days")
        log(f"[CodeBuddy] {label} 签到成功 +{credit} 分（连续 {streak} 天）")
        grant = {"type": "grant", "service": "CodeBuddy", "amount": credit,
                 "grant_id": gid,
                 "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"}
        # 签到返回里没有到期时间；刚发的包 CreateTime 是现在，拿它的 CycleEndTime 记账
        try:
            fresh = [p for p in _wb_credit_packages(workbuddy_packages(rec))
                     if (p.get("CreateTime") or 0) >= (time.time() - 180) * 1000]
            if fresh and fresh[0].get("CycleEndTime"):
                grant["expires_at"] = f"{fresh[0]['CycleEndTime']}"
        except RuntimeError:
            pass
        if acct:
            grant["account"], grant["account_name"] = acct, label
        LEDGER_LINES.append(grant)
        suffix = f"，连续 {streak} 天" if streak else ""
        tail = f"（+{credit} 分{suffix}）"
        return {"name": label, "state": "claimed",
                "detail": f"签到成功{tail}" + (f"｜{travel}" if travel else "")}
    if resp.get("code") == 10001:
        log(f"[CodeBuddy] {label} 今日已签到")
        # 为什么补记：签到是幂等的，别的途径（另一台机器/客户端、或当天早些时候）签过了，
        # 这里只回「今天已签到」不给金额。不补记的话今日实领会一直显示 0。
        # 金额问 WorkBuddy 自己的签到状态（today_credit），不从资源包里猜——新账号当天还会建
        # 赠送包，按「当天面值最大的包」猜会把 15000 的赠送记成签到；读不到就只报已签、不记数。
        amount = _workbuddy_today_credit(rec)
        if amount > 0 and not any(l.get("grant_id") == gid for l in LEDGER_LINES):
            grant = {"type": "grant", "service": "CodeBuddy", "amount": amount,
                     "grant_id": gid,
                     "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                     "note": "WorkBuddy 今日已签（别处签过），按 WorkBuddy 自己报的今日签到分补记"}
            expires = _workbuddy_package_end(rec, amount)
            if expires:
                grant["expires_at"] = expires
            if acct:
                grant["account"], grant["account_name"] = acct, label
            LEDGER_LINES.append(grant)
        return {"name": label, "state": "already",
                "detail": "今日已签到" + (f"｜{travel}" if travel else "")}
    return {"name": label, "state": "error",
            "detail": f"签到失败（{str(resp.get('msg') or resp)[:80]}）"}


def collect_workbuddy():
    """Magpie 里每个 WorkBuddy 账号各签一次（国内版 + 国际版），汇总成一条 {name, state, detail}。"""
    recs = _workbuddy_accounts()
    if not recs:
        return {"name": "WorkBuddy", "state": "error",
                "detail": "Magpie 里没有 WorkBuddy 的登录，先在 Magpie 里登录一次"}
    return _merge_account_items("WorkBuddy", [_collect_workbuddy_one(rec, primary=(i == 0))
                                              for i, rec in enumerate(recs)])


# ---------------------------------------------------------------- 汇总
def write_status(items):
    """人看的写 最新状态.txt，菜单栏 App 读 今日状态.json。"""
    now = datetime.now()
    text = "；".join(f"{i['name']} {WORDS.get(i['state'], i['state'])}：{i['detail']}"
                     for i in items) or "没有可领的东西"
    _write_atomic(STATUS_FILE, f"[{now:%Y-%m-%d %H:%M}] {text}\n")
    _write_atomic(STATUS_JSON, json.dumps(
        {"date": f"{now:%Y-%m-%d}", "ran_at": f"{now:%H:%M}", "items": items},
        ensure_ascii=False, indent=1))
    log(f"结果：{text}")
    _flush_ledger_lines()


def _flush_ledger_lines(min_gap=0):
    """LEDGER_LINES 落盘。grant 按 grant_id 去重；balance 行同一家 min_gap 秒内
    已写过就跳过——--balance 前台高频刷新也写快照（消耗行实时），但不把台账刷爆。"""
    if not LEDGER_LINES:
        return
    last_bal = {}          # service -> (date, at)
    seen_grants = set()
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if d.get("grant_id"):
                seen_grants.add(d["grant_id"])
            if d.get("type") == "balance" and d.get("service"):
                # 同一家不同账号（Qoder 双账号）各算各的节流，别互相顶掉（2026-11-26 修）
                bal_key = d["service"] + ("\x00" + str(d.get("account")) if d.get("account") else "")
                last_bal[bal_key] = (d.get("date") or "", d.get("at") or "")
    now = datetime.now()
    out = []
    for line in LEDGER_LINES:
        if line.get("grant_id"):
            if line["grant_id"] in seen_grants:
                continue      # 同一笔重复领取不重复记账
            seen_grants.add(line["grant_id"])
        elif line.get("type") == "balance" and min_gap > 0:
            bal_key = str(line.get("service")) + ("\x00" + str(line.get("account")) if line.get("account") else "")
            date_, at_ = last_bal.get(bal_key, ("", ""))
            if at_:
                try:
                    prev = datetime.strptime(f"{date_} {at_}", "%Y-%m-%d %H:%M")
                    if (now - prev).total_seconds() < min_gap:
                        continue
                except ValueError:
                    pass      # 旧格式没有 at：当它很久以前，照写
            last_bal[bal_key] = (line.get("date") or "", line.get("at") or "")
        out.append(line)
    if out:
        with open(LEDGER_FILE, "a", encoding="utf-8") as f:
            for line in out:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
    # 落盘后清空内存：调用方可能还会继续盘查、再写一次状态，不能把同一批行重复落两遍
    LEDGER_LINES.clear()


# ---------------------------------------------------------------- Kimi / ZCode 余额（只读，不签到）
KIMI_CFG = HOME / "Library" / "Application Support" / "kimi-desktop" / "daimon-share" / "daimon" / "config.json"
KIMI_REFRESH_URL = "https://auth.kimi.com/api/account.gateway.v1.AuthService/RefreshToken"
KIMI_API = "https://www.kimi.com/apiv2/kimi.gateway.membership.v2.MembershipService"
ZCODE_CREDS = HOME / ".zcode" / "v2" / "credentials.json"
ZCODE_ONBOARD = HOME / ".zcode" / "v2" / "onboarding-record.json"
ZCODE_QUOTA_URL = "https://open.bigmodel.cn/api/monitor/usage/quota/limit"
ZCODE_BALANCE_URL = "https://zcode.z.ai/api/v1/zcode-plan/billing/balance"
ZCODE_APP = "/Applications/ZCode.app"
ZCODE_TASKS_DB = HOME / ".zcode" / "v2" / "tasks-index.sqlite"   # ZCode 的任务索引：模型是按任务存的
ZCODE_VERSION_FALLBACK = "3.14.3"


def http_kimi(url, method="GET", headers=None, body=None, timeout=20):
    """先走系统代理，不通再直连：Kimi 直连偶尔 TLS 超时。"""
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for opener in (PROXIED, NO_PROXY):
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
    _write_private(KIMI_CFG, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    log("[Kimi] 登录态快过期，已续期并写回")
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
            inventory_add("kimi", "Kimi", "/Applications/Kimi.app",
                          expires=f"套餐到 {_cn_date(end)}" if end else "接口未提供有效期",
                          expires_days=(_days_until(end) if end else None),
                          note=f"{plan} 套餐；接口没给使用比例")
        else:
            inventory_add("kimi", "Kimi", "/Applications/Kimi.app",
                          unit="%", total=100, remaining=100 - used_pct,
                          purchased=0, gifted=100, used=used_pct,
                          expires=f"套餐到 {_cn_date(end)}" if end else "接口未提供有效期",
                          expires_days=(_days_until(end) if end else None),
                          note=f"{plan} 套餐；接口只给已用比例，没有绝对分数")
    except Exception as e:
        msg = human_error(e, "Kimi")
        inventory_add("kimi", "Kimi", "/Applications/Kimi.app",
                      note=f"读不到（{msg}）", state_text=short_state(msg))


OPENCODE_USAGE_API = "https://opencode.ai/zen/go/v1/usage"
OPENCODE_AUTH_FILES = [HOME / ".local/share/opencode/auth.json",
                       HOME / ".config/opencode/auth.json"]
OPENCODE_DB = HOME / ".local/share/opencode/opencode.db"


def _opencode_key(rec):
    if isinstance(rec, str):
        return rec.strip() or None
    if isinstance(rec, dict):
        for k in ("key", "apiKey", "api_key", "token"):
            v = rec.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def opencode_go_key():
    """OpenCode Go 的 API Key：环境变量 → v2 凭据库 → auth.json。
    都找不到 = 本机没登录/没接 Go（2026-11-24 实测就是这样，免费模型额度也不在这里显示）。"""
    for var in ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"):
        v = os.environ.get(var)
        if v and v.strip():
            return v.strip()
    if OPENCODE_DB.exists():
        try:
            con = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True)
            try:
                rows = con.execute("select label, value from credential").fetchall()
            finally:
                con.close()
            for label, value in rows:
                if not any(k in (label or "").lower() for k in ("go", "zen", "opencode")):
                    continue
                try:
                    rec = json.loads(value)
                except (TypeError, ValueError):
                    rec = value
                key = _opencode_key(rec)
                if key:
                    return key
        except sqlite3.Error as e:
            log(f"[OpenCode] 读凭据库跳过: {e}")
    for path in OPENCODE_AUTH_FILES:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for pid in ("opencode-go", "opencode", "opencode-zen"):
            key = _opencode_key(data.get(pid))
            if key:
                return key
    return None


def _magpie_cache_clear():
    with _MAGPIE_LOCK:
        _MAGPIE_QUOTAS_CACHE["ts"] = 0.0
        _MAGPIE_QUOTAS_CACHE["data"] = None
        _MAGPIE_QUOTAS_CACHE["err"] = None


# 为什么：--balance-all 并发刷新多家时都会读同一份本机 /v1/magpie/quotas，进程内 5 秒短缓存可合并重复请求，且签到后用 _magpie_cache_clear() 主动失效
def _magpie_quotas_data(ttl=5.0):
    """整份 /v1/magpie/quotas（单轮短缓存）。"""
    with _MAGPIE_LOCK:
        now = time.monotonic()
        if now - _MAGPIE_QUOTAS_CACHE["ts"] < ttl and (
            _MAGPIE_QUOTAS_CACHE["data"] is not None or _MAGPIE_QUOTAS_CACHE["err"] is not None
        ):
            data = _MAGPIE_QUOTAS_CACHE["data"]
            err = _MAGPIE_QUOTAS_CACHE["err"]
        else:
            data, err = None, None
            try:
                code, _, resp = http(f"{MAGPIE_GATEWAY}/v1/magpie/quotas", timeout=20)
                if code != 200 or not isinstance(resp, dict):
                    err = RuntimeError(f"Magpie 额度接口 HTTP {code}")
                else:
                    data = resp
            except Exception as e:
                err = e
            _MAGPIE_QUOTAS_CACHE["ts"] = time.monotonic()
            _MAGPIE_QUOTAS_CACHE["data"] = data
            _MAGPIE_QUOTAS_CACHE["err"] = err
    if err is not None:
        raise err
    return data


def magpie_provider(provider, ttl=5.0):
    """某家在本机 Magpie 里的完整记录（含余额字符串、错误信息、别名）。没有返回 None。"""
    for it in _magpie_quotas_data(ttl).get("data") or []:
        if isinstance(it, dict) and it.get("provider") == provider:
            return it
    return None


def magpie_providers(provider, ttl=5.0):
    """某家在 Magpie 额度接口里的全部记录（同一家接了多个账号就各有一条，按 user 区分）。"""
    return [it for it in _magpie_quotas_data(ttl).get("data") or []
            if isinstance(it, dict) and it.get("provider") == provider]


def magpie_quota_windows(provider, ttl=5.0):
    """从 Magpie 的 /v1/magpie/quotas 取某家的全部窗口（只读本机接口，单轮短缓存合并重复请求）。"""
    rec = magpie_provider(provider, ttl)
    if rec is None:
        return []
    return [w for w in (rec.get("windows") or []) if isinstance(w, dict)]


def magpie_quota_window(provider, window_name):
    return next((w for w in magpie_quota_windows(provider) if w.get("name") == window_name), None)


# ---------------------------------------------------------------- 最近在用的模型（Magpie affinity）
# Magpie 的 affinity.json 按「provider/model|session」记最近一次路由，value 里有 provider、model、at。
# 只读这个文件就能回答「这家刚才用哪个模型花的额度」，不碰凭据、不问上游。
MAGPIE_AFFINITY = HOME / ".config" / "magpie" / "affinity.json"
MAGPIE_PROVIDER_ROWS = {
    "autoclaw-cn": ("autoclaw",), "codearts": ("codearts",), "doubao": ("doubao",),
    "workbuddy": ("codebuddy",), "workbuddy-ai": ("codebuddy",),
    "trae-cn": ("trae",), "minimax-code": ("minimax",), "lobsterai": ("lobsterai",),
}


def _model_label(provider, model):
    """插件里的内部模型 id 换成菜单里好认的名字。"""
    if provider.startswith("autoclaw"):
        return {"zai_auto": "Auto", "zai_auto-fast": "Auto-Fast",
                "zai_glm-x-preview": "GLM-5.4", "zai_glm-5.3-flash": "GLM-5.3-Flash",
                "zaicoding_glm-5.3": "GLM-5.3"}.get(model, model)
    if provider == "doubao":
        return "自动" if model == "doubao-auto" else model
    return model


def magpie_recent_models(max_age_hours=12):
    """{provider: (model 显示名, at ISO)}，每家只留最近一次；超过 max_age 的丢掉，别拿几天前的当“正在用”。"""
    try:
        data = json.loads(MAGPIE_AFFINITY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    now = datetime.now(timezone.utc)
    latest = {}
    for entry in data.values() if isinstance(data, dict) else []:
        if not isinstance(entry, dict):
            continue
        prov = str(entry.get("rest") or "")
        model = str(entry.get("model") or "")
        at = str(entry.get("at") or "")
        if not prov or not model or not at:
            continue
        try:
            seen = datetime.fromisoformat(at.replace("Z", "+00:00"))
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if (now - seen).total_seconds() > max_age_hours * 3600:
            continue
        if prov not in latest or seen > latest[prov][2]:
            latest[prov] = (_model_label(prov, model), at, seen)
    return latest


def attach_recent_models(rows):
    """给盘查行补 model/model_at（只有能可靠对上 provider 的家）；多 provider 映射到同一行时取最新的。"""
    recent = magpie_recent_models()
    for row in rows:
        best = None
        rk = row.get("key") or ""
        for prov, keys in MAGPIE_PROVIDER_ROWS.items():
            # 多账号行（lobsterai-<账号>）也归到同一个 provider，模型只按 provider 记
            if (rk in keys or any(rk.startswith(k + "-") for k in keys)) and prov in recent:
                cand = recent[prov]
                if best is None or cand[2] > best[2]:
                    best = cand
        if best is not None:
            row["model"], row["model_at"] = best[0], best[1]


def _doubao_vault_credential():
    """解密 Magpie 豆包插件的保管库（~/.config/magpie-doubao-work-auth/vault/<uid>.bin），
    拿回 Cookie 与设备指纹。格式：DBWK1\\0 + iv(12) + tag(16) + AES-256-GCM 密文，
    key 在旁边的 vault.key（0600）。只读、只解自己账号那一份。"""
    root = HOME / ".config" / "magpie-doubao-work-auth"
    key_file = root / "vault.key"
    vault_dir = root / "vault"
    if not key_file.exists() or not vault_dir.is_dir():
        raise RuntimeError("没找到 Magpie 豆包保管库，先在 Magpie 里登录一次豆包工作")
    key = key_file.read_bytes()
    if len(key) != 32:
        raise RuntimeError("豆包保管库的 key 文件损坏，重新登录一次让 Magpie 重建")
    uid = ""
    try:
        rec = json.loads(MAGPIE_AUTH.read_text(encoding="utf-8")).get("doubao") or {}
        uid = str((rec.get("metadata") or {}).get("uid") or "")
    except (OSError, ValueError):
        uid = ""
    blob_file = vault_dir / f"{uid}.bin" if uid else None
    if blob_file is None or not blob_file.exists():
        files = sorted(vault_dir.glob("*.bin"))
        if not files:
            raise RuntimeError("豆包保管库里没有账号，先在 Magpie 里登录一次豆包工作")
        blob_file = files[0]
    blob = blob_file.read_bytes()
    magic = b"DBWK1\x00"
    if len(blob) < 6 + 28 or blob[:6] != magic:
        raise RuntimeError("豆包保管库格式不认识（Magpie 可能换了存储格式）")
    iv = blob[6:18]
    tag = blob[18:34]
    body = blob[34:]
    cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
    try:
        data = json.loads(cipher.decrypt_and_verify(body, tag))
    except (ValueError, KeyError) as e:
        raise RuntimeError(f"豆包保管库解不开（{e}）") from e
    info = data.get("clientInfo") or {}
    cookies = data.get("cookies") or []
    cookie_str = "; ".join(f'{c.get("name")}={c.get("value")}' for c in cookies
                           if isinstance(c, dict) and "doubao.com" in (c.get("domain") or ""))
    if not cookie_str:
        raise RuntimeError("豆包保管库里没有可用 Cookie，重新登录一次")
    return cookie_str, info


# 为什么：豆包签到只放行 PC 客户端指纹（活动叫 pc_incentive），Magpie 插件用网页指纹才被拒 710010702。
# 下面这组参数照官方桌面端日志抄（~Library/Application Support/DoubaoWork/sdk_storage/log），
# 服务端认的是这套 device_platform=desktop 指纹，不需要 a_bogus 签名。
DOUBAO_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/147.0.7727.149 Safari/537.36 SamanthaDoubaoWork/2.39.21")
DOUBAO_SCENE = "pc_incentive_task_mvp_v3"


def _doubao_desktop_params(info):
    return {
        "version_code": "20800", "language": "zh", "device_platform": "web",
        "doubao_device_platform": "desktop", "aid": "1044603", "os": "macOS",
        "real_aid": "1044603", "pkg_type": "release_version",
        "device_id": str(info.get("deviceId") or ""), "pc_version": "2.39.21",
        "doubao_pc_version": "2.39.21", "web_id": str(info.get("webId") or ""),
        "tea_uuid": str(info.get("teaUuid") or ""), "region": "CN", "sys_region": "CN",
        "samantha_web": "1", "web_platform": "desktop", "use-olympus-account": "1",
        "runtime": "web", "runtime_version": "3.48.5", "client_platform": "pc_client",
        "chromium_version": "147.0.7727.149", "channel": "mac_official",
        "fp": str(info.get("fingerprint") or ""), "tz_name": "Asia/Shanghai",
    }


def _doubao_call(path, cookie, info, body=None):
    params = {k: v for k, v in _doubao_desktop_params(info).items() if v}
    url = "https://www.doubao.com" + path + "?" + urllib.parse.urlencode(params)
    headers = {
        "User-Agent": DOUBAO_UA, "Accept": "application/json",
        "Content-Type": "application/json", "Origin": "https://www.doubao.com",
        "Referer": "https://www.doubao.com/", "Cookie": cookie,
    }
    code, _, data = http(url, method="POST" if body is not None else "GET",
                         headers=headers, body=body, timeout=20)
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"豆包接口返回 HTTP {code}")
    return data


def _doubao_signin_state(cookie, info):
    """只读：读活动详情里 daily_signin 的签到状态。返回 dict：
    {found, claimed, claimable, points, streak}。"""
    d = _doubao_call("/alice/ug/campaign/v3/detail/", cookie, info,
                     {"campaign_group_code": DOUBAO_SCENE})
    data = d.get("data") or {}
    tasks = data.get("tasks") or (data.get("campaign_group") or {}).get("tasks") or []
    task = None
    for t in tasks:
        if isinstance(t, dict) and t.get("daily_checkin"):
            if t.get("campaign_code") == "daily_signin":
                task = t
                break
            task = task or t
    if not task:
        return {"found": False}
    dc = task.get("daily_checkin") or {}
    return {
        "found": True,
        "claimed": dc.get("checked_in_today") is True,
        "claimable": str(task.get("task_status")) == "2",
        "points": (dc.get("reward") or {}).get("reward_amount"),
        "streak": dc.get("continuous_days"),
    }


def collect_doubao():
    """领豆包每日签到（+200，周一 400）。这是 2026-12-08 使用者要求「不打开豆包也能领」后接入的。
    只放行 PC 客户端指纹，所以用 Magpie 保管库里的 Cookie + 桌面端参数直连；
    实测不带 a_bogus 也能过（服务端认的是 device_platform=desktop 指纹，不是签名）。
    安全闸：先只读查状态，已签就绝不发写请求；未签才签一次，失败不重试——
    代签失败会作废当天额度（Magpie 实测），所以一天只赌一次、失败就等明天。
    为什么要把「今天已试过」落盘：定时任务一天跑三轮（10/15/20 点），不记的话
    上午失败后下午、晚上还会各再赌一次，恰好踩中风控最敏感的"连点重试"。"""
    try:
        cookie, info = _doubao_vault_credential()
    except RuntimeError as e:
        return {"name": "豆包工作", "state": "error", "detail": str(e)}
    try:
        st = _doubao_signin_state(cookie, info)
    except RuntimeError as e:
        return {"name": "豆包工作", "state": "error", "detail": str(e)}
    if not st.get("found"):
        return {"name": "豆包工作", "state": "none", "detail": "这个账号没投放签到活动"}
    if st.get("claimed"):
        record_doubao_grant(amount=int(st.get("points") or 0))
        streak = f"，连签 {st['streak']} 天" if st.get("streak") else ""
        return {"name": "豆包工作", "state": "already", "detail": f"今日已签{streak}"}
    if not st.get("claimable"):
        return {"name": "豆包工作", "state": "none",
                "detail": "今日签到暂不可领（去豆包电脑版看一眼）"}
    if _doubao_attempted_today():
        return {"name": "豆包工作", "state": "none",
                "detail": "今天代签已经试过一次没成功，按规矩不再重试；明天自动再签"}
    # 到这里才发写请求：今天确实未签、且可领。先落「已尝试」标记，失败不重试
    _doubao_mark_attempt()
    try:
        r = _doubao_call("/alice/ug/campaign/landing/checkin", cookie, info,
                         {"scene": DOUBAO_SCENE})
    except RuntimeError as e:
        return {"name": "豆包工作", "state": "error", "detail": f"代签没成功：{e}（明天再试）"}
    data = r.get("data") or {}
    if r.get("code") not in (0, None) and not data.get("checked_in"):
        return {"name": "豆包工作", "state": "error",
                "detail": f"代签被拒（code={r.get('code')}），今天别再去电脑版点了"}
    amount = int(data.get("reward_amount") or (st.get("points") or 0) or 0)
    streak = data.get("continuous_days") or st.get("streak")
    record_doubao_grant(amount=amount)
    tail = f"，连签 {streak} 天" if streak else ""
    return {"name": "豆包工作", "state": "claimed", "detail": f"签到 +{amount}{tail}"}


DOUBAO_ATTEMPT_FILE = BASE_DIR / ".doubao-attempt"


def _doubao_attempted_today():
    try:
        return DOUBAO_ATTEMPT_FILE.read_text(encoding="utf-8").strip() == f"{datetime.now():%Y-%m-%d}"
    except OSError:
        return False


def _doubao_mark_attempt():
    try:
        _write_atomic(DOUBAO_ATTEMPT_FILE, f"{datetime.now():%Y-%m-%d}")
    except OSError as e:
        log(f"[Doubao] 尝试标记写不进去：{e}（仍按一次性原则，不在本轮重试）")


def inventory_doubao():
    """豆包工作：余额读 Magpie 的窗口（同一账号同一份数）；签到状态优先认续杯自己的
    代签结果（collect_doubao 记进台账），其次看 Magpie 报的「今日已签」。"""
    try:
        windows = magpie_quota_windows("doubao")
    except Exception as e:
        inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                      quota_known=False, note=f"读不到（Magpie 没在运行：{e}）"[:120],
                      state_text="Magpie 没开")
        return
    if not windows:
        inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                      quota_known=False, note="读不到（Magpie 里还没登录豆包工作）",
                      state_text="没登录")
        return
    quota = next((w for w in windows if w.get("unit") == "积分"), None)
    signin = next((w for w in windows if (w.get("name") or "").startswith("每日签到")), None)
    signin_text = ((signin or {}).get("name") or "").strip("每日签到（）") or "签到状态未知"
    if quota is None:
        inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                      quota_known=False, note=f"Magpie 没给出积分余额 · {signin_text}",
                      state_text="没额度")
        return
    amount, limit = quota.get("amount"), quota.get("limit")
    remain = (limit - amount) if isinstance(limit, (int, float)) and isinstance(amount, (int, float)) else None
    expires, days = "接口未提供有效期", None
    if quota.get("runsOutAt"):
        try:
            when = datetime.fromisoformat(str(quota["runsOutAt"]).replace("Z", "+00:00")).astimezone()
            expires = f"{quota.get('name') or '活动额度'} {_cn_date(f'{when:%Y-%m-%d %H:%M}')} 到期"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    # 续杯今天已经代签成功（台账里有 doubao-<今天>）：直接算已签，不等 Magpie 的 10 分钟缓存刷新
    self_signed = any(line.get("grant_id") == f"doubao-{datetime.now():%Y-%m-%d}"
                      for line in LEDGER_LINES)
    signed = self_signed or (signin is not None and "已签" in signin_text)
    if signed:
        state, hint = "", ""
    elif signin is None:
        state = "状态未知"
        hint = "（Magpie 没读到签到状态）"
    else:
        state, hint = "待签到", "（续杯会自动签；一直没签上就去电脑版看一眼）"
    inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=amount,
                  quota_known=False, expires=expires, expires_days=days,
                  state_text=state,
                  note=f"Magpie 同一账号 · {quota.get('name') or '额度'} {amount}/{limit} 分 · "
                       f"{signin_text}{hint}")
    if remain is not None:
        LEDGER_LINES.append(_balance_line("Doubao", credits=remain))
    if signed:
        record_doubao_grant()


def record_doubao_grant(now=None, amount=None):
    """把当日签到奖励记进台账（今日实领靠它显示）。grant_id 带日期，同一天只记一条。
    金额优先用服务端实发（collect_doubao 传进来）；拿不到时按官方规则兜底：周一 400、其余 200。"""
    now = now or datetime.now()
    day = f"{now:%Y-%m-%d}"
    gid = f"doubao-{day}"
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if d.get("grant_id") == gid:
                return False
    if any(line.get("grant_id") == gid for line in list(LEDGER_LINES)):
        return False
    if not amount or amount <= 0:
        amount = 400 if now.isoweekday() == 1 else 200
    LEDGER_LINES.append({
        "type": "grant", "service": "Doubao", "amount": amount, "unit": "分",
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "note": "豆包签到（续杯自动签或电脑版手签，金额以服务端实发为准）",
    })
    log(f"[Doubao] 签到入账 +{amount} 分")
    return True


# ---------------------------------------------------------------- 商汤小浣熊（setting_info 签到 + 账单核对）
# 为什么这样签：官方客户端打开时调 GET /api/web/office/v3/setting_info，服务端借此发当天
# 每日积分（+300/天，每笔 7 天有效）。这里照它的调用直连接口，再用收入账单里当天的
# daily_grant 核对到没到账——插件作者实测 setting_info 返回不代表发了（plugins #1809），
# 唯一可靠的判据是账单。先读账单、没有才调 setting_info；接口幂等，失败下一轮自动再试。
RACCOON_BASE = "https://www.xiaohuanxiong.com"
RACCOON_CLIENT_HEADERS = {"X-Client-Platform": "desktop-mac", "X-Client-Version": "v1.0.0",
                          "X-Raccoon-Language": "zh"}


def _raccoon_get(path, token):
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}",
               **RACCOON_CLIENT_HEADERS}
    try:
        code, _, data = http(RACCOON_BASE + path, headers=headers, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("小浣熊登录已过期，等 Magpie 刷新（或重新登录一次）") from e
        raise RuntimeError(f"小浣熊接口返回 HTTP {e.code}") from e
    if not isinstance(data, dict):
        raise RuntimeError("小浣熊接口返回不是 JSON")
    if data.get("code") not in (0, None):
        raise RuntimeError(f"小浣熊接口回 code={data.get('code')}（{data.get('message') or data.get('msg') or ''}）")
    return data.get("data") if isinstance(data.get("data"), dict) else data


def _raccoon_income_bills(token):
    """收入账单：客户端读的 /points/v2/bills（v1 对 oauth 登录一律 403），翻页取全。"""
    items, cursor, seen = [], "", set()
    for _ in range(5):
        q = "?type=income&paging.limit=100" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        d = _raccoon_get("/api/web/points/v2/bills" + q, token)
        page = d.get("items")
        if not isinstance(page, list):
            raise RuntimeError("小浣熊积分账单没有 items")
        items.extend(x for x in page if isinstance(x, dict))
        cursor = str(d.get("next_cursor") or "")
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    return items


def _raccoon_today_grant(bills):
    """今天（北京日）签到类入账合计：daily_grant / reward_grant（或空 biz_type）的正积分。"""
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    total = 0
    for it in bills:
        if not str(it.get("created_at") or "").startswith(today):
            continue
        if str(it.get("biz_type") or "") not in ("", "daily_grant", "reward_grant"):
            continue
        pts = int(it.get("points") or 0)
        if pts > 0:
            total += pts
    return total


def _raccoon_label(rec):
    """行名用打码手机号（Magpie 存的是 cardName/phone）；没有就退回账号 id。"""
    return str(rec.get("cardName") or rec.get("phone") or magpie_account_label(rec) or "")[:24]


def _raccoon_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = _raccoon_label(rec)
    acct = "" if primary else magpie_account_id(rec)
    return ("raccoon" if primary else f"raccoon-{acct}"), acct, (f"商汤小浣熊（{label}）" if label else "商汤小浣熊")


def record_raccoon_grant(amount, rec=None, primary=True):
    """记今天这个账号的小浣熊签到到账。grant_id 带日期和账号，同一天同一账号只记一条；金额以账单为准。"""
    day = f"{datetime.now():%Y-%m-%d}"
    acct = "" if (primary or rec is None) else magpie_account_id(rec)
    gid = f"raccoon-{acct + '-' if acct else ''}{day}"
    if amount <= 0:
        return
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    if any(line.get("grant_id") == gid for line in LEDGER_LINES):
        return
    line = {
        "type": "grant", "service": "Raccoon", "amount": amount, "unit": "分",
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "note": "商汤小浣熊每日签到（setting_info 触发，收入账单核对）",
    }
    if acct:
        line["account"], line["account_name"] = acct, _raccoon_label(rec)
    LEDGER_LINES.append(line)
    log(f"[Raccoon] 签到入账 +{amount}" + (f"（{line['account_name']}）" if acct else ""))


def _collect_raccoon_one(rec, primary=True):
    """一个账号的每日签到（+300/天）。先读账单：今天已有 daily_grant 就只记账；
    没有才调一次 setting_info（官方客户端打开同款调用）触发发放，并识别 daily_point_claim
    （2026-12-09 起部分/全部账号改为需过阿里云人机验证码手动领取，plugins#2211）。"""
    label = _raccoon_label(rec) or "商汤小浣熊"
    token = str(rec.get("access") or "")
    if not token:
        return {"name": label, "state": "error", "detail": "Magpie 里没有商汤小浣熊的登录，先在 Magpie 里登录一次"}
    try:
        before = _raccoon_today_grant(_raccoon_income_bills(token))
        if before > 0:
            record_raccoon_grant(before, rec, primary)
            return {"name": label, "state": "already", "detail": f"今日已签到（+{before}）"}
        info = _raccoon_get("/api/web/office/v3/setting_info", token)
        after = _raccoon_today_grant(_raccoon_income_bills(token))
        if after > 0:
            record_raccoon_grant(after, rec, primary)
            return {"name": label, "state": "claimed", "detail": f"签到 +{after}"}
        dpc = info.get("daily_point_claim") if isinstance(info, dict) else None
        if isinstance(dpc, dict) and dpc.get("enabled") is True:
            st = str(dpc.get("status") or "")
            if st == "claimed":
                return {"name": label, "state": "already", "detail": "今日每日积分已领取"}
            if st == "claimable":
                return {"name": label, "state": "none", "detail": "今日每日积分需过阿里云验证码（https://www.xiaohuanxiong.com/work）"}
        return {"name": label, "state": "none", "detail": "今日每日积分未入账（下一轮再查）"}
    except RuntimeError as e:
        return {"name": label, "state": "error", "detail": str(e)}


def collect_raccoon():
    """Magpie 里每个小浣熊账号各签一次，汇总成一条 {name, state, detail}。"""
    try:
        recs = magpie_auth_all("raccoon")
    except RuntimeError as e:
        return {"name": "商汤小浣熊", "state": "error", "detail": str(e)}
    return _merge_account_items("商汤小浣熊", [_collect_raccoon_one(rec, primary=(i == 0))
                                               for i, rec in enumerate(recs)])


def _inventory_raccoon_one(rec, entry, primary=True):
    """一个账号的盘查行：额度取 Magpie 报的同一份（Credits 窗口是主口径，Daily pool 只是明细）。
    窗口口径与 Magpie 插件卡片一致：amount=已用、limit=总量。"""
    key, acct, name = _raccoon_ids(rec, primary)
    if not entry:
        inventory_add(key, name, "/Applications/商汤小浣熊.app",
                      quota_known=False, note="读不到（Magpie 没给出这个账号的额度）", state_text="读不到")
        return
    windows = [w for w in (entry.get("windows") or []) if isinstance(w, dict)]
    credits = next((w for w in windows if w.get("name") == "Credits"), None)
    daily = next((w for w in windows if w.get("name") == "Daily pool"), None)
    if credits is None:
        inventory_add(key, name, "/Applications/商汤小浣熊.app",
                      quota_known=False, note="Magpie 没给出 Credits 余额", state_text="读不到")
        return
    amount, limit = credits.get("amount"), credits.get("limit")
    remain = (limit - amount) if isinstance(limit, (int, float)) and isinstance(amount, (int, float)) else None
    expires, days = "接口未提供有效期", None
    if credits.get("runsOutAt"):
        try:
            when = datetime.fromisoformat(str(credits["runsOutAt"]).replace("Z", "+00:00")).astimezone()
            expires = f"最早 {_cn_date(f'{when:%Y-%m-%d %H:%M}')} 到期"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    pool = ""
    if daily is not None:
        da, dl = daily.get("amount"), daily.get("limit")
        if isinstance(da, (int, float)) and isinstance(dl, (int, float)):
            pool = f" · 每日池 {da:g}/{dl:g}"
    inventory_add(key, name, "/Applications/商汤小浣熊.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=amount,
                  quota_known=False, expires=expires, expires_days=days,
                  note=f"Magpie 同一账号 · 已用 {amount or 0} / {limit or '?'} credits{pool}")
    if remain is not None:
        line = _balance_line("Raccoon", credits=remain)
        if acct:
            line["account"], line["account_name"] = acct, _raccoon_label(rec)
        LEDGER_LINES.append(line)


def inventory_raccoon():
    """盘查行：Magpie 里每个小浣熊账号一行。"""
    try:
        recs = magpie_auth_all("raccoon")
    except RuntimeError as e:
        inventory_add("raccoon", "商汤小浣熊", "/Applications/商汤小浣熊.app",
                      quota_known=False, note=str(e), state_text="没登录")
        return
    try:
        entries = magpie_providers("raccoon")
    except Exception as e:
        for i, rec in enumerate(recs):
            key, _, name = _raccoon_ids(rec, i == 0)
            inventory_add(key, name, "/Applications/商汤小浣熊.app", quota_known=False,
                          note=f"读不到（Magpie 没在运行：{e}）"[:120], state_text="Magpie 没开")
        return
    for i, rec in enumerate(recs):
        acct_id = str(rec.get("accountId") or "")
        entry = next((it for it in entries if str(it.get("user") or "") == acct_id), None)
        _inventory_raccoon_one(rec, entry, primary=(i == 0))


# ---------------------------------------------------------------- 阶跃 StepCode（活动额度批次领取）
# 为什么这样接：StepCode 没有每日签到，额度分三种——Step Plan 订阅（5h/7d 窗口 + 积分桶）、
# 「Step 5 惊喜掉落」这类**活动批次额度**（一批 2 亿 credits，领完等下一批）、按量付费余额。
# 领活动走平台 dashboard 的 ClaimCreditCampaign（官方客户端点「领取」同一个 RPC）；
# 会话只读 StepCode 桌面端写的 ~/.stepcode/step-login.json，不刷新、不写回（那是它的 refresh token）。
STEPCODE_DIR = HOME / ".stepcode"
STEPCODE_DASH = "https://platform.stepfun.com/api/step.openapi.devcenter.Dashboard/"
STEPCODE_API = "https://api.stepfun.com"
STEPCODE_UA = "StepCode/1.0.3"


def _stepcode_login():
    try:
        login = json.loads((STEPCODE_DIR / "step-login.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"没找到 StepCode 的登录态（{e}）：打开一次 StepCode 登录即可") from e
    if not login.get("accessToken") or not login.get("refreshToken"):
        raise RuntimeError("StepCode 登录态不完整：打开一次 StepCode 重新登录")
    return login


def _stepcode_dashboard(name, login):
    """打一次平台 dashboard RPC（Oasis 会话头照 StepCode 客户端拼）。"""
    token = f'{login.get("accessToken")}...{login.get("refreshToken")}'
    headers = {
        "content-type": "application/json", "connect-protocol-version": "1",
        "Oasis-Token": token, "cookie": f"Oasis-Token={token}",
        "Oasis-appID": str(login.get("appId") or ""), "Oasis-Platform": "web",
        "Oasis-Webid": str(login.get("deviceId") or ""),
        "x-step-client": "stepcode-desktop", "x-step-client-version": "1.0.3",
        "User-Agent": STEPCODE_UA,
    }
    try:
        code, _, data = http(STEPCODE_DASH + name, method="POST", headers=headers, body={}, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("StepCode 网页会话过期：打开一次 StepCode 会自动刷新，之后就恢复") from e
        raise RuntimeError(f"StepCode {name} 返回 HTTP {e.code}") from e
    if not isinstance(data, dict) or data.get("status") not in (1, None):
        desc = (data or {}).get("desc") if isinstance(data, dict) else ""
        raise RuntimeError(f"StepCode {name} 未确认{('：' + str(desc)) if desc else ''}")
    return data


def _stepcode_grants(login):
    """活动额度账单：返回 (total, residual, grants[])，照 ListMyCreditGrants 原样。"""
    d = _stepcode_dashboard("ListMyCreditGrants", login)
    t = d.get("total") or {}
    try:
        total = float(t.get("credit_total") or 0)
        residual = float(t.get("credit_residual") or 0)
    except (TypeError, ValueError):
        total = residual = 0.0
    grants = [g for g in (d.get("grants") or []) if isinstance(g, dict)]
    return total, residual, grants


def _stepcode_expiry(v):
    try:
        ts = float(v)
    except (TypeError, ValueError):
        return None
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _fmt_credits(n):
    """大数额度写人话：200000000 → 2 亿。"""
    if n >= 1e8:
        return f"{n / 1e8:g} 亿"
    if n >= 1e4:
        return f"{n / 1e4:g} 万"
    return f"{n:g}"


def record_stepcode_grant(amount, series="", expires=""):
    """记 StepCode 活动额度领取。grant_id 带批次号+日期防重；单位是 credits（不是分），
    不混进「今日实领（分）」口径。"""
    if amount <= 0:
        return
    day = f"{datetime.now():%Y-%m-%d}"
    gid = f"stepcode-{series or day}-{day}"
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    if any(line.get("grant_id") == gid for line in LEDGER_LINES):
        return
    line = {"type": "grant", "service": "StepCode", "amount": amount, "unit": "credits",
            "grant_id": gid,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "note": "StepCode 活动额度（批次掉落）"}
    if expires:
        line["expires_at"] = expires
    LEDGER_LINES.append(line)
    log(f"[StepCode] 活动额度入账 +{_fmt_credits(amount)} credits")


def collect_stepcode():
    """StepCode 活动额度领取：GetCreditCampaigns 说 has_available_activity 才领一次。
    领没领到以账单为准（重读 ListMyCreditGrants 对比前后新出现的 grant）。"""
    try:
        login = _stepcode_login()
    except RuntimeError as e:
        return {"name": "StepCode", "state": "error", "detail": str(e)}
    try:
        camps = _stepcode_dashboard("GetCreditCampaigns", login)
    except RuntimeError as e:
        return {"name": "StepCode", "state": "error", "detail": str(e)}
    if not camps.get("has_available_activity"):
        # 没有可领批次：若名下还有活动额度就报余额，否则如实说等下一批
        detail = "活动额度没有可领的（等下一批掉落）"
        try:
            _, residual, _ = _stepcode_grants(login)
            if residual > 0:
                detail = f"活动额度没有可领的（剩 {_fmt_credits(residual)} credits，等下一批）"
        except RuntimeError:
            pass
        # idle 不是异常：活动批次「领完等下一批」是常态，菜单栏不该因此常驻
        return {"name": "StepCode", "state": "idle", "detail": detail}
    try:
        before_series = {str(g.get("series_code") or "") for g in _stepcode_grants(login)[2]}
    except RuntimeError:
        before_series = None
    try:
        r = _stepcode_dashboard("ClaimCreditCampaign", login)
    except RuntimeError as e:
        return {"name": "StepCode", "state": "error", "detail": f"活动额度没领成：{e}"}
    fresh, claimed, expires = [], 0, ""
    try:
        _, _, after = _stepcode_grants(login)
        if before_series is not None:
            fresh = [g for g in after if str(g.get("series_code") or "") not in before_series]
        if not fresh:
            grant = r.get("grant") if isinstance(r.get("grant"), dict) else {}
            if grant:
                fresh = [grant]
        for g in fresh:
            try:
                claimed += int(float(g.get("credit_total") or 0))
            except (TypeError, ValueError):
                pass
            when = _stepcode_expiry(g.get("expire_at"))
            if when:
                text = when.astimezone().isoformat()
                if not expires or text < expires:
                    expires = text
    except RuntimeError:
        pass
    if claimed <= 0:
        return {"name": "StepCode", "state": "error",
                "detail": "提交领取了，但账单里没看到新额度（可能刚被抢完），下一轮再看"}
    series = str((fresh[0] if fresh else {}).get("series_code") or "")
    record_stepcode_grant(claimed, series, expires)
    return {"name": "StepCode", "state": "claimed", "detail": f"领到活动额度 +{_fmt_credits(claimed)} credits"}


def inventory_stepcode():
    """盘查行：Step Plan 积分桶 > 活动额度 > 按量付费余额，三层哪层有数显示哪层。
    余额口径与 Magpie 卡片一致；活动额度单位 credits，按量余额单位元。"""
    try:
        login = _stepcode_login()
    except RuntimeError as e:
        inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      quota_known=False, state_text="没登录", note=str(e))
        return
    # 1) Step Plan（静态 API key 读，不依赖网页会话）
    plan_note, plan_row = "", None
    try:
        auth = json.loads((STEPCODE_DIR / "auth.json").read_text(encoding="utf-8")).get("step") or {}
        key = str(auth.get("access") or "")
        if key:
            code, _, usage = http(STEPCODE_API + "/step_plan/v1/usage", headers={
                "Authorization": f"Bearer {key}", "Accept": "application/json",
                "x-step-client": "stepcode-desktop", "User-Agent": STEPCODE_UA}, timeout=20)
            if isinstance(usage, dict):
                quota = usage.get("quota") or {}
                buckets = [b for b in (quota.get("credit_buckets") or []) if isinstance(b, dict)]
                if buckets:
                    total = left = 0.0
                    earliest = None
                    for b in buckets:
                        try:
                            bt = float(b.get("total") or 0)
                            bl = float(b.get("remaining") if b.get("remaining") is not None
                                       else bt * (1 - float(b.get("used_percent") or 0) / 100))
                        except (TypeError, ValueError):
                            continue
                        total += bt
                        left += max(0.0, min(bl, bt))
                        ms = b.get("expires_at_ms")
                        when = _stepcode_expiry(float(ms) / 1000) if ms else None
                        if when and bl > 0 and (earliest is None or when < earliest):
                            earliest = when
                    if total > 0:
                        plan_row = (total, left, earliest)
                if not plan_row:
                    plan = usage.get("plan") or {}
                    if plan.get("subscription") and quota.get("windows"):
                        plan_note = "Step Plan 订阅在，但没给积分桶"
    except (OSError, ValueError, RuntimeError):
        pass
    # 2) 活动额度 + 3) 按量余额
    residual, total_c, credits_ok = 0.0, 0.0, False
    expires, days = "接口未提供有效期", None
    try:
        total_c, residual, grants = _stepcode_grants(login)
        credits_ok = True
        best = None
        for g in grants:
            try:
                gleft = float(g.get("credit_residual") or 0)
            except (TypeError, ValueError):
                continue
            when = _stepcode_expiry(g.get("expire_at"))
            if gleft > 0 and when and (best is None or when < best):
                best = when
        if best and residual > 0:
            expires = f"最早 {_cn_date(f'{best.astimezone():%Y-%m-%d %H:%M}')} 到期"
            days = (best - datetime.now(timezone.utc)).total_seconds() / 86400
    except RuntimeError:
        pass
    balance = None
    try:
        auth = json.loads((STEPCODE_DIR / "auth.json").read_text(encoding="utf-8")).get("step") or {}
        key = str(auth.get("access") or "")
        if key:
            code, _, acc = http(STEPCODE_API + "/v1/accounts", headers={
                "Authorization": f"Bearer {key}", "Accept": "application/json",
                "x-step-client": "stepcode-desktop", "User-Agent": STEPCODE_UA}, timeout=20)
            if isinstance(acc, dict) and isinstance(acc.get("balance"), (int, float)):
                balance = float(acc["balance"])
    except (OSError, ValueError, RuntimeError):
        balance = None
    bal_text = f"按量余额 ¥{balance:.2f}" if balance is not None else ""
    if plan_row:
        pt, pl, pwhen = plan_row
        if pwhen:
            expires = f"最早 {_cn_date(f'{pwhen.astimezone():%Y-%m-%d %H:%M}')} 到期"
            days = (pwhen - datetime.now(timezone.utc)).total_seconds() / 86400
        inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="credits", total=pt, remaining=pl,
                      purchased=0, gifted=pt, used=pt - pl,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"Step Plan 积分 · 剩 {pl:g} / {pt:g} credits"
                           + (f" · 活动额度剩 {residual:g}" if credits_ok else "")
                           + (f" · {bal_text}" if bal_text else ""))
        LEDGER_LINES.append(_balance_line("StepCode", credits=pl))
    elif credits_ok and residual > 0:
        inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="credits", total=total_c, remaining=residual,
                      purchased=0, gifted=total_c, used=total_c - residual,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"活动额度 · 剩 {residual:g} / {total_c:g} credits"
                           + (f" · {bal_text}" if bal_text else ""))
        LEDGER_LINES.append(_balance_line("StepCode", credits=residual))
    elif balance is not None and balance > 0:
        inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="元", remaining=balance, quota_known=False,
                      note=f"按量付费余额 · Step Plan 无订阅、活动额度 0"
                           + ("" if credits_ok else "（活动额度读不到：打开一次 StepCode）"))
        LEDGER_LINES.append(_balance_line("StepCode", credits=balance))
    elif credits_ok and balance is not None:
        inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      unit="元", remaining=0.0, quota_known=False,
                      note="Step Plan 无订阅、活动额度 0、按量余额 ¥0（等下一批掉落）")
    else:
        inventory_add("stepcode", "StepCode", "/Applications/StepCode.app",
                      quota_known=False, state_text="读不到",
                      note="StepCode 额度读不到：打开一次 StepCode 让会话刷新")


# ---------------------------------------------------------------- 魔搭社区（ModelScope 魔粒，只读）
def inventory_msmoli():
    """魔搭社区魔粒：只读 Magpie 的额度卡片。
    为什么续杯不代签：魔搭没有签到 API，Magpie 插件是靠每天调一次 login/info 冒充网页登录
    的副作用来领，插件 README 自己写明这违反魔搭用户协议、平台有权冻结权益或拉黑实名账号。
    所以代签开关留在 Magpie（Settings → Usage → Plugins → msmoli），续杯只如实显示余额与今日领取。"""
    MSMOLI_ICON = str(BASE_DIR / "图标资源" / "msmoli.png")   # 魔搭没有桌面 App，用仓库里的官方图标
    try:
        rec = magpie_provider("msmoli")
    except Exception as e:
        inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
                      quota_known=False, note=f"读不到（Magpie 没在运行：{e}）"[:120],
                      state_text="Magpie 没开")
        return
    if not rec:
        inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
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
            expires = f"{_cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置（每日签到）"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    bits = []
    if used is not None and earned is not None:
        bits.append(f"今日用 {used:g} / 领 {earned:g}")
    # 签到由 Magpie 领，但到账的魔粒记进台账，菜单「今日实领」才不是空话；按日防重
    if earned and earned > 0:
        gid = f"msmoli-{datetime.now():%Y-%m-%d}"
        if not any(l.get("grant_id") == gid for l in LEDGER_LINES) and not (
                LEDGER_FILE.exists() and any(
                    json.loads(raw).get("grant_id") == gid
                    for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines()
                    if raw.strip().startswith("{"))):
            LEDGER_LINES.append({
                "type": "grant", "service": "ModelScope", "amount": earned, "unit": "魔粒",
                "grant_id": gid,
                "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                "note": "魔搭每日签到（Magpie 领取，续杯只记账）",
            })
    bits.append("每日签到由 Magpie 领（续杯不代签）")
    if balance is not None:
        inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
                      unit="魔粒", remaining=balance, quota_known=False,
                      expires=expires, expires_days=days,
                      note=" · ".join(bits))
        LEDGER_LINES.append(_balance_line("ModelScope", credits=balance))
    else:
        inventory_add("msmoli", "魔搭社区", MSMOLI_ICON,
                      quota_known=False, state_text="读不到",
                      note="Magpie 没给出魔粒余额 · " + " · ".join(bits))


# ---------------------------------------------------------------- LobsterAI（有道龙虾，只读 Magpie 凭据签到 + 额度）
# 登录与令牌刷新由 Magpie 的 magpie-lobsterai-auth 独占（refresh token 一次性轮换），
# 续杯只读 ~/.config/magpie/plugin-auth.json 里的 access token，绝不登录、不刷新、不写回。
LOBSTERAI_SERVER_BASE = "https://lobsterai-server.youdao.com"
LOBSTERAI_APP = "/Applications/LobsterAI.app"   # 本机装的龙虾桌面端，借它的图标
LOBSTERAI_KEYFROM = "magpie"
LOBSTERAI_CLIENT_VERSION = "2026.11.16"
LOBSTERAI_CLIENT_CAPABILITIES = (
    "virtual-models-v1,kimi-k3-agentic-v1,thinking-level-control-v1,"
    "upstream-error-details-v1,context-window-selection-v1"
)


def _lobsterai_request(rec, path, method="GET", body=None):
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {rec['access']}",
        "X-LobsterAI-Client-Version": LOBSTERAI_CLIENT_VERSION,
        "X-LobsterAI-Client-Capabilities": LOBSTERAI_CLIENT_CAPABILITIES,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    if rec.get("enterpriseId"):
        headers["X-LobsterAI-Account-Mode"] = "enterprise"
        headers["X-LobsterAI-Enterprise-Id"] = str(rec["enterpriseId"])
    try:
        _, _, resp = http(f"{LOBSTERAI_SERVER_BASE}{path}", method=method,
                          headers=headers, body=body, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise RuntimeError("LobsterAI 登录已过期，等 Magpie 刷新或重登") from e
        raw = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        raise RuntimeError(f"LobsterAI 接口返回 HTTP {e.code}") from e
    if not isinstance(resp, dict):
        raise RuntimeError("LobsterAI 接口返回不是 JSON")
    return resp


def record_lobsterai_grant(amount, rec=None, primary=True):
    """记今天这个账号的 LobsterAI 签到到账。grant_id 带日期和账号，同一天同一账号只记一条。"""
    try:
        val = float(amount or 0)
    except (TypeError, ValueError):
        return
    if val <= 0:
        return
    amt = int(val) if val.is_integer() else val
    acct = "" if (primary or rec is None) else magpie_account_id(rec)
    gid = f"lobsterai-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}"
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    if any(line.get("grant_id") == gid for line in LEDGER_LINES):
        return
    line = {"type": "grant", "service": "LobsterAI", "amount": amt, "unit": "分",
            "grant_id": gid,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "note": "LobsterAI 每日签到"}
    if acct:
        line["account"], line["account_name"] = acct, magpie_account_label(rec)
    LEDGER_LINES.append(line)
    log(f"[LobsterAI] 签到入账 +{amt} 分" + (f"（{line['account_name']}）" if acct else ""))


def _collect_lobsterai_one(rec, primary=True):
    """一个账号的 LobsterAI 每日签到（只读 Magpie 凭据，走官方客户端活动 slot → context → check_in）。"""
    label = magpie_account_label(rec) or "LobsterAI"

    def _load_context(act_code, rev):
        q = urllib.parse.urlencode({"keyfrom": LOBSTERAI_KEYFROM, "configRevision": rev})
        resp = _lobsterai_request(
            rec, f"/api/client-activities/{urllib.parse.quote(act_code, safe='')}/context?{q}"
        )
        code = resp.get("code")
        if code == 51102:
            raise RuntimeError("LobsterAI 登录已过期，等 Magpie 刷新或重登")
        if code != 0:
            raise RuntimeError(f"签到上下文读不到（code={code}）")
        return resp.get("data") if isinstance(resp.get("data"), dict) else {}

    def _already_result(ctx_data):
        st = ctx_data.get("state") if isinstance(ctx_data.get("state"), dict) else {}
        credit = st.get("claimedCredits") or st.get("rewardCredits") or 0
        streak = st.get("claimedDays")
        record_lobsterai_grant(credit, rec, primary)
        bits = []
        try:
            cval = float(credit)
            if cval > 0:
                bits.append(f"+{cval:g} 分")
        except (TypeError, ValueError):
            pass
        if streak:
            bits.append(f"连签 {streak} 天")
        tail = f"（{'，'.join(bits)}）" if bits else ""
        return {"name": label, "state": "already", "detail": f"今日已签到{tail}"}

    try:
        slot_q = urllib.parse.urlencode({
            "keyfrom": LOBSTERAI_KEYFROM,
            "placement": "desktop_sidebar",
            "clientVersion": LOBSTERAI_CLIENT_VERSION,
            "containerApiVersion": 2,
            "platform": "darwin",
        })
        slot_resp = _lobsterai_request(rec, f"/api/client-activities/slot?{slot_q}")
        if slot_resp.get("code") == 51102:
            return {"name": label, "state": "error", "detail": "LobsterAI 登录已过期，等 Magpie 刷新或重登"}
        if slot_resp.get("code") != 0:
            return {"name": label, "state": "error",
                    "detail": f"签到入口读不到（code={slot_resp.get('code')}）"}
        slot_data = slot_resp.get("data") if isinstance(slot_resp.get("data"), dict) else {}
        activity = slot_data.get("activity") if isinstance(slot_data.get("activity"), dict) else None
        act_type = str((activity or {}).get("activityType") or "")
        if (slot_data.get("slotState") != "available" or not activity
                or (act_type and act_type != "daily_check_in")):
            return {"name": label, "state": "idle", "detail": "今天没有可领取的签到活动"}
        act_code = str(activity.get("activityCode") or "").strip()
        if not act_code:
            return {"name": label, "state": "idle", "detail": "今天没有可领取的签到活动"}
        revision = int(activity.get("configRevision") or 0)
        ctx = _load_context(act_code, revision)
        lifecycle = str(ctx.get("lifecycleState") or "")
        if lifecycle and lifecycle != "active":
            return {"name": label, "state": "idle", "detail": "签到活动不在进行中"}
        if ctx.get("loginRequired") and ctx.get("authenticated") is False:
            return {"name": label, "state": "error", "detail": "LobsterAI 登录已过期，等 Magpie 刷新或重登"}
        st = ctx.get("state") if isinstance(ctx.get("state"), dict) else {}
        if st.get("claimedToday") or st.get("completed"):
            return _already_result(ctx)

        cur_rev = int(ctx.get("configRevision") or revision)
        for attempt in (1, 2):
            res = _lobsterai_request(
                rec,
                f"/api/client-activities/{urllib.parse.quote(act_code, safe='')}/actions/check_in?keyfrom={LOBSTERAI_KEYFROM}",
                method="POST",
                body={"configRevision": cur_rev, "idempotencyKey": str(uuid.uuid4()), "payload": {}},
            )
            code = res.get("code")
            if code == 0:
                d = res.get("data") if isinstance(res.get("data"), dict) else {}
                result = d.get("result") if isinstance(d.get("result"), dict) else {}
                new_ctx = d.get("context") if isinstance(d.get("context"), dict) else {}
                new_st = new_ctx.get("state") if isinstance(new_ctx.get("state"), dict) else st
                credit = result.get("creditsGranted") or new_st.get("claimedCredits") or 0
                streak = result.get("claimedDays") or new_st.get("claimedDays")
                record_lobsterai_grant(credit, rec, primary)
                _magpie_cache_clear()
                bits = []
                try:
                    cval = float(credit)
                    if cval > 0:
                        bits.append(f"+{cval:g} 分")
                except (TypeError, ValueError):
                    pass
                if streak:
                    bits.append(f"连签 {streak} 天")
                tail = f"（{'，'.join(bits)}）" if bits else ""
                return {"name": label, "state": "claimed", "detail": f"签到成功{tail}"}
            if code == 51104:
                ctx2 = _load_context(act_code, cur_rev)
                return _already_result(ctx2)
            if code == 51106 and attempt == 1:
                ctx = _load_context(act_code, cur_rev)
                st = ctx.get("state") if isinstance(ctx.get("state"), dict) else {}
                if st.get("claimedToday") or st.get("completed"):
                    return _already_result(ctx)
                cur_rev = int(ctx.get("configRevision") or cur_rev)
                continue
            if code == 51101:
                return {"name": label, "state": "idle", "detail": "签到活动不在进行中"}
            if code == 51102:
                return {"name": label, "state": "error", "detail": "LobsterAI 登录已过期，等 Magpie 刷新或重登"}
            msg = str(res.get("message") or res.get("msg") or "")[:60]
            return {"name": label, "state": "error",
                    "detail": f"签到失败（code={code}{('：' + msg) if msg else ''}）"}
        return {"name": label, "state": "error", "detail": "签到版本冲突，下一轮自动重试"}
    except RuntimeError as e:
        return {"name": label, "state": "error", "detail": str(e)}


def collect_lobsterai():
    """Magpie 里每个 LobsterAI 账号各签一次，汇总成一条 {name, state, detail}。"""
    try:
        recs = magpie_auth_all("lobsterai")
    except RuntimeError as e:
        return {"name": "LobsterAI", "state": "error", "detail": str(e)}
    return _merge_account_items("LobsterAI", [_collect_lobsterai_one(rec, primary=(i == 0))
                                              for i, rec in enumerate(recs)])


def _lobsterai_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = magpie_account_label(rec)
    acct = "" if primary else magpie_account_id(rec)
    return ("lobsterai" if primary else f"lobsterai-{acct}"), acct, (f"LobsterAI（{label}）" if label else "LobsterAI")


def _inventory_lobsterai_one(rec, entry, primary=True):
    """一个账号的额度行：entry 是 Magpie /v1/magpie/quotas 里这个账号那条，口径与 Magpie 卡片一致。"""
    key, acct, name = _lobsterai_ids(rec, primary)
    if not entry:
        inventory_add(key, name, LOBSTERAI_APP, quota_known=False,
                      note="读不到（Magpie 没给出这个账号的额度）", state_text="读不到")
        return
    windows = [w for w in (entry.get("windows") or []) if isinstance(w, dict)]
    bal_text = str(entry.get("balance") or "")
    m = re.search(r"([\d,.]+)", bal_text)
    remaining = float(m.group(1).replace(",", "")) if m else None
    if remaining is None and windows:
        vals = []
        for w in windows:
            if isinstance(w.get("balance"), (int, float)):
                vals.append(float(w["balance"]))
            elif isinstance(w.get("limit"), (int, float)) and isinstance(w.get("amount"), (int, float)):
                vals.append(max(0.0, float(w["limit"]) - float(w["amount"])))
        if vals:
            remaining = sum(vals)
    # 只有接口给出真实 limit 与 amount 时才写分母，绝不把 remaining 当 total 编出假 100%
    total, used = None, None
    limit_wins = [w for w in windows if isinstance(w.get("limit"), (int, float))
                  and w["limit"] > 0 and isinstance(w.get("amount"), (int, float))]
    if limit_wins and len(limit_wins) == len(windows):
        total = sum(float(w["limit"]) for w in limit_wins)
        used = sum(float(w["amount"]) for w in limit_wins)
        if remaining is None:
            remaining = max(0.0, total - used)
    best_pos, best_any = None, None
    for w in windows:
        raw_exp = w.get("resetsAt") or w.get("runsOutAt")
        if not raw_exp:
            continue
        try:
            s = str(raw_exp).strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
                when = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=CST) + timedelta(days=1)
            else:
                when = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.replace(tzinfo=CST)
        except (ValueError, TypeError):
            continue
        if best_any is None or when < best_any:
            best_any = when
        w_rem = w.get("balance")
        if w_rem is None and isinstance(w.get("limit"), (int, float)) and isinstance(w.get("amount"), (int, float)):
            w_rem = float(w["limit"]) - float(w["amount"])
        if w_rem is None or (isinstance(w_rem, (int, float)) and w_rem > 0):
            if best_pos is None or when < best_pos:
                best_pos = when
    exp_dt = best_pos or best_any
    expires, days = "接口未提供有效期", None
    if exp_dt is not None:
        local_exp = exp_dt.astimezone()
        expires = f"最早 {_cn_date(f'{local_exp:%Y-%m-%d %H:%M}')} 到期"
        days = (exp_dt - datetime.now(timezone.utc)).total_seconds() / 86400
    bits = ["Magpie 同一账号"]
    for w in windows:
        wname = str(w.get("name") or "").strip()
        wdisp = str(w.get("display") or "").strip()
        if wname and wdisp:
            bits.append(f"{wname} {wdisp}")
        elif wdisp:
            bits.append(wdisp)
    if remaining is not None:
        inventory_add(key, name, LOBSTERAI_APP,
                      unit="分", total=total, remaining=remaining,
                      purchased=0 if total is not None else None,
                      gifted=total, used=used,
                      quota_known=False, expires=expires, expires_days=days,
                      note=" · ".join(bits))
        line = _balance_line("LobsterAI", credits=remaining)
        if acct:
            line["account"], line["account_name"] = acct, magpie_account_label(rec)
        LEDGER_LINES.append(line)
    else:
        inventory_add(key, name, LOBSTERAI_APP,
                      quota_known=False, state_text="读不到",
                      note="Magpie 没给出 LobsterAI 余额 · " + " · ".join(bits))


def inventory_lobsterai():
    """LobsterAI 额度：Magpie 里每个账号一行，口径与 Magpie 卡片一致。"""
    try:
        recs = magpie_auth_all("lobsterai")
    except RuntimeError as e:
        inventory_add("lobsterai", "LobsterAI", LOBSTERAI_APP,
                      quota_known=False, note=str(e), state_text="没登录")
        return
    try:
        entries = magpie_providers("lobsterai")
    except Exception as e:
        for i, rec in enumerate(recs):
            key, _, name = _lobsterai_ids(rec, i == 0)
            inventory_add(key, name, LOBSTERAI_APP, quota_known=False,
                          note=f"读不到（Magpie 没在运行：{e}）"[:120], state_text="Magpie 没开")
        return
    for i, rec in enumerate(recs):
        label = magpie_account_label(rec)
        entry = next((it for it in entries if str(it.get("user") or "") == label), None)
        _inventory_lobsterai_one(rec, entry, primary=(i == 0))


def inventory_opencode():
    """OpenCode Go 订阅：GET /zen/go/v1/usage 只回 5 小时/周/月三个百分比。
    本机没接 Go 就明确写「没接 Go」，别再说成「本地客户端没有积分」。"""
    key = opencode_go_key()
    if not key:
        inventory_add("opencode", "OpenCode", "/Applications/OpenCode.app",
                      quota_known=False, state_text="没接 Go",
                      note="没找到 OpenCode Go 的 API Key：在 OpenCode 里 /connect 选 OpenCode Go、"
                           "粘贴订阅页的 Key 后这里就会显示；免费模型额度是另一套，不在这里")
        return
    try:
        code, _, data = http(OPENCODE_USAGE_API,
                             headers={"Authorization": f"Bearer {key}",
                                      "Accept": "application/json"})
        if code != 200 or not isinstance(data, dict):
            raise RuntimeError(f"HTTP {code}")
        usage = data.get("usage") or {}
        monthly = usage.get("monthly") or {}
        used_pct = monthly.get("percent")
        if not isinstance(used_pct, (int, float)):
            raise RuntimeError("接口没给百分比")
    except Exception as e:
        msg = human_error(e, "OpenCode")
        inventory_add("opencode", "OpenCode", "/Applications/OpenCode.app",
                      quota_known=False, note=f"读不到（{msg}）",
                      state_text=short_state(msg))
        return
    remain = max(0.0, 100.0 - used_pct)
    bits = []
    for k, label in (("rolling", "5小时"), ("weekly", "本周"), ("monthly", "本月")):
        w = usage.get(k) or {}
        if isinstance(w.get("percent"), (int, float)):
            bits.append(f"{label}已用 {w['percent']:.0f}%")
    reset = monthly.get("resetsAt")
    expires, days = "接口未提供有效期", None
    try:
        ts = float(reset)
        if ts > 1e12:
            ts /= 1000
        when = datetime.fromtimestamp(ts)
        if when > datetime.now():
            expires = f"本月额度 {_cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置"
            days = (when - datetime.now()).total_seconds() / 86400
    except (TypeError, ValueError, OSError):
        pass
    inventory_add("opencode", "OpenCode Go", "/Applications/OpenCode.app",
                  unit="%", total=100, remaining=round(remain, 1),
                  purchased=0, gifted=100, used=used_pct,
                  expires=expires, expires_days=days,
                  note=("OpenCode Go 订阅限额 · " + " · ".join(bits)) if bits else
                       "OpenCode Go 订阅限额（接口只给百分比）")


# ---------------------------------------------------------------- AutoClaw / CodeArts（只读 Magpie 已存凭据）
# 两家的登录和 token 刷新都由 Magpie 的插件独占：刷新令牌是一次性的，
# 续杯再登录一次就会把 Magpie 踢下线（插件 README 明写「共享会互相签出」）。
# 所以这里只读 Magpie 存好的 access token，用它直接调官方接口——
# 不登录、不刷新、不写回。access 过期了就如实说「等 Magpie 刷新」，等它一刷自动恢复。
MAGPIE_AUTH = HOME / ".config" / "magpie" / "plugin-auth.json"
MAGPIE_GATEWAY = "http://127.0.0.1:3425"

AUTOCLAW_CN_HOST = "https://autoglm-api.zhipuai.cn"
AUTOCLAW_GLOBAL_HOST = "https://autoglm-api.autoglm.ai"
AUTOCLAW_APP_ID = "100003"
AUTOCLAW_APP_KEY = "38d2391985e2369a5fb8227d8e6cd5e5"
AUTOCLAW_PRODUCT = "autoclaw"
AUTOCLAW_CN_CHANNEL = "AutoClaw26"
AUTOCLAW_CN_VERSION = "2.1.0"
# AutoClaw 2.6 客户端「连续签到卡片」（+300/天，连签 3/7 天有加成）：走 identity_gateway，
# 请求头照官方 2.6.0 客户端（X-Channel: official + zwork UA）。国内主域名是加速域名，
# autoglm-api.zhipuai.cn 也有这条路由、只作备用。
AUTOCLAW_CHECKIN_HOSTS = ("https://autoglm-acceleration-api.zhipuai.cn",
                          "https://autoglm-api.zhipuai.cn")
AUTOCLAW_CHECKIN_VERSION = "2.6.0"
AUTOCLAW_CHECKIN_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) zwork/2.6.0 Chrome/152.0.7977.130 "
                       "Electron/44.7.0 Safari/537.36")


def magpie_auth(provider):
    """Magpie 存的那一家的登录记录（只读）。缺文件/缺记录都抛一句人话。"""
    if not MAGPIE_AUTH.exists():
        raise RuntimeError("没找到 Magpie 的登录记录，先在 Magpie 里登录一次")
    try:
        data = json.loads(MAGPIE_AUTH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"Magpie 登录记录读不了（{e}）")
    rec = data.get(provider)
    if not isinstance(rec, dict) or not rec.get("access"):
        raise RuntimeError(f"Magpie 里没有 {provider} 的登录，先在 Magpie 里登录一次")
    return rec


def magpie_auth_all(provider):
    """Magpie 里这一家的全部登录记录（只读）。主账号的键就是 provider，多出来的账号是 provider#<后缀>。"""
    if not MAGPIE_AUTH.exists():
        raise RuntimeError("没找到 Magpie 的登录记录，先在 Magpie 里登录一次")
    try:
        data = json.loads(MAGPIE_AUTH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RuntimeError(f"Magpie 登录记录读不了（{e}）")
    recs = []
    for key in [provider] + [k for k in data if k.startswith(provider + "#")]:
        rec = data.get(key)
        if isinstance(rec, dict) and rec.get("access"):
            recs.append(rec)
    if not recs:
        raise RuntimeError(f"Magpie 里没有 {provider} 的登录，先在 Magpie 里登录一次")
    return recs


def magpie_account_id(rec):
    """账号的稳定短标识（uid 的 sha1 前 8 位）：盘查行 key 和台账分账号都靠它。"""
    return hashlib.sha1(str(rec.get("uid") or rec.get("accountId") or "").encode()).hexdigest()[:8]


def magpie_account_label(rec):
    """账号在菜单里的名字：Magpie 存的就是打码后的手机号或昵称。"""
    return str(rec.get("accountId") or rec.get("name") or "").strip()


def _merge_account_items(name, results):
    """同一家多个账号的结果并成一条 {name, state, detail}：有真失败就报 error，明细里写清谁怎么样。"""
    states = [r["state"] for r in results]
    state = "error" if "error" in states else next(
        (s for s in ("claimed", "already", "idle", "none") if s in states), "none")
    return {"name": name, "state": state,
            "detail": "；".join(f"{r['name']} {r['detail']}" for r in results)}


def magpie_access_left(rec):
    """access 还剩多少小时。Magpie 存的是毫秒或秒级时间戳。"""
    exp = rec.get("expires") or 0
    ts = exp / 1000 if exp > 1e12 else exp
    return (ts - time.time()) / 3600 if ts else None


def autoclaw_headers(token):
    """AutoClaw 桌面端的业务头：X-Auth-Sign 是 md5(APP_ID&时间戳&APP_KEY)。"""
    ts = str(int(time.time()))
    sign = hashlib.md5(f"{AUTOCLAW_APP_ID}&{ts}&{AUTOCLAW_APP_KEY}".encode()).hexdigest()
    return {
        "Content-Type": "application/json", "Accept": "*/*",
        "User-Agent": f"AutoClaw/{AUTOCLAW_CN_VERSION} (mac-arm64)",
        "X-Version": AUTOCLAW_CN_VERSION, "X-Tm": "mac",
        "X-Product": AUTOCLAW_PRODUCT, "X-Auth-Appid": AUTOCLAW_APP_ID,
        "X-Auth-TimeStamp": ts, "X-Auth-Sign": sign,
        "X-Lang": "zh-CN", "X-Channel": AUTOCLAW_CN_CHANNEL,
        "Authorization": f"Bearer {token}",
    }


def autoclaw_api(host, path, token, method="GET", body=None):
    code, _, data = http(f"{host}{path}", method=method,
                         headers=autoclaw_headers(token), body=body, timeout=20)
    if code in (401, 403):
        raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）")
    if code != 200:
        raise RuntimeError(f"{path} 返回 HTTP {code}")
    return data if isinstance(data, dict) else {}


def _jwt_claim(token, name):
    """不校验签名，只取自己账号 JWT 里的字段（device_id 在登录时写进 token）。"""
    try:
        payload = str(token).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get(name)
    except (IndexError, ValueError):
        return None


def _autoclaw_active_call(token, device_id):
    """触发「登录领积分」类活跃奖励。服务端只在官方桌面端指纹下记录活跃事件：
    AutoClaw20 / 2.2.0 / win-x64，缺这个指纹 code=0 但不发奖励（插件作者实测）。"""
    ts = str(int(time.time()))
    headers = {
        "Content-Type": "application/json", "Accept": "*/*",
        "User-Agent": "AutoClaw/2.2.0 (win-x64)", "X-Version": "2.2.0",
        "X-Tm": "win-x64", "X-Product": AUTOCLAW_PRODUCT,
        "X-Auth-Appid": AUTOCLAW_APP_ID, "X-Auth-TimeStamp": ts,
        "X-Auth-Sign": hashlib.md5(f"{AUTOCLAW_APP_ID}&{ts}&{AUTOCLAW_APP_KEY}".encode()).hexdigest(),
        "X-Lang": "zh-CN", "X-Channel": "AutoClaw20",
        "Authorization": f"Bearer {token}",
    }
    code, _, data = http("https://autoglm-api.zhipuai.cn/userapi/v1/user-info",
                         method="POST", headers=headers,
                         body={"source_id": AUTOCLAW_PRODUCT, "device_id": device_id},
                         timeout=20)
    if code in (401, 403):
        raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）")
    if code != 200:
        raise RuntimeError(f"user-info 返回 HTTP {code}")
    env = data if isinstance(data, dict) else {}
    if env.get("code") not in (0, None):
        raise RuntimeError(f"user-info 未确认（code={env.get('code')}）")
    return env


def _autoclaw_campaign_credits(token):
    """活动钱包流水里的当日 credit（>0）。返回 [{id, amount, occurred_at, activity_id, event_type}]；
    读不到时抛 RuntimeError，不把「查不到」伪装成「没有奖励」。"""
    code, _, data = http(
        "https://autoglm-api.zhipuai.cn/agent-assetmgr/api/v1/ledgers_std"
        f"?biz_app_id={AUTOCLAW_PRODUCT}&page_size=200&wallet_scope=campaign",
        headers=autoclaw_headers(token), timeout=20)
    if code in (401, 403):
        raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）")
    if code != 200:
        raise RuntimeError(f"活动流水返回 HTTP {code}")
    env = data if isinstance(data, dict) else {}
    if env.get("code") not in (0, None) or not isinstance(env.get("data"), dict):
        raise RuntimeError(f"活动流水未确认（code={env.get('code')}）")
    entries = env["data"].get("entries") or []
    tz = timezone(timedelta(hours=8))          # 服务端按北京时间发奖励
    today = datetime.now(tz).date()
    out = []
    for e in entries:
        if not isinstance(e, dict) or e.get("mutation_type") != "credit":
            continue
        if e.get("wallet_scope") != "campaign":   # 任务签到的钱包是 annual，只有活动钱包才是活跃奖励
            continue
        try:
            amount = int(float(e.get("amount") or 0))
        except (TypeError, ValueError):
            continue
        if amount <= 0:
            continue
        occurred = e.get("occurred_at") or ""
        try:
            day = datetime.fromisoformat(occurred).astimezone(tz).date()
        except ValueError:
            continue
        if day != today:
            continue
        md = e.get("metadata") or {}
        eid = str(e.get("id") or md.get("activity_id") or occurred)
        out.append({"id": eid, "amount": amount, "occurred_at": occurred,
                    "activity_id": str(md.get("activity_id") or ""),
                    "event_type": str(md.get("event_type") or "")})
    return out


def _collect_autoclaw_active(rec, token):
    """触发并核对「登录领积分」类活跃奖励，并把当日流水中台账还没有的条目补记进台账。
    返回 (detail_suffix, state_hint)；state_hint 是 claimed / already / none。"""
    device_id = _jwt_claim(token, "device_id") or _jwt_claim(rec.get("refresh"), "device_id") or ""
    _autoclaw_active_call(token, device_id)
    entries = _autoclaw_campaign_credits(token)
    # 只认「登录领积分」类（user_active）条目：2.6 连签卡片的每日奖励（autoclaw_checkin_daily）
    # 也会进同一批活动流水，那笔钱由 _collect_autoclaw_checkin 按 biz_date 统一记账，
    # 这里再记就是同一笔入两次（2026-12-08 实测卡片 300 出现在此流水里发现）
    entries = [e for e in entries
               if "user_active" in (e.get("activity_id") or "")
               or "user_active" in (e.get("event_type") or "")]
    # 去重基准是台账里已有的 grant_id：流水里"已领过"的条目也要补进台账，否则今日实领算不准
    existing = set()
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            existing.add(d.get("grant_id"))
    fresh, day_sum = [], 0
    for e in entries:
        day_sum += e["amount"]
        gid = f"autoclaw-ledger-{e['id']}"
        if gid in existing or any(line.get("grant_id") == gid for line in LEDGER_LINES):
            continue
        fresh.append(e)
        LEDGER_LINES.append({
            "type": "grant", "service": "AutoClaw", "amount": e["amount"], "unit": "分",
            "grant_id": gid,
            "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "note": "AutoClaw 活跃奖励（活动流水自动入账）",
        })
        log(f"[AutoClaw] 活跃奖励入账 +{e['amount']}（{e['activity_id'] or e['event_type'] or 'campaign'}）")
    if fresh:
        return f"｜活跃奖励 +{sum(e['amount'] for e in fresh)}", "claimed"
    if day_sum > 0:
        return f"｜活跃奖励已领过（今日累计 +{day_sum}）", "already"
    return "｜活跃奖励没有可领", "none"


def _autoclaw_checkin_headers(token):
    ts = str(int(time.time()))
    return {
        "Accept": "application/json", "User-Agent": AUTOCLAW_CHECKIN_UA,
        "X-Version": AUTOCLAW_CHECKIN_VERSION, "X-Tm": "mac",
        "X-Product": AUTOCLAW_PRODUCT, "X-Auth-Appid": AUTOCLAW_APP_ID,
        "X-Auth-TimeStamp": ts,
        "X-Auth-Sign": hashlib.md5(f"{AUTOCLAW_APP_ID}&{ts}&{AUTOCLAW_APP_KEY}".encode()).hexdigest(),
        "X-Lang": "zh-CN", "X-Channel": "official",
        "X-Request-ID": str(uuid.uuid4()), "x-trace-id": str(uuid.uuid4()),
        "Authorization": f"Bearer {token}",
    }


def _autoclaw_checkin_call(path, token, method="GET", body=None):
    """identity_gateway：主域名不通/5xx 就换备用域名；返回带 code 的 envelope。"""
    last = ""
    for host in AUTOCLAW_CHECKIN_HOSTS:
        try:
            code, _, data = http(f"{host}{path}", method=method,
                                 headers=_autoclaw_checkin_headers(token), body=body, timeout=15)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError("Magpie 的 AutoClaw 登录已过期，等它刷新（或打开 Magpie 刷新一次额度）") from e
            last = f"HTTP {e.code}"
            continue
        except Exception as e:
            raise RuntimeError(f"连签奖励接口没连上（{human_error(e, 'AutoClaw')}）") from e
        if code >= 500 or not isinstance(data, dict) or "code" not in data:
            last = f"HTTP {code}"
            continue
        return data
    raise RuntimeError(f"连签奖励接口没有响应（{last or '无响应'}）")


def _autoclaw_card_streak(card):
    return ((card.get("daily") or {}).get("streak") or {}).get("current_streak_days")


def _autoclaw_card_ledger(biz_date, amount):
    """把连签卡片「今天到账」补记进台账——不论谁领的（续杯领的、或使用者自己打开
    桌面端点的，都进同一笔账）。按 biz_date 防重，金额以服务端 claimed_amount 为准。"""
    if amount <= 0 or not biz_date:
        return
    gid = f"autoclaw-card-{biz_date}"
    if any(line.get("grant_id") == gid for line in LEDGER_LINES):
        return
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(raw).get("grant_id") == gid:
                    return
            except ValueError:
                continue
    LEDGER_LINES.append({
        "type": "grant", "service": "AutoClaw", "amount": amount, "unit": "分",
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "note": "AutoClaw 连签奖励（2.6 客户端每日签到卡片）",
    })
    log(f"[AutoClaw] 连签奖励入账 +{amount}（{biz_date}）")


def _collect_autoclaw_checkin(token):
    """领 AutoClaw 2.6 客户端的「连续签到卡片」（+300/天，连签 3/7 天有加成）——
    使用者 2026-12-08 说的「打开桌面端还能领的额外积分」就是这张卡片。接口纯服务端
    可调（Magpie 插件已实测），不用真的打开桌面端，续杯每天自己领。
    返回 (detail_suffix, state_hint)；卡片对本账号隐藏时返回 ("", None) 不占位。"""
    env = _autoclaw_checkin_call("/asset-operation/api/v1/checkin/card", token)
    if env.get("code") != 0:
        raise RuntimeError(f"连签卡片读不到（code={env.get('code')}，{env.get('msg') or '未知'}）")
    card = env.get("data") if isinstance(env.get("data"), dict) else {}
    if card.get("card_visible") is not True:
        return "", None                     # 实验组外：这个账号没有这张卡片，只算任务那套
    biz = str(card.get("biz_date") or "")

    def done_tail(c, amount):
        streak = _autoclaw_card_streak(c)
        _autoclaw_card_ledger(biz, amount)
        if streak:
            return f"｜连签奖励今日已领（+{amount}，连签 {streak} 天）"
        return f"｜连签奖励今日已领（+{amount}）" if amount else "｜连签奖励今日已领"

    if card.get("claim_status") == "claimed":
        return done_tail(card, int(card.get("claimed_amount") or 0)), "already"
    if card.get("claim_status") == "processing":
        return "｜连签奖励发放中（下一轮再查）", None
    res = _autoclaw_checkin_call("/asset-operation/api/v1/checkin/claim", token,
                                 method="POST", body={"client_request_id": str(uuid.uuid4())})
    code = res.get("code")
    if code == 650301:
        return "｜连签奖励今天不可领", None
    if code == 650304:                      # 官方客户端/上一轮已领过：再读一次拿金额
        again = _autoclaw_checkin_call("/asset-operation/api/v1/checkin/card", token)
        now = again.get("data") if isinstance(again.get("data"), dict) else {}
        return done_tail(now or card, int(now.get("claimed_amount") or 0)), "already"
    if code != 0:
        raise RuntimeError(f"连签奖励领取失败（code={code}，{res.get('msg') or '未知'}）")
    d = res.get("data") if isinstance(res.get("data"), dict) else {}
    amount = int(d.get("claimed_amount") or 0)
    result = d.get("result")
    if result == "partial_success":         # 部分到账：已发的记账，其余下轮幂等重试
        _autoclaw_card_ledger(biz, amount)
        return f"｜连签奖励部分到账 +{amount}（其余稍后自动补）", "claimed"
    if result != "success":
        raise RuntimeError(f"连签奖励领取失败（{result or '无结果'}）")
    items = [x for x in (d.get("items") or []) if isinstance(x, dict)]
    if items and all(x.get("replayed") for x in items):
        return done_tail(card, amount)
    streak = ((d.get("streak") or {}).get("current_streak_days")) or _autoclaw_card_streak(card)
    _autoclaw_card_ledger(biz, amount)
    tail = f"（连签 {streak} 天）" if streak else ""
    return f"｜连签奖励 +{amount}{tail}", "claimed"


def inventory_autoclaw():
    """盘查行：积分余额取 Magpie 报的同一个数，口径和它的卡片一致。"""
    try:
        rec = magpie_auth("autoclaw-cn")
    except RuntimeError as e:
        inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      quota_known=False, state_text="没登录", note=str(e))
        return
    try:
        bal = magpie_quota_window("autoclaw-cn", "积分余额")
    except Exception as e:
        bal = None
        log(f"[AutoClaw] Magpie 额度读不到：{e}")
    left = magpie_access_left(rec)
    if bal is None:
        inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      quota_known=False, note="余额读不到（Magpie 没给出积分余额）",
                      state_text="读不到")
        return
    amount = bal.get("balance")
    unit = bal.get("unit") or "积分"
    runs_out = bal.get("runsOutAt")
    expires, days = "接口未提供有效期", None
    if runs_out:
        try:
            when = datetime.fromisoformat(str(runs_out).replace("Z", "+00:00")).astimezone()
            expires, days = f"最低余额 {_cn_date(f'{when:%Y-%m-%d %H:%M}')} 到期", \
                            (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    # 分母用 Magpie 的「本轮消耗」峰值：它是自上次入账以来的最高余额，
    # 和插件卡片上的「本轮消耗」是同一笔账；AutoClaw 本身没有月度总量。
    # 拿不到这个窗口时**不要**拿余额当分母（那会永远显示 100%），退回纯绝对值。
    peak = None
    try:
        win = magpie_quota_window("autoclaw-cn", "本轮消耗")
        v = (win or {}).get("limit")
        if isinstance(v, (int, float)) and v > 0:
            peak = int(v)
    except Exception:
        pass
    # 为什么：AutoClaw 拿不到 Magpie「本轮消耗」峰值时禁止用 max(peak, 余额) 兜底，否则 total=remaining 会变成假 100%，只能退回绝对值
    base = peak if (peak or 0) > 0 and amount is not None and amount <= peak else None
    cred_text = ("" if left is None else
                 (" · 凭据已过期，等 Magpie 刷新" if left <= 0 else f" · 凭据剩 {left:.0f} 小时"))
    if base and base > 0:
        inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      unit=unit, total=base, remaining=amount,
                      purchased=0, gifted=base, used=base - amount, basis=base,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"Magpie 同一账号 · 本轮峰值 {_token_amount(base)} {unit}{cred_text}")
    else:
        inventory_add("autoclaw", "AutoClaw", "/Applications/AutoClaw2.app",
                      unit=unit, total=None, remaining=amount,
                      quota_known=False, expires=expires, expires_days=days,
                      note=f"Magpie 同一账号 · 余额 {_token_amount(int(amount)) if amount else 0} {unit}{cred_text}")
    if amount is not None:
        LEDGER_LINES.append(_balance_line("AutoClaw", credits=amount))


def collect_autoclaw():
    """AutoClaw 每日两笔：task-complete 的每日签到（+200），加 user-info 触发的
    登录活跃奖励（每日签到奖励 + 新用户 1~7 天，金额按活动流水实际到账）。"""
    try:
        rec = magpie_auth("autoclaw-cn")
        token = rec["access"]
    except RuntimeError as e:
        return {"name": "AutoClaw", "state": "error", "detail": str(e)}
    sign_detail, sign_state, sign_got = "", "already", 0
    try:
        tasks = autoclaw_api(AUTOCLAW_CN_HOST, "/autoclaw-proxy/proxy/autoclaw-task-list", token)
        items = tasks.get("data") or []
        task = next((t for t in items if isinstance(t, dict) and t.get("task_id") == "daily_signin"), None)
        if str((task or {}).get("status") or "") == "completed":
            log("[AutoClaw] 每日签到已签过")
        else:
            r = autoclaw_api(AUTOCLAW_CN_HOST, "/autoclaw-proxy/proxy/autoclaw-task-complete",
                             token, method="POST",
                             body={"task_id": "daily_signin", "source_id": AUTOCLAW_PRODUCT})
            data = r.get("data") or {}
            if not data.get("success") and not data.get("already_completed"):
                sign_detail = f"每日签到没成功（{str(r)[:40]}）"
                sign_state = "error"
            elif data.get("already_completed"):
                log("[AutoClaw] 每日签到已签过")
            else:
                sign_got = int(data.get("reward_points") or 0)
                streak = data.get("continuous_days")
                log(f"[AutoClaw] 每日签到成功 +{sign_got} 积分" + (f"，连续 {streak} 天" if streak else ""))
                sign_state = "claimed"
                LEDGER_LINES.append({
                    "type": "grant", "service": "AutoClaw", "amount": sign_got,
                    "unit": "分", "grant_id": f"autoclaw-{datetime.now():%Y-%m-%d}",
                    "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                })
    except RuntimeError as e:
        return {"name": "AutoClaw", "state": "error", "detail": str(e)}
    except Exception as e:
        return {"name": "AutoClaw", "state": "error", "detail": human_error(e, "AutoClaw")}
    # 活跃奖励独立于签到：签到已签过也要触发（服务端幂等，重复调用不重复发放）
    try:
        active_detail, active_state = _collect_autoclaw_active(rec, token)
    except RuntimeError as e:
        return {"name": "AutoClaw", "state": "error", "detail": str(e)}
    except Exception as e:
        return {"name": "AutoClaw", "state": "error", "detail": human_error(e, "AutoClaw")}
    # 连签卡片是第三条链：失败只写进明细，不把已签到的这轮一起报成异常（一条链坏不连坐）
    card_detail, card_state = "", None
    try:
        card_detail, card_state = _collect_autoclaw_checkin(token)
    except RuntimeError as e:
        card_detail = f"｜连签奖励没领成（{e}）"
    except Exception as e:
        card_detail = f"｜连签奖励没领成（{human_error(e, 'AutoClaw')}）"
    if "claimed" in (sign_state, active_state, card_state):
        _magpie_cache_clear()
    inventory_autoclaw()
    states = [sign_state, active_state] + ([card_state] if card_state else [])
    state = "error" if "error" in states else ("claimed" if "claimed" in states else "already")
    if sign_state == "claimed":
        sign_text = f"每日签到 +{sign_got}"
    elif sign_state == "error":
        sign_text = sign_detail or "每日签到失败"
    else:
        sign_text = "每日签到已签过"
    return {"name": "AutoClaw", "state": state, "detail": sign_text + active_detail + card_detail}


def inventory_codearts():
    """盘查行：CodeArts 总积分取 Magpie 报的同一个数。"""
    try:
        rec = magpie_auth("codearts")
    except RuntimeError as e:
        inventory_add("codearts", "CodeArts", "/Applications/CodeArts Agent.app",
                      quota_known=False, state_text="没登录", note=str(e))
        return
    try:
        total = magpie_quota_window("codearts", "总积分")
    except Exception as e:
        total = None
        log(f"[CodeArts] Magpie 额度读不到：{e}")
    left = magpie_access_left(rec)
    if total is None:
        inventory_add("codearts", "CodeArts", "/Applications/CodeArts Agent.app",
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
            expires = f"本月额度 {_cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    remain = (limit - amount) if isinstance(limit, (int, float)) and isinstance(amount, (int, float)) else None
    cred_text = ("" if left is None else
                 (" · 凭据已过期，等 Magpie 刷新" if left <= 0 else f" · 凭据剩 {left:.1f} 小时"))
    inventory_add("codearts", "CodeArts", "/Applications/CodeArts Agent.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=amount,
                  quota_known=False, expires=expires, expires_days=days,
                  note=f"Magpie 同一账号 · 已用 {amount or 0} / {limit or '?'} 分{cred_text}")
    if remain is not None:
        LEDGER_LINES.append(_balance_line("CodeArts", credits=remain))


# 为什么：腾讯 Marvis 插件只有额度查询无签到模块，故只读 Magpie「令牌用量」；该窗口不给 amount 字段，需从 display 文本反算已用量
def inventory_marvis():
    """腾讯 Marvis 令牌：只读 Magpie 报的额度（每天 0 点重置），没有签到通道。
    Magpie 的窗口只有 limit/display，没给 amount/used，所以按 display 解析已用量；
    解析不出来就只报剩余（不编百分比）。"""
    try:
        magpie_auth("marvis")
    except RuntimeError as e:
        inventory_add("marvis", "Marvis", "/Applications/Marvis.app",
                      unit="token", quota_known=False, state_text="没登录", note=str(e))
        return
    try:
        win = magpie_quota_window("marvis", "令牌用量")
    except Exception as e:
        win = None
        log(f"[Marvis] Magpie 额度读不到：{e}")
    if not win:
        inventory_add("marvis", "Marvis", "/Applications/Marvis.app",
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
            expires = f"每日 {_cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    inventory_add("marvis", "Marvis", "/Applications/Marvis.app",
                  unit="token", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=used,
                  quota_known=False, expires=expires, expires_days=days,
                  note=f"Magpie 同一账号 · 腾讯 Marvis 令牌"
                       + (f" · 剩 {_token_amount(int(remain))} token" if remain is not None else ""))
    if remain is not None:
        LEDGER_LINES.append(_balance_line("Marvis", credits=remain))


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
        rec = magpie_auth("codearts")
        cred = _codearts_cred(rec)
        listed = _codearts_request(cred, "GET", "/v1/ops/delivery?channel=IDE")
    except RuntimeError as e:
        return {"name": "CodeArts", "state": "error", "detail": str(e)}
    except Exception as e:
        return {"name": "CodeArts", "state": "error", "detail": human_error(e, "CodeArts")}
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
            return {"name": "CodeArts", "state": "error", "detail": human_error(e, "CodeArts")}
        data = r.get("data") or {}
        if data.get("id") is not None:
            try:
                _codearts_request(cred, "POST", "/v1/ops/confirm", {"campaignId": cid})
            except Exception as e:
                log(f"[CodeArts] 领取确认失败：{e}")
        credit = data.get("benefitAmount") or it.get("benefitAmount") or 0
        claimed += 1
        got += int(credit or 0)
        if credit:
            LEDGER_LINES.append({
                "type": "grant", "service": "CodeArts", "amount": int(credit),
                "unit": "分", "grant_id": f"codearts-{cid}-{datetime.now():%Y-%m-%d}",
                "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            })
    if claimed == 0:
        log("[CodeArts] 今日已签到")
        return {"name": "CodeArts", "state": "already", "detail": "今日已领取"}
    log(f"[CodeArts] 领取成功 {claimed} 项 +{got} 分")
    _magpie_cache_clear()
    inventory_codearts()
    return {"name": "CodeArts", "state": "claimed", "detail": f"领取成功 +{got} 分"}


def zcode_secret():
    """ZCode 本机凭据的兜底密钥（抄 CreditDaddy）：SHA256("zcode-credential-fallback:<平台>:<home>:<用户名>")。"""
    user = os.environ.get("USER") or HOME.name
    return hashlib.sha256(f"zcode-credential-fallback:darwin:{HOME}:{user}".encode()).digest()


def _b64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


ZCODE_KEY_FILE = BASE_DIR / ".zcode-key"   # 钥匙串密钥的本地缓存（0600）：定时任务不碰钥匙串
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
    _write_bytes_atomic(ZCODE_KEY_FILE, key)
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
        _, _, resp = http(url, headers=headers)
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
    n = _num_or_none(v)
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
            total = _num_or_none(l.get("usage")) or 0
            used = _num_or_none(l.get("currentValue")) or 0
            parts.append({
                "name": {"TOKENS_LIMIT": "提示次数", "TIME_LIMIT": "使用时长"}.get(l.get("type"), str(l.get("type") or "额度")),
                "unit": {"TOKENS_LIMIT": "次", "TIME_LIMIT": "分钟"}.get(l.get("type"), ""),
                "total": total, "used": used,
                "remaining": _num_or_none(l.get("remaining")) if l.get("remaining") is not None else max(0, total - used),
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
            total = _num_or_none(b.get("total_units")) or 0
            used = _num_or_none(b.get("used_units")) or 0
            remain = _num_or_none(b.get("remaining_units") if b.get("remaining_units") is not None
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
                grant = _num_or_none(e.get("grant_units")) or 0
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


def _token_amount(n):
    if n >= 100_000_000:
        return f"{n / 100_000_000:g} 亿"
    if n >= 10_000:
        return f"{n / 10_000:g} 万"
    return str(n)


def zcode_night_card(claim=False):
    """ZCode 每天 19:00 的免费 Token 卡（Global Build）。先只读：把 preview 的真实结构记进日志，
    确认字段后再开 claim——没见过真实返回就盲领，可能领错东西。
    19 点前直接跳过；失败只记一句，不影响别的家。"""
    if datetime.now(CST).hour < 19:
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
        log(f"[ZCode] 夜间卡查询失败：{e}")
        return
    plans = (r.get("data") or {}).get("plans") or []
    if not plans:
        log("[ZCode] 夜间卡：现在没有可领的卡")
        return
    log(f"[ZCode] 夜间卡：{len(plans)} 个可领，结构 {json.dumps(plans[0], ensure_ascii=False)[:400]}")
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
        inventory_add("zcode-0", "ZCode", ZCODE_APP, note=f"读不到（{e}）")
        return
    if not parts:
        # 不给数字：接口确认名下没有套餐，不是"额度已用完"，也不能当成读不到
        inventory_add("zcode-0", "ZCode", ZCODE_APP, unit="", quota_known=False,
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
            when_text = _cn_date(when.strftime("%Y-%m-%d %H:%M"))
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
        inventory_add(f"zcode-{n}", name, ZCODE_APP,
                      unit=p["unit"] or "token",
                      total=total or None, remaining=remain,
                      purchased=0, gifted=p["total"], used=used,
                      expires=expires, expires_days=days,
                      note=f"{source}；已用 {_token_amount(int(used))}，剩 {_token_amount(int(remain))}",
                      current=is_current)


DEEPSEEK_KEY_FILE = BASE_DIR / ".deepseek-key"
# 官方 /user/balance 不给有效期；这份文件里填你在后台看到的到期时间，没有就如实写"接口未提供有效期"
DEEPSEEK_EXPIRES_FILE = BASE_DIR / ".deepseek-expires"


def deepseek_granted_expires():
    try:
        return DEEPSEEK_EXPIRES_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def inventory_deepseek():
    """DeepSeek 余额（官方接口，API Key 存在本机 .deepseek-key，0600、不进 git）。"""
    if not DEEPSEEK_KEY_FILE.exists():
        inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                      note="余额读不到（没有 API Key）")
        return
    key = DEEPSEEK_KEY_FILE.read_text(encoding="utf-8").strip()
    try:
        code, _, data = http("https://api.deepseek.com/user/balance",
                             headers={"Authorization": f"Bearer {key}",
                                      "Accept": "application/json"})
    except Exception as e:
        inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                      note=f"余额读不到（{e}）")
        return
    if code != 200 or not isinstance(data, dict):
        inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                      note=f"余额读不到（HTTP {code}）")
        return
    infos = data.get("balance_infos") or []
    if not infos:
        inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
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
    inventory_add("deepseek", "DeepSeek", "/Applications/DeepSeek Harness.app",
                  unit=unit, total=None, remaining=total,
                  purchased=num(info.get("topped_up_balance")),
                  gifted=granted, used=None, quota_known=False,
                  expires=(f"赠送到 {_cn_date(granted_expires)}" if granted_expires
                           else ("赠送余额已用完" if (granted or 0) <= 0 else "接口未提供有效期")),
                  expires_days=_days_until(granted_expires),
                  note=f"充值 {info.get('topped_up_balance')} · "
                       f"赠送 {info.get('granted_balance')}（{info.get('currency')}）")


# ---------------------------------------------------------------- 活动监控
WATCH_FILE = BASE_DIR / "活动提醒.json"
# 2026-10-25 瘦身：只留真正抓得到内容的页面。按 活动提醒.json 的基线记录，
# 11 页里只有 Qoder 两个活动文档页和文心快码文档页抓到过句子（其余全是前端渲染的空壳，
# 每轮白跑网络请求）。要扩覆盖就换真数据源（RSS/官方接口），别靠加首页 URL。
WATCH_PAGES = [
    ("Qoder", "https://docs.qoder.cn/events/100credits"),
    ("文心快码", "https://aca.bce.baidu.com/doc/COMATE/s/rlnvnio4a"),
]
WATCH_KEY = re.compile(r"积分|额度|免费|赠送|领取|活动|福利|credit", re.I)
WATCH_ACTION = re.compile(r"领|赠|送|免费|活动|福利|优惠|加赠", re.I)


def _fetch_page_raw(url):
    """抓页面原文；直连偶尔被重置，退回系统代理再试一次。
    docs.qoder.cn 会强制 gzip（就算请求头写 identity），urllib 不会自动解，这里自己解。"""
    last = None
    for opener in (NO_PROXY, PROXIED):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": MINIMAX_UA})
            with opener.open(req, timeout=10) as resp:
                data = resp.read(2_000_000)
                if "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
                    data = gzip.decompress(data)
                return data[:600_000].decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise RuntimeError("活动页 404（可能已下线）") from e
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
    raise last or RuntimeError("抓取不了")


def _html_text(raw):
    raw = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S | re.I)
    return html_lib.unescape(re.sub(r"<[^>]+>", "\n", raw))


def _watch_lines(url):
    """把页面里像"活动公告"的句子挑出来；前端渲染的页面会挑不到，正常。"""
    text = _html_text(_fetch_page_raw(url))
    out = []
    for piece in text.splitlines():
        line = re.sub(r"\s+", " ", piece).strip()
        if not (8 <= len(line) <= 100):
            continue
        if not WATCH_KEY.search(line) or not WATCH_ACTION.search(line):
            continue
        if any(w in line for w in ("首页", "登录", "注册", "解决方案", "合作与生态")):
            continue
        out.append(line)
        if len(out) >= 3:
            break
    return out


def scan_campaigns():
    """抓活动页，跟上次比对；第一次只记基线，不弹提醒。"""
    state = {}
    if WATCH_FILE.exists():
        try:
            state = json.loads(WATCH_FILE.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    pages = state.setdefault("pages", {})
    items = state.setdefault("items", [])
    # 每个页面"这次抓到的文案"：用来判断某条活动是不是已经从页面上撤掉了。
    # 只追加不删除的话，页面换活动后旧标题会一直挂在菜单里（2026-11-25 Qoduck 那条就是）。
    current = state.setdefault("current", {})
    known = {i.get("text") for i in items}
    now = datetime.now()
    for source, url in WATCH_PAGES:
        try:
            lines = _watch_lines(url)
        except Exception as e:
            log(f"[活动] {source} 抓取跳过（{e}）")
            continue
        # 抓成功才更新；抓失败保持上次的结果，别把网络问题当成"活动都撤了"
        live = [l for l in lines if "已结束" not in l]
        if live:
            current[url] = live
        hashes = pages.get(url)
        fresh = 0
        for line in lines:
            if "已结束" in line:
                continue   # 页面上的历史活动：别当新活动记，也别拿去弹提醒
            if line in known:
                continue
            h = hashlib.md5(line.encode("utf-8")).hexdigest()
            if hashes is None or h in hashes:
                continue
            items.append({"source": source, "text": line, "url": url,
                          "found_at": f"{now:%Y-%m-%d %H:%M}"})
            known.add(line)
            fresh += 1
        new_hashes = {hashlib.md5(x.encode("utf-8")).hexdigest() for x in lines}
        pages[url] = sorted(set(hashes or []) | new_hashes)[-500:]
        if fresh:
            log(f"[活动] {source} 发现 {fresh} 条新内容")
    cutoff = f"{(now - timedelta(days=30)):%Y-%m-%d %H:%M}"
    items[:] = [i for i in items if i.get("found_at", "") >= cutoff]
    # 页面上已经挂着不着的活动：不再列出来（哈希还留在 pages 里，重新上架也不会当成新活动刷屏）
    items[:] = [i for i in items
                if i.get("text") in set(current.get(i.get("url") or "", []))
                or (i.get("url") or "") not in current]
    # 早年入库的「【已结束】…」标题也一并清掉，别指望展示层永远记得过滤
    items[:] = [i for i in items if "已结束" not in i.get("text", "")]
    _write_atomic(WATCH_FILE, json.dumps({"pages": pages, "items": items, "current": current},
                                         ensure_ascii=False, indent=1))
    return items


# ---------------------------------------------------------------- 免费模型活动
# Qoder 上一个"某某模型限时免费"就会在活动文档侧栏挂一页（标题带"限时免费"）。
# 从任意一张活动页的侧栏拿全部活动页标题来发现新活动，不必每加一个模型就改代码；
# 结束时间只从正文"活动时间"那一段取，不猜。
# 原来抓 /events/flashoffer 的侧栏；那页 2026-11-23 已 404。改抓 docs 的 llms.txt——
# 它是稳定的全站索引，活动页都带标题（已结束的会标「已结束」），不依赖某张页面还活着。
FREE_MODEL_DISCOVERY = "https://docs.qoder.cn/llms.txt"
CST = timezone(timedelta(hours=8))


def _campaign_end(text):
    """返回 (结束时间, 状态)。结束时间只认"…起至 X 月 X 日 HH:MM"；
    页面明说"结束时间将提前公告"= 还没定，状态 open。"""
    flat = re.sub(r"\s+", " ", text)
    hit = re.search(r"活动时间\s*[：:]?\s*(.{0,260})", flat)
    if not hit:
        return None, "unknown"
    seg = hit.group(1)
    m = re.search(r"至\s*(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})[:：](\d{2})", seg)
    if m:
        year_m = re.search(r"(\d{4})\s*年", seg)
        year = int(m.group(1) or (year_m.group(1) if year_m else datetime.now().year))
        month, day, hour, minute = (int(m.group(i)) for i in (2, 3, 4, 5))
        try:
            # 用当月 1 日加偏移量，31 日 24:00 这类跨月写法也能算对
            end = datetime(year, month, 1, tzinfo=CST) + timedelta(
                days=day - 1, hours=hour, minutes=minute)
        except ValueError:
            return None, "unknown"
        return end, ("ended" if end <= datetime.now(CST) else "active")
    if "结束时间将提前" in flat:
        return None, "open"
    return None, "unknown"


def scan_free_models():
    """抓 Qoder 活动页，记下各模型免费期的结束时间。抓不到就沿用上次的记录。"""
    prev = {}
    if INV_FILE.exists():
        try:
            for m in json.loads(INV_FILE.read_text(encoding="utf-8")).get("free_models") or []:
                if m.get("name"):
                    prev[m["name"]] = m
        except ValueError:
            prev = {}
    try:
        raw = _fetch_page_raw(FREE_MODEL_DISCOVERY)
    except Exception as e:
        log(f"[活动] 免费模型活动页抓取跳过（{e}）")
        return list(prev.values())
    pages = {}
    for title, url in re.findall(r"- \[([^\]]+)\]\((https://docs\.qoder\.cn/events/[^)]+\.md)\)", raw):
        title = html_lib.unescape(title).strip()
        if "已结束" in title:
            continue
        if not any(k in title for k in ("免费使用", "限时免费", "免费额度")):
            continue
        pages[url] = title
    if not pages:
        return []   # 索引抓通了、没有在办的免费活动：如实清空（抓取失败才沿用上次）
    out = []
    for url_md, title in pages.items():
        url = url_md[:-3]   # 展示用去掉 .md
        name = re.sub(r"\s*限时免费.*$", "", title).strip() or title
        try:
            page_raw = _fetch_page_raw(url_md)
        except Exception:
            log(f"[活动] {name} 活动页抓取跳过")
            if name in prev:
                out.append(prev[name])
            continue
        end, status = _campaign_end(_html_text(page_raw))
        if status == "unknown" and name in prev:
            out.append(prev[name])
            continue
        out.append({"name": name, "url": url,
                    "end": end.isoformat() if end else None,
                    "end_text": _cn_date(end.isoformat()) if end else "",
                    "status": status,
                    "note": "官方未公布截止时间，结束前会在活动页公告"
                            if status == "open" else ""})
    if out:
        log("免费模型活动：" + "；".join(
            f"{m['name']} 至 {m['end_text']}" if m.get("end_text")
            else f"{m['name']} 未公布截止" for m in out))
    return out


LEDGER_NAMES = {"qoder": "Qoder", "trae": "Trae", "minimax": "MiniMax", "codebuddy": "CodeBuddy",
                "autoclaw": "AutoClaw", "codearts": "CodeArts", "doubao": "Doubao", "marvis": "Marvis",
                "raccoon": "Raccoon", "lobsterai": "LobsterAI"}


def _merge_last_numbers(new, old):
    """刷新失败时保留上一次的读数，别把菜单栏清空。"""
    if not old or new.get("total") is not None or new.get("remaining") is not None:
        return new
    if old.get("total") is None:
        return new
    # quota_known=false 且没数字：这是"实时确认没有额度/套餐"的说明行，不是刷新失败，
    # 不能把旧数字抄回来再标"上次读数"（ZCode 名下没套餐时会被顶成旧余额）
    if new.get("quota_known") is False:
        return new
    # 为什么：本次明确给出了余额但没有分母（如 AutoClaw 拿不到本轮峰值、MiniMax 只给剩余），属于口径变化而非刷新失败，抄回旧 total 会造出假 100% 且一直散不掉
    if new.get("remaining") is not None and new.get("total") is None:
        return new
    for field in ("unit", "total", "remaining", "purchased", "gifted", "used",
                  "quota_known", "expires"):
        new[field] = old.get(field)
    for field in ("basis", "purchased_remaining", "gifted_remaining",
                  "current", "uid8", "switchable"):
        if field in old:
            new[field] = old.get(field)
    # 旧读数不知道自己现在还剩多久：清掉旧的 expires_days，别让过期项继续显示绿色“N 天后”
    new["expires_days"] = None
    new["stale"] = True
    new["note"] = f"上次读数（本次刷新失败：{new.get('note') or '未知错误'}）"
    return new


def credentials_health():
    """只读能确切知道到期的凭据，提前提醒。
    只报 Qoder 导入账号（约一个月过期）。**2026-11-25 起自动续期**（maintain_qoder_credentials）：
    桌面端账号从登录文件同步，其余账号走 deviceToken/refresh，正常不需要人工重导；
    只有桌面端登录文件读不到（钥匙串没授权）或 refreshToken 也作废时，才提示一次人工动作。
    MiniMax / Kimi 的短时效 access token 由客户端自动续期，WorkBuddy 的由 Magpie 续期，
    拿它们的到期时间做提醒会变成误报，所以一律不预测。函数只读 expiresAt，返回值不含任何 token。"""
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


def compact_ledger():
    """台账历史日归档压缩：保留所有 grant/bonus 行与今日全部 balance 行；
    历史日期的 balance 行按 (service, account, date) 只保留当天最后一条。
    先备份到 领积分台账.jsonl.bak 再原子替换。"""
    if not LEDGER_FILE.exists():
        return 0
    try:
        raw_lines = LEDGER_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    today = f"{datetime.now():%Y-%m-%d}"
    parsed = []
    last_hist = {}
    for idx, raw in enumerate(raw_lines):
        if not raw.strip():
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            parsed.append((raw, None))
            continue
        hist_key = None
        if isinstance(d, dict) and d.get("type") == "balance":
            day = str(d.get("date") or "")
            if day and day < today:
                hist_key = (str(d.get("service") or ""), str(d.get("account") or ""), day)
                last_hist[hist_key] = len(parsed)
        parsed.append((raw, hist_key))
    kept = [raw for pos, (raw, hist_key) in enumerate(parsed)
            if hist_key is None or last_hist.get(hist_key) == pos]
    saved = len(raw_lines) - len(kept)
    if saved <= 0:
        return 0
    try:
        bak = LEDGER_FILE.with_name(f"{LEDGER_FILE.name}.bak")
        _write_atomic(bak, "\n".join(raw_lines) + "\n")
        _write_atomic(LEDGER_FILE, "\n".join(kept) + "\n")
        log(f"[台账] 历史余额归档压缩：{len(raw_lines)} → {len(kept)} 行（省 {saved} 行，备份在 {bak.name}）")
    except OSError as e:
        log(f"[台账] 归档压缩跳过：{e}")
        return 0
    return saved


def write_inventory(campaigns=None, free_models=None):
    """积分盘查：能读到的余额 + 本机台账记录到的领取总数 + 最近的活动 + 免费模型活动。"""
    granted = {}
    granted_by_acct = {}
    expiry = {}
    expiry_by_acct = {}
    since = None
    now_utc = datetime.now(timezone.utc)
    if LEDGER_FILE.exists():
        for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            # bonus 是"领到了但接口不给到期"的零头（猫猫旅行、非积分权益、额外活动）：
            # 单位是分的算进累计已领，次数的不混进来；到期看板仍只读有 expires_at 的记录。
            if d.get("type") in ("grant", "bonus") and d.get("service"):
                svc = d["service"]
                acct = str(d.get("account") or "")
                if d.get("type") == "grant" or (d.get("unit") or "分") == "分":
                    amt = d.get("amount") or 0
                    granted[svc] = granted.get(svc, 0) + amt
                    if acct:
                        granted_by_acct[(svc, acct)] = granted_by_acct.get((svc, acct), 0) + amt
                day = (d.get("date") or d.get("claimed_at") or "")[:10]
                if day and (since is None or day < since):
                    since = day
                exp = d.get("expires_at") or ""
                exp_dt = None
                if exp:
                    try:
                        exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    except ValueError:
                        exp_dt = None
                # 只算还没过期的：作废的额度不再当成"还在"
                if exp_dt and exp_dt > now_utc:
                    if svc not in expiry or exp_dt < expiry[svc][1]:
                        expiry[svc] = (exp, exp_dt)
                    if acct:
                        ak = (svc, acct)
                        if ak not in expiry_by_acct or exp_dt < expiry_by_acct[ak][1]:
                            expiry_by_acct[ak] = (exp, exp_dt)
    attach_recent_models(INVENTORY)
    for row in INVENTORY:
        key = row.get("key") or ""
        svc = LEDGER_NAMES.get(key)
        uid8 = str(row.get("uid8") or "")
        if not svc and key.startswith("qoder-"):
            svc = "Qoder"
            uid8 = uid8 or key.split("-", 1)[1]
        # 多账号行（lobsterai-<账号> / codebuddy-<账号>）只算自己那本账；家族本体行要把
        # 其它账号的入账减掉，剩下的才是它自己的（历史老行没带 account，本来就是它的）
        acct = ""
        if not svc and key.split("-", 1)[0] in ("lobsterai", "codebuddy", "raccoon", "trae") and "-" in key:
            acct = key.split("-", 1)[1]
            svc = LEDGER_NAMES[key.split("-", 1)[0]]
        if row["claimed"] is None and svc:
            if key.startswith("qoder-") and uid8:
                total = granted_by_acct.get((svc, uid8))
            elif acct:
                total = granted_by_acct.get((svc, acct))
            elif svc in ("LobsterAI", "CodeBuddy", "Raccoon", "Trae"):
                total = granted.get(svc, 0) - sum(v for (s, a), v in granted_by_acct.items()
                                                   if s == svc and a)
            else:
                total = granted.get(svc)
            row["claimed"] = total if total else None
        # 没有数字的状态行（如 Wake 掉登录时的「Qoder（自动领通道）」）不挂到期日：
        # 那是台账里别的账号的日期，挂上去会让人以为这行也有余额
        status_only = row.get("quota_known") is False and row.get("total") is None and row.get("remaining") is None
        if not row.get("expires") and not status_only:
            if not svc:
                hit = None
            elif key.startswith("qoder-") and uid8:
                hit = expiry_by_acct.get((svc, uid8))
            elif acct:
                hit = expiry_by_acct.get((svc, acct))
            else:
                hit = expiry.get(svc)
            if hit:
                local_exp = hit[1].astimezone()
                row["expires"] = f"最早 {_cn_date(f'{local_exp:%Y-%m-%d %H:%M}')} 到期"
                row["expires_days"] = (hit[1] - now_utc).total_seconds() / 86400
            elif key in ("qoder", "minimax"):
                row["expires"] = "暂无未过期的领取记录"
    prev = {}
    if INV_FILE.exists():
        try:
            prev = {a.get("key"): a for a in
                    (json.loads(INV_FILE.read_text(encoding="utf-8")).get("apps") or [])}
        except ValueError:
            prev = {}
    INVENTORY[:] = [_merge_last_numbers(row, prev.get(row["key"])) for row in INVENTORY]
    _write_atomic(INV_FILE, json.dumps(
        {"updated_at": f"{datetime.now():%Y-%m-%d %H:%M}", "claimed_since": since or "",
         "apps": INVENTORY, "campaigns": campaigns or [],
         "free_models": free_models or [],
         "credentials": credentials_health()}, ensure_ascii=False, indent=1))


def quit_wake():
    """用完就走，不弹确认、不需人工确认后才做。"""
    quit_app(STARTED_PIDS["wake"], "QoderWake")


def main():
    if not acquire_run_lock(90):
        log("另一轮正在运行，本次跳过")
        return 3   # 为什么是 3：菜单栏 App 认这个退出码，弹"本次跳过"而不是上一次的旧结果
    log("=" * 46)
    started_wake = False
    items = []
    try:
        if not wake_available():
            # 没装 / 已卸载 QoderWake：两个导入账号各自直连领，是正常路径不是故障。
            # 也不用等桌面端刷活动编号，那条只给 Wake 列表补漏用。
            items.append(collect_qoder_direct_only())
        else:
            wait_for_round()   # 放在起 QoderWake 之前：等的这几分钟不用一直占着它的守护进程
            port, started_wake = ensure_wake()
            items.append(collect_qoder(port, wake_cookie(port)))
    except Exception as e:
        say = human_error(e, "Qoder")
        log(f"[Qoder] {say}（原始：{e}）")
        item = {"name": "Qoder", "state": "error", "detail": say}
        # Wake 掉登录不该把健康的直连账号一起拖死：它们照领照读
        try:
            lines = collect_qoder_accounts("")
            inventory_qoder_accounts()
        except Exception as e2:
            log(f"[Qoder] 直连账号也读不到: {e2}")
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
        items.append(item)
        # 不给 quota_known 默认 True：否则 _merge_last_numbers 会把几天前的旧余额抄回来当成"上次读数"，
        # 而现在两个导入账号各有实时行，旧数字只会让人以为余额没变（2026-11-13 买积分后看不到就是这类错觉）
        if wake_available():   # 没装 Wake 就不留这张占位行
            inventory_add("qoder", "Qoder（自动领通道）", "/Applications/Qoder CN.app",
                          quota_known=False, note=f"余额读不到（{say}）",
                          state_text=short_state(say))
    try:
        items.append(collect_trae())
    except Exception as e:
        say = human_error(e, "Trae")
        log(f"[Trae] {say}（原始：{e}）")
        items.append({"name": "Trae", "state": "error", "detail": say})
        inventory_add("trae", "Trae CN", "/Applications/Trae CN.app",
                      note=f"余额读不到（{say}）", state_text=short_state(say))
    try:
        items.append(collect_minimax())
    except Exception as e:
        say = human_error(e, "MiniMax")
        log(f"[MiniMax] {say}（原始：{e}）")
        items.append({"name": "MiniMax", "state": "error", "detail": say})
        inventory_add("minimax", "MiniMax Code", "/Applications/MiniMax Code.app",
                      note=f"余额读不到（{say}）")
    try:
        items.append(collect_workbuddy())
    except Exception as e:
        say = human_error(e, "CodeBuddy")
        log(f"[CodeBuddy] {say}（原始：{e}）")
        items.append({"name": "WorkBuddy", "state": "error", "detail": say})
        inventory_add("codebuddy", "WorkBuddy", "/Applications/WorkBuddy.app",
                      note=f"余额读不到（{say}）")
    try:
        items.append(collect_autoclaw())
    except Exception as e:
        say = human_error(e, "AutoClaw")
        log(f"[AutoClaw] {say}（原始：{e}）")
        items.append({"name": "AutoClaw", "state": "error", "detail": say})
    try:
        items.append(collect_codearts())
    except Exception as e:
        say = human_error(e, "CodeArts")
        log(f"[CodeArts] {say}（原始：{e}）")
        items.append({"name": "CodeArts", "state": "error", "detail": say})
    try:
        items.append(collect_doubao())
    except Exception as e:
        say = human_error(e, "Doubao")
        log(f"[Doubao] {say}（原始：{e}）")
        items.append({"name": "豆包工作", "state": "error", "detail": say})
    try:
        items.append(collect_raccoon())
    except Exception as e:
        say = human_error(e, "Raccoon")
        log(f"[Raccoon] {say}（原始：{e}）")
        items.append({"name": "商汤小浣熊", "state": "error", "detail": say})
    try:
        items.append(collect_stepcode())
    except Exception as e:
        say = human_error(e, "StepCode")
        log(f"[StepCode] {say}（原始：{e}）")
        items.append({"name": "StepCode", "state": "error", "detail": say})
    try:
        items.append(collect_lobsterai())
    except Exception as e:
        say = human_error(e, "LobsterAI")
        log(f"[LobsterAI] {say}（原始：{e}）")
        items.append({"name": "LobsterAI", "state": "error", "detail": say})
    finally:
        if started_wake:
            quit_wake()
    # 领取结果先落盘：后面的余额盘查再出问题，也不能把已经领到的积分卡在内存里
    _flush_ledger_lines()
    inventory_kimi()
    inventory_zcode()
    zcode_night_card()
    inventory_deepseek()
    if not any(r.get("key") == "autoclaw" for r in INVENTORY):
        inventory_autoclaw()
    if not any(r.get("key") == "codearts" for r in INVENTORY):
        inventory_codearts()
    inventory_marvis()
    inventory_raccoon()
    inventory_stepcode()
    inventory_msmoli()
    inventory_lobsterai()
    # 纯只读的余额盘查偶发抖动：等一秒重试一次。各 inventory_* 失败时写「读不到」、
    # 成功时按 key 覆盖同一行，所以重跑是安全的；领取链路一律不重试
    # （MiniMax 的 refresh token 一次性，重复消费会把账号踢下线）。
    for key in [k for k in ("kimi", "deepseek") if k in FAILED_READS]:
        time.sleep(1)
        try:
            BALANCE_REFRESH[key]()
            log(f"[盘查] {key} 首次读不到，重试一次")
        except Exception as e:
            log(f"[盘查] {key} 重试仍读不到：{e}")
    inventory_doubao()
    inventory_opencode()
    write_status(items)
    write_inventory(scan_campaigns(), scan_free_models())
    compact_ledger()
    return 0


BALANCE_REFRESH = {
    "qoder": inventory_qoder,
    "trae": inventory_trae,
    "minimax": inventory_minimax,
    "codebuddy": inventory_workbuddy,
    "kimi": inventory_kimi,
    "doubao": inventory_doubao,
    "opencode": inventory_opencode,
    "zcode": inventory_zcode,       # 双桶套餐会出两行（zcode-0 / zcode-1）
    "deepseek": inventory_deepseek,
    "autoclaw": inventory_autoclaw,
    "codearts": inventory_codearts,
    "marvis": inventory_marvis,
    "raccoon": inventory_raccoon,
    "stepcode": inventory_stepcode,
    "msmoli": inventory_msmoli,
    "lobsterai": inventory_lobsterai,
}


# 为什么：前台 15 秒刷新与后台 60 秒轮询共用 10~120 秒窗口，防止高频 15 秒刷新因间隔短把正在消耗状态错误归零
def _recent_burn_ratio(new, old, now):
    """近期消耗速度：用相邻两次剩余额度的下降比例，折算成“当前余额每小时消耗多少”。
    兼容前台 15 秒刷新与后台 60 秒轮询（10~120 秒内的真实下降）；额度上涨、刷新中断或读数缺失都不算正在消耗。"""
    if not old:
        return 0.0
    try:
        prev = float(old.get("remaining"))
        cur = float(new.get("remaining"))
        seen = datetime.fromisoformat(str(old.get("observed_at") or "").replace("Z", "+00:00"))
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        elapsed = (now - seen).total_seconds()
    except (TypeError, ValueError):
        return 0.0
    if prev <= 0 or cur >= prev or not 10 <= elapsed <= 120:
        return 0.0
    return min(1.0, (prev - cur) / prev / elapsed * 3600)


def refresh_balance(keys):
    """刷新指定几家余额，合并进 积分盘查.json，不动其他家的数据。
    一家可能出多行（ZCode 双桶），逐行按 key 合并。
    keys 传一家是 --balance 单家刷新，传全部就是 --balance-all 整轮刷新：
    多目标时并发拉取、主线程统一合并写入，避免单家超时拖死整轮。"""
    global QUIET
    if not acquire_run_lock():
        return 3   # 同 main()：让菜单栏知道这次没刷新，别把它算成刚刷过
    QUIET = True
    INVENTORY.clear()
    failed = []
    if len(keys) > 1:
        def _fetch(k):
            BALANCE_REFRESH[k]()
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(keys))) as pool:
            futs = {pool.submit(_fetch, k): k for k in keys}
            for fut, k in futs.items():
                try:
                    fut.result()
                except Exception as e:
                    failed.append(k)
                    log(f"[盘查] {k} 刷新异常：{e}")
        # 并发写完后按 keys 声明顺序重排，保持积分盘查.json 输出稳定
        def _key_rank(row):
            rk = row.get("key") or ""
            for idx, base in enumerate(keys):
                if rk == base or rk.startswith(base + "-"):
                    return (idx, rk)
            return (len(keys), rk)
        INVENTORY.sort(key=_key_rank)
    else:
        for key in keys:
            try:
                BALANCE_REFRESH[key]()
            except Exception as e:
                failed.append(key)
                log(f"[盘查] {key} 刷新异常：{e}")
    if not INVENTORY:
        return 1
    data = {}
    if INV_FILE.exists():
        try:
            data = json.loads(INV_FILE.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
    apps = data.get("apps") or []
    # 家族前缀：--balance zcode 要替换 zcode-0 / zcode-1 两行
    def in_family(k):
        return any(k == base or k.startswith(base + "-") for base in keys)
    old_by_key = {a.get("key"): a for a in apps if in_family(a.get("key") or "")}
    apps = [a for a in apps if not in_family(a.get("key") or "")]
    attach_recent_models(INVENTORY)
    now_utc = datetime.now(timezone.utc)
    observed_at = now_utc.isoformat(timespec="seconds")
    for new in INVENTORY:
        old = old_by_key.get(new["key"])
        new["observed_at"] = observed_at
        burn = _recent_burn_ratio(new, old, now_utc)
        burn_at = observed_at if burn > 0 else None
        # 前台 15 秒轮询时相邻两拍余额可能尚未再次扣减：若余额没涨且上次下降仍在 120 秒内，
        # 保留上次消耗速率和时间戳，避免 15 秒刷新反复把正在消耗的闪烁清零。
        if burn == 0 and old and (old.get("burn_ratio") or 0) > 0 and old.get("burn_at"):
            try:
                old_cur = _num_or_none(old.get("remaining"))
                new_cur = _num_or_none(new.get("remaining"))
                prev_burn_at = datetime.fromisoformat(str(old["burn_at"]).replace("Z", "+00:00"))
                if prev_burn_at.tzinfo is None:
                    prev_burn_at = prev_burn_at.replace(tzinfo=timezone.utc)
                if (new_cur is not None and old_cur is not None and new_cur <= old_cur
                        and 0 <= (now_utc - prev_burn_at).total_seconds() <= 120):
                    burn = float(old["burn_ratio"])
                    burn_at = old["burn_at"]
            except (TypeError, ValueError):
                pass
        new["burn_ratio"] = burn
        new["burn_at"] = burn_at
        if old is not None:
            if new.get("claimed") is None:
                new["claimed"] = old.get("claimed")
            status_only = (new.get("quota_known") is False
                           and new.get("total") is None and new.get("remaining") is None)
            if not new.get("expires") and not status_only:
                new["expires"] = old.get("expires")
                new["expires_days"] = old.get("expires_days")
        apps.append(_merge_last_numbers(new, old))
    data["apps"] = apps
    data["updated_at"] = f"{datetime.now():%Y-%m-%d %H:%M}"
    _write_atomic(INV_FILE, json.dumps(data, ensure_ascii=False, indent=1))
    # 前台刷新也写余额快照（消耗行跟着实时走），但同一家 10 分钟内只记一条
    _flush_ledger_lines(min_gap=600)
    return 1 if failed and len(failed) == len(keys) else 0


if __name__ == "__main__":
    if "--import-qoder" in sys.argv:
        try:
            c = import_qoder_desktop()
        except RuntimeError as e:
            print(f"导入失败：{e}", file=sys.stderr)
            sys.exit(1)
        print(f"已导入桌面端账号 {c['name'] or c['uid'][:8]}"
              f"（本地账号表共 {len(qoder_accounts_load())} 个，凭据到 {(c['expiresAt'] or '?')[:10]}）")
        print("在 Qoder 里切到另一个账号登录一次，再跑一遍这个脚本，两家余额就能同时显示。")
        sys.exit(0)
    if "--list-qoder-accounts" in sys.argv:
        print(json.dumps(qoder_accounts_for_switch(), ensure_ascii=False))
        sys.exit(0)
    if "--switch-qoder" in sys.argv:
        i = sys.argv.index("--switch-qoder")
        uid = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        if not uid:
            print("用法: 领积分.py --switch-qoder <uid 前 8 位> [--close-qoder]", file=sys.stderr)
            sys.exit(2)
        try:
            r = switch_qoder_account(uid, close_client="--close-qoder" in sys.argv)
        except Exception as e:
            print(f"切换失败：{e}")
            sys.exit(1)
        print(("已经是这个账号了：" if r.get("already") else "切换成功：") + r["name"]
              + ("" if r.get("already") else f"｜重新打开 Qoder 就生效｜原文件备份：{r['backup']}"))
        sys.exit(0)
    if "--balance-all" in sys.argv:
        # 菜单栏后台刷新用：没打开任何一家时也要实时读，一个进程把所有家读一遍
        sys.exit(refresh_balance(list(BALANCE_REFRESH)))
    if "--balance" in sys.argv:
        i = sys.argv.index("--balance")
        key = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        if key not in BALANCE_REFRESH:
            print("用法: 领积分.py --balance qoder|trae|minimax|codebuddy|kimi|zcode|deepseek|autoclaw|codearts|raccoon|stepcode|msmoli|lobsterai", file=sys.stderr)
            sys.exit(2)
        sys.exit(refresh_balance([key]))
    sys.exit(main())
