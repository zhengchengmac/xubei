# -*- coding: utf-8 -*-
"""妙手（CatPaw）只读多账号插件单元测试。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xubei import core, registry
from xubei.providers import catpaw as prov


def test_catpaw_registered_readonly_multi_account():
    registry.discover_providers()
    spec = registry.get_provider("catpaw")
    assert spec is not None
    assert spec.name == "妙手"
    assert spec.collect is None
    assert spec.multi_account is True
    assert spec.ledger_name == "CatPaw"


def test_inventory_catpaw_two_accounts_parses_display_and_resets_at(monkeypatch):
    monkeypatch.setattr(core, "INVENTORY", [])
    monkeypatch.setattr(core, "LEDGER_LINES", [])
    recs = [
        {"accountId": "SPJC", "uid": "3761109406"},
        {"accountId": "Qto234019590", "uid": "9500480395"},
    ]
    entries = [
        {
            "provider": "catpaw",
            "user": "SPJC",
            "plan": "体验版",
            "windows": [
                {
                    "name": "可用积分",
                    "used": 0,
                    "resetsAt": "2099-12-31T16:00:00Z",
                    "display": "1200.00 credit",
                }
            ],
        },
        {
            "provider": "catpaw",
            "user": "Qto234019590",
            "plan": "体验版",
            "windows": [
                {
                    "name": "可用积分",
                    "used": 0,
                    "resetsAt": "2099-12-31T16:00:00Z",
                    "display": "850.50 credit",
                }
            ],
        },
    ]
    monkeypatch.setattr(prov.magpie, "magpie_auth_all", lambda p: recs)
    monkeypatch.setattr(prov.magpie, "magpie_providers", lambda p: entries)
    monkeypatch.setattr(prov.magpie, "magpie_account_id", lambda r: r["accountId"].lower()[:8])

    prov.inventory_catpaw()

    assert len(core.INVENTORY) == 2
    r0, r1 = core.INVENTORY
    assert r0["key"] == "catpaw"
    assert r0["name"] == "妙手（SPJC）"
    assert r0["remaining"] == 1200.0
    assert r0["total"] is None
    assert "重置" in r0["expires"]
    assert r0["expires_days"] > 0

    assert r1["key"] == "catpaw-qto23401"
    assert r1["name"] == "妙手（Qto234019590）"
    assert r1["remaining"] == 850.5
    assert "体验版" in r1["note"]

    assert len(core.LEDGER_LINES) == 2
    assert core.LEDGER_LINES[0]["service"] == "CatPaw"
    assert "account" not in core.LEDGER_LINES[0]
    assert core.LEDGER_LINES[1]["account"] == "qto23401"
    assert core.LEDGER_LINES[1]["account_name"] == "Qto234019590"


def test_inventory_catpaw_past_reset_with_positive_balance_not_negative(monkeypatch):
    monkeypatch.setattr(core, "INVENTORY", [])
    monkeypatch.setattr(core, "LEDGER_LINES", [])
    recs = [{"accountId": "SPJC"}]
    entries = [
        {
            "provider": "catpaw",
            "user": "SPJC",
            "windows": [
                {
                    "name": "可用积分",
                    "resetsAt": "2020-01-01T00:00:00Z",
                    "display": "500.00 credit",
                }
            ],
        }
    ]
    monkeypatch.setattr(prov.magpie, "magpie_auth_all", lambda p: recs)
    monkeypatch.setattr(prov.magpie, "magpie_providers", lambda p: entries)

    prov.inventory_catpaw()

    assert len(core.INVENTORY) == 1
    assert core.INVENTORY[0]["remaining"] == 500.0
    assert core.INVENTORY[0]["expires_days"] is None


def test_inventory_catpaw_not_logged_in(monkeypatch):
    monkeypatch.setattr(core, "INVENTORY", [])
    monkeypatch.setattr(
        prov.magpie,
        "magpie_auth_all",
        lambda p: (_ for _ in ()).throw(RuntimeError("Magpie 里没有 catpaw 登录态")),
    )

    prov.inventory_catpaw()

    assert len(core.INVENTORY) == 1
    assert core.INVENTORY[0]["key"] == "catpaw"
    assert core.INVENTORY[0]["state_text"] == "没登录"


def test_inventory_catpaw_magpie_offline(monkeypatch):
    monkeypatch.setattr(core, "INVENTORY", [])
    recs = [{"accountId": "SPJC"}, {"accountId": "Qto234019590"}]
    monkeypatch.setattr(prov.magpie, "magpie_auth_all", lambda p: recs)
    monkeypatch.setattr(
        prov.magpie,
        "magpie_providers",
        lambda p: (_ for _ in ()).throw(ConnectionRefusedError("connection refused")),
    )
    monkeypatch.setattr(prov.magpie, "magpie_account_id", lambda r: r["accountId"].lower()[:8])

    prov.inventory_catpaw()

    assert len(core.INVENTORY) == 2
    assert all(row["state_text"] == "Magpie 没开" for row in core.INVENTORY)


def test_extract_number_edge_cases():
    assert prov._extract_number(0) == 0.0
    assert prov._extract_number(0.0) == 0.0
    assert prov._extract_number("0.00 credit") == 0.0
    assert prov._extract_number(", 1200.00 credit") == 1200.0
    assert prov._extract_number("v2.0 1200.00 credit") == 1200.0
    assert prov._extract_number("1200.00.") == 1200.0
    assert prov._extract_number("") is None
    assert prov._extract_number(None) is None
    assert prov._extract_number(True) is None


def test_inventory_catpaw_missing_card_and_bad_date(monkeypatch):
    monkeypatch.setattr(core, "INVENTORY", [])
    monkeypatch.setattr(core, "LEDGER_LINES", [])
    recs = [
        {"accountId": "SPJC", "uid": "3761109406"},
        {"accountId": "Qto234019590", "uid": "9500480395"},
    ]
    entries = [
        {
            "provider": "catpaw",
            "user": "SPJC",
            "windows": [{"name": "可用积分", "resetsAt": "not-a-date", "display": "600.00 credit"}],
        }
    ]
    monkeypatch.setattr(prov.magpie, "magpie_auth_all", lambda p: recs)
    monkeypatch.setattr(prov.magpie, "magpie_providers", lambda p: entries)
    monkeypatch.setattr(prov.magpie, "magpie_account_id", lambda r: r["accountId"].lower()[:8])

    prov.inventory_catpaw()

    assert len(core.INVENTORY) == 2
    assert core.INVENTORY[0]["remaining"] == 600.0
    assert core.INVENTORY[0]["expires"] == "接口未提供有效期"
    assert core.INVENTORY[1]["state_text"] == "读不到"
    assert len(core.LEDGER_LINES) == 1


def test_inventory_catpaw_future_window_beats_expired_window(monkeypatch):
    monkeypatch.setattr(core, "INVENTORY", [])
    monkeypatch.setattr(core, "LEDGER_LINES", [])
    recs = [{"accountId": "SPJC"}]
    entries = [
        {
            "provider": "catpaw",
            "user": "SPJC",
            "windows": [
                {"name": "旧包", "runsOutAt": "2020-01-01T00:00:00Z", "display": "0.00 credit"},
                {"name": "可用积分", "resetsAt": "2099-12-31T16:00:00Z", "display": "1200.00 credit"},
            ],
        }
    ]
    monkeypatch.setattr(prov.magpie, "magpie_auth_all", lambda p: recs)
    monkeypatch.setattr(prov.magpie, "magpie_providers", lambda p: entries)

    prov.inventory_catpaw()

    assert len(core.INVENTORY) == 1
    assert core.INVENTORY[0]["remaining"] == 1200.0
    assert "重置" in core.INVENTORY[0]["expires"]
    assert core.INVENTORY[0]["expires_days"] > 0
