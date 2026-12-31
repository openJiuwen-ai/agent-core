# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import json
import os
import time
from typing import Callable

from openjiuwen.core.common.logging import context_engine_logger as logger
from openjiuwen.core.context_engine.base import ModelContext
from openjiuwen.core.context_engine.context.context_utils import ContextUtils
from openjiuwen.core.context_engine.processor.compression_events import log_compression_applied
from openjiuwen.core.context_engine.processor.offloader.rule_compression.common import (
    extract_file_path_argument,
)
from openjiuwen.core.context_engine.processor.offloader.rule_compression.query_terms import extract_query_terms
from openjiuwen.core.context_engine.processor.offloader.rule_compression.router import RuleContentRouter
from openjiuwen.core.context_engine.processor.offloader.rule_compression.types import RuleContext
from openjiuwen.core.context_engine.processor.support.context_debug import (
    resolve_debug_dir,
    safe_context_value,
    safe_filename_part,
)
from openjiuwen.core.foundation.llm import BaseMessage, ToolMessage, UserMessage

# Keep the rule-compression character budget aligned with the repository-wide
# ``len(text) // 3`` fallback used by the context processors.
CHARACTERS_PER_TOKEN = 3
RULE_COMPRESSION_DUMP_DIR_ENV = "OPENJIUWEN_RULE_COMPRESSION_DUMP_DIR"


class RuleCompressionPipeline:
    """Run deterministic compression using fixed context-relative character budgets."""

    def __init__(
        self,
        router: RuleContentRouter | None = None,
        time_func: Callable[[], float] = time.time,
        enable_dump: bool = False,
        dump_dir: str | None = None,
    ) -> None:
        self._router = router or RuleContentRouter()
        self._time_func = time_func
        self._enable_dump = enable_dump
        self._dump_dir_override = dump_dir

    def current_time(self) -> float:
        return self._time_func()

    @staticmethod
    def context_character_capacity(context: ModelContext) -> int:
        context_tokens = context.context_window_tokens()
        return max(int(context_tokens or 0) * CHARACTERS_PER_TOKEN, 1)

    def compress(
        self,
        message: BaseMessage,
        context: ModelContext,
        *,
        pass_name: str,
        max_chars: int,
        force: bool = False,
        context_messages: list[BaseMessage] | None = None,
    ) -> BaseMessage:
        if not isinstance(message, ToolMessage) or not isinstance(message.content, str):
            return message
        if not force and len(message.content) <= max_chars:
            return message

        original = message.content
        tool_name, tool_arguments = self._tool_info_for_message(
            message,
            context_messages or context.get_messages(),
        )
        query_terms = self._query_terms_for_message(
            context_messages or context.get_messages(),
            tool_name,
            tool_arguments,
        )
        rule_ctx = RuleContext(
            max_tokens=max(max_chars // CHARACTERS_PER_TOKEN, 1),
            head_tokens=max(max_chars // (CHARACTERS_PER_TOKEN * 2), 1),
            tail_tokens=max(max_chars // (CHARACTERS_PER_TOKEN * 2), 1),
            count_tokens=lambda text: max(len(text) // CHARACTERS_PER_TOKEN, 1),
            query_terms=query_terms,
            tool_name=tool_name,
            file_path=extract_file_path_argument(tool_arguments),
        )
        result = self._router.compress(original, rule_ctx)
        content = result.content
        if not result.modified:
            return message

        metadata = dict(getattr(message, "metadata", None) or {})
        metadata.update(
            {
                "rule_compressed_at": self.current_time(),
                "rule_compression_type": result.content_type.value,
                "rule_compression_pass": pass_name,
            }
        )
        if result.details:
            metadata["rule_compression_details"] = result.details
        dump_path = self._dump_result(
            context,
            original=original,
            compressed=content,
            pass_name=pass_name,
            content_type=result.content_type.value,
            tool_call_id=str(getattr(message, "tool_call_id", "unknown") or "unknown"),
            details=result.details,
        )
        if dump_path:
            metadata["rule_compression_dump_path"] = dump_path
        logger.info(
            "[RuleCompression] applied tool_call_id=%s pass=%s type=%s chars=%s->%s",
            getattr(message, "tool_call_id", "unknown"),
            pass_name,
            result.content_type.value,
            len(original),
            len(content),
        )
        log_compression_applied(
            logger,
            session_id=safe_context_value(context, "session_id", "unknown_session"),
            processor=type(self).__name__,
            strategy=f"rule:{result.content_type.value}",
            trigger=pass_name,
            before_chars=len(original),
            after_chars=len(content),
            tool_call_id=str(getattr(message, "tool_call_id", "unknown") or "unknown"),
        )
        return message.model_copy(update={"content": content, "metadata": metadata})

    def _dump_result(
        self,
        context: ModelContext,
        *,
        original: str,
        compressed: str,
        pass_name: str,
        content_type: str,
        tool_call_id: str,
        details: dict | None,
    ) -> str | None:
        if not self._enable_dump:
            return None
        dump_dir = self._dump_dir(context)
        if not dump_dir:
            return None

        timestamp = self.current_time()
        session_id = safe_context_value(context, "session_id", "unknown_session")
        context_id = safe_context_value(context, "context_id", "unknown_context")
        safe_parts = [str(int(timestamp * 1000)), pass_name, content_type, tool_call_id]
        file_name = "_".join(safe_filename_part(part) for part in safe_parts) + ".json"
        dump_path = os.path.join(dump_dir, file_name)
        payload = {
            "timestamp": timestamp,
            "session_id": session_id,
            "context_id": context_id,
            "tool_call_id": tool_call_id,
            "rule_compression_type": content_type,
            "rule_compression_pass": pass_name,
            "original_chars": len(original),
            "compressed_chars": len(compressed),
            "details": details or {},
            "original_content": original,
            "compressed_content": compressed,
        }
        try:
            os.makedirs(dump_dir, exist_ok=True)
            with open(dump_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
        except Exception as exc:
            logger.warning("[RuleCompression] failed to dump compression payload: %s", exc)
            return None
        logger.info("[RuleCompression] dumped compression payload path=%s", dump_path)
        return dump_path

    def _dump_dir(self, context: ModelContext) -> str:
        return resolve_debug_dir(
            context,
            self._dump_dir_override,
            env_var=RULE_COMPRESSION_DUMP_DIR_ENV,
            default_subdir="rule_compression_logs",
            fallback_when_no_workspace=False,
            abspath=False,
        )

    @staticmethod
    def _query_terms_for_message(
        context_messages: list[BaseMessage],
        tool_name: str | None,
        tool_arguments: object,
    ) -> frozenset[str]:
        latest_user_content = ""
        for context_message in reversed(context_messages):
            if isinstance(context_message, UserMessage) and isinstance(context_message.content, str):
                latest_user_content = context_message.content
                break

        return extract_query_terms(
            latest_user_content,
            tool_name,
            tool_arguments,
        )

    @staticmethod
    def _tool_info_for_message(
        message: BaseMessage,
        context_messages: list[BaseMessage],
    ) -> tuple[str | None, object]:
        if isinstance(message, ToolMessage):
            tool_call = ContextUtils.resolve_tool_call_from_message(message, context_messages)
            if tool_call is not None:
                return ContextUtils.extract_tool_name(tool_call), ContextUtils.extract_tool_arguments(tool_call)
        return None, None
