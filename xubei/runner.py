# -*- coding: utf-8 -*-
"""续杯主调度器与 CLI 入口：完全由 xubei.registry 驱动，零硬编码平台清单。"""
import concurrent.futures
from datetime import datetime, timezone
import json
import sys
import time

from . import campaigns, core, magpie, registry

registry.discover_providers()

LEDGER_NAMES = registry.get_ledger_names()
BALANCE_REFRESH = registry.get_balance_refresh_map()


def credentials_health():
    """汇总各平台已注册的凭据到期健康检查（只读 expiresAt，返回值不含任何 token）。"""
    out = []
    for spec in registry.get_providers():
        if spec.credentials_check is not None:
            out.extend(spec.credentials_check())
    return out


def write_inventory(campaigns_list=None, free_models=None):
    """积分盘查：能读到的余额 + 本机台账记录到的领取总数 + 最近的活动 + 免费模型活动。"""
    granted = {}
    granted_by_acct = {}
    expiry = {}
    expiry_by_acct = {}
    since = None
    now_utc = datetime.now(timezone.utc)
    if core.LEDGER_FILE.exists():
        for raw in core.LEDGER_FILE.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            # bonus 是"领到了但接口不给到期"的零头（猫猫旅行、非积分权益、额外活动）：
            # 单位是分的算进累计已领，次数的不混进来；到期看板仍只读有 expires_at 的记录。
            if d.get("type") in ("grant", "bonus") and d.get("service"):
                svc = d["service"]
                acct = str(d.get("account") or "")
                if d.get("type") == "grant" or (d.get("unit") or "分") == "分":
                    amt = d.get("amount") or 0
                    granted[svc] = granted.get(svc, 0) + amt
                    if acct:
                        granted_by_acct[(svc, acct)] = granted_by_acct.get((svc, acct), 0) + amt
                day = (d.get("date") or d.get("claimed_at") or "")[:10]
                if day and (since is None or day < since):
                    since = day
                exp = d.get("expires_at") or ""
                exp_dt = None
                if exp:
                    try:
                        exp_dt = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    except ValueError:
                        exp_dt = None
                # 只算还没过期的：作废的额度不再当成"还在"
                if exp_dt and exp_dt > now_utc:
                    if svc not in expiry or exp_dt < expiry[svc][1]:
                        expiry[svc] = (exp, exp_dt)
                    if acct:
                        ak = (svc, acct)
                        if ak not in expiry_by_acct or exp_dt < expiry_by_acct[ak][1]:
                            expiry_by_acct[ak] = (exp, exp_dt)

    ledger_names = registry.get_ledger_names()
    multi_keys = registry.get_multi_account_keys()
    multi_services = registry.get_multi_account_services()
    prefix_specs = [s for s in registry.get_providers() if s.key_prefix_match and s.ledger_name]

    magpie.attach_recent_models(core.INVENTORY)
    for row in core.INVENTORY:
        key = row.get("key") or ""
        svc = ledger_names.get(key)
        uid8 = str(row.get("uid8") or "")
        prefix_matched = False
        if not svc:
            for ps in prefix_specs:
                if key.startswith(ps.key + "-"):
                    svc = ps.ledger_name
                    uid8 = uid8 or key.split("-", 1)[1]
                    prefix_matched = True
                    break
        # 多账号行（如 lobsterai-<账号> / codebuddy-<账号>）只算自己那本账；家族本体行要把
        # 其它账号的入账减掉，剩下的才是它自己的（历史老行没带 account，本来就是它的）
        acct = ""
        if not svc and "-" in key:
            base = key.split("-", 1)[0]
            if base in multi_keys and base in ledger_names:
                acct = key.split("-", 1)[1]
                svc = ledger_names[base]
        if row["claimed"] is None and svc:
            if prefix_matched and uid8:
                total = granted_by_acct.get((svc, uid8))
            elif acct:
                total = granted_by_acct.get((svc, acct))
            elif svc in multi_services:
                total = granted.get(svc, 0) - sum(
                    v for (s, a), v in granted_by_acct.items() if s == svc and a
                )
            else:
                total = granted.get(svc)
            row["claimed"] = total if total else None
        # 没有数字的状态行（如 Wake 掉登录时的「Qoder（自动领通道）」）不挂到期日：
        # 那是台账里别的账号的日期，挂上去会让人以为这行也有余额
        status_only = (
            row.get("quota_known") is False
            and row.get("total") is None
            and row.get("remaining") is None
        )
        if not row.get("expires") and not status_only:
            if not svc:
                hit = None
            elif prefix_matched and uid8:
                hit = expiry_by_acct.get((svc, uid8))
            elif acct:
                hit = expiry_by_acct.get((svc, acct))
            else:
                hit = expiry.get(svc)
            if hit:
                local_exp = hit[1].astimezone()
                row["expires"] = f"最早 {core._cn_date(f'{local_exp:%Y-%m-%d %H:%M}')} 到期"
                row["expires_days"] = (hit[1] - now_utc).total_seconds() / 86400
            else:
                spec = registry.get_provider(key)
                if spec and spec.no_expiry_note:
                    row["expires"] = spec.no_expiry_note

    prev = {}
    if core.INV_FILE.exists():
        try:
            prev = {
                a.get("key"): a
                for a in (json.loads(core.INV_FILE.read_text(encoding="utf-8")).get("apps") or [])
            }
        except ValueError:
            prev = {}
    core.INVENTORY[:] = [core._merge_last_numbers(row, prev.get(row["key"])) for row in core.INVENTORY]
    core._write_atomic(
        core.INV_FILE,
        json.dumps(
            {
                "updated_at": f"{datetime.now():%Y-%m-%d %H:%M}",
                "claimed_since": since or "",
                "apps": core.INVENTORY,
                "campaigns": campaigns_list or [],
                "free_models": free_models or [],
                "credentials": credentials_health(),
            },
            ensure_ascii=False,
            indent=1,
        ),
    )


def main():
    if not core.acquire_run_lock(90):
        core.log("另一轮正在运行，本次跳过")
        return 3   # 为什么是 3：菜单栏 App 认这个退出码，弹"本次跳过"而不是上一次的旧结果
    core.log("=" * 46)
    items = []
    for spec in registry.get_collect_providers():
        try:
            items.append(spec.collect())
        except Exception as e:
            fam = spec.family or spec.ledger_name or spec.name
            say = core.human_error(e, fam)
            core.log(f"[{fam}] {say}（原始：{e}）")
            items.append({"name": spec.collect_name or spec.name, "state": "error", "detail": say})
            if spec.collect_error_fallback is not None:
                spec.collect_error_fallback(say)

    # 领取结果先落盘：后面的余额盘查再出问题，也不能把已经领到的积分卡在内存里
    core._flush_ledger_lines()

    for spec in registry.get_inventory_providers("main"):
        if spec.skip_inventory_if_present and any(r.get("key") == spec.key for r in core.INVENTORY):
            continue
        spec.inventory()
        if spec.post_inventory is not None:
            spec.post_inventory()

    # 纯只读的余额盘查偶发抖动：等一秒重试一次。各 inventory_* 失败时写「读不到」、
    # 成功时按 key 覆盖同一行，所以重跑是安全的；领取链路一律不重试
    # （MiniMax 的 refresh token 一次性，重复消费会把账号踢下线）。
    retry_keys = [s.key for s in registry.get_providers() if s.retry_on_fail and s.key in core.FAILED_READS]
    for key in retry_keys:
        time.sleep(1)
        try:
            BALANCE_REFRESH[key]()
            core.log(f"[盘查] {key} 首次读不到，重试一次")
        except Exception as e:
            core.log(f"[盘查] {key} 重试仍读不到：{e}")

    for spec in registry.get_inventory_providers("post_retry"):
        spec.inventory()

    core.write_status(items)
    write_inventory(campaigns.scan_campaigns(), campaigns.scan_free_models())
    core.compact_ledger()
    return 0


def refresh_balance(keys):
    """刷新指定几家余额，合并进 积分盘查.json，不动其他家的数据。
    一家可能出多行（ZCode 双桶），逐行按 key 合并。
    keys 传一家是 --balance 单家刷新，传全部就是 --balance-all 整轮刷新：
    多目标时并发拉取、主线程统一合并写入，避免单家超时拖死整轮。"""
    if not core.acquire_run_lock():
        return 3   # 同 main()：让菜单栏知道这次没刷新，别把它算成刚刷过
    core.QUIET = True
    core.INVENTORY.clear()
    failed = []
    if len(keys) > 1:
        def _fetch(k):
            BALANCE_REFRESH[k]()

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(keys))) as pool:
            futs = {pool.submit(_fetch, k): k for k in keys}
            for fut, k in futs.items():
                try:
                    fut.result()
                except Exception as e:
                    failed.append(k)
                    core.log(f"[盘查] {k} 刷新异常：{e}")

        # 并发写完后按 keys 声明顺序重排，保持积分盘查.json 输出稳定
        def _key_rank(row):
            rk = row.get("key") or ""
            for idx, base in enumerate(keys):
                if rk == base or rk.startswith(base + "-"):
                    return (idx, rk)
            return (len(keys), rk)

        core.INVENTORY.sort(key=_key_rank)
    else:
        for key in keys:
            try:
                BALANCE_REFRESH[key]()
            except Exception as e:
                failed.append(key)
                core.log(f"[盘查] {key} 刷新异常：{e}")
    if not core.INVENTORY:
        return 1
    data = {}
    if core.INV_FILE.exists():
        try:
            data = json.loads(core.INV_FILE.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
    apps = data.get("apps") or []

    # 家族前缀：--balance zcode 要替换 zcode-0 / zcode-1 两行
    def in_family(k):
        return any(k == base or k.startswith(base + "-") for base in keys)

    old_by_key = {a.get("key"): a for a in apps if in_family(a.get("key") or "")}
    apps = [a for a in apps if not in_family(a.get("key") or "")]
    magpie.attach_recent_models(core.INVENTORY)
    now_utc = datetime.now(timezone.utc)
    observed_at = now_utc.isoformat(timespec="seconds")
    for new in core.INVENTORY:
        old = old_by_key.get(new["key"])
        new["observed_at"] = observed_at
        burn = core._recent_burn_ratio(new, old, now_utc)
        burn_at = observed_at if burn > 0 else None
        # 前台 15 秒轮询时相邻两拍余额可能尚未再次扣减：若余额没涨且上次下降仍在 120 秒内，
        # 保留上次消耗速率和时间戳，避免 15 秒刷新反复把正在消耗的闪烁清零。
        if burn == 0 and old and (old.get("burn_ratio") or 0) > 0 and old.get("burn_at"):
            try:
                old_cur = core._num_or_none(old.get("remaining"))
                new_cur = core._num_or_none(new.get("remaining"))
                prev_burn_at = datetime.fromisoformat(str(old["burn_at"]).replace("Z", "+00:00"))
                if prev_burn_at.tzinfo is None:
                    prev_burn_at = prev_burn_at.replace(tzinfo=timezone.utc)
                if (
                    new_cur is not None
                    and old_cur is not None
                    and new_cur <= old_cur
                    and 0 <= (now_utc - prev_burn_at).total_seconds() <= 120
                ):
                    burn = float(old["burn_ratio"])
                    burn_at = old["burn_at"]
            except (TypeError, ValueError):
                pass
        new["burn_ratio"] = burn
        new["burn_at"] = burn_at
        if old is not None:
            if new.get("claimed") is None:
                new["claimed"] = old.get("claimed")
            status_only = (
                new.get("quota_known") is False
                and new.get("total") is None
                and new.get("remaining") is None
            )
            if not new.get("expires") and not status_only:
                new["expires"] = old.get("expires")
                new["expires_days"] = old.get("expires_days")
        apps.append(core._merge_last_numbers(new, old))
    data["apps"] = apps
    data["updated_at"] = f"{datetime.now():%Y-%m-%d %H:%M}"
    core._write_atomic(core.INV_FILE, json.dumps(data, ensure_ascii=False, indent=1))
    # 前台刷新也写余额快照（消耗行跟着实时走），但同一家 10 分钟内只记一条
    core._flush_ledger_lines(min_gap=600)
    return 1 if failed and len(failed) == len(keys) else 0


def cli(argv=None):
    """命令行入口：保持原有全部参数与退出码 100% 兼容。"""
    args = sys.argv if argv is None else argv
    if "--import-qoder" in args:
        from .providers import qoder
        try:
            c = qoder.import_qoder_desktop()
        except RuntimeError as e:
            print(f"导入失败：{e}", file=sys.stderr)
            return 1
        print(
            f"已导入桌面端账号 {c['name'] or c['uid'][:8]}"
            f"（本地账号表共 {len(qoder.qoder_accounts_load())} 个，凭据到 {(c['expiresAt'] or '?')[:10]}）"
        )
        print("在 Qoder 里切到另一个账号登录一次，再跑一遍这个脚本，两家余额就能同时显示。")
        return 0
    if "--list-qoder-accounts" in args:
        from .providers import qoder
        print(json.dumps(qoder.qoder_accounts_for_switch(), ensure_ascii=False))
        return 0
    if "--switch-qoder" in args:
        from .providers import qoder
        i = args.index("--switch-qoder")
        uid = args[i + 1] if i + 1 < len(args) else ""
        if not uid:
            print("用法: 领积分.py --switch-qoder <uid 前 8 位> [--close-qoder]", file=sys.stderr)
            return 2
        try:
            r = qoder.switch_qoder_account(uid, close_client="--close-qoder" in args)
        except Exception as e:
            print(f"切换失败：{e}")
            return 1
        print(
            ("已经是这个账号了：" if r.get("already") else "切换成功：")
            + r["name"]
            + ("" if r.get("already") else f"｜重新打开 Qoder 就生效｜原文件备份：{r['backup']}")
        )
        return 0
    if "--balance-all" in args:
        # 菜单栏后台刷新用：没打开任何一家时也要实时读，一个进程把所有家读一遍
        return refresh_balance(list(BALANCE_REFRESH))
    if "--balance" in args:
        i = args.index("--balance")
        key = args[i + 1] if i + 1 < len(args) else ""
        if key not in BALANCE_REFRESH:
            print(f"用法: 领积分.py --balance {'|'.join(BALANCE_REFRESH)}", file=sys.stderr)
            return 2
        return refresh_balance([key])
    return main()
