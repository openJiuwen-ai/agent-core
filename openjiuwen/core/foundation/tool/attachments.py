# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Helpers for tools that hand pictures to the model with their result.

A tool puts image items under ``data["multimodal"]`` of its result. ReActAgent
shows each image to the model next to the call that made it; the request
builder fits it to the provider's limits. :func:`make_tool_image` builds one
item and :func:`tool_output_with_attachments` the whole result.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any, Iterable, Mapping, Optional, Union

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.foundation.tool.schema import ToolOutput

# Metadata key of the user message in which ReActAgent shows the images of tool results.
# It maps the index of each image part, as a string, to the id of the call that made the image.
TOOL_IMAGE_CALL_IDS_METADATA = "_openjiuwen_tool_image_call_ids"

# Leading bytes of the formats a tool image is recognised by when no MIME type is given.
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def make_tool_image(
    image: Union[bytes, bytearray, str],
    *,
    mime_type: Optional[str] = None,
    source: str = "tool",
    source_path: str = "",
    keep_in_context: bool = True,
) -> dict[str, Any]:
    """Build one image item for a tool result.

    Args:
        image: The picture as raw bytes, as base64 text, or as a ``data:image/...;base64,`` URL.
            Whitespace in text, such as line breaks, is removed.
            An http(s) URL is refused: the tool downloads the picture itself.
        mime_type: The picture's type, such as ``"image/png"``. Without it, raw bytes and base64
            text are recognised by their first bytes (PNG, JPEG, GIF, WebP, BMP). A data URL
            keeps its own type.
        source: Who made the picture, shown to the model as "Image loaded from {source}: ...".
        source_path: What the picture is (a file path, a tool name), shown after ``source``.
        keep_in_context: False shows the picture to the model once: after the model has
            answered, later requests carry a short note in its place.

    Returns:
        The item, to put in the result's ``multimodal`` list (see :func:`tool_output_with_attachments`).

    Raises:
        BaseError: ``TOOL_ATTACHMENT_INVALID`` when the picture or its type can't be used.
    """
    if mime_type is not None and not str(mime_type).startswith("image/"):
        raise_error(StatusCode.TOOL_ATTACHMENT_INVALID, reason=f"mime_type must be an image type, got {mime_type!r}")
    if isinstance(image, (bytes, bytearray)):
        data = bytes(image)
        mime = mime_type or _sniffed_mime_type(data)
        data_url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    elif isinstance(image, str):
        # Base64 often comes in lines (base64.encodebytes, MIME); providers and the image check want it whole.
        text = "".join(image.split())
        if text.startswith("data:"):
            mime, data_url = _data_url_mime_type(text), text
        elif text.startswith(("http://", "https://")):
            raise_error(
                StatusCode.TOOL_ATTACHMENT_INVALID,
                reason="an image URL is not downloaded; pass the image bytes, base64 text or a data URL",
            )
        else:
            mime = mime_type or _sniffed_mime_type(_base64_prefix(text))
            data_url = f"data:{mime};base64,{text}"
    else:
        raise_error(
            StatusCode.TOOL_ATTACHMENT_INVALID,
            reason=f"an image must be bytes or text, got {type(image).__name__}",
        )
    item: dict[str, Any] = {
        "type": "image",
        "source": source,
        "source_path": source_path,
        "mime_type": mime,
        "data_url": data_url,
    }
    if not keep_in_context:
        item["keep_in_context"] = False
    return item


def tool_output_with_attachments(
    content: str,
    attachments: Iterable[Mapping[str, Any]],
    *,
    success: bool = True,
    error: Optional[str] = None,
    **data: Any,
) -> ToolOutput:
    """Build a tool result that carries attachments for the model.

    Args:
        content: The text the model reads as the tool's result.
        attachments: Items from :func:`make_tool_image`.
        success: Whether the call succeeded.
        error: The error text of a failed call.
        **data: More fields for ``data``, for rails and hosts; the model doesn't read them. Images go
            in ``attachments``, not in a ``multimodal`` field here.

    Returns:
        A ``ToolOutput`` whose ``data`` holds ``content``, the extra fields and, when there are
        attachments, the ``multimodal`` list.

    Raises:
        BaseError: ``TOOL_ATTACHMENT_INVALID`` when an attachment isn't an image item, or when
            ``data`` has a ``multimodal`` field.
    """
    if "multimodal" in data:
        raise_error(
            StatusCode.TOOL_ATTACHMENT_INVALID,
            reason="pass images in attachments, not as a multimodal field",
        )
    items = [dict(item) for item in attachments]
    for item in items:
        if item.get("type") != "image" or not str(item.get("data_url") or "").startswith("data:image/"):
            raise_error(
                StatusCode.TOOL_ATTACHMENT_INVALID,
                reason="an attachment must be an image item from make_tool_image",
            )
    payload: dict[str, Any] = {"content": content, **data}
    if items:
        payload["multimodal"] = items
    return ToolOutput(success=success, data=payload, error=error)


def _sniffed_mime_type(data: bytes) -> str:
    for signature, mime in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return raise_error(
        StatusCode.TOOL_ATTACHMENT_INVALID,
        reason="the image type is not recognised; pass mime_type",
    )


def _base64_prefix(text: str) -> bytes:
    """The first bytes of base64 ``text``, enough to recognise the image type."""
    try:
        return base64.b64decode(text[:16], validate=True)
    except (binascii.Error, ValueError):
        return raise_error(StatusCode.TOOL_ATTACHMENT_INVALID, reason="the image is not valid base64 text")


def _data_url_mime_type(data_url: str) -> str:
    mime = data_url.partition(",")[0][len("data:"):].split(";")[0]
    if not mime.startswith("image/"):
        raise_error(StatusCode.TOOL_ATTACHMENT_INVALID, reason="a data URL must hold an image: data:image/...")
    return mime
