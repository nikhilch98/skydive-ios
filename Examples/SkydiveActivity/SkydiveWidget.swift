import ActivityKit
import AppIntents
import SwiftUI
import WidgetKit

private struct Badge: View {
    let size: CGFloat
    var turns = 0
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    var body: some View {
        ZStack {
            SkydiveEmblem(size:size,compact:true)
                .rotationEffect(.degrees(reduceMotion ? 0 : Double(turns)*36))
                .animation(reduceMotion ? nil : .smooth(duration:0.46),value:turns)
            // Keep the original center aligned. Blend outside the cursor's
            // full radius so no rotated cursor edges peek through.
            SkydiveEmblem(size:size,compact:true)
                .mask {
                    RadialGradient(colors:[.black,.clear],center:.center,
                                   startRadius:size*0.29,endRadius:size*0.36)
                }
                .accessibilityHidden(true)
        }
    }
}

private struct ConfirmButtonsRow: View {
    let confirmID: String
    let height: CGFloat

    var body: some View {
        HStack(spacing: 10) {
            Button(intent: CancelSkydiveActionIntent(confirmID: confirmID)) {
                HStack(spacing: 5) {
                    Image(systemName: "xmark")
                        .font(.caption.weight(.bold))
                    Text("Cancel")
                        .font(.subheadline.weight(.semibold))
                        .lineLimit(1)
                        .minimumScaleFactor(0.85)
                }
                .foregroundStyle(.white)
                .frame(maxWidth: .infinity)
                .frame(height: height)
                .background(Color.red.opacity(0.32), in: Capsule())
                .overlay(Capsule().strokeBorder(Color.red.opacity(0.75), lineWidth: 1))
                .contentShape(Capsule())
            }
            .buttonStyle(.plain)

            Button(intent: ApproveSkydiveActionIntent(confirmID: confirmID)) {
                HStack(spacing: 5) {
                    Image(systemName: "checkmark")
                        .font(.caption.weight(.bold))
                    Text("Approve")
                        .font(.subheadline.weight(.semibold))
                        .lineLimit(1)
                        .minimumScaleFactor(0.85)
                }
                .foregroundStyle(.black)
                .frame(maxWidth: .infinity)
                .frame(height: height)
                .background(Color.green, in: Capsule())
                .contentShape(Capsule())
            }
            .buttonStyle(.plain)
        }
    }
}

/// Compact layout engineered specifically for Dynamic Island's ~115pt bottom region and curved corners
/// so Approve and Cancel capsules never clip or overflow on any iPhone screen size.
private struct DynamicIslandConfirmView: View {
    let confirm: SkydiveAttributes.ConfirmPrompt

    var body: some View {
        VStack(spacing: 9) {
            Text(verbatim: confirm.summary)
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.white)
                .lineLimit(2)
                .minimumScaleFactor(0.85)
                .multilineTextAlignment(.center)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal, 6)

            ConfirmButtonsRow(confirmID: confirm.id, height: 34)
                .padding(.horizontal, 8)
        }
        .padding(.top, 2)
        .padding(.bottom, 6)
    }
}

private struct LockScreenConfirmView: View {
    let confirm: SkydiveAttributes.ConfirmPrompt

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(verbatim: confirm.summary)
                .font(.headline)
                .lineLimit(2)
            Text(verbatim: confirm.reason)
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(2)
            ConfirmButtonsRow(confirmID: confirm.id, height: 38)
            Text("Or say “Yes” to approve / “Cancel”")
                .font(.caption2)
                .foregroundStyle(.secondary)
        }
    }
}

@main struct SkydiveWidget: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for:SkydiveAttributes.self) { context in
            if let confirm = context.state.confirmPrompt {
                VStack(alignment: .leading, spacing: 10) {
                    HStack(spacing: 10) {
                        Badge(size: 30, turns: context.state.turns)
                        Text("Skydive · Confirm Action")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(.orange)
                        Spacer()
                    }
                    LockScreenConfirmView(confirm: confirm)
                }
                .padding(16)
            } else {
                HStack(spacing:14) {
                    Badge(size:48,turns:context.state.turns)
                    VStack(alignment:.leading,spacing:3) {
                        HStack(spacing:6) {
                            Text("Skydive").font(.headline)
                            if let note = context.state.feedbackNote, note.needsAlert {
                                Text(context.state.title).font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                            }
                        }
                        if let issue = context.state.issue {
                            Text(issue.title).font(.subheadline).foregroundStyle(.secondary)
                        } else if let note = context.state.feedbackNote, note.needsAlert {
                            Text(verbatim:note.text).font(.subheadline).lineLimit(3).privacySensitive()
                        } else {
                            Text(context.state.sharingActive ? "Sharing screen and microphone" : context.state.title)
                                .font(.subheadline).foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    Image(systemName:"chevron.right").foregroundStyle(.secondary)
                }.padding(18)
            }
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    if context.state.confirmPrompt != nil {
                        Badge(size: 24, turns: context.state.turns)
                            .padding(.leading, 4)
                    } else {
                        Badge(size: 40, turns: context.state.turns)
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    if context.state.confirmPrompt != nil {
                        HStack(spacing: 3) {
                            Image(systemName: "mic.fill")
                                .font(.caption2)
                            Text("Say Yes")
                                .font(.caption2.weight(.medium))
                                .lineLimit(1)
                        }
                        .foregroundStyle(.secondary)
                        .padding(.trailing, 4)
                    }
                }
                DynamicIslandExpandedRegion(.center) {
                    if context.state.confirmPrompt != nil {
                        Text("Confirm Action")
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(.orange)
                            .lineLimit(1)
                    } else {
                        VStack(spacing:3) {
                            Text("Skydive").font(.headline)
                            Text(context.state.title)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                }
                DynamicIslandExpandedRegion(.bottom) {
                    if let confirm = context.state.confirmPrompt {
                        DynamicIslandConfirmView(confirm: confirm)
                    } else {
                        VStack(alignment:.leading,spacing:4) {
                            if let issue = context.state.issue {
                                Text(issue.hint).font(.caption).foregroundStyle(.secondary)
                            }
                            if case .feedback(let note) = context.state.phase {
                                Text(verbatim:note.text)
                                    .font(.subheadline).lineLimit(5).privacySensitive()
                                    .fixedSize(horizontal:false,vertical:true)
                                    .frame(maxWidth:.infinity,alignment:.leading)
                            }
                        }
                        .padding(.horizontal,8).padding(.bottom,6)
                    }
                }
            } compactLeading: {
                Badge(size:22,turns:context.state.turns)
            } compactTrailing: {
                if context.state.confirmPrompt != nil {
                    HStack(spacing: 3) {
                        Image(systemName: "hand.raised.fill")
                            .font(.caption2)
                            .foregroundStyle(.orange)
                        Text("Confirm")
                            .font(.caption2.weight(.semibold))
                            .foregroundStyle(.orange)
                    }
                    .accessibilityLabel("Confirm Skydive action")
                } else if context.state.issue != nil {
                    Image(systemName:"exclamationmark.circle").foregroundStyle(.orange)
                        .accessibilityLabel(context.state.title)
                } else if let note = context.state.feedbackNote, note.needsAlert {
                    HStack(spacing:3) {
                        if note.kind == .done {
                            Image(systemName:"checkmark.circle.fill")
                                .font(.caption2).foregroundStyle(Color.green)
                        } else if note.kind == .help {
                            Image(systemName:"exclamationmark.circle.fill")
                                .font(.caption2).foregroundStyle(Color.orange)
                        }
                        Text(verbatim:note.islandText)
                            .font(.caption2.weight(.semibold))
                            .lineLimit(1)
                            .privacySensitive()
                    }
                    .accessibilityLabel(note.text)
                } else if context.state.sharingActive {
                    VoiceBars(levels:context.state.levels)
                } else if context.state.phase == .ready {
                    Image(systemName:"ellipsis")
                } else {
                    Image(systemName:"pause.fill").font(.caption2).foregroundStyle(.secondary)
                }
            } minimal: {
                if context.state.confirmPrompt != nil {
                    Image(systemName: "hand.raised.fill")
                        .font(.caption2)
                        .foregroundStyle(.orange)
                        .accessibilityLabel("Confirm Skydive action")
                } else if let note = context.state.feedbackNote, note.needsAlert {
                    let symbol = note.kind == .done ? "checkmark.circle.fill"
                        : (note.kind == .help ? "exclamationmark.circle.fill" : "bubble.left.fill")
                    let tint: Color = note.kind == .done ? .green
                        : (note.kind == .help ? .orange : .cyan)
                    Image(systemName:symbol)
                        .font(.caption2)
                        .foregroundStyle(tint)
                        .accessibilityLabel(note.text)
                } else {
                    Badge(size:22,turns:context.state.turns)
                }
            }
        }
    }
}

private struct VoiceBars: View {
    let levels: [Int]
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    var body: some View {
        HStack(spacing:2) {
            ForEach(levels.indices,id:\.self) { i in
                let taper = 1 - CGFloat(abs(i-2))*0.16
                Capsule()
                    .fill(LinearGradient(colors:[Color(red:0.72,green:0.98,blue:1),.cyan,.blue],
                                         startPoint:.top,endPoint:.bottom))
                    .frame(width:3,height:3+CGFloat(levels[i])*2*taper)
            }
        }
        .frame(width:27,height:20)
        .animation(reduceMotion ? nil : .easeOut(duration:0.12),value:levels)
        .accessibilityElement(children:.ignore)
        .accessibilityLabel("Microphone level")
        .accessibilityValue("\(levels.max() ?? 0) of 8")
    }
}
