# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Data mapping helpers for the OpenAI account Responses backend."""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterable, Optional, Union

import httpx
from pydantic import BaseModel

from openjiuwen.core.common.logging import llm_logger as logger
from openjiuwen.core.common.utils.header_utils import sanitize_headers
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    BaseMessage,
    ToolMessage,
    UsageMetadata,
)
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils.provider_error import summarize_provider_error_text
from openjiuwen.core.foundation.llm.utils.request_sanitizer import (
    clean_unicode, normalize_model_messages, sanitize_message_content, diagnostic_request,
)
from openjiuwen.core.foundation.tool import ToolInfo

# Cap for provider error metadata copied into error text (e.g. OpenRouter's error.metadata.raw).
_MAX_ERROR_METADATA_CHARS = 500


class OpenAIAccountResponsesError(Exception):
    """Raised when Responses API data cannot be prepared or parsed."""

    def __init__(self, message: str, *, status_code: Optional[int] = None, body: Any = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.body = body

    def __str__(self) -> str:
        return self.message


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
) -> dict[str, Any]:
    """Create a Responses API request body from OpenJiuwen message objects."""
    if not model:
        raise OpenAIAccountResponsesError("OpenAI account Responses request requires a model.")

    instructions, input_items = convert_messages(messages)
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

    response_tools = convert_tools(tools)
    if response_tools:
        body["tools"] = response_tools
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
    return sanitize_message_content(clean_unicode(body))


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


def convert_messages(messages: Union[str, list[BaseMessage], list[dict]]) -> tuple[str, list[dict[str, Any]]]:
    """Map OpenJiuwen messages to Responses ``instructions`` and ``input``."""
    instructions: list[str] = []
    inputs: list[dict[str, Any]] = []
    fallback_tool_call_index = 0

    message_dicts = _message_dicts(messages)
    ready_made = [_ready_made_item(message) for message in message_dicts]
    # Empty text in Chat-style messages is cleaned (see request_sanitizer). A ready-made item is
    # left out of the cleaning (None is skipped), so it goes as it is, with no content added.
    cleaned = normalize_model_messages([None if item else message for message, item in zip(message_dicts, ready_made)])
    for message, item in zip(cleaned, ready_made):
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
            if tool_result is not None:
                inputs.append(tool_result)
            continue

        if role == "assistant":
            if content_text:
                inputs.append(
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": content_text}],
                    }
                )
            for tool_call in message.get("tool_calls") or []:
                inputs.append(_response_input_tool_call(tool_call, fallback_index=fallback_tool_call_index))
                fallback_tool_call_index += 1
            continue

        inputs.append(
            {
                "role": "user",
                "content": _user_content_parts(message.get("content"), content_text),
            }
        )

    return "\n\n".join(instructions), inputs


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
    timeout observe. ``response.output_item.done`` repeats the full arguments,
    and streamed chunks are concatenated downstream, so the parser remembers
    what it already emitted per item and the done event only contributes the
    part that was never streamed. A backend that skips the delta events still
    yields the complete call from the done event.

    One parser instance serves exactly one response stream.
    """

    def __init__(self, *, model_name: str = "") -> None:
        self._model_name = model_name
        # Response item id -> (tool call id, arguments emitted so far, call index).
        self._streamed_calls: dict[str, tuple[str, str, int]] = {}
        self._next_tool_call_index = 0
        # Whether a function call was emitted, so the terminal event can report
        # ``tool_calls`` as Chat Completions does.
        self._has_function_call = False

    def parse(self, event: Optional[dict[str, Any]]) -> Optional[AssistantMessageChunk]:
        """Turn one Responses SSE event into an ``AssistantMessageChunk``.

        Args:
            event: One decoded SSE event, or None for an empty block.

        Returns:
            The chunk the event contributes, or None when it carries nothing.

        Raises:
            OpenAIAccountResponsesError: When the event reports a failed response.
        """
        if not event:
            return None

        event_type = str(event.get("type") or event.get("event") or "")
        if event_type in {"response.output_text.delta", "response.refusal.delta"}:
            return _text_delta_chunk(event)
        if event_type in {"response.reasoning_text.delta", "response.reasoning_summary_text.delta"}:
            return _reasoning_delta_chunk(event)
        if event_type == "response.output_item.added":
            return self._added_function_call_chunk(event)
        if event_type == "response.function_call_arguments.delta":
            return self._function_call_arguments_delta_chunk(event)
        if event_type == "response.output_item.done":
            return self._done_output_item_chunk(event)
        if event_type in {"response.completed", "response.incomplete"}:
            return _terminal_stream_chunk(
                event,
                event_type=event_type,
                model_name=self._model_name,
                has_tool_calls=self._has_function_call,
            )
        if event_type in {"response.failed", "error"}:
            raise OpenAIAccountResponsesError(_stream_error_message(event))
        return None

    def _added_function_call_chunk(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return None
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            # Without an item id the deltas cannot be attributed; the done
            # event will deliver the whole call instead.
            return None
        call_index = self._next_tool_call_index
        self._next_tool_call_index += 1
        tool_call = _tool_call_from_response_item(item, index=call_index)
        initial_arguments = _json_argument_string(item.get("arguments") or "")
        tool_call.arguments = initial_arguments
        self._streamed_calls[item_id] = (tool_call.id or "", initial_arguments, call_index)
        self._has_function_call = True
        return AssistantMessageChunk(content="", tool_calls=[tool_call], finish_reason="null")

    def _function_call_arguments_delta_chunk(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        item_id = str(event.get("item_id") or "").strip()
        delta = str(event.get("delta") or "")
        streamed = self._streamed_calls.get(item_id)
        if streamed is None or not delta:
            return None
        call_id, emitted_arguments, call_index = streamed
        self._streamed_calls[item_id] = (call_id, emitted_arguments + delta, call_index)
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

    def _done_output_item_chunk(self, event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return None

        item_id = str(item.get("id") or "").strip()
        streamed = self._streamed_calls.pop(item_id, None)
        if streamed is not None:
            _, emitted_arguments, call_index = streamed
            tool_call = _tool_call_from_response_item(item, index=call_index)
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
                tool_calls: Optional[list[ToolCall]] = [tool_call]
            else:
                # Omit empty tool_calls so deferred done events do not append ghost calls in __add__.
                tool_calls = None
        else:
            call_index = self._next_tool_call_index
            self._next_tool_call_index += 1
            tool_calls = [_tool_call_from_response_item(item, index=call_index)]

        self._has_function_call = True
        return AssistantMessageChunk(
            content="",
            tool_calls=tool_calls,
            finish_reason="tool_calls",
        )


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
    """Decode a single SSE block."""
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
        raise OpenAIAccountResponsesError(f"Invalid OpenAI account SSE JSON: {raw_data}") from exc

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
    # Same shape as the OpenAI SDK's errors in Chat Completions mode, so logs and
    # text-based classifiers see the HTTP status in both API modes.
    raise OpenAIAccountResponsesError(
        f"Error code: {response.status_code} - {detail}",
        status_code=response.status_code,
        body=payload,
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
        elif isinstance(item, BaseMessage):
            converted.append(item.model_dump())
        else:
            raise OpenAIAccountResponsesError(f"Unsupported message type: {type(item).__name__}")

    if not converted:
        raise OpenAIAccountResponsesError("OpenAI account Responses request requires at least one message.")
    return converted


# Content part types of a Responses ``message`` item. Audio parts are not sent yet, so a
# message that has one is still converted (and the audio dropped).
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


def _user_content_parts(content: Any, content_text: str) -> list[dict[str, Any]]:
    """Map user content to Responses parts in their original order.
    Adjacent text parts are merged into one ``input_text``.
    Image and file parts are kept (see :func:`_input_media_part`).
    Other parts (Chat-style ``file`` parts, audio, video) are dropped.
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
        media = _input_media_part(part)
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
        return _agent_image_part(part)
    return _input_image_part(part)


def _agent_image_part(part: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Convert agent-core's ``{"type": "image", ...}`` part to a Responses ``input_image`` part.

    The image is ``data_url``, or a ``source`` dict of type ``base64`` (``media_type`` and ``data``)
    or ``url``. Without a usable image the part is dropped.
    """
    image_url = part.get("data_url")
    source = part.get("source")
    if not image_url and isinstance(source, dict):
        if source.get("type") == "base64" and source.get("media_type") and source.get("data"):
            image_url = f"data:{source['media_type']};base64,{source['data']}"
        elif source.get("type") == "url":
            image_url = source.get("url")
    if not isinstance(image_url, str) or not image_url:
        return None
    return {"type": "input_image", "image_url": image_url}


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
    if isinstance(tool_call, ToolCall):
        call_id = tool_call.id or f"call_{uuid.uuid4().hex}"
        return {
            "type": "function_call",
            "id": tool_call.response_item_id or call_id,
            "call_id": call_id,
            "name": tool_call.name,
            "arguments": _json_argument_string(tool_call.arguments),
        }

    if isinstance(tool_call, dict):
        function = _dict_or_empty(tool_call.get("function"))
        arguments = tool_call.get("arguments") or function.get("arguments") or "{}"
        name = tool_call.get("name") or function.get("name") or ""
        call_id = tool_call.get("call_id") or tool_call.get("id") or f"call_{fallback_index}"
        item_id = tool_call.get("response_item_id") or tool_call.get("id") or call_id
        return {
            "type": "function_call",
            "id": str(item_id),
            "call_id": str(call_id),
            "name": str(name),
            "arguments": _json_argument_string(arguments),
        }

    raise OpenAIAccountResponsesError(f"Unsupported tool call type: {type(tool_call).__name__}")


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
            return _with_strict(
                {
                    "type": "function",
                    "name": str(function.get("name") or ""),
                    "description": str(function.get("description") or ""),
                    "parameters": _schema_dict(function.get("parameters") or {}),
                },
                function.get("strict"),
            )
        if tool.get("type") == "function" and tool.get("name"):
            return _with_strict(
                {
                    "type": "function",
                    "name": str(tool.get("name") or ""),
                    "description": str(tool.get("description") or ""),
                    "parameters": _schema_dict(tool.get("parameters") or {}),
                },
                tool.get("strict"),
            )

    raise OpenAIAccountResponsesError(f"Unsupported tool schema: {tool!r}")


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
        if part.get("type") in {"output_text", "text"} and part.get("text") is not None:
            texts.append(str(part.get("text")))
    return texts


def _reasoning_text(item: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    summary = item.get("summary")
    if isinstance(summary, list):
        for part in summary:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, dict) and part.get("text") is not None:
                texts.append(str(part.get("text")))

    text = item.get("text")
    if text is not None:
        texts.append(str(text))
    return texts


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


def _text_delta_chunk(event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
    delta = str(event.get("delta") or "")
    if not delta:
        return None
    return AssistantMessageChunk(content=delta, finish_reason="null")


def _reasoning_delta_chunk(event: dict[str, Any]) -> Optional[AssistantMessageChunk]:
    delta = str(event.get("delta") or "")
    if not delta:
        return None
    return AssistantMessageChunk(content="", reasoning_content=delta, finish_reason="null")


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
