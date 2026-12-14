# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Fit a tool image to what a provider takes (the rules field ``image_limits``).

An image within the limits is sent unchanged. Otherwise it is shrunk, or converted to PNG when
the provider doesn't take its format. An image that can't be read, or can't be fitted, becomes a
short note for the model. Pillow reads the image header and checks the data before anything is
decoded, and an image with too many pixels is never decoded, so neither fills memory.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional

from openjiuwen.core.common.logging import llm_logger as logger
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import ImageLimits

# An image this many times over a byte limit is not decoded at all.
_FAR_OVER_FACTOR = 10
# Nor is an image with more pixels than this (Pillow's own default limit): a small file can declare a
# huge picture. One just under it is still decoded whole, and decoding and shrinking it add about 720 MB.
_MAX_PIXELS = 89_478_485
# Each shrinking round scales the sides by this much, for at most this many rounds.
_SHRINK_STEP = 0.7
_MAX_SHRINK_ROUNDS = 8
_JPEG_QUALITY = 85
# Images stay in the history and are sent again with every request, so fitted results are kept, up
# to this many and this many characters in all, for every client in the process.
_MAX_CACHE_ENTRIES = 128
_MAX_CACHE_CHARS = 64 * 1_048_576


@dataclass(frozen=True)
class ImageFit:
    """The result of fitting one image: the data URL to send, or a note to send in its place."""

    data_url: Optional[str] = None
    note: Optional[str] = None


# Kept in the cache for an image sent as it is, so the cache holds no copy of it.
_UNCHANGED = ImageFit()
_cache: OrderedDict[tuple[bytes, ImageLimits], ImageFit] = OrderedDict()
_cache_chars = 0
_cache_lock = threading.Lock()


def fit_image(data_url: str, limits: ImageLimits) -> ImageFit:
    """Fit the image ``data_url`` to ``limits``.

    Returns:
        ``data_url`` itself when it is within the limits, a new data URL when it had to change,
        or a note saying why it can't be sent.
    """
    key = (hashlib.sha256(data_url.encode("utf-8", "surrogatepass")).digest(), limits)
    with _cache_lock:
        fit = _cache.get(key)
        if fit is not None:
            _cache.move_to_end(key)
    if fit is None:
        fit = _fit(data_url, limits)
        _keep(key, fit)
    return ImageFit(data_url=data_url) if fit is _UNCHANGED else fit


def _keep(key: tuple[bytes, ImageLimits], fit: ImageFit) -> None:
    global _cache_chars
    size = _size(fit)
    if size > _MAX_CACHE_CHARS:
        return
    with _cache_lock:
        if key in _cache:
            return
        _cache[key] = fit
        _cache_chars += size
        while len(_cache) > _MAX_CACHE_ENTRIES or _cache_chars > _MAX_CACHE_CHARS:
            _cache_chars -= _size(_cache.popitem(last=False)[1])


def _size(fit: ImageFit) -> int:
    return len(fit.data_url or "") + len(fit.note or "")


def _clear_cache() -> None:
    global _cache_chars
    with _cache_lock:
        _cache.clear()
        _cache_chars = 0


def _fit(data_url: str, limits: ImageLimits) -> ImageFit:
    from PIL import Image, ImageOps

    raw = _decoded(data_url)
    if raw is None:
        return _note("its data is not a base64 image data URL")
    if _far_over(raw, data_url, limits):
        return _note(f"at {_megabytes(len(raw))} it is far over the provider's size limit")
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            probe.verify()
        image = Image.open(io.BytesIO(raw))
    except Image.DecompressionBombError:
        return _note("it has too many pixels to process")
    except Exception as exc:  # Pillow raises many types for bad data
        logger.debug("Tool image is not readable: %s", exc)
        return _note("its data is not a readable image")
    mime_type = Image.MIME.get(image.format or "", "")
    width, height = image.size
    if not width or not height:
        return _note("it has no pixels")
    if width * height > _MAX_PIXELS:
        return _note(f"at {width}x{height} pixels it has too many pixels to process")
    if limits.max_aspect_ratio and max(width, height) / min(width, height) > limits.max_aspect_ratio:
        return _note(
            f"at {width}x{height} pixels it is too long and thin for the provider "
            f"(at most {limits.max_aspect_ratio:g}:1)"
        )
    target = mime_type if mime_type in limits.formats else "image/png"
    scale = _first_scale(width, height, limits)
    if scale == 1 and target == mime_type and _bytes_fit(len(raw), len(data_url), limits):
        return _UNCHANGED
    try:
        image.load()
        # The new file carries no EXIF tags, so a photo stored turned (a phone's "rotate 90°") is turned upright.
        image = ImageOps.exif_transpose(image)
        width, height = image.size
        image = _with_encodable_mode(image, target)
        for _ in range(_MAX_SHRINK_ROUNDS):
            size = (max(1, round(width * scale)), max(1, round(height * scale)))
            encoded = _encoded(image if size == image.size else image.resize(size, Image.Resampling.LANCZOS), target)
            fitted = f"data:{target};base64,{base64.b64encode(encoded).decode('ascii')}"
            if _bytes_fit(len(encoded), len(fitted), limits):
                return ImageFit(data_url=fitted)
            scale *= _SHRINK_STEP
            if limits.min_side and min(width, height) * scale < limits.min_side:
                break
    except Exception as exc:  # truncated pixel data shows only when decoding
        logger.debug("Tool image could not be decoded: %s", exc)
        return _note("its data is not a readable image")
    return _note("it could not be made small enough for the provider")


def _decoded(data_url: str) -> Optional[bytes]:
    header, comma, payload = data_url.partition(",")
    if not comma or not header.startswith("data:image/") or not header.endswith(";base64"):
        return None
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None


def _far_over(raw: bytes, data_url: str, limits: ImageLimits) -> bool:
    return bool(
        (limits.max_bytes and len(raw) > limits.max_bytes * _FAR_OVER_FACTOR)
        or (limits.max_data_url_chars and len(data_url) > limits.max_data_url_chars * _FAR_OVER_FACTOR)
    )


def _bytes_fit(size: int, data_url_chars: int, limits: ImageLimits) -> bool:
    return (not limits.max_bytes or size <= limits.max_bytes) and (
        not limits.max_data_url_chars or data_url_chars <= limits.max_data_url_chars
    )


def _first_scale(width: int, height: int, limits: ImageLimits) -> float:
    """The scale that brings the sides within the pixel limits: below 1 shrinks, above 1 enlarges."""
    if limits.max_side and max(width, height) > limits.max_side:
        return limits.max_side / max(width, height)
    if limits.min_side and min(width, height) < limits.min_side:
        return limits.min_side / min(width, height)
    return 1


def _with_encodable_mode(image: Any, mime_type: str) -> Any:
    if mime_type == "image/jpeg":
        return image if image.mode in {"RGB", "L"} else image.convert("RGB")
    if image.mode in {"1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16"}:
        return image
    return image.convert("RGBA" if "A" in image.mode else "RGB")


def _encoded(image: Any, mime_type: str) -> bytes:
    buffer = io.BytesIO()
    if mime_type == "image/jpeg":
        image.save(buffer, format="JPEG", quality=_JPEG_QUALITY)
    else:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


def _note(reason: str) -> ImageFit:
    return ImageFit(note=f"[Image not sent: {reason}.]")


def _megabytes(size: int) -> str:
    return f"{size / 1_048_576:.1f} MB"
