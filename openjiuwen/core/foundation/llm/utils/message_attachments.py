# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Files, audio and video in model messages (design D-10).

Each type goes natively where the provider documents it, and has one fixed fallback elsewhere:
a file goes as its text (PDFs, text and code, Word and Excel) or a note, audio and video as a note.
Nothing is dropped silently.

- A tool's attachments: :func:`add_tool_attachments` writes the fallback into the tool message's
  text, which is what Chat mode and most Responses providers get, and, where the model sends them
  (:func:`tool_attachment_rules`), keeps the files and videos in the message's metadata, with the data
  of those the row sends. :func:`tool_output_with_files` swaps the text for the file or video where the
  rules row takes its type in tool results: OpenAI's file types on OpenAI and the ChatGPT login, PDFs on
  OpenRouter, video on MiniMax. No provider in scope documents audio in tool results, so a tool's audio,
  and its video where the row takes none there, goes in a user message after the run of tool outputs
  where the row and model take it in user messages (:func:`tool_output_with_followup`).
- A user's attachments in Responses mode: :func:`user_attachment_part` sends a file, audio or video
  part natively where the rules row takes it, and as text or a note elsewhere; a file given by URL
  or ID goes as it is. A PDF is opened on every row, as a tool's is, and one that can't be read goes
  as a note. Opening it takes time, so the client builds such a request off the event loop
  (:func:`reads_user_files`).
- A file, audio or video over the row's size limits (``attachment_limits``) goes as text or a note too,
  and so do a request's oldest files or videos when all it sends are over the row's limits for one
  request (:func:`within_request_limits`).
- Logs, LLM_INPUT callbacks and an agent's observations leave the stored files out (:func:`without_tool_attachments`,
  :func:`observation_dump`); the history keeps them.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
from typing import TYPE_CHECKING, Any, Callable, Optional, TypeVar, Union

from openjiuwen.core.foundation.llm.reasoning import resolve_reasoning_protocol
from openjiuwen.core.foundation.llm.schema.config import LLMApiMode
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_ATTACHMENTS_METADATA
from openjiuwen.core.foundation.llm.utils.bounded_cache import BoundedCache
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import resolve_responses_rules
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import ToolMediaClip
from openjiuwen.core.foundation.tool.attachments import (
    attachment_fallback,
    sniffed_attachment_type,
    tool_result_attachments,
)
from openjiuwen.core.foundation.tool.pdf_text import extract_pdf_text

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm.utils.endpoint_profiles import AttachmentLimits, ResponsesEndpointRules
    from openjiuwen.core.foundation.llm.utils.responses_plan import ResponsesRequestPlan

# What a tool message keeps of each attachment item; its text or note is in the message already.
_STORED_FILE_KEYS = ("type", "mime_type", "filename", "data_url", "source", "source_path")
# Audio formats every provider in scope takes as input_audio.
_AUDIO_FORMATS = {"wav": "audio/wav", "mp3": "audio/mpeg"}
# OpenAI's audio_url (the "url" audio_part) also takes these, each "with the media type that matches the file
# format" (https://developers.openai.com/api/docs/guides/audio-understanding, read 14 Dec 2026). PCM also
# needs its sample rate, which only OpenAI's format object carries: {"type": "audio/pcm", "sample_rate": 16000},
# "an integer from 8,000 to 48,000 Hz".
_URL_AUDIO_FORMATS = {
    **_AUDIO_FORMATS, "m4a": "audio/mp4", "webm": "audio/webm", "ogg": "audio/ogg", "pcm": "audio/pcm",
}
_URL_AUDIO_NAMES = "WAV, MP3, M4A, WebM, OGG and PCM"
# The format name of each audio MIME type a data URL or a format object may carry.
_AUDIO_TYPE_FORMATS = {
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav", "audio/mpeg": "mp3", "audio/mp3": "mp3",
    "audio/mp4": "m4a", "audio/webm": "webm", "audio/ogg": "ogg", "audio/pcm": "pcm",
}
# A user message is sent again with every request, so each PDF's text is kept, keyed by the PDF's
# digest, for every client in the process. A text keeps to pdf_text's budget (about 100,000
# characters) but for its first page, which is kept whole; a text over the cache's size is read
# again each time. A PDF that can't be read is kept as _UNREADABLE.
_PDF_TEXTS: BoundedCache[str] = BoundedCache(max_entries=32, max_size=4 * 1_048_576, size=len)
# Never a PDF's text, which is "" or starts with a page heading.
_UNREADABLE = "\0"
_NEWER_VIDEOS = "newer videos use up this model's limit for one request"
# A tool audio's note after OpenAI refused the request as audio_too_large (see ToolMediaClip).
_AUDIO_OVER_LIMIT = "the request's audio is over this model's limit"
_Built = TypeVar("_Built")


@dataclasses.dataclass
class RequestBudget:
    """The files, or the videos, one request sends natively, counted against the row's limits for all of them.

    ``limit`` caps their total size and ``max_count`` their number; None is no cap. ``over`` is how many of
    the oldest go as their text or a note instead (see :func:`within_request_limits`); ``sizes`` holds each
    one's size as it is counted, oldest first.
    """

    limit: Optional[int] = None
    max_count: Optional[int] = None
    over: int = 0
    sizes: list[int] = dataclasses.field(default_factory=list)

    def keeps(self, size: int) -> bool:
        """Count the next one the request would send natively; False when it is one of the oldest left out."""
        self.sizes.append(size)
        return len(self.sizes) > self.over

    def items_over(self) -> int:
        """How many of the oldest counted don't fit in the limits, the newest kept first."""
        total = 0
        for index in range(len(self.sizes) - 1, -1, -1):
            total += self.sizes[index]
            too_many = self.max_count is not None and len(self.sizes) - index > self.max_count
            if too_many or (self.limit is not None and total > self.limit):
                return index + 1
        return 0


def within_request_limits(
    build: Callable[[Optional[ResponsesRequestPlan]], _Built], plan: Optional[ResponsesRequestPlan]
) -> _Built:
    """``build(plan)``, the request's input, with what it sends natively kept to the row's limits for one request.

    Where the row has them, the files (``max_request_file_bytes``) and the videos (``max_request_videos``,
    ``max_request_video_chars``) are counted as the input is built, earlier turns included. When either is
    over, the input is built again: the newest are kept while they fit, and the older ones go as their
    text or a note saying why. Files given by a link or an ID have no bytes to count; a video link counts
    as one video.
    """
    limits = plan.rules.attachment_limits if plan is not None else None
    caps = _request_caps(limits) if limits is not None else {}
    if not caps:
        return build(plan)
    counted = {name: RequestBudget(*cap) for name, cap in caps.items()}
    built = build(dataclasses.replace(plan, **counted))
    over = {name: budget.items_over() for name, budget in counted.items()}
    if not any(over.values()):
        return built
    return build(dataclasses.replace(plan, **{name: RequestBudget(*caps[name], over=over[name]) for name in caps}))


def _request_caps(limits: AttachmentLimits) -> dict[str, tuple[Optional[int], Optional[int]]]:
    """The plan's budget fields the row limits, each with its size cap and count cap."""
    caps = {
        "file_budget": (limits.max_request_file_bytes, None),
        "video_budget": (limits.max_request_video_chars, limits.max_request_videos),
    }
    return {name: cap for name, cap in caps.items() if cap != (None, None)}


def add_tool_attachments(
    tool_message: Any, tool_result: Any, *, keep: Union[bool, ResponsesEndpointRules] = True
) -> None:
    """Give ``tool_message`` the file, audio and video attachments of ``tool_result``.

    The message's text gets what the model reads in place of each one (see ``attachment_fallback``).
    They are also kept in its metadata, each with that text, for :func:`tool_output_with_files` and
    :func:`tool_output_with_followup`.
    ``keep`` says which, and which keep their data, the part a provider is sent:

    - a rules row (see :func:`tool_attachment_rules`): files where it takes files in tool results, each
      with its data if the row takes its type there; videos where it takes video there, the same way, or
      base64 video in user messages; audio where it takes audio in user messages, for any of its models;
    - True: all of them with their data; the rules row decides what is sent when a request is built;
    - False, as in Chat mode: none. The data is kept nowhere, so a model that takes them later gets the text.

    A file that can't be read (``unreadable``), or an attachment with no bytes (``empty``), isn't kept,
    since a provider would refuse it. A message that already has them is left as it is.
    """
    items = tool_result_attachments(tool_result)
    if tool_message is None or not items:
        return
    fallbacks = [attachment_fallback(item) for item in items]
    text = "\n\n".join(fallbacks)
    content = tool_message.content
    if isinstance(content, list):
        if {"type": "text", "text": text} in content:
            return
        tool_message.content = [*content, {"type": "text", "text": text}]
    else:
        if text in str(content or ""):
            return
        tool_message.content = f"{content}\n\n{text}" if content else text
    kept = []
    for item, fallback in zip(items, fallbacks):
        entry = _kept_entry(item, keep)
        if entry is not None:
            kept.append({**entry, "fallback": fallback})
    if kept:
        tool_message.metadata = {**tool_message.metadata, OPENJIUWEN_TOOL_ATTACHMENTS_METADATA: kept}


def tool_attachment_rules(config: Any) -> Optional[ResponsesEndpointRules]:
    """The rules row of a model of client config ``config``, which says which tool attachments it sends natively.

    The row in Responses mode (``api_mode="responses"`` or the ChatGPT login), for
    :func:`add_tool_attachments`; None in Chat mode and without a config.
    """
    if resolve_reasoning_protocol(config) != LLMApiMode.Responses.value:
        return None
    return resolve_responses_rules(config)


def observation_dump(tool_message: Any) -> dict[str, Any]:
    """``tool_message`` as JSON for an agent's observations: without its files, whose text stays in its content."""
    return tool_message.model_dump(mode="json", exclude={"metadata": {OPENJIUWEN_TOOL_ATTACHMENTS_METADATA}})


def without_tool_attachments(messages: Any) -> Any:
    """Return messages for logs and callbacks with the tool text intact and the stored files removed.

    Takes one message (object or dict), a list of them, or anything else. A message that holds the
    key is copied, so the caller's messages never change.
    """
    if isinstance(messages, list):
        return [without_tool_attachments(message) for message in messages]
    if isinstance(messages, dict):
        metadata = messages.get("metadata")
    else:
        metadata = getattr(messages, "metadata", None)
    if not isinstance(metadata, dict) or OPENJIUWEN_TOOL_ATTACHMENTS_METADATA not in metadata:
        return messages
    rest = {key: value for key, value in metadata.items() if key != OPENJIUWEN_TOOL_ATTACHMENTS_METADATA}
    if isinstance(messages, dict):
        return {**messages, "metadata": rest}
    return messages.model_copy(update={"metadata": rest})


def tool_output_with_files(
    item: dict[str, Any],
    message: dict[str, Any],
    plan: ResponsesRequestPlan,
) -> dict[str, Any]:
    """``item``, the ``function_call_output`` of tool message ``message``, with its files and videos sent natively.

    Only those of the types the rules row takes in tool results (``tool_result_files``, ``tool_result_video``).
    Each one's text or note in the output is swapped for a label and an ``input_file`` or ``input_video``
    part. One whose text isn't in the output (changed since, by a context processor say) is left as text,
    and so is one over the row's size limits, with a note saying so. A file or video of a type the row
    doesn't take keeps its text or a note, saying the model can't take this type here.
    """
    metadata = message.get("metadata")
    kept = metadata.get(OPENJIUWEN_TOOL_ATTACHMENTS_METADATA) if isinstance(metadata, dict) else None
    text = item.get("output")
    rules = plan.rules
    takes = rules.tool_result_files or rules.tool_result_video
    if not takes or not isinstance(kept, list) or not isinstance(text, str):
        return item
    native: list[dict[str, Any]] = []
    for file in kept:
        if not isinstance(file, dict) or not _fallback_in(file, text):
            continue
        if file.get("type") == "video":
            if rules.tool_result_video:
                text = _with_native_video(file, text, plan, native)
        elif file.get("type") == "file" and rules.tool_result_files:
            text = _with_native_file(file, text, plan, native)
    if not native:
        return {**item, "output": text}
    output = [{"type": "input_text", "text": text}] if text else []
    return {**item, "output": output + native}


def tool_output_with_followup(
    item: dict[str, Any],
    message: dict[str, Any],
    plan: ResponsesRequestPlan,
) -> tuple[dict[str, Any], list[ToolMediaClip]]:
    """``item``, the ``function_call_output`` of tool message ``message``, and its audio and video that go in a
    user message after the run of tool outputs.

    No provider in scope documents audio in a tool result, and video goes there only on MiniMax (see
    :func:`tool_output_with_files`), but rows that take them in user messages take them after the tool
    results. There each one's note in the output says it is in the message after the tool results, and
    the parts are its label and its part in the row's user-message shape. One the row or model can't take
    there (its format or size, say) keeps a note saying why; elsewhere the note stays as it is. Each clip
    keeps its stored note, for a provider that refuses it after all (see :class:`ToolMediaFollowup`).
    """
    metadata = message.get("metadata")
    kept = metadata.get(OPENJIUWEN_TOOL_ATTACHMENTS_METADATA) if isinstance(metadata, dict) else None
    text = item.get("output")
    if not isinstance(kept, list) or not isinstance(text, str):
        return item, []
    rules = plan.rules
    clips: list[ToolMediaClip] = []
    for stored in kept:
        if not isinstance(stored, dict) or not _fallback_in(stored, text):
            continue
        kind = stored.get("type")
        name = stored.get("filename") or stored.get("source_path")
        data_url = str(stored.get("data_url") or "")
        if not data_url:
            continue  # kept for another model without its data: its note stays
        if kind == "audio" and _takes(rules.audio, plan.model):
            mime_type = str(stored.get("mime_type") or "")
            audio_format = _AUDIO_TYPE_FORMATS.get(mime_type) or mime_type.partition("/")[2]
            part = _user_audio_part({"type": "input_audio", "input_audio": {"data": data_url, "format": audio_format}},
                                    plan, name=name)
        elif kind == "video" and not rules.tool_result_video and _takes(rules.video, plan.model):
            part = _user_video_part({"type": "input_video", "video_url": data_url}, plan, name=name)
        else:
            continue
        if part.get("type") == "input_text":  # a note saying why it can't go
            text = text.replace(stored["fallback"], part["text"], 1)
            continue
        noun = "Audio" if kind == "audio" else "Video"
        pointer = f"[{noun} {name} ({stored.get('mime_type')}) attached in the message after the tool results.]"
        text = text.replace(stored["fallback"], pointer, 1)
        label = {"type": "input_text", "text": f"{_loaded_label(noun, stored)}, returned by call {item.get('call_id')}"}
        over_limit = attachment_fallback(stored, reason=_AUDIO_OVER_LIMIT) if kind == "audio" else ""
        call_id = str(item.get("call_id"))
        clips.append(ToolMediaClip(call_id, kind, pointer, stored["fallback"], (label, part), over_limit))
    return {**item, "output": text}, clips


def user_attachment_part(part: Any, plan: ResponsesRequestPlan) -> Optional[dict[str, Any]]:
    """The Responses part for a file, audio or video part of a user message; None for any other part.

    Native where the rules row takes it, otherwise an ``input_text`` with the file's text or a note.
    """
    if not isinstance(part, dict):
        return None
    part_type = part.get("type")
    if part_type in ("file", "input_file"):
        return _user_file_part(part, plan)
    if part_type == "input_audio":
        return _user_audio_part(part, plan)
    if part_type in ("video_url", "input_video"):
        return _user_video_part(part, plan)
    return None


def user_image_part(image: dict[str, Any], plan: ResponsesRequestPlan) -> dict[str, Any]:
    """A user message's ``input_image`` part, whatever shape it came in; on a row that takes only base64
    images, a note when it holds a link.
    """
    image_url = image.get("image_url")
    url = image_url.get("url") if isinstance(image_url, dict) else image_url
    if plan.rules.images_need_data_url and isinstance(url, str) and url.startswith(("http://", "https://")):
        return _note("[Image not attached: this model takes only base64 images, not links.]")
    return image


def reads_user_files(messages: Any) -> bool:
    """Whether building a request reads a user file: true when a user message has a file part.

    :func:`user_attachment_part` opens every PDF, on rows that take files to see that it can be read,
    and elsewhere for its text.
    """
    if not isinstance(messages, list):
        return False
    for message in messages:
        is_dict = isinstance(message, dict)
        role = message.get("role") if is_dict else getattr(message, "role", None)
        content = message.get("content") if is_dict else getattr(message, "content", None)
        if role != "user" or not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("file", "input_file"):
                return True
    return False


def _kept_entry(item: dict[str, Any], keep: Union[bool, ResponsesEndpointRules]) -> Optional[dict[str, Any]]:
    """What a tool message keeps of attachment ``item`` with ``keep`` (see :func:`add_tool_attachments`), or None."""
    kind = item.get("type")
    if keep is False or item.get("unreadable") or item.get("empty"):
        return None
    if kind not in ("file", "audio", "video"):
        return None
    entry = {key: item[key] for key in _STORED_FILE_KEYS if key in item}
    if keep is True:
        return entry
    if kind == "audio":
        # Its format is checked when the request is built, for the model then.
        return entry if keep.audio else None
    if kind == "video" and not keep.tool_result_video:
        # Only base64 video comes from a tool, so a row that takes only video links keeps none.
        return entry if keep.video and not keep.video_needs_link else None
    types = keep.tool_result_files if kind == "file" else keep.tool_result_video
    if not types:
        return None
    if entry.get("mime_type") not in types:
        entry.pop("data_url", None)  # a type the row doesn't take: its text or note says so
    return entry


def _with_native_file(
    file: dict[str, Any], text: str, plan: ResponsesRequestPlan, native: list[dict[str, Any]]
) -> str:
    """``text`` with stored ``file``'s text or note swapped for its label and ``input_file`` part, added to ``native``.

    A file of a type the row doesn't take in tool results keeps its text or a note, saying so, and one over the
    row's size limits keeps its text with a note saying that. One of a type it takes but kept without its data
    (stored for another model) is left as it is.
    """
    rules = plan.rules
    fallback = file["fallback"]
    file_text = fallback.partition("\n")[2]  # what follows the note line: the file's text, if it has any
    mime_type = file.get("mime_type")
    if mime_type not in rules.tool_result_files:
        note = attachment_fallback({**file, "text": file_text}, reason="this model can't take this type of file here")
        return text.replace(fallback, note, 1)
    data_url = str(file.get("data_url") or "")
    if not data_url.startswith(f"data:{mime_type}"):
        return text
    if _file_too_large(data_url, rules) or not _fits_request(data_url, plan):
        return text.replace(fallback, attachment_fallback({**file, "text": file_text}, too_large=True), 1)
    native.append({"type": "input_text", "text": _loaded_label("File", file)})
    native.append(_input_file(file.get("filename"), data_url, rules))
    return _without_fallback(text, fallback)


def _with_native_video(
    video: dict[str, Any], text: str, plan: ResponsesRequestPlan, native: list[dict[str, Any]]
) -> str:
    """``text`` with stored ``video``'s note swapped for its label and ``input_video`` part, added to ``native``.

    A video of a type the row doesn't take in tool results, over its size limit, or left out by its limits
    for one request, keeps a note saying so.
    """
    rules = plan.rules
    fallback = video["fallback"]
    data_url = str(video.get("data_url") or "")
    if video.get("mime_type") not in rules.tool_result_video or not data_url.startswith("data:video/"):
        note = attachment_fallback(video, reason="this model can't take this type of video here")
        return text.replace(fallback, note, 1)
    if _media_too_large(rules, data_url):
        return text.replace(fallback, attachment_fallback(video, too_large=True), 1)
    if not _fits(plan.video_budget, len(data_url)):
        return text.replace(fallback, attachment_fallback(video, reason=_NEWER_VIDEOS), 1)
    native.append({"type": "input_text", "text": _loaded_label("Video", video)})
    native.append({"type": "input_video", "video_url": data_url})
    return _without_fallback(text, fallback)


def _without_fallback(text: str, fallback: str) -> str:
    """The tool output ``text`` without an attachment's ``fallback``, and the blank line before it."""
    separated = f"\n\n{fallback}"
    return text.replace(separated, "", 1) if separated in text else text.replace(fallback, "", 1)


def _loaded_label(noun: str, stored: dict[str, Any]) -> str:
    """The label sent before a tool's attachment ``stored``, such as "File loaded from reports: /data/q3.pdf"."""
    source_path = stored.get("source_path") or stored.get("filename") or noun.lower()
    return f"{noun} loaded from {stored.get('source') or 'tool'}: {source_path}"


def _fallback_in(stored: dict[str, Any], text: str) -> bool:
    """Whether the text or note of a tool's stored file or video ``stored`` is in the tool output ``text``."""
    fallback = stored.get("fallback")
    return isinstance(fallback, str) and bool(fallback) and fallback in text


def _user_file_part(part: dict[str, Any], plan: ResponsesRequestPlan) -> dict[str, Any]:
    rules = plan.rules
    fields = part.get("file") if part.get("type") == "file" and isinstance(part.get("file"), dict) else part
    filename = fields.get("filename")
    data = fields.get("file_data")
    file_data = _without_whitespace(data) if isinstance(data, str) else ""
    if not file_data or (file_data.startswith("data:") and file_data.endswith(",")):
        # An ID or URL works even on rows that don't take inline files. Never send an input_file
        # with just a name, or let blank file_data mask a reference.
        reference = {
            key: fields[key] for key in ("file_id", "file_url")
            if isinstance(fields.get(key), str) and fields[key].strip()
        }
        if not reference:
            empty = {"type": "file", "filename": filename, "mime_type": _data_url_type(file_data), "empty": True}
            return _note(attachment_fallback(empty))
        if part.get("type") == "input_file" and rules.file_names:
            extra = {key: value for key, value in part.items() if key not in ("file_data", "file_id", "file_url")}
            return {**extra, **reference}
        return {"type": "input_file", **reference}
    mime_type = _file_type(file_data)
    text = _pdf_text(file_data) if mime_type == "application/pdf" else ""
    if text is None:
        # Providers refuse such a PDF ("badly formatted or corrupted"), and the history would resend it,
        # so it goes as a note on every row, as a tool's does. Checked first, so it doesn't count in
        # the request's file budget.
        unreadable = {"type": "file", "filename": filename, "mime_type": mime_type, "unreadable": True}
        return _note(attachment_fallback(unreadable))
    too_large = _file_too_large(file_data, rules) or (rules.user_files and not _fits_request(file_data, plan))
    if rules.user_files and not too_large:
        if part.get("type") == "input_file" and rules.file_names and not _is_bare(file_data):
            return {**part, "file_data": file_data}
        return _input_file(filename, file_data, rules, mime_type)
    item = {"type": "file", "filename": filename, "mime_type": mime_type or None, "text": text}
    return _note(attachment_fallback(item, too_large=too_large))


def _user_audio_part(part: dict[str, Any], plan: ResponsesRequestPlan, *, name: Optional[str] = None) -> dict[str, Any]:
    """The row's ``input_audio`` part for audio ``part``, or a note; one about its format or size names it ``name``."""
    nested = part.get("input_audio") if isinstance(part.get("input_audio"), dict) else part
    # Chat names the format ("wav"); OpenAI's Responses API gives an object with its MIME type.
    format_object = nested.get("format") if isinstance(nested.get("format"), dict) else None
    if format_object:
        given_type = str(format_object.get("type") or "").lower()
        declared = _AUDIO_TYPE_FORMATS.get(given_type, given_type.partition("/")[2])
    else:
        declared = str(nested.get("format") or "").lower()
    data = _without_whitespace(str(nested.get("data") or ""))
    audio_url = nested.get("audio_url")
    if isinstance(audio_url, str) and audio_url.startswith("data:"):
        audio_url = _without_whitespace(audio_url)  # a link goes as it is
    file_id = nested.get("file_id")
    # A data URL's own type wins over the declared format when it's a known one: it describes the bytes,
    # and OpenAI refuses a "declared audio format" that doesn't match it.
    url_type = _data_url_type(data or str(audio_url or ""))
    audio_format = _AUDIO_TYPE_FORMATS.get(url_type) or declared
    data = data.partition(",")[2] if data.startswith("data:") else data
    mime_type = _URL_AUDIO_FORMATS.get(audio_format, f"audio/{audio_format or 'unknown'}")
    url_row = plan.rules.audio_part == "url"
    label = f"Audio {name or 'attachment'} ({mime_type})"
    if not _takes(plan.rules.audio, plan.model):
        return _note(attachment_fallback({"type": "audio", "mime_type": mime_type}))
    if file_id and not any((data, audio_url, url_row)):
        return _note(f"[Audio attachment ({mime_type}) not attached: audio given by a file ID can't be sent here.]")
    if (audio_format or not file_id) and audio_format not in (_URL_AUDIO_FORMATS if url_row else _AUDIO_FORMATS):
        names = _URL_AUDIO_NAMES if url_row else "WAV and MP3"
        return _note(f"[{label} not attached: only {names} audio can be sent here.]")
    rate = format_object.get("sample_rate") if format_object else None
    good_rate = isinstance(rate, int) and 8000 <= rate <= 48000  # True is 1, so a bool is out of range too
    if audio_format == "pcm" and not good_rate:
        return _note(f"[{label} not attached: PCM audio needs its sample rate, from 8,000 to 48,000 Hz.]")
    # Rebuilt from the type settled on: OpenAI takes only its own type names, and refuses a sample rate
    # on an encoded format ("Encoded audio must not specify a sample rate").
    rebuilt = {"type": mime_type, **({"sample_rate": rate} if audio_format == "pcm" else {})}
    kept_format = {"format": rebuilt} if format_object else {}
    if file_id and not data and not audio_url:
        # OpenAI documents an uploaded file as {"type": "input_audio", "file_id": "file-abc123"}.
        return {"type": "input_audio", "file_id": file_id, **kept_format}
    # Measured as the data URL that is sent, without building it.
    too_large = bool(data) and _media_too_large(plan.rules, "data:", mime_type, ";base64,", data)
    if not data and isinstance(audio_url, str) and audio_url.startswith("data:"):
        too_large = _media_too_large(plan.rules, audio_url)
    if too_large:
        return _note(attachment_fallback({"type": "audio", "mime_type": mime_type, "filename": name}, too_large=True))
    if not data and not audio_url:
        return _note(f"[Audio attachment ({mime_type}) not attached: it holds no audio data or link.]")
    if plan.rules.audio_part == "flat":
        source = {"audio_url": audio_url} if audio_url and not data else {"data": f"data:{mime_type};base64,{data}"}
        return {"type": "input_audio", "format": audio_format, **source}
    if url_row and (data or str(audio_url).startswith("data:")):
        if data or url_type != mime_type:  # an alias such as audio/x-wav goes as OpenAI's own name
            source = f"data:{mime_type};base64,{data or audio_url.partition(',')[2]}"
        else:
            source = audio_url
        return {"type": "input_audio", "audio_url": source, **kept_format}
    if not data and str(audio_url).startswith("data:"):
        data = audio_url.partition(",")[2]  # OpenAI's audio_url goes in the row's own shape, as Chat's data does
    if not data:
        return _note(f"[Audio attachment ({mime_type}) not attached: only base64 audio can be sent here, not links.]")
    return {"type": "input_audio", "input_audio": {"data": data, "format": audio_format}}


def _user_video_part(part: dict[str, Any], plan: ResponsesRequestPlan, *, name: Optional[str] = None) -> dict[str, Any]:
    """The row's ``input_video`` part for video ``part``, or a note; one about its size names it ``name``."""
    video_url = part.get("video_url")
    url = video_url.get("url") if isinstance(video_url, dict) else video_url
    if isinstance(url, str) and url.startswith("data:"):
        url = _without_whitespace(url)  # a link goes as it is
    mime_type = _data_url_type(url) if isinstance(url, str) else ""
    if not _takes(plan.rules.video, plan.model) or not isinstance(url, str) or not url:
        return _note(attachment_fallback({"type": "video", "mime_type": mime_type or None}))
    if mime_type and plan.rules.video_needs_link:
        return _note(f"[Video attachment ({mime_type}) not attached: only video links can be sent here, not base64.]")
    if mime_type and _media_too_large(plan.rules, url):
        return _note(attachment_fallback({"type": "video", "mime_type": mime_type, "filename": name}, too_large=True))
    if not _fits(plan.video_budget, len(url) if url.startswith("data:") else 0):
        return _note(attachment_fallback({"type": "video", "mime_type": mime_type or None}, reason=_NEWER_VIDEOS))
    return {"type": "input_video", "video_url": url}


def _input_file(filename: Any, data_url: str, rules: ResponsesEndpointRules, mime_type: str = "") -> dict[str, Any]:
    """An ``input_file`` part in the row's shape: a data URL, with the filename where the row takes one.

    Bare base64 is wrapped in a data URL of ``mime_type``, the type its first bytes show (see ``_file_type``).
    """
    if _is_bare(data_url):
        data_url = f"data:{mime_type or 'application/octet-stream'};base64,{data_url}"
    named = {"filename": str(filename)} if filename and rules.file_names else {}
    return {"type": "input_file", **named, "file_data": data_url}


def _file_too_large(file_data: str, rules: ResponsesEndpointRules) -> bool:
    """Whether base64 ``file_data`` (a data URL or bare) is over the row's file size limit."""
    limit = rules.attachment_limits.max_file_bytes if rules.attachment_limits else None
    return limit is not None and _file_bytes(file_data) > limit


def _fits_request(file_data: str, plan: ResponsesRequestPlan) -> bool:
    """Whether a file the request would send natively stays native, counting it (see ``RequestBudget``)."""
    return _fits(plan.file_budget, _file_bytes(file_data))


def _fits(budget: Optional[RequestBudget], size: int) -> bool:
    """Whether the next one of ``size`` the request would send natively stays native, counting it in ``budget``."""
    return budget is None or budget.keeps(size)


def _file_bytes(file_data: str) -> int:
    """The size of base64 ``file_data`` (a data URL or bare), counted from its length.

    Whitespace in the base64 makes it a little high.
    """
    payload_chars = len(file_data) - file_data.find(",") - 1 if file_data.startswith("data:") else len(file_data)
    padding = 2 if file_data.endswith("==") else int(file_data.endswith("="))
    return payload_chars * 3 // 4 - padding


def _media_too_large(rules: ResponsesEndpointRules, *data_url: str) -> bool:
    """Whether an audio or video data URL, given whole or in pieces, is over the row's limit for them."""
    limit = rules.attachment_limits.max_media_data_url_chars if rules.attachment_limits else None
    return limit is not None and sum(map(len, data_url)) > limit


def _takes(models: bool | tuple[str, ...], model: str) -> bool:
    """Whether a rules field that is True, False or model-name prefixes covers ``model``."""
    if isinstance(models, bool):
        return models
    name = str(model or "").lower()
    return any(name.startswith(prefix) for prefix in models)


def _pdf_text(data_url: str) -> Optional[str]:
    """The text of a PDF data URL or bare base64, without whitespace (see ``_without_whitespace``): "" when it has
    none, None when it can't be read (see ``_PDF_TEXTS``).
    """
    payload = data_url if _is_bare(data_url) else data_url.partition(",")[2]
    key = hashlib.sha256(payload.encode("utf-8", "surrogatepass")).digest()
    kept = _PDF_TEXTS.get(key)
    if kept is not None:
        return None if kept == _UNREADABLE else kept
    try:
        text = extract_pdf_text(base64.b64decode(payload, validate=True))
    except ValueError:
        text = None  # not base64, so no PDF either
    except MemoryError:
        return None  # not the PDF's fault, so it isn't cached: the next request reads it again
    _PDF_TEXTS.put(key, _UNREADABLE if text is None else text)
    return text


def _file_type(file_data: str) -> str:
    """The MIME type of base64 ``file_data``, without whitespace: its data URL's, or what its first bytes show when
    it gives none or only ``application/octet-stream`` (bare base64 is untyped); "" when neither says.
    """
    given = _data_url_type(file_data)
    if given and given != "application/octet-stream":
        return given
    payload = file_data if _is_bare(file_data) else file_data.partition(",")[2]
    try:
        head = base64.b64decode(payload[:16], validate=True)
    except ValueError:
        return given
    return sniffed_attachment_type(head) or given


def _is_bare(file_data: str) -> bool:
    return not file_data.startswith("data:")


def _without_whitespace(base64_data: str) -> str:
    """Base64 ``base64_data``, bare or a data URL, as it is sent: without whitespace. Base64 often comes in lines
    (``base64.encodebytes`` writes LF, MIME CRLF), which OpenAI refuses in audio and files; video goes the same way.
    """
    return "".join(base64_data.split())


def _data_url_type(url: str) -> str:
    if not url.startswith("data:"):
        return ""
    return url[len("data:"):].partition(",")[0].split(";")[0].lower()


def _note(text: str) -> dict[str, Any]:
    return {"type": "input_text", "text": text}
