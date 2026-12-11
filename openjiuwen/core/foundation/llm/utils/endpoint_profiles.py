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
    LLMAuthMode,
    LLMApiMode,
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


class AttachmentLimits(BaseModel):
    """How large a file, audio or video may be on one kind of endpoint; None means no limit.

    Sizes are counted from the base64 data's length. A file over ``max_file_bytes`` (decoded) goes
    as its text, or a note when it has none. When the files one request sends natively are over
    ``max_request_file_bytes`` together, the newest are kept while they fit and the older ones go the
    same way. Audio or video whose data URL is over ``max_media_data_url_chars`` gets a note. The videos
    one request sends, earlier turns included, are kept to ``max_request_videos`` in number and to
    ``max_request_video_chars`` in data URL length, the newest first; older ones get a note. Files, audio
    and video given by a link or an ID go as they are; a video link counts as one video.
    """

    model_config = ConfigDict(frozen=True)

    max_file_bytes: int | None = None
    max_request_file_bytes: int | None = None
    max_media_data_url_chars: int | None = None
    max_request_videos: int | None = None
    max_request_video_chars: int | None = None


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
        announces_tools: A function tool added mid-task is announced with an ``additional_tools`` input
            item where it first appeared, so the top-level tool list and the cached start of the request
            stay the same. Only where the provider takes the item (documented by OpenAI and Kimi, used by
            OpenAI's Codex client on the ChatGPT login): DeepSeek drops unknown items silently, and vLLM
            moves the tools into the top-level list.
        tool_result_images: A tool's images go inside its ``function_call_output``, rather than in a
            user message after it.
        image_limits: The limits tool images are fitted to; None sends them as they are.
        attachment_limits: The sizes files, audio and video are checked against; None sends them as they are.
        images_need_data_url: Only base64 images are taken: a user-message image given by its URL
            becomes a note.
        tool_result_files: The file types a tool's files go natively as, ``input_file`` parts inside its
            ``function_call_output``; other types, and every row without them, go as their text or a note.
        tool_result_video: The video types a tool's videos go natively as, ``input_video`` parts inside
            its ``function_call_output``; other types, and every row without them, get a note.
        user_files: ``input_file`` parts are taken in user messages; elsewhere a file goes as its text.
        file_names: An ``input_file`` carries the file's name next to its data URL; False leaves the
            name out (GLM, whose ``input_file`` has no field for it).
        audio: Which models take audio in user messages: True for all, or model-name prefixes.
        video: Which models take video in user messages, in the same form.
        video_needs_link: Only video links are taken: a user-message video given as base64 becomes a note.
        audio_part: The audio part's shape: ``"nested"``, ``input_audio`` holding ``data`` and
            ``format``; ``"flat"``, ``format`` and a data URL on the part itself (Qwen); ``"url"``, only
            a data URL in ``audio_url`` or an uploaded file's ``file_id`` (OpenAI, which takes no links,
            and M4A, WebM, OGG and PCM besides WAV and MP3).
    """

    model_config = ConfigDict(frozen=True)

    name: str = "default"
    reasoning_replay: Literal["sealed", "sealed_or_own_text", "sealed_or_text", "text", "none"] = "none"
    request_reasoning_items: bool = False
    all_turns_models: tuple[str, ...] = ()
    reasoning_item_ids: bool = False
    model_variants: bool = False
    announces_tools: bool = False
    tool_result_images: bool = False
    image_limits: ImageLimits | None = None
    attachment_limits: AttachmentLimits | None = None
    images_need_data_url: bool = False
    tool_result_files: tuple[str, ...] = ()
    tool_result_video: tuple[str, ...] = ()
    user_files: bool = False
    file_names: bool = True
    audio: bool | tuple[str, ...] = False
    video: bool | tuple[str, ...] = False
    video_needs_link: bool = False
    audio_part: Literal["nested", "flat", "url"] = "nested"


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
# File, audio and video limits, from these pages (read 14 Dec 2026). OpenRouter documents none.
# - OpenAI, also used for the ChatGPT login: "each file must be under 50 MB", and "The combined limit
#   across all files in the request is 50 MB.": https://developers.openai.com/api/docs/guides/file-inputs
# - OpenAI audio: an inline data URL of up to 50 MiB, "including its prefix and base64 encoding":
#   https://developers.openai.com/api/docs/guides/audio-understanding
# - GLM: its Responses page gives none; its Chat page gives 50M per file, used here as its image limits are:
#   https://docs.bigmodel.cn/api-reference/模型-api/对话补全
# - Qwen's omni models: base64 audio "must be smaller than 10 MB":
#   https://www.alibabacloud.com/help/en/model-studio/qwen-omni
# - MiniMax: "video file ≤ 50 MB" by link or base64, so a data URL up to the base64 length of 50 MB; "Up to
#   200 images and 20 videos across all `input` in one request, including previous turns"; and "request body ≤
#   128 MB", of which its videos' data URLs get three quarters, leaving room for the rest of the request:
#   https://platform.minimax.io/docs/api-reference/responses-create
_OPENAI_ATTACHMENT_LIMITS = AttachmentLimits(
    max_file_bytes=50_000_000, max_request_file_bytes=50_000_000, max_media_data_url_chars=50 * 1_048_576
)
_ZHIPU_ATTACHMENT_LIMITS = AttachmentLimits(max_file_bytes=50_000_000)
_DASHSCOPE_ATTACHMENT_LIMITS = AttachmentLimits(max_media_data_url_chars=10_000_000)
_MINIMAX_ATTACHMENT_LIMITS = AttachmentLimits(
    max_media_data_url_chars=50_000_000 * 4 // 3, max_request_videos=20, max_request_video_chars=96_000_000
)
# DashScope's Responses page takes audio and video in user messages "only for qwen3.8-omni-flash": audio by
# URL or base64, video by "The URL of the video" (read 14 Dec 2026):
# https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-responses
_QWEN_OMNI_MODELS = ("qwen3.8-omni-flash",)
# MiniMax's function_call_output takes the same parts as a message, input_video among them: "Video input (when
# `type` is `input_video`). Supported formats: MP4, AVI, MOV, MKV" (read 15 Dec 2026):
# https://platform.minimax.io/docs/api-reference/responses-create
_MINIMAX_VIDEO_TYPES = ("video/mp4", "video/x-msvideo", "video/avi", "video/quicktime", "video/x-matroska")
# OpenAI's file types for input_file, from its full list ("This list applies to the Responses API", read 15 Dec
# 2026): https://developers.openai.com/api/docs/guides/file-inputs. For files that aren't PDFs "the API extracts
# text only". Also used for the ChatGPT login.
_OPENAI_FILE_TYPES = (
    "application/pdf", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/vnd.ms-excel",
    "text/csv", "application/csv", "text/tsv", "text/x-iif", "application/x-iif",
    "application/vnd.google-apps.spreadsheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/msword", "application/rtf",
    "text/rtf", "application/vnd.oasis.opendocument.text", "application/vnd.apple.pages",
    "application/vnd.google-apps.document", "application/vnd.apple.iwork",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation", "application/vnd.ms-powerpoint",
    "application/vnd.apple.keynote", "application/vnd.google-apps.presentation", "application/javascript",
    "application/typescript", "text/xml", "text/x-shellscript", "text/x-rst", "text/x-makefile", "text/x-lisp",
    "text/x-asm", "text/vbscript", "text/css", "message/rfc822", "application/x-sql", "application/x-scala",
    "application/x-rust", "application/x-powershell", "text/x-diff", "text/x-patch", "application/x-patch",
    "text/plain", "text/markdown", "text/x-java", "text/x-script.python", "text/x-python", "text/x-c", "text/x-c++",
    "text/x-golang", "text/html", "text/x-php", "application/x-php", "application/x-httpd-php",
    "application/x-httpd-php-source", "text/x-ruby", "text/x-sh", "text/x-bash", "application/x-bash", "text/x-zsh",
    "text/x-tex", "text/x-csharp", "application/json", "text/x-typescript", "text/javascript", "text/x-go",
    "text/x-rust", "text/x-scala", "text/x-kotlin", "text/x-swift", "text/x-lua", "text/x-r", "text/x-R",
    "text/x-julia", "text/x-perl", "text/x-objectivec", "text/x-objectivec++", "text/x-erlang", "text/x-elixir",
    "text/x-haskell", "text/x-clojure", "text/x-groovy", "text/x-dart", "text/x-awk", "application/x-awk", "text/jsx",
    "text/tsx", "text/x-handlebars", "text/x-mustache", "text/x-ejs", "text/x-jinja2", "text/x-liquid", "text/x-erb",
    "text/x-twig", "text/x-pug", "text/x-jade", "text/x-tmpl", "text/x-cmake", "text/x-dockerfile", "text/x-gradle",
    "text/x-ini", "text/x-properties", "text/x-protobuf", "application/x-protobuf", "text/x-sql", "text/x-sass",
    "text/x-scss", "text/x-less", "text/x-hcl", "text/x-terraform", "application/x-terraform", "text/x-toml",
    "application/x-toml", "application/graphql", "application/x-graphql", "text/x-graphql", "application/x-ndjson",
    "application/json5", "application/x-json5", "text/x-yaml", "application/toml", "application/x-yaml",
    "application/yaml", "text/x-astro", "text/srt", "application/x-subrip", "text/x-subrip", "text/vtt", "text/x-vcard",
    "text/calendar",
)
# "Only GPT-6.3 Astra currently supports audio understanding in the Responses API" (same OpenAI page).
_OPENAI_AUDIO_MODELS = ("gpt-6.3-astra",)


DEFAULT_RESPONSES_RULES = ResponsesEndpointRules()
# The ChatGPT-login backend has no endpoint profile of its own. It follows OpenAI's documented rules, as
# for images and files: user audio for gpt-6.3-astra in the audio_url shape, which it took live on 14 Dec 2026.
CHATGPT_RESPONSES_RULES = ResponsesEndpointRules(
    name="chatgpt",
    announces_tools=True,
    reasoning_replay="sealed",
    request_reasoning_items=True,
    tool_result_images=True,
    image_limits=_OPENAI_IMAGE_LIMITS,
    attachment_limits=_OPENAI_ATTACHMENT_LIMITS,
    tool_result_files=_OPENAI_FILE_TYPES,
    user_files=True,
    audio=_OPENAI_AUDIO_MODELS,
    audio_part="url",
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
            announces_tools=True,
            tool_result_images=True,
            image_limits=_OPENAI_IMAGE_LIMITS,
            attachment_limits=_OPENAI_ATTACHMENT_LIMITS,
            tool_result_files=_OPENAI_FILE_TYPES,
            user_files=True,
            audio=_OPENAI_AUDIO_MODELS,
            audio_part="url",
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
            tool_result_files=("application/pdf",),  # the only type its guide lists for input_file
            user_files=True,
            audio=True,
            video=True,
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
            attachment_limits=_DASHSCOPE_ATTACHMENT_LIMITS,
            audio=_QWEN_OMNI_MODELS,
            video=_QWEN_OMNI_MODELS,
            video_needs_link=True,
            audio_part="flat",
        ),
    ),
    "moonshot": EndpointProfile(
        name="moonshot",
        responses_rules=ResponsesEndpointRules(
            name="moonshot",
            announces_tools=True,
            reasoning_replay="text",
            tool_result_images=True,
            image_limits=_MOONSHOT_IMAGE_LIMITS,
            images_need_data_url=True,
        ),
    ),
    "minimax": EndpointProfile(
        name="minimax",
        # MiniMax takes input_video in user messages, as a link or a data URL, and in tool results (same page).
        responses_rules=ResponsesEndpointRules(
            name="minimax",
            tool_result_images=True,
            tool_result_video=_MINIMAX_VIDEO_TYPES,
            image_limits=_MINIMAX_IMAGE_LIMITS,
            attachment_limits=_MINIMAX_ATTACHMENT_LIMITS,
            video=True,
        ),
    ),
    "modelarts": EndpointProfile(name="modelarts"),
    "qianfan": EndpointProfile(name="qianfan"),
    "volcengine": EndpointProfile(name="volcengine"),
    # Zhipu documents a text-only function_call_output, so its tool images stay in a separate message.
    # Its Responses page asks for "file base64" with no example; its Chat page for a data URL, which is
    # sent here, since input_file has no field for the type (not checked live).
    "zhipu": EndpointProfile(
        name="zhipu",
        responses_rules=ResponsesEndpointRules(
            name="zhipu",
            reasoning_replay="text",
            image_limits=_ZHIPU_IMAGE_LIMITS,
            user_files=True,
            file_names=False,
            attachment_limits=_ZHIPU_ATTACHMENT_LIMITS,
        ),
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
        "extensions": {
            "kv_cache": {"mode": "release"},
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
        config.client_provider.value
        if isinstance(config.client_provider, ProviderType)
        else config.client_provider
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
            StatusCode.MODEL_SERVICE_CONFIG_ERROR,
            error_msg=f"unknown endpoint_profile: {profile_name}"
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
            raise build_error(
                StatusCode.MODEL_SERVICE_CONFIG_ERROR,
                error_msg=f"unknown message transform: {name}"
            )
        transformed = transform(transformed)
    return transformed
