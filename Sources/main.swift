import Cocoa
import ServiceManagement
import UserNotifications

// 菜单栏常驻：一眼看到今天积分领没领到、哪笔快过期、按现在的速度还能用几天。
// 真正干活的还是同目录下的 领积分.py（定时由 launchd 跑），这里只读它写的两个文件。

/// 数据目录不再写死：环境变量优先，其次读打包时写进 bundle 的 project.path，最后退到 ~/续杯
func resolveProject() -> String {
    if let p = ProcessInfo.processInfo.environment["XUPEI_PROJECT"], !p.isEmpty { return p }
    if let res = Bundle.main.resourcePath,
       let txt = try? String(contentsOfFile: res + "/project.path", encoding: .utf8) {
        let t = txt.trimmingCharacters(in: .whitespacesAndNewlines)
        if !t.isEmpty { return t }
    }
    return ("~/续杯" as NSString).expandingTildeInPath
}

let PROJECT = resolveProject()
let STATUS_JSON = PROJECT + "/今日状态.json"
let LEDGER = PROJECT + "/领积分台账.jsonl"
let LOG_FILE = PROJECT + "/领积分.log"
let PYTHON = PROJECT + "/.venv/bin/python"
let SCRIPT = PROJECT + "/领积分.py"
let REVEAL = PROJECT + "/.唤出图标"
let REVEAL_WINDOW: TimeInterval = 3600
let INVENTORY = PROJECT + "/积分盘查.json"
let NOTIFIED_KEY = "campaignNotified"
let LOW_QUOTA_KEY = "lowQuotaNotified"

struct Item: Codable {
    let name: String
    let state: String
    let detail: String
}

struct Status: Codable {
    let date: String
    let ran_at: String
    let items: [Item]
}

struct AddOn: Codable {
    var total: Int?
    var used: Int?
    var remaining: Int?
}

struct LedgerLine: Codable {
    var type: String
    var service: String?
    var date: String?
    var amount: Int?
    var expires_at: String?
    var add_on: AddOn?
    var combined: Bool? = nil   // Qoder 余额快照的口径标记：true=套餐+加油包合计
    var credits: Double?   // Trae / MiniMax / CodeBuddy 的余额快照（只有剩余，没有已用）
    var claimed_at: String?
    var grant_id: String?
    var account: String?        // Qoder：哪个账号领的（uid 前 8 位）
    var account_name: String?   // Qoder：账号短名（手机后四位）
    var unit: String?
    var note: String?
}

struct InvApp: Codable {
    var key: String
    var name: String
    var app: String?
    var unit: String?
    var total: Double?
    var remaining: Double?
    var purchased: Double?
    var gifted: Double?
    var used: Double?
    var quota_known: Bool?
    var expires: String?
    var expires_days: Double?
    var note: String?
    var stale: Bool? = nil
    var purchased_remaining: Double? = nil   // 买的那个池子还剩多少（进度条蓝色）
    var gifted_remaining: Double? = nil      // 送的那个池子还剩多少（进度条绿色）
    var basis: Double? = nil                // 百分比/进度条的分母（Qoder：套餐总量+加油包剩余的，不算用光的包）
    var uid8: String? = nil          // Qoder 账号行：切换登录账号要用
    var switchable: Bool? = nil    // 有没有登录快照（没快照切不了）
    var claimed: Double? = nil     // 本机台账累计领到的分数（README 定义的「领」）
    var today_claimed: Double? = nil  // 今天实际领到的积分，由台账按本地日期现算
    var today_claimed_unit: String? = nil  // 今日实领的单位（StepCode 是 credits，其余是分）
    var state_text: String? = nil  // 菜单里直接显示的短原因：掉登录 / 没接口 / 没接 Go / 用不了
    var usable: Bool? = nil        // false=余额还有但实际跑不了任务，折进失效区
    var current: Bool? = nil       // 一家多行里「当前在用」的那个（ZCode 双模型，采集器按最近任务标的）
    var burn_ratio: Double? = nil  // 近期消耗速度：当前余额每小时下降比例（0=没在消耗）
    var burn_at: String? = nil     // 这次消耗读数的时间（ISO8601），超过 120 秒自动停闪
    var model: String? = nil       // 最近一次实际花的模型（Magpie affinity，按 provider 认）
    var model_at: String? = nil    // 那次模型调用的时间
}

struct Credential: Codable {
    var name: String
    var expires_at: String
    var days: Double
    var hint: String
}

struct Campaign: Codable {
    var source: String
    var text: String
    var url: String?
    var found_at: String
}

struct FreeModel: Codable {
    var name: String
    var url: String?
    var end: String?
    var end_text: String?
    var status: String?
    var note: String?
}

struct Inventory: Codable {
    var updated_at: String
    var claimed_since: String?
    var apps: [InvApp]
    var campaigns: [Campaign]?
    var free_models: [FreeModel]?
    var credentials: [Credential]?
}

let dayFormat: DateFormatter = {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd"
    return f
}()

let isoStampFormat: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime]
    return f
}()

let isoFractionalStampFormat: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return f
}()

/// 不带时区的时间戳按本地时间解析（WorkBuddy 写回的 expires_at 就是这种）
let localStampFormat: DateFormatter = {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
    return f
}()

let minuteFormat: DateFormatter = {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd HH:mm"
    return f
}()

func freshCampaigns(_ list: [Campaign], now: Date) -> [Campaign] {
    list.filter { c in
        guard !c.text.contains("已结束") else { return false }   // 结束的旧条目不算新活动，别再弹提醒
        guard let t = minuteFormat.date(from: c.found_at) else { return false }
        return now.timeIntervalSince(t) < 86400
    }
}

func campaignKey(_ c: Campaign) -> String { "\(c.source)|\(c.text)" }

/// 新活动发一条系统通知（由本 App 发，图标才是自己的礼物卡，不是脚本默认图标）。
/// 同一条只提醒一次；升级后第一次只记基线，不把历史条目当成新活动弹出来。
func notifyNewCampaigns(_ fresh: [Campaign]) {
    let defaults = UserDefaults.standard
    if defaults.object(forKey: NOTIFIED_KEY) == nil {
        defaults.set(fresh.map(campaignKey), forKey: NOTIFIED_KEY)
        return
    }
    var seen = defaults.stringArray(forKey: NOTIFIED_KEY) ?? []
    let news = fresh.filter { !seen.contains(campaignKey($0)) }
    guard !news.isEmpty else { return }
    seen.append(contentsOf: news.map(campaignKey))
    if seen.count > 400 { seen.removeFirst(seen.count - 400) }
    defaults.set(seen, forKey: NOTIFIED_KEY)

    let content = UNMutableNotificationContent()
    content.title = news.count == 1 ? "新积分活动：\(news[0].source)" : "新积分活动 \(news.count) 条"
    content.body = news.prefix(3).map { String($0.text.prefix(60)) }.joined(separator: "；")
    let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
    UNUserNotificationCenter.current().add(request, withCompletionHandler: nil)
}


func parseStamp(_ text: String) -> Date? {
    // 带时区偏移（Z / +08:00 / -05:00 等，含或不含小数秒）统一由 ISO8601DateFormatter 解析；
    // WorkBuddy 签到写回的 expires_at 是空格分隔的本地时间（2026-12-04 18:14:44），
    // 没有时区标记，走 localStampFormat 按本地时间解析。
    let normalized = text.trimmingCharacters(in: .whitespacesAndNewlines)
        .replacingOccurrences(of: " ", with: "T")
    if let dt = isoFractionalStampFormat.date(from: normalized) ?? isoStampFormat.date(from: normalized) {
        return dt
    }
    let head = String(normalized.prefix(19))
    return localStampFormat.date(from: head)
}

/// 一笔将来会到期的积分：哪家、什么时候、多少分
struct Expiry {
    let service: String
    let when: Date
    let amount: Int
}

let expiryDayFormat: DateFormatter = {
    let f = DateFormatter()
    f.dateFormat = "M月d日"
    return f
}()

// 为什么：到期天数必须按本地时区自然日 startOfDay 算差值，直接按 UTC 或 86400 秒取整会导致跨零点少算/多算一天
func daysUntil(_ when: Date, from now: Date) -> Int {
    let cal = Calendar.current
    return cal.dateComponents([.day], from: cal.startOfDay(for: now), to: cal.startOfDay(for: when)).day ?? 0
}

/// 哪天到期/还有几天：按自然日差计算（当天写「今天」，过期写「已过期」）
func expiryWhenText(_ when: Date, now: Date) -> String {
    let days = daysUntil(when, from: now)
    if days <= 0 {
        return Calendar.current.isDate(when, inSameDayAs: now) ? "今天" : "已过期"
    }
    return "\(days) 天后"
}

// 为什么：每日/周期自动重置的额度（如 Marvis / ZCode）每天都距重置 ≤1 天，不能算作快过期作废，否则会让菜单栏永久常驻
/// 是否属于 3 天内真正会过期作废且还有余额的额度：排除每日/周期重置项（如 Marvis / ZCode）。
func isExpiringSoon(_ app: InvApp) -> Bool {
    guard let days = app.expires_days, days >= 0, days <= 3,
          (app.remaining ?? 0) > 0 else { return false }
    if let exp = app.expires, exp.contains("重置") { return false }
    return true
}

/// 台账里的服务名 → 菜单里那一行的 key。带 expires_at 的 grant 才能进到期看板；
/// 现在写 expires_at 的家有 Qoder / MiniMax / CodeBuddy(WorkBuddy)，别家如实不带分数。
let LEDGER_SERVICE_KEY: [String: String] = ["Qoder": "qoder", "MiniMax": "minimax", "CodeBuddy": "codebuddy",
                                           "ModelScope": "msmoli", "LobsterAI": "lobsterai", "DuMate": "dumate",
                                           "CatPaw": "catpaw"]
/// 台账里所有还没过期的 grant，按到期时间从早到晚。到期行、小字和悬停提示都从这一份算
func upcomingExpiries(_ ledger: [LedgerLine], now: Date) -> [Expiry] {
    // 只收「分」：到期看板的小字写的是「N 分到期」，StepCode 的 credits 混进来会读成 2 亿「分」
    ledger.filter { $0.type == "grant" && ($0.unit ?? "分") == "分" }
        .compactMap { row -> Expiry? in
            guard let text = row.expires_at, let when = parseStamp(text), when > now else { return nil }
            var label = row.service ?? "?"
            // Qoder 有两个账号：label 用 uid 前 8 位（和盘查行 key qoder-<uid8> 对齐），
            // 账号短名留给 tooltip 显示；旧记录没有 account 的仍归到 Qoder
            if row.service == "Qoder", let uid = row.account, !uid.isEmpty {
                label = "Qoder(\(uid))"
            }
            return Expiry(service: label, when: when, amount: row.amount ?? 0)
        }
        .sorted { $0.when < $1.when }
}

/// 悬停提示：一笔一行，按到期时间依次排；service 收窄到一家时不重复写软件名。
/// 台账里积了几十笔，提示只列最近 limit 笔，剩下的折成一句，别糊一屏。
func expiryTooltip(_ items: [Expiry], service: String?, now: Date, apps: [InvApp] = [], limit: Int = 6) -> String {
    let shown = items.prefix(limit).map { e -> String in
        let who = service == nil ? "\(serviceDisplayName(e.service, apps: apps)) " : ""
        return "\(who)\(expiryDayFormat.string(from: e.when)) \(e.amount) 分到期"
            + "（\(expiryWhenText(e.when, now: now))）"
    }
    var out = shown.joined(separator: "\n")
    let rest = items.dropFirst(limit)
    if !rest.isEmpty {
        let restAmount = rest.reduce(0) { $0 + $1.amount }
        out += "\n……后面还有 \(rest.count) 笔共 \(restAmount) 分"
    }
    return out
}

/// 按菜单里那一行的 key 归拢：「qoder」只认不分账号的那一份（分账号的行小字是「桌面端在用…」，不掺和）
func expiriesByKey(_ items: [Expiry]) -> [String: [Expiry]] {
    var out: [String: [Expiry]] = [:]
    for e in items {
        // Qoder 的到期按账号分到对应行：label 形如 Qoder(2775)，account 是 uid 前 8 位
        if e.service.hasPrefix("Qoder("), e.service.hasSuffix(")"),
           let key = LEDGER_SERVICE_KEY["Qoder"] {
            let who = String(e.service.dropFirst("Qoder(".count).dropLast())
            out["\(key)-\(who)", default: []].append(e)
            continue
        }
        if let key = LEDGER_SERVICE_KEY[e.service] { out[key, default: []].append(e) }
    }
    return out
}

/// 菜单里的一行：台账里有带到期日的 grant 时，小字统一成「最早 X月X日 N 分到期」
///（不再要求原文本以「最早」开头——Qoder 行被「桌面端在用 · 凭据到…」占着，旧条件永远匹配不上）。
/// 台账没有的（Trae/豆包/AutoClaw 等不写 expires_at）保持接口给的日期原样。
func menuRow(_ app: InvApp, byKey: [String: [Expiry]], now: Date, apps: [InvApp] = []) -> (app: InvApp, tip: String?) {
    var row = app
    let mine = byKey[app.key] ?? []
    if let first = mine.first {
        let expiryText = "最早 \(expiryDayFormat.string(from: first.when)) \(first.amount) 分到期"
        // Qoder 账号行原来那串「桌面端在用 · 凭据到…」是身份信息，拼在到期后面别丢
        let old = row.expires ?? ""
        let extra = old.components(separatedBy: " · ").filter { !$0.hasPrefix("最早") && !$0.isEmpty }
        row.expires = ([expiryText] + extra).joined(separator: " · ")
    }
    var tips: [String] = []
    if !mine.isEmpty { tips.append(expiryTooltip(mine, service: nil, now: now, apps: apps)) }
    if let model = app.model, !model.isEmpty {
        tips.append("最近模型：\(model)" + (app.model_at.map { "（\($0.prefix(16))）" } ?? ""))
    }
    if let note = app.note, !note.isEmpty { tips.append(note) }
    return (row, tips.isEmpty ? nil : tips.joined(separator: "\n\n"))
}

let isoFormat: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime]
    return f
}()

func modelEndDate(_ model: FreeModel) -> Date? {
    guard let text = model.end else { return nil }
    return isoFormat.date(from: text)
}

func modelDaysLeft(_ model: FreeModel, now: Date) -> Int? {
    guard let end = modelEndDate(model), end > now else { return nil }
    return max(0, daysUntil(end, from: now))
}

let sharedDecoder = JSONDecoder()

func loadStatus() -> Status? {
    guard let data = FileManager.default.contents(atPath: STATUS_JSON) else { return nil }
    return try? sharedDecoder.decode(Status.self, from: data)
}

func loadInventory() -> Inventory? {
    guard let data = FileManager.default.contents(atPath: INVENTORY),
          let inv = try? sharedDecoder.decode(Inventory.self, from: data) else { return nil }
    return inv
}

private var iconCache: [String: NSImage] = [:]

func appIcon(_ path: String, size: CGFloat = 18) -> NSImage? {
    let cacheKey = "\(path)|\(Int(size * 10))"
    if let cached = iconCache[cacheKey] { return cached }
    guard FileManager.default.fileExists(atPath: path) else { return nil }
    // 非 App 路径（存进仓库的服务图标 png/icns）：直接读图片内容，别拿「文件图标」充数
    let source: NSImage
    if path.hasSuffix(".png") || path.hasSuffix(".tiff") || path.hasSuffix(".icns") {
        guard let img = NSImage(contentsOfFile: path) else { return nil }
        source = img
    } else {
        source = NSWorkspace.shared.icon(forFile: path)
    }
    let points = NSSize(width: size, height: size)
    // 必须画成真实位图：延迟绘制的 NSImage 菜单项可能拿不到像素，图标就不显示
    guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size * 2),
                                     pixelsHigh: Int(size * 2), bitsPerSample: 8,
                                     samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                     colorSpaceName: .deviceRGB, bytesPerRow: 0,
                                     bitsPerPixel: 0) else { return nil }
    rep.size = points
    NSGraphicsContext.saveGraphicsState()
    if let ctx = NSGraphicsContext(bitmapImageRep: rep) {
        NSGraphicsContext.current = ctx
        ctx.imageInterpolation = .high
        // 各家图标自带约 7% 透明留白；放大 16% 裁掉，让可见图形统一填满同一尺寸
        let scale: CGFloat = 1.16
        let draw = NSRect(x: points.width * (1 - scale) / 2,
                          y: points.height * (1 - scale) / 2,
                          width: points.width * scale, height: points.height * scale)
        NSBezierPath(rect: NSRect(origin: .zero, size: points)).addClip()
        source.draw(in: draw)
    }
    NSGraphicsContext.restoreGraphicsState()
    let image = NSImage(size: points)
    image.addRepresentation(rep)
    iconCache[cacheKey] = image
    return image
}

private var ledgerCacheKey: (mtime: Date, size: UInt64)?
private var ledgerCacheValue: [LedgerLine] = []

func loadLedger() -> [LedgerLine] {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: LEDGER),
          let mtime = attrs[.modificationDate] as? Date,
          let size = attrs[.size] as? UInt64 else {
        ledgerCacheKey = nil
        ledgerCacheValue = []
        return []
    }
    if let key = ledgerCacheKey, key.mtime == mtime, key.size == size {
        return ledgerCacheValue
    }
    guard let text = try? String(contentsOfFile: LEDGER, encoding: .utf8) else { return [] }
    let parsed = text.split(separator: "\n").compactMap {
        try? sharedDecoder.decode(LedgerLine.self, from: Data($0.utf8))
    }
    ledgerCacheKey = (mtime, size)
    ledgerCacheValue = parsed
    return parsed
}

func stateWord(_ state: String) -> String {
    switch state {
    case "claimed": return "刚领到"
    case "already": return "已领过"
    case "none": return "没可领"
    // idle = 今天本来就没活干（StepCode 活动批次等下一批），不是异常
    case "idle": return "没可领"
    default: return "失败"
    }
}

/// 菜单栏标题、主菜单一句话结论、子菜单里的明细。App 和 --dump 都走这里。
func compose(snapshot: Status?, running: Bool, ledger: [LedgerLine],
             campaigns: [Campaign], apps: [InvApp] = [],
             freeModels: [FreeModel] = []) -> (String, String, String, [String]) {
    var title = " 没记录"
    var lines = ["", ""]   // [0] 结论、[1] 到期；消耗行按家动态追加
    let now = Date()
    let today = dayFormat.string(from: now)

    // 第一行：今天跑没跑、各家结果
    if let s = snapshot {
        // idle（StepCode 活动批次等下一批）既不算领到，也不算失败，单独从分母里摘出去
        let idle = s.items.filter { $0.state == "idle" }.count
        let counted = s.items.count - idle
        let done = s.items.filter { $0.state == "claimed" || $0.state == "already" }.count
        let bad = s.items.filter { $0.state == "error" || $0.state == "none" }
        // 菜单栏只留数字（2026-11-08 使用者说不要显示「有异常」三个字）；有没有问题看菜单里第一行
        title = running ? " 正在领…" : " \(done)/\(counted)"
        let verdict = s.items.map { "\($0.name) \(stateWord($0.state))" }.joined(separator: "、")
        lines[0] = (s.date == today ? "今天 \(s.ran_at) 跑过：" : "最近一次 \(s.date) \(s.ran_at)：")
            + verdict
            + (bad.isEmpty ? "" : "｜" + bad.map { "\($0.name)：\($0.detail)" }.joined(separator: "；"))
    } else {
        lines[0] = "还没跑过一次领积分"
    }

    // 第二行：按软件分别列最早到期。和到期看板、行小字共用 upcomingExpiries() 这一个入口，
    // 免得三处各算一套、Qoder 账号标签对不上（2026-11-29 修）
    let grants: [(String, Date, Int)] = upcomingExpiries(ledger, now: now).map {
        ($0.service, $0.when, $0.amount)
    }
    if grants.isEmpty {
        lines[1] = "到期：台账里还没有未过期的领取记录"
    } else {
        var groups: [String: [(Date, Int)]] = [:]
        for (svc, when, amount) in grants { groups[svc, default: []].append((when, amount)) }
        // 每家一行：合成一行会被菜单宽度截断，拆开也更易扫读
        var expiryLines: [(Date, String)] = []
        for (svc, items) in groups {
            let soon = items.map { $0.0 }.min()!
            let whenText = expiryWhenText(soon, now: now)
            let total = items.reduce(0) { $0 + $1.1 }
            // 最早这一笔自己的分数写在日期后面：只写日期会让人以为整家都是那天到期
            let soonAmount = items.first(where: { $0.0 == soon })?.1 ?? 0
            expiryLines.append((soon, "\(serviceDisplayName(svc, apps: apps)) 最早 \(expiryDayFormat.string(from: soon)) \(soonAmount) 分到期"
                + "（\(whenText)，共 \(items.count) 笔 \(total) 分）"))
        }
        let joined = expiryLines.sorted { $0.0 < $1.0 }.map { $0.1 }
        lines[1] = "到期：" + joined[0]
        lines.append(contentsOf: joined.dropFirst())
        // 逐笔到期：按到期日排好，直接告诉使用者「先花哪一笔」，不再把后面的笔数
        // 压成「N 笔 X 分」——台账里 53 笔的明细本来就都在，只是以前没接出来。
        let soonGrants = grants.sorted { $0.1 < $1.1 }.prefix(6)
        if !soonGrants.isEmpty {
            lines.append("逐笔到期（先花靠前的）：")
            for (svc, when, amount) in soonGrants {
                let whenText = expiryWhenText(when, now: now)
                lines.append("  \(expiryDayFormat.string(from: when)) \(serviceDisplayName(svc, apps: apps)) \(amount) 分 · \(whenText)")
            }
        }
    }

    // 第三段：消耗速度。每家用"当天最后一次余额快照"算近 7 天日均，再看余额够用几天。
    // Qoder 按账号分别列出；非 used 快照的家把区间内 grant+bonus 入账算进来，避免每日签到掩盖真实消耗。
    var inflowsBySvcDay: [String: [String: Double]] = [:]
    for line in ledger {
        guard line.type == "grant" || line.type == "bonus",
              (line.unit ?? "分") == "分",
              let svc = line.service else { continue }
        let day: String
        if let d = line.date, !d.isEmpty {
            day = String(d.prefix(10))
        } else if let c = line.claimed_at, let when = parseStamp(c) {
            day = dayFormat.string(from: when)
        } else {
            continue
        }
        let amt = Double(line.amount ?? 0)
        inflowsBySvcDay[svc, default: [:]][day, default: 0] += amt
        if svc == "Qoder", let acct = line.account, !acct.isEmpty {
            inflowsBySvcDay["Qoder|\(acct)", default: [:]][day, default: 0] += amt
        }
        if MULTI_ACCOUNT_SERVICES.contains(svc) {
            // 多账号：带 account 的行算那个账号的，老行（没 account）算主账号的
            inflowsBySvcDay["\(svc)|\(line.account ?? "")", default: [:]][day, default: 0] += amt
        }
    }

    func snapshotGroups(_ svc: String) -> [(display: String, inflowKey: String, snaps: [(date: String, remaining: Double, used: Double?)])] {
        let rows = ledger.filter { $0.type == "balance" && $0.service == svc }
        guard !rows.isEmpty else { return [] }
        // 只跟同口径的快照比：Qoder 2026-11-13 起把套餐算进来（combined=true），别和之前的加油包口径混着算
        let sameGauge = rows.contains { $0.combined == true }
        let filtered = sameGauge ? rows.filter { $0.combined == true } : rows
        if svc == "Qoder" {
            // Qoder 按账号分组（优先 account=uid8，其次 account_name），各账号分别列出消耗行
            var grouped: [String: (uid: String?, name: String?, byDate: [String: (Double, Double?)])] = [:]
            var order: [String] = []
            for row in filtered {
                let uid = (row.account?.isEmpty == false) ? row.account : nil
                let aname = (row.account_name?.isEmpty == false) ? row.account_name : nil
                guard uid != nil || aname != nil else { continue }
                let gKey = uid ?? aname!
                if grouped[gKey] == nil {
                    grouped[gKey] = (uid, aname, [:])
                    order.append(gKey)
                }
                if let d = row.date {
                    if let add = row.add_on, let rem = add.remaining {
                        grouped[gKey]?.byDate[d] = (Double(rem), add.used.map(Double.init))
                    } else if let c = row.credits {
                        grouped[gKey]?.byDate[d] = (c, nil)
                    }
                }
            }
            if !order.isEmpty {
                return order.compactMap { gKey -> (String, String, [(String, Double, Double?)])? in
                    guard let g = grouped[gKey], !g.byDate.isEmpty else { return nil }
                    let display: String
                    if let uid = g.uid {
                        display = serviceDisplayName("Qoder(\(uid))", apps: apps)
                    } else if let aname = g.name,
                              let matched = apps.first(where: { appFamily($0.key).0 == "qoder" && $0.name.contains(aname) }) {
                        display = matched.name
                    } else {
                        display = "Qoder（\(g.name ?? gKey)）"
                    }
                    let snaps = g.byDate.keys.sorted().map { ($0, g.byDate[$0]!.0, g.byDate[$0]!.1) }
                    return (display, g.uid.map { "Qoder|\($0)" } ?? "Qoder", snaps)
                }
            }
        }
        if MULTI_ACCOUNT_SERVICES.contains(svc) {
            // 多账号：按 account 分组各列一行；老行没 account 算主账号（家族本体那行）
            var grouped: [String: [String: (Double, Double?)]] = [:]
            var order: [String] = []
            for row in filtered {
                let acct = row.account ?? ""
                if grouped[acct] == nil { grouped[acct] = [:]; order.append(acct) }
                if let d = row.date, let c = row.credits {
                    grouped[acct]?[d] = (c, nil)
                }
            }
            let base = svc.lowercased()
            return order.compactMap { acct -> (String, String, [(String, Double, Double?)])? in
                guard let byDate = grouped[acct], !byDate.isEmpty else { return nil }
                let key = acct.isEmpty ? base : base + "-" + acct
                let display = apps.first(where: { $0.key == key })?.name ?? serviceDisplayName(svc, apps: apps)
                let snaps = byDate.keys.sorted().map { ($0, byDate[$0]!.0, byDate[$0]!.1) }
                return (display, "\(svc)|\(acct)", snaps)
            }
        }
        var byDate: [String: (Double, Double?)] = [:]
        for row in filtered {
            if let d = row.date {
                if let add = row.add_on, let rem = add.remaining {
                    byDate[d] = (Double(rem), add.used.map(Double.init))   // 后一条覆盖前一条 = 取当天最后一次
                } else if let c = row.credits {
                    byDate[d] = (c, nil)
                }
            }
        }
        let snaps = byDate.keys.sorted().map { ($0, byDate[$0]!.0, byDate[$0]!.1) }
        return snaps.isEmpty ? [] : [(serviceDisplayName(svc, apps: apps), svc, snaps)]
    }

    var burnLines: [String] = []
    for svc in ["Qoder", "Trae", "MiniMax", "CodeBuddy", "AutoClaw", "CodeArts", "Doubao", "Marvis", "Raccoon", "StepCode", "ModelScope", "LobsterAI", "DuMate", "CatPaw"] {
        // 单位按这家自己的来：Marvis 是 token、DeepSeek 是元，写死「分」会误导
        let unit = unitForService(svc, apps: apps)
        for group in snapshotGroups(svc) {
            let snaps = group.snaps
            guard let last = snaps.last else { continue }
            let display = group.display
            var label = "今天"
            if last.date != today {
                let parts = last.date.split(separator: "-")
                if parts.count == 3, let m = Int(parts[1]), let d = Int(parts[2]) {
                    label = "最近一次（\(m)月\(d)日）"
                } else {
                    label = "最近一次（\(last.date)）"
                }
            }
            var text: String
            if let used = last.used {
                // used 是累计用量，不是"今天"的：写清楚，别把累计数当今日消耗
                text = "\(display) 消耗：累计已用 \(amountWithUnit(used, unit))，剩 \(amountWithUnit(last.remaining, unit))"
            } else {
                text = "\(display) 消耗：\(label)剩 \(amountWithUnit(last.remaining, unit))"
            }
            if snaps.count >= 2, let b = dayFormat.date(from: last.date) {
                // 优先取近 7 天窗口内最早一条快照，避免用几十天前的旧习惯稀释近期日均
                let cutoff = Calendar.current.date(byAdding: .day, value: -7, to: b) ?? b
                let recent = snaps.filter {
                    guard let d = dayFormat.date(from: $0.date) else { return false }
                    return d >= cutoff
                }
                let first = recent.count >= 2 ? recent.first! : snaps[snaps.count - 2]
                if let a = dayFormat.date(from: first.date) {
                    let span = max(1, Calendar.current.dateComponents([.day], from: a, to: b).day ?? 1)
                    let burned: Double
                    if let lastUsed = last.used, let firstUsed = first.used, lastUsed >= firstUsed {
                        burned = (lastUsed - firstUsed) / Double(span)
                    } else {
                        // 只有剩余数：把区间内 (first.date, last.date] 的入账（grant+bonus）加回来算真实消耗
                        let inflows = (inflowsBySvcDay[group.inflowKey] ?? [:]).reduce(0.0) { acc, kv in
                            (kv.key > first.date && kv.key <= last.date) ? acc + kv.value : acc
                        }
                        burned = (first.remaining + inflows - last.remaining) / Double(span)
                    }
                    if burned > 0 {
                        text = "\(display) 消耗：近 \(span) 天日均 \(amountWithUnit(burned, unit))，剩 \(amountWithUnit(last.remaining, unit)) 大约够用 \(Int(last.remaining / burned)) 天"
                    }
                }
            }
            burnLines.append(text)
        }
    }
    if burnLines.isEmpty { burnLines = ["还没有用量快照"] }
    lines += burnLines

    // 新活动：菜单栏标题打个星号提醒，条数交给「活动」菜单的数字徽标，别在正文里再写一遍
    let fresh = freshCampaigns(campaigns, now: now)
    if !fresh.isEmpty { title += " ★" }

    // 菜单头两行：结论 + 补充
    var head: String
    var sub: String
    if running {
        head = "正在领取…"
        sub = ""
    } else if let s = snapshot {
        let bad = s.items.filter { $0.state == "error" || $0.state == "none" }
        if s.date != today {
            head = "今天还没跑"
            sub = "最近一次 \(s.date) \(s.ran_at)"
        } else if !bad.isEmpty {
            head = "今天有异常"
            sub = bad.map { "\($0.name)：\($0.detail)" }.joined(separator: "；")
        } else {
            head = "今天 \(s.ran_at) 已领齐"
            // 下面「额度」里已经有 Qoder 的余额和到期，结论行不再重复一遍
            sub = ""
        }
    } else {
        head = "还没有记录"
        sub = "点一次「立即领一次」"
    }

    // 3 天内真正会过期作废且还有余额（排除每日/周期重置项）：单独一行，并让图标出现提醒；
    // 免费模型活动快到期也走同一行，否则要主动开菜单才看得到
    let expiring = apps.filter { isExpiringSoon($0) }
    var soonNames = expiring.map { app -> String in
        let days = app.expires_days ?? 0
        let when = now.addingTimeInterval(days * 86400)
        if Calendar.current.isDate(when, inSameDayAs: now) {
            return "\(app.name) 今天到期"
        }
        let calDays = max(1, daysUntil(when, from: now))
        return "\(app.name) \(calDays) 天后"
    }
    soonNames += freeModels.compactMap { model in
        guard let days = modelDaysLeft(model, now: now), days <= 3 else { return nil }
        return "\(model.name) 免费剩 \(days) 天"
    }
    if !soonNames.isEmpty {
        lines.append("快到期：" + soonNames.joined(separator: "、"))
    }
    return (title, head, sub, lines)
}

/// 只有在"今天该领的没领到"时才占菜单栏，其余时间不显示，省位子。
func shouldShow(_ snapshot: Status?, now: Date) -> Bool {
    guard let s = snapshot else { return false }
    if s.date != dayFormat.string(from: now) {
        // 结论不是今天的：过了早上 10 点（新一轮已开）还没拿到今天的结论，就算异常
        return Calendar.current.component(.hour, from: now) >= 10
    }
    return s.items.contains { $0.state == "error" || $0.state == "none" }}

/// 今天全部领齐、没有失败项：菜单栏不占「杯子 + 4/4」，只留一个勾
func allClaimed(_ snapshot: Status?, running: Bool, now: Date) -> Bool {
    guard !running, let s = snapshot,
          s.date == dayFormat.string(from: now), !s.items.isEmpty else { return false }
    return s.items.allSatisfy { $0.state == "claimed" || $0.state == "already" || $0.state == "idle" }
}

/// 藏起来之后使用者还能双击 /Applications 里的 App 把它叫出来一会儿，不然连"立即领一次"都点不到
func requestReveal() {
    try? Data("\(Int(Date().timeIntervalSince1970))".utf8).write(to: URL(fileURLWithPath: REVEAL))
}

func revealRequested(now: Date) -> Bool {
    guard let text = try? String(contentsOfFile: REVEAL, encoding: .utf8),
          let stamp = TimeInterval(text.trimmingCharacters(in: .whitespacesAndNewlines)) else { return false }
    return now.timeIntervalSince1970 - stamp < REVEAL_WINDOW
}

func menuBarVisible(snapshot: Status?, now: Date, hasCampaign: Bool,
                    hasExpiring: Bool = false) -> Bool {
    shouldShow(snapshot, now: now) || revealRequested(now: now) || hasCampaign || hasExpiring
}

// 为什么：带小数的额度（如 581.68）需保留两位小数而不是四舍五入成整数，与 Magpie 卡片保持同一精度
/// 数值统一给准确数；只有过亿/过百万才用「万/亿」缩写（MiniMax 12313 曾被压成「1 万」，使用者提出来了）。
/// 有小数就保留两位（581.68 不写成 582），整数才用 %.0f。
func fmtAmount(_ n: Double) -> String {
    if n >= 100_000_000 { return String(format: "%.2f 亿", n / 100_000_000) }
    if n >= 1_000_000 { return String(format: "%.0f 万", n / 10_000) }
    if abs(n - n.rounded()) < 0.005 { return String(format: "%.0f", n) }
    return String(format: "%.2f", n)
}

/// 菜单栅格：自定义行要和系统菜单项（图标列≈18、标题列≈42）共用一套竖线，否则混排会错位
// 这两根竖线是照系统菜单项实测的（macOS 27）：带图标的菜单项图标墨迹起于 16.5pt、标题墨迹起于 36pt。
// 以前写 18 / 42（旧版 macOS 的图标列 + 标题列），自绘行因此比系统行整体右移，图标尤其明显。
let GRID_ICON_X: CGFloat = 16
let GRID_TEXT_X: CGFloat = 36
let GRID_RIGHT: CGFloat = 16
/// 自绘行里 SF Symbol 的帧起点。系统菜单项（详情/关于）的图标墨迹实测起于 16pt，
/// 而 12pt 的符号在自己 16×16 的帧里还有约 1pt 内缩，所以帧要落在 15 才和系统对齐（2026-11-25 量的）。
let ICON_INK_X: CGFloat = 15
let MENU_MIN_W: CGFloat = 340
let MENU_MAX_W: CGFloat = 470

/// 名称列宽：按这一轮要显示的行里最长的名字量（下限 148）。写死 148 会把导入账号的长名字截断
var NAME_COL_W: CGFloat = 148

func nameColWidth(_ apps: [InvApp]) -> CGFloat {
    let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 13, weight: .medium)]
    return apps.reduce(148) { max($0, ($1.name as NSString).size(withAttributes: attrs).width + 8) }
}

/// 菜单「活动」里要列的条目：同一活动被两张页抓到只留一条，已结束的不列，新的在前
func campaignItems(_ campaigns: [Campaign]) -> [Campaign] {
    var seen = Set<String>()
    return campaigns.reversed().filter { c in
        guard !c.text.contains("已结束") else { return false }
        return seen.insert(c.text).inserted
    }
}

/// 这条活动是不是 24 小时内新抓到的（和菜单栏弹提醒用同一套判据）
func campaignIsFresh(_ c: Campaign, now: Date) -> Bool {
    guard let t = minuteFormat.date(from: c.found_at) else { return false }
    return now.timeIntervalSince(t) < 86400
}

/// 折叠区（已失效 / 读不到）的固定排序；主区只把 Qoder 置顶，其余按剩余积分从少到多。
let APP_PRIORITY = ["qoder", "minimax", "codebuddy", "autoclaw", "codearts", "marvis", "raccoon", "stepcode", "msmoli", "lobsterai", "dumate", "catpaw", "kimi",
                    "zcode", "deepseek", "trae", "doubao", "opencode"]

/// 一家可能有几行，用「家族-后缀」当 key：zcode-0 / zcode-1、qoder-<账号尾号>、qoder-hint，
/// 以及多账号的 codebuddy-<账号> / lobsterai-<账号> / raccoon-<账号> / dumate-<账号> / catpaw-<账号>。
/// 返回 (家族, 家族内序号)，非数字后缀排在家族末尾（9），家族本体是 -1。
func appFamily(_ key: String) -> (String, Int) {
    for base in ["zcode", "qoder", "trae", "codebuddy", "lobsterai", "raccoon", "dumate", "catpaw"] {
        if key == base { return (base, -1) }
        if key.hasPrefix(base + "-") {
            return (base, Int(key.dropFirst(base.count + 1)) ?? 9)
        }
    }
    return (key, -1)
}

/// 一家多个账号的家：盘查行 key 是「家族-账号」，今日实领和消耗行按账号各算各的。
let MULTI_ACCOUNT_SERVICES: Set<String> = ["LobsterAI", "CodeBuddy", "Raccoon", "Trae", "DuMate", "CatPaw"]

/// 盘查里可能一家几个账号分多行的家族（家族本体 key）：有两行以上就收进一个子菜单。
let GROUPED_FAMILIES: Set<String> = ["qoder", "trae", "codebuddy", "lobsterai", "raccoon", "dumate", "catpaw"]

/// 主区座次（方案 A，2026-12-16 定稿）：多账号家在前，单账号家按这个顺序排；
/// 没点名的家按剩余从少到多跟在后面。
let MENU_SEATS: [String] = ["qoder", "trae", "codebuddy", "raccoon", "lobsterai", "dumate", "catpaw",
                            "minimax", "autoclaw", "doubao", "msmoli", "kimi", "codearts"]

/// 家族父行的显示名：取该家第一行的名字，去掉「（账号）」后缀。
func familyName(_ base: String, apps: [InvApp]) -> String {
    if let a = apps.first(where: { appFamily($0.key).0 == base }) {
        if let r = a.name.firstIndex(of: "（") {
            return String(a.name[..<r])
        }
        return a.name
    }
    return base
}

/// 台账里的 service 名是历史键，改了就切断趋势，所以只在显示时映射成现在的 App 名。
/// CodeBuddy CN 2026-11-25 已卸载，签到改由 WorkBuddy 提供（同一账号同一套分）。
/// Qoder 的账号标签是 uid8（和盘查行 key 对齐），显示时换回账号名（nick… 2775）。
func serviceDisplayName(_ svc: String, apps: [InvApp] = []) -> String {
    if svc.hasPrefix("Qoder("), svc.hasSuffix(")") {
        let uid = String(svc.dropFirst("Qoder(".count).dropLast())
        if let row = apps.first(where: { $0.uid8 == uid }) { return row.name }
        return "Qoder(\(uid))"
    }
    switch svc {
    case "CodeBuddy": return "WorkBuddy"
    case "Doubao": return "豆包工作"
    case "Raccoon": return "商汤小浣熊"
    case "ModelScope": return "魔搭社区"
    case "DuMate": return "百度搭子"
    case "CatPaw": return "妙手"
    default: return svc    }
}

/// 台账服务名 → 那一行自己的单位（Marvis 是 token、DeepSeek 是元、其余多为分）。
/// 找不到就退回「分」——消耗行至少不会写出空单位。
func unitForService(_ svc: String, apps: [InvApp]) -> String {
    let key = LEDGER_SERVICE_KEY[svc] ?? svc.lowercased()
    if let a = apps.first(where: { $0.key == key || $0.key.hasPrefix(key + "-") }),
       let u = a.unit, !u.isEmpty, u != "%" {
        return u
    }
    return "分"
}

/// 数值 + 单位：中文单位贴着写（25分、464积分），英文单位留一个空格（1000万 token）。
func amountWithUnit(_ n: Double, _ unit: String) -> String {
    let s = fmtAmount(n)
    let cjk = unit.unicodeScalars.allSatisfy { $0.value > 0x2E80 }
    return cjk ? "\(s)\(unit)" : "\(s) \(unit)"
}

/// 每家今天实际领到的积分：只认台账里单位是分的 grant / bonus，按本机日期归天。
/// Qoder 导入账号各看各的；今天没领或没有领取通道的家明确显示 0，不拿累计数冒充。
/// 今日实领的单位：StepCode 领的是活动额度 credits、魔搭是魔粒，其余家都是「分」。
let CLAIMED_UNIT: [String: String] = ["stepcode": "credits", "msmoli": "魔粒"]

func withTodayClaimed(_ apps: [InvApp], ledger: [LedgerLine], now: Date) -> [InvApp] {
    let today = dayFormat.string(from: now)
    var totals: [String: Double] = [:]   // "service\x00unit" -> 今日合计
    var qoderAccounts: [String: Double] = [:]
    var multiAccounts: [String: Double] = [:]   // "service\x00account" -> 今日合计（多账号家）
    for line in ledger {
        guard line.type == "grant" || line.type == "bonus", let service = line.service else { continue }
        let unit = line.unit ?? "分"
        // StepCode 的活动额度按 credits 记、魔搭按魔粒记，其余家领到的都是「分」
        guard unit == "分" || unit == "credits" || unit == "魔粒" else { continue }
        let day: String
        if let date = line.date, !date.isEmpty {
            day = String(date.prefix(10))
        } else if let claimed = line.claimed_at, let when = parseStamp(claimed) {
            day = dayFormat.string(from: when)
        } else {
            continue
        }
        guard day == today else { continue }
        let amount = Double(line.amount ?? 0)
        totals[service + "\u{0}" + unit, default: 0] += amount
        if service == "Qoder", let account = line.account, !account.isEmpty {
            qoderAccounts[account, default: 0] += amount
        }
        if MULTI_ACCOUNT_SERVICES.contains(service) {
            // 多账号：带 account 的行算那个账号的，老行（没 account）算主账号的
            multiAccounts[service + "\u{0}" + (line.account ?? ""), default: 0] += amount
        }
    }
    let serviceNames = ["qoder": "Qoder", "trae": "Trae",
                        "minimax": "MiniMax", "codebuddy": "CodeBuddy",
                        "autoclaw": "AutoClaw", "codearts": "CodeArts", "doubao": "Doubao",
                        "marvis": "Marvis", "raccoon": "Raccoon", "stepcode": "StepCode",
                        "msmoli": "ModelScope", "lobsterai": "LobsterAI", "dumate": "DuMate",
                        "catpaw": "CatPaw"]
    return apps.map { app in
        var row = app
        let family = appFamily(app.key).0
        let unit = CLAIMED_UNIT[family] ?? "分"
        if family == "qoder", let uid8 = app.uid8, !uid8.isEmpty {
            row.today_claimed = qoderAccounts[uid8] ?? 0
            row.today_claimed_unit = "分"
        } else if let service = serviceNames[family] {
            if MULTI_ACCOUNT_SERVICES.contains(service) {
                // 多账号：家族本体那行拿没带 account 的老行，带后缀的行拿自己那本账
                let acct = app.key == family ? "" : String(app.key.dropFirst(family.count + 1))
                row.today_claimed = multiAccounts[service + "\u{0}" + acct] ?? 0
            } else {
                row.today_claimed = totals[service + "\u{0}" + unit] ?? 0
            }
            row.today_claimed_unit = unit
        } else {
            row.today_claimed = 0
            row.today_claimed_unit = "分"
        }
        return row
    }
}

func appPriority(_ app: InvApp) -> Int {
    let (base, n) = appFamily(app.key)
    guard let i = APP_PRIORITY.firstIndex(of: base) else { return APP_PRIORITY.count * 10 }
    return i * 10 + (n < 0 ? 0 : min(n + 1, 9))
}

/// 同一家多行（几个 Qoder 账号）优先级会并列，按 key 收尾保证每次顺序一样
func appSortLess(_ a: InvApp, _ b: InvApp) -> Bool {
    let (pa, pb) = (appPriority(a), appPriority(b))
    return pa == pb ? a.key < b.key : pa < pb
}

func appIsDead(_ app: InvApp) -> Bool {
    // 过期、用完、上次读数、读不到、实际用不了：都折进「已失效 / 读不到」，主区只留还能用的行
    let expired = (app.expires_days ?? 0) < 0
    let usedUp = app.remaining.map { $0 <= 0 } ?? false
    let unreadable = app.total == nil && app.remaining == nil
    return expired || usedUp || unreadable || app.stale == true || app.usable == false
}

/// Qoder 是主对象：主区始终留一行（桌面端正在用的账号优先，没有就用第一个有数字的账号）。
/// 其余用完/失效的账号照常折叠——2026-11-23 使用者问「额度已经用完的为什么没有收起来」。
func qoderPrimary(_ apps: [InvApp]) -> String? {
    let rows = apps.filter { appFamily($0.key).0 == "qoder" && $0.key != "qoder-hint" }
    if let using = rows.first(where: {
        ($0.expires ?? "").hasPrefix("桌面端在用") && $0.remaining != nil
    }) { return using.key }
    return rows.first(where: { $0.remaining != nil })?.key
}

/// ZCode 当前在用的那一行：采集器按「最近一个任务用的模型」给那行标了 current。
/// 菜单栏选行、低额度通知都走这个入口，判据不会两处漂移。
/// 读不到（ZCode 没跑过 / 当前模型不在套餐里）返回 nil，调用方自己回退。
func zcodePrimary(_ apps: [InvApp]) -> String? {
    apps.first(where: {
        appFamily($0.key).0 == "zcode" && $0.current == true && $0.remaining != nil
    })?.key
}

/// 一行的剩余比例：有周期总量（或接口直接给 %）才算得出；
/// 没有可信总量的返回 nil（如 Magpie 不可用时的 MiniMax），那种显示「N 分」，不编百分比。
func quotaRatio(_ app: InvApp) -> Double? {
    if app.unit == "%" { return max(0, min((app.remaining ?? 0) / 100, 1)) }
    let total = app.basis ?? app.total ?? 0
    guard total > 0, let remaining = app.remaining else { return nil }
    return max(0, min(remaining / total, 1))
}

func quotaPercent(_ app: InvApp) -> Int? {
    quotaRatio(app).map { Int(($0 * 100).rounded()) }
}

// 为什么：不足 1% 显示 <1% 防误判用光；10% 以下保留一位小数（如 3.5% 不写成 4%）避免低额度时精度跳变
/// 正数但不足 1% 时显示「<1%」，不要四舍五入成 0%——0% 会让使用者误以为已经用光。
/// 10% 以下保留一位小数（3.5% 不写成 4%，和 Magpie 卡片一致），10% 以上取整省宽度。
func quotaPercentText(_ ratio: Double) -> String {
    let pct = max(0, min(ratio, 1)) * 100
    if pct > 0, pct < 1 { return "<1%" }
    if pct < 10, abs(pct - pct.rounded()) >= 0.05 { return String(format: "%.1f%%", pct) }
    return String(format: "%.0f%%", pct)
}

/// 只有最近 120 秒内确实出现余额下降，才算“正在消耗”。
func isBurning(_ app: InvApp, now: Date = Date()) -> Bool {
    guard let ratio = app.burn_ratio, ratio > 0,
          let at = app.burn_at, let seen = parseStamp(at) else { return false }
    return now.timeIntervalSince(seen) <= 120
}

/// 消耗越快，名字闪烁周期越短：最慢 2.4 秒一轮，最快 0.3 秒一轮。
func blinkPeriod(for ratio: Double) -> TimeInterval {
    max(0.3, min(2.4, 2.4 / (1 + min(max(ratio, 0), 1) * 8)))
}

/// 闪烁相位挂全局时钟：行每 15/60 秒被整行重建，实例 timer 会相位归零，
/// 视觉上就"不动"。以时间戳起点 + 周期取模，任何时刻渲染都能摆到正确相位。
func blinkPhase(burnAt: Date, ratio: Double, now: Date) -> Bool {
    let period = blinkPeriod(for: ratio)
    let elapsed = max(0, now.timeIntervalSince(burnAt))
    return elapsed.truncatingRemainder(dividingBy: period) < period / 2
}

/// 前台是某一家时，状态项该看盘查里的哪几行。
/// refresh() 和 --dump 共用这一个入口，两边的选行判据不会漂移。
func statusRows(key: String, apps: [InvApp]) -> [InvApp] {
    let all = apps.filter { $0.key == key || $0.key.hasPrefix(key + "-") }
    if key == "qoder" {
        // 桌面端在用的导入账号优先，没有就退回导入账号里第一个有数字的行。
        // QoderWake 卸载后不再生成「qoder」占位行，只认它会导致前台 Qoder 余额显示成「 —」。
        let rows = all.filter { $0.key == (qoderPrimary(apps) ?? "qoder") }
        return rows.isEmpty ? all.filter { $0.key == "qoder" } : rows
    }
    if key == "zcode" {
        // 双模型只显示「当前在用」的那个（2026-11-26 使用者切到 5.3-Flash 后，
        // 菜单栏还显示 5.4 的 0%）。采集器按最近任务用的模型标了 current；
        // 读不到就留着全部行，由 quotaTitle 按「更紧张的那个」回退。
        if let primary = zcodePrimary(apps) {
            return all.filter { $0.key == primary }
        }
    }
    return all
}

/// 前台是某一家时，状态项上显示的文字。refresh() 和 --dump 共用这一个入口，
/// 所以 --dump 报的数字就是菜单栏上真实显示的那个（2026-11-25 修过一次 --dump 说谎）。
/// 返回 nil = 这家现在没有可显示的数字，调用方显示「 —」。
func quotaTitle(rows: [InvApp]) -> String? {
    guard !rows.isEmpty else { return nil }
    // 额度只能交给系统文字（button.title）：自绘拿不到菜单栏真实颜色。
    // 本机实测系统外观偏好是浅色（AppleInterfaceStyle 未设）但菜单栏是黑色
    // （macOS 27 的菜单栏自动样式跟壁纸走），而 UIDesignRequiresCompatibility 下
    // effectiveAppearance 被固定成浅色——两条路都读不到真实底色，
    // 自绘图必然把黑字画到黑底上（2026-11-13、11-25 两次报障）。
    let ratios = rows.compactMap { quotaRatio($0) }
    if ratios.count == rows.count {
        // 多行只留一个数字省横向空间：取最紧张的那个；菜单「额度」区里每行仍各占一行
        return " \(quotaPercentText(ratios.min() ?? 0))"
    }
    if let remaining = rows.first?.remaining {
        return " \(fmtAmount(remaining))\(rows.first?.unit ?? "")"
    }
    return nil
}

/// 主区 / 折叠区分行的唯一入口：rebuildMenu、--render-rows 都走这里，判据不会两处漂移
func splitApps(_ apps: [InvApp]) -> (active: [InvApp], dead: [InvApp]) {
    let sorted = apps.sorted(by: appSortLess)
    // 折叠口径（2026-11-26 使用者明确）：额度用完 / 过期 / 读不到的行一律收进
    // 「已失效 / 读不到」，主区只留还能用的行。
    // Qoder 桌面端在用的账号：**读不到**时保留（身份标识），但**真的用完**（剩余 <= 0）
    // 照常折叠（2026-12-01 使用者要求：0/2000 了就别占着主区）；菜单栏仍会显示它。
    // ZCode「当前在用」的模型用光了同样照常折叠。
    let keep = qoderPrimary(apps)
    var active: [InvApp] = [], dead: [InvApp] = []
    // 环境变量 XUPEI_HIDE_1PCT=1 可强制打开（--render-rows 等一次性进程测试用，
    // 那种进程读不到 defaults write 刚写的值）
    let hideTiny = ProcessInfo.processInfo.environment["XUPEI_HIDE_1PCT"] == "1"
        || UserDefaults.standard.bool(forKey: "hideOnePercent")
    for a in sorted {
        let exhausted = a.remaining.map { $0 <= 0 } ?? false
        if appIsDead(a) && !(a.key == keep && !exhausted) {
            dead.append(a)
        } else if hideTiny, a.key != keep, let ratio = quotaRatio(a), ratio > 0, ratio <= 0.01 {
            // 开关打开：剩余 ≤1% 的行收进「已失效 / 读不到」，主区只留真正还能用的；
            // 正好 0% 本来就走 appIsDead，这里管的是「还剩一点点」那批
            dead.append(a)
        } else {
            active.append(a)
        }
    }
    // 主区座次固定成方案 A（2026-12-16 使用者要求「跟方案 A 一模一样」，不再按剩余从少到多）：
    // 多账号家在前（Qoder → Trae → WorkBuddy → 小浣熊 → LobsterAI），
    // 单账号家按 MiniMax → AutoClaw → 豆包 → 魔搭 → Kimi → CodeArts；
    // 没点名的家按剩余从少到多跟在后面，失效区照旧沉底。
    var ordered: [InvApp] = []
    var seated: Set<String> = []
    for seat in MENU_SEATS {
        let rows = active.filter { appFamily($0.key).0 == seat }
        if rows.isEmpty { continue }
        ordered.append(contentsOf: rows)
        seated.formUnion(rows.map { $0.key })
    }
    let rest = active.filter { !seated.contains($0.key) }.sorted {
        let ra = $0.remaining ?? Double.greatestFiniteMagnitude
        let rb = $1.remaining ?? Double.greatestFiniteMagnitude
        return ra == rb ? $0.key < $1.key : ra < rb
    }
    active = ordered + rest
    // 主对象置顶：Qoder 桌面端正在用的那一行排在家族最前，别让另一账号抢在上面
    if let keep, let i = active.firstIndex(where: { $0.key == keep }), i > 0 {
        active.insert(active.remove(at: i), at: 0)
    }
    return (active, dead)
}

func modelIsEnded(_ model: FreeModel, now: Date) -> Bool {
    guard let end = modelEndDate(model) else { return false }
    return end <= now
}

func freeModelSummary(_ model: FreeModel, now: Date) -> String {
    if let days = modelDaysLeft(model, now: now) {
        return "\(model.name) 免费还剩 \(days) 天 · \(model.end_text ?? "")"
    }
    if model.status == "open" { return "\(model.name) 持续免费 · 未公布截止" }
    return "\(model.name) 读数不可用"
}

/// 主菜单宽度只按常驻内容量：动作项、有效额度行、折叠标题。明细挪进子菜单后不再撑宽主菜单。
func menuRowWidth(apps: [InvApp], deadCount: Int, hasDetail: Bool) -> CGFloat {
    var widest: CGFloat = 0
    let actionAttrs: [NSAttributedString.Key: Any] = [.font: NSFont.menuFont(ofSize: 0)]
    for text in ["立即领一次", "看今天的记录", "关于 续杯", "退出", "切换 Qoder 登录账号", "今日与统计"] {
        widest = max(widest, (text as NSString).size(withAttributes: actionAttrs).width + 78)
    }
    if deadCount > 0 {
        let text = "已失效 / 读不到 \(deadCount) 项"
        widest = max(widest, (text as NSString).size(withAttributes: actionAttrs).width + 78)
    }
    if hasDetail {
        widest = max(widest, ("到期与活动" as NSString).size(withAttributes: actionAttrs).width + 78)
    }
    NAME_COL_W = nameColWidth(apps)
    for app in apps {
        let valueW = AppBarRow.valueText(app).size().width
        widest = max(widest, GRID_TEXT_X + NAME_COL_W + valueW + GRID_RIGHT)
    }
    return min(max(ceil(widest), MENU_MIN_W), MENU_MAX_W)
}

/// 结论行按状态给个图标：和「关于」那类菜单项一样占住图标列，整张菜单才是同一条竖线
func headerSymbol(_ head: String) -> String {
    if head.hasPrefix("正在领取") { return "hourglass" }
    if head.hasPrefix("今天有异常") { return "exclamationmark.triangle" }
    if head.hasPrefix("今天还没跑") { return "clock" }
    if head.contains("已领齐") { return "checkmark.circle" }
    return "questionmark.circle"
}

/// 菜单头：图标 + 粗体结论 + 一行补充
final class HeaderRow: NSView {
    private var head: String
    private var sub: String
    private let textW: CGFloat
    private let subH: CGFloat
    private let headFont = NSFont.systemFont(ofSize: 13, weight: .semibold)
    private let subFont = NSFont.systemFont(ofSize: 11)

    init(head: String, sub: String, width: CGFloat) {
        self.head = head
        self.sub = sub
        self.textW = width - GRID_TEXT_X - GRID_RIGHT
        var h: CGFloat = 0
        if !sub.isEmpty {
            let rect = (sub as NSString).boundingRect(
                with: NSSize(width: self.textW, height: .greatestFiniteMagnitude),
                options: [.usesLineFragmentOrigin, .usesFontLeading],
                attributes: [.font: NSFont.systemFont(ofSize: 11)])
            h = min(ceil(rect.height), 62)   // 最多约 4 行
        }
        self.subH = h
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 30 + h))
    }
    required init?(coder: NSCoder) { fatalError() }

    /// 菜单开着时数据更新：只换文字重画，不动菜单结构（高度按第一次算好的，长文最多 4 行）
    func update(head: String, sub: String) {
        self.head = head
        self.sub = sub
        needsDisplay = true
    }

    override func draw(_ dirtyRect: NSRect) {
        let headSize = (head as NSString).size(withAttributes: [.font: headFont])
        let headY = 12 + subH
        // 12pt 的 SF Symbol 摊成 16×16，和菜单项图标列（GRID_ICON_X + 16）落在同一格
        let cfg = NSImage.SymbolConfiguration(paletteColors: [.labelColor])
            .applying(NSImage.SymbolConfiguration(pointSize: 12, weight: .regular))
        if let icon = NSImage(systemSymbolName: headerSymbol(head), accessibilityDescription: nil)?
            .withSymbolConfiguration(cfg) {
            icon.draw(in: NSRect(x: ICON_INK_X, y: headY + (headSize.height - 16) / 2,
                                 width: 16, height: 16))
        }
        (head as NSString).draw(at: NSPoint(x: GRID_TEXT_X, y: headY),
                                withAttributes: [.font: headFont, .foregroundColor: NSColor.labelColor])
        if !sub.isEmpty {
            (sub as NSString).draw(with: NSRect(x: GRID_TEXT_X, y: 6, width: textW, height: subH),
                                   options: [.usesLineFragmentOrigin, .usesFontLeading],
                                   attributes: [.font: subFont,
                                                .foregroundColor: NSColor.secondaryLabelColor])
        }
    }
}

/// 小节标题行：灰色小标题；「额度」节把图例内联在标题右侧
/// （2026-10-25 从菜单底部挪上来：图例离进度条太远等于没有）
final class SectionRow: NSView {
    private let title: String
    private let legend: Bool
    private let items: [(String, NSColor, NSColor)] = [
        ("买的", .systemBlue, .systemCyan),
        ("送的", .systemGreen, .systemMint),
        ("已用", .tertiaryLabelColor, .quaternaryLabelColor),
    ]

    init(title: String, legend: Bool = false, width: CGFloat) {
        self.title = title
        self.legend = legend
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 18))
    }

    required init?(coder: NSCoder) { fatalError() }

    override func draw(_ dirtyRect: NSRect) {
        let titleAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 10, weight: .medium),
            .foregroundColor: NSColor.tertiaryLabelColor,
        ]
        var x = GRID_TEXT_X
        (title as NSString).draw(at: NSPoint(x: x, y: 4), withAttributes: titleAttrs)
        guard legend else { return }
        x += (title as NSString).size(withAttributes: titleAttrs).width + 12
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 10),
            .foregroundColor: NSColor.secondaryLabelColor,
        ]
        for (text, start, end) in items {
            let dot = NSRect(x: x, y: 5.5, width: 7, height: 7)
            let path = NSBezierPath(ovalIn: dot)
            if let gradient = NSGradient(starting: start, ending: end) {
                gradient.draw(in: path, angle: -60)
            } else {
                start.setFill()
                path.fill()
            }
            x += 7 + 4
            (text as NSString).draw(at: NSPoint(x: x, y: 5), withAttributes: attrs)
            x += (text as NSString).size(withAttributes: attrs).width + 10
        }
    }
}

/// 「活动 ▸」这一行：右边对齐一个蓝色药丸徽标，条数不再和中文挤成一串。
/// 数字和文字同字号同颜色时看着像两个句子拼在一起（2026-11-25 使用者提出），单独做成徽标才有层次。
final class ActivityRow: NSView {
    private let title: String
    private let count: Int

    init(title: String, count: Int, width: CGFloat) {
        self.title = title
        self.count = count
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 24))
    }

    required init?(coder: NSCoder) { fatalError() }

    override func draw(_ dirtyRect: NSRect) {
        // 图标列要和系统菜单项（详情/操作/关于）共用同一列，否则自绘行的字会往右偏一格
        let cfg = NSImage.SymbolConfiguration(paletteColors: [.labelColor])
            .applying(NSImage.SymbolConfiguration(pointSize: 12, weight: .regular))
        if let icon = NSImage(systemSymbolName: "gift", accessibilityDescription: nil)?
            .withSymbolConfiguration(cfg) {
            icon.draw(in: NSRect(x: ICON_INK_X, y: (bounds.height - 16) / 2, width: 16, height: 16))
        }

        let titleAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.menuFont(ofSize: 0),
            .foregroundColor: NSColor.labelColor,
        ]
        let titleSize = (title as NSString).size(withAttributes: titleAttrs)
        (title as NSString).draw(at: NSPoint(x: GRID_TEXT_X,
                                             y: (bounds.height - titleSize.height) / 2),
                                 withAttributes: titleAttrs)

        let badgeAttrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .semibold),
            .foregroundColor: NSColor.white,
        ]
        let text = "\(count)"
        let textSize = (text as NSString).size(withAttributes: badgeAttrs)
        let h: CGFloat = 16
        let w = max(h, ceil(textSize.width) + 10)
        // 右边留出箭头的位置：菜单给带子菜单的行自己画「›」，别和它叠在一起
        let badge = NSRect(x: bounds.width - GRID_RIGHT - 14 - w,
                           y: (bounds.height - h) / 2, width: w, height: h)
        NSColor.controlAccentColor.setFill()
        NSBezierPath(roundedRect: badge, xRadius: h / 2, yRadius: h / 2).fill()
        (text as NSString).draw(at: NSPoint(x: badge.midX - textSize.width / 2,
                                            y: badge.midY - textSize.height / 2),
                                withAttributes: badgeAttrs)
    }
}

/// 渐变分段进度条
final class ProgressBarView: NSView {
    private let segments: [(Double, NSColor, NSColor)]

    init(frame: NSRect, segments: [(Double, NSColor, NSColor)]) {
        self.segments = segments
        super.init(frame: frame)
    }

    required init?(coder: NSCoder) { fatalError() }

    override func draw(_ dirtyRect: NSRect) {
        guard !segments.isEmpty else { return }   // 过期/用完/读不到：不留空轨道抢眼
        let clip = NSBezierPath(roundedRect: bounds,
                                xRadius: bounds.height / 2, yRadius: bounds.height / 2)
        NSColor.separatorColor.withAlphaComponent(0.45).setFill()
        clip.fill()
        NSGraphicsContext.saveGraphicsState()
        clip.addClip()
        var x: CGFloat = 0
        for (fraction, start, end) in segments where fraction > 0 {
            let w = bounds.width * CGFloat(fraction)
            let rect = NSRect(x: x, y: 0, width: max(w - 1.5, 0.5), height: bounds.height)
            if let gradient = NSGradient(starting: start, ending: end) {
                gradient.draw(in: rect, angle: 0)
            } else {
                start.setFill()
                rect.fill()
            }
            x += w
        }
        NSGraphicsContext.restoreGraphicsState()
    }
}

/// 进度条分段：蓝=买的、绿=送的、灰=已用（AppBarRow 与家族父行共用同一口径）。
func barFractions(_ app: InvApp, dead: Bool) -> [(Double, NSColor, NSColor)] {
    if dead { return [] }
    if let rawTotal = app.basis ?? app.total, rawTotal > 0 {
        let total = rawTotal
        let remaining = min(app.remaining ?? 0, total)
        let purchasedRemaining: Double
        let giftedRemaining: Double
        if let pr = app.purchased_remaining, let gr = app.gifted_remaining {
            purchasedRemaining = min(pr, remaining)
            giftedRemaining = max(min(gr, remaining - purchasedRemaining), 0)
        } else {
            purchasedRemaining = min(app.purchased ?? 0, remaining)
            giftedRemaining = max(remaining - purchasedRemaining, 0)
        }
        let used = max(total - remaining, 0)
        return [
            (purchasedRemaining / total, .systemBlue, .systemCyan),
            (giftedRemaining / total, .systemGreen, .systemMint),
            (used / total, .tertiaryLabelColor, .quaternaryLabelColor),
        ]
    }
    if (app.remaining ?? 0) > 0 {
        return [(1.0, .systemGreen, .systemMint)]
    }
    return []
}

/// 多账号家的合计口径：余额/总量/买送分池/今日实领都按各账号求和（数值列、第二行与进度条都用它）。
func familyAggregate(_ sibs: [InvApp]) -> InvApp {
    let rems = sibs.compactMap { $0.remaining }
    let tots = sibs.map { $0.basis ?? $0.total }
    let total = tots.allSatisfy { $0 != nil } ? tots.compactMap { $0 }.reduce(0, +) : nil
    let purchased = sibs.reduce(0.0) { $0 + ($1.purchased ?? 0) }
    let gifted = sibs.reduce(0.0) { $0 + ($1.gifted ?? 0) }
    let pr = sibs.reduce(0.0) { $0 + ($1.purchased_remaining ?? min($1.purchased ?? 0, $1.remaining ?? 0)) }
    let gr = sibs.reduce(0.0) { $0 + ($1.gifted_remaining ?? max(($1.remaining ?? 0) - ($1.purchased ?? 0), 0)) }
    var agg = InvApp(key: "family", name: "", app: sibs.first?.app, unit: sibs.first?.unit ?? "",
                     total: total, remaining: rems.isEmpty ? nil : rems.reduce(0, +),
                     purchased: purchased, gifted: gifted, used: nil,
                     quota_known: total != nil, expires: nil, expires_days: nil, note: nil)
    agg.purchased_remaining = pr
    agg.gifted_remaining = gr
    agg.today_claimed = sibs.reduce(0.0) { $0 + ($1.today_claimed ?? 0) }
    agg.today_claimed_unit = sibs.first?.today_claimed_unit ?? "分"
    return agg
}

/// 行名里的账号部分：「WorkBuddy（Eric Liu）」→「Eric Liu」，没有括号就原样。
func accountLabel(_ name: String) -> String {
    if let l = name.firstIndex(of: "（"), let r = name.lastIndex(of: "）"), l < r {
        return String(name[name.index(after: l)..<r])
    }
    return name
}

/// 多账号家族的父行：长得和普通行一样（图标 + 家名 + 合计数值 / 第二行今日实领与账号名单 / 进度条），数值是合计口径。
final class FamilyRow: NSView {
    private let valueLabel: NSTextField
    private let subLabel: NSTextField

    static func subtitleText(_ agg: InvApp, accounts: String) -> NSAttributedString {
        let earned = agg.today_claimed ?? 0
        let earnedUnit = agg.today_claimed_unit ?? "分"
        let earnedText = earned > 0 ? "今日 +\(fmtAmount(earned)) \(earnedUnit)" : "今日 0 \(earnedUnit)"
        let out = NSMutableAttributedString(string: earnedText, attributes: [
            .font: NSFont.systemFont(ofSize: 10.5),
            .foregroundColor: earned > 0 ? NSColor.systemGreen : .secondaryLabelColor,
        ])
        if !accounts.isEmpty {
            out.append(NSAttributedString(string: " · " + accounts, attributes: [
                .font: NSFont.systemFont(ofSize: 10.5),
                .foregroundColor: NSColor.secondaryLabelColor,
            ]))
        }
        return out
    }

    init(name: String, value: NSAttributedString, subtitle: NSAttributedString, iconPath: String?,
         fractions: [(Double, NSColor, NSColor)], width: CGFloat) {
        let barW = width - GRID_TEXT_X - GRID_RIGHT
        // 名称列宽和普通行同一套算式，数值列才能跟别的行对齐
        let valueW = ceil(value.size().width)
        let nameW = min(NAME_COL_W, max(120, barW - valueW - 6))

        let val = NSTextField(labelWithAttributedString: value)
        val.alignment = .right
        val.lineBreakMode = .byClipping
        val.frame = NSRect(x: GRID_TEXT_X + nameW, y: 25, width: barW - nameW, height: 18)

        let sub = NSTextField(labelWithAttributedString: subtitle)
        sub.lineBreakMode = .byTruncatingTail
        sub.frame = NSRect(x: GRID_TEXT_X, y: 11, width: barW, height: 12)

        self.valueLabel = val
        self.subLabel = sub
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 46))

        if let path = iconPath, let icon = appIcon(path) {
            let iv = NSImageView(frame: NSRect(x: GRID_ICON_X, y: 25, width: 18, height: 18))
            iv.image = icon
            addSubview(iv)
        }
        let label = NSTextField(labelWithString: name)
        label.font = .systemFont(ofSize: 13, weight: .semibold)
        label.lineBreakMode = .byTruncatingTail
        label.frame = NSRect(x: GRID_TEXT_X, y: 25, width: nameW, height: 18)
        addSubview(label)
        addSubview(val)
        addSubview(sub)

        let bar = ProgressBarView(frame: NSRect(x: GRID_TEXT_X, y: 4, width: barW, height: 5),
                                  segments: fractions)
        addSubview(bar)
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    func update(value: NSAttributedString, subtitle: NSAttributedString) {
        valueLabel.attributedStringValue = value
        subLabel.attributedStringValue = subtitle
    }
}

/// 一家软件一行：图标 + 名称 + 剩余/总量 + 渐变细进度条（蓝=买的 绿=送的 灰=已用）
final class AppBarRow: NSView {
    private var app: InvApp
    private let rowWidth: CGFloat
    private var blinkViews: [NSView] = []   // 图标 + 名称 + 数值：消耗中整组同步闪烁
    private var blinkTimer: Timer?

    init(app: InvApp, width: CGFloat) {
        self.app = app
        self.rowWidth = width
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 46))
        render()
    }

    deinit {
        blinkTimer?.invalidate()
    }

    /// 菜单开着时只重画这一行自己的内容，不动菜单结构
    /// （整张重建会把手指底下的菜单项抽走，2026-10-16 踩过）
    func update(_ app: InvApp) {
        guard app.key == self.app.key else { return }
        self.app = app
        stopBlinking()
        subviews.forEach { $0.removeFromSuperview() }
        render()
    }

    private func stopBlinking() {
        blinkTimer?.invalidate()
        blinkTimer = nil
        blinkViews.forEach { $0.alphaValue = 1 }
        blinkViews = []
    }

    private func startBlinking(_ ratio: Double, burnAt: Date) {
        // 相位用 burnAt + 周期取模算，不跟行重建走；timer 只负责把下一拍摆到正确状态
        let applyPhase = { [weak self] in
            guard let self else { return }
            let bright = blinkPhase(burnAt: burnAt, ratio: ratio, now: Date())
            self.blinkViews.forEach { $0.alphaValue = bright ? 1 : 0.35 }
        }
        applyPhase()
        let period = blinkPeriod(for: ratio)
        let timer = Timer(timeInterval: period / 2, repeats: true) { [weak self] _ in
            guard let self else { return }
            if !isBurning(self.app) {
                self.stopBlinking()
                return
            }
            applyPhase()
        }
        RunLoop.main.add(timer, forMode: .common)
        blinkTimer = timer
    }

    private func render() {
        stopBlinking()
        let width = rowWidth
        let barW = width - GRID_TEXT_X - GRID_RIGHT
        // 过期/用完/上次读数/读不到的行整体弱化：图标变淡、名称和数值退到次要灰，不再抢眼
        let expired = (app.expires_days ?? 0) < 0
        let usedUp = app.remaining.map { $0 <= 0 } ?? false
        let stale = app.stale == true
        let unreadable = app.total == nil && app.remaining == nil
        let dead = expired || usedUp || stale || unreadable || app.usable == false
        if let path = app.app, let icon = appIcon(path) {
            let iv = NSImageView(frame: NSRect(x: GRID_ICON_X, y: 25, width: 18, height: 18))
            iv.image = icon
            iv.alphaValue = dead ? 0.45 : 1
            addSubview(iv)
            blinkViews.append(iv)
        }
        let label = NSTextField(labelWithString: app.name)
        label.font = .systemFont(ofSize: 13, weight: .medium)
        label.textColor = dead ? .secondaryLabelColor : .labelColor
        label.lineBreakMode = .byTruncatingTail
        // 名称列按「全局最长名字」留位会把数值挤窄（CodeBuddy「积分」的「分」就被截掉过）：
        // 数值需要的宽度优先，名称最多让到 120pt，名字太长就截名字，数字必须完整
        let valueStr = Self.valueText(app)
        let valueW = ceil(valueStr.size().width)
        let nameW = min(NAME_COL_W, max(120, barW - valueW - 6))
        label.frame = NSRect(x: GRID_TEXT_X, y: 25, width: nameW, height: 18)
        addSubview(label)
        blinkViews.append(label)

        let value = NSTextField(labelWithAttributedString: valueStr)
        value.alignment = .right
        value.lineBreakMode = .byClipping
        value.frame = NSRect(x: GRID_TEXT_X + nameW, y: 25,
                             width: barW - nameW, height: 18)
        addSubview(value)
        blinkViews.append(value)

        var detail = ""
        var detailColor = NSColor.secondaryLabelColor
        if let expires = app.expires, !expires.isEmpty {
            let known = app.remaining != nil
            let usedUp = known && (app.remaining ?? 0) <= 0
            let days = app.expires_days
            var text = expires
            var color = NSColor.secondaryLabelColor   // 接口没给有效期时保持中性灰
            if stale {
                if !text.contains("上次读数") { text += "（上次读数）" }
                color = .tertiaryLabelColor
            } else if let days, days < 0 {
                text += "（已过期）"
                color = .tertiaryLabelColor
            } else if usedUp {
                text = expires.contains("用完") ? expires : "额度已用完"
                color = .tertiaryLabelColor
            } else if known, days != nil {
                color = .systemGreen
                if let days, days < 1 {
                    text += "（还剩 \(max(1, Int(ceil(days * 24)))) 小时）"
                } else if let days, days <= 7 {
                    text += String(format: "（%.0f 天后）", days)
                }
            }
            // 掉登录/网络这类短原因直接放在第二行开头，别只藏在旁边提示里
            if known, let s = app.state_text, !s.isEmpty {
                text = "\(s) · \(text)"
                color = .systemOrange
            }
            detail = text
            detailColor = color
        }
        // 「当前在用」放第二行开头（口径同 Qoder 的「桌面端在用」）：
        // 菜单栏只显示一个百分比，这里得让人对得上是哪一行
        if app.current == true {
            detail = detail.isEmpty ? "当前在用" : "当前在用 · " + detail
        }
        let earned = app.today_claimed ?? 0
        let earnedUnit = app.today_claimed_unit ?? "分"
        let earnedText = earned > 0 ? "今日 +\(fmtAmount(earned)) \(earnedUnit)" : "今日 0 \(earnedUnit)"
        let detailText = NSMutableAttributedString(string: earnedText, attributes: [
            .font: NSFont.systemFont(ofSize: 10.5),
            .foregroundColor: earned > 0 ? NSColor.systemGreen : .secondaryLabelColor,
        ])
        // 正在消耗时把「模型」摆在今日实领后面，一眼知道这笔额度花在哪个模型上
        if let model = app.model, !model.isEmpty {
            let burning = isBurning(app)
            detailText.append(NSAttributedString(string: " · ", attributes: [
                .font: NSFont.systemFont(ofSize: 10.5),
                .foregroundColor: NSColor.secondaryLabelColor,
            ]))
            detailText.append(NSAttributedString(string: "\(burning ? "模型" : "最近模型") \(model)", attributes: [
                .font: NSFont.systemFont(ofSize: 10.5, weight: burning ? .medium : .regular),
                .foregroundColor: burning ? NSColor.systemOrange : NSColor.secondaryLabelColor,
            ]))
        }
        if !detail.isEmpty {
            detailText.append(NSAttributedString(string: " · ", attributes: [
                .font: NSFont.systemFont(ofSize: 10.5),
                .foregroundColor: NSColor.secondaryLabelColor,
            ]))
            detailText.append(NSAttributedString(string: detail, attributes: [
                .font: NSFont.systemFont(ofSize: 10.5),
                .foregroundColor: detailColor,
            ]))
        }
        let detailField = NSTextField(labelWithAttributedString: detailText)
        detailField.lineBreakMode = .byTruncatingTail
        detailField.frame = NSRect(x: GRID_TEXT_X, y: 11, width: barW, height: 12)
        addSubview(detailField)
        blinkViews.append(detailField)

        var fractions: [(Double, NSColor, NSColor)] = []
        if dead {
            fractions = []          // 过期/用完：不画额度段，别留一条满格灰条抢眼
        } else {
            fractions = barFractions(app, dead: dead)
        }
        let bar = ProgressBarView(frame: NSRect(x: GRID_TEXT_X, y: 4, width: barW, height: 5),
                                  segments: fractions)
        addSubview(bar)
        blinkViews.append(bar)
        // 所有子视图（图标+名称+数值+小字+进度条）都进 blinkViews 后再启动首帧，避免首帧半边亮半边暗
        if !dead, isBurning(app), let ratio = app.burn_ratio,
           let at = app.burn_at, let burnAt = parseStamp(at) {
            startBlinking(ratio, burnAt: burnAt)
        }
    }

    required init?(coder: NSCoder) { fatalError() }

    /// 数值列：有总量的行把百分比放最前（扫读），绝对数跟在后面（精读）；
    /// 剩余低于 20% 数字转琥珀、低于 5% 转红——快用完的行一眼就能挑出来。
    /// 属性字符串自带的段落样式会盖掉 NSTextField.alignment，右对齐必须写在最后。
    static func valueText(_ app: InvApp) -> NSAttributedString {
        let unit = app.unit ?? ""
        let out = NSMutableAttributedString()
        let dim: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 11),
            .foregroundColor: NSColor.secondaryLabelColor,
        ]
        let expired = (app.expires_days ?? 0) < 0
        let usedUp = app.remaining.map { $0 <= 0 } ?? false
        let stale = app.stale == true
        let unusable = app.usable == false
        var strongColor = (expired || usedUp || stale || unusable) ? NSColor.secondaryLabelColor : .labelColor
        let denom = app.basis ?? app.total   // 百分比的分母（Qoder 有套餐时=套餐总量+加油包剩余的）
        // 只要有总量就按比例上色（Trae/MiniMax 这类 quota_known=false 的也一并算）
        if !expired, !usedUp, !stale, !unusable, let total = denom, total > 0,
           let remaining = app.remaining {
            let pct = remaining / total
            if pct < 0.05 { strongColor = .systemRed }
            else if pct < 0.20 { strongColor = .systemOrange }
        }
        let strong: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .medium),
            .foregroundColor: strongColor,
        ]
        let big: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 12.5, weight: .semibold),
            .foregroundColor: strongColor,
        ]
        func add(_ s: String, _ a: [NSAttributedString.Key: Any]) {
            out.append(NSAttributedString(string: s, attributes: a))
        }
        func addPercent(_ ratio: Double) {
            let text = quotaPercentText(ratio)
            if text == "<1%" {
                add(text, big)
            } else {
                add(String(text.dropLast()), big)
                add("%", dim)
            }
        }
        if let days = app.expires_days, days < 0 {
            add("已过期", [.font: NSFont.systemFont(ofSize: 11, weight: .medium),
                          .foregroundColor: NSColor.secondaryLabelColor])
            return out.finalize()
        }
        guard let remaining = app.remaining else {
            // 没数字时优先把短原因摆出来（掉登录/没接口/没接 Go），别只写「读不到」
            if let s = app.state_text, !s.isEmpty {
                add(s, [.font: NSFont.systemFont(ofSize: 11, weight: .medium),
                        .foregroundColor: NSColor.systemOrange])
            } else {
                // quota_known=false 又没数字：接口确认「名下没套餐/没额度」的说明行，不是读不到
                add(app.quota_known == false ? "—" : "读不到", dim)
            }
            return out.finalize()
        }
        if unit == "%" {
            addPercent((app.remaining ?? 0) / 100)
        } else if let total = denom, total > 0 {
            let pct = max(0, min(remaining / total, 1))
            addPercent(pct)
            add(" · ", dim)
            add("\(fmtAmount(remaining)) / \(fmtAmount(total))", strong)
            add(" \(unit)", dim)
        } else {
            add(fmtAmount(remaining), strong)
            add(" \(unit)", dim)
        }
        return out.finalize()
    }
}

/// 免费模型活动一行：模型名 + 还剩几天 + 截止时间（结束转灰弱化；未公布截止的持续免费为绿）
final class FreeModelRow: NSView {
    init(model: FreeModel, width: CGFloat) {
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 38))
        let barW = width - GRID_TEXT_X - GRID_RIGHT
        let now = Date()
        let ended = modelEndDate(model).map { $0 <= now } ?? false
        let name = NSTextField(labelWithString: model.name)
        name.font = .systemFont(ofSize: 12.5, weight: .medium)
        name.textColor = ended ? .secondaryLabelColor : .labelColor
        name.lineBreakMode = .byTruncatingTail
        name.frame = NSRect(x: GRID_TEXT_X, y: 18, width: 190, height: 17)
        addSubview(name)

        let status = NSTextField(labelWithString: "")
        status.alignment = .right
        status.font = .systemFont(ofSize: 11, weight: .medium)
        status.frame = NSRect(x: GRID_TEXT_X + 190, y: 18, width: barW - 190, height: 16)
        addSubview(status)

        let detail = NSTextField(labelWithString: "")
        detail.font = .systemFont(ofSize: 10.5)
        detail.lineBreakMode = .byTruncatingTail
        detail.frame = NSRect(x: GRID_TEXT_X, y: 4, width: barW, height: 12)
        addSubview(detail)

        if let end = modelEndDate(model) {
            let when = model.end_text ?? ""
            if end <= now {
                status.stringValue = "已结束"
                status.textColor = .secondaryLabelColor
                detail.stringValue = "免费期已于 \(when) 结束"
                detail.textColor = .tertiaryLabelColor
            } else {
                let days = modelDaysLeft(model, now: now) ?? 0
                status.stringValue = days <= 0 ? "今天截止" : "还剩 \(days) 天"
                status.textColor = .systemGreen
                detail.stringValue = "免费期至 \(when)"
                detail.textColor = .systemGreen
            }
        } else {
            let open = model.status == "open"
            status.stringValue = open ? "持续免费" : "读不到"
            status.textColor = open ? .systemGreen : .secondaryLabelColor
            let note = model.note ?? ""
            detail.stringValue = note.isEmpty
                ? (open ? "官方未公布截止时间" : "本次没抓到活动页") : note
            detail.textColor = open ? .systemGreen : .secondaryLabelColor
        }
    }

    required init?(coder: NSCoder) { fatalError() }
}

extension NSAttributedString {
    /// 统一在最后附加右对齐段落样式（数值列右对齐必须写在属性串里）
    func finalize() -> NSAttributedString {
        let out = mutableCopy() as! NSMutableAttributedString
        let para = NSMutableParagraphStyle()
        para.alignment = .right
        out.addAttribute(.paragraphStyle, value: para,
                         range: NSRange(location: 0, length: out.length))
        return out
    }
}

/// 前台 App 的 bundle id → 盘查里的 key 和图标路径
/// key 可以对应盘查里的多行（ZCode 双桶是 zcode-0 / zcode-1，按前缀归成一家）
let SUPPORTED: [String: (key: String, path: String)] = [
    "com.qodercn.app": ("qoder", "/Applications/Qoder CN.app"),
    "cn.trae.app": ("trae", "/Applications/Trae CN.app"),
    "com.minimax.agent.cn": ("minimax", "/Applications/MiniMax Code.app"),
    "com.moonshot.kimichat": ("kimi", "/Applications/Kimi.app"),
    "dev.zcode.app": ("zcode", "/Applications/ZCode.app"),
    "com.deepseek.dsh": ("deepseek", "/Applications/DeepSeek Harness.app"),
    // 这份积分现在由 WorkBuddy 提供（CodeBuddy CN 已于 2026-11-25 卸载，同一账号同一套分）：
    // 切到 WorkBuddy 时显示它自己的图标 + 同一份余额，不再停在杯子上。
    "com.tencent.workbuddy.mac": ("codebuddy", "/Applications/WorkBuddy.app"),
    // AutoClaw / CodeArts 的登录和刷新由 Magpie 独占，续杯只读它存好的 access
    "com.zhipuai.autoclaw2": ("autoclaw", "/Applications/AutoClaw2.app"),
    "com.huawei.codearts.agent": ("codearts", "/Applications/CodeArts Agent.app"),
    "com.tencent.mac.marvis": ("marvis", "/Applications/Marvis.app"),
    "com.work.pc.doubao": ("doubao", "/Applications/DoubaoWork.app"),
    "com.sensetime.desktop.raccoon": ("raccoon", "/Applications/商汤小浣熊.app"),
    "com.stepfun.stepcode": ("stepcode", "/Applications/StepCode.app"),
]

/// 【2026-11-25 删除，留作警示】不要再把额度文字画进 NSImage。
/// 试过两版都失败：① 按 `NSColor.labelColor` + `effectiveAppearance` 解析 —— `UIDesignRequiresCompatibility`
/// 下 App 外观被固定成浅色，画出黑字；② 按 `AppleInterfaceStyle` 判深浅 —— 本机这个键未设（系统偏好浅色），
/// 但菜单栏实际是黑色（macOS 27 的菜单栏自动样式跟壁纸走），照样黑字画黑底，使用者两次报「看不见」。
/// 自绘没有任何公开 API 能拿到菜单栏真实颜色；**只有 `NSStatusBarButton.title` 是系统按真实底色渲染的**。
/// 省空间的办法是少显示数字（多行只取最紧张的一个），不是画图。

/// 注册内置定时领积分 LaunchAgent（Contents/Library/LaunchAgents/com.eric.agent-points.plist）。
/// 合并进 续杯.app 自身后，不再需要独立的 ~/Applications/续杯领积分.app 宿主。
@discardableResult
func registerScheduledAgent(force: Bool = false, verbose: Bool = false) -> Bool {
    let plistName = "com.eric.agent-points.plist"
    let plistPath = Bundle.main.bundlePath + "/Contents/Library/LaunchAgents/" + plistName
    guard FileManager.default.fileExists(atPath: plistPath) else {
        if verbose { print("内置定时任务 plist 不存在：\(plistPath)") }
        return false
    }
    let service = SMAppService.agent(plistName: plistName)
    if !force && service.status == .enabled {
        if verbose { print("内置定时任务已注册（status=\(service.status.rawValue)）") }
        return true
    }
    do {
        if force && service.status == .enabled {
            try? service.unregister()
        }
        try service.register()
        if verbose { print("已注册内置定时任务 \(plistName)（status=\(service.status.rawValue)）") }
        return true
    } catch {
        if verbose { fputs("注册内置定时任务失败：\(error.localizedDescription)\n", stderr) }
        return false
    }
}

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate {
    var status: NSStatusItem?
    var menuOpen = false
    var running = false
    var snapshot: Status?
    var timer: Timer?
    var balanceTimer: Timer?   // 余额分级刷新单独一个 tick：主定时器 60 秒会稀释 15/30/120 秒
    var headText = ""
    var subText = ""
    var detailLines: [String] = []
    var rowViews: [String: AppBarRow] = [:]   // 主区/折叠区建出来的行，菜单开着时原地更新数值
    var familyViews: [String: FamilyRow] = [:]  // 多账号家族的父行，跟着刷新「剩 X」
    var headerRow: HeaderRow?
    var activeKey: String?
    var activePath: String?
    var lastBalance: [String: Date] = [:]
    var lastBalanceAll = Date.distantPast
    var balanceProcess: Process?
    var menubarBlinkTimer: Timer?   // 前台或轮播那家正在消耗时，菜单栏图标同步闪烁
    var frontmostBurnAt: String?    // 菜单栏闪烁的相位基准：当前消耗中那家的 burn_at
    var menubarBlinkRatio: Double?  // 上次给菜单栏定时器设的 ratio：变化时重建定时器以调频
    var carouselTimer: Timer?       // 仅在开启轮播且有多家同时消耗时启用的 3 秒轮播定时器
    var carouselIndex = 0           // 轮播正在消耗的 Agent：当前显示到第几家
    var carouselLastAt = Date.distantPast
    var currentCarouselAppKey: String?   // 轮播当前在菜单栏展示的那家 key（供闪烁同步用）
    var cachedApps: [InvApp] = []        // 最近一次 refresh 拿到的盘查行，供 3 秒轮播定时器复用
    var switchProcess: Process?
    var switching = false

    func applicationDidFinishLaunching(_ note: Notification) {
        // 只留一份：已经有一个在跑，就把它的图标叫出来，然后这份退出
        let mine = NSRunningApplication.current
        let twins = NSRunningApplication.runningApplications(withBundleIdentifier: mine.bundleIdentifier ?? "")
            .filter { $0.processIdentifier != mine.processIdentifier }
        if !twins.isEmpty {
            requestReveal()
            NSApp.terminate(nil)
            return
        }

        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(appActivated(_:)),
            name: NSWorkspace.didActivateApplicationNotification, object: nil)
        if let front = NSWorkspace.shared.frontmostApplication {
            handleActive(bundle: front.bundleIdentifier, path: front.bundleURL?.path)
        }
        // 只要横幅权限；用户没点允许就一条都不发
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert]) { _, _ in }
        registerScheduledAgent()
        // 深浅色切换不用自己监听：额度是系统 button.title，颜色由系统跟着菜单栏走
        // 刚启动时 frontmostApplication 可能还是自己，多等两次再认
        for delay in [1.5, 5.0] {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
                if let front = NSWorkspace.shared.frontmostApplication {
                    self?.handleActive(bundle: front.bundleIdentifier, path: front.bundleURL?.path)
                }
                self?.refresh()
            }
        }

        refresh()
        // .common 模式：菜单开着时定时器也要走，领到/消耗的数字才能原地刷新
        // （scheduledTimer 只挂默认模式，菜单跟踪期间不触发，面板会一直停在打开那一刻）
        let slow = Timer(timeInterval: 60, repeats: true) { [weak self] _ in
            guard let self else { return }
            if self.activeKey == nil, let front = NSWorkspace.shared.frontmostApplication {
                self.handleActive(bundle: front.bundleIdentifier, path: front.bundleURL?.path)
            }
            self.refresh()
        }
        RunLoop.main.add(slow, forMode: .common)
        timer = slow
        // 余额刷新单独用 15 秒 tick：主定时器 60 秒一次，会把 15/30/120 秒的间隔全稀释成 60 秒
        // （README 的口径与运行时对不上）。前台那家 15 秒；所有家每 60 秒整轮刷一遍——
        // 额度是接口读的，App 没开也照扣，只刷前台会让没打开的那几家停在每天 3 次定时轮。
        let fast = Timer(timeInterval: 15, repeats: true) { [weak self] _ in
            guard let self else { return }
            if Date().timeIntervalSince(self.lastBalanceAll) >= 60 {
                self.refreshBalanceAll()
            } else if self.activeKey != nil {
                self.refreshBalance(force: false)
            }
        }
        RunLoop.main.add(fast, forMode: .common)
        balanceTimer = fast
        refreshBalanceAll()
    }

    /// 使用者切到哪个受支持的 App，就把菜单栏换成它的剩余百分比
    @objc func appActivated(_ note: Notification) {
        let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
        handleActive(bundle: app?.bundleIdentifier, path: app?.bundleURL?.path)
        refresh()
    }

    func handleActive(bundle: String?, path: String?) {
        guard let bundle, let info = SUPPORTED[bundle] else {
            activeKey = nil
            activePath = nil
            return
        }
        if activeKey != info.key {
            activeKey = info.key
            activePath = info.path
            refreshBalance(force: true)
        }
    }

    /// 只刷新当前前台这家的余额。间隔按数据源成本分级：
    /// 读本地缓存零网络 → 10 秒（现在没有这种家了）；直连接口一次 0.3~1 秒 → 15 秒（zcode 2026-11-04 起也走接口）；
    /// kimi 的 token 15 分钟一换、每次都要写回凭据文件 → 30 秒；
    /// qoder 还装着 QoderWake 时要起停守护进程（约 8 秒）→ 120 秒；卸载后只读直连 → 15 秒。
    func refreshBalance(force: Bool = false) {
        guard let key = activeKey, balanceProcess == nil else { return }
        let interval: TimeInterval
        switch key {
        case "kimi": interval = 30
        case "qoder":
            // 「qoder」主行只有 QoderWake 在链路里时才生成；它不在了就说明余额
            // 全部来自导入账号的直连接口，跟其它直连家同档。
            let hasWakeRow = (loadInventory()?.apps ?? []).contains { $0.key == "qoder" }
            interval = hasWakeRow ? 120 : 15
        default: interval = 15
        }
        if !force, let last = lastBalance[key], Date().timeIntervalSince(last) < interval { return }
        runBalanceTask(["--balance", key])
    }

    /// 所有家整轮刷新：一个 Python 进程读完全部家，避免 9 个进程串行抢 CPU 和锁。
    /// 不管前台有没有在用某家都跑；前台那家另外按 15 秒档单独刷。
    func refreshBalanceAll() {
        guard balanceProcess == nil else { return }
        runBalanceTask(["--balance-all"])
    }

    func runBalanceTask(_ args: [String]) {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: PYTHON)
        task.arguments = [SCRIPT] + args
        task.currentDirectoryURL = URL(fileURLWithPath: PROJECT)
        task.standardOutput = FileHandle.nullDevice
        task.standardError = FileHandle.nullDevice
        task.terminationHandler = { [weak self] task in
            DispatchQueue.main.async {
                guard let self else { return }
                self.balanceProcess = nil
                self.refresh()
                // 为什么：脚本用退出码 3 说"另一轮正占着锁，这次什么都没刷"，不能记成"刚刷过"，
                // 否则要干等到下一个节流间隔才会重试；退出码 1 是跑了但有某家没读到位，其余家已刷新，照常记
                guard task.terminationStatus != 3 else { return }
                self.lastBalanceAll = Date()
                if args.count == 2, args[0] == "--balance" {
                    self.lastBalance[args[1]] = Date()
                }
            }
        }
        do {
            try task.run()
            balanceProcess = task
        } catch {
            balanceProcess = nil
        }
    }

    /// 当前在用的那家额度 ≤20% 弹通知；≤5% 再弹一次。每档每天只发一次，重启也不重复。
    func notifyLowQuota(_ apps: [InvApp]) {
        guard let active = activeKey else { return }
        let family = appFamily(active).0
        var rows = apps.filter {
            appFamily($0.key).0 == family && $0.remaining != nil && $0.usable != false
        }
        if family == "qoder", let primary = qoderPrimary(apps) {
            rows = rows.filter { $0.key == primary }
        }
        // ZCode 同理：在用 5.3-Flash 时，不该拿已用光的 5.4 来报「额度快用完了」
        if family == "zcode", let primary = zcodePrimary(apps) {
            rows = rows.filter { $0.key == primary }
        }
        let defaults = UserDefaults.standard
        var seen = defaults.stringArray(forKey: LOW_QUOTA_KEY) ?? []
        let day = dayFormat.string(from: Date())
        for app in rows {
            guard let pct = quotaPercent(app), pct <= 20 else { continue }
            let level = pct <= 5 ? "red" : "amber"
            let token = "\(day)|\(app.key)|\(level)"
            guard !seen.contains(token) else { continue }
            seen.append(token)

            let content = UNMutableNotificationContent()
            content.title = "额度快用完了：\(app.name)"
            var body = "只剩 \(pct)%"
            if app.unit != "%", let total = app.basis ?? app.total, total > 0,
               let remaining = app.remaining {
                body += "（\(fmtAmount(remaining)) / \(fmtAmount(total)) \(app.unit ?? "")）"
            }
            body += "，用完前记得续上或换账号。"
            content.body = body
            UNUserNotificationCenter.current().add(
                UNNotificationRequest(identifier: UUID().uuidString,
                                      content: content, trigger: nil),
                withCompletionHandler: nil)
        }
        if seen.count > 200 { seen.removeFirst(seen.count - 200) }
        defaults.set(seen, forKey: LOW_QUOTA_KEY)
    }

    func setStatusIcon(_ path: String?) {
        if let path, let icon = appIcon(path) {
            status?.button?.image = icon
        } else if let image = NSImage(systemSymbolName: "mug.fill", accessibilityDescription: "续杯") {
            image.isTemplate = true
            status?.button?.image = image
        }
        status?.button?.alphaValue = 1
    }

    /// 前台或轮播展示的那家正在消耗时，菜单栏图标同步闪烁（相位同样挂全局时钟）：
    /// 不开菜单也能看出"此刻正在扣哪家的额度"。停耗 120 秒后由 refresh 恢复常亮。
    func updateMenubarBlink(apps: [InvApp]) {
        // 关掉开关就立刻常亮：不留半闪的定时器，也不用等下一轮 refresh
        guard menubarBlinkEnabled else {
            menubarBlinkTimer?.invalidate()
            menubarBlinkTimer = nil
            frontmostBurnAt = nil
            menubarBlinkRatio = nil
            status?.button?.alphaValue = 1
            return
        }
        let frontBurning = activeKey.flatMap { key in
            statusRows(key: key, apps: apps).first(where: { isBurning($0) })
        }
        let carouselBurning: InvApp? = (carouselEnabled && frontBurning == nil)
            ? currentCarouselAppKey.flatMap { k in apps.first(where: { $0.key == k && isBurning($0) }) }
            : nil
        let burning = frontBurning ?? carouselBurning
        guard let app = burning, let ratio = app.burn_ratio,
              let at = app.burn_at, let burnAt = parseStamp(at) else {
            menubarBlinkTimer?.invalidate()
            menubarBlinkTimer = nil
            frontmostBurnAt = nil
            menubarBlinkRatio = nil
            status?.button?.alphaValue = 1
            return
        }
        frontmostBurnAt = at
        // 相位挂全局时钟；ratio 变化时重建定时器以动态调频
        status?.button?.alphaValue = blinkPhase(burnAt: burnAt, ratio: ratio, now: Date()) ? 1 : 0.35
        let ratioChanged = menubarBlinkRatio.map { abs($0 - ratio) > 0.01 } ?? true
        if menubarBlinkTimer == nil || ratioChanged {
            menubarBlinkTimer?.invalidate()
            menubarBlinkRatio = ratio
            let timer = Timer(timeInterval: blinkPeriod(for: ratio) / 2, repeats: true) { [weak self] _ in
                guard let self, let button = self.status?.button,
                      let at = self.frontmostBurnAt, let burnAt = parseStamp(at) else { return }
                let curRatio = self.menubarBlinkRatio ?? ratio
                button.alphaValue = blinkPhase(burnAt: burnAt, ratio: curRatio, now: Date()) ? 1 : 0.35
            }
            RunLoop.main.add(timer, forMode: .common)
            menubarBlinkTimer = timer
        }
    }

    let CAROUSEL_KEY = "menubarCarouselBurning"
    let ICON_ONLY_KEY = "menubarIconOnly"
    let BLINK_KEY = "menubarBlinkEnabled"
    let CAROUSEL_HOLD: TimeInterval = 3   // 每家停留约 3 秒，由专用轮播定时器驱动

    // 为什么用 object 判断存在性：这个开关默认是开的，UserDefaults.bool 在键不存在时返回 false，
    // 直接读会把「从没设过」当成「被关掉」，一升级就把闪烁悄悄关没了。
    var menubarBlinkEnabled: Bool {
        UserDefaults.standard.object(forKey: BLINK_KEY) as? Bool ?? true
    }

    @objc func toggleMenubarBlink() {
        UserDefaults.standard.set(!menubarBlinkEnabled, forKey: BLINK_KEY)
        refresh()
    }

    var iconOnlyEnabled: Bool {
        UserDefaults.standard.bool(forKey: ICON_ONLY_KEY)
    }

    // 为什么：菜单栏文字四处写入全部收口于此，开启「只显示图标」时统一置空防漏改；同时走系统 button.title 不自绘字色（防浅色偏好+深色菜单栏黑字黑底）
    /// 菜单栏文字的唯一出口：只显图标模式下统一置空，避免四处写入漏改。
    func setMenubarTitle(_ text: String) {
        status?.button?.title = iconOnlyEnabled ? "" : text
    }

    @objc func toggleIconOnly() {
        UserDefaults.standard.set(!iconOnlyEnabled, forKey: ICON_ONLY_KEY)
        refresh()
    }

    var carouselEnabled: Bool {
        UserDefaults.standard.bool(forKey: CAROUSEL_KEY)
    }

    @objc func toggleHideTiny() {
        let key = "hideOnePercent"
        UserDefaults.standard.set(!UserDefaults.standard.bool(forKey: key), forKey: key)
        refresh()
    }

    @objc func toggleCarousel() {
        let next = !carouselEnabled
        UserDefaults.standard.set(next, forKey: CAROUSEL_KEY)
        if !next {
            carouselIndex = 0
            currentCarouselAppKey = nil
        }
        refresh()
    }

    /// 仅在开启轮播、前台没在消耗、且同时有多家消耗中 Agent 时挂 3 秒定时器；其余时候释放。
    func updateCarouselTimer(apps: [InvApp], frontBurning: InvApp?) {
        let burningCount = apps.filter { isBurning($0) }.count
        guard carouselEnabled, frontBurning == nil, burningCount > 1 else {
            carouselTimer?.invalidate()
            carouselTimer = nil
            return
        }
        if carouselTimer == nil {
            let t = Timer(timeInterval: CAROUSEL_HOLD, repeats: true) { [weak self] _ in
                guard let self, self.carouselEnabled else { return }
                if self.rotateBurningAgent(apps: self.cachedApps) {
                    self.updateMenubarBlink(apps: self.cachedApps)
                } else {
                    self.carouselTimer?.invalidate()
                    self.carouselTimer = nil
                }
            }
            RunLoop.main.add(t, forMode: .common)
            carouselTimer = t
        }
    }

    /// 轮播正在消耗的 Agent：按消耗速度从快到慢排队，每家停留约 3 秒。
    /// 返回 true 表示这一拍显示了某家（菜单栏 title+icon 都换成它的）。
    func rotateBurningAgent(apps: [InvApp]) -> Bool {
        let burning = apps.filter { isBurning($0) }
            .sorted { ($0.burn_ratio ?? 0) > ($1.burn_ratio ?? 0) }
        guard !burning.isEmpty else {
            carouselIndex = 0
            carouselLastAt = .distantPast
            currentCarouselAppKey = nil
            return false
        }
        let now = Date()
        if carouselLastAt == .distantPast {
            carouselIndex = 0
            carouselLastAt = now
        } else if now.timeIntervalSince(carouselLastAt) >= CAROUSEL_HOLD - 0.1 {
            carouselIndex = (carouselIndex + 1) % burning.count
            carouselLastAt = now
        }
        let app = burning[carouselIndex % burning.count]
        currentCarouselAppKey = app.key
        setMenubarTitle(quotaTitle(rows: [app]) ?? " —")
        setStatusIcon(app.app ?? appIconFallbackPath(app))
        return true
    }

    /// 盘查行自带的 app 路径就是图标源；这里只兜一层，取不到就交给 setStatusIcon 的默认杯子。
    func appIconFallbackPath(_ app: InvApp) -> String? { app.app }

    /// 今日进度这一项：没领齐是空心杯 + 数字；全部领齐是实心杯、不写字
    func setStatusCup(filled: Bool, title: String) {
        if let image = NSImage(systemSymbolName: filled ? "mug.fill" : "mug",
                               accessibilityDescription: filled ? "今天已领齐" : "续杯") {
            image.isTemplate = true
            status?.button?.image = image
        }
        setMenubarTitle(title)
    }

    func buildStatusItem() -> NSStatusItem {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let image = NSImage(systemSymbolName: "mug.fill", accessibilityDescription: "续杯") {
            image.isTemplate = true
            item.button?.image = image
        }
        let menu = NSMenu()
        menu.autoenablesItems = false
        menu.delegate = self
        item.menu = menu
        // 刚建出来的状态项还没挂进菜单栏，effectiveAppearance 会是浅色；下一拍再画一次
        DispatchQueue.main.async { [weak self] in self?.refresh() }
        return item
    }

    /// 双击 /Applications 里的 App（或 `open -a`）时，让藏起来的图标重新露出来
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        requestReveal()
        refresh()
        return true
    }

    func menuWillOpen(_ menu: NSMenu) {
        menuOpen = true
        rebuildMenu()   // 打开瞬间按当前数据重建："正在领取…"和最新读数立刻反映
    }

    func menuDidClose(_ menu: NSMenu) {
        menuOpen = false
        DispatchQueue.main.async { [weak self] in self?.rebuildMenu() }
    }

    func line(_ text: String) -> NSMenuItem {
        let item = NSMenuItem(title: text, action: nil, keyEquivalent: "")
        item.isEnabled = false
        return item
    }

    func action(_ text: String, _ sel: Selector, symbol: String? = nil) -> NSMenuItem {
        let item = NSMenuItem(title: text, action: sel, keyEquivalent: "")
        item.target = self
        if let symbol, let base = NSImage(systemSymbolName: symbol, accessibilityDescription: nil) {
            let icon = base.withSymbolConfiguration(
                NSImage.SymbolConfiguration(pointSize: 12, weight: .regular)) ?? base
            icon.isTemplate = true
            item.image = icon
            if #available(macOS 27.0, *) { item.preferredImageVisibility = .visible }
        }
        return item
    }

    /// 挂子菜单的菜单项（详情/操作）。必须带图标：系统菜单项没图标时标题画在左边，
    /// 有图标才落在 42pt 的标题列上，自绘行（活动、额度）才不会跟它错位。
    func host(_ title: String, symbol: String, submenu: NSMenu) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        if let base = NSImage(systemSymbolName: symbol, accessibilityDescription: nil) {
            let icon = base.withSymbolConfiguration(
                NSImage.SymbolConfiguration(pointSize: 12, weight: .regular)) ?? base
            icon.isTemplate = true
            item.image = icon
            if #available(macOS 27.0, *) { item.preferredImageVisibility = .visible }
        }
        item.isEnabled = true
        item.submenu = submenu
        return item
    }

    /// 状态项与菜单的一次完整刷新（额度文字一律走系统 button.title，见下方注释）
    func refresh() {
        let now = Date()
        snapshot = loadStatus()
        let inv = loadInventory()
        let campaigns = inv?.campaigns ?? []
        let ledger = loadLedger()
        let rawApps = inv?.apps ?? []
        cachedApps = rawApps
        let apps = withTodayClaimed(rawApps, ledger: ledger, now: now)
        let freeModels = inv?.free_models ?? []
        let (title, head, sub, details) = compose(snapshot: snapshot, running: running,
                                                  ledger: ledger, campaigns: campaigns,
                                                  apps: apps, freeModels: freeModels)
        headText = head
        subText = sub
        detailLines = details
        // 菜单开着时也把新数字推上去：更新前先过 menuRow 保持到期小字不消失，
        // 不增删菜单项（结构变化等下次打开再重排）
        if menuOpen {
            headerRow?.update(head: headText, sub: subText)
            let (act, dead) = splitApps(apps)
            let expiryByKey = expiriesByKey(upcomingExpiries(ledger, now: now))
            for a in act { rowViews[a.key]?.update(menuRow(a, byKey: expiryByKey, now: now, apps: apps).app) }
            for a in dead { rowViews["dead:" + a.key]?.update(menuRow(a, byKey: expiryByKey, now: now, apps: apps).app) }
            // 多账号家的父行（合计数值与今日实领）跟着刷新
            for base in GROUPED_FAMILIES {
                let sibs = act.filter { appFamily($0.key).0 == base }
                if sibs.count > 1, let fv = familyViews[base] {
                    let agg = familyAggregate(sibs)
                    let accounts = "\(sibs.count) 个账号 ▸ · "
                        + sibs.map { accountLabel($0.name) }.joined(separator: " · ")
                    fv.update(value: AppBarRow.valueText(agg),
                              subtitle: FamilyRow.subtitleText(agg, accounts: accounts))
                }
            }
        }
        let freshList = freshCampaigns(campaigns, now: now)
        notifyNewCampaigns(freshList)
        notifyLowQuota(apps)
        let hasFresh = !freshList.isEmpty
        let hasExpiring = apps.contains(where: isExpiringSoon) || freeModels.contains {
            guard let days = modelDaysLeft($0, now: now) else { return false }
            return days <= 3
        }
        let showForCarousel = carouselEnabled && rawApps.contains { isBurning($0, now: now) }
        if menuBarVisible(snapshot: snapshot, now: now, hasCampaign: hasFresh,
                          hasExpiring: hasExpiring) || activeKey != nil || showForCarousel {
            if status == nil { status = buildStatusItem() }
            // 轮播开关打开时，"正在消耗的 Agent"压过前台显示：前台没在消耗才轮播别的家
            let frontBurning = activeKey.flatMap { key in
                statusRows(key: key, apps: rawApps).first(where: { isBurning($0, now: now) })
            }
            if carouselEnabled, frontBurning == nil, rotateBurningAgent(apps: rawApps) {
                // 轮播显示了正在消耗的那家（rotateBurningAgent 内部推进）
            } else if let key = activeKey {
                currentCarouselAppKey = nil
                // 选哪几行、显示什么字，都走 statusRows / quotaTitle 这两个入口
                // （--dump 也用它们，报出来的就是这里显示的）
                let rows = statusRows(key: key, apps: rawApps)
                if rows.isEmpty {
                    setMenubarTitle(" —")
                    setStatusIcon(activePath)
                } else {
                    setMenubarTitle(quotaTitle(rows: rows) ?? " —")
                    setStatusIcon(activePath ?? rows.first?.app)
                }
            } else if allClaimed(snapshot, running: running, now: now) {
                currentCarouselAppKey = nil
                setStatusCup(filled: true, title: "")
            } else {
                currentCarouselAppKey = nil
                setStatusCup(filled: false, title: title)
            }
            if !menuOpen { rebuildMenu(inv: inv, ledger: ledger, now: now) }
            updateCarouselTimer(apps: rawApps, frontBurning: frontBurning)
            updateMenubarBlink(apps: rawApps)
            refreshBalance()
        } else if let item = status, !menuOpen {
            // 菜单开着时先不摘：正在看的菜单被抽走比多挂 60 秒更难受，关掉后下一拍再摘
            menubarBlinkTimer?.invalidate()
            menubarBlinkTimer = nil
            frontmostBurnAt = nil
            menubarBlinkRatio = nil
            carouselTimer?.invalidate()
            carouselTimer = nil
            currentCarouselAppKey = nil
            NSStatusBar.system.removeStatusItem(item)
            status = nil
        }
    }

    /// 主菜单：结论 →「额度」（分组标题，不可点）→「详情 ▸」→「操作 ▸」→ 关于/退出。
    /// 详情和操作都做成能点开的子菜单：以前它们是灰色分组标题，点下去没反应，看着像坏了。
    /// 就地清空重建（不换 NSMenu 对象）：menuWillOpen 时刷新也不会打断菜单。
    func rebuildMenu(inv preloadedInv: Inventory? = nil, ledger preloadedLedger: [LedgerLine]? = nil, now: Date = Date()) {
        guard let status, let menu = status.menu else { return }
        menu.removeAllItems()
        rowViews.removeAll()
        familyViews.removeAll()
        headerRow = nil
        let inv = preloadedInv ?? loadInventory()
        let ledger = preloadedLedger ?? loadLedger()
        let apps = withTodayClaimed(inv?.apps ?? [], ledger: ledger, now: now)
        let campaigns = inv?.campaigns ?? []
        let freeModels = inv?.free_models ?? []
        let (activeApps, deadApps) = splitApps(apps)
        let expiries = upcomingExpiries(ledger, now: now)
        let expiryByKey = expiriesByKey(expiries)
        let activeModels = freeModels.filter { !modelIsEnded($0, now: now) }
            .sorted { (modelEndDate($0) ?? .distantFuture) < (modelEndDate($1) ?? .distantFuture) }
        let endedModels = freeModels.filter { modelIsEnded($0, now: now) }
        let deadCount = deadApps.count + endedModels.count
        var detailTexts = Array(detailLines.dropFirst())
        detailTexts += activeModels.map { freeModelSummary($0, now: now) }
        // 活动不再混在「到期与活动」里：它有自己的菜单，能点开网页
        let rowW = menuRowWidth(apps: activeApps, deadCount: deadCount,
                                hasDetail: !detailTexts.isEmpty)

        let header = NSMenuItem()
        header.title = "结论"          // 自定义视图本身不带标题，给自检树和辅助功能用
        let headRow = HeaderRow(head: headText, sub: subText, width: rowW)
        headerRow = headRow
        header.view = headRow
        // 悬停：还没过期的每一笔按到期时间依次列出来（补充行只写得出最早那一笔）
        let allTip = expiryTooltip(expiries, service: nil, now: now, apps: apps)
        if !allTip.isEmpty { header.toolTip = allTip }
        menu.addItem(header)
        menu.addItem(.separator())

        if !activeApps.isEmpty {
            let section = NSMenuItem()
            section.title = "额度"
            section.view = SectionRow(title: "额度", legend: true, width: rowW)
            menu.addItem(section)
            var groupedKeys: Set<String> = []
            for a in activeApps {
                if groupedKeys.contains(a.key) { continue }
                let base = appFamily(a.key).0
                if GROUPED_FAMILIES.contains(base) {
                    let sibs = activeApps.filter { appFamily($0.key).0 == base }
                    if sibs.count > 1 {
                        // 多账号的家收成一个父行 + 子菜单，父行按合计口径显示（数值、今日实领、进度条都跟普通行同款）
                        let fname = familyName(base, apps: activeApps)
                        let agg = familyAggregate(sibs)
                        let accounts = "\(sibs.count) 个账号 ▸ · "
                            + sibs.map { accountLabel($0.name) }.joined(separator: " · ")
                        let parent = NSMenuItem()
                        parent.title = fname
                        let familyRow = FamilyRow(name: fname, value: AppBarRow.valueText(agg),
                                                  subtitle: FamilyRow.subtitleText(agg, accounts: accounts),
                                                  iconPath: sibs.first?.app,
                                                  fractions: barFractions(agg, dead: false), width: rowW)
                        familyViews[base] = familyRow
                        parent.view = familyRow
                        let sub = NSMenu(title: fname)
                        sub.autoenablesItems = false
                        for s in sibs {
                            let (rowApp, tip) = menuRow(s, byKey: expiryByKey, now: now, apps: apps)
                            let item = NSMenuItem()
                            item.title = s.name
                            let row = AppBarRow(app: rowApp, width: rowW)
                            rowViews[s.key] = row
                            item.view = row
                            item.toolTip = tip
                            sub.addItem(item)
                        }
                        parent.submenu = sub
                        menu.addItem(parent)
                        groupedKeys.formUnion(sibs.map { $0.key })
                        continue
                    }
                }
                let (rowApp, tip) = menuRow(a, byKey: expiryByKey, now: now, apps: apps)
                let item = NSMenuItem()
                item.title = a.name         // 自定义视图没有可读标题，补上给辅助功能和自检树
                let row = AppBarRow(app: rowApp, width: rowW)
                rowViews[a.key] = row
                item.view = row
                item.toolTip = tip
                menu.addItem(item)
            }
        }

        // 「详情」：点得开，里面是三个只读子菜单（已失效 / 到期与活动 / 今日与统计）。
        // 以前这里只是一行灰色小标题，点它没反应，使用者会以为坏了。
        let detailRoot = NSMenu(title: "详情")
        detailRoot.autoenablesItems = false

        if deadCount > 0 {
            let deadMenu = NSMenu(title: "已失效 / 读不到")
            deadMenu.autoenablesItems = false
            for a in deadApps {
                let (rowApp, tip) = menuRow(a, byKey: expiryByKey, now: now, apps: apps)
                let item = NSMenuItem()
                item.title = a.name
                let row = AppBarRow(app: rowApp, width: rowW)
                rowViews["dead:" + a.key] = row
                item.view = row
                item.toolTip = tip
                deadMenu.addItem(item)
            }
            for m in endedModels {
                let item = NSMenuItem()
                item.title = m.name
                item.view = FreeModelRow(model: m, width: rowW)
                item.toolTip = [m.note, m.url].compactMap { $0 }.filter { !$0.isEmpty }
                    .joined(separator: "\n")
                deadMenu.addItem(item)
            }
            let item = NSMenuItem(title: "已失效 / 读不到 \(deadCount) 项", action: nil, keyEquivalent: "")
            item.isEnabled = true
            item.submenu = deadMenu
            detailRoot.addItem(item)
        }

        if !detailTexts.isEmpty {
            let expiryMenu = NSMenu(title: "到期与活动")
            expiryMenu.autoenablesItems = false
            for (i, text) in detailTexts.enumerated() {
                let row = line(text)
                // 「到期与活动」里的第一行就是到期汇总：悬停给出全部顺序，不用逐行往下扫
                if i == 0, text.hasPrefix("到期："), !allTip.isEmpty { row.toolTip = allTip }
                expiryMenu.addItem(row)
            }
            let item = NSMenuItem(title: "到期与活动", action: nil, keyEquivalent: "")
            item.isEnabled = true
            item.submenu = expiryMenu
            detailRoot.addItem(item)
        }

        // 「今日与统计」：今日结论只认 compose() 产出的那一行，不再从 snapshot 重述一遍
        //（一个信息只留一套实现）；下面追加累计已领、盘查新鲜度、凭据到期提醒。
        let todayMenu = NSMenu(title: "今日与统计")
        todayMenu.autoenablesItems = false
        todayMenu.addItem(line(detailLines.first ?? "今天还没有结论"))
        let ledgerClaimed = ledger.reduce(0.0) { sum, line in
            guard line.type == "grant" || line.type == "bonus",
                  (line.unit ?? "分") == "分" else { return sum }
            return sum + Double(line.amount ?? 0)
        }
        // 为什么：累计已领优先直接汇总台账而非累加盘查行，防止 Qoder 多账号时盘查汇总漏算部分账号的历史已领积分
        let claimedTotal = ledgerClaimed > 0 ? ledgerClaimed : apps.compactMap { $0.claimed }.reduce(0, +)
        if claimedTotal > 0 {
            let since = inv?.claimed_since ?? ""
            let suffix = since.isEmpty ? "" : "（自 \(since) 起）"
            todayMenu.addItem(line("累计已领 \(Int(claimedTotal)) 分\(suffix)"))
        }
        if let updated = inv?.updated_at {
            todayMenu.addItem(line("盘查于 \(updated) 更新"))
        }
        let credentials: [Credential] = inv?.credentials ?? []
        for c in credentials where c.days <= 14 {
            let d = max(0, Int(c.days.rounded()))
            todayMenu.addItem(line("凭据：\(c.name) 约 \(d) 天后到期，\(c.hint)"))
        }
        let todayItem = NSMenuItem(title: "今日与统计", action: nil, keyEquivalent: "")
        todayItem.isEnabled = true
        todayItem.submenu = todayMenu
        detailRoot.addItem(todayItem)

        if detailRoot.numberOfItems > 0 {
            menu.addItem(host("详情", symbol: "list.bullet", submenu: detailRoot))
        }

        // 「活动」：有活动才出现，标题带条数；每一条点一下就开浏览器看活动页。
        // 以前活动只写一句「Qoder：匿名模型 HungryG…」，点不动，等于知道了也没法看。
        let campItems = campaignItems(campaigns)
        if !campItems.isEmpty {
            let campMenu = NSMenu(title: "活动")
            campMenu.autoenablesItems = false
            for c in campItems {
                let text = c.text.count > 40 ? String(c.text.prefix(40)) + "…" : c.text
                let freshTag = campaignIsFresh(c, now: now) ? "新 · " : ""
                let row = NSMenuItem(title: "\(freshTag)\(c.source)：\(text)",
                                     action: #selector(openCampaign(_:)), keyEquivalent: "")
                row.target = self
                if let url = c.url, !url.isEmpty {
                    row.representedObject = url
                    row.toolTip = "\(url)\n点一下用浏览器打开"
                } else {
                    row.isEnabled = false
                    row.toolTip = "这条没抓到链接，去对应客户端看"
                }
                campMenu.addItem(row)
            }
            let host = NSMenuItem(title: "活动 \(campItems.count)", action: nil, keyEquivalent: "")
            // 数字做成右侧药丸徽标（自绘行）：和标题同字号挤在一起时看着突兀
            host.view = ActivityRow(title: "活动", count: campItems.count, width: rowW)
            host.isEnabled = true
            host.submenu = campMenu
            host.toolTip = "共 \(campItems.count) 条，点开选一条用浏览器看详情"
            menu.addItem(host)
        }

        menu.addItem(.separator())
        // 「操作」：同样点得开，动作都在里面，不再挂一行点了没反应的灰标题
        let actionRoot = NSMenu(title: "操作")
        actionRoot.autoenablesItems = false
        if running {
            let busy = action("正在领取…", #selector(runOnce), symbol: "hourglass")
            busy.isEnabled = false
            actionRoot.addItem(busy)
        } else {
            actionRoot.addItem(action("立即领一次", #selector(runOnce), symbol: "arrow.clockwise"))
        }
        let switchTargets = apps.filter { appFamily($0.key).0 == "qoder" && ($0.uid8?.isEmpty == false) }
        if switchTargets.count >= 2 {
            let sub = NSMenu(title: "切换 Qoder 登录账号")
            sub.autoenablesItems = false
            for a in switchTargets.sorted(by: appSortLess) {
                // 没快照的不禁用：点它要能告诉使用者"下一步做什么"，点了没反应等于坏功能（2026-11-08 使用者踩过）
                let item = NSMenuItem(title: a.switchable == true ? a.name : a.name + "（还差一步）",
                                      action: #selector(switchQoderAccount(_:)), keyEquivalent: "")
                item.target = self
                item.isEnabled = !switching
                item.representedObject = a.uid8
                sub.addItem(item)
            }
            // 导入入口固定放在这里，不随「有没有还差一步的账号」忽隐忽现：
            // 一个功能只留一个稳定入口，找得到才叫功能。
            sub.addItem(.separator())
            let how = NSMenuItem(title: "导入 Qoder 当前登录的账号…", action: #selector(importQoderNow), keyEquivalent: "")
            how.target = self
            how.isEnabled = !switching
            sub.addItem(how)
            let host = NSMenuItem(title: "切换 Qoder 登录账号", action: nil, keyEquivalent: "")
            host.submenu = sub
            host.isEnabled = true
            actionRoot.addItem(host)
        }
        let carousel = NSMenuItem(title: "菜单栏轮播消耗中的 Agent",
                                  action: #selector(toggleCarousel), keyEquivalent: "")
        carousel.target = self
        carousel.state = carouselEnabled ? .on : .off
        carousel.toolTip = "勾上：前台没在用某家时，菜单栏轮流显示正在消耗积分的 Agent；取消：只显示前台在用的那家"
        actionRoot.addItem(carousel)
        let hideTiny = NSMenuItem(title: "隐藏剩余 ≤1% 的额度行",
                                  action: #selector(toggleHideTiny), keyEquivalent: "")
        hideTiny.target = self
        hideTiny.state = UserDefaults.standard.bool(forKey: "hideOnePercent") ? .on : .off
        hideTiny.toolTip = "勾上：剩余不足 1% 的行收进「已失效 / 读不到」，主区只留还能用的；取消：照常显示"
        actionRoot.addItem(hideTiny)
        let blink = NSMenuItem(title: "菜单栏图标闪烁提醒",
                               action: #selector(toggleMenubarBlink), keyEquivalent: "")
        blink.target = self
        blink.state = menubarBlinkEnabled ? .on : .off
        blink.toolTip = "勾上：某家正在消耗额度时菜单栏图标跟着闪（消耗越快闪得越急）；取消：图标常亮，不再闪"
        actionRoot.addItem(blink)
        let iconOnly = NSMenuItem(title: "菜单栏只显示图标（不显示积分）",
                                  action: #selector(toggleIconOnly), keyEquivalent: "")
        iconOnly.target = self
        iconOnly.state = iconOnlyEnabled ? .on : .off
        iconOnly.toolTip = "勾上：菜单栏只留 Agent 图标，不写百分比/积分；取消：恢复显示数字"
        actionRoot.addItem(iconOnly)
        actionRoot.addItem(action("看今天的记录", #selector(openLog), symbol: "doc.text"))

        menu.addItem(host("操作", symbol: "bolt", submenu: actionRoot))

        menu.addItem(.separator())
        menu.addItem(action("关于 续杯", #selector(about), symbol: "info.circle"))
        menu.addItem(action("退出", #selector(quit), symbol: "power"))
    }

    @objc func runOnce() {
        guard !running else { return }
        running = true
        refresh()
        let task = Process()
        task.executableURL = URL(fileURLWithPath: PYTHON)
        task.arguments = [SCRIPT]
        task.currentDirectoryURL = URL(fileURLWithPath: PROJECT)
        task.terminationHandler = { [weak self] task in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.running = false
                self.refresh()
                // 为什么：只看"进程结束了"会把上一次的旧结果当成这次刚跑出来的；
                // 退出码 3 是脚本在说"另一轮正在跑，本次跳过"
                let text: String
                if task.terminationStatus == 3 {
                    text = "后台正好有一轮在跑，这次跳过了，没有新结果。等那一轮跑完，菜单栏会自动更新。"
                } else if task.terminationStatus != 0 {
                    text = "这次没有跑完（退出码 \(task.terminationStatus)）。点「看今天的记录」查原因。"
                } else {
                    text = self.snapshot.map { s in
                        "今天 \(s.ran_at)：" + s.items.map { "\($0.name) \($0.detail)" }.joined(separator: "；")
                    } ?? "跑完了，但状态文件没写出来"
                }
                let alert = NSAlert()
                alert.messageText = "领积分"
                alert.informativeText = text
                alert.runModal()
            }
        }
        do {
            try task.run()
        } catch {
            running = false
            refresh()
            let alert = NSAlert()
            alert.messageText = "没能启动领积分"
            alert.informativeText = error.localizedDescription
            alert.runModal()
        }
    }

    @objc func importQoderNow() {
        guard !switching else { return }
        switching = true
        refresh()
        let task = Process()
        task.executableURL = URL(fileURLWithPath: PYTHON)
        task.arguments = [SCRIPT, "--import-qoder"]
        task.currentDirectoryURL = URL(fileURLWithPath: PROJECT)
        let out = Pipe()
        let err = Pipe()
        task.standardOutput = out
        task.standardError = err
        task.terminationHandler = { [weak self] term in
            let text = String(data: out.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let why = String(data: err.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.switching = false
                self.refresh()
                let done = NSAlert()
                let ok = term.terminationStatus == 0
                done.messageText = ok ? "导入结果" : "没导入成功"
                let body = text.isEmpty ? (why.isEmpty ? "脚本没写内容（退出码 \(term.terminationStatus)）" : why) : text
                done.informativeText = ok ? (body + "\n\n回菜单再看，刚导入的这个账号就能切了。") : body
                done.runModal()
            }
        }
        do { try task.run() } catch {
            switching = false
            refresh()
            let bad = NSAlert()
            bad.messageText = "没能启动导入"
            bad.informativeText = error.localizedDescription
            bad.runModal()
        }
    }

    @objc func switchQoderAccount(_ sender: NSMenuItem) {
        guard let uid8 = sender.representedObject as? String, !switching else { return }
        if let app = loadInventory()?.apps.first(where: { $0.uid8 == uid8 }), app.switchable != true {
            let how = NSAlert()
            how.messageText = "这个账号还没有登录快照"
            how.informativeText = "切换要写回它当初登录时的那份凭据，所以得先登进它抓一次：\n"
                + "1. 打开 Qoder，登出，用「\(sender.title.replacingOccurrences(of: "（还差一步）", with: ""))」这个账号登录一次；\n"
                + "2. 回到这个菜单，点下面的「导入 Qoder 当前登录的账号…」；\n"
                + "3. 这一项就会变成可切换。"
            how.addButton(withTitle: "知道了")
            how.runModal()
            return
        }
        let ask = NSAlert()
        ask.messageText = "把 Qoder 的登录切到 \(sender.title)？"
        ask.informativeText = "这会改写 Qoder 自己的登录文件。它正在运行的话会先请它退出——没保存的对话和编辑可能丢；"
            + "没在运行就直接写。写之前会把当前那份备份到同目录，出问题能还原。"
        ask.addButton(withTitle: "确认切换（必要时退出 Qoder）")
        ask.addButton(withTitle: "取消")
        guard ask.runModal() == .alertFirstButtonReturn else { return }
        switching = true
        refresh()
        let task = Process()
        task.executableURL = URL(fileURLWithPath: PYTHON)
        task.arguments = [SCRIPT, "--switch-qoder", uid8, "--close-qoder"]
        task.currentDirectoryURL = URL(fileURLWithPath: PROJECT)
        let out = Pipe()
        let err = Pipe()
        task.standardOutput = out
        task.standardError = err   // 报错只回 stdout 那句人话；stderr 留给真出问题的时候
        task.terminationHandler = { [weak self] term in
            let text = String(data: out.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let why = String(data: err.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let shown = text.isEmpty ? why : text
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.switching = false
                self.refresh()
                let done = NSAlert()
                done.messageText = term.terminationStatus == 0 ? "切换结果" : "没切换成功"
                done.informativeText = shown.isEmpty ? "脚本没写内容（退出码 \(term.terminationStatus)）" : shown
                done.runModal()
            }
        }
        do {
            try task.run()
        } catch {
            switching = false
            refresh()
            let bad = NSAlert()
            bad.messageText = "没能启动切换"
            bad.informativeText = error.localizedDescription
            bad.runModal()
        }
    }

    /// 活动条目点一下就开浏览器：只有使用者亲手点才会发生，定时任务不会自己弹网页
    @objc func openCampaign(_ sender: NSMenuItem) {
        guard let text = sender.representedObject as? String,
              let url = URL(string: text) else { return }
        NSWorkspace.shared.open(url)
    }

    @objc func openLog() {
        // 在访达里选中日志文件，不去猜默认 App（使用者要求：别打开浏览器）
        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: LOG_FILE)])
    }

    @objc func about() {
        let credits = NSMutableAttributedString()
        credits.append(NSAttributedString(
            string: "每天自动领各家 AI 编程工具的免费额度，菜单栏盯住剩余额度和到期日。\n\n",
            attributes: [.font: NSFont.systemFont(ofSize: 11), .foregroundColor: NSColor.labelColor]))
        credits.append(NSAttributedString(
            string: "开发者：Eric Liu @ zhengcheng_mac@icloud.com",
            attributes: [.font: NSFont.systemFont(ofSize: 11), .foregroundColor: NSColor.secondaryLabelColor]))
        NSApp.orderFrontStandardAboutPanel(options: [
            .applicationName: "续杯",
            .applicationVersion: Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "—",
            .credits: credits,
        ])
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc func quit() {
        NSApp.terminate(nil)
    }
}

if CommandLine.arguments.contains("--register-agent") {
    exit(registerScheduledAgent(force: true, verbose: true) ? 0 : 1)
}

if CommandLine.arguments.contains("--render-rows") {
    _ = NSApplication.shared
    func save(_ view: NSView, _ name: String) {
        let box = NSView(frame: view.frame)
        box.wantsLayer = true
        box.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
        box.addSubview(view)
        box.layoutSubtreeIfNeeded()
        guard let rep = box.bitmapImageRepForCachingDisplay(in: box.bounds) else { return }
        box.cacheDisplay(in: box.bounds, to: rep)
        if let png = rep.representation(using: .png, properties: [:]) {
            try? png.write(to: URL(fileURLWithPath: "/tmp/row-\(name).png"))
        }
    }
    let inv = loadInventory()
    let ledger = loadLedger()
    let now = Date()
    let apps = withTodayClaimed(inv?.apps ?? [], ledger: ledger, now: now)
    let campaigns = inv?.campaigns ?? []
    let freeModels = inv?.free_models ?? []
    let (_, head, sub, lines) = compose(snapshot: loadStatus(), running: false,
                                        ledger: ledger, campaigns: campaigns, apps: apps,
                                        freeModels: freeModels)
    let (activeApps, deadApps) = splitApps(apps)
    let activeModels = freeModels.filter { !modelIsEnded($0, now: now) }
    let endedModels = freeModels.filter { modelIsEnded($0, now: now) }
    let detailTexts = Array(lines.dropFirst()) + activeModels.map { freeModelSummary($0, now: now) }
    // 和 rebuildMenu 用同一个算宽函数，渲染出来的才是菜单里真实的宽度
    let w = menuRowWidth(apps: activeApps, deadCount: deadApps.count + endedModels.count,
                         hasDetail: !detailTexts.isEmpty)
    save(HeaderRow(head: head, sub: sub, width: w), "header")
    save(SectionRow(title: "额度", legend: true, width: w), "section-quota")
    save(ActivityRow(title: "活动", count: max(1, campaignItems(campaigns).count), width: w), "activity")
    // 和 rebuildMenu 用同一份到期小字（menuRow），渲染出来的才是菜单里真实那一行
    let expiryByKey = expiriesByKey(upcomingExpiries(ledger, now: now))
    for base in GROUPED_FAMILIES {
        let sibs = activeApps.filter { appFamily($0.key).0 == base }
        if sibs.count > 1 {
            let fname = familyName(base, apps: activeApps)
            let agg = familyAggregate(sibs)
            let accounts = "\(sibs.count) 个账号 ▸ · "
                + sibs.map { accountLabel($0.name) }.joined(separator: " · ")
            save(FamilyRow(name: fname, value: AppBarRow.valueText(agg),
                           subtitle: FamilyRow.subtitleText(agg, accounts: accounts),
                           iconPath: sibs.first?.app,
                           fractions: barFractions(agg, dead: false), width: w), "family-\(base)")
        }
    }
    for a in activeApps {
        save(AppBarRow(app: menuRow(a, byKey: expiryByKey, now: now, apps: apps).app, width: w), a.key)
    }
    for a in deadApps {
        save(AppBarRow(app: menuRow(a, byKey: expiryByKey, now: now, apps: apps).app, width: w), "dead-\(a.key)")
    }
    for m in endedModels {
        save(FreeModelRow(model: m, width: w), "dead-free-\(m.name)")
    }
    // 合成的低额度行：验证 <20% 琥珀 / <5% 红的警示色（平时数据高企看不出来）
    var demo = InvApp(key: "demo", name: "示例·剩12%", app: nil, unit: "分",
                      total: 1000, remaining: 120, purchased: 0, gifted: 1000, used: 880,
                      quota_known: true, expires: nil, note: nil)
    save(AppBarRow(app: demo, width: w), "demo-low")
    demo.remaining = 30; demo.used = 970; demo.name = "示例·剩3%"
    save(AppBarRow(app: demo, width: w), "demo-critical")
    // 菜单栏额度文字的样子（系统 button.title 渲染；自检只看文案长度）
    let quotaPreview = NSTextField(labelWithString: " 100%")
    quotaPreview.font = NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .medium)
    quotaPreview.textColor = NSColor.labelColor
    quotaPreview.sizeToFit()
    save(quotaPreview, "menubar-title")
    exit(0)
}

// --dump：不开界面，把"该不该显示 + 显示什么"原样打出来，方便验证
if CommandLine.arguments.contains("--dump") {
    let snapshot = loadStatus()
    let now = Date()
    let inv = loadInventory()
    let campaigns = inv?.campaigns ?? []
    let ledger = loadLedger()
    let apps = withTodayClaimed(inv?.apps ?? [], ledger: ledger, now: now)
    let freeModels = inv?.free_models ?? []
    let (title, head, sub, lines) = compose(snapshot: snapshot, running: false,
                                            ledger: ledger, campaigns: campaigns,
                                            apps: apps, freeModels: freeModels)
    let problem = shouldShow(snapshot, now: now)
    let reveal = revealRequested(now: now)
    let fresh = freshCampaigns(campaigns, now: now)
    // 和 refresh() 用同一套判据：正在用某家软件时，菜单栏会换成它的实时余额
    _ = NSApplication.shared
    let front = NSWorkspace.shared.frontmostApplication
    var activeKey: String?
    if let id = front?.bundleIdentifier { activeKey = SUPPORTED[id]?.key }
    // --dump --as zcode：按「前台是这一家」来核对菜单栏数字，不用真的把窗口切过去
    if let i = CommandLine.arguments.firstIndex(of: "--as"), i + 1 < CommandLine.arguments.count,
       let forced = SUPPORTED.values.first(where: { $0.key == CommandLine.arguments[i + 1] })?.key {
        activeKey = forced
    }
    let hasExpiring = apps.contains(where: isExpiringSoon) || freeModels.contains {
        guard let days = modelDaysLeft($0, now: now) else { return false }
        return days <= 3
    }
    let carouselOn = UserDefaults.standard.bool(forKey: "menubarCarouselBurning")
    let showForCarousel = carouselOn && apps.contains { isBurning($0, now: now) }
    var reason = problem ? "今天没领到或有失败"
        : (reveal ? "你刚唤出过，还在 1 小时里"
                  : (fresh.isEmpty
                     ? (hasExpiring ? "有 3 天内到期的额度或免费活动"
                                    : (showForCarousel ? "轮播消耗中的 Agent" : "今天正常，没必要占位"))
                     : "有 \(fresh.count) 条新活动"))
    if let key = activeKey { reason += "；正在用 \(key)，显示它的实时余额" }
    let visible = menuBarVisible(snapshot: snapshot, now: now, hasCampaign: !fresh.isEmpty,
                                 hasExpiring: hasExpiring)
        || activeKey != nil || showForCarousel
    let frontName = front?.localizedName ?? "认不到"
    print("菜单栏：\(visible ? "显示" : "隐藏")（\(reason)｜当前前台：\(frontName)）")
    let defaultTitle = allClaimed(snapshot, running: false, now: now) ? "（不写字，只显示实心满杯）" : title
    if let key = activeKey {
        // 在用某家时菜单栏换成它的实时余额，默认那行 3/4 不显示。
        // 选行和文字走 refresh() 同一个入口（statusRows / quotaTitle），这里报的就是屏幕上显示的
        let rows = statusRows(key: key, apps: apps)
        let shown = quotaTitle(rows: rows) ?? " —"
        let names = rows.map(\.name).joined(separator: "、")
        print("标题：\(shown)  ← \(names.isEmpty ? "\(key) 暂无额度行" : names)（默认态是 \(defaultTitle)）")
    } else {
        print("标题：\(defaultTitle)")
    }
    print("结论：\(head)")
    if !sub.isEmpty { print("补充：\(sub)") }
    for (i, text) in lines.enumerated() { print("第\(i + 1)行：\(text)") }
    // 悬停提示里的那几行，逐笔打出来方便核对（比例：菜单里每家那一行的 tooltip）
    for e in upcomingExpiries(loadLedger(), now: now) {
        print("到期明细：\(e.service) \(expiryDayFormat.string(from: e.when)) \(e.amount) 分"
              + "（\(expiryWhenText(e.when, now: now))）")
    }
    if let inv = inv {
        print("积分盘查（更新于 \(inv.updated_at)）：")
        for a in apps {
            let when = (a.expires?.isEmpty == false) ? "  有效期: \(a.expires!)" : ""
            let state = (a.state_text?.isEmpty == false) ? "  · \(a.state_text!)" : ""
            let earned = "  今日实领: \(fmtAmount(a.today_claimed ?? 0)) \(a.today_claimed_unit ?? "分")"
            // 一家多行时菜单栏只显示「当前在用」那行，这里标出来才核对得了是哪一行
            let current = a.current == true ? "  【当前在用】" : ""
            if let total = a.total, let remaining = a.remaining {
                print("  \(a.name)  剩 \(fmtAmount(remaining)) / \(fmtAmount(total)) \(a.unit ?? "")"
                      + "\(state)  [\(a.note ?? "")]\(when)\(earned)\(current)")
            } else if let remaining = a.remaining {
                print("  \(a.name)  剩 \(fmtAmount(remaining)) \(a.unit ?? "")"
                      + "\(state)  [\(a.note ?? "")]\(when)\(earned)\(current)")
            } else if let s = a.state_text, !s.isEmpty {
                print("  \(a.name)  \(s)  [\(a.note ?? "")]\(earned)")
            } else if a.quota_known == false {
                // 没数字但接口给了结论（ZCode 名下没套餐、Qoder 提示行）：照它说，别报"读不到"
                print("  \(a.name)  \(a.expires ?? "—")  [\(a.note ?? "")]\(earned)")
            } else {
                print("  \(a.name)  读不到  [\(a.note ?? "")]\(earned)")
            }
        }
        if let models = inv.free_models, !models.isEmpty {
            print("免费模型活动：")
            for m in models {
                if let end = modelEndDate(m) {
                    let when = m.end_text ?? ""
                    if end <= now {
                        print("  \(m.name)：已结束（\(when)）")
                    } else {
                        print("  \(m.name)：还剩 \(modelDaysLeft(m, now: now) ?? 0) 天（至 \(when)）")
                    }
                } else {
                    print("  \(m.name)：\(m.status == "open" ? "持续免费，未公布截止" : "读不到活动页")")
                }
            }
        }
        let cs = inv.campaigns ?? []
        if !cs.isEmpty {
            print("活动（近 30 天，共 \(cs.count) 条）：")
            for c in cs.suffix(5) { print("  \(c.found_at) \(c.source)：\(c.text)") }
        }
    } else {
        print("积分盘查：还没有数据")
    }
    exit(0)
}

// --dump-menu：不开界面，把「运行时真实菜单」的树形结构打出来，用来核对分组、层级、
// 重复入口和菜单总高度。走的是 rebuildMenu() 本身，不是另写一份结构描述（避免检查用的树和真菜对不上）。
if CommandLine.arguments.contains("--dump-menu") {
    _ = NSApplication.shared
    let probe = App()
    probe.snapshot = loadStatus()
    let inv = loadInventory()
    let apps = inv?.apps ?? []
    let campaigns = inv?.campaigns ?? []
    let freeModels = inv?.free_models ?? []
    let (_, head, sub, details) = compose(snapshot: probe.snapshot, running: false,
                                          ledger: loadLedger(), campaigns: campaigns,
                                          apps: apps, freeModels: freeModels)
    probe.headText = head
    probe.subText = sub
    probe.detailLines = details
    probe.status = probe.buildStatusItem()
    probe.rebuildMenu()
    func walk(_ m: NSMenu, _ depth: Int) {
        for item in m.items {
            let pad = String(repeating: "  ", count: depth)
            if item.isSeparatorItem { print(pad + "────"); continue }
            let label: String
            if item.title.isEmpty, let v = item.view {
                label = "[" + String(describing: type(of: v)) + "]"
            } else {
                label = item.title
            }
            // [图标] 标记：核对「图标列是否每行都有」时不用靠肉眼数
            let iconMark = item.image == nil ? "" : " [图标]"
            print(pad + label + iconMark + (item.hasSubmenu ? " ▸" : ""))
            if let sub = item.submenu { walk(sub, depth + 1) }
        }
    }
    if let m = probe.status?.menu {
        walk(m, 0)
        print("菜单项总数：\(m.items.count)")
    }
    exit(0)
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
