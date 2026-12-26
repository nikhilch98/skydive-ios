"""Sub-millisecond perceptual screen-diff & stuck-loop detector using macOS CoreGraphics (with Pillow fallback)."""

from __future__ import annotations

import ctypes
import io
import math
from dataclasses import dataclass
from typing import Sequence

from server.image_crop import _CGRect, _CGPoint, _CGSize, _get_mac_cropper

GRID_W = 16
GRID_H = 32
CELL_L1_THRESHOLD = 26  # Out of 765 max RGB sum delta; ignores JPEG recompression noise.


@dataclass(frozen=True)
class ScreenDiffResult:
    changed_pct: float
    mean_delta: float
    changed_bands: tuple[str, ...]

    @property
    def is_noop(self) -> bool:
        return self.changed_pct < 0.9

    def summary(self) -> str:
        bands = ",".join(self.changed_bands) if self.changed_bands else "none"
        return f"changed={self.changed_pct:.1f}% (bands={bands})"


def compute_screen_fingerprint(image_bytes: bytes) -> bytes | None:
    """Downsample JPEG/PNG bytes into a 16x32 RGBA grid (2048 bytes) in ~0.8 ms."""
    if not image_bytes or len(image_bytes) < 32:
        return None

    cropper = _get_mac_cropper()
    if cropper is not None:
        cf = cropper.cf
        cg = cropper.cg
        imageio = cropper.imageio
        in_cf = cf.CFDataCreate(None, image_bytes, len(image_bytes))
        if not in_cf:
            return None
        src = None
        full = None
        cctx = None
        try:
            src = imageio.CGImageSourceCreateWithData(in_cf, None)
            if not src:
                return None
            full = imageio.CGImageSourceCreateImageAtIndex(src, 0, None)
            if not full:
                return None
            buf = (ctypes.c_ubyte * (GRID_W * GRID_H * 4))()
            cctx = cg.CGBitmapContextCreate(
                ctypes.byref(buf),
                GRID_W,
                GRID_H,
                8,
                GRID_W * 4,
                cropper._rgb_space,
                1,  # kCGImageAlphaPremultipliedLast
            )
            if not cctx:
                return None
            cg.CGContextDrawImage(
                cctx,
                _CGRect(_CGPoint(0.0, 0.0), _CGSize(float(GRID_W), float(GRID_H))),
                full,
            )
            return bytes(buf)
        finally:
            if cctx:
                cg.CGContextRelease(cctx)
            if full:
                cg.CGImageRelease(full)
            if src:
                cf.CFRelease(src)
            cf.CFRelease(in_cf)

    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(image_bytes)) as im:
            small = im.convert("RGBA").resize((GRID_W, GRID_H))
            return small.tobytes()
    except Exception:
        return None


def diff_fingerprints(prev_fp: bytes | None, curr_fp: bytes | None) -> ScreenDiffResult | None:
    """Compare two 16x32 RGBA fingerprints, ignoring row 0-1 (top iOS status-bar clock/battery)."""
    expected = GRID_W * GRID_H * 4
    if not prev_fp or not curr_fp or len(prev_fp) != expected or len(curr_fp) != expected:
        return None

    changed_cells = 0
    total_cells = 0
    total_l1 = 0
    band_hits = {"top": 0, "middle": 0, "bottom": 0}

    # Skip top 2 rows (~6.25% height) so iOS clock minute ticks don't masquerade as UI progress.
    for row in range(2, GRID_H):
        band = "top" if row < 11 else ("middle" if row < 22 else "bottom")
        row_offset = row * GRID_W * 4
        for col in range(GRID_W):
            idx = row_offset + col * 4
            dr = abs(curr_fp[idx] - prev_fp[idx])
            dg = abs(curr_fp[idx + 1] - prev_fp[idx + 1])
            db = abs(curr_fp[idx + 2] - prev_fp[idx + 2])
            l1 = dr + dg + db
            total_cells += 1
            total_l1 += l1
            if l1 >= CELL_L1_THRESHOLD:
                changed_cells += 1
                band_hits[band] += 1

    if total_cells == 0:
        return ScreenDiffResult(changed_pct=0.0, mean_delta=0.0, changed_bands=())

    pct = round((changed_cells * 100.0) / total_cells, 1)
    mean_d = round(total_l1 / float(total_cells * 3), 2)
    bands = tuple(b for b in ("top", "middle", "bottom") if band_hits[b] >= 2)
    return ScreenDiffResult(changed_pct=pct, mean_delta=mean_d, changed_bands=bands)


def build_step_feedback(
    history: Sequence[object],
    diff: ScreenDiffResult | None,
    *,
    width: int,
    height: int,
) -> str:
    """Produce compact, injection-safe perceptual feedback & stuck-loop alerts for the planner."""
    if not history:
        return "Initial frame."

    last = history[-1]
    last_action = getattr(last, "action", "")

    alerts: list[str] = []

    # 1. Detect coordinate repeat loops across the last 2-3 clicks / tap_and_type steps
    recent_clicks = [
        s for s in history[-3:]
        if getattr(s, "action", "") in ("click", "tap_and_type")
        and getattr(s, "x", None) is not None
        and getattr(s, "y", None) is not None
    ]
    if len(recent_clicks) >= 2:
        c1, c2 = recent_clicks[-2], recent_clicks[-1]
        dx = (c2.x - c1.x) / float(max(1, width))
        dy = (c2.y - c1.y) / float(max(1, height))
        if math.hypot(dx, dy) <= 0.045:
            alerts.append(
                f"STUCK_LOOP_ALERT: You tapped near ({c2.x},{c2.y}) multiple times. "
                "Do NOT tap that same spot again — check for a blocking modal/popup, try a different control, or scroll."
            )

    # 2. Perceptual pixel-diff feedback on whether the previous step changed the screen
    if diff is not None:
        if diff.is_noop and last_action in ("click", "scroll", "drag", "press", "hotkey"):
            if last_action == "scroll":
                alerts.append(
                    f"NO_CHANGE_WARNING ({diff.summary()}): Scrolling did NOT move the view "
                    "(you likely reached the end of the list or need to scroll the opposite direction)."
                )
            elif last_action == "click":
                last_y = getattr(last, "y", None)
                if last_y is not None and height > 0 and (last_y / float(height)) >= 0.855:
                    alerts.append(
                        f"BOTTOM_GLASS_OCCLUSION_HINT ({diff.summary()}): Your tap at y={last_y} (>85% height) produced NO change—"
                        "on iOS 27, translucent floating bottom Search/Tab bars intercept taps on list rows peeking underneath. "
                        "Emit scroll(direction:'down', amount:'normal') ONCE to lift the row above y=820 before tapping it!"
                    )
                else:
                    alerts.append(
                        f"NO_CHANGE_WARNING ({diff.summary()}): Your last tap produced NO visible change "
                        "(check if a modal/offer overlay is blocking the screen, if a text box merely focused, or adjust tap coordinates)."
                    )
            else:
                alerts.append(f"NO_CHANGE_WARNING ({diff.summary()}): Last {last_action} did not visibly alter the screen.")
        else:
            alerts.append(f"Screen update: {diff.summary()}.")

    return " ".join(alerts) if alerts else "Action delivered."
