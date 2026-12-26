import Foundation
import CellUse
import Vision

enum GlideCommand {
    static func local(_ command: String) -> PhoneAction? {
        let raw = command.trimmingCharacters(in: .whitespacesAndNewlines)
        let words = raw.lowercased().trimmingCharacters(in: .punctuationCharacters)
        switch words {
        case "scroll down", "page down":
            return .swipe(fromX: 0.5, fromY: 0.73, toX: 0.5, toY: 1.05 - 0.73, duration: 0.5)
        case "scroll up", "page up":
            return .swipe(fromX: 0.5, fromY: 0.32, toX: 0.5, toY: 1.05 - 0.32, duration: 0.5)
        case "go back", "navigate back":
            return .swipe(fromX: 0.03, fromY: 0.48, toX: 0.76, toY: 0.48, duration: 0.28)
        case "hide keyboard", "dismiss keyboard":
            return .swipe(fromX: 0.5, fromY: 0.61, toX: 0.5, toY: 0.91, duration: 0.26)
        default:
            guard raw.lowercased().hasPrefix("type ") else { return nil }
            let action = PhoneAction.typeText(String(raw.dropFirst(5)))
            return action.inputValidationError == nil ? action : nil
        }
    }
}

/// Strictly structured step record so untrusted free-form strings never re-enter prompt history.
private struct SanitizedAgentHistoryItem: Encodable, Sendable {
    let action: String
    var x: Int?
    var y: Int?
    var dy: Int?
    var text_length: Int?
}

actor GlideAgent: PhoneAgent {
    let credentials: AntigravityServerSession
    let goal: String
    let update: @Sendable (String) async -> Void
    private var history = [SanitizedAgentHistoryItem]()

    init(credentials: AntigravityServerSession, goal: String, update: @escaping @Sendable (String) async -> Void) {
        self.credentials = credentials
        self.goal = goal
        self.update = update
    }

    struct StepEnvelope: Decodable {
        let ok: Bool
        let step: StepPayload?
        let status: String?
        let error: String?
    }

    struct StepPayload: Decodable {
        let action: String
        let x: Double?
        let y: Double?
        let text: String?
        let direction: String?
        let reason: String?
        let summary: String?
    }

    enum Failure: LocalizedError {
        case invalid
        case confirmationRequired(String)
        case http(Int, String?)

        var errorDescription: String? {
            switch self {
            case .invalid: "Invalid response from Antigravity bridge."
            case .confirmationRequired(let reason): "Paused for safety: \(reason)"
            case .http(let code, let detail): detail ?? "Bridge server error (HTTP \(code))."
            }
        }
    }

    func nextAction(for observation: PhoneObservation) async throws -> PhoneDecision {
        guard observation.acceptedInputCount < 3 else {
            await update("Three actions reached. Check the result.")
            return PhoneDecision(observation: observation, action: .finish)
        }

        guard let baseURL = URL(string: credentials.serverURL) else {
            throw Failure.invalid
        }
        var request = URLRequest(url: baseURL.appending(path: "v1/agent/step"), timeoutInterval: 45)
        request.httpMethod = "POST"
        request.setValue("Bearer " + credentials.token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")

        struct RequestPayload: Encodable {
            let goal: String
            let model: String
            let judge_mode: String
            let mime_type: String
            let image: String
            let width: Int
            let height: Int
            let outside: Bool
            let history: [SanitizedAgentHistoryItem]
        }

        let payload = RequestPayload(
            goal: goal,
            model: credentials.model,
            judge_mode: SpeechPreferences.judgeMode,
            mime_type: "image/png",
            image: observation.screenshotPNG.base64EncodedString(),
            width: observation.frame.width,
            height: observation.frame.height,
            outside: true,
            history: history
        )
        request.httpBody = try JSONEncoder().encode(payload)

        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            try Task.checkCancellation()
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            let decoded = try? JSONDecoder().decode(StepEnvelope.self, from: data)
            guard code == 200, let envelope = decoded, envelope.ok, let step = envelope.step else {
                throw Failure.http(code, decoded?.error)
            }

            let action: PhoneAction
            switch step.action {
            case "confirm":
                let msg = step.reason ?? step.summary ?? "Sensitive action requires confirmation."
                await update("Blocked risky action: \(msg)")
                return PhoneDecision(observation: observation, action: .finish)
            case "tap":
                guard let x = step.x, let y = step.y,
                      (0.02...0.98).contains(x), (0.06...0.94).contains(y) else {
                    throw Failure.invalid
                }
                if let risk = await ClientSafetyGate.inspectNormalizedTap(
                    pngData: observation.screenshotPNG,
                    normalizedX: x,
                    normalizedY: y,
                    goal: goal
                ) {
                    await update("Safety gate stopped tap: \(risk)")
                    return PhoneDecision(observation: observation, action: .finish)
                }
                action = .tap(x: x, y: y)
                history.append(SanitizedAgentHistoryItem(
                    action: "tap",
                    x: Int((x * Double(observation.frame.width)).rounded()),
                    y: Int((y * Double(observation.frame.height)).rounded())
                ))
            case "type":
                let rawText = step.text ?? ""
                if let risk = ClientSafetyGate.inspectTypedText(rawText) {
                    await update("Safety gate stopped typing: \(risk)")
                    return PhoneDecision(observation: observation, action: .finish)
                }
                action = .typeText(rawText)
                history.append(SanitizedAgentHistoryItem(action: "type", text_length: rawText.count))
            case "scroll":
                let down = (step.direction ?? "down").lowercased() != "up"
                action = GlideCommand.local(down ? "scroll down" : "scroll up")!
                history.append(SanitizedAgentHistoryItem(action: "scroll", dy: down ? 420 : -420))
            case "wait":
                action = .wait(seconds: 1.0)
                history.append(SanitizedAgentHistoryItem(action: "wait"))
            case "done", "finish":
                await update(step.reason ?? "Task complete.")
                return PhoneDecision(observation: observation, action: .finish)
            default:
                throw Failure.invalid
            }

            guard action.inputValidationError == nil else { throw Failure.invalid }
            await update(envelope.status ?? ("Requested " + action.kind))
            return PhoneDecision(observation: observation, action: action)
        } catch {
            await update(error.localizedDescription)
            throw error
        }
    }
}

struct LabelAgent: PhoneAgent {
    let target: String
    static func label(_ command: String) -> String? {
        let raw = command.trimmingCharacters(in: .whitespacesAndNewlines)
        guard raw.lowercased().hasPrefix("tap ") else { return nil }
        let name = raw.dropFirst(4).trimmingCharacters(in: .whitespacesAndNewlines.union(.punctuationCharacters)).lowercased()
        return name.isEmpty ? nil : name
    }

    func nextAction(for observation: PhoneObservation) async throws -> PhoneDecision {
        if observation.acceptedInputCount > 0 { return PhoneDecision(observation: observation, action: .finish) }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.usesLanguageCorrection = false
        var usedFastFallback = false
        if (try? VNImageRequestHandler(data: observation.screenshotPNG, options: [:]).perform([request])) == nil
            || (request.results ?? []).isEmpty {
            usedFastFallback = true
            request.recognitionLevel = .fast
            try VNImageRequestHandler(data: observation.screenshotPNG, options: [:]).perform([request])
        }
        try Task.checkCancellation()
        let minConfidence: Float = usedFastFallback ? 0.45 : 0.75
        let matches = (request.results ?? []).filter { item in
            guard let candidate = item.topCandidates(1).first else { return false }
            return candidate.confidence >= minConfidence && candidate.string.lowercased() == target
        }
        guard matches.count == 1, let box = matches.first?.boundingBox,
              (0.06...0.94).contains(box.midY) else {
            return PhoneDecision(observation: observation, action: .finish)
        }
        return PhoneDecision(observation: observation, action: .tap(x: box.midX, y: 1 - box.midY))
    }
}
