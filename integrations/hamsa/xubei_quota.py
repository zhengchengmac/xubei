# -*- coding: utf-8 -*-
"""续杯 × 🪬 Hamsa 热插拔插件（纯 Python 标准库，零第三方依赖）。

同步至 ~/.config/hamsa/plugins/xubei_quota.py，提供 8 个白名单动作：
- xubei-status (RO): 紧凑额度与今日领分摘要
- xubei-snapshot (RO): 0ms 只读完整结构化快照（供 /ui/xubei 微面板消费）
- xubei-refresh (RW): 触发单家或全量余额刷新（子进程调用 续杯/.venv/bin/python 领积分.py）
- xubei-claim (RW): 幂等领分 + Hamsa 自动自愈（支持 --no-heal）
- xubei-heal (RW): 仅执行异常自愈动作（支持 --retry 自愈后重跑）
- xubei-qoder-accounts (RO): 列出可切换的 Qoder 账号（不含任何敏感凭据）
- xubei-qoder-switch (RW): 切换 Qoder 桌面端登录账号
- xubei-panel (RO): 拉起本地 web.py 并用 HamsaPanel 打开悬浮微面板
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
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


def _xubei_dir() -> Path:
    explicit = os.environ.get("XUBEI_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / "软件开发" / "效率工具" / "续杯"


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


def _is_burning(app: dict[str, Any], now_utc: datetime) -> bool:
    ratio = _num_or_none(app.get("burn_ratio"))
    if ratio is None or ratio <= 0:
        return False
    dt = _parse_iso_utc(app.get("burn_at"))
    if dt is None:
        return False
    age = (now_utc - dt).total_seconds()
    return 0.0 <= age <= 120.0


def _collect_ledger_metrics(
    ledger_path: Path,
    now_local: datetime,
    now_utc: datetime,
) -> tuple[dict[tuple[str, str], float], dict[str, float], dict[tuple[str, str], float], list[dict[str, Any]]]:
    """一次遍历台账：计算今日实领汇总 + 未过期 grant 到期时间轴。"""
    today = now_local.strftime("%Y-%m-%d")
    totals: dict[tuple[str, str], float] = {}
    qoder_accts: dict[str, float] = {}
    multi_accts: dict[tuple[str, str], float] = {}
    expiries_by_gid: dict[str, dict[str, Any]] = {}

    if not ledger_path.is_file():
        return totals, qoder_accts, multi_accts, []

    try:
        lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return totals, qoder_accts, multi_accts, []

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
        if typ not in ("grant", "bonus") or not svc:
            continue

        unit = str(d.get("unit") or "分").strip() or "分"
        amt = _num_or_none(d.get("amount")) or 0.0

        if unit in _VALID_CLAIMED_UNITS:
            raw_date = str(d.get("date") or "").strip()
            day = ""
            if raw_date:
                day = raw_date[:10]
            else:
                claimed_dt = _parse_iso_utc(d.get("claimed_at"))
                if claimed_dt is not None:
                    day = claimed_dt.astimezone(now_local.tzinfo).strftime("%Y-%m-%d")
            if day == today:
                totals[(svc, unit)] = totals.get((svc, unit), 0.0) + amt
                acct = str(d.get("account") or "").strip()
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
                expiries_by_gid[gid] = {
                    "grant_id": gid,
                    "service": svc,
                    "account": str(d.get("account") or "").strip(),
                    "account_name": str(d.get("account_name") or "").strip(),
                    "amount": amt,
                    "unit": unit,
                    "expires_at": local_exp.strftime("%Y-%m-%d %H:%M"),
                    "expires_iso": exp_dt.isoformat(),
                    "days_left": round(days_left, 2),
                    "note": str(d.get("note") or "").strip(),
                }

    expiries = sorted(expiries_by_gid.values(), key=lambda x: (x["days_left"], x["service"]))[:60]
    return totals, qoder_accts, multi_accts, expiries


def build_snapshot(xdir: Path | None = None) -> dict[str, Any]:
    """0ms 纯文件构建续杯完整结构化快照（供微面板与对话层消费）。"""
    root = xdir or _xubei_dir()
    now_local = datetime.now().astimezone()
    now_utc = now_local.astimezone(timezone.utc)
    today = now_local.strftime("%Y-%m-%d")

    inv = _read_json(root / "积分盘查.json")
    st = _read_json(root / "今日状态.json")
    totals, qoder_accts, multi_accts, expiries = _collect_ledger_metrics(
        root / "领积分台账.jsonl", now_local, now_utc
    )

    raw_items = st.get("items") if isinstance(st.get("items"), list) else []
    items: list[dict[str, str]] = []
    anomalies: list[dict[str, str]] = []
    ok_count = 0
    error_count = 0
    none_count = 0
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
        elif state_val in ("claimed", "already", "idle"):
            ok_count += 1

    raw_apps = inv.get("apps") if isinstance(inv.get("apps"), list) else []
    apps_out: list[dict[str, Any]] = []
    active_count = 0
    dead_count = 0
    expiring_soon_count = 0
    burning_count = 0
    today_claimed_total = 0.0

    for a in raw_apps:
        if not isinstance(a, dict):
            continue
        key = str(a.get("key") or "")
        family = key.split("-", 1)[0] if key else ""
        rem = _num_or_none(a.get("remaining"))
        total = _num_or_none(a.get("total"))
        basis = _num_or_none(a.get("basis"))
        denom = basis if (basis is not None and basis > 0) else (total if (total is not None and total > 0) else None)
        quota_known = bool(a.get("quota_known")) and denom is not None and rem is not None
        usable = a.get("usable") is not False
        stale = bool(a.get("stale"))
        dead = (not usable) or stale or (rem is None) or (rem <= 0)

        ratio: float | None = None
        purchased_ratio: float | None = None
        gifted_ratio: float | None = None
        if quota_known and denom and rem is not None:
            ratio = max(0.0, min(1.0, rem / denom))
            p_rem = _num_or_none(a.get("purchased_remaining"))
            g_rem = _num_or_none(a.get("gifted_remaining"))
            if p_rem is not None or g_rem is not None:
                p_val = max(0.0, p_rem or 0.0)
                g_val = max(0.0, g_rem or 0.0)
                purchased_ratio = max(0.0, min(1.0, p_val / denom))
                gifted_ratio = max(0.0, min(1.0 - purchased_ratio, g_val / denom))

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

        if claimed_unit == "分":
            today_claimed_total += today_claimed

        burning = _is_burning(a, now_utc)
        exp_days = _num_or_none(a.get("expires_days"))
        if not dead:
            active_count += 1
            if exp_days is not None and 0 < exp_days <= 3.0:
                expiring_soon_count += 1
        else:
            dead_count += 1
        if burning:
            burning_count += 1

        row = dict(a)
        row["family_key"] = family
        row["dead"] = dead
        row["ratio"] = round(ratio, 4) if ratio is not None else None
        row["purchased_ratio"] = round(purchased_ratio, 4) if purchased_ratio is not None else None
        row["gifted_ratio"] = round(gifted_ratio, 4) if gifted_ratio is not None else None
        row["is_burning"] = burning
        row["today_claimed"] = round(today_claimed, 2)
        row["today_claimed_unit"] = claimed_unit
        apps_out.append(row)

    free_models_out: list[dict[str, Any]] = []
    for fm in inv.get("free_models") or []:
        if not isinstance(fm, dict):
            continue
        item = dict(fm)
        end_dt = _parse_iso_utc(fm.get("end"))
        item["is_ended"] = (fm.get("status") == "ended") or (end_dt is not None and end_dt <= now_utc)
        free_models_out.append(item)

    return {
        "updated_at": str(inv.get("updated_at") or ""),
        "claimed_since": str(inv.get("claimed_since") or ""),
        "today": today,
        "status": {
            "date": str(st.get("date") or ""),
            "ran_at": str(st.get("ran_at") or ""),
            "is_today": str(st.get("date") or "") == today,
            "items": items,
            "anomalies": anomalies,
            "ok_count": ok_count,
            "error_count": error_count,
            "none_count": none_count,
        },
        "apps": apps_out,
        "expiries": expiries,
        "campaigns": list(inv.get("campaigns") or []),
        "free_models": free_models_out,
        "credentials": list(inv.get("credentials") or []),
        "summary_stats": {
            "active_count": active_count,
            "dead_count": dead_count,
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

    opts: list[str] = ["--ui=xubei", "--app", "--size=396x660", "--title=续杯"]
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
