# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.context_engine.base import ContextWindow, ModelContext
from openjiuwen.core.context_engine.processor.compressor.base import (
    PrefixCompactProcessor,
    PrefixCompactSpan,
)
from openjiuwen.core.context_engine.processor.compressor.support.compression_executor import (
    CompressionExecutor,
    CompressionRequest,
)
from openjiuwen.core.context_engine.processor.support.context_debug import (
    resolve_debug_dir,
    safe_context_value,
    safe_filename_part,
    to_jsonable_debug_value,
)
from openjiuwen.core.foundation.llm import BaseMessage

COMPRESSION_DUMP_DIR_ENV = "OPENJIUWEN_COMPRESSION_DUMP_DIR"


@dataclass(frozen=True)
class CompressionDumpInput:
    processor: PrefixCompactProcessor
    context: ModelContext
    context_window: ContextWindow
    config: Any
    processor_type: str
    original_messages: list[BaseMessage]
    span: PrefixCompactSpan
    prompt: str
    request: CompressionRequest
    response_content: str
    summary: str
    new_messages: list[BaseMessage]
    usage: dict[str, Any] | None


def dump_compression_artifact(compression: CompressionDumpInput) -> str | None:
    """Persist one compression invocation for offline effect analysis."""
    if not getattr(compression.config, "enable_compression_dump", False):
        return None

    dump_dir = resolve_debug_dir(
        compression.context,
        getattr(compression.config, "compression_dump_dir", None),
        env_var=COMPRESSION_DUMP_DIR_ENV,
        default_subdir="compression_logs",
        fallback_when_no_workspace=False,
        abspath=False,
    )
    if not dump_dir:
        logger.info("[%s] compression dump skipped: no dump dir resolved", compression.processor_type)
        return None

    context_max = compression.processor.resolve_context_max(compression.context, {})
    tokens_before = compression.processor.count_messages_tokens(compression.original_messages, compression.context)
    tokens_after = compression.processor.count_messages_tokens(compression.new_messages, compression.context)
    target_tokens = compression.processor.count_messages_tokens(
        compression.span.messages_to_compress,
        compression.context,
    )
    messages_sent_to_model = CompressionExecutor.build_messages(compression.request)
    session_id = safe_context_value(compression.context, "session_id", "unknown_session")

    payload = {
        "processor_type": compression.processor_type,
        "session_id": session_id,
        "context_id": safe_context_value(compression.context, "context_id", "unknown_context"),
        "trigger": {
            "context_max": context_max,
            "total_tokens_before": tokens_before,
            "target_tokens": target_tokens,
        },
        "span": {
            "preserved_prefix_count": len(compression.span.preserved_prefix),
            "messages_to_compress_count": len(compression.span.messages_to_compress),
            "protected_tail_count": len(compression.span.protected_tail),
        },
        "compression_request": {
            "prompt": compression.prompt,
            "exclude_recent_messages": compression.request.exclude_recent_messages,
            "system_messages_count": len(list(compression.request.system_messages or [])),
            "tools_count": len(list(compression.request.tools or [])),
            "tools": [to_jsonable_debug_value(tool, exclude_none=True) for tool in (compression.request.tools or [])],
            "messages_sent_to_model": [
                to_jsonable_debug_value(message, exclude_none=True) for message in messages_sent_to_model
            ],
        },
        "compression_response": {
            "raw_content": compression.response_content,
            "extracted_summary": compression.summary,
            "usage": compression.usage,
        },
        "context_after": {
            "messages": [to_jsonable_debug_value(message, exclude_none=True) for message in compression.new_messages],
            "total_tokens_after": tokens_after,
        },
        "benefit": _build_benefit(tokens_before, tokens_after),
        "timestamp": time.time(),
    }

    file_name = "_".join([
        str(int(time.time() * 1000)),
        safe_filename_part(compression.processor_type),
        safe_filename_part(session_id),
    ]) + ".json"
    dump_path = os.path.join(dump_dir, file_name)
    try:
        os.makedirs(dump_dir, exist_ok=True)
        with open(dump_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
    except Exception as exc:  # pragma: no cover - defensive: tracing must not break compression
        logger.warning("[%s] failed to dump compression artifact: %s", compression.processor_type, exc, exc_info=True)
        return None
    logger.info("[%s] dumped compression artifact path=%s", compression.processor_type, dump_path)
    return dump_path


def _build_benefit(tokens_before: int, tokens_after: int) -> dict[str, Any]:
    reduction = max(tokens_before - tokens_after, 0)
    ratio = (reduction / tokens_before) if tokens_before > 0 else 0.0
    return {
        "tokens_before": tokens_before,
        "tokens_after": tokens_after,
        "reduction": reduction,
        "reduction_ratio": round(ratio, 4),
    }
