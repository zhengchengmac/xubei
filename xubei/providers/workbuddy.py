# -*- coding: utf-8 -*-
"""WorkBuddy（国内版 + 国际版）平台插件：只读 Magpie 令牌签到、猫猫旅行与多账号资源包盘查。"""
from datetime import datetime, timedelta, timezone
import json
import re
import time
import urllib.error

from .. import core, magpie
from ..registry import ProviderSpec, register_provider


WB_API = "https://copilot.tencent.com"
WB_GROWTH = "https://www.workbuddy.cn"   # 成长计划（猫猫旅行）只在这个域名，令牌三个域名通用（实测）
WB_UA = "WorkBuddy/5.13.1"               # 不带 UA 会被 WAF 拒 403
# 国际版（WorkBuddy AI）是另一套站点：主机和客户端版本都不同，接口路径一样
WB_HOSTS = {"workbuddy": WB_API, "workbuddy-ai": "https://www.workbuddy.ai"}
WB_UAS = {"workbuddy": WB_UA, "workbuddy-ai": "WorkBuddy/5.12.4"}
WB_APPS = {"workbuddy": "/Applications/WorkBuddy.app",
           "workbuddy-ai": "/Applications/WorkBuddy AI.app"}


def _workbuddy_accounts():
    """Magpie 里全部 WorkBuddy 账号：国内版（workbuddy）+ 国际版（workbuddy-ai），国内在前。
    每条记录带一个 _prov 字段，后面的接口按它选主机、UA 和图标。"""
    out = []
    for prov in ("workbuddy", "workbuddy-ai"):
        try:
            out.extend(dict(r, _prov=prov) for r in magpie.magpie_auth_all(prov))
        except RuntimeError:
            continue      # 这一家没登录就跳过
    return out


def workbuddy_call(rec, path, body=None, method="POST", host=None):
    """用 Magpie 存的那份登录打 WorkBuddy 接口，返回 (code, data)。
    接口同时用 HTTP 状态码和 body 里的 code 表达结果（今天已签到就是 HTTP 400 + code 10001），
    所以 4xx 也要把 body 解出来。令牌只读：过期就如实说等 Magpie 刷新，绝不自己续期。"""
    prov = rec.get("_prov") or "workbuddy"
    base = host or WB_HOSTS.get(prov, WB_API)
    try:
        code, _, resp = core.http(base + path, method=method, body=(None if method == "GET" else body or {}),
                             headers={"Authorization": f"Bearer {rec['access']}",
                                      "User-Agent": WB_UAS.get(prov, WB_UA),
                                      "X-User-Id": str(rec.get("uid") or ""),
                                      "X-Domain": str(rec.get("domain") or "www.workbuddy.cn"),
                                      "X-Product": "SaaS", "X-IDE-Type": "WorkBuddy",
                                      "Content-Type": "application/json",
                                      "Accept": "application/json"})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        if e.code in (401, 403):
            # 403 带业务 msg 的是「这家不让你做这件事」（如没领养猫猫），不是登录过期，别混为一谈
            msg = ""
            try:
                msg = str(json.loads(raw).get("msg") or "")
            except ValueError:
                pass
            if e.code == 401 or not msg:
                raise RuntimeError("WorkBuddy 登录已过期，等 Magpie 刷新或重登") from e
            raise RuntimeError(f"WorkBuddy 拒绝：{msg}") from e
        try:
            return e.code, json.loads(raw)
        except ValueError:
            # 接口偶尔回 HTML 错误页，去掉标签再截短，别把整段 HTML 写进菜单
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)).strip()
            raise RuntimeError(f"HTTP {e.code}：{(text or '接口返回空内容')[:80]}") from e
    except Exception as e:
        raise RuntimeError(f"网络错误({e})") from e
    if isinstance(resp, dict):
        return code, resp
    raise RuntimeError(f"返回不是 JSON（HTTP {code}）")


def workbuddy_packages(rec):
    """这个账号名下所有积分资源包（免费包/积分包，各有周期）。"""
    now = datetime.now()
    payload = {
        "PageNumber": 1, "PageSize": 100, "ProductCode": "p_tcaca", "Status": [0, 3],
        "PackageEndTimeRangeBegin": f"{now:%Y-%m-%d %H:%M:%S}",
        "PackageEndTimeRangeEnd": f"{now + timedelta(days=101 * 365):%Y-%m-%d %H:%M:%S}",
    }
    code, resp = workbuddy_call(rec, "/billing/meter/get-user-resource", payload)
    accounts = (((resp.get("data") or {}).get("Response") or {}).get("Data") or {}).get("Accounts")
    if code != 200 or accounts is None:
        raise RuntimeError(f"额度接口异常（HTTP {code} {str(resp.get('msg'))[:60]}）")
    return accounts


def _workbuddy_ids(rec, primary):
    """(盘查行 key, 台账账号标识, 行名)。主账号保持原来的 key 和台账口径，多出来的账号各带自己的标识。"""
    label = magpie.magpie_account_label(rec)
    acct = "" if primary else magpie.magpie_account_id(rec)
    prefix = "WorkBuddy AI" if rec.get("_prov") == "workbuddy-ai" else "WorkBuddy"
    return ("codebuddy" if primary else f"codebuddy-{acct}"), acct, (f"{prefix}（{label}）" if label else prefix)


def _wb_credit_packages(pkgs):
    """只留单位是「分」的资源包。资源点（point）是另一种单位，不能当分加进去
    （2026-12-16 实测：新账号名下有 15000 资源点包，加进去会让余额虚高 15000 分）。
    单位写法有 credits（国内版）/ credit（国际版）两种，都算分。"""
    return [p for p in pkgs if p.get("CapacityUnit") != "point"]


def _inventory_workbuddy_one(rec, primary=False):
    """一个账号的盘查行 + 返回剩余积分合计（拿不到返回 None，给台账快照用）。"""
    key, acct, name = _workbuddy_ids(rec, primary)
    app = WB_APPS.get(rec.get("_prov") or "workbuddy", "/Applications/WorkBuddy.app")
    try:
        all_pkgs = workbuddy_packages(rec)
    except RuntimeError as e:
        core.inventory_add(key, name, app,
                      note=f"读不到（{e}）", state_text=core.short_state(str(e)))
        return None
    pkgs = _wb_credit_packages(all_pkgs)
    points = sum(int(p.get("CapacityRemain") or 0) for p in all_pkgs if p.get("CapacityUnit") == "point")
    # 周期包（每月刷新的体验版 500 等）：本周期可用量在 CycleCapacityRemain，
    # CapacityRemain 是整包生命周期剩余——本周期已用光但整包还有余额时，
    # 拿 CapacityRemain 会虚报（2026-12-01 实测：500 的包 CapacityRemain=500、
    # CycleCapacityRemain=0，Magpie 显示 89.45、续杯却显示 589）。
    # 取两者较小值：周期包按本周期算，一次性包两者相等、不受影响。
    def pkg_remain(p):
        vals = [v for v in (p.get("CapacityRemain"), p.get("CycleCapacityRemain"))
                if isinstance(v, (int, float))]
        return min(vals) if vals else 0

    total = sum(p.get("CapacitySize") or 0 for p in pkgs)
    remain = sum(pkg_remain(p) for p in pkgs)
    active = [p for p in pkgs if pkg_remain(p) > 0]
    expires = min((p.get("CycleEndTime") or "" for p in active), default="") if active else ""
    # 「签到 100 分/天进 30 天包」是国内版的口径，国际版每日 25 分，别硬套
    daily = "" if rec.get("_prov") == "workbuddy-ai" else "（签到 100 分/天进 30 天包）"
    core.inventory_add(key, name, app,
                  unit="分",
                  total=(total if pkgs else None),
                  remaining=(remain if pkgs else None),
                  purchased=0,
                  gifted=(total if pkgs else None),
                  used=(total - remain if pkgs and total else None),
                  expires=f"最早 {core._cn_date(expires)} 到期" if expires else "接口未提供有效期",
                  expires_days=(core._days_until(expires) if expires else None),
                  note=(f"Magpie 同一账号 · {len(pkgs)} 个资源包{daily}；最早到期 {core._cn_date(expires) or '无'}"
                        if pkgs else "名下没有积分资源包")
                       + (f"；另有资源点 {points}（另一种单位，不算进分）" if points else ""))
    line = core._balance_line("CodeBuddy", credits=remain)
    if acct:
        line["account"], line["account_name"] = acct, magpie.magpie_account_label(rec)
    core.LEDGER_LINES.append(line)
    return remain if pkgs else None


def inventory_workbuddy():
    """盘查行：Magpie 里每个 WorkBuddy 账号各一行（国内版 + 国际版）。"""
    recs = _workbuddy_accounts()
    if not recs:
        core.inventory_add("codebuddy", "WorkBuddy", "/Applications/WorkBuddy.app",
                      note="Magpie 里没有 WorkBuddy 的登录，先在 Magpie 里登录一次", state_text="没登录")
        return
    for i, rec in enumerate(recs):
        _inventory_workbuddy_one(rec, primary=(i == 0))


def workbuddy_travel(rec, acct=""):
    """WorkBuddy 成长计划·派猫猫旅行：到站就领礼物，空闲且没到今日上限就再派一趟（上限由服务端判）。
    一趟 1~4 小时、5~10 分；每天三轮各跑一次，到站当天就能领。返回一句人话，坏了也不影响签到。"""
    try:
        _, st = workbuddy_call(rec, "/activity/growth/buddy/travel/status", method="GET", host=WB_GROWTH)
        if st.get("code") != 0:
            return f"旅行读不到（{str(st.get('msg'))[:40]}）"
        d = st.get("data") or {}
        state = str(d.get("state") or "")
        if state == "arrived":
            _, r = workbuddy_call(rec, "/activity/growth/buddy/travel/claim", host=WB_GROWTH)
            if r.get("code") != 0:
                return f"旅行礼物被拒（{str(r.get('msg'))[:40]}）"
            got = (r.get("data") or {}).get("credit") or d.get("reward_credit") or 0
            core.log(f"[CodeBuddy] 猫猫旅行到站，领到 {got} 分")
            # 旅行礼物没有到期时间：记 bonus 行，只进累计、不进到期看板，
            # 不写成 grant 免得污染「哪笔先作废」的判断（手册第四节）。
            if got:
                line = {"type": "bonus", "service": "CodeBuddy",
                        "grant_id": f"workbuddy-travel-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}",
                        "amount": got, "unit": "分",
                        "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                        "note": "猫猫旅行"}
                if acct:
                    line["account"], line["account_name"] = acct, magpie.magpie_account_label(rec)
                core.LEDGER_LINES.append(line)
            return f"旅行领到 {got} 分"
        if state == "idle":
            if d.get("daily_limit_reached"):
                return "今日旅行次数已用完"
            _, cfg = workbuddy_call(rec, "/v2/activity/growth/buddy/travel/config",
                                    method="GET", host=WB_GROWTH)
            locs = (cfg.get("data") or {}).get("locations") or []
            if not locs:
                return "暂无可用旅行地点"
            loc = locs[0]
            _, r = workbuddy_call(rec, "/v2/activity/growth/buddy/travel/depart",
                                  body={"location_id": loc.get("id")}, host=WB_GROWTH)
            if r.get("code") != 0:
                return f"派出被拒（{str(r.get('msg'))[:40]}）"
            core.log(f"[CodeBuddy] 猫猫已派往 {loc.get('name')}")
            return (f"已派往{loc.get('name')}"
                    f"（{loc.get('duration_hours_min')}~{loc.get('duration_hours_max')} 小时、"
                    f"{loc.get('reward_credit_min')}~{loc.get('reward_credit_max')} 分）")
        if state == "traveling":
            return "猫猫在路上，到站那轮自动领"
        return f"旅行状态看不懂（{state or '空'}）：下一轮再试"
    except RuntimeError as e:
        if "no active buddy" in str(e):
            return "这个账号还没领养猫猫，旅行跳过（领养要在 WorkBuddy 官网自己同意）"
        return f"旅行失败（{e}）"


def _workbuddy_today_credit(rec):
    """今天实际签到发了多少分：问 WorkBuddy 自己的签到状态（today_credit）。
    读不到或今天没签就返回 0，不编数。"""
    try:
        code, resp = workbuddy_call(rec, "/v2/billing/meter/checkin-activity-status")
    except RuntimeError:
        return 0
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    if code != 200 or not data.get("today_checked_in"):
        return 0
    try:
        return int(float(data.get("today_credit") or 0))
    except (TypeError, ValueError):
        return 0


def _workbuddy_package_end(rec, size):
    """今天新建、面值正好是这个数的资源包的周期结束时间（拿不到就空，不编）。"""
    try:
        pkgs = _wb_credit_packages(workbuddy_packages(rec))
    except RuntimeError:
        return ""
    today = datetime.now().date()
    for p in pkgs:
        try:
            created = datetime.fromtimestamp((p.get("CreateTime") or 0) / 1000)
        except (ValueError, OSError, OverflowError):
            continue
        if created.date() != today:
            continue
        try:
            if int(p.get("CapacitySizePrecise") or p.get("CapacitySize") or 0) == size:
                return str(p.get("CycleEndTime") or "")
        except (TypeError, ValueError):
            continue
    return ""


def _collect_workbuddy_one(rec, primary=False):
    """一个账号的每日签到（+ 猫猫旅行），返回 {name, state, detail}。重复调用回 400/10001，不重复发放。"""
    key, acct, name = _workbuddy_ids(rec, primary)
    label = magpie.magpie_account_label(rec) or "WorkBuddy"
    app = WB_APPS.get(rec.get("_prov") or "workbuddy", "/Applications/WorkBuddy.app")
    gid = f"workbuddy-checkin-{acct + '-' if acct else ''}{datetime.now():%Y-%m-%d}"
    try:
        code, resp = workbuddy_call(rec, "/billing/meter/daily-checkin")
    except RuntimeError as e:
        core.inventory_add(key, name, app,
                      note=str(e), state_text=core.short_state(str(e)))
        return {"name": label, "state": "error", "detail": str(e)}
    _inventory_workbuddy_one(rec, primary)   # 签到已发生在上面；快照在盘查函数里记，领完的数
    if rec.get("_prov") == "workbuddy-ai":
        travel = ""      # 猫猫旅行是国内版成长计划的接口，国际版没接过，不去碰
    else:
        try:
            travel = workbuddy_travel(rec, acct)
        except Exception as e:      # 旅行是额外零头，坏了不能把签到整家打成失败
            travel = f"旅行异常（{e}）"
    if code == 200 and resp.get("code") == 0:
        data = resp.get("data") or {}
        credit = data.get("credit") or 0
        streak = data.get("streak_days")
        core.log(f"[CodeBuddy] {label} 签到成功 +{credit} 分（连续 {streak} 天）")
        grant = {"type": "grant", "service": "CodeBuddy", "amount": credit,
                 "grant_id": gid,
                 "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"}
        # 签到返回里没有到期时间；刚发的包 CreateTime 是现在，拿它的 CycleEndTime 记账
        try:
            fresh = [p for p in _wb_credit_packages(workbuddy_packages(rec))
                     if (p.get("CreateTime") or 0) >= (time.time() - 180) * 1000]
            if fresh and fresh[0].get("CycleEndTime"):
                grant["expires_at"] = f"{fresh[0]['CycleEndTime']}"
        except RuntimeError:
            pass
        if acct:
            grant["account"], grant["account_name"] = acct, label
        core.LEDGER_LINES.append(grant)
        suffix = f"，连续 {streak} 天" if streak else ""
        tail = f"（+{credit} 分{suffix}）"
        return {"name": label, "state": "claimed",
                "detail": f"签到成功{tail}" + (f"｜{travel}" if travel else "")}
    if resp.get("code") == 10001:
        core.log(f"[CodeBuddy] {label} 今日已签到")
        # 为什么补记：签到是幂等的，别的途径（另一台机器/客户端、或当天早些时候）签过了，
        # 这里只回「今天已签到」不给金额。不补记的话今日实领会一直显示 0。
        # 金额问 WorkBuddy 自己的签到状态（today_credit），不从资源包里猜——新账号当天还会建
        # 赠送包，按「当天面值最大的包」猜会把 15000 的赠送记成签到；读不到就只报已签、不记数。
        amount = _workbuddy_today_credit(rec)
        if amount > 0 and not any(l.get("grant_id") == gid for l in core.LEDGER_LINES):
            grant = {"type": "grant", "service": "CodeBuddy", "amount": amount,
                     "grant_id": gid,
                     "claimed_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                     "note": "WorkBuddy 今日已签（别处签过），按 WorkBuddy 自己报的今日签到分补记"}
            expires = _workbuddy_package_end(rec, amount)
            if expires:
                grant["expires_at"] = expires
            if acct:
                grant["account"], grant["account_name"] = acct, label
            core.LEDGER_LINES.append(grant)
        return {"name": label, "state": "already",
                "detail": "今日已签到" + (f"｜{travel}" if travel else "")}
    return {"name": label, "state": "error",
            "detail": f"签到失败（{str(resp.get('msg') or resp)[:80]}）"}


def collect_workbuddy():
    """Magpie 里每个 WorkBuddy 账号各签一次（国内版 + 国际版），汇总成一条 {name, state, detail}。"""
    recs = _workbuddy_accounts()
    if not recs:
        return {"name": "WorkBuddy", "state": "error",
                "detail": "Magpie 里没有 WorkBuddy 的登录，先在 Magpie 里登录一次"}
    return magpie._merge_account_items("WorkBuddy", [_collect_workbuddy_one(rec, primary=(i == 0))
                                              for i, rec in enumerate(recs)])


def _workbuddy_error_fallback(say):
    core.inventory_add("codebuddy", "WorkBuddy", "/Applications/WorkBuddy.app",
                       note=f"余额读不到（{say}）")


register_provider(ProviderSpec(
    key="codebuddy",
    name="WorkBuddy",
    inventory=inventory_workbuddy,
    collect=collect_workbuddy,
    collect_name="WorkBuddy",
    family="CodeBuddy",
    ledger_name="CodeBuddy",
    multi_account=True,
    balance_order=40,
    collect_order=40,
    run_inventory_in_main=False,
    collect_error_fallback=_workbuddy_error_fallback,
    magpie_affinity=("workbuddy", "workbuddy-ai"),
))
