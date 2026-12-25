import SwiftUI
import UIKit

// Only explicit text replies belong here. Never save progress, input or diagnostics.
@MainActor @Observable final class ReplyInbox {
    static let shared = ReplyInbox()
    var path: [UUID] = []
    var presented = false
    private(set) var items: [SavedReply] = []
    private(set) var storageError = false
    private let file = URL.applicationSupportDirectory.appending(path:"Replies/history.json")
    private let storage = ReplyStorage()
    private var loaded = false
    private var saveTicket: UInt64 = 0

    init() { load() }

    func load() {
        guard !loaded else { return }
        do {
            items = try storage.load(from:file)
            loaded = true
            storageError = false
        } catch CocoaError.fileReadNoSuchFile { loaded = true }
        catch { storageError = true }
    }

    private func save(_ snapshot: [SavedReply]) {
        guard loaded else { return }
        saveTicket &+= 1
        let ticket = saveTicket
        storage.saveAsync(snapshot,to:file) { [weak self] ok in
            Task { @MainActor [weak self] in
                guard let self, self.saveTicket == ticket else { return }
                self.storageError = !ok
            }
        }
    }

    func open(_ id: UUID? = nil) {
        load()
        path = id.map { [$0] } ?? []
        presented = true
    }

    func receive(_ entry: SavedReply) {
        load()
        ReplyPipeline.receive(entry,into:&items,persist:{ save($0) })
    }

    func remove(_ offsets: IndexSet) {
        items.remove(atOffsets:offsets)
        save(items)
    }

    func clear() {
        items = []
        path = []
        saveTicket &+= 1
        do {
            try storage.clearSync(file:file)
        } catch { storageError = true; return }
        loaded = true
        storageError = false
    }

}

struct ReplyHistory: View {
    let live: GlideLive
    @Bindable var inbox: ReplyInbox
    @State private var confirmClear = false
    var body: some View {
        NavigationStack(path:$inbox.path) {
            List {
                if inbox.storageError { Text("Couldn’t access saved replies. Unlock this iPhone and try again.") }
                ForEach(inbox.items) { item in
                    NavigationLink(value:item.id) {
                        VStack(alignment:.leading,spacing:6) {
                            Text(item.date,format:.dateTime.month().day().hour().minute())
                                .font(.caption).foregroundStyle(.secondary)
                            Text(verbatim:item.note.preview.text).lineLimit(3).privacySensitive()
                        }.padding(.vertical,5)
                    }
                }.onDelete(perform:inbox.remove)
                if !inbox.items.isEmpty {
                    Section {} footer: { Text("The latest 30 replies stay on this iPhone until you delete them or sign out.") }
                }
            }
            .overlay {
                if inbox.items.isEmpty && !inbox.storageError {
                    ContentUnavailableView("No replies yet",systemImage:"bubble.left.and.text.bubble.right",
                        description:Text("Ask Skydive a question during a session. Your answers will appear here."))
                }
            }
            .navigationTitle("Replies")
            .toolbar {
                if !inbox.items.isEmpty {
                    ToolbarItem(placement:.topBarLeading) {
                        Button("Delete all",systemImage:"trash",role:.destructive) { confirmClear = true }
                    }
                }
            }
            .confirmationDialog("Delete all replies?",isPresented:$confirmClear,titleVisibility:.visible) {
                Button("Delete all replies",role:.destructive) { inbox.clear() }
            }
            .navigationDestination(for:UUID.self) { id in
                if let item = inbox.items.first(where:{ $0.id == id }) {
                    ScrollView {
                        VStack(alignment:.leading,spacing:18) {
                            Text(item.date,format:.dateTime.month().day().hour().minute()).font(.subheadline).foregroundStyle(.secondary)
                            Text(verbatim:item.note.text).textSelection(.enabled).privacySensitive().lineSpacing(4)
                            HStack(spacing:18) {
                                Button("Copy",systemImage:"doc.on.doc") {
                                    UIPasteboard.general.setItems([["public.utf8-plain-text":item.note.text]],options:[.localOnly:true])
                                }
                                ShareLink(item:item.note.text)
                            }.buttonStyle(.bordered)
                        }.frame(maxWidth:.infinity,alignment:.leading).padding(22)
                    }.navigationTitle("Reply").navigationBarTitleDisplayMode(.inline)
                } else {
                    ContentUnavailableView("Reply unavailable",systemImage:"bubble.left")
                }
            }
        }
        .safeAreaInset(edge:.bottom) {
            HStack {
                if live.active {
                    if live.streaming { Button("Pause sharing") { live.pause() } }
                    Button("Stop session",role:.destructive) { live.stop() }
                }
                Spacer()
                Button("Done") { inbox.presented = false }.bold()
            }.padding().background(.bar)
        }
    }
}

struct ReplyPreferences: View {
    @AppStorage("replies.private") private var hide = true
    var body: some View {
        Section {
            Toggle("Hide reply previews",isOn:$hide)
        } footer: {
            Text("Skydive requests an expanded Dynamic Island for replies. Hide previews to keep the text in Skydive. You can always read answers in your inbox.")
        }
    }
}
