import Foundation
import Security

struct GlideError: LocalizedError {
    let message: String
    init(_ message: String) { self.message = message }
    var errorDescription: String? { message }
}

struct AntigravityMemoryItem: Codable, Hashable, Identifiable, Sendable {
    let key: String
    let value: String
    let category: String
    let source: String
    let updated_at: Double

    var id: String { key }
}

struct AntigravityModelOption: Codable, Hashable, Identifiable, Sendable {
    let id: String
    let label: String

    static let defaults: [AntigravityModelOption] = [
        AntigravityModelOption(id: "cascade-neon", label: "Adaptive Neon Cascade (Neon + Hydrogen)"),
        AntigravityModelOption(id: "gemini-4-hydrogen-high", label: "Gemini 4 Hydrogen (High · Default)"),
        AntigravityModelOption(id: "cascade", label: "Adaptive Hydrogen Cascade (High + Low)"),
        AntigravityModelOption(id: "gemini-4-neon-low", label: "Gemini 4 Neon (Low · Fast Flagship)"),
        AntigravityModelOption(id: "gemini-4-neon-medium", label: "Gemini 4 Neon (Medium)"),
        AntigravityModelOption(id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)"),
        AntigravityModelOption(id: "gemini-4-neon-xhigh", label: "Gemini 4 Neon (XHigh)"),
        AntigravityModelOption(id: "gemini-4-hydrogen-medium", label: "Gemini 4 Hydrogen (Medium)"),
        AntigravityModelOption(id: "gemini-4-hydrogen-low", label: "Gemini 4 Hydrogen (Low)"),
        AntigravityModelOption(id: "gemini-helium-low", label: "Gemini Helium (Low)"),
        AntigravityModelOption(id: "gemini-helium-high", label: "Gemini Helium (High)"),
        AntigravityModelOption(id: "gemini-4-carbon-low", label: "Gemini 4 Carbon (Low)"),
        AntigravityModelOption(id: "gemini-4-carbon-medium", label: "Gemini 4 Carbon (Medium)"),
        AntigravityModelOption(id: "gemini-pro-orchestrator-neon", label: "Orchestrator (Neon)"),
        AntigravityModelOption(id: "gemini-pro-orchestrator", label: "Orchestrator (Carbon)"),
    ]
}

struct AntigravityServerSession: Codable, Equatable, Sendable {
    var serverURL: String
    var token: String
    var model: String
}

struct SessionVault {
    private var query: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: (Bundle.main.bundleIdentifier ?? "Skydive") + ".antigravity",
            kSecAttrAccount as String: "bridge-session",
        ]
    }

    func read() -> AntigravityServerSession? {
        var q = query
        q[kSecReturnData as String] = true
        var item: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &item) == errSecSuccess,
              let data = item as? Data else { return nil }
        return try? JSONDecoder().decode(AntigravityServerSession.self, from: data)
    }

    func write(_ session: AntigravityServerSession) throws {
        let attributes: [String: Any] = [
            kSecValueData as String: try JSONEncoder().encode(session),
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        ]
        var status = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if status == errSecItemNotFound {
            status = SecItemAdd(query.merging(attributes) { _, v in v } as CFDictionary, nil)
        }
        guard status == errSecSuccess else {
            throw GlideError("Unlock your iPhone to save the Antigravity server credentials.")
        }
    }

    func clear() throws {
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw GlideError("Couldn’t remove the saved server credentials. Unlock your iPhone and try again.")
        }
    }
}

@MainActor @Observable final class GlideAccount {
    static let defaultModel = "gemini-4-hydrogen-high"
    private static let migratedHydrogenHighKey = "skydive.defaultModel.hydrogenHigh.v1"

    private let http = URLSession(configuration: .ephemeral)
    private let vault = SessionVault()
    private var session: AntigravityServerSession?

    init() {
        var loaded = vault.read()
        if !UserDefaults.standard.bool(forKey: Self.migratedHydrogenHighKey) {
            UserDefaults.standard.set(true, forKey: Self.migratedHydrogenHighKey)
            if var current = loaded, current.model == "gemini-helium-low" {
                current.model = Self.defaultModel
                try? vault.write(current)
                loaded = current
            }
        }
        self.session = loaded
    }

    private(set) var busy = false
    private(set) var availableModels: [AntigravityModelOption] = AntigravityModelOption.defaults
    private(set) var serverSignedIn = true

    var signedIn: Bool { session != nil }
    var serverURL: String { session?.serverURL ?? "" }
    var model: String { session?.model ?? Self.defaultModel }

    func restoreIfNeeded() {
        if session == nil && !busy {
            session = vault.read()
        }
    }

    static func normalizeBaseURL(_ raw: String) throws -> URL {
        var trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw GlideError("Enter your Mac’s Antigravity server URL (for example http://192.168.1.10:8765).")
        }
        if !trimmed.contains("://") {
            trimmed = "http://" + trimmed
        }
        while trimmed.hasSuffix("/") {
            trimmed.removeLast()
        }
        guard let url = URL(string: trimmed),
              let scheme = url.scheme?.lowercased(),
              ["http", "https"].contains(scheme),
              let host = url.host, !host.isEmpty else {
            throw GlideError("Invalid server URL. Use http://<mac-ip>:8765 or https://<tunnel-host>.")
        }
        return url
    }

    func connect(serverURL rawURL: String, token rawToken: String, model selectedModel: String = defaultModel) async throws {
        guard !busy else { return }
        let baseURL = try Self.normalizeBaseURL(rawURL)
        let token = rawToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard token.count >= 16 else {
            throw GlideError("Enter the Bearer Token printed by your Antigravity bridge server.")
        }
        let chosenModel = selectedModel.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? Self.defaultModel : selectedModel.trimmingCharacters(in: .whitespacesAndNewlines)

        busy = true
        defer { busy = false }

        var request = URLRequest(url: baseURL.appending(path: "v1/status"), timeoutInterval: 10)
        request.httpMethod = "GET"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await http.data(for: request)
        } catch {
            throw GlideError("Couldn’t reach \(baseURL.absoluteString). Ensure the server is running on your Mac and both devices can reach each other.")
        }
        try Task.checkCancellation()

        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        if status == 401 || status == 403 {
            throw GlideError("Bearer Token rejected (HTTP \(status)). Check the token printed by start-antigravity-server.sh.")
        }
        guard status == 200,
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              json["ok"] as? Bool == true else {
            throw GlideError("Antigravity bridge server returned HTTP \(status).")
        }

        if json["agy_found"] as? Bool == false {
            throw GlideError("The bridge server could not find `agy` on your Mac. Install Antigravity CLI first.")
        }
        if json["signed_in"] as? Bool == false {
            throw GlideError("Antigravity CLI is signed out on your Mac. Run `~/.gemini/bin/agy login` on the server.")
        }
        serverSignedIn = true

        if let rawModels = json["models"] as? [[String: Any]] {
            let parsed = rawModels.compactMap { item -> AntigravityModelOption? in
                guard let id = item["id"] as? String, !id.isEmpty,
                      let label = item["label"] as? String, !label.isEmpty else { return nil }
                return AntigravityModelOption(id: id, label: label)
            }
            if !parsed.isEmpty {
                availableModels = parsed
            }
        }

        let resolvedModel = (json["default_model"] as? String).flatMap { def in
            chosenModel.isEmpty ? def : chosenModel
        } ?? chosenModel

        let saved = AntigravityServerSession(
            serverURL: baseURL.absoluteString,
            token: token,
            model: resolvedModel
        )
        try vault.write(saved)
        session = saved
    }

    func updateModel(_ newModel: String) throws {
        guard var current = session else { return }
        let trimmed = newModel.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        current.model = trimmed
        try vault.write(current)
        session = current
    }

    func logout() throws {
        try vault.clear()
        session = nil
    }

    func usage() async -> AccountUsage? {
        // Antigravity subscription quota is managed directly via `agy` (`/usage`).
        nil
    }

    nonisolated static func makeWebSocketRequest(from current: AntigravityServerSession) throws -> URLRequest {
        guard var components = URLComponents(string: current.serverURL) else {
            throw GlideError("Saved server URL is invalid.")
        }
        components.scheme = (components.scheme?.lowercased() == "https") ? "wss" : "ws"
        let basePath = components.path.hasSuffix("/") ? String(components.path.dropLast()) : components.path
        components.path = basePath + "/v1/live"
        guard let wsURL = components.url else {
            throw GlideError("Could not build WebSocket URL for Antigravity server.")
        }
        var request = URLRequest(url: wsURL, timeoutInterval: 20)
        request.setValue("Bearer " + current.token, forHTTPHeaderField: "Authorization")
        return request
    }

    func liveWebSocketRequest() throws -> (request: URLRequest, model: String) {
        restoreIfNeeded()
        guard let current = session else {
            throw GlideError("Connect your Antigravity bridge server first.")
        }
        return (try Self.makeWebSocketRequest(from: current), current.model)
    }

    func currentCredentials() throws -> AntigravityServerSession {
        restoreIfNeeded()
        guard let current = session else {
            throw GlideError("Connect your Antigravity bridge server first.")
        }
        return current
    }

    func fetchMemories() async throws -> [AntigravityMemoryItem] {
        let creds = try currentCredentials()
        let baseURL = try Self.normalizeBaseURL(creds.serverURL)
        var req = URLRequest(url: baseURL.appending(path: "v1/memory"), timeoutInterval: 10)
        req.httpMethod = "GET"
        req.setValue("Bearer " + creds.token, forHTTPHeaderField: "Authorization")
        let (data, resp) = try await http.data(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode == 200 else {
            throw GlideError("Couldn’t load saved memories from Antigravity server.")
        }
        struct MemoryListResponse: Decodable {
            let ok: Bool
            let entries: [AntigravityMemoryItem]
        }
        return (try? JSONDecoder().decode(MemoryListResponse.self, from: data).entries) ?? []
    }

    func saveMemory(key: String, value: String) async throws {
        let creds = try currentCredentials()
        let baseURL = try Self.normalizeBaseURL(creds.serverURL)
        var req = URLRequest(url: baseURL.appending(path: "v1/memory"), timeoutInterval: 10)
        req.httpMethod = "POST"
        req.setValue("Bearer " + creds.token, forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: ["key": key, "value": value])
        let (_, resp) = try await http.data(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode == 200 else {
            throw GlideError("Couldn’t save memory item.")
        }
    }

    func deleteMemory(key: String? = nil, clearAll: Bool = false) async throws {
        let creds = try currentCredentials()
        let baseURL = try Self.normalizeBaseURL(creds.serverURL)
        var req = URLRequest(url: baseURL.appending(path: "v1/memory"), timeoutInterval: 10)
        req.httpMethod = "DELETE"
        req.setValue("Bearer " + creds.token, forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let body: [String: Any] = clearAll ? ["clear_all": true] : ["key": key ?? ""]
        req.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (_, resp) = try await http.data(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode == 200 else {
            throw GlideError("Couldn’t delete memory item.")
        }
    }
}
