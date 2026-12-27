import Foundation
import CellUse

struct GlideCursor {
    let width: Int
    let height: Int
    var x: Double?
    var y: Double?
    private(set) var dragStart: CGPoint?

    var isVerticalDrag: Bool {
        guard let start = dragStart, let x, let y else { return false }
        return abs(y - start.y) > abs(x - start.x)
    }

    // The listening surface has no remote tap targets. Only a navigation
    // request may leave it. Keep all text and touch input outside the app.
    static func permitsCommand(_ command: [String:Any], outsideApp: Bool) -> Bool {
        if outsideApp || requestsHome(command) { return true }
        switch command["type"] as? String {
        case "computer.inspect", "computer.wait", "computer.sleep": return true
        default: return false
        }
    }

    static func requestsHome(_ command: [String:Any]) -> Bool {
        guard command["modifiers"] == nil || (command["modifiers"] as? [Any])?.isEmpty == true else { return false }
        switch command["type"] as? String {
        case "computer.press": return (command["key"] as? String)?.lowercased() == "home"
        case "computer.hotkey":
            let keys = command["keys"] as? [String]
            guard keys == nil || keys?.count == 1 else { return false }
            let name = (command["name"] as? String ?? keys?.first ?? "").lowercased()
            return name == "home" || name == "show_desktop"
        default: return false
        }
    }

    // A desktop drag can span several server messages, including a long hold
    // without movement. Keep a physical contact down across those messages.
    mutating func contact(_ command: [String:Any]) throws -> [PhoneInputEvent]? {
        let kind = command["type"] as? String
        let invalid = GlideError("Invalid touch sequence.")
        func point(_ x: Double?, _ y: Double?) throws -> CGPoint {
            guard let x, let y, (0...1).contains(x/Double(width)),
                  (0.055...0.95).contains(y/Double(height)) else { throw invalid }
            return CGPoint(x:x/Double(width),y:y/Double(height))
        }
        if dragStart == nil {
            if kind == "computer.release" { throw invalid }
            guard kind == "computer.drag" || kind == "computer.hold",
                  command["to"] == nil, command["x"] == nil, command["y"] == nil else { return nil }
            _ = try decode(command)
            let p = try point(x,y)
            return [.touch(x:p.x,y:p.y,phase:.began)]
        }
        switch kind {
        case "computer.move":
            let a = try point(x,y)
            _ = try decode(command)
            let b = try point(x,y)
            let count = min(12,max(1,Int(ceil(hypot(b.x-a.x,b.y-a.y)*22))))
            let slowFinish = isVerticalDrag
            return (1...count).map { i in
                let t = Double(i)/Double(count)
                let f = slowFinish ? t * (2 - t) : t
                return .touch(x:a.x+(b.x-a.x)*f,y:a.y+(b.y-a.y)*f,phase:.moved)
            }
        case "computer.release":
            let p = try point(x,y)
            dragStart = nil
            return [.touch(x:p.x,y:p.y,phase:.ended)]
        case "computer.wait","computer.sleep","computer.inspect": return nil
        default: throw invalid
        }
    }

    private func swipe(_ from: CGPoint, _ to: CGPoint) throws -> PhoneAction {
        let action = PhoneAction.swipe(fromX:from.x/Double(width),fromY:from.y/Double(height),
            toX:to.x/Double(width),toY:to.y/Double(height),duration:0.35)
        guard action.inputValidationError == nil,
              min(from.y,to.y) >= Double(height)*0.055, max(from.y,to.y) <= Double(height)*0.95 else {
            throw GlideError("Swipe outside app area.")
        }
        return action
    }

    mutating func decode(_ command: [String:Any]) throws -> PhoneAction? {
        let invalid = GlideError("Unsupported control request")
        func axis(_ value: Any?, _ previous: Double?, _ limit: Int) throws -> Double? {
            guard let value else { return previous }
            let axis = value as? [String:Any]
            var n = value as? Double ?? axis?["absolute"] as? Double
            if let delta = axis?["relative"] as? Double, let previous { n = previous + delta }
            guard let n, n.isFinite, n >= 0, n < Double(limit) else { throw invalid }
            return n
        }
        guard (command["modifiers"] as? [Any] ?? []).isEmpty else { throw invalid }
        switch command["type"] as? String {
        case "computer.move","computer.click":
            let a = try axis(command["x"],x,width)
            let b = try axis(command["y"],y,height)
            x = a; y = b
            if command["type"] as? String == "computer.move" { return nil }
            let clicks = (command["count"] ?? command["clicks"]) as? Int ?? 1
            guard let a, let b, (command["button"] as? String ?? "left") == "left",
                  (clicks == 1 || clicks == 2),
                  (0.055...0.955).contains(b/Double(height)) else { throw invalid }
            return .tap(x:a/Double(width),y:b/Double(height))
        case "computer.dismiss_keyboard":
            return .swipe(fromX:0.5,fromY:0.61,toX:0.5,toY:0.91,duration:0.26)
        case "computer.navigate_back":
            return .swipe(fromX:0.03,fromY:0.48,toX:0.76,toY:0.48,duration:0.28)
        case "computer.drag","computer.hold":
            let button = (command["button"] ?? command["key"]) as? String
            guard button == "left" || (button == nil && command["type"] as? String == "computer.drag") else { throw invalid }
            let from = command["from"] as? [String:Any]
            guard let a = try axis(from?["x"],x,width), let b = try axis(from?["y"],y,height) else { throw invalid }
            let start = CGPoint(x:a,y:b)
            let end = command["to"] as? [String:Any] ?? command
            if end["x"] == nil && end["y"] == nil {
                dragStart = start; x = a; y = b
                return nil
            }
            dragStart = nil
            guard let c = try axis(end["x"],a,width), let d = try axis(end["y"],b,height) else { throw invalid }
            let action = try swipe(start,CGPoint(x:c,y:d))
            x = c; y = d
            return action
        case "computer.scroll":
            let dx = (command["dx"] ?? command["delta_x"]) as? Double ?? 0
            let vertical = (command["dy"] ?? command["delta_y"] ?? command["y"]) as? Double ?? 0
            guard dx.isFinite, vertical.isFinite else { throw invalid }
            if abs(dx) > abs(vertical) {
                let start = dx < 0 ? 0.8 : 0.2
                return .swipe(fromX:start,fromY:0.5,toX:1-start,toY:0.5,duration:0.35)
            }
            let dy = vertical
            // One bounded gesture per fresh screen. The list's content
            // displacement can differ from finger travel on iOS.
            guard dy != 0 else { throw invalid }
            let distance: Double
            switch abs(dy) {
            case ...3: distance = 0.08
            case ...12: distance = 0.25
            default: distance = 0.64
            }
            let start = 0.5 + (dy < 0 ? distance : -distance) / 2
            return .swipe(fromX:0.5,fromY:start,toX:0.5,toY:1-start,duration:distance < 0.4 ? 0.23 : 0.30)
        case "computer.hotkey":
            guard command["name"] as? String == "spotlight" else { throw invalid }
            // Spotlight gesture on the Home Screen.
            return .swipe(fromX:0.5,fromY:0.3,toX:0.5,toY:0.77,duration:0.3)
        case "computer.press":
            guard let value = command["character"] as? String, value.count == 1,
                  PhoneAction.typeText(value).inputValidationError == nil else { throw invalid }
            return .typeText(value)
        case "computer.text":
            guard !QuickLaunch.reserved(command) else { throw invalid }
            let action = PhoneAction.typeText(command["text"] as? String ?? "")
            guard action.inputValidationError == nil else { throw invalid }
            return action
        case "computer.release":
            defer { dragStart = nil }
            guard let start = dragStart, let x, let y else { return nil }
            return try swipe(start,CGPoint(x:x,y:y))
        default: throw invalid
        }
    }
}

// Keep the session alive while the target app changes orientation, the
// input service reattaches, or the display waits for a fresh frame.
enum GlideControlState: Equatable {
    case disconnected, paused, ready

    static func evaluate(sameDevice: Bool, channelOpen: Bool, background: Bool,
                         inputReady: Bool, freshFrame: Bool) -> Self {
        guard sameDevice, channelOpen else { return .disconnected }
        return background && inputReady && freshFrame ? .ready : .paused
    }
}

// A screenshot can still be in flight when a swipe ends. Require the prior
// capture to have arrived after lift, and allow the page animation to settle.
// Reject commands already queued against the old view, even in the same batch.
struct NavigationFeedback {
    private(set) var pending: Date?
    private var publishedAt = -Double.infinity

    private(set) var vertical = false

    private(set) var tap = false
    private(set) var target: CGPoint?

    mutating func began(at lift: Date, vertical: Bool = false, tap: Bool = false, target: CGPoint? = nil) {
        self.target = target
        self.tap = tap
        pending = lift
        self.vertical = vertical
    }

    func canSample(previous: Date, frame: Date) -> Bool {
        guard let pending else { return true }
        if vertical || (tap && target != nil) {
            return frame > previous && frame.timeIntervalSince(pending) >= 0.12
        }
        return ready(previous:previous,frame:frame)
    }

    func ready(previous: Date, frame: Date, switchChanged: Bool = false) -> Bool {
        guard let pending else { return true }
        if tap, target != nil, switchChanged, frame > previous, frame.timeIntervalSince(pending) >= 0.12 { return true }
        let minimum = tap ? 0.12 : (vertical ? 0.24 : 0.35)
        return previous > pending && frame > previous && frame.timeIntervalSince(pending) >= minimum
    }

    mutating func published(at time: Double) {
        guard pending != nil else { return }
        pending = nil
        vertical = false
        tap = false
        target = nil
        publishedAt = time
    }

    func accepts(arrival: Double, kind: String?) -> Bool {
        switch kind {
        case "computer.inspect", "computer.sleep", "computer.wait": return true
        default: return pending == nil && arrival >= publishedAt
        }
    }
}

// Curated 44-app direct launch catalog mapped to fixed pairedTarget IDs 1..44.
// Never accepts caller-supplied bundle IDs, arbitrary URLs, or process arguments.
enum DirectAppLaunch: String, CaseIterable, Hashable {
    case clock, spotify, maps, settings, safari, calendar, reminders, contacts
    case messages, files, photos, mail, notes, shortcuts, camera
    case swiggy, zomato, whatsapp, youtube, gmail, uber, chrome, slack, workbench
    case blinkit, zepto, instamart, gmaps, amazon, flipkart, gcal, notion
    case linear, weather, telegram, splitwise, github, instagram, rapido, ola
    case nammayatri, bookmyshow, porter, paytm

    var pairedTarget: UInt32 {
        switch self {
        case .clock: 1
        case .spotify: 2
        case .maps: 3
        case .settings: 4
        case .safari: 5
        case .calendar: 6
        case .reminders: 7
        case .contacts: 8
        case .messages: 9
        case .files: 10
        case .photos: 11
        case .mail: 12
        case .notes: 13
        case .shortcuts: 14
        case .camera: 15
        case .swiggy: 16
        case .zomato: 17
        case .whatsapp: 18
        case .youtube: 19
        case .gmail: 20
        case .uber: 21
        case .chrome: 22
        case .slack: 23
        case .workbench: 24
        case .blinkit: 25
        case .zepto: 26
        case .instamart: 27
        case .gmaps: 28
        case .amazon: 29
        case .flipkart: 30
        case .gcal: 31
        case .notion: 32
        case .linear: 33
        case .weather: 34
        case .telegram: 35
        case .splitwise: 36
        case .github: 37
        case .instagram: 38
        case .rapido: 39
        case .ola: 40
        case .nammayatri: 41
        case .bookmyshow: 42
        case .porter: 43
        case .paytm: 44
        }
    }

    static func parse(_ command: [String: Any]) -> Self? {
        guard command["modifiers"] == nil || (command["modifiers"] as? [Any])?.isEmpty == true else { return nil }
        if command["type"] as? String == "computer.open_app",
           let app = (command["app"] as? String)?.lowercased() {
            return Self(rawValue: app)
        }
        guard QuickLaunch.reserved(command),
              let text = (command["text"] as? String)?.lowercased(),
              text.hasPrefix("[[skydive:"), text.hasSuffix("]]") else { return nil }
        let start = text.index(text.startIndex, offsetBy: 10)
        let end = text.index(text.endIndex, offsetBy: -2)
        let slug = String(text[start..<end])
        return Self(rawValue: slug)
    }
}

// Local routing never forwards a supplied URL, shortcut name or arguments.
// Only a complete reserved command can select one of three fixed app links.
enum QuickLaunch: String, CaseIterable {
    case clock = "f1", spotify = "f2", maps = "f3", routine = "f4"
    var pairedTarget: UInt32? {
        switch self {
        case .clock: 1
        case .spotify: 2
        case .maps: 3
        case .routine: nil
        }
    }
    static let routineURL = URL(string:"shortcuts://run-shortcut?name=Skydive%20Alarms")!

    static func reserved(_ command: [String:Any]) -> Bool {
        command["type"] as? String == "computer.text" &&
            (command["text"] as? String)?.lowercased().hasPrefix("[[skydive:") == true
    }

    static func parse(_ command: [String:Any]) -> Self? {
        if reserved(command) {
            guard command["modifiers"] == nil || (command["modifiers"] as? [Any])?.isEmpty == true else { return nil }
            switch command["text"] as? String {
            case "[[skydive:clock]]": return .clock
            case "[[skydive:spotify]]": return .spotify
            case "[[skydive:maps]]": return .maps
            default: return nil
            }
        }
        guard command["type"] as? String == "computer.press",
              command["modifiers"] == nil || (command["modifiers"] as? [Any])?.isEmpty == true,
              command["character"] == nil, command["keys"] == nil,
              (command["count"] as? Int ?? 1) == 1,
              let key = command["key"] as? String else { return nil }
        return Self(rawValue:key.lowercased())
    }

    func permitted(disabled: Bool, routineEnabled: Bool, outside: Bool, attempted: Set<Self>) -> Bool {
        guard !disabled, !attempted.contains(self) else { return false }
        return self != .routine || (routineEnabled && !outside)
    }
}

/// Production frame-validity & multi-chunk micro-batch execution policy shared directly between
/// `GlideLive.swift` and Swift verification suites (`Scripts/test-live.sh`) to eliminate sim-to-real drift.
enum GlideFrameValidity {
    static let singleStepMaxAge: TimeInterval = 2.5
    static let activeBatchMaxAge: TimeInterval = 25.0

    static func isValid(
        portrait: Bool,
        sameSize: Bool,
        ageSeconds: TimeInterval,
        inActiveBatch: Bool
    ) -> Bool {
        let limit = inActiveBatch ? activeBatchMaxAge : singleStepMaxAge
        return portrait && sameSize && (0...limit).contains(ageSeconds)
    }
}

struct GlideBatchSummary: Equatable, Sendable {
    let executedCommandIDs: [String]
    let failedCommandIDs: [String]
    let lastAckCommandID: String?
    let failureReason: String?
}

enum GlideBatchPolicy {
    static func subStepDelayMilliseconds(kind: String?, previousKind: String?) -> Int {
        if kind == "computer.text" && previousKind == "computer.text" { return 30 }
        if kind == "computer.scroll" && previousKind == "computer.scroll" { return 140 }
        if kind == "computer.text" { return 120 }
        return 80
    }

    static func deliveryPace(navigated: Bool, isTyping: Bool) -> Double {
        navigated ? 1.0 : (isTyping ? 0.36 : 0.65)
    }

    static func shouldSkipIntermediateSettle(kind: String?, nextKind: String?) -> Bool {
        kind == "computer.scroll" && nextKind == "computer.scroll"
    }

    /// Runs an ordered micro-batch using exact production abort semantics: if any command throws,
    /// remaining action commands are immediately marked failed (never typing orphaned tail chunks)
    /// while preserving the batch's final action `command_id` for server acknowledgement.
    @MainActor
    static func runActionBatch(
        commandIDs: [String],
        execute: @MainActor (String, Bool) async throws -> Void
    ) async -> GlideBatchSummary {
        var executed: [String] = []
        var failed: [String] = []
        var failureReason: String?
        for (idx, cid) in commandIDs.enumerated() {
            do {
                try await execute(cid, idx > 0)
                executed.append(cid)
            } catch {
                failureReason = String(describing: error)
                failed.append(cid)
                if idx + 1 < commandIDs.count {
                    failed.append(contentsOf: commandIDs[(idx + 1)...])
                }
                break
            }
        }
        return GlideBatchSummary(
            executedCommandIDs: executed,
            failedCommandIDs: failed,
            lastAckCommandID: commandIDs.last,
            failureReason: failureReason
        )
    }
}

/// Strict hands-free verbal confirmation parser with zero false approvals on ambient speech.
enum VerbalConfirmationParser {
    private static let approvePhrases: Set<String> = [
        "yes", "yeah", "yep", "yes please", "approve", "approve action", "yes approve",
        "confirm", "confirm it", "go ahead", "yes go ahead", "book it", "yes book it",
        "do it", "proceed", "accept", "okay approve", "ok approve", "okay go ahead", "ok go ahead"
    ]
    private static let cancelPhrases: Set<String> = [
        "no", "nope", "cancel", "cancel it", "stop", "don't", "dont", "do not",
        "reject", "never mind", "nevermind", "abort", "no cancel", "no stop", "don't do it"
    ]

    static func parse(_ raw: String) -> Bool? {
        let norm = raw
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
            .replacingOccurrences(of: "[,!?.]+", with: " ", options: .regularExpression)
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if approvePhrases.contains(norm) { return true }
        if cancelPhrases.contains(norm) { return false }
        return nil
    }
}
