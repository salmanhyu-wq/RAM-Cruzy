import SwiftUI

// Use the property wrapper even on command-line SDKs without the State macro plugin.
private typealias MotionFlag = SwiftUI.State<Bool>

// Only user-initiated disclosures should animate the panel height.
enum MonitorMotion {
    static let unfold = Animation.timingCurve(0.32, 0.10, 0.28, 1, duration: 0.42)
    static let fold = Animation.easeInOut(duration: 0.32)
    static let feedback = Animation.easeOut(duration: 0.14)
    static let selection = Animation.smooth(duration: 0.26)
    static let reading = Animation.easeInOut(duration: 0.32)
}

extension View {
    func monitorEntrance() -> some View { modifier(MonitorEntrance()) }

    func monitorNumber(_ value: Int) -> some View {
        modifier(MonitorNumber(value: value))
    }
}

private struct MonitorNumber: ViewModifier {
    let value: Int
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func body(content: Content) -> some View {
        content.monospacedDigit()
            .contentTransition(reduceMotion ? .identity : .numericText(value: Double(value)))
            .animation(reduceMotion ? nil : MonitorMotion.selection, value: value)
    }
}

private struct MonitorEntrance: ViewModifier {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @MotionFlag private var appeared = false

    func body(content: Content) -> some View {
        let settled = appeared || reduceMotion
        content
            .offset(y: settled ? 0 : 6)
            .opacity(settled ? 1 : 0.65)
            .animation(reduceMotion ? nil : MonitorMotion.selection, value: appeared)
            .onAppear { appeared = true }
    }
}

struct MonitorFeedback: ViewModifier {
    var pressed: Bool
    var tint = MonitorPalette.accent
    var radius: CGFloat = 6
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.isEnabled) private var enabled
    @MotionFlag private var hovering = false

    func body(content: Content) -> some View {
        let active = enabled && hovering
        let shape = RoundedRectangle(cornerRadius: radius, style: .continuous)
        content
            .overlay {
                shape.fill(tint.opacity(active ? 0.09 : 0))
                    .overlay(shape.strokeBorder(tint.opacity(active ? 0.45 : 0)))
                    .allowsHitTesting(false)
            }
            .opacity(enabled ? (pressed ? 0.80 : 1) : 0.42)
            .scaleEffect(pressed && enabled && !reduceMotion ? 0.975 : 1)
            .animation(reduceMotion ? nil : MonitorMotion.feedback, value: active)
            .animation(reduceMotion ? nil : MonitorMotion.feedback, value: pressed)
            .onHover { hovering = $0 }
    }
}

struct MonitorTileStyle: ButtonStyle {
    var tint = MonitorPalette.accent
    var radius: CGFloat = 6

    func makeBody(configuration: Configuration) -> some View {
        configuration.label.modifier(MonitorFeedback(pressed: configuration.isPressed, tint: tint, radius: radius))
    }
}

struct SidebarHighlight: View {
    var body: some View {
        RoundedRectangle(cornerRadius: 7, style: .continuous)
            .fill(LinearGradient(colors: [MonitorPalette.accent.opacity(0.17), MonitorPalette.surface],
                                 startPoint: .leading, endPoint: .trailing))
            .overlay(alignment: .leading) {
                Capsule().fill(MonitorPalette.accent).frame(width: 3, height: 16)
                    .shadow(color: MonitorPalette.accent.opacity(0.45), radius: 4)
            }
            .allowsHitTesting(false)
            .accessibilityHidden(true)
    }
}

struct MemoryLevel: View {
    let fraction: Double
    let pressure: Int32?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let tint = pressure == 2 || pressure == 4 ? pressureColor(pressure) : MonitorPalette.accent
        let level = min(1, max(0, fraction))
        GeometryReader { proxy in
            Capsule().fill(MonitorPalette.track)
                .overlay(alignment: .leading) {
                    Capsule()
                        .fill(LinearGradient(colors: [tint.opacity(0.52), tint],
                                             startPoint: .leading, endPoint: .trailing))
                        .frame(width: proxy.size.width * level)
                        .shadow(color: tint.opacity(0.35), radius: 3)
                        .animation(reduceMotion ? nil : MonitorMotion.reading, value: level)
                        .animation(reduceMotion ? nil : MonitorMotion.selection, value: pressure)
                }
        }
        .frame(maxWidth: 104).frame(height: 4)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}
