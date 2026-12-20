# -*- coding: utf-8 -*-
"""AutoClaw 插件单元测试：覆盖 HTTPError 分级处理与旧签到接口 404 不阻断其余领取链。"""
import io
import json
import urllib.error

import pytest

import 领积分 as mod
from xubei.providers import autoclaw


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for name in ("LOG_FILE", "STATUS_FILE", "STATUS_JSON", "LEDGER_FILE", "INV_FILE", "LOCK_FILE"):
        monkeypatch.setattr(mod, name, tmp_path / name)
    monkeypatch.setattr(mod, "INVENTORY", [])
    monkeypatch.setattr(mod, "LEDGER_LINES", [])
    monkeypatch.setattr(mod, "QUIET", False)
    return tmp_path


def test_autoclaw_api_http_error_classification(monkeypatch):
    def _raise(code):
        def _http(*_a, **_kw):
            raise urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b""))
        return _http

    monkeypatch.setattr(autoclaw.core, "http", _raise(401))
    with pytest.raises(RuntimeError, match="登录已过期"):
        autoclaw.autoclaw_api(autoclaw.AUTOCLAW_CN_HOST, "/x", "tok")

    monkeypatch.setattr(autoclaw.core, "http", _raise(404))
    with pytest.raises(autoclaw._AutoClawEndpointGone, match="404"):
        autoclaw.autoclaw_api(autoclaw.AUTOCLAW_CN_HOST, "/x", "tok")

    monkeypatch.setattr(autoclaw.core, "http", _raise(502))
    with pytest.raises(RuntimeError, match="HTTP 502"):
        autoclaw.autoclaw_api(autoclaw.AUTOCLAW_CN_HOST, "/x", "tok")


def test_collect_autoclaw_continues_when_task_list_404(isolated, monkeypatch):
    auth_path = isolated / "plugin-auth.json"
    auth_path.write_text(json.dumps({"autoclaw-cn": {"access": "tok"}}), encoding="utf-8")
    monkeypatch.setattr(autoclaw.magpie, "MAGPIE_AUTH", auth_path)

    def _fake_api(_host, path, _token, method="GET", body=None):
        if path == "/autoclaw-proxy/proxy/autoclaw-task-list":
            raise autoclaw._AutoClawEndpointGone(f"{path} 返回 HTTP 404")
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(autoclaw, "autoclaw_api", _fake_api)
    monkeypatch.setattr(autoclaw, "_collect_autoclaw_active", lambda _rec, _tok: ("｜活跃奖励没有可领", "none"))
    monkeypatch.setattr(autoclaw, "_collect_autoclaw_checkin", lambda _tok: ("｜连签奖励 +300（连签 1 天）", "claimed"))
    monkeypatch.setattr(autoclaw, "inventory_autoclaw", lambda: None)

    res = autoclaw.collect_autoclaw()
    assert res["state"] == "claimed"
    assert "连签奖励 +300" in res["detail"]
    assert not res["detail"].startswith("｜")
