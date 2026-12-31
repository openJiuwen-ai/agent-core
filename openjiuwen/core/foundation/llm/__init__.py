# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

# Core classes
from openjiuwen.core.foundation.llm.model import Model, init_model
from openjiuwen.core.foundation.llm.model_clients.base_model_client import BaseModelClient
from openjiuwen.core.foundation.llm.output_parsers.output_parser import BaseOutputParser
from openjiuwen.core.foundation.llm.reasoning import (
    ReasoningPlan,
    apply_reasoning_plan,
    build_anthropic_effort_plan,
    build_chat_effort_plan,
    get_provider_reasoning_rules,
    get_reasoning_capability,
    get_reasoning_capability_catalog,
)
from openjiuwen.core.foundation.llm.reasoning_profiles import ReasoningCapability
from openjiuwen.core.foundation.llm.routing import (
    CompiledModelSelection,
    ModelGroupModelCandidate,
    ModelSelection,
    ResolvedRoutingConfig,
    ResolvedModel,
    ResolvedModelGroup,
    ResolvedRoute,
    RoutingStrategyName,
    compile_model_selection,
    get_model_group_models,
)

# Configuration
from openjiuwen.core.foundation.llm.schema.config import (
    LLMApiMode,
    LLMAuthMode,
    LLMExtensionsConfig,
    IntelliRouterConfig,
    IntelliRouterDeploymentConfig,
    KVCacheExtensionConfig,
    ReasoningConfig,
    ModelRequestConfig,
    ModelClientConfig,
    ProviderType,
)
from openjiuwen.core.foundation.llm.schema.mode_info import BaseModelInfo, ModelConfig
# Messages
from openjiuwen.core.foundation.llm.schema.message import (
    OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER,
    OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
    OPENJIUWEN_MESSAGE_ORIGIN_METADATA,
    OPENJIUWEN_MESSAGE_PROVENANCE_METADATA,
    OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA,
    OPENJIUWEN_MESSAGE_SOURCE_KIND_TOOL_RESULT_IMAGES,
    BaseMessage,
    AssistantMessage,
    UserMessage,
    SystemMessage,
    ToolMessage,
    UsageMetadata
)
from openjiuwen.core.foundation.llm.schema.message_chunk import (
    AssistantMessageChunk,
)
from openjiuwen.core.foundation.llm.schema.stream_event import ModelStreamEvent, ModelStreamEventKind

from openjiuwen.core.foundation.llm.schema.reference_stream import (
    ReferenceStreamContract,
    ReferenceStreamEvent,
    ReferenceStreamTimeoutError,
    IncompleteReferenceStreamError,
)

# Tools
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall

# Built-in implementations
from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import AnthropicModelClient
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.output_parsers.json_output_parser import JsonOutputParser
from openjiuwen.core.foundation.llm.output_parsers.markdown_output_parser import MarkdownOutputParser
from openjiuwen.core.foundation.llm.output_parsers.pydantic_output_parser import PydanticOutputParser


# ============ Public API exports ============

# Core classes
_CORE_CLASSES = [
    "Model",
    "init_model",
    "BaseModelClient",
    "BaseOutputParser",
    "ReferenceStreamContract",
    "ReferenceStreamEvent",
    "ReferenceStreamTimeoutError",
    "IncompleteReferenceStreamError",
]

# Configuration classes
_CONFIG_CLASSES = [
    "ModelRequestConfig",
    "ModelClientConfig",
    "ProviderType",
    "LLMApiMode",
    "LLMAuthMode",
    "LLMExtensionsConfig",
    "IntelliRouterConfig",
    "IntelliRouterDeploymentConfig",
    "KVCacheExtensionConfig",
    "ReasoningConfig",
    "BaseModelInfo",
    "ModelConfig"
]

_REASONING_APIS = [
    "ReasoningCapability",
    "ReasoningPlan",
    "apply_reasoning_plan",
    "build_anthropic_effort_plan",
    "build_chat_effort_plan",
    "get_provider_reasoning_rules",
    "get_reasoning_capability",
    "get_reasoning_capability_catalog",
]

_ROUTING_APIS = [
    "CompiledModelSelection",
    "ModelGroupModelCandidate",
    "ModelSelection",
    "ResolvedModel",
    "ResolvedModelGroup",
    "ResolvedRoutingConfig",
    "ResolvedRoute",
    "RoutingStrategyName",
    "compile_model_selection",
    "get_model_group_models",
]

# Message classes
_MESSAGE_CLASSES = [
    "BaseMessage",
    "AssistantMessage",
    "UserMessage",
    "SystemMessage",
    "ToolMessage",
    "UsageMetadata",
]

_MESSAGE_METADATA_CONSTANTS = [
    "OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER",
    "OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL",
    "OPENJIUWEN_MESSAGE_ORIGIN_METADATA",
    "OPENJIUWEN_MESSAGE_PROVENANCE_METADATA",
    "OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA",
    "OPENJIUWEN_MESSAGE_SOURCE_KIND_TOOL_RESULT_IMAGES",
]

# Streaming message classes
_MESSAGE_CHUNK_CLASSES = [
    "AssistantMessageChunk",
    "ModelStreamEvent",
    "ModelStreamEventKind",
]

# Tool-related classes
_TOOL_CLASSES = [
    "ToolCall",
]

# Built-in ModelClient implementations
_PREBUILT_MODEL_CLIENTS = [
    "AnthropicModelClient",
    "OpenAIModelClient",
    "ResponsesModelClient",
]

# Built-in OutputParser implementations
_PREBUILT_OUTPUT_PARSERS = [
    "JsonOutputParser",
    "MarkdownOutputParser",
    "PydanticOutputParser",
]

# Combine all public APIs
__all__ = (
    _CORE_CLASSES
    + _CONFIG_CLASSES
    + _REASONING_APIS
    + _ROUTING_APIS
    + _MESSAGE_CLASSES
    + _MESSAGE_METADATA_CONSTANTS
    + _MESSAGE_CHUNK_CLASSES
    + _TOOL_CLASSES
    + _PREBUILT_MODEL_CLIENTS
    + _PREBUILT_OUTPUT_PARSERS
)
