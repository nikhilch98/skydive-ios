import AppIntents
import Foundation

/// In-process confirmation bridge invoked inside the main `CellUseDemo` process by `LiveActivityIntent`.
/// Tapping Approve or Cancel in the expanded Dynamic Island notch runs `perform()` directly in the host app
/// in the background — executing the confirmed action without ever switching away from the active app!
@MainActor
final class SkydiveConfirmationCenter {
    static let shared = SkydiveConfirmationCenter()
    var onDecision: ((String, Bool) -> Void)?
    private init() {}

    func deliver(confirmID: String, approved: Bool) {
        onDecision?(confirmID, approved)
    }
}

struct ApproveSkydiveActionIntent: LiveActivityIntent {
    static var title: LocalizedStringResource { "Approve Skydive Action" }
    static var description: IntentDescription {
        "Approve the pending sensitive Skydive action without leaving your current app."
    }
    static var openAppWhenRun: Bool { false }

    @Parameter(title: "Confirmation ID")
    var confirmID: String

    init() {
        self.confirmID = ""
    }

    init(confirmID: String) {
        self.confirmID = confirmID
    }

    func perform() async throws -> some IntentResult {
        await SkydiveConfirmationCenter.shared.deliver(confirmID: confirmID, approved: true)
        return .result()
    }
}

struct CancelSkydiveActionIntent: LiveActivityIntent {
    static var title: LocalizedStringResource { "Cancel Skydive Action" }
    static var description: IntentDescription {
        "Cancel the pending sensitive Skydive action."
    }
    static var openAppWhenRun: Bool { false }

    @Parameter(title: "Confirmation ID")
    var confirmID: String

    init() {
        self.confirmID = ""
    }

    init(confirmID: String) {
        self.confirmID = confirmID
    }

    func perform() async throws -> some IntentResult {
        await SkydiveConfirmationCenter.shared.deliver(confirmID: confirmID, approved: false)
        return .result()
    }
}
