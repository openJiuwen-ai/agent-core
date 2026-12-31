# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Backward-compatibility facade for promoted context processors.

The refactored processors are now registered by default under their canonical
``openjiuwen.core.context_engine.processor.{compressor,offloader}`` modules.
This module remains as a thin re-export and no-op ``activate``/``deactivate``
shim for external callers that still import ``processor.forked``.
"""

from openjiuwen.core.context_engine.processor.compressor.current_round_compressor import (
    CurrentRoundCompressor,
    CurrentRoundCompressorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.dialogue_compressor import (
    DialogueCompressor,
    DialogueCompressorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.round_level_compressor import (
    RoundLevelCompressor,
    RoundLevelCompressorConfig,
)
from openjiuwen.core.context_engine.processor.compressor.session_memory_compressor import (
    SessionMemoryCompressor,
    SessionMemoryCompressorConfig,
)
from openjiuwen.core.context_engine.processor.offloader.message_summary_offloader import (
    MessageSummaryOffloader,
    MessageSummaryOffloaderConfig,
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
    "MessageSummaryOffloader",
    "MessageSummaryOffloaderConfig",
    "RoundLevelCompressor",
    "RoundLevelCompressorConfig",
    "SessionMemoryAbilityManager",
    "SessionMemoryAgent",
    "SessionMemoryAgentConfig",
    "SessionMemoryCompressor",
    "SessionMemoryCompressorConfig",
    "activate",
    "deactivate",
]


def activate() -> None:
    """No-op: promoted processors are registered by default."""


def deactivate() -> None:
    """No-op: promoted processors are the sole official implementations."""
