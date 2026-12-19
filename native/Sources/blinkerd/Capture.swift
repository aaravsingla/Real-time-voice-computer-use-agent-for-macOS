import Foundation
import ScreenCaptureKit
import CoreImage
import CoreMedia
import ImageIO
import UniformTypeIdentifiers

/// 30 FPS ScreenCaptureKit stream. We never queue frames: the newest pixel buffer
/// overwrites a single slot ("latest wins"), and we only announce frames whose
/// dirty rects are non-empty. The consumer pulls a JPEG on demand.
final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    static let shared = Capture()

    private var stream: SCStream?
    private let queue = DispatchQueue(label: "blinker.capture", qos: .userInteractive)
    private let lock = NSLock()
    private var latest: CVPixelBuffer?
    private var latestSeq = 0
    private var latestT = 0.0
    private let ciContext = CIContext(options: [.useSoftwareRenderer: false, .cacheIntermediates: false])

    /// Display geometry in points (global, top-left origin == AX / CGEvent space).
    private(set) var displayPoints = CGSize.zero
    private(set) var bufferPixels = CGSize.zero

    // counters
    private(set) var framesDelivered = 0     // every callback, incl. idle
    private(set) var framesComplete = 0      // new content
    private(set) var framesAnnounced = 0     // complete with non-empty dirty rects
    var announce = true
    /// Dirty rects inside these (point-space) rects are ignored when deciding to announce.
    var ignoreRegions: [CGRect] = []

    func start(fps: Int, width: Int) async throws -> [String: Any] {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) ?? content.displays.first else {
            throw NSError(domain: "blinker", code: 1, userInfo: [NSLocalizedDescriptionKey: "no display"])
        }
        let me = content.applications.filter { $0.processID == getpid() }
        let filter = SCContentFilter(display: display, excludingApplications: me, exceptingWindows: [])
        let cfg = SCStreamConfiguration()
        displayPoints = CGSize(width: display.width, height: display.height)
        let w = min(width, display.width * 2)
        cfg.width = w
        cfg.height = Int((Double(w) * Double(display.height) / Double(display.width)).rounded())
        bufferPixels = CGSize(width: cfg.width, height: cfg.height)
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.queueDepth = 4
        cfg.showsCursor = false
        cfg.capturesAudio = false
        let s = SCStream(filter: filter, configuration: cfg, delegate: self)
        try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        try await s.startCapture()
        stream = s
        return ["display": [display.width, display.height], "buffer": [cfg.width, cfg.height], "fps": fps]
    }

    func stop() async {
        try? await stream?.stopCapture()
        stream = nil
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        Out.event("capture_error", ["error": error.localizedDescription])
    }

    func stream(_ s: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        framesDelivered += 1
        guard let atts = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let a = atts.first,
              let raw = a[.status] as? Int, let status = SCFrameStatus(rawValue: raw),
              status == .complete,
              let pb = CMSampleBufferGetImageBuffer(sb) else { return }
        framesComplete += 1

        // Dirty rects are reported in the captured buffer's pixel space. Convert to points.
        let sx = displayPoints.width / bufferPixels.width
        let sy = displayPoints.height / bufferPixels.height
        var dirty: [CGRect] = []
        if let rects = a[.dirtyRects] as? [NSDictionary] {
            for d in rects {
                if let r = CGRect(dictionaryRepresentation: d) {
                    dirty.append(CGRect(x: r.minX * sx, y: r.minY * sy, width: r.width * sx, height: r.height * sy))
                }
            }
        }

        let t = nowMs()
        lock.lock()
        latest = pb            // overwrite: newest frame always wins (no queue => no back pressure)
        latestSeq += 1
        latestT = t
        let seq = latestSeq
        lock.unlock()

        guard announce, !dirty.isEmpty else { return }
        // Area-weighted change, ignoring regions we were told are pure noise (e.g. our own HUD).
        var area = 0.0
        var kept: [[Double]] = []
        for r in dirty {
            if ignoreRegions.contains(where: { $0.contains(r) }) { continue }
            area += Double(r.width * r.height)
            if kept.count < 16 { kept.append(r.arr) }
        }
        if kept.isEmpty { return }
        framesAnnounced += 1
        let total = Double(displayPoints.width * displayPoints.height)
        Out.event("frame", ["seq": seq, "dirty": kept, "n": dirty.count, "area": area / max(total, 1)])
    }

    /// Encode the newest frame as JPEG (downscaled so the long edge is <= maxDim pixels).
    func jpeg(maxDim: Int, quality: Double) -> (b64: String, w: Int, h: Int, seq: Int, ageMs: Double, encMs: Double)? {
        lock.lock()
        guard let pb = latest else { lock.unlock(); return nil }
        let seq = latestSeq, t = latestT
        lock.unlock()
        let t0 = nowMs()
        var img = CIImage(cvPixelBuffer: pb)
        let ext = img.extent
        let scale = min(1.0, Double(maxDim) / Double(max(ext.width, ext.height)))
        if scale < 1.0 {
            img = img.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        }
        let cs = CGColorSpace(name: CGColorSpace.sRGB)!
        guard let data = ciContext.jpegRepresentation(of: img, colorSpace: cs,
              options: [CIImageRepresentationOption(rawValue: kCGImageDestinationLossyCompressionQuality as String): quality]) else { return nil }
        return (data.base64EncodedString(), Int(img.extent.width), Int(img.extent.height), seq, nowMs() - t, nowMs() - t0)
    }

    /// Mean absolute luminance difference inside a point-space rect between the newest frame
    /// and a reference crop. Used to verify that pixels under a vision-grounded target did not change.
    func cropSignature(_ r: CGRect) -> [UInt8]? {
        lock.lock(); guard let pb = latest else { lock.unlock(); return nil }; lock.unlock()
        CVPixelBufferLockBaseAddress(pb, .readOnly); defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(pb) else { return nil }
        let bpr = CVPixelBufferGetBytesPerRow(pb)
        let W = CVPixelBufferGetWidth(pb), H = CVPixelBufferGetHeight(pb)
        let sx = Double(W) / displayPoints.width, sy = Double(H) / displayPoints.height
        let x0 = max(0, Int(r.minX * sx)), y0 = max(0, Int(r.minY * sy))
        let x1 = min(W - 1, Int(r.maxX * sx)), y1 = min(H - 1, Int(r.maxY * sy))
        if x1 <= x0 || y1 <= y0 { return nil }
        // 8x8 luminance thumbnail
        var sig = [UInt8](repeating: 0, count: 64)
        let p = base.assumingMemoryBound(to: UInt8.self)
        for gy in 0..<8 {
            for gx in 0..<8 {
                let px = x0 + (x1 - x0) * (2 * gx + 1) / 16
                let py = y0 + (y1 - y0) * (2 * gy + 1) / 16
                let o = py * bpr + px * 4
                let b = Int(p[o]), g = Int(p[o + 1]), rr = Int(p[o + 2])
                sig[gy * 8 + gx] = UInt8((rr * 299 + g * 587 + b * 114) / 1000)
            }
        }
        return sig
    }

    var stats: [String: Any] {
        ["delivered": framesDelivered, "complete": framesComplete, "announced": framesAnnounced]
    }
}
