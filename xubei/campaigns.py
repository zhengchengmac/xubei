# -*- coding: utf-8 -*-
"""活动页与免费模型活动监控（只读抓页，按基线去重，自动清理已下线/已结束条目）。"""
from datetime import datetime, timedelta
import gzip
import hashlib
import html as html_lib
import json
import re
import urllib.error
import urllib.request

from . import core
from .providers.minimax import MINIMAX_UA


# ---------------------------------------------------------------- 活动监控
WATCH_FILE = core.BASE_DIR / "活动提醒.json"
# 2026-10-25 瘦身：只留真正抓得到内容的页面。按 活动提醒.json 的基线记录，
# 11 页里只有 Qoder 两个活动文档页和文心快码文档页抓到过句子（其余全是前端渲染的空壳，
# 每轮白跑网络请求）。要扩覆盖就换真数据源（RSS/官方接口），别靠加首页 URL。
WATCH_PAGES = [
    ("Qoder", "https://docs.qoder.cn/events/100credits"),
    ("文心快码", "https://aca.bce.baidu.com/doc/COMATE/s/rlnvnio4a"),
]
WATCH_KEY = re.compile(r"积分|额度|免费|赠送|领取|活动|福利|credit", re.I)
WATCH_ACTION = re.compile(r"领|赠|送|免费|活动|福利|优惠|加赠", re.I)


def _fetch_page_raw(url):
    """抓页面原文；直连偶尔被重置，退回系统代理再试一次。
    docs.qoder.cn 会强制 gzip（就算请求头写 identity），urllib 不会自动解，这里自己解。"""
    last = None
    for opener in (core.NO_PROXY, core.PROXIED):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": MINIMAX_UA})
            with opener.open(req, timeout=10) as resp:
                data = resp.read(2_000_000)
                if "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
                    data = gzip.decompress(data)
                return data[:600_000].decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise RuntimeError("活动页 404（可能已下线）") from e
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
    raise last or RuntimeError("抓取不了")


def _html_text(raw):
    raw = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S | re.I)
    return html_lib.unescape(re.sub(r"<[^>]+>", "\n", raw))


def _watch_lines(url):
    """把页面里像"活动公告"的句子挑出来；前端渲染的页面会挑不到，正常。"""
    text = _html_text(_fetch_page_raw(url))
    out = []
    for piece in text.splitlines():
        line = re.sub(r"\s+", " ", piece).strip()
        if not (8 <= len(line) <= 100):
            continue
        if not WATCH_KEY.search(line) or not WATCH_ACTION.search(line):
            continue
        if any(w in line for w in ("首页", "登录", "注册", "解决方案", "合作与生态")):
            continue
        out.append(line)
        if len(out) >= 3:
            break
    return out


def scan_campaigns():
    """抓活动页，跟上次比对；第一次只记基线，不弹提醒。"""
    state = {}
    if WATCH_FILE.exists():
        try:
            state = json.loads(WATCH_FILE.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    pages = state.setdefault("pages", {})
    items = state.setdefault("items", [])
    # 每个页面"这次抓到的文案"：用来判断某条活动是不是已经从页面上撤掉了。
    # 只追加不删除的话，页面换活动后旧标题会一直挂在菜单里（2026-11-25 Qoduck 那条就是）。
    current = state.setdefault("current", {})
    known = {i.get("text") for i in items}
    now = datetime.now()
    for source, url in WATCH_PAGES:
        try:
            lines = _watch_lines(url)
        except Exception as e:
            core.log(f"[活动] {source} 抓取跳过（{e}）")
            continue
        # 抓成功才更新；抓失败保持上次的结果，别把网络问题当成"活动都撤了"
        live = [l for l in lines if "已结束" not in l]
        if live:
            current[url] = live
        hashes = pages.get(url)
        fresh = 0
        for line in lines:
            if "已结束" in line:
                continue   # 页面上的历史活动：别当新活动记，也别拿去弹提醒
            if line in known:
                continue
            h = hashlib.md5(line.encode("utf-8")).hexdigest()
            if hashes is None or h in hashes:
                continue
            items.append({"source": source, "text": line, "url": url,
                          "found_at": f"{now:%Y-%m-%d %H:%M}"})
            known.add(line)
            fresh += 1
        new_hashes = {hashlib.md5(x.encode("utf-8")).hexdigest() for x in lines}
        pages[url] = sorted(set(hashes or []) | new_hashes)[-500:]
        if fresh:
            core.log(f"[活动] {source} 发现 {fresh} 条新内容")
    cutoff = f"{(now - timedelta(days=30)):%Y-%m-%d %H:%M}"
    items[:] = [i for i in items if i.get("found_at", "") >= cutoff]
    # 页面上已经挂着不着的活动：不再列出来（哈希还留在 pages 里，重新上架也不会当成新活动刷屏）
    items[:] = [i for i in items
                if i.get("text") in set(current.get(i.get("url") or "", []))
                or (i.get("url") or "") not in current]
    # 早年入库的「【已结束】…」标题也一并清掉，别指望展示层永远记得过滤
    items[:] = [i for i in items if "已结束" not in i.get("text", "")]
    core._write_atomic(WATCH_FILE, json.dumps({"pages": pages, "items": items, "current": current},
                                         ensure_ascii=False, indent=1))
    return items


# ---------------------------------------------------------------- 免费模型活动
# Qoder 上一个"某某模型限时免费"就会在活动文档侧栏挂一页（标题带"限时免费"）。
# 从任意一张活动页的侧栏拿全部活动页标题来发现新活动，不必每加一个模型就改代码；
# 结束时间只从正文"活动时间"那一段取，不猜。
# 原来抓 /events/flashoffer 的侧栏；那页 2026-11-23 已 404。改抓 docs 的 llms.txt——
# 它是稳定的全站索引，活动页都带标题（已结束的会标「已结束」），不依赖某张页面还活着。
FREE_MODEL_DISCOVERY = "https://docs.qoder.cn/llms.txt"

def _campaign_end(text):
    """返回 (结束时间, 状态)。结束时间只认"…起至 X 月 X 日 HH:MM"；
    页面明说"结束时间将提前公告"= 还没定，状态 open。"""
    flat = re.sub(r"\s+", " ", text)
    hit = re.search(r"活动时间\s*[：:]?\s*(.{0,260})", flat)
    if not hit:
        return None, "unknown"
    seg = hit.group(1)
    m = re.search(r"至\s*(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})[:：](\d{2})", seg)
    if m:
        year_m = re.search(r"(\d{4})\s*年", seg)
        year = int(m.group(1) or (year_m.group(1) if year_m else datetime.now().year))
        month, day, hour, minute = (int(m.group(i)) for i in (2, 3, 4, 5))
        try:
            # 用当月 1 日加偏移量，31 日 24:00 这类跨月写法也能算对
            end = datetime(year, month, 1, tzinfo=core.CST) + timedelta(
                days=day - 1, hours=hour, minutes=minute)
        except ValueError:
            return None, "unknown"
        return end, ("ended" if end <= datetime.now(core.CST) else "active")
    if "结束时间将提前" in flat:
        return None, "open"
    return None, "unknown"


def scan_free_models():
    """抓 Qoder 活动页，记下各模型免费期的结束时间。抓不到就沿用上次的记录。"""
    prev = {}
    if core.INV_FILE.exists():
        try:
            for m in json.loads(core.INV_FILE.read_text(encoding="utf-8")).get("free_models") or []:
                if m.get("name"):
                    prev[m["name"]] = m
        except ValueError:
            prev = {}
    try:
        raw = _fetch_page_raw(FREE_MODEL_DISCOVERY)
    except Exception as e:
        core.log(f"[活动] 免费模型活动页抓取跳过（{e}）")
        return list(prev.values())
    pages = {}
    for title, url in re.findall(r"- \[([^\]]+)\]\((https://docs\.qoder\.cn/events/[^)]+\.md)\)", raw):
        title = html_lib.unescape(title).strip()
        if "已结束" in title:
            continue
        if not any(k in title for k in ("免费使用", "限时免费", "免费额度")):
            continue
        pages[url] = title
    if not pages:
        return []   # 索引抓通了、没有在办的免费活动：如实清空（抓取失败才沿用上次）
    out = []
    for url_md, title in pages.items():
        url = url_md[:-3]   # 展示用去掉 .md
        name = re.sub(r"\s*限时免费.*$", "", title).strip() or title
        try:
            page_raw = _fetch_page_raw(url_md)
        except Exception:
            core.log(f"[活动] {name} 活动页抓取跳过")
            if name in prev:
                out.append(prev[name])
            continue
        end, status = _campaign_end(_html_text(page_raw))
        if status == "unknown" and name in prev:
            out.append(prev[name])
            continue
        out.append({"name": name, "url": url,
                    "end": end.isoformat() if end else None,
                    "end_text": core._cn_date(end.isoformat()) if end else "",
                    "status": status,
                    "note": "官方未公布截止时间，结束前会在活动页公告"
                            if status == "open" else ""})
    if out:
        core.log("免费模型活动：" + "；".join(
            f"{m['name']} 至 {m['end_text']}" if m.get("end_text")
            else f"{m['name']} 未公布截止" for m in out))
    return out
