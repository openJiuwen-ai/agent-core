# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

from openjiuwen.core.context_engine.schema.config import (  # isort: skip
    CompressionRecallConfig,
    ContextEngineConfig,
)
from openjiuwen.core.context_engine.base import (  # isort: skip
    ContextStats,
    ContextWindow,
    ContextWindowChange,
    ModelContext,
)
from openjiuwen.core.context_engine.compaction import (
    CompactionCandidate,
    CompactionDecision,
    CompactionError,
    CompactionHook,
    CompactionNext,
    CompactionRequest,
    CompactionSkipped,
    CompactionTrigger,
)
from openjiuwen.core.context_engine.context.cancellation import (
    CancellationCause,
    clear_cancellation_cause,
    mark_cancellation_cause,
    resolve_cancellation_cause,
)
from openjiuwen.core.context_engine.context_engine import ContextEngine
from openjiuwen.core.context_engine.processor.base import ContextProcessor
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
from openjiuwen.core.context_engine.processor.offloader.message_offloader import (
    MessageOffloader,
    MessageOffloaderConfig,
)
from openjiuwen.core.context_engine.processor.offloader.message_summary_offloader import (
    MessageSummaryOffloader,
    MessageSummaryOffloaderConfig,
)
from openjiuwen.core.context_engine.processor.offloader.tool_result_budget_processor import (
    ToolResultBudgetProcessor,
    ToolResultBudgetProcessorConfig,
)
from openjiuwen.core.context_engine.processor.offloader.tool_result_window_processor import (
    ToolResultWindowProcessor,
    ToolResultWindowProcessorConfig,
)
from openjiuwen.core.context_engine.snapshot import (
    MAX_COMPACTION_RECORDS,
    MAX_OFFLOAD_INDEX_ENTRIES,
    SNAPSHOT_SCHEMA,
    ContextSnapshot,
    SnapshotCommitPolicy,
    SnapshotWatermark,
    can_commit_snapshot,
    message_digest,
    normalize_message,
    prefix_digest,
    slice_turn,
    summarized_turn_range,
    trim_compactions,
    trim_offload_index,
    turn_number_for_index,
    user_turn_starts,
    verify_snapshot,
)
from openjiuwen.core.context_engine.token.base import TokenCounter, TokenMeasurement
from openjiuwen.core.context_engine.token.native_tokenizer_counter import NativeTokenizerCounter
from openjiuwen.core.context_engine.token.string_length_counter import StringLengthCounter
from openjiuwen.core.context_engine.token.tiktoken_counter import TiktokenCounter
from openjiuwen.core.context_engine.token.tiktoken_model_counter import TiktokenModelCounter
from openjiuwen.core.context_engine.token.tokenizer_manager import TokenizerArtifactManager
from openjiuwen.core.context_engine.token.tokenizer_registry import TokenizerRegistry
from openjiuwen.core.context_engine.token.tokenizer_selector import TokenizerSelector
from openjiuwen.core.context_engine.token.tokenizer_spec import CompatibleTokenizerSpec, TokenizerSpec
from openjiuwen.core.context_engine.usage import (
    CacheAggregationKey,
    ContextCategory,
    ContextPartUsage,
    ContextUsageAnalyzer,
    ContextUsageMeasurement,
    ContextUsageSnapshot,
    ContextWindowTokenReport,
    ContextWindowUsage,
    RequestKVCacheUsage,
    SessionKVCacheAggregator,
    SessionKVCacheUsage,
    request_usage_from_metadata,
)

# context base classes
_CORE_CLASSES = [
    "CompressionRecallConfig",
    "ContextEngineConfig",
    "ContextWindow",
    "ContextWindowChange",
    "ModelContext",
    "ContextStats",
    "ContextEngine",
    "CancellationCause",
    "clear_cancellation_cause",
    "mark_cancellation_cause",
    "resolve_cancellation_cause",
]


_TOKEN_COUNTER = [
    "TokenCounter",
    "TokenMeasurement",
    "TiktokenCounter",
    "TiktokenModelCounter",
    "NativeTokenizerCounter",
    "StringLengthCounter",
    "TokenizerArtifactManager",
    "TokenizerRegistry",
    "TokenizerSelector",
    "CompatibleTokenizerSpec",
    "TokenizerSpec",
]


_PROCESSORS_CLASSES = [
    # base process class
    "ContextProcessor",
    "ToolResultBudgetProcessor",
    "ToolResultBudgetProcessorConfig",
    # tool result window
    "ToolResultWindowProcessor",
    "ToolResultWindowProcessorConfig",
    # message offloader
    "MessageOffloader",
    "MessageOffloaderConfig",
    # message summary offloader
    "MessageSummaryOffloader",
    "MessageSummaryOffloaderConfig",
    # micro compact
    "MicroCompactProcessor",
    "MicroCompactProcessorConfig",
    # dialogue compressor
    "DialogueCompressor",
    "DialogueCompressorConfig",
    # current round compressor
    "CurrentRoundCompressor",
    "CurrentRoundCompressorConfig",
    # round level compressor
    "RoundLevelCompressor",
    "RoundLevelCompressorConfig",
    # full compact processor
    "FullCompactProcessor",
    "FullCompactProcessorConfig",
]


_USAGE_CLASSES = [
    "CacheAggregationKey",
    "ContextCategory",
    "ContextPartUsage",
    "ContextUsageAnalyzer",
    "ContextUsageMeasurement",
    "ContextUsageSnapshot",
    "ContextWindowUsage",
    "ContextWindowTokenReport",
    "RequestKVCacheUsage",
    "SessionKVCacheAggregator",
    "SessionKVCacheUsage",
    "request_usage_from_metadata",
]


# Combine all public APIs
__all__ = [
    "CacheAggregationKey",
    "CancellationCause",
    "CompactionCandidate",
    "CompactionDecision",
    "CompactionError",
    "CompactionHook",
    "CompactionNext",
    "CompactionRequest",
    "CompactionSkipped",
    "CompactionTrigger",
    "CompatibleTokenizerSpec",
    "CompressionRecallConfig",
    "ContextCategory",
    "ContextEngine",
    "ContextEngineConfig",
    "ContextPartUsage",
    "ContextProcessor",
    "ContextSnapshot",
    "ContextStats",
    "ContextUsageAnalyzer",
    "ContextUsageMeasurement",
    "ContextUsageSnapshot",
    "ContextWindow",
    "ContextWindowChange",
    "ContextWindowTokenReport",
    "ContextWindowUsage",
    "CurrentRoundCompressor",
    "CurrentRoundCompressorConfig",
    "DialogueCompressor",
    "DialogueCompressorConfig",
    "FullCompactProcessor",
    "FullCompactProcessorConfig",
    "MAX_COMPACTION_RECORDS",
    "MAX_OFFLOAD_INDEX_ENTRIES",
    "MessageOffloader",
    "MessageOffloaderConfig",
    "MessageSummaryOffloader",
    "MessageSummaryOffloaderConfig",
    "MicroCompactProcessor",
    "MicroCompactProcessorConfig",
    "ModelContext",
    "NativeTokenizerCounter",
    "RequestKVCacheUsage",
    "RoundLevelCompressor",
    "RoundLevelCompressorConfig",
    "SNAPSHOT_SCHEMA",
    "SessionKVCacheAggregator",
    "SessionKVCacheUsage",
    "SnapshotCommitPolicy",
    "SnapshotWatermark",
    "StringLengthCounter",
    "TiktokenCounter",
    "TiktokenModelCounter",
    "TokenCounter",
    "TokenMeasurement",
    "TokenizerArtifactManager",
    "TokenizerRegistry",
    "TokenizerSelector",
    "TokenizerSpec",
    "ToolResultBudgetProcessor",
    "ToolResultBudgetProcessorConfig",
    "ToolResultWindowProcessor",
    "ToolResultWindowProcessorConfig",
    "can_commit_snapshot",
    "clear_cancellation_cause",
    "mark_cancellation_cause",
    "message_digest",
    "normalize_message",
    "prefix_digest",
    "request_usage_from_metadata",
    "resolve_cancellation_cause",
    "slice_turn",
    "summarized_turn_range",
    "trim_compactions",
    "trim_offload_index",
    "turn_number_for_index",
    "user_turn_starts",
    "verify_snapshot",
]
