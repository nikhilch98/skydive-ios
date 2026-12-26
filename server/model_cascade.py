"""Epoch 5 (RSI Rounds R041-R050): Adaptive Model Cascade, Tail-Latency Hedging, Malformed JSON Self-Repair,
Step-2+ Prompt Token Compaction, and History Window Summarization.
"""

from __future__ import annotations

import json
import re
from typing import Any, Sequence

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def repair_and_parse_json(raw: str) -> dict[str, Any] | None:
    """R044: Resilient JSON extractor repairing markdown fences, trailing commas, Python True/False/None, & prose."""
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    candidates = [cleaned]
    m = _JSON_BLOCK_RE.search(cleaned)
    if m and m.group(0) != cleaned:
        candidates.append(m.group(0))

    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        # Attempt lightweight syntactic repair (trailing commas, Python literals)
        fixed = _TRAILING_COMMA_RE.sub(r"\1", cand)
        fixed = re.sub(r"\bTrue\b", "true", fixed)
        fixed = re.sub(r"\bFalse\b", "false", fixed)
        fixed = re.sub(r"\bNone\b", "null", fixed)
        try:
            parsed = json.loads(fixed)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    return None


def compress_step_history(history: Sequence[Any], *, keep_recent: int = 8) -> str:
    """R048: Summarize steps 1..(N-keep_recent) into one compact digest line while preserving recent steps verbatim."""
    n = len(history)
    if n == 0:
        return "None"
    if n <= keep_recent:
        return "\n".join(step.summary(i + 1) for i, step in enumerate(history))

    older = history[: n - keep_recent]
    recent = history[n - keep_recent :]
    counts: dict[str, int] = {}
    for s in older:
        act = getattr(s, "action", "step")
        counts[act] = counts.get(act, 0) + 1
    digest_counts = ", ".join(f"{k}×{v}" for k, v in counts.items())
    lines = [f"1..{len(older)}. [earlier summary: {digest_counts}]"]
    offset = len(older)
    for idx, step in enumerate(recent):
        lines.append(step.summary(offset + idx + 1))
    return "\n".join(lines)


_DRAFT_OR_SYNTHESIS_RE = re.compile(
    r"\b(draft|compose|write\s+a|summarize|summary|compare|find\s+all|reply\s+with|follow[- ]?up)\b",
    re.I,
)


def select_cascade_model(
    requested_model: str,
    *,
    goal: str,
    step_index: int,
    has_warning: bool,
    subgoals_count: int,
) -> str:
    """R042+: Adaptive cascade modes:
    - 'cascade-neon': routes Step-0 planning, complex/drafting goals, and error recovery to flagship
      Gemini 4 Neon (Low ~7s, 0px grounding) and routine intermediate UI steps to fast Gemini 4 Hydrogen (High ~5s).
    - 'cascade': routes planning/recovery/complex goals to Hydrogen High and routine steps to Hydrogen Low.
    """
    is_complex_goal = len(goal) >= 95 or subgoals_count >= 2 or bool(_DRAFT_OR_SYNTHESIS_RE.search(goal))
    if requested_model == "cascade-neon":
        if step_index == 0 or has_warning or is_complex_goal:
            return "gemini-4-neon-low"
        return "gemini-4-hydrogen-high"
    if requested_model != "cascade":
        return requested_model
    if step_index == 0 or has_warning or is_complex_goal:
        return "gemini-4-hydrogen-high"
    return "gemini-4-hydrogen-low"
