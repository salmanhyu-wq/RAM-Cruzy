import Foundation
import Darwin

// Only short-lived executables belong here. Never match a model path or prompt.
enum OutsideCommand: String, Sendable {
    case quantize = "llama-quantize"
    case convert = "mlx_lm.convert"
    case generate = "mlx_lm.generate"
    case vision = "mlx_vlm.generate"
    case whisper = "whisper-cli"
    case mlxWhisper = "mlx_whisper"
    case flux = "mflux-generate"
    case speech = "mlx_audio.tts.generate"
    case transcription = "mlx_audio.stt.generate"
    case music = "mlx_audio.music.generate"
    case voice = "mlx_audio.sts.generate"
    case convertAudio = "mlx_audio.convert"
    case ace = "acemusic"
    case heart = "run_heartmula.py"
    case ltx = "ltx_fast.py"

    var title: String {
        switch self {
        case .quantize: tr("llama.cpp 모델 변환")
        case .convert: tr("MLX 모델 변환")
        case .generate: tr("MLX 답변 생성")
        case .vision: tr("MLX 이미지 분석")
        case .whisper, .mlxWhisper: tr("Whisper 음성 인식")
        case .flux: tr("MFLUX 그림 생성")
        case .speech: tr("MLX 음성 합성")
        case .transcription: tr("MLX 받아쓰기")
        case .music: tr("MLX 음악 생성")
        case .voice: tr("MLX 음성 변환")
        case .convertAudio: tr("MLX 오디오 모델 변환")
        case .ace: tr("ACE 음악")
        case .heart: tr("HeartMuLa 음악")
        case .ltx: tr("LTX 영상 생성")
        }
    }

    static func detect(_ name: String, arguments: () -> [String]) -> Self? {
        let python = name.hasPrefix("python")
        guard python || Self(rawValue: name) != nil else { return nil }
        let args = arguments().dropFirst()
        guard !args.isEmpty, !args.contains(where: { ["-h", "--help", "--version", "--dry-run", "--check", "--list-models"].contains($0) }) else {
            return nil
        }
        if name == "acemusic" { return args.first == "run" ? .ace : nil }
        guard python else { return Self(rawValue: name) }
        let entry = args.drop(while: { ["-B", "-u", "-I", "-s", "-S", "-E", "-O"].contains($0) })
        guard let script = entry.first else { return nil }
        if script == "-m", let module = entry.dropFirst().first { return Self(rawValue: module) }
        guard !script.hasPrefix("-") else { return nil }
        let entryName = (script as NSString).lastPathComponent
        if entryName == "acemusic" && entry.dropFirst().first != "run" { return nil }
        return Self(rawValue: entryName)
    }
}

struct OutsideJob: Identifiable, Equatable {
    enum Evidence: String {
        case server = "서버에서 확인"
        case command = "실행 명령 확인"
        case resource = "연산·램 변화로 추정"
        case burst = "램이 빠르게 늘어 잠시 보호 중"
        case neural = "AI 연산용 메모리와 활동 감지"
        case settling = "종료 확인 중"
    }

    let id: String
    let title: String
    let bytes: UInt64?
    let evidence: Evidence
    let pid: Int32?
    var bypassed = false
    var reason: String { AppLanguage.active.string(evidence.rawValue) }
    var estimated: Bool { evidence != .server && evidence != .command }
}

// One pass over the existing sample. No command lines, file names or request bodies are retained.
struct OutsideWorkMonitor {
    private struct Trend {
        let time: TimeInterval
        let cpu: TimeInterval
        let bytes: UInt64
        let streak: Int
        let activeUntil: TimeInterval
        let neural: UInt64
        let read: UInt64
    }
    private var previous = [String: Trend]()

    // A burst only buys a short pause. Ordinary CPU activity must not keep an
    // unknown app protected forever. No file scans, stored paths or process control.
    private static func unlisted(_ p: ProcessMemory, previous: Trend?, time: TimeInterval,
                                 large: UInt64, managed: Set<Int32>) -> (Trend, OutsideJob.Evidence?)? {
        guard p.ownedByUser, p.id != getpid(), !managed.contains(p.parentID),
              let path = p.executablePath, !path.hasPrefix("/System/"), !path.hasPrefix("/usr/libexec/"),
              p.modelProvider == nil else { return nil }
        let gb = UInt64(1) << 30
        let last = previous.flatMap { time > $0.time && time - $0.time <= 8 && p.cpuTime >= $0.cpu ? $0 : nil }
        let justLaunched = previous == nil && p.newlyStarted
        let dt = last.map { time - $0.time } ?? 1
        let work = p.cpuTime - (last?.cpu ?? 0)
        let computing = (last != nil || justLaunched) && work >= max(0.10, dt * 0.25)
        let growth = p.bytes - min(p.bytes, last?.bytes ?? (justLaunched ? 0 : p.bytes))
        let reads = p.diskRead - min(p.diskRead, last?.read ?? (justLaunched ? 0 : p.diskRead))
        let neuralGrowth = p.neuralBytes - min(p.neuralBytes, last?.neural ?? (justLaunched ? 0 : p.neuralBytes))
        let neural = p.neuralBytes >= gb / 8 && (computing || neuralGrowth >= gb / 16)
        let jump = max(gb / 2, large / 4)
        let burst = p.bytes >= large && computing && growth >= jump &&
            (growth >= 2 * jump || reads >= jump / 2)
        let until = neural || burst ? time + 8 : (last?.activeUntil ?? 0)
        let evidence: OutsideJob.Evidence? = neural ? .neural : burst ? .burst : until > time ? .settling : nil
        return (Trend(time: time, cpu: p.cpuTime, bytes: p.bytes, streak: 0, activeUntil: until,
                      neural: p.neuralBytes, read: p.diskRead), evidence)
    }

    private(set) var jobs = [OutsideJob]()
    var holding: Bool { jobs.contains { !$0.bypassed } }

    mutating func toggleBypass(_ id: String) {
        guard let i = jobs.firstIndex(where: { $0.id == id && $0.estimated }) else { return }
        jobs[i].bypassed.toggle()
    }

    mutating func observe(_ memory: MemoryReading?, servers: [ServerReading], managed: Set<Int32>,
                          routed: Set<String>) {
        var found = [OutsideJob]()
        let excluded = managed
        let busy: Set<Activity> = [.working, .loading, .queued]
        for server in servers {
            let route = server.id.rawValue
            // Do not mistake a request that has already entered the bridge for an outside job.
            guard !routed.contains(route), !server.upstreamUnavailable,
                  !server.paused, server.problem == nil else { continue }
            if server.id == .splash {
                guard server.jobs.contains(where: { $0.id == "splash-engine" && $0.activity == .working }) else { continue }
            } else if !busy.contains(server.activity) { continue }
            found.append(OutsideJob(id: "direct-" + route, title: server.id.title, bytes: server.bytes,
                                    evidence: .server, pid: nil))
        }
        var next = [String: Trend]()
        let ignored = Set(jobs.filter(\.bypassed).map(\.id))
        if let memory {
            let now = memory.uptime ?? ProcessInfo.processInfo.systemUptime
            let gb = UInt64(1) << 30
            let large = min(4 * gb, max(gb, memory.total / 8))
            for p in memory.processes {
                guard !p.waitingForPermit, !excluded.contains(p.id) else { continue }
                let bytes = p.bytes
                if let command = p.outsideCommand {
                    found.append(OutsideJob(id: "command-\(p.id)-\(p.startedAt)", title: command.title,
                                            bytes: bytes, evidence: .command, pid: p.id))
                    continue
                }
                guard p.startedAt > 0, !p.isSplashProcess else { continue }
                let id = "worker-\(p.id)-\(p.startedAt)"
                // Remember a small baseline before the app allocates its model.
                guard bytes >= gb || p.neuralBytes >= gb / 8 ||
                        (bytes >= gb / 16 && (p.ramAppPath != nil || p.executableName.hasPrefix("python"))) else { continue }
                if let provider = p.modelProvider, routed.contains(provider.rawValue) { continue }
                let name: String
                switch p.executableName {
                case "ollama": name = "Ollama"
                case "llama-server", "llama-cli", "llama-mtmd-cli": name = "llama.cpp"
                case "mlx_lm.server", "mlx_lm_server", "mlx-serve": name = "MLX"
                case "acemusic", "acemusic-desktop": name = tr("ACE 음악")
                case "llmster": name = "LM Studio"
                case "blender" where bytes >= large: name = "Blender"
                case "ffmpeg", "handbrakecli":
                    guard bytes >= large else { continue }
                    name = tr("영상 변환")
                default:
                    if p.executableName.hasPrefix("python"), bytes >= large {
                        name = tr("Python 연산")
                    } else {
                        guard let (trend, reason) = Self.unlisted(p, previous: previous[id], time: now,
                                                                 large: large, managed: excluded) else { continue }
                        next[id] = trend
                        if let reason {
                            let title = p.appID != nil ? String(p.title.prefix(48)) : tr("외부 연산")
                            found.append(OutsideJob(id: id, title: title, bytes: bytes, evidence: reason,
                                                    pid: p.id, bypassed: ignored.contains(id)))
                        }
                        continue
                    }
                }
                guard bytes >= gb else { continue }

                let old = previous[id]
                let dt = now - (old?.time ?? now)
                let valid = dt > 0 && dt <= 16 && p.cpuTime >= (old?.cpu ?? 0)
                let computing = p.cpuTime - (old?.cpu ?? 0) >= dt * 0.25
                let growing = bytes > (old?.bytes ?? 0) && bytes - (old?.bytes ?? 0) >= gb / 8
                let streak = valid && (computing || growing) ? min(2, (old?.streak ?? 0) + 1) : 0
                let early = Self.unlisted(p, previous: old, time: now, large: large, managed: excluded)?.1
                let surge = early == .burst || early == .neural
                let until = streak >= 2 || surge ? now + 8 : valid ? (old?.activeUntil ?? 0) : 0
                next[id] = Trend(time: now, cpu: p.cpuTime, bytes: bytes, streak: streak, activeUntil: until,
                                 neural: p.neuralBytes, read: p.diskRead)
                guard until > now else { continue }
                let reason: OutsideJob.Evidence
                if let early, surge { reason = early }
                else { reason = streak > 0 ? .resource : .settling }
                found.append(OutsideJob(id: id, title: name, bytes: bytes, evidence: reason,
                                        pid: p.id, bypassed: ignored.contains(id)))
            }
        }
        previous = next
        jobs = found.sorted { ($0.bytes ?? 0) > ($1.bytes ?? 0) }
    }
}

// One kernel-owned permit per local gate. The app reserves it for already
// running, unwrapped jobs. Managed runners claim the same permit before work.
// Neither a crashed app nor an abandoned marker can keep a lock alive.
final class LocalWorkPermit {
    private var fd: Int32 = -1
    private var port: Int?
    var held: Bool { fd >= 0 }

    static func folder(_ port: Int) -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/AI 램 관리/automatic-leases/\(port)", isDirectory: true)
    }

    static func waiting(_ pid: Int32, in folder: URL) -> Bool {
        let marker = folder.appendingPathComponent("waiting-\(pid)")
        let file = open(marker.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard file >= 0 else { return false }
        defer { close(file) }
        return flock(file, LOCK_EX | LOCK_NB) != 0 && errno == EWOULDBLOCK
    }

    func update(busy: Bool, port: Int) {
        if held && (!busy || self.port != port) {
            close(fd)
            fd = -1
            self.port = nil
        }
        guard busy && !held else { return }
        let folder = Self.folder(port)
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: 0o700])
        } catch { return }
        let file = open(folder.appendingPathComponent("running").path,
                        O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, 0o600)
        guard file >= 0 else { return }
        guard flock(file, LOCK_EX | LOCK_NB) == 0 else { close(file); return }
        self.port = port
        fd = file
    }

    deinit { if held { close(fd) } }
}
