# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.llm.reasoning import provider_key
from openjiuwen.core.foundation.llm.schema.config import (
    LLMApiMode,
    LLMAuthMode,
    ModelClientConfig,
    ProviderType,
)
from openjiuwen.core.foundation.llm.utils.openai_urls import is_openai_api_host


class ImageLimits(BaseModel):
    """What one kind of endpoint takes in a tool image; None means no limit.

    Images over a limit are shrunk, or converted to PNG when their format isn't in ``formats``
    (see ``image_fit``). The limits are the providers' documented ones, except the OpenAI rows'
    ``max_side`` of 1750, which is for reading: OpenAI documents no side limit, but gpt-5.6-luna
    misread a code in a 7000x2400 tool image, and of 1536, 1750 and 2048, read a log line from a
    6000x2400 terminal screenshot only at 1750 (3 tries each; a code, a chart label and a tall
    receipt were read at all three).
    """

    model_config = ConfigDict(frozen=True)

    max_bytes: int | None = None
    max_data_url_chars: int | None = None
    max_side: int | None = None
    min_side: int | None = None
    max_aspect_ratio: float | None = None
    formats: tuple[str, ...] = ("image/png", "image/jpeg")


class ResponsesEndpointRules(BaseModel):
    """One row of the Responses rules table: what one kind of Responses endpoint accepts.

    Each endpoint profile carries its row, and :func:`resolve_responses_rules` picks the row
    for a model config. A field arrives with the feature that reads it; the ``default`` row
    keeps today's requests.

    Attributes:
        reasoning_replay: How an earlier reply's reasoning goes back (design 5.4):

            - ``"sealed"``: the saved reasoning item, whole, when it holds a sealed copy
              (``encrypted_content`` or ``signature``) and came from the same provider, host
              and model. Otherwise its readable text goes as a short assistant message
              marked as earlier reasoning.
            - ``"sealed_or_own_text"``: the same, but the model that wrote readable reasoning
              with no sealed copy gets it back as a reasoning item holding the text.
            - ``"sealed_or_text"``: the same, but the fallback is always a reasoning item
              holding only the readable text.
            - ``"text"``: always a reasoning item holding only the readable text; never a
              sealed copy.
            - ``"none"``: nothing (today's request).
        request_reasoning_items: A reasoning request asks for a readable summary and the
            sealed copy (``reasoning.summary``, ``include``), so later turns can send them back.
        all_turns_models: Model name prefixes that document ``reasoning.context``; a reasoning
            request to one of them sends ``"all_turns"``, so earlier turns' reasoning is used.
        reasoning_item_ids: A reasoning item rebuilt from readable text carries an ``id``: the
            saved one when it goes back to the model that wrote it, else a fresh ``rs_`` id.
            Servers that read ``input`` with OpenAI's types (vLLM, SGLang) require one.
        model_variants: A model name may end in a variant (OpenRouter's ``:free``, ``:nitro``, ...),
            which is left out when the model that answered is compared with the one requested.
        tool_result_images: A tool's images go inside its ``function_call_output``, rather than in a
            user message after it.
        image_limits: The limits tool images are fitted to; None sends them as they are.
    """

    model_config = ConfigDict(frozen=True)

    name: str = "default"
    reasoning_replay: Literal["sealed", "sealed_or_own_text", "sealed_or_text", "text", "none"] = "none"
    request_reasoning_items: bool = False
    all_turns_models: tuple[str, ...] = ()
    reasoning_item_ids: bool = False
    model_variants: bool = False
    tool_result_images: bool = False
    image_limits: ImageLimits | None = None


# Image limits per endpoint, from the providers' docs; a row that covers several hosts takes the strictest.
_OPENAI_IMAGE_LIMITS = ImageLimits(max_data_url_chars=20_971_520, max_side=1750)  # max_side: see ImageLimits
_OPENROUTER_IMAGE_LIMITS = ImageLimits(max_bytes=5_000_000, max_side=6000, min_side=11, max_aspect_ratio=200)
_DEEPSEEK_IMAGE_LIMITS = ImageLimits(max_data_url_chars=32 * 1_048_576, max_side=8192)
_MOONSHOT_IMAGE_LIMITS = ImageLimits(max_side=4096)
_ZHIPU_IMAGE_LIMITS = ImageLimits(max_bytes=5_000_000, max_side=6000)
_DASHSCOPE_IMAGE_LIMITS = ImageLimits(
    max_data_url_chars=50 * 1_048_576, max_side=7680, min_side=11, max_aspect_ratio=200
)
_MINIMAX_IMAGE_LIMITS = ImageLimits(max_bytes=10_000_000, max_aspect_ratio=200)


DEFAULT_RESPONSES_RULES = ResponsesEndpointRules()
# The ChatGPT-login backend has no endpoint profile of its own.
CHATGPT_RESPONSES_RULES = ResponsesEndpointRules(
    name="chatgpt",
    reasoning_replay="sealed",
    request_reasoning_items=True,
    tool_result_images=True,
    image_limits=_OPENAI_IMAGE_LIMITS,
)


class EndpointProfile(BaseModel):
    """Structured rules for an OpenAI-compatible endpoint profile."""

    name: str
    protocol: str = ProviderType.OpenAI.value
    api_mode: str = LLMApiMode.ChatCompletions.value
    default_api_base: str | None = None
    message_transforms: list[str] = Field(default_factory=list)
    request_transforms: list[str] = Field(default_factory=list)
    response_transforms: list[str] = Field(default_factory=list)
    stream_transforms: list[str] = Field(default_factory=list)
    extensions: dict[str, Any] = Field(default_factory=dict)
    responses_rules: ResponsesEndpointRules = DEFAULT_RESPONSES_RULES


def model_requires_reasoning_content(model: Any) -> bool:
    return "deepseek" in str(model or "").strip().lower()


def _deepseek_reasoning_content(messages: list[dict]) -> list[dict]:
    for message in messages:
        if message.get("role") == "assistant":
            message.setdefault("reasoning_content", "")
    return messages


MESSAGE_TRANSFORMS: dict[str, Callable[[list[dict]], list[dict]]] = {
    "deepseek_reasoning_content": _deepseek_reasoning_content,
}


ENDPOINT_PROFILES: dict[str, EndpointProfile] = {
    "openai": EndpointProfile(
        name="openai",
        responses_rules=ResponsesEndpointRules(
            name="openai",
            reasoning_replay="sealed",
            request_reasoning_items=True,
            # GPT-5.6 models default to "all_turns"; GPT-6.1 Sol supports it too.
            all_turns_models=("gpt-5.6", "gpt-6.1-sol"),
            tool_result_images=True,
            image_limits=_OPENAI_IMAGE_LIMITS,
        ),
    ),
    "openai_compatible": EndpointProfile(name="openai_compatible"),
    "deepseek": EndpointProfile(
        name="deepseek",
        responses_rules=ResponsesEndpointRules(
            name="deepseek", reasoning_replay="text", tool_result_images=True, image_limits=_DEEPSEEK_IMAGE_LIMITS
        ),
    ),
    "openrouter": EndpointProfile(
        name="openrouter",
        # OpenRouter takes earlier items back unchanged, so a model's own readable reasoning goes as an item.
        responses_rules=ResponsesEndpointRules(
            name="openrouter",
            reasoning_replay="sealed_or_own_text",
            request_reasoning_items=True,
            model_variants=True,
            tool_result_images=True,
            image_limits=_OPENROUTER_IMAGE_LIMITS,
        ),
    ),
    "siliconflow": EndpointProfile(name="siliconflow"),
    "dashscope": EndpointProfile(
        name="dashscope",
        responses_rules=ResponsesEndpointRules(
            name="dashscope",
            reasoning_replay="sealed_or_text",
            tool_result_images=True,
            image_limits=_DASHSCOPE_IMAGE_LIMITS,
        ),
    ),
    "moonshot": EndpointProfile(
        name="moonshot",
        responses_rules=ResponsesEndpointRules(
            name="moonshot", reasoning_replay="text", tool_result_images=True, image_limits=_MOONSHOT_IMAGE_LIMITS
        ),
    ),
    "minimax": EndpointProfile(
        name="minimax",
        responses_rules=ResponsesEndpointRules(
            name="minimax", tool_result_images=True, image_limits=_MINIMAX_IMAGE_LIMITS
        ),
    ),
    "modelarts": EndpointProfile(name="modelarts"),
    "qianfan": EndpointProfile(name="qianfan"),
    "volcengine": EndpointProfile(name="volcengine"),
    # Zhipu documents a text-only function_call_output, so its tool images stay in a separate message.
    "zhipu": EndpointProfile(
        name="zhipu",
        responses_rules=ResponsesEndpointRules(name="zhipu", reasoning_replay="text", image_limits=_ZHIPU_IMAGE_LIMITS),
    ),
    "mimo": EndpointProfile(name="mimo"),
    # Self-hosted vLLM/SGLang-style OpenAI-compatible gateways. These honor
    # enable_thinking / chat_template_kwargs instead of the official vendor
    # thinking controls, regardless of which model family they serve.
    "vllm": EndpointProfile(
        name="vllm",
        responses_rules=ResponsesEndpointRules(name="vllm", reasoning_replay="text", reasoning_item_ids=True),
    ),
    "ollama": EndpointProfile(
        name="ollama",
        default_api_base="http://localhost:11434/v1",
    ),
    "lmstudio": EndpointProfile(
        name="lmstudio",
        default_api_base="http://localhost:1234/v1",
    ),
    "sglang": EndpointProfile(
        name="sglang",
        responses_rules=ResponsesEndpointRules(
            name="sglang", reasoning_replay="sealed_or_text", reasoning_item_ids=True
        ),
    ),
}


LEGACY_PROVIDER_ALIASES: dict[str, dict[str, Any]] = {
    ProviderType.DeepSeek.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "deepseek",
    },
    ProviderType.OpenRouter.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "openrouter",
    },
    ProviderType.SiliconFlow.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "siliconflow",
    },
    ProviderType.DashScope.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "dashscope",
    },
    ProviderType.Moonshot.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "moonshot",
    },
    ProviderType.MiniMax.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "minimax",
    },
    ProviderType.ModelArts.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "modelarts",
    },
    ProviderType.VolcEngine.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "volcengine",
    },
    ProviderType.Qianfan.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "qianfan",
    },
    ProviderType.Zhipu.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "zhipu",
    },
    ProviderType.MiMo.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "mimo",
    },
    ProviderType.InferenceAffinity.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "openai_compatible",
        # InferenceAffinity is the non-affinity (plain inference) flavor of the
        # affinity provider family: no KV-cache affinity. "none" is the schema's
        # way to express that; the schema's Literal only allows "none"/"affinity".
        "extensions": {
            "kv_cache": {"mode": "none"},
        },
    },
    ProviderType.AscendAffinity.value: {
        "client_provider": ProviderType.OpenAI.value,
        "endpoint_profile": "openai_compatible",
        "auth_mode": LLMAuthMode.CustomHeaders.value,
        "extensions": {
            "kv_cache": {"mode": "affinity"},
        },
    },
    ProviderType.OpenAIAccount.value: {
        "client_provider": ProviderType.OpenAI.value,
        "api_mode": LLMApiMode.Responses.value,
        "auth_mode": LLMAuthMode.OpenAIAccountOAuth.value,
    },
}
_ANTHROPIC_COMPATIBLE_PROVIDER_ALIASES = {
    ProviderType.DeepSeek.value,
    ProviderType.OpenRouter.value,
    ProviderType.DashScope.value,
    ProviderType.Moonshot.value,
    ProviderType.MiniMax.value,
    ProviderType.ModelArts.value,
    ProviderType.VolcEngine.value,
    ProviderType.Qianfan.value,
    ProviderType.Zhipu.value,
    ProviderType.MiMo.value,
}


def deep_merge_defaults(target: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """Merge default values without overriding explicit user-provided values."""
    merged = deepcopy(defaults)
    for key, value in target.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_defaults(value, merged[key])
        else:
            merged[key] = value
    return merged


def _alias_field_value(value: Any) -> Any:
    return value.value if hasattr(value, "value") else value


# After dump()+rebuild, ModelClientConfig defaults land in model_fields_set and
# look like user intent. For OpenAIAccount those printed defaults are never a
# real choice: keep applying oauth / responses unless the user set something else.
_IMPLICIT_OPENAI_ACCOUNT_DEFAULTS: dict[str, frozenset[Any]] = {
    "auth_mode": frozenset({LLMAuthMode.ApiKey, LLMAuthMode.ApiKey.value}),
    "api_mode": frozenset({None}),
}


def _is_implicit_openai_account_default(provider: str, key: str, current: Any) -> bool:
    if provider != ProviderType.OpenAIAccount.value:
        return False
    allowed = _IMPLICIT_OPENAI_ACCOUNT_DEFAULTS.get(key)
    if allowed is None:
        return False
    return current in allowed or _alias_field_value(current) in allowed


def normalize_model_client_config(config: ModelClientConfig) -> ModelClientConfig:
    """Return a normalized config carrying protocol/profile/auth/api-mode metadata."""
    provider = (
        config.client_provider.value if isinstance(config.client_provider, ProviderType) else config.client_provider
    )
    provider = str(provider or "").strip()
    alias = LEGACY_PROVIDER_ALIASES.get(provider)
    if not alias:
        return config
    alias = dict(alias)
    api_mode = config.api_mode.value if hasattr(config.api_mode, "value") else config.api_mode
    if api_mode == LLMApiMode.AnthropicMessages.value and provider in _ANTHROPIC_COMPATIBLE_PROVIDER_ALIASES:
        alias["client_provider"] = ProviderType.Anthropic.value

    data = config.model_dump()
    explicit_data = config.model_dump(exclude_unset=True)
    explicit_fields = config.model_fields_set
    data["legacy_client_provider"] = provider
    for key, value in alias.items():
        if key == "extensions":
            continue
        if (
            key == "client_provider"
            or key not in explicit_fields
            or _is_implicit_openai_account_default(provider, key, data.get(key))
        ):
            data[key] = value

    if alias.get("extensions"):
        normalized_extensions = deep_merge_defaults(
            alias["extensions"],
            data.get("extensions") or {},
        )
        explicit_extensions = explicit_data.get("extensions") or {}
        data["extensions"] = deep_merge_defaults(
            explicit_extensions,
            normalized_extensions,
        )
    return ModelClientConfig(**data)


def resolve_endpoint_profile(config: ModelClientConfig) -> EndpointProfile:
    profile_name = getattr(config, "endpoint_profile", None)
    if not profile_name:
        profile_name = "openai" if config.client_provider == ProviderType.OpenAI.value else "openai_compatible"
    try:
        return ENDPOINT_PROFILES[str(profile_name)]
    except KeyError as exc:
        raise build_error(
            StatusCode.MODEL_SERVICE_CONFIG_ERROR, error_msg=f"unknown endpoint_profile: {profile_name}"
        ) from exc


def resolve_responses_rules(config: ModelClientConfig) -> ResponsesEndpointRules:
    """The rules-table row for a Responses model config.

    The ChatGPT login gets the ``chatgpt`` row. Any other config gets the row of the endpoint
    profile its provider key names (see :func:`provider_key`), which also knows a provider by
    its host when ``endpoint_profile`` is unset. The ``openai`` row needs OpenAI's own API
    host, since a config with ``client_provider="OpenAI"`` may point at any compatible
    server. Anything else gets the ``default`` row.
    """
    key = provider_key(config)
    if _alias_field_value(config.auth_mode) == LLMAuthMode.OpenAIAccountOAuth.value or key == "openaiaccount":
        return CHATGPT_RESPONSES_RULES
    profile = ENDPOINT_PROFILES.get(key.replace("-", "_"))
    if profile is None or (profile.name == "openai" and not is_openai_api_host(config.api_base)):
        return DEFAULT_RESPONSES_RULES
    return profile.responses_rules


def responses_rules_for_origin(origin: Any) -> ResponsesEndpointRules:
    """The rules-table row of the endpoint a saved reply came from.

    ``origin`` is the one saved with the reply's items (see ``responses_items``). The row is
    picked as :func:`resolve_responses_rules` picks it for a config: ``openaiaccount`` is the
    ChatGPT login, the ``openai`` row needs OpenAI's own API host, and any other provider key
    gets its endpoint profile's row. Anything else gets the ``default`` row.
    """
    if not isinstance(origin, Mapping):
        return DEFAULT_RESPONSES_RULES
    key = str(origin.get("provider") or "").strip().lower()
    if key == ProviderType.OpenAIAccount.value.lower():
        return CHATGPT_RESPONSES_RULES
    profile = ENDPOINT_PROFILES.get(key.replace("-", "_"))
    if profile is None or (profile.name == "openai" and not is_openai_api_host(f"https://{origin.get('host')}")):
        return DEFAULT_RESPONSES_RULES
    return profile.responses_rules


def apply_message_transforms(config: ModelClientConfig, messages: list[dict]) -> list[dict]:
    profile = resolve_endpoint_profile(config)
    transformed = messages
    for name in profile.message_transforms:
        transform = MESSAGE_TRANSFORMS.get(name)
        if transform is None:
            raise build_error(StatusCode.MODEL_SERVICE_CONFIG_ERROR, error_msg=f"unknown message transform: {name}")
        transformed = transform(transformed)
    return transformed
