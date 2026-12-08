import AppKit
import SwiftUI

@main enum AIActivityCheck {
    static let now = Date(timeIntervalSince1970: 1_800_000_000)
    static let gb: UInt64 = 1 << 30

    @MainActor static func main() throws {
        _ = NSApplication.shared
        let directory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        var history = AIActivityHistory()
        for step in 0...100 {
            history.append(readings(step), memory: memory(), at: now.addingTimeInterval(Double(step - 100) * 3))
        }
        precondition(history.samples.count == 101)
        var live = AIActivityHistory()
        let loadedChat = WorkRow(id: "test", title: "Qwen", activity: .idle)
        let queuedChat = WorkRow(id: "queued", title: "대기 슬롯", activity: .queued)
        live.append([ServerReading(id: .splash, detail: "", activity: .working, models: [loadedChat], jobs: [queuedChat])],
                    memory: memory(), at: now)
        precondition(live.currentActivity(.chat) == .working)
        precondition(live.intervals.contains { $0.work.kind == .chat && $0.work.activity == .working })
        live.append([ServerReading(id: .splash, detail: "", activity: .idle, models: [loadedChat])],
                    memory: memory(), at: now.addingTimeInterval(3))
        precondition(live.currentActivity(.chat) == .idle)
        live.append([ServerReading(id: .splash, detail: "", activity: .unloaded, bytes: 8 * gb, models: [loadedChat])],
                    memory: memory(), at: now.addingTimeInterval(6))
        precondition(live.currentActivity(.chat) == nil)
        precondition(live.samples.last?.ram?.models == 8 * gb)
        precondition(history.samples.last?.bytes == 2 * gb)
        precondition(history.intervals.contains { $0.work.kind == .image })
        precondition(history.intervals.contains { $0.work.kind == .video })
        precondition(history.intervals.contains { $0.work.kind == .chat })
        precondition(history.totalRAM == 64 * gb)
        let reading = history.samples.last!.ram!
        precondition(reading.system == 5 * gb && reading.apps == 34 * gb && reading.models == 2 * gb)
        precondition(reading.used == 41 * gb && reading.available == 23 * gb)
        let saturated = RAMBreakdown(memory(), modelBytes: UInt64.max, observedAppBytes: 20 * gb, observedSystemBytes: 3 * gb)
        precondition(saturated.system == 3 * gb && saturated.apps > 0 && saturated.used == 41 * gb)
        var aliases = AIActivityHistory()
        let shared = [
            ServerReading(id: .mlxServe, detail: "", activity: .idle, bytes: 6 * gb),
            ServerReading(id: .mlxStudio, detail: "", activity: .idle, bytes: 5 * gb),
            ServerReading(id: .lmStudio, detail: "", activity: .empty, bytes: gb),
            ServerReading(id: .splash, detail: "", activity: .unloaded, bytes: 9 * gb)
        ]
        aliases.append(shared, memory: memory(), listenerPIDs: [.mlxServe: 42, .mlxStudio: 42], at: now)
        precondition(aliases.samples.last?.ram?.models == 15 * gb)
        let splashEngine = ProcessMemory(id: 500, title: "splash", bytes: 26 * gb, appID: nil,
            executablePath: "/Applications/Splash.app/Contents/Resources/splash/engine/splash")
        let splashServer = ProcessMemory(id: 501, title: "python3", bytes: gb, appID: nil,
            executablePath: "/Applications/Splash.app/Contents/Resources/splash/python/bin/python3")
        let browser = ProcessMemory(id: 600, title: "Browser", bytes: 15 * gb, appID: "test.browser",
            executablePath: "/Applications/Browser.app/Contents/MacOS/Browser")
        let service = ProcessMemory(id: 601, title: "WindowServer", bytes: gb, appID: nil,
            executablePath: "/System/Library/PrivateFrameworks/SkyLight.framework/Resources/WindowServer")
        let snapshot = memory(processes: [splashEngine, splashServer, browser, service])
        var startChat = AIActivityHistory()
        startChat.append([ServerReading(id: .splash, detail: "", activity: .working, bytes: 50 * gb)],
                         memory: snapshot, at: now)
        let working = startChat.samples.last!
        precondition(working.measured.first?.bytes == 27 * gb)
        precondition(working.ram!.apps > 0 && working.ram!.used == snapshot.used)
        precondition(working.appRows.map(\.title) == ["Browser"] && working.systemRows.map(\.title) == ["WindowServer"])
        startChat.append([ServerReading(id: .splash, detail: "", activity: .unloaded, bytes: 2 * gb)],
                         memory: snapshot, at: now.addingTimeInterval(3))
        precondition(startChat.samples.last?.measured.first?.bytes == 27 * gb)
        let gpuSnapshot = memory(used: 51 * gb, wired: 32 * gb, processes: snapshot.processes)
        startChat.append([ServerReading(id: .splash, detail: "", activity: .working, bytes: 26 * gb,
                                        gpuModels: [GPUModelReading(id: "test", title: "Test", resident: true)])],
                         memory: gpuSnapshot, at: now.addingTimeInterval(6))
        let afterLoad = startChat.samples.last!.ram!
        precondition(afterLoad.system == 6 * gb && afterLoad.models == 27 * gb && afterLoad.apps == 18 * gb)
        precondition(afterLoad.used == 51 * gb)
        let partial = memory(used: 39 * gb, wired: 18 * gb, processes: snapshot.processes)
        startChat.append([ServerReading(id: .splash, detail: "", activity: .working, bytes: 13 * gb,
                                        gpuModels: [GPUModelReading(id: "test", title: "Test", resident: false)])],
                         memory: partial, at: now.addingTimeInterval(9))
        let loading = startChat.samples.last!.ram!
        precondition(loading.system == gb && loading.apps > 0 && loading.used == 39 * gb)
        let lmApp = ProcessMemory(id: 700, title: "LM Studio", bytes: gb, appID: "ai.elementlabs.lmstudio")
        let lmRunner = ProcessMemory(id: 701, title: "llmster", bytes: 8 * gb, appID: nil,
                                     executablePath: "/usr/local/bin/llmster")
        let ollama = ProcessMemory(id: 702, title: "ollama", bytes: 4 * gb, appID: nil,
                                   executablePath: "/opt/homebrew/bin/ollama")
        var appsHistory = AIActivityHistory()
        appsHistory.append([ServerReading(id: .mlxServe, detail: "", activity: .idle, bytes: gb)],
                           memory: memory(used: 41 * gb, wired: 5 * gb,
                                          processes: [lmApp, lmRunner, ollama, browser, service]), at: now)
        let appsSample = appsHistory.samples.last!
        precondition(appsSample.measured.map(\.id) == [.lmStudio, .mlxServe])
        precondition(appsSample.measured.first?.bytes == 9 * gb)
        precondition(appsSample.standaloneModelRows.map(\.title) == ["ollama"])
        precondition(appsSample.appRows.map(\.title) == ["Browser"])
        // A resident engine can account for wired RAM even when Splash is idle.
        let engine = ProcessMemory(id: 920, title: "로컬 엔진", bytes: 25 * gb, appID: nil)
        let otherApp = ProcessMemory(id: browser.id, title: browser.title, bytes: 20 * gb, appID: browser.appID,
                                     executablePath: browser.executablePath)
        let macService = ProcessMemory(id: service.id, title: service.title, bytes: 3 * gb, appID: nil,
                                       executablePath: service.executablePath)
        var wiredHistory = AIActivityHistory()
        wiredHistory.append([], memory: memory(used: 49 * gb, wired: 27 * gb,
                            processes: [engine, otherApp, macService]), additionalModelPIDs: [engine.id], at: now)
        let wiredSample = wiredHistory.samples.last!
        precondition(wiredSample.ram?.system == 4 * gb, "로컬 엔진이 쓰는 램이 macOS에 중복 배정됐어요")
        precondition(wiredSample.ram?.models == 25 * gb && wiredSample.ram?.apps == 20 * gb)
        precondition(wiredSample.systemRows.map(\.bytes) == [3 * gb])
        // A standalone mmap/Metal engine (like llama-server) reports small phys_footprint
        // while wiring model weights into resident and system wired memory.
        let llama = ProcessMemory(id: 925, title: "llama-server", bytes: 4 * gb, appID: nil,
                                  executablePath: "/opt/homebrew/bin/llama-server",
                                  residentBytes: 40 * gb)
        var llamaHistory = AIActivityHistory()
        llamaHistory.append([ServerReading(id: .splash, detail: "", activity: .unloaded, bytes: 2 * gb)],
                            memory: memory(used: 52 * gb, wired: 41 * gb,
                                           processes: [llama, browser, macService]), at: now)
        let llamaSample = llamaHistory.samples.last!
        precondition(llamaSample.standaloneModelRows.map(\.bytes) == [40 * gb], "llama-server 매핑 램이 누락됐어요")
        precondition(llamaSample.ram?.system == 3 * gb, "llama-server 고정 램이 macOS로 떠넘겨졌어요")
        precondition((llamaSample.ram?.models ?? 0) >= 35 * gb && llamaSample.ram?.used == 52 * gb)
        checkStandaloneModelServers(browser: browser, macService: macService)
        let webHelper = ProcessMemory(id: 950, title: "웹 콘텐츠", bytes: gb, appID: "com.apple.WebKit.WebContent",
                                      executablePath: "/System/Library/Frameworks/WebKit.framework/XPCServices/com.apple.WebKit.WebContent.xpc/Contents/MacOS/com.apple.WebKit.WebContent")
        precondition(!webHelper.isMacSystemProcess && webHelper.ramListKey == "pid-950")
        var earlierStatistics = UsageHistory(began: now)
        let hour = UsageHistory.hour(now)
        earlierStatistics.hours[hour, default: UsageHour()].peakRAM = 60 * gb
        earlierStatistics.recordRAM(appsSample.ram!, at: now)
        let summary = earlierStatistics.summarize(Calendar.current.dateInterval(of: .hour, for: now)!)
        precondition(summary.peakRAM == 60 * gb && summary.peakBreakdown?.models == 14 * gb)
        checkUsageScoreAndComfyDuration()
        aliases.append(shared, at: now.addingTimeInterval(3))
        precondition(aliases.samples.last?.ram == nil && aliases.totalRAM == 64 * gb)

        let first = IdleProgram(id: .init(pid: 100, launched: now), bundle: "test.first", title: "First", bytes: 0, lastUsed: 0)
        let second = IdleProgram(id: .init(pid: 200, launched: now), bundle: "test.second", title: "Second", bytes: 0, lastUsed: 0)
        let chosen = Set([first.id])
        precondition(GPUBoostAppScope.keep.closing([first, second], selected: chosen).isEmpty)
        precondition(GPUBoostAppScope.selected.closing([first, second], selected: chosen).map(\.id) == [first.id])
        precondition(GPUBoostAppScope.all.closing([first, second], selected: chosen).map(\.id) == [first.id, second.id])
        precondition(GPUBoostAppScope.all.idleMinutes(30) == nil && GPUBoostAppScope.selected.idleMinutes(30) == 30)
        precondition(history.sample(near: now.addingTimeInterval(-150)) != nil)
        let firstImage = history.intervals.first { $0.work.kind == .image }!
        precondition(firstImage.start == now.addingTimeInterval(-225) && firstImage.end == now.addingTimeInterval(-135))
        precondition(history.intervals.first { $0.work.kind == .video }?.work.title.contains("Wan2.2") == true)
        precondition(AIWorkKind.classify(WorkRow(id: "q", title: "영상을 주제로 이야기", activity: .working), provider: .splash) == .chat)
        precondition(AIWorkKind.classify(WorkRow(id: "x", title: "MLX 작업", activity: .working), provider: .mlxServe) == .other)
        precondition(AIWorkKind.classify(WorkRow(id: "x", title: "flux", detail: "이미지 모델", activity: .working), provider: .mlxServe) == .image)

        var gaps = AIActivityHistory()
        gaps.append(readings(25), at: now.addingTimeInterval(-60))
        gaps.append(readings(26), at: now)
        precondition(gaps.intervals.filter { $0.work.kind == .image }.count == 2)
        precondition(gaps.sample(near: now.addingTimeInterval(-30)) == nil)
        gaps.append(readings(100), at: now.addingTimeInterval(360))
        precondition(gaps.samples.count == 1)
        var unknown = AIActivityHistory()
        unknown.append([ServerReading(id: .splash, detail: "", activity: .offline)], memory: memory(), at: now)
        precondition(unknown.samples[0].bytes == nil && unknown.samples[0].ram?.models == 0 && unknown.intervals.isEmpty)
        var quiet = AIActivityHistory()
        for step in 0...100 {
            quiet.append(readings(100), memory: memory(), at: now.addingTimeInterval(Double(step - 100) * 3))
        }
        precondition(quiet.intervals.isEmpty && Set(quiet.samples.compactMap(\.bytes)).count == 1)

        try draw(AIActivityChart(history: history), name: "activity-dark", dark: true, width: 370, directory: directory)
        try draw(AIActivityChart(history: history), name: "activity-light", dark: false, width: 370, directory: directory)
        try draw(AIActivityChart(history: quiet), name: "activity-idle", dark: true, width: 370, directory: directory)
        try draw(AIActivityChart(history: unknown), name: "activity-offline", dark: true, width: 370, directory: directory)
        let model = DashboardModel(historyURL: nil, preferences: nil)
        try draw(GPUBoostSheet(model: model), name: "boost-manual", dark: true, width: 495, directory: directory)
        model.memory = memory()
        for step in 0...100 { model.sampleAIActivity(readings(step), at: now.addingTimeInterval(Double(step - 100) * 3)) }
        model.servers = readings(100)
        try draw(CompactPanel(model: model) {}, name: "popup", dark: true, width: CompactPanel.width, directory: directory)
        model.servers = readings(70)
        model.sampleAIActivity(readings(70), at: now.addingTimeInterval(3))
        try draw(CompactPanel(model: model) {}, name: "popup-busy", dark: true, width: CompactPanel.width, directory: directory)
        try draw(Dashboard(model: model), name: "full", dark: true, width: 1000, height: 760, directory: directory)
        print("AI 램 합계, 용도 분류, 실제 구간 경계, 관측 공백, 유휴·연결 끊김, 5분 보존, 밝음·어두움 화면 검증 통과")
    }

    static func checkUsageScoreAndComfyDuration() {
        let dayInterval = Calendar.current.dateInterval(of: .day, for: now)!
        let dayStart = dayInterval.start

        // 1. GenerationReceipt clamping & validation
        precondition(GenerationReceipt(id: "neg", finished: dayStart, seconds: -5, kind: .image).seconds == 0)
        precondition(GenerationReceipt(id: "max", finished: dayStart, seconds: 5000, kind: .video).seconds == 3600)
        precondition(GenerationReceipt(id: "nan", finished: dayStart, seconds: .nan, kind: .image).seconds == 0)

        // 2. ComfyGenerationHistory.receipt extracts real seconds from execution_start -> execution_success
        let promptID = "12345678-1234-1234-1234-123456789abc"
        let startedAt = dayStart.addingTimeInterval(10)
        let finishedAt = dayStart.addingTimeInterval(55) // 45s duration
        let nodes: [String: [String: Any]] = [
            "1": ["class_type": "KSampler", "inputs": ["steps": 20, "denoise": 1.0] as [String: Any]],
            "2": ["class_type": "VAEDecode", "inputs": ["samples": ["1", 0] as [Any]]],
            "3": ["class_type": "SaveImage", "inputs": ["images": ["2", 0] as [Any]]]
        ]
        let record: [String: Any] = [
            "prompt": [1, promptID, nodes, [:], ["3"]],
            "outputs": ["3": ["images": [["type": "output", "filename": "render.png"]]]],
            "status": [
                "status_str": "success",
                "completed": true,
                "messages": [
                    ["execution_start", ["prompt_id": promptID, "timestamp": startedAt.timeIntervalSince1970 * 1000]],
                    ["execution_cached", ["prompt_id": promptID, "nodes": [String]()]],
                    ["execution_success", ["prompt_id": promptID, "timestamp": finishedAt.timeIntervalSince1970 * 1000]]
                ]
            ]
        ]
        let receipt = ComfyGenerationHistory.receipt(id: promptID, record: record)
        precondition(receipt != nil, "ComfyUI 완료 기록 파싱 실패")
        precondition(receipt!.kind == .image && abs(receipt!.seconds - 45) < 0.001, "ComfyUI 생성 시간 추출 실패")

        // 3. UsageHistory.accept(..., source: .comfy) adds duration to confirmedSeconds and lifetimeConfirmedSeconds
        var comfyUsage = UsageHistory(began: dayStart)
        comfyUsage.resetUnverifiedTotals()
        comfyUsage.accept([], at: dayStart, source: .comfy)
        precondition(comfyUsage.score(in: dayInterval, now: dayStart.addingTimeInterval(3600)) == nil,
                     "관측·작업이 모두 없으면 점수가 nil이어야 해요")
        comfyUsage.accept([receipt!], at: dayStart.addingTimeInterval(60), source: .comfy)
        precondition(comfyUsage.lifetimeCompleted == 1)
        precondition(abs(comfyUsage.lifetimeConfirmedSeconds - 45) < 0.001, "ComfyUI 누적 확인 시간 반영 실패")
        precondition(abs(comfyUsage.summarize(dayInterval).confirmedSeconds - 45) < 0.001, "ComfyUI 구간 확인 시간 반영 실패")

        // 4. UsageRecorder.observe marks completionCoverage when only ComfyUI is online with receipts
        var recorder = UsageRecorder()
        var recorded = UsageHistory(began: dayStart)
        recorded.resetUnverifiedTotals()
        var comfyOnlyHistory = AIActivityHistory()
        let comfyOnly = [
            ServerReading(id: .splash, detail: "", activity: .offline),
            ServerReading(id: .comfy, detail: "", activity: .idle, generationReceipts: [])
        ]
        comfyOnlyHistory.append(comfyOnly, at: dayStart)
        recorder.observe(comfyOnlyHistory.samples.last!, in: &recorded)
        comfyOnlyHistory.append(comfyOnly, at: dayStart.addingTimeInterval(10))
        recorder.observe(comfyOnlyHistory.samples.last!, in: &recorded)
        precondition(abs(recorded.summarize(dayInterval).completionCoverage - 10) < 0.001,
                     "ComfyUI 단독 관측 시 completionCoverage가 기록되어야 해요")

        // 5. UsageHistory.score tolerates multi-hour sleep/gap when confirmed work exists (1h observed + 15m work in 6h -> 50)
        var gapUsage = UsageHistory(began: dayStart)
        gapUsage.resetUnverifiedTotals()
        gapUsage.accept([], at: dayStart, source: .comfy)
        gapUsage.recordInterval(from: dayStart, to: dayStart.addingTimeInterval(3600), kinds: [], completionSource: true)
        let fifteenMinutes = GenerationReceipt(id: "comfy:gap-work", finished: dayStart.addingTimeInterval(3600),
                                               seconds: 900, kind: .video)
        gapUsage.accept([fifteenMinutes], at: dayStart.addingTimeInterval(3600), source: .comfy)
        let sixHoursLater = dayStart.addingTimeInterval(6 * 3600)
        precondition(gapUsage.score(in: dayInterval, now: sixHoursLater) == 50,
                     "장시간 절전·공백 후에도 확인된 작업이 있으면 점수가 계산되어야 해요")

        // 6. Zero confirmed work: >= 10m coverage -> 0, brief coverage (< 10m in 6h) -> nil
        var idleLong = UsageHistory(began: dayStart)
        idleLong.resetUnverifiedTotals()
        idleLong.accept([], at: dayStart, source: .comfy)
        idleLong.recordInterval(from: dayStart, to: dayStart.addingTimeInterval(600), kinds: [], completionSource: true)
        precondition(idleLong.score(in: dayInterval, now: sixHoursLater) == 0,
                     "10분 이상 관측됐고 작업이 0이면 0점이어야 해요")

        var idleBrief = UsageHistory(began: dayStart)
        idleBrief.resetUnverifiedTotals()
        idleBrief.accept([], at: dayStart, source: .comfy)
        idleBrief.recordInterval(from: dayStart, to: dayStart.addingTimeInterval(120), kinds: [], completionSource: true)
        precondition(idleBrief.score(in: dayInterval, now: sixHoursLater) == nil,
                     "관측이 10분 미만이고 작업이 0이면 nil이어야 해요")
    }

    static func checkStandaloneModelServers(browser: ProcessMemory, macService: ProcessMemory) {
        // 1. ProcessMemory.standaloneModelHint(arguments:)
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "--model", "/path/to/Qwen4-35B-A3B-Q8_0.gguf", "--alias", "Qwen4-Alias"
        ]) == "Qwen4-Alias", "--alias가 --model보다 우선되어야 해요")
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "--alias=Qwen4-Inline", "-m", "other.gguf"
        ]) == "Qwen4-Inline")
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "-a", "ShortAlias", "--model=/path/model.gguf"
        ]) == "ShortAlias")
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "--model", "/path/to/Qwen4-35B-A3B-Q8_0.gguf"
        ]) == "Qwen4-35B-A3B-Q8_0")
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "-m", "model.gguf"
        ]) == "model")
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "--model=/path/model.gguf"
        ]) == "model")
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "--alias", "--port", "8080", "--model", "/models/weights.safetensors"
        ]) == "weights", "하이픈으로 시작하는 잘못된 --alias 값은 무시하고 --model로 폴백해야 해요")
        let longName = String(repeating: "a", count: 80)
        precondition(ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "--model", "/models/\(longName).bin"
        ])?.count == 60, "모델 힌트 길이는 60자로 제한되어야 해요")
        precondition(ProcessMemory.standaloneModelHint(arguments: ["ollama", "serve"]) == nil)

        // 2. standaloneModelRows detail, idle -> working activity, and timeline intervals
        let hint = ProcessMemory.standaloneModelHint(arguments: [
            "llama-server", "--model", "/path/to/Qwen4-35B-A3B-Q8_0.gguf"
        ])
        var llama = ProcessMemory(id: 926, title: "llama-server", bytes: 4 * gb, appID: nil,
                                  executablePath: "/opt/homebrew/bin/llama-server",
                                  cpuTime: 10.0, startedAt: 500, residentBytes: 36 * gb,
                                  modelHint: hint)
        var history = AIActivityHistory()
        history.append([], memory: memory(used: 54 * gb, wired: 38 * gb,
                                          processes: [llama, browser, macService]), at: now)
        let idleSample = history.samples.last!
        precondition(idleSample.standaloneModelRows.map(\.title) == ["llama-server"])
        precondition(idleSample.standaloneModelRows.map(\.detail) == ["Qwen4-35B-A3B-Q8_0"],
                     "standaloneModelRows에 모델 힌트가 담겨야 해요")
        precondition(idleSample.standaloneModelRows.first?.active == false)
        precondition(idleSample.work.isEmpty)
        precondition(history.currentActivity(.chat) == .idle,
                     "유휴 상태의 단독 llama-server는 대화 레인에서 .idle로 표시되어야 해요")
        precondition(idleSample.bytes == 36 * gb, "단독 모델 서버 램이 중복 합산되면 안 돼요")
        precondition(idleSample.ram?.system == 3 * gb && idleSample.ram?.used == 54 * gb)

        // Simulate CPU work on llama-server (0.6s CPU over 3s = 20% >= 2% threshold)
        llama.cpuTime += 0.6
        history.append([], memory: memory(used: 54 * gb, wired: 38 * gb,
                                          processes: [llama, browser, macService]), at: now.addingTimeInterval(3))
        let busySample = history.samples.last!
        precondition(busySample.standaloneModelRows.first?.active == true)
        precondition(history.currentActivity(.chat) == .working,
                     "CPU 사용이 감지된 llama-server는 .working으로 표시되어야 해요")
        precondition(history.intervals.contains {
            $0.work.kind == .chat && $0.work.activity == .working &&
                $0.work.title == "llama-server · Qwen4-35B-A3B-Q8_0"
        }, "단독 모델 서버의 활성 작업이 타임라인 구간에 기록되어야 해요")
        precondition(busySample.bytes == 36 * gb)
        precondition(busySample.ram?.used == 54 * gb)
    }

    static func readings(_ step: Int) -> [ServerReading] {
        let chatting = (5..<39).contains(step) || (55..<74).contains(step)
        let imaging = (25..<55).contains(step)
        let video = (62..<90).contains(step)
        let splash = ServerReading(id: .splash, detail: "개인 1 · 봇 3", activity: chatting ? .working : .idle,
            bytes: (chatting ? 22 : 2) * gb,
            models: [WorkRow(id: "model", title: "Qwen3.8-27B", activity: chatting ? .working : .idle)],
            jobs: chatting ? [WorkRow(id: "chat", title: "봇 1 · 예시 봇", activity: .working,
                                     observedModels: ["Qwen3.8-27B"], conversationTitle: "노래 제목과 장면 구상하기")] : [])
        var jobs: [WorkRow] = []
        if imaging { jobs.append(WorkRow(id: "image", title: "이미지 작업 · 앨범 표지", activity: .working, observedModels: ["FLUX.1-dev"])) }
        if video { jobs.append(WorkRow(id: "video", title: "영상 작업 · 뮤직비디오", activity: .working, observedModels: ["Wan2.2-S2V"])) }
        let bytes: UInt64 = video ? 18 * gb + UInt64(step % 5) * gb / 2 : imaging ? 10 * gb + UInt64(step % 7) * gb / 4 : 0
        return [splash, ServerReading(id: .comfy, detail: "이미지·영상 생성", activity: jobs.isEmpty ? .idle : .working, bytes: bytes, jobs: jobs)]
    }

    static func memory(used: UInt64 = 41 * gb, wired: UInt64 = 5 * gb, processes: [ProcessMemory] = [
        ProcessMemory(id: 600, title: "Browser", bytes: 12 * gb, appID: "test.browser",
                      executablePath: "/Applications/Browser.app/Contents/MacOS/Browser"),
        ProcessMemory(id: 601, title: "WindowServer", bytes: 3 * gb, appID: nil,
                      executablePath: "/System/Library/PrivateFrameworks/SkyLight.framework/Resources/WindowServer")
    ]) -> MemoryReading {
        MemoryReading(total: 64 * gb, used: used, wired: wired, compressed: 3 * gb,
                      swap: 2 * gb, swapIn: gb, swapOut: 2 * gb, pressure: 1, processes: processes)
    }

    @MainActor static func draw<V: View>(_ content: V, name: String, dark: Bool, width: CGFloat,
                                         height: CGFloat? = nil, directory: URL) throws {
        let view = NSHostingView(rootView: content.padding(name.hasPrefix("activity") ? 14 : 0).background(Color(nsColor: .windowBackgroundColor)))
        view.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        let frame = NSRect(x: 0, y: 0, width: width, height: height ?? view.fittingSize.height.rounded(.up))
        let window = NSWindow(contentRect: frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.appearance = view.appearance
        window.contentView = view
        view.frame = frame
        view.layoutSubtreeIfNeeded()
        guard let bitmap = view.bitmapImageRepForCachingDisplay(in: frame) else { fatalError("렌더링 실패") }
        view.cacheDisplay(in: frame, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else { fatalError("PNG 실패") }
        try png.write(to: directory.appendingPathComponent(name + ".png"))
        print(name, frame.width, frame.height)
    }
}
