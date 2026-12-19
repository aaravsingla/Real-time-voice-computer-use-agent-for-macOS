import Foundation
import ApplicationServices
import AppKit

/// One interactive (or context) element on screen.
struct Elem {
    let id: String
    let role: String
    let label: String
    let value: String?
    let frame: CGRect
    let enabled: Bool
    let focused: Bool
    let fp: String          // stable fingerprint: role|label|ordinal within window
    let ref: AXUIElement
    let window: Int
}

/// Accessibility-tree scanner. The core trick of Blinker: the model refers to elements
/// by ID, and the executor resolves that ID to *live* coordinates at the instant of the click.
final class AXScanner {
    static let shared = AXScanner()

    private let lock = NSLock()
    private var table: [String: Elem] = [:]       // id -> element from last snapshot
    private(set) var lastPid: pid_t = 0
    private(set) var lastSignature: UInt64 = 0

    static let interactive: Set<String> = [
        "AXButton", "AXTextField", "AXTextArea", "AXCheckBox", "AXRadioButton", "AXPopUpButton",
        "AXComboBox", "AXMenuButton", "AXLink", "AXSlider", "AXMenuItem", "AXDisclosureTriangle",
        "AXIncrementor", "AXSearchField", "AXSecureTextField", "AXColorWell", "AXSwitch", "AXTab",
        "AXMenuBarItem", "AXCell", "AXRow", "AXDockItem",
    ]
    static let context: Set<String> = ["AXStaticText", "AXHeading", "AXImage"]

    private static let attrs: [String] = [
        kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
        kAXValueAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute,
        kAXChildrenAttribute, kAXIdentifierAttribute, kAXPlaceholderValueAttribute, kAXFocusedAttribute,
        kAXHelpAttribute,
    ]

    func trusted(prompt: Bool) -> Bool {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: prompt] as CFDictionary
        return AXIsProcessTrustedWithOptions(opts)
    }

    func frontmostPid() -> (pid_t, String) {
        let app = NSWorkspace.shared.frontmostApplication
        return (app?.processIdentifier ?? 0, app?.localizedName ?? "?")
    }

    private func multi(_ el: AXUIElement) -> [String: Any] {
        var values: CFArray?
        let err = AXUIElementCopyMultipleAttributeValues(el, Self.attrs as CFArray, AXCopyMultipleAttributeOptions(rawValue: 0), &values)
        guard err == .success, let arr = values as? [Any] else { return [:] }
        var out: [String: Any] = [:]
        for (i, name) in Self.attrs.enumerated() where i < arr.count {
            let v = arr[i]
            // Errors come back as AXValue of type .axError; skip them.
            if CFGetTypeID(v as CFTypeRef) == AXValueGetTypeID(), AXValueGetType(v as! AXValue) == .axError { continue }
            out[name] = v
        }
        return out
    }

    private static func point(_ v: Any?) -> CGPoint? {
        guard let v = v, CFGetTypeID(v as CFTypeRef) == AXValueGetTypeID() else { return nil }
        var p = CGPoint.zero
        return AXValueGetValue(v as! AXValue, .cgPoint, &p) ? p : nil
    }

    private static func size(_ v: Any?) -> CGSize? {
        guard let v = v, CFGetTypeID(v as CFTypeRef) == AXValueGetTypeID() else { return nil }
        var s = CGSize.zero
        return AXValueGetValue(v as! AXValue, .cgSize, &s) ? s : nil
    }

    private static func str(_ v: Any?) -> String? {
        if let s = v as? String, !s.isEmpty { return s }
        return nil
    }

    static func labelOf(_ a: [String: Any]) -> String {
        let raw = str(a[kAXTitleAttribute]) ?? str(a[kAXDescriptionAttribute]) ?? str(a[kAXPlaceholderValueAttribute])
            ?? (((a[kAXRoleAttribute] as? String) == "AXStaticText") ? str(a[kAXValueAttribute]) : nil)
            ?? str(a[kAXHelpAttribute]) ?? str(a[kAXIdentifierAttribute])
            ?? (str(a[kAXSubroleAttribute]).map { String($0.dropFirst(2)).replacingOccurrences(of: "Button", with: " button").lowercased() }) ?? ""
        let collapsed = raw.split(whereSeparator: { $0.isNewline }).joined(separator: " ")
        return String(collapsed.prefix(80))
    }

    private static func fnv(_ s: String) -> UInt64 {
        var h: UInt64 = 0xcbf29ce484222325
        for b in s.utf8 { h ^= UInt64(b); h = h &* 0x100000001b3 }
        return h
    }

    private static func shortId(_ fp: String) -> String {
        let h = fnv(fp)
        let alphabet = Array("abcdefghijkmnpqrstuvwxyz23456789")
        var n = h, s = ""
        for _ in 0..<3 { s.append(alphabet[Int(n % UInt64(alphabet.count))]); n /= UInt64(alphabet.count) }
        return s
    }

    /// Snapshot the frontmost app's windows (focused first). Returns elements in reading order.
    func snapshot(pid explicit: pid_t? = nil, maxNodes: Int = 4000) -> (app: String, pid: pid_t, elems: [Elem], ms: Double, visited: Int) {
        let t0 = nowMs()
        var (pid, name) = frontmostPid()
        if let e = explicit, e > 0 { pid = e; name = NSRunningApplication(processIdentifier: e)?.localizedName ?? "?" }
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 0.25)

        var windows: [AXUIElement] = []
        var focused: CFTypeRef?
        if AXUIElementCopyAttributeValue(app, kAXFocusedWindowAttribute as CFString, &focused) == .success, let f = focused {
            windows.append(f as! AXUIElement)
        }
        var all: CFTypeRef?
        if AXUIElementCopyAttributeValue(app, kAXWindowsAttribute as CFString, &all) == .success, let arr = all as? [AXUIElement] {
            for w in arr where !windows.contains(where: { CFEqual($0, w) }) { windows.append(w) }
        }

        let screen = CGRect(origin: .zero, size: Capture.shared.displayPoints == .zero
                            ? (NSScreen.main?.frame.size ?? CGSize(width: 4000, height: 4000))
                            : Capture.shared.displayPoints)
        var out: [Elem] = []
        var ordinals: [String: Int] = [:]
        var visited = 0
        var contextCount = 0
        var sig: UInt64 = 0xcbf29ce484222325

        for (wi, win) in windows.prefix(4).enumerated() {
            var stack: [(AXUIElement, Int)] = [(win, 0)]
            while let (el, depth) = stack.popLast() {
                visited += 1
                if visited > maxNodes { break }
                let a = multi(el)
                guard let role = a[kAXRoleAttribute] as? String else { continue }
                let pos = Self.point(a[kAXPositionAttribute]), sz = Self.size(a[kAXSizeAttribute])
                let frame = (pos != nil && sz != nil) ? CGRect(origin: pos!, size: sz!) : .null
                let visible = !frame.isNull && frame.width > 1 && frame.height > 1 && frame.intersects(screen)

                let isInteractive = Self.interactive.contains(role)
                let isContext = Self.context.contains(role)
                if visible && (isInteractive || (isContext && contextCount < 80)) {
                    let label = Self.labelOf(a)
                    if isInteractive || !label.isEmpty {
                        if isContext { contextCount += 1 }
                        let key = "\(wi)|\(role)|\(label)"
                        let ord = ordinals[key, default: 0]
                        ordinals[key] = ord + 1
                        let fp = "\(key)|\(ord)"
                        var value: String? = nil
                        if role != "AXStaticText", let v = a[kAXValueAttribute] {
                            if let s = v as? String { value = String(s.prefix(120)) }
                            else if let n = v as? NSNumber { value = n.stringValue }
                        }
                        let e = Elem(id: Self.shortId(fp), role: role, label: label, value: value, frame: frame,
                                     enabled: (a[kAXEnabledAttribute] as? Bool) ?? true,
                                     focused: (a[kAXFocusedAttribute] as? Bool) ?? false,
                                     fp: fp, ref: el, window: wi)
                        out.append(e)
                        // Signature intentionally excludes geometry: moving a button is not a "new UI"
                        // for the model, it is handled by live resolution at click time.
                        for b in "\(fp)|\(value ?? "")|\(e.enabled)".utf8 { sig ^= UInt64(b); sig = sig &* 0x100000001b3 }
                    }
                }
                if depth < 40, let kids = a[kAXChildrenAttribute] as? [AXUIElement] {
                    for k in kids.reversed() { stack.append((k, depth + 1)) }
                }
            }
        }

        // De-dup ids on hash collisions.
        var seen: Set<String> = []
        var dedup: [Elem] = []
        for e in out {
            var id = e.id, n = 1
            while seen.contains(id) { id = e.id + String(n); n += 1 }
            seen.insert(id)
            dedup.append(Elem(id: id, role: e.role, label: e.label, value: e.value, frame: e.frame, enabled: e.enabled,
                              focused: e.focused, fp: e.fp, ref: e.ref, window: e.window))
        }

        lock.lock()
        table = Dictionary(uniqueKeysWithValues: dedup.map { ($0.id, $0) })
        lastPid = pid
        lastSignature = sig
        lock.unlock()
        return (name, pid, dedup, nowMs() - t0, visited)
    }

    func lookup(_ id: String) -> Elem? {
        lock.lock(); defer { lock.unlock() }
        return table[id]
    }

    func byFingerprint(_ fp: String) -> Elem? {
        lock.lock(); defer { lock.unlock() }
        return table.values.first(where: { $0.fp == fp })
    }

    /// Resolve an element to its CURRENT frame and label (sub-millisecond: two attribute reads).
    /// If the AX object died (view rebuilt), re-scan and look it up by fingerprint.
    func resolveLive(_ id: String) -> (frame: CGRect, label: String, enabled: Bool, rescanned: Bool, elem: Elem)? {
        guard let e = lookup(id) else { return nil }
        let a = multi(e.ref)
        if let p = Self.point(a[kAXPositionAttribute]), let s = Self.size(a[kAXSizeAttribute]), a[kAXRoleAttribute] != nil {
            return (CGRect(origin: p, size: s), Self.labelOf(a), (a[kAXEnabledAttribute] as? Bool) ?? true, false, e)
        }
        // Stale reference -> rescan the same app and find the same logical element.
        _ = snapshot(pid: lastPid)
        guard let e2 = byFingerprint(e.fp) else { return nil }
        let a2 = multi(e2.ref)
        guard let p = Self.point(a2[kAXPositionAttribute]), let s = Self.size(a2[kAXSizeAttribute]) else { return nil }
        return (CGRect(origin: p, size: s), Self.labelOf(a2), (a2[kAXEnabledAttribute] as? Bool) ?? true, true, e2)
    }

    /// What element is actually on top at this point (catches modals/overlays covering the target).
    func hitTest(_ p: CGPoint) -> AXUIElement? {
        let sys = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(sys, 0.1)
        var el: AXUIElement?
        guard AXUIElementCopyElementAtPosition(sys, Float(p.x), Float(p.y), &el) == .success else { return nil }
        return el
    }

    /// True if `hit` is the target, or a descendant/ancestor within a few levels.
    func sameOrRelated(_ hit: AXUIElement, _ target: AXUIElement) -> Bool {
        if CFEqual(hit, target) { return true }
        var cur: AXUIElement = hit
        for _ in 0..<4 {
            var parent: CFTypeRef?
            guard AXUIElementCopyAttributeValue(cur, kAXParentAttribute as CFString, &parent) == .success, let p = parent else { break }
            cur = p as! AXUIElement
            if CFEqual(cur, target) { return true }
        }
        var kids: CFTypeRef?
        if AXUIElementCopyAttributeValue(target, kAXChildrenAttribute as CFString, &kids) == .success, let arr = kids as? [AXUIElement] {
            if arr.contains(where: { CFEqual($0, hit) }) { return true }
        }
        return false
    }

    func press(_ el: AXUIElement) -> Bool {
        AXUIElementPerformAction(el, kAXPressAction as CFString) == .success
    }

    func setValue(_ el: AXUIElement, _ text: String) -> Bool {
        AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, text as CFTypeRef) == .success
    }

    func value(_ el: AXUIElement) -> String? {
        var v: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, kAXValueAttribute as CFString, &v) == .success else { return nil }
        return v as? String
    }

    func focus(_ el: AXUIElement) -> Bool {
        AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue) == .success
    }

    static func json(_ e: Elem) -> [String: Any] {
        var o: [String: Any] = ["id": e.id, "role": e.role, "label": e.label, "frame": e.frame.arr, "w": e.window]
        if let v = e.value { o["value"] = v }
        if !e.enabled { o["disabled"] = true }
        if e.focused { o["focused"] = true }
        return o
    }
}
