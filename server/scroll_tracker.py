"""Epoch 7 (RSI Rounds R061-R070): Sub-millisecond Scroll Displacement Physics, Sticky-Header/Footer Masking,
List-Boundary Bounce Detection, and Skeleton/Loading-Screen Detection.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from server.screen_diff import GRID_H, GRID_W


@dataclass(frozen=True)
class ScrollPhysicsReport:
    estimated_shift_pct: int  # positive = content moved up (scrolled down), negative = scrolled up
    interior_changed_pct: float
    hit_boundary: bool
    boundary_direction: str  # "" | "bottom" | "top"
    looks_loading: bool

    def format_feedback(self) -> str:
        parts: list[str] = []
        if self.hit_boundary:
            edge = self.boundary_direction.upper() or "END"
            parts.append(
                f"LIST_{edge}_REACHED: Scroll produced 0% interior movement — cannot scroll further in that direction."
            )
        elif abs(self.estimated_shift_pct) >= 6:
            direction = "down" if self.estimated_shift_pct > 0 else "up"
            parts.append(f"Scrolled {direction} ~{abs(self.estimated_shift_pct)}% of viewport.")
        if self.looks_loading:
            parts.append("LOADING_SCREEN_DETECTED: View appears to be loading/transitioning; wait or verify before tapping.")
        return " ".join(parts)


def analyze_scroll_and_loading(
    prev_fp: bytes | None,
    curr_fp: bytes | None,
    history: Sequence[object] = (),
) -> ScrollPhysicsReport:
    """R061-R067: Cross-correlate interior rows (4..26, masking sticky top nav & bottom tab bar) in < 0.3 ms."""
    expected = GRID_W * GRID_H * 4
    if not curr_fp or len(curr_fp) != expected:
        return ScrollPhysicsReport(0, 0.0, False, "", False)

    # Extract 32 row vectors of 16 luminance values
    def _rows_lum(fp: bytes) -> list[list[float]]:
        out: list[list[float]] = []
        for r in range(GRID_H):
            off = r * GRID_W * 4
            row: list[float] = []
            for c in range(GRID_W):
                idx = off + c * 4
                row.append(0.299 * fp[idx] + 0.587 * fp[idx + 1] + 0.114 * fp[idx + 2])
            out.append(row)
        return out

    curr_rows = _rows_lum(curr_fp)

    # R063: Detect nearly blank / uniform skeleton loading state in interior rows (5..26)
    interior_vals = [v for r in range(5, 27) for v in curr_rows[r]]
    mean_v = sum(interior_vals) / float(len(interior_vals))
    variance = sum((v - mean_v) ** 2 for v in interior_vals) / float(len(interior_vals))
    std_v = math.sqrt(variance)
    looks_loading = std_v < 5.2

    if not prev_fp or len(prev_fp) != expected:
        return ScrollPhysicsReport(0, 0.0, False, "", looks_loading)

    prev_rows = _rows_lum(prev_fp)

    # R067: Interior change percentage excluding sticky header (0..3) and sticky tab bar (27..31)
    changed_interior = 0
    total_interior = 0
    for r in range(4, 27):
        for c in range(GRID_W):
            total_interior += 1
            if abs(curr_rows[r][c] - prev_rows[r][c]) >= 9.0:
                changed_interior += 1
    interior_pct = round((changed_interior * 100.0) / max(1, total_interior), 1)

    last = history[-1] if history else None
    last_action = getattr(last, "action", "")
    last_dy = getattr(last, "dy", 0) or 0

    if last_action != "scroll":
        return ScrollPhysicsReport(0, interior_pct, False, "", looks_loading)

    if interior_pct < 1.2:
        b_dir = "bottom" if last_dy < 0 else "top"
        return ScrollPhysicsReport(0, interior_pct, True, b_dir, looks_loading)

    # R061: 1D row-band cross-correlation across shifts -12..+12 rows
    best_shift = 0
    best_mae = 1e9
    zero_mae = 0.0
    for shift in range(-12, 13):
        err = 0.0
        cnt = 0
        for r in range(5, 26):
            pr = r + shift
            if 4 <= pr <= 26:
                for c in range(GRID_W):
                    err += abs(curr_rows[r][c] - prev_rows[pr][c])
                    cnt += 1
        if cnt >= 8 * GRID_W:
            mae = err / float(cnt)
            if shift == 0:
                zero_mae = mae
            if mae < best_mae:
                best_mae = mae
                best_shift = shift

    # Only report shift when correlation improves meaningfully over shift=0
    if best_shift != 0 and best_mae <= zero_mae * 0.82:
        shift_pct = int(round((best_shift / float(GRID_H)) * 100))
    else:
        shift_pct = int(round((18 if last_dy < 0 else -18) * min(1.0, interior_pct / 25.0)))

    return ScrollPhysicsReport(shift_pct, interior_pct, False, "", looks_loading)
