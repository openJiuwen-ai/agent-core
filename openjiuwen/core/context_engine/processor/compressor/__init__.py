# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

from openjiuwen.core.context_engine.processor.compressor.base import (
    PrefixCompactProcessor,
    PrefixCompactProcessorConfig,
    PrefixCompactSpan,
)
from openjiuwen.core.context_engine.processor.compressor.current_round_compressor import (
    CurrentRoundCompressor,
    CurrentRoundCompressorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.dialogue_compressor import (
    DialogueCompressor,
    DialogueCompressorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.full_compact_processor import (
    FullCompactProcessor,
    FullCompactProcessorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.micro_compact_processor import (
    MicroCompactProcessor,
    MicroCompactProcessorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.round_level_compressor import (
    RoundLevelCompressor,
    RoundLevelCompressorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.session_memory_compressor import (
    SessionMemoryCompressor,
    SessionMemoryCompressorConfig,
)

_SESSION_MEMORY_AGENT_EXPORTS = frozenset(
    {
        "SessionMemoryAbilityManager",
        "SessionMemoryAgent",
        "SessionMemoryAgentConfig",
    }
)


def __getattr__(name: str):
    if name in _SESSION_MEMORY_AGENT_EXPORTS:
        from openjiuwen.core.context_engine.processor.compressor import session_memory_agent

        return getattr(session_memory_agent, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "CurrentRoundCompressor",
    "CurrentRoundCompressorConfig",
    "DialogueCompressor",
    "DialogueCompressorConfig",
    "FullCompactProcessor",
    "FullCompactProcessorConfig",
    "MicroCompactProcessor",
    "MicroCompactProcessorConfig",
    "PrefixCompactProcessor",
    "PrefixCompactProcessorConfig",
    "PrefixCompactSpan",
    "RoundLevelCompressor",
    "RoundLevelCompressorConfig",
    "SessionMemoryAbilityManager",
    "SessionMemoryAgent",
    "SessionMemoryAgentConfig",
    "SessionMemoryCompressor",
    "SessionMemoryCompressorConfig",
]
