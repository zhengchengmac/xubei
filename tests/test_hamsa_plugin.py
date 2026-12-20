# -*- coding: utf-8 -*-
"""Hamsa 热插拔插件与悬浮微面板单元测试（tmp_path 完全隔离，不碰生产数据）。"""

import ast
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = REPO_ROOT / "integrations" / "hamsa" / "xubei_quota.py"
PANEL_PATH = REPO_ROOT / "integrations" / "hamsa" / "xubei.html"

_ACTION_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")


def _load_plugin():
    spec = importlib.util.spec_from_file_location("test_xubei_quota_mod", str(PLUGIN_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plugin_contract_and_stdlib_only():
    """插件导出规范的 8 个动作，且 AST 检查零第三方运行时依赖。"""
    src = PLUGIN_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    stdlib = sys.stdlib_module_names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top in stdlib or top == "hamsa", f"unexpected third-party import: {top}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".", 1)[0]
            assert top in stdlib or top == "hamsa", f"unexpected third-party import: {top}"

    mod = _load_plugin()
    expected = {
        "xubei-status": True,
        "xubei-snapshot": True,
        "xubei-refresh": False,
        "xubei-claim": False,
        "xubei-heal": False,
        "xubei-qoder-accounts": True,
        "xubei-qoder-switch": False,
        "xubei-panel": True,
    }
    assert set(mod.ACTIONS.keys()) == set(expected.keys())
    for name, ro in expected.items():
        assert _ACTION_NAME_RE.match(name)
        entry = mod.ACTIONS[name]
        assert callable(entry["handler"])
        assert entry["description"]
        assert entry["read_only"] is ro
        assert "paths" in entry["requires"]


def test_snapshot_aggregation_burn_expiry_and_no_fake_denominator(monkeypatch, tmp_path):
    """验证 xubei-snapshot 对今日实领、多账号隔离、双色比例、120s 消耗脉冲、过期过滤与无分母口径。"""
    mod = _load_plugin()
    monkeypatch.setenv("XUBEI_DIR", str(tmp_path))

    now_local = datetime.now().astimezone()
    today = now_local.strftime("%Y-%m-%d")
    yesterday = (now_local - timedelta(days=1)).strftime("%Y-%m-%d")
    now_utc = now_local.astimezone(timezone.utc)
    recent_burn = (now_utc - timedelta(seconds=45)).isoformat(timespec="seconds")
    stale_burn = (now_utc - timedelta(seconds=300)).isoformat(timespec="seconds")
    future_exp = (now_utc + timedelta(days=2)).isoformat(timespec="seconds")
    past_exp = (now_utc - timedelta(days=1)).isoformat(timespec="seconds")

    inv = {
        "updated_at": f"{today} 10:05",
        "claimed_since": "2026-10-16",
        "apps": [
            {
                "key": "qoder-01a158e5",
                "name": "Qoder（2770）",
                "unit": "分",
                "total": 4800.0,
                "basis": 2500.0,
                "remaining": 1500.0,
                "purchased_remaining": 1000.0,
                "gifted_remaining": 500.0,
                "quota_known": True,
                "uid8": "01a158e5",
                "burn_ratio": 0.12,
                "burn_at": recent_burn,
            },
            {
                "key": "trae",
                "name": "Trae CN（主）",
                "unit": "分",
                "total": None,
                "remaining": 500.0,
                "quota_known": False,
                "burn_ratio": 0.05,
                "burn_at": stale_burn,
            },
            {
                "key": "trae-sub1",
                "name": "Trae CN（副）",
                "unit": "分",
                "total": None,
                "remaining": 800.0,
                "quota_known": False,
            },
            {
                "key": "kimi",
                "name": "Kimi",
                "unit": "分",
                "total": 1000.0,
                "remaining": 200.0,
                "quota_known": True,
                "usable": False,
                "state_text": "用不了",
            },
        ],
        "campaigns": [{"source": "Qoder", "text": "活动A", "url": "https://example.com", "found_at": f"{today} 10:01"}],
        "free_models": [{"name": "M4", "url": "https://example.com/m4", "end": past_exp, "status": "ended"}],
        "credentials": [{"name": "Qoder（2770）", "expires_at": future_exp, "days": 2.0, "hint": "ok"}],
    }
    status = {
        "date": today,
        "ran_at": "10:01",
        "items": [
            {"name": "Qoder", "state": "claimed", "detail": "+100"},
            {"name": "Trae", "state": "error", "detail": "网络超时"},
        ],
    }
    ledger_lines = [
        # Qoder 今日 100 分（带 uid8）
        {"type": "grant", "service": "Qoder", "amount": 100, "unit": "分", "date": today, "account": "01a158e5", "grant_id": "g1", "expires_at": future_exp},
        # Qoder 非积分权益（单位：次），不应计入 today_claimed
        {"type": "bonus", "service": "Qoder", "amount": 3, "unit": "次", "date": today, "account": "01a158e5", "grant_id": "g2"},
        # Trae 主账号 vs 副账号隔离
        {"type": "grant", "service": "Trae", "amount": 50, "unit": "分", "date": today, "grant_id": "g3"},
        {"type": "grant", "service": "Trae", "amount": 80, "unit": "分", "date": today, "account": "sub1", "grant_id": "g4"},
        # 昨日与已过期 grant：不应进 today_claimed，也不进 expiries，但计入 total_claimed
        {"type": "grant", "service": "MiniMax", "amount": 200, "unit": "分", "date": yesterday, "grant_id": "g_old", "expires_at": past_exp},
        # 余额快照：用于近 7 天消耗计算
        {"type": "balance", "service": "Trae", "date": yesterday, "credits": 600.0, "combined": True},
        {"type": "balance", "service": "Trae", "date": today, "credits": 550.0, "combined": True},
    ]

    (tmp_path / "积分盘查.json").write_text(json.dumps(inv, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "今日状态.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "领积分台账.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in ledger_lines) + "\n",
        encoding="utf-8",
    )

    ok, data, err = mod.handle_xubei_snapshot([])
    assert ok and not err
    snap = data["snapshot"]
    apps = {a["key"]: a for a in snap["apps"]}

    q = apps["qoder-01a158e5"]
    assert q["dead"] is False
    assert q["ratio"] == 0.6
    assert q["pct_text"] == "60%"
    assert q["purchased_ratio"] == 0.4
    assert q["gifted_ratio"] == 0.2
    assert q["is_burning"] is True
    assert q["today_claimed"] == 100.0

    t_main = apps["trae"]
    assert t_main["ratio"] is None  # total=None 绝不造假 100%
    assert t_main["is_burning"] is False  # 300s 超过 120s 窗口
    assert t_main["today_claimed"] == 50.0

    t_sub = apps["trae-sub1"]
    assert t_sub["today_claimed"] == 80.0

    assert apps["kimi"]["dead"] is True
    assert [a["key"] for a in snap["active_apps"]] == ["qoder-01a158e5", "trae", "trae-sub1"]
    assert [a["key"] for a in snap["dead_apps"]] == ["kimi"]
    assert snap["header"]["kind"] == "error"
    assert snap["header"]["head"] == "今天有异常"
    assert snap["header"]["progress"] == "1/2"
    assert snap["details"]["total_claimed"] == 430.0
    assert len(snap["details"]["expiry_groups"]) == 1
    assert any("Trae" in line and "日均" in line for line in snap["details"]["consumption"])
    assert mod._quota_percent_text(0.004) == "<1%"
    assert mod._quota_percent_text(0.035) == "3.5%"
    assert snap["summary_stats"]["active_count"] == 3
    assert snap["summary_stats"]["dead_count"] == 1
    assert snap["summary_stats"]["today_claimed_total"] == 230.0
    assert snap["summary_stats"]["burning_count"] == 1
    assert [e["grant_id"] for e in snap["expiries"]] == ["g1"]
    assert snap["free_models"][0]["is_ended"] is True


def test_xubei_refresh_validation_and_lock_busy(monkeypatch, tmp_path):
    """验证 xubei-refresh 参数校验与 exit code 3（锁冲突）友好返回。"""
    mod = _load_plugin()
    monkeypatch.setenv("XUBEI_DIR", str(tmp_path))
    (tmp_path / "领积分.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "积分盘查.json").write_text(json.dumps({"updated_at": "2026-12-21 02:00", "apps": []}), encoding="utf-8")

    ok_bad, _, err_bad = mod.handle_xubei_refresh(["bad;key"])
    assert not ok_bad and "非法平台" in err_bad

    def _fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 3, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    ok_busy, data_busy, err_busy = mod.handle_xubei_refresh(["qoder"])
    assert ok_busy and not err_busy
    assert data_busy["busy"] is True
    assert "snapshot" in data_busy


def test_xubei_qoder_switch_validation(monkeypatch, tmp_path):
    """验证 xubei-qoder-switch 严格校验 uid8 格式。"""
    mod = _load_plugin()
    monkeypatch.setenv("XUBEI_DIR", str(tmp_path))
    (tmp_path / "领积分.py").write_text("print('ok')\n", encoding="utf-8")

    ok1, _, err1 = mod.handle_xubei_qoder_switch([])
    assert not ok1 and "需要参数" in err1

    ok2, _, err2 = mod.handle_xubei_qoder_switch(["not-hex!"])
    assert not ok2 and "非法 uid8" in err2


def test_panel_html_contracts():
    """验证微面板 HTML 对齐菜单栏 4 段式结构、HamsaPanel 协议、CSRF 与外链安全规范。"""
    html = PANEL_PATH.read_text(encoding="utf-8")
    assert "__HAMSA_CSRF__" in html
    assert "/ui/theme.css" in html
    assert "/api/ops" in html
    assert "type: 'drag'" in html
    assert "type: 'float'" in html
    assert "type: 'resize'" in html
    assert "repeat(3," in html
    assert "xb-panel-card" not in html
    assert "var(--h-card)" in html
    assert "var(--h-well)" in html
    assert "url-open" in html
    assert "window.open" not in html
    for token in ("买的", "送的", "已用", "详情", "操作"):
        assert token in html
