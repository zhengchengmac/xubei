# -*- coding: utf-8 -*-
"""xubei.registry 模块化插件注册与自动发现回归测试。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import 领积分 as mod
from xubei import core, registry, runner


EXPECTED_PROVIDERS = [
    "qoder", "trae", "minimax", "codebuddy", "kimi", "doubao",
    "opencode", "zcode", "deepseek", "autoclaw", "codearts",
    "marvis", "raccoon", "stepcode", "msmoli", "lobsterai", "dumate", "catpaw",
]

EXPECTED_LEDGER_KEYS = {
    "qoder": "Qoder",
    "trae": "Trae",
    "minimax": "MiniMax",
    "codebuddy": "CodeBuddy",
    "autoclaw": "AutoClaw",
    "codearts": "CodeArts",
    "doubao": "Doubao",
    "marvis": "Marvis",
    "raccoon": "Raccoon",
    "lobsterai": "LobsterAI",
    "dumate": "DuMate",
    "catpaw": "CatPaw",
}


def test_discover_providers_loads_all_16_plugins_in_order():
    specs = registry.discover_providers()
    keys = [s.key for s in specs]
    assert keys == EXPECTED_PROVIDERS
    assert list(runner.BALANCE_REFRESH.keys()) == EXPECTED_PROVIDERS
    assert list(mod.BALANCE_REFRESH.keys()) == EXPECTED_PROVIDERS
    assert dict(runner.LEDGER_NAMES) == EXPECTED_LEDGER_KEYS


def test_multi_account_and_readonly_metadata():
    assert registry.get_multi_account_keys() == {"trae", "codebuddy", "raccoon", "lobsterai", "dumate", "catpaw"}
    assert registry.get_multi_account_services() == {"Trae", "CodeBuddy", "Raccoon", "LobsterAI", "DuMate", "CatPaw"}
    # 只读平台不得有 collect 回调
    for key in ("kimi", "opencode", "zcode", "deepseek", "marvis", "msmoli", "catpaw"):
        spec = registry.get_provider(key)
        assert spec is not None and spec.collect is None
    # 支持签到的平台都必须有 collect 回调
    for key in ("qoder", "trae", "minimax", "codebuddy", "autoclaw", "codearts", "doubao", "raccoon", "stepcode", "lobsterai", "dumate"):
        spec = registry.get_provider(key)
        assert spec is not None and callable(spec.collect)


def test_drop_in_provider_registration_works_without_touching_runner(tmp_path, monkeypatch):
    """新增平台只需 register_provider(...)，自动接入 BALANCE_REFRESH、LEDGER_NAMES 与 refresh_balance。"""
    for name in ("LOG_FILE", "STATUS_FILE", "STATUS_JSON", "LEDGER_FILE", "INV_FILE", "LOCK_FILE"):
        monkeypatch.setattr(mod, name, tmp_path / name)
    monkeypatch.setattr(mod, "INVENTORY", [])
    monkeypatch.setattr(mod, "LEDGER_LINES", [])
    monkeypatch.setattr(mod, "QUIET", False)
    monkeypatch.setattr(mod, "acquire_run_lock", lambda wait_seconds=0: True)

    def fake_inventory():
        core.inventory_add("mockdemo", "MockDemo", "/Applications/MockDemo.app",
                           unit="分", total=1000, remaining=750, used=250)

    def fake_collect():
        return {"name": "MockDemo", "state": "claimed", "detail": "+50 分"}

    spec = registry.ProviderSpec(
        key="mockdemo",
        name="MockDemo",
        inventory=fake_inventory,
        collect=fake_collect,
        ledger_name="MockDemo",
        balance_order=999,
        collect_order=999,
    )
    registry.register_provider(spec)
    try:
        assert "mockdemo" in runner.BALANCE_REFRESH
        assert runner.LEDGER_NAMES["mockdemo"] == "MockDemo"
        assert any(s.key == "mockdemo" for s in registry.get_collect_providers())
        rc = runner.refresh_balance(["mockdemo"])
        assert rc == 0
        assert any(r["key"] == "mockdemo" and r["remaining"] == 750.0 for r in core.INVENTORY)
    finally:
        registry.unregister_provider("mockdemo")

    assert "mockdemo" not in runner.BALANCE_REFRESH
    assert "mockdemo" not in runner.LEDGER_NAMES
