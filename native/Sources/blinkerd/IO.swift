import Foundation

/// Monotonic clock shared with the Python side (CLOCK_UPTIME_RAW, milliseconds as Double).
@inline(__always) func nowMs() -> Double {
    Double(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)) / 1_000_000.0
}

/// Line-delimited JSON writer. Every event the helper emits goes through here.
enum Out {
    private static let lock = NSLock()
    nonisolated(unsafe) static var fh = FileHandle.standardOutput

    static func send(_ obj: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: []) else { return }
        lock.lock(); defer { lock.unlock() }
        fh.write(data)
        fh.write(Data([0x0A]))
    }

    static func event(_ name: String, _ fields: [String: Any] = [:]) {
        var o = fields
        o["ev"] = name
        o["t"] = nowMs()
        send(o)
    }

    static func reply(_ id: Any?, _ fields: [String: Any]) {
        var o = fields
        o["id"] = id ?? NSNull()
        if o["ok"] == nil { o["ok"] = true }
        o["t"] = nowMs()
        send(o)
    }

    static func log(_ s: String) {
        FileHandle.standardError.write(("[blinkerd] " + s + "\n").data(using: .utf8)!)
    }
}

extension CGRect {
    var arr: [Double] { [Double(origin.x), Double(origin.y), Double(size.width), Double(size.height)] }
    var center: CGPoint { CGPoint(x: midX, y: midY) }
}
