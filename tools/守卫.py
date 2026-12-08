#!/opt/homebrew/bin/python3
"""续杯守卫：可判定的健康检查 + 修复白名单。

设计（2026-11-28，配合 Qoder 定时自动化）：
- 检查只做能机械判定的事，输出 `OK` / `WARN` / `FIX_NEEDED: 描述|修复动作`
- 修复动作是白名单里的固定步骤，由调用方（Qoder 会话）按行执行；脚本自己不动手
- 退出码：0=全 OK；1=有 WARN（不用修）；2=有 FIX_NEEDED
- 判定条件全部写死在这里，不要让 agent 自由发挥——它只负责跑脚本、看行、照单执行
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
INV_FILE = PROJECT / "积分盘查.json"
LEDGER_FILE = PROJECT / "领积分台账.jsonl"
STATUS_FILE = PROJECT / "今日状态.json"
INSTALLED_APP = Path("/Applications/续杯.app")
INSTALL_LABEL = "com.eric.agent-points.menubar"

results = []


def check(name, ok, detail="", fix=None):
    """fix = 白名单修复动作标识 + 人话描述，用 | 分隔：`rebuild|重打包同步安装版`。"""
    if ok:
        results.append(("OK", name, detail, None))
    else:
        results.append(("FIX_NEEDED" if fix else "WARN", name, detail, fix))


def run(cmd, timeout=60, cwd=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)


def app_running():
    out = run(["pgrep", "-f", f"{INSTALLED_APP}/Contents/MacOS/AgentPoints"])
    return out.returncode == 0 and out.stdout.strip()


def launchd_running():
    out = run(["launchctl", "print", f"gui/{os.getuid()}/{INSTALL_LABEL}"])
    if out.returncode != 0:
        return False
    return "state = running" in out.stdout


def installed_version():
    out = run(["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleShortVersionString",
               str(INSTALLED_APP / "Contents" / "Info.plist")])
    return out.stdout.strip() if out.returncode == 0 else None


def git_tag():
    out = run(["git", "describe", "--tags", "--abbrev=0"], cwd=PROJECT)
    return out.stdout.strip().lstrip("v") if out.returncode == 0 else None


def main():
    # ① 常驻进程
    running = app_running()
    check("菜单栏常驻进程在运行", running,
          fix="restart|launchctl kickstart 重启 com.eric.agent-points.menubar；"
              "如果新实例被旧实例守卫挡住，先 pkill 旧进程再 kickstart")

    # ② 数据新鲜度：盘查文件 5 分钟内有更新（正常 60 秒一轮）
    if INV_FILE.exists():
        age = time.time() - INV_FILE.stat().st_mtime
        check("余额数据 5 分钟内有刷新（后台 60 秒一轮）", age < 300,
              f"距今 {age:.0f} 秒",
              fix="rescan|跑一次 `.venv/bin/python 领积分.py --balance-all` 重拉全部家余额；"
                  "若失败先确认没有别的会话占着 .run.lock")
    else:
        check("积分盘查.json 存在", False, "文件不存在",
              fix="rescan|跑一次 `.venv/bin/python 领积分.py --balance-all`")

    # ③ 消耗判定生效：余额在降时必须有 burn_at 且新鲜
    try:
        apps = (json.loads(INV_FILE.read_text(encoding="utf-8")) if INV_FILE.exists() else {}).get("apps") or []
    except ValueError:
        apps = []
    now = datetime.now(timezone.utc)
    for a in apps:
        if a.get("burn_ratio", 0) and a.get("burn_at"):
            try:
                seen = datetime.fromisoformat(str(a["burn_at"]))
                if seen.tzinfo is None:
                    seen = seen.replace(tzinfo=timezone.utc)
                age = (now - seen).total_seconds()
                if age > 180:
                    check(f"{a['key']} 的消耗数据过期（{age:.0f} 秒没更新）", False, "",
                          fix="rescan|跑一次 `--balance-all`；连续两次过期说明刷新链路坏了，"
                              "按「没打开 App 也实时刷新」文档排 15/60 秒 tick")
            except ValueError:
                pass

    # ④ 图标源：每家盘查行的 app 路径必须存在（不存在=菜单里图标会缺）
    for a in apps:
        path = a.get("app")
        if not path or not str(path).startswith("/"):
            continue
        check(f"{a['name']} 的图标源存在（{path}）", Path(path).exists(),
              fix=f"icon|图标源缺失：先找 App 装到了哪（mdfind kMDItemFSName={a['name']}.app），"
                  f"找到后把 Sources/main.swift 的 SUPPORTED 与 领积分.py 对应 inventory_add 的路径改成新位置，"
                  f"然后 rebuild；确认已卸载则只报告，不要删那一行")

    # ⑤ 今日领取完整性：状态文件是今天的（10:02 前允许为昨日），且每家 state 不是 error
    if STATUS_FILE.exists():
        try:
            status = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            now_dt = datetime.now()
            today = f"{now_dt:%Y-%m-%d}"
            yesterday = f"{now_dt - timedelta(days=1):%Y-%m-%d}"
            now_hm = f"{now_dt:%H:%M}"
            status_date = status.get("date")
            # 定时轮每天 10:01 才跑第一轮（与 main.swift 10 点口径对齐）：
            # 10:02 前状态仍是昨日的不判 FIX_NEEDED
            date_ok = (status_date == today) or (now_hm < "10:02" and status_date == yesterday)
            check("今日状态.json 是今天的" if now_hm >= "10:02" else "今日状态.json 日期正常（10:02 前允许为昨日）",
                  date_ok,
                  f"文件日期 {status_date}",
                  fix="rescan|跑一次完整领取 `.venv/bin/python 领积分.py`（各接口幂等，已领过的不会重复）")
            errors = [i for i in status.get("items") or [] if i.get("state") == "error"]
            check("没有 error 状态的家", not errors,
                  "；".join(f"{i.get('name')}: {i.get('detail')}" for i in errors)[:200],
                  fix=None)   # error 属于账号/网络问题，agent 只报告不乱修
        except ValueError:
            check("今日状态.json 可解析", False, "JSON 损坏",
                  fix="rescan|重跑完整领取会重写这个文件")

    # ⑥ 台账完整性：今天的 grant 数量 ≥ 今日状态里「已领过/领到」的家数
    #    （只对续杯自己记账的家；豆包不代签、Kimi/ZCode 无领取通道，不在此列）
    if LEDGER_FILE.exists() and STATUS_FILE.exists():
        try:
            status = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            today = f"{datetime.now():%Y-%m-%d}"
            # 状态还是昨天的（例如 10:02 前还没跑今天第一轮）时不要求今天已经有 grant
            if status.get("date") == today:
                # Qoder 场次每天 10:00（UTC+8）才刷新、定时轮 10:01 跑（领积分.py 同款口径）：
                # 10:02 前它的 already 是昨天场次，不是漏账，不要求今天的 grant
                now_hm = f"{datetime.now():%H:%M}"
                claimed_names = set()
                for i in status.get("items") or []:
                    if i.get("state") not in ("claimed", "already"):
                        continue
                    if i.get("name") == "Qoder" and now_hm < "10:02":
                        continue
                    claimed_names.add(i["name"])
                counted = {}
                for raw in LEDGER_FILE.read_text(encoding="utf-8").splitlines():
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    if d.get("type") != "grant":
                        continue
                    # claimed_at 带 Z 或 +08:00 等偏移时按各自时区换算本地日期；
                    # 只有日期串（无 T）时直接取前 10 位
                    ts = str(d.get("claimed_at") or d.get("date") or "").strip()
                    if not ts:
                        continue
                    if "T" in ts:
                        try:
                            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            local_day = dt.astimezone().strftime("%Y-%m-%d")
                        except ValueError:
                            local_day = ts[:10]
                    else:
                        local_day = ts[:10]
                    if local_day == today:
                        counted[d.get("service")] = counted.get(d.get("service"), 0) + 1
                svc_map = {"Qoder": "Qoder", "Trae": "Trae", "MiniMax": "MiniMax",
                           "WorkBuddy": "CodeBuddy", "AutoClaw": "AutoClaw",
                           "CodeArts": "CodeArts", "豆包工作": "Doubao",
                           "商汤小浣熊": "Raccoon", "StepCode": "StepCode"}
                missing = [n for n in (claimed_names & set(svc_map))
                           if svc_map[n] not in counted]
                check("已领成功的家今天都有台账记录", not missing,
                      f"缺 {missing}" if missing else "",
                      fix="backfill|按 领积分.log 当日日志逐笔补记 grant（参照 2026-11-28 10:01 崩溃后补账的做法），"
                          "grant_id 与代码格式一致；日志里找不到的只报告，不编数")
        except ValueError:
            pass

    # ⑦ 版本一致：安装的续杯 = 最新 git tag
    tag, ver = git_tag(), installed_version()
    check("安装版本与最新 tag 一致", bool(tag) and ver == tag,
          f"tag {tag} / 安装 {ver}",
          fix="rebuild|跑 ./build.sh（先快照），然后 launchctl kickstart 重载")

    # ⑧ launchd 常驻
    check("launchd 常驻在跑", launchd_running(),
          fix="restart|launchctl kickstart -k gui/$(id -u)/com.eric.agent-points.menubar")

    # ⑨ 冒烟
    smoke = run(["bash", str(PROJECT / "tools" / "冒烟检查.sh")], timeout=120)
    check("冒烟检查通过", smoke.returncode == 0,
          "; ".join(l.strip() for l in smoke.stdout.splitlines() if "[FAIL]" in l)[:200],
          fix="fixcode|按冒烟输出修代码，修完重跑冒烟，全过才允许 rebuild")

    print(f"【续杯守卫】{datetime.now():%Y-%m-%d %H:%M:%S}")
    exit_code = 0
    for kind, name, detail, fix in results:
        mark = {"OK": "[OK]", "WARN": "[WARN]", "FIX_NEEDED": "[FIX_NEEDED]"}[kind]
        line = f"{mark} {name}"
        if detail:
            line += f" —— {detail}"
        print(line)
        if kind == "WARN" and exit_code == 0:
            exit_code = 1
        if kind == "FIX_NEEDED":
            exit_code = 2
            if fix:
                print(f"    ↳ 修复动作: {fix}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
