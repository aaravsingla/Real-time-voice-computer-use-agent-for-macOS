import AppKit
import ApplicationServices
import CoreGraphics

// blinkerd: the native half of Blinker. Speaks line-delimited JSON on stdin/stdout.
// Requests carry an "id"; replies echo it. Unsolicited events carry "ev".

func num(_ v: Any?) -> Double? { (v as? NSNumber)?.doubleValue }

func handleAct(_ id: Any?, _ c: [String: Any]) {
    let t0 = nowMs()
    let op = c["op"] as? String ?? "click"
    let verify = (c["verify"] as? Bool) ?? true
    var reply: [String: Any] = ["op": op]

    func stale(_ reason: String, _ extra: [String: Any] = [:]) {
        var r = reply; r["ok"] = false; r["stale"] = reason; r["exec_ms"] = nowMs() - t0
        for (k, v) in extra { r[k] = v }
        if let p = extra["at"] as? [Double] { Overlay.shared.mark(CGPoint(x: p[0], y: p[1]), state: "stale", label: reason) }
        Out.reply(id, r)
    }

    var point: CGPoint? = nil
    var target: Elem? = nil

    if let eid = c["eid"] as? String {
        guard let live = AXScanner.shared.resolveLive(eid) else { return stale("gone") }
        target = live.elem
        var center = live.frame.center
        // Toggles report a frame much wider than their hit area: aim at the box, not the middle.
        if ["AXCheckBox", "AXRadioButton", "AXSwitch"].contains(live.elem.role) && live.frame.width > live.frame.height * 2 {
            center = CGPoint(x: live.frame.minX + min(live.frame.height / 2 + 1, 12), y: live.frame.midY)
        }
        reply["frame"] = live.frame.arr
        reply["snap_frame"] = live.elem.frame.arr
        reply["moved"] = hypot(live.frame.midX - live.elem.frame.midX, live.frame.midY - live.elem.frame.midY)
        reply["rescanned"] = live.rescanned
        if let exp = c["expect"] as? String, !exp.isEmpty,
           live.label.lowercased() != exp.lowercased(), !live.label.lowercased().contains(exp.lowercased()) {
            return stale("label_changed", ["label": live.label, "at": [center.x, center.y]])
        }
        if !live.enabled { return stale("disabled", ["at": [center.x, center.y]]) }
        let screen = CGRect(origin: .zero, size: Capture.shared.displayPoints)
        if Capture.shared.displayPoints != .zero && !screen.contains(center) { return stale("offscreen") }
        if verify, ["click", "double", "right", "type"].contains(op), let hit = AXScanner.shared.hitTest(center) {
            var hp: pid_t = 0
            AXUIElementGetPid(hit, &hp)
            if hp != getpid() && !AXScanner.shared.sameOrRelated(hit, live.elem.ref) {
                // Something else is on top (modal, popover, toast).
                return stale("occluded", ["at": [center.x, center.y]])
            }
        }
        point = center
    } else if let x = num(c["x"]), let y = num(c["y"]) {
        point = CGPoint(x: x, y: y)
        if let sig = c["sig"] as? [Int], let r = c["sig_rect"] as? [Double], r.count == 4,
           let now = Capture.shared.cropSignature(CGRect(x: r[0], y: r[1], width: r[2], height: r[3])) {
            let diff = zip(sig, now).map { abs($0 - Int($1)) }.reduce(0, +) / max(1, sig.count)
            reply["pixel_diff"] = diff
            if diff > 18 { return stale("pixels_changed", ["at": [x, y]]) }
        }
    }
    reply["resolve_ms"] = nowMs() - t0
    let label = (c["expect"] as? String) ?? target?.label ?? op

    switch op {
    case "click", "double", "right":
        guard let p = point else { return stale("no_target") }
        Input.click(p, count: op == "double" ? 2 : 1, right: op == "right")
        Overlay.shared.mark(p, state: "hit", label: label)
    case "press":
        guard let t = target, AXScanner.shared.press(t.ref) else { return stale("press_failed") }
    case "type":
        let text = c["text"] as? String ?? ""
        let replace = (c["replace"] as? Bool) ?? false
        // Keystrokes go to whichever app is frontmost, not to the field we clicked. Make sure the target
        // app is frontmost before typing, or the text lands in some other window.
        var tpid: pid_t = 0
        if let t = target { AXUIElementGetPid(t.ref, &tpid) }
        if tpid != 0, NSWorkspace.shared.frontmostApplication?.processIdentifier != tpid {
            NSRunningApplication(processIdentifier: tpid)?.activate()
            let deadline = nowMs() + 300
            while NSWorkspace.shared.frontmostApplication?.processIdentifier != tpid && nowMs() < deadline { usleep(5000) }
            reply["activated_ms"] = nowMs() - t0
            if NSWorkspace.shared.frontmostApplication?.processIdentifier != tpid { return stale("not_frontmost") }
        }
        let before = target.flatMap { AXScanner.shared.value($0.ref) } ?? ""
        if let p = point { Input.click(p); Overlay.shared.mark(p, state: "hit", label: label); usleep(8000) }
        if let t = target { _ = AXScanner.shared.focus(t.ref) }
        if replace { _ = Input.key("cmd+a") }
        Input.type(text)
        // Read the field back: report what actually landed, and fall back to setting the value directly.
        if let t = target, !text.isEmpty {
            let want = replace ? text : before + text
            var got = AXScanner.shared.value(t.ref) ?? ""
            let deadline = nowMs() + 120
            while got != want && !got.contains(text) && nowMs() < deadline { usleep(4000); got = AXScanner.shared.value(t.ref) ?? "" }
            if got.contains(text) {
                reply["typed_via"] = "keys"
            } else if AXScanner.shared.setValue(t.ref, want) {
                reply["typed_via"] = "ax"
            } else {
                return stale("type_failed", ["value": got])
            }
        }
        if (c["submit"] as? Bool) ?? false { usleep(4000); _ = Input.key("return") }
    case "key":
        guard Input.key(c["keys"] as? String ?? "") else { return stale("bad_key") }
    case "scroll":
        Input.scroll(dx: Int(num(c["dx"]) ?? 0), dy: Int(num(c["dy"]) ?? -5), at: point)
    case "open":
        guard Input.openApp(c["app"] as? String ?? "") else { return stale("app_not_found") }
    case "move":
        if let p = point { Input.move(p); Overlay.shared.mark(p, state: "aim", label: label) }
    default:
        return stale("unknown_op")
    }
    reply["exec_ms"] = nowMs() - t0
    reply["t_exec"] = nowMs()
    if let p = point { reply["at"] = [p.x, p.y] }
    Out.reply(id, reply)
}

func snapshotReply(_ id: Any?, _ c: [String: Any]) {
    let t0 = nowMs()
    var r: [String: Any] = [:]
    if (c["ax"] as? Bool) ?? true {
        let pid = (c["pid"] as? NSNumber).map { pid_t($0.int32Value) }
        let s = AXScanner.shared.snapshot(pid: pid)
        r["app"] = s.app; r["pid"] = s.pid; r["ax_ms"] = s.ms; r["visited"] = s.visited
        r["elements"] = s.elems.map(AXScanner.json)
        r["sig"] = String(AXScanner.shared.lastSignature, radix: 16)
    }
    if (c["jpeg"] as? Bool) ?? false, let j = Capture.shared.jpeg(maxDim: (c["maxdim"] as? Int) ?? 1024,
                                                                   quality: num(c["quality"]) ?? 0.6) {
        r["jpeg"] = j.b64; r["img"] = [j.w, j.h]; r["frame_seq"] = j.seq; r["frame_age_ms"] = j.ageMs; r["enc_ms"] = j.encMs
    }
    let disp = Capture.shared.displayPoints == .zero ? (NSScreen.main?.frame.size ?? .zero) : Capture.shared.displayPoints
    r["display"] = [disp.width, disp.height]
    r["snap_ms"] = nowMs() - t0
    Out.reply(id, r)
}

func handle(_ c: [String: Any]) {
    let id = c["id"]
    let cmd = c["cmd"] as? String ?? ""
    switch cmd {
    case "ping":
        Out.reply(id, ["pong": true])
    case "perms":
        let prompt = (c["prompt"] as? Bool) ?? false
        let ax = AXScanner.shared.trusted(prompt: prompt)
        var screen = CGPreflightScreenCaptureAccess()
        if prompt && !screen { screen = CGRequestScreenCaptureAccess() }
        Out.reply(id, ["accessibility": ax, "screen": screen])
    case "capture_start":
        Task {
            do {
                let info = try await Capture.shared.start(fps: (c["fps"] as? Int) ?? 30, width: (c["width"] as? Int) ?? 1440)
                Out.reply(id, info)
            } catch { Out.reply(id, ["ok": false, "error": error.localizedDescription]) }
        }
    case "capture_stop":
        Task { await Capture.shared.stop(); Out.reply(id, [:]) }
    case "capture_stats":
        Out.reply(id, Capture.shared.stats)
    case "capture_announce":
        Capture.shared.announce = (c["on"] as? Bool) ?? true
        Out.reply(id, [:])
    case "snapshot":
        DispatchQueue.global(qos: .userInteractive).async { snapshotReply(id, c) }
    case "crop_sig":
        if let r = c["rect"] as? [Double], r.count == 4,
           let s = Capture.shared.cropSignature(CGRect(x: r[0], y: r[1], width: r[2], height: r[3])) {
            Out.reply(id, ["sig": s.map { Int($0) }])
        } else { Out.reply(id, ["ok": false]) }
    case "act":
        DispatchQueue.global(qos: .userInteractive).async { handleAct(id, c) }
    case "frontmost":
        let (pid, name) = AXScanner.shared.frontmostPid()
        Out.reply(id, ["pid": pid, "app": name])
    case "activate":
        if let pid = c["pid"] as? NSNumber, let app = NSRunningApplication(processIdentifier: pid_t(pid.int32Value)) {
            app.activate(options: [.activateAllWindows])
        }
        Out.reply(id, [:])
    case "listen_prepare":
        Task {
            do { Out.reply(id, try await Listener.shared.prepare(locale: c["locale"] as? String ?? "en-US")) }
            catch { Out.reply(id, ["ok": false, "error": "\(error)"]) }
        }
    case "listen_start":
        Task {
            do { Out.reply(id, try await Listener.shared.start(source: c["source"] as? String ?? "mic", path: c["path"] as? String)) }
            catch { Out.reply(id, ["ok": false, "error": "\(error)"]) }
        }
    case "listen_play":
        do { try Listener.shared.play(c["path"] as? String ?? ""); Out.reply(id, [:]) }
        catch { Out.reply(id, ["ok": false, "error": "\(error)"]) }
    case "listen_finalize":
        Task { Out.reply(id, await Listener.shared.finalizeNow()) }
    case "listen_stop":
        Task { await Listener.shared.stop(); Out.reply(id, [:]) }
    case "listen_context":
        Task { await Listener.shared.setContext(c["words"] as? [String] ?? []); Out.reply(id, [:]) }
    case "overlay":
        if (c["on"] as? Bool) ?? true { Overlay.shared.show() } else { Overlay.shared.hide() }
        Out.reply(id, [:])
    case "mark":
        Overlay.shared.mark(CGPoint(x: num(c["x"]) ?? 0, y: num(c["y"]) ?? 0), state: c["state"] as? String ?? "aim",
                            label: c["label"] as? String ?? "")
        Out.reply(id, [:])
    case "status":
        Overlay.shared.status(transcript: c["text"] as? String, volatile: (c["volatile"] as? Bool) ?? false,
                              badge: c["badge"] as? String, mode: c["mode"] as? String)
        Out.reply(id, [:])
    case "quit":
        Out.reply(id, [:]); exit(0)
    default:
        Out.reply(id, ["ok": false, "error": "unknown cmd \(cmd)"])
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)

/// `--socket PATH`: connect to a Unix socket owned by the Python agent. Used when blinkerd runs inside
/// Blinker.app (launched with `open`), so macOS attributes permissions to "Blinker" itself.
func connectSocket(_ path: String) -> Int32? {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { return nil }
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8)
    withUnsafeMutableBytes(of: &addr.sun_path) { buf in
        for (i, b) in bytes.prefix(buf.count - 1).enumerated() { buf[i] = b }
    }
    let ok = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    return ok == 0 ? fd : nil
}

var inputFH = FileHandle.standardInput
let args = CommandLine.arguments
if let i = args.firstIndex(of: "--socket"), i + 1 < args.count {
    guard let fd = connectSocket(args[i + 1]) else { Out.log("cannot connect to \(args[i + 1])"); exit(2) }
    inputFH = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
    Out.fh = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
}

Thread.detachNewThread {
    var buffer = Data()
    while true {
        let chunk = inputFH.availableData
        if chunk.isEmpty { break }
        buffer.append(chunk)
        while let nl = buffer.firstIndex(of: 0x0A) {
            let line = buffer.subdata(in: buffer.startIndex..<nl)
            buffer.removeSubrange(buffer.startIndex...nl)
            if let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any] { handle(obj) }
        }
    }
    exit(0)
}

Out.event("hello", ["pid": getpid(), "version": "0.1.0"])
app.run()
