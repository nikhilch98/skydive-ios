import SwiftUI
import UniformTypeIdentifiers

struct GlideHome: View {
    @State private var model = ProbeModel()
    @State private var account = GlideAccount()
    @State private var live = GlideLive()
    @AppStorage("glide.connectedOnce") private var returning = false
    @State private var reconnect: Task<Void, Never>?
    private var canStart: Bool { returning || model.phoneReady }
    @State private var settings = false
    @State private var setup = false
    @State private var serverSheet = false
    @AppStorage("skydive.shareConsent.v3") private var shareConsent = false
    @State private var share = false
    @State private var problem = ""
    @State private var showReply = false
    @State private var textPrompt = ""
    @FocusState private var typingGoal: Bool
    @State private var inbox = ReplyInbox.shared
    @Environment(\.scenePhase) private var phase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.dynamicTypeSize) private var textSize
    @ScaledMetric private var orbSize = 164.0

    private let ink = Color(red: 0.09, green: 0.16, blue: 0.26)
    private let blue = Color(red: 0.14, green: 0.35, blue: 0.88)

    private var title: String {
        if reconnect != nil { return "Getting ready…" }
        if live.connected {
            if live.pendingConfirmation != nil { return "Confirm action" }
            if let issue = live.issue { return issue.title }
            if live.paused { return "Paused" }
            if live.turnBusy { return "Working…" }
            if let note = live.note {
                switch note.kind {
                case .reply: return "Reply"
                case .done: return "Done"
                case .help: return "Needs input"
                case .progress: return "Working"
                }
            }
            if live.pushToTalkMode {
                return live.pushToTalkListening ? "Listening…" : "Ready"
            }
            return live.audioReady ? "Listening" : "Connecting…"
        }
        if live.active { return "Connecting…" }
        if account.busy { return "Checking server…" }
        if !account.signedIn { return "Talk to your iPhone" }
        return canStart ? "Ready to dive?" : "Connect this iPhone"
    }

    private var subtitle: String {
        if reconnect != nil { return "Keep your iPhone upright while Skydive connects." }
        if let pending = live.pendingConfirmation {
            return "\(pending.summary)\n\(pending.reason)"
        }
        if !live.liveTranscript.isEmpty {
            return "“\(live.liveTranscript)”"
        }
        if let issue = live.issue { return issue.hint }
        if live.active { return live.paused ? live.message : (live.note?.text ?? live.message) }
        if account.busy { return "Verifying your Mac’s Antigravity bridge server…" }
        if !account.signedIn { return "Powered by your Antigravity subscription with on-device iOS speech." }
        return canStart
            ? "Connected to \(account.model). Voice stays on this iPhone; screenshots go only to your Antigravity server."
            : "Set up local screen capture and touch control."
    }

    private var actionTitle: String {
        if reconnect != nil { return "Cancel" }
        if live.active { return "Stop session" }
        if !account.signedIn { return "Connect Antigravity Server" }
        return canStart ? "Start session" : "Set up phone control"
    }

    private func handleShortcut() {
        guard phase == .active, SkydiveLaunch.shared.consume() else { return }
        guard !live.active, reconnect == nil, !account.busy, !setup, !serverSheet,
              !share, !inbox.presented else { return }
        if settings {
            settings = false
            problem = "Settings closed. Tap Start session when you’re ready."
            return
        }
        account.restoreIfNeeded()
        beginSharing()
    }

    private func beginSharing() {
        if !account.signedIn { serverSheet = true }
        else if !canStart { setup = true }
        else if shareConsent { startSession() }
        else { share = true }
    }

    private func startSession() {
        guard reconnect == nil, !live.active, account.signedIn else { return }
        problem = ""
        let tap = ProcessInfo.processInfo.systemUptime
        reconnect = Task { @MainActor in
            defer { reconnect = nil }
            do {
                guard !Task.isCancelled else { return }
                let meter = Task { await account.usage() }
                do { try await model.restorePhone() }
                catch { meter.cancel(); throw error }
                guard !Task.isCancelled, phase == .active, !model.backgrounded, account.signedIn else {
                    meter.cancel()
                    if !model.closing { await model.stop() }
                    return
                }
                live.start(model, account, meter: meter, tappedAt: tap)
            } catch {
                guard !Task.isCancelled else { return }
                switch error as? GlideReconnectError {
                case .pairing, .choose: setup = true
                case .tunnel: problem = "Skydive couldn’t start its local VPN. Check for another active VPN and try again."
                case .network: problem = "Check Wi-Fi and Skydive’s Local Network permission, then try again."
                case .portrait: problem = "Hold your iPhone upright and tap Start again."
                case .busy: problem = "Phone control is busy. Try again in a moment."
                default:
                    switch model.lastFailure {
                    case .needsPairing, .corruptPairingRecord, .peerAuthenticationFailed:
                        problem = "Skydive couldn’t verify your pairing. Open Settings, then Phone control to pair again."
                    case .developerModeDisabled: problem = "Turn on Developer Mode in Settings under Privacy & Security."
                    case .deviceLocked: problem = "Unlock this iPhone and try again."
                    default: problem = "Skydive couldn’t reach this iPhone. Check Wi-Fi and tap Start to retry."
                    }
                }
            }
        }
    }

    var body: some View {
        GeometryReader { geo in
            let compact = geo.size.height < 690 || textSize >= .xxLarge
            let content = VStack(spacing: 0) {
                HStack(spacing: 7) {
                    Image("SkydiveMark").resizable().frame(width: 23, height: 23)
                    Text("Skydive")
                }
                .font(.title2.bold())
                .padding(.top, compact ? 16 : 26)
                .frame(maxWidth: .infinity)
                .overlay(alignment: .topLeading) {
                    if account.signedIn {
                        Button { inbox.open() } label: {
                            Image(systemName: "bubble.left.and.text.bubble.right").font(.title3).padding(12)
                        }
                        .accessibilityLabel("Replies")
                        .padding(.top, 14)
                        .disabled(reconnect != nil)
                    }
                }
                .overlay(alignment: .topTrailing) {
                    Button { settings = true } label: {
                        Image(systemName: "gearshape").font(.title3).padding(12)
                    }
                    .accessibilityLabel("Settings")
                    .padding(.top, 14)
                    .disabled(live.active || account.busy || reconnect != nil)
                }

                Spacer(minLength: compact ? 10 : 24)
                let d = min(orbSize, geo.size.width * 0.44, geo.size.height * (compact ? 0.14 : 0.22))
                SkydiveBloom(
                    size: d,
                    listening: live.streaming,
                    visible: !setup && !settings && !share && !serverSheet
                )
                .scaleEffect(reduceMotion ? 1 : (live.streaming ? 1.055 : (live.active || reconnect != nil ? 0.96 : 1)))
                .animation(reduceMotion ? nil : .spring(duration: 0.45, bounce: 0.19), value: live.streaming)
                .animation(reduceMotion ? nil : .easeInOut(duration: 0.22), value: live.active || reconnect != nil)

                Text(title)
                    .font(.system(size: 30, weight: .bold))
                    .tracking(-0.9)
                    .padding(.top, compact ? 14 : 30)
                    .contentTransition(.opacity)
                    .animation(reduceMotion ? nil : .easeInOut(duration: 0.2), value: title)

                Text(verbatim: subtitle)
                    .lineLimit(live.note == nil && live.pendingConfirmation == nil ? nil : 4)
                    .privacySensitive(live.note != nil)
                    .contentTransition(.opacity)
                    .animation(reduceMotion ? nil : .easeInOut(duration: 0.2), value: subtitle)
                    .font(.body).lineSpacing(3).foregroundStyle(ink.opacity(0.75))
                    .frame(maxWidth: 330).fixedSize(horizontal: false, vertical: true).padding(.top, 10)

                if let pending = live.pendingConfirmation {
                    VStack(spacing: 10) {
                        HStack(spacing: 12) {
                            Button(role: .cancel) {
                                live.denyConfirmation()
                            } label: {
                                Text("Cancel").font(.subheadline.weight(.semibold))
                                    .frame(maxWidth: .infinity, minHeight: 42)
                            }.buttonStyle(.bordered)

                            Button {
                                live.approveConfirmation()
                            } label: {
                                Text("Approve").font(.subheadline.weight(.semibold))
                                    .frame(maxWidth: .infinity, minHeight: 42)
                            }.buttonStyle(.borderedProminent).tint(.orange)
                        }
                    }
                    .padding(14)
                    .frame(maxWidth: 340)
                    .background(.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 18))
                    .overlay(RoundedRectangle(cornerRadius: 18).strokeBorder(.orange.opacity(0.35), lineWidth: 1))
                    .padding(.top, 14)
                    .accessibilityLabel("Confirm \(pending.summary)")
                } else if live.note != nil && !live.quietInput {
                    Button("Read full message") {
                        if let saved = inbox.items.first, saved.note == live.note { inbox.open(saved.id) }
                        else { showReply = true }
                    }
                    .font(.subheadline.weight(.medium)).padding(.top, 8)
                }

                if live.connected && live.pendingConfirmation == nil {
                    HStack(spacing: 12) {
                        if live.streaming && live.pushToTalkMode {
                            Button {
                                live.togglePushToTalk()
                            } label: {
                                Label(
                                    live.pushToTalkListening
                                        ? (live.turnBusy ? "Send steer" : "Send voice")
                                        : (live.turnBusy || live.isSpeakingReply ? "Interrupt / Steer" : "Speak"),
                                    systemImage: live.pushToTalkListening ? "waveform.circle.fill" : "mic.fill"
                                )
                                .font(.subheadline.weight(.semibold))
                                .padding(.horizontal, 16).frame(minHeight: 44)
                                .background(live.pushToTalkListening ? Color.orange.opacity(0.92) : Color.blue.opacity(0.9), in: Capsule())
                                .foregroundStyle(.white)
                            }
                            .buttonStyle(.plain)
                        }

                        if live.streaming && (live.turnBusy || live.isSpeakingReply) {
                            Button {
                                live.interruptActiveTurn()
                            } label: {
                                Label("Stop task", systemImage: "hand.raised.fill")
                                    .font(.subheadline.weight(.semibold))
                                    .padding(.horizontal, 14).frame(minHeight: 44)
                                    .background(Color.red.opacity(0.14), in: Capsule())
                                    .foregroundStyle(.red)
                            }
                            .buttonStyle(.plain)
                        }

                        Button {
                            if live.paused { live.resumeFromButton(model) } else { live.pause() }
                        } label: {
                            Label(
                                live.needsUnmute ? "Unmute and resume" : (live.paused ? "Resume" : "Pause"),
                                systemImage: live.paused ? "play.fill" : "pause.fill"
                            )
                            .font(.subheadline.weight(.semibold)).padding(.horizontal, 16).frame(minHeight: 44)
                            .background(.white.opacity(0.85), in: Capsule())
                        }.buttonStyle(.plain)
                    }
                    .padding(.top, 18)

                    if live.streaming {
                        HStack(spacing: 8) {
                            TextField(live.turnBusy ? "Steer current task or type 'stop'…" : "Or type a request…", text: $textPrompt)
                                .textFieldStyle(.roundedBorder)
                                .focused($typingGoal)
                                .submitLabel(.send)
                                .onSubmit {
                                    let q = textPrompt
                                    textPrompt = ""
                                    typingGoal = false
                                    live.submitTextGoal(q)
                                }
                            if !textPrompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                                Button {
                                    let q = textPrompt
                                    textPrompt = ""
                                    typingGoal = false
                                    live.submitTextGoal(q)
                                } label: {
                                    Image(systemName: "arrow.up.circle.fill").font(.title2)
                                }
                            }
                        }
                        .frame(maxWidth: 340)
                        .padding(.top, 12)
                    }
                }

                if !live.active && !account.busy && reconnect == nil {
                    if !problem.isEmpty {
                        Text(problem).foregroundStyle(.red).padding(.top, 16)
                    } else if !live.message.isEmpty && account.signedIn {
                        Text(live.message).font(.subheadline).foregroundStyle(.secondary).padding(.top, 14)
                    }
                }

                Spacer(minLength: compact ? 14 : 32)
                Button {
                    if let reconnect { reconnect.cancel() }
                    else if live.active { live.stop() }
                    else { beginSharing() }
                } label: {
                    HStack(spacing: 10) {
                        if live.active { Image(systemName: "stop.fill") }
                        else if reconnect == nil && !account.busy && account.signedIn && canStart {
                            Image(systemName: "waveform").font(.title3.weight(.semibold))
                        }
                        Text(actionTitle).font(.headline)
                    }
                    .foregroundStyle(.white)
                    .padding(.horizontal, 20).padding(.vertical, 15)
                    .frame(maxWidth: .infinity, minHeight: 60)
                    .background {
                        Capsule().fill(LinearGradient(
                            colors: live.active
                                ? [Color(red: 0.85, green: 0.17, blue: 0.23), Color(red: 0.72, green: 0.08, blue: 0.17)]
                                : [Color(red: 0.07, green: 0.42, blue: 0.92), blue, Color(red: 0.18, green: 0.23, blue: 0.78)],
                            startPoint: .topLeading, endPoint: .bottomTrailing
                        ))
                        .overlay(Capsule().strokeBorder(.white.opacity(0.24), lineWidth: 1))
                        .shadow(color: (live.active ? Color.red : blue).opacity(0.20), radius: 14, y: 7)
                    }
                    .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .frame(maxWidth: 380)
                .animation(reduceMotion ? nil : .easeInOut(duration: 0.24), value: live.active)

                if live.streaming {
                    Label("On-device speech · Antigravity (\(account.model))", systemImage: "lock.shield")
                        .font(.footnote).foregroundStyle(ink.opacity(0.75)).padding(.top, 16)
                } else if !live.active && account.signedIn && canStart && reconnect == nil {
                    Text("Pause or stop anytime · Local VPN disconnects on stop")
                        .font(.footnote).foregroundStyle(ink.opacity(0.67)).padding(.top, 16)
                }
                Color.clear.frame(height: compact ? 12 : 26).accessibilityHidden(true)
            }.padding(.horizontal, 24)

            if textSize.isAccessibilitySize {
                ScrollView { content.frame(minHeight: geo.size.height) }
                    .scrollBounceBehavior(.basedOnSize)
            } else {
                content.frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .multilineTextAlignment(.center).foregroundStyle(ink).tint(blue)
        .background(LinearGradient(
            colors: [Color(red: 0.88, green: 0.94, blue: 1), Color(red: 0.98, green: 0.99, blue: 1)],
            startPoint: .top, endPoint: .bottom
        ).ignoresSafeArea())
        .preferredColorScheme(.light)
        .sensoryFeedback(.impact(weight: .light, intensity: 0.75), trigger: live.connected) { was, now in !was && now }
        .sensoryFeedback(.impact(weight: .medium, intensity: 0.85), trigger: live.connected) { was, now in was && !now }
        .onChange(of: live.note) { _, note in if note == nil { showReply = false } }
        .onChange(of: account.signedIn) { _, signedIn in
            if !signedIn { inbox.presented = false; inbox.clear() }
        }
        .sheet(isPresented: $inbox.presented) { ReplyHistory(live: live, inbox: inbox) }
        .sheet(isPresented: $showReply) {
            NavigationStack {
                ScrollView {
                    Text(verbatim: live.note?.text ?? "").privacySensitive()
                        .frame(maxWidth: .infinity, alignment: .leading).padding()
                }
                .navigationTitle("Skydive").navigationBarTitleDisplayMode(.inline)
                .toolbar { Button("Done") { showReply = false } }
                .safeAreaInset(edge: .bottom) {
                    Button("Stop session", role: .destructive) { live.stop() }.padding()
                }
            }.presentationDetents([.medium, .large])
        }
        .sheet(isPresented: $settings) {
            SkydiveSettings(model: model, account: account, diagnostics: live.diagnostics)
                .onDisappear { if !account.signedIn { problem = "" } }
        }
        .sheet(isPresented: $setup) {
            NavigationStack { PhoneSetup(model: model) }
        }
        .sheet(isPresented: $serverSheet) {
            AntigravityServerSheet(account: account)
        }
        .alert("Send task screenshots to your Antigravity server?", isPresented: $share) {
            Button("Start session") { shareConsent = true; startSession() }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Voice commands are transcribed on this iPhone. During an active request, screenshots (including any visible notifications) are sent to your authenticated Antigravity bridge server (\(account.serverURL)). Sensitive taps require confirmation.")
        }
        .onChange(of: SkydiveLaunch.shared.pending, initial: true) { _, _ in handleShortcut() }
        .onChange(of: phase) { _, phase in
            if phase == .background { reconnect?.cancel(); live.background(true) }
            if phase == .active { account.restoreIfNeeded(); live.background(false) }
            model.sceneChanged(isBackground: phase == .background, streamingAudio: live.streaming)
            if phase == .active { handleShortcut() }
        }
    }
}

private struct AntigravityServerSheet: View {
    let account: GlideAccount
    @Environment(\.dismiss) private var dismiss
    @State private var urlText = ""
    @State private var tokenText = ""
    @State private var selectedModel = GlideAccount.defaultModel
    @State private var errorText = ""

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("http://192.168.1.10:8765", text: $urlText)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    SecureField("Bearer Token", text: $tokenText)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .privacySensitive()
                } header: {
                    Text("Mac Bridge Server")
                } footer: {
                    Text("Run `./Scripts/start-antigravity-server.sh` on your Mac (where `agy login` is active) and enter the printed URL and Bearer Token. Saved in this iPhone’s Keychain (unlocked-device only).")
                }

                Section("Antigravity Model") {
                    Picker("Model", selection: $selectedModel) {
                        ForEach(account.availableModels) { opt in
                            Text(opt.label).tag(opt.id)
                        }
                    }
                }

                if !errorText.isEmpty {
                    Section {
                        Text(errorText).foregroundStyle(.red)
                    }
                }

                Section {
                    Button {
                        errorText = ""
                        Task {
                            do {
                                try await account.connect(serverURL: urlText, token: tokenText, model: selectedModel)
                                dismiss()
                            } catch {
                                errorText = error.localizedDescription
                            }
                        }
                    } label: {
                        HStack {
                            Spacer()
                            if account.busy { ProgressView().padding(.trailing, 8) }
                            Text(account.busy ? "Verifying…" : "Verify & Save").bold()
                            Spacer()
                        }
                    }
                    .disabled(account.busy || urlText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || tokenText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            .navigationTitle("Antigravity Server")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }.disabled(account.busy)
                }
            }
            .onAppear {
                if !account.serverURL.isEmpty { urlText = account.serverURL }
                selectedModel = account.model
            }
        }
    }
}

private struct SkydiveSettings: View {
    let model: ProbeModel
    let account: GlideAccount
    let diagnostics: GlideDiagnostics
    @Environment(\.dismiss) private var dismiss
    @AppStorage("skydive.shareConsent.v3") private var consent = false
    @AppStorage("launch.disabled") private var launchDisabled = false
    @AppStorage("launch.alarmRoutine") private var alarmRoutine = false
    @AppStorage("speech.pushToTalk") private var pushToTalk = true
    @AppStorage("safety.judgeMode") private var judgeMode = "smart"
    @AppStorage("replies.speakAloud") private var speakAloud = true
    @AppStorage("vpn.disconnectOnStop") private var disconnectVPNOnStop = true
    @State private var checkingPhone = false
    @State private var screenCheck = ""
    @State private var confirmSignOut = false
    @State private var editServer = false
    @State private var logoutError = false
    @State private var destination: Destination?

    private enum Destination: String, Identifiable {
        case phone, usage
        var id: String { rawValue }
    }

    private func runPhoneCheck() async {
        defer { checkingPhone = false }
        screenCheck = "Checking screen capture…"
        do {
            try await model.restorePhone()
            try Task.checkCancellation()
            screenCheck = "Screen capture is working."
        } catch {
            screenCheck = "Couldn’t connect. Check Phone control and try again."
        }
        if !model.closing && (model.hasSession || model.connecting) { await model.stop() }
        if disconnectVPNOnStop { model.localConnection.disconnect() }
    }

    var body: some View {
        NavigationStack {
            Form {
                Section("Antigravity Bridge") {
                    if account.signedIn {
                        LabeledContent("Server", value: account.serverURL)
                        Picker("Model", selection: Binding(
                            get: { account.model },
                            set: { try? account.updateModel($0) }
                        )) {
                            ForEach(account.availableModels) { opt in
                                Text(opt.label).tag(opt.id)
                            }
                        }
                        Button("Change server or token") { editServer = true }
                    } else {
                        Button("Connect Antigravity Server") { editServer = true }
                    }
                }

                Section {
                    Button { destination = .phone } label: {
                        Label("Phone control", systemImage: "iphone")
                    }
                    NavigationLink {
                        Form {
                            Section("Set up the Action Button") {
                                Text("1. Open iPhone Settings and choose Action Button.")
                                Text("2. Swipe to Shortcut, then tap Choose a Shortcut.")
                                Text("3. Search for Start Skydive and select it.")
                            }
                            Section {
                                Text("Press and hold the Action Button to open Skydive. Unlock your iPhone if asked.")
                                Text("Once set up, this connects to your Antigravity bridge server.")
                            }
                        }.navigationTitle("Action Button")
                    } label: {
                        Label("Action Button", systemImage: "button.vertical.left.press")
                    }
                    NavigationLink { MicrophoneCheck() } label: {
                        Label("Test microphone", systemImage: "mic")
                    }
                    Button { destination = .usage } label: {
                        Label("Session history", systemImage: "chart.bar")
                    }
                    if account.signedIn {
                        NavigationLink {
                            AgentMemoryView(account: account)
                        } label: {
                            Label("Agent memory", systemImage: "brain.head.profile")
                        }
                    }
                }

                Section {
                    Toggle("Push-to-talk only", isOn: $pushToTalk)
                    Picker("Isolated safety judge", selection: $judgeMode) {
                        Text("Smart · Low latency").tag("smart")
                        Text("Strict · Every tap").tag("strict")
                        Text("Local OCR & icon gate only").tag("off")
                    }
                    Toggle("Speak replies aloud", isOn: $speakAloud)
                    Toggle("Disconnect local VPN on stop", isOn: $disconnectVPNOnStop)
                } header: {
                    Text("Voice & Security Hardening")
                } footer: {
                    Text("Push-to-talk (on by default) blocks ambient speech or media from triggering commands. Smart judge inspects a 240×140 target crop on unlabeled icons and composer/toolbar buttons with zero extra delay on normal scrolling and labeled navigation.")
                }

                Section {
                    Toggle("Open apps directly", isOn: Binding(get: { !launchDisabled }, set: { launchDisabled = !$0 }))
                    if !launchDisabled { Toggle("Use my alarm shortcut", isOn: $alarmRoutine) }
                } footer: {
                    if alarmRoutine && !launchDisabled {
                        Text("Runs your saved Skydive Alarms shortcut (with confirmation) once per session.")
                    } else if !launchDisabled {
                        Text("Clock, Spotify and Maps can open directly without Spotlight Search.")
                    }
                }

                ReplyPreferences()

                Section {
                    Button { checkingPhone = true } label: {
                        HStack {
                            Label("Test phone control", systemImage: "checkmark.circle")
                            Spacer()
                            if checkingPhone { ProgressView() }
                        }
                    }
                    if !screenCheck.isEmpty {
                        Label(screenCheck, systemImage: "iphone").font(.subheadline)
                    }
                } footer: {
                    Text("Tests screen capture locally on this iPhone. No screenshots leave the device.")
                }

                if account.signedIn {
                    if consent {
                        Section {
                            Button("Ask before sharing next time") { consent = false }
                        }
                    }
                    Section {
                        Button("Disconnect Antigravity server", role: .destructive) { confirmSignOut = true }
                    }
                }

                Section {
                    let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "—"
                    let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "—"
                    LabeledContent("Skydive (Antigravity Fork)", value: "\(version) (build \(build))")
                } footer: {
                    Text("Routes vision planning through your Mac’s Antigravity CLI (`agy acp`) with local confirmation gates.")
                }
            }
            .disabled(checkingPhone)
            .interactiveDismissDisabled(checkingPhone)
            .task(id: checkingPhone) { if checkingPhone { await runPhoneCheck() } }
            .navigationTitle("Settings")
            .toolbar { Button("Done") { dismiss() }.disabled(checkingPhone) }
            .sheet(isPresented: $editServer) {
                AntigravityServerSheet(account: account)
            }
            .sheet(item: $destination) { item in
                switch item {
                case .phone: NavigationStack { PhoneSetup(model: model) }
                case .usage: RunDetails(diagnostics: diagnostics)
                }
            }
            .confirmationDialog("Remove saved Antigravity server credentials?", isPresented: $confirmSignOut, titleVisibility: .visible) {
                Button("Remove credentials", role: .destructive) {
                    do { try account.logout(); consent = false; dismiss() }
                    catch { logoutError = true }
                }
            }
            .alert("Couldn’t remove credentials", isPresented: $logoutError) {
                Button("OK", role: .cancel) {}
            } message: { Text("Unlock your iPhone and try again.") }
        }
        .multilineTextAlignment(.leading)
    }
}

private struct RunDetails: View {
    let diagnostics: GlideDiagnostics
    @State private var history: [GlideReport] = []
    @State private var selected = 0
    @State private var confirmDelete = false
    @Environment(\.dismiss) private var dismiss
    @State private var failed = false

    private func label(_ index: Int) -> String {
        let stamp = history[index].startedAt?.formatted(date: .abbreviated, time: .standard) ?? "Earlier run"
        return index == 0 ? "Latest · " + stamp : stamp
    }

    var body: some View {
        NavigationStack {
            List {
                if history.indices.contains(selected) {
                    let run = history[selected]
                    Section("Session history") {
                        Picker("Run", selection: $selected) {
                            ForEach(history.indices, id: \.self) { i in Text(label(i)).tag(i) }
                        }.pickerStyle(.navigationLink)
                        if let build = run.build { LabeledContent("Build", value: build) }
                        LabeledContent("Actions delivered", value: String(run.accepted))
                        LabeledContent("Commands declined", value: String(run.declined))
                        LabeledContent("Time active", value: "\(run.sharingMs / 1000) s")
                    }

                    if let perf = run.performance {
                        Section("Performance") {
                            if let packets = perf.audioPackets {
                                LabeledContent("Audio windows processed", value: String(packets))
                                LabeledContent("Screenshots sent to bridge", value: String(perf.videoPackets ?? 0))
                                if let signal = perf.microphoneSignal {
                                    LabeledContent("Microphone signal", value: signal ? "Detected" : "Silent")
                                }
                            }
                            if let taps = perf.tapFrames, taps > 0 {
                                LabeledContent("Screen update after tap", value: "\((perf.tapDelayMs ?? 0) / taps) ms avg")
                            }
                            LabeledContent("Command batches", value: String(perf.batches))
                            LabeledContent("Average frame processing", value: "\(perf.renderMs / max(1, perf.rendered)) ms")
                            LabeledContent("Duplicate frames skipped", value: String(perf.skipped))
                        }
                    }

                    Section("Session") {
                        LabeledContent("End reason", value: run.end?.rawValue ?? "Incomplete report")
                        if let code = run.serviceCode {
                            LabeledContent("Service error", value: code)
                        }
                        LabeledContent("Duration", value: "\(run.durationMs / 1000) s")
                        if let ms = run.phoneSetupMs { LabeledContent("Phone setup", value: "\(ms) ms") }
                        if let ms = run.connectionMs { LabeledContent("Bridge connection", value: "\(ms) ms") }
                        LabeledContent("Audio interruptions", value: String(run.interruptions))
                        LabeledContent("Screen frames per second", value: String(format: "%.1f", run.fps))
                    }

                    Section("Timeline · newest first") {
                        if run.omitted > 0 { Text("\(run.omitted) earlier events omitted") }
                        ForEach(run.actions.indices.reversed(), id: \.self) { i in
                            RunEventRow(action: run.actions[i])
                        }
                    }

                    Section {
                        Button("Delete history", role: .destructive) { confirmDelete = true }
                            .confirmationDialog("Delete all local session reports?", isPresented: $confirmDelete, titleVisibility: .visible) {
                                Button("Delete all reports", role: .destructive) {
                                    do { try diagnostics.delete(); dismiss() } catch { failed = true }
                                }
                            }
                        if failed { Text("Couldn’t delete the report.") }
                    } footer: {
                        Text("The last 20 runs stay on this iPhone. Reports contain timing and action categories, never screenshots, audio, typed text or replies.")
                    }
                } else {
                    Text("No report yet. Your next live session will save a report here.")
                }
            }
            .navigationTitle("Session history")
            .task { history = diagnostics.history() }
            .toolbar { Button("Done") { dismiss() } }
        }
    }
}

private struct RunEventRow: View {
    let action: GlideReport.Action
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(action.notice?.rawValue.capitalized ?? action.kind.rawValue.capitalized)
                    .font(.subheadline.weight(.medium))
                if let scroll = action.scroll { Text(scroll.rawValue).font(.caption) }
                Spacer()
                Text(String(format: "%.2f s", Double(action.atMs) / 1000)).monospacedDigit()
            }
            if action.notice == nil {
                Text("\(action.result.rawValue) · \(action.durationMs) ms")
                if let link = action.link { Text(link.label) }
                if let ms = action.screenMs { Text("Screen updated in \(ms) ms") }
                if action.timedOut == true { Text("Screen update timed out").foregroundStyle(.orange) }
            }
        }.font(.caption).foregroundStyle(.secondary)
    }
}

private struct AgentMemoryView: View {
    let account: GlideAccount
    @State private var items: [AntigravityMemoryItem] = []
    @State private var loading = false
    @State private var newKey = ""
    @State private var newValue = ""
    @State private var errorMessage = ""

    private func reload() async {
        loading = true
        defer { loading = false }
        do {
            items = try await account.fetchMemories()
            errorMessage = ""
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    var body: some View {
        List {
            Section {
                TextField("Memory key (e.g. favorite_restaurant)", text: $newKey)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                TextField("Fact or preference", text: $newValue)
                Button("Save Memory") {
                    let k = newKey.trimmingCharacters(in: .whitespacesAndNewlines)
                    let v = newValue.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !k.isEmpty, !v.isEmpty else { return }
                    Task {
                        do {
                            try await account.saveMemory(key: k, value: v)
                            newKey = ""
                            newValue = ""
                            await reload()
                        } catch {
                            errorMessage = error.localizedDescription
                        }
                    }
                }
                .disabled(newKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || newValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            } header: {
                Text("Add Long-Term Preference")
            } footer: {
                Text("Stored on your Mac in ~/.skydive-agy/memory.json (0600). Screen text cannot write here without explicit voice intent.")
            }

            if !errorMessage.isEmpty {
                Section { Text(errorMessage).foregroundStyle(.red) }
            }

            Section("Saved Memories (\(items.count))") {
                if loading && items.isEmpty {
                    ProgressView()
                } else if items.isEmpty {
                    Text("No saved memories yet. Say “Remember that I prefer…” during a session or add one above.")
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(items) { item in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack {
                                Text(item.key).font(.subheadline.monospaced().bold())
                                Spacer()
                                Text(item.source).font(.caption2).foregroundStyle(.secondary)
                            }
                            Text(item.value).font(.body)
                        }
                        .swipeActions {
                            Button(role: .destructive) {
                                Task {
                                    try? await account.deleteMemory(key: item.key)
                                    await reload()
                                }
                            } label: {
                                Label("Delete", systemImage: "trash")
                            }
                        }
                    }
                }
            }

            if !items.isEmpty {
                Section {
                    Button("Clear All Memories", role: .destructive) {
                        Task {
                            try? await account.deleteMemory(clearAll: true)
                            await reload()
                        }
                    }
                }
            }
        }
        .navigationTitle("Agent Memory")
        .task { await reload() }
        .refreshable { await reload() }
    }
}
