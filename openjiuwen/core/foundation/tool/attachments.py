# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Helpers for tools that hand pictures, PDFs, audio and video to the model with their result.

A tool puts items under ``data["multimodal"]`` of its result. ReActAgent
shows each image to the model next to the call that made it; the request
builder fits it to the provider's limits. Files, audio and video go natively
where the provider takes them in a tool result, audio and video otherwise in a
user message after the tool results where the provider takes them there, and as
text or a note elsewhere.
:func:`make_tool_image` and :func:`make_tool_attachment` build one item and
:func:`tool_output_with_attachments` the whole result.
"""

from __future__ import annotations

import base64
import mimetypes
import posixpath
from typing import Any, Iterable, Mapping, Optional, Union

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.foundation.tool.file_text import extract_file_text
from openjiuwen.core.foundation.tool.pdf_text import extract_pdf_text
from openjiuwen.core.foundation.tool.schema import ToolOutput

# Item types besides "image": what the model gets when it can't take them is fixed per type.
ATTACHMENT_TYPES = ("file", "audio", "video")

# Leading bytes of the formats a tool image is recognised by when no MIME type is given.
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)
# Leading bytes of the other attachment types (WAV and MP4 are checked further in).
_ATTACHMENT_SIGNATURES = (
    (b"%PDF-", "application/pdf"),
    (b"ID3", "audio/mpeg"),
    (b"OggS", "audio/ogg"),
    (b"fLaC", "audio/flac"),
    (b"\x1aE\xdf\xa3", "video/webm"),
)
# Brands of an MP4 ``ftyp`` box that mean video, with the type each one is: MP4, also fragmented and
# newer (iso4 to iso6, dash), and 3GP. Other brands (M4A audio, HEIC pictures) stay unknown.
_MP4_VIDEO_BRANDS = {
    **dict.fromkeys(
        (b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ", b"dash"), "video/mp4"
    ),
    **dict.fromkeys((b"3gp4", b"3gp5", b"3gp6"), "video/3gpp"),
}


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


def make_tool_attachment(
    data: Union[bytes, bytearray, str],
    *,
    mime_type: Optional[str] = None,
    filename: Optional[str] = None,
    source: str = "tool",
    source_path: str = "",
    text: Optional[str] = None,
) -> dict[str, Any]:
    """Build one attachment item for a tool result: an image, a file (such as a PDF), audio or video.

    Where the provider takes the attachment in a tool result, it goes natively (in Responses mode, files on
    OpenAI, PDFs on OpenRouter, video on MiniMax). Audio and other video go in a user message after the tool
    results where the provider takes them there. Elsewhere a file goes as its text and audio or video as a
    note saying the model can't take it, so nothing is dropped silently.

    Args:
        data: The content as raw bytes, as base64 text, or as a ``data:...;base64,`` URL. Whitespace
            in text is removed, as in :func:`make_tool_image`. An http(s) URL is refused: the tool
            downloads the content itself.
        mime_type: The content's type, such as ``"application/pdf"`` or ``"audio/wav"``. Without it,
            a data URL keeps its own type, and raw bytes and base64 text are recognised by their
            first bytes (images, PDF, WAV, MP3 with an ID3 tag, OGG, FLAC, MP4 and 3GP video, WebM).
            Pass it for MKV, MOV and AVI video: MKV starts with the same bytes as WebM and would be
            typed as WebM, and MOV and AVI aren't recognised. Raw PCM audio (``audio/pcm``) goes as a
            note, since a tool can't give its sample rate: send WAV instead.
        filename: The file name the provider is given; by default the last part of ``source_path``.
        source: Who made the attachment, shown to the model with it.
        source_path: What the attachment is (a file path, a tool name), shown after ``source``.
        text: What the model reads where the file can't go natively. When not given, it is read from a
            PDF, a text or code file (UTF-8, or UTF-16 with a byte order mark, such as CSV, JSON or YAML)
            or a Word or Excel file (.docx, .xlsx), within the PDF text budget; other files without it get
            a note. A file read here that can't be read (a damaged or cut-off PDF, Word or Excel file, or
            text in another encoding) is marked ``unreadable`` and goes as a note on every row.
            A file, audio or video with no bytes is marked ``empty`` and goes as a note saying so on every row;
            ``text`` is ignored for it.

    Returns:
        The item, to put in the result's ``multimodal`` list (see :func:`tool_output_with_attachments`).
        An image gives the same item as :func:`make_tool_image`.

    Raises:
        BaseError: ``TOOL_ATTACHMENT_INVALID`` when the content or its type can't be used.
    """
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        mime = mime_type or _sniffed_attachment_type(raw[:16])
        encoded = base64.b64encode(raw).decode("ascii")
    elif isinstance(data, str):
        encoded = "".join(data.split())
        mime = mime_type
        if encoded.startswith("data:"):
            header, _, encoded = encoded.partition(",")
            mime = mime or header[len("data:"):].split(";")[0] or None
        elif encoded.startswith(("http://", "https://")):
            raise_error(
                StatusCode.TOOL_ATTACHMENT_INVALID,
                reason="an attachment URL is not downloaded; pass the bytes, base64 text or a data URL",
            )
        raw = _decoded(encoded)
        mime = mime or _sniffed_attachment_type(raw[:16])
    else:
        raise_error(
            StatusCode.TOOL_ATTACHMENT_INVALID,
            reason=f"an attachment must be bytes or text, got {type(data).__name__}",
        )
    mime = mime.lower()
    if mime.startswith("image/"):
        return make_tool_image(f"data:{mime};base64,{encoded}", source=source, source_path=source_path)
    item: dict[str, Any] = {
        "type": attachment_type(mime),
        "source": source,
        "source_path": source_path,
        "mime_type": mime,
        "filename": filename or _default_filename(source_path, mime),
        "data_url": f"data:{mime};base64,{encoded}",
    }
    if not raw:
        item["empty"] = True  # providers refuse an empty file, audio or video, so it is never sent natively
    elif text is None and mime == "application/pdf":
        try:
            text = extract_pdf_text(raw)
        except MemoryError:
            text = None  # the item is made once, so it gets the note
        if text is None:
            item["unreadable"] = True  # a provider refuses such a file, so it is never sent natively
    elif text is None:
        text = extract_file_text(raw, mime)
        if text is None:
            item["unreadable"] = True  # OpenAI refuses some such files, so none is sent natively
    if text and not item.get("empty"):
        item["text"] = text
    return item


def attachment_type(mime_type: str) -> str:
    """The item type for content of ``mime_type``: ``image``, ``audio``, ``video`` or ``file``."""
    kind = mime_type.split("/", 1)[0].lower()
    return kind if kind in ("image", "audio", "video") else "file"


def tool_result_attachments(tool_result: Any) -> list[dict[str, Any]]:
    """The file, audio and video items of a tool result (images are collected on their own).

    Items sit in ``data["multimodal"]`` of a ``ToolOutput`` or ``McpToolResult``, or in the
    ``multimodal`` list of a plain dict result. Only items with a ``data:`` URL count.
    """
    data = tool_result if isinstance(tool_result, dict) else getattr(tool_result, "data", None)
    items = data.get("multimodal") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if _is_attachment_item(item)]


def attachment_fallback(item: Mapping[str, Any], *, too_large: bool = False, reason: Optional[str] = None) -> str:
    """What the model reads in place of an attachment it can't take: a file's text, or a short note.

    ``too_large`` says the attachment is over the model's size limit, rather than of a kind it can't take;
    ``reason`` gives another reason it isn't attached.
    """
    kind = str(item.get("type") or "file")
    name = str(item.get("filename") or item.get("source_path") or "attachment")
    label = f"{name} ({item.get('mime_type') or 'unknown type'})"
    kinds = "files" if kind == "file" else kind
    if reason is None and too_large:
        reason = f"it's over this model's size limit for {kinds}"
    elif reason is None:
        reason = f"this model can't take {kinds} here"
    noun = {"file": "File", "audio": "Audio"}.get(kind, "Video")
    if item.get("empty"):
        return f"[{noun} {label} not attached: it's empty.]"
    if kind == "file" and item.get("unreadable"):
        return f"[File {label} not attached: it can't be read and may be damaged.]"
    if kind == "file" and item.get("text"):
        return f"[File {label} shown as its text: {reason}.]\n{item['text']}"
    if kind == "file":
        return f"[File {label} not attached: {reason}, and it has no text to show.]"
    return f"[{noun} {label} not attached: {reason}.]"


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
        attachments: Items from :func:`make_tool_image` or :func:`make_tool_attachment`.
        success: Whether the call succeeded.
        error: The error text of a failed call.
        **data: More fields for ``data``, for rails and hosts; the model doesn't read them. Images and
            other attachments go in ``attachments``, not in a ``multimodal`` field here.

    Returns:
        A ``ToolOutput`` whose ``data`` holds ``content``, the extra fields and, when there are
        attachments, the ``multimodal`` list.

    Raises:
        BaseError: ``TOOL_ATTACHMENT_INVALID`` when an attachment isn't an item from those helpers,
            or when ``data`` has a ``multimodal`` field.
    """
    if "multimodal" in data:
        raise_error(
            StatusCode.TOOL_ATTACHMENT_INVALID,
            reason="pass images and other attachments in attachments, not as a multimodal field",
        )
    items = [dict(item) for item in attachments]
    for item in items:
        is_image = item.get("type") == "image" and str(item.get("data_url") or "").startswith("data:image/")
        if not is_image and not _is_attachment_item(item):
            raise_error(
                StatusCode.TOOL_ATTACHMENT_INVALID,
                reason="an attachment must be an item from make_tool_image or make_tool_attachment",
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
    except ValueError:
        return raise_error(StatusCode.TOOL_ATTACHMENT_INVALID, reason="the image is not valid base64 text")


def _is_attachment_item(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and item.get("type") in ATTACHMENT_TYPES
        and str(item.get("data_url") or "").startswith("data:")
    )


def sniffed_attachment_type(data: bytes) -> Optional[str]:
    """Identify the attachment type from its first 12 bytes, or return None."""
    for signature, mime in _IMAGE_SIGNATURES + _ATTACHMENT_SIGNATURES:
        if data.startswith(signature):
            return mime
    if data[:4] == b"RIFF" and data[8:12] in (b"WEBP", b"WAVE"):
        return "image/webp" if data[8:12] == b"WEBP" else "audio/wav"
    if data[4:8] == b"ftyp" and data[8:12] in _MP4_VIDEO_BRANDS:
        return _MP4_VIDEO_BRANDS[data[8:12]]
    return None


def _sniffed_attachment_type(data: bytes) -> str:
    return sniffed_attachment_type(data) or raise_error(
        StatusCode.TOOL_ATTACHMENT_INVALID,
        reason="the attachment type is not recognised; pass mime_type",
    )


def _default_filename(source_path: str, mime_type: str) -> str:
    name = posixpath.basename(source_path.replace("\\", "/"))
    if "." in name:
        return name
    extension = ".wav" if mime_type == "audio/wav" else mimetypes.guess_extension(mime_type) or ""
    return f"{name or 'attachment'}{extension}"


def _decoded(encoded: str) -> bytes:
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError:
        return raise_error(StatusCode.TOOL_ATTACHMENT_INVALID, reason="the attachment is not valid base64 text")


def _data_url_mime_type(data_url: str) -> str:
    mime = data_url.partition(",")[0][len("data:"):].split(";")[0]
    if not mime.startswith("image/"):
        raise_error(StatusCode.TOOL_ATTACHMENT_INVALID, reason="a data URL must hold an image: data:image/...")
    return mime
