import AppKit

/// Transparent, click-through, capture-excluded overlay: ghost cursor on the target the model
/// is about to hit, red X on stale actions that were dropped, and a live transcript/latency pill.
final class Overlay {
    static let shared = Overlay()
    private var window: NSWindow?
    private let view = OverlayView()

    func show() {
        DispatchQueue.main.async {
            if self.window != nil { return }
            guard let screen = NSScreen.main else { return }
            let w = NSWindow(contentRect: screen.frame, styleMask: .borderless, backing: .buffered, defer: false)
            w.isOpaque = false
            w.backgroundColor = .clear
            w.level = .screenSaver
            w.ignoresMouseEvents = true
            w.hasShadow = false
            w.sharingType = .none             // never appears in screen capture => never feeds back into perception
            w.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenAuxiliary]
            self.view.frame = NSRect(origin: .zero, size: screen.frame.size)
            w.contentView = self.view
            w.orderFrontRegardless()
            self.window = w
        }
    }

    func hide() { DispatchQueue.main.async { self.window?.orderOut(nil); self.window = nil } }

    /// state: aim | hit | stale | spec
    func mark(_ p: CGPoint, state: String, label: String) {
        DispatchQueue.main.async { self.view.addMark(p, state, label) }
    }

    func status(transcript: String?, volatile: Bool, badge: String?, mode: String?) {
        DispatchQueue.main.async {
            if let t = transcript { self.view.transcript = t; self.view.volatile = volatile }
            if let b = badge { self.view.badge = b }
            if let m = mode { self.view.mode = m }
            self.view.needsDisplay = true
        }
    }
}

final class OverlayView: NSView {
    struct Mark { let p: CGPoint; let state: String; let label: String; let born: Double }
    var marks: [Mark] = []
    var transcript = ""
    var volatile = false
    var badge = ""
    var mode = "blinker"
    private var timer: Timer?

    override var isFlipped: Bool { true }   // top-left origin == AX/CGEvent space

    func addMark(_ p: CGPoint, _ s: String, _ l: String) {
        marks.removeAll { hypot($0.p.x - p.x, $0.p.y - p.y) < 4 && $0.state == "aim" && s != "aim" }
        marks.append(Mark(p: p, state: s, label: l, born: nowMs()))
        if timer == nil {
            timer = Timer.scheduledTimer(withTimeInterval: 1.0 / 60.0, repeats: true) { [weak self] _ in
                guard let self else { return }
                let now = nowMs()
                self.marks.removeAll { now - $0.born > 900 }
                self.needsDisplay = true
                if self.marks.isEmpty { self.timer?.invalidate(); self.timer = nil }
            }
        }
        needsDisplay = true
    }

    // Fonts are created once: rebuilding them on every frame at 60 FPS eventually aborts inside CoreText
    // (the same crash the test app had in its ticker).
    static let tagFont = NSFont.monospacedSystemFont(ofSize: 12, weight: .semibold)
    static let modeFont = NSFont.monospacedSystemFont(ofSize: 13, weight: .bold)
    static let textFont = NSFont.systemFont(ofSize: 15, weight: .medium)

    override func draw(_ dirtyRect: NSRect) {
        let now = nowMs()
        for m in marks {
            let age = (now - m.born) / 900.0
            let alpha = CGFloat(max(0, 1 - age))
            let color: NSColor
            switch m.state {
            case "hit": color = NSColor(calibratedRed: 0.20, green: 0.85, blue: 0.45, alpha: alpha)
            case "stale": color = NSColor(calibratedRed: 1.0, green: 0.27, blue: 0.27, alpha: alpha)
            case "spec": color = NSColor(calibratedRed: 0.70, green: 0.50, blue: 1.0, alpha: alpha)
            default: color = NSColor(calibratedRed: 0.30, green: 0.65, blue: 1.0, alpha: alpha)
            }
            let r: CGFloat = m.state == "hit" ? 14 + CGFloat(age) * 26 : 18 - CGFloat(age) * 6
            let ring = NSBezierPath(ovalIn: NSRect(x: m.p.x - r, y: m.p.y - r, width: 2 * r, height: 2 * r))
            ring.lineWidth = 3
            color.setStroke(); ring.stroke()
            if m.state == "stale" {
                let x = NSBezierPath()
                x.move(to: NSPoint(x: m.p.x - 9, y: m.p.y - 9)); x.line(to: NSPoint(x: m.p.x + 9, y: m.p.y + 9))
                x.move(to: NSPoint(x: m.p.x + 9, y: m.p.y - 9)); x.line(to: NSPoint(x: m.p.x - 9, y: m.p.y + 9))
                x.lineWidth = 3; x.stroke()
            }
            let tag = "\(m.state.uppercased())  \(m.label)" as NSString
            tag.draw(at: NSPoint(x: m.p.x + r + 6, y: m.p.y - 9),
                     withAttributes: [.font: OverlayView.tagFont, .foregroundColor: color])
        }

        // transcript pill, bottom centre
        guard !transcript.isEmpty || !badge.isEmpty else { return }
        let text = NSMutableAttributedString()
        text.append(NSAttributedString(string: "● \(mode)  ", attributes: [
            .font: OverlayView.modeFont,
            .foregroundColor: NSColor(calibratedRed: 0.4, green: 0.8, blue: 1, alpha: 1)]))
        text.append(NSAttributedString(string: transcript, attributes: [
            .font: OverlayView.textFont,
            .foregroundColor: volatile ? NSColor(white: 1, alpha: 0.55) : NSColor.white]))
        if !badge.isEmpty {
            text.append(NSAttributedString(string: "   \(badge)", attributes: [
                .font: OverlayView.modeFont,
                .foregroundColor: NSColor(calibratedRed: 0.3, green: 0.95, blue: 0.55, alpha: 1)]))
        }
        let size = text.size()
        let w = min(bounds.width - 80, size.width + 32), h = size.height + 18
        let rect = NSRect(x: (bounds.width - w) / 2, y: bounds.height - h - 28, width: w, height: h)
        NSColor(white: 0.06, alpha: 0.82).setFill()
        NSBezierPath(roundedRect: rect, xRadius: h / 2, yRadius: h / 2).fill()
        text.draw(in: rect.insetBy(dx: 16, dy: 9))
    }
}
