"""五个已确认 bug 的防复发测试：全部用假数据和临时目录，不碰真实账号、不发真实请求。"""
import json
import subprocess
from datetime import datetime

import pytest

import 领积分 as mod

USAGE = {"qoderUsage": {"addOnQuota": {"remaining": 900, "total": 1000, "used": 100},
                        "userQuota": {"total": 500}}}
CAMPAIGNS = {"campaigns": [{"campaignId": "c1", "campaignKey": "act-today", "claimStatus": "CLAIMABLE",
                            "benefit": {"kind": "CREDITS", "amount": 100}}]}
CLAIMED = (200, {"success": True, "data": {"status": "CLAIMED", "replayed": True,
                                           "benefit": {"kind": "CREDITS", "amount": 100}}})


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """所有会落盘的路径都指到临时目录，全局状态清空。"""
    for name in ("LOG_FILE", "STATUS_FILE", "STATUS_JSON", "LEDGER_FILE", "INV_FILE", "LOCK_FILE"):
        monkeypatch.setattr(mod, name, tmp_path / name)
    monkeypatch.setattr(mod, "INVENTORY", [])
    monkeypatch.setattr(mod, "LEDGER_LINES", [])
    monkeypatch.setattr(mod, "QUIET", False)
    monkeypatch.setattr(mod, "STARTED_PIDS", {"wake": [], "qoder": []})
    return tmp_path


def hold_lock():
    """本测试进程扮演"正在跑的那一轮"，占住并发锁。"""
    assert mod.acquire_run_lock() is True


def release_lock():
    mod._lock_handle.close()
    mod._lock_handle = None


# ---- bug 1：Qoder 领到了，但读余额遇到 HTTP 4xx/5xx，不能判成失败 ----
@pytest.mark.parametrize("broken", ["/api/user/usage", "/api/user/activity"])
def test_qoder_claim_stands_when_balance_read_fails(monkeypatch, isolated, broken):
    def fake_wake_get(port, cookie, path):
        if path == broken:
            # 真实的 wake_get 会把 HTTP 502 换成这句 RuntimeError 再抛出来
            raise RuntimeError(f"{path} 返回 HTTP 502: Bad Gateway")
        return CAMPAIGNS if path == "/api/user/campaigns" else USAGE

    monkeypatch.setattr(mod, "wake_get", fake_wake_get)
    monkeypatch.setattr(mod, "wake_post", lambda port, cookie, path: CLAIMED)
    result = mod.collect_qoder(19830, "cookie")
    assert result["state"] == "already"
    if broken == "/api/user/usage":
        assert "余额读不到" in result["detail"]


# ---- bug 2：另一轮在跑时，整轮领取和单家余额刷新都不能假装成功 ----
def test_main_reports_skip_when_another_round_holds_lock(isolated, monkeypatch):
    hold_lock()
    # main() 遇到锁会先等 90 秒才放弃；这里让等待归零，只验它放弃之后怎么做
    real_acquire = mod.acquire_run_lock
    monkeypatch.setattr(mod, "acquire_run_lock", lambda wait_seconds=0: real_acquire(0))
    try:
        assert mod.main() != 0
        assert not mod.STATUS_JSON.exists()
    finally:
        release_lock()


def test_balance_refresh_reports_skip_when_another_round_holds_lock(isolated):
    mod.INV_FILE.write_text('{"apps": []}', encoding="utf-8")
    hold_lock()
    try:
        assert mod.refresh_balance("minimax") != 0
        assert mod.INV_FILE.read_text(encoding="utf-8") == '{"apps": []}'
    finally:
        release_lock()


# ---- bug 3：MiniMax 登录文件损坏，余额刷新要变成"读不到"而不是崩溃 ----
def test_minimax_broken_login_file_becomes_unreadable_entry(isolated, monkeypatch):
    monkeypatch.setattr(mod, "MINIMAX_AUTH", isolated / "auth.json")
    monkeypatch.setattr(mod, "MINIMAX_STATE", isolated / "auth-state.json")
    monkeypatch.setattr(mod, "magpie_minimax_inventory", lambda: False)   # 不读本机 Magpie，只走登录文件这条路
    mod.MINIMAX_AUTH.write_text('{"records": {"u1": {"accessToken": "x",', encoding="utf-8")
    mod.inventory_minimax()
    assert "登录文件损坏" in mod.INVENTORY[0]["note"]


# ---- bug 4：守护进程起了却不开端口，报错前要把它收掉 ----
def test_wake_daemon_that_never_opens_port_is_killed(isolated, monkeypatch):
    fake = isolated / "qoderwake-cn"
    fake.write_text("#!/bin/sh\nexec sleep 301\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(mod, "WAKE_BIN", fake)
    monkeypatch.setattr(mod, "wake_port", lambda: 19830)
    monkeypatch.setattr(mod, "port_open", lambda port: False)
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    started = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    try:
        with pytest.raises(RuntimeError, match="起不来"):
            mod.ensure_wake()
        assert started and started[0].poll() is not None, "守护进程没开端口，却还留在后台"
    finally:
        for proc in started:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


# ---- bug 5：ZCode 周期额度的小字要写"<日期> 重置"，一次性额度才写"有效期到" ----
@pytest.mark.parametrize("period, recurring", [("weekly", True), ("one_time", False)])
def test_zcode_expires_wording_follows_quota_period(monkeypatch, isolated, period, recurring):
    def fake_get(url, token, mid=None, version=None):
        if url == mod.ZCODE_QUOTA_URL:
            raise RuntimeError("这条测试只看计费余额")
        return {"data": {"balances": [{"name": "额度", "unit_type": "token", "total_units": 5000,
                                       "used_units": 1200, "period": period,
                                       "expire_at": 1_800_000_000_000}]}}

    monkeypatch.setattr(mod, "zcode_creds", lambda: {})
    monkeypatch.setattr(mod, "zcode_tokens", lambda creds: ["token"])
    monkeypatch.setattr(mod, "zcode_get", fake_get)
    monkeypatch.setattr(mod, "zcode_current_model", lambda: None)
    mod.inventory_zcode()
    expires = mod.INVENTORY[0]["expires"]
    assert expires.endswith(" 重置") if recurring else expires.startswith("有效期到 ")


# ---- 多账号（2026-12-16）：Magpie 里同一家接了两个账号，两个都要签到、都要各出一行 ----
def fake_magpie_auth(tmp_path, monkeypatch, accounts):
    """把 Magpie 的登录记录换成假数据（键 → 记录），不读真文件。"""
    path = tmp_path / "plugin-auth.json"
    path.write_text(json.dumps(accounts, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(mod, "MAGPIE_AUTH", path)


def test_magpie_auth_all_lists_every_account_primary_first(isolated, monkeypatch):
    fake_magpie_auth(isolated, monkeypatch, {
        "lobsterai#ab12cd": {"access": "a2", "uid": "u2", "accountId": "177****2775"},
        "lobsterai": {"access": "a1", "uid": "u1", "accountId": "130****2775"},
        "workbuddy": {"access": "w1", "uid": "w1", "accountId": "Eric Liu"},
        "raccoon": {"access": "r1", "uid": "r1", "accountId": "别的家"},
        "lobsterai#noaccess": {"uid": "u3", "accountId": "没令牌的"},   # 没 access 的不算
    })
    assert [r["accountId"] for r in mod.magpie_auth_all("lobsterai")] == ["130****2775", "177****2775"]
    assert [r["accountId"] for r in mod.magpie_auth_all("workbuddy")] == ["Eric Liu"]
    with pytest.raises(RuntimeError):
        mod.magpie_auth_all("doubao")


def test_lobsterai_grant_is_recorded_per_account(isolated, monkeypatch):
    """两个账号同一天各签一次，台账各记一条；同一个账号再记一次不重复入账。"""
    rec1 = {"access": "a1", "uid": "u1", "accountId": "130****2775"}
    rec2 = {"access": "a2", "uid": "u2", "accountId": "177****2775"}
    mod.record_lobsterai_grant(100, rec1, primary=True)
    mod.record_lobsterai_grant(100, rec2, primary=False)
    mod.record_lobsterai_grant(100, rec2, primary=False)
    assert len(mod.LEDGER_LINES) == 2
    primary = next(l for l in mod.LEDGER_LINES if "account" not in l)
    second = next(l for l in mod.LEDGER_LINES if l.get("account"))
    assert primary["grant_id"] == f"lobsterai-{datetime.now():%Y-%m-%d}"
    assert second["grant_id"] == f"lobsterai-{mod.magpie_account_id(rec2)}-{datetime.now():%Y-%m-%d}"
    assert second["account_name"] == "177****2775"
    # 落盘去重按 grant_id：两条都要留下，不能因为同一天就把第二个账号那笔吞掉
    mod._flush_ledger_lines()
    saved = [json.loads(raw) for raw in mod.LEDGER_FILE.read_text(encoding="utf-8").splitlines()]
    assert {l["grant_id"] for l in saved} == {primary["grant_id"], second["grant_id"]}


def test_workbuddy_inventory_writes_one_row_per_account(isolated, monkeypatch):
    fake_magpie_auth(isolated, monkeypatch, {
        "workbuddy": {"access": "w1", "uid": "u1", "accountId": "Eric Liu"},
        "workbuddy#zz": {"access": "w2", "uid": "u2", "accountId": "177****2775"},
    })
    monkeypatch.setattr(mod, "workbuddy_call", lambda rec, path, body=None, method="POST", host=None: (
        200, {"code": 0, "data": {"Response": {"Data": {"Accounts": [
            {"CapacitySize": 500, "CapacityRemain": 500, "CycleCapacityRemain": 500,
             "CycleEndTime": "2026-12-31 23:59:59"}]}}}}))
    mod.inventory_workbuddy()
    assert [r["key"] for r in mod.INVENTORY] == ["codebuddy", f"codebuddy-{mod.magpie_account_id({'uid': 'u2'})}"]
    assert [r["name"] for r in mod.INVENTORY] == ["WorkBuddy（Eric Liu）", "WorkBuddy（177****2775）"]
    bal = [l for l in mod.LEDGER_LINES if l["type"] == "balance"]
    assert [l.get("account") for l in bal] == [None, mod.magpie_account_id({"uid": "u2"})]


def test_workbuddy_already_signed_records_vendor_amount_not_a_gift_package(isolated, monkeypatch):
    """新账号当天还会建赠送包（15000）：补记金额必须问 WorkBuddy 自己的今日签到分，不能按当天最大的包猜。"""
    rec = {"access": "w2", "uid": "u2", "accountId": "177****2775"}
    now_ms = int(mod.time.time() * 1000)

    def fake_call(rec_, path, body=None, method="POST", host=None):
        if path == "/billing/meter/daily-checkin":
            return 400, {"code": 10001, "msg": "今天已签到"}
        if path == "/v2/billing/meter/checkin-activity-status":
            return 200, {"code": 0, "data": {"today_checked_in": True, "today_credit": 100}}
        if path == "/billing/meter/get-user-resource":
            return 200, {"code": 0, "data": {"Response": {"Data": {"Accounts": [
                {"CapacitySize": 15000, "CapacityRemain": 15000, "CycleCapacityRemain": 15000,
                 "CreateTime": now_ms, "CycleEndTime": "2026-12-31 23:59:59"},
                {"CapacitySize": 100, "CapacityRemain": 100, "CycleCapacityRemain": 100,
                 "CreateTime": now_ms, "CycleEndTime": "2027-01-16 16:08:30"}]}}}}
        return 200, {"code": 0, "data": {"state": "traveling"}}

    monkeypatch.setattr(mod, "workbuddy_call", fake_call)
    item = mod._collect_workbuddy_one(rec, primary=False)
    assert item["state"] == "already"
    grant = next(l for l in mod.LEDGER_LINES if l["type"] == "grant")
    assert grant["amount"] == 100, "把赠送包当成了签到包"
    assert grant["expires_at"] == "2027-01-16 16:08:30"


def test_workbuddy_resource_points_are_not_counted_as_credits(isolated, monkeypatch):
    """资源点（point）是另一种单位：不能当分加进余额，note 里如实提一句。"""
    fake_magpie_auth(isolated, monkeypatch, {"workbuddy": {"access": "w1", "uid": "u1", "accountId": "Eric Liu"}})
    monkeypatch.setattr(mod, "workbuddy_call", lambda rec, path, body=None, method="POST", host=None: (
        200, {"code": 0, "data": {"Response": {"Data": {"Accounts": [
            {"CapacityUnit": "credits", "CapacitySize": 500, "CapacityRemain": 500,
             "CycleCapacityRemain": 500, "CycleEndTime": "2026-12-31 23:59:59"},
            {"CapacityUnit": "point", "CapacitySize": 15000, "CapacityRemain": 15000,
             "CycleCapacityRemain": 15000, "CycleEndTime": "2026-12-31 23:59:59"}]}}}}))
    mod.inventory_workbuddy()
    row = mod.INVENTORY[0]
    assert row["remaining"] == 500 and row["total"] == 500, "把资源点当成分加进去了"
    assert "资源点 15000" in row["note"]


def test_raccoon_grant_and_rows_are_per_account(isolated, monkeypatch):
    """小浣熊两个账号：grant_id 各带账号、盘查各出一行，额度按 user==accountId 配对。"""
    rec1 = {"access": "r1", "uid": "pu-1", "accountId": "Raccoon-pu-1", "cardName": "130****2775"}
    rec2 = {"access": "r2", "uid": "pu-2", "accountId": "Raccoon-pu-2", "phone": "177****2775"}
    fake_magpie_auth(isolated, monkeypatch, {"raccoon": rec1, "raccoon#zz": rec2})
    mod.record_raccoon_grant(300, rec1, primary=True)
    mod.record_raccoon_grant(300, rec2, primary=False)
    mod.record_raccoon_grant(300, rec2, primary=False)
    gids = [l["grant_id"] for l in mod.LEDGER_LINES]
    assert len(gids) == 2 and len(set(gids)) == 2
    assert any(l.get("account_name") == "177****2775" for l in mod.LEDGER_LINES)

    monkeypatch.setattr(mod, "magpie_providers", lambda provider, ttl=5.0: [
        {"provider": "raccoon", "user": "Raccoon-pu-1", "windows": [
            {"name": "Credits", "amount": 100, "limit": 500},
            {"name": "Daily pool", "amount": 0, "limit": 300}]},
        {"provider": "raccoon", "user": "Raccoon-pu-2", "windows": [
            {"name": "Credits", "amount": 0, "limit": 600}]},
    ])
    mod.inventory_raccoon()
    assert [r["key"] for r in mod.INVENTORY] == ["raccoon", f"raccoon-{mod.magpie_account_id(rec2)}"]
    assert [r["remaining"] for r in mod.INVENTORY] == [400, 600]
    bal = [l for l in mod.LEDGER_LINES if l["type"] == "balance"]
    assert [l.get("account") for l in bal] == [None, mod.magpie_account_id(rec2)]


def test_workbuddy_ai_build_is_listed_and_credit_unit_counts(isolated, monkeypatch):
    """国际版（workbuddy-ai）也归进 WorkBuddy 家族：行名带 AI；单位 credit（单数）也算分。"""
    fake_magpie_auth(isolated, monkeypatch, {
        "workbuddy": {"access": "w1", "uid": "u1", "accountId": "Eric Liu"},
        "workbuddy-ai": {"access": "w2", "uid": "u2", "accountId": "a@b.com"},
    })
    recs = mod._workbuddy_accounts()
    assert [r["_prov"] for r in recs] == ["workbuddy", "workbuddy-ai"]
    assert mod._workbuddy_ids(recs[1], primary=False)[2] == "WorkBuddy AI（a@b.com）"
    pkgs = [{"CapacityUnit": "credit", "CapacitySize": 25},
            {"CapacityUnit": "point", "CapacitySize": 100}]
    assert [p["CapacitySize"] for p in mod._wb_credit_packages(pkgs)] == [25]


def test_trae_rows_are_per_account(isolated, monkeypatch):
    """Trae 两个账号：盘查各出一行，主账号保持原 key，第二个账号带账号标识。"""
    rec1 = {"access": "t1", "uid": "u1", "accountId": "Eric", "deviceId": "111111111111111"}
    rec2 = {"access": "t2", "uid": "u2", "accountId": "用户615131", "deviceId": "222222222222222"}
    fake_magpie_auth(isolated, monkeypatch, {"trae-cn": rec1, "trae-cn#zz": rec2})

    def fake_api(rec, url, payload=None):
        if url.endswith("/status"):
            return {"checked_in": True, "code": 0, "credits": 50, "enable": True}
        return {"total_balance": 500.0, "usage_summary": {"total_amount": 1000.0, "consumed_amount": 500.0}}

    monkeypatch.setattr(mod, "_trae_api", fake_api)
    mod.inventory_trae()
    assert [r["key"] for r in mod.INVENTORY] == ["trae", f"trae-{mod.magpie_account_id(rec2)}"]
    assert [r["name"] for r in mod.INVENTORY] == ["Trae CN（Eric）", "Trae CN（用户615131）"]
    bal = [l for l in mod.LEDGER_LINES if l["type"] == "balance"]
    assert [l.get("account") for l in bal] == [None, mod.magpie_account_id(rec2)]
