import Foundation
import AVFoundation
import Speech

/// On-device streaming STT (Apple SpeechAnalyzer, macOS 26) + a tiny energy VAD.
///
/// - Emits `stt` events with kind=volatile (fast partial guesses) and kind=final.
/// - Emits `vad` transitions so the agent can endpoint on ~200 ms of silence instead of
///   waiting for the recognizer to finalize.
/// - Accepts "contextual strings" (the labels currently on screen) to bias recognition
///   towards the UI vocabulary: screen-aware speech recognition.
/// - File mode plays a WAV/AIFF in real time (then silence, like a live mic) and reports the
///   exact uptime at which speech ended in the audio: ground truth for latency benchmarks.
final class Listener {
    static let shared = Listener()

    private var analyzer: SpeechAnalyzer?
    private var transcriber: SpeechTranscriber?
    private var cont: AsyncStream<AnalyzerInput>.Continuation?
    private var format: AVAudioFormat?
    private var engine: AVAudioEngine?
    private var resultsTask: Task<Void, Never>?
    private var feedTask: Task<Void, Never>?
    private var running = false
    private var utterance = 0
    private let feedLock = NSLock()

    // VAD state
    private var voiced = false
    private var noiseFloor: Float = 0.003
    private var lastVoicedT = 0.0
    private var silentRun = 0.0

    func prepare(locale: String) async throws -> [String: Any] {
        let t0 = nowMs()
        let tr = SpeechTranscriber(locale: Locale(identifier: locale), transcriptionOptions: [],
                                   reportingOptions: [.volatileResults, .fastResults],
                                   attributeOptions: [.audioTimeRange])
        var installed = false
        if let req = try await AssetInventory.assetInstallationRequest(supporting: [tr]) {
            Out.event("stt_status", ["msg": "downloading speech model assets"])
            try await req.downloadAndInstall()
            installed = true
        }
        let fmt = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [tr])
        let an = SpeechAnalyzer(modules: [tr], options: .init(priority: .userInitiated, modelRetention: .processLifetime))
        try await an.prepareToAnalyze(in: fmt)   // load the model now, not on first word
        transcriber = tr
        analyzer = an
        format = fmt
        return ["prepare_ms": nowMs() - t0, "downloaded": installed,
                "format": fmt.map { "\($0.sampleRate)Hz/\($0.channelCount)ch/\($0.commonFormat.rawValue)" } ?? "nil"]
    }

    func setContext(_ words: [String]) async {
        guard let an = analyzer else { return }
        let ctx = AnalysisContext()
        ctx.contextualStrings[.general] = Array(words.prefix(100))
        try? await an.setContext(ctx)
    }

    func start(source: String, path: String?) async throws -> [String: Any] {
        if analyzer == nil { _ = try await prepare(locale: "en-US") }
        guard let an = analyzer, let tr = transcriber, let fmt = format else { throw err("speech not prepared") }
        if running { return ["already": true] }
        running = true
        let (stream, c) = AsyncStream<AnalyzerInput>.makeStream(bufferingPolicy: .unbounded)
        cont = c
        resultsTask = Task.detached(priority: .userInitiated) { [weak self] in
            do {
                for try await r in tr.results {
                    guard let self else { return }
                    let text = String(r.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                    Out.event("stt", ["kind": r.isFinal ? "final" : "volatile", "text": text,
                                      "a0": r.range.start.seconds, "a1": r.range.end.seconds, "utt": self.utterance])
                    if r.isFinal { self.utterance += 1 }
                }
            } catch {
                Out.event("stt_error", ["error": "\(error)"])
            }
        }
        try await an.start(inputSequence: stream)

        if source == "mic" {
            try startMic(fmt)
        } else {
            startPump(fmt)
            if let p = path { try play(p) }
        }
        return ["source": source]
    }

    func stop() async {
        running = false
        feedTask?.cancel(); feedTask = nil
        engine?.inputNode.removeTap(onBus: 0); engine?.stop(); engine = nil
        cont?.finish(); cont = nil
        try? await analyzer?.finalizeAndFinishThroughEndOfInput()
        resultsTask?.cancel(); resultsTask = nil
        analyzer = nil; transcriber = nil   // a finished analyzer cannot be restarted
    }

    // MARK: - feeding

    private var fedFrames: Int64 = 0
    private let fedLock = NSLock()

    private func feed(_ buf: AVAudioPCMBuffer, at t: Double) {
        fedLock.lock()
        let start = CMTime(value: fedFrames, timescale: CMTimeScale(buf.format.sampleRate))
        fedFrames += Int64(buf.frameLength)
        fedLock.unlock()
        cont?.yield(AnalyzerInput(buffer: buf, bufferStartTime: start))
        vad(buf, t)
    }

    /// Force the recognizer to finalize everything it has heard so far, instead of waiting for its
    /// own silence timeout. Blinker calls this the moment its endpoint policy fires.
    func finalizeNow() async -> [String: Any] {
        guard let an = analyzer, let fmt = format else { return ["ok": false] }
        fedLock.lock()
        let through = CMTime(value: fedFrames, timescale: CMTimeScale(fmt.sampleRate))
        fedLock.unlock()
        let t0 = nowMs()
        do { try await an.finalize(through: through) } catch { return ["ok": false, "error": "\(error)"] }
        return ["through_s": through.seconds, "finalize_ms": nowMs() - t0]
    }

    private func vad(_ buf: AVAudioPCMBuffer, _ t: Double) {
        let rms = Self.rms(buf)
        let dur = Double(buf.frameLength) / buf.format.sampleRate * 1000
        let thresh = max(0.008, noiseFloor * 3.5)
        if rms > thresh {
            lastVoicedT = t
            silentRun = 0
            if !voiced { voiced = true; Out.event("vad", ["state": "speech", "rms": rms]) }
        } else {
            if !voiced { noiseFloor = noiseFloor * 0.95 + rms * 0.05 }
            silentRun += dur
            if voiced && silentRun >= 60 {   // 60 ms hangover only removes flicker; endpoint policy lives in Python
                voiced = false
                Out.event("vad", ["state": "silence", "speech_end": lastVoicedT])
            }
        }
    }

    static func rms(_ buf: AVAudioPCMBuffer) -> Float {
        let n = Int(buf.frameLength)
        if n == 0 { return 0 }
        var sum: Float = 0
        if let f = buf.floatChannelData?[0] {
            for i in 0..<n { sum += f[i] * f[i] }
        } else if let s = buf.int16ChannelData?[0] {
            for i in 0..<n { let v = Float(s[i]) / 32768; sum += v * v }
        }
        return (sum / Float(n)).squareRoot()
    }

    private func startMic(_ fmt: AVAudioFormat) throws {
        let eng = AVAudioEngine()
        let input = eng.inputNode
        let inFmt = input.outputFormat(forBus: 0)
        guard let conv = AVAudioConverter(from: inFmt, to: fmt) else { throw err("no converter") }
        input.installTap(onBus: 0, bufferSize: 512, format: inFmt) { [weak self] buf, _ in
            guard let self, self.running else { return }
            let t = nowMs()
            if let out = Self.convert(buf, conv, fmt) { self.feed(out, at: t) }
        }
        eng.prepare()
        try eng.start()
        engine = eng
        Out.event("audio_clock", ["t0": nowMs(), "source": "mic"])
    }

    // MARK: - pump: a continuous real-time feed (silence + injected clips), exactly like a live mic

    private var pending: [Float] = []        // samples waiting to be fed (pump format is mono)
    private var pumpFormat: AVAudioFormat?
    private var clipQueue: [(path: String, s0: Int, s1: Int, n: Int)] = []

    private func startPump(_ fmt: AVAudioFormat) {
        pumpFormat = fmt
        let sr = fmt.sampleRate
        let chunk = Int(sr * 0.02)
        feedTask = Task.detached(priority: .userInitiated) { [weak self] in
            guard let self else { return }
            let tStart = nowMs()
            Out.event("audio_clock", ["t0": tStart, "source": "pump"])
            var k = 0
            while self.running && !Task.isCancelled {
                guard let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(chunk)) else { break }
                b.frameLength = AVAudioFrameCount(chunk)
                self.feedLock.lock()
                // A clip starts exactly at a chunk boundary: report its ground-truth speech timing.
                if let clip = self.clipQueue.first, self.pending.count == clip.n {
                    let at = tStart + Double(k) * 20.0
                    Out.event("audio_play", ["source": "file", "path": clip.path, "dur_ms": Double(clip.n) / sr * 1000,
                                             "speech_start": at + Double(clip.s0) / sr * 1000,
                                             "speech_end": at + Double(clip.s1) / sr * 1000])
                    self.clipQueue.removeFirst()
                }
                let n = min(chunk, self.pending.count)
                let samples = Array(self.pending.prefix(n))
                self.pending.removeFirst(n)
                self.feedLock.unlock()
                Self.fill(b, samples)
                k += 1
                let due = tStart + Double(k) * 20.0
                self.feed(b, at: due - 20.0)
                let wait = due - nowMs()
                if wait > 0 { try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000)) }
            }
        }
    }

    /// Queue an audio file into the running pump (after anything already queued).
    func play(_ path: String) throws {
        guard let fmt = pumpFormat else { throw err("pump not running") }
        let file = try AVAudioFile(forReading: URL(fileURLWithPath: path))
        let inFmt = file.processingFormat
        guard let all = AVAudioPCMBuffer(pcmFormat: inFmt, frameCapacity: AVAudioFrameCount(file.length)) else { throw err("buffer") }
        try file.read(into: all)
        guard let conv = AVAudioConverter(from: inFmt, to: fmt), let pcm = Self.convert(all, conv, fmt) else { throw err("convert") }
        let (s0, s1) = Self.speechBounds(pcm)
        var samples = [Float](repeating: 0, count: Int(pcm.frameLength))
        if let f = pcm.floatChannelData?[0] { for i in 0..<samples.count { samples[i] = f[i] } }
        else if let p = pcm.int16ChannelData?[0] { for i in 0..<samples.count { samples[i] = Float(p[i]) / 32768 } }
        feedLock.lock()
        if pending.isEmpty { clipQueue.append((path, s0, s1, samples.count)) }
        pending.append(contentsOf: samples)
        feedLock.unlock()
    }

    static func fill(_ b: AVAudioPCMBuffer, _ samples: [Float]) {
        let n = Int(b.frameLength)
        if let d = b.floatChannelData?[0] {
            for i in 0..<n { d[i] = i < samples.count ? samples[i] : 0 }
        } else if let d = b.int16ChannelData?[0] {
            for i in 0..<n { d[i] = i < samples.count ? Int16(max(-1, min(1, samples[i])) * 32767) : 0 }
        }
    }

    static func convert(_ buf: AVAudioPCMBuffer, _ conv: AVAudioConverter, _ fmt: AVAudioFormat) -> AVAudioPCMBuffer? {
        let ratio = fmt.sampleRate / buf.format.sampleRate
        let cap = AVAudioFrameCount(Double(buf.frameLength) * ratio + 64)
        guard let out = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: cap) else { return nil }
        var done = false
        var e: NSError?
        conv.convert(to: out, error: &e) { _, status in
            if done { status.pointee = .noDataNow; return nil }
            done = true
            status.pointee = .haveData
            return buf
        }
        return e == nil ? out : nil
    }

    static func copy(from src: AVAudioPCMBuffer, offset: Int, count: Int, into dst: AVAudioPCMBuffer) {
        let n = Int(dst.frameLength)
        if let d = dst.int16ChannelData?[0] {
            for i in 0..<n { d[i] = 0 }
            if count > 0, let s = src.int16ChannelData?[0] { for i in 0..<count { d[i] = s[offset + i] } }
        } else if let d = dst.floatChannelData?[0] {
            for i in 0..<n { d[i] = 0 }
            if count > 0, let s = src.floatChannelData?[0] { for i in 0..<count { d[i] = s[offset + i] } }
        }
    }

    static func speechBounds(_ b: AVAudioPCMBuffer) -> (Int, Int) {
        let n = Int(b.frameLength)
        let win = Int(b.format.sampleRate * 0.01)
        var first = -1, last = 0
        var i = 0
        while i + win <= n {
            var sum: Float = 0
            if let f = b.floatChannelData?[0] { for j in i..<(i + win) { sum += f[j] * f[j] } }
            else if let s = b.int16ChannelData?[0] { for j in i..<(i + win) { let v = Float(s[j]) / 32768; sum += v * v } }
            if (sum / Float(win)).squareRoot() > 0.01 { if first < 0 { first = i }; last = i + win }
            i += win
        }
        return (max(first, 0), last)
    }

    private func err(_ s: String) -> NSError { NSError(domain: "blinker.speech", code: 1, userInfo: [NSLocalizedDescriptionKey: s]) }
}
