import CoreGraphics
import Foundation
import Vision

struct PendingActionConfirmation: Identifiable, Equatable, Sendable {
    let id: String
    let summary: String
    let reason: String
    let isLocalIntercept: Bool
}

enum SpeechPreferences {
    static let pushToTalkKey = "speech.pushToTalk"
    static let judgeModeKey = "safety.judgeMode"

    /// Default Push-to-Talk to `true` so ambient audio/media cannot trigger turns unprompted.
    static var pushToTalkEnabled: Bool {
        if UserDefaults.standard.object(forKey: pushToTalkKey) == nil {
            return true
        }
        return UserDefaults.standard.bool(forKey: pushToTalkKey)
    }

    static var judgeMode: String {
        let raw = UserDefaults.standard.string(forKey: judgeModeKey) ?? "smart"
        return ["smart", "strict", "off"].contains(raw) ? raw : "smart"
    }
}

/// Independent on-device deterministic safety gate executed before HID touch/keyboard delivery.
/// Inspects typed text patterns, icon-only Send/Destructive badges (< 1 ms), and fast Vision OCR (~10 ms).
enum ClientSafetyGate {
    private static let riskyButtonPattern = #"\b(send|pay|purchase|buy\s+now|place\s+order|checkout|confirm\s+order|transfer|wire|delete|erase|remove|trash|sign\s*out|log\s*out|allow|trust|install|reset|password|passcode)\b"#
    private static let riskyTypedPattern = #"(?:javascript:|shortcuts://|sms:|tel:|mailto:|\b(?:\d[ -]*?){13,19}\b)"#

    static func inspectTypedText(_ text: String) -> String? {
        if text.range(of: riskyTypedPattern, options: [.regularExpression, .caseInsensitive]) != nil {
            return "Typed text contains a URL scheme or sensitive numeric sequence."
        }
        return nil
    }

    static func inspectTap(
        image: CGImage,
        normalizedX: Double,
        normalizedY: Double,
        goal: String = ""
    ) async -> String? {
        let width = Double(image.width)
        let height = Double(image.height)
        guard width > 32, height > 32 else { return nil }

        // 1. Sub-millisecond pixel check for icon-only destructive red buttons or right-edge Send badges.
        if let iconRisk = inspectIconPixels(
            image: image,
            normalizedX: normalizedX,
            normalizedY: normalizedY,
            goal: goal
        ) {
            return iconRisk
        }

        // 2. Tight bounding crop around the finger target for ~8-12 ms Neural Engine OCR.
        let boxW = max(108.0, width * 0.30)
        let boxH = max(60.0, height * 0.072)
        let originX = max(0.0, min(width - boxW, normalizedX * width - boxW / 2.0))
        let originY = max(0.0, min(height - boxH, normalizedY * height - boxH / 2.0))
        let rect = CGRect(x: originX, y: originY, width: boxW, height: boxH).integral
        guard let cropped = image.cropping(to: rect) else { return nil }

        return await recognizeRiskyLabel(in: cropped)
    }

    static func inspectNormalizedTap(
        pngData: Data,
        normalizedX: Double,
        normalizedY: Double,
        goal: String = ""
    ) async -> String? {
        guard let provider = CGDataProvider(data: pngData as CFData),
              let image = CGImage(
                  pngDataProviderSource: provider,
                  decode: nil,
                  shouldInterpolate: false,
                  intent: .defaultIntent
              ) else { return nil }
        return await inspectTap(image: image, normalizedX: normalizedX, normalizedY: normalizedY, goal: goal)
    }

    /// Sub-millisecond RGB check catching unlabeled red Trash/Delete icons and right-edge blue/green Send circles.
    static func inspectIconPixels(
        image: CGImage,
        normalizedX: Double,
        normalizedY: Double,
        goal: String
    ) -> String? {
        let w = image.width
        let h = image.height
        let side = 52
        let cx = Int((normalizedX * Double(w)).rounded())
        let cy = Int((normalizedY * Double(h)).rounded())
        let x0 = max(0, min(max(0, w - side), cx - side / 2))
        let y0 = max(0, min(max(0, h - side), cy - side / 2))
        let pw = min(side, w - x0)
        let ph = min(side, h - y0)
        guard pw >= 16, ph >= 16,
              let patch = image.cropping(to: CGRect(x: x0, y: y0, width: pw, height: ph)) else {
            return nil
        }

        var rgba = [UInt8](repeating: 0, count: pw * ph * 4)
        let space = CGColorSpaceCreateDeviceRGB()
        let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue
        let drawn: Bool = rgba.withUnsafeMutableBytes { ptr in
            guard let base = ptr.baseAddress,
                  let ctx = CGContext(
                      data: base,
                      width: pw,
                      height: ph,
                      bitsPerComponent: 8,
                      bytesPerRow: pw * 4,
                      space: space,
                      bitmapInfo: bitmapInfo
                  ) else { return false }
            ctx.draw(patch, in: CGRect(x: 0, y: 0, width: pw, height: ph))
            return true
        }
        guard drawn else { return nil }

        var redDestructive = 0
        var sendAccent = 0
        var whiteGlyph = 0
        var samples = 0

        for y in stride(from: 0, to: ph, by: 2) {
            for x in stride(from: 0, to: pw, by: 2) {
                let idx = (y * pw + x) * 4
                let r = Int(rgba[idx])
                let g = Int(rgba[idx + 1])
                let b = Int(rgba[idx + 2])
                samples += 1

                if r >= 195 && r > g + 75 && r > b + 75 {
                    redDestructive += 1
                }
                if (b >= 195 && b > r + 80 && g >= 80) || (g >= 175 && g > r + 60 && g > b + 60) {
                    sendAccent += 1
                }
                if r >= 232 && g >= 232 && b >= 232 {
                    whiteGlyph += 1
                }
            }
        }
        guard samples > 0 else { return nil }
        let goalLower = goal.lowercased()

        // Destructive red icon/button (Trash, Delete badge, End/Remove) unless goal explicitly asks for deletion.
        let allowsDelete = ["delete", "remove", "trash", "erase", "clear"].contains { goalLower.contains($0) }
        if !allowsDelete && redDestructive * 100 >= samples * 10 {
            return "Target looks like a red destructive/delete control."
        }

        // Right-edge composer / top-right nav Send badge (blue/green circle with white arrow/paper-plane glyph).
        let inSendZone = normalizedX > 0.79 && (normalizedY > 0.42 || normalizedY < 0.16)
        let allowsSend = ["send", "reply", "message", "post", "submit"].contains { goalLower.contains($0) }
        if inSendZone && !allowsSend && sendAccent * 100 >= samples * 22 && whiteGlyph * 100 >= samples * 3 {
            return "Target looks like an icon-only Send button."
        }

        return nil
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
