# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tool images are fitted to the limits of the provider's rules row before they are sent."""

from __future__ import annotations

import base64
import io
import os
import struct
import zlib

import pytest
from PIL import Image, ImageFile

from openjiuwen.core.foundation.llm.utils import image_fit
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import ImageLimits
from openjiuwen.core.foundation.llm.utils.image_fit import fit_image


@pytest.fixture(autouse=True)
def _empty_cache():
    image_fit._clear_cache()
    yield
    image_fit._clear_cache()


def _data_url(raw: bytes, mime_type: str = "image/png") -> str:
    return f"data:{mime_type};base64,{base64.b64encode(raw).decode()}"


def _image(width: int, height: int, *, image_format: str = "PNG", noise: bool = False) -> bytes:
    if noise:
        picture = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    else:
        picture = Image.new("RGB", (width, height), (200, 30, 30))
    buffer = io.BytesIO()
    picture.save(buffer, format=image_format)
    return buffer.getvalue()


def _png_header_only(width: int, height: int) -> bytes:
    """A PNG that declares its size but carries no pixel data."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IEND", b"")


def _opened(data_url: str) -> Image.Image:
    header, _, payload = data_url.partition(",")
    raw = base64.b64decode(payload)
    picture = Image.open(io.BytesIO(raw))
    picture.load()
    assert header == f"data:{Image.MIME[picture.format]};base64"
    return picture


@pytest.mark.parametrize(
    ("raw", "mime_type", "limits"),
    [
        pytest.param(_image(64, 64, noise=True), "image/png", ImageLimits(max_bytes=4000), id="bytes"),
        pytest.param(_image(300, 100), "image/png", ImageLimits(max_side=120), id="side"),
        pytest.param(_image(20, 10, image_format="BMP"), "image/bmp", ImageLimits(), id="bmp"),
    ],
)
def test_images_over_the_row_limits_are_reencoded(raw, mime_type, limits):
    fit = fit_image(_data_url(raw, mime_type), limits)

    assert fit.note is None
    picture = _opened(fit.data_url)
    assert Image.MIME[picture.format] in limits.formats
    assert max(picture.size) <= (limits.max_side or max(picture.size))
    assert len(base64.b64decode(fit.data_url.partition(",")[2])) <= (limits.max_bytes or len(raw))


@pytest.mark.parametrize(
    ("data_url", "limits"),
    [
        pytest.param("data:image/png;base64,bm90IGFuIGltYWdl", ImageLimits(), id="broken"),
        pytest.param(_data_url(_png_header_only(9000, 9000)), ImageLimits(max_side=4096), id="header_only"),
        pytest.param(_data_url(_image(128, 128, noise=True)), ImageLimits(max_bytes=1000), id="far_over"),
    ],
)
def test_unreadable_images_become_a_short_note(monkeypatch, data_url, limits):
    decoded = []
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda picture: decoded.append(picture))

    fit = fit_image(data_url, limits)

    assert fit.data_url is None
    assert fit.note.startswith("[Image not sent: ") and len(fit.note) < 120
    assert decoded == [], "the image must not be decoded"


def test_a_turned_photo_stays_upright_when_shrunk():
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: stored landscape, shown turned 90 degrees clockwise
    buffer = io.BytesIO()
    Image.new("RGB", (400, 200), (200, 30, 30)).save(buffer, format="JPEG", exif=exif.tobytes())

    fit = fit_image(_data_url(buffer.getvalue(), "image/jpeg"), ImageLimits(max_side=300))

    assert _opened(fit.data_url).size == (150, 300)


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
@pytest.mark.parametrize(
    "size",
    [
        pytest.param((9500, 9500), id="over_the_cap"),
        pytest.param((14000, 14000), id="over_pillows_bomb_limit"),
    ],
)
def test_an_image_with_too_many_pixels_is_never_decoded(monkeypatch, size):
    buffer = io.BytesIO()
    Image.new("1", size).save(buffer, format="PNG")  # a valid picture in a small file
    decoded = []
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda picture: decoded.append(picture))

    fit = fit_image(_data_url(buffer.getvalue()), ImageLimits(max_side=6000))

    assert len(buffer.getvalue()) < 100_000
    assert fit.data_url is None
    assert "too many pixels" in fit.note
    assert decoded == [], "the image must not be decoded"


def test_an_image_within_the_limits_is_sent_unchanged(monkeypatch):
    data_url = _data_url(_image(320, 110))
    monkeypatch.setattr(Image.Image, "save", lambda *args, **kwargs: pytest.fail("the image was re-encoded"))

    fit = fit_image(data_url, ImageLimits(max_bytes=5_000_000, max_side=6000, min_side=11, max_aspect_ratio=200))

    assert fit.data_url is data_url


def test_the_cache_keeps_no_copy_of_an_image_sent_unchanged():
    data_url = _data_url(_image(320, 110))

    first = fit_image(data_url, ImageLimits(max_side=6000))
    again = fit_image(data_url, ImageLimits(max_side=6000))

    assert first.data_url is data_url and again.data_url is data_url
    assert [fit.data_url for fit in image_fit._cache.values()] == [None]


def test_the_cache_is_bounded_by_the_size_of_what_it_keeps(monkeypatch):
    limits = ImageLimits(max_side=120)
    colours = [(200, 30, 30), (30, 200, 30), (30, 30, 200)]
    urls = []
    for colour in colours:
        buffer = io.BytesIO()
        Image.new("RGB", (300, 100), colour).save(buffer, format="PNG")
        urls.append(_data_url(buffer.getvalue()))

    size = len(fit_image(urls[0], limits).data_url)
    monkeypatch.setattr(image_fit._cache, "max_size", 2 * size + size // 2)
    for url in urls[1:]:
        fit_image(url, limits)

    assert len(image_fit._cache) == 2, "the oldest result makes room"
    assert image_fit._cache.total_size == sum(len(fit.data_url) for fit in image_fit._cache.values())
    assert image_fit._cache.total_size <= 2 * size + size // 2
