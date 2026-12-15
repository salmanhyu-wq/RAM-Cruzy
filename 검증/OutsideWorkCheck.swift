import AppKit
import SwiftUI

@main enum OutsideWorkCheck {
    static let gb = UInt64(1) << 30
    static func sample(_ processes: [ProcessMemory], _ time: Double) -> MemoryReading {
        MemoryReading(total: 64*gb, used: 45*gb, wired: 8*gb, compressed: 4*gb, swap: 0,
                      swapIn: 0, swapOut: 0, pressure: 1, processes: processes, uptime: time)
    }

    static func engine(_ cpu: Double, started: UInt64 = 42, name: String = "ollama",
                       size: UInt64 = 8*gb) -> ProcessMemory {
        ProcessMemory(id: 202, title: name, bytes: size, appID: nil, executablePath: "/tools/" + name,
                      cpuTime: cpu, startedAt: started)
    }

    @MainActor static func main() async throws {
        func python(_ args: String...) -> OutsideCommand? {
            OutsideCommand.detect("python3.13") { ["python3"] + args }
        }
        precondition(python("-B", "-m", "mlx_lm.convert", "--hf-path", "test") == .convert)
        precondition(python("-u", "/bin/mlx_lm.generate", "--prompt", "test") == .generate)
        precondition(python("client.py", "--prompt", "mlx_lm.generate") == nil)
        precondition(python("-m", "mlx_lm.generate", "--help") == nil)
        precondition(python("ram_lease.py", "--", "llama-quantize", "test") == nil)
        precondition(python("-m", "mlx_lm.server") == nil)
        precondition(OutsideCommand.detect("Safari") { fatalError("무관한 앱 인자 조회") } == nil)
        precondition(OutsideCommand.detect("llama-quantize") { ["llama-quantize", "--version"] } == nil)
        precondition(OutsideCommand.detect("acemusic") { ["acemusic", "serve"] } == nil)
        precondition(OutsideCommand.detect("acemusic") { ["acemusic", "run", "test"] } == .ace)
        precondition(python("-m", "mlx_audio.tts.generate", "--text", "test") == .speech)
        precondition(python("/bin/mlx_audio.stt.generate", "--audio", "sample") == .transcription)
        precondition(python("-m", "mlx_audio.sts.generate", "sample") == .voice)
        precondition(python("-m", "mlx_audio.music.generate", "test") == .music)
        precondition(python("-m", "mlx_audio.convert", "--model", "test") == .convertAudio)
        precondition(python("-m", "mlx_audio.server") == nil)
        precondition(python("-m", "mlx_audio.tts.generate", "--check") == nil)
        precondition(python("client.py", "--prompt", "mlx_audio.tts.generate") == nil)
        checkUnlisted()
        var monitor = OutsideWorkMonitor()
        func observe(_ time: Double, _ items: [ProcessMemory], _ servers: [ServerReading] = [],
                     managed: Set<Int32> = [], routed: Set<String> = []) {
            monitor.observe(sample(items, time), servers: servers, managed: managed, routed: routed)
        }
        var converting = engine(0, name: "llama-quantize")
        converting.outsideCommand = .quantize
        observe(0, [converting])
        precondition(monitor.holding && monitor.jobs[0].evidence == .command)
        monitor.toggleBypass(monitor.jobs[0].id)
        precondition(monitor.holding)
        observe(1, [engine(0)])
        observe(2, [engine(1)])
        precondition(!monitor.holding)
        observe(3, [engine(2)])
        precondition(monitor.holding && monitor.jobs[0].estimated)
        let id = monitor.jobs[0].id
        monitor.toggleBypass(id)
        observe(4, [engine(3)])
        precondition(!monitor.holding && monitor.jobs[0].bypassed)
        monitor.toggleBypass(id)
        observe(5, [engine(3)])
        precondition(monitor.holding && monitor.jobs[0].evidence == .settling)
        observe(12, [engine(3)])
        precondition(!monitor.holding)
        observe(13, [engine(4)])
        observe(14, [engine(5)])
        monitor.toggleBypass(id)
        observe(15, [engine(6, started: 43)])
        precondition(monitor.jobs.isEmpty)
        observe(16, [engine(7, started: 43)])
        observe(17, [engine(8, started: 43)])
        precondition(monitor.holding)
        observe(40, [engine(45, started: 43)])
        precondition(!monitor.holding)
        for i in 1...4 { observe(Double(i), [engine(Double(i), name: "Safari")]) }
        precondition(!monitor.holding)
        for i in 1...4 { observe(Double(i), [engine(Double(i), name: "python", size: gb)]) }
        precondition(!monitor.holding)
        for i in 1...4 { observe(Double(i), [engine(Double(i))], managed: [202]) }
        precondition(!monitor.holding)
        for i in 1...4 { observe(Double(i), [engine(0, name: "python3.12", size: UInt64(5+i)*gb)]) }
        precondition(monitor.holding)
        observe(5, [])
        precondition(monitor.jobs.isEmpty)
        let direct = ServerReading(id: .mlxServe, detail: "", activity: .working)
        observe(6, [], [direct], routed: ["mlxServe"])
        precondition(!monitor.holding)
        observe(7, [], [direct])
        precondition(monitor.jobs.count == 1)
        observe(19, [], [ServerReading(id: .comfy, detail: "", activity: .working)])
        precondition(monitor.holding)
        observe(20, [], [ServerReading(id: .comfy, detail: "", activity: .working)], routed: ["comfy"])
        precondition(!monitor.holding)
        let model = DashboardModel(historyURL: nil, preferences: nil)
        model.memory = sample([], 10)
        model.servers = [ServerReading(id: .mlxServe, detail: "", activity: .working)]
        model.sampleAIActivity(model.servers)
        model.observeMemoryUse()
        precondition(model.videoBusy && !model.outsidePacing)
        model.servers = [ServerReading(id: .mlxServe, detail: "", activity: .idle)]
        model.sampleAIActivity(model.servers)
        model.observeMemoryUse()
        precondition(!model.videoBusy)
        print("외부 작업 판별·서버 중복·대기 해제·오인 방지·작업 교체·감지 공백 통과")
        if let raw = ProcessInfo.processInfo.environment["AIRAM_TEST_WORKER"], let pid = Int32(raw) {
            try await bridge(pid)
        }
    }

    // No model, file access or actual memory pressure is needed for these cases.
    static func checkUnlisted() {
        var monitor = OutsideWorkMonitor()
        func app(_ cpu: Double, _ size: UInt64, id: Int32 = 48202, birth: UInt64 = 11) -> ProcessMemory {
            ProcessMemory(id: id, title: "Sample", bytes: size, appID: "local.example",
                          executablePath: "/Applications/Sample.app/Contents/MacOS/Sample",
                          cpuTime: cpu, startedAt: birth)
        }
        func scan(_ t: Double, _ list: [ProcessMemory], _ owned: Set<Int32> = []) {
            monitor.observe(sample(list, t), servers: [], managed: owned, routed: [])
        }
        scan(-1, [engine(1, name: "python3.14", size: 2*gb)])
        scan(0, [engine(2, name: "python3.14", size: 6*gb)])
        precondition(monitor.jobs.first?.evidence == .burst)
        scan(1, [app(1, 2*gb)])
        scan(2, [app(2, 6*gb)])
        precondition(monitor.holding && monitor.jobs.first?.evidence == .burst)
        let id = monitor.jobs[0].id
        monitor.toggleBypass(id)
        scan(3, [app(3, 6*gb)])
        precondition(!monitor.holding && monitor.jobs.first?.bypassed == true)
        monitor.toggleBypass(id)
        for t in 4...10 { scan(Double(t), [app(Double(t), 6*gb)]) }
        precondition(monitor.jobs.isEmpty) // CPU alone must not keep the burst alive.
        scan(11, [app(11, 9*gb)])
        precondition(monitor.holding)
        scan(12, [app(15, 12*gb, birth: 12)])
        precondition(!monitor.holding)
        var fresh = app(1, 5*gb, id: 48203)
        fresh.newlyStarted = true
        var neural = app(0, gb, id: 48204)
        neural.neuralBytes = gb / 4
        scan(13, [fresh, neural])
        precondition(monitor.jobs.count == 1 && monitor.jobs.first?.pid == fresh.id)
        neural.cpuTime = 1
        scan(14, [fresh, neural])
        precondition(monitor.jobs.count == 2 && monitor.jobs.last?.evidence == .neural)
        monitor.toggleBypass(monitor.jobs[0].id)
        precondition(monitor.holding)
        scan(15, [neural])
        precondition(monitor.holding)
        scan(16, [])
        precondition(!monitor.holding)
        fresh.waitingForPermit = true
        scan(17, [fresh])
        precondition(!monitor.holding)
        fresh.waitingForPermit = false
        scan(18, [fresh], [fresh.id])
        precondition(!monitor.holding)
        fresh.ownedByUser = false
        scan(19, [fresh])
        precondition(!monitor.holding)
        scan(20, [app(1, 2*gb)])
        scan(21, [app(1, 7*gb)])
        scan(22, [app(2, 7*gb)])
        scan(40, [app(3, 12*gb)])
        precondition(!monitor.holding) // idle, stable RAM or missed readings
        scan(41, [app(4, gb/8)])
        scan(42, [app(5, 5*gb)])
        precondition(monitor.holding)
        print("미등록 앱 급증·AI 메모리·8초 만료·다중 보호·재실행·대기자 제외 통과")
    }

    @MainActor static func bridge(_ pid: Int32) async throws {
        let args = CommandLine.arguments
        guard args.contains("-port.splash"), args.contains("-port.mlxServe"),
              Provider.splash.port > 49151, Provider.mlxServe.port > 49151 else { fatalError("임시 서버 확인 필요") }
        let model = DashboardModel(historyURL: nil, preferences: nil)
        model.memoryFitEnabled = true
        func read(_ time: Double) {
            guard let values = MacMemory.snapshot(apps: [:]) else { fatalError("램 조회 실패") }
            let worker = values.processes.filter { $0.id == pid }
            model.memory = sample(worker + (worker.isEmpty ? [] : [engine(time)]), time)
            model.sampleAIActivity([])
            model.observeMemoryUse()
        }
        read(1)
        precondition(model.outsideJobs.first?.pid == pid && model.outsideJobs.first?.evidence == .command)
        await model.syncMemoryFit()
        precondition(model.outsidePacing)
        print("DETECTED")
        fflush(stdout)
        precondition(readLine() == "queue")
        read(2)
        read(3)
        await model.syncMemoryFit()
        precondition(model.waitingForRAM == 1 && model.outsideJobs.count == 2)
        guard let estimate = model.outsideJobs.first(where: \.estimated) else { fatalError("추정 누락") }
        if let output = ProcessInfo.processInfo.environment["AIRAM_TEST_PREVIEW"] {
            try preview(model, output)
        }
        model.toggleOutsideBypass(estimate.id)
        precondition(model.videoBusy) // Can't override a confirmed command by releasing an estimate.
        model.toggleOutsideBypass(estimate.id)
        print("HELD")
        fflush(stdout)
        precondition(readLine() == "done")
        read(4)
        precondition(model.outsideJobs.isEmpty && !model.videoBusy)
        await model.syncMemoryFit()
        print("RELEASED")
        fflush(stdout)
        precondition(readLine() == "burst")
        // The independent app is never registered and no model needs to be loaded.
        func sampleApp(_ t: Double, _ bytes: UInt64) {
            let app = ProcessMemory(id: 48209, title: "Video Editor", bytes: bytes, appID: "local.example",
                                    executablePath: "/Applications/Example.app/Contents/MacOS/Example",
                                    cpuTime: t, startedAt: 88)
            model.memory = sample([app], t)
            model.sampleAIActivity([])
            model.observeMemoryUse()
        }
        sampleApp(5, 2*gb)
        sampleApp(6, 6*gb)
        precondition(model.videoBusy && model.outsideJobs.first?.evidence == .burst)
        await model.syncMemoryFit()
        print("BURST")
        fflush(stdout)
        precondition(readLine() == "resume")
        await model.syncMemoryFit()
        precondition(model.waitingForRAM == 1)
        if let output = ProcessInfo.processInfo.environment["AIRAM_TEST_BURST_PREVIEW"] {
            try preview(model, output)
        }
        sampleApp(10, 6*gb)
        precondition(model.videoBusy)
        sampleApp(14, 6*gb)
        precondition(!model.videoBusy)
        await model.syncMemoryFit()
        print("RESUMED")
    }

    @MainActor static func preview(_ model: DashboardModel, _ path: String) throws {
        _ = NSApplication.shared
        let content = OutsideWorkCard(model: model).frame(width: 570).padding(16)
            .background(Color(nsColor: .windowBackgroundColor))
        let view = NSHostingView(rootView: content)
        view.appearance = NSAppearance(named: .darkAqua)
        let frame = NSRect(origin: .zero, size: view.fittingSize)
        let window = NSWindow(contentRect: frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.appearance = view.appearance
        window.contentView = view
        view.frame = frame
        view.layoutSubtreeIfNeeded()
        let image = view.bitmapImageRepForCachingDisplay(in: frame)!
        view.cacheDisplay(in: frame, to: image)
        try image.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: path))
    }
}
