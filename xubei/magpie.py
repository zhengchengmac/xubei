# -*- coding: utf-8 -*-
"""Magpie 本机只读集成：额度窗口短缓存、plugin-auth.json 只读凭据、多账号标识与最近模型映射。"""
from datetime import datetime, timezone
import hashlib
import json
import threading
import time

from . import core


_MAGPIE_LOCK = threading.Lock()
_MAGPIE_QUOTAS_CACHE = {"ts": 0.0, "data": None, "err": None}

MAGPIE_AUTH = core.HOME / ".config" / "magpie" / "plugin-auth.json"
MAGPIE_GATEWAY = "http://127.0.0.1:3425"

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
                code, _, resp = core.http(f"{MAGPIE_GATEWAY}/v1/magpie/quotas", timeout=20)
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
MAGPIE_AFFINITY = core.HOME / ".config" / "magpie" / "affinity.json"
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
