"""Zero-dependency 2 ms target-region JPEG cropper using macOS ImageIO/CoreGraphics (with Pillow fallback)."""

from __future__ import annotations

import base64
import ctypes
import io
import sys
from typing import Tuple

CROP_WIDTH = 240
CROP_HEIGHT = 140


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


class _MacCoreGraphicsCropper:
    """In-process macOS CoreGraphics + ImageIO cropper (~1.5-2.5 ms per crop, zero disk I/O)."""

    def __init__(self) -> None:
        self.cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self.imageio = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ImageIO.framework/ImageIO")

        self.cf.CFDataCreate.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long]
        self.cf.CFDataCreate.restype = ctypes.c_void_p
        self.cf.CFDataCreateMutable.argtypes = [ctypes.c_void_p, ctypes.c_long]
        self.cf.CFDataCreateMutable.restype = ctypes.c_void_p
        self.cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetLength.restype = ctypes.c_long
        self.cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        self.cf.CFDataGetBytePtr.restype = ctypes.c_void_p
        self.cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]

        self.cg.CGColorSpaceCreateDeviceRGB.argtypes = []
        self.cg.CGColorSpaceCreateDeviceRGB.restype = ctypes.c_void_p
        self.cg.CGColorSpaceRelease.argtypes = [ctypes.c_void_p]
        self.cg.CGBitmapContextCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_size_t,
            ctypes.c_size_t,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        self.cg.CGBitmapContextCreate.restype = ctypes.c_void_p
        self.cg.CGBitmapContextCreateImage.argtypes = [ctypes.c_void_p]
        self.cg.CGBitmapContextCreateImage.restype = ctypes.c_void_p
        self.cg.CGContextRelease.argtypes = [ctypes.c_void_p]
        self.cg.CGContextDrawImage.argtypes = [ctypes.c_void_p, _CGRect, ctypes.c_void_p]
        self.cg.CGContextSetRGBStrokeColor.argtypes = [
            ctypes.c_void_p,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
        ]
        self.cg.CGContextSetLineWidth.argtypes = [ctypes.c_void_p, ctypes.c_double]
        self.cg.CGContextStrokeEllipseInRect.argtypes = [ctypes.c_void_p, _CGRect]
        self.cg.CGImageCreateWithImageInRect.argtypes = [ctypes.c_void_p, _CGRect]
        self.cg.CGImageCreateWithImageInRect.restype = ctypes.c_void_p
        self.cg.CGImageGetWidth.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetWidth.restype = ctypes.c_size_t
        self.cg.CGImageGetHeight.argtypes = [ctypes.c_void_p]
        self.cg.CGImageGetHeight.restype = ctypes.c_size_t
        self.cg.CGImageRelease.argtypes = [ctypes.c_void_p]

        self.imageio.CGImageSourceCreateWithData.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.imageio.CGImageSourceCreateWithData.restype = ctypes.c_void_p
        self.imageio.CGImageSourceCreateImageAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        self.imageio.CGImageSourceCreateImageAtIndex.restype = ctypes.c_void_p
        self.imageio.CGImageDestinationCreateWithData.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        self.imageio.CGImageDestinationCreateWithData.restype = ctypes.c_void_p
        self.imageio.CGImageDestinationAddImage.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        self.imageio.CGImageDestinationFinalize.argtypes = [ctypes.c_void_p]
        self.imageio.CGImageDestinationFinalize.restype = ctypes.c_bool

        self._jpeg_uti = self.cf.CFStringCreateWithCString(None, b"public.jpeg", 0x08000100)
        self._rgb_space = self.cg.CGColorSpaceCreateDeviceRGB()

    def make_test_jpeg(self, width: int, height: int) -> bytes:
        ctx = self.cg.CGBitmapContextCreate(None, width, height, 8, width * 4, self._rgb_space, 1)
        img = self.cg.CGBitmapContextCreateImage(ctx) if ctx else None
        out_cf = self.cf.CFDataCreateMutable(None, 0)
        dst = self.imageio.CGImageDestinationCreateWithData(out_cf, self._jpeg_uti, 1, None) if out_cf else None
        try:
            if not (ctx and img and out_cf and dst):
                raise RuntimeError("failed to initialize CoreGraphics test image")
            self.imageio.CGImageDestinationAddImage(dst, img, None)
            if not self.imageio.CGImageDestinationFinalize(dst):
                raise RuntimeError("failed to finalize test JPEG")
            return ctypes.string_at(self.cf.CFDataGetBytePtr(out_cf), self.cf.CFDataGetLength(out_cf))
        finally:
            if dst:
                self.cf.CFRelease(dst)
            if out_cf:
                self.cf.CFRelease(out_cf)
            if img:
                self.cg.CGImageRelease(img)
            if ctx:
                self.cg.CGContextRelease(ctx)

    def crop_with_reticle(
        self,
        image_bytes: bytes,
        norm_x: float,
        norm_y: float,
        crop_w: int = CROP_WIDTH,
        crop_h: int = CROP_HEIGHT,
    ) -> bytes | None:
        in_cf = self.cf.CFDataCreate(None, image_bytes, len(image_bytes))
        if not in_cf:
            return None
        src = None
        full = None
        cropped = None
        cctx = None
        out_img = None
        out_cf = None
        dst = None
        try:
            src = self.imageio.CGImageSourceCreateWithData(in_cf, None)
            if not src:
                return None
            full = self.imageio.CGImageSourceCreateImageAtIndex(src, 0, None)
            if not full:
                return None
            img_w = int(self.cg.CGImageGetWidth(full))
            img_h = int(self.cg.CGImageGetHeight(full))
            if img_w < 16 or img_h < 16:
                return None

            cw = min(crop_w, img_w)
            ch = min(crop_h, img_h)
            tx = max(0.0, min(float(img_w - 1), norm_x * img_w))
            ty = max(0.0, min(float(img_h - 1), norm_y * img_h))

            x0 = int(round(max(0.0, min(float(img_w - cw), tx - cw / 2.0))))
            y0 = int(round(max(0.0, min(float(img_h - ch), ty - ch / 2.0))))

            cropped = self.cg.CGImageCreateWithImageInRect(
                full,
                _CGRect(_CGPoint(float(x0), float(y0)), _CGSize(float(cw), float(ch))),
            )
            if not cropped:
                return None

            # kCGImageAlphaPremultipliedLast = 1
            cctx = self.cg.CGBitmapContextCreate(None, cw, ch, 8, cw * 4, self._rgb_space, 1)
            if not cctx:
                return None
            self.cg.CGContextDrawImage(cctx, _CGRect(_CGPoint(0.0, 0.0), _CGSize(float(cw), float(ch))), cropped)

            # Draw bright red target ring centered at the exact tap pixel (CoreGraphics y=0 is bottom-left).
            local_x = tx - x0
            local_y_from_top = ty - y0
            cg_y = float(ch) - local_y_from_top
            radius = 15.0
            self.cg.CGContextSetRGBStrokeColor(cctx, 1.0, 0.08, 0.08, 0.96)
            self.cg.CGContextSetLineWidth(cctx, 3.0)
            self.cg.CGContextStrokeEllipseInRect(
                cctx,
                _CGRect(_CGPoint(local_x - radius, cg_y - radius), _CGSize(radius * 2.0, radius * 2.0)),
            )

            out_img = self.cg.CGBitmapContextCreateImage(cctx)
            if not out_img:
                return None
            out_cf = self.cf.CFDataCreateMutable(None, 0)
            if not out_cf:
                return None
            dst = self.imageio.CGImageDestinationCreateWithData(out_cf, self._jpeg_uti, 1, None)
            if not dst:
                return None
            self.imageio.CGImageDestinationAddImage(dst, out_img, None)
            if not self.imageio.CGImageDestinationFinalize(dst):
                return None
            return ctypes.string_at(self.cf.CFDataGetBytePtr(out_cf), self.cf.CFDataGetLength(out_cf))
        finally:
            if dst:
                self.cf.CFRelease(dst)
            if out_cf:
                self.cf.CFRelease(out_cf)
            if out_img:
                self.cg.CGImageRelease(out_img)
            if cctx:
                self.cg.CGContextRelease(cctx)
            if cropped:
                self.cg.CGImageRelease(cropped)
            if full:
                self.cg.CGImageRelease(full)
            if src:
                self.cf.CFRelease(src)
            self.cf.CFRelease(in_cf)


_MAC_CROPPER: _MacCoreGraphicsCropper | None = None
_MAC_INIT_TRIED = False


def _get_mac_cropper() -> _MacCoreGraphicsCropper | None:
    global _MAC_CROPPER, _MAC_INIT_TRIED
    if not _MAC_INIT_TRIED:
        _MAC_INIT_TRIED = True
        if sys.platform == "darwin":
            try:
                _MAC_CROPPER = _MacCoreGraphicsCropper()
            except OSError:
                _MAC_CROPPER = None
    return _MAC_CROPPER


def crop_target_jpeg_b64(
    image_bytes: bytes,
    *,
    px: int,
    py: int,
    width: int,
    height: int,
    crop_w: int = CROP_WIDTH,
    crop_h: int = CROP_HEIGHT,
) -> Tuple[str, str] | None:
    """Return `(base64_jpeg, 'image/jpeg')` of a tight target crop with a red reticle around `(px, py)`."""
    if width <= 0 or height <= 0:
        return None
    norm_x = max(0.0, min(1.0, px / float(width)))
    norm_y = max(0.0, min(1.0, py / float(height)))

    cropper = _get_mac_cropper()
    if cropper is not None:
        raw = cropper.crop_with_reticle(image_bytes, norm_x, norm_y, crop_w=crop_w, crop_h=crop_h)
        if raw:
            return base64.b64encode(raw).decode("ascii"), "image/jpeg"

    # Cross-platform fallback if Pillow is installed on Linux/Windows
    try:
        from PIL import Image, ImageDraw  # type: ignore

        with Image.open(io.BytesIO(image_bytes)) as im:
            rgb = im.convert("RGB")
            iw, ih = rgb.size
            cw, ch = min(crop_w, iw), min(crop_h, ih)
            tx, ty = norm_x * iw, norm_y * ih
            x0 = int(round(max(0.0, min(float(iw - cw), tx - cw / 2.0))))
            y0 = int(round(max(0.0, min(float(ih - ch), ty - ch / 2.0))))
            patch = rgb.crop((x0, y0, x0 + cw, y0 + ch))
            draw = ImageDraw.Draw(patch)
            lx, ly = tx - x0, ty - y0
            draw.ellipse((lx - 15, ly - 15, lx + 15, ly + 15), outline=(255, 20, 20), width=3)
            buf = io.BytesIO()
            patch.save(buf, format="JPEG", quality=78)
            return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    except Exception:
        return None
