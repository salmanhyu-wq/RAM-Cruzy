import AppKit
import Darwin
import Foundation

struct ProcessMemory: Identifiable, Sendable {
    let id: Int32
    let title: String
    let bytes: UInt64
    let appID: String?
    var executablePath: String? = nil
    var cpuTime: TimeInterval = 0
    var startedAt: UInt64 = 0
    var residentBytes: UInt64 = 0
    var mappedWiredBytes: UInt64 = 0
    var modelHint: String? = nil

    var outsideCommand: OutsideCommand? = nil
    var waitingForPermit = false
    var neuralBytes: UInt64 = 0
    var newlyStarted = false
    var ownedByUser = true
    var parentID: Int32 = 0
    var diskRead: UInt64 = 0
    var executableName: String { executablePath.map { ($0 as NSString).lastPathComponent.lowercased() } ?? "" }

    static func isStandaloneCLIModelEngine(_ executablePath: String?) -> Bool {
        guard let path = executablePath else { return false }
        let name = URL(fileURLWithPath: path).lastPathComponent.lowercased()
        return ["llama-server", "llama-cli", "llama-mtmd-cli", "ollama",
                "mlx_lm.server", "mlx_lm_server"].contains(name)
    }

    static func isMappedModelEngine(_ executablePath: String?) -> Bool {
        guard let path = executablePath else { return false }
        if isStandaloneCLIModelEngine(path) { return true }
        let name = URL(fileURLWithPath: path).lastPathComponent.lowercased()
        if name == "llmster" {
            return true
        }
        if name == "splash", path.contains("/Splash.app/") || path.contains("/Splash 한국어.app/") {
            return true
        }
        return false
    }

    static func standaloneModelHint(arguments: [String]) -> String? {
        var aliasCandidate: String?
        var modelCandidate: String?
        var index = 0
        while index < arguments.count {
            let arg = arguments[index]
            if arg == "--alias" || arg == "-a" {
                if index + 1 < arguments.count, let cleaned = cleanModelHint(arguments[index + 1]) {
                    if aliasCandidate == nil { aliasCandidate = cleaned }
                    index += 2
                    continue
                }
            } else if arg.hasPrefix("--alias=") {
                let raw = String(arg.dropFirst("--alias=".count))
                if let cleaned = cleanModelHint(raw), aliasCandidate == nil {
                    aliasCandidate = cleaned
                }
            } else if arg == "--model" || arg == "-m" {
                if index + 1 < arguments.count, let cleaned = cleanModelHint(arguments[index + 1]) {
                    if modelCandidate == nil { modelCandidate = cleaned }
                    index += 2
                    continue
                }
            } else if arg.hasPrefix("--model=") {
                let raw = String(arg.dropFirst("--model=".count))
                if let cleaned = cleanModelHint(raw), modelCandidate == nil {
                    modelCandidate = cleaned
                }
            }
            index += 1
        }
        return aliasCandidate ?? modelCandidate
    }

    private static func cleanModelHint(_ raw: String) -> String? {
        var value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty, !value.hasPrefix("-") else { return nil }
        let weightExtensions = [".gguf", ".safetensors", ".bin"]
        let lower = value.lowercased()
        let hasWeightExtension = weightExtensions.contains { lower.hasSuffix($0) }
        if value.contains("/") || hasWeightExtension {
            value = URL(fileURLWithPath: value).lastPathComponent
            let lowerName = value.lowercased()
            for ext in weightExtensions where lowerName.hasSuffix(ext) {
                value = String(value.dropLast(ext.count))
                break
            }
        }
        value = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty, value != "/", value != ".", value != ".." else { return nil }
        if value.count > 60 {
            value = String(value.prefix(60))
        }
        return value
    }

    var isMappedModelEngine: Bool { Self.isMappedModelEngine(executablePath) }

    /// Clean file-backed mmap pages (such as Metal-wired GGUF weights) appear in
    /// `ri_resident_size` and system `wired` memory, but not in `ri_phys_footprint`.
    var effectiveBytes: UInt64 {
        isMappedModelEngine ? max(bytes, residentBytes) : bytes
    }

    var estimatedMappedWiredBytes: UInt64 {
        if mappedWiredBytes > 0 { return mappedWiredBytes }
        return isMappedModelEngine && residentBytes > bytes ? residentBytes - bytes : 0
    }
}

struct MemoryReading: Sendable {
    let total: UInt64
    let used: UInt64
    let wired: UInt64
    let compressed: UInt64
    let swap: UInt64
    let swapIn: UInt64
    let swapOut: UInt64
    let pressure: Int32?
    let processes: [ProcessMemory]
    var uptime: TimeInterval? = nil
    var frontmostPID: Int32? = nil
}

struct AppProcess: Sendable {
    let name: String
    let id: String?
}

struct ComfyProcess: Equatable, Sendable {
    let port: Int
    let pid: Int32
    private let startedAt: UInt64
    private let startMicroseconds: UInt64

    static func find(port: Int, pid: Int32, entryPoint: String) -> Self? {
        guard let process = ownedProcess(pid), let directory = MacMemory.workingDirectory(pid),
              let arguments = MacMemory.processArguments(pid), let executable = arguments.first,
              URL(fileURLWithPath: executable).lastPathComponent.lowercased().hasPrefix("python") else { return nil }
        let script = URL(fileURLWithPath: entryPoint, relativeTo: directory).standardizedFileURL
        guard script.lastPathComponent == "main.py",
              let launchScript = arguments.dropFirst().first(where: { !$0.hasPrefix("-") }),
              URL(fileURLWithPath: launchScript, relativeTo: directory).standardizedFileURL == script else { return nil }
        let root = script.deletingLastPathComponent()
        let files = FileManager.default
        guard files.fileExists(atPath: script.path),
              files.fileExists(atPath: root.appendingPathComponent("server.py").path),
              files.fileExists(atPath: root.appendingPathComponent("comfy").path) else { return nil }
        return Self(port: port, pid: pid, startedAt: process.pbi_start_tvsec, startMicroseconds: process.pbi_start_tvusec)
    }

    var stillRunning: Bool {
        guard let process = Self.ownedProcess(pid) else { return false }
        return process.pbi_start_tvsec == startedAt && process.pbi_start_tvusec == startMicroseconds
    }

    var ownsPort: Bool { MacMemory.listeningProcess(port: port) == pid && stillRunning }

    func requestStop(_ signal: Int32) -> Bool {
        stillRunning && kill(pid, signal) == 0
    }

    private static func ownedProcess(_ pid: Int32) -> proc_bsdinfo? {
        guard pid > 1, pid != getpid() else { return nil }
        var info = proc_bsdinfo()
        let size = Int32(MemoryLayout<proc_bsdinfo>.size)
        guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size,
              info.pbi_uid == getuid(), info.pbi_ruid == getuid() else { return nil }
        return info
    }
}

enum MacMemory {
    private static let secondsPerCPUTick: Double = {
        var timebase = mach_timebase_info_data_t()
        mach_timebase_info(&timebase)
        return Double(timebase.numer) / Double(timebase.denom) / 1_000_000_000
    }()

    static func currentPressure() -> Int32? {
        var level: Int32 = 0
        var size = MemoryLayout<Int32>.size
        let result = sysctlbyname("kern.memorystatus_vm_pressure_level", &level, &size, nil, 0)
        return result == 0 && [1, 2, 4].contains(level) ? level : nil
    }

    static func snapshot(apps: [Int32: AppProcess], frontmostPID: Int32? = nil) -> MemoryReading? {
        let uptime = ProcessInfo.processInfo.systemUptime
        let host = mach_host_self()
        defer { mach_port_deallocate(mach_task_self_, host) }
        var vm = vm_statistics64()
        let capacity = MemoryLayout<vm_statistics64>.stride / MemoryLayout<integer_t>.stride
        var count = mach_msg_type_number_t(capacity)
        let result = withUnsafeMutablePointer(to: &vm) {
            $0.withMemoryRebound(to: integer_t.self, capacity: capacity) {
                host_statistics64(host, HOST_VM_INFO64, $0, &count)
            }
        }
        guard result == KERN_SUCCESS else { return nil }
        let pageSize = UInt64(getpagesize())
        let wired = UInt64(vm.wire_count) * pageSize
        let compressed = UInt64(vm.compressor_page_count) * pageSize
        let used = (UInt64(vm.internal_page_count) - min(UInt64(vm.internal_page_count),
                    UInt64(vm.purgeable_count))) * pageSize + wired + compressed
        var swap = xsw_usage()
        var size = MemoryLayout<xsw_usage>.size
        _ = sysctlbyname("vm.swapusage", &swap, &size, nil, 0)
        return MemoryReading(total: ProcessInfo.processInfo.physicalMemory, used: used, wired: wired,
            compressed: compressed, swap: swap.xsu_used, swapIn: vm.swapins * pageSize,
            swapOut: vm.swapouts * pageSize, pressure: currentPressure(), processes: processes(apps: apps),
            uptime: uptime, frontmostPID: frontmostPID)
    }

    static func listeningProcess(port: Int) -> Int32? {
        let task = Process()
        let output = Pipe()
        task.executableURL = URL(fileURLWithPath: "/usr/sbin/lsof")
        task.arguments = ["-t", "-nP", "-a", "-iTCP:\(port)", "-sTCP:LISTEN"]
        task.standardOutput = output
        task.standardError = FileHandle.nullDevice
        guard (try? task.run()) != nil else { return nil }
        let data = output.fileHandleForReading.readDataToEndOfFile()
        task.waitUntilExit()
        let pids = Set(String(decoding: data, as: UTF8.self).split(whereSeparator: { $0.isWhitespace }).compactMap { Int32($0) })
        return pids.count == 1 ? pids.first : nil
    }

    fileprivate static func workingDirectory(_ pid: Int32) -> URL? {
        var info = proc_vnodepathinfo()
        let size = Int32(MemoryLayout<proc_vnodepathinfo>.size)
        guard proc_pidinfo(pid, PROC_PIDVNODEPATHINFO, 0, &info, size) == size else { return nil }
        let path = withUnsafeBytes(of: &info.pvi_cdir.vip_path) {
            String(decoding: $0.prefix(while: { $0 != 0 }), as: UTF8.self)
        }
        return path.hasPrefix("/") ? URL(fileURLWithPath: path, isDirectory: true) : nil
    }

    private static func processArgumentBuffer(_ pid: Int32) -> [UInt8]? {
        var mib = [CTL_KERN, KERN_PROCARGS2, pid]
        var size = 0
        guard sysctl(&mib, 3, nil, &size, nil, 0) == 0, (5...1_048_576).contains(size) else { return nil }
        var bytes = [UInt8](repeating: 0, count: size)
        let result = bytes.withUnsafeMutableBytes { sysctl(&mib, 3, $0.baseAddress, &size, nil, 0) }
        guard result == 0, size > MemoryLayout<Int32>.size, size <= bytes.count else { return nil }
        return Array(bytes.prefix(size))
    }

    private static func launchExecutablePath(_ pid: Int32) -> String? {
        guard let bytes = processArgumentBuffer(pid) else { return nil }
        let path = String(decoding: bytes.dropFirst(MemoryLayout<Int32>.size).prefix(while: { $0 != 0 }), as: UTF8.self)
        return path.hasPrefix("/") ? path : nil
    }

    static func processArguments(_ pid: Int32) -> [String]? {
        guard let bytes = processArgumentBuffer(pid),
              let endOfPath = bytes.dropFirst(MemoryLayout<Int32>.size).firstIndex(of: 0) else { return nil }
        let size = bytes.count
        let count = bytes.withUnsafeBytes { Int($0.loadUnaligned(as: Int32.self)) }
        guard (2...4096).contains(count) else { return nil }
        var start = endOfPath + 1
        while start < size && bytes[start] == 0 { start += 1 }
        var arguments: [String] = []
        while start < size && arguments.count < count {
            guard let end = bytes[start..<size].firstIndex(of: 0) else { break }
            arguments.append(String(decoding: bytes[start..<end], as: UTF8.self))
            start = end + 1
        }
        return arguments.count == count ? arguments : nil
    }

    private static func processes(apps: [Int32: AppProcess]) -> [ProcessMemory] {
        let capacity = max(512, Int(proc_listallpids(nil, 0)) + 128)
        var pids = [Int32](repeating: 0, count: capacity)
        let count = pids.withUnsafeMutableBytes { proc_listallpids($0.baseAddress, Int32($0.count)) }
        var path = [UInt8](repeating: 0, count: 4 * Int(MAXPATHLEN))
        let permitFolder = LocalWorkPermit.folder(Provider.splash.port)
        let currentTick = mach_absolute_time()
        let uid = getuid()
        return pids.prefix(max(0, min(capacity, Int(count)))).compactMap { pid in
            guard pid > 0 else { return nil }
            var usage = rusage_info_v6()
            let result = withUnsafeMutablePointer(to: &usage) {
                $0.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) {
                    // V4 is the common prefix. Older kernels may not expose neural memory.
                    let result = proc_pid_rusage(pid, RUSAGE_INFO_V6, $0)
                    if result != 0 && errno == EINVAL {
                        return proc_pid_rusage(pid, RUSAGE_INFO_V4, $0)
                    }
                    return result
                }
            }
            guard result == 0, usage.ri_phys_footprint > 0 else { return nil }
            let length = path.withUnsafeMutableBytes {
                proc_pidpath(pid, $0.baseAddress, UInt32($0.count))
            }
            let executablePath = length > 0
                ? String(decoding: path.prefix(Int(length)).prefix(while: { $0 != 0 }), as: UTF8.self)
                : launchExecutablePath(pid)
            let executable = executablePath.map { ($0 as NSString).lastPathComponent }
            let app = apps[pid]
            let isMappedEngine = ProcessMemory.isMappedModelEngine(executablePath)
            let mappedExtra = isMappedEngine &&
                usage.ri_resident_size > usage.ri_phys_footprint
                ? usage.ri_resident_size - usage.ri_phys_footprint : 0
            let effectiveBytes = usage.ri_phys_footprint + mappedExtra
            let modelHint = isMappedEngine && ProcessMemory.isStandaloneCLIModelEngine(executablePath)
                ? processArguments(pid).flatMap(ProcessMemory.standaloneModelHint)
                : nil
            var process = ProcessMemory(id: pid, title: app?.name ?? executable ?? tr("프로세스 \(pid)"),
                                 bytes: effectiveBytes, appID: app?.id, executablePath: executablePath,
                                 cpuTime: Double(usage.ri_user_time + usage.ri_system_time) * secondsPerCPUTick,
                                 startedAt: usage.ri_proc_start_abstime,
                                 residentBytes: usage.ri_resident_size,
                                 mappedWiredBytes: mappedExtra, modelHint: modelHint)
            process.neuralBytes = usage.ri_neural_footprint
            if process.startedAt > 0 && process.startedAt <= currentTick {
                process.newlyStarted = Double(currentTick - process.startedAt) * secondsPerCPUTick <= 5
            }
            process.diskRead = usage.ri_diskio_bytesread
            var info = proc_bsdinfo()
            let size = Int32(MemoryLayout<proc_bsdinfo>.size)
            if proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size {
                process.parentID = Int32(info.pbi_ppid)
                process.ownedByUser = info.pbi_uid == uid
            } else { process.ownedByUser = false }
            process.outsideCommand = OutsideCommand.detect(process.executableName) { processArguments(pid) ?? [] }
            if (process.outsideCommand != nil || process.bytes >= 1 << 30 || process.neuralBytes > 0),
               LocalWorkPermit.waiting(pid, in: permitFolder) {
                process.outsideCommand = nil
                process.waitingForPermit = true
            }
            return process
        }.sorted { $0.bytes > $1.bytes }
    }
}

func ram(_ bytes: UInt64?) -> String {
    guard let bytes else { return "—" }
    if bytes == 0 { return "0 MB" }
    if bytes < 1 << 30 { return "\(max(1, Int(Double(bytes) / 1_048_576))) MB" }
    return String(format: "%.1f GB", Double(bytes) / 1_073_741_824)
}
