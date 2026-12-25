<div align="center">
  <img src="Docs/Brand/skydive.webp" width="100%" alt="Skydive for iOS — Control your iPhone by voice with Antigravity">
  <br><br>
  <strong>iOS 27</strong> &nbsp; · &nbsp; Swift 6 &nbsp; · &nbsp; SwiftUI &nbsp; · &nbsp; Metal &nbsp; · &nbsp; Antigravity (`agy acp`)
  <br><br>
  <a href="#quick-start-mac--iphone">Quick start</a> &nbsp; · &nbsp;
  <a href="#security--prompt-injection-hardening">Security hardening</a> &nbsp; · &nbsp;
  <a href="#build-for-iphone">Build for iPhone</a> &nbsp; · &nbsp;
  <a href="#inside-the-app">Architecture</a>
</div>

<br>

> **“Open Clock and set a timer for 5 minutes.”**<br>
> **“Open Spotify and go to Your Library.”**

**Skydive (Antigravity Edition)** lets you control your iPhone across apps by voice or text using your **Google Antigravity subscription**—with **zero OpenAI dependency, zero WebRTC SDK, and zero per-token API fees**.

- **On-device iOS Speech (`SFSpeechRecognizer` + `AVSpeechSynthesizer`):** Your voice is transcribed locally on your iPhone (raw microphone audio never leaves the device), and replies appear in the Dynamic Island and can be spoken aloud on-device.
- **Mac / Linux Antigravity Bridge (`server/`):** A zero-dependency Python 3 server wraps your signed-in Antigravity CLI (`agy acp`, defaulting to **`gemini-helium-low`**, with support for `hydrogen`, `carbon`, `neon`, and `orchestrator`) over an authenticated WebSocket/HTTP channel.

---

## Quick start (Mac + iPhone)

### 1. Start the Antigravity Bridge Server on your Mac (or Linux host)

Make sure you have installed the Antigravity CLI and signed in (`~/.gemini/bin/agy login`):

```sh
./Scripts/start-antigravity-server.sh
```

On startup, the server prints:
- Your Mac’s local Server URL (e.g., `http://192.168.1.10:8765`)
- A generated 256-bit **Bearer Token** (persisted with `0600` permissions in `~/.skydive-agy/token`)
- Your `agy` sign-in status and active default model (`gemini-helium-low`)

Optional flags:
```sh
./Scripts/start-antigravity-server.sh --port 8765 --model gemini-helium-low
```

> [!TIP]
> **Using Skydive away from home Wi-Fi:** Because Skydive uses the iPhone’s personal VPN slot (`LocalDevVPN`) for on-device screen/touch loopback, expose your Mac/Linux bridge server over an HTTPS/WSS tunnel (such as Cloudflare Tunnel or Tailscale Funnel) and enter its `https://...` URL in Skydive. Bearer token authentication protects the endpoint.

### 2. Connect from Skydive on your iPhone

| Step | Action |
|:--:|:--|
| **01** | **Connect Antigravity Server.** Enter the Server URL and Bearer Token printed on your Mac, and choose your model (`Gemini Helium` by default). Saved in the iPhone Keychain (`WhenUnlockedThisDeviceOnly`). |
| **02** | **Set up phone control.** Keep Wi-Fi on and your phone upright. Allow Local Network access and the local VPN, and complete one-time Developer Mode self-pairing if prompted. |
| **03** | **Start session.** Allow Microphone and Speech Recognition. Speak a command (or enable **Push-to-talk only** in Settings, or type in the request bar) and switch apps. |
| **04** | **Approve or cancel sensitive actions.** Risky taps, shortcuts, or text inputs pause automatically and prompt for confirmation in Skydive. Tap **Stop session** when done—the local VPN disconnects automatically. |

---

## Security & Prompt-Injection Hardening

This fork adds defense-in-depth protections against indirect visual/audio prompt injection and local privilege exposure:

1. **Authenticated Bridge + Locked-Down Zero-Tool `agy acp` Planner:**
   - Constant-time `Authorization: Bearer <token>` verification (`hmac.compare_digest`) on `/v1/status`, `/v1/agent/step`, and `/v1/live`.
   - `agy acp` runs in an isolated `0700` workdir with `--include-default-customizations=false`, `tools: []`, `excludeDefaultComponents: true`, `commandExecutionPolicy: "off"`, a `PreToolUse` `*` deny-all hook, and fail-closed termination if any tool call or permission request occurs.
2. **Three-Layer Risky-Action & Icon-Only Safety Gate (Low Latency):**
   - **Pre-warmed `agy acp` session pool + 540px JPEG pipeline:** Pre-opens ready `session/new` + `session/set_model` slots ahead of user speech and retires used sessions asynchronously off the critical path, cutting 3 IPC round-trips and ~50% of vision payload bytes per step.
   - **Isolated `240×140` Crop Safety Judge (`image_crop.py` + `acp_bridge.py`):** In ~2 ms via macOS CoreGraphics/ImageIO, crops only the target button under a red reticle (physically stripping surrounding webpage/notification prompt-injection text) and verifies unlabeled/icon-only controls, top/bottom bar icons, right-edge Send buttons, and non-goal typing on a pre-warmed `gemini-helium-low` session—with **0 ms extra LLM delay** on normal scrolling, labeled navigation, and goal-verbatim typing.
   - **Deterministic Off-Goal App-Pivot & Keyword Gate (`acp_bridge.py`):** Catches unexpected mid-task `Home` presses or unrequested app launches in `< 0.1 ms`, alongside financial/auth/destructive labels, URL schemes, and Apple Shortcuts (`f4`).
   - **On-Device Vision OCR + Sub-ms Icon Pixel Gate (`ClientSafetyGate.swift`):** Before injecting any HID tap on the iPhone, inspects target pixels for icon-only red destructive badges and blue/green Send circles (`< 1 ms`) plus local Apple `Vision` OCR (`~10 ms`), pausing for **Approve / Cancel** in Skydive.
3. **Sanitized Prompt History (No Self-Injection):**
   - Step history records only strictly typed action enums, pixel coordinates, and string lengths—never interpolating untrusted screen or model text back into system instructions.
4. **Push-to-Talk Default & Anti-Ambient-Audio Gating:**
   - **Push-to-talk only** defaults to **on** (blocking idle ambient speech or media playback from starting turns unprompted, with instant 0 ms send on tap), while optional hands-free mode uses fast 850 ms endpointing, `.duckOthers`, and automatic mic gating during task execution and TTS playback.
5. **Automatic Local VPN Teardown & Lock-Screen Privacy Defaults:**
   - Stopping a session automatically disconnects `LocalDevVPN` (configurable in Settings, default **on**) so your primary privacy/corporate VPN is not left disabled.
   - **Hide reply previews** (`replies.private`) defaults to **on** so Lock Screen notifications redact AI reply text until opened.

---

## Build for iPhone

Use a **physical iPhone running iOS 27** with Developer Mode enabled, and **Xcode 27** on macOS (`python3`, `git`, `rustup`, `cargo`, `rg`, `xcodegen`).

```sh
git clone https://github.com/nikhilch98/skydive-ios.git
cd skydive-ios
cp Config/Local.xcconfig.example Config/Local.xcconfig
```

Set your unique bundle ID and Apple development team ID in `Config/Local.xcconfig`:

```xcconfig
PROBE_BUNDLE_ID = com.example.skydive
PROBE_TEAM = YOUR_TEAM_ID
```

Build the native Rust transport, generate `CellUseDemo.xcodeproj`, verify compilation, and open in Xcode:

```sh
bash Scripts/build-macos.sh
open CellUseDemo.xcodeproj
```

Run the Python bridge server tests:

```sh
python3 -m unittest discover -s server/tests -v
```

---

## Inside the app

| Layer | What it does |
|---|---|
| [Mac Bridge Server](server/skydive_agy_server.py) · [ACP Planner](server/acp_bridge.py) | Authenticates the iPhone over HTTP/WebSocket and plans atomic UI steps via locked-down `agy acp` (`gemini-helium-low` default). |
| [SwiftUI Home & Settings](Examples/CellUseDemo/GlideHome.swift) · [Metal](Examples/CellUseDemo/SkydiveGlass.swift) | Manages Antigravity server setup, model selection, push-to-talk / text commands, and confirmation prompts. |
| [Live WebSocket Controller](Examples/CellUseDemo/GlideLive.swift) | Sends settled JPEG screenshots during active turns, executes commands, and enforces confirmation pauses. |
| [On-Device Speech & TTS](Examples/CellUseDemo/SkydiveSpeech.swift) | Transcribes spoken goals locally with `SFSpeechRecognizer`, drives Dynamic Island voice bars, and speaks replies via `AVSpeechSynthesizer`. |
| [Client Safety Gate](Examples/CellUseDemo/ClientSafetyGate.swift) | Runs on-device `Vision` OCR beneath tap targets and inspects typed strings before HID injection. |
| [Frame Processing](Examples/CellUseDemo/SkydiveRenderer.swift) · [Touch Delivery](Examples/CellUseDemo/GlideCommands.swift) | Detects post-scroll settle and delivers validated touches via Developer Mode loopback. |

## Credits

Forked from [JuanQuenga/skydive-ios](https://github.com/JuanQuenga/skydive-ios), built on [cell-use](https://github.com/Raynan00/cell-use/tree/61871a1df2ffe9850c13b599318b6c4e4292daee), [DeviceHub](https://github.com/JaviSoto/device-hub-ios), and [idevice](https://github.com/jkcoxson/idevice). See [LICENSE](LICENSE), [NOTICE](NOTICE), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
