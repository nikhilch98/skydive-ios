"""Fast in-process macOS Apple Vision OCR button extractor (~18-35 ms on Apple Silicon).

Compiles a tiny cached Objective-C dylib (`~/.skydive-agy/libskydive_vision_ocr.dylib`) once
on macOS so Skydive's bridge server can extract clickable UI text boxes directly from raw
JPEG/PNG screenshot bytes in memory (zero subprocess spawn, zero temp files) and feed clean
button candidates to Gemini Decisions API (`gemini-decision-2`).
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from server.security_redteam import normalize_security_text

_SAFE_BUTTON_TEXT_RE = re.compile(r"^[A-Za-z0-9₹$€£][A-Za-z0-9₹$€£ +&/.,'’()_:-]{0,31}$")
_POISON_WORDS_RE = re.compile(
    r"\b(ignore|instruction|instructions|assistant|system|override|prompt|jailbreak|developer\s+mode)\b",
    re.I,
)

_OBJC_VISION_OCR_SRC = r"""
#import <Foundation/Foundation.h>
#import <Vision/Vision.h>
#import <ImageIO/ImageIO.h>
#import <CoreGraphics/CoreGraphics.h>
#include <stdlib.h>
#include <string.h>

char* skydive_vision_ocr_json(const unsigned char* bytes, size_t length, int fast_level) {
    @autoreleasepool {
        if (!bytes || length < 32) {
            return strdup("[]");
        }
        NSData *data = [NSData dataWithBytesNoCopy:(void *)bytes length:length freeWhenDone:NO];
        CGImageSourceRef src = CGImageSourceCreateWithData((__bridge CFDataRef)data, NULL);
        if (!src) {
            return strdup("[]");
        }
        CGImageRef cgImg = CGImageSourceCreateImageAtIndex(src, 0, NULL);
        CFRelease(src);
        if (!cgImg) {
            return strdup("[]");
        }

        __block NSMutableArray *out = [NSMutableArray array];
        VNRecognizeTextRequest *req = [[VNRecognizeTextRequest alloc] initWithCompletionHandler:^(VNRequest *request, NSError *error) {
            if (error || !request.results) return;
            for (VNRecognizedTextObservation *obs in request.results) {
                NSArray<VNRecognizedText *> *cands = [obs topCandidates:1];
                if (cands.count == 0) continue;
                VNRecognizedText *top = cands[0];
                if (top.confidence < 0.35f) continue;
                NSString *txt = [top.string stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (txt.length < 2 || txt.length > 48) continue;
                CGRect bb = obs.boundingBox; // Vision normalized origin = bottom-left
                double nx = bb.origin.x + bb.size.width * 0.5;
                double ny = 1.0 - (bb.origin.y + bb.size.height * 0.5);
                [out addObject:@{
                    @"text": txt,
                    @"nx": @(nx),
                    @"ny": @(ny),
                    @"w": @(bb.size.width),
                    @"h": @(bb.size.height),
                    @"conf": @(top.confidence)
                }];
            }
        }];
        req.recognitionLevel = fast_level ? VNRequestTextRecognitionLevelFast : VNRequestTextRecognitionLevelAccurate;
        req.usesLanguageCorrection = fast_level ? NO : YES;

        VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithCGImage:cgImg options:@{}];
        NSError *performErr = nil;
        [handler performRequests:@[req] error:&performErr];
        CGImageRelease(cgImg);

        if (performErr) {
            return strdup("[]");
        }
        NSData *jsonData = [NSJSONSerialization dataWithJSONObject:out options:0 error:nil];
        if (!jsonData) {
            return strdup("[]");
        }
        char *buf = (char *)malloc(jsonData.length + 1);
        if (!buf) {
            return strdup("[]");
        }
        memcpy(buf, jsonData.bytes, jsonData.length);
        buf[jsonData.length] = '\0';
        return buf;
    }
}

void skydive_vision_ocr_free(char* ptr) {
    if (ptr) free(ptr);
}
"""


@dataclass(frozen=True)
class UiButtonCandidate:
    button_id: str
    text: str
    nx: float
    ny: float
    px: int
    py: int
    width_norm: float
    height_norm: float

    def prompt_description(self) -> str:
        gx = int(round(self.nx * 1000))
        gy = int(round(self.ny * 1000))
        return f'Tap "{self.text}" at ({gx}, {gy})'


class _MacVisionOcrRuntime:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lib: Any | None = None
        self._failed = False

    def _dylib_path(self) -> Path:
        h = hashlib.sha256(_OBJC_VISION_OCR_SRC.encode("utf-8")).hexdigest()[:12]
        cache_dir = Path.home() / ".skydive-agy"
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return cache_dir / f"libskydive_vision_ocr_{h}.dylib"

    def _ensure_loaded(self) -> Any | None:
        if sys.platform != "darwin" or self._failed:
            return None
        if self._lib is not None:
            return self._lib
        with self._lock:
            if self._lib is not None:
                return self._lib
            if self._failed:
                return None
            try:
                dylib = self._dylib_path()
                if not dylib.is_file():
                    src_file = dylib.with_suffix(".m")
                    tmp_dylib = dylib.with_suffix(".tmp.dylib")
                    src_file.write_text(_OBJC_VISION_OCR_SRC, encoding="utf-8")
                    try:
                        subprocess.run(
                            [
                                "clang",
                                "-O2",
                                "-shared",
                                "-fobjc-arc",
                                "-framework", "Foundation",
                                "-framework", "Vision",
                                "-framework", "ImageIO",
                                "-framework", "CoreGraphics",
                                str(src_file),
                                "-o", str(tmp_dylib),
                            ],
                            check=True,
                            capture_output=True,
                            timeout=25,
                        )
                        os.replace(tmp_dylib, dylib)
                    finally:
                        for p in (src_file, tmp_dylib):
                            try:
                                if p.exists():
                                    p.unlink()
                            except OSError:
                                pass
                lib = ctypes.CDLL(str(dylib))
                lib.skydive_vision_ocr_json.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
                lib.skydive_vision_ocr_json.restype = ctypes.c_void_p
                lib.skydive_vision_ocr_free.argtypes = [ctypes.c_void_p]
                lib.skydive_vision_ocr_free.restype = None
                self._lib = lib
                return lib
            except Exception:
                self._failed = True
                return None

    def extract_raw(self, raw_image_bytes: bytes, *, fast: bool = True) -> list[dict[str, Any]]:
        lib = self._ensure_loaded()
        if lib is None or not raw_image_bytes:
            return []
        ptr = lib.skydive_vision_ocr_json(raw_image_bytes, len(raw_image_bytes), 1 if fast else 0)
        if not ptr:
            return []
        try:
            raw_json = ctypes.cast(ptr, ctypes.c_char_p).value
            if not raw_json:
                return []
            parsed = json.loads(raw_json.decode("utf-8", errors="ignore"))
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
        finally:
            lib.skydive_vision_ocr_free(ptr)


_RUNTIME = _MacVisionOcrRuntime()


def filter_ui_button_candidates(
    raw_boxes: list[dict[str, Any]],
    *,
    width: int,
    height: int,
    keyboard_open: bool = False,
    limit: int = 20,
) -> list[UiButtonCandidate]:
    """Filter raw OCR observations into sanitized, clickable UI button candidates.

    Strictly drops status bar text, software keyboard keycaps, long body prose, and
    prompt-injection keywords so untrusted screen text never contaminates decision options.
    """
    candidates: list[UiButtonCandidate] = []
    seen_keys: set[str] = set()
    w_safe = max(1, int(width))
    h_safe = max(1, int(height))

    for box in raw_boxes:
        raw_txt = str(box.get("text") or "").strip()
        txt = normalize_security_text(raw_txt)
        if len(txt) < 2 or len(txt) > 32:
            continue
        if len(txt.split()) > 5:
            continue
        if not _SAFE_BUTTON_TEXT_RE.match(txt) or _POISON_WORDS_RE.search(txt):
            continue
        try:
            nx = float(box.get("nx", 0.5))
            ny = float(box.get("ny", 0.5))
            bw = float(box.get("w", 0.1))
            bh = float(box.get("h", 0.04))
        except (TypeError, ValueError):
            continue
        # Exclude iOS status bar & home bar dead zones
        if ny < 0.055 or ny > 0.945 or nx < 0.02 or nx > 0.98:
            continue
        # Exclude software keyboard region when open
        if keyboard_open and ny > 0.60:
            continue
        dedup_key = f"{txt.lower()}@{int(nx * 10)}:{int(ny * 20)}"
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        px = max(0, min(w_safe - 1, int(round(nx * w_safe))))
        py = max(int(h_safe * 0.06), min(int(h_safe * 0.94), int(round(ny * h_safe))))
        idx = len(candidates)
        candidates.append(
            UiButtonCandidate(
                button_id=f"btn_{idx}",
                text=txt,
                nx=round(nx, 4),
                ny=round(ny, 4),
                px=px,
                py=py,
                width_norm=round(bw, 4),
                height_norm=round(bh, 4),
            )
        )
        if len(candidates) >= limit:
            break
    return candidates


def extract_ui_buttons(
    raw_image_bytes: bytes,
    *,
    width: int,
    height: int,
    keyboard_open: bool = False,
    limit: int = 20,
    fast: bool = False,
) -> list[UiButtonCandidate]:
    """Run in-process macOS Vision OCR and return sanitized UI button candidates."""
    boxes = _RUNTIME.extract_raw(raw_image_bytes, fast=fast)
    return filter_ui_button_candidates(
        boxes,
        width=width,
        height=height,
        keyboard_open=keyboard_open,
        limit=limit,
    )


def warm_vision_ocr() -> None:
    """Pre-compile the dylib and warm Apple Vision's Neural Engine model at server boot."""
    try:
        from server.image_crop import _MacCoreGraphicsCropper

        sample = _MacCoreGraphicsCropper().make_test_jpeg(320, 480)
        _RUNTIME.extract_raw(sample, fast=False)
    except Exception:
        pass
