# -*- coding: utf-8 -*-
"""续杯核心基础设施：路径常量、并发锁、原子写入、HTTP 直连、日志、台账落盘与压缩。"""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request


BASE_DIR = Path(__file__).resolve().parent.parent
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

def _balance_line(service, credits=None, **extra):
    """台账的每日余额快照行。at 是当天时刻（HH:MM）：前台高频刷新也要写快照时，
    靠它做间隔节流，别把台账刷爆。"""
    line = {"type": "balance", "service": service,
            "date": f"{datetime.now():%Y-%m-%d}", "at": f"{datetime.now():%H:%M}"}
    if credits is not None:
        line["credits"] = credits
    line.update(extra)
    return line

APP_BASE = HOME / "Library" / "Application Support"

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

def _token_amount(n):
    if n >= 100_000_000:
        return f"{n / 100_000_000:g} 亿"
    if n >= 10_000:
        return f"{n / 10_000:g} 万"
    return str(n)

CST = timezone(timedelta(hours=8))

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
