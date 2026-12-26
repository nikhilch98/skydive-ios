"""Epoch 1 (RSI Rounds R001-R010): Sub-millisecond iOS On-Screen Keyboard & Occlusion Intelligence.

Detects iOS portrait software keyboard state and top occlusion boundary (`y_norm` in `0..1000`) directly
from the 16x32 RGBA perceptual fingerprint (< 0.15 ms, zero extra decode) plus action-state priors,
warning the planner whenever target coordinates fall behind an active keyboard.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from server.screen_diff import GRID_H, GRID_W


@dataclass(frozen=True)
class KeyboardState:
    visible: bool
    top_y_norm: int  # 0..1000 (1000 when hidden; ~580..650 when visible)
    confidence: float

    def format_flag(self) -> str:
        if not self.visible:
            return "keyboard_visible=false"
        return (
            f"keyboard_visible=true (software keyboard covers y={self.top_y_norm}..1000; "
            f"controls below y={self.top_y_norm} are occluded—use dismiss_keyboard, scroll, or submit:true)"
        )


def detect_ios_keyboard(
    curr_fp: bytes | None,
    prev_fp: bytes | None = None,
    recent_history: Sequence[object] = (),
) -> KeyboardState:
    """Detect active iOS software keyboard from 16x32 RGBA fingerprint + typing transition signature."""
    expected = GRID_W * GRID_H * 4
    if not curr_fp or len(curr_fp) != expected:
        return KeyboardState(visible=False, top_y_norm=1000, confidence=0.0)

    # Compute row-by-row mean luminance, horizontal keycap edge contrast, and neutral gray/dark chromaticity
    row_lum: list[float] = []
    row_hdiff: list[float] = []
    row_neutral_ratio: list[float] = []

    for r in range(GRID_H):
        lum_sum = 0.0
        hdiff_sum = 0.0
        neutral_cnt = 0
        off = r * GRID_W * 4
        prev_l = None
        for c in range(GRID_W):
            idx = off + c * 4
            red, grn, blu = curr_fp[idx], curr_fp[idx + 1], curr_fp[idx + 2]
            lum = 0.299 * red + 0.587 * grn + 0.114 * blu
            lum_sum += lum
            if prev_l is not None:
                hdiff_sum += abs(lum - prev_l)
            prev_l = lum
            # iOS light & dark keyboards have low RGB saturation across keycaps & backdrop
            if max(red, grn, blu) - min(red, grn, blu) <= 26:
                neutral_cnt += 1
        row_lum.append(lum_sum / GRID_W)
        row_hdiff.append(hdiff_sum / (GRID_W - 1))
        row_neutral_ratio.append(neutral_cnt / float(GRID_W))

    # Keyboard occupies rows 20..30 (y = 0.625 .. 0.938): uniform neutral backdrop + horizontal keycap contrast
    kb_rows = range(21, 30)
    upper_rows = range(4, 18)
    kb_neutral = sum(row_neutral_ratio[r] for r in kb_rows) / len(kb_rows)
    kb_hdiff = sum(row_hdiff[r] for r in kb_rows) / len(kb_rows)
    kb_lum_mean = sum(row_lum[r] for r in kb_rows) / len(kb_rows)
    upper_lum_mean = sum(row_lum[r] for r in upper_rows) / len(upper_rows)

    # Check bottom-band transition if previous frame exists and last action focused/typed in a field
    last_action = getattr(recent_history[-1], "action", "") if recent_history else ""
    bottom_slid_up = False
    if prev_fp and len(prev_fp) == expected:
        changed_bottom = 0
        for r in range(20, 31):
            off = r * GRID_W * 4
            for c in range(GRID_W):
                idx = off + c * 4
                if (
                    abs(curr_fp[idx] - prev_fp[idx])
                    + abs(curr_fp[idx + 1] - prev_fp[idx + 1])
                    + abs(curr_fp[idx + 2] - prev_fp[idx + 2])
                    >= 28
                ):
                    changed_bottom += 1
        bottom_slid_up = changed_bottom >= int(11 * GRID_W * 0.45)

    # iOS Light keyboard backdrop lum ~ 205..236 (vs pure white content 246..255) with keycap hdiff >= 3.2
    # iOS Dark keyboard backdrop lum ~ 28..72 with keycap hdiff >= 3.0
    is_light_kb_band = (192.0 <= kb_lum_mean <= 241.0) and (upper_lum_mean - kb_lum_mean >= 8.5)
    is_dark_kb_band = (22.0 <= kb_lum_mean <= 78.0) and (abs(upper_lum_mean - kb_lum_mean) >= 6.0 or kb_hdiff >= 3.5)

    score = 0.0
    if kb_neutral >= 0.82:
        score += 0.35
    if 2.6 <= kb_hdiff <= 28.0:
        score += 0.25
    if is_light_kb_band or is_dark_kb_band:
        score += 0.30
    if last_action in ("text", "tap_and_type"):
        score += 0.25
    elif last_action == "click" and bottom_slid_up:
        score += 0.22
    if last_action == "dismiss_keyboard":
        score -= 0.45

    visible = score >= 0.65
    if not visible:
        return KeyboardState(visible=False, top_y_norm=1000, confidence=round(max(0.0, min(1.0, score)), 2))

    # Locate top boundary row (rows 18..22 -> y_norm 562..687, covering QuickType bar when present)
    top_row = 20
    for r in range(18, 23):
        if abs(row_lum[r] - row_lum[r - 1]) >= 7.0 and row_neutral_ratio[r] >= 0.75:
            top_row = r
            break
    top_y_norm = int(round((top_row / float(GRID_H)) * 1000))
    return KeyboardState(visible=True, top_y_norm=max(560, min(680, top_y_norm)), confidence=round(min(1.0, score), 2))
