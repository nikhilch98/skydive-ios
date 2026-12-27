import ActivityKit

struct SkydiveAttributes: ActivityAttributes {
    struct ConfirmPrompt: Codable, Hashable, Sendable {
        var id: String
        var summary: String
        var reason: String
    }

    struct ContentState: Codable, Hashable {
        var phase: Phase = .ready
        var levels = [Int](repeating:0,count:5)
        var turns = 0
        var issue: ControlIssue?
        var confirmPrompt: ConfirmPrompt?
        var title: String {
            if confirmPrompt != nil { return "Confirm action" }
            return issue?.title ?? phase.title
        }
        var sharingActive: Bool { phase.sharingActive }
        var feedbackNote: SessionNote? {
            if case .feedback(let note) = phase { return note }
            return nil
        }
    }

    enum Phase: Codable, Hashable {
        case ready, sharing, paused, feedback(SessionNote)

        var title: String {
            switch self {
            case .ready: "Connecting"
            case .sharing: "Listening"
            case .paused: "Sharing paused"
            case .feedback(let note):
                switch note.kind {
                case .reply: "Reply"
                case .done: "Done"
                case .progress: "Working"
                case .help: "Needs help"
                }
            }
        }

        var sharingActive: Bool {
            switch self {
            case .sharing, .feedback: true
            default: false
            }
        }
    }
}
