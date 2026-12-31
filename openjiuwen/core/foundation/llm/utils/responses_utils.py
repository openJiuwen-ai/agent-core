# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Data mapping helpers for the OpenAI account Responses backend."""

from __future__ import annotations

import functools
import json
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Container, Iterable, Mapping, Optional, Union

import httpx
from pydantic import BaseModel

from openjiuwen.core.common.logging import llm_logger as logger
from openjiuwen.core.common.utils.header_utils import sanitize_headers
from openjiuwen.core.foundation.llm.schema.message import (
    OPENJIUWEN_TOOL_ATTACHMENTS_METADATA,
    AssistantMessage,
    BaseMessage,
    ToolMessage,
    UsageMetadata,
)
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.schema.stream_event import ModelStreamEvent, ModelStreamEventKind
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils.message_attachments import (
    tool_output_with_files,
    tool_output_with_followup,
    user_attachment_part,
    user_image_part,
    within_request_limits,
)
from openjiuwen.core.foundation.llm.utils.provider_error import summarize_provider_error_text
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import ToolMediaClip, ToolMediaFollowup
from openjiuwen.core.foundation.llm.utils.request_sanitizer import (
    clean_unicode, normalize_model_messages, sanitize_message_content, diagnostic_request,
)
from openjiuwen.core.foundation.llm.utils.responses_items import (
    RESPONSES_ITEMS_KEY,
    is_sealed_reasoning,
    reasoning_texts,
    saved_items_value,
    saved_reply_items,
    sealed_copy_key,
)
from openjiuwen.core.foundation.llm.utils.responses_tool_images import agent_image_part, tool_image_content
from openjiuwen.core.foundation.llm.utils.responses_tool_layout import (
    ToolLayout,
    announcement_item,
    plan_tool_layout,
)
from openjiuwen.core.foundation.tool import ToolInfo

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm.utils.endpoint_profiles import ResponsesEndpointRules
    from openjiuwen.core.foundation.llm.utils.responses_plan import ResponsesRequestPlan

# Cap for provider error metadata copied into error text (e.g. OpenRouter's error.metadata.raw).
_MAX_ERROR_METADATA_CHARS = 500
# Caps for the error raised on a stream event that is not valid JSON.
_MAX_GARBLED_EVENT_MESSAGE_CHARS = 500
_MAX_GARBLED_EVENT_SAMPLE_CHARS = 200
# A function_call item id OpenAI accepts starts with "fc".
_FUNCTION_CALL_ITEM_ID_PREFIX = "fc_"
# Marks reasoning sent back as an assistant message, when its sealed copy can't go.
_EARLIER_REASONING = "[Earlier reasoning]\n"
# A snapshot date a provider adds to the model that answered: "gpt-4.1" answers as "gpt-4.1-2025-04-14".
_SNAPSHOT_DATE = re.compile(r"-\d{4}-\d{2}-\d{2}$")
# A variant on a row with ``model_variants``: "deepseek/deepseek-v4-flash:free" is that model.
_MODEL_VARIANT = re.compile(r":[^/:]*$")


class OpenAIAccountResponsesError(Exception):
    """Raised when Responses API data cannot be prepared or parsed.

    ``details`` is optional extra information for retry logic. For example,
    ``{"should_retry": False}`` tells the model-call retry rail not to retry.
    ``stream_update`` is set when a stream fails after its first event and the caller
    asked for typed updates: the chunk that reports the failure as one (see
    ``ResponsesStreamParser.failure_chunk``).
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        body: Any = None,
        details: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.body = body
        self.details = details
        self.stream_update: Optional[AssistantMessageChunk] = None

    def __str__(self) -> str:
        return self.message


class ResponsesStreamInterruptedError(OpenAIAccountResponsesError):
    """Raised when a Responses stream breaks before its closing event.

    ``reason`` says how the stream broke:

    - :attr:`CONNECTION_LOST`: the connection dropped while the reply was streaming.
    - :attr:`MISSING_CLOSING_EVENT`: the stream ended without ``response.completed``
      or ``response.incomplete``.
    - :attr:`GARBLED_EVENT`: an event could not be read.

    ``partial`` holds what the stream delivered before it broke (text, reasoning
    and tool calls merged into one chunk), or None if nothing arrived. The reply
    is unfinished, so it must not be used as an answer.
    """

    CONNECTION_LOST = "connection_lost"
    MISSING_CLOSING_EVENT = "missing_closing_event"
    GARBLED_EVENT = "garbled_event"

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        partial: Optional[AssistantMessageChunk] = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.partial = partial

    def __reduce__(self):
        # ``reason`` is keyword-only, so the default rebuild from ``args`` alone would fail
        # in copy, deepcopy and pickle.
        return functools.partial(type(self), reason=self.reason), (self.message,), self.__dict__


@diagnostic_request
def build_request_body(
    *,
    model: str,
    messages: Union[str, list[BaseMessage], list[dict]],
    tools: Union[list[ToolInfo], list[dict], None] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    max_tokens: Optional[int] = None,
    stop: Optional[str] = None,
    reasoning: Optional[dict[str, Any]] = None,
    include_reasoning_encrypted_content: bool = True,
    tool_choice: Union[str, dict, None] = "auto",
    parallel_tool_calls: bool = True,
    store: bool = False,
    extra_body: Optional[dict[str, Any]] = None,
    plan: Optional[ResponsesRequestPlan] = None,
) -> dict[str, Any]:
    """Create a Responses API request body from OpenJiuwen message objects.

    ``plan`` is the request plan, worked out once per request (see ``responses_plan``); it
    goes on to :func:`convert_messages`. Without one, the body is built as before.

    Where the plan announces tools (``plan.announces_tools``), a tool added since the earlier
    requests is announced with an ``additional_tools`` item at the end of the input, and the
    top-level list stays as it was (see ``responses_tool_layout``).
    """
    if not model:
        raise OpenAIAccountResponsesError("OpenAI account Responses request requires a model.")

    response_tools = convert_tools(tools)
    layout = (
        plan_tool_layout(messages, response_tools, origin=plan.origin)
        if plan is not None and plan.announces_tools and response_tools
        else None
    )
    instructions, input_items = convert_messages(
        messages, plan=plan, tool_announcements=layout.earlier if layout is not None else None
    )
    if layout is not None:
        _log_tool_layout(layout)
        if layout.added:
            input_items.append(announcement_item(layout.added))
    body: dict[str, Any] = {
        "model": model,
        "instructions": instructions,
        "input": input_items,
        "store": store,
    }

    request_options = {
        "temperature": temperature,
        "top_p": top_p,
        "max_output_tokens": max_tokens,
        "stop": stop,
        "reasoning": reasoning,
    }
    for key, value in request_options.items():
        if value is not None:
            body[key] = value

    if response_tools:
        body["tools"] = layout.tools if layout is not None else response_tools
        body["parallel_tool_calls"] = parallel_tool_calls
        if tool_choice is not None:
            body["tool_choice"] = tool_choice

    if include_reasoning_encrypted_content:
        body["include"] = ["reasoning.encrypted_content"]
    expanded = expand_nested_extra_body(extra_body)
    if expanded:
        body.update(expanded)
    if "tool_choice" in body:
        body["tool_choice"] = _responses_tool_choice(body["tool_choice"])
    _move_response_format_to_text(body)
    cleaned = sanitize_message_content(clean_unicode(body))
    if isinstance(body.get("input"), list):
        # clean_unicode copies every dict, so each tool follow-up message gets its record back.
        cleaned["input"] = [_with_followup_record(item, new) for item, new in zip(body["input"], cleaned["input"])]
    return cleaned


def _with_followup_record(item: Any, cleaned_item: Any) -> Any:
    """``cleaned_item``, the cleaned copy of ``item``, with the clip records of ``item`` if it has them."""
    if not isinstance(item, ToolMediaFollowup):
        return cleaned_item
    clips = [
        clip._replace(pointer=clean_unicode(clip.pointer), note=clean_unicode(clip.note),
                      over_limit_note=clean_unicode(clip.over_limit_note))
        for clip in item.clips
    ]
    return ToolMediaFollowup(cleaned_item, clips)


def _log_tool_layout(layout: ToolLayout) -> None:
    if layout.reset_reason:
        logger.info("Responses request sends the whole tool list at the top again: %s.", layout.reset_reason)
    if layout.added:
        names = ", ".join(str(tool.get("name") or tool.get("type")) for tool in layout.added)
        logger.info("Responses request announces tools added mid-task: %s", names)


def expand_nested_extra_body(extra_body: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Flatten a one-level nested ``extra_body`` into root request fields.

    Callers often pass ``model_config.model_dump()`` which may itself contain
    an ``extra_body`` key (e.g. ``{"extra_body": {"thinking": ...}}``). The
    Responses wire format needs those fields at the body root, not nested.
    Outer keys win over nested keys on conflict.
    """
    if not extra_body:
        return {}
    pending = dict(extra_body)
    nested = pending.pop("extra_body", None)
    expanded: dict[str, Any] = {}
    if isinstance(nested, dict):
        expanded.update(nested)
    expanded.update(pending)
    return expanded


def _move_response_format_to_text(body: dict[str, Any]) -> None:
    """Translate a chat-style ``response_format`` into the Responses ``text.format`` field.

    Other ``text`` settings are kept. A ``text.format`` the caller already set takes precedence.
    """
    if "response_format" not in body:
        return
    response_format = body.pop("response_format")
    if response_format is None:
        return

    text_format = _text_format_from_response_format(response_format)
    if text_format is None:
        body["response_format"] = response_format
        return

    text = dict(body["text"]) if isinstance(body.get("text"), dict) else {}
    if "format" in text:
        logger.warning("Responses request sets both response_format and text.format; keeping text.format")
    else:
        text["format"] = text_format
    body["text"] = text


def _text_format_from_response_format(response_format: Any) -> Optional[dict[str, Any]]:
    """Map a chat-style ``response_format`` dict to a Responses ``text.format`` dict.

    ``json_schema`` formats are flattened: ``name``, ``schema``, ``strict`` and ``description``
    move up next to ``type``. Other formats (``json_object``, ``text``) are used as they are.
    """
    if not isinstance(response_format, dict) or not response_format.get("type"):
        return None
    json_schema = response_format.get("json_schema")
    if response_format["type"] == "json_schema" and isinstance(json_schema, dict):
        return {"type": "json_schema", **json_schema}
    return dict(response_format)


def build_headers(
    *,
    access_token: Optional[str],
    session_id: Optional[str] = None,
    extra_headers: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """Create HTTP headers for a Responses request.

    ``access_token=None`` means the server needs no key: no ``Authorization`` header is
    sent, as in Chat Completions mode. An empty token is still an error.
    """
    if access_token is not None and not access_token:
        raise OpenAIAccountResponsesError("OpenAI account Responses request requires an access token.")

    headers = sanitize_headers(extra_headers)
    if access_token is not None:
        headers["Authorization"] = f"Bearer {access_token}"
    headers["Accept"] = "application/json"
    headers["Content-Type"] = "application/json"
    if session_id:
        headers["session_id"] = session_id
        headers["x-client-request-id"] = session_id
    return headers


def convert_messages(
    messages: Union[str, list[BaseMessage], list[dict]],
    *,
    plan: Optional[ResponsesRequestPlan] = None,
    tool_announcements: Optional[Mapping[int, dict[str, Any]]] = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Map OpenJiuwen messages to Responses ``instructions`` and ``input``.

    ``plan`` is the request plan (see ``responses_plan``). Without one, the input is built as before.
    With one, each assistant reply's saved reasoning goes back in the shape the plan's rules row
    names (see :class:`_ReasoningReplay`), and the files and videos sent natively keep to the row's
    limits for one request (see ``within_request_limits``).
    ``tool_announcements`` maps the position of a message in ``messages`` to an ``additional_tools``
    item, which goes just before that message's first item.
    """
    return within_request_limits(
        functools.partial(_convert_message_list, messages, tool_announcements=tool_announcements),
        plan,
    )


def _convert_message_list(
    messages: Union[str, list[BaseMessage], list[dict]],
    plan: Optional[ResponsesRequestPlan],
    *,
    tool_announcements: Optional[Mapping[int, dict[str, Any]]] = None,
) -> tuple[str, list[dict[str, Any]]]:
    instructions: list[str] = []
    inputs: list[dict[str, Any]] = []
    # The audio and video parts of each tool output that go after its run of outputs, by the output's id.
    followups: dict[int, list[ToolMediaClip]] = {}
    fallback_tool_call_index = 0
    replay = _ReasoningReplay.for_plan(plan)

    message_dicts = _message_dicts(messages)
    ready_made = [_ready_made_item(message) for message in message_dicts]
    # Empty text in Chat-style messages is cleaned (see request_sanitizer). A ready-made item is
    # left out of the cleaning (None is skipped), so it goes as it is, with no content added.
    cleaned = normalize_model_messages([None if item else message for message, item in zip(message_dicts, ready_made)])
    for position, (original, message, item) in enumerate(zip(message_dicts, cleaned, ready_made)):
        if tool_announcements and position in tool_announcements:
            inputs.append(tool_announcements[position])
        if item is not None:
            # Already a Responses item (reasoning, function_call, a Responses message, ...): send it as is.
            inputs.append(item)
            continue

        role = str(message.get("role") or "user")
        content_text = _content_as_text(message.get("content"))

        if role in {"system", "developer"}:
            if content_text:
                instructions.append(content_text)
            continue

        if role == "tool":
            tool_result = _tool_result_item(message, content_text)
            if tool_result is not None and plan is not None:
                # A tool's files and video go inside where the provider takes them, and its audio and other
                # video in a user message after the tool results (see message_attachments).
                tool_result, clips = tool_output_with_followup(tool_result, message, plan)
                tool_result = tool_output_with_files(tool_result, message, plan)
                if clips:
                    followups[id(tool_result)] = clips
            if tool_result is not None:
                inputs.append(tool_result)
            continue

        if role == "assistant":
            call_items = []
            for tool_call in message.get("tool_calls") or []:
                call_items.append(_response_input_tool_call(tool_call, fallback_index=fallback_tool_call_index))
                fallback_tool_call_index += 1
            # Judged on the text as written, before cleaning (see request_sanitizer): an empty turn's note isn't
            # text the reasoning led to, and reasoning before blank text that is cleaned away still goes back.
            has_text = bool(_content_as_text(original.get("content")))
            before_text, before_call = (
                replay.placed_reasoning(message, has_text=has_text, call_items=call_items)
                if replay is not None
                else ([], {})
            )
            inputs.extend(before_text)
            if content_text:
                inputs.append(
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": content_text}],
                    }
                )
            for call_item in call_items:
                inputs.extend(before_call.get(call_item["call_id"], []))
                inputs.append(call_item)
            continue

        content = message.get("content")
        if plan is not None:
            # Tool images go with their calls and fit the provider's limits (see responses_tool_images).
            # The call-id map counts the parts as written, and cleaning drops blank text parts; no writer
            # puts one in a tool-image message, so the counts still match.
            content = tool_image_content(message, inputs, plan)
            if content is None:
                continue
            content_text = _content_as_text(content)
        inputs.append(
            {
                "role": "user",
                "content": _user_content_parts(content, content_text, plan),
            }
        )

    return "\n\n".join(instructions), _with_tool_followups(inputs, followups)


def _with_tool_followups(
    inputs: list[dict[str, Any]], followups: dict[int, list[ToolMediaClip]]
) -> list[dict[str, Any]]:
    """``inputs`` with one user message after each run of tool outputs, holding their audio and video.

    ``followups`` holds each output's clips by the output's id (see ``tool_output_with_followup``). The
    message keeps a record of them (see ``ToolMediaFollowup``).
    """
    if not followups:
        return inputs
    placed: list[dict[str, Any]] = []
    pending: list[ToolMediaClip] = []
    for item in inputs:
        is_output = item.get("type") == "function_call_output"
        if pending and not is_output:
            placed.append(_followup_message(pending))
            pending = []
        placed.append(item)
        if is_output:
            pending.extend(followups.get(id(item), []))
    if pending:
        placed.append(_followup_message(pending))
    return placed


def _followup_message(clips: list[ToolMediaClip]) -> ToolMediaFollowup:
    return ToolMediaFollowup({"role": "user", "content": [part for clip in clips for part in clip.parts]}, clips)


def convert_tools(tools: Union[list[ToolInfo], list[dict], None]) -> list[dict[str, Any]]:
    """Map tool declarations to the Responses ``tools`` shape."""
    if not tools:
        return []

    converted: list[dict[str, Any]] = []
    for tool in tools:
        converted.append(_tool_definition(tool))
    return converted


def parse_response(payload: dict[str, Any], *, model_name: str = "") -> AssistantMessage:
    """Turn a complete Responses API payload into an ``AssistantMessage``."""
    content_parts, reasoning_parts, tool_calls = _read_output_items(payload.get("output"))
    if not content_parts and payload.get("output_text"):
        content_parts.append(str(payload.get("output_text") or ""))

    return AssistantMessage(
        content="".join(content_parts),
        tool_calls=tool_calls or None,
        usage_metadata=_usage_from_payload(payload.get("usage"), model_name=model_name),
        finish_reason=_finish_reason(payload, has_tool_calls=bool(tool_calls)),
        reasoning_content="\n".join(reasoning_parts) if reasoning_parts else None,
        response_id=str(payload.get("id") or "") or None,
        response_model=str(payload.get("model") or model_name or "") or None,
        provider_metadata=_response_provider_metadata(payload),
    )


class ResponsesStreamParser:
    """Turn the Responses SSE events of one streamed response into chunks.

    Function-call arguments are streamed as they are generated
    (``response.output_item.added`` names the call, each
    ``response.function_call_arguments.delta`` extends it), so a long tool
    call shows progress instead of arriving all at once when its item
    completes; that progress is what time to first token and the stream idle
    timeout observe. ``response.output_item.done`` repeats the full item, and
    streamed chunks are concatenated downstream, so the parser remembers what
    it already emitted per item and the done event only contributes the part
    that was never streamed. This holds for tool-call arguments, answer text
    (including refusals) and reasoning, so a backend that skips the delta
    events still yields the complete item from the done event.

    Each tool-call fragment carries the position of its call (``index``) and
    its call id, so calls written at the same time stay apart when the chunks
    are merged.
    Reasoning parts (summary parts, ``reasoning_text`` parts, reasoning items)
    are separated by a newline, as :func:`parse_response` joins them.

    The stream ends with ``response.completed`` or ``response.incomplete``
    (:attr:`finished`); later events are ignored. ``response.failed``, ``error``
    and ``response.cancelled`` raise :class:`OpenAIAccountResponsesError`.

    The chunk of the closing event carries the reply's output items, tagged with
    ``origin``, in ``metadata["responses_items"]`` (see :mod:`responses_items`):
    the closing event's ``response.output`` when it lists items, else the items
    that ``response.output_item.done`` events closed. A backend may send some items
    only in the closing event. They are read into the reply when item ids tell them
    apart from what the stream delivered (see ``_undelivered_output``), after
    everything streamed before, while the saved items keep the output order. When the
    stream's ids are missing or not in the list, the reply keeps exactly what was
    streamed, and such an item is saved but not read. A stream without its closing
    event saves no items.

    With ``stream_events=True`` (a caller asked ``Model.stream`` for typed updates), the
    chunks also carry :class:`ModelStreamEvent` updates, and an event that adds nothing
    else gives a chunk with only updates. The chunks' text, reasoning and tool calls stay
    exactly as without them. A failure's update comes from :meth:`failure_chunk`.

    One parser instance serves exactly one response stream.
    """

    def __init__(
        self,
        *,
        model_name: str = "",
        origin: Optional[Mapping[str, str]] = None,
        stream_events: bool = False,
    ) -> None:
        self._model_name = model_name
        self._origin = dict(origin) if origin is not None else {"provider": "", "host": "", "model": model_name}
        # Items closed by output_item.done events, as (output index, item), in the order they closed.
        self._closed_output: list[tuple[Any, dict[str, Any]]] = []
        # Item ids of the messages, reasoning items and tool calls the stream delivered, and whether one had none.
        self._streamed_item_ids: set[str] = set()
        self._unnamed_item_streamed = False
        # How the text deltas named their items (see _item_keys): by item id and by output index, or "" for neither.
        self._text_item_keys: set[str] = set()
        # Call ids of the tool calls in the reply so far: streamed, or read from the closing event's list.
        self._delivered_call_ids: set[str] = set()
        # Response item id -> (tool call id, the added event's own call id (may be empty),
        # arguments emitted so far, position of the call).
        self._streamed_calls: dict[str, tuple[str, str, str, int]] = {}
        # Tool call id (else item id) -> position of the call among this response's function calls.
        self._call_indexes: dict[str, int] = {}
        self._call_count = 0
        # Whether a function call was emitted, so the terminal event can report
        # ``tool_calls`` as Chat Completions does.
        self._has_function_call = False
        # Text pieces emitted for each message or reasoning item.
        self._streamed_text = _StreamedItems()
        self._streamed_reasoning = _StreamedItems()
        # The piece list the event being read added to, or that its done event closed: the
        # typed updates use it to find the item the parser put the event's text in.
        self._event_pieces: Optional[list[str]] = None
        # The position of the call a done event closed, also when the event adds nothing to the call.
        self._event_call_index: Optional[int] = None
        # Item key -> what the ``output_item.done`` event that closed it held, so a repeat adds nothing.
        self._closed_items: dict[str, tuple[str, str, str]] = {}
        # The reasoning part the last reasoning delta belonged to; a new part starts on a new line.
        self._reasoning_part: Optional[tuple[int, str, Any]] = None
        self._reasoning_emitted = False
        self._finished = False
        self._partial = _PartialOutput()
        # The typed updates, made only for a caller that asked for them.
        self._updates = _StreamUpdates() if stream_events else None

    @property
    def finished(self) -> bool:
        """Whether the closing event (``response.completed`` or ``response.incomplete``) was parsed."""
        return self._finished

    def partial_output(self) -> Optional[AssistantMessageChunk]:
        """Return what this stream has delivered so far as one chunk, or None if nothing came."""
        return self._partial.chunk()

    def parse(self, event: Optional[dict[str, Any]]) -> Optional[AssistantMessageChunk]:
        """Turn one Responses SSE event into an ``AssistantMessageChunk``.

        Args:
            event: One decoded SSE event, or None for an empty block.

        Returns:
            The chunk the event contributes, or None when it carries nothing
            or arrives after the closing event.

        Raises:
            OpenAIAccountResponsesError: When the event reports a failed or cancelled response.
        """
        if not event or self._finished:
            return None
        if self._updates is not None:
            self._updates.begin(event)
        self._event_pieces = None
        chunk = self._parse_event(event)
        if chunk is not None:
            self._partial.add(chunk)
        if self._updates is not None:
            chunk = self._updates.end(event, chunk, self._event_pieces)
        return chunk

    def failure_chunk(self, error: OpenAIAccountResponsesError) -> Optional[AssistantMessageChunk]:
        """The chunk that reports ``error`` as a typed update; the client sends it just before raising the error.

        ``response failed`` for a failed or cancelled response, ``stream interrupted`` for a
        :class:`ResponsesStreamInterruptedError`. None when the caller did not ask for
        updates, or when no event came before the error.
        """
        return self._updates.failure_chunk(error) if self._updates is not None else None

    def _parse_event(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        event_type = str(event.get("type") or event.get("event") or "")
        if event_type in {"response.output_text.delta", "response.refusal.delta"}:
            return self._text_delta_chunk(event)
        if event_type in {"response.reasoning_text.delta", "response.reasoning_summary_text.delta"}:
            return self._reasoning_delta_chunk(event, event_type=event_type)
        if event_type == "response.output_item.added":
            return self._added_function_call_chunk(event)
        if event_type == "response.function_call_arguments.delta":
            return self._function_call_arguments_delta_chunk(event)
        if event_type == "response.output_item.done":
            return self._read_done_item(event)
        if event_type in {"response.completed", "response.incomplete"}:
            self._finished = True
            return self._closing_chunk(event, event_type)
        if event_type in {"response.failed", "error"}:
            raise OpenAIAccountResponsesError(_stream_error_message(event))
        if not event_type and isinstance(event.get("error"), dict):
            # Some OpenAI-compatible proxies send an error Chat-style: data: {"error": {...}}, with no type.
            raise OpenAIAccountResponsesError(_stream_error_message(event))
        if event_type == "response.cancelled":
            # Someone stopped this response on purpose; asking again would not help.
            raise OpenAIAccountResponsesError(
                "Responses stream was cancelled before the response finished.",
                details={"should_retry": False},
            )
        return None

    def _text_delta_chunk(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        delta = str(event.get("delta") or "")
        if not delta:
            return None
        self._note_streamed_item(event.get("item_id"))
        self._text_item_keys.update(_item_keys(event.get("item_id"), event.get("output_index")))
        self._event_pieces = self._streamed_text.pieces_for(event)
        self._event_pieces.append(delta)
        return AssistantMessageChunk(content=delta, finish_reason="null")

    def _reasoning_delta_chunk(self, event: dict[str, Any], *, event_type: str) -> Optional[AssistantMessageChunk]:
        delta = str(event.get("delta") or "")
        if not delta:
            return None
        self._note_streamed_item(event.get("item_id"))
        item_pieces = self._event_pieces = self._streamed_reasoning.pieces_for(event)
        index_field = "summary_index" if event_type == "response.reasoning_summary_text.delta" else "content_index"
        index = event.get(index_field)
        previous = self._reasoning_part
        if index is None and previous is not None and previous[:2] == (id(item_pieces), event_type):
            # A delta without its index continues the part before it.
            index = previous[2]
        part = (id(item_pieces), event_type, index)
        separator = "\n" if self._reasoning_emitted and part != self._reasoning_part else ""
        if item_pieces:
            item_pieces.extend((separator, delta))
        else:
            # A separator before an item's first part sits between items, not inside this one.
            item_pieces.append(delta)
        self._reasoning_part = part
        self._reasoning_emitted = True
        return AssistantMessageChunk(content="", reasoning_content=separator + delta, finish_reason="null")

    def _added_function_call_chunk(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return None
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            # Without an item id the deltas cannot be attributed; the done
            # event will deliver the whole call instead.
            return None
        self._note_streamed_item(item_id, item.get("call_id"))
        own_call_id = str(item.get("call_id") or "")
        call_index = self._call_index(own_call_id or item_id)
        tool_call = _tool_call_from_response_item(item, index=call_index)
        initial_arguments = _json_argument_string(item.get("arguments") or "")
        tool_call.arguments = initial_arguments
        self._streamed_calls[item_id] = (tool_call.id or "", own_call_id, initial_arguments, call_index)
        self._has_function_call = True
        return AssistantMessageChunk(content="", tool_calls=[tool_call], finish_reason="null")

    def _function_call_arguments_delta_chunk(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        item_id = str(event.get("item_id") or "").strip()
        delta = str(event.get("delta") or "")
        streamed = self._streamed_calls.get(item_id)
        if streamed is None or not delta:
            return None
        call_id, own_call_id, emitted_arguments, call_index = streamed
        self._streamed_calls[item_id] = (call_id, own_call_id, emitted_arguments + delta, call_index)
        return AssistantMessageChunk(
            content="",
            tool_calls=[
                ToolCall(
                    id=call_id,
                    type="function",
                    name="",
                    arguments=delta,
                    index=call_index,
                    response_item_id=item_id,
                ),
            ],
            finish_reason="null",
        )

    def _read_done_item(
        self, event: dict[str, Any], *, listed_in: Optional[list[Any]] = None
    ) -> Optional[AssistantMessageChunk]:
        """The chunk of an item a done event closes, with the item's updates when they were asked for.

        ``listed_in`` is the closing event's list, for an item read from it.
        """
        closed = len(self._closed_output)
        self._event_pieces = self._event_call_index = None
        chunk = self._done_output_item_chunk(event)
        if self._updates is not None and len(self._closed_output) > closed:
            # Not a repeated done event: the event closed an item.
            self._updates.read_done_item(
                event, chunk, self._event_pieces, call_index=self._event_call_index, listed_in=listed_in
            )
        return chunk

    def _done_output_item_chunk(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        item = event.get("item")
        if not isinstance(item, dict):
            return None
        if self._is_repeated_done(event, item):
            logger.debug("Ignoring a repeated Responses output_item.done event for item %s.", item.get("id"))
            return None
        self._closed_output.append((event.get("output_index"), item))
        item_type = item.get("type")
        if item_type in ("message", "reasoning", "function_call"):
            self._note_streamed_item(item.get("id"), item.get("call_id"))
        if item_type == "function_call":
            return self._done_function_call_chunk(item)
        if item_type == "message":
            full = "".join(_message_content_text(item))
            self._event_pieces = self._streamed_text.pop(event, item, full)
            rest = _unstreamed_rest(_joined(self._event_pieces), full, item=item)
            return AssistantMessageChunk(content=rest, finish_reason="null") if rest else None
        if item_type == "reasoning":
            full = "\n".join(_reasoning_text(item))
            self._event_pieces = self._streamed_reasoning.pop(event, item, full)
            streamed = _joined(self._event_pieces)
            # The item is closed, so the next reasoning delta starts a new part.
            self._reasoning_part = None
            rest = _unstreamed_rest(streamed, full, item=item)
            if not rest:
                return None
            if streamed is None and self._reasoning_emitted:
                rest = "\n" + rest
            self._reasoning_emitted = True
            return AssistantMessageChunk(content="", reasoning_content=rest, finish_reason="null")
        return None

    def _is_repeated_done(self, event: dict[str, Any], item: dict[str, Any]) -> bool:
        """Whether this ``output_item.done`` event repeats the one that already closed this item.

        An item is recognised by its item id or its output index. A gateway may reuse those for
        another item, so the event is a repeat only if it also has the same type, call id and
        content (text, reasoning or arguments) as the earlier one.
        """
        keys = [key for key in _item_keys(item.get("id"), event.get("output_index")) if key]
        signature = _done_item_signature(item)
        if any(self._closed_items.get(key) == signature for key in keys):
            return True
        for key in keys:
            self._closed_items[key] = signature
        return False

    def _closing_chunk(self, event: dict[str, Any], event_type: str) -> AssistantMessageChunk:
        """The chunk of ``response.completed`` or ``response.incomplete``, with the reply's saved items."""
        response = event.get("response")
        final_output = response.get("output") if isinstance(response, dict) else None
        if not isinstance(final_output, list) or not final_output:
            final_output = None
        undelivered = self._undelivered_output(final_output) if final_output is not None else []
        # Built after the undelivered items are read: one of them may be the reply's first tool call.
        closing = _terminal_stream_chunk(
            event,
            event_type=event_type,
            model_name=self._model_name,
            has_tool_calls=self._has_function_call,
        )
        usage = closing.usage_metadata
        # (output index, item): a closing list's place is the item's output index.
        output = list(enumerate(final_output)) if final_output is not None else self._closed_output_in_order()
        saved = saved_reply_items(
            [item for _, item in output],
            origin=self._origin,
            reasoning_tokens=usage.reasoning_tokens if usage is not None else 0,
            text_streamed={place for place, (index, item) in enumerate(output) if self._got_text_deltas(index, item)},
        )
        update: dict[str, Any] = {"metadata": {RESPONSES_ITEMS_KEY: saved}}
        if undelivered:
            # Joined here, not added as chunks: adding would renumber the tool calls.
            tool_calls = [call for chunk in undelivered for call in chunk.tool_calls or ()]
            update.update(
                content="".join(chunk.content for chunk in undelivered if isinstance(chunk.content, str)),
                reasoning_content="".join(chunk.reasoning_content or "" for chunk in undelivered) or None,
                tool_calls=tool_calls or None,
            )
        if self._updates is not None:
            self._updates.read_closing_event(event, event_type, final_output)
        return closing.model_copy(update=update)

    def _undelivered_output(self, output: list[Any]) -> list[AssistantMessageChunk]:
        """Chunks for the items of the closing event's list that the stream didn't deliver.

        Listed items are told apart from streamed ones by ids only, never by content or place
        in the list. When the stream delivered nothing, every listed item is read. Otherwise
        the list is read only when every message, reasoning item and tool call the stream
        delivered had an item id that the list holds too; then the listed items with an id the
        stream never used are read. When a streamed item had no id, or its id isn't in the
        list, nothing is read: a gateway that drops or renames ids leaves no safe way to tell a
        copy of a streamed item from a new one. A tool call is read once per call id: a listed
        call whose call id the stream delivered, or an earlier listed call had, is a copy.
        """
        items = [item for item in output if isinstance(item, dict)]
        if self.partial_output() is not None:
            listed = [(str(item.get("id") or "").strip(), item) for item in items]
            if self._unnamed_item_streamed or not self._streamed_item_ids <= {item_id for item_id, _ in listed}:
                return []
            items = [item for item_id, item in listed if item_id and item_id not in self._streamed_item_ids]
            # The stream's own items are all paired, so none of their streamed parts belongs to what is left.
            self._streamed_text, self._streamed_reasoning, self._streamed_calls = _StreamedItems(), _StreamedItems(), {}
        chunks = []
        for item in items:
            if str(item.get("call_id") or "").strip() in self._delivered_call_ids:
                # A copy of a tool call the reply already holds: streamed, or listed before.
                continue
            chunk = self._read_done_item({"item": item}, listed_in=output)
            if chunk is not None:
                chunks.append(chunk)
        return chunks

    def _note_streamed_item(self, item_id: Any, call_id: Any = None) -> None:
        """Remember the item id of a message, reasoning item or tool call the reply got, and a call's id."""
        item_id = str(item_id or "").strip()
        if item_id:
            self._streamed_item_ids.add(item_id)
        else:
            self._unnamed_item_streamed = True
        call_id = str(call_id or "").strip()
        if call_id:
            self._delivered_call_ids.add(call_id)

    def _closed_output_in_order(self) -> list[tuple[Any, dict[str, Any]]]:
        """The (output index, item) pairs done events closed, in output order when every event gave its index."""
        closed = self._closed_output
        if all(isinstance(index, int) and not isinstance(index, bool) for index, _ in closed):
            closed = sorted(closed, key=lambda pair: pair[0])
        return list(closed)

    def _got_text_deltas(self, output_index: Any, item: Any) -> bool:
        """Whether text deltas named this output item, by its item id or its output index, or named no item."""
        keys = _item_keys(item.get("id"), output_index) if isinstance(item, dict) else []
        return any(key in self._text_item_keys for key in [*keys, ""])

    def _done_function_call_chunk(self, item: dict[str, Any]) -> AssistantMessageChunk:
        item_id = str(item.get("id") or "").strip()
        own_call_id = str(item.get("call_id") or "")
        streamed_key = self._streamed_call_key(item_id, own_call_id)
        streamed = self._streamed_calls.pop(streamed_key, None) if streamed_key is not None else None
        # A streamed call keeps its position; one sent only here gets the next free one.
        call_index = streamed[3] if streamed is not None else self._call_index(own_call_id or item_id)
        self._event_call_index = call_index
        tool_call = _tool_call_from_response_item(item, index=call_index)
        tool_calls: Optional[list[ToolCall]] = [tool_call]
        if streamed is not None:
            _, _, emitted_arguments, _ = streamed
            if not tool_call.arguments.startswith(emitted_arguments):
                # The streamed fragments are already concatenated downstream
                # and cannot be retracted; keep them rather than duplicate.
                logger.warning(
                    "Responses function call %s arguments diverged from the streamed deltas; "
                    "keeping the streamed arguments.",
                    item_id,
                )
                remainder = ""
            else:
                remainder = tool_call.arguments[len(emitted_arguments):]
            if remainder:
                tool_call.name = ""
                tool_call.arguments = remainder
            else:
                # Omit empty tool_calls so deferred done events do not append ghost calls in __add__.
                tool_calls = None
        self._has_function_call = True
        return AssistantMessageChunk(
            content="",
            tool_calls=tool_calls,
            finish_reason="tool_calls",
        )

    def _streamed_call_key(self, item_id: str, call_id: str) -> Optional[str]:
        """Item id under which the call a done event closes was streamed, if it was.

        ``call_id`` is the done event's own call id, which may be empty. Normally the call is the
        one streamed under the done event's item id; a call id that only one of the two events
        carries doesn't make it another call. If a gateway changed the item id, or reused it for
        a call with another call id, the call is found by its call id instead.
        """
        streamed = self._streamed_calls.get(item_id)
        if streamed is not None and not (call_id and streamed[1] and streamed[1] != call_id):
            return item_id
        if call_id:
            return next((key for key, found in self._streamed_calls.items() if found[1] == call_id), None)
        return None

    def _call_index(self, call_key: str) -> int:
        """Position of a function call in this response, in the order calls first appeared.

        ``call_key`` is the tool call id, else the item id; an empty key always starts a new call.
        """
        if call_key in self._call_indexes:
            return self._call_indexes[call_key]
        index = self._call_count
        self._call_count += 1
        if call_key:
            self._call_indexes[call_key] = index
        return index


class _PartialOutput:
    """Text, reasoning and tool calls one stream has delivered so far.

    Pieces are kept in lists, so a long stream costs no repeated copying. They are
    joined into one chunk only when a broken stream reports what it delivered.
    """

    def __init__(self) -> None:
        self._content: list[str] = []
        self._reasoning: list[str] = []
        # Call index -> (first fragment of the call, its argument pieces), in the order calls appeared.
        self._calls: dict[Optional[int], tuple[ToolCall, list[str]]] = {}

    def add(self, chunk: AssistantMessageChunk) -> None:
        if isinstance(chunk.content, str) and chunk.content:
            self._content.append(chunk.content)
        if chunk.reasoning_content:
            self._reasoning.append(chunk.reasoning_content)
        for call in chunk.tool_calls or ():
            # The parser gives every fragment of a call that call's index (also its provider
            # index, which AssistantMessageChunk.__add__ matches fragments by).
            if call.index not in self._calls:
                self._calls[call.index] = (call, [call.arguments])
                continue
            first, arguments = self._calls[call.index]
            arguments.append(call.arguments)
            if not first.name and call.name:
                self._calls[call.index] = (first.model_copy(update={"name": call.name}), arguments)

    def chunk(self) -> Optional[AssistantMessageChunk]:
        if not (self._content or self._reasoning or self._calls):
            return None
        tool_calls = [
            call.model_copy(update={"arguments": "".join(arguments)}) for call, arguments in self._calls.values()
        ]
        return AssistantMessageChunk(
            content="".join(self._content),
            reasoning_content="".join(self._reasoning) or None,
            tool_calls=tool_calls or None,
            finish_reason="null",
        )


# Event types the parser reads; ``response.failed``, ``error`` and ``response.cancelled`` raise.
_PARSED_EVENT_TYPES = frozenset(
    {
        "response.created",
        "response.output_item.added",
        "response.output_item.done",
        "response.output_text.delta",
        "response.refusal.delta",
        "response.reasoning_text.delta",
        "response.reasoning_summary_text.delta",
        "response.function_call_arguments.delta",
        "response.completed",
        "response.incomplete",
    }
)
# Event types that give no typed update: they report progress, or repeat what the deltas
# and ``output_item.done`` already say. Every other type becomes a provider event.
_SILENT_EVENT_TYPES = frozenset(
    {
        "response.queued",
        "response.in_progress",
        "response.content_part.added",
        "response.content_part.done",
        "response.output_text.done",
        "response.refusal.done",
        "response.reasoning_text.done",
        "response.reasoning_summary_part.added",
        "response.reasoning_summary_part.done",
        "response.reasoning_summary_text.done",
        "response.function_call_arguments.done",
    }
)


@dataclass(eq=False)
class _OpenItem:
    """An item whose updates started and have not finished. Each of its updates carries this identity.

    ``pieces`` (the parser's list of the item's streamed text or reasoning) or ``tool_call_index``
    (a call's position, by which the parser keeps its calls apart) ties the item to the parser's
    own record of it, once the parser has one. ``announced`` is set once an ``output_item.added``
    event named the item, and ``announced_id`` is the item id it gave, which the item's updates
    may not carry (they keep the id the first one had).
    """

    item_id: Optional[str]
    item_type: Optional[str]
    output_index: Optional[int]
    call_id: Optional[str] = None
    name: Optional[str] = None
    tool_call_index: Optional[int] = None
    pieces: Optional[list[str]] = None
    announced: bool = False
    announced_id: Optional[str] = None

    @property
    def tied(self) -> bool:
        """Whether the parser holds a record of this item."""
        return self.pieces is not None or self.tool_call_index is not None


class _StreamUpdates:
    """The typed updates (:class:`ModelStreamEvent`) of one Responses stream.

    They are read from the events and from the chunks the parser made, and never change
    those chunks. The updates of one event ride on its chunk; an event without a chunk
    gets one that holds only updates. The stream's first event starts the response, and
    an item's first update starts the item, so a stream that skips
    ``response.created`` or ``output_item.added`` still gives both.

    An update goes to the item the parser put the event's output in: the parser's list of an
    item's streamed text, or a call's position, decides. So deltas and done events pair as
    they do in the chunks, also when a gateway leaves out, reuses or changes item ids and
    output indexes. An event the parser keeps no record of (a hosted tool's item, a done event
    with nothing streamed before it) goes to an open item of its type that has no record either
    (see :meth:`_match`). An ``output_item.added`` event starts no item while the item it names
    is open (see :meth:`_announced_item`). Every update of an item keeps the item id and output
    index its first update had.
    """

    def __init__(self) -> None:
        self._pending: list[ModelStreamEvent] = []
        self._started = False
        self._response_id: Optional[str] = None
        self._event_type = ""
        self._open_items: list[_OpenItem] = []

    def begin(self, event: dict[str, Any]) -> None:
        """Start reading an event; the first one starts the response."""
        self._event_type = str(event.get("type") or event.get("event") or "")
        response = _dict_or_empty(event.get("response"))
        self._response_id = self._response_id or _text_or_none(response.get("id"))
        if not self._started:
            self._started = True
            self._push(
                ModelStreamEventKind.RESPONSE_STARTED,
                response_id=self._response_id,
                model=_text_or_none(response.get("model")),
            )

    def end(
        self, event: dict[str, Any], chunk: Optional[AssistantMessageChunk], pieces: Optional[list[str]]
    ) -> Optional[AssistantMessageChunk]:
        """Finish reading an event: return its chunk with its updates, or an update-only chunk.

        ``pieces`` is the parser's list that the event's text or reasoning went to.
        """
        event_type = self._event_type
        if event_type == "response.output_item.added":
            self._read_added_item(event, chunk)
        elif chunk is None:
            # A delta that added nothing (empty, or for a call the parser can't place) gives no update.
            if event_type not in _PARSED_EVENT_TYPES and event_type not in _SILENT_EVENT_TYPES:
                self._push(ModelStreamEventKind.PROVIDER_EVENT, event_type=event_type, data=event)
        elif event_type in {"response.output_text.delta", "response.refusal.delta"}:
            self._push_item(
                ModelStreamEventKind.TEXT_DELTA,
                self._streamed_item(event, "message", pieces),
                delta=str(chunk.content),
                refusal=event_type == "response.refusal.delta",
            )
        elif event_type in {"response.reasoning_text.delta", "response.reasoning_summary_text.delta"}:
            summary = event_type == "response.reasoning_summary_text.delta"
            self._push_item(
                ModelStreamEventKind.REASONING_DELTA,
                self._streamed_item(event, "reasoning", pieces),
                delta=chunk.reasoning_content or "",
                part="summary" if summary else "text",
                part_index=_optional_int(event.get("summary_index" if summary else "content_index")),
            )
        elif event_type == "response.function_call_arguments.delta":
            call = chunk.tool_calls[0]
            open_item = self._tied_item(None, call.index) or self._start(
                item_id=event.get("item_id"),
                item_type="function_call",
                output_index=_optional_int(event.get("output_index")),
                call=call,
            )
            self._push_item(ModelStreamEventKind.ARGUMENTS_DELTA, open_item, delta=call.arguments)
        return self._attach(chunk)

    def read_done_item(
        self,
        event: dict[str, Any],
        chunk: Optional[AssistantMessageChunk],
        pieces: Optional[list[str]],
        *,
        call_index: Optional[int] = None,
        listed_in: Optional[list[Any]] = None,
    ) -> None:
        """The updates of an item that an ``output_item.done`` event closed, or that was read from the closing list.

        The item is the one the parser paired the event with (``pieces``, its list of what was
        streamed for the item, or ``call_index``, the position of the call it closed, also when
        the chunk holds no part of the call), else an open item the event names, else a new one.
        What the deltas didn't deliver comes first as one delta, then ``item done``. A listed
        item's output index is its place in the list.
        """
        item = event["item"]
        item_id, item_type = _text_or_none(item.get("id")), _text_or_none(item.get("type"))
        status = _text_or_none(item.get("status"))
        call = chunk.tool_calls[0] if chunk is not None and chunk.tool_calls else None
        if call is not None:
            call_index = call.index
        if listed_in is None:
            output_index = _optional_int(event.get("output_index"))
        else:
            output_index = next((index for index, listed in enumerate(listed_in) if listed is item), None)
        open_item = self._tied_item(pieces, call_index) or self._match(
            item_type, item_id, output_index, item.get("call_id")
        )
        if open_item is None:
            # The parser reads the event as a new item. An item still open with the same id and type
            # is the one the provider closed with this event, which the parser kept apart from it
            # (a call whose call id changed at its done event, say): it is done too.
            for same in [found for found in self._open_items if item_id and found.item_id == item_id]:
                if same.item_type == item_type:
                    self._close(same, status)
            open_item = self._start(
                item_id=item_id,
                item_type=item_type,
                output_index=output_index,
                call_id=item.get("call_id"),
                name=item.get("name"),
                call=call,
            )
        if call is not None:
            open_item.call_id = open_item.call_id or _text_or_none(call.id)
            open_item.name = open_item.name or _text_or_none(call.name)
        if open_item.tool_call_index is None:
            open_item.tool_call_index = call_index
        if chunk is not None and chunk.content:
            self._push_item(
                ModelStreamEventKind.TEXT_DELTA, open_item, delta=str(chunk.content), refusal=_is_refusal(item)
            )
        if chunk is not None and chunk.reasoning_content:
            self._push_item(
                ModelStreamEventKind.REASONING_DELTA,
                open_item,
                delta=chunk.reasoning_content,
                part=_reasoning_part(item),
            )
        if call is not None and call.arguments:
            self._push_item(ModelStreamEventKind.ARGUMENTS_DELTA, open_item, delta=call.arguments)
        self._close(open_item, status)

    def read_closing_event(self, event: dict[str, Any], event_type: str, final_output: Optional[list[Any]]) -> None:
        """Close the items still open (their status from the closing list), then report the response done."""
        listed: dict[str, dict[str, Any]] = {}
        for item in final_output or ():
            item_id = _text_or_none(item.get("id")) if isinstance(item, dict) else None
            if item_id:
                listed.setdefault(item_id, item)
        for open_item in list(self._open_items):
            listed_item = listed.get(open_item.item_id or "")
            self._close(open_item, _text_or_none(listed_item.get("status")) if listed_item is not None else None)
        response = _dict_or_empty(event.get("response"))
        closing_status = "incomplete" if event_type == "response.incomplete" else "completed"
        self._push(
            ModelStreamEventKind.RESPONSE_DONE,
            response_id=_text_or_none(response.get("id")) or self._response_id,
            status=_text_or_none(response.get("status")) or closing_status,
            reason=_text_or_none(_dict_or_empty(response.get("incomplete_details")).get("reason")),
        )

    def failure_chunk(self, error: OpenAIAccountResponsesError) -> Optional[AssistantMessageChunk]:
        """An update-only chunk reporting ``error``; None if no event came before it."""
        if not self._started:
            return None
        open_item_ids = tuple(item.item_id for item in self._open_items if item.item_id)
        self._open_items = []
        if isinstance(error, ResponsesStreamInterruptedError):
            self._push(
                ModelStreamEventKind.STREAM_INTERRUPTED,
                reason=error.reason,
                message=str(error),
                open_item_ids=open_item_ids,
            )
        else:
            cancelled = self._event_type == "response.cancelled"
            self._push(
                ModelStreamEventKind.RESPONSE_FAILED,
                response_id=self._response_id,
                status="cancelled" if cancelled else "failed",
                reason="cancelled" if cancelled else None,
                message=str(error),
                open_item_ids=open_item_ids,
            )
        return self._attach(None)

    def _read_added_item(self, event: dict[str, Any], chunk: Optional[AssistantMessageChunk]) -> None:
        item = event.get("item")
        if not isinstance(item, dict):
            return
        item_id, item_type = _text_or_none(item.get("id")), _text_or_none(item.get("type"))
        output_index = _optional_int(event.get("output_index"))
        call = chunk.tool_calls[0] if chunk is not None and chunk.tool_calls else None
        if call is not None:
            # A call the parser streams: its position names its item.
            open_item = self._tied_item(None, call.index) or self._start(
                item_id=item_id,
                item_type=item_type,
                output_index=output_index,
                call_id=item.get("call_id"),
                name=item.get("name"),
                call=call,
            )
            if call.arguments:
                self._push_item(ModelStreamEventKind.ARGUMENTS_DELTA, open_item, delta=call.arguments)
        else:
            call_id = _text_or_none(item.get("call_id"))
            open_item = self._announced_item(item_type, item_id, output_index, call_id)
            if open_item is None:
                open_item = self._start(
                    item_id=item_id,
                    item_type=item_type,
                    output_index=output_index,
                    call_id=call_id,
                    name=item.get("name"),
                )
            else:
                # Already open: it keeps the item id its first update had, and gets the call id and name it lacked.
                open_item.call_id = open_item.call_id or call_id
                open_item.name = open_item.name or _text_or_none(item.get("name"))
        open_item.announced = True
        open_item.announced_id = open_item.announced_id or item_id

    def _announced_item(
        self, item_type: Optional[str], item_id: Optional[str], output_index: Optional[int], call_id: Optional[str]
    ) -> Optional[_OpenItem]:
        """The open item named by an ``output_item.added`` event the parser keeps no record of.

        Item ids decide when the event and the item both have one (the item's own, or the one an
        added event gave it); else both call ids decide. Else, when ids can't tell the two apart,
        the item's output index must not differ from the event's. Ids can't tell them apart when
        neither has an id (the event came twice, say), or when only one has and no added event
        named the item yet (its deltas came first). An id match wins over a looser one.
        """
        loose = None
        for found in self._open_items:
            if found.item_type != item_type:
                continue
            known_id = found.item_id or found.announced_id
            if item_id and known_id:
                if item_id in (found.item_id, found.announced_id):
                    return found
            elif call_id and found.call_id:
                if found.call_id == call_id:
                    return found
            elif not (found.announced and (item_id or known_id)):
                if output_index is None or found.output_index in (None, output_index):
                    loose = loose or found
        return loose

    def _streamed_item(self, event: dict[str, Any], item_type: str, pieces: list[str]) -> _OpenItem:
        """The item a text or reasoning delta belongs to: the one tied to ``pieces``, the parser's list for it."""
        open_item = self._tied_item(pieces, None)
        if open_item is None:
            # The parser's first piece of an item: tie its list to the item the delta names, or to a new one.
            item_id, output_index = event.get("item_id"), _optional_int(event.get("output_index"))
            open_item = self._match(item_type, item_id, output_index) or self._start(
                item_id=item_id, item_type=item_type, output_index=output_index
            )
            open_item.pieces = pieces
        return open_item

    def _tied_item(self, pieces: Optional[list[str]], call_index: Optional[int]) -> Optional[_OpenItem]:
        """The open item tied to the parser's list ``pieces``, or to the call position ``call_index``."""
        for open_item in self._open_items:
            if pieces is not None and open_item.pieces is pieces:
                return open_item
            if call_index is not None and open_item.tool_call_index == call_index:
                return open_item
        return None

    def _match(
        self,
        item_type: Any,
        item_id: Any,
        output_index: Optional[int],
        call_id: Any = None,
    ) -> Optional[_OpenItem]:
        """The open item of ``item_type`` with no record in the parser yet that an event names.

        When the event and the item both have an item id, the ids decide; else both call ids
        decide. Else the item's output index must not differ from the event's. An id match wins
        over a looser one.
        """
        item_type, item_id, call_id = _text_or_none(item_type), _text_or_none(item_id), _text_or_none(call_id)
        loose = None
        for open_item in self._open_items:
            if open_item.tied or open_item.item_type != item_type:
                continue
            if item_id and open_item.item_id:
                if open_item.item_id == item_id:
                    return open_item
            elif call_id and open_item.call_id:
                if open_item.call_id == call_id:
                    return open_item
            elif output_index is None or open_item.output_index in (None, output_index):
                loose = loose or open_item
        return loose

    def _start(
        self,
        *,
        item_id: Any,
        item_type: Any,
        output_index: Optional[int],
        call_id: Any = None,
        name: Any = None,
        call: Optional[ToolCall] = None,
    ) -> _OpenItem:
        open_item = _OpenItem(
            item_id=_text_or_none(item_id),
            item_type=_text_or_none(item_type),
            output_index=output_index,
            call_id=_text_or_none(call_id) or (_text_or_none(call.id) if call is not None else None),
            name=_text_or_none(name) or (_text_or_none(call.name) if call is not None else None),
            tool_call_index=call.index if call is not None else None,
        )
        self._open_items.append(open_item)
        self._push_item(ModelStreamEventKind.ITEM_STARTED, open_item)
        return open_item

    def _close(self, open_item: _OpenItem, status: Optional[str]) -> None:
        self._open_items.remove(open_item)
        self._push_item(ModelStreamEventKind.ITEM_DONE, open_item, status=status)

    def _push(self, kind: ModelStreamEventKind, **fields: Any) -> None:
        self._pending.append(ModelStreamEvent(kind=kind, **fields))

    def _push_item(self, kind: ModelStreamEventKind, open_item: _OpenItem, **fields: Any) -> None:
        self._push(
            kind,
            item_id=open_item.item_id,
            item_type=open_item.item_type,
            output_index=open_item.output_index,
            call_id=open_item.call_id,
            name=open_item.name,
            tool_call_index=open_item.tool_call_index,
            **fields,
        )

    def _attach(self, chunk: Optional[AssistantMessageChunk]) -> Optional[AssistantMessageChunk]:
        if not self._pending:
            return chunk
        updates, self._pending = tuple(self._pending), []
        if chunk is None:
            return AssistantMessageChunk(stream_events=updates)
        return chunk.model_copy(update={"stream_events": updates})


def _is_refusal(item: dict[str, Any]) -> bool:
    """Whether a message item's text is a refusal: it has a refusal part and no output text."""
    content = item.get("content")
    parts = content if isinstance(content, list) else []
    part_types = {part.get("type") for part in parts if isinstance(part, dict)}
    return "refusal" in part_types and not part_types & {"output_text", "text"}


def _reasoning_part(item: dict[str, Any]) -> str:
    """Which part a reasoning item's text comes from, as :func:`_reasoning_text` reads it: ``text`` or ``summary``."""
    content = item.get("content")
    if isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") == "reasoning_text" and part.get("text") for part in content
    ):
        return "text"
    return "summary" if item.get("summary") else "text"


def _text_or_none(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def _done_item_signature(item: dict[str, Any]) -> tuple[str, str, str]:
    """Type, call id and content of a done item, to tell a repeated done event from a new item."""
    item_type = str(item.get("type") or "")
    if item_type == "message":
        content = "".join(_message_content_text(item))
    elif item_type == "reasoning":
        content = "\n".join(_reasoning_text(item))
    else:
        content = _json_argument_string(item.get("arguments") or "")
    return item_type, str(item.get("call_id") or ""), content


def _item_keys(item_id: Any, output_index: Any) -> list[str]:
    """Keys an output item can be found by: its item id and its output index, or ``""`` for neither."""
    keys = []
    if str(item_id or "").strip():
        keys.append(f"id:{str(item_id).strip()}")
    if output_index is not None:
        keys.append(f"index:{output_index}")
    return keys or [""]


class _StreamedItems:
    """Text pieces streamed for each message or reasoning item.

    A delta's pieces are filed under every key the delta carries (item id and output index), so
    a done event can find them by either: a gateway may leave the item id out of one of them, or
    change it. As a last resort, the one open item whose text starts the done event's text is used.
    """

    def __init__(self) -> None:
        self._pieces: dict[str, list[str]] = {}

    def pieces_for(self, event: dict[str, Any]) -> list[str]:
        """The piece list of the item a delta event belongs to (empty for a new item)."""
        keys = _item_keys(event.get("item_id"), event.get("output_index"))
        pieces = next((self._pieces[key] for key in keys if key in self._pieces), [])
        for key in keys:
            self._pieces.setdefault(key, pieces)
        return pieces

    def pop(self, event: dict[str, Any], item: dict[str, Any], full: str) -> Optional[list[str]]:
        """Remove and return the pieces already streamed for the item an ``output_item.done`` event closes."""
        keys = _item_keys(item.get("id"), event.get("output_index")) + [""]
        pieces = next((self._pieces[key] for key in keys if key in self._pieces), None)
        if pieces is None:
            open_items = {id(found): found for found in self._pieces.values()}.values()
            candidates = [found for found in open_items if full.startswith("".join(found))]
            pieces = candidates[0] if len(candidates) == 1 else None
        if pieces is None:
            return None
        for key in [key for key, found in self._pieces.items() if found is pieces]:
            del self._pieces[key]
        return pieces


def _joined(pieces: Optional[list[str]]) -> Optional[str]:
    """The text of an item's streamed pieces, or None when none were streamed for it."""
    return "".join(pieces) if pieces is not None else None


def _unstreamed_rest(streamed: Optional[str], full: str, *, item: dict[str, Any]) -> str:
    """Part of an item's full text that the deltas did not already deliver."""
    if streamed is None:
        return full
    if full.startswith(streamed):
        return full[len(streamed):]
    if not streamed.startswith(full):
        # The streamed pieces are already concatenated downstream and cannot be
        # taken back; keep them rather than repeat the text.
        logger.warning(
            "Responses %s item %s text differs from the streamed deltas; keeping the streamed text.",
            item.get("type"),
            item.get("id"),
        )
    return ""


def iter_sse_events(lines: Iterable[str]) -> Iterable[dict[str, Any]]:
    """Yield decoded event dictionaries from raw SSE lines."""
    block: list[str] = []
    for line in lines:
        if line:
            block.append(line)
            continue

        event = parse_sse_block(block)
        block = []
        if event is not None:
            yield event

    if block:
        event = parse_sse_block(block)
        if event is not None:
            yield event


def parse_sse_block(lines: list[str]) -> Optional[dict[str, Any]]:
    """Decode a single SSE block.

    Raises:
        ResponsesStreamInterruptedError: When the block's data is not valid JSON
            (reason :attr:`ResponsesStreamInterruptedError.GARBLED_EVENT`).
    """
    event_type = ""
    data_parts: list[str] = []

    for raw_line in lines:
        line = raw_line.rstrip("\r")
        if not line or line.startswith(":"):
            continue

        field, separator, value = line.partition(":")
        if not separator:
            continue
        if value.startswith(" "):
            value = value[1:]

        if field == "event":
            event_type = value.strip()
        elif field == "data":
            data_parts.append(value.strip())

    if not data_parts:
        return {"type": event_type} if event_type else None

    raw_data = "\n".join(data_parts)
    if raw_data == "[DONE]":
        return None

    try:
        parsed = json.loads(raw_data)
    except json.JSONDecodeError as exc:
        if event_type in {"error", "response.failed"}:
            # Some gateways send their error as plain text: keep it, it is the provider's message.
            raise OpenAIAccountResponsesError(
                _bounded_event_text(f"Responses stream sent an '{event_type}' event that is not JSON: ", raw_data)
            ) from exc
        raise ResponsesStreamInterruptedError(
            _garbled_event_message(event_type, raw_data),
            reason=ResponsesStreamInterruptedError.GARBLED_EVENT,
        ) from exc

    if not isinstance(parsed, dict):
        return None
    parsed.setdefault("type", event_type or parsed.get("event"))
    return parsed


def raise_for_http_error(response: httpx.Response) -> None:
    """Raise an OpenAI account error for unsuccessful HTTP responses."""
    if response.status_code < 400:
        return

    try:
        payload = response.json()
    except ValueError:
        payload = None
    detail = _http_error_message(payload)
    if not detail:
        text = (response.text or "").strip()
        if text:
            detail = summarize_provider_error_text(text, status_code=response.status_code)
    if not detail:
        detail = "Responses request failed without an error body."
    message = f"Error code: {response.status_code} - {detail}"
    if response.status_code in (404, 405):
        if not message.endswith((".", "!", "?")):
            message += "."
        message += _responses_address_hint(response)
    # Same shape as the OpenAI SDK's errors in Chat Completions mode, so logs and
    # text-based classifiers see the HTTP status in both API modes.
    raise OpenAIAccountResponsesError(
        message,
        status_code=response.status_code,
        body=payload,
    )


def _responses_address_hint(response: httpx.Response) -> str:
    """A hint for a 404 or 405: the provider may serve no Responses API at this address."""
    try:
        # Scheme, host, port and path only: a user:password@ part or a query string may hold credentials.
        url = response.request.url.copy_with(username=None, password=None, query=None, fragment=None)
        address = f" ({url})"
    except RuntimeError:  # A response built without its request.
        address = ""
    # Worded for both transports: the ChatGPT login has no Chat Completions mode to fall back to.
    return (
        f" A 404 or 405 can also mean that this address{address} has no Responses API. Check that "
        "api_base is the provider's Responses base (requests go to api_base + /responses). With an "
        "API key, leaving api_mode unset uses Chat Completions instead."
    )


def message_from_stream_chunk(chunk: Optional[AssistantMessageChunk]) -> AssistantMessage:
    """Convert an accumulated stream chunk into a complete assistant message."""
    if chunk is None:
        return AssistantMessage(content="", finish_reason="stop")

    # An explicit cause such as "length" or "content_filter" is kept even when
    # the message has tool calls: a call cut off by the output limit has
    # incomplete arguments.
    finish_reason = chunk.finish_reason
    if chunk.tool_calls and finish_reason in {"null", "stop"}:
        finish_reason = "tool_calls"
    elif finish_reason == "null":
        finish_reason = "stop"

    return AssistantMessage(
        content=chunk.content,
        metadata=chunk.metadata,
        tool_calls=chunk.tool_calls,
        usage_metadata=chunk.usage_metadata,
        finish_reason=finish_reason,
        parser_content=chunk.parser_content,
        reasoning_content=chunk.reasoning_content,
        prompt_token_ids=chunk.prompt_token_ids,
        completion_token_ids=chunk.completion_token_ids,
        logprobs=chunk.logprobs,
        response_id=chunk.response_id,
        response_model=chunk.response_model,
        provider_metadata=chunk.provider_metadata,
        provider_content=chunk.provider_content,
    )


def _message_dicts(messages: Union[str, list[BaseMessage], list[dict]]) -> list[dict[str, Any]]:
    if isinstance(messages, str):
        return [{"role": "user", "content": messages}]
    if not isinstance(messages, list):
        raise OpenAIAccountResponsesError(f"Unsupported messages type: {type(messages).__name__}")

    converted: list[dict[str, Any]] = []
    for item in messages:
        if isinstance(item, dict):
            converted.append(dict(item))
        elif isinstance(item, ToolMessage):
            converted.append({"role": item.role, "content": item.content, "tool_call_id": item.tool_call_id})
            if OPENJIUWEN_TOOL_ATTACHMENTS_METADATA in item.metadata:
                files = item.metadata[OPENJIUWEN_TOOL_ATTACHMENTS_METADATA]
                converted[-1]["metadata"] = {OPENJIUWEN_TOOL_ATTACHMENTS_METADATA: files}
        elif isinstance(item, BaseMessage):
            converted.append(item.model_dump())
        else:
            raise OpenAIAccountResponsesError(f"Unsupported message type: {type(item).__name__}")

    if not converted:
        raise OpenAIAccountResponsesError("OpenAI account Responses request requires at least one message.")
    return converted


# Content part types of a Responses ``message`` item. Audio and video parts aren't among them, so a
# message that has one is converted like a Chat message (see _user_content_parts).
_RESPONSES_MESSAGE_PART_TYPES = frozenset({"input_text", "input_image", "input_file", "output_text", "refusal"})


def _ready_made_item(message: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Return ``message`` as a ready-made Responses input item, or None if it must be converted.

    Two shapes are ready-made and sent unchanged, in their place:

    - a dict with a ``type`` and no ``role`` (``reasoning``, ``function_call``, ``item_reference``,
      ...). An empty ``role`` key (``None`` or ``""``) is left out;
    - a ``message`` item whose content is a list of Responses parts (``input_text``,
      ``output_text``, ...), so its ``id``, ``status``, ``phase`` and ``annotations`` are kept.

    Chat-style messages (no ``type``, string content, or Chat parts) are converted as before.
    """
    item_type = message.get("type")
    if not isinstance(item_type, str) or not item_type:
        return None
    if not message.get("role"):
        return {key: value for key, value in message.items() if key != "role"}
    if item_type == "message" and _is_responses_content(message.get("content")):
        return message
    return None


def _is_responses_content(content: Any) -> bool:
    """Whether ``content`` is a non-empty list of Responses message parts only."""
    return isinstance(content, list) and bool(content) and all(
        isinstance(part, dict) and part.get("type") in _RESPONSES_MESSAGE_PART_TYPES for part in content
    )


def _content_as_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if not isinstance(content, list):
        return str(content)

    text_parts: list[str] = []
    for part in content:
        text = _content_part_text(part)
        if text:
            text_parts.append(text)
    return "".join(text_parts)


def _content_part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ""

    for key in ("text", "content"):
        value = part.get(key)
        if value is not None:
            return str(value)
    return ""


def _user_content_parts(
    content: Any,
    content_text: str,
    plan: Optional[ResponsesRequestPlan] = None,
) -> list[dict[str, Any]]:
    """Map user content to Responses parts in their original order.
    Adjacent text parts are merged into one ``input_text``.
    With a plan, file, audio and video parts go natively where the rules row takes them, and as
    text or a note elsewhere (see ``message_attachments``).
    Without one, image and ``input_file`` parts are kept (see :func:`_input_media_part`), and other
    parts (Chat-style ``file`` parts, audio, video) are dropped.
    """
    if not isinstance(content, list):
        return [{"type": "input_text", "text": content_text}]

    parts: list[dict[str, Any]] = []
    pending_text: list[str] = []

    def flush_text() -> None:
        if pending_text:
            parts.append({"type": "input_text", "text": "".join(pending_text)})
            pending_text.clear()

    for part in content:
        media = user_attachment_part(part, plan) if plan is not None else None
        media = media or _input_media_part(part)
        if plan is not None and media is not None and media.get("type") == "input_image":
            media = user_image_part(media, plan)
        if media is not None:
            flush_text()
            parts.append(media)
            continue
        text = _content_part_text(part)
        if text:
            pending_text.append(text)
    flush_text()

    return parts or [{"type": "input_text", "text": ""}]


def _input_media_part(part: Any) -> Optional[dict[str, Any]]:
    """Map an image or file part to its Responses form; None for any other part.

    ``input_image`` and ``input_file`` parts are already in Responses form and are copied unchanged.
    Chat-style ``image_url`` parts and agent-core's own ``image`` parts become ``input_image``.
    """
    if not isinstance(part, dict):
        return None
    part_type = part.get("type")
    if part_type in {"input_image", "input_file"}:
        return dict(part)
    if part_type == "image":
        return agent_image_part(part)
    return _input_image_part(part)


def _input_image_part(part: Any) -> Optional[dict[str, Any]]:
    """Convert a chat-style ``image_url`` part to a Responses ``input_image`` part."""
    if not isinstance(part, dict) or part.get("type") != "image_url":
        return None

    image_url = part.get("image_url")
    detail = None
    if isinstance(image_url, dict):
        detail = image_url.get("detail")
        image_url = image_url.get("url")
    if not isinstance(image_url, str) or not image_url:
        return None

    image: dict[str, Any] = {"type": "input_image", "image_url": image_url}
    if detail:
        image["detail"] = detail
    return image


def _tool_result_item(message: dict[str, Any], output: str) -> Optional[dict[str, Any]]:
    tool_call_id = str(message.get("tool_call_id") or message.get("call_id") or "").strip()
    if not tool_call_id:
        return None
    return {
        "type": "function_call_output",
        "call_id": tool_call_id,
        "output": output,
    }


def _response_input_tool_call(tool_call: Any, *, fallback_index: int) -> dict[str, Any]:
    """A ``function_call`` input item for a tool call of an earlier reply.

    The item ``id`` is optional, and OpenAI refuses one that doesn't start with ``fc``, so it
    goes only when the tool call holds a real ``fc_`` item id (a history from Chat mode, or built
    by hand, has only the call id).
    """
    if isinstance(tool_call, ToolCall):
        call_id = tool_call.id or f"call_{uuid.uuid4().hex}"
        return _function_call_item(
            item_id=_function_call_item_id(tool_call.response_item_id, call_id),
            call_id=call_id,
            name=tool_call.name,
            arguments=_json_argument_string(tool_call.arguments),
        )

    if isinstance(tool_call, dict):
        function = _dict_or_empty(tool_call.get("function"))
        arguments = tool_call.get("arguments") or function.get("arguments") or "{}"
        name = tool_call.get("name") or function.get("name") or ""
        call_id = tool_call.get("call_id") or tool_call.get("id") or f"call_{fallback_index}"
        return _function_call_item(
            item_id=_function_call_item_id(tool_call.get("response_item_id"), tool_call.get("id"), call_id),
            call_id=str(call_id),
            name=str(name),
            arguments=_json_argument_string(arguments),
        )

    raise OpenAIAccountResponsesError(f"Unsupported tool call type: {type(tool_call).__name__}")


def _function_call_item_id(*candidates: Any) -> Optional[str]:
    """The first candidate that is a real ``fc_`` item id, or None."""
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.startswith(_FUNCTION_CALL_ITEM_ID_PREFIX):
            return candidate
    return None


def _function_call_item(*, item_id: Optional[str], call_id: str, name: str, arguments: str) -> dict[str, Any]:
    item: dict[str, Any] = {"type": "function_call"}
    if item_id is not None:
        item["id"] = item_id
    item.update({"call_id": call_id, "name": name, "arguments": arguments})
    return item


class _ReasoningReplay:
    """Puts an earlier reply's saved reasoning back into the request (design 5.4).

    Text and tool calls always come from the message. A saved reasoning item goes just before
    the first item that followed it in the reply: before the message's text for a ``message``
    item, before the tool call with the same ``call_id`` for a ``function_call``. Only the
    reply's own saved items are matched, since some providers number call ids per reply. A
    reasoning item whose text or tool call the message no longer has (compressed away, or
    replaced by an extension) is dropped, with a debug log. So is one that led to a built-in
    tool step (which isn't sent back), and one with nothing readable that can't go sealed.

    Its shape follows the rules row's ``reasoning_replay``. A sealed copy goes only to the
    provider, host and model that wrote it; elsewhere the readable text goes instead: on a
    ``"sealed"`` row as a short assistant message marked as earlier reasoning (the endpoint
    takes no reasoning item without a sealed copy, as far as its docs say), on a
    ``"sealed_or_own_text"`` row the same unless the model that wrote it gets it back, and on
    the others as a reasoning item holding the text (with an ``id`` where the row asks for one).
    """

    def __init__(self, rules: ResponsesEndpointRules, origin: Optional[Mapping[str, str]]) -> None:
        self._shape = rules.reasoning_replay
        self._item_ids = rules.reasoning_item_ids
        self._model_variants = rules.model_variants
        self._origin = dict(origin) if origin is not None else None

    @classmethod
    def for_plan(cls, plan: Optional[ResponsesRequestPlan]) -> Optional[_ReasoningReplay]:
        if plan is None or plan.options.reasoning_replay == "off" or plan.rules.reasoning_replay == "none":
            return None
        return cls(plan.rules, plan.origin)

    def placed_reasoning(
        self,
        message: dict[str, Any],
        *,
        has_text: bool,
        call_items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """The items that go before the message's text, and before each of its tool calls by ``call_id``."""
        before_text: list[dict[str, Any]] = []
        before_call: dict[str, list[dict[str, Any]]] = {}
        metadata = message.get("metadata")
        saved = saved_items_value(metadata)
        if saved is None:
            if isinstance(metadata, Mapping) and RESPONSES_ITEMS_KEY in metadata:
                logger.debug("Reasoning not sent back: saved reply items of a version agent-core doesn't read.")
            return before_text, before_call

        call_ids = {item["call_id"] for item in call_items}
        same_origin = self._same_origin(saved.get("origin"), message.get("response_model"))
        pending: list[dict[str, Any]] = []
        for item in saved["items"]:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "reasoning":
                pending.append(item)
            elif item_type == "message" and pending:
                if has_text:
                    before_text.extend(self._replayed(pending, same_origin=same_origin))
                else:
                    _log_dropped_reasoning(len(pending), "the message no longer has its text")
                pending = []
            elif item_type == "function_call" and pending:
                call_id = item.get("call_id")
                if call_id in call_ids:
                    before_call.setdefault(call_id, []).extend(self._replayed(pending, same_origin=same_origin))
                else:
                    _log_dropped_reasoning(len(pending), "the message no longer has its tool call")
                pending = []
            elif pending:
                # A built-in tool step (web_search_call, mcp_call, ...) isn't sent back, so neither is its reasoning.
                _log_dropped_reasoning(len(pending), "it led to a built-in tool step, which isn't sent back")
                pending = []
        if pending:
            _log_dropped_reasoning(len(pending), "it led to no text or tool call")
        return before_text, before_call

    def _same_origin(self, saved_origin: Any, answered_model: Any) -> bool:
        """Whether a saved reply came from this request's provider, host and model.

        The model is the one that answered (the reply's ``response_model``), so behind a router
        alias such as ``openrouter/auto``, or a list of fallback models, a reply another model
        wrote doesn't count. Names are compared without regard to case, and an answering model
        named with a snapshot date counts as the name without it; where the row says so, a
        variant such as ``:free`` is left out of both names. A reply without
        ``response_model`` is taken from its saved requested model.
        """
        saved_key, key = _origin_key(saved_origin), _origin_key(self._origin)
        if saved_key is None or key is None or saved_key[:2] != key[:2]:
            return False
        answered, requested = str(answered_model or saved_key[2]).lower(), key[2].lower()
        if self._model_variants:
            answered, requested = _MODEL_VARIANT.sub("", answered), _MODEL_VARIANT.sub("", requested)
        return answered == requested or _SNAPSHOT_DATE.sub("", answered) == requested

    def replayed_elsewhere(self, item: dict[str, Any]) -> list[dict[str, Any]]:
        """What a reasoning item becomes when it goes to a model that didn't write it."""
        return self._replayed([item], same_origin=False)

    def _replayed(self, reasoning: list[dict[str, Any]], *, same_origin: bool) -> list[dict[str, Any]]:
        replayed: list[dict[str, Any]] = []
        for item in reasoning:
            if self._shape != "text" and same_origin and is_sealed_reasoning(item):
                replayed.append(item)
                continue
            text = "\n\n".join(reasoning_texts(item))
            if not text:
                _log_dropped_reasoning(1, "it has no readable text and its sealed copy can't go to this model")
            elif self._shape == "sealed" or (self._shape == "sealed_or_own_text" and not same_origin):
                logger.debug("Reasoning sent back as text: its sealed copy can't go to this model.")
                replayed.append(
                    {"role": "assistant", "content": [{"type": "output_text", "text": _EARLIER_REASONING + text}]}
                )
            else:
                replayed.append(self._readable_item(item, text, same_origin=same_origin))
        return replayed

    def _readable_item(self, item: Mapping[str, Any], text: str, *, same_origin: bool) -> dict[str, Any]:
        """A reasoning item holding only the readable text, with an ``id`` where the row asks for one."""
        readable: dict[str, Any] = {"type": "reasoning"}
        if self._item_ids:
            saved_id = item.get("id") if same_origin else None
            readable["id"] = saved_id if isinstance(saved_id, str) and saved_id else f"rs_{uuid.uuid4().hex}"
        readable.update({"summary": [], "content": [{"type": "reasoning_text", "text": text}]})
        return readable


def body_with_readable_reasoning(
    body: Mapping[str, Any],
    rules: ResponsesEndpointRules,
    refused: Optional[Container[str]] = None,
) -> Optional[tuple[dict[str, Any], list[str]]]:
    """``body`` with sealed reasoning copies in its input replaced by their readable text, and
    the keys (:func:`sealed_copy_key`) of the copies it replaced.

    For a server that refuses a sealed copy it would otherwise take, for example one saved under
    another account. Every sealed copy is replaced, or, with ``refused``, those whose key is in
    it. The text goes in the form it takes after a model switch on the ``rules`` row (see
    :class:`_ReasoningReplay`), and a sealed item with no readable text is left out. Returns
    None when the input holds no such copy.
    """
    items = body.get("input")
    if not isinstance(items, list):
        return None
    replay = _ReasoningReplay(rules, origin=None)
    readable: list[Any] = []
    replaced: list[str] = []
    for item in items:
        if _is_sealed_input_item(item) and (refused is None or sealed_copy_key(item) in refused):
            replaced.append(sealed_copy_key(item))
            readable.extend(replay.replayed_elsewhere(item))
        else:
            readable.append(item)
    return ({**body, "input": readable}, replaced) if replaced else None


def _is_sealed_input_item(item: Any) -> bool:
    return isinstance(item, Mapping) and item.get("type") == "reasoning" and is_sealed_reasoning(item)


def _origin_key(origin: Any) -> Optional[tuple[str, str, str]]:
    if not isinstance(origin, Mapping):
        return None
    return str(origin.get("provider") or ""), str(origin.get("host") or ""), str(origin.get("model") or "")


def _log_dropped_reasoning(count: int, reason: str) -> None:
    logger.debug("%s saved reasoning item(s) not sent back: %s.", count, reason)


def _responses_tool_choice(tool_choice: Any) -> Any:
    """Flatten a Chat-style named ``tool_choice`` into the Responses shape.

    Chat Completions names the tool as ``{"type": "function", "function": {"name": ...}}``;
    Responses expects ``{"type": "function", "name": ...}``. Other values are sent unchanged.
    """
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function" and "name" not in tool_choice:
        name = _dict_or_empty(tool_choice.get("function")).get("name")
        if name:
            return {"type": "function", "name": str(name)}
    return tool_choice


def _tool_definition(tool: Union[ToolInfo, dict]) -> dict[str, Any]:
    if isinstance(tool, ToolInfo):
        return {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": _schema_dict(tool.parameters),
        }

    if isinstance(tool, dict):
        function = _dict_or_empty(tool.get("function"))
        if function:
            return _function_tool(function, other_keys={**tool, **function})
        if tool.get("type") == "function" and tool.get("name"):
            return _function_tool(tool, other_keys=tool)
        if tool.get("type") and tool.get("type") != "function":
            # Built-in and other tool types (web_search, mcp, namespace, ...) go out as given.
            return dict(tool)

    raise OpenAIAccountResponsesError(f"Unsupported tool schema: {tool!r}")


def _function_tool(function: dict[str, Any], *, other_keys: dict[str, Any]) -> dict[str, Any]:
    """A flat Responses function tool, keeping the extra keys of ``other_keys`` (``defer_loading``, ...)."""
    definition = {key: value for key, value in other_keys.items() if key not in {"type", "function", "strict"}}
    definition.update(
        type="function",
        name=str(function.get("name") or ""),
        description=str(function.get("description") or ""),
        parameters=_schema_dict(function.get("parameters") or {}),
    )
    return _with_strict(definition, function.get("strict"))


def _with_strict(definition: dict[str, Any], strict: Any) -> dict[str, Any]:
    """Keep a caller-set ``strict``: Responses treats a missing one differently from ``false``."""
    if strict is not None:
        definition["strict"] = strict
    return definition


def _schema_dict(schema: Any) -> dict[str, Any]:
    if isinstance(schema, dict):
        return schema
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        return schema.model_json_schema()
    if isinstance(schema, BaseModel):
        return schema.model_json_schema()
    return {"type": "object", "properties": {}}


def _read_output_items(output: Any) -> tuple[list[str], list[str], list[ToolCall]]:
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[ToolCall] = []

    if not isinstance(output, list):
        return content_parts, reasoning_parts, tool_calls

    for item in output:
        if not isinstance(item, dict):
            continue

        item_type = str(item.get("type") or "")
        if item_type == "message":
            content_parts.extend(_message_content_text(item))
        elif item_type == "reasoning":
            reasoning_parts.extend(_reasoning_text(item))
        elif item_type == "function_call":
            tool_calls.append(_tool_call_from_response_item(item, index=len(tool_calls)))

    return content_parts, reasoning_parts, tool_calls


def _message_content_text(item: dict[str, Any]) -> list[str]:
    content = item.get("content")
    if not isinstance(content, list):
        return []

    texts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in {"output_text", "text"} and part.get("text") is not None:
            texts.append(str(part.get("text")))
        elif part_type == "refusal" and part.get("refusal") is not None:
            # Streamed refusals (``response.refusal.delta``) are answer text too.
            texts.append(str(part.get("refusal")))
    return texts


def _reasoning_text(item: dict[str, Any]) -> list[str]:
    """Readable reasoning of a reasoning item, one entry per non-empty part (see ``reasoning_texts``)."""
    return reasoning_texts(item)


def _tool_call_from_response_item(item: dict[str, Any], *, index: int) -> ToolCall:
    response_item_id = str(item.get("id") or "").strip() or None
    call_id = str(item.get("call_id") or response_item_id or "")
    return ToolCall(
        id=call_id,
        type="function",
        name=str(item.get("name") or ""),
        arguments=_json_argument_string(item.get("arguments") or "{}"),
        index=index,
        response_item_id=response_item_id,
    )


def _terminal_stream_chunk(
    event: dict[str, Any],
    *,
    event_type: str,
    model_name: str,
    has_tool_calls: bool,
) -> AssistantMessageChunk:
    response_payload = event.get("response")
    usage = response_payload.get("usage") if isinstance(response_payload, dict) else event.get("usage")
    finish_reason = _finish_reason(
        response_payload if isinstance(response_payload, dict) else {},
        has_tool_calls=has_tool_calls,
        incomplete=True if event_type == "response.incomplete" else None,
    )
    return AssistantMessageChunk(
        content="",
        usage_metadata=_usage_from_payload(usage, model_name=model_name),
        finish_reason=finish_reason,
        response_id=(
            str(response_payload.get("id") or "") or None
            if isinstance(response_payload, dict)
            else None
        ),
        response_model=(
            str(response_payload.get("model") or model_name or "") or None
            if isinstance(response_payload, dict)
            else (model_name or None)
        ),
        provider_metadata=(
            _response_provider_metadata(response_payload)
            if isinstance(response_payload, dict)
            else {}
        ),
    )


def _stream_error_message(event: dict[str, Any]) -> str:
    """Message for an ``error`` / ``response.failed`` event, keeping the provider's error code.

    ``error`` events carry ``code``/``message`` at the top level or under ``error``;
    ``response.failed`` carries them under ``response.error``.
    """
    response = event.get("response")
    candidates = [event, event.get("error"), response.get("error") if isinstance(response, dict) else None]
    errors = [item for item in candidates if isinstance(item, dict)]
    error = next((item for item in errors if item.get("message")), None)
    message = str(error["message"]) if error else "OpenAI account Responses stream failed."
    if error:
        metadata = _error_metadata_summary(error)
        if metadata:
            message = f"{message} (metadata: {metadata})"
    code = (error or {}).get("code") or next((item["code"] for item in errors if item.get("code")), None)
    return f"Error code: {code} - {message}" if code else message


def _garbled_event_message(event_type: str, raw_data: str) -> str:
    """Short error text for a stream event that is not valid JSON: the event name and a short sample."""
    name = f"'{event_type}'" if event_type else "without an event name"
    return _bounded_event_text(
        f"Responses stream event {name} is not valid JSON: ", raw_data, sample_chars=_MAX_GARBLED_EVENT_SAMPLE_CHARS
    )


def _bounded_event_text(prefix: str, raw_data: str, *, sample_chars: Optional[int] = None) -> str:
    """``prefix`` and as much of ``raw_data`` as fits in the 500-character limit (or ``sample_chars``)."""
    if sample_chars is None:
        # Leave room for the "... [N chars]" marker.
        sample_chars = max(0, _MAX_GARBLED_EVENT_MESSAGE_CHARS - len(prefix) - 20)
    sample = raw_data
    if len(sample) > sample_chars:
        sample = f"{sample[:sample_chars]}... [{len(raw_data)} chars]"
    message = prefix + sample
    if len(message) > _MAX_GARBLED_EVENT_MESSAGE_CHARS:
        message = f"{message[:_MAX_GARBLED_EVENT_MESSAGE_CHARS - 3]}..."
    return message


def _error_metadata_summary(*sources: Any) -> Optional[str]:
    """Bounded one-line JSON of the first provider ``metadata`` found in ``sources``.

    OpenRouter keeps the upstream provider's error here (``metadata.raw``); its own
    ``message`` is often only "Provider returned error".
    """
    metadata = next(
        (source.get("metadata") for source in sources if isinstance(source, dict) and source.get("metadata")),
        None,
    )
    if isinstance(metadata, dict):
        # ``raw`` is often the upstream error body as an indented JSON string; decoding it
        # keeps the summary readable and inside the length cap.
        metadata = {key: _decoded_json(value) for key, value in metadata.items() if value is not None}
    if not metadata:
        return None
    if isinstance(metadata, (dict, list)):
        text = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), default=str)
    else:
        text = str(metadata)
    if len(text) > _MAX_ERROR_METADATA_CHARS:
        overflow = len(text) - _MAX_ERROR_METADATA_CHARS
        text = f"{text[:_MAX_ERROR_METADATA_CHARS]}... [truncated {overflow} chars]"
    return text


def _decoded_json(value: Any) -> Any:
    """Return ``value`` parsed when it is a JSON object or array string, else unchanged."""
    if not isinstance(value, str) or not value.lstrip().startswith(("{", "[")):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def _usage_from_payload(usage: Any, *, model_name: str) -> Optional[UsageMetadata]:
    if not isinstance(usage, dict):
        return None

    input_tokens = _int_or_zero(_first_present(usage, "input_tokens", "prompt_tokens"))
    output_tokens = _int_or_zero(_first_present(usage, "output_tokens", "completion_tokens"))
    total_tokens = _optional_int(usage.get("total_tokens"))
    if total_tokens is None:
        total_tokens = input_tokens + output_tokens

    cache_tokens = 0
    cache_creation_tokens = None
    token_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    if isinstance(token_details, dict):
        cache_tokens = _int_or_zero(token_details.get("cached_tokens"))
        cache_creation_tokens = _optional_int(
            _first_present(token_details, "cache_creation_tokens", "cache_write_tokens")
        )

    reasoning_tokens = 0
    output_details = usage.get("output_tokens_details") or usage.get("completion_tokens_details")
    if isinstance(output_details, dict):
        reasoning_tokens = _int_or_zero(output_details.get("reasoning_tokens"))

    return UsageMetadata(
        model_name=model_name,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cache_tokens=cache_tokens,
        cache_read_tokens=cache_tokens if token_details is not None else None,
        cache_status="observed" if token_details is not None else None,
        cache_source="provider_usage" if token_details is not None else None,
        cache_authoritative=token_details is not None,
        cache_creation_input_tokens=cache_creation_tokens,
        reasoning_tokens=reasoning_tokens,
    )


def _response_provider_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep only non-sensitive Responses API status metadata."""
    metadata: dict[str, Any] = {}
    for key in ("status", "service_tier"):
        value = payload.get(key)
        if isinstance(value, (str, int, float, bool)) and value != "":
            metadata[key] = value
    incomplete_details = payload.get("incomplete_details")
    if isinstance(incomplete_details, dict):
        metadata["incomplete_details"] = dict(incomplete_details)
    return metadata


def _finish_reason(payload: dict[str, Any], *, has_tool_calls: bool, incomplete: Optional[bool] = None) -> str:
    """Map a Responses outcome to the ``finish_reason`` Chat Completions reports.

    An incomplete response keeps its cause even when it contains tool calls:
    ``content_filter`` stays ``content_filter``, while ``max_output_tokens``,
    any other reason or no reason becomes ``length``. A completed response is
    ``tool_calls`` when it contains tool calls, otherwise ``stop``.
    ``incomplete`` defaults to the payload's ``status``.
    """
    if incomplete is None:
        incomplete = str(payload.get("status") or "") == "incomplete"
    if incomplete:
        details = payload.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        return "content_filter" if reason == "content_filter" else "length"
    return "tool_calls" if has_tool_calls else "stop"


def _http_error_message(payload: Any) -> Optional[str]:
    if not isinstance(payload, dict):
        return None

    error = payload.get("error")
    if isinstance(error, dict) and error.get("message"):
        message = str(error["message"])
        # OpenRouter puts upstream errors in error.metadata, its own validation errors in metadata.
        metadata = _error_metadata_summary(error, payload)
        return f"{message} (metadata: {metadata})" if metadata else message
    if isinstance(error, str):
        return error
    if isinstance(payload.get("detail"), str):
        return str(payload["detail"])
    return None


def _dict_or_empty(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first_present(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if payload.get(key) is not None:
            return payload.get(key)
    return None


def _json_argument_string(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _int_or_zero(value: Any) -> int:
    parsed = _optional_int(value)
    return 0 if parsed is None else parsed


def _optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
