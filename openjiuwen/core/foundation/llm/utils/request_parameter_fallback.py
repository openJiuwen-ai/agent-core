# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Scoped retry policy for provider requests that reject specific model options."""

import inspect
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Container, Iterable, Mapping
from copy import deepcopy
from typing import Any, NamedTuple, Optional

from openjiuwen.core.common.logging import LogEventType, llm_logger
from openjiuwen.core.foundation.llm.reasoning import reasoning_request_controls
from openjiuwen.core.foundation.llm.request_context import is_disabled_thinking_fallback_allowed
from openjiuwen.core.foundation.llm.utils.responses_tool_images import IMAGE_LABEL_PREFIX
from openjiuwen.core.foundation.llm.utils.responses_tool_layout import (
    ANNOUNCEMENT_TYPE,
    is_announcement,
    without_announcements,
)


_DISABLED_THINKING_TYPES = {"disabled"}
_DISABLED_REASONING_EFFORTS = {"off", "none"}
_DISABLED_THINKING_NON_RETRY_STATUSES = {401, 403, 408, 429}
_UNSUPPORTED_DISABLED_THINKING_MARKERS = (
    "unsupported",
    "not support",
    "does not support",
    "doesn't support",
    "cannot disable",
    "can't disable",
    "cannot be disabled",
    "can't be disabled",
    "不支持",
    "不能关闭",
    "不允许关闭",
)
_DISABLED_THINKING_VALUE_MARKERS = (
    "disabled",
    "disable",
    "off",
    "关闭",
)
# What the Responses clients count as a refused "thinking off", which they send as reasoning.effort "none".
_QUOTED_NONE = re.compile(r"['\"`]none['\"`]")
_CANNOT_DISABLE_MARKERS = (
    "cannot be disabled",
    "can't be disabled",
    "cannot disable",
    "can't disable",
    "不能关闭",
    "不允许关闭",
)
_MAX_DISABLED_THINKING_CACHE_ENTRIES = 128
_UNSUPPORTED_PARAMETER_CODES = {"unknown_parameter", "unrecognized_parameter", "unsupported_parameter"}
_UNSUPPORTED_PARAMETER_MARKERS = (
    "unknown parameter",
    "unrecognized parameter",
    "unsupported",
    "not support",
    "does not support",
    "doesn't support",
    "not allowed",
    "not permitted",
    "不支持",
    "不允许",
    "未知参数",
    "无法识别",
)
_STOP_FIELD = re.compile(r"(?<![a-z0-9_])stop(?![a-z0-9_])")
_MAX_STOP_CACHE_ENTRIES = 128
_TOP_P_FIELD = re.compile(r"(?<![a-z0-9_])top_p(?![a-z0-9_])")
_MAX_TOP_P_CACHE_ENTRIES = 128
_MAX_TEMPERATURE_CACHE_ENTRIES = 128
_MAX_FIELD_CACHE_ENTRIES = 128
# OpenAI refuses a readable summary until the organisation is verified ("...verified to generate
# reasoning summaries"), with param "reasoning.summary". A router may pass the error on wrapped, without a param.
_REASONING_SUMMARY_PARAM = "reasoning.summary"
_REASONING_SUMMARY_TEXT = re.compile(r"\breasoning(?: summar(?:y|ies)\b|\.summary\b)")
_MAX_REASONING_SUMMARY_CACHE_ENTRIES = 128
# A refused sealed reasoning copy: OpenAI's code, or text naming encrypted content or a thinking signature.
_SEALED_COPY_REFUSAL_CODE = "invalid_encrypted_content"
_SEALED_COPY_REFUSAL_TEXT = re.compile(
    r"\bencrypted[ _]content\b|\b(?:thinking|reasoning)\b.*\bsignature\b|\bsignature\b.*\b(?:thinking|reasoning)\b"
)
# The refused sealed copies a client remembers, for all its models together. One request can carry many, so
# more than the rest.
_MAX_REFUSED_SEALED_COPY_ENTRIES = 1024
# Builds a request with readable text in place of its sealed copies (all, or those keyed in the set), and
# returns it with the keys of the copies it replaced, or None when it replaced none.
ReadableReasoning = Callable[[Mapping[str, Any], Optional[Container[str]]], Optional[tuple[dict[str, Any], list[str]]]]
# Lists of the input item types a server takes, which name additional_tools without refusing it: OpenAI's, after
# an invalid type ("Supported values are: 'additional_tools', ..."), and OpenRouter's schema errors, which name
# each type they take ("values": ["additional_tools"], 'expected "additional_tools"') and never the one received.
_ACCEPTED_VALUES = re.compile(r'supported values are:[^\n]*|"values"\s*:\s*\[[^\]]*\]|expected \\?"[^"\\]*\\?"')
_TEMPERATURE_FIELD = re.compile(r"\btemperature\b")
_UNSUPPORTED_TEMPERATURE = re.compile(
    r"\b(?:unsupported|unknown|unrecognized) (?:parameter|field)[:\s]+['\"`]?temperature\b"
    r"|\btemperature['\"`]?(?: (?:parameter|field))? "
    r"(?:is (?:unsupported|not (?:supported|configurable))|cannot be (?:set|changed|specified)|must be omitted)\b"
    r"(?!\s+(?:to|outside|above|below)\b)"
    r"|\b(?:does not|doesn't|do not) support (?:setting )?(?:the )?(?:custom )?['\"`]?temperature\b"
)
_DEFAULT_TEMPERATURE_ONLY = re.compile(
    r"\bonly (?:the )?default\b"
    r"|\b(?:only (?:be (?:set to )?)?|temperature['\"`]? must be (?:set to )?)['\"`]?1(?:\.0+)?['\"`]?"
    r"(?=\s*(?:is (?:allowed|accepted|supported)\b|(?:for|when|with)\b|[.!)]?$))"
)
_MAX_TOOL_IMAGE_LAYOUT_CACHE_ENTRIES = 128
# A refusal of the list-shaped tool output names the output and its shape ("expected a string") ...
_TOOL_OUTPUT_FIELD = re.compile(r"function_call_output|(?<![\w])output(?![\w])")
_TOOL_OUTPUT_SHAPE = re.compile(r"\b(?:string|str|array|list)\b")
# ... and is not about the image itself or a value's length, which the other layout can't fix. OpenAI's
# "string too long ... maximum length" names an output and a string too.
_NOT_THE_LAYOUT = re.compile(
    r"image[ _](?:format|input|size|url|data)|aspect ratio|too large|too long|maximum length|exceeds|size limit"
    r"|dimension|pixels?\b"
)
_TOOL_OUTPUT_LABEL_PREFIXES = {
    "input_image": IMAGE_LABEL_PREFIX,
    "input_file": "File loaded from ",
    "input_video": "Video loaded from ",
}
# OpenRouter, for a model that takes no audio or video: HTTP 404 "No endpoints found that support input audio"
# (or "input video").
_TOOL_MEDIA_REFUSAL = re.compile(r"no endpoints found that support input (audio|video)")
_MAX_TOOL_MEDIA_CACHE_ENTRIES = 128
# OpenAI: "Each request can include up to 64 MiB of decoded audio across all recordings, including audio from
# earlier turns and tool results." Past it the error code is audio_too_large; its guide gives no HTTP status.
_AUDIO_TOO_LARGE = re.compile(r"\baudio_too_large\b")
# The tool clips a client remembers as audio_too_large, for all its models together.
_MAX_TOO_LARGE_TOOL_AUDIO_ENTRIES = 1024


class ToolMediaClip(NamedTuple):
    """One tool audio or video sent in the user message after the tool results (see :class:`ToolMediaFollowup`).

    ``pointer`` is what the call's output says in place of ``note``, the clip's stored note, and ``parts``
    are its label and part in the message. An audio clip's ``over_limit_note`` says the request's audio is
    over the model's limit, for a request refused as ``audio_too_large``.
    """

    call_id: str
    kind: str
    pointer: str
    note: str
    parts: tuple[dict[str, Any], ...]
    over_limit_note: str = ""

    @property
    def key(self) -> str:
        """The clip's key in later requests: its call and what the call's output says of it."""
        return f"{self.call_id}\n{self.pointer}"


class _ModelKeys:
    """The keys a ``(model, key)`` memory holds for one model, for ``in`` tests."""

    def __init__(self, memory: Container[tuple[str, str]], model_key: str) -> None:
        self._memory = memory
        self._model_key = model_key

    def __contains__(self, key: object) -> bool:
        return (self._model_key, key) in self._memory


def _stored_note(kinds: Container[str]) -> Callable[[ToolMediaClip], Optional[str]]:
    """The stored note of each tool clip of ``kinds``, for :meth:`RequestParameterFallback._with_tool_media_notes`."""
    return lambda clip: clip.note if clip.kind in kinds else None


def _over_limit_note(keys: Optional[Container[str]] = None) -> Callable[[ToolMediaClip], Optional[str]]:
    """The over-limit note of each tool audio, or of those keyed in ``keys``."""
    return lambda clip: clip.over_limit_note if clip.kind == "audio" and (keys is None or clip.key in keys) else None


class ToolMediaFollowup(dict):
    """The user message after a run of tool outputs that holds their audio and video, with a record of each clip.

    ``message`` holds each clip's parts in turn. The records travel with the request body, as
    :class:`ReasoningWithCallerSummary` does, so a refused clip can be put back to its note in its call's
    output (see :class:`RequestParameterFallback`).
    """

    def __init__(self, message: Mapping[str, Any], clips: Iterable[ToolMediaClip]) -> None:
        super().__init__(message)
        self.clips = tuple(clips)


class ReasoningWithCallerSummary(dict):
    """A request's ``reasoning`` dict whose ``summary`` the caller set, so it is sent, and refused, as given.

    Any other summary is the client's, and is retried without when refused (see
    :class:`RequestParameterFallback`). The mark travels in the request body, so overrides and custom
    transports written before the retry existed pass it on with no new keyword. A ``reasoning`` dict
    replaced on the way loses the mark, and its summary counts as the client's.
    """


class RequestParameterFallback:
    """Remember provider parameter rejections for one client and API.

    Temperature and disabled-thinking recovery only run inside
    ``disabled_thinking_fallback_scope``. With ``retry_without_stop``, a refused
    ``stop`` is also retried without it on every request: some Responses endpoints
    (OpenAI) reject the field while others (e.g. Qwen and DeepSeek via OpenRouter)
    honour it, so it is sent as configured and dropped only after a refusal.
    ``retry_without_temperature`` and ``retry_without_top_p`` do the same for a
    refused ``temperature`` or ``top_p``, and ``retry_without_fields`` for each
    field it names. ``retry_without_disabled_reasoning`` runs the disabled-thinking
    recovery on every request, not only inside the scope, for the Responses clients:
    it counts only a refusal of ``reasoning.effort: "none"``. ``retry_without_reasoning_summary``
    retries a refused ``reasoning.summary`` without it, so the request still gets its answer
    (with no readable summary), but only a summary the client added: a value the caller set (a
    :class:`ReasoningWithCallerSummary`) is sent, and refused, as given.
    Each refusal is remembered only once a retry without the field works.
    ``readable_reasoning`` builds the request with readable text in
    place of its sealed reasoning copies (see ``ReadableReasoning``). A request whose sealed copy
    is refused is sent once more with every sealed copy it carries replaced. Once that works, the
    copy the refusal names by its item id is remembered for that model, in memory only, together
    with every sealed copy before it in the request (in a history moved from another account, the
    older copies are that account's); when the refusal names none of them, every copy the request
    carried is. Later requests send the remembered copies as text up front, and the copies after the
    named one still go whole: if the server names an older copy first, each newer copy it can't read
    costs one more refused request. With ``retry_tool_images_separately``, a Responses request whose
    tool outputs carry images, and that the endpoint refuses for that shape, is sent once more with
    the images in a user message after the outputs; the model is remembered. With
    ``retry_tool_media_as_notes``, a request that the endpoint refuses for a tool's audio or video sent after
    the tool results (see :class:`ToolMediaFollowup`) is sent once more with those clips back to their
    notes; the model and the kind refused are remembered. A request refused as ``audio_too_large`` (OpenAI's
    64 MiB of decoded audio per request) is sent once more with every tool audio sent that way as a note
    saying the request's audio is over the limit, and those clips are remembered for the model, so later
    requests send them with that note and newer audio goes.
    With ``retry_without_tool_announcements``, a request whose
    ``additional_tools`` items are refused is sent again with their tools at the end of the top-level
    list; once that works, the model's later requests go that way from the start.
    Every retry runs only when the request is refused as it opens: an error a server reports in the
    response stream after accepting the request, as the ChatGPT login does for input-size errors, is
    raised as it is.
    """

    def __init__(
        self,
        provider: str,
        api_label: str,
        *,
        retry_without_stop: bool = False,
        retry_without_temperature: bool = False,
        retry_without_top_p: bool = False,
        retry_without_fields: Iterable[str] = (),
        retry_without_disabled_reasoning: bool = False,
        retry_without_reasoning_summary: bool = False,
        readable_reasoning: Optional[ReadableReasoning] = None,
        retry_tool_images_separately: bool = False,
        retry_tool_media_as_notes: bool = False,
        retry_without_tool_announcements: bool = False,
    ) -> None:
        self._provider = provider
        self._api_label = api_label
        self._retry_without_stop = retry_without_stop
        self._retry_without_temperature = retry_without_temperature
        self._retry_without_top_p = retry_without_top_p
        self._retry_fields = {name: self._field_pattern(name) for name in retry_without_fields}
        self._retry_without_disabled_reasoning = retry_without_disabled_reasoning
        self._retry_without_reasoning_summary = retry_without_reasoning_summary
        self._readable_reasoning = readable_reasoning
        self._retry_tool_images_separately = retry_tool_images_separately
        self._retry_tool_media_as_notes = retry_tool_media_as_notes
        self._retry_without_tool_announcements = retry_without_tool_announcements
        self._models_rejecting_reasoning_summary: OrderedDict[str, None] = OrderedDict()
        self._models_rejecting_disabled_thinking: OrderedDict[str, None] = OrderedDict()
        self._models_rejecting_stop: OrderedDict[str, None] = OrderedDict()
        self._rejected_temperatures: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._rejected_top_p: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._rejected_fields: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._models_refusing_tool_output_lists: OrderedDict[str, None] = OrderedDict()
        # (model, "audio" or "video") of a tool's clips refused after the tool results.
        self._models_refusing_tool_media: OrderedDict[tuple[str, str], None] = OrderedDict()
        # (model, clip key) of the tool audio sent as notes since an audio_too_large refusal.
        self._too_large_tool_audio: OrderedDict[tuple[str, str], None] = OrderedDict()
        # (model, sealed copy key) of the sealed copies sent as text since a refusal. Unlike the other
        # memories it is read whole, so it has a lock: threads may share a client.
        self._refused_sealed_copies: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._refused_sealed_copies_lock = threading.Lock()

    def __getstate__(self) -> dict[str, Any]:
        # A lock can't be copied or pickled, and a model is deep-copied (the prompt-tune tools copy an
        # agent's model calls); a copy gets a lock of its own instead (see __setstate__).
        state = self.__dict__.copy()
        del state["_refused_sealed_copies_lock"]
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)
        self._refused_sealed_copies_lock = threading.Lock()

    def use_readable_reasoning(self, readable_reasoning: Optional[ReadableReasoning]) -> None:
        """Build readable bodies with ``readable_reasoning`` from now on, for a client taking this policy over."""
        self._readable_reasoning = readable_reasoning

    def apply_cached(self, params: dict[str, Any]) -> dict[str, Any]:
        """``params`` without the fields refused before (see the class docstring).

        A remembered summary refusal leaves out only a summary the client added, not one the caller
        set (see :class:`ReasoningWithCallerSummary`).
        """
        if self._retry_without_stop and "stop" in params and self._model_key(params) in self._models_rejecting_stop:
            params = self._without_stop(params)
        model_key = self._model_key(params)
        if (
            self._retry_tool_images_separately
            and model_key in self._models_refusing_tool_output_lists
            and self._has_tool_output_lists(params)
        ):
            params = self._with_tool_images_separate(params)
        if self._retry_tool_media_as_notes and model_key:
            kinds = {kind for kind in ("audio", "video") if (model_key, kind) in self._models_refusing_tool_media}
            stored = _stored_note(kinds)
            over_limit = _over_limit_note(_ModelKeys(self._too_large_tool_audio, model_key))
            notes = self._with_tool_media_notes(params, lambda clip: stored(clip) or over_limit(clip))
            if notes is not None:
                params, _ = notes
        for name in self._retry_fields:
            if (model_key, name) in self._rejected_fields and self._has_field(params, name):
                params = self._without_field(params, name)
        # A refused additional_tools item is remembered with the refused fields, under its type.
        if (
            self._retry_without_tool_announcements
            and (model_key, ANNOUNCEMENT_TYPE) in self._rejected_fields
            and self._has_tool_announcements(params)
        ):
            params = without_announcements(params)
        if (
            self._retry_without_reasoning_summary
            and model_key in self._models_rejecting_reasoning_summary
            and self._has_added_reasoning_summary(params)
        ):
            params = self._without_reasoning_summary(params)
        scoped = is_disabled_thinking_fallback_allowed()
        if scoped or self._retry_without_disabled_reasoning:
            if model_key in self._models_rejecting_disabled_thinking and self._has_disabled_thinking_params(params):
                params = self._without_disabled_thinking_params(params)
        # A refused top_p or temperature is keyed on the reasoning settings of the request that worked,
        # so it is looked up after the remembered "thinking off" refusal has been applied.
        if (
            self._retry_without_top_p
            and self._has_field(params, "top_p")
            and self._sampling_cache_key(params, "top_p") in self._rejected_top_p
        ):
            params = self._without_field(params, "top_p")
        retry_temperature = scoped or self._retry_without_temperature
        if retry_temperature and self._sampling_cache_key(params, "temperature") in self._rejected_temperatures:
            params = self._without_field(params, "temperature")
        if self._readable_reasoning is not None and model_key:
            with self._refused_sealed_copies_lock:
                refused = {key for model, key in self._refused_sealed_copies if model == model_key}
            readable = self._readable_reasoning(params, refused) if refused else None
            if readable is not None:
                params, replaced = readable
                self._remember_sealed_copies(model_key, replaced)
        return params

    async def call(
        self,
        create: Callable[..., Awaitable[Any]],
        params: dict[str, Any],
        *,
        is_stream: bool,
        before_attempt: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> Any:
        """Send ``params`` with ``create``, retrying once per refused setting the policy covers."""
        scoped = is_disabled_thinking_fallback_allowed()
        retry_temperature = scoped or self._retry_without_temperature
        retry_disabled_thinking = scoped or self._retry_without_disabled_reasoning
        if not any(
            (
                retry_temperature,
                retry_disabled_thinking,
                self._retry_without_stop,
                self._retry_without_top_p,
                self._retry_fields,
                self._retry_without_reasoning_summary,
                self._readable_reasoning is not None,
                self._retry_tool_images_separately,
                self._retry_tool_media_as_notes,
                self._retry_without_tool_announcements,
            )
        ):
            if before_attempt is not None:
                await before_attempt(params)
            return await create(**params)

        request_params = self.apply_cached(params)
        model_key = self._model_key(request_params)
        # A refused temperature or top_p, with the value sent; remembered once the retry works.
        rejected_sampling: dict[str, Any] = {}
        rejected_stop = False
        rejected_summary = False
        rejected_fields: list[str] = []
        rejected_disabled_thinking = False
        rejected_tool_output_lists = False
        rejected_tool_media: list[str] = []
        too_large_tool_audio: list[ToolMediaClip] = []
        # Keys of the refused sealed copies, sent as text by the retry; remembered once that request works.
        refused_sealed_copies: list[str] = []
        rejected_announcements = False
        # Each recovery removes the fields it matches, so it can run only once.
        while True:
            retrying = "with model defaults"
            try:
                if before_attempt is not None:
                    await before_attempt(request_params)
                result = await create(**request_params)
            except Exception as exc:
                rejected_field = self._refused_retry_field(request_params, exc)
                kind = self._refused_tool_media_kind(exc) if self._retry_tool_media_as_notes else None
                notes = self._with_tool_media_notes(request_params, _stored_note({kind})) if kind else None
                if notes is None and self._retry_tool_media_as_notes:
                    if _AUDIO_TOO_LARGE.search(self._exception_text(exc).lower()):
                        kind = None
                        notes = self._with_tool_media_notes(request_params, _over_limit_note())
                if notes is not None and kind is not None:
                    request_params, _ = notes
                    rejected_tool_media.append(kind)
                    rejected_option = f"a tool's {kind} after the tool results"
                    retrying = "with its note"
                elif notes is not None:
                    request_params, too_large_tool_audio = notes
                    rejected_option = "the request's audio as too large"
                    retrying = "with the tools' audio as notes"
                elif (
                    self._retry_tool_images_separately
                    and self._has_tool_output_lists(request_params)
                    and self._rejects_tool_output_list(exc)
                ):
                    request_params = self._with_tool_images_separate(request_params)
                    rejected_tool_output_lists = True
                    rejected_option = "images inside tool results"
                    retrying = "with the images in a user message"
                elif self._retry_without_stop and "stop" in request_params and self._rejects_stop(exc):
                    request_params = self._without_stop(request_params)
                    rejected_stop = True
                    rejected_option = "stop"
                elif (
                    self._retry_without_tool_announcements
                    and self._has_tool_announcements(request_params)
                    and self._rejects_tool_announcements(exc)
                ):
                    request_params = without_announcements(request_params)
                    rejected_announcements = True
                    rejected_option = "tools announced mid-task (additional_tools)"
                    retrying = "with those tools at the top"
                elif retry_temperature and self._rejects_temperature(exc):
                    if self._exception_status_code(exc) != 400 or not self._has_field(request_params, "temperature"):
                        raise exc
                    rejected_sampling["temperature"] = self._sent_value(request_params, "temperature")
                    request_params = self._without_field(request_params, "temperature")
                    rejected_option = "temperature"
                elif (
                    self._retry_without_top_p and self._has_field(request_params, "top_p") and self._rejects_top_p(exc)
                ):
                    rejected_sampling["top_p"] = self._sent_value(request_params, "top_p")
                    request_params = self._without_field(request_params, "top_p")
                    rejected_option = "top_p"
                elif (
                    self._retry_without_reasoning_summary
                    and self._has_added_reasoning_summary(request_params)
                    and self._rejects_reasoning_summary(exc)
                ):
                    request_params = self._without_reasoning_summary(request_params)
                    rejected_summary = True
                    rejected_option = _REASONING_SUMMARY_PARAM
                else:
                    # The request with each sealed copy as readable text, once, when the server refuses one;
                    # built only here, once none of the settings above explains the refusal.
                    readable = None
                    if (
                        self._readable_reasoning is not None
                        and not refused_sealed_copies
                        and self._refuses_sealed_reasoning(exc)
                    ):
                        readable = self._readable_reasoning(request_params, None)
                    if readable is not None:
                        request_params, replaced = readable
                        refused_sealed_copies = self._refused_sealed_copies_named(exc, replaced)
                        rejected_option = "a sealed reasoning copy"
                        retrying = "with its readable text"
                    elif rejected_field is not None:
                        rejected_fields.append(rejected_field)
                        request_params = self._without_field(request_params, rejected_field)
                        rejected_option = rejected_field
                    elif not retry_disabled_thinking:
                        raise exc
                    elif self._has_disabled_thinking_params(request_params) and (
                        self._refuses_effort_none(exc)
                        if self._retry_without_disabled_reasoning
                        else self._is_disabled_thinking_rejection(exc)
                    ):
                        request_params = self._without_disabled_thinking_params(request_params)
                        rejected_disabled_thinking = True
                        rejected_option = "disabled thinking"
                    else:
                        raise exc
                llm_logger.warning(
                    f"{self._api_label} model rejected {rejected_option}; retrying {retrying}.",
                    event_type=LogEventType.LLM_CALL_ERROR,
                    model_name=model_key,
                    model_provider=self._provider,
                    is_stream=is_stream,
                )
            else:
                if rejected_stop and model_key:
                    self._models_rejecting_stop[model_key] = None
                    if len(self._models_rejecting_stop) > _MAX_STOP_CACHE_ENTRIES:
                        self._models_rejecting_stop.popitem(last=False)
                # Keyed on the request that worked, with the refused value put back (see apply_cached).
                for name, value in rejected_sampling.items():
                    key = self._sampling_cache_key({**request_params, name: value}, name)
                    if key is None:
                        continue
                    if name == "temperature":
                        self._remember(self._rejected_temperatures, key, _MAX_TEMPERATURE_CACHE_ENTRIES)
                    else:
                        self._remember(self._rejected_top_p, key, _MAX_TOP_P_CACHE_ENTRIES)
                if model_key:
                    for name in rejected_fields:
                        self._remember(self._rejected_fields, (model_key, name), _MAX_FIELD_CACHE_ENTRIES)
                    if rejected_disabled_thinking:
                        self._remember(
                            self._models_rejecting_disabled_thinking, model_key, _MAX_DISABLED_THINKING_CACHE_ENTRIES
                        )
                    if rejected_summary:
                        self._remember(
                            self._models_rejecting_reasoning_summary, model_key, _MAX_REASONING_SUMMARY_CACHE_ENTRIES
                        )
                    if rejected_announcements:
                        self._remember(self._rejected_fields, (model_key, ANNOUNCEMENT_TYPE), _MAX_FIELD_CACHE_ENTRIES)
                    self._remember_sealed_copies(model_key, refused_sealed_copies)
                    if rejected_tool_output_lists:
                        self._remember(
                            self._models_refusing_tool_output_lists, model_key, _MAX_TOOL_IMAGE_LAYOUT_CACHE_ENTRIES
                        )
                    for kind in rejected_tool_media:
                        self._remember(
                            self._models_refusing_tool_media, (model_key, kind), _MAX_TOOL_MEDIA_CACHE_ENTRIES
                        )
                    for clip in too_large_tool_audio:
                        self._remember(
                            self._too_large_tool_audio, (model_key, clip.key), _MAX_TOO_LARGE_TOOL_AUDIO_ENTRIES
                        )
                return result

    def _remember_sealed_copies(self, model_key: str, keys: Iterable[str]) -> None:
        with self._refused_sealed_copies_lock:
            for key in keys:
                self._remember(self._refused_sealed_copies, (model_key, key), _MAX_REFUSED_SEALED_COPY_ENTRIES)

    @classmethod
    def _refused_sealed_copies_named(cls, exc: BaseException, keys: list[str]) -> list[str]:
        """Of the sealed copies a request carried (``keys``, in request order), those to remember.

        The copy the refusal names, as the ChatGPT login's does ("...for item rs_..."), and every copy
        before it; all of ``keys`` when the refusal names none of them.
        """
        text = cls._exception_text(exc)
        named = [
            place
            for place, key in enumerate(keys)
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])", text)
        ]
        return keys[: named[-1] + 1] if named else keys

    @staticmethod
    def _remember(cache: OrderedDict, key: Any, max_entries: int) -> None:
        cache[key] = None
        cache.move_to_end(key)
        if len(cache) > max_entries:
            cache.popitem(last=False)

    @staticmethod
    def _field_pattern(name: str) -> re.Pattern:
        """Match ``name`` as a whole word in error text."""
        return re.compile(rf"(?<![a-z0-9_]){re.escape(name.lower())}(?![a-z0-9_])")

    def _refused_retry_field(self, params: Mapping[str, Any], exc: BaseException) -> Optional[str]:
        """Return the sent field in ``retry_without_fields`` that ``exc`` refuses, if any.

        The error text is searched without the model name, which can contain a field name: a model
        called ``doubao-seed-…`` that refuses ``presence_penalty`` has not refused ``seed``. When the
        text names more than one sent field, a field named after "parameter" or in quotes wins.
        """
        sent = [name for name in self._retry_fields if self._has_field(params, name)]
        if not sent:
            return None
        text = self._exception_text(exc).lower()
        model = (self._model_key(params) or "").lower()
        for name in (model, model.rsplit("/", 1)[-1]):
            if name:
                text = text.replace(name, " ")
        refused = [name for name in sent if self._rejects_field(exc, name, self._retry_fields[name], text=text)]
        return max(refused, key=lambda name: _naming_strength(text, name), default=None)

    @staticmethod
    def _has_added_reasoning_summary(params: Mapping[str, Any]) -> bool:
        """Whether ``params`` carries a summary the client added: one not marked as the caller's."""
        reasoning = params.get("reasoning")
        return (
            isinstance(reasoning, Mapping)
            and "summary" in reasoning
            and not isinstance(reasoning, ReasoningWithCallerSummary)
        )

    @staticmethod
    def _without_reasoning_summary(params: Mapping[str, Any]) -> dict[str, Any]:
        """``params`` without ``reasoning.summary``; a ``reasoning`` left empty is left out too."""
        cleaned = dict(params)
        reasoning = {key: value for key, value in params["reasoning"].items() if key != "summary"}
        if reasoning:
            cleaned["reasoning"] = reasoning
        else:
            del cleaned["reasoning"]
        return cleaned

    @classmethod
    def _rejects_reasoning_summary(cls, exc: BaseException) -> bool:
        """Whether ``exc`` refuses the readable summary: ``param`` names it, or the text speaks of summaries."""
        if cls._exception_status_code(exc) != 400:
            return False
        body = cls._exception_attr(exc, "body")
        error = body.get("error", body) if isinstance(body, Mapping) else None
        param = str(error.get("param") or "").strip().lower() if isinstance(error, Mapping) else ""
        if param:
            return param == _REASONING_SUMMARY_PARAM
        return bool(_REASONING_SUMMARY_TEXT.search(cls._exception_text(exc).lower()))

    @classmethod
    def _refuses_sealed_reasoning(cls, exc: BaseException) -> bool:
        """Whether ``exc`` refuses a sealed reasoning copy the request sent back.

        OpenAI says so with the code ``invalid_encrypted_content``; a wrapped error, or another
        provider, with text naming encrypted content or a thinking signature. A refused
        ``include`` of the sealed copy is not one.
        """
        if cls._exception_status_code(exc) != 400:
            return False
        body = cls._exception_attr(exc, "body")
        error = body.get("error", body) if isinstance(body, Mapping) else None
        if isinstance(error, Mapping) and str(error.get("code") or "").strip().lower() == _SEALED_COPY_REFUSAL_CODE:
            return True
        text = cls._exception_text(exc).lower()
        return "include" not in text and bool(_SEALED_COPY_REFUSAL_TEXT.search(text))

    @staticmethod
    def _has_tool_output_lists(params: Mapping[str, Any]) -> bool:
        input_items = params.get("input")
        return isinstance(input_items, list) and any(
            isinstance(item, Mapping)
            and item.get("type") == "function_call_output"
            and isinstance(item.get("output"), list)
            for item in input_items
        )

    @staticmethod
    def _with_tool_images_separate(params: Mapping[str, Any]) -> dict[str, Any]:
        """Move images, files and videos into one user message after each group of tool outputs.

        Keep the tool's own text in its output. Only a matching media label moves with the first part.
        """
        converted: list[Any] = []
        moved: list[Any] = []
        for item in params.get("input") or []:
            is_output = isinstance(item, Mapping) and item.get("type") == "function_call_output"
            if is_output and isinstance(item.get("output"), list):
                parts = [part for part in item["output"] if isinstance(part, Mapping)]
                first_media = next(
                    (index for index, part in enumerate(parts) if part.get("type") in _TOOL_OUTPUT_LABEL_PREFIXES),
                    len(parts),
                )
                if 0 < first_media < len(parts):
                    previous = parts[first_media - 1]
                    label = str(previous.get("text") or "")
                    prefix = _TOOL_OUTPUT_LABEL_PREFIXES[parts[first_media]["type"]]
                    if previous.get("type") == "input_text" and label.startswith(prefix):
                        first_media -= 1
                text = "\n".join(str(part.get("text") or "") for part in parts[:first_media])
                converted.append({**item, "output": text})
                moved.extend(dict(part) for part in parts[first_media:])
                continue
            if moved and not is_output:
                converted.append({"role": "user", "content": moved})
                moved = []
            converted.append(item)
        if moved:
            converted.append({"role": "user", "content": moved})
        cleaned = dict(params)
        cleaned["input"] = converted
        return cleaned

    @staticmethod
    def _with_tool_media_notes(
        params: Mapping[str, Any], note_for: Callable[[ToolMediaClip], Optional[str]]
    ) -> Optional[tuple[dict[str, Any], list[ToolMediaClip]]]:
        """``params`` with each tool clip that ``note_for`` gives a note for back to that note in its call's
        output, and those clips; None when there is none.

        The clip leaves its user message (see :class:`ToolMediaFollowup`), and a message left empty goes too.
        """
        items = params.get("input")
        if not isinstance(items, list):
            return None
        notes: dict[str, list[tuple[ToolMediaClip, str]]] = {}
        converted: list[Any] = []
        for item in items:
            chosen = [note_for(clip) for clip in item.clips] if isinstance(item, ToolMediaFollowup) else []
            if any(note is not None for note in chosen):
                content, start = list(item.get("content") or []), 0
                kept_clips, kept_parts = [], []
                for clip, note in zip(item.clips, chosen):
                    end = start + len(clip.parts)
                    if note is not None:
                        notes.setdefault(clip.call_id, []).append((clip, note))
                    else:
                        kept_clips.append(clip)
                        kept_parts.extend(content[start:end])
                    start = end
                if kept_clips:
                    converted.append(ToolMediaFollowup({**item, "content": kept_parts}, kept_clips))
                continue
            converted.append(item)
        if not notes:
            return None

        def with_notes(text: Any, clips: list[tuple[ToolMediaClip, str]]) -> Any:
            for clip, note in clips:
                text = text.replace(clip.pointer, note, 1) if isinstance(text, str) else text
            return text

        for index, item in enumerate(converted):
            clips = notes.get(item.get("call_id")) if isinstance(item, Mapping) else None
            if not clips or item.get("type") != "function_call_output":
                continue
            output = item.get("output")
            if isinstance(output, list):  # a file inside it, after the tool's text
                output = [
                    {**part, "text": with_notes(part.get("text"), clips)}
                    if isinstance(part, Mapping) and part.get("type") == "input_text" else part
                    for part in output
                ]
            converted[index] = {**item, "output": with_notes(output, clips)}
        cleaned = dict(params)
        cleaned["input"] = converted
        return cleaned, [clip for clips in notes.values() for clip, _ in clips]

    @classmethod
    def _refused_tool_media_kind(cls, exc: BaseException) -> Optional[str]:
        """``"audio"`` or ``"video"`` when ``exc`` says the model takes no input of that kind, else None."""
        match = _TOOL_MEDIA_REFUSAL.search(cls._exception_text(exc).lower())
        return match[1] if match else None

    @classmethod
    def _rejects_tool_output_list(cls, exc: BaseException) -> bool:
        """Whether ``exc`` refuses the list shape of a tool output, not an image in it.

        An image refused for its format, size or shape, or a value refused as too long, fails the same
        way in the other layout, and OpenRouter's "No endpoints found that support image input" means a
        text-only model.
        """
        status_code = cls._exception_status_code(exc)
        if status_code is None or not 400 <= status_code < 500 or status_code in _DISABLED_THINKING_NON_RETRY_STATUSES:
            return False
        text = cls._exception_text(exc).lower()
        if _NOT_THE_LAYOUT.search(text):
            return False
        return bool(_TOOL_OUTPUT_FIELD.search(text) and _TOOL_OUTPUT_SHAPE.search(text))

    @staticmethod
    def _without_stop(params: Mapping[str, Any]) -> dict[str, Any]:
        cleaned = dict(params)
        cleaned.pop("stop", None)
        return cleaned

    @classmethod
    def _rejects_stop(cls, exc: BaseException) -> bool:
        return cls._rejects_field(exc, "stop", _STOP_FIELD)

    @staticmethod
    def _has_tool_announcements(params: Mapping[str, Any]) -> bool:
        inputs = params.get("input")
        return isinstance(inputs, list) and any(is_announcement(item) for item in inputs)

    @classmethod
    def _rejects_tool_announcements(cls, exc: BaseException) -> bool:
        """Whether ``exc`` is a client error that names the ``additional_tools`` item type.

        Any such error counts, whatever its wording: the retry sends the same tools at the top, so
        an error about a tool itself comes back from the retry and is raised then. A type named only
        in a list of the types a server takes doesn't count (see ``_ACCEPTED_VALUES``).
        """
        status_code = cls._exception_status_code(exc)
        if status_code is None or not 400 <= status_code < 500 or status_code in _DISABLED_THINKING_NON_RETRY_STATUSES:
            return False
        return ANNOUNCEMENT_TYPE in _ACCEPTED_VALUES.sub("", cls._exception_text(exc).lower())

    @classmethod
    def _rejects_top_p(cls, exc: BaseException) -> bool:
        return cls._rejects_field(exc, "top_p", _TOP_P_FIELD)

    @classmethod
    def _rejects_field(
        cls, exc: BaseException, name: str, pattern: re.Pattern, *, text: Optional[str] = None
    ) -> bool:
        """Return whether ``exc`` says the endpoint does not accept the field ``name`` at all.

        A structured error that names the field in ``param`` counts only with an
        unknown/unsupported-parameter ``code`` or refusal wording, because value and
        type errors set ``param`` too. Otherwise the error text must name the field and
        use refusal wording. Value errors such as "Invalid type for 'stop'" and errors
        about other fields are raised as before. ``text`` replaces the lower-cased
        error text the check searches.
        """
        status_code = cls._exception_status_code(exc)
        if status_code is None or not 400 <= status_code < 500 or status_code in _DISABLED_THINKING_NON_RETRY_STATUSES:
            return False

        body = cls._exception_attr(exc, "body")
        error = body.get("error", body) if isinstance(body, Mapping) else None
        details = error if isinstance(error, Mapping) else {}
        field = str(details.get("param") or "").strip().lower()
        if field:
            if field != name:
                return False
            code = str(details.get("code") or "").lower()
            message = str(details.get("message") or "").lower()
            return code in _UNSUPPORTED_PARAMETER_CODES or any(
                marker in message for marker in _UNSUPPORTED_PARAMETER_MARKERS
            )

        # The whole error is searched, so errors that a gateway wraps (e.g. OpenRouter's
        # error.metadata.raw) are found too.
        if text is None:
            text = cls._exception_text(exc).lower()
        return any(marker in text for marker in _UNSUPPORTED_PARAMETER_MARKERS) and bool(pattern.search(text))

    @staticmethod
    def _has_field(params: Mapping[str, Any], name: str) -> bool:
        extra_body = params.get("extra_body")
        return name in params or (isinstance(extra_body, Mapping) and name in extra_body)

    @staticmethod
    def _sent_value(params: Mapping[str, Any], name: str) -> Any:
        """Return the value of ``name`` as sent: an ``extra_body`` value wins, as in the outgoing JSON payload."""
        extra_body = params.get("extra_body")
        if isinstance(extra_body, Mapping) and name in extra_body:
            return extra_body[name]
        return params[name]

    @staticmethod
    def _without_field(params: Mapping[str, Any], name: str) -> dict[str, Any]:
        """Remove ``name`` from the request and from ``extra_body``, which the SDK merges into the payload."""
        cleaned = dict(params)
        cleaned.pop(name, None)
        extra_body = cleaned.get("extra_body")
        if isinstance(extra_body, Mapping) and name in extra_body:
            cleaned_extra = dict(extra_body)
            cleaned_extra.pop(name)
            if cleaned_extra:
                cleaned["extra_body"] = cleaned_extra
            else:
                cleaned.pop("extra_body")
        return cleaned

    @classmethod
    def _sampling_cache_key(cls, params: Mapping[str, Any], name: str) -> Optional[tuple[str, str]]:
        """Key a refused ``temperature`` or ``top_p`` by model, value and reasoning settings.

        Some models refuse only some values (e.g. "Only the default (1) value is supported"), and OpenAI accepts
        both only at reasoning effort ``none``, so a refusal is not reused for another value or reasoning setting.
        """
        if not cls._has_field(params, name):
            return None
        extra_body = params.get("extra_body")
        # SDK extra_body keys take precedence in the outgoing JSON payload.
        wire = dict(params)
        wire.pop("extra_body", None)
        if isinstance(extra_body, Mapping):
            wire.update(extra_body)
        model = cls._model_key(wire)
        if model is None:
            return None
        controls = reasoning_request_controls(wire)
        template_kwargs = wire.get("chat_template_kwargs")
        if isinstance(template_kwargs, Mapping) and "enable_thinking" in template_kwargs:
            controls["chat_template_kwargs.enable_thinking"] = template_kwargs["enable_thinking"]
        try:
            return model, json.dumps([wire[name], controls], sort_keys=True)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_disabled_thinking_type(value: Any) -> bool:
        return isinstance(value, str) and value.strip().lower() in _DISABLED_THINKING_TYPES

    @staticmethod
    def _is_false_flag(value: Any) -> bool:
        if isinstance(value, bool):
            return value is False
        if isinstance(value, str):
            return value.strip().lower() in {"false", "0", "no"}
        return False

    @staticmethod
    def _is_disabled_reasoning_effort(value: Any) -> bool:
        return isinstance(value, str) and value.strip().lower() in _DISABLED_REASONING_EFFORTS

    @classmethod
    def _mapping_has_disabled_thinking_params(cls, value: Any) -> bool:
        if not isinstance(value, Mapping):
            return False

        thinking = value.get("thinking")
        if isinstance(thinking, Mapping) and cls._is_disabled_thinking_type(thinking.get("type")):
            return True
        if cls._is_false_flag(value.get("enable_thinking")):
            return True

        chat_template_kwargs = value.get("chat_template_kwargs")
        if (
            isinstance(chat_template_kwargs, Mapping)
            and cls._is_false_flag(chat_template_kwargs.get("enable_thinking"))
        ):
            return True

        reasoning = value.get("reasoning")
        if isinstance(reasoning, Mapping) and (
            cls._is_false_flag(reasoning.get("enabled"))
            or cls._is_disabled_reasoning_effort(reasoning.get("effort"))
        ):
            return True

        return cls._is_disabled_reasoning_effort(value.get("reasoning_effort"))

    @classmethod
    def _has_disabled_thinking_params(cls, params: Mapping[str, Any]) -> bool:
        if cls._mapping_has_disabled_thinking_params(params):
            return True
        return cls._mapping_has_disabled_thinking_params(params.get("extra_body"))

    @classmethod
    def _strip_disabled_thinking_fields(cls, params: dict[str, Any]) -> None:
        thinking = params.get("thinking")
        if isinstance(thinking, Mapping) and cls._is_disabled_thinking_type(thinking.get("type")):
            thinking_params = dict(thinking)
            thinking_params.pop("type", None)
            if thinking_params:
                params["thinking"] = thinking_params
            else:
                params.pop("thinking", None)

        if cls._is_false_flag(params.get("enable_thinking")):
            params.pop("enable_thinking", None)

        chat_template_kwargs = params.get("chat_template_kwargs")
        if (
            isinstance(chat_template_kwargs, Mapping)
            and cls._is_false_flag(chat_template_kwargs.get("enable_thinking"))
        ):
            chat_template_params = dict(chat_template_kwargs)
            chat_template_params.pop("enable_thinking", None)
            if chat_template_params:
                params["chat_template_kwargs"] = chat_template_params
            else:
                params.pop("chat_template_kwargs", None)

        reasoning = params.get("reasoning")
        if isinstance(reasoning, Mapping):
            # A caller's summary keeps its mark, so it is still sent, and refused, as given.
            reasoning_params = (
                ReasoningWithCallerSummary(reasoning)
                if isinstance(reasoning, ReasoningWithCallerSummary)
                else dict(reasoning)
            )
            if cls._is_false_flag(reasoning.get("enabled")):
                reasoning_params.pop("enabled")
            if cls._is_disabled_reasoning_effort(reasoning.get("effort")):
                reasoning_params.pop("effort")
            if reasoning_params != reasoning:
                if reasoning_params:
                    params["reasoning"] = reasoning_params
                else:
                    params.pop("reasoning")

        if cls._is_disabled_reasoning_effort(params.get("reasoning_effort")):
            params.pop("reasoning_effort", None)

    @classmethod
    def _without_disabled_thinking_params(cls, params: Mapping[str, Any]) -> dict[str, Any]:
        cleaned = deepcopy(dict(params))
        cls._strip_disabled_thinking_fields(cleaned)

        extra_body = cleaned.get("extra_body")
        if isinstance(extra_body, Mapping):
            cleaned_extra_body = dict(extra_body)
            cls._strip_disabled_thinking_fields(cleaned_extra_body)
            if cleaned_extra_body:
                cleaned["extra_body"] = cleaned_extra_body
            else:
                cleaned.pop("extra_body", None)
        return cleaned

    @staticmethod
    def _model_key(params: Mapping[str, Any]) -> Optional[str]:
        model_name = params.get("model")
        if model_name is None:
            return None
        model_key = str(model_name).strip()
        return model_key or None

    @classmethod
    def _iter_exception_chain(cls, exc: BaseException) -> Iterable[BaseException]:
        seen: set[int] = set()
        current: Optional[BaseException] = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            yield current
            current = current.__cause__ or current.__context__

    @staticmethod
    def _optional_int(value: Any) -> Optional[int]:
        if isinstance(value, bool) or value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _exception_attr(value: Any, attr: str) -> Any:
        instance_dict = getattr(value, "__dict__", None)
        if isinstance(instance_dict, Mapping) and attr in instance_dict:
            return instance_dict[attr]
        try:
            return inspect.getattr_static(value, attr)
        except AttributeError:
            return None

    @classmethod
    def _exception_status_code(cls, exc: BaseException) -> Optional[int]:
        for item in cls._iter_exception_chain(exc):
            candidates = (item, cls._exception_attr(item, "response"))
            for candidate in candidates:
                if candidate is None:
                    continue
                for attr in ("status_code", "status"):
                    status_code = cls._optional_int(cls._exception_attr(candidate, attr))
                    if status_code is not None:
                        return status_code
        return None

    @classmethod
    def _collect_exception_text_parts(cls, value: Any, seen: set[int]) -> list[str]:
        if value is None or id(value) in seen:
            return []
        seen.add(id(value))

        if isinstance(value, (str, int, float, bool)):
            return [str(value)]
        if isinstance(value, Mapping):
            parts: list[str] = []
            for key, item in value.items():
                parts.extend(cls._collect_exception_text_parts(key, seen))
                parts.extend(cls._collect_exception_text_parts(item, seen))
            return parts
        if isinstance(value, (list, tuple, set, frozenset)):
            parts = []
            for item in value:
                parts.extend(cls._collect_exception_text_parts(item, seen))
            return parts

        parts = [str(value)]
        for attr in ("message", "body", "code", "type", "param", "status_code", "response"):
            attr_value = cls._exception_attr(value, attr)
            if attr_value is not value:
                parts.extend(cls._collect_exception_text_parts(attr_value, seen))
        return parts

    @classmethod
    def _exception_text(cls, exc: BaseException) -> str:
        parts: list[str] = []
        seen: set[int] = set()
        for item in cls._iter_exception_chain(exc):
            parts.extend(cls._collect_exception_text_parts(item, seen))
        return "\n".join(part for part in parts if part)

    @classmethod
    def _rejects_temperature(cls, exc: BaseException) -> bool:
        body = cls._exception_attr(exc, "body")
        if isinstance(body, Mapping):
            body = body.get("error", body)
        details = body if isinstance(body, Mapping) else {}
        param = details.get("param") or cls._exception_attr(exc, "param")
        field = str(param or "").strip().lower()
        if field and field != "temperature":
            return False

        code = details.get("code") or cls._exception_attr(exc, "code")
        if field == "temperature" and str(code).lower() in _UNSUPPORTED_PARAMETER_CODES:
            return True

        message = str(details.get("message") or cls._exception_attr(exc, "message") or exc).lower()
        return bool(
            _UNSUPPORTED_TEMPERATURE.search(message)
            or ((field == "temperature" or _TEMPERATURE_FIELD.search(message))
                and _DEFAULT_TEMPERATURE_ONLY.search(message))
        )

    @classmethod
    def _is_disabled_thinking_rejection(cls, exc: BaseException) -> bool:
        status_code = cls._exception_status_code(exc)
        if (
            status_code in _DISABLED_THINKING_NON_RETRY_STATUSES
            or (status_code is not None and status_code >= 500)
        ):
            return False

        error_text = cls._exception_text(exc).lower()
        if "1210" in error_text:
            return True

        mentions_thinking = "thinking" in error_text or "reasoning" in error_text or "思考" in error_text
        if not mentions_thinking:
            return False

        mentions_unsupported = any(marker in error_text for marker in _UNSUPPORTED_DISABLED_THINKING_MARKERS)
        if not mentions_unsupported:
            return False

        mentions_disable = any(marker in error_text for marker in _DISABLED_THINKING_VALUE_MARKERS)
        if re.search(r"\breasoning\.effort\b[^\n]*['\"`]none['\"`]", error_text):
            return True
        return mentions_disable or "parameter" in error_text or "参数" in error_text

    @classmethod
    def _refuses_effort_none(cls, exc: BaseException) -> bool:
        """Return whether ``exc`` refuses thinking off as the Responses clients send it: ``reasoning.effort: "none"``.

        It counts when ``param`` is ``reasoning.effort``; when ``param`` is ``reasoning`` or absent and the
        text has a quoted ``'none'`` and, without ``param``, names the effort (OpenAI's "does not support
        'none'", or a pydantic "Input should be ..." with ``input_value='none'``); or when the text says
        reasoning cannot be disabled (OpenRouter's "Reasoning is mandatory ... cannot be disabled").
        Other errors that mention reasoning, such as a refused ``reasoning.summary``, are not counted.
        """
        status_code = cls._exception_status_code(exc)
        if status_code in _DISABLED_THINKING_NON_RETRY_STATUSES or (status_code is not None and status_code >= 500):
            return False

        body = cls._exception_attr(exc, "body")
        error = body.get("error", body) if isinstance(body, Mapping) else None
        param = str(error.get("param") or "").strip().lower() if isinstance(error, Mapping) else ""
        if param == "reasoning.effort":
            return True
        if param not in ("", "reasoning"):
            return False

        error_text = cls._exception_text(exc).lower()
        if _QUOTED_NONE.search(error_text) and (param or "effort" in error_text):
            return True
        mentions_reasoning = "reasoning" in error_text or "thinking" in error_text or "思考" in error_text
        return mentions_reasoning and any(marker in error_text for marker in _CANNOT_DISABLE_MARKERS)


def _naming_strength(text: str, name: str) -> int:
    """How plainly ``text`` names the field ``name``: after "parameter" (2), in quotes (1) or as a bare word (0)."""
    escaped = re.escape(name)
    if re.search(rf"\b(?:parameter|field|argument)s?\W{{0,3}}{escaped}(?![a-z0-9_])", text):
        return 2
    if re.search(rf"['\"`]{escaped}['\"`]", text):
        return 1
    return 0
