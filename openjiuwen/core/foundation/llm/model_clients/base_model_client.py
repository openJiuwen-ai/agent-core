# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import json
import os
from abc import (
    ABC,
    abstractmethod,
)
from typing import (
    Any,
    AsyncIterator,
    Dict,
    List,
    Optional,
    Tuple,
    Union,
)

from openjiuwen.core.common.clients.client_registry import get_client_registry
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import (
    LogEventType,
    llm_logger,
)
from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.foundation.llm.headers_helper import build_base_headers
from openjiuwen.core.foundation.llm.output_parsers.output_parser import BaseOutputParser
from openjiuwen.core.foundation.llm.schema.config import (
    LLMAuthMode,
    ModelClientConfig,
    ModelRequestConfig,
)
from openjiuwen.core.foundation.llm.schema.generation_response import (
    AudioGenerationResponse,
    ImageGenerationResponse,
    VideoGenerationResponse,
)
from openjiuwen.core.foundation.llm.schema.message import (
    AssistantMessage,
    BaseMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.utils.control_tokens import strip_model_control_tokens
from openjiuwen.core.foundation.llm.utf8_sanitize import (
    sanitize_utf8_text,
    sanitize_utf8_tree,
)
from openjiuwen.core.foundation.tool import ToolInfo


class BaseModelClient(ABC):
    """LLM Model Client Abstract Base Class

    All Model Client implementations must inherit from this class and implement the abstract methods.
    """
    __client_name__: str = None
    __client_type__: str = "llm"

    def __init_subclass__(cls, **kwargs):
        """Initialize subclass and register it if it's a client class.

        This method is called whenever a class inherits from BaseClient.
        It automatically registers any class that defines __client_name__
        and __client_type__ attributes with the global client registry.

        Args:
            **kwargs: Additional keyword arguments passed to the subclass.
        """
        super().__init_subclass__(**kwargs)

        # Skip registration for BaseClient itself (though this method won't be called for BaseClient)
        # Check if client name and type are defined
        if hasattr(cls, '__client_name__') and hasattr(cls, '__client_type__'):
            # Automatically register with the global registry
            if cls.__client_name__ is not None:  # Ensure it's actually set
                get_client_registry().register_class(cls)

    def __init__(self, model_config: ModelRequestConfig, model_client_config: ModelClientConfig):
        """Initialize Model Client

        Args:
            model_config: Model parameter configuration (temperature, top_p, model_name, etc.)
            config: Client configuration (api_key, api_base, timeout, etc.)
        """
        self.model_config = model_config
        self.model_client_config = model_client_config
        self._validate_config()

    @staticmethod
    def _extract_cache_tokens(obj: Any) -> int:
        """Extract prompt cache hit tokens from provider usage metadata.

        Providers disagree on the field shape. Count only cache hits/read tokens;
        cache writes/creations and misses are intentionally ignored.
        """

        def _get_value(source: Any, key: str) -> Any:
            if source is None:
                return None
            if isinstance(source, dict):
                return source.get(key)
            return getattr(source, key, None)

        def _get_path(source: Any, path: tuple[str, ...]) -> Any:
            current = source
            for key in path:
                current = _get_value(current, key)
                if current is None:
                    return None
            return current

        def _to_int(value: Any) -> int:
            if value is None or isinstance(value, bool):
                return 0
            if not isinstance(value, (int, float, str)):
                return 0
            try:
                return max(int(float(value)), 0)
            except (TypeError, ValueError):
                return 0

        cache_token_paths = (
            ("prompt_tokens_details", "cached_tokens"),
            ("promptTokensDetails", "cachedTokens"),
            ("input_tokens_details", "cached_tokens"),
            ("input_token_details", "cached_tokens"),
            ("inputTokensDetails", "cachedTokens"),
            ("inputTokenDetails", "cachedTokens"),
            ("usageMetadata", "cachedContentTokenCount"),
        )
        for path in cache_token_paths:
            cache_tokens = _to_int(_get_path(obj, path))
            if cache_tokens:
                return cache_tokens

        cache_token_fields = (
            "prompt_cache_hit_tokens",
            "cache_read_input_tokens",
            "cachedContentTokenCount",
            "cached_content_token_count",
            "cache_tokens",
            "cached_tokens",
            "cache_hit_tokens",
            "cached_input_tokens",
            "cache_read_tokens",
            "prompt_cache_tokens",
            "prompt_cached_tokens",
        )
        for field in cache_token_fields:
            cache_tokens = _to_int(_get_value(obj, field))
            if cache_tokens:
                return cache_tokens
        return 0

    @staticmethod
    def _cache_usage_metadata(obj: Any) -> dict[str, Any]:
        """Normalize cache read/miss/write fields while preserving zero values.

        The legacy ``cache_tokens`` field is retained as a compatibility read
        value, but it is not authoritative because providers disagree on
        whether it represents cache hits or cache writes.
        """

        def _get_value(source: Any, key: str) -> Any:
            if source is None:
                return None
            if isinstance(source, dict):
                return source.get(key)
            return getattr(source, key, None)

        def _get_path(source: Any, path: tuple[str, ...]) -> Any:
            current = source
            for key in path:
                current = _get_value(current, key)
                if current is None:
                    return None
            return current

        def _to_int(value: Any) -> int | None:
            if value is None or isinstance(value, bool):
                return None
            if isinstance(value, int):
                return value
            if isinstance(value, float):
                return int(value) if value.is_integer() else None
            if isinstance(value, str):
                text = value.strip()
                if text.startswith(("+", "-")):
                    digits = text[1:]
                else:
                    digits = text
                if digits.isdigit():
                    return int(text)
            return None

        def _first(paths: tuple[tuple[str, ...], ...]) -> int | None:
            for path in paths:
                value = _to_int(_get_path(obj, path))
                if value is not None:
                    return value
            return None

        read_tokens = _first(
            (
                ("prompt_tokens_details", "cached_tokens"),
                ("promptTokensDetails", "cachedTokens"),
                ("input_tokens_details", "cached_tokens"),
                ("input_token_details", "cached_tokens"),
                ("inputTokensDetails", "cachedTokens"),
                ("inputTokenDetails", "cachedTokens"),
                ("usageMetadata", "cachedContentTokenCount"),
                ("usage_metadata", "cached_content_token_count"),
                ("prompt_cache_hit_tokens",),
                ("cache_read_input_tokens",),
                ("cachedContentTokenCount",),
                ("cached_content_token_count",),
                ("cache_read_tokens",),
                ("cached_tokens",),
                ("cache_hit_tokens",),
                ("cached_input_tokens",),
                ("prompt_cache_tokens",),
                ("prompt_cached_tokens",),
            )
        )
        legacy_read_tokens = _first((("cache_tokens",),))
        legacy_read = read_tokens is None and legacy_read_tokens is not None
        if read_tokens is None:
            read_tokens = legacy_read_tokens
        miss_tokens = _first(
            (
                ("prompt_cache_miss_tokens",),
                ("cache_miss_tokens",),
                ("cache_miss_input_tokens",),
                ("uncached_tokens",),
            )
        )
        write_tokens = _first(
            (
                ("cache_write_tokens",),
                ("cache_creation_input_tokens",),
                ("cache_creation_tokens",),
            )
        )
        has_cache_usage = any(value is not None for value in (read_tokens, miss_tokens, write_tokens))
        return {
            "cache_read_tokens": read_tokens,
            "cache_miss_tokens": miss_tokens,
            "cache_write_tokens": write_tokens,
            "cache_status": "observed" if has_cache_usage else None,
            "cache_source": "provider_usage" if has_cache_usage else None,
            # ``cache_tokens`` is retained as a compatibility read value, but
            # providers disagree on whether it means cache hits or writes.
            "cache_authoritative": has_cache_usage and not legacy_read,
        }

    @staticmethod
    def _extract_cache_creation_tokens(obj: Any) -> int | None:
        """Extract cache-write tokens only when the provider exposes them."""

        def _get_value(source: Any, key: str) -> Any:
            if source is None:
                return None
            if isinstance(source, dict):
                return source.get(key)
            return getattr(source, key, None)

        def _get_path(source: Any, path: tuple[str, ...]) -> Any:
            current = source
            for key in path:
                current = _get_value(current, key)
                if current is None:
                    return None
            return current

        paths = (
            ("input_tokens_details", "cache_creation_tokens"),
            ("input_token_details", "cache_creation_tokens"),
            ("prompt_tokens_details", "cache_creation_tokens"),
        )
        fields = (
            "cache_creation_input_tokens",
            "cache_write_input_tokens",
            "cache_creation_tokens",
            "cache_write_tokens",
        )
        values = (_get_path(obj, path) for path in paths)
        for value in (*values, *(_get_value(obj, field) for field in fields)):
            if value is None or isinstance(value, bool):
                continue
            try:
                return max(int(float(value)), 0)
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _extract_reasoning_tokens(obj: Any) -> int:
        """Extract reasoning/thinking token count from provider usage metadata.

        Providers disagree on the field shape. OpenAI-compatible providers
        nest it under ``completion_tokens_details.reasoning_tokens``; some
        surface it as a top-level field. Mirrors ``_extract_cache_tokens``
        so callers can pass the raw usage object from either a streaming
        chunk or a non-streaming response.
        """

        def _get_value(source: Any, key: str) -> Any:
            if source is None:
                return None
            if isinstance(source, dict):
                return source.get(key)
            return getattr(source, key, None)

        def _get_path(source: Any, path: tuple[str, ...]) -> Any:
            current = source
            for key in path:
                current = _get_value(current, key)
                if current is None:
                    return None
            return current

        def _to_int(value: Any) -> int:
            if value is None or isinstance(value, bool):
                return 0
            if not isinstance(value, (int, float, str)):
                return 0
            try:
                return max(int(float(value)), 0)
            except (TypeError, ValueError):
                return 0

        reasoning_token_paths = (
            ("completion_tokens_details", "reasoning_tokens"),
            ("completionTokensDetails", "reasoningTokens"),
            ("usage", "completion_tokens_details", "reasoning_tokens"),
            ("usageMetadata", "thoughtsTokenCount"),
        )
        for path in reasoning_token_paths:
            reasoning_tokens = _to_int(_get_path(obj, path))
            if reasoning_tokens:
                return reasoning_tokens

        reasoning_token_fields = (
            "reasoning_tokens",
            "reasoningTokens",
            "thinking_tokens",
            "thoughtsTokenCount",
        )
        for field in reasoning_token_fields:
            reasoning_tokens = _to_int(_get_value(obj, field))
            if reasoning_tokens:
                return reasoning_tokens
        return 0

    @staticmethod
    def _extract_cost_info(obj: Any) -> tuple:
        """Extract cost information from a response or chunk object.
        Supports three formats:
        1. ``cost`` as a simple numeric value (int/float)
        2. ``cost`` / ``usage_cost`` as an object with input/output/total cost attributes
        3. ``cost_details`` with upstream_inference_*_cost fields as fallback
        Returns:
            tuple: (input_cost, output_cost, total_cost)
        """
        input_cost = 0.
        output_cost = 0.
        total_cost = 0.
        cost_info = getattr(obj, 'cost', None) or getattr(obj, 'usage_cost', None)
        cost_details = getattr(obj, 'cost_details', None)
        if cost_info:
            if isinstance(cost_info, (int, float)):
                total_cost = float(cost_info)
            else:
                input_cost = float(getattr(cost_info, 'input_cost', 0) or
                                   getattr(cost_info, 'prompt_cost', 0) or 0)
                output_cost = float(getattr(cost_info, 'output_cost', 0) or
                                    getattr(cost_info, 'completion_cost', 0) or 0)
                total_cost = float(getattr(cost_info, 'total_cost', 0) or 0)
                if not total_cost:
                    total_cost = input_cost + output_cost
        if cost_details and not input_cost and not output_cost:
            if isinstance(cost_details, dict):
                input_cost = float(cost_details.get('upstream_inference_prompt_cost', 0) or 0)
                output_cost = float(cost_details.get('upstream_inference_completions_cost', 0) or 0)
                detail_total = float(cost_details.get('upstream_inference_cost', 0) or 0)
            else:
                input_cost = float(getattr(cost_details, 'upstream_inference_prompt_cost', 0) or 0)
                output_cost = float(getattr(cost_details, 'upstream_inference_completions_cost', 0) or 0)
                detail_total = float(getattr(cost_details, 'upstream_inference_cost', 0) or 0)
            if not total_cost:
                total_cost = detail_total or (input_cost + output_cost)
        return input_cost, output_cost, total_cost

    def _get_client_name(self) -> str:
        """Get client name for error messages (subclasses can override)

        Returns:
            Client name string
        """
        return self.__class__.__name__

    def _validate_config(self):
        """Validate configuration parameters (subclasses can optionally override)"""
        client_name = self._get_client_name()

        auth_mode = getattr(
            self.model_client_config,
            "auth_mode",
            LLMAuthMode.ApiKey.value,
        )
        if auth_mode in (LLMAuthMode.ApiKey, LLMAuthMode.ApiKey.value) and not self.model_client_config.api_key:
            raise build_error(StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                              error_msg=f"model client config api_key is required for {client_name}.")
        if not self.model_client_config.api_base:
            raise build_error(StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                              error_msg=f"model client config api_base is required for {client_name}.")

        if self.model_client_config.verify_ssl is not None and not isinstance(self.model_client_config.verify_ssl,
                                                                              bool):
            raise build_error(StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                              error_msg="model client config verify_ssl must be a boolean type.")

        # NOTE: ssl_cert is no longer mandatory when verify_ssl=True. With the
        # updated SslUtils.create_strict_ssl_context, omitting ssl_cert makes
        # the client fall back to the system default trust store (public CAs
        # like api.openai.com work out of the box); a user-provided ssl_cert is
        # loaded additively on top of the default store for self-signed endpoints.

    def _refresh_base_headers(self) -> dict[str, str]:
        """Rebuild config-level headers from the current ``custom_headers``.

        ``custom_headers`` may be updated after construction — hosts refresh a
        rotated Authorization snapshot on cached model instances (scheduled
        tasks / team runtimes reuse clients across days). Serving requests from
        the construction-time copy would keep sending stale credentials, so the
        cached headers are rebuilt per call from the live config. Reassigning
        ``_base_headers`` also keeps external readers (and hosts that patch it
        directly) consistent. Every client that merges request headers onto
        ``_base_headers`` must call this instead of reading the cached copy, so
        credential rotation behaves identically across providers.
        """
        self._base_headers = build_base_headers(
            custom_headers=self.model_client_config.custom_headers,
        )
        return self._base_headers

    @staticmethod
    def _convert_messages_to_dict(messages: Union[str, List[BaseMessage], List[dict]]) -> List[dict]:
        """Convert messages to specific API format

        Args:
            messages: String or list of BaseMessage

        Returns:
            List[dict]: Converted message list
        """
        """Convert to OpenAI format: [{"role": "user", "content": "..."}]

           Args:
               messages: 
                    String or list of BaseMessage

               Returns:
                    Message list in OpenAI API format
        """
        # If it's a string, convert to user message
        if not messages:
            raise build_error(StatusCode.MODEL_INVOKE_PARAM_ERROR,
                              error_msg="The message sent to the llm cannot be empty.")
        if isinstance(messages, str):
            return [{"role": "user", "content": messages}]

        if all(isinstance(item, dict) for item in messages):
            # Some OpenAI-compatible chat APIs require ``reasoning_content`` on
            # assistant messages when replaying history (including turns without
            # ``tool_calls``).  Build a copied list to avoid mutating caller-owned
            # message dicts in place.
            normalized_messages: List[dict] = []
            for msg_dict in messages:
                msg_copy = dict(msg_dict)
                if msg_copy.get("role") == "assistant":
                    if msg_copy.get("reasoning_content") is None:
                        msg_copy["reasoning_content"] = ""
                    # History persisted before leaks were stripped at generation
                    # time may still carry end-of-turn tokens; never replay them.
                    for key in ("content", "reasoning_content"):
                        if key in msg_copy:
                            msg_copy[key] = strip_model_control_tokens(msg_copy[key])
                normalized_messages.append(msg_copy)
            return normalized_messages

        # Convert BaseMessage list
        result = []
        for msg in messages:
            msg_dict = {"role": msg.role, "content": msg.content}

            # Handle tool_calls for AssistantMessage
            if isinstance(msg, AssistantMessage) and msg.tool_calls:
                tool_calls_list = []
                for tc in msg.tool_calls:
                    arguments = tc.arguments
                    if not isinstance(arguments, str):
                        # Defensive normalization: providers strictly require a
                        # JSON string here. Log loudly so the mutating call site
                        # that produced a non-str value can be identified.
                        # default=str keeps this crash-proof even when the dict
                        # carries non-serializable side-channel objects (e.g.
                        # debate _DebateInvocationMeta not yet popped by the
                        # tool); the warning preserves visibility either way.
                        llm_logger.warning(
                            "[convert_messages] non-str tool arguments coerced: "
                            "tool=%r call_id=%r arg_type=%s",
                            tc.name,
                            tc.id,
                            type(arguments).__name__,
                        )
                        arguments = json.dumps(arguments, ensure_ascii=False, default=str)
                    tool_calls_list.append({
                        "id": tc.id,
                        "type": tc.type,
                        "function": {
                            "name": tc.name,
                            "arguments": arguments
                        }
                    })
                msg_dict["tool_calls"] = tool_calls_list

            # Emit ``reasoning_content`` for all assistant turns: use stored value
            # when set, otherwise empty string so downstream validators accept the
            # payload (some OpenAI-compatible APIs require it even without tool_calls).
            if isinstance(msg, AssistantMessage):
                rc = getattr(msg, "reasoning_content", None)
                msg_dict["reasoning_content"] = "" if rc is None else strip_model_control_tokens(rc)
                msg_dict["content"] = strip_model_control_tokens(msg_dict["content"])

            # Handle tool_call_id for ToolMessage
            if isinstance(msg, ToolMessage):
                msg_dict["tool_call_id"] = msg.tool_call_id

            result.append(msg_dict)

        return result

    @staticmethod
    def _convert_tools_to_dict(tools: Union[List[ToolInfo], List[dict], None]) -> Optional[List[dict]]:
        """Convert to OpenAI format: [{"type": "function", "function": {...}}]

        Args:
            tools: List of ToolInfo or None

        Returns:
            Tool list in OpenAI API format
        """
        if not tools:
            return None

        if all(isinstance(item, dict) for item in tools):
            return tools

        result = []
        for tool in tools:
            # Handle parameters (could be dict or BaseModel)
            if hasattr(tool.parameters, 'model_dump'):
                # If it's a Pydantic BaseModel
                parameters = tool.parameters.model_dump()
            else:
                # If it's already a dict
                parameters = tool.parameters

            tool_dict = {
                "type": tool.type,
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": parameters
                }
            }
            result.append(tool_dict)

        return result

    @staticmethod
    def _sanitize_utf8_text(value: str) -> Tuple[str, int]:
        """Replace UTF-16 surrogate code units so the text is UTF-8 encodable."""
        return sanitize_utf8_text(value)

    @classmethod
    def _sanitize_utf8_tree(cls, value: Any) -> Tuple[Any, int]:
        """Recursively sanitize string leaves in request payloads."""
        return sanitize_utf8_tree(value)

    def _build_request_params(
            self,
            *,
            messages: Union[str, List[BaseMessage], List[dict]],
            tools: Union[List[ToolInfo], List[dict], None],
            temperature: Optional[float],
            top_p: Optional[float],
            model: Optional[str],
            stop: Union[Optional[str], None],
            max_tokens: Optional[int],
            stream: bool,
            **kwargs
    ) -> Dict[str, Any]:
        """Build OpenAI-compatible chat completion request parameters.

        Note:
            Most OpenAI-compatible providers use the same request payload. Subclasses can call
            this method and then apply provider-specific adjustments (e.g. additional fields).
        """
        if model is None and self.model_config.model_name is None:
            raise build_error(
                StatusCode.MODEL_CONFIG_ERROR.code,
                StatusCode.MODEL_CONFIG_ERROR.errmsg.format(error_msg="The model cannot be None.")
            )

        # Convert message format
        messages_dict = self._convert_messages_to_dict(messages)

        # Build basic parameters
        params: Dict[str, Any] = {
            "model": model if model else self.model_config.model_name,
            "messages": messages_dict,
            "stream": stream,
        }

        # Add temperature: prioritize parameter, otherwise use model_config, only add when not None
        final_temperature = temperature if temperature is not None else self.model_config.temperature
        if final_temperature is not None:
            params["temperature"] = final_temperature

        # Add top_p: prioritize parameter, otherwise use model_config, only add when not None
        final_top_p = top_p if top_p is not None else self.model_config.top_p
        if final_top_p is not None:
            params["top_p"] = final_top_p

        # Add max_tokens: prioritize parameter, otherwise use model_config, only add when not None
        final_max_tokens = max_tokens if max_tokens is not None else self.model_config.max_tokens
        # Tuning-only override: lets a small cap reproduce finish_reason=="length"
        # truncation for debugging / validating tool-call sanitisation.
        _tuning_max_tokens = os.getenv("OPENJIUWEN_LLM_MAX_OUTPUT_TOKENS")
        if _tuning_max_tokens:
            try:
                final_max_tokens = int(_tuning_max_tokens)
            except (TypeError, ValueError):
                pass
        if final_max_tokens is not None:
            params["max_tokens"] = final_max_tokens

        # Add stop: prioritize parameter, otherwise use model_config, only add when not None
        final_stop = stop if stop is not None else self.model_config.stop
        if final_stop is not None:
            params["stop"] = final_stop

        # Add tools
        tools_dict = self._convert_tools_to_dict(tools)
        if tools_dict:
            params["tools"] = tools_dict
            params["tool_choice"] = "auto"

        # Add other parameters (filter out internal parameters)
        # parser and output_parser are for internal use and should not be passed to model API
        internal_params = {
            "parser",
            "output_parser",
            "request_purpose",
            "context_operation_id",
            "context_compression_processor",
            "_dynamic_tool_names",
        }

        # Get all fields from model_config (including extra fields)
        extra_params = self.model_config.model_dump(
            exclude={"model_name", "model", "temperature", "top_p", "max_tokens", "stop"},
            exclude_none=True
        )
        params.update(extra_params)

        # Then add kwargs parameters (will override model_config params with same key)
        filtered_kwargs = {k: v for k, v in kwargs.items() if k not in internal_params}
        params.update(filtered_kwargs)

        # Drop unpaired UTF-16 surrogates before OpenAI SDK JSON encode.
        # Covers messages/tools/stop/extra string leaves for all OpenAI-compatible clients.
        params, surrogate_hits = self._sanitize_utf8_tree(params)
        messages_dict = params.get("messages", messages_dict)
        tools_dict = params.get("tools", tools_dict)
        if surrogate_hits:
            llm_logger.warning(
                "Stripped UTF-16 surrogate code units from LLM request params "
                "before UTF-8 encode (count=%s).",
                surrogate_hits,
                event_type=LogEventType.LLM_CALL_START,
                model_name=model if model else self.model_config.model_name,
                model_provider=self.model_client_config.client_provider,
            )

        # Logging
        client_name = self._get_client_name()
        if UserConfig.is_sensitive():
            llm_logger.info(
                "Before request chat model, LLM request params ready.",
                event_type=LogEventType.LLM_CALL_START,
                model_name=model if model else self.model_config.model_name,
                model_provider=self.model_client_config.client_provider,
                temperature=final_temperature,
                top_p=final_top_p,
                max_tokens=final_max_tokens,
                is_stream=stream,
                stop=final_stop,
                metadata={"client_name": client_name},
                extra_params=extra_params
            )
        else:
            llm_logger.info(
                "Before request chat model, LLM request params ready.",
                event_type=LogEventType.LLM_CALL_START,
                model_name=model if model else self.model_config.model_name,
                model_provider=self.model_client_config.client_provider,
                messages=messages_dict,
                tools=tools_dict,
                temperature=final_temperature,
                top_p=final_top_p,
                max_tokens=final_max_tokens,
                is_stream=stream,
                metadata={"client_name": client_name},
                extra_params=extra_params
            )

        return params

    @abstractmethod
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
            **kwargs
    ) -> AssistantMessage:
        """Asynchronously invoke LLM

        Args:
            :param output_parser:
            :param model:
            :param stop:
            :param temperature:
            :param tools:
            :param messages:
            :param top_p:
            :param max_tokens:
            :param timeout:
            **kwargs: Additional parameters

        Returns:
            AssistantMessage: Model response
        """
        pass

    @abstractmethod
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
            **kwargs
    ) -> AsyncIterator[AssistantMessageChunk]:
        """Asynchronously stream invoke LLM

        Args:
            :param output_parser:
            :param model:
            :param stop:
            :param temperature:
            :param tools:
            :param messages:
            :param top_p:
            :param max_tokens:
            :param timeout:
            **kwargs: Additional parameters

        Yields:
            AssistantMessageChunk: Streaming response chunk
        """
        pass

    @abstractmethod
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
            **kwargs
    ) -> ImageGenerationResponse:
        """Generate image from text prompt (text-to-image or text+image-to-image)

        Args:
            prompt: Text description of the image to generate or edit
            image_url: Optional base image URL for image-to-image generation (editing/variations)
            model: Model to use for generation
            size: Size of the generated image (e.g., "1024x1024", "512x512")
            quality: Quality of the generated image ("standard" or "hd")
            n: Number of images to generate
            timeout: Request timeout in seconds
            **kwargs: Additional parameters

        Returns:
            ImageGenerationResponse: Generated image response
        """
        pass

    @abstractmethod
    async def generate_speech(
            self,
            messages: List[UserMessage],
            *,
            model: Optional[str] = None,
            voice: Optional[str] = "Cherry",
            language_type: Optional[str] = "Auto",
            **kwargs
    ) -> AudioGenerationResponse:
        """Generate speech audio from text

        Args:
            prompt: Text to convert to speech
            model: Model to use for generation
            voice: Voice to use (e.g., "alloy", "echo", "fable", "onyx", "nova", "shimmer")
            speed: Speed of the generated audio (0.25 to 4.0)
            response_format: Audio format ("mp3", "opus", "aac", "flac")
            timeout: Request timeout in seconds
            **kwargs: Additional parameters

        Returns:
            AudioGenerationResponse: Generated audio response
        """
        pass

    @abstractmethod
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
            **kwargs
    ) -> VideoGenerationResponse:
        """Generate video from text prompt (text-to-video or image-to-video)

        Args:
            messages: List of UserMessage containing text description of the video to generate
            img_url: Optional URL/path of the first frame image for image-to-video generation.
                     Supports: public URL, local file path (file:// prefix), or base64 encoded image
            audio_url: Optional URL of audio to add to the video
            model: Model to use for generation
            size: Video size (e.g., "1280*720"). Use '*' as separator.
            resolution: Video resolution (e.g., "720P", "1080P")
            duration: Duration of the video in seconds (default: 5)
            prompt_extend: Whether to automatically extend/enhance the prompt (default: True)
            watermark: Whether to add watermark to generated video (default: False)
            negative_prompt: Negative prompt to guide what not to generate
            seed: Random seed for reproducible generation
            **kwargs: Additional parameters

        Returns:
            VideoGenerationResponse: Generated video response
        """
        pass
