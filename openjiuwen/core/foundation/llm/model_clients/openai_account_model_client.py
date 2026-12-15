# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import os
import threading
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Hashable, Iterable, List, Optional, Set, Tuple, Union

from openjiuwen.core.common.logging import LogEventType, llm_logger
from openjiuwen.core.common.security.ssl_utils import SslUtils
from openjiuwen.core.common.security.url_utils import UrlUtils
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient
from openjiuwen.core.foundation.llm.headers_helper import build_base_headers, merge_request_headers
from openjiuwen.core.foundation.llm.reasoning import (
    UNSET_REASONING,
    apply_reasoning_plan,
    resolve_reasoning_plan,
)
from openjiuwen.extensions.external_provider.openai_auth.openai_account_auth import (
    DEFAULT_OPENAI_ACCOUNT_BASE_URL as _DEFAULT_OPENAI_ACCOUNT_BASE_URL,
    OpenAIAccountAuthError,
    OpenAIAccountAuthManager,
    default_openai_account_auth_path,
)
from openjiuwen.extensions.external_provider.openai_auth.openai_account_models import OpenAIAccountModelCatalog
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    OpenAIAccountResponsesError,
    build_request_body,
)
from openjiuwen.core.foundation.llm.utils.openai_urls import normalize_openai_base_url
from openjiuwen.core.foundation.llm.utils.responses_transport import (
    OpenAIAccountResponsesTransport,
    SharedResponsesClients,
)
from openjiuwen.core.foundation.llm.utils.provider_error import format_provider_exception
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import RequestParameterFallback
from openjiuwen.core.foundation.llm.utils.stream_closing import closing_quietly
from openjiuwen.core.foundation.llm.output_parsers.output_parser import BaseOutputParser
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ProviderType
from openjiuwen.core.foundation.llm.schema.generation_response import (
    AudioGenerationResponse,
    ImageGenerationResponse,
    VideoGenerationResponse,
)
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, BaseMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import LLMCallEvents


DEFAULT_OPENAI_ACCOUNT_BASE_URL = _DEFAULT_OPENAI_ACCOUNT_BASE_URL
_AUTH_RETRY_STATUS_CODES = {401, 403}


class _AuthManagerIdentity:
    """Connection-key part for an auth manager without ``auth_path``.

    Equal only to the key of the same manager object, and hashable even when
    the manager is not (a dataclass, for example). It holds the manager, so no
    other object can take over its identity while the key is cached.
    """

    __slots__ = ("manager",)

    def __init__(self, manager: Any):
        self.manager = manager

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _AuthManagerIdentity) and other.manager is self.manager

    def __hash__(self) -> int:
        return id(self.manager)


def _token_store_key(auth_path: Any) -> str:
    """One spelling per token store: absolute, resolved, case-normalised where the OS ignores case."""
    return os.path.normcase(str(Path(auth_path).expanduser().resolve()))


def _account_key(auth_manager: Any) -> Hashable:
    if auth_manager is None:
        # A client without a configured manager builds one on the default store.
        return _token_store_key(default_openai_account_auth_path())
    auth_path = getattr(auth_manager, "auth_path", None)
    if auth_path is not None:
        return _token_store_key(auth_path)
    return _AuthManagerIdentity(auth_manager)


class OpenAIAccountModelClient(BaseModelClient):
    """OpenAI account backend client.

    This provider intentionally does not require ``api_key`` in the static
    config. Later phases resolve the bearer token from Jiuwen's OpenAI account OAuth
    auth store at request time.
    """

    __client_name__ = [ProviderType.OpenAIAccount.value]

    # Process-wide cache of long-lived httpx clients borrowed by this client's
    # Responses transports, one per connection identity (see ``connection_key``),
    # like ``OpenAIModelClient._client_cache``, with one client per event loop.
    # The access token is sent per request; the identity holds the account.
    _responses_client_cache: SharedResponsesClients = SharedResponsesClients()
    # Keys of the clients that built their own manager, by the rest of their key
    # (address and TLS settings). Each holds the default token store as it
    # resolved when that client was built: ``OPENJIUWEN_AUTH_FILE`` or
    # ``OPENJIUWEN_HOME`` may change later, and a relative path follows the
    # working directory. A config without a manager stands for all of them.
    _default_store_keys: Dict[Tuple, Set[Tuple]] = {}
    _default_store_keys_lock = threading.Lock()

    def _get_client_name(self) -> str:
        return "OpenAI account client"

    def __init__(self, model_config, model_client_config):
        super().__init__(model_config, model_client_config)
        self._base_headers = build_base_headers(custom_headers=model_client_config.custom_headers)
        extra = model_client_config.__pydantic_extra__ or {}
        configured_manager = extra.get("openai_account_auth_manager")
        self._auth_manager = configured_manager or OpenAIAccountAuthManager(
            base_url=model_client_config.api_base,
            refresh_timeout_seconds=model_client_config.timeout,
        )
        # Worked out once, from the token store this client's manager uses.
        self._client_key = self._connection_key(model_client_config, self._auth_manager)
        if not configured_manager:
            with self._default_store_keys_lock:
                self._default_store_keys.setdefault(self._client_key[:-1], set()).add(self._client_key)
        self._transport_override = extra.get("openai_account_transport")
        self._request_fallback = RequestParameterFallback(
            model_client_config.client_provider, "OpenAI Responses", retry_without_stop=True,
        )
        self._model_catalog_override = extra.get("openai_account_model_catalog")
        self._model_catalog_transport = extra.get("openai_account_models_transport")
        self._model_catalog_cache_path = extra.get("openai_account_models_cache_path")
        # Cached default transport; created once on first use when no per-call timeout override.
        self._default_transport: Optional[OpenAIAccountResponsesTransport] = None
        self._default_transport_lock = threading.Lock()

    def _validate_config(self):
        """Validate static config while allowing OAuth-based credentials."""
        client_name = self._get_client_name()

        if not self.model_client_config.api_base:
            raise build_error(
                StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                error_msg=f"model client config api_base is required for {client_name}.",
            )

        if self.model_client_config.verify_ssl is not None and not isinstance(
            self.model_client_config.verify_ssl,
            bool,
        ):
            raise build_error(
                StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                error_msg="model client config verify_ssl must be a boolean type.",
            )

    async def invoke(
        self,
        messages: Union[str, List[BaseMessage], List[dict]],
        *,
        tools: Union[List[ToolInfo], List[dict], None] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        model: str = None,
        max_tokens: Optional[int] = None,
        stop: Union[Optional[str], None] = None,
        output_parser: Optional[BaseOutputParser] = None,
        timeout: float = None,
        send_sampling_params: bool = False,
        send_max_output_tokens: bool = False,
        **kwargs,
    ) -> AssistantMessage:
        tracer_record_data = kwargs.pop("tracer_record_data", None)
        request_custom_headers = kwargs.pop("custom_headers", None)
        session_id = kwargs.pop("session_id", None)
        kwargs.pop("request_purpose", None)
        kwargs.pop("context_operation_id", None)

        body = self._build_openai_account_request_body(
            messages=messages,
            tools=tools,
            temperature=temperature,
            top_p=top_p,
            model=model,
            max_tokens=max_tokens,
            stop=stop,
            send_sampling_params=send_sampling_params,
            send_max_output_tokens=send_max_output_tokens,
            **kwargs,
        )
        if tracer_record_data:
            await tracer_record_data(llm_params=body)

        await trigger(
            LLMCallEvents.LLM_INPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=messages,
            tools=tools,
            temperature=body.get("temperature"),
            top_p=body.get("top_p"),
            max_tokens=body.get("max_output_tokens"),
            is_stream=False,
        )

        try:
            response = await self._invoke_once(
                body=body,
                timeout=timeout,
                session_id=session_id,
                request_custom_headers=request_custom_headers,
            )
        except Exception as exc:
            await self._emit_error(body, messages, tools, exc, is_stream=False)
            raise self._wrap_model_error(exc, "invoke") from exc

        llm_logger.info(
            "OpenAI account API response received.",
            event_type=LogEventType.LLM_CALL_END,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=messages,
            tools=tools,
            temperature=body.get("temperature"),
            top_p=body.get("top_p"),
            max_tokens=body.get("max_output_tokens"),
            is_stream=False,
            metadata={"response": str(response)},
        )

        if output_parser and response.content:
            response.parser_content = await self._parse_content(response.content, output_parser)

        if tracer_record_data:
            await tracer_record_data(llm_response=response)

        await trigger(
            LLMCallEvents.LLM_OUTPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            response=response.content,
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
        model: str = None,
        max_tokens: Optional[int] = None,
        stop: Union[Optional[str], None] = None,
        output_parser: Optional[BaseOutputParser] = None,
        timeout: float = None,
        send_sampling_params: bool = False,
        send_max_output_tokens: bool = False,
        **kwargs,
    ) -> AsyncIterator[AssistantMessageChunk]:
        tracer_record_data = kwargs.pop("tracer_record_data", None)
        request_custom_headers = kwargs.pop("custom_headers", None)
        session_id = kwargs.pop("session_id", None)
        kwargs.pop("request_purpose", None)
        kwargs.pop("context_operation_id", None)

        body = self._build_openai_account_request_body(
            messages=messages,
            tools=tools,
            temperature=temperature,
            top_p=top_p,
            model=model,
            max_tokens=max_tokens,
            stop=stop,
            send_sampling_params=send_sampling_params,
            send_max_output_tokens=send_max_output_tokens,
            **kwargs,
        )
        if tracer_record_data:
            await tracer_record_data(llm_params=body)

        await trigger(
            LLMCallEvents.LLM_INPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=messages,
            tools=tools,
            temperature=body.get("temperature"),
            top_p=body.get("top_p"),
            max_tokens=body.get("max_output_tokens"),
            is_stream=True,
        )

        final_message = None
        accumulated_for_parser = ""
        try:
            async with closing_quietly(self._stream_once_with_retry(
                body=body,
                timeout=timeout,
                session_id=session_id,
                request_custom_headers=request_custom_headers,
            )) as chunks:
                async for chunk in chunks:
                    await trigger(
                        LLMCallEvents.LLM_RESPONSE_RECEIVED,
                        model_name=body.get("model"),
                        model_provider=self.model_client_config.client_provider,
                    )
                    if output_parser and chunk.content:
                        accumulated_for_parser += str(chunk.content)
                        parser_content = await self._try_parse_stream_content(accumulated_for_parser, output_parser)
                        if parser_content is not None:
                            chunk.parser_content = parser_content
                            accumulated_for_parser = ""
                    final_message = final_message + chunk if final_message else chunk
                    yield chunk
        except Exception as exc:
            await self._emit_error(body, messages, tools, exc, is_stream=True)
            raise self._wrap_model_error(exc, "stream") from exc

        if tracer_record_data:
            await tracer_record_data(llm_response=final_message)

        await trigger(
            LLMCallEvents.LLM_OUTPUT,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            is_stream=True,
            response=final_message.content if final_message else None,
            usage=final_message.usage_metadata if final_message else None,
            tool_calls=final_message.tool_calls if final_message else None,
        )

    async def generate_image(
        self,
        messages: List[UserMessage],
        *,
        model: Optional[str] = None,
        size: Optional[str] = "1664*928",
        negative_prompt: Optional[str] = None,
        n: Optional[int] = 1,
        prompt_extend: bool = True,
        watermark: bool = False,
        seed: int = 0,
        **kwargs,
    ) -> ImageGenerationResponse:
        raise NotImplementedError("OpenAI account provider does not support image generation.")

    async def generate_speech(
        self,
        messages: List[UserMessage],
        *,
        model: Optional[str] = None,
        voice: Optional[str] = "Cherry",
        language_type: Optional[str] = "Auto",
        **kwargs,
    ) -> AudioGenerationResponse:
        raise NotImplementedError("OpenAI account provider does not support speech generation.")

    async def generate_video(
        self,
        messages: List[UserMessage],
        *,
        img_url: Optional[str] = None,
        audio_url: Optional[str] = None,
        model: Optional[str] = None,
        size: Optional[str] = None,
        resolution: Optional[str] = None,
        duration: Optional[int] = 5,
        prompt_extend: bool = True,
        watermark: bool = False,
        negative_prompt: Optional[str] = None,
        seed: Optional[int] = None,
        **kwargs,
    ) -> VideoGenerationResponse:
        raise NotImplementedError("OpenAI account provider does not support video generation.")

    def list_available_models(self, *, force_refresh: bool = False) -> list[str]:
        """List OpenAI account backend models through the OAuth token.

        This method performs synchronous model discovery. Async callers
        should wrap it with ``asyncio.to_thread`` when event-loop blocking
        matters.
        """
        return self._get_model_catalog().list_model_ids(
            auth_manager=self._auth_manager,
            force_refresh=force_refresh,
        )

    def _build_openai_account_request_body(
        self,
        *,
        messages: Union[str, List[BaseMessage], List[dict]],
        tools: Union[List[ToolInfo], List[dict], None],
        temperature: Optional[float],
        top_p: Optional[float],
        model: Optional[str],
        max_tokens: Optional[int],
        stop: Union[Optional[str], None],
        send_sampling_params: bool = False,
        send_max_output_tokens: bool = False,
        **kwargs,
    ) -> dict[str, Any]:
        final_model = model or self.model_config.model_name
        if not final_model:
            raise build_error(StatusCode.MODEL_CONFIG_ERROR, error_msg="The model cannot be empty.")

        final_temperature = (
            temperature if temperature is not None else self.model_config.temperature
        ) if send_sampling_params else None
        final_top_p = (top_p if top_p is not None else self.model_config.top_p) if send_sampling_params else None
        configured_max_tokens = max_tokens if max_tokens is not None else self.model_config.max_tokens
        final_stop = stop if stop is not None else self.model_config.stop

        explicit_reasoning = kwargs.pop("reasoning", UNSET_REASONING)
        reasoning_kwargs = dict(kwargs)
        if explicit_reasoning is not UNSET_REASONING:
            reasoning_kwargs["reasoning"] = explicit_reasoning
        extra_body = kwargs.pop("extra_body", None)
        tool_choice = kwargs.pop("tool_choice", "auto")
        parallel_tool_calls = kwargs.pop("parallel_tool_calls", True)
        include_reasoning = kwargs.pop("include_reasoning_encrypted_content", True)

        request_extra = self.model_config.model_dump(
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
        )
        request_extra.update(kwargs)
        reasoning_plan = resolve_reasoning_plan(
            self.model_client_config,
            self.model_config,
            request_model=model,
            explicit_kwargs=reasoning_kwargs,
        )
        reasoning_params: dict[str, Any] = {}
        apply_reasoning_plan(reasoning_params, reasoning_plan)
        if "reasoning" in reasoning_params:
            reasoning = reasoning_params["reasoning"]
        elif explicit_reasoning is UNSET_REASONING and getattr(self.model_config, "reasoning", None) is None:
            reasoning = {"effort": "medium", "summary": "auto"}
        else:
            reasoning = None
        resolved_extra_body = dict(reasoning_params.get("extra_body") or {})
        resolved_extra_body.update(request_extra)
        resolved_extra_body.update(extra_body or {})

        return build_request_body(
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
        )

    async def _invoke_once(
        self,
        *,
        body: dict[str, Any],
        timeout: Optional[float],
        session_id: Optional[str],
        request_custom_headers: Optional[dict[str, Any]],
    ) -> AssistantMessage:
        access_token = await asyncio.to_thread(self._auth_manager.resolve_access_token)
        transport = self._get_transport(timeout=timeout)
        try:
            return await transport.create_response(
                body=body,
                access_token=access_token,
                model_name=str(body.get("model") or ""),
                session_id=session_id,
                extra_headers=self._request_headers(request_custom_headers),
            )
        except OpenAIAccountResponsesError as exc:
            if exc.status_code not in _AUTH_RETRY_STATUS_CODES:
                raise
            refreshed_token = await asyncio.to_thread(
                lambda: self._auth_manager.resolve_access_token(force_refresh=True)
            )
            try:
                return await transport.create_response(
                    body=body,
                    access_token=refreshed_token,
                    model_name=str(body.get("model") or ""),
                    session_id=session_id,
                    extra_headers=self._request_headers(request_custom_headers),
                )
            except OpenAIAccountResponsesError as retry_exc:
                if retry_exc.status_code in _AUTH_RETRY_STATUS_CODES:
                    raise self._relogin_required_error(retry_exc) from retry_exc
                raise
        finally:
            await self._release_transport(transport)

    async def _stream_once_with_retry(
        self,
        *,
        body: dict[str, Any],
        timeout: Optional[float],
        session_id: Optional[str],
        request_custom_headers: Optional[dict[str, Any]],
    ) -> AsyncIterator[AssistantMessageChunk]:
        access_token = await asyncio.to_thread(self._auth_manager.resolve_access_token)
        transport = self._get_transport(timeout=timeout)
        try:
            # closing_quietly: when the reader stops early, the HTTP response
            # is closed at once instead of waiting for garbage collection.
            async with closing_quietly(transport.stream_response(
                body=body,
                access_token=access_token,
                model_name=str(body.get("model") or ""),
                session_id=session_id,
                extra_headers=self._request_headers(request_custom_headers),
            )) as chunks:
                async for chunk in chunks:
                    yield chunk
        except OpenAIAccountResponsesError as exc:
            if exc.status_code not in _AUTH_RETRY_STATUS_CODES:
                raise
            refreshed_token = await asyncio.to_thread(
                lambda: self._auth_manager.resolve_access_token(force_refresh=True)
            )
            try:
                async with closing_quietly(transport.stream_response(
                    body=body,
                    access_token=refreshed_token,
                    model_name=str(body.get("model") or ""),
                    session_id=session_id,
                    extra_headers=self._request_headers(request_custom_headers),
                )) as chunks:
                    async for chunk in chunks:
                        yield chunk
            except OpenAIAccountResponsesError as retry_exc:
                if retry_exc.status_code in _AUTH_RETRY_STATUS_CODES:
                    raise self._relogin_required_error(retry_exc) from retry_exc
                raise
        finally:
            await self._release_transport(transport)

    def _use_shared_client(self) -> bool:
        """Whether transports borrow the process-wide cached HTTP client (default True).

        Emergency kill-switch: set ``use_shared_llm_http_client=False`` to fall
        back to a fresh client per call, closed after the call.
        """
        return bool(getattr(self.model_client_config, "use_shared_llm_http_client", True))

    @classmethod
    def connection_key(cls, model_client_config: ModelClientConfig) -> Tuple:
        """Connection identity used to bucket/reuse cached HTTP clients.

        The key is the base address (cleaned as the request address is), the
        TLS settings and the account, so accounts in different token stores
        never share a client. The clients keep no cookies, so after another
        account logs in to the same store, no cookie of the first is sent.
        The auth manager exposes no account id, so the account is its token
        store (``auth_path``, compared after resolving the path): one store
        holds one account's tokens. A config without an auth manager is keyed
        by the default store; a client works its own key out once, from the
        manager it builds. An auth manager without ``auth_path`` counts as its
        own account, compared by identity. Reuse such a manager across
        clients: each one gets its own shared client, kept until :meth:`aclose`.
        ``api_base`` already determines the proxy, so proxy is not part of the
        key. Exposed as a classmethod so callers can compute the same key to
        select connections to close via :meth:`aclose_connections`.
        """
        cfg = model_client_config
        return cls._connection_key(cfg, (cfg.__pydantic_extra__ or {}).get("openai_account_auth_manager"))

    @staticmethod
    def _connection_key(model_client_config: ModelClientConfig, auth_manager: Any) -> Tuple:
        cfg = model_client_config
        return (
            normalize_openai_base_url(cfg.api_base),
            cfg.verify_ssl,
            cfg.ssl_cert,
            _account_key(auth_manager),
        )

    def _get_transport(self, *, timeout: Optional[float]) -> OpenAIAccountResponsesTransport:
        if self._transport_override is not None:
            return self._transport_override
        effective_timeout = timeout if timeout is not None else self.model_client_config.timeout
        if not self._use_shared_client():
            # Owns its client; _release_transport closes it after the call.
            return self._make_transport(timeout=effective_timeout)
        if effective_timeout == self.model_client_config.timeout:
            with self._default_transport_lock:
                if self._default_transport is None:
                    self._default_transport = self._make_transport(timeout=effective_timeout)
            return self._default_transport
        # Borrows the shared client, so a call with its own timeout opens no new pool.
        return self._make_transport(timeout=effective_timeout)

    async def _release_transport(self, transport: OpenAIAccountResponsesTransport) -> None:
        """Close a client the transport owns (fallback path).

        A borrowed shared client stays open, and a caller-supplied
        ``openai_account_transport`` is left to its owner.
        """
        if transport is not self._transport_override:
            await transport.aclose()

    def _make_transport(self, *, timeout: float) -> OpenAIAccountResponsesTransport:
        verify = (
            SslUtils.create_strict_ssl_context(self.model_client_config.ssl_cert)
            if self.model_client_config.verify_ssl
            else False
        )
        use_shared = self._use_shared_client()
        return OpenAIAccountResponsesTransport(
            base_url=self.model_client_config.api_base,
            timeout_seconds=timeout,
            verify=verify,
            proxy=UrlUtils.get_global_proxy_url(self.model_client_config.api_base),
            max_retries=0,
            request_fallback=self._request_fallback,
            shared_clients=self._responses_client_cache if use_shared else None,
            shared_client_key=self._client_key if use_shared else None,
        )

    @classmethod
    async def aclose(cls) -> None:
        """Close all cached HTTP clients and their connection pools.

        Intended for agent/process teardown only. NEVER call this on the request
        hot path: it tears down the shared client that other in-flight calls
        rely on.
        """
        await cls._responses_client_cache.aclose()

    @classmethod
    async def aclose_connections(cls, configs: Iterable[ModelClientConfig]) -> None:
        """Close and drop cached HTTP clients for exactly the given connection identities.

        Everything else is left untouched. Closing is immediate even if a call
        is in flight; that call surfaces as a normal model-call failure. For a
        config without an auth manager, the identity covers the default token
        store wherever it pointed when each of its clients was built.
        """
        keys = set()
        for cfg in configs:
            key = cls.connection_key(cfg)
            keys.add(key)
            if not (cfg.__pydantic_extra__ or {}).get("openai_account_auth_manager"):
                with cls._default_store_keys_lock:
                    keys |= cls._default_store_keys.get(key[:-1], set())
        closed = await cls._responses_client_cache.aclose(keys)
        if closed:
            llm_logger.info("Closed %s OpenAI account HTTP client(s) for removed/updated model config", closed)

    def _get_model_catalog(self) -> OpenAIAccountModelCatalog:
        if self._model_catalog_override is not None:
            return self._model_catalog_override

        verify = (
            SslUtils.create_strict_ssl_context(self.model_client_config.ssl_cert)
            if self.model_client_config.verify_ssl
            else False
        )
        return OpenAIAccountModelCatalog(
            base_url=self.model_client_config.api_base,
            cache_path=self._model_catalog_cache_path,
            timeout_seconds=self.model_client_config.timeout,
            transport=self._model_catalog_transport,
            verify=verify,
            proxy=UrlUtils.get_global_proxy_url(self.model_client_config.api_base),
            max_retries=self.model_client_config.max_retries,
        )

    def _request_headers(self, request_custom_headers: Optional[dict[str, Any]]) -> dict[str, str]:
        return merge_request_headers(self._base_headers, request_custom_headers)

    async def _parse_content(self, content: str, output_parser: BaseOutputParser) -> Any:
        try:
            return await output_parser.parse(content)
        except Exception as exc:
            llm_logger.warning(
                "OpenAI account output parser error.",
                event_type=LogEventType.LLM_CALL_ERROR,
                model_name=self.model_config.model_name,
                model_provider=self.model_client_config.client_provider,
                is_stream=False,
                exception=str(exc),
            )
            return None

    async def _try_parse_stream_content(self, content: str, output_parser: BaseOutputParser) -> Any:
        try:
            return await output_parser.parse(content)
        except Exception:
            return None

    async def _emit_error(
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
        llm_logger.error(
            "OpenAI account API call error.",
            event_type=LogEventType.LLM_CALL_ERROR,
            model_name=body.get("model"),
            model_provider=self.model_client_config.client_provider,
            messages=messages,
            tools=tools,
            is_stream=is_stream,
            exception=format_provider_exception(error),
        )

    @staticmethod
    def _relogin_required_error(error: OpenAIAccountResponsesError) -> OpenAIAccountAuthError:
        return OpenAIAccountAuthError(
            f"OpenAI account authentication failed after token refresh. Please login again: {error}",
            code="openai_account_auth_relogin_required",
            relogin_required=True,
            status_code=error.status_code,
        )

    @staticmethod
    def _wrap_model_error(error: Exception, operation: str) -> Exception:
        if isinstance(error, OpenAIAccountAuthError):
            return build_error(
                StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                error_msg=f"OpenAI account auth error: {format_provider_exception(error, include_exc_type=False)}",
            )
        return build_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=(
                f"OpenAI account API {operation} error: "
                f"{format_provider_exception(error, include_exc_type=False)}"
            ),
        )
