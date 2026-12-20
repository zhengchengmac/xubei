# -*- coding: utf-8 -*-
"""百度搭子（DuMate）插件单元测试：纯本地假数据，不发真实网络请求。"""
from datetime import datetime
import json

import pytest

import 领积分 as mod
from xubei.providers import dumate


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for name in ("LOG_FILE", "STATUS_FILE", "STATUS_JSON", "LEDGER_FILE", "INV_FILE", "LOCK_FILE"):
        monkeypatch.setattr(mod, name, tmp_path / name)
    monkeypatch.setattr(mod, "INVENTORY", [])
    monkeypatch.setattr(mod, "LEDGER_LINES", [])
    monkeypatch.setattr(mod, "QUIET", False)
    return tmp_path


def _fake_auth(tmp_path, monkeypatch, accounts):
    path = tmp_path / "plugin-auth.json"
    path.write_text(json.dumps(accounts, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(dumate.magpie, "MAGPIE_AUTH", path)


def test_dumate_cookie_header_and_csrftoken():
    cookies = [
        {"name": "bce-sessionid", "value": "sid123", "domain": ".baidu.com"},
        {"name": "bce-user-info", "value": '"u:abc|1"', "domain": "console.bce.baidu.com"},
        {"name": "other", "value": "skip", "domain": "example.com"},
    ]
    hdr = dumate._build_cookie_header(cookies, "console.bce.baidu.com")
    assert "bce-sessionid=sid123" in hdr
    assert 'bce-user-info="u:abc|1"' in hdr
    assert "other=" not in hdr
    assert dumate._extract_csrftoken(cookies, "console.bce.baidu.com") == "u:abc|1"


def test_dumate_collect_claims_and_records_per_account_grant(isolated, monkeypatch):
    cookies = [{"name": "bce-sessionid", "value": "s1", "domain": ".baidu.com"}]
    rec1 = {"access": "cookie:bce-sessionid=s1", "accountId": "acc1", "name": "EricLiu2026", "cookies": cookies}
    rec2 = {"access": "cookie:bce-sessionid=s2", "accountId": "acc2", "name": "二号搭子", "cookies": cookies}
    _fake_auth(isolated, monkeypatch, {"dumate": rec1, "dumate#2": rec2})

    state = {"posted": 0}

    def fake_req(c, path, method="GET", body=None):
        if path.endswith("loginBonusInfo"):
            if state["posted"] == 0:
                return {"hasIssued": False, "totalPoints": 5000, "totalTimes": 1}
            return {"hasIssued": True, "totalPoints": 5500, "totalTimes": 2}
        if path.endswith("loginBonus"):
            state["posted"] += 1
            return {"ok": True}
        raise AssertionError(path)

    monkeypatch.setattr(dumate, "_dumate_console_request", fake_req)
    res = dumate.collect_dumate()
    assert res["state"] == "claimed"
    assert "+500 分" in res["detail"]
    grants = [l for l in mod.LEDGER_LINES if l["type"] == "grant" and l["service"] == "DuMate"]
    assert len(grants) == 1
    assert grants[0]["grant_id"] == f"dumate-{datetime.now():%Y-%m-%d}"
    assert grants[0]["amount"] == 500

    # 同一天重复记账不重复写入
    dumate.record_dumate_grant(500, rec1, primary=True)
    dumate.record_dumate_grant(500, rec2, primary=False)
    dumate.record_dumate_grant(500, rec2, primary=False)
    grants2 = [l for l in mod.LEDGER_LINES if l["type"] == "grant" and l["service"] == "DuMate"]
    assert len(grants2) == 2


def test_dumate_inventory_multi_account_and_expiry(isolated, monkeypatch):
    rec1 = {"access": "cookie:a=1", "accountId": "acc1", "name": "EricLiu2026"}
    rec2 = {"access": "cookie:a=2", "accountId": "acc2", "name": "二号搭子"}
    _fake_auth(isolated, monkeypatch, {"dumate": rec1, "dumate#2": rec2})

    monkeypatch.setattr(dumate.magpie, "magpie_providers", lambda provider, ttl=5.0: [
        {
            "provider": "dumate",
            "user": "acc1",
            "plan": "已签到 1 天",
            "balance": "5594.72 积分",
            "windows": [{
                "name": "Points",
                "amount": 5.28,
                "limit": 5600,
                "display": "5.28 / 5600.00",
                "runsOutAt": "2026-12-17T16:00:00Z",
                "runsOut": 100,
            }],
        },
        {
            "provider": "dumate",
            "user": "acc2",
            "plan": "已签到 2 天",
            "balance": "1000 积分",
            "windows": [{"name": "Points", "amount": 0, "limit": 1000, "display": "0 / 1000"}],
        },
    ])
    dumate.inventory_dumate()
    assert [r["key"] for r in mod.INVENTORY] == ["dumate", f"dumate-{mod.magpie_account_id(rec2)}"]
    assert [r["name"] for r in mod.INVENTORY] == ["百度搭子（EricLiu2026）", "百度搭子（二号搭子）"]
    assert mod.INVENTORY[0]["remaining"] == 5594.72
    assert mod.INVENTORY[0]["total"] == 5600.0
    assert "最早到期 100 分" in mod.INVENTORY[0]["note"]
    assert "已签到 1 天" in mod.INVENTORY[0]["note"]
    bal = [l for l in mod.LEDGER_LINES if l["type"] == "balance" and l["service"] == "DuMate"]
    assert [l.get("account") for l in bal] == [None, mod.magpie_account_id(rec2)]


def test_dumate_console_request_sends_version_headers(monkeypatch):
    captured = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"code": 0, "success": true, "result": {"hasIssued": false}}'

    def fake_open(req, timeout=20):
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _Resp()

    monkeypatch.setattr(dumate, "_dumate_app_version", lambda: "1.0.102")
    monkeypatch.setattr(dumate._NO_REDIRECT_OPENER, "open", fake_open)
    cookies = [{"name": "bce-sessionid", "value": "sid", "domain": ".baidu.com"}]
    res = dumate._dumate_console_request(cookies, "/api/dumate/points/loginBonus", method="POST", body={})
    assert res == {"hasIssued": False}
    assert captured["headers"]["dumate-version"] == "1.0.102"
    assert captured["headers"]["x-dumate-client-type"] == "desktop"
    assert "DuMate/1.0.102" in captured["headers"]["user-agent"]
