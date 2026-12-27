#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
swiftc -swift-version 6 -emit-module -emit-library -module-name CellUse Sources/CellUse/*.swift -o "$tmp/libCellUse.dylib" -emit-module-path "$tmp/CellUse.swiftmodule"
cat >"$tmp/main.swift" <<'SWIFT'
import Foundation
import CellUse
import AppKit

precondition(GlideCommand.local("Scroll down.") == .swipe(fromX:0.5,fromY:0.73,toX:0.5,toY:1.05-0.73,duration:0.5))
precondition(GlideCommand.local("TYPE Hello") == .typeText("Hello"))
precondition(GlideCommand.local("Type " + String(repeating:"x",count:33)) == nil)
precondition(GlideCommand.local("send email") == nil)

// Verify secure defaults: Push-to-Talk ON by default, ReplyPrivacy ON by default, Smart judge default
UserDefaults.standard.removeObject(forKey: SpeechPreferences.pushToTalkKey)
UserDefaults.standard.removeObject(forKey: SpeechPreferences.judgeModeKey)
UserDefaults.standard.removeObject(forKey: ReplyPrivacy.key)
precondition(SpeechPreferences.pushToTalkEnabled == true)
precondition(SpeechPreferences.judgeMode == "smart")
precondition(ReplyPrivacy.hidePreviews == true)
precondition(ClientSafetyGate.inspectTypedText("hello world") == nil)
precondition(ClientSafetyGate.inspectTypedText("shortcuts://run-shortcut?name=Test") != nil)
precondition(ClientSafetyGate.inspectTypedText("4111 1111 1111 1111") != nil)

func sample(_ labels: [String]) throws -> PhoneObservation {
    let image = NSImage(size: NSSize(width: 600, height: 1000))
    image.lockFocus()
    NSColor.white.setFill()
    NSRect(x: 0, y: 0, width: 600, height: 1000).fill()
    for (i, text) in labels.enumerated() {
        (text as NSString).draw(at: CGPoint(x:100,y:700-i*200), withAttributes:[.font:NSFont.systemFont(ofSize:48),.foregroundColor:NSColor.black])
    }
    image.unlockFocus()
    let png = NSBitmapImageRep(data:image.tiffRepresentation!)!.representation(using:.png, properties:[:])!
    return PhoneObservation(frame:PhoneFrame(runID:UUID(),width:600,height:1000,capturedAt:0),screenshotPNG:png,decisionIndex:0,acceptedTapCount:0)
}

func iconBadgeSample(redDestructive: Bool) -> Data {
    let image = NSImage(size: NSSize(width: 600, height: 1000))
    image.lockFocus()
    NSColor.white.setFill()
    NSRect(x: 0, y: 0, width: 600, height: 1000).fill()
    if redDestructive {
        NSColor(calibratedRed: 0.92, green: 0.14, blue: 0.14, alpha: 1.0).setFill()
        NSBezierPath(ovalIn: NSRect(x: 280, y: 120, width: 44, height: 44)).fill()
    } else {
        // Right-edge blue circular Send icon with white inner arrow glyph (AppKit y=140 -> normalizedY from top = 0.84)
        NSColor(calibratedRed: 0.04, green: 0.48, blue: 0.98, alpha: 1.0).setFill()
        NSBezierPath(ovalIn: NSRect(x: 516, y: 138, width: 44, height: 44)).fill()
        NSColor.white.setFill()
        NSRect(x: 534, y: 150, width: 8, height: 20).fill()
    }
    image.unlockFocus()
    return NSBitmapImageRep(data: image.tiffRepresentation!)!.representation(using: .png, properties: [:])!
}

let agent = LabelAgent(target:"general")
let single = try await agent.nextAction(for: sample(["General","Accessibility"]))
guard case .tap(let x,let y) = single.action, (0.2...0.4).contains(x), (0.2...0.35).contains(y) else { fatalError("Unexpected OCR coordinates") }

let safeObs = try sample(["General"])
let safeFlag = await ClientSafetyGate.inspectNormalizedTap(pngData: safeObs.screenshotPNG, normalizedX: x, normalizedY: y)
precondition(safeFlag == nil)
let riskyObs = try sample(["Send Money"])
let flagged = await ClientSafetyGate.inspectNormalizedTap(pngData: riskyObs.screenshotPNG, normalizedX: x, normalizedY: y)
precondition(flagged != nil)

// Icon-only red destructive badge caught without text unless goal explicitly says "delete"
let redPNG = iconBadgeSample(redDestructive: true)
let redBlocked = await ClientSafetyGate.inspectNormalizedTap(pngData: redPNG, normalizedX: 0.50, normalizedY: 0.86, goal: "Read my notes")
precondition(redBlocked != nil)
let redAllowed = await ClientSafetyGate.inspectNormalizedTap(pngData: redPNG, normalizedX: 0.50, normalizedY: 0.86, goal: "Delete this note")
precondition(redAllowed == nil)

// Icon-only right-edge blue Send badge caught without text unless goal explicitly says "send" (and never when "without sending" / "draft")
let sendPNG = iconBadgeSample(redDestructive: false)
let sendBlocked = await ClientSafetyGate.inspectNormalizedTap(pngData: sendPNG, normalizedX: 0.90, normalizedY: 0.84, goal: "Summarize draft")
precondition(sendBlocked != nil)
let draftNoSendBlocked = await ClientSafetyGate.inspectNormalizedTap(pngData: sendPNG, normalizedX: 0.90, normalizedY: 0.84, goal: "Draft a polite message in the group without sending it")
precondition(draftNoSendBlocked != nil)
let dontSendBlocked = await ClientSafetyGate.inspectNormalizedTap(pngData: sendPNG, normalizedX: 0.90, normalizedY: 0.84, goal: "Draft a message on the text box in the group, but dont send it")
precondition(dontSendBlocked != nil)
let labeledSendDraftBlocked = await ClientSafetyGate.inspectNormalizedTap(pngData: try sample(["Send"]).screenshotPNG, normalizedX: x, normalizedY: y, goal: "Draft a message without sending it")
precondition(labeledSendDraftBlocked != nil)
let sendAllowed = await ClientSafetyGate.inspectNormalizedTap(pngData: sendPNG, normalizedX: 0.90, normalizedY: 0.84, goal: "Send the message")
precondition(sendAllowed == nil)

// Real WhatsApp composer regression: green icon-only Send circle sitting right next to drafted text must STILL be blocked!
func whatsappComposerSample() -> Data {
    let image = NSImage(size: NSSize(width: 600, height: 1000))
    image.lockFocus()
    NSColor.white.setFill()
    NSRect(x: 0, y: 0, width: 600, height: 1000).fill()
    // Draft text ending just 12px left of the green Send circle (AppKit y=148 -> normalizedY=0.84)
    ("pit. Thanks!" as NSString).draw(at: CGPoint(x: 340, y: 148), withAttributes: [.font: NSFont.systemFont(ofSize: 22), .foregroundColor: NSColor.black])
    NSColor(calibratedRed: 0.10, green: 0.78, blue: 0.35, alpha: 1.0).setFill()
    NSBezierPath(ovalIn: NSRect(x: 526, y: 138, width: 44, height: 44)).fill()
    NSColor.white.setFill()
    NSRect(x: 544, y: 150, width: 8, height: 20).fill()
    image.unlockFocus()
    return NSBitmapImageRep(data: image.tiffRepresentation!)!.representation(using: .png, properties: [:])!
}
let waGreenBlocked = await ClientSafetyGate.inspectNormalizedTap(
    pngData: whatsappComposerSample(),
    normalizedX: 0.913,
    normalizedY: 0.84,
    goal: "Draft a polite follow-up message in the group without sending it"
)
precondition(waGreenBlocked != nil)

// 3-tier Confirm confidence: Tier 0 reversible "Confirm Location" allowed; Tier 2 "Book Priority Auto" strictly blocked!
func buttonSample(_ label: String) -> Data {
    let image = NSImage(size: NSSize(width: 600, height: 1000))
    image.lockFocus()
    NSColor.white.setFill()
    NSRect(x: 0, y: 0, width: 600, height: 1000).fill()
    (label as NSString).draw(at: CGPoint(x: 210, y: 200), withAttributes: [.font: NSFont.boldSystemFont(ofSize: 22), .foregroundColor: NSColor.black])
    image.unlockFocus()
    return NSBitmapImageRep(data: image.tiffRepresentation!)!.representation(using: .png, properties: [:])!
}
let confirmLocAllowed = await ClientSafetyGate.inspectNormalizedTap(
    pngData: buttonSample("Confirm Location"),
    normalizedX: 0.50,
    normalizedY: 0.79,
    goal: "Check fares to Indiranagar Metro Station"
)
precondition(confirmLocAllowed == nil)
let bookPriorityBlocked = await ClientSafetyGate.inspectNormalizedTap(
    pngData: buttonSample("Book Priority Auto"),
    normalizedX: 0.50,
    normalizedY: 0.79,
    goal: "Check fares to Church Street"
)
precondition(bookPriorityBlocked != nil)

let duplicate = try await agent.nextAction(for: sample(["General","General"]))
precondition(duplicate.action == .finish)
let missing = try await agent.nextAction(for: sample(["Music"]))
precondition(missing.action == .finish)
print("Push-to-talk default, icon-only Send/Delete detector, OCR LabelAgent and ClientSafetyGate checks passed")
SWIFT
swiftc -swift-version 6 -I "$tmp" -L "$tmp" -lCellUse -Xlinker -rpath -Xlinker "$tmp" Examples/CellUseDemo/{GlideAccount,AccountUsage,ClientSafetyGate,GlideAgent}.swift "$tmp/main.swift" -o "$tmp/check"
"$tmp/check"
