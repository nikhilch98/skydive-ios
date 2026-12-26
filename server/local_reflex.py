"""Epoch 4 (RSI Rounds R031-R040): Zero-Latency (< 1 ms) Deterministic Local Reflexes & Step-1 App Pre-Execution.

Eliminates 4,500-7,000 ms LLM round-trips on unambiguous single-clause voice commands ("Open Swiggy",
"Open Settings", "Go Home", "Scroll down", "Go back", "Hide keyboard", "Remember that my X is Y")
AND pre-executes Step 1 `open_app(<KnownApp>)` in < 1 ms on compound multi-step commands
("Open Settings, tap General, tap About...") while strictly rejecting negations and meta-questions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from server.acp_bridge import (
    DIRECT_APP_ALIASES,
    DIRECT_LAUNCH_APPS,
    PlannedDecision,
    SanitizedStep,
)

_NEGATION_OR_META_RE = re.compile(
    r"\b("
    r"don'?t|do\s+not|never|avoid|without|stop|why|how\s+do|is\s+\w+\s+open|check\s+if|whether|if\s+you|can\s+you\s+tell\s+why"
    r")\b",
    re.I,
)

_COMPOUND_CONJUNCTION_RE = re.compile(
    r"(?:,|\band\b|\bthen\b|\bafter\s+that\b|\bto\s+(?:check|find|read|tap|open|select|add|create|search|see|verify|get|set|turn)\b)",
    re.I,
)

_PURE_OPEN_APP_RE = re.compile(
    r"^(?:please\s+)?(?:open|launch|start|switch\s+to|go\s+to)\s+(?:the\s+)?([a-zA-Z0-9 ]+?)(?:\s+app)?[.!?]*$",
    re.I,
)

_COMPOUND_LEADING_OPEN_RE = re.compile(
    r"^(?:please\s+)?(?:first\s+)?(?:open|launch|switch\s+to)\s+(?:the\s+)?([a-zA-Z0-9 ]+?)(?:\s+app)?\s*(?:,|\band\b|\bthen\b|\bto\b)\s+(.+)$",
    re.I,
)

_PURE_MEMORY_SAVE_RE = re.compile(
    r"^(?:please\s+)?remember\s+that\s+my\s+([a-zA-Z0-9 _-]{2,30}?)\s+is\s+([a-zA-Z0-9 .,/_:-]{1,90}?)[.!?]*$",
    re.I,
)


@dataclass(frozen=True)
class ReflexMatch:
    decision: PlannedDecision
    complete_after_ack: bool = False
    completion_message: str = ""
    reflex_kind: str = "reflex"


def _resolve_known_app(raw_name: str, *, allow_quick_launch: bool) -> str | None:
    if not allow_quick_launch:
        return None
    norm = re.sub(r"\s+", " ", raw_name.strip().lower())
    slug = DIRECT_APP_ALIASES.get(norm, norm)
    return slug if slug in DIRECT_LAUNCH_APPS else None


def try_local_reflex(
    goal: str,
    *,
    outside_skydive: bool,
    steps_executed: int,
    allow_quick_launch: bool,
) -> ReflexMatch | None:
    """Evaluate < 0.2 ms deterministic local reflex on Step 0 (turn start)."""
    if steps_executed > 0:
        return None
    clean = goal.strip()
    if not clean or len(clean) > 260:
        return None
    if _NEGATION_OR_META_RE.search(clean):
        return None

    low = clean.lower().rstrip(".!? ")

    # 1. Pure single-action navigation reflexes
    if low in ("go home", "go to home screen", "home screen", "press home"):
        cmd = {"type": "computer.press", "key": "home"}
        return ReflexMatch(
            decision=PlannedDecision(
                action="press",
                command=cmd,
                commands=[cmd],
                status="Going Home",
                sanitized_step=SanitizedStep(action="press", key="home"),
            ),
            complete_after_ack=True,
            completion_message="[done] Returned to Home Screen.",
            reflex_kind="home",
        )

    if outside_skydive and low in ("scroll down", "page down"):
        cmd = {"type": "computer.scroll", "dx": 0, "dy": -8}
        return ReflexMatch(
            decision=PlannedDecision(
                action="scroll",
                command=cmd,
                commands=[cmd],
                status="Scrolling down",
                sanitized_step=SanitizedStep(action="scroll", dy=-8),
            ),
            complete_after_ack=True,
            completion_message="[done] Scrolled down.",
            reflex_kind="scroll_down",
        )

    if outside_skydive and low in ("scroll up", "page up"):
        cmd = {"type": "computer.scroll", "dx": 0, "dy": 8}
        return ReflexMatch(
            decision=PlannedDecision(
                action="scroll",
                command=cmd,
                commands=[cmd],
                status="Scrolling up",
                sanitized_step=SanitizedStep(action="scroll", dy=8),
            ),
            complete_after_ack=True,
            completion_message="[done] Scrolled up.",
            reflex_kind="scroll_up",
        )

    if outside_skydive and low in ("go back", "navigate back", "back"):
        cmd = {"type": "computer.navigate_back"}
        return ReflexMatch(
            decision=PlannedDecision(
                action="navigate_back",
                command=cmd,
                commands=[cmd],
                status="Going back",
                sanitized_step=SanitizedStep(action="navigate_back"),
            ),
            complete_after_ack=True,
            completion_message="[done] Navigated back.",
            reflex_kind="navigate_back",
        )

    if outside_skydive and low in ("hide keyboard", "dismiss keyboard", "close keyboard"):
        cmd = {"type": "computer.dismiss_keyboard"}
        return ReflexMatch(
            decision=PlannedDecision(
                action="dismiss_keyboard",
                command=cmd,
                commands=[cmd],
                status="Hiding keyboard",
                sanitized_step=SanitizedStep(action="dismiss_keyboard"),
            ),
            complete_after_ack=True,
            completion_message="[done] Dismissed keyboard.",
            reflex_kind="dismiss_keyboard",
        )

    # 2. Pure memory-write reflex ("Remember that my home airport is HYD")
    if not _COMPOUND_CONJUNCTION_RE.search(clean):
        m_mem = _PURE_MEMORY_SAVE_RE.match(clean)
        if m_mem:
            raw_k, raw_v = m_mem.group(1).strip(), m_mem.group(2).strip()
            return ReflexMatch(
                decision=PlannedDecision(
                    action="reply",
                    status="Saving memory",
                    note_text=f"Remembered that your {raw_k} is {raw_v}.",
                    save_user_memory={raw_k: raw_v},
                ),
                complete_after_ack=False,
                reflex_kind="memory_save",
            )

    # 3. Pure single-clause app launch ("Open Swiggy", "Open Settings", "Launch Safari")
    if not _COMPOUND_CONJUNCTION_RE.search(clean):
        m_open = _PURE_OPEN_APP_RE.match(clean)
        if m_open:
            slug = _resolve_known_app(m_open.group(1), allow_quick_launch=allow_quick_launch)
            if slug:
                # Note: 'workbench' tabs ('notevault', 'inboxguard', 'foodhub') map to 'workbench' app,
                # so only auto-complete when user named the app itself, not a sub-tab!
                raw_target = m_open.group(1).strip().lower()
                is_subtab = raw_target in ("notevault", "inboxguard")
                cmd = {"type": "computer.text", "text": f"[[skydive:{slug}]]"}
                return ReflexMatch(
                    decision=PlannedDecision(
                        action="open_app",
                        command=cmd,
                        commands=[cmd],
                        status=f"Opening {slug.capitalize()}",
                        sanitized_step=SanitizedStep(action="open_app", app=slug),
                        app_name=slug,
                    ),
                    complete_after_ack=not is_subtab,
                    completion_message=f"[done] Opened {slug.capitalize()}.",
                    reflex_kind="pure_open_app",
                )

    # 4. R035: Compound Step-1 App-Launch Pre-Execution ("Open Settings, tap General, tap About...")
    # When starting inside Skydive (outside_skydive=False), the initial frame is Skydive's own orb UI,
    # so pre-launching the target app in < 1 ms saves a full 5s LLM call with zero risk of missing external screen facts!
    if not outside_skydive:
        m_comp = _COMPOUND_LEADING_OPEN_RE.match(clean)
        if m_comp:
            raw_first = m_comp.group(1).strip().lower()
            if raw_first not in ("notevault", "inboxguard", "foodhub", "tab"):
                slug = _resolve_known_app(raw_first, allow_quick_launch=allow_quick_launch)
                if slug:
                    cmd = {"type": "computer.text", "text": f"[[skydive:{slug}]]"}
                    return ReflexMatch(
                        decision=PlannedDecision(
                            action="open_app",
                            command=cmd,
                            commands=[cmd],
                            status=f"Opening {slug.capitalize()}",
                            sanitized_step=SanitizedStep(action="open_app", app=slug),
                            app_name=slug,
                        ),
                        complete_after_ack=False,
                        reflex_kind="compound_prelaunch",
                    )

    return None
