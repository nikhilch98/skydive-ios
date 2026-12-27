import AVFoundation
import CellUse
import CellUseRuntime
import DeviceHubClient
import DeviceHubCore
import DeviceHubMedia
import Foundation
import UIKit
import UserNotifications

private final class ConfirmationNotificationProxy: NSObject, UNUserNotificationCenterDelegate, @unchecked Sendable {
    static let categoryID = "SKYDIVE_CONFIRM_ACTION"
    static let approveActionID = "SKYDIVE_APPROVE"
    static let cancelActionID = "SKYDIVE_CANCEL"

    var onDecision: (@Sendable (Bool) -> Void)?

    static func registerCategories() {
        let approve = UNNotificationAction(
            identifier: approveActionID,
            title: "Approve Action",
            options: [] // Background action: user stays inside target app without context-switching!
        )
        let cancel = UNNotificationAction(
            identifier: cancelActionID,
            title: "Cancel",
            options: [.destructive]
        )
        let category = UNNotificationCategory(
            identifier: categoryID,
            actions: [approve, cancel],
            intentIdentifiers: [],
            options: []
        )
        UNUserNotificationCenter.current().setNotificationCategories([category])
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        if response.actionIdentifier == Self.approveActionID {
            onDecision?(true)
        } else if response.actionIdentifier == Self.cancelActionID {
            onDecision?(false)
        }
        completionHandler()
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }
}

@MainActor @Observable final class GlideLive {
    private(set) var active = false
    private(set) var connected = false
    private(set) var message = ""
    private(set) var note: SessionNote?
    private(set) var liveTranscript = ""
    private(set) var turnBusy = false
    private(set) var pushToTalkListening = false
    private(set) var pendingConfirmation: PendingActionConfirmation?

    private var lastHelp: (text: String, time: Double)?
    private var lastServerReplyAt = -Double.infinity
    private var noteExpiry: Task<Void, Never>?
    private var acceptingNotesSince = Double.infinity

    private(set) var issue: ControlIssue? {
        didSet { activity.setIssue(issue) }
    }
    private(set) var inputs = 0
    @ObservationIgnored private let activity = SessionActivity()
    @ObservationIgnored private let speech = SkydiveSpeech()
    @ObservationIgnored private let confirmNotificationProxy = ConfirmationNotificationProxy()
    @ObservationIgnored private let wsSession = URLSession(configuration: .ephemeral)
    private var socket: URLSessionWebSocketTask?

    private var run: Task<Void, Never>?
    private var pump: Task<Void, Never>?
    private var heartbeat: Task<Void, Never>?
    private var audioMonitor: Task<Void, Never>?
    private(set) var audioReady = false
    private(set) var quietInput = false
    private weak var frameModel: ProbeModel?
    private var cursor = GlideCursor(width: 720, height: 1560)
    private var receipts: [String: [String: Any]] = [:]
    @ObservationIgnored let diagnostics = GlideDiagnostics()
    @ObservationIgnored private let frameGate = SignalGate()
    @ObservationIgnored private var audioObserver: NSObjectProtocol?
    private var failure: GlideReport.End = .connectionFailed
    private var origin = 0.0
    private var frameTime = Date.distantPast
    private var lastAction = Date.distantPast
    private var checking = false
    private var generation = UUID()
    private var device: DeviceSession?
    private var originalSize = CGSize.zero
    @ObservationIgnored private let launcher = PairedLauncher()
    private var failedLaunches = Set<QuickLaunch>()
    private var failedDirectLaunches = Set<DirectAppLaunch>()
    private var leftApp = false
    private var shareAfter = Date.distantFuture

    private(set) var paused = false
    private(set) var failedInputs = 0
    private var transition = UUID()
    private var contactTimeout: Task<Void, Never>?
    private var scrollInFlight = false
    private var feedback = NavigationFeedback()
    private var contactStart = 0.0
    private var lastMovement = 0.0
    private var touching = false
    private weak var usageAccount: GlideAccount?
    private var armed = false
    var streaming: Bool { connected && armed }
    private(set) var needsUnmute = false

    private var localConfirmContinuation: CheckedContinuation<Bool, Never>?
    private var sentVideoFrames = 0
    private var currentGoal = ""
    private var lastSubmittedUtterance: (text: String, at: Double) = ("", -Double.infinity)
    private(set) var hasSuspendedTask = false

    var pushToTalkMode: Bool {
        SpeechPreferences.pushToTalkEnabled
    }

    var isSpeakingReply: Bool {
        speech.speaking
    }

    private static let stopCommandPhrases: Set<String> = [
        "stop", "stop!", "stop.", "cancel", "cancel!", "cancel.",
        "abort", "halt", "stop task", "never mind", "nevermind", "wait stop"
    ]
    private static let pauseTaskPhrases: Set<String> = [
        "hold on", "hold on a second", "wait a second", "pause task", "wait a moment"
    ]
    private static let resumeTaskPhrases: Set<String> = [
        "continue", "resume", "resume task", "go ahead", "keep going", "carry on"
    ]
    private static let statusQueryPhrases: Set<String> = [
        "status", "what have you found so far", "where are we", "progress", "what did you find so far"
    ]

    static func isStopIntent(_ text: String) -> Bool {
        let norm = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().trimmingCharacters(in: .punctuationCharacters)
        return stopCommandPhrases.contains(norm)
    }

    static func isPauseTaskIntent(_ text: String) -> Bool {
        let norm = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().trimmingCharacters(in: .punctuationCharacters)
        return pauseTaskPhrases.contains(norm)
    }

    static func isResumeTaskIntent(_ text: String) -> Bool {
        let norm = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().trimmingCharacters(in: .punctuationCharacters)
        return resumeTaskPhrases.contains(norm)
    }

    static func isStatusQueryIntent(_ text: String) -> Bool {
        let norm = text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().trimmingCharacters(in: .punctuationCharacters)
        return statusQueryPhrases.contains(norm)
    }

    static var disconnectVPNOnStop: Bool {
        if UserDefaults.standard.object(forKey: "vpn.disconnectOnStop") == nil {
            return true
        }
        return UserDefaults.standard.bool(forKey: "vpn.disconnectOnStop")
    }

    private func display(_ next: SessionNote?, arrival: Double? = nil, speakAloud: Bool = false) {
        guard streaming else { return }
        let now = ProcessInfo.processInfo.systemUptime
        if ReplyPipeline.shouldIgnoreDisplay(
            incoming: next,
            current: note,
            isLocal: arrival == nil,
            sinceLastServerReply: now - lastServerReplyAt
        ) { return }
        if let next, next.kind == .help, arrival == nil {
            if let lastHelp, lastHelp.text == next.text, now - lastHelp.time < 15 { return }
            lastHelp = (next.text, now)
        }
        guard note != next || arrival != nil else { return }
        let start = ProcessInfo.processInfo.systemUptime
        noteExpiry?.cancel()
        note = next
        if let next, next.needsAlert, arrival != nil {
            lastServerReplyAt = start
        }
        var islandRequested: Bool?
        if let next {
            let hidePreview = ReplyPrivacy.hidePreviews
            let preview = next.islandPreview(hidden: hidePreview)
            if next.needsAlert {
                let requested = activity.requestReply(preview, hidden: hidePreview)
                islandRequested = requested
                if !requested && leftApp {
                    deliverFallbackNotification(preview, hidden: hidePreview)
                }
                if speakAloud {
                    speech.speak(next.text)
                }
            } else {
                activity.update(.feedback(preview))
            }
        } else {
            activity.update(audioReady ? .sharing : .ready)
        }
        diagnostics.record(
            .feedback, .processed, since: start, arrival: arrival,
            notice: next.flatMap { GlideReport.Notice(rawValue: $0.kind.rawValue) } ?? .cleared,
            islandRequested: islandRequested
        )
        guard let next else { return }
        let lifetime: Int = switch next.kind {
        case .reply: 24
        case .done, .help: 18
        case .progress: 5
        }
        noteExpiry = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(lifetime)) } catch { return }
            self?.display(nil)
        }
    }

    private func deliverFallbackNotification(_ preview: SessionNote, hidden: Bool) {
        let title = SessionActivity.alertTitle(for: preview.kind, hidden: hidden)
        let body = hidden ? "Open Skydive to read the reply." : preview.text
        Task {
            let center = UNUserNotificationCenter.current()
            let settings = await center.notificationSettings()
            let status = settings.authorizationStatus
            guard status == .authorized || status == .provisional else { return }
            let content = UNMutableNotificationContent()
            content.title = title
            content.body = body
            content.sound = .default
            content.interruptionLevel = .active
            let request = UNNotificationRequest(
                identifier: "skydive-reply-\(UUID().uuidString)",
                content: content,
                trigger: nil
            )
            try? await center.add(request)
        }
    }

    private func clearNotes() {
        lastHelp = nil
        lastServerReplyAt = -Double.infinity
        acceptingNotesSince = .infinity
        noteExpiry?.cancel()
        noteExpiry = nil
        note = nil
    }

    private func cancelContact() {
        contactTimeout?.cancel()
        contactTimeout = nil
        guard touching || cursor.dragStart != nil else { return }
        cursor = GlideCursor(width: cursor.width, height: cursor.height)
        transition = UUID()
        frameGate.signal()
        if touching, let device { Task { try? await device.command(.releaseAllInput) } }
        touching = false
    }

    private func resetTouchTimeout() {
        contactTimeout?.cancel()
        contactTimeout = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(6)) } catch { return }
            self?.cancelContact()
        }
    }

    func refreshSpeechGate() {
        // Keep voice listening open even while turnBusy in Always-On mode (for live interrupt/steer),
        // AND keep speech open during pendingConfirmation (with TTS barge-in OFF so Skydive's own prompt
        // finishes before listening!) so the user can approve/cancel hands-free ("Yes" / "Book it" / "Cancel")!
        let confirming = pendingConfirmation != nil
        let allowVoice = streaming && (confirming || !pushToTalkMode || pushToTalkListening)
        let allowBargeIn = streaming && !confirming && !pushToTalkMode
        speech.setListeningGate(allowVoice, allowTTSBargeIn: allowBargeIn)
    }

    func togglePushToTalk() {
        guard streaming, pushToTalkMode, pendingConfirmation == nil else { return }
        // Instant TTS barge-in when tapping Speak while Skydive is talking!
        speech.interruptSpeaking()
        if pushToTalkListening {
            speech.flushPendingUtterance()
            pushToTalkListening = false
            refreshSpeechGate()
        } else {
            pushToTalkListening = true
            refreshSpeechGate()
            message = turnBusy ? "Listening to steer or stop current task…" : "Listening… tap again when finished."
        }
    }

    func interruptActiveTurn() {
        speech.interruptSpeaking()
        pushToTalkListening = false
        guard streaming else { return }
        if turnBusy {
            cancelContact()
            turnBusy = false
            refreshSpeechGate()
            message = "Stopped current task. What would you like to do next?"
            Task {
                try? await sendJSON(["type": "turn.interrupt"])
            }
        } else {
            refreshSpeechGate()
        }
    }

    func submitTextGoal(_ raw: String) {
        let goal = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard streaming, !goal.isEmpty, pendingConfirmation == nil else { return }
        speech.interruptSpeaking()
        pushToTalkListening = false
        refreshSpeechGate()
        Task { @MainActor [weak self] in
            await self?.handleUserUtteranceOrGoal(goal)
        }
    }

    private func handleUserUtteranceOrGoal(_ raw: String) async {
        let goal = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard streaming, !goal.isEmpty else { return }

        // Hands-free verbal confirmation when a Tier-2 high-stakes confirmation prompt is open.
        if pendingConfirmation != nil {
            // Strict 350 ms post-TTS echo-tail guard so Skydive's spoken confirmation prompt can never self-approve!
            guard !speech.speaking && speech.secondsSinceSpeechFinished >= 0.35 else { return }
            if let decision = VerbalConfirmationParser.parse(goal) {
                if decision {
                    approveConfirmation()
                } else {
                    denyConfirmation()
                }
            }
            return
        }

        let now = ProcessInfo.processInfo.systemUptime
        if goal.caseInsensitiveCompare(lastSubmittedUtterance.text) == .orderedSame && (now - lastSubmittedUtterance.at) < 1.2 {
            return
        }
        lastSubmittedUtterance = (goal, now)
        speech.interruptSpeaking()
        if Self.isStopIntent(goal) {
            hasSuspendedTask = false
            interruptActiveTurn()
            return
        }
        if Self.isPauseTaskIntent(goal), turnBusy {
            cancelContact()
            turnBusy = false
            hasSuspendedTask = true
            refreshSpeechGate()
            message = "Task paused. Say “continue” when ready."
            try? await sendJSON(["type": "turn.pause_task"])
            return
        }
        if Self.isResumeTaskIntent(goal), hasSuspendedTask, !turnBusy {
            guard let snap = await snapshotCurrentFramePayload() else { return }
            hasSuspendedTask = false
            turnBusy = true
            refreshSpeechGate()
            message = "Resuming paused task…"
            try? await sendJSON([
                "type": "turn.resume_task",
                "outside": snap.outside,
                "width": snap.width,
                "height": snap.height,
                "mime_type": "image/jpeg",
                "image": snap.b64,
            ])
            return
        }
        if Self.isStatusQueryIntent(goal) {
            try? await sendJSON(["type": "turn.status_query"])
            return
        }
        hasSuspendedTask = false
        if turnBusy {
            await steerTurn(newGoal: goal)
        } else {
            await beginTurn(goal: goal)
        }
    }

    private func deliverConfirmationBanner(summary: String, reason: String) {
        Task {
            let center = UNUserNotificationCenter.current()
            let settings = await center.notificationSettings()
            let status = settings.authorizationStatus
            guard status == .authorized || status == .provisional else { return }
            let content = UNMutableNotificationContent()
            content.title = "Confirm Skydive Action"
            content.subtitle = summary
            content.body = reason + " (Long-press or pull down banner to Approve without leaving this app.)"
            content.sound = .default
            content.categoryIdentifier = ConfirmationNotificationProxy.categoryID
            content.interruptionLevel = .timeSensitive
            let request = UNNotificationRequest(
                identifier: "skydive-confirm-active",
                content: content,
                trigger: nil
            )
            try? await center.add(request)
        }
    }

    /// RSI Loop 8: When the user approves inside Skydive (`leftApp == false`), wait up to 12s for them
    /// to return to the target app (`leftApp == true`) + settle a fresh frame so `GlideCursor.permitsCommand` succeeds!
    private func waitForTargetAppReturnIfNeeded() async {
        guard !leftApp else { return }
        message = "Approved! Switch back to your app to deliver the action…"
        let deadline = ContinuousClock.now.advanced(by: .seconds(12))
        while ContinuousClock.now < deadline && streaming && !leftApp {
            try? await Task.sleep(for: .milliseconds(60), clock: .continuous)
        }
        if leftApp {
            let cutoff = Date().addingTimeInterval(0.30)
            _ = await snapshotCurrentFramePayload(newerThan: cutoff, requireOutside: true)
        }
    }

    func approveConfirmation() {
        guard let pending = pendingConfirmation else { return }
        pendingConfirmation = nil
        activity.clearConfirmation()
        UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: ["skydive-confirm-active"])
        if issue == .confirmation { issue = nil }
        let cont = localConfirmContinuation
        localConfirmContinuation = nil
        Task { @MainActor [weak self] in
            guard let self else {
                cont?.resume(returning: false)
                return
            }
            await self.waitForTargetAppReturnIfNeeded()
            if pending.isLocalIntercept {
                cont?.resume(returning: true)
            } else {
                try? await self.sendJSON([
                    "type": "turn.confirm_response",
                    "confirm_id": pending.id,
                    "approved": true,
                ])
            }
            self.refreshSpeechGate()
        }
    }

    func denyConfirmation() {
        guard let pending = pendingConfirmation else { return }
        pendingConfirmation = nil
        activity.clearConfirmation()
        UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: ["skydive-confirm-active"])
        if issue == .confirmation { issue = nil }
        if pending.isLocalIntercept {
            localConfirmContinuation?.resume(returning: false)
            localConfirmContinuation = nil
        } else {
            turnBusy = false
            Task {
                try? await sendJSON([
                    "type": "turn.confirm_response",
                    "confirm_id": pending.id,
                    "approved": false,
                ])
            }
        }
        refreshSpeechGate()
        message = pushToTalkMode ? "Action cancelled. Tap Speak for a new request." : "Action cancelled. What would you like to do?"
    }

    private func requestLocalConfirmation(id: String, summary: String, reason: String) async -> Bool {
        let prompt = PendingActionConfirmation(id: id, summary: summary, reason: reason, isLocalIntercept: true)
        pendingConfirmation = prompt
        issue = .confirmation
        refreshSpeechGate()
        // Pop open interactive Dynamic Island notch Approve/Cancel buttons + fallback notification banner + verbal prompt
        _ = activity.requestConfirmation(id: id, summary: summary, reason: reason)
        if leftApp {
            deliverConfirmationBanner(summary: summary, reason: reason)
        }
        speech.speak("Confirm: \(summary). Say yes to approve, or cancel.")
        if let alertNote = SessionNote(.help, "Confirm: \(summary)") {
            display(alertNote, arrival: ProcessInfo.processInfo.systemUptime, speakAloud: false)
        }
        return await withCheckedContinuation { (continuation: CheckedContinuation<Bool, Never>) in
            self.localConfirmContinuation = continuation
        }
    }

    func resumeFromButton(_ model: ProbeModel) {
        guard paused else { return }
        if needsUnmute {
            do { try AVAudioApplication.shared.setInputMuted(false) }
            catch { message = "Couldn’t unmute Skydive."; return }
        }
        resume(model)
    }

    func resume(_ model: ProbeModel) {
        guard connected, !leftApp, !armed, !model.backgrounded,
              let device, model.session?.id == device.id else { return }
        transition = UUID()
        needsUnmute = false
        paused = false
        armed = true
        shareAfter = Date()
        frameTime = .distantPast
        do {
            try speech.start()
        } catch {
            stop("Couldn’t start on-device speech: \(error.localizedDescription)", .connectionFailed)
            return
        }
        diagnostics.sharing(true)
        acceptingNotesSince = ProcessInfo.processInfo.systemUptime
        issue = nil
        audioReady = true
        quietInput = false
        activity.ensureActive()
        activity.update(.sharing)
        activity.follow(speech.waveform)
        diagnostics.firstSound()
        pushToTalkListening = false
        refreshSpeechGate()
        message = pushToTalkMode ? "Tap Speak or type a request below." : "What would you like to do?"
        monitorAudio()
    }

    private func monitorAudio() {
        audioMonitor?.cancel()
        audioMonitor = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(500)) } catch { return }
                guard !Task.isCancelled, let self, self.streaming else { return }
                let session = AVAudioSession.sharedInstance()
                self.diagnostics.route(
                    muted: AVAudioApplication.shared.isInputMuted,
                    builtIn: session.currentRoute.inputs.contains { $0.portType == .builtInMic },
                    recordingOnly: session.category == .record,
                    signal: self.speech.waveform.hasSignal
                )
                self.diagnostics.input(
                    frames: self.speech.waveform.inputFrames,
                    forwarded: self.speech.waveform.inputFrames,
                    signal: self.speech.waveform.hasSignal,
                    status: 0
                )
                self.diagnostics.media(
                    audio: self.speech.waveform.inputFrames / 960,
                    video: self.sentVideoFrames,
                    seconds: Double(self.speech.waveform.inputFrames) / 48000.0,
                    energy: self.speech.waveform.hasSignal ? 1.0 : 0.0
                )
                if AVAudioApplication.shared.isInputMuted {
                    self.pause()
                    self.issue = .muted
                    self.needsUnmute = true
                    self.message = "Skydive’s microphone is muted."
                    return
                }
            }
        }
    }

    func pause() {
        guard streaming else { return }
        launcher.cancelLaunch()
        transition = UUID()
        cancelContact()
        if let cont = localConfirmContinuation {
            localConfirmContinuation = nil
            cont.resume(returning: false)
        }
        pendingConfirmation = nil
        turnBusy = false
        pushToTalkListening = false
        Task { try? await sendJSON(["type": "session.pause"]) }
        armed = false
        paused = true
        frameGate.signal()
        shareAfter = .distantFuture
        frameTime = .distantPast
        audioMonitor?.cancel(); audioMonitor = nil; audioReady = false
        speech.stop()
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        diagnostics.sharing(false)
        clearNotes()
        issue = nil
        activity.update(.paused)
        message = "Your screen and microphone are off."
    }

    func background(_ value: Bool) {
        guard active, leftApp != value else { return }
        cancelContact()
        leftApp = value
        activity.setBackgrounded(value)
        guard connected else {
            if value { stop("Stay in Skydive while the session connects.", .setupInterrupted) }
            return
        }
        transition = UUID()
        frameGate.signal()
        frameTime = .distantPast
        cursor = GlideCursor(width: cursor.width, height: cursor.height)
        if armed { shareAfter = Date().addingTimeInterval(0.15) }
    }

    func stop(_ reason: String = "Session ended.", _ end: GlideReport.End = .stopped) {
        guard active else { return }
        launcher.cancelLaunch()
        if let audioObserver { NotificationCenter.default.removeObserver(audioObserver) }
        audioObserver = nil
        cancelContact()
        if let cont = localConfirmContinuation {
            localConfirmContinuation = nil
            cont.resume(returning: false)
        }
        pendingConfirmation = nil
        turnBusy = false
        pushToTalkListening = false
        liveTranscript = ""
        speech.stop()
        clearNotes()
        let failureIssue: ControlIssue? = switch end {
        case .phoneDisconnected: .disconnected
        case .channelClosed, .serviceEnded, .serviceError: .service
        case .confirmation: .confirmation
        default: nil
        }
        activity.end(issue: failureIssue)
        issue = nil
        diagnostics.finish(end)
        if let usageAccount { diagnostics.measureEnd(usageAccount) }
        needsUnmute = false
        active = false; connected = false; generation = UUID()
        armed = false; paused = false
        audioMonitor?.cancel(); audioMonitor = nil; audioReady = false
        transition = UUID()
        frameGate.signal()
        frameModel?.liveFrameSignal?.finish()
        frameModel?.liveFrameSignal = nil
        let disconnectVPN = Self.disconnectVPNOnStop
        if let model = frameModel, let id = device?.id {
            Task { @MainActor in
                guard !self.active else { return }
                if model.session?.id == id, !model.closing {
                    await model.stop()
                }
                if disconnectVPN {
                    model.localConnection.disconnect()
                }
            }
        }
        frameModel = nil
        heartbeat?.cancel(); heartbeat = nil
        run?.cancel(); pump?.cancel(); run = nil; pump = nil
        socket?.cancel(with: .normalClosure, reason: nil)
        socket = nil
        device = nil
        try? AVAudioSession.sharedInstance().setPreferredInput(nil)
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        message = end == .stopped || end == .hangup ? "" : reason
    }

    func start(_ model: ProbeModel, _ account: GlideAccount, meter: Task<AccountUsage?, Never>, tappedAt: Double) {
        guard !active, model.canArmControlDemo, let session = model.session,
              let frame = model.latestFrame, frame.image.height > frame.image.width else {
            message = "Connect your iPhone in portrait first."; return
        }
        active = true; message = "Connecting to Antigravity…"; device = session
        frameModel = model
        origin = ProcessInfo.processInfo.systemUptime
        failedInputs = 0; frameTime = .distantPast; lastAction = .distantPast
        failedLaunches.removeAll()
        failedDirectLaunches.removeAll()
        leftApp = false; checking = false; inputs = 0; receipts.removeAll()
        sentVideoFrames = 0
        turnBusy = false; pendingConfirmation = nil; liveTranscript = ""; currentGoal = ""
        originalSize = CGSize(width: frame.image.width, height: frame.image.height)
        // 540px width (~1.5x logical Retina) cuts JPEG size & vision prefill latency ~2x while keeping crisp UI text.
        cursor = GlideCursor(width: 540, height: 2 * Int((270 * originalSize.height / originalSize.width).rounded()))
        let id = generation
        feedback = NavigationFeedback()
        diagnostics.start(at: origin, tappedAt: tappedAt)
        usageAccount = account
        diagnostics.measureStart(meter)
        failure = .connectionFailed

        ConfirmationNotificationProxy.registerCategories()
        UNUserNotificationCenter.current().delegate = confirmNotificationProxy
        confirmNotificationProxy.onDecision = { [weak self] approved in
            Task { @MainActor [weak self] in
                guard let self, self.generation == id, self.pendingConfirmation != nil else { return }
                if approved {
                    self.approveConfirmation()
                } else {
                    self.denyConfirmation()
                }
            }
        }
        SkydiveConfirmationCenter.shared.onDecision = { [weak self] confirmID, approved in
            guard let self, self.generation == id, let pending = self.pendingConfirmation else { return }
            guard confirmID.isEmpty || pending.id == confirmID else { return }
            if approved {
                self.approveConfirmation()
            } else {
                self.denyConfirmation()
            }
        }

        speech.onTranscriptUpdate = { [weak self] partial in
            self?.liveTranscript = partial
        }
        speech.onBargeIn = { [weak self] in
            guard let self, self.generation == id else { return }
            self.noteExpiry?.cancel()
        }
        speech.onUtterance = { [weak self] spoken in
            guard let self, self.generation == id, self.streaming else { return }
            self.pushToTalkListening = false
            self.refreshSpeechGate()
            Task { @MainActor [weak self] in
                await self?.handleUserUtteranceOrGoal(spoken)
            }
        }

        audioObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: AVAudioSession.sharedInstance(),
            queue: .main
        ) { [weak self] note in
            guard let type = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                  type == AVAudioSession.InterruptionType.began.rawValue else { return }
            Task { @MainActor in
                guard let self, self.generation == id else { return }
                self.diagnostics.interruption()
                if self.streaming {
                    self.pause()
                    self.issue = .interrupted
                    self.message = ControlIssue.interrupted.hint
                }
            }
        }

        run = Task {
            do {
                try await SkydiveSpeech.requestPermissions()
                try Task.checkCancellation()
                try await connect(model, account)
            } catch {
                if generation == id { stop(error.localizedDescription, failure) }
            }
        }
    }

    private func sendJSON(_ object: [String: Any]) async throws {
        guard let socket else { throw GlideError("Bridge connection is closed.") }
        let data = try JSONSerialization.data(withJSONObject: object)
        guard let text = String(data: data, encoding: .utf8) else {
            throw GlideError("Failed to encode bridge packet.")
        }
        try await socket.send(.string(text))
    }

    nonisolated private static func encodeFrameJPEG(_ cgImage: CGImage, targetWidth: Int, targetHeight: Int) -> String? {
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1.0
        format.opaque = true
        let size = CGSize(width: targetWidth, height: targetHeight)
        let rendered = UIGraphicsImageRenderer(size: size, format: format).image { _ in
            UIImage(cgImage: cgImage).draw(in: CGRect(origin: .zero, size: size))
        }
        return rendered.jpegData(compressionQuality: 0.62)?.base64EncodedString()
    }

    private func snapshotCurrentFramePayload(
        newerThan cutoff: Date? = nil,
        requireOutside: Bool = false
    ) async -> (b64: String, width: Int, height: Int, outside: Bool)? {
        if let cutoff {
            let deadline = ContinuousClock.now.advanced(by: .milliseconds(requireOutside ? 1800 : 1400))
            while ContinuousClock.now < deadline && streaming {
                let outsideReady = !requireOutside || leftApp
                if outsideReady,
                   let frame = frameModel?.latestFrame,
                   frame.metadata.orientation == .portrait,
                   frame.metadata.receivedAt > cutoff {
                    if frame.metadata.receivedAt > frameTime {
                        frameTime = frame.metadata.receivedAt
                        frameGate.signal()
                    }
                    break
                }
                try? await Task.sleep(for: .milliseconds(45), clock: .continuous)
            }
        }
        guard let frame = frameModel?.latestFrame,
              frame.metadata.orientation == .portrait else { return nil }
        let targetW = cursor.width
        let targetH = cursor.height
        let outside = leftApp
        let cg = frame.image
        guard let b64 = await Task.detached(priority: .userInitiated, operation: {
            Self.encodeFrameJPEG(cg, targetWidth: targetW, targetHeight: targetH)
        }).value else { return nil }
        sentVideoFrames += 1
        return (b64, targetW, targetH, outside)
    }

    private func steerTurn(newGoal: String) async {
        guard streaming, turnBusy, pendingConfirmation == nil else { return }
        cancelContact()
        guard let snap = await snapshotCurrentFramePayload() else { return }
        currentGoal = newGoal
        refreshSpeechGate()
        message = "Steering → “\(newGoal)”"
        display(SessionNote(.progress, "Redirecting…"))
        do {
            try await sendJSON([
                "type": "turn.steer",
                "goal": newGoal,
                "outside": snap.outside,
                "width": snap.width,
                "height": snap.height,
                "mime_type": "image/jpeg",
                "image": snap.b64,
            ])
        } catch {
            turnBusy = false
            refreshSpeechGate()
            stop("Lost connection to Antigravity bridge server.", .channelClosed)
        }
    }

    private func beginTurn(goal: String) async {
        guard streaming, !turnBusy, pendingConfirmation == nil else { return }
        guard let snap = await snapshotCurrentFramePayload() else {
            display(SessionNote(.help, "Hold your iPhone upright and wait for screen capture."))
            return
        }
        turnBusy = true
        currentGoal = goal
        refreshSpeechGate()
        message = "“\(goal)”"
        do {
            try await sendJSON([
                "type": "turn.start",
                "turn_id": UUID().uuidString,
                "goal": goal,
                "outside": snap.outside,
                "width": snap.width,
                "height": snap.height,
                "mime_type": "image/jpeg",
                "image": snap.b64,
            ])
        } catch {
            turnBusy = false
            refreshSpeechGate()
            stop("Lost connection to Antigravity bridge server.", .channelClosed)
        }
    }

    private func connect(_ model: ProbeModel, _ account: GlideAccount) async throws {
        let (wsRequest, chosenModel) = try account.liveWebSocketRequest()
        let ws = wsSession.webSocketTask(with: wsRequest)
        socket = ws
        ws.resume()

        let linksEnabled = !UserDefaults.standard.bool(forKey: "launch.disabled") && skydive_launch_available()
        let alarmEnabled = linksEnabled && UserDefaults.standard.bool(forKey: "launch.alarmRoutine")

        try await sendJSON([
            "type": "session.start",
            "model": chosenModel,
            "quick_launch": linksEnabled,
            "alarm_shortcut": alarmEnabled,
            "judge_mode": SpeechPreferences.judgeMode,
        ])

        let readyMsg = try await ws.receive()
        try Task.checkCancellation()
        guard case .string(let readyText) = readyMsg,
              let readyData = readyText.data(using: .utf8),
              let readyJSON = try? JSONSerialization.jsonObject(with: readyData) as? [String: Any] else {
            throw GlideError("Invalid handshake from Antigravity server.")
        }
        if readyJSON["type"] as? String == "error" {
            let detail = (readyJSON["error"] as? [String: Any])?["message"] as? String
            throw GlideError(detail ?? "Antigravity server rejected the session.")
        }
        guard readyJSON["type"] as? String == "session.ready" else {
            throw GlideError("Antigravity server did not complete session handshake.")
        }

        activity.setBackgrounded(leftApp)
        activity.start()
        diagnostics.connected()
        connected = true
        resume(model)
        try Task.checkCancellation()

        let renderer = SkydiveRenderer(width: cursor.width, height: cursor.height)
        let (signals, signal) = AsyncStream<Void>.makeStream(bufferingPolicy: .bufferingNewest(1))
        model.liveFrameSignal = signal

        heartbeat = Task { [weak self] in
            while !Task.isCancelled {
                signal.yield(())
                let fast = self.map { $0.feedback.pending != nil || Date() <= $0.shareAfter } ?? false
                do { try await Task.sleep(for: fast ? .milliseconds(30) : .milliseconds(120), clock: .continuous) } catch { return }
            }
        }

        pump = Task { [weak self] in
            var processed = Date.distantPast
            var pacing = ScreenPacing()
            var wait = ControlWait()
            for await _ in signals {
                guard !Task.isCancelled, let self else { return }
                let frame = model.latestFrame
                let channelOpen = self.socket != nil
                let state = GlideControlState.evaluate(
                    sameDevice: self.device != nil && model.session?.id == self.device?.id,
                    channelOpen: channelOpen,
                    background: self.streaming && self.leftApp == model.backgrounded && Date() > self.shareAfter,
                    inputReady: model.inputReady,
                    freshFrame: frame.map { self.valid($0) && $0.metadata.receivedAt > self.shareAfter } ?? false
                )
                if self.streaming && self.leftApp == model.backgrounded && Date() > self.shareAfter {
                    let reason: ControlIssue?
                    if self.pendingConfirmation != nil { reason = .confirmation }
                    else if self.checking { reason = .safety }
                    else if let frame, frame.metadata.orientation != .portrait { reason = .orientation }
                    else if !model.inputReady { reason = .touch }
                    else if state == .paused { reason = .screen }
                    else { reason = nil }
                    let currentIssue = wait.update(reason, now: ProcessInfo.processInfo.systemUptime)
                    if currentIssue != self.issue { self.issue = currentIssue }
                } else {
                    wait = ControlWait()
                }

                self.diagnostics.tick(
                    unavailable: state == .paused && self.streaming && Date() > self.shareAfter &&
                        self.leftApp == model.backgrounded && (frame == nil || frame.map(self.valid) == false)
                )

                switch state {
                case .disconnected:
                    self.stop(
                        channelOpen ? "Phone control disconnected." : "Antigravity bridge closed.",
                        channelOpen ? .phoneDisconnected : .channelClosed
                    )
                    return
                case .paused:
                    if !model.inputReady || (frame != nil && frame?.metadata.orientation != .portrait) {
                        self.cancelContact()
                        if self.frameTime != .distantPast {
                            self.transition = UUID()
                            self.frameGate.signal()
                            self.cursor = GlideCursor(width: self.cursor.width, height: self.cursor.height)
                        }
                    }
                    self.frameTime = .distantPast
                case .ready:
                    guard let f = frame, f.metadata.receivedAt > processed else { continue }
                    let stamp = f.metadata.receivedAt
                    let prior = model.previousFrameTime
                    guard !self.scrollInFlight, self.feedback.canSample(previous: prior, frame: stamp) else { continue }
                    let urgent = self.feedback.pending != nil || self.touching || self.frameTime <= max(self.lastAction, self.shareAfter)
                    guard pacing.shouldRender(stamp, urgent: urgent) else { continue }
                    let started = ProcessInfo.processInfo.systemUptime
                    let before = self.transition
                    let compare = self.feedback.pending == nil && !self.touching &&
                        self.frameTime > max(self.lastAction, self.shareAfter) &&
                        stamp.timeIntervalSince(self.frameTime) < 1
                    let pending = self.feedback.pending
                    let scroll = self.feedback.vertical ? pending : nil
                    let result = await renderer.prepare(
                        f.image,
                        time: stamp,
                        compareWith: compare ? self.frameTime : nil,
                        scrollEnded: scroll,
                        tapTarget: self.feedback.target,
                        reference: self.frameTime
                    )
                    guard !Task.isCancelled, before == self.transition, self.streaming,
                          self.leftApp == model.backgrounded, stamp > self.shareAfter,
                          model.inputReady, model.session?.id == self.device?.id,
                          self.socket != nil, self.valid(f), model.latestFrame.map(self.valid) == true else { continue }
                    guard !self.scrollInFlight, pending == self.feedback.pending, let result,
                          self.feedback.ready(previous: prior, frame: stamp, switchChanged: result.switchChanged) else { continue }
                    pacing.rendered(duplicate: result.duplicate)
                    if result.moving {
                        processed = stamp
                        self.diagnostics.render(since: started, skipped: true, moving: true)
                        continue
                    }
                    if result.duplicate && self.frameTime > self.lastAction && !self.touching {
                        processed = stamp
                        self.diagnostics.render(since: started, skipped: true)
                        continue
                    }
                    processed = stamp
                    self.diagnostics.render(since: started, skipped: false, settleLimit: result.settleLimitReached)
                    if let lift = self.feedback.pending {
                        if self.feedback.tap { self.diagnostics.tapFrame(delay: Date().timeIntervalSince(lift)) }
                        else { self.diagnostics.navigationFrame(delay: Date().timeIntervalSince(lift)) }
                        self.feedback.published(at: ProcessInfo.processInfo.systemUptime)
                    }
                    self.frameTime = stamp
                    self.frameGate.signal()
                    self.diagnostics.frame(age: -self.frameTime.timeIntervalSinceNow)
                }
            }
        }

        while !Task.isCancelled {
            let incoming: URLSessionWebSocketTask.Message
            do {
                incoming = try await ws.receive()
            } catch {
                break
            }
            let arrival = ProcessInfo.processInfo.systemUptime
            switch incoming {
            case .string(let text):
                if let data = text.data(using: .utf8) {
                    try await receive(data, model, arrival: arrival)
                }
            case .data(let data):
                try await receive(data, model, arrival: arrival)
            @unknown default:
                break
            }
        }
        try Task.checkCancellation()
        stop("Connection to Antigravity bridge closed.", .channelClosed)
    }

    private func valid(_ f: RemoteDisplayFrame) -> Bool {
        valid(f, maxAge: GlideFrameValidity.singleStepMaxAge)
    }

    private func valid(_ f: RemoteDisplayFrame, maxAge: TimeInterval) -> Bool {
        let inBatch = maxAge > GlideFrameValidity.singleStepMaxAge
        return GlideFrameValidity.isValid(
            portrait: f.metadata.orientation == .portrait,
            sameSize: f.image.width == Int(originalSize.width) && f.image.height == Int(originalSize.height),
            ageSeconds: -f.metadata.receivedAt.timeIntervalSinceNow,
            inActiveBatch: inBatch
        )
    }

    private func receive(_ bytes: Data, _ model: ProbeModel, arrival: Double) async throws {
        failure = .invalidEvent
        guard let event = try JSONSerialization.jsonObject(with: bytes) as? [String: Any] else { return }
        if let progress = SessionNote.label(event) {
            if !checking, arrival >= acceptingNotesSince { display(progress, arrival: arrival) }
            return
        }
        switch event["type"] as? String {
        case "computer.turn.completed":
            turnBusy = false
            if pendingConfirmation != nil {
                pendingConfirmation = nil
                activity.clearConfirmation()
                UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: ["skydive-confirm-active"])
                if issue == .confirmation { issue = nil }
                if let cont = localConfirmContinuation {
                    localConfirmContinuation = nil
                    cont.resume(returning: false)
                }
            }
            refreshSpeechGate()
            if note == nil || note?.kind == .progress {
                display(nil)
                message = pushToTalkMode ? "Tap Speak or type your next request." : "What would you like to do?"
            }
            return
        case "computer.confirm_request":
            let confirmID = (event["confirm_id"] as? String) ?? UUID().uuidString
            let summary = (event["summary"] as? String) ?? "Confirm requested action"
            let reason = (event["reason"] as? String) ?? "This action requires your approval before continuing."
            pendingConfirmation = PendingActionConfirmation(
                id: confirmID,
                summary: summary,
                reason: reason,
                isLocalIntercept: false
            )
            issue = .confirmation
            refreshSpeechGate()
            // Pop open interactive Dynamic Island notch Approve/Cancel buttons + fallback notification banner + verbal prompt
            _ = activity.requestConfirmation(id: confirmID, summary: summary, reason: reason)
            if leftApp {
                deliverConfirmationBanner(summary: summary, reason: reason)
            }
            speech.speak("Confirm: \(summary). Say yes to approve, or cancel.")
            if let alertNote = SessionNote(.help, "Confirm: \(summary)") {
                display(alertNote, arrival: arrival, speakAloud: false)
            }
            return
        case "error":
            diagnostics.serviceError(event, arrival: arrival)
            turnBusy = false
            refreshSpeechGate()
            let errDetail = ((event["error"] as? [String: Any])?["message"] as? String)
                ?? "Antigravity bridge returned an error."
            display(SessionNote(.help, errDetail), arrival: arrival)
            return
        case "session.closed":
            failure = .serviceEnded
            throw GlideError("Antigravity bridge ended the session.")
        case "test.inject_goal":
            if let injected = (event["goal"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
               !injected.isEmpty, streaming, pendingConfirmation == nil {
                speech.interruptSpeaking()
                pushToTalkListening = false
                refreshSpeechGate()
                Task { @MainActor [weak self] in
                    await self?.handleUserUtteranceOrGoal(injected)
                }
            }
            return
        case "computer.commands":
            diagnostics.batch()
        default:
            return
        }

        let updates = (event["updates"] as? [[String: Any]] ?? []).filter { $0["op"] as? String == "ready" }
        var actionCommandIDs = [String]()
        var snapshotCutoff: Date?
        var leftSkydiveInBatch = false
        var executedInCurrentBatch = false
        var previousBatchKind: String?
        var batchFailedReason: String?
        var batchReply: SessionNote?

        func flushReply() {
            guard let reply = batchReply else { return }
            batchReply = nil
            let shouldSpeak = reply.kind == .reply || reply.kind == .help
            display(reply, arrival: arrival, speakAloud: shouldSpeak)
            ReplyInbox.shared.receive(SavedReply(id: UUID(), date: Date(), note: reply))
        }
        defer { flushReply() }

        for (index, item) in updates.enumerated() {
            try Task.checkCancellation()
            guard let id = item["command_id"] as? String, !id.isEmpty,
                  let body = item["command"] as? [String: Any] else { throw GlideError("Invalid command.") }
            if receipts[id] != nil { continue }
            let kind = body["type"] as? String
            if kind != "computer.ink" { flushReply() }
            let began = ProcessInfo.processInfo.systemUptime
            let launch = QuickLaunch.parse(body)
            let directLaunch = launch == nil ? DirectAppLaunch.parse(body) : nil
            let actionKind: GlideReport.Kind
            if let launch { actionKind = launch == .routine ? .shortcut : .launch }
            else if directLaunch != nil { actionKind = .launch }
            else { actionKind = GlideCursor.requestsHome(body) ? .home : .init(command: kind) }

            if kind == "computer.ink" || kind == "computer.annotations.clear" {
                let reply = SessionNote.ink(body)
                let allowed = streaming && arrival >= acceptingNotesSince
                let handled = allowed && (reply != nil || kind == "computer.annotations.clear")
                if handled {
                    if let reply {
                        if reply.kind == .done {
                            message = reply.text
                            speech.speak(reply.text)
                        } else {
                            if let prior = batchReply, reply.kind == .reply {
                                batchReply = prior.appending(reply)
                            } else {
                                flushReply()
                                batchReply = reply
                            }
                            if !ReplyPipeline.nextInkCoalesces(in: updates, after: index, receipts: receipts, allowed: allowed) {
                                flushReply()
                            }
                        }
                    } else if ReplyPipeline.shouldClearNote(note) {
                        display(nil)
                    }
                }
                if !handled { diagnostics.record(.feedback, allowed ? .unsupported : .paused, since: began, arrival: arrival) }
                receipts[id] = ["command_id": id, "status": handled ? "succeeded" : "failed"]
                continue
            }

            if kind == "computer.hangup" {
                diagnostics.record(actionKind, .ended, since: began)
                stop("Voice assistant ended the session.", .hangup)
                return
            }

            if kind == "computer.confirm" {
                let approved = await requestLocalConfirmation(
                    id: id,
                    summary: "Model requested confirmation",
                    reason: "Review the current iPhone screen before proceeding."
                )
                if !approved {
                    diagnostics.record(actionKind, .safetyCheck, since: began)
                    turnBusy = false
                    refreshSpeechGate()
                    try? await sendJSON(["type": "turn.cancel"])
                    return
                }
                continue
            }

            var linkPath: GlideReport.LinkPath?
            var pickupMs: Int?
            var serviceMs: Int?
            var unconfirmed = false
            var scrollStep: GlideReport.Scroll?
            var tapPoint: CGPoint?
            var tapped = false
            var navigated = false
            var verticalScroll = false
            var cmdIssue: GlideReport.Result = .paused
            let before = inputs
            var receipt: [String: Any] = ["command_id": id, "status": "succeeded"]

            do {
                let current = transition
                guard streaming, leftApp == model.backgrounded,
                      launch != nil || directLaunch != nil || GlideCursor.permitsCommand(body, outsideApp: leftApp) else {
                    throw GlideError("Screen control paused.")
                }
                if !executedInCurrentBatch {
                    guard feedback.accepts(arrival: arrival, kind: kind) else {
                        cmdIssue = .oldView
                        throw GlideError("Waiting for a command based on the new screen.")
                    }

                    let until = ContinuousClock.now.advanced(by: .milliseconds(1200))
                    try await frameGate.wait(until: until) {
                        frameTime <= max(lastAction, shareAfter) && transition == current
                    }
                    diagnostics.frameWait(since: began)
                    cmdIssue = transition != current ? .screenChanged : (!model.inputReady ? .inputUnavailable : .frameTimeout)
                    guard transition == current, streaming, leftApp == model.backgrounded,
                          frameTime > max(lastAction, shareAfter) else { throw GlideError("Screen changed.") }
                } else {
                    let subDelayMs = GlideBatchPolicy.subStepDelayMilliseconds(kind: kind, previousKind: previousBatchKind)
                    try await Task.sleep(for: .milliseconds(subDelayMs), clock: .continuous)
                    guard transition == current, streaming, leftApp == model.backgrounded else {
                        throw GlideError("Screen changed.")
                    }
                }
                cmdIssue = actionKind == .unknown ? .unsupported : .invalidAction

                if kind == "computer.wait" || kind == "computer.sleep" {
                    let seconds = (body["duration"] ?? body["seconds"]) as? Double ?? ((body["ms"] as? Double ?? 250) / 1000)
                    try await Task.sleep(for: .seconds(min(2, max(0, seconds))))
                } else if kind == "computer.inspect" {
                    // Handled via post-command frame snapshot.
                } else if let directLaunch {
                    cmdIssue = checking ? .safetyCheck : .inputUnavailable
                    guard !checking, !touching, cursor.dragStart == nil, model.inputReady,
                          let device, model.session?.id == device.id, model.latestFrame.map(valid) == true,
                          !UserDefaults.standard.bool(forKey: "launch.disabled"),
                          !failedDirectLaunches.contains(directLaunch) else {
                        throw GlideError("Direct launch unavailable.")
                    }
                    let sessionID = generation
                    let (opened, path) = try await launcher.openDirectApp(directLaunch) {
                        streaming && !checking && generation == sessionID && model.session?.id == device.id
                    }
                    linkPath = path
                    pickupMs = launcher.pickupMs
                    serviceMs = launcher.serviceMs
                    try Task.checkCancellation()
                    guard sessionID == generation, streaming else { throw GlideError("Session changed.") }
                    if path.blocksRepeat { failedDirectLaunches.insert(directLaunch) }
                    cmdIssue = .deliveryFailed
                    guard opened || path.needsVerification else { throw GlideError("Use visual navigation.") }
                    if opened { inputs += 1; executedInCurrentBatch = true }
                    else {
                        unconfirmed = true
                        failedInputs += 1
                        receipt["status"] = "failed"
                    }
                    navigated = true
                    leftSkydiveInBatch = true
                    lastAction = Date()
                    snapshotCutoff = lastAction.addingTimeInterval(0.38)
                    shareAfter = lastAction.addingTimeInterval(0.20)
                    frameTime = .distantPast
                } else if let launch {
                    if launch == .routine {
                        let approved = await requestLocalConfirmation(
                            id: id,
                            summary: "Run 'Skydive Alarms' Apple Shortcut",
                            reason: "Apple Shortcuts execute outside Skydive with full Shortcut permissions."
                        )
                        if !approved {
                            cmdIssue = .safetyCheck
                            turnBusy = false
                            refreshSpeechGate()
                            try? await sendJSON(["type": "turn.cancel"])
                            throw GlideError("Shortcut cancelled by user.")
                        }
                    }
                    cmdIssue = checking ? .safetyCheck : .inputUnavailable
                    guard !checking, !touching, cursor.dragStart == nil, model.inputReady,
                          let device, model.session?.id == device.id, model.latestFrame.map(valid) == true,
                          Date().timeIntervalSince(frameTime) < 2.0,
                          launch.permitted(
                              disabled: UserDefaults.standard.bool(forKey: "launch.disabled"),
                              routineEnabled: UserDefaults.standard.bool(forKey: "launch.alarmRoutine"),
                              outside: leftApp,
                              attempted: failedLaunches
                          ) else { throw GlideError("Launch unavailable.") }

                    let sessionID = generation
                    let (opened, path) = try await launcher.openApp(launch) {
                        streaming && !checking && generation == sessionID && model.session?.id == device.id
                    }
                    linkPath = path
                    pickupMs = launcher.pickupMs
                    serviceMs = launcher.serviceMs
                    try Task.checkCancellation()
                    guard sessionID == generation, streaming else { throw GlideError("Session changed.") }
                    if path.blocksRepeat || launch == .routine { failedLaunches.insert(launch) }
                    cmdIssue = .deliveryFailed
                    guard opened || path.needsVerification else { throw GlideError("Use visual navigation.") }
                    if opened { inputs += 1 }
                    else {
                        unconfirmed = true
                        failedInputs += 1
                        receipt["status"] = "failed"
                    }
                    navigated = true
                    leftSkydiveInBatch = true
                    lastAction = Date()
                    snapshotCutoff = lastAction.addingTimeInterval(0.32)
                    shareAfter = lastAction.addingTimeInterval(0.20)
                    frameTime = .distantPast
                } else if GlideCursor.requestsHome(body) {
                    cmdIssue = checking ? .safetyCheck : .inputUnavailable
                    guard !checking, let device, model.session?.id == device.id, model.inputReady,
                          frameTime > lastAction,
                          Date().timeIntervalSince(frameTime) < 2.5, model.latestFrame.map(valid) == true
                    else { throw GlideError("Home unavailable.") }
                    cmdIssue = .deliveryFailed
                    let startedInsideSkydive = !leftApp
                    try await device.command(.buttonTap(.home))
                    try Task.checkCancellation()
                    inputs += 1
                    executedInCurrentBatch = true
                    lastAction = Date()
                    navigated = true
                    if startedInsideSkydive { leftSkydiveInBatch = true }
                    snapshotCutoff = lastAction.addingTimeInterval(startedInsideSkydive ? 0.55 : 0.48)
                    shareAfter = lastAction.addingTimeInterval(0.20)
                    frameTime = .distantPast
                    cursor = GlideCursor(width: cursor.width, height: cursor.height)
                } else if kind == "computer.press",
                          let rawKey = (body["key"] as? String)?.lowercased(),
                          ["enter", "return", "backspace", "delete", "clear_field"].contains(rawKey) {
                    cmdIssue = checking ? .safetyCheck : .inputUnavailable
                    let pressFrameOK = executedInCurrentBatch
                        ? (model.latestFrame.map { self.valid($0, maxAge: 25.0) } ?? false)
                        : (model.latestFrame.map { self.valid($0) } == true)
                    guard !checking, leftApp, model.backgrounded, let device,
                          model.session?.id == device.id, model.inputReady,
                          pressFrameOK else {
                        throw GlideError("Keyboard input unavailable.")
                    }
                    cmdIssue = .deliveryFailed
                    if rawKey == "clear_field" {
                        try await device.command(.keyTap(.character("a"), modifiers: [.command]))
                        try await Task.sleep(for: .milliseconds(35), clock: .continuous)
                        try await device.command(.keyTap(.delete, modifiers: []))
                    } else {
                        let devKey: DeviceKey = (rawKey == "enter" || rawKey == "return") ? .return : .delete
                        let repeatCount = (devKey == .delete) ? max(1, min(48, (body["count"] as? Int) ?? 1)) : 1
                        for _ in 0..<repeatCount {
                            try await device.command(.keyTap(devKey, modifiers: []))
                        }
                    }
                    try Task.checkCancellation()
                    inputs += 1
                    executedInCurrentBatch = true
                    lastAction = Date()
                    snapshotCutoff = lastAction.addingTimeInterval(0.28)
                } else if var action = try cursor.decode(body) {
                    // RSI Loop 6: Snap labeled taps onto exact nearby Vision OCR bounding-box center (~6 ms) before safety check & HID delivery!
                    if case let .tap(rawNX, rawNY) = action, let cg = model.latestFrame?.image {
                        var nx = rawNX
                        var ny = rawNY
                        checking = true
                        if let targetLabel = body["target_label"] as? String, !targetLabel.isEmpty {
                            let postRelocate = (body["post_type_snap"] as? Bool) ?? false
                            let snapped = await ClientSafetyGate.snapTapToOCRLabel(
                                image: cg,
                                normalizedX: nx,
                                normalizedY: ny,
                                targetLabel: targetLabel,
                                keyboardOpen: ((body["keyboard_open"] as? Bool) ?? false) || postRelocate,
                                postTypeRelocate: postRelocate
                            )
                            if snapped.snapped {
                                nx = snapped.x
                                ny = snapped.y
                                action = .tap(x: nx, y: ny)
                            }
                        }
                        let tapRisk = await ClientSafetyGate.inspectTap(
                            image: cg,
                            normalizedX: nx,
                            normalizedY: ny,
                            goal: currentGoal
                        )
                        checking = false
                        if let tapRisk {
                            let labelText = (body["target_label"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                            let tapSummary = labelText.isEmpty ? "Tap sensitive control" : "Tap “\(labelText)”"
                            let approved = await requestLocalConfirmation(
                                id: id,
                                summary: tapSummary,
                                reason: tapRisk
                            )
                            if !approved {
                                cmdIssue = .safetyCheck
                                turnBusy = false
                                refreshSpeechGate()
                                try? await sendJSON(["type": "turn.cancel"])
                                throw GlideError("Tap cancelled by user.")
                            }
                        }
                    } else if case let .typeText(typed) = action,
                              let textRisk = ClientSafetyGate.inspectTypedText(typed) {
                        let approved = await requestLocalConfirmation(
                            id: id,
                            summary: "Type sensitive text",
                            reason: textRisk
                        )
                        if !approved {
                            cmdIssue = .safetyCheck
                            turnBusy = false
                            refreshSpeechGate()
                            try? await sendJSON(["type": "turn.cancel"])
                            throw GlideError("Typing cancelled by user.")
                        }
                    }

                    cmdIssue = checking ? .safetyCheck : .inputUnavailable
                    guard !checking, let device, (executedInCurrentBatch || frameTime > lastAction) else { throw GlideError("Input unavailable.") }
                    if case let .tap(x, y) = action { tapped = true; tapPoint = CGPoint(x: x, y: y) }
                    let size = originalSize
                    cmdIssue = .deliveryFailed
                    if case let .swipe(x, y, endX, endY, _) = action {
                        navigated = true
                        if kind == "computer.scroll" {
                            let distance = abs(endY - y)
                            if abs(endX - x) > distance { scrollStep = .horizontal }
                            else if distance < 0.15 { scrollStep = endY < y ? .fineDown : .fineUp }
                            else if distance < 0.4 { scrollStep = endY < y ? .normalDown : .normalUp }
                            else { scrollStep = endY < y ? .largeDown : .largeUp }
                        }
                        verticalScroll = kind != "computer.hotkey" && abs(endY - y) > abs(endX - x)
                    }
                    scrollInFlight = kind == "computer.scroll"
                    defer { scrollInFlight = false }
                    let isTyping: Bool = if case .typeText = action { true } else { false }
                    let pace = GlideBatchPolicy.deliveryPace(navigated: navigated, isTyping: isTyping)
                    try await PhoneInputDelivery.deliver(
                        action,
                        settleVertical: kind != "computer.hotkey",
                        contextIsValid: {
                            let frameOK = executedInCurrentBatch
                                ? (model.latestFrame.map { self.valid($0, maxAge: GlideFrameValidity.activeBatchMaxAge) } ?? false)
                                : (Date().timeIntervalSince(self.frameTime) < GlideFrameValidity.singleStepMaxAge && model.latestFrame.map { self.valid($0) } == true)
                            return self.transition == current && self.streaming && self.leftApp &&
                                model.backgrounded && model.inputReady &&
                                model.session?.id == device.id && frameOK
                        },
                        send: { event in
                            try await device.command(CellUseRuntime.nativeCommand(event, width: Int(size.width), height: Int(size.height)))
                        },
                        sleep: { delay in try await Task.sleep(for: .seconds(delay * pace)) }
                    )
                    try Task.checkCancellation()
                    inputs += 1
                    executedInCurrentBatch = true
                    lastAction = Date()
                    // Always require a fresh screenshot captured AFTER typing/tapping/swiping finishes!
                    // 420 ms tap settle prevents mid-transition duplicate taps on React Native / Flutter apps (Namma Yatri, Swiggy, Uber).
                    let settlePad: TimeInterval = switch action {
                    case .typeText: 0.25
                    case .tap: 0.42
                    case .swipe: (kind == "computer.hotkey") ? 0.45 : 0.35
                    default: 0.28
                    }
                    snapshotCutoff = lastAction.addingTimeInterval(settlePad)
                }

                try Task.checkCancellation()
                let outcome: GlideReport.Result = unconfirmed ? .deliveryFailed : (inputs > before ? .accepted : .processed)
                diagnostics.record(
                    actionKind, outcome, since: began, arrival: arrival, scroll: scrollStep,
                    link: linkPath, pickupMs: pickupMs, serviceMs: serviceMs
                )
                if inputs > before && streaming {
                    activity.performedAction()
                    lastHelp = nil
                    if note?.kind == .help || note?.kind == .done { display(nil) }
                }
                if (navigated || tapped) && streaming {
                    if note == nil {
                        display(SessionNote(.progress, verticalScroll ? "Scrolling…" : "Checking screen…"))
                    }
                    if navigated { cursor = GlideCursor(width: cursor.width, height: cursor.height) }
                    let nextKind = (index + 1 < updates.count)
                        ? ((updates[index + 1]["command"] as? [String: Any])?["type"] as? String)
                        : nil
                    let isScrollBurstMiddle = GlideBatchPolicy.shouldSkipIntermediateSettle(kind: kind, nextKind: nextKind)
                    if !isScrollBurstMiddle {
                        // At ~1.4 FPS PNG capture on Pro Max screens, waiting for two full frame intervals
                        // in NavigationFeedback burned 2.6s per tap. Wait concisely for the first post-settle frame.
                        let waitTarget = snapshotCutoff ?? lastAction.addingTimeInterval(tapped ? 0.25 : 0.35)
                        let timeout = ContinuousClock.now.advanced(by: .milliseconds(1500))
                        while ContinuousClock.now < timeout && streaming {
                            if let latest = model.latestFrame,
                               latest.metadata.orientation == .portrait,
                               latest.metadata.receivedAt >= waitTarget,
                               (!leftSkydiveInBatch || leftApp) {
                                frameTime = latest.metadata.receivedAt
                                if tapped {
                                    diagnostics.tapFrame(delay: latest.metadata.receivedAt.timeIntervalSince(lastAction))
                                } else {
                                    diagnostics.navigationFrame(delay: latest.metadata.receivedAt.timeIntervalSince(lastAction))
                                }
                                break
                            }
                            try? await Task.sleep(for: .milliseconds(40), clock: .continuous)
                        }
                    }
                }
                previousBatchKind = kind
            } catch {
                try Task.checkCancellation()
                cancelContact()
                if let delivery = error as? PhoneInputDelivery.Failure {
                    switch delivery {
                    case .contextChanged: cmdIssue = .contextChanged
                    case .invalidAction: cmdIssue = .invalidAction
                    }
                }
                diagnostics.record(
                    actionKind, cmdIssue, since: began, arrival: arrival, scroll: scrollStep,
                    link: linkPath, pickupMs: pickupMs, serviceMs: serviceMs
                )
                if cmdIssue != .oldView { failedInputs += 1 }
                receipt["status"] = "failed"
                receipts[id] = receipt
                actionCommandIDs.append(id)
                if !leftApp || !model.backgrounded {
                    batchFailedReason = "paused_in_skydive"
                } else {
                    batchFailedReason = cmdIssue.rawValue
                }
                // Abort remaining micro-batch commands (e.g. orphaned text chunks or submit/tap_after) so we never
                // type a garbled tail onto a failed prefix, while acknowledging the final batch command_id cleanly.
                for rem in updates.dropFirst(index + 1) {
                    if let remID = rem["command_id"] as? String, !remID.isEmpty,
                       let remBody = rem["command"] as? [String: Any],
                       let remKind = remBody["type"] as? String,
                       remKind != "computer.ink", remKind != "computer.annotations.clear" {
                        receipts[remID] = ["command_id": remID, "status": "failed"]
                        actionCommandIDs.append(remID)
                    }
                }
                break
            }

            receipts[id] = receipt
            actionCommandIDs.append(id)
        }

        // Send post-action settled screenshot back to the Antigravity bridge for the next step.
        if let lastCmdID = actionCommandIDs.last, streaming, turnBusy {
            let replyID = UUID().uuidString
            let sent = ProcessInfo.processInfo.systemUptime
            if let snap = await snapshotCurrentFramePayload(
                newerThan: snapshotCutoff,
                requireOutside: leftSkydiveInBatch
            ) {
                var ackPayload: [String: Any] = [
                    "type": "computer.command.acknowledged",
                    "event_id": replyID,
                    "command_id": lastCmdID,
                    "outside": snap.outside,
                    "width": snap.width,
                    "height": snap.height,
                    "mime_type": "image/jpeg",
                    "image": snap.b64,
                ]
                if let batchFailedReason {
                    ackPayload["failed"] = true
                    ackPayload["failure_reason"] = batchFailedReason
                }
                try await sendJSON(ackPayload)
                diagnostics.sentReply(id: replyID, at: sent)
            }
        }
    }
}
