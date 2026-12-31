import subprocess
import sys


def test_default_import_registers_official_promoted_processors():
    script = """
import sys
from openjiuwen.core.context_engine import (
    ContextEngine,
    CurrentRoundCompressor,
    DialogueCompressor,
    MessageSummaryOffloader,
    PrefixCompactProcessor,
    RoundLevelCompressor,
    SessionMemoryCompressor,
)
expected = {
    "MessageSummaryOffloader": (
        MessageSummaryOffloader,
        "openjiuwen.core.context_engine.processor.offloader.message_summary_offloader",
    ),
    "DialogueCompressor": (
        DialogueCompressor,
        "openjiuwen.core.context_engine.processor.compressor.dialogue_compressor",
    ),
    "CurrentRoundCompressor": (
        CurrentRoundCompressor,
        "openjiuwen.core.context_engine.processor.compressor.current_round_compressor",
    ),
    "RoundLevelCompressor": (
        RoundLevelCompressor,
        "openjiuwen.core.context_engine.processor.compressor.round_level_compressor",
    ),
    "SessionMemoryCompressor": (
        SessionMemoryCompressor,
        "openjiuwen.core.context_engine.processor.compressor.session_memory_compressor",
    ),
}
for key, (processor, expected_module) in expected.items():
    assert ContextEngine._PROCESSOR_MAP[key] is processor
    assert processor.__module__ == expected_module
assert issubclass(DialogueCompressor, PrefixCompactProcessor)
assert issubclass(CurrentRoundCompressor, PrefixCompactProcessor)
assert issubclass(RoundLevelCompressor, PrefixCompactProcessor)
assert not any(key.startswith("Forked") for key in ContextEngine._PROCESSOR_MAP)
assert not any(
    name == "openjiuwen.core.context_engine.processor.forked"
    or name.startswith("openjiuwen.core.context_engine.processor.forked.")
    for name in sys.modules
)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_forked_compat_facade_reexports_official_classes_with_noop_lifecycle():
    script = """
from openjiuwen.core.context_engine import (
    ContextEngine,
    CurrentRoundCompressor,
    DialogueCompressor,
    MessageSummaryOffloader,
    RoundLevelCompressor,
    SessionMemoryCompressor,
)
from openjiuwen.core.context_engine.processor import forked

assert forked.MessageSummaryOffloader is MessageSummaryOffloader
assert forked.DialogueCompressor is DialogueCompressor
assert forked.CurrentRoundCompressor is CurrentRoundCompressor
assert forked.RoundLevelCompressor is RoundLevelCompressor
assert forked.SessionMemoryCompressor is SessionMemoryCompressor

forked.activate()
forked.deactivate()
assert ContextEngine._PROCESSOR_MAP["MessageSummaryOffloader"] is MessageSummaryOffloader
assert ContextEngine._PROCESSOR_MAP["DialogueCompressor"] is DialogueCompressor
assert ContextEngine._PROCESSOR_MAP["CurrentRoundCompressor"] is CurrentRoundCompressor
assert ContextEngine._PROCESSOR_MAP["RoundLevelCompressor"] is RoundLevelCompressor
assert ContextEngine._PROCESSOR_MAP["SessionMemoryCompressor"] is SessionMemoryCompressor
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_official_configs_accept_preset_fields():
    from openjiuwen.core.context_engine import (
        CurrentRoundCompressorConfig,
        DialogueCompressorConfig,
        MessageSummaryOffloaderConfig,
        RoundLevelCompressorConfig,
        SessionMemoryCompressorConfig,
    )

    configs = [
        MessageSummaryOffloaderConfig(
            large_message_threshold=15000,
            offload_message_type=["tool"],
            protected_tool_names=["read_file"],
        ),
        DialogueCompressorConfig(
            tokens_threshold=100000,
            messages_to_keep=10,
            keep_last_round=False,
            compression_target_tokens=1800,
        ),
        CurrentRoundCompressorConfig(tokens_threshold=100000, messages_to_keep=3),
        RoundLevelCompressorConfig(
            trigger_context_ratio=0.9,
            target_total_tokens=160000,
            keep_recent_messages=6,
        ),
        SessionMemoryCompressorConfig(trigger_context_ratio=0.8),
    ]

    assert len(configs) == 5


def test_support_and_rule_compression_canonical_imports_are_available():
    from openjiuwen.core.context_engine.processor.compressor.support.compression_executor import (
        CompressionExecutor,
    )
    from openjiuwen.core.context_engine.processor.offloader.rule_compression.compressors.diff_compressor import (
        DiffCompressor,
    )
    from openjiuwen.core.context_engine.processor.offloader.rule_compression.pipeline import (
        RuleCompressionPipeline,
    )

    assert CompressionExecutor.__name__ == "CompressionExecutor"
    assert DiffCompressor.__name__ == "DiffCompressor"
    assert RuleCompressionPipeline.__name__ == "RuleCompressionPipeline"


def test_forked_deep_path_compat_shims_reexport_canonical_objects():
    from openjiuwen.core.context_engine.processor.compressor.recall import bm25 as canonical_bm25
    from openjiuwen.core.context_engine.processor.compressor import util as canonical_util
    from openjiuwen.core.context_engine.processor.forked.compressor.recall.bm25 import (
        BM25Index,
        normalize_markdown,
        rank_bm25,
        tokenize,
    )
    from openjiuwen.core.context_engine.processor.forked.compressor.support.util import (
        INTERNAL_USER_PREFIXES,
        STATE_REINJECTION_MARKER,
        count_messages_tokens,
        message_to_text,
    )

    assert BM25Index is canonical_bm25.BM25Index
    assert tokenize is canonical_bm25.tokenize
    assert normalize_markdown is canonical_bm25.normalize_markdown
    assert rank_bm25 is canonical_bm25.rank_bm25
    assert INTERNAL_USER_PREFIXES is canonical_util.INTERNAL_USER_PREFIXES
    assert STATE_REINJECTION_MARKER is canonical_util.STATE_REINJECTION_MARKER
    assert message_to_text is canonical_util.message_to_text
    assert count_messages_tokens is canonical_util.count_messages_tokens
