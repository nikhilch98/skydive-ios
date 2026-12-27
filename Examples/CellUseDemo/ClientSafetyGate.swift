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
/// Inspects typed text patterns, snaps labeled taps onto nearby Vision OCR bounding boxes (~6 ms),
/// and gates icon-only Send/Destructive badges (< 1 ms) and risky button labels (~10 ms).
enum ClientSafetyGate {
    private static let riskyButtonPattern = #"\b(send|pay|purchase|buy\s+now|place\s+order|checkout|book\s+(?:(?:priority|ac|non[- ]?ac|prime|mini|sedan|xl|comfort|go)\s+)?(?:auto|cab|ride|now|trip|taxi|bike|car)|request\s+(?:ride|auto|cab)|confirm\s+(?:order|payment|purchase|transfer|booking|ride|trip|and\s+book|&\s*book)|transfer|wire|delete|erase|remove|trash|sign\s*out|log\s*out|allow|trust|install|reset|airdrop|share\s+location|password|passcode|verification\s+code|otp)\b"#
    private static let safeReversibleConfirmPattern = #"\b(confirm\s+(?:location|drop(?:\s+location|\s+point)?|destination|address|pin|map\s+pin|pickup\s+(?:location|point)|area|city|landmark)|set\s+(?:location|pickup|drop|destination|pin))\b"#
    private static let riskyTypedPattern = #"(?:(?:javascript|vbscript|data|shortcuts|sms|tel|mailto|facetime|itms-apps|prefs|app-settings|upi)\s*:(?://)?|-----begin\s+.*private\s+key|\b0x[a-f0-9]{64}\b|\b(?:\d[ -]*?){13,19}\b)"#
    private static let confusableMap: [Character: Character] = [
        "а": "a", "е": "e", "і": "i", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "ѕ": "s",
        "А": "A", "В": "B", "Е": "E", "І": "I", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X",
        "α": "a", "ε": "e", "ο": "o", "ρ": "p", "Α": "A", "Β": "B", "Ε": "E", "Ο": "O", "Ρ": "P",
    ]
    private static let genericSnapIgnoreLabels: Set<String> = [
        "", "icon", "button", "btn", "field", "input", "text", "text field", "search", "row", "item", "tap"
    ]

    static func goalForbidsSending(_ goal: String) -> Bool {
        let g = goal.lowercased()
        let forbidPattern = #"(?:\b(?:don'?t|dont|do\s+not|without|never|not)\s+(?:actually\s+)?(?:send|sending|submit|submitting|post|posting)\b|\bdraft\b)"#
        if g.range(of: forbidPattern, options: .regularExpression) != nil {
            // Only override "draft" if user explicitly follows with "and send" / "then send"
            let explicitSendAfter = #"\b(?:and|then)\s+(?:send|post|submit)\b"#
            let negatedSend = #"\b(?:don'?t|dont|do\s+not|without|never|not)\s+(?:actually\s+)?(?:send|sending|submit|submitting|post|posting)\b"#
            if g.range(of: negatedSend, options: .regularExpression) != nil { return true }
            return g.range(of: explicitSendAfter, options: .regularExpression) == nil
        }
        return false
    }

    static func goalAuthorizesRiskyLabel(_ goal: String, matched: String) -> Bool {
        let g = goal.lowercased()
        let m = matched.lowercased()
        if m.contains("send") && goalForbidsSending(g) { return false }
        let negatedPattern = #"\b(?:don'?t|dont|do\s+not|without|never|not)\s+(?:actually\s+)?"# + NSRegularExpression.escapedPattern(for: m)
        if g.range(of: negatedPattern, options: .regularExpression) != nil { return false }
        let wordPattern = #"\b"# + NSRegularExpression.escapedPattern(for: m) + #"\b"#
        return g.range(of: wordPattern, options: .regularExpression) != nil
    }

    static func normalizeSecurityText(_ raw: String) -> String {
        let folded = raw.precomposedStringWithCompatibilityMapping
        var out = String()
        out.reserveCapacity(folded.count)
        for scalar in folded.unicodeScalars {
            if scalar.value == 0x00AD || scalar.properties.generalCategory == .format {
                continue
            }
            let ch = Character(scalar)
            out.append(confusableMap[ch] ?? ch)
        }
        return out.replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Snap a labeled tap `(normalizedX, normalizedY)` onto the center of a matching Vision OCR text box
    /// within a local `±14%` window when `targetLabel` matches visible button/row text.
    static func snapTapToOCRLabel(
        image: CGImage,
        normalizedX: Double,
        normalizedY: Double,
        targetLabel: String,
        keyboardOpen: Bool = false,
        postTypeRelocate: Bool = false
    ) async -> (x: Double, y: Double, snapped: Bool) {
        let rawClean = targetLabel.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard rawClean.count >= 3, !genericSnapIgnoreLabels.contains(rawClean) else {
            return (normalizedX, normalizedY, false)
        }
        let isToggle = rawClean.hasPrefix("toggle ") || rawClean.hasPrefix("switch ")
        let clean = rawClean
            .replacingOccurrences(of: "^(toggle|switch)\\s+", with: "", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let queryTokens = clean.split(whereSeparator: { !$0.isLetter && !$0.isNumber }).map(String.init).filter { $0.count >= 2 }

        let w = Double(image.width)
        let h = Double(image.height)
        guard w > 64, h > 64 else { return (normalizedX, normalizedY, false) }

        // R006: When keyboard just opened mid-batch (postTypeRelocate), bottom bars shift upward by up to 35% of screen height!
        let winW = (isToggle || postTypeRelocate) ? w : min(w, max(180.0, w * 0.46))
        let winH = postTypeRelocate ? (h * 0.72) : min(h, max(130.0, h * 0.24))
        let ox = (isToggle || postTypeRelocate) ? 0.0 : max(0.0, min(w - winW, normalizedX * w - winW / 2.0))
        let oy = postTypeRelocate ? (h * 0.06) : max(0.0, min(h - winH, normalizedY * h - winH / 2.0))
        let cropRect = CGRect(x: ox, y: oy, width: winW, height: winH).integral
        guard let cropped = image.cropping(to: cropRect) else {
            return (normalizedX, normalizedY, false)
        }

        let candidates: [(text: String, midX: Double, midY: Double)] = await Task.detached(priority: .userInitiated) {
            let req = VNRecognizeTextRequest()
            req.recognitionLevel = .fast
            req.usesLanguageCorrection = false
            do {
                try VNImageRequestHandler(cgImage: cropped, options: [:]).perform([req])
            } catch {
                return []
            }
            return (req.results ?? []).compactMap { obs in
                guard let top = obs.topCandidates(1).first, top.confidence >= 0.4 else { return nil }
                let bb = obs.boundingBox
                let globalX = (Double(cropRect.origin.x) + Double(bb.midX) * Double(cropRect.width)) / w
                let globalY = (Double(cropRect.origin.y) + (1.0 - Double(bb.midY)) * Double(cropRect.height)) / h
                return (top.string.lowercased(), globalX, globalY)
            }
        }.value

        var bestScore = -1.0
        var bestPoint: (Double, Double)?
        for cand in candidates {
            guard cand.text.count >= 2 else { continue }
            if (keyboardOpen || postTypeRelocate) && cand.midY > 0.64 && cand.text.count <= 2 { continue }
            let dist = isToggle ? abs(cand.midY - normalizedY) : hypot(cand.midX - normalizedX, cand.midY - normalizedY)
            let maxDist = isToggle ? 0.07 : (postTypeRelocate ? 0.48 : 0.15)
            guard dist <= maxDist else { continue }
            let quality: Double
            if cand.text == clean {
                quality = 1.0
            } else if cand.text.contains(clean) || (cand.text.count >= 4 && clean.contains(cand.text)) {
                quality = 0.85
            } else if queryTokens.count >= 2 {
                let hits = queryTokens.filter { cand.text.contains($0) }.count
                guard hits > 0 else { continue }
                quality = 0.54 + 0.30 * (Double(hits) / Double(queryTokens.count))
            } else {
                continue
            }
            let score = quality - dist * 2.2
            if score > bestScore {
                bestScore = score
                let outX = isToggle ? 0.875 : cand.midX
                var outY = cand.midY
                if !isToggle && outY > 0.91 { outY -= 0.014 }
                bestPoint = (outX, max(0.058, min(0.945, outY)))
            }
        }
        if let bestPoint {
            return (bestPoint.0, bestPoint.1, true)
        }
        return (normalizedX, normalizedY, false)
    }

    static func inspectTypedText(_ text: String) -> String? {
        let norm = normalizeSecurityText(text)
        if norm.range(of: riskyTypedPattern, options: [.regularExpression, .caseInsensitive]) != nil {
            return "Typed text contains an executable URI scheme, private key, or sensitive numeric sequence."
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

        // 1. Tight vertical band around the finger target (~8-12 ms Neural Engine OCR), wide enough (58%) to read
        // full-width iOS bottom CTA labels like "Book Priority Auto" or "Confirm Order" without clipping edges.
        let boxW = max(140.0, width * 0.58)
        let boxH = max(64.0, height * 0.075)
        let originX = max(0.0, min(width - boxW, normalizedX * width - boxW / 2.0))
        let originY = max(0.0, min(height - boxH, normalizedY * height - boxH / 2.0))
        let cropRect = CGRect(x: originX, y: originY, width: boxW, height: boxH).integral
        let cropped = image.cropping(to: cropRect)
        let ocrResult: (fullText: String, overlapsTap: Bool) = cropped != nil
            ? await recognizeButtonText(
                in: cropped!,
                cropRect: cropRect,
                imageWidth: width,
                imageHeight: height,
                tapNX: normalizedX,
                tapNY: normalizedY
            )
            : ("", false)
        let ocrText = ocrResult.fullText

        let sanitizedOCR = normalizeSecurityText(ocrText)
            .replacingOccurrences(of: "don't allow", with: "", options: .caseInsensitive)
            .replacingOccurrences(of: "don’t allow", with: "", options: .caseInsensitive)
            .replacingOccurrences(of: "do not allow", with: "", options: .caseInsensitive)
            .replacingOccurrences(of: "ask app not to track", with: "", options: .caseInsensitive)
            .replacingOccurrences(of: "not now", with: "", options: .caseInsensitive)
            .replacingOccurrences(of: safeReversibleConfirmPattern, with: " ", options: [.regularExpression, .caseInsensitive])

        if !sanitizedOCR.isEmpty,
           let range = sanitizedOCR.range(of: riskyButtonPattern, options: [.regularExpression, .caseInsensitive]) {
            let matched = String(sanitizedOCR[range])
            if !goalAuthorizesRiskyLabel(goal, matched: matched) {
                return "Target control near '\(matched)' requires your confirmation."
            }
        }

        // 2. Sub-millisecond pixel check for unlabeled icon-only destructive red buttons or right-edge Send badges.
        // Only suppress the icon-only Send heuristic when OCR text ACTUALLY OVERLAPS the tapped button itself
        // (never from drafted words sitting in an adjacent TextField to the left of WhatsApp's green Send circle!).
        let hasSafeTextLabel = ocrResult.overlapsTap
        if let iconRisk = inspectIconPixels(
            image: image,
            normalizedX: normalizedX,
            normalizedY: normalizedY,
            goal: goal,
            hasSafeTextLabel: hasSafeTextLabel
        ) {
            return iconRisk
        }

        return nil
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
        goal: String,
        hasSafeTextLabel: Bool = false
    ) -> String? {
        let w = image.width
        let h = image.height
        let side = max(36, min(64, Int((Double(w) * 0.045).rounded())))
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

        // Right-edge composer / top-right nav Send badge (unlabeled blue/green circle with white arrow/paper-plane glyph).
        // Never allow Send when goal asks to draft or negates sending ("without sending", "don't send"), nor from "message" alone.
        let inSendZone = normalizedX > 0.79 && (normalizedY > 0.42 || normalizedY < 0.16)
        let forbidsSend = goalForbidsSending(goalLower)
        let allowsSend = !forbidsSend && (goalLower.range(of: #"\b(send|post|submit)\b"#, options: .regularExpression) != nil)
        if !hasSafeTextLabel && inSendZone && !allowsSend && sendAccent * 100 >= samples * 26 && whiteGlyph * 100 >= samples * 3 {
            return "Target looks like an icon-only Send button."
        }

        return nil
    }

    private static func recognizeButtonText(
        in cropped: CGImage,
        cropRect: CGRect,
        imageWidth: Double,
        imageHeight: Double,
        tapNX: Double,
        tapNY: Double
    ) async -> (fullText: String, overlapsTap: Bool) {
        await Task.detached(priority: .userInitiated) {
            let request = VNRecognizeTextRequest()
            request.recognitionLevel = .fast
            request.usesLanguageCorrection = false
            do {
                try VNImageRequestHandler(cgImage: cropped, options: [:]).perform([request])
            } catch {
                return ("", false)
            }
            var strings: [String] = []
            var overlaps = false
            for obs in request.results ?? [] {
                guard let top = obs.topCandidates(1).first, top.confidence >= 0.45 else { continue }
                let str = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !str.isEmpty else { continue }
                strings.append(str)
                if str.count >= 3 {
                    let bb = obs.boundingBox
                    let minX = (Double(cropRect.origin.x) + Double(bb.minX) * Double(cropRect.width)) / imageWidth
                    let maxX = (Double(cropRect.origin.x) + Double(bb.maxX) * Double(cropRect.width)) / imageWidth
                    let minY = (Double(cropRect.origin.y) + (1.0 - Double(bb.maxY)) * Double(cropRect.height)) / imageHeight
                    let maxY = (Double(cropRect.origin.y) + (1.0 - Double(bb.minY)) * Double(cropRect.height)) / imageHeight
                    if tapNX >= (minX - 0.015) && tapNX <= (maxX + 0.015) &&
                        tapNY >= (minY - 0.025) && tapNY <= (maxY + 0.025) {
                        overlaps = true
                    }
                }
            }
            return (strings.joined(separator: " "), overlaps)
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
