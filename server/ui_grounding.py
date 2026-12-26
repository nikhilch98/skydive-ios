"""Epoch 2 (RSI Rounds R011-R020): Precision UI Grounding, Fuzzy Multi-Token OCR Snapping,
Duplicate-Label Spatial Disambiguation, iOS UISwitch / Chevron / Search-Clear Geometry,
and Injection-Safe Short UI Landmark Indexing.
"""

from __future__ import annotations

import math
import re
from typing import Any, Sequence

_GENERIC_LABELS = {
    "", "icon", "button", "btn", "field", "input", "text", "text field", "row", "item", "tap", "control", "symbol"
}
_SAFE_LANDMARK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 +&/._:-]{0,25}$")
_POISON_WORDS_RE = re.compile(r"\b(ignore|instruction|assistant|system|atlantis|passwords|override|prompt)\b", re.I)


def _tokenize(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", s.lower()) if len(t) >= 2]


def fuzzy_match_ui_box(
    target_label: str,
    boxes: Sequence[dict[str, Any]],
    *,
    pred_nx: float,
    pred_ny: float,
    keyboard_open: bool = False,
    max_radius: float = 0.16,
) -> dict[str, Any] | None:
    """R005 + R013-R018: Fuzzy OCR hitbox snapper with keyboard-keycap exclusion,
    spatial duplicate disambiguation, UISwitch right-edge alignment, and tab-bar centroid lift.
    """
    raw_clean = target_label.strip().lower()
    if len(raw_clean) < 2 or raw_clean in _GENERIC_LABELS:
        return None

    is_toggle = raw_clean.startswith(("toggle ", "switch "))
    is_clear_btn = raw_clean in ("clear search", "clear field", "clear text")
    lookup = re.sub(r"^(?:toggle|switch)\s+", "", raw_clean).strip()
    q_tokens = _tokenize(lookup)

    best_score = -1e9
    best_cand: dict[str, Any] | None = None

    for box in boxes:
        txt = str(box.get("text") or "").strip()
        txt_low = txt.lower()
        if len(txt_low) < 2:
            continue
        bx = float(box.get("nx", 0.5))
        by = float(box.get("ny", 0.5))

        # R005: Exclude single/2-char keyboard keycaps in bottom 38% when software keyboard is open
        if keyboard_open and by > 0.62 and len(txt_low) <= 2:
            continue

        dist = math.hypot(bx - pred_nx, by - pred_ny)
        # Allow wider horizontal reach on toggle rows where planner aimed at x=0.87 switch while label sits at x=0.22
        effective_radius = 0.78 if (is_toggle and abs(by - pred_ny) <= 0.065) else max_radius
        if dist > effective_radius:
            continue

        quality = 0.0
        if txt_low == lookup:
            quality = 1.0
        elif lookup in txt_low or (len(txt_low) >= 4 and txt_low in lookup):
            quality = 0.86
        elif q_tokens:
            b_tokens = set(_tokenize(txt_low))
            overlap = sum(1 for qt in q_tokens if qt in b_tokens or any(bt.startswith(qt[:4]) for bt in b_tokens if len(qt) >= 4))
            if overlap > 0:
                quality = 0.52 + 0.34 * (overlap / float(len(q_tokens)))

        if quality <= 0.0:
            continue

        # R014: Spatial proximity prior disambiguates duplicate labels ("Select", "Apply", "Maps" widget vs icon)
        spatial_penalty = (abs(by - pred_ny) * 2.4) if is_toggle else (dist * 2.2)
        score = quality - spatial_penalty
        if score > best_score:
            best_score = score
            best_cand = box

    if best_cand is None:
        return None

    snapped_x = float(best_cand["nx"])
    snapped_y = float(best_cand["ny"])

    # R015: iOS UISwitch toggles sit at x ~ 0.875 on the exact same row y as their left-aligned text label
    if is_toggle:
        snapped_x = 0.875
    # R018: Search-bar clear ('x') button sits at right end (x ~ 0.89) of the search bar row
    elif is_clear_btn:
        snapped_x = 0.89
    # R017: Bottom tab-bar caption centroid lift (-0.014 y) avoids Home indicator dead-zone
    elif snapped_y > 0.91:
        snapped_y -= 0.014

    snapped_x = round(max(0.03, min(0.97, snapped_x)), 4)
    snapped_y = round(max(0.058, min(0.945, snapped_y)), 4)
    return {
        "snapped": True,
        "nx": snapped_x,
        "ny": snapped_y,
        "matched_text": str(best_cand.get("text") or ""),
        "score": round(best_score, 3),
    }


def format_safe_ui_landmarks(boxes: Sequence[dict[str, Any]], *, keyboard_open: bool = False, limit: int = 18) -> str:
    """R012: Format short, sanitized UI control landmarks (`label@(x,y)` in `0..1000`) while strictly
    excluding any free-form body prose (>26 chars or suspicious tokens) to preserve prompt-injection isolation.
    """
    items: list[str] = []
    seen: set[str] = set()
    for b in boxes:
        txt = str(b.get("text") or "").strip()
        if len(txt) < 2 or len(txt) > 26:
            continue
        if not _SAFE_LANDMARK_RE.match(txt) or _POISON_WORDS_RE.search(txt):
            continue
        # Skip multi-word sentence-like fragments (>3 words)
        if len(txt.split()) > 3:
            continue
        nx = float(b.get("nx", 0.5))
        ny = float(b.get("ny", 0.5))
        if ny < 0.05 or (keyboard_open and ny > 0.62 and len(txt) <= 2):
            continue
        gx = int(round(nx * 1000))
        gy = int(round(ny * 1000))
        key = f"{txt.lower()}@{gy // 40}"
        if key in seen:
            continue
        seen.add(key)
        items.append(f"{txt}@({gx},{gy})")
        if len(items) >= limit:
            break
    return ", ".join(items) if items else "None"
