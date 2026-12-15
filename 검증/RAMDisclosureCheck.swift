import AppKit
import SwiftUI

// swiftc -D AIRAM_TESTING Sources/*.swift 검증/RAMDisclosureCheck.swift -lsqlite3 -o /tmp/RAMDisclosureCheck
@main @MainActor enum RAMDisclosureCheck {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { exit(await check() ? 0 : 1) }
        app.run()
    }

    static func check() async -> Bool {
        let model = DashboardModel(historyURL: nil, preferences: nil)
        let gb: UInt64 = 1 << 30
        let apps = (1...4).map { n in
            ProcessMemory(id: Int32(n + 700), title: "App \(n)", bytes: gb, appID: "example.app\(n)")
        }
        let system = ProcessMemory(id: 601, title: "WindowServer", bytes: 3 * gb, appID: nil,
            executablePath: "/System/Library/PrivateFrameworks/SkyLight.framework/Resources/WindowServer")
        model.memory = MemoryReading(total: 64 * gb, used: 30 * gb, wired: 5 * gb, compressed: 3 * gb,
            swap: 0, swapIn: 0, swapOut: 0, pressure: 1, processes: apps + [system])
        model.servers = [ServerReading(id: .splash, detail: "", activity: .idle, bytes: 2 * gb,
            models: [WorkRow(id: "test", title: "Model", activity: .idle)])]
        model.sampleAIActivity(model.servers)
        let state = QuickPanelState()
        let panel = NSPanel(contentRect: NSRect(x: 20, y: 20, width: 420, height: 720),
                            styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.appearance = NSAppearance(named: .darkAqua)
        panel.isReleasedWhenClosed = false
        panel.hidesOnDeactivate = false
        defer { panel.close() }
        let host = NSHostingController(rootView: CompactPanel(model: model, state: state, resize: {
            guard let view = panel.contentView else { return }
            view.layoutSubtreeIfNeeded()
            let h = min(view.fittingSize.height, state.maximumHeight)
            if h > 0 && h != panel.frame.height {
                panel.setFrame(NSRect(x: 20, y: 740 - h, width: 420, height: h), display: true)
            }
        }, openSettings: {}, openBoost: {}) {})
        host.sizingOptions = [.preferredContentSize]
        panel.contentViewController = host
        panel.orderBack(nil)
        try? await Task.sleep(for: .milliseconds(550))

        func click(_ x: CGFloat, _ y: CGFloat) {
            let point = CGPoint(x: x, y: panel.frame.height - y)
            for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
                let event = NSEvent.mouseEvent(with: type, location: point, modifierFlags: [],
                    timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: panel.windowNumber,
                    context: nil, eventNumber: 1, clickCount: 1, pressure: 1)!
                NSApp.postEvent(event, atStart: false)
            }
        }
        func sample(_ x: CGFloat, _ y: CGFloat = 146) async -> [Int] {
            var heights = [Int(state.contentHeight ?? 0)]
            click(x,y)
            for _ in 0..<33 {
                try? await Task.sleep(for: .milliseconds(17))
                let height = Int(state.contentHeight ?? 0)
                if heights.last != height { heights.append(height) }
            }
            print(heights)
            return heights
        }
        let reduced = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        let initial = Int(state.contentHeight ?? 0)
        var passed = initial > 0
        for x: CGFloat in [155, 250, 345] {
            let open = await sample(x)
            let close = await sample(x)
            let limit = reduced ? 2 : 5
            if (reduced && (open.count != 2 || close.count != 2)) || open.count < limit || close.count < limit || open.last! <= initial ||
               close.last != initial || open != open.sorted() || close != close.sorted(by: >) { passed = false }
        }
        // Switch while open, close with the list button, then reverse mid-fold.
        let first = await sample(155)
        let other = await sample(250)
        let last = await sample(345)
        let dismissed = await sample(384, 346)
        if other.last! <= first.last! || last.last! >= other.last! || dismissed.last != initial {
            passed = false
        }
        _ = await sample(155)
        click(155, 146)
        try? await Task.sleep(for: .milliseconds(110))
        let reopened = await sample(155)
        if reopened.last != first.last { passed = false }
        print("RAM disclosure", passed ? "PASS" : "FAIL", "reduce motion", reduced)
        return passed
    }
}
