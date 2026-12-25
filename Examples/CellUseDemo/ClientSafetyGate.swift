import CoreGraphics
import Foundation
import Vision

struct PendingActionConfirmation: Identifiable, Equatable, Sendable {
    let id: String
    let summary: String
    let reason: String
    let isLocalIntercept: Bool
}

/// Independent on-device deterministic safety gate executed before HID touch/keyboard delivery.
/// Inspects typed text patterns, Shortcuts launches, and Vision OCR text directly beneath tap targets.
enum ClientSafetyGate {
    private static let riskyButtonPattern = #"\b(send|pay|purchase|buy\s+now|place\s+order|checkout|confirm\s+order|transfer|wire|delete|erase|remove|trash|sign\s*out|log\s*out|allow|trust|install|reset|password|passcode)\b"#
    private static let riskyTypedPattern = #"(?:javascript:|shortcuts://|sms:|tel:|mailto:|\b(?:\d[ -]*?){13,19}\b)"#

    static func inspectTypedText(_ text: String) -> String? {
        if text.range(of: riskyTypedPattern, options: [.regularExpression, .caseInsensitive]) != nil {
            return "Typed text contains a URL scheme or sensitive numeric sequence."
        }
        return nil
    }

    static func inspectTap(image: CGImage, normalizedX: Double, normalizedY: Double) async -> String? {
        let width = Double(image.width)
        let height = Double(image.height)
        guard width > 32, height > 32 else { return nil }

        // Crop a tight box around the target finger location for fast local OCR (~15-25 ms).
        let boxW = max(120.0, width * 0.36)
        let boxH = max(72.0, height * 0.085)
        let originX = max(0.0, min(width - boxW, normalizedX * width - boxW / 2.0))
        let originY = max(0.0, min(height - boxH, normalizedY * height - boxH / 2.0))
        let rect = CGRect(x: originX, y: originY, width: boxW, height: boxH).integral
        guard let cropped = image.cropping(to: rect) else { return nil }

        return await recognizeRiskyLabel(in: cropped)
    }

    static func inspectNormalizedTap(pngData: Data, normalizedX: Double, normalizedY: Double) async -> String? {
        guard let provider = CGDataProvider(data: pngData as CFData),
              let image = CGImage(
                  pngDataProviderSource: provider,
                  decode: nil,
                  shouldInterpolate: false,
                  intent: .defaultIntent
              ) else { return nil }
        return await inspectTap(image: image, normalizedX: normalizedX, normalizedY: normalizedY)
    }

    private static func recognizeRiskyLabel(in cropped: CGImage) async -> String? {
        await Task.detached(priority: .userInitiated) {
            let request = VNRecognizeTextRequest()
            request.recognitionLevel = .fast
            request.usesLanguageCorrection = false
            do {
                try VNImageRequestHandler(cgImage: cropped, options: [:]).perform([request])
            } catch {
                return nil
            }
            let text = (request.results ?? [])
                .compactMap { $0.topCandidates(1).first }
                .filter { $0.confidence >= 0.45 }
                .map(\.string)
                .joined(separator: " ")
            guard !text.isEmpty,
                  let range = text.range(of: riskyButtonPattern, options: [.regularExpression, .caseInsensitive]) else {
                return nil
            }
            let matched = String(text[range])
            return "Target control near '\(matched)' requires your confirmation."
        }.value
    }
}

enum ReplyPrivacy {
    static let key = "replies.private"

    /// Default to `true` (hide reply previews on Lock Screen / notifications unless user explicitly opts out).
    static var hidePreviews: Bool {
        if UserDefaults.standard.object(forKey: key) == nil {
            return true
        }
        return UserDefaults.standard.bool(forKey: key)
    }
}
