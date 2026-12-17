# -*- coding: utf-8 -*-
"""豆包工作平台插件：解密 Magpie 保管库 Cookie，PC 客户端指纹安全闸签到与余额盘查。"""
from datetime import datetime, timezone
import json
import urllib.parse

from Crypto.Cipher import AES

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


def _doubao_vault_credential():
    """解密 Magpie 豆包插件的保管库（~/.config/magpie-doubao-work-auth/vault/<uid>.bin），
    拿回 Cookie 与设备指纹。格式：DBWK1\\0 + iv(12) + tag(16) + AES-256-GCM 密文，
    key 在旁边的 vault.key（0600）。只读、只解自己账号那一份。"""
    root = core.HOME / ".config" / "magpie-doubao-work-auth"
    key_file = root / "vault.key"
    vault_dir = root / "vault"
    if not key_file.exists() or not vault_dir.is_dir():
        raise RuntimeError("没找到 Magpie 豆包保管库，先在 Magpie 里登录一次豆包工作")
    key = key_file.read_bytes()
    if len(key) != 32:
        raise RuntimeError("豆包保管库的 key 文件损坏，重新登录一次让 Magpie 重建")
    uid = ""
    try:
        rec = json.loads(magpie.MAGPIE_AUTH.read_text(encoding="utf-8")).get("doubao") or {}
        uid = str((rec.get("metadata") or {}).get("uid") or "")
    except (OSError, ValueError):
        uid = ""
    blob_file = vault_dir / f"{uid}.bin" if uid else None
    if blob_file is None or not blob_file.exists():
        files = sorted(vault_dir.glob("*.bin"))
        if not files:
            raise RuntimeError("豆包保管库里没有账号，先在 Magpie 里登录一次豆包工作")
        blob_file = files[0]
    blob = blob_file.read_bytes()
    magic = b"DBWK1\x00"
    if len(blob) < 6 + 28 or blob[:6] != magic:
        raise RuntimeError("豆包保管库格式不认识（Magpie 可能换了存储格式）")
    iv = blob[6:18]
    tag = blob[18:34]
    body = blob[34:]
    cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
    try:
        data = json.loads(cipher.decrypt_and_verify(body, tag))
    except (ValueError, KeyError) as e:
        raise RuntimeError(f"豆包保管库解不开（{e}）") from e
    info = data.get("clientInfo") or {}
    cookies = data.get("cookies") or []
    cookie_str = "; ".join(f'{c.get("name")}={c.get("value")}' for c in cookies
                           if isinstance(c, dict) and "doubao.com" in (c.get("domain") or ""))
    if not cookie_str:
        raise RuntimeError("豆包保管库里没有可用 Cookie，重新登录一次")
    return cookie_str, info


# 为什么：豆包签到只放行 PC 客户端指纹（活动叫 pc_incentive），Magpie 插件用网页指纹才被拒 710010702。
# 下面这组参数照官方桌面端日志抄（~Library/Application Support/DoubaoWork/sdk_storage/log），
# 服务端认的是这套 device_platform=desktop 指纹，不需要 a_bogus 签名。
DOUBAO_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/147.0.7727.149 Safari/537.36 SamanthaDoubaoWork/2.39.21")
DOUBAO_SCENE = "pc_incentive_task_mvp_v3"


def _doubao_desktop_params(info):
    return {
        "version_code": "20800", "language": "zh", "device_platform": "web",
        "doubao_device_platform": "desktop", "aid": "1044603", "os": "macOS",
        "real_aid": "1044603", "pkg_type": "release_version",
        "device_id": str(info.get("deviceId") or ""), "pc_version": "2.39.21",
        "doubao_pc_version": "2.39.21", "web_id": str(info.get("webId") or ""),
        "tea_uuid": str(info.get("teaUuid") or ""), "region": "CN", "sys_region": "CN",
        "samantha_web": "1", "web_platform": "desktop", "use-olympus-account": "1",
        "runtime": "web", "runtime_version": "3.48.5", "client_platform": "pc_client",
        "chromium_version": "147.0.7727.149", "channel": "mac_official",
        "fp": str(info.get("fingerprint") or ""), "tz_name": "Asia/Shanghai",
    }


def _doubao_call(path, cookie, info, body=None):
    params = {k: v for k, v in _doubao_desktop_params(info).items() if v}
    url = "https://www.doubao.com" + path + "?" + urllib.parse.urlencode(params)
    headers = {
        "User-Agent": DOUBAO_UA, "Accept": "application/json",
        "Content-Type": "application/json", "Origin": "https://www.doubao.com",
        "Referer": "https://www.doubao.com/", "Cookie": cookie,
    }
    code, _, data = core.http(url, method="POST" if body is not None else "GET",
                         headers=headers, body=body, timeout=20)
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"豆包接口返回 HTTP {code}")
    return data


def _doubao_signin_state(cookie, info):
    """只读：读活动详情里 daily_signin 的签到状态。返回 dict：
    {found, claimed, claimable, points, streak}。"""
    d = _doubao_call("/alice/ug/campaign/v3/detail/", cookie, info,
                     {"campaign_group_code": DOUBAO_SCENE})
    data = d.get("data") or {}
    tasks = data.get("tasks") or (data.get("campaign_group") or {}).get("tasks") or []
    task = None
    for t in tasks:
        if isinstance(t, dict) and t.get("daily_checkin"):
            if t.get("campaign_code") == "daily_signin":
                task = t
                break
            task = task or t
    if not task:
        return {"found": False}
    dc = task.get("daily_checkin") or {}
    return {
        "found": True,
        "claimed": dc.get("checked_in_today") is True,
        "claimable": str(task.get("task_status")) == "2",
        "points": (dc.get("reward") or {}).get("reward_amount"),
        "streak": dc.get("continuous_days"),
    }


def collect_doubao():
    """领豆包每日签到（+200，周一 400）。这是 2026-12-08 使用者要求「不打开豆包也能领」后接入的。
    只放行 PC 客户端指纹，所以用 Magpie 保管库里的 Cookie + 桌面端参数直连；
    实测不带 a_bogus 也能过（服务端认的是 device_platform=desktop 指纹，不是签名）。
    安全闸：先只读查状态，已签就绝不发写请求；未签才签一次，失败不重试——
    代签失败会作废当天额度（Magpie 实测），所以一天只赌一次、失败就等明天。
    为什么要把「今天已试过」落盘：定时任务一天跑三轮（10/15/20 点），不记的话
    上午失败后下午、晚上还会各再赌一次，恰好踩中风控最敏感的"连点重试"。"""
    try:
        cookie, info = _doubao_vault_credential()
    except RuntimeError as e:
        return {"name": "豆包工作", "state": "error", "detail": str(e)}
    try:
        st = _doubao_signin_state(cookie, info)
    except RuntimeError as e:
        return {"name": "豆包工作", "state": "error", "detail": str(e)}
    if not st.get("found"):
        return {"name": "豆包工作", "state": "none", "detail": "这个账号没投放签到活动"}
    if st.get("claimed"):
        record_doubao_grant(amount=int(st.get("points") or 0))
        streak = f"，连签 {st['streak']} 天" if st.get("streak") else ""
        return {"name": "豆包工作", "state": "already", "detail": f"今日已签{streak}"}
    if not st.get("claimable"):
        return {"name": "豆包工作", "state": "none",
                "detail": "今日签到暂不可领（去豆包电脑版看一眼）"}
    if _doubao_attempted_today():
        return {"name": "豆包工作", "state": "none",
                "detail": "今天代签已经试过一次没成功，按规矩不再重试；明天自动再签"}
    # 到这里才发写请求：今天确实未签、且可领。先落「已尝试」标记，失败不重试
    _doubao_mark_attempt()
    try:
        r = _doubao_call("/alice/ug/campaign/landing/checkin", cookie, info,
                         {"scene": DOUBAO_SCENE})
    except RuntimeError as e:
        return {"name": "豆包工作", "state": "error", "detail": f"代签没成功：{e}（明天再试）"}
    data = r.get("data") or {}
    if r.get("code") not in (0, None) and not data.get("checked_in"):
        return {"name": "豆包工作", "state": "error",
                "detail": f"代签被拒（code={r.get('code')}），今天别再去电脑版点了"}
    amount = int(data.get("reward_amount") or (st.get("points") or 0) or 0)
    streak = data.get("continuous_days") or st.get("streak")
    record_doubao_grant(amount=amount)
    tail = f"，连签 {streak} 天" if streak else ""
    return {"name": "豆包工作", "state": "claimed", "detail": f"签到 +{amount}{tail}"}


DOUBAO_ATTEMPT_FILE = core.BASE_DIR / ".doubao-attempt"


def _doubao_attempted_today():
    try:
        return DOUBAO_ATTEMPT_FILE.read_text(encoding="utf-8").strip() == f"{datetime.now():%Y-%m-%d}"
    except OSError:
        return False


def _doubao_mark_attempt():
    try:
        core._write_atomic(DOUBAO_ATTEMPT_FILE, f"{datetime.now():%Y-%m-%d}")
    except OSError as e:
        core.log(f"[Doubao] 尝试标记写不进去：{e}（仍按一次性原则，不在本轮重试）")


def inventory_doubao():
    """豆包工作：余额读 Magpie 的窗口（同一账号同一份数）；签到状态优先认续杯自己的
    代签结果（collect_doubao 记进台账），其次看 Magpie 报的「今日已签」。"""
    try:
        windows = magpie.magpie_quota_windows("doubao")
    except Exception as e:
        core.inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                      quota_known=False, note=f"读不到（Magpie 没在运行：{e}）"[:120],
                      state_text="Magpie 没开")
        return
    if not windows:
        core.inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                      quota_known=False, note="读不到（Magpie 里还没登录豆包工作）",
                      state_text="没登录")
        return
    quota = next((w for w in windows if w.get("unit") == "积分"), None)
    signin = next((w for w in windows if (w.get("name") or "").startswith("每日签到")), None)
    signin_text = ((signin or {}).get("name") or "").strip("每日签到（）") or "签到状态未知"
    if quota is None:
        core.inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                      quota_known=False, note=f"Magpie 没给出积分余额 · {signin_text}",
                      state_text="没额度")
        return
    amount, limit = quota.get("amount"), quota.get("limit")
    remain = (limit - amount) if isinstance(limit, (int, float)) and isinstance(amount, (int, float)) else None
    expires, days = "接口未提供有效期", None
    if quota.get("runsOutAt"):
        try:
            when = datetime.fromisoformat(str(quota["runsOutAt"]).replace("Z", "+00:00")).astimezone()
            expires = f"{quota.get('name') or '活动额度'} {core._cn_date(f'{when:%Y-%m-%d %H:%M}')} 到期"
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400
        except (ValueError, TypeError):
            pass
    # 续杯今天已经代签成功（台账里有 doubao-<今天>）：直接算已签，不等 Magpie 的 10 分钟缓存刷新
    self_signed = any(line.get("grant_id") == f"doubao-{datetime.now():%Y-%m-%d}"
                      for line in core.LEDGER_LINES)
    signed = self_signed or (signin is not None and "已签" in signin_text)
    if signed:
        state, hint = "", ""
    elif signin is None:
        state = "状态未知"
        hint = "（Magpie 没读到签到状态）"
    else:
        state, hint = "待签到", "（续杯会自动签；一直没签上就去电脑版看一眼）"
    core.inventory_add("doubao", "豆包工作", "/Applications/DoubaoWork.app",
                  unit="分", total=limit, remaining=remain,
                  purchased=0, gifted=limit, used=amount,
                  quota_known=False, expires=expires, expires_days=days,
                  state_text=state,
                  note=f"Magpie 同一账号 · {quota.get('name') or '额度'} {amount}/{limit} 分 · "
                       f"{signin_text}{hint}")
    if remain is not None:
        core.LEDGER_LINES.append(core._balance_line("Doubao", credits=remain))
    if signed:
        record_doubao_grant()


def record_doubao_grant(now=None, amount=None):
    """把当日签到奖励记进台账（今日实领靠它显示）。grant_id 带日期，同一天只记一条。
    金额优先用服务端实发（collect_doubao 传进来）；拿不到时按官方规则兜底：周一 400、其余 200。"""
    now = now or datetime.now()
    day = f"{now:%Y-%m-%d}"
    gid = f"doubao-{day}"
    if core.LEDGER_FILE.exists():
        for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if d.get("grant_id") == gid:
                return False
    if any(line.get("grant_id") == gid for line in list(core.LEDGER_LINES)):
        return False
    if not amount or amount <= 0:
        amount = 400 if now.isoweekday() == 1 else 200
    core.LEDGER_LINES.append({
        "type": "grant", "service": "Doubao", "amount": amount, "unit": "分",
        "grant_id": gid,
        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "note": "豆包签到（续杯自动签或电脑版手签，金额以服务端实发为准）",
    })
    core.log(f"[Doubao] 签到入账 +{amount} 分")
    return True


register_provider(ProviderSpec(
    key="doubao",
    name="豆包工作",
    inventory=inventory_doubao,
    collect=collect_doubao,
    collect_name="豆包工作",
    family="Doubao",
    ledger_name="Doubao",
    balance_order=60,
    collect_order=70,
    inventory_order=10,
    inventory_phase="post_retry",
    magpie_affinity=("doubao",),
))
