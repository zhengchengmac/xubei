# -*- coding: utf-8 -*-
"""续杯 × 🪬 Hamsa 热插拔插件（纯 Python 标准库，零第三方依赖）。

同步至 ~/.config/hamsa/plugins/xubei_quota.py，提供 8 个白名单动作：
- xubei-status (RO): 紧凑额度与今日领分摘要
- xubei-snapshot (RO): 0ms 只读完整结构化快照（对齐菜单栏版 4 段布局 + 真实 App 图标）
- xubei-refresh (RW): 触发单家或全量余额刷新（子进程调用 续杯/.venv/bin/python 领积分.py）
- xubei-claim (RW): 幂等领分 + Hamsa 自动自愈（支持 --no-heal）
- xubei-heal (RW): 仅执行异常自愈动作（支持 --retry 自愈后重跑）
- xubei-qoder-accounts (RO): 列出可切换的 Qoder 账号（不含任何敏感凭据）
- xubei-qoder-switch (RW): 切换 Qoder 桌面端登录账号
- xubei-panel (RO): 拉起本地 web.py 并用 HamsaPanel 打开悬浮微面板
"""

from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import time
from typing import Any


_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_UID8_RE = re.compile(r"^[a-f0-9]{6,16}$")

_SERVICE_MAP: dict[str, str] = {
    "qoder": "Qoder",
    "trae": "Trae",
    "minimax": "MiniMax",
    "codebuddy": "CodeBuddy",
    "autoclaw": "AutoClaw",
    "codearts": "CodeArts",
    "doubao": "Doubao",
    "marvis": "Marvis",
    "raccoon": "Raccoon",
    "stepcode": "StepCode",
    "msmoli": "ModelScope",
    "lobsterai": "LobsterAI",
    "dumate": "DuMate",
    "catpaw": "CatPaw",
}
_DISPLAY_SERVICE_MAP: dict[str, str] = {
    "CodeBuddy": "WorkBuddy",
    "Doubao": "豆包工作",
    "Raccoon": "商汤小浣熊",
    "ModelScope": "魔搭社区",
    "DuMate": "百度搭子",
    "CatPaw": "妙手",
}
_CLAIMED_UNIT: dict[str, str] = {
    "stepcode": "credits",
    "msmoli": "魔粒",
}
_MULTI_ACCOUNT_SERVICES: frozenset[str] = frozenset({
    "Trae",
    "CodeBuddy",
    "Raccoon",
    "LobsterAI",
    "DuMate",
    "CatPaw",
})
_VALID_CLAIMED_UNITS: frozenset[str] = frozenset({"分", "credits", "魔粒"})
_STATE_WORDS: dict[str, str] = {
    "claimed": "刚领到",
    "already": "已领过",
    "none": "没有可领",
    "idle": "没可领",
    "error": "失败",
}

# 与 Sources/main.swift 100% 对齐的菜单栏排序与分组常量
MENU_SEATS: tuple[str, ...] = (
    "qoder", "trae", "codebuddy", "raccoon", "lobsterai", "dumate", "catpaw",
    "minimax", "autoclaw", "doubao", "msmoli", "kimi", "codearts",
)
APP_PRIORITY: tuple[str, ...] = (
    "qoder", "minimax", "codebuddy", "autoclaw", "codearts", "marvis", "raccoon",
    "stepcode", "msmoli", "lobsterai", "dumate", "catpaw", "kimi",
    "zcode", "deepseek", "trae", "doubao", "opencode",
)
GROUPED_FAMILIES: tuple[str, ...] = (
    "qoder", "trae", "codebuddy", "lobsterai", "raccoon", "dumate", "catpaw",
)
_FAMILY_BASES: tuple[str, ...] = (
    "zcode", "qoder", "trae", "codebuddy", "lobsterai", "raccoon", "dumate", "catpaw",
)

_ICON_CACHE: dict[str, str] = {}


def _xubei_dir() -> Path:
    explicit = os.environ.get("XUBEI_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / "软件开发" / "效率工具" / "续杯"


def _icon_cache_dir() -> Path:
    return Path.home() / ".cache" / "hamsa" / "ui" / "xubei_icons"


def _python_bin(xdir: Path) -> str:
    py = xdir / ".venv" / "bin" / "python"
    return str(py) if py.is_file() else "/opt/homebrew/bin/python3"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt).astimezone()
                return dt.astimezone(timezone.utc)
            except ValueError:
                continue
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc)


def _num_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fmt_amount(n: float) -> str:
    if abs(n - round(n)) < 1e-6:
        return str(int(round(n)))
    return f"{n:.2f}".rstrip("0").rstrip(".")


def _quota_percent_text(ratio: float) -> str:
    """与 Sources/main.swift quotaPercentText() 一致：<1% 不四舍五入成 0%，<10% 保留一位小数。"""
    pct = max(0.0, min(ratio, 1.0)) * 100.0
    if 0.0 < pct < 1.0:
        return "<1%"
    if pct < 10.0 and abs(pct - round(pct)) >= 0.05:
        return f"{pct:.1f}%"
    return f"{round(pct):.0f}%"


def _app_family(key: str) -> tuple[str, int]:
    for base in _FAMILY_BASES:
        if key == base:
            return base, -1
        if key.startswith(base + "-"):
            tail = key[len(base) + 1 :]
            return base, int(tail) if tail.isdigit() else 9
    return key, -1


def _app_priority(row: dict[str, Any]) -> int:
    base, n = _app_family(str(row.get("key") or ""))
    try:
        idx = APP_PRIORITY.index(base)
    except ValueError:
        return len(APP_PRIORITY) * 10
    return idx * 10 + (0 if n < 0 else min(n + 1, 9))


def _is_burning(app: dict[str, Any], now_utc: datetime) -> bool:
    ratio = _num_or_none(app.get("burn_ratio"))
    if ratio is None or ratio <= 0:
        return False
    dt = _parse_iso_utc(app.get("burn_at"))
    if dt is None:
        return False
    age = (now_utc - dt).total_seconds()
    return 0.0 <= age <= 120.0


def _expiry_when_text(days_left: float, exp_local_date: str, today_local_date: str) -> str:
    if exp_local_date == today_local_date or days_left < 0.5:
        return "今天"
    d = max(1, int(round(days_left)))
    return f"{d} 天后"


def _load_app_icon_data_uri(app_path: str) -> str:
    """提取 .app 或 .png 的 36x36 PNG 图标并缓存，返回 data:image/png;base64,...；失败返回空字符串。"""
    if not app_path:
        return ""
    if app_path in _ICON_CACHE:
        return _ICON_CACHE[app_path]

    p = Path(app_path)
    if not p.exists():
        _ICON_CACHE[app_path] = ""
        return ""

    cache_dir = _icon_cache_dir()
    digest = hashlib.sha1(app_path.encode("utf-8")).hexdigest()[:16]
    cached_png = cache_dir / f"{digest}.png"

    try:
        if cached_png.is_file() and cached_png.stat().st_size > 0:
            b64 = base64.b64encode(cached_png.read_bytes()).decode("ascii")
            uri = f"data:image/png;base64,{b64}"
            _ICON_CACHE[app_path] = uri
            return uri
    except OSError:
        pass

    src_icon: Path | None = None
    if p.is_file() and p.suffix.lower() in (".png", ".icns", ".tiff"):
        src_icon = p
    elif p.is_dir():
        plist_p = p / "Contents" / "Info.plist"
        res_dir = p / "Contents" / "Resources"
        if plist_p.is_file():
            with contextlib.suppress(Exception):
                with plist_p.open("rb") as fh:
                    icon_name = str(plistlib.load(fh).get("CFBundleIconFile") or "").strip()
                if icon_name:
                    cand = res_dir / (icon_name if "." in icon_name else f"{icon_name}.icns")
                    if cand.is_file():
                        src_icon = cand
        if src_icon is None and res_dir.is_dir():
            icns_list = sorted(res_dir.glob("*.icns"))
            if icns_list:
                src_icon = icns_list[0]

    if src_icon is None:
        _ICON_CACHE[app_path] = ""
        return ""

    if src_icon.suffix.lower() == ".png" and src_icon.stat().st_size <= 8192:
        try:
            b64 = base64.b64encode(src_icon.read_bytes()).decode("ascii")
            uri = f"data:image/png;base64,{b64}"
            _ICON_CACHE[app_path] = uri
            return uri
        except OSError:
            pass

    sips = Path("/usr/bin/sips")
    if not sips.is_file():
        _ICON_CACHE[app_path] = ""
        return ""

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_out = cache_dir / f".{digest}.{os.getpid()}.png"
        r = subprocess.run(
            [str(sips), "-s", "format", "png", "-z", "36", "36", str(src_icon), "--out", str(tmp_out)],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if r.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            os.replace(tmp_out, cached_png)
            b64 = base64.b64encode(cached_png.read_bytes()).decode("ascii")
            uri = f"data:image/png;base64,{b64}"
            _ICON_CACHE[app_path] = uri
            return uri
        tmp_out.unlink(missing_ok=True)
    except (OSError, subprocess.TimeoutExpired):
        pass

    _ICON_CACHE[app_path] = ""
    return ""


def _service_display(svc: str, apps: list[dict[str, Any]]) -> str:
    if svc.startswith("Qoder(") and svc.endswith(")"):
        uid = svc[len("Qoder(") : -1]
        for a in apps:
            if a.get("uid8") == uid and a.get("name"):
                return str(a["name"])
        return svc
    return _DISPLAY_SERVICE_MAP.get(svc, svc)


def _collect_ledger_metrics(
    ledger_path: Path,
    now_local: datetime,
    now_utc: datetime,
) -> dict[str, Any]:
    """一次遍历台账：计算今日实领、累计已领、未过期到期明细与余额消耗趋势。"""
    today = now_local.strftime("%Y-%m-%d")
    totals: dict[tuple[str, str], float] = {}
    qoder_accts: dict[str, float] = {}
    multi_accts: dict[tuple[str, str], float] = {}
    expiries_by_gid: dict[str, dict[str, Any]] = {}
    total_claimed_all = 0.0
    inflows_by_key_day: dict[str, dict[str, float]] = {}
    balance_rows: list[dict[str, Any]] = []

    empty_res = {
        "totals": totals,
        "qoder_accts": qoder_accts,
        "multi_accts": multi_accts,
        "expiries": [],
        "total_claimed_all": 0.0,
        "inflows_by_key_day": inflows_by_key_day,
        "balance_rows": balance_rows,
    }
    if not ledger_path.is_file():
        return empty_res

    try:
        lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return empty_res

    for idx, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        typ = d.get("type")
        svc = str(d.get("service") or "").strip()
        if not svc:
            continue

        if typ == "balance":
            balance_rows.append(d)
            continue
        if typ not in ("grant", "bonus"):
            continue

        unit = str(d.get("unit") or "分").strip() or "分"
        amt = _num_or_none(d.get("amount")) or 0.0
        if unit == "分" and (typ == "grant" or unit == "分"):
            total_claimed_all += amt

        raw_date = str(d.get("date") or "").strip()
        day = ""
        if raw_date:
            day = raw_date[:10]
        else:
            claimed_dt = _parse_iso_utc(d.get("claimed_at"))
            if claimed_dt is not None:
                day = claimed_dt.astimezone(now_local.tzinfo).strftime("%Y-%m-%d")

        acct = str(d.get("account") or "").strip()
        if unit == "分" and day:
            inflows_by_key_day.setdefault(svc, {})
            inflows_by_key_day[svc][day] = inflows_by_key_day[svc].get(day, 0.0) + amt
            if svc == "Qoder" and acct:
                qk = f"Qoder|{acct}"
                inflows_by_key_day.setdefault(qk, {})
                inflows_by_key_day[qk][day] = inflows_by_key_day[qk].get(day, 0.0) + amt
            if svc in _MULTI_ACCOUNT_SERVICES:
                mk = f"{svc}|{acct}"
                inflows_by_key_day.setdefault(mk, {})
                inflows_by_key_day[mk][day] = inflows_by_key_day[mk].get(day, 0.0) + amt

        if unit in _VALID_CLAIMED_UNITS and day == today:
            totals[(svc, unit)] = totals.get((svc, unit), 0.0) + amt
            if svc == "Qoder" and acct:
                qoder_accts[acct] = qoder_accts.get(acct, 0.0) + amt
            if svc in _MULTI_ACCOUNT_SERVICES:
                multi_accts[(svc, acct)] = multi_accts.get((svc, acct), 0.0) + amt

        if typ == "grant":
            exp_dt = _parse_iso_utc(d.get("expires_at"))
            if exp_dt is not None and exp_dt > now_utc:
                gid = str(d.get("grant_id") or f"_row_{idx}")
                local_exp = exp_dt.astimezone(now_local.tzinfo)
                days_left = (exp_dt - now_utc).total_seconds() / 86400.0
                exp_day_str = local_exp.strftime("%Y-%m-%d")
                expiries_by_gid[gid] = {
                    "grant_id": gid,
                    "service": svc,
                    "account": acct,
                    "account_name": str(d.get("account_name") or "").strip(),
                    "amount": amt,
                    "unit": unit,
                    "expires_at": local_exp.strftime("%Y-%m-%d %H:%M"),
                    "expires_day": f"{local_exp.month}月{local_exp.day}日",
                    "when_text": _expiry_when_text(days_left, exp_day_str, today),
                    "expires_iso": exp_dt.isoformat(),
                    "days_left": round(days_left, 2),
                    "note": str(d.get("note") or "").strip(),
                }

    expiries = sorted(expiries_by_gid.values(), key=lambda x: (x["days_left"], x["service"]))[:60]
    return {
        "totals": totals,
        "qoder_accts": qoder_accts,
        "multi_accts": multi_accts,
        "expiries": expiries,
        "total_claimed_all": round(total_claimed_all, 2),
        "inflows_by_key_day": inflows_by_key_day,
        "balance_rows": balance_rows,
    }


def _compute_consumption(
    balance_rows: list[dict[str, Any]],
    inflows_by_key_day: dict[str, dict[str, float]],
    apps: list[dict[str, Any]],
) -> list[str]:
    """复刻 Sources/main.swift 近 7 天日均消耗与预计可用天数。"""
    if not balance_rows:
        return []

    by_svc: dict[str, list[dict[str, Any]]] = {}
    svc_order: list[str] = []
    for r in balance_rows:
        s = str(r.get("service") or "")
        if not s:
            continue
        if s not in by_svc:
            by_svc[s] = []
            svc_order.append(s)
        by_svc[s].append(r)

    lines: list[str] = []
    for svc in svc_order:
        rows = by_svc[svc]
        same_gauge = any(r.get("combined") is True for r in rows)
        filtered = [r for r in rows if r.get("combined") is True] if same_gauge else rows

        groups: list[tuple[str, str, dict[str, tuple[float, float | None]]]] = []
        if svc == "Qoder":
            grouped: dict[str, tuple[str, str, dict[str, tuple[float, float | None]]]] = {}
            g_order: list[str] = []
            for r in filtered:
                uid = str(r.get("account") or "").strip()
                aname = str(r.get("account_name") or "").strip()
                if not uid and not aname:
                    continue
                gkey = uid or aname
                if gkey not in grouped:
                    disp = _service_display(f"Qoder({uid})", apps) if uid else f"Qoder（{aname}）"
                    grouped[gkey] = (disp, f"Qoder|{uid}" if uid else "Qoder", {})
                    g_order.append(gkey)
                d_str = str(r.get("date") or "")[:10]
                if not d_str:
                    continue
                add_on = r.get("add_on") if isinstance(r.get("add_on"), dict) else None
                if add_on and add_on.get("remaining") is not None:
                    rem_v = float(add_on["remaining"])
                    used_v = float(add_on["used"]) if add_on.get("used") is not None else None
                    grouped[gkey][2][d_str] = (rem_v, used_v)
                elif r.get("credits") is not None:
                    grouped[gkey][2][d_str] = (float(r["credits"]), None)
            groups = [grouped[k] for k in g_order if grouped[k][2]]
        elif svc in _MULTI_ACCOUNT_SERVICES:
            grouped_m: dict[str, dict[str, tuple[float, float | None]]] = {}
            m_order: list[str] = []
            for r in filtered:
                acct = str(r.get("account") or "").strip()
                if acct not in grouped_m:
                    grouped_m[acct] = {}
                    m_order.append(acct)
                d_str = str(r.get("date") or "")[:10]
                if d_str and r.get("credits") is not None:
                    grouped_m[acct][d_str] = (float(r["credits"]), None)
            base_disp = _service_display(svc, apps)
            for acct in m_order:
                if not grouped_m[acct]:
                    continue
                disp = base_disp
                if acct:
                    matched = next(
                        (a for a in apps if str(a.get("key") or "").endswith("-" + acct) and a.get("name")),
                        None,
                    )
                    disp = str(matched["name"]) if matched else f"{base_disp}({acct})"
                groups.append((disp, f"{svc}|{acct}", grouped_m[acct]))
        else:
            by_date: dict[str, tuple[float, float | None]] = {}
            for r in filtered:
                d_str = str(r.get("date") or "")[:10]
                if not d_str:
                    continue
                if r.get("credits") is not None:
                    by_date[d_str] = (float(r["credits"]), None)
            if by_date:
                groups.append((_service_display(svc, apps), svc, by_date))

        unit = "分"
        for a in apps:
            fk = str(a.get("key") or "").split("-", 1)[0]
            if _SERVICE_MAP.get(fk) == svc and a.get("unit") and a.get("unit") != "%":
                unit = str(a["unit"])
                break

        for disp, inflow_key, by_date in groups:
            snaps = [(d, *by_date[d]) for d in sorted(by_date.keys())]
            if not snaps:
                continue
            last_d, last_rem, _ = snaps[-1]
            if len(snaps) == 1:
                lines.append(f"{disp} 消耗：今天剩 {_fmt_amount(last_rem)}{unit}")
                continue
            win = snaps[-7:]
            first_d, first_rem, first_used = win[0]
            _, _, last_used = win[-1]
            try:
                dt0 = datetime.strptime(first_d, "%Y-%m-%d")
                dt1 = datetime.strptime(last_d, "%Y-%m-%d")
                span_days = max(1, (dt1 - dt0).days)
            except ValueError:
                span_days = max(1, len(win) - 1)
            if first_used is not None and last_used is not None:
                consumed = max(0.0, last_used - first_used)
            else:
                inflow_map = inflows_by_key_day.get(inflow_key) or {}
                inflow = sum(v for d, v in inflow_map.items() if first_d < d <= last_d)
                consumed = max(0.0, (first_rem + inflow) - last_rem)
            daily = consumed / span_days
            if daily <= 0:
                lines.append(f"{disp} 消耗：累计已用 {_fmt_amount(last_used or 0)}{unit}，剩 {_fmt_amount(last_rem)}{unit}")
            else:
                days_est = int(last_rem // daily)
                lines.append(
                    f"{disp} 消耗：近 {len(win)} 天日均 {_fmt_amount(daily)}{unit}，"
                    f"剩 {_fmt_amount(last_rem)}{unit} 大约够用 {days_est} 天"
                )
    return lines


def _enrich_app_row(
    a: dict[str, Any],
    qoder_accts: dict[str, float],
    multi_accts: dict[tuple[str, str], float],
    totals: dict[tuple[str, str], float],
    now_utc: datetime,
    *,
    icons_map: dict[str, str],
) -> dict[str, Any]:
    key = str(a.get("key") or "")
    family = _app_family(key)[0]
    unit = str(a.get("unit") or "")
    rem = _num_or_none(a.get("remaining"))
    total = _num_or_none(a.get("total"))
    basis = _num_or_none(a.get("basis"))
    denom = basis if (basis is not None and basis > 0) else (total if (total is not None and total > 0) else None)
    exp_days = _num_or_none(a.get("expires_days"))

    expired = exp_days is not None and exp_days < 0
    used_up = rem is not None and rem <= 0
    stale = bool(a.get("stale"))
    unreadable = total is None and rem is None
    usable = a.get("usable") is not False
    dead = expired or used_up or stale or unreadable or (not usable)

    ratio: float | None = None
    if unit == "%" and rem is not None:
        ratio = max(0.0, min(rem / 100.0, 1.0))
    elif denom is not None and denom > 0 and rem is not None:
        ratio = max(0.0, min(rem / denom, 1.0))

    pct_text = _quota_percent_text(ratio) if ratio is not None else ""
    has_denom = (denom is not None and denom > 0 and rem is not None) or (unit == "%" and rem is not None)

    purchased_ratio: float | None = None
    gifted_ratio: float | None = None
    used_ratio: float | None = None
    indeterminate_gift = False
    if not dead:
        if denom is not None and denom > 0 and rem is not None:
            rem_clamped = min(max(0.0, rem), denom)
            p_rem = _num_or_none(a.get("purchased_remaining"))
            g_rem = _num_or_none(a.get("gifted_remaining"))
            if p_rem is not None and g_rem is not None:
                p_val = min(max(0.0, p_rem), rem_clamped)
                g_val = max(min(max(0.0, g_rem), rem_clamped - p_val), 0.0)
            else:
                p_val = min(max(0.0, _num_or_none(a.get("purchased")) or 0.0), rem_clamped)
                g_val = max(rem_clamped - p_val, 0.0)
            used_val = max(denom - rem_clamped, 0.0)
            purchased_ratio = round(p_val / denom, 4)
            gifted_ratio = round(g_val / denom, 4)
            used_ratio = round(used_val / denom, 4)
        elif rem is not None and rem > 0:
            indeterminate_gift = True

    uid8 = str(a.get("uid8") or "").strip()
    svc = _SERVICE_MAP.get(family, "")
    claimed_unit = _CLAIMED_UNIT.get(family, "分")
    if family == "qoder" and uid8:
        today_claimed = qoder_accts.get(uid8, 0.0)
    elif svc and svc in _MULTI_ACCOUNT_SERVICES:
        acct = "" if key == family else key[len(family) + 1 :]
        today_claimed = multi_accts.get((svc, acct), 0.0)
    elif svc:
        today_claimed = totals.get((svc, claimed_unit), 0.0)
    else:
        today_claimed = 0.0

    app_path = str(a.get("app") or "").strip()
    if app_path and app_path not in icons_map:
        icons_map[app_path] = _load_app_icon_data_uri(app_path)

    row = dict(a)
    row["family_key"] = family
    row["dead"] = dead
    row["has_denom"] = has_denom
    row["denom"] = denom
    row["ratio"] = round(ratio, 4) if ratio is not None else None
    row["pct_text"] = pct_text
    row["purchased_ratio"] = purchased_ratio
    row["gifted_ratio"] = gifted_ratio
    row["used_ratio"] = used_ratio
    row["indeterminate_gift"] = indeterminate_gift
    row["is_burning"] = (not dead) and _is_burning(a, now_utc)
    row["today_claimed"] = round(today_claimed, 2)
    row["today_claimed_unit"] = claimed_unit
    return row


def _split_apps_like_menubar(apps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """复刻 Sources/main.swift splitApps()：Qoder 在用保底 + 方案 A 固定座次 + dead 按 APP_PRIORITY。"""
    sorted_apps = sorted(apps, key=lambda r: (_app_priority(r), str(r.get("key") or "")))
    q_rows = [r for r in sorted_apps if r.get("family_key") == "qoder" and r.get("key") != "qoder-hint"]
    keep_key = next(
        (
            r.get("key")
            for r in q_rows
            if str(r.get("expires") or "").startswith("桌面端在用") and r.get("remaining") is not None
        ),
        None,
    )
    if keep_key is None:
        keep_key = next((r.get("key") for r in q_rows if r.get("remaining") is not None), None)

    active: list[dict[str, Any]] = []
    dead: list[dict[str, Any]] = []
    for a in sorted_apps:
        rem = _num_or_none(a.get("remaining"))
        exhausted = rem is not None and rem <= 0
        if a.get("dead") and not (a.get("key") == keep_key and not exhausted):
            dead.append(a)
        else:
            active.append(a)

    ordered: list[dict[str, Any]] = []
    seated: set[str] = set()
    for seat in MENU_SEATS:
        rows = [r for r in active if r.get("family_key") == seat]
        if not rows:
            continue
        ordered.extend(rows)
        seated.update(str(r.get("key") or "") for r in rows)
    rest = sorted(
        (r for r in active if str(r.get("key") or "") not in seated),
        key=lambda r: (_num_or_none(r.get("remaining")) or float("inf"), str(r.get("key") or "")),
    )
    active = ordered + rest
    if keep_key:
        idx = next((i for i, r in enumerate(active) if r.get("key") == keep_key), -1)
        if idx > 0:
            active.insert(0, active.pop(idx))
    return active, dead


def build_snapshot(xdir: Path | None = None) -> dict[str, Any]:
    """0ms 纯文件构建续杯完整结构化快照（与菜单栏版同口径 + 真实 App 图标）。"""
    root = xdir or _xubei_dir()
    now_local = datetime.now().astimezone()
    now_utc = now_local.astimezone(timezone.utc)
    today = now_local.strftime("%Y-%m-%d")

    inv = _read_json(root / "积分盘查.json")
    st = _read_json(root / "今日状态.json")
    ledger_m = _collect_ledger_metrics(root / "领积分台账.jsonl", now_local, now_utc)
    totals = ledger_m["totals"]
    qoder_accts = ledger_m["qoder_accts"]
    multi_accts = ledger_m["multi_accts"]
    expiries = ledger_m["expiries"]

    raw_items = st.get("items") if isinstance(st.get("items"), list) else []
    items: list[dict[str, str]] = []
    anomalies: list[dict[str, str]] = []
    ok_count = 0
    error_count = 0
    none_count = 0
    idle_count = 0
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        state_val = str(it.get("state") or "")
        entry = {
            "name": str(it.get("name") or "?"),
            "state": state_val,
            "detail": str(it.get("detail") or ""),
        }
        items.append(entry)
        if state_val == "error":
            error_count += 1
            anomalies.append(entry)
        elif state_val == "none":
            none_count += 1
            anomalies.append(entry)
        elif state_val == "idle":
            idle_count += 1
        elif state_val in ("claimed", "already"):
            ok_count += 1

    raw_apps = inv.get("apps") if isinstance(inv.get("apps"), list) else []
    icons_map: dict[str, str] = {}
    apps_out: list[dict[str, Any]] = []
    expiring_soon_count = 0
    burning_count = 0
    today_claimed_total = 0.0

    for a in raw_apps:
        if not isinstance(a, dict):
            continue
        row = _enrich_app_row(a, qoder_accts, multi_accts, totals, now_utc, icons_map=icons_map)
        if row["today_claimed_unit"] == "分":
            today_claimed_total += row["today_claimed"]
        exp_days = _num_or_none(row.get("expires_days"))
        if not row["dead"] and exp_days is not None and 0 < exp_days <= 3.0:
            expiring_soon_count += 1
        if row["is_burning"]:
            burning_count += 1
        apps_out.append(row)

    active_apps, dead_apps = _split_apps_like_menubar(apps_out)

    free_models_out: list[dict[str, Any]] = []
    for fm in inv.get("free_models") or []:
        if not isinstance(fm, dict):
            continue
        item = dict(fm)
        end_dt = _parse_iso_utc(fm.get("end"))
        item["is_ended"] = (fm.get("status") == "ended") or (end_dt is not None and end_dt <= now_utc)
        free_models_out.append(item)

    # 结论块（与 Sources/main.swift compose() 口径对齐）
    st_date = str(st.get("date") or "")
    st_ran_at = str(st.get("ran_at") or "")
    is_today = st_date == today
    counted = len(items) - idle_count
    progress = f"{ok_count}/{counted}" if items else "没记录"
    if not items:
        head_text, sub_text, head_kind = "还没有运行记录", "等定时任务跑一次，或点操作里的「立即领一次」", "pending"
    elif not is_today:
        head_text = "今天还没跑"
        sub_text = f"上次：{st_date} {st_ran_at}" if st_date else ""
        head_kind = "pending"
    elif anomalies:
        head_text = "今天有异常"
        sub_text = "；".join(f"{x['name']}：{x['detail']}" for x in anomalies)
        head_kind = "error"
    else:
        head_text = "今天已领齐"
        sub_text = ""
        head_kind = "ok"

    # 今日与统计 & 到期分组
    if items:
        verdict = "、".join(f"{x['name']} {_STATE_WORDS.get(x['state'], x['state'])}" for x in items)
        prefix = f"今天 {st_ran_at} 跑过：" if is_today else f"最近一次 {st_date} {st_ran_at}："
        today_line = prefix + verdict + (f"｜{sub_text}" if anomalies else "")
    else:
        today_line = "还没跑过一次领积分"

    exp_groups_raw: dict[str, list[dict[str, Any]]] = {}
    for ex in expiries:
        svc_key = f"Qoder({ex['account']})" if ex["service"] == "Qoder" and ex["account"] else ex["service"]
        exp_groups_raw.setdefault(svc_key, []).append(ex)
    expiry_groups: list[str] = []
    for svc_key, gitems in sorted(exp_groups_raw.items(), key=lambda kv: min(x["days_left"] for x in kv[1])):
        soon = min(gitems, key=lambda x: x["days_left"])
        tot_amt = sum(x["amount"] for x in gitems)
        disp = _service_display(svc_key, apps_out)
        expiry_groups.append(
            f"{disp} 最早 {soon['expires_day']} {_fmt_amount(soon['amount'])} 分到期"
            f"（{soon['when_text']}，共 {len(gitems)} 笔 {_fmt_amount(tot_amt)} 分）"
        )

    consumption = _compute_consumption(ledger_m["balance_rows"], ledger_m["inflows_by_key_day"], apps_out)

    return {
        "updated_at": str(inv.get("updated_at") or ""),
        "claimed_since": str(inv.get("claimed_since") or ""),
        "today": today,
        "header": {
            "head": head_text,
            "sub": sub_text,
            "progress": progress,
            "kind": head_kind,
        },
        "status": {
            "date": st_date,
            "ran_at": st_ran_at,
            "is_today": is_today,
            "items": items,
            "anomalies": anomalies,
            "ok_count": ok_count,
            "error_count": error_count,
            "none_count": none_count,
        },
        "apps": apps_out,
        "active_apps": active_apps,
        "dead_apps": dead_apps,
        "grouped_families": list(GROUPED_FAMILIES),
        "icons": icons_map,
        "expiries": expiries,
        "details": {
            "today_line": today_line,
            "total_claimed": ledger_m["total_claimed_all"],
            "expiry_groups": expiry_groups,
            "consumption": consumption,
        },
        "campaigns": list(inv.get("campaigns") or []),
        "free_models": free_models_out,
        "credentials": list(inv.get("credentials") or []),
        "summary_stats": {
            "active_count": len(active_apps),
            "dead_count": len(dead_apps),
            "expiring_soon_count": expiring_soon_count,
            "today_claimed_total": round(today_claimed_total, 2),
            "burning_count": burning_count,
        },
    }


def _summarize_offline(snap: dict[str, Any]) -> str:
    apps = snap.get("apps") or []
    expiring: list[str] = []
    active: list[str] = []
    exhausted: list[str] = []
    for a in apps:
        name = str(a.get("name") or a.get("key") or "?")
        rem = a.get("remaining")
        unit = str(a.get("unit") or "")
        exp = a.get("expires_days")
        if a.get("dead"):
            exhausted.append(name)
            continue
        if isinstance(rem, (int, float)):
            tag = f"{name}: {rem:g}{unit}"
            if isinstance(exp, (int, float)) and exp <= 3.0:
                expiring.append(f"{tag}(剩{exp:.1f}天)")
            else:
                active.append(tag)
    st = snap.get("status") or {}
    anomalies = st.get("anomalies") or []
    err_txt = "; ".join(f"{i['name']}({i['detail']})" for i in anomalies) if anomalies else "全部已领/正常"
    lines: list[str] = []
    if expiring:
        lines.append("临期优先烧: " + " | ".join(expiring))
    if active:
        lines.append("可用余额: " + " | ".join(active[:8]))
    if exhausted:
        lines.append("已耗尽/不可用: " + ", ".join(exhausted))
    if st.get("date"):
        lines.append(f"今日领分({st.get('date')} {st.get('ran_at')}): {err_txt}")
    return "\n".join(lines) or "暂无额度记录"


def handle_xubei_status(_args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """查看续杯各平台额度状态（优先复用 hamsa.quota_bridge，缺失时自动回退本地只读摘要）。"""
    try:
        from hamsa import quota_bridge

        return quota_bridge.summarize_xubei_quotas()
    except ImportError:
        t0 = time.time()
        xdir = _xubei_dir()
        if not (xdir / "积分盘查.json").is_file():
            return False, {}, f"未找到续杯盘查文件: {xdir / '积分盘查.json'}"
        snap = build_snapshot(xdir)
        return (
            True,
            {
                "pool": "ops:xubei",
                "cost_usd": 0.0,
                "summary": _summarize_offline(snap),
                "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.3f}s action=xubei-status",
            },
            "",
        )


def handle_xubei_snapshot(_args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """0ms 纯本地只读续杯完整结构化快照（盘查、今日状态、台账、到期与活动）。"""
    t0 = time.time()
    xdir = _xubei_dir()
    if not (xdir / "积分盘查.json").is_file() and not (xdir / "今日状态.json").is_file():
        return False, {}, f"未找到续杯数据文件（目录: {xdir}）"
    snap = build_snapshot(xdir)
    stats = snap["summary_stats"]
    st = snap["status"]
    summary = (
        f"续杯快照 updated={snap['updated_at'] or '-'} | "
        f"可用={stats['active_count']} 失效={stats['dead_count']} 临期={stats['expiring_soon_count']} | "
        f"今日实领=+{stats['today_claimed_total']:g}分 | "
        f"状态({st['date']} {st['ran_at']}) 异常={st['error_count'] + st['none_count']}"
    )
    return (
        True,
        {
            "pool": "ops:xubei",
            "cost_usd": 0.0,
            "snapshot": snap,
            "summary": summary,
            "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.3f}s action=xubei-snapshot",
        },
        "",
    )


def handle_xubei_refresh(args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """触发续杯单家或全量余额刷新（子进程调用 领积分.py --balance / --balance-all）。"""
    t0 = time.time()
    xdir = _xubei_dir()
    script = xdir / "领积分.py"
    if not script.is_file():
        return False, {}, f"未找到续杯脚本: {script}"

    clean = [str(a).strip() for a in (args or []) if str(a).strip()]
    target = clean[0].lower() if clean else "all"
    if target in ("all", "--all", "balance-all"):
        cmd_args = ["--balance-all"]
        label = "all"
    else:
        if not _KEY_RE.fullmatch(target):
            return False, {}, f"非法平台 key: {target}"
        cmd_args = ["--balance", target]
        label = target

    exe = _python_bin(xdir)
    try:
        r = subprocess.run(
            [exe, str(script), *cmd_args],
            cwd=str(xdir),
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, {}, f"续杯刷新超时 (60s): {label}"
    except OSError as exc:
        return False, {}, f"续杯刷新启动失败: {exc}"

    if r.returncode == 3:
        snap = build_snapshot(xdir)
        return (
            True,
            {
                "pool": "ops:xubei",
                "cost_usd": 0.0,
                "busy": True,
                "target": label,
                "snapshot": snap,
                "summary": f"续杯另一轮正在运行（锁冲突跳过），已返回最新本地快照（{snap['updated_at']}）",
                "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.2f}s action=xubei-refresh target={label} busy=true",
            },
            "",
        )

    if r.returncode != 0:
        err = (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:400]
        return False, {}, f"续杯刷新失败 ({label}): {err}"

    snap = build_snapshot(xdir)
    stats = snap["summary_stats"]
    return (
        True,
        {
            "pool": "ops:xubei",
            "cost_usd": 0.0,
            "busy": False,
            "target": label,
            "snapshot": snap,
            "summary": f"已刷新 {label} 余额（{snap['updated_at']}）· 可用 {stats['active_count']} · 失效 {stats['dead_count']}",
            "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.2f}s action=xubei-refresh target={label}",
        },
        "",
    )


def handle_xubei_claim(args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """自动领取续杯每日积分并按需自愈（支持 --no-heal）。"""
    clean = [str(a).strip().lower() for a in (args or []) if str(a).strip()]
    auto_heal = "--no-heal" not in clean
    try:
        from hamsa import quota_bridge

        ok, res, err = quota_bridge.run_xubei_claim(auto_heal=auto_heal)
        if ok and isinstance(res, dict):
            res = dict(res)
            res["snapshot"] = build_snapshot(_xubei_dir())
        return ok, res, err
    except ImportError:
        return False, {}, "xubei-claim 需要 hamsa.quota_bridge 运行环境"


def handle_xubei_heal(args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """扫描今日状态异常并执行 Hamsa 自愈动作（支持 --retry 自愈后重跑一次领积分.py）。"""
    t0 = time.time()
    clean = [str(a).strip().lower() for a in (args or []) if str(a).strip()]
    do_retry = "--retry" in clean
    xdir = _xubei_dir()
    st = _read_json(xdir / "今日状态.json")
    if not st:
        return False, {}, f"未找到今日状态文件: {xdir / '今日状态.json'}"

    try:
        from hamsa import quota_bridge
    except ImportError:
        return False, {}, "xubei-heal 需要 hamsa.quota_bridge 运行环境"

    anomalies = quota_bridge._extract_anomalies(st)
    planned = quota_bridge._plan_heal_actions(anomalies)
    if not planned:
        return (
            True,
            {
                "pool": "ops:xubei",
                "cost_usd": 0.0,
                "healed": [],
                "snapshot": build_snapshot(xdir),
                "summary": f"当前异常 {len(anomalies)} 项，无可自动执行的自愈动作。",
                "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.2f}s action=xubei-heal healed=0",
            },
            "",
        )

    logs = quota_bridge._execute_heal_actions(planned, wait_sec=3.0)
    retry_note = ""
    if do_retry and (xdir / "领积分.py").is_file():
        exe = _python_bin(xdir)
        try:
            r = subprocess.run(
                [exe, str(xdir / "领积分.py")],
                cwd=str(xdir),
                text=True,
                capture_output=True,
                timeout=120,
                check=False,
            )
            retry_note = "；已重跑一轮领积分" if r.returncode == 0 else f"；重跑退出码 {r.returncode}"
        except (subprocess.TimeoutExpired, OSError) as exc:
            retry_note = f"；重跑异常({exc})"

    snap = build_snapshot(xdir)
    return (
        True,
        {
            "pool": "ops:xubei",
            "cost_usd": 0.0,
            "healed": logs,
            "snapshot": snap,
            "summary": "自愈执行结果: " + "；".join(logs) + retry_note,
            "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.2f}s action=xubei-heal healed={len(logs)}",
        },
        "",
    )


def handle_xubei_qoder_accounts(_args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """列出可切换的 Qoder 桌面端账号（仅返回 uid8/名称/是否当前，绝不含 token）。"""
    t0 = time.time()
    xdir = _xubei_dir()
    script = xdir / "领积分.py"
    if not script.is_file():
        return False, {}, f"未找到续杯脚本: {script}"
    exe = _python_bin(xdir)
    try:
        r = subprocess.run(
            [exe, str(script), "--list-qoder-accounts"],
            cwd=str(xdir),
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, {}, f"读取 Qoder 账号列表失败: {exc}"
    if r.returncode != 0:
        err = (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:300]
        return False, {}, f"读取 Qoder 账号列表失败: {err}"
    try:
        raw_list = json.loads((r.stdout or "[]").strip())
    except ValueError as exc:
        return False, {}, f"解析 Qoder 账号列表失败: {exc}"

    accounts: list[dict[str, Any]] = []
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            accounts.append({
                "uid8": str(item.get("uid8") or ""),
                "name": str(item.get("name") or ""),
                "current": bool(item.get("current")),
                "expiresAt": str(item.get("expiresAt") or ""),
            })
    desc = "，".join(f"{a['name'] or a['uid8']}{'(当前)' if a['current'] else ''}" for a in accounts) or "(无)"
    return (
        True,
        {
            "pool": "ops:xubei",
            "cost_usd": 0.0,
            "accounts": accounts,
            "summary": f"Qoder 已导入账号 ({len(accounts)}): {desc}",
            "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.2f}s action=xubei-qoder-accounts count={len(accounts)}",
        },
        "",
    )


def handle_xubei_qoder_switch(args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """切换 Qoder 桌面端登录账号：xubei-qoder-switch <uid8> [--close-qoder]。"""
    t0 = time.time()
    clean = [str(a).strip() for a in (args or []) if str(a).strip()]
    if not clean:
        return False, {}, "xubei-qoder-switch 需要参数 <uid8> [--close-qoder]"
    uid8 = clean[0].lower()
    if not _UID8_RE.fullmatch(uid8):
        return False, {}, f"非法 uid8 格式: {uid8}"
    close_qoder = any(a == "--close-qoder" for a in clean[1:])

    xdir = _xubei_dir()
    script = xdir / "领积分.py"
    if not script.is_file():
        return False, {}, f"未找到续杯脚本: {script}"
    cmd = [_python_bin(xdir), str(script), "--switch-qoder", uid8]
    if close_qoder:
        cmd.append("--close-qoder")
    try:
        r = subprocess.run(cmd, cwd=str(xdir), text=True, capture_output=True, timeout=20, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, {}, f"切换 Qoder 账号失败: {exc}"
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if r.returncode != 0:
        return False, {}, err or out or f"切换失败 (exit {r.returncode})"

    snap = build_snapshot(xdir)
    return (
        True,
        {
            "pool": "ops:xubei",
            "cost_usd": 0.0,
            "uid8": uid8,
            "snapshot": snap,
            "summary": out or f"已切换 Qoder 账号至 {uid8}",
            "receipt": f"RECEIPT status=OK pool=ops:xubei elapsed={time.time()-t0:.2f}s action=xubei-qoder-switch uid8={uid8}",
        },
        "",
    )


def handle_xubei_panel(args: list[str]) -> tuple[bool, dict[str, Any], str]:
    """拉起本地 Web 控制台并用原生 HamsaPanel 打开续杯悬浮微面板。"""
    try:
        from hamsa import ops_runtime
    except ImportError:
        return False, {}, "xubei-panel 需要 hamsa.ops_runtime 运行环境"

    opts: list[str] = ["--ui=xubei", "--app", "--size=540x640", "--title=续杯"]
    for raw in args or []:
        tok = str(raw).strip()
        if not tok:
            continue
        if tok in ("--float", "--chrome") or tok.startswith("--size=") or tok.isdigit():
            opts.append(tok)
    return ops_runtime.console_open(opts)


_REQUIRES = {
    "paths": [
        "~/软件开发/效率工具/续杯/领积分.py",
        "~/软件开发/效率工具/续杯/.venv/bin/python",
        "~/软件开发/效率工具/续杯/积分盘查.json",
    ],
}

ACTIONS = {
    "xubei-status": {
        "handler": handle_xubei_status,
        "description": "查看续杯各平台额度状态",
        "read_only": True,
        "requires": _REQUIRES,
    },
    "xubei-snapshot": {
        "handler": handle_xubei_snapshot,
        "description": "0ms 只读续杯完整结构化快照（盘查/今日状态/台账/到期/活动）",
        "read_only": True,
        "requires": _REQUIRES,
    },
    "xubei-refresh": {
        "handler": handle_xubei_refresh,
        "description": "刷新续杯单家或全量余额（参数: [key|all]）",
        "read_only": False,
        "requires": _REQUIRES,
    },
    "xubei-claim": {
        "handler": handle_xubei_claim,
        "description": "自动领取续杯每日积分并按需自愈（支持 --no-heal）",
        "read_only": False,
        "requires": _REQUIRES,
    },
    "xubei-heal": {
        "handler": handle_xubei_heal,
        "description": "执行续杯异常自愈动作（支持 --retry 自愈后重跑）",
        "read_only": False,
        "requires": _REQUIRES,
    },
    "xubei-qoder-accounts": {
        "handler": handle_xubei_qoder_accounts,
        "description": "列出已导入的可切换 Qoder 账号",
        "read_only": True,
        "requires": _REQUIRES,
    },
    "xubei-qoder-switch": {
        "handler": handle_xubei_qoder_switch,
        "description": "切换 Qoder 桌面端账号（参数: <uid8> [--close-qoder]）",
        "read_only": False,
        "requires": _REQUIRES,
    },
    "xubei-panel": {
        "handler": handle_xubei_panel,
        "description": "打开续杯 Hamsa 原生悬浮微面板（支持 --float / --size=WxH）",
        "read_only": True,
        "requires": _REQUIRES,
    },
}
