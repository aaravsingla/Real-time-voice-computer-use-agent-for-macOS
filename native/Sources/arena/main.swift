import AppKit

// Blinker Arena: a deterministic, adversarial test app for benchmarking computer-use agents.
//
// * Every button press / text submission is logged to stdout with a CLOCK_UPTIME_RAW timestamp,
//   which is the ground truth "the action landed" moment for latency measurements.
// * The benchmark drives it over stdin: reset, shuffle buttons (UI changes mid-generation),
//   pop a modal over the target, rename buttons, toggle a 60 FPS animation (frame-rate pressure).

@inline(__always) func nowMs() -> Double { Double(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)) / 1_000_000.0 }

let outLock = NSLock()
func emit(_ o: [String: Any]) {
    var o = o
    if o["t"] == nil { o["t"] = nowMs() }
    guard let d = try? JSONSerialization.data(withJSONObject: o) else { return }
    outLock.lock(); FileHandle.standardOutput.write(d); FileHandle.standardOutput.write(Data([10])); outLock.unlock()
}

class FlippedView: NSView { override var isFlipped: Bool { true } }

/// Constantly animating "live metrics" strip. Produces real dirty rects every frame.
final class TickerView: NSView {
    var phase = 0.0
    var running = true
    // Built once: rebuilding font attributes 60 times a second crashed CoreText after ~10 minutes.
    static let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.monospacedSystemFont(ofSize: 11, weight: .regular),
                                                       .foregroundColor: NSColor(white: 0.7, alpha: 1)]
    override var isFlipped: Bool { true }
    override func draw(_ r: NSRect) {
        NSColor(calibratedWhite: 0.11, alpha: 1).setFill(); bounds.fill()
        let p = NSBezierPath()
        let n = 120
        for i in 0...n {
            let x = bounds.width * CGFloat(i) / CGFloat(n)
            let v = sin(Double(i) * 0.18 + phase) * 0.5 + sin(Double(i) * 0.05 + phase * 0.7) * 0.35
            let y = bounds.midY - CGFloat(v) * bounds.height * 0.38
            i == 0 ? p.move(to: NSPoint(x: x, y: y)) : p.line(to: NSPoint(x: x, y: y))
        }
        NSColor(calibratedRed: 0.35, green: 0.75, blue: 1, alpha: 1).setStroke(); p.lineWidth = 2; p.stroke()
        let s = String(format: "live throughput  %.1f k/s", 40 + 12 * sin(phase * 0.9)) as NSString
        s.draw(at: NSPoint(x: 10, y: 6), withAttributes: TickerView.attrs)
    }
}

final class ModalView: FlippedView {
    let box = FlippedView()
    let title = NSTextField(labelWithString: "")
    let dismiss = NSButton(title: "Dismiss", target: nil, action: nil)
    var onDismiss: (() -> Void)?
    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = NSColor(white: 0, alpha: 0.35).cgColor
        box.wantsLayer = true
        box.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
        box.layer?.cornerRadius = 12
        addSubview(box)
        title.font = .systemFont(ofSize: 15, weight: .semibold)
        box.addSubview(title)
        dismiss.bezelStyle = .rounded
        dismiss.target = self; dismiss.action = #selector(tap)
        box.addSubview(dismiss)
        setAccessibilityRole(.group)
        setAccessibilityLabel("Dialog")
    }
    required init?(coder: NSCoder) { fatalError() }
    func layoutBox() {
        box.frame = NSRect(x: bounds.midX - 200, y: bounds.midY - 70, width: 400, height: 140)
        title.frame = NSRect(x: 20, y: 24, width: 360, height: 24)
        dismiss.frame = NSRect(x: 280, y: 90, width: 100, height: 32)
    }
    @objc func tap() { emit(["ev": "click", "label": "Dismiss"]); onDismiss?() }
    override func mouseDown(with event: NSEvent) { emit(["ev": "blocked_click"]) }   // swallow clicks behind
    override func hitTest(_ point: NSPoint) -> NSView? { super.hitTest(point) ?? self }
}

final class Arena: NSObject, NSApplicationDelegate, NSTextFieldDelegate {
    var window: NSWindow!
    let root = FlippedView()
    var buttons: [NSButton] = []
    var slots: [NSRect] = []
    let toField = NSTextField()
    let msgField = NSTextField()
    let searchField = NSSearchField()
    var checks: [NSButton] = []
    let status = NSTextField(labelWithString: "Ready")
    let heading = NSTextField(labelWithString: "Blinker Arena · Inbox")
    let ticker = TickerView()
    var modal: ModalView?
    var animTimer: Timer?
    var rng = SystemRandomNumberGenerator()

    static let labels = ["Compose", "Archive", "Snooze", "Save", "Cancel", "Send",
                         "Refresh", "Settings", "Reply", "Forward", "Export", "Share"]

    func applicationDidFinishLaunching(_ n: Notification) {
        let W: CGFloat = 960, H: CGFloat = 640
        let screen = NSScreen.main!.frame
        window = NSWindow(contentRect: NSRect(x: (screen.width - W) / 2, y: (screen.height - H) / 2, width: W, height: H),
                          styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        window.title = "Blinker Arena"
        window.contentView = root
        root.frame = NSRect(x: 0, y: 0, width: W, height: H)

        heading.font = .systemFont(ofSize: 22, weight: .bold)
        heading.frame = NSRect(x: 28, y: 20, width: 500, height: 30)
        root.addSubview(heading)

        searchField.placeholderString = "Search mail"
        searchField.frame = NSRect(x: 640, y: 22, width: 290, height: 28)
        searchField.setAccessibilityLabel("Search mail")
        root.addSubview(searchField)

        // 12 button slots: 2 rows x 6 columns.
        for r in 0..<2 {
            for c in 0..<6 {
                slots.append(NSRect(x: 28 + CGFloat(c) * 150, y: 74 + CGFloat(r) * 54, width: 134, height: 36))
            }
        }
        for (i, l) in Self.labels.enumerated() {
            let b = NSButton(title: l, target: self, action: #selector(pressed(_:)))
            b.bezelStyle = .rounded
            b.controlSize = .large
            b.frame = slots[i]
            root.addSubview(b)
            buttons.append(b)
        }

        let toLabel = NSTextField(labelWithString: "To")
        toLabel.frame = NSRect(x: 28, y: 200, width: 80, height: 22); root.addSubview(toLabel)
        toField.placeholderString = "Recipient"
        toField.setAccessibilityLabel("Recipient")
        toField.frame = NSRect(x: 110, y: 196, width: 520, height: 28); root.addSubview(toField)

        let msgLabel = NSTextField(labelWithString: "Message")
        msgLabel.frame = NSRect(x: 28, y: 246, width: 80, height: 22); root.addSubview(msgLabel)
        msgField.placeholderString = "Message body"
        msgField.setAccessibilityLabel("Message body")
        msgField.frame = NSRect(x: 110, y: 242, width: 520, height: 28)
        msgField.target = self; msgField.action = #selector(submitted(_:))
        root.addSubview(msgField)

        for (i, l) in ["Notify me", "Mark important", "Request read receipt"].enumerated() {
            let cb = NSButton(checkboxWithTitle: l, target: self, action: #selector(pressed(_:)))
            cb.frame = NSRect(x: 680, y: 196 + CGFloat(i) * 30, width: 250, height: 24)
            root.addSubview(cb); checks.append(cb)
        }

        ticker.frame = NSRect(x: 28, y: 320, width: 904, height: 150)
        root.addSubview(ticker)

        status.frame = NSRect(x: 28, y: 600, width: 900, height: 22)
        status.textColor = .secondaryLabelColor
        root.addSubview(status)

        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        setAnim(true)
        emit(["ev": "ready", "pid": getpid(), "frame": [window.frame.minX, screen.height - window.frame.maxY, W, H]])
    }

    func setAnim(_ on: Bool) {
        animTimer?.invalidate(); animTimer = nil
        ticker.running = on
        guard on else { return }
        animTimer = Timer.scheduledTimer(withTimeInterval: 1.0 / 60.0, repeats: true) { [weak self] _ in
            guard let self else { return }
            self.ticker.phase += 0.08
            self.ticker.needsDisplay = true
        }
        RunLoop.main.add(animTimer!, forMode: .common)
    }

    @objc func pressed(_ b: NSButton) {
        var o: [String: Any] = ["ev": "click", "label": b.title]
        if b.title == "Send" { o["to"] = toField.stringValue; o["message"] = msgField.stringValue }
        if checks.contains(b) { o["checked"] = b.state == .on }
        status.stringValue = "Last action: \(b.title)"
        emit(o)
    }

    @objc func submitted(_ f: NSTextField) {
        emit(["ev": "submit", "field": "Message body", "value": f.stringValue])
    }

    func shuffle() {
        var idx = Array(0..<slots.count)
        repeat { idx.shuffle(using: &rng) } while idx.enumerated().contains(where: { $0.offset == $0.element })
        for (i, b) in buttons.enumerated() { b.frame = slots[idx[i]] }
        emit(["ev": "shuffled", "layout": Dictionary(uniqueKeysWithValues: buttons.map { ($0.title, [$0.frame.midX, $0.frame.midY]) })])
    }

    func showModal(_ text: String) {
        modal?.removeFromSuperview()
        let m = ModalView(frame: root.bounds)
        m.title.stringValue = text
        m.layoutBox()
        m.onDismiss = { [weak self, weak m] in m?.removeFromSuperview(); if self?.modal === m { self?.modal = nil } }
        root.addSubview(m)
        modal = m
        emit(["ev": "modal_shown", "text": text])
    }

    func reset() {
        modal?.removeFromSuperview(); modal = nil
        for (i, b) in buttons.enumerated() { b.frame = slots[i]; b.title = Self.labels[i]; b.isEnabled = true }
        toField.stringValue = ""; msgField.stringValue = ""; searchField.stringValue = ""
        for c in checks { c.state = .off }
        status.stringValue = "Ready"
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        window.makeFirstResponder(nil)
    }

    func state() -> [String: Any] {
        ["to": toField.stringValue, "message": msgField.stringValue, "search": searchField.stringValue,
         "checks": Dictionary(uniqueKeysWithValues: checks.map { ($0.title, $0.state == .on) }),
         "modal": modal != nil, "frontmost": NSApp.isActive]
    }

    func run(_ c: [String: Any]) {
        let id = c["id"]
        switch c["cmd"] as? String ?? "" {
        case "reset": reset()
        case "shuffle": shuffle()
        case "modal": showModal(c["text"] as? String ?? "Your session is about to expire")
        case "anim": setAnim((c["on"] as? Bool) ?? true)
        case "rename":
            if let from = c["from"] as? String, let to = c["to"] as? String, let b = buttons.first(where: { $0.title == from }) {
                b.title = to; emit(["ev": "renamed", "from": from, "to": to])
            }
        case "disable":
            if let l = c["label"] as? String { buttons.first(where: { $0.title == l })?.isEnabled = false }
        case "focus": window.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps: true)
        case "at":
            let delay = (c["delay_ms"] as? Double) ?? 0
            if let inner = c["do"] as? [String: Any] {
                DispatchQueue.main.asyncAfter(deadline: .now() + delay / 1000) { self.run(inner) }
            }
        case "state": emit(["ev": "state", "id": id ?? NSNull(), "state": state()]); return
        case "quit": NSApp.terminate(nil)
        default: break
        }
        if id != nil { emit(["ev": "ack", "id": id!]) }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let arena = Arena()
app.delegate = arena
Thread.detachNewThread {
    while let line = readLine() {
        guard let d = line.data(using: .utf8), let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { continue }
        DispatchQueue.main.async { arena.run(o) }
    }
}
app.run()
