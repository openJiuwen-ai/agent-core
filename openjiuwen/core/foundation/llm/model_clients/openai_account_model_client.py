# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import os
import threading
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Hashable, Iterable, List, Mapping, Optional, Set, Tuple

from openjiuwen.core.common.logging import llm_logger
from openjiuwen.core.common.security.ssl_utils import SslUtils
from openjiuwen.core.common.security.url_utils import UrlUtils
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import (
    ResponsesModelClient,
    ResponsesRequestDefaults,
)
from openjiuwen.core.foundation.llm.headers_helper import merge_request_headers
from openjiuwen.extensions.external_provider.openai_auth.openai_account_auth import (
    DEFAULT_OPENAI_ACCOUNT_BASE_URL as _DEFAULT_OPENAI_ACCOUNT_BASE_URL,
    OpenAIAccountAuthError,
    OpenAIAccountAuthManager,
    default_openai_account_auth_path,
)
from openjiuwen.extensions.external_provider.openai_auth.openai_account_models import OpenAIAccountModelCatalog
from openjiuwen.core.foundation.llm.utils.responses_utils import OpenAIAccountResponsesError
from openjiuwen.core.foundation.llm.utils.openai_urls import normalize_openai_base_url
from openjiuwen.core.foundation.llm.utils.responses_transport import (
    OpenAIAccountResponsesTransport,
    SharedResponsesClients,
)
from openjiuwen.core.foundation.llm.utils.provider_error import format_provider_exception
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import RequestParameterFallback
from openjiuwen.core.foundation.llm.utils.responses_settings import TRIED_FIELDS
from openjiuwen.core.foundation.llm.utils.stream_closing import closing_quietly
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ProviderType
from openjiuwen.core.foundation.llm.schema.generation_response import (
    AudioGenerationResponse,
    ImageGenerationResponse,
    VideoGenerationResponse,
)
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk


DEFAULT_OPENAI_ACCOUNT_BASE_URL = _DEFAULT_OPENAI_ACCOUNT_BASE_URL
_AUTH_RETRY_STATUS_CODES = {401, 403}
# Request-body defaults for the ChatGPT backend: temperature, top_p and
# max_output_tokens go out only when the caller opts in, encrypted reasoning is
# requested, and reasoning defaults to medium effort with an automatic summary.
_ACCOUNT_REQUEST_DEFAULTS = ResponsesRequestDefaults(
    send_sampling_params=False,
    send_max_output_tokens=False,
    include_reasoning_encrypted_content=True,
    reasoning={"effort": "medium", "summary": "auto"},
    drop_top_p_for_openai_com=False,
)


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


class OpenAIAccountModelClient(ResponsesModelClient):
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

    _response_received_log = "OpenAI account API response received."
    _call_error_log = "OpenAI account API call error."
    _parser_error_log = "OpenAI account output parser error."

    def _get_client_name(self) -> str:
        return "OpenAI account client"

    def __init__(self, model_config, model_client_config):
        super().__init__(model_config, model_client_config)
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
            model_client_config.client_provider,
            "OpenAI Responses",
            retry_without_stop=True,
            retry_without_fields=TRIED_FIELDS,
            retry_without_disabled_reasoning=True,
            retry_without_reasoning_summary=True,
            readable_reasoning=self._with_readable_reasoning,
            retry_tool_images_separately=True,
            retry_tool_media_as_notes=True,
            retry_without_tool_announcements=True,
        )
        # The transports ResponsesModelClient builds read the fallback under this name.
        self._responses_request_fallback = self._request_fallback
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

    def _request_defaults(self) -> ResponsesRequestDefaults:
        return _ACCOUNT_REQUEST_DEFAULTS

    async def _access_token(self, force_refresh: bool = False) -> Optional[str]:
        """The account's access token from its token store, read off the event loop."""
        if force_refresh:
            return await asyncio.to_thread(lambda: self._auth_manager.resolve_access_token(force_refresh=True))
        return await asyncio.to_thread(self._auth_manager.resolve_access_token)

    def _forward_session_headers(self) -> bool:
        """``session_id`` / ``x-client-request-id`` headers always go to the ChatGPT backend."""
        return True

    @staticmethod
    def _logger():
        # Looked up in this module, so patching openai_account_model_client.llm_logger
        # catches this client's call logs.
        return llm_logger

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

    def _build_openai_account_request_body(self, **kwargs) -> dict[str, Any]:
        """The request body for a call, built by :meth:`_build_responses_request_body`."""
        return self._build_responses_request_body(**kwargs)

    async def _create_response(
        self,
        *,
        body: dict[str, Any],
        timeout: Optional[float],
        session_id: Optional[str],
        extra_headers: dict[str, str],
    ) -> AssistantMessage:
        """Send the request; after a 401/403, refresh the token once and resend, then ask for a new login."""
        access_token = await self._access_token()
        transport = self._get_transport(timeout=timeout)
        try:
            return await transport.create_response(
                body=body,
                access_token=access_token,
                model_name=str(body.get("model") or ""),
                session_id=session_id,
                extra_headers=extra_headers,
                reply_origin=self._reply_origin(body),
            )
        except OpenAIAccountResponsesError as exc:
            if exc.status_code not in _AUTH_RETRY_STATUS_CODES:
                raise
            refreshed_token = await self._access_token(force_refresh=True)
            try:
                return await transport.create_response(
                    body=body,
                    access_token=refreshed_token,
                    model_name=str(body.get("model") or ""),
                    session_id=session_id,
                    extra_headers=extra_headers,
                    reply_origin=self._reply_origin(body),
                )
            except OpenAIAccountResponsesError as retry_exc:
                if retry_exc.status_code in _AUTH_RETRY_STATUS_CODES:
                    raise self._relogin_required_error(retry_exc) from retry_exc
                raise
        finally:
            await self._release_transport(transport)

    async def _stream_response(
        self,
        *,
        body: dict[str, Any],
        timeout: Optional[float],
        session_id: Optional[str],
        extra_headers: dict[str, str],
        stream_events: bool = False,
    ) -> AsyncIterator[AssistantMessageChunk]:
        """Stream the reply; after a 401/403, refresh the token once and resend, then ask for a new login."""
        access_token = await self._access_token()
        transport = self._get_transport(timeout=timeout)
        try:
            # closing_quietly: when the reader stops early, the HTTP response
            # is closed at once instead of waiting for garbage collection.
            async with closing_quietly(transport.stream_response(
                body=body,
                access_token=access_token,
                model_name=str(body.get("model") or ""),
                session_id=session_id,
                extra_headers=extra_headers,
                reply_origin=self._reply_origin(body),
                **self._stream_event_kwargs(stream_events),
            )) as chunks:
                async for chunk in chunks:
                    yield chunk
        except OpenAIAccountResponsesError as exc:
            if exc.status_code not in _AUTH_RETRY_STATUS_CODES:
                raise
            refreshed_token = await self._access_token(force_refresh=True)
            try:
                async with closing_quietly(transport.stream_response(
                    body=body,
                    access_token=refreshed_token,
                    model_name=str(body.get("model") or ""),
                    session_id=session_id,
                    extra_headers=extra_headers,
                    reply_origin=self._reply_origin(body),
                    **self._stream_event_kwargs(stream_events),
                )) as chunks:
                    async for chunk in chunks:
                        yield chunk
            except OpenAIAccountResponsesError as retry_exc:
                if retry_exc.status_code in _AUTH_RETRY_STATUS_CODES:
                    raise self._relogin_required_error(retry_exc) from retry_exc
                raise
        finally:
            await self._release_transport(transport)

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

    def _client_cache_key(self) -> Tuple:
        return self._client_key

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
        return self._make_responses_transport(timeout=timeout)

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

    @classmethod
    def _build_request_headers(
        cls,
        base_headers: Optional[Mapping[str, Any]],
        request_headers: Optional[Mapping[str, Any]],
    ) -> dict[str, str]:
        """Merge request-level headers onto the config-level ones (request wins), dropping none."""
        return merge_request_headers(base_headers, request_headers)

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
