#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat >"$tmp/check.swift" <<'SWIFT'
import Foundation
@main struct Check {
    @MainActor static func main() async throws {
        let httpURL = try GlideAccount.normalizeBaseURL("192.168.1.42:8765/")
        precondition(httpURL.absoluteString == "http://192.168.1.42:8765")

        let httpsURL = try GlideAccount.normalizeBaseURL("https://agy.example.com/")
        precondition(httpsURL.absoluteString == "https://agy.example.com")

        let wsReq = try GlideAccount.makeWebSocketRequest(
            from: AntigravityServerSession(
                serverURL: "http://192.168.1.42:8765",
                token: "secret_token_1234567890",
                model: "gemini-helium-low"
            )
        )
        precondition(wsReq.url?.absoluteString == "ws://192.168.1.42:8765/v1/live")
        precondition(wsReq.value(forHTTPHeaderField: "Authorization") == "Bearer secret_token_1234567890")

        let wssReq = try GlideAccount.makeWebSocketRequest(
            from: AntigravityServerSession(
                serverURL: "https://agy.example.com",
                token: "secret_token_1234567890",
                model: "gemini-helium-low"
            )
        )
        precondition(wssReq.url?.absoluteString == "wss://agy.example.com/v1/live")
        precondition(GlideAccount.defaultModel == "gemini-4-hydrogen-high")
        print("Antigravity URL normalization, WS/WSS upgrade and Bearer auth header checks passed")
    }
}
SWIFT
swiftc -swift-version 6 Examples/CellUseDemo/{GlideAccount,AccountUsage}.swift "$tmp/check.swift" -o "$tmp/check"
"$tmp/check"
