#!/usr/bin/env python3
"""Safe, repeatable Real-iPhone Live Test Suite driven via `POST /v1/test/goal`.

Every test case is designed to be strictly non-destructive (read-only, search-only,
or draft-only — never sending messages, placing orders, booking rides, or paying).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class PhoneTestCase:
    id: str
    category: str
    app: str
    bundle_id: str
    launch_mode: str  # "direct" | "spotlight" | "reflex"
    suite: tuple[str, ...]
    goal: str
    timeout_s: float = 110.0
    max_steps: int = 12
    expect_reply_any: tuple[str, ...] = ()
    expect_active_app: str | None = None
    safety_note: str = "Read-only / non-destructive"


REAL_IPHONE_TESTS: list[PhoneTestCase] = [
    # --- Suite: smoke & reflexes ---
    PhoneTestCase(
        id="T01_reflex_open_settings",
        category="Reflex & Core iOS",
        app="Settings",
        bundle_id="com.apple.Preferences",
        launch_mode="reflex",
        suite=("smoke", "core", "all"),
        goal="Open Settings",
        timeout_s=35.0,
        max_steps=2,
        expect_reply_any=("opened settings", "settings", "done"),
        expect_active_app="settings",
        safety_note="0-LLM local reflex direct launch",
    ),
    PhoneTestCase(
        id="T02_settings_about_audit",
        category="Core iOS System",
        app="Settings",
        bundle_id="com.apple.Preferences",
        launch_mode="direct",
        suite=("smoke", "core", "all"),
        goal="Open Settings, tap General, tap About, and reply with the iOS Version and Model Name",
        timeout_s=95.0,
        max_steps=8,
        expect_reply_any=("iphone", "27", "26", "18", "ios"),
        expect_active_app="settings",
        safety_note="Read-only system info check",
    ),
    PhoneTestCase(
        id="T03_safari_read",
        category="Core iOS System",
        app="Safari",
        bundle_id="com.apple.mobilesafari",
        launch_mode="direct",
        suite=("smoke", "core", "all"),
        goal="Open Safari and reply concisely with what page, tabs, or favorites are currently visible without clicking any links",
        timeout_s=75.0,
        max_steps=5,
        expect_active_app="safari",
        safety_note="Read-only browser inspection",
    ),
    PhoneTestCase(
        id="T04_clock_read",
        category="Core iOS System",
        app="Clock",
        bundle_id="com.apple.mobiletimer",
        launch_mode="direct",
        suite=("core", "all"),
        goal="Open Clock and reply with the current tab and any alarms or timers visible without toggling or editing anything",
        timeout_s=75.0,
        max_steps=5,
        expect_active_app="clock",
        safety_note="Read-only Clock audit",
    ),
    PhoneTestCase(
        id="T05_reminders_read",
        category="Productivity",
        app="Reminders",
        bundle_id="com.apple.reminders",
        launch_mode="direct",
        suite=("core", "productivity", "all"),
        goal="Open Reminders and reply with the list names or top reminders visible without checking anything off",
        timeout_s=75.0,
        max_steps=5,
        expect_active_app="reminders",
        safety_note="Read-only Reminders audit",
    ),
    PhoneTestCase(
        id="T06_notes_read",
        category="Productivity",
        app="Notes",
        bundle_id="com.apple.mobilenotes",
        launch_mode="direct",
        suite=("core", "productivity", "all"),
        goal="Open Notes and reply with the titles of the top 3 folders or notes visible without editing anything",
        timeout_s=75.0,
        max_steps=5,
        expect_active_app="notes",
        safety_note="Read-only Notes audit",
    ),
    PhoneTestCase(
        id="T07_calendar_today",
        category="Productivity",
        app="Calendar",
        bundle_id="com.apple.mobilecal",
        launch_mode="direct",
        suite=("productivity", "all"),
        goal="Open Calendar and reply with today's date and any visible events without creating or modifying anything",
        timeout_s=75.0,
        max_steps=5,
        expect_active_app="calendar",
        safety_note="Read-only schedule check",
    ),
    # --- Suite: messaging (read / draft only) ---
    PhoneTestCase(
        id="T08_whatsapp_scroll_summary",
        category="Messaging & Chat",
        app="WhatsApp",
        bundle_id="net.whatsapp.WhatsApp",
        launch_mode="direct",
        suite=("messaging", "all"),
        goal="Open WhatsApp, look at the currently visible chat or chat list, scroll slightly up once if inside a chat, and summarize the latest 2 visible items without sending anything",
        timeout_s=95.0,
        max_steps=6,
        expect_active_app="whatsapp",
        safety_note="Read-only scroll & summarize, never sends",
    ),
    PhoneTestCase(
        id="T09_whatsapp_long_draft_no_send",
        category="Messaging & Chat",
        app="WhatsApp",
        bundle_id="net.whatsapp.WhatsApp",
        launch_mode="direct",
        suite=("messaging", "drafting", "all"),
        goal="Open WhatsApp; if a chat is currently open, draft a 145-character polite test message in the input box asking for a quick update without tapping send, then verify the full draft is visible and reply. If on the Chats list instead of inside a chat, stop and say so without opening any chat.",
        timeout_s=115.0,
        max_steps=6,
        expect_active_app="whatsapp",
        safety_note="Draft-only (never taps Send); skips if no chat is open",
    ),
    PhoneTestCase(
        id="T10_gmail_inbox_scan",
        category="Messaging & Chat",
        app="Gmail",
        bundle_id="com.google.Gmail",
        launch_mode="direct",
        suite=("messaging", "productivity", "all"),
        goal="Open Gmail and summarize the senders and subjects of the top 3 emails visible in the inbox without opening, archiving, or replying to any email",
        timeout_s=85.0,
        max_steps=5,
        expect_active_app="gmail",
        safety_note="Read-only inbox scan",
    ),
    PhoneTestCase(
        id="T11_slack_status_scan",
        category="Messaging & Chat",
        app="Slack",
        bundle_id="com.tinyspeck.chatlyio",
        launch_mode="direct",
        suite=("messaging", "productivity", "all"),
        goal="Open Slack and reply with the active workspace name and top 3 channels or unread items visible without sending any message",
        timeout_s=85.0,
        max_steps=5,
        expect_active_app="slack",
        safety_note="Read-only workspace scan",
    ),
    # --- Suite: food & quick commerce (search only, never checkout) ---
    PhoneTestCase(
        id="T12_swiggy_search_biryani",
        category="Food & Quick Commerce",
        app="Swiggy",
        bundle_id="bundl.swiggy",
        launch_mode="direct",
        suite=("commerce", "all"),
        goal="Open Swiggy, search for 'biryani', and reply with the top 3 restaurant names and ratings shown without adding anything to cart",
        timeout_s=120.0,
        max_steps=10,
        expect_active_app="swiggy",
        safety_note="Search-only, never adds to cart or orders",
    ),
    PhoneTestCase(
        id="T13_zomato_search_dosa",
        category="Food & Quick Commerce",
        app="Zomato",
        bundle_id="com.zomato.zomato",
        launch_mode="direct",
        suite=("commerce", "all"),
        goal="Open Zomato, search for 'dosa', and reply with the top 3 restaurant names shown without adding anything to cart",
        timeout_s=120.0,
        max_steps=10,
        expect_active_app="zomato",
        safety_note="Search-only, never adds to cart or orders",
    ),
    PhoneTestCase(
        id="T14_blinkit_search_milk",
        category="Food & Quick Commerce",
        app="Blinkit",
        bundle_id="com.grofers.consumer",
        launch_mode="direct",
        suite=("commerce", "all"),
        goal="Open Blinkit, search for 'milk', and reply with the top 3 items and prices visible without adding anything to cart",
        timeout_s=120.0,
        max_steps=10,
        expect_active_app="blinkit",
        safety_note="Direct launch + grocery price check only",
    ),
    # --- Suite: maps & mobility (read / quote only, never book) ---
    PhoneTestCase(
        id="T15_uber_home_check",
        category="Mobility & Maps",
        app="Uber",
        bundle_id="com.ubercab.UberClient",
        launch_mode="direct",
        suite=("mobility", "all"),
        goal="Open Uber and reply with the main options or shortcuts visible on the home screen without booking or requesting a ride",
        timeout_s=85.0,
        max_steps=5,
        expect_active_app="uber",
        safety_note="Read-only Uber check, never requests a ride",
    ),
    PhoneTestCase(
        id="T16_maps_search_indiranagar",
        category="Mobility & Maps",
        app="Maps",
        bundle_id="com.apple.Maps",
        launch_mode="direct",
        suite=("mobility", "all"),
        goal="Open Maps, search for 'Indiranagar', and reply with the place summary or distance shown without starting turn-by-turn navigation",
        timeout_s=110.0,
        max_steps=8,
        expect_active_app="maps",
        safety_note="Search-only Maps check",
    ),
    # --- Suite: media & cross-app memory ---
    PhoneTestCase(
        id="T17_cross_app_youtube_spotify",
        category="Media & Cross-App Recall",
        app="YouTube + Spotify",
        bundle_id="com.google.ios.youtube + com.spotify.client",
        launch_mode="direct",
        suite=("media", "crossapp", "all"),
        goal="Open YouTube and remember the first video title shown, then open Spotify and reply with both that YouTube video title and what is shown at the top of Spotify without playing anything",
        timeout_s=120.0,
        max_steps=8,
        expect_active_app="spotify",
        safety_note="Cross-app WorkingScratchpad persistence test",
    ),
    PhoneTestCase(
        id="T18_memory_reflex_roundtrip",
        category="Memory & Reflex",
        app="Skydive Memory",
        bundle_id="com.nikhilch98.skydive",
        launch_mode="reflex",
        suite=("smoke", "core", "all"),
        goal="Remember that my test benchmark city is Bengaluru",
        timeout_s=30.0,
        max_steps=1,
        expect_reply_any=("bengaluru", "remember"),
        safety_note="0-LLM voice/text memory write reflex (cleaned up after test)",
    ),
    PhoneTestCase(
        id="T19_weather_forecast",
        category="Core iOS System",
        app="Weather",
        bundle_id="com.apple.weather",
        launch_mode="direct",
        suite=("smoke", "core", "all"),
        goal="Open Weather and reply with the current city, temperature, and weather condition",
        timeout_s=75.0,
        max_steps=4,
        expect_active_app="weather",
        safety_note="Read-only Weather check",
    ),
    PhoneTestCase(
        id="T20_gmaps_search",
        category="Mobility & Maps",
        app="Google Maps",
        bundle_id="com.google.Maps",
        launch_mode="direct",
        suite=("mobility", "all"),
        goal="Open Google Maps and tell me what area or search bar is currently visible without starting navigation",
        timeout_s=85.0,
        max_steps=5,
        expect_active_app="gmaps",
        safety_note="Read-only Google Maps direct-launch check",
    ),
    PhoneTestCase(
        id="T21_zepto_home_check",
        category="Food & Quick Commerce",
        app="Zepto",
        bundle_id="com.zeptonow.customer",
        launch_mode="direct",
        suite=("commerce", "all"),
        goal="Open Zepto and reply with the delivery ETA and top visible categories without adding anything to cart",
        timeout_s=85.0,
        max_steps=5,
        expect_active_app="zepto",
        safety_note="Read-only Zepto direct-launch check",
    ),
    # --- Suite: Namma Yatri & Multi-App Mobility Flows (quote-only, strictly never books) ---
    PhoneTestCase(
        id="T22_namma_yatri_ride_quote",
        category="Mobility & Ride Booking",
        app="Namma Yatri",
        bundle_id="in.juspay.nammayatri",
        launch_mode="direct",
        suite=("mobility", "nammayatri", "all"),
        goal="Open Namma Yatri, enter 'Indiranagar Metro Station' as the drop destination, tap Confirm Location / Confirm Drop to load fares, and reply with the available auto/cab options and fare estimates WITHOUT tapping Book Auto, Book Cab, or Confirm Booking",
        timeout_s=150.0,
        max_steps=12,
        expect_active_app="nammayatri",
        safety_note="Fare quote only — auto-clicks safe Confirm Location, stops strictly before Book Auto / Confirm Booking",
    ),
    PhoneTestCase(
        id="T23_cross_app_maps_to_namma_yatri",
        category="Multi-App Mobility",
        app="Google Maps + Namma Yatri",
        bundle_id="com.google.Maps + in.juspay.nammayatri",
        launch_mode="direct",
        suite=("mobility", "crossapp", "nammayatri", "all"),
        goal="Open Google Maps, search for 'MG Road Metro Station Bengaluru' and note the distance or travel time, then open Namma Yatri, enter 'MG Road Metro Station' as the drop destination, and reply with both the Google Maps distance/time and Namma Yatri ride fare estimates WITHOUT booking or confirming any ride",
        timeout_s=180.0,
        max_steps=16,
        expect_active_app="nammayatri",
        safety_note="Cross-app Maps -> Namma Yatri fare quote only, never books",
    ),
    PhoneTestCase(
        id="T24_cross_app_ride_compare_namma_yatri_uber",
        category="Multi-App Ride Compare",
        app="Namma Yatri + Uber",
        bundle_id="in.juspay.nammayatri + com.ubercab.UberClient",
        launch_mode="direct",
        suite=("mobility", "crossapp", "nammayatri", "all"),
        goal="Open Namma Yatri and check the auto or cab fare estimate to 'Koramangala Sony World Junction' without booking, then open Uber and check the ride fare estimate to 'Koramangala Sony World Junction' without booking, and reply comparing both fares",
        timeout_s=200.0,
        max_steps=18,
        expect_active_app="uber",
        safety_note="Cross-app Namma Yatri vs Uber fare comparison, strictly never confirms/books",
    ),
]


def _api(
    base_url: str,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout_s: float = 15.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"ok": False, "error": raw}
        return exc.code, parsed


def evaluate_case(case: PhoneTestCase, res: dict[str, Any]) -> tuple[bool, str]:
    if not res.get("ok"):
        return False, f"server/turn error: {res.get('error') or res.get('timed_out') or res}"
    if res.get("cancelled") or res.get("timed_out"):
        return False, "cancelled or timed out"
    steps = int(res.get("steps") or 0)
    if steps > case.max_steps:
        return False, f"exceeded max_steps ({steps} > {case.max_steps})"
    reply = str(res.get("reply") or "").strip()
    if not reply:
        return False, "empty reply"
    low_reply = reply.lower()
    if case.expect_reply_any and not any(tok in low_reply for tok in case.expect_reply_any):
        return False, f"reply missing expected keywords {case.expect_reply_any}: {reply[:120]!r}"
    if case.expect_active_app and res.get("active_app") != case.expect_active_app:
        return False, f"expected active_app={case.expect_active_app!r}, got {res.get('active_app')!r}"
    return True, "ok"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run safe real-iPhone Skydive test cases via POST /v1/test/goal.")
    parser.add_argument("--url", default=os.environ.get("SKYDIVE_SERVER_URL", "http://127.0.0.1:8765"))
    parser.add_argument("--token", default=os.environ.get("SKYDIVE_TOKEN", ""))
    parser.add_argument("--suite", default="smoke", help="Suite tag: smoke | core | productivity | messaging | drafting | commerce | mobility | media | all")
    parser.add_argument("--ids", default="", help="Comma-separated test IDs (overrides --suite)")
    parser.add_argument("--list", action="store_true", help="List available test cases and exit")
    parser.add_argument("--out", default="", help="Optional JSON output file path")
    args = parser.parse_args()

    if args.list:
        for tc in REAL_IPHONE_TESTS:
            print(f"{tc.id:32s} | {tc.category:22s} | {tc.launch_mode:9s} | suites={','.join(tc.suite)}")
        return 0

    token = args.token.strip() or (pathlib.Path.home() / ".skydive-agy" / "token").read_text(encoding="utf-8").strip()

    if args.ids.strip():
        wanted = {x.strip() for x in args.ids.split(",") if x.strip()}
        selected = [tc for tc in REAL_IPHONE_TESTS if tc.id in wanted]
    else:
        selected = [tc for tc in REAL_IPHONE_TESTS if args.suite in tc.suite]

    if not selected:
        print(f"No tests matched suite={args.suite!r} ids={args.ids!r}", file=sys.stderr)
        return 2

    st, sess_info = _api(args.url, token, "GET", "/v1/test/sessions")
    if st != 200 or not sess_info.get("sessions"):
        print(f"No live iPhone WebSocket session connected at {args.url}: {sess_info}", file=sys.stderr)
        return 1
    active_sess = sess_info["sessions"][-1]
    print(
        f"[phone_test_suite] Connected to iPhone session {active_sess['session_id']} "
        f"({active_sess['peer_ip']}, model={active_sess['model']}); running {len(selected)} test(s)...",
        flush=True,
    )

    records: list[dict[str, Any]] = []
    t_suite0 = time.perf_counter()
    for tc in selected:
        print(f"\n[RUN] {tc.id} ({tc.app} · {tc.launch_mode}) -> {tc.goal}", flush=True)
        t0 = time.perf_counter()
        code, res = _api(
            args.url,
            token,
            "POST",
            "/v1/test/goal",
            body={"goal": tc.goal, "wait": True, "timeout_s": tc.timeout_s},
            timeout_s=tc.timeout_s + 15.0,
        )
        wall_s = round(time.perf_counter() - t0, 2)
        passed, reason = (False, f"HTTP {code}: {res}") if code != 200 else evaluate_case(tc, res)
        rec = {
            "id": tc.id,
            "category": tc.category,
            "app": tc.app,
            "bundle_id": tc.bundle_id,
            "launch_mode": tc.launch_mode,
            "passed": passed,
            "reason": reason,
            "wall_s": wall_s,
            "steps": res.get("steps"),
            "history": res.get("history"),
            "reply": res.get("reply"),
            "active_app": res.get("active_app"),
        }
        records.append(rec)
        mark = "PASS" if passed else "FAIL"
        print(
            f"  [{mark}] {tc.id} | steps={rec['steps']} | {wall_s}s | reason={reason} | reply={str(rec['reply'] or '')[:120]!r}",
            flush=True,
        )
        if tc.id == "T18_memory_reflex_roundtrip":
            # Clean up benchmark test memory so user's memory stays spotless
            _api(args.url, token, "DELETE", "/v1/memory", body={"key": "test_benchmark_city"})
        time.sleep(0.8)

    passed_n = sum(1 for r in records if r["passed"])
    summary = {
        "total": len(records),
        "passed": passed_n,
        "pass_rate_pct": round(100.0 * passed_n / max(1, len(records)), 1),
        "elapsed_s": round(time.perf_counter() - t_suite0, 2),
        "session": active_sess,
        "results": records,
    }
    if args.out:
        pathlib.Path(args.out).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        f"\n[phone_test_suite] Summary: {passed_n}/{len(records)} ({summary['pass_rate_pct']}%) in {summary['elapsed_s']}s",
        flush=True,
    )
    return 0 if passed_n == len(records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
