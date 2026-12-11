# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Model client for the OpenAI Responses API (``api_mode="responses"``) with an API key."""

import asyncio
from functools import partial
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, AsyncIterator, Container, Iterable, List, Mapping, Optional, Tuple, Union

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import LogEventType, llm_logger
from openjiuwen.core.common.security.ssl_utils import SslUtils
from openjiuwen.core.common.security.url_utils import UrlUtils
from openjiuwen.core.foundation.llm.headers_helper import build_base_headers
from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient
from openjiuwen.core.foundation.llm.model_clients.dashscope_media import DashScopeMediaMixin
from openjiuwen.core.foundation.llm.output_parsers.output_parser import BaseOutputParser
from openjiuwen.core.foundation.llm.reasoning import (
    REASONING_CONFIG_IGNORED,
    UNSET_REASONING,
    apply_reasoning_plan,
    resolve_reasoning_plan,
)
from openjiuwen.core.foundation.llm.schema.config import LLMApiMode, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, BaseMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import resolve_responses_rules
from openjiuwen.core.foundation.llm.utils.message_attachments import reads_user_files, without_tool_attachments
from openjiuwen.core.foundation.llm.utils.openai_urls import glm_responses_base_for, is_openai_api_host
from openjiuwen.core.foundation.llm.utils.provider_error import format_provider_exception
from openjiuwen.core.foundation.llm.utils.provider_utils import (
    merge_openai_request_headers,
    openai_connection_key,
    should_omit_authorization,
)
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import (
    ReasoningWithCallerSummary,
    RequestParameterFallback,
)
from openjiuwen.core.foundation.llm.utils.responses_items import body_without_sealed_reasoning, without_reply_items
from openjiuwen.core.foundation.llm.utils.responses_tool_images import has_tool_images
from openjiuwen.core.foundation.llm.utils.responses_plan import (
    ResponsesRequestPlan,
    request_origin,
    resolve_request_plan,
)
from openjiuwen.core.foundation.llm.utils.responses_settings import (
    TRIED_FIELDS,
    choose_reasoning,
    take_chat_only_settings,
    turns_thinking_off,
    turns_thinking_on_without_effort,
)
from openjiuwen.core.foundation.llm.utils.responses_tool_layout import add_tool_layout_note, tool_layout_note
from openjiuwen.core.foundation.llm.utils.responses_transport import (
    OpenAIAccountResponsesTransport,
    SharedResponsesClients,
)
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    OpenAIAccountResponsesError,
    body_with_readable_reasoning,
    build_request_body,
    expand_nested_extra_body,
)
from openjiuwen.core.foundation.llm.utils.stream_closing import closing_quietly
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import LLMCallEvents


# Process-wide cache of long-lived httpx clients for API-key Responses calls, borrowed by each per-call
# transport and keyed by ``connection_key``, with one client per event loop. ResponsesModelClient and
# OpenAIModelClient both hold this one object, so either class's aclose/aclose_connections closes it.
RESPONSES_CLIENT_CACHE = SharedResponsesClients()

# What a request lists in ``include`` to get each reasoning item's sealed copy back.
_SEALED_COPY_INCLUDE = "reasoning.encrypted_content"


@dataclass(frozen=True)
class ResponsesRequestDefaults:
    """What a Responses client sends for the request-body settings a call leaves out.

    A call overrides the first three with keyword arguments of the same name.

    Attributes:
        send_sampling_params: Send temperature and top_p.
        send_max_output_tokens: Send ``max_output_tokens``.
        include_reasoning_encrypted_content: Ask for encrypted reasoning, which later turns can send back.
        reasoning: Reasoning to send when neither the call nor the model config sets it. Held as a
            read-only copy, since one defaults object serves every client of its class.
        drop_top_p_for_openai_com: When ``api_base`` is one of OpenAI's own API hosts (see
            ``is_openai_api_host``) and both temperature and top_p are set, send only temperature.
    """

    send_sampling_params: bool = True
    send_max_output_tokens: bool = True
    include_reasoning_encrypted_content: bool = False
    reasoning: Optional[Mapping[str, Any]] = None
    drop_top_p_for_openai_com: bool = True

    def __post_init__(self):
        if self.reasoning is not None:
            object.__setattr__(self, "reasoning", MappingProxyType(dict(self.reasoning)))


class ResponsesModelClient(DashScopeMediaMixin, BaseModelClient):
    """Client for the OpenAI Responses API: ``POST {api_base}/responses`` with an API key.

    :class:`Model` and ``create_model_client`` use it for ``client_provider="OpenAI"``
    (and the provider names that map to it) with ``api_mode="responses"``. Chat
    Completions stays with :class:`OpenAIModelClient`.

    The ChatGPT-login client, :class:`OpenAIAccountModelClient`, subclasses it: it
    overrides ``_request_defaults``, ``_access_token``, ``_forward_session_headers``
    and the two send methods, ``_create_response`` and ``_stream_response``.
    """
    # Chosen by create_model_client from api_mode, never registered by provider name.
    __client_name__ = None

    # The shared Responses client cache (see RESPONSES_CLIENT_CACHE).
    _responses_client_cache: SharedResponsesClients = RESPONSES_CLIENT_CACHE

    # Log messages; a subclass for another backend names that backend.
    _response_received_log = "Responses API response received."
    _call_error_log = "Responses API call error."
    _parser_error_log = "OpenAI Responses output parser error."

    def __init__(self, model_config: ModelRequestConfig, model_client_config: ModelClientConfig):
        super().__init__(model_config, model_client_config)
        self._base_headers = build_base_headers(
            custom_headers=model_client_config.custom_headers,
        )
        # Unlike Chat mode, a refused temperature or top_p is retried even outside disabled_thinking_fallback_scope:
        # Responses mode used to drop both, so callers that set one must keep working. max_output_tokens is not
        # retried, as max_tokens isn't in Chat mode: dropping it would send the request with no output limit.
        # The Chat-only fields in TRIED_FIELDS and a refused "thinking off" are retried the same way.
        self._responses_request_fallback = RequestParameterFallback(
            model_client_config.client_provider,
            "OpenAI Responses",
            retry_without_stop=True,
            retry_without_temperature=True,
            retry_without_top_p=True,
            retry_without_fields=TRIED_FIELDS,
            retry_without_disabled_reasoning=True,
            retry_without_reasoning_summary=True,
            readable_reasoning=self._with_readable_reasoning,
            retry_tool_images_separately=True,
            retry_tool_media_as_notes=True,
            retry_without_tool_announcements=True,
        )
        # Set once this client has warned that KV-cache affinity is off.
        self._affinity_warning_logged = False
        # Settings this client has already warned it does not send.
        self._warned_settings: set[str] = set()

    def _with_readable_reasoning(
        self, body: Mapping[str, Any], refused: Optional[Container[str]] = None
    ) -> Optional[tuple[dict[str, Any], list[str]]]:
        """``body`` with its sealed reasoning copies (or the ``refused`` ones) sent as readable text."""
        return body_with_readable_reasoning(body, resolve_responses_rules(self.model_client_config), refused)

    def _get_client_name(self) -> str:
        """Get client name."""
        return "OpenAI client"

    def _validate_config(self):
        """Check the config as every model client does, then require ``api_mode="responses"``.

        The request body takes its reasoning rules from ``api_mode``: without it they would be
        Chat Completions'. A config that leaves it unset is used on a copy with
        ``api_mode="responses"``; any other value is refused. ``OpenAIAccountModelClient``
        overrides this method and leaves ``api_mode`` alone, as before: its provider or auth
        mode already selects the Responses rules.
        """
        super()._validate_config()
        api_mode = getattr(self.model_client_config, "api_mode", None)
        api_mode = api_mode.value if hasattr(api_mode, "value") else api_mode
        if api_mode is None:
            self.model_client_config = self.model_client_config.model_copy(update={"api_mode": LLMApiMode.Responses})
        elif api_mode != LLMApiMode.Responses.value:
            raise build_error(
                StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                error_msg=f"{type(self).__name__} needs api_mode='responses', not '{api_mode}'.",
            )
        api_base = self.model_client_config.api_base
        glm_responses_base = glm_responses_base_for(api_base)
        if glm_responses_base:
            if "/coding/" in str(api_base):
                # Accounts that ever had a coding plan can use GLM-5.3 only through Chat Completions.
                advice = (
                    "Leave api_mode unset to use Chat Completions: coding plan accounts may not be able to "
                    f"use GLM's Responses API at '{glm_responses_base}'."
                )
            else:
                advice = (
                    f"Use '{glm_responses_base}' as api_base in Responses mode, or leave api_mode unset to use "
                    "Chat Completions."
                )
            raise build_error(
                StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                error_msg=(
                    f"The configured api_base is GLM's Chat Completions address, which has no Responses API. {advice}"
                ),
            )

    def _use_shared_client(self) -> bool:
        """Whether to reuse the process-wide cached client (default True).

        Emergency kill-switch: set ``use_shared_llm_http_client=False`` to fall
        back to per-request clients.
        """
        return bool(getattr(self.model_client_config, "use_shared_llm_http_client", True))

    @classmethod
    def connection_key(cls, model_client_config: ModelClientConfig) -> Tuple:
        """Connection identity used to bucket/reuse cached clients, as in ``OpenAIModelClient``.

        Callers such as config hot-reload reconciliation compute it to select
        the connections :meth:`aclose_connections` closes.
        """
        return openai_connection_key(model_client_config)

    def _client_cache_key(self) -> Tuple:
        return self.connection_key(self.model_client_config)

    @classmethod
    def _build_request_headers(
            cls,
            base_headers: Optional[Mapping[str, Any]],
            request_headers: Optional[Mapping[str, Any]],
    ) -> dict[str, str]:
        """Merge request-level headers with prebuilt config-level headers (request wins)."""
        return merge_openai_request_headers(base_headers, request_headers)

    @classmethod
    async def aclose(cls) -> None:
        """Close all cached Responses HTTP clients and their connection pools.

        Intended for agent/process teardown only. NEVER call this on the request
        hot path: it tears down the shared clients that in-flight calls rely on.
        """
        await cls._responses_client_cache.aclose()

    @classmethod
    async def aclose_connections(cls, configs: Iterable[ModelClientConfig]) -> None:
        """Close and drop the cached Responses HTTP clients for exactly the given connection identities.

        Everything else is left untouched. Closing is immediate even if a call
        is in flight: that call surfaces as a normal model-call failure.
        """
        closed = await cls._responses_client_cache.aclose({cls.connection_key(cfg) for cfg in configs})
        if closed:
            llm_logger.info("Closed %s Responses HTTP client(s) for removed/updated model config", closed)

    def supports_stream_events(self) -> bool:
        """Always True: the Responses stream gives typed updates (``Model.stream(stream_events=True)``)."""
        return True

    def supports_kv_cache_affinity(self) -> bool:
        """Always False: the KV-cache affinity gateway speaks Chat Completions only.

        With ``extensions.kv_cache.mode="affinity"`` the client logs one warning. ``Model``
        then adds no affinity fields to requests and makes no gateway calls.
        """
        if getattr(self._kv_cache_config(), "mode", None) == "affinity":
            self._warn_affinity_off()
        return False

    def _kv_cache_config(self) -> Any:
        return getattr(getattr(self.model_client_config, "extensions", None), "kv_cache", None)

    def _warn_affinity_off(self) -> None:
        if not self._affinity_warning_logged:
            self._affinity_warning_logged = True
            self._logger().warning(
                "KV-cache affinity is off: the affinity gateway supports Chat Completions only, "
                "not the Responses API."
            )

    def _warn_once(self, name: str, message: str, *args: Any) -> None:
        if name not in self._warned_settings:
            self._warned_settings.add(name)
            self._logger().warning(message, *args)

    def _build_responses_request_body(
            self,
            *,
            messages: Union[str, List[BaseMessage], List[dict]],
            tools: Union[List[ToolInfo], List[dict], None],
            temperature: Optional[float],
            top_p: Optional[float],
            model: Optional[str],
            max_tokens: Optional[int],
            stop: Union[Optional[str], None],
            **kwargs
    ) -> dict[str, Any]:
        """Build a Responses API request body from OpenAI client parameters.

        Chat-only settings are handled first (see ``responses_settings``): the old thinking
        switches become the reasoning setting, ``max_completion_tokens`` the output limit, and
        settings Responses has no use for are left out.

        A ``reasoning.summary`` the caller set, rather than one added here (this client's default,
        or the ask for what later turns send back), is marked (see ``ReasoningWithCallerSummary``).
        """
        final_model = model or self.model_config.model_name
        if not final_model:
            raise build_error(StatusCode.MODEL_CONFIG_ERROR, error_msg="The model cannot be empty.")

        defaults = self._request_defaults()
        send_sampling_params = bool(kwargs.pop("send_sampling_params", defaults.send_sampling_params))
        send_max_output_tokens = bool(kwargs.pop("send_max_output_tokens", defaults.send_max_output_tokens))

        final_temperature = (
            (temperature if temperature is not None else self.model_config.temperature)
            if send_sampling_params
            else None
        )
        final_top_p = (
            (top_p if top_p is not None else self.model_config.top_p)
            if send_sampling_params
            else None
        )
        # For OpenAI's own API hosts keep only one of temperature/top_p, and temperature wins.
        sends_temperature_and_top_p = final_temperature is not None and final_top_p is not None
        if (
            defaults.drop_top_p_for_openai_com
            and is_openai_api_host(self.model_client_config.api_base)
            and sends_temperature_and_top_p
        ):
            final_top_p = None
        configured_max_tokens = max_tokens if max_tokens is not None else self.model_config.max_tokens
        final_stop = stop if stop is not None else self.model_config.stop

        explicit_reasoning = kwargs.pop("reasoning", UNSET_REASONING)
        extra_body = kwargs.pop("extra_body", None)
        tool_choice = kwargs.pop("tool_choice", "auto")
        parallel_tool_calls = kwargs.pop("parallel_tool_calls", True)
        include_reasoning_set = "include_reasoning_encrypted_content" in kwargs
        include_reasoning = kwargs.pop(
            "include_reasoning_encrypted_content", defaults.include_reasoning_encrypted_content
        )

        settings = take_chat_only_settings(
            kwargs,
            extra_body,
            self.model_config.model_dump(
                exclude={
                    "model_name",
                    "model",
                    "temperature",
                    "top_p",
                    "max_tokens",
                    "stop",
                    "context_window",
                    "reasoning",
                },
                exclude_none=True,
            ),
            affinity_field=getattr(self._kv_cache_config(), "affinity_field", None),
        )
        for name in settings.dropped:
            self._warn_once(name, "%s is not sent: the Responses API has no such setting.", name)
        for name in settings.unread_switches:
            self._warn_once(f"{name} value", "%s is not sent: its value is not understood.", name)
        if settings.affinity_fields_removed:
            self._warn_affinity_off()
        if settings.max_completion_tokens is not None:
            if configured_max_tokens is None:
                configured_max_tokens = settings.max_completion_tokens
            elif send_max_output_tokens and configured_max_tokens != settings.max_completion_tokens:
                self._warn_once(
                    "max_completion_tokens",
                    "max_completion_tokens (%s) is not sent: max_tokens (%s) sets the output limit.",
                    settings.max_completion_tokens,
                    configured_max_tokens,
                )
        extra_body = settings.call_extra_body
        request_extra = dict(settings.config_extra)
        request_extra.update(settings.call_kwargs)

        planned_reasoning, reasoning_config_ignored = choose_reasoning(
            explicit_reasoning, getattr(self.model_config, "reasoning", None), settings
        )
        reasoning_plan = resolve_reasoning_plan(
            self.model_client_config,
            self.model_config,
            request_model=model,
            explicit_kwargs={"reasoning": planned_reasoning},
        )
        if reasoning_config_ignored:
            reasoning_plan = replace(reasoning_plan, warnings=[*reasoning_plan.warnings, REASONING_CONFIG_IGNORED])
        reasoning_params: dict[str, Any] = {}
        apply_reasoning_plan(reasoning_params, reasoning_plan)
        reasoning = reasoning_params.get("reasoning")
        # This backend's default is sent only when the reasoning plan has no entry and neither the call
        # nor the model config sets reasoning. Thinking off on a model that never stops plans
        # reasoning=None, which is an entry, so the default is not added back; a switch that only turns
        # thinking on plans no entry and keeps the default.
        reasoning_left_unset = (
            explicit_reasoning is UNSET_REASONING and getattr(self.model_config, "reasoning", None) is None
        )
        default_reasoning = (
            "reasoning" not in reasoning_params and defaults.reasoning is not None and reasoning_left_unset
        )
        if default_reasoning:
            reasoning = dict(defaults.reasoning)
        plan = resolve_request_plan(self.model_client_config, model=final_model)
        # Body fields from the reasoning plan first; the model config and then the call override them.
        resolved_extra_body = dict(reasoning_params.get("extra_body") or {})
        resolved_extra_body.update(request_extra)
        resolved_extra_body.update(extra_body or {})
        # A reasoning dict in an extra body replaces the planned one whole, so the asks follow what is sent.
        sent_extra_body = expand_nested_extra_body(resolved_extra_body)
        reasoning_in_extra_body = "reasoning" in sent_extra_body
        sent_reasoning = sent_extra_body["reasoning"] if reasoning_in_extra_body else reasoning
        # A summary added here (this backend's default, or the asks below), not one the caller set.
        summary_added = default_reasoning and not reasoning_in_extra_body and "summary" in sent_reasoning
        thinking_on = turns_thinking_on_without_effort(planned_reasoning)
        if sent_reasoning is None and thinking_on:
            # Thinking on with the model's own effort sends no reasoning dict; the asks start one.
            sent_reasoning = {}
        if _asks_for_reasoning_items(plan, sent_reasoning, thinking_on=thinking_on):
            # Ask for what later turns send back (design 5.4). A setting the caller made wins.
            sent_reasoning = dict(sent_reasoning)
            if "summary" not in sent_reasoning:
                sent_reasoning["summary"] = "auto"
                summary_added = True
            if final_model.lower().startswith(plan.rules.all_turns_models):
                sent_reasoning.setdefault("context", "all_turns")
            if reasoning_in_extra_body:
                resolved_extra_body["reasoning"] = sent_reasoning
            else:
                reasoning = sent_reasoning
            if not include_reasoning_set:
                include_reasoning = True
        caller_include = sent_extra_body.get("include")
        # The caller's own include list (or tuple) would replace the ask for the sealed copy; it joins it instead.
        joins_caller_include = isinstance(caller_include, (list, tuple)) and _SEALED_COPY_INCLUDE not in caller_include
        if include_reasoning and plan.options.reasoning_replay != "off" and joins_caller_include:
            resolved_extra_body["include"] = [*caller_include, _SEALED_COPY_INCLUDE]

        body = build_request_body(
            model=final_model,
            messages=messages,
            tools=tools,
            temperature=final_temperature,
            top_p=final_top_p,
            max_tokens=configured_max_tokens if send_max_output_tokens else None,
            stop=final_stop,
            reasoning=reasoning,
            include_reasoning_encrypted_content=include_reasoning,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            extra_body=resolved_extra_body or None,
            plan=plan,
        )
        if not summary_added and isinstance(body.get("reasoning"), dict) and "summary" in body["reasoning"]:
            body["reasoning"] = ReasoningWithCallerSummary(body["reasoning"])
        return body

    async def _request_body(self, *, messages: Any, **kwargs) -> dict[str, Any]:
        """Build the request body, in a worker thread when its tool images are fitted to limits, or
        when a user message has a file, whose PDF is opened.

        Decoding and re-encoding a picture (see ``image_fit``), or opening a PDF (see
        ``message_attachments``), would otherwise hold up every other agent and stream on the event
        loop. The builder only reads the client's state, apart from its warn-once flags (a race repeats
        a warning at worst) and the fit and PDF-text caches, which have a lock; the remembered refusals
        are applied afterwards, on the loop. The thread gets its own list of the messages, and
        ``asyncio.to_thread`` carries the caller's context variables over.
        """
        rules = resolve_responses_rules(self.model_client_config)
        if (has_tool_images(messages) and rules.image_limits is not None) or reads_user_files(messages):
            return await asyncio.to_thread(
                partial(self._build_responses_request_body, messages=list(messages), **kwargs)
            )
        return self._build_responses_request_body(messages=messages, **kwargs)

    def _make_responses_transport(self, *, timeout: Optional[float]) -> OpenAIAccountResponsesTransport:
        """Build a per-call Responses transport.

        Default (shared) path: the transport borrows the process-wide client
        for this connection identity, so closing the transport after the call
        leaves the connection pool open. Emergency fallback path
        (``use_shared_llm_http_client=False``): the transport owns a fresh
        client, which the caller closes after the call.
        """
        verify = (
            SslUtils.create_strict_ssl_context(self.model_client_config.ssl_cert)
            if self.model_client_config.verify_ssl
            else False
        )
        use_shared = self._use_shared_client()
        return OpenAIAccountResponsesTransport(
            base_url=self.model_client_config.api_base,
            timeout_seconds=timeout if timeout is not None else self.model_client_config.timeout,
            verify=verify,
            proxy=UrlUtils.get_global_proxy_url(self.model_client_config.api_base),
            max_retries=0,
            request_fallback=self._responses_request_fallback,
            shared_clients=self._responses_client_cache if use_shared else None,
            shared_client_key=self._client_cache_key() if use_shared else None,
        )

    def _request_defaults(self) -> ResponsesRequestDefaults:
        """Request-body settings for a call that leaves them out (see :class:`ResponsesRequestDefaults`)."""
        return ResponsesRequestDefaults()

    async def _access_token(self, force_refresh: bool = False) -> Optional[str]:
        """Bearer token for Responses requests; None sends no ``Authorization`` header, as Chat mode does.

        An API key cannot be refreshed, so ``force_refresh`` changes nothing here.
        """
        if should_omit_authorization(self.model_client_config):
            return None
        return self.model_client_config.api_key

    def _forward_session_headers(self) -> bool:
        """Whether ``session_id`` / ``x-client-request-id`` headers go out: only to OpenAI's own API hosts."""
        return is_openai_api_host(self.model_client_config.api_base)

    def _reply_origin(self, body: Mapping[str, Any]) -> dict[str, str]:
        """Where the reply to ``body`` comes from, saved with its items (see ``request_origin``)."""
        return request_origin(self.model_client_config, model=str(body.get("model") or ""))

    def _reply_tool_layout(self, body: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        """The note on how ``body`` sent its tools, saved with the reply's items where tools are announced.

        None where the rules row or the ``announce_tools`` option keeps the whole list at the top,
        and for a request without tools (see ``responses_tool_layout``).
        """
        plan = resolve_request_plan(self.model_client_config, model=str(body.get("model") or ""))
        return tool_layout_note(body) if plan.announces_tools else None

    @staticmethod
    def _logger():
        """The logger for this client's call logs: ``llm_logger``, looked up in the client's own module."""
        return llm_logger

    @staticmethod
    def _wrap_model_error(error: Exception, operation: str) -> Exception:
        """The error raised to the caller when an ``invoke`` or ``stream`` call fails."""
        return build_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=f"Responses API {operation} error: {format_provider_exception(error)}",
        )

    async def _create_response(
            self,
            *,
            body: dict[str, Any],
            timeout: Optional[float],
            session_id: Optional[str],
            extra_headers: dict[str, str],
    ) -> AssistantMessage:
        """Send the request body and read the whole reply."""
        transport = self._make_responses_transport(timeout=timeout)
        try:
            return await transport.create_response(
                body=body,
                access_token=await self._access_token(),
                model_name=str(body.get("model") or ""),
                session_id=session_id,
                extra_headers=extra_headers,
                reply_origin=self._reply_origin(body),
            )
        finally:
            # Closes only a client the transport owns (fallback path); a
            # borrowed shared client stays open.
            await transport.aclose()

    async def _stream_response(
            self,
            *,
            body: dict[str, Any],
            timeout: Optional[float],
            session_id: Optional[str],
            extra_headers: dict[str, str],
            stream_events: bool = False,
    ) -> AsyncIterator[AssistantMessageChunk]:
        """Send the request body and yield the reply's chunks as they arrive."""
        transport = self._make_responses_transport(timeout=timeout)
        try:
            async with closing_quietly(transport.stream_response(
                body=body,
                access_token=await self._access_token(),
                model_name=str(body.get("model") or ""),
                session_id=session_id,
                extra_headers=extra_headers,
                reply_origin=self._reply_origin(body),
                **self._stream_event_kwargs(stream_events),
            )) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            # Closes only a client the transport owns (fallback path); a
            # borrowed shared client stays open.
            await transport.aclose()

    @staticmethod
    def _stream_event_kwargs(stream_events: bool) -> dict[str, bool]:
        """``{"stream_events": True}`` when a caller asked for typed updates, else nothing.

        A ``_stream_response`` override or a custom transport written before typed updates
        existed doesn't take the keyword, so it is passed on only when asked for.
        """
        return {"stream_events": True} if stream_events else {}

    async def _parse_responses_content(self, content: str, output_parser: BaseOutputParser) -> Any:
        try:
            return await output_parser.parse(content)
        except Exception as exc:
            self._logger().warning(
                self._parser_error_log,
                event_type=LogEventType.LLM_CALL_ERROR,
                model_name=self.model_config.model_name,
                model_provider=self.model_client_config.client_provider,
                is_stream=False,
                exception=str(exc),
            )
            return None

    async def _try_parse_responses_stream_content(self, content: str, output_parser: BaseOutputParser) -> Any:
        try:
            return await output_parser.parse(content)
        except Exception:
            return None

    async def invoke(
            self,
            messages: Union[str, List[BaseMessage], List[dict]],
            *,
            tools: Union[List[ToolInfo], List[dict], None] = None,
            temperature: Optional[float] = None,
            top_p: Optional[float] = None,
            model: Optional[str] = None,
            max_tokens: Optional[int] = None,
            stop: Union[Optional[str], None] = None,
            output_parser: Optional[BaseOutputParser] = None,
            timeout: Optional[float] = None,
            **kwargs
    ) -> AssistantMessage:
        """Call the Responses endpoint and return the whole reply."""
        tracer_record_data = kwargs.pop("tracer_record_data", None)
        request_custom_headers = kwargs.pop("custom_headers", None)
        session_id = kwargs.pop("session_id", None)
        kwargs.pop("request_purpose", None)
        kwargs.pop("context_operation_id", None)
        kwargs.pop("stream_events", None)  # Typed stream updates are for stream() only; never sent.

        body = await self._request_body(
            messages=messages,
            tools=tools,
            temperature=temperature,
            top_p=top_p,
            model=model,
            max_tokens=max_tokens,
            stop=stop,
            **kwargs,
        )
        # Refusals remembered from earlier calls first, so the trace shows what is sent.
        body = self._responses_request_fallback.apply_cached(body)
        if tracer_record_data:
            await tracer_record_data(llm_params=body_without_sealed_reasoning(body))

        await trigger(
            LLMCallEvents.LLM_INPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=without_tool_attachments(messages),
            tools=tools,
            temperature=body.get("temperature"),
            top_p=body.get("top_p"),
            max_tokens=body.get("max_output_tokens"),
            is_stream=False,
        )

        try:
            # Inside the try: unusable custom_headers fail the call like any other request error.
            request_headers = self._build_request_headers(self._base_headers, request_custom_headers)
            response = await self._create_response(
                body=body,
                timeout=timeout,
                session_id=session_id if self._forward_session_headers() else None,
                extra_headers=request_headers,
            )
        except Exception as exc:
            await self._emit_responses_error(body, messages, tools, exc, is_stream=False)
            raise self._wrap_model_error(exc, "invoke") from exc
        add_tool_layout_note(response, self._reply_tool_layout(body))

        self._logger().info(
            self._response_received_log,
            event_type=LogEventType.LLM_CALL_END,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=without_tool_attachments(without_reply_items(messages)),
            tools=tools,
            temperature=body.get("temperature"),
            top_p=body.get("top_p"),
            max_tokens=body.get("max_output_tokens"),
            is_stream=False,
            metadata={"response": str(without_reply_items(response))},
        )

        if output_parser and response.content:
            response.parser_content = await self._parse_responses_content(response.content, output_parser)

        if tracer_record_data:
            await tracer_record_data(llm_response=response)

        await trigger(
            LLMCallEvents.LLM_OUTPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            response=response.content,
            reasoning_content=response.reasoning_content,
            usage=response.usage_metadata,
            tool_calls=response.tool_calls,
            is_stream=False,
        )
        return response

    async def stream(
            self,
            messages: Union[str, List[BaseMessage], List[dict]],
            *,
            tools: Union[List[ToolInfo], List[dict], None] = None,
            temperature: Optional[float] = None,
            top_p: Optional[float] = None,
            model: Optional[str] = None,
            max_tokens: Optional[int] = None,
            stop: Union[Optional[str], None] = None,
            output_parser: Optional[BaseOutputParser] = None,
            timeout: Optional[float] = None,
            **kwargs
    ) -> AsyncIterator[AssistantMessageChunk]:
        """Call the Responses endpoint and yield the reply as it streams.

        ``stream_events=True`` (a keyword) adds typed updates to the chunks; it is never sent.
        When the stream fails after its first event, the failure is reported first, then its
        update comes, and then the error is raised.
        """
        tracer_record_data = kwargs.pop("tracer_record_data", None)
        request_custom_headers = kwargs.pop("custom_headers", None)
        session_id = kwargs.pop("session_id", None)
        stream_events = bool(kwargs.pop("stream_events", False))
        kwargs.pop("request_purpose", None)
        kwargs.pop("context_operation_id", None)

        body = await self._request_body(
            messages=messages,
            tools=tools,
            temperature=temperature,
            top_p=top_p,
            model=model,
            max_tokens=max_tokens,
            stop=stop,
            **kwargs,
        )
        # Refusals remembered from earlier calls first, so the trace shows what is sent.
        body = self._responses_request_fallback.apply_cached(body)
        if tracer_record_data:
            await tracer_record_data(llm_params=body_without_sealed_reasoning(body))

        await trigger(
            LLMCallEvents.LLM_INPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=without_tool_attachments(messages),
            tools=tools,
            temperature=body.get("temperature"),
            top_p=body.get("top_p"),
            max_tokens=body.get("max_output_tokens"),
            is_stream=True,
        )

        final_message = None
        accumulated_for_parser = ""
        tool_layout = self._reply_tool_layout(body)
        try:
            # Inside the try: unusable custom_headers fail the call like any other request error.
            request_headers = self._build_request_headers(self._base_headers, request_custom_headers)
            # closing_quietly: when the reader stops early, the HTTP response
            # is closed at once instead of waiting for garbage collection.
            async with closing_quietly(self._stream_response(
                body=body,
                timeout=timeout,
                session_id=session_id if self._forward_session_headers() else None,
                extra_headers=request_headers,
                **self._stream_event_kwargs(stream_events),
            )) as chunks:
                async for chunk in chunks:
                    add_tool_layout_note(chunk, tool_layout)
                    if chunk.carries_only_stream_events():
                        # Updates alone are no reply data: nothing was received, parsed or merged.
                        yield chunk
                        continue
                    await trigger(
                        LLMCallEvents.LLM_RESPONSE_RECEIVED,
                        model_name=body.get("model"),
                        model_provider=self.model_client_config.client_provider,
                    )
                    if output_parser and chunk.content:
                        accumulated_for_parser += str(chunk.content)
                        parser_content = await self._try_parse_responses_stream_content(
                            accumulated_for_parser, output_parser
                        )
                        if parser_content is not None:
                            chunk.parser_content = parser_content
                            accumulated_for_parser = ""
                    final_message = final_message + chunk if final_message else chunk
                    yield chunk
        except Exception as exc:
            await self._emit_responses_error(body, messages, tools, exc, is_stream=True)
            update = exc.stream_update if isinstance(exc, OpenAIAccountResponsesError) else None
            if update is not None:
                # Sent once the failure is reported: a caller may stop reading at this update.
                yield update
            raise self._wrap_model_error(exc, "stream") from exc

        if tracer_record_data:
            await tracer_record_data(llm_response=final_message)

        await trigger(
            LLMCallEvents.LLM_OUTPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            is_stream=True,
            response=final_message.content if final_message else None,
            reasoning_content=final_message.reasoning_content if final_message else None,
            usage=final_message.usage_metadata if final_message else None,
            tool_calls=final_message.tool_calls if final_message else None,
        )

    async def _emit_responses_error(
            self,
            body: dict[str, Any],
            messages: Union[str, List[BaseMessage], List[dict]],
            tools: Union[List[ToolInfo], List[dict], None],
            error: Exception,
            *,
            is_stream: bool,
    ) -> None:
        await trigger(
            LLMCallEvents.LLM_CALL_ERROR,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            is_stream=is_stream,
            error=error,
            error_message=(
                format_provider_exception(error) if not str(error).strip() else None
            ),
        )
        self._logger().error(
            self._call_error_log,
            event_type=LogEventType.LLM_CALL_ERROR,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=without_tool_attachments(without_reply_items(messages)),
            tools=tools,
            is_stream=is_stream,
            exception=format_provider_exception(error),
        )


def _asks_for_reasoning_items(plan: ResponsesRequestPlan, reasoning: Any, *, thinking_on: bool) -> bool:
    """Whether a request asks for the reasoning items later turns send back.

    Only a reasoning request does: a ``reasoning`` dict that doesn't turn thinking off, or thinking
    on with no effort (``thinking_on``, which sends an empty dict). Thinking off (``effort:
    "none"``, or a raw dict such as ``{"enabled": False}``) and no reasoning setting don't count.
    The endpoint's row must take the asks, and ``reasoning_replay`` must not be ``"off"``.
    """
    if plan.options.reasoning_replay == "off" or not plan.rules.request_reasoning_items:
        return False
    return isinstance(reasoning, Mapping) and (bool(reasoning) or thinking_on) and not turns_thinking_off(reasoning)
