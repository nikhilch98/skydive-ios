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

// Verify ClientSafetyGate defaults & typed-text risk detection
UserDefaults.standard.removeObject(forKey: ReplyPrivacy.key)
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

let agent = LabelAgent(target:"general")
let single = try await agent.nextAction(for: sample(["General","Accessibility"]))
guard case .tap(let x,let y) = single.action, (0.2...0.4).contains(x), (0.2...0.35).contains(y) else { fatalError("Unexpected OCR coordinates") }

// Safe label ("General") should NOT trigger ClientSafetyGate, whereas "Send Money" MUST trigger ClientSafetyGate!
let safeObs = try sample(["General"])
let safeFlag = await ClientSafetyGate.inspectNormalizedTap(pngData: safeObs.screenshotPNG, normalizedX: x, normalizedY: y)
precondition(safeFlag == nil)
let riskyObs = try sample(["Send Money"])
let flagged = await ClientSafetyGate.inspectNormalizedTap(pngData: riskyObs.screenshotPNG, normalizedX: x, normalizedY: y)
precondition(flagged != nil)

let duplicate = try await agent.nextAction(for: sample(["General","General"]))
precondition(duplicate.action == .finish)
let missing = try await agent.nextAction(for: sample(["Music"]))
precondition(missing.action == .finish)
print("Glide local commands, OCR LabelAgent, ReplyPrivacy default and ClientSafetyGate OCR checks passed")
SWIFT
swiftc -swift-version 6 -I "$tmp" -L "$tmp" -lCellUse -Xlinker -rpath -Xlinker "$tmp" Examples/CellUseDemo/{GlideAccount,AccountUsage,ClientSafetyGate,GlideAgent}.swift "$tmp/main.swift" -o "$tmp/check"
"$tmp/check"
