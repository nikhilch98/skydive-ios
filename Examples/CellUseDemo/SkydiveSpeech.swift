import AVFoundation
import Foundation
import Speech

/// Thread-safe 4-bit RMS level ring matching `VoiceMeter` for Dynamic Island waveform bars.
final class SkydiveWaveform: @unchecked Sendable {
    private static let thresholds: [Double] = [
        58.0 / 32768.0, 104.0 / 32768.0, 184.0 / 32768.0, 328.0 / 32768.0,
        583.0 / 32768.0, 1036.0 / 32768.0, 1843.0 / 32768.0, 3277.0 / 32768.0,
    ]

    private let lock = NSLock()
    private var energy: Double = 0
    private var sampleCount: Int = 0
    private var sequence: UInt32 = 0
    private var levels: UInt32 = 0
    private var _snapshot: UInt64 = 0
    private var _frames: Int = 0
    private var _hasSignal = false

    var waveformSnapshot: UInt64 {
        lock.withLock { _snapshot }
    }

    var inputFrames: Int {
        lock.withLock { _frames }
    }

    var hasSignal: Bool {
        lock.withLock { _hasSignal }
    }

    func reset() {
        lock.withLock {
            energy = 0
            sampleCount = 0
            sequence = 0
            levels = 0
            _snapshot = 0
            _frames = 0
            _hasSignal = false
        }
    }

    func append(buffer: AVAudioPCMBuffer) {
        guard let channel = buffer.floatChannelData?[0] else { return }
        let count = Int(buffer.frameLength)
        guard count > 0 else { return }
        let windowSize = max(1, Int((buffer.format.sampleRate * 0.02).rounded()))

        lock.withLock {
            _frames += count
            for i in 0..<count {
                let x = Double(channel[i])
                if !_hasSignal && abs(x) > (4.0 / 32768.0) {
                    _hasSignal = true
                }
                energy += x * x
                sampleCount += 1
                if sampleCount >= windowSize {
                    let rms = (energy / Double(sampleCount)).squareRoot()
                    var level: UInt32 = 0
                    while Int(level) < Self.thresholds.count && rms >= Self.thresholds[Int(level)] {
                        level += 1
                    }
                    levels = ((levels << 4) | level) & 0xFFFFF
                    sequence &+= 1
                    sampleCount = 0
                    energy = 0
                    _snapshot = (UInt64(sequence) << 32) | UInt64(levels)
                }
            }
        }
    }
}

private final class RecognitionTapSink: @unchecked Sendable {
    private let lock = NSLock()
    private var request: SFSpeechAudioBufferRecognitionRequest?
    let waveform: SkydiveWaveform

    init(waveform: SkydiveWaveform) {
        self.waveform = waveform
    }

    func setRequest(_ next: SFSpeechAudioBufferRecognitionRequest?) {
        lock.withLock { request = next }
    }

    func handle(_ buffer: AVAudioPCMBuffer) {
        let activeRequest = lock.withLock { request }
        if let activeRequest {
            waveform.append(buffer: buffer)
            activeRequest.append(buffer)
        }
    }
}

private final class SynthDelegateProxy: NSObject, AVSpeechSynthesizerDelegate, @unchecked Sendable {
    var onFinish: (@Sendable () -> Void)?

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        onFinish?()
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        onFinish?()
    }
}

/// On-device Apple Speech recognizer + TTS synthesizer with anti-ambient-injection gating.
/// Raw microphone audio stays on this iPhone (`requiresOnDeviceRecognition` when supported).
@MainActor final class SkydiveSpeech {
    let waveform = SkydiveWaveform()

    private let engine = AVAudioEngine()
    private let recognizer = SFSpeechRecognizer(locale: Locale.current) ?? SFSpeechRecognizer(locale: Locale(identifier: "en-US"))
    private let synthesizer = AVSpeechSynthesizer()
    private let synthDelegate = SynthDelegateProxy()
    private lazy var tapSink = RecognitionTapSink(waveform: waveform)

    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var silenceTimer: Task<Void, Never>?

    private(set) var running = false
    private(set) var liveTranscript = ""
    private(set) var speaking = false
    private(set) var lastSpeechFinishedAt: Double = -Double.infinity
    private var gateOpen = false
    private var allowBargeInDuringTTS = false
    private var tapInstalled = false
    private var utteranceGeneration: UInt64 = 0

    var secondsSinceSpeechFinished: Double {
        speaking ? 0.0 : (ProcessInfo.processInfo.systemUptime - lastSpeechFinishedAt)
    }

    private static let ttsBargeInKeywords = [
        "stop", "cancel", "wait", "hold on", "pause", "actually", "instead", "never mind", "nevermind", "abort"
    ]

    var onUtterance: ((String) -> Void)?
    var onTranscriptUpdate: ((String) -> Void)?
    var onBargeIn: (() -> Void)?

    init() {
        synthesizer.delegate = synthDelegate
        synthDelegate.onFinish = { [weak self] in
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.speaking = false
                self.lastSpeechFinishedAt = ProcessInfo.processInfo.systemUptime
                self.refreshRecognitionState()
            }
        }
    }

    nonisolated static func requestPermissions() async throws {
        guard await AVAudioApplication.requestRecordPermission() else {
            throw GlideError("Allow Microphone access for Skydive in Settings.")
        }
        let status = await Self.requestSpeechAuthorization()
        guard status == .authorized else {
            throw GlideError("Allow Speech Recognition for Skydive in Settings so voice stays on this iPhone.")
        }
    }

    /// Must be `nonisolated` so Swift 6 does not synthesize a `@MainActor` runtime trap on TCC's background XPC queue.
    nonisolated private static func requestSpeechAuthorization() async -> SFSpeechRecognizerAuthorizationStatus {
        await withCheckedContinuation { continuation in
            SFSpeechRecognizer.requestAuthorization { auth in
                continuation.resume(returning: auth)
            }
        }
    }

    /// Must be `nonisolated` so CoreAudio's realtime render thread never hits a `@MainActor` isolation check.
    nonisolated private static func makeAudioTap(_ sink: RecognitionTapSink) -> AVAudioNodeTapBlock {
        { buffer, _ in
            sink.handle(buffer)
        }
    }

    /// Must be `nonisolated` so Speech framework XPC callbacks never hit a `@MainActor` isolation check.
    nonisolated private static func makeRecognitionHandler(
        _ forward: @escaping @Sendable (String?, Bool, Bool) -> Void
    ) -> (SFSpeechRecognitionResult?, (any Error)?) -> Void {
        { result, error in
            forward(
                result?.bestTranscription.formattedString,
                result?.isFinal ?? false,
                error != nil
            )
        }
    }

    static func activateAudioSession() throws {
        let audio = AVAudioSession.sharedInstance()
        // Use .duckOthers instead of unguarded .mixWithOthers to reduce ambient media audio injection,
        // while preserving continuous background execution for screen capture and HID delivery.
        try audio.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetoothHFP, .duckOthers])
        try? audio.setPreferredSampleRate(48000)
        try? audio.setPreferredIOBufferDuration(0.01)
        try? audio.setAllowHapticsAndSystemSoundsDuringRecording(true)
        try audio.setActive(true)
    }

    func start() throws {
        stop()
        try Self.activateAudioSession()
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw GlideError("No iPhone microphone input is available.")
        }
        input.installTap(onBus: 0, bufferSize: 1024, format: format, block: Self.makeAudioTap(tapSink))
        tapInstalled = true
        engine.prepare()
        try engine.start()
        running = true
        refreshRecognitionState()
    }

    func setListeningGate(_ allowed: Bool, allowTTSBargeIn: Bool = false) {
        let changed = (gateOpen != allowed) || (allowBargeInDuringTTS != allowTTSBargeIn)
        guard changed else { return }
        gateOpen = allowed
        allowBargeInDuringTTS = allowTTSBargeIn
        refreshRecognitionState()
    }

    func interruptSpeaking() {
        if synthesizer.isSpeaking {
            synthesizer.stopSpeaking(at: .immediate)
        }
        if speaking {
            speaking = false
            lastSpeechFinishedAt = ProcessInfo.processInfo.systemUptime
            refreshRecognitionState()
        }
    }

    func flushPendingUtterance() {
        silenceTimer?.cancel()
        silenceTimer = nil
        let text = liveTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        commitUtterance(text)
    }

    static func formatTextForSpeech(_ raw: String) -> String {
        var s = raw
            .replacingOccurrences(of: "[done]", with: "", options: .caseInsensitive)
            .replacingOccurrences(of: "[help]", with: "", options: .caseInsensitive)
            .replacingOccurrences(of: "★", with: " stars ")
            .replacingOccurrences(of: "[*`#_]+", with: " ", options: .regularExpression)
            .replacingOccurrences(of: "\\bRs\\.?\\s*(\\d+)", with: "$1 rupees", options: .regularExpression)
        s = s.replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return s
    }

    static func adaptiveEndpointDelayMs(for transcript: String) -> Int {
        let lower = transcript.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            .trimmingCharacters(in: .punctuationCharacters)
        let confirmationWords: Set<String> = [
            "yes", "yeah", "yep", "no", "nope", "approve", "approve action",
            "confirm", "book it", "do it", "proceed", "accept", "cancel", "abort"
        ]
        if confirmationWords.contains(lower) {
            return 380
        }
        let quickCommands: Set<String> = [
            "stop", "continue", "resume", "go ahead", "hold on", "wait",
            "go back", "scroll down", "scroll up", "go home"
        ]
        if quickCommands.contains(lower) {
            return 560
        }
        let trailingConnectors = [" and", " then", " or", " with", " to", " into", " from", " that"]
        if trailingConnectors.contains(where: { lower.hasSuffix($0) }) {
            return 1150
        }
        return 820
    }

    func speak(_ text: String) {
        let trimmed = Self.formatTextForSpeech(text)
        guard !trimmed.isEmpty else { return }
        if UserDefaults.standard.object(forKey: "replies.speakAloud") != nil &&
            !UserDefaults.standard.bool(forKey: "replies.speakAloud") {
            return
        }
        if !allowBargeInDuringTTS {
            stopRecognitionPass()
        }
        if synthesizer.isSpeaking {
            synthesizer.stopSpeaking(at: .immediate)
        }
        speaking = true
        let utterance = AVSpeechUtterance(string: trimmed)
        utterance.rate = AVSpeechUtteranceDefaultSpeechRate
        synthesizer.speak(utterance)
    }

    func stop() {
        silenceTimer?.cancel()
        silenceTimer = nil
        gateOpen = false
        stopRecognitionPass()
        if synthesizer.isSpeaking {
            synthesizer.stopSpeaking(at: .immediate)
        }
        speaking = false
        if tapInstalled {
            engine.inputNode.removeTap(onBus: 0)
            tapInstalled = false
        }
        if engine.isRunning {
            engine.stop()
        }
        running = false
        waveform.reset()
        updateTranscript("")
    }

    private func refreshRecognitionState() {
        if running && gateOpen && (!speaking || allowBargeInDuringTTS) {
            if recognitionTask == nil {
                beginRecognitionPass()
            }
        } else {
            stopRecognitionPass()
        }
    }

    private func beginRecognitionPass() {
        guard let recognizer, recognizer.isAvailable else { return }
        stopRecognitionPass()
        utteranceGeneration &+= 1
        let passID = utteranceGeneration

        let req = SFSpeechAudioBufferRecognitionRequest()
        req.shouldReportPartialResults = true
        if recognizer.supportsOnDeviceRecognition {
            req.requiresOnDeviceRecognition = true
        }
        recognitionRequest = req
        tapSink.setRequest(req)

        recognitionTask = recognizer.recognitionTask(
            with: req,
            resultHandler: Self.makeRecognitionHandler { [weak self] transcript, isFinal, hasError in
                Task { @MainActor [weak self] in
                    guard let self, self.utteranceGeneration == passID else { return }
                    if let transcript {
                        let cleaned = transcript.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !cleaned.isEmpty {
                            if self.speaking {
                                let lower = cleaned.lowercased()
                                let matchedBargeIn = Self.ttsBargeInKeywords.contains { lower.hasPrefix($0) || lower.contains(" \($0)") }
                                guard matchedBargeIn else { return }
                                self.interruptSpeaking()
                                self.onBargeIn?()
                            }
                            self.updateTranscript(cleaned)
                            self.scheduleSilenceEndpoint(for: cleaned, passID: passID)
                        }
                    }
                    if isFinal || hasError {
                        let pending = self.liveTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
                        if isFinal && !pending.isEmpty && !self.speaking {
                            self.commitUtterance(pending)
                        } else if self.running && self.gateOpen && (!self.speaking || self.allowBargeInDuringTTS) {
                            self.stopRecognitionPass()
                            self.beginRecognitionPass()
                        }
                    }
                }
            }
        )
    }

    private func scheduleSilenceEndpoint(for text: String, passID: UInt64) {
        silenceTimer?.cancel()
        let delayMs = Self.adaptiveEndpointDelayMs(for: text)
        silenceTimer = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: .milliseconds(delayMs), clock: .continuous) } catch { return }
            guard let self, self.utteranceGeneration == passID, self.gateOpen, !self.speaking else { return }
            let latest = self.liveTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
            if !latest.isEmpty && latest == text {
                self.commitUtterance(latest)
            }
        }
    }

    private func commitUtterance(_ text: String) {
        silenceTimer?.cancel()
        silenceTimer = nil
        stopRecognitionPass()
        updateTranscript("")
        onUtterance?(text)
        if running && gateOpen && !speaking {
            beginRecognitionPass()
        }
    }

    private func stopRecognitionPass() {
        utteranceGeneration &+= 1
        silenceTimer?.cancel()
        silenceTimer = nil
        tapSink.setRequest(nil)
        recognitionRequest?.endAudio()
        recognitionRequest = nil
        recognitionTask?.cancel()
        recognitionTask = nil
    }

    private func updateTranscript(_ value: String) {
        guard liveTranscript != value else { return }
        liveTranscript = value
        onTranscriptUpdate?(value)
    }
}
