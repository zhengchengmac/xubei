# -*- coding: utf-8 -*-
"""OpenCode Go 平台插件：只读订阅限额盘查（5小时/周/月百分比）。"""
from datetime import datetime
import json
import os
import sqlite3

from .. import core
from ..registry import ProviderSpec, register_provider


OPENCODE_USAGE_API = "https://opencode.ai/zen/go/v1/usage"
OPENCODE_AUTH_FILES = [core.HOME / ".local/share/opencode/auth.json",
                       core.HOME / ".config/opencode/auth.json"]
OPENCODE_DB = core.HOME / ".local/share/opencode/opencode.db"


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
            core.log(f"[OpenCode] 读凭据库跳过: {e}")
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

def inventory_opencode():
    """OpenCode Go 订阅：GET /zen/go/v1/usage 只回 5 小时/周/月三个百分比。
    本机没接 Go 就明确写「没接 Go」，别再说成「本地客户端没有积分」。"""
    key = opencode_go_key()
    if not key:
        core.inventory_add("opencode", "OpenCode", "/Applications/OpenCode.app",
                      quota_known=False, state_text="没接 Go",
                      note="没找到 OpenCode Go 的 API Key：在 OpenCode 里 /connect 选 OpenCode Go、"
                           "粘贴订阅页的 Key 后这里就会显示；免费模型额度是另一套，不在这里")
        return
    try:
        code, _, data = core.http(OPENCODE_USAGE_API,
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
        msg = core.human_error(e, "OpenCode")
        core.inventory_add("opencode", "OpenCode", "/Applications/OpenCode.app",
                      quota_known=False, note=f"读不到（{msg}）",
                      state_text=core.short_state(msg))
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
            expires = f"本月额度 {core._cn_date(f'{when:%Y-%m-%d %H:%M}')} 重置"
            days = (when - datetime.now()).total_seconds() / 86400
    except (TypeError, ValueError, OSError):
        pass
    core.inventory_add("opencode", "OpenCode Go", "/Applications/OpenCode.app",
                  unit="%", total=100, remaining=round(remain, 1),
                  purchased=0, gifted=100, used=used_pct,
                  expires=expires, expires_days=days,
                  note=("OpenCode Go 订阅限额 · " + " · ".join(bits)) if bits else
                       "OpenCode Go 订阅限额（接口只给百分比）")


register_provider(ProviderSpec(
    key="opencode",
    name="OpenCode",
    inventory=inventory_opencode,
    family="OpenCode",
    balance_order=70,
    inventory_order=20,
    inventory_phase="post_retry",
))
