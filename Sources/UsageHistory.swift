import CryptoKit
import Foundation

struct GenerationReceipt {
    let id: String
    let finished: Date
    let seconds: Double
    let kind: AIWorkKind

    init(id: String, finished: Date, seconds: Double = 0, kind: AIWorkKind) {
        self.id = id
        self.finished = finished
        self.seconds = seconds.isFinite ? min(3600, max(0, seconds)) : 0
        self.kind = kind
    }

    init?(_ data: [String: Any]) {
        guard let id = data["id"] as? String, id.utf8.count == 32,
              id.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              let finish = (data["finished_at"] as? NSNumber)?.doubleValue, finish.isFinite,
              let seconds = (data["generated_seconds"] as? NSNumber)?.doubleValue,
              (0...600).contains(seconds) else { return nil }
        self.id = id
        self.finished = Date(timeIntervalSince1970: finish)
        self.seconds = seconds
        self.kind = .chat
    }
}

struct UsageRAM: Codable {
    let system: UInt64
    let apps: UInt64
    let models: UInt64
    let total: UInt64

    init(_ ram: RAMBreakdown) {
        system = ram.system
        apps = ram.apps
        models = ram.models
        total = ram.total
    }

    var used: UInt64 { system + apps + models }

    subscript(category: RAMCategory) -> UInt64 {
        switch category {
        case .system: system
        case .apps: apps
        case .models: models
        }
    }
}

struct UsageHour: Codable {
    var coveredSeconds: Double = 0
    var activeSeconds: Double = 0
    var confirmedSeconds: Double = 0
    var completionCoverage: Double = 0
    var completed: Int = 0
    var mediaCompleted: [String: Int]?
    var peakRAM: UInt64 = 0
    var peakBreakdown: UsageRAM?
    var kinds: [String: Double] = [:]

    func completedCount(_ kind: AIWorkKind) -> Int {
        if kind == .chat { return max(0, completed - (mediaCompleted?.values.reduce(0, +) ?? 0)) }
        return mediaCompleted?[kind.rawValue] ?? 0
    }

    mutating func addCompletion(_ kind: AIWorkKind) {
        completed += 1
        if kind != .chat {
            var counts = mediaCompleted ?? [:]
            counts[kind.rawValue, default: 0] += 1
            mediaCompleted = counts
        }
    }

    mutating func merge(_ other: Self) {
        coveredSeconds += other.coveredSeconds
        activeSeconds += other.activeSeconds
        confirmedSeconds += other.confirmedSeconds
        completionCoverage += other.completionCoverage
        completed += other.completed
        if let counts = other.mediaCompleted {
            mediaCompleted = (mediaCompleted ?? [:]).merging(counts, uniquingKeysWith: +)
        }
        peakRAM = max(peakRAM, other.peakRAM)
        if let newBreakdown = other.peakBreakdown, newBreakdown.used >= (peakBreakdown?.used ?? 0) {
            peakBreakdown = newBreakdown
        }
        for (key, seconds) in other.kinds { kinds[key, default: 0] += seconds }
    }
}

struct UsageHistory: Codable {
    var began: Date
    var hours: [Int64: UsageHour] = [:]
    var lifetimeConfirmedSeconds: Double = 0
    var lifetimeCompleted: Int = 0
    private var verifiedSince: Date?
    private var mediaVerifiedSince: Date?
    private var receiptKey: Data?
    private var receiptNotBefore: Date?
    private var receipts: [String: Date]?
    private var recentGeneration: [DateInterval]?

    init(began: Date) { self.began = began }

    mutating func resetUnverifiedTotals() {
        guard receiptKey == nil else { return }
        for key in Array(hours.keys) {
            hours[key]?.confirmedSeconds = 0
            hours[key]?.completionCoverage = 0
            hours[key]?.completed = 0
            hours[key]?.mediaCompleted = nil
        }
        lifetimeConfirmedSeconds = 0
        lifetimeCompleted = 0
        receiptKey = SymmetricKey(size: .bits256).withUnsafeBytes { Data($0) }
    }

    mutating func accept(_ completions: [GenerationReceipt], at now: Date, source: Provider = .splash) {
        if source == .comfy {
            if mediaVerifiedSince == nil { mediaVerifiedSince = now }
        } else if verifiedSince == nil { verifiedSince = now }
        guard let verifiedSince = source == .comfy ? mediaVerifiedSince : verifiedSince,
              let receiptKey else { return }
        let cutoff = now.addingTimeInterval(-3600)
        var seen = (receipts ?? [:]).filter { $0.value >= cutoff }
        var intervals = (recentGeneration ?? []).filter { $0.end > cutoff.addingTimeInterval(-600) }
        let key = SymmetricKey(data: receiptKey)
        for receipt in completions where receipt.finished >= max(verifiedSince, cutoff, receiptNotBefore ?? verifiedSince) && receipt.finished <= now {
            let mac = HMAC<SHA256>.authenticationCode(for: Data(receipt.id.utf8), using: key)
            let token = Data(mac).base64EncodedString()
            guard seen[token] == nil else { continue }
            seen[token] = receipt.finished
            hours[Self.hour(receipt.finished), default: UsageHour()].addCompletion(receipt.kind)
            lifetimeCompleted += 1
            let origin = max(verifiedSince, receiptNotBefore ?? verifiedSince,
                             receipt.finished.addingTimeInterval(-receipt.seconds))
            guard origin < receipt.finished else { continue }
            var cursor = origin
            for old in intervals where old.end > origin && old.start < receipt.finished {
                if cursor < old.start { recordInterval(from: cursor, to: old.start, kinds: [], confirmed: true) }
                cursor = max(cursor, old.end)
            }
            if cursor < receipt.finished { recordInterval(from: cursor, to: receipt.finished, kinds: [], confirmed: true) }
            let candidate = DateInterval(start: origin, end: receipt.finished)
            var merged: [DateInterval] = []
            for next in (intervals + [candidate]).sorted(by: { $0.start < $1.start }) {
                if let last = merged.last, last.end >= next.start {
                    merged[merged.count - 1] = DateInterval(start: last.start, end: max(last.end, next.end))
                } else { merged.append(next) }
            }
            intervals = merged
        }
        receipts = seen
        recentGeneration = intervals
    }

    mutating func markObservationStart() {
        // Keep completed request keys so recently returned results cannot be replayed after a pause.
        receiptNotBefore = .now
    }

    static func hour(_ date: Date, calendar: Calendar = .current) -> Int64 {
        let start = calendar.dateInterval(of: .hour, for: date)?.start ?? date
        return Int64(start.timeIntervalSince1970)
    }

    mutating func recordRAM(_ ram: RAMBreakdown, at date: Date) {
        let key = Self.hour(date)
        var hour = hours[key] ?? UsageHour()
        hour.peakRAM = max(hour.peakRAM, ram.used)
        // Earlier versions recorded a peak without its RAM categories.
        if ram.used >= (hour.peakBreakdown?.used ?? 0) { hour.peakBreakdown = UsageRAM(ram) }
        hours[key] = hour
    }

    mutating func trim(now: Date) {
        let cutoff = Calendar.current.date(byAdding: .day, value: -90, to: now) ?? now
        let boundary = Self.hour(cutoff)
        if let oldest = hours.keys.min(), oldest < boundary {
            hours = hours.filter { $0.key >= boundary }
        }
    }

    mutating func recordInterval(from origin: Date, to end: Date, kinds: Set<AIWorkKind>, confirmed: Bool = false, completionSource: Bool = false) {
        var start = origin
        let calendar = Calendar.current
        while start < end {
            guard let hour = calendar.dateInterval(of: .hour, for: start) else { return }
            let stop = min(hour.end, end)
            let seconds = stop.timeIntervalSince(start)
            guard seconds > 0 else { return }
            let key = Int64(hour.start.timeIntervalSince1970)
            if confirmed {
                hours[key, default: UsageHour()].confirmedSeconds += seconds
                lifetimeConfirmedSeconds += seconds
            } else {
                hours[key, default: UsageHour()].coveredSeconds += seconds
                if completionSource { hours[key, default: UsageHour()].completionCoverage += seconds }
                if !kinds.isEmpty { hours[key, default: UsageHour()].activeSeconds += seconds }
                for kind in kinds {
                    hours[key, default: UsageHour()].kinds[kind.rawValue, default: 0] += seconds
                }
            }
            start = stop
        }
    }

    func summarize(_ interval: DateInterval) -> UsageHour {
        var result = UsageHour()
        for (key, value) in hours {
            let date = Date(timeIntervalSince1970: Double(key))
            if date >= interval.start && date < interval.end { result.merge(value) }
        }
        return result
    }

    func score(in interval: DateInterval, now: Date = .now, minutesPerDay: Int = 30) -> Int? {
        let calendar = Calendar.current
        let end = min(interval.end, now)
        guard let verifiedStart = [verifiedSince, mediaVerifiedSince].compactMap({ $0 }).min() else { return nil }
        let start = max(interval.start, verifiedStart)
        guard start < end else { return nil }
        let summary = summarize(interval)
        let elapsed = end.timeIntervalSince(start)
        guard summary.completionCoverage > 0 || summary.confirmedSeconds > 0 else { return nil }
        if summary.confirmedSeconds <= 0 {
            let requiredCoverage = min(elapsed - 2 * AIActivityHistory.maximumGap, 600)
            guard summary.completionCoverage >= requiredCoverage else { return nil }
        }
        let includedDays = (calendar.dateComponents([.day], from: calendar.startOfDay(for: start),
                                                    to: calendar.startOfDay(for: end.addingTimeInterval(-0.001))).day ?? 0) + 1
        let success = summary.confirmedSeconds
        let target = Double(max(minutesPerDay, 1)) * 60 * Double(includedDays)
        return Int(min(100, max(0, success / target * 100)).rounded())
    }
}

struct UsageRecorder {
    private struct Observation {
        let date: Date
        let kinds: Set<AIWorkKind>
        let completionSource: Bool
    }

    private var previous: Observation?
    private var trimmedDay: String?

    mutating func observe(_ sample: AIActivitySample, in history: inout UsageHistory) {
        let day = History.day(sample.date)
        if trimmedDay != day {
            history.trim(now: sample.date)
            trimmedDay = day
        }
        if let memory = sample.ram { history.recordRAM(memory, at: sample.date) }
        let splash = sample.servers.first { $0.id == .splash }
        let comfy = sample.servers.first { $0.id == .comfy }
        let completions = splash?.generationReceipts
        let media = comfy?.generationReceipts
        let completionSource = (completions != nil && splash?.activity != .offline) ||
            (media != nil && comfy?.activity != .offline)
        let kinds = Set(sample.work.filter { row in
            row.activity == .working && (!row.id.hasPrefix("splash:") || splash?.generationObserved == true)
        }.map(\.kind))
        if let previous {
            let elapsed = sample.date.timeIntervalSince(previous.date)
            if elapsed > 0 && elapsed <= AIActivityHistory.maximumGap {
                history.recordInterval(from: previous.date, to: sample.date, kinds: previous.kinds.intersection(kinds),
                                       completionSource: completionSource && previous.completionSource)
            }
        }
        previous = Observation(date: sample.date, kinds: kinds, completionSource: completionSource)
        if let completions { history.accept(completions, at: sample.date) }
        if let media {
            history.accept(media, at: sample.date, source: .comfy)
        }
    }
}
