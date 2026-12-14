"""五个已确认 bug 的防复发测试：全部用假数据和临时目录，不碰真实账号、不发真实请求。"""
import subprocess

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
