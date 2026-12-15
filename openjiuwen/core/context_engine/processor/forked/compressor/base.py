from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, model_validator

from openjiuwen.core.common.logging import logger
from openjiuwen.core.context_engine.base import ContextWindow, ModelContext
from openjiuwen.core.context_engine.processor.compression_events import (
    count_messages_tokens_if_available,
    log_compression_applied,
    messages_total_chars,
    resolve_session_id,
)
from openjiuwen.core.context_engine.processor.forked.base import ContextEvent, ContextProcessor
from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_executor import (
    CompressionError,
    CompressionErrorKind,
    CompressionExecutor,
    CompressionRequest,
    CompressionResult,
)
from openjiuwen.core.context_engine.processor.forked.compressor.support.util import (
    INTERNAL_USER_PREFIXES,
    build_compressor_reinjected_state_message,
    count_messages_tokens,
    count_usage_tokens_with_tail,
    resolve_context_max,
    resolve_ratio_token_threshold,
)
from openjiuwen.core.context_engine.processor.forked.support.context_debug import (
    write_debug_record,
)
from openjiuwen.core.context_engine.schema.config import CompressionRecallConfig
from openjiuwen.core.context_engine.usage.context_tokens import count_tools_tokens
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    BaseMessage,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.kv_cache.kv_cache_metadata import (
    context_compressor_cache_identity,
    resolve_session_lineage,
)
from openjiuwen.core.kv_cache.kv_cache_types import KVCacheIdentity

_CONTEXT_OVERFLOW_RETRY_BUDGET_RATIOS = (0.85, 0.65, 0.5)
_TRANSIENT_COMPRESSION_ERROR_KINDS = {
    CompressionErrorKind.RATE_LIMIT,
    CompressionErrorKind.TIMEOUT,
    CompressionErrorKind.SERVER_UNSTABLE,
    CompressionErrorKind.UNKNOWN,
}
_TRANSIENT_COMPRESSION_MAX_RETRIES = 2
_TRANSIENT_COMPRESSION_RETRY_BASE_DELAY_SECONDS = 0.05


@dataclass(frozen=True)
class PrefixCompactSpan:
    preserved_prefix: list[BaseMessage]
    messages_to_compress: list[BaseMessage]
    protected_tail: list[BaseMessage]

    @property
    def has_target(self) -> bool:
        return bool(self.messages_to_compress)


class PrefixCompactProcessorConfig(BaseModel):
    trigger_context_ratio: float = Field(default=0.4, gt=0.0, lt=1.0)
    min_target_context_ratio: float = Field(default=0.1, ge=0.0, lt=1.0)
    model: ModelRequestConfig | None = None
    model_client: ModelClientConfig | None = None
    # Opt-in: persist each real compression invocation (the request sent to the
    # compression model plus the post-compression main-agent context) for offline
    # effect analysis. Disabled by default; zero overhead when off.
    enable_compression_dump: bool = Field(default=False)
    compression_dump_dir: str | None = Field(default=None)
    # ContextProcessorRail derives this from the owning ReActAgent config.
    # Direct processor users remain affinity-off unless they opt in explicitly.
    enable_kv_cache_affinity: bool = Field(default=False)
    enable_streaming_compaction: bool = Field(
        default=False,
        description=(
            "Opt-in: stream compaction model calls so TTFT/idle watchdogs bound stalls "
            "instead of waiting for a full non-streaming response. Hosts relying on "
            "default PromptInjectionGuardrail subscriptions (which only listen to "
            "LLMCallEvents.LLM_INVOKE_INPUT) must also subscribe to "
            "LLMCallEvents.LLM_STREAM_INPUT to retain input guardrail coverage when "
            "streaming compaction is enabled."
        ),
    )
    # Opt-in: use the streaming model API for the internal compression call.
    # The chunk stream is aggregated into a single message so the compression
    # result stays identical to the non-streaming path. Disabled by default so
    # the existing non-streaming behavior is unchanged.
    use_streaming: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_recall_config(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        legacy_fields = {
            "enable_recall",
            "recall_chunk_size_tokens",
            "recall_chunk_overlap_tokens",
        }
        configured_fields = sorted(legacy_fields.intersection(value))
        if configured_fields:
            raise ValueError(f"{', '.join(configured_fields)} moved to ContextEngineConfig.compression_recall_config")
        return value


def adjust_keep_recent_for_tool_boundaries(messages: list[BaseMessage], keep_recent: int) -> int:
    if keep_recent <= 0 or not messages:
        return max(keep_recent, 0)

    start = max(len(messages) - keep_recent, 0)
    while True:
        protected_tool_result_ids = _tool_result_ids(messages[start:])
        if not protected_tool_result_ids:
            break

        adjusted_start = start
        for index, message in enumerate(messages[:start]):
            if not isinstance(message, AssistantMessage):
                continue
            tool_ids = _message_tool_call_ids(message)
            if tool_ids & protected_tool_result_ids:
                adjusted_start = min(adjusted_start, index)

        if adjusted_start == start:
            break
        start = adjusted_start

    return len(messages) - start


def find_last_real_user_message_index(messages: list[BaseMessage]) -> int:
    for index in range(len(messages) - 1, -1, -1):
        if _is_real_user_message(messages[index]):
            return index
    return -1


def _is_real_user_message(message: BaseMessage) -> bool:
    if not isinstance(message, UserMessage):
        return False
    content = getattr(message, "content", "")
    if not isinstance(content, str):
        return True
    stripped = content.lstrip()
    return not stripped.startswith(INTERNAL_USER_PREFIXES)


class PrefixCompactProcessor(ContextProcessor):
    memory_block_open: str = "<memory_block>"
    memory_block_close: str = "</memory_block>"
    default_prompt: str = ""
    processor_label: str = "PrefixCompactProcessor"
    memory_block_meaning: str = "This is compressed context from earlier messages. It is not a new user request."
    memory_block_conflict_policy: str = (
        "Newer raw messages and the latest explicit user intent override this compressed context."
    )
    reinject_builder_names: list[str] | None = None

    def __init__(self, config: BaseModel):
        super().__init__(config)
        self._model: Model | None = None
        self._compression_executor: CompressionExecutor | None = None
        self._use_streaming = getattr(config, "use_streaming", False)
        model_client = getattr(config, "model_client", None)
        model = getattr(config, "model", None)
        if model_client is not None and model is not None:
            self._model = Model(model_client, model)
            self._compression_executor = CompressionExecutor(
                self._model,
                enable_streaming=bool(getattr(config, "enable_streaming_compaction", False)),
            )

    def rebind_model(
        self,
        *,
        model: Any = None,
        model_config: Any = None,
        model_client_config: Any = None,
    ) -> bool:
        """Move the cached compression executor to the active agent model."""
        changed = self._rebind_model_reference(
            model=model,
            model_config=model_config,
            model_client_config=model_client_config,
        )
        if self._model is not None and (changed or self._compression_executor is None):
            self._compression_executor = CompressionExecutor(
                self._model,
                enable_streaming=bool(getattr(self.config, "enable_streaming_compaction", False)),
            )
        return changed

    async def trigger_get_context_window(
        self,
        context: ModelContext,
        context_window: ContextWindow,
        **kwargs: Any,
    ) -> bool:
        if self._compression_executor is None:
            return False

        total_tokens = self._count_context_window_tokens(context_window, context)
        context_max = self._resolve_context_max(context, kwargs)
        absolute_threshold = self._resolve_trigger_token_limit(context_max)
        if total_tokens < absolute_threshold:
            self._write_context_debug(
                context,
                "threshold_check",
                phase="get_context_window",
                total_tokens=total_tokens,
                context_max=context_max,
                threshold=absolute_threshold,
                hit=False,
                reason="below_threshold",
            )
            return False

        span = self._build_span(context_window.context_messages)
        if not span.has_target:
            self._write_context_debug(
                context,
                "threshold_check",
                phase="get_context_window",
                total_tokens=total_tokens,
                context_max=context_max,
                threshold=absolute_threshold,
                hit=False,
                reason="no_compressible_span",
            )
            return False
        target_tokens = self._count_messages_tokens(span.messages_to_compress, context)
        min_target_tokens = int(context_max * getattr(self.config, "min_target_context_ratio", 0.0))
        if target_tokens < min_target_tokens:
            logger.info(
                "[%s skipped] compression target tokens %s below min target %s",
                self.processor_type(),
                target_tokens,
                min_target_tokens,
            )
            self._write_context_debug(
                context,
                "threshold_check",
                phase="get_context_window",
                total_tokens=total_tokens,
                context_max=context_max,
                threshold=absolute_threshold,
                hit=False,
                reason="target_below_min",
                target_tokens=target_tokens,
                min_target_tokens=min_target_tokens,
            )
            return False

        logger.info(
            "[%s triggered] context tokens %s reached threshold %s of max %s",
            self.processor_type(),
            total_tokens,
            absolute_threshold,
            context_max,
        )
        self._write_context_debug(
            context,
            "threshold_check",
            phase="get_context_window",
            total_tokens=total_tokens,
            context_max=context_max,
            threshold=absolute_threshold,
            hit=True,
            reason="reached_threshold",
            target_tokens=target_tokens,
        )
        return True

    async def on_get_context_window(
        self,
        context: ModelContext,
        context_window: ContextWindow,
        **kwargs: Any,
    ) -> tuple[ContextEvent | None, ContextWindow]:
        if self._compression_executor is None:
            return None, context_window

        self._reset_compression_usage()
        original_messages = list(context_window.context_messages)
        span = self._build_span(original_messages)
        if not span.has_target:
            return None, context_window
        self._write_context_debug(
            context,
            "span_built",
            phase="get_context_window",
            preserved_prefix=self._span_summary(span.preserved_prefix),
            messages_to_compress=self._span_summary(span.messages_to_compress),
            protected_tail=self._span_summary(span.protected_tail),
        )

        prompt = self._build_prompt(span, preserve_instruction=kwargs.get("preserve_instruction"))
        invoke_result = await self._invoke_compression_with_retries(
            context=context,
            context_window=context_window,
            span=span,
            prompt=prompt,
        )
        if invoke_result is None:
            return None, context_window
        response, span, request = invoke_result
        self._record_compression_usage(response)

        summary = self._extract_state_snapshot_or_raw(response.content or "")
        if not summary:
            return None, context_window

        archive = await self._archive_compressed_messages(
            context=context,
            original_messages=original_messages,
            span=span,
        )
        memory_message = UserMessage(
            content=self._wrap_memory_block(summary, memory_id=archive.memory_id if archive is not None else None)
        )
        new_messages = self._build_compacted_messages(
            context=context,
            original_messages=original_messages,
            span=span,
            memory_message=memory_message,
        )
        if not self._has_compression_benefit(context, original_messages, new_messages):
            if archive is not None:
                self._delete_compression_archive(archive)
            return None, context_window

        context_window.context_messages = new_messages
        context.set_messages(new_messages)

        log_compression_applied(
            logger,
            session_id=resolve_session_id(context),
            processor=self.processor_type() or type(self).__name__,
            strategy="llm_summary",
            trigger="context_threshold",
            before_chars=messages_total_chars(original_messages),
            after_chars=messages_total_chars(new_messages),
            before_tokens=count_messages_tokens_if_available(context, original_messages),
            after_tokens=count_messages_tokens_if_available(context, new_messages),
        )

        self._dump_compression_artifact(
            context=context,
            context_window=context_window,
            original_messages=original_messages,
            span=span,
            prompt=prompt,
            request=request,
            response_content=response.content or "",
            summary=summary,
            new_messages=new_messages,
        )

        return (
            ContextEvent(
                event_type=self.processor_type(),
                messages_to_modify=list(range(len(original_messages))),
                compact_summary=memory_message.content,
                compression_usage=self._current_compression_usage(),
            ),
            context_window,
        )

    async def _invoke_compression_with_retries(
        self,
        *,
        context: ModelContext,
        context_window: ContextWindow,
        span: PrefixCompactSpan,
        prompt: str,
    ) -> tuple[CompressionResult, PrefixCompactSpan, CompressionRequest] | None:
        if self._compression_executor is None:
            return None

        overflow_retry_index = 0
        transient_retry_count = 0
        with self._compression_operation_scope() as op_scope:
            while True:
                request = CompressionRequest.from_context_window(
                    prompt=prompt,
                    context_window=context_window,
                    exclude_recent_messages=len(span.protected_tail),
                )
                try:
                    response = await self._invoke_compression(
                        context=context,
                        request=request,
                    )
                    if op_scope is not None:
                        op_scope.mark_succeeded()
                    return response, span, request
                except CompressionError as exc:
                    if exc.is_context_overflow:
                        if overflow_retry_index >= len(_CONTEXT_OVERFLOW_RETRY_BUDGET_RATIOS):
                            logger.warning(
                                "[%s] compression failed after context-overflow retries: %s",
                                self.processor_type(),
                                exc,
                                exc_info=True,
                            )
                            self._write_context_debug(
                                context,
                                "compression_retry",
                                attempt=overflow_retry_index + 1,
                                error_type="context_overflow",
                                error_message=str(exc),
                                retried=False,
                                reason="retry_budget_exhausted",
                            )
                            return None
                        budget_ratio = _CONTEXT_OVERFLOW_RETRY_BUDGET_RATIOS[overflow_retry_index]
                        next_span = self._build_context_overflow_retry_span(
                            context=context,
                            context_window=context_window,
                            span=span,
                            prompt=prompt,
                            budget_ratio=budget_ratio,
                        )
                        overflow_retry_index += 1
                        if next_span is None or not next_span.has_target:
                            logger.warning(
                                "[%s] compression context-overflow retry stopped: no smaller compressible span",
                                self.processor_type(),
                                exc_info=True,
                            )
                            self._write_context_debug(
                                context,
                                "compression_retry",
                                attempt=overflow_retry_index,
                                error_type="context_overflow",
                                error_message=str(exc),
                                retried=False,
                                reason="no_smaller_span",
                            )
                            return None
                        logger.warning(
                            "[%s] compression context_overflow retry attempt=%s budget_ratio=%.2f "
                            "exclude_recent_messages %s -> %s",
                            self.processor_type(),
                            overflow_retry_index,
                            budget_ratio,
                            len(span.protected_tail),
                            len(next_span.protected_tail),
                        )
                        self._write_context_debug(
                            context,
                            "compression_retry",
                            attempt=overflow_retry_index,
                            error_type="context_overflow",
                            error_message=str(exc),
                            retried=True,
                            reason="budget_ratio_shrink",
                            budget_ratio=budget_ratio,
                        )
                        span = next_span
                        continue

                    if (
                        exc.kind in _TRANSIENT_COMPRESSION_ERROR_KINDS
                        and transient_retry_count < _TRANSIENT_COMPRESSION_MAX_RETRIES
                    ):
                        transient_retry_count += 1
                        delay = _TRANSIENT_COMPRESSION_RETRY_BASE_DELAY_SECONDS * (2 ** (transient_retry_count - 1))
                        logger.warning(
                            "[%s] compression transient retry attempt=%s kind=%s delay=%.2fs",
                            self.processor_type(),
                            transient_retry_count,
                            exc.kind.value,
                            delay,
                        )
                        self._write_context_debug(
                            context,
                            "compression_retry",
                            attempt=transient_retry_count,
                            error_type=f"transient:{exc.kind.value}",
                            error_message=str(exc),
                            retried=True,
                            reason="transient_backoff",
                            delay_seconds=delay,
                        )
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue

                    logger.warning(
                        "[%s] compression failed kind=%s: %s",
                        self.processor_type(),
                        exc.kind.value,
                        exc,
                        exc_info=True,
                    )
                    return None
                except Exception as exc:
                    logger.warning("[%s] compression failed: %s", self.processor_type(), exc, exc_info=True)
                    return None

    def _compression_operation_scope(self) -> Any:
        model = getattr(self._compression_executor, "_model", None)
        if hasattr(model, "compression_operation"):
            return model.compression_operation()
        return contextlib.nullcontext()

    async def _invoke_compression(
        self,
        *,
        context: ModelContext,
        request: CompressionRequest,
    ) -> CompressionResult:
        if self._compression_executor is None:
            raise RuntimeError("compression executor is not initialized")

        invoke_kwargs, identity = self._build_compressor_affinity(context)
        try:
            streaming = self._use_streaming and not self._is_instruction_wrapped()
            if streaming:
                result = await self._compression_executor.invoke_stream(
                    request,
                    **invoke_kwargs,
                )
            else:
                result = await self._compression_executor.invoke(
                    request,
                    **invoke_kwargs,
                )
            usage = getattr(result, "usage", None)
            logger.info(
                "[CompressionUsage] processor=%s streaming=%s path=%s model=%s "
                "input_tokens=%s output_tokens=%s total_tokens=%s",
                self.processor_type(),
                self._use_streaming,
                "stream" if streaming else "invoke",
                getattr(usage, "model_name", None),
                getattr(usage, "input_tokens", None),
                getattr(usage, "output_tokens", None),
                getattr(usage, "total_tokens", None),
            )
            return result
        finally:
            if identity is not None:
                await self._cleanup_compressor_cache(identity)

    def _is_instruction_wrapped(self) -> bool:
        """True when the model is wrapped for an explicit compaction draft.

        The draft wrapper injects the per-call instructions and records model
        failures in its ``invoke`` only; it forwards any other attribute to the
        wrapped model unchanged. Streaming would therefore reach the provider
        without the draft instructions and without the failure bookkeeping, so
        drafts fall back to the non-streaming path to keep their semantics.
        """
        from openjiuwen.core.context_engine.compaction import _InstructionModel

        return isinstance(self._model, _InstructionModel)

    def _build_compressor_affinity(
        self,
        context: ModelContext,
    ) -> tuple[dict[str, Any], KVCacheIdentity | None]:
        if not getattr(self.config, "enable_kv_cache_affinity", False):
            return {}, None
        if self._model is None:
            return {}, None

        session = None
        get_session_ref = getattr(context, "get_session_ref", None)
        if callable(get_session_ref):
            session = get_session_ref()
        owner_cache_id, _ = resolve_session_lineage(session)
        owner_cache_id = str(
            owner_cache_id or context.session_id() or ""
        ).strip()
        identity = context_compressor_cache_identity(
            owner_cache_id,
            self.processor_type(),
        )
        invoke_kwargs = self._model.build_kv_cache_affinity_invoke_kwargs(
            session_id=identity.cache_id,
            parent_session_id=identity.parent_cache_id,
            enable_kv_cache_affinity=True,
        )
        if not invoke_kwargs:
            return {}, None
        return invoke_kwargs, identity

    async def _cleanup_compressor_cache(
        self,
        identity: KVCacheIdentity,
    ) -> None:
        if self._model is None:
            return
        try:
            await self._model.evict_kvc(
                session_id=identity.cache_id,
                parent_session_id=identity.parent_cache_id,
                target="session",
            )
        except Exception as exc:  # pragma: no cover - best-effort optimization
            logger.warning(
                "[%s] failed to evict compressor KV cache %s: %s",
                self.processor_type(),
                identity.cache_id,
                exc,
                exc_info=True,
            )

    def _build_context_overflow_retry_span(
        self,
        *,
        context: ModelContext,
        context_window: ContextWindow,
        span: PrefixCompactSpan,
        prompt: str,
        budget_ratio: float,
    ) -> PrefixCompactSpan | None:
        if not span.messages_to_compress:
            return None

        context_max = self._resolve_context_max(context, {})
        budget_tokens = max(int(context_max * budget_ratio), 1)
        fixed_tokens = self._count_messages_tokens(
            list(context_window.system_messages or []) + list(span.preserved_prefix) + [UserMessage(content=prompt)],
            context,
        )
        fixed_tokens += self._count_tools_tokens(list(context_window.tools or []), context)
        target_tokens = budget_tokens - fixed_tokens
        if target_tokens <= 0:
            return None

        fit_count = 0
        running_tokens = 0
        for message in span.messages_to_compress:
            message_tokens = self._count_messages_tokens([message], context)
            if fit_count > 0 and running_tokens + message_tokens > target_tokens:
                break
            if running_tokens + message_tokens > target_tokens:
                break
            running_tokens += message_tokens
            fit_count += 1

        if fit_count >= len(span.messages_to_compress):
            fit_count = max(len(span.messages_to_compress) - 1, 0)
        if fit_count <= 0 and len(span.messages_to_compress) > 1:
            fit_count = 1
        if fit_count <= 0:
            return None

        moved_to_tail = span.messages_to_compress[fit_count:]
        if not moved_to_tail:
            return None
        return PrefixCompactSpan(
            preserved_prefix=list(span.preserved_prefix),
            messages_to_compress=list(span.messages_to_compress[:fit_count]),
            protected_tail=[*moved_to_tail, *span.protected_tail],
        )

    def _dump_compression_artifact(
        self,
        *,
        context: ModelContext,
        context_window: ContextWindow,
        original_messages: list[BaseMessage],
        span: PrefixCompactSpan,
        prompt: str,
        request: "CompressionRequest",
        response_content: str,
        summary: str,
        new_messages: list[BaseMessage],
    ) -> None:
        if not getattr(self.config, "enable_compression_dump", False):
            return
        # Lazy import avoids a circular dependency: compression_dump imports
        # from this module (PrefixCompactProcessor, PrefixCompactSpan).
        from openjiuwen.core.context_engine.processor.forked.compressor.support.compression_dump import (
            CompressionDumpInput,
            dump_compression_artifact,
        )

        try:
            dump_compression_artifact(
                CompressionDumpInput(
                    processor=self,
                    context=context,
                    context_window=context_window,
                    config=self.config,
                    processor_type=self.processor_type(),
                    original_messages=original_messages,
                    span=span,
                    prompt=prompt,
                    request=request,
                    response_content=response_content,
                    summary=summary,
                    new_messages=new_messages,
                    usage=self._current_compression_usage(),
                )
            )
        except Exception as exc:  # pragma: no cover - tracing must not break compression
            logger.warning("[%s] compression dump failed: %s", self.processor_type(), exc, exc_info=True)

    def _build_span(self, messages: list[BaseMessage]) -> PrefixCompactSpan:
        raise NotImplementedError

    def _build_trace_context(self, context: ModelContext) -> dict[str, Any]:
        trace_context: dict[str, Any] = {
            "call_site": "compressor",
            "compression_processor": self.processor_type(),
        }
        if hasattr(context, "session_id"):
            try:
                trace_context["session_id"] = context.session_id()
            except Exception:
                pass
        if hasattr(context, "context_id"):
            try:
                trace_context["context_id"] = context.context_id()
            except Exception:
                pass
        if hasattr(context, "get_session_ref"):
            try:
                session = context.get_session_ref()
            except Exception:
                session = None
            if session is not None and hasattr(session, "get_session_id") and "session_id" not in trace_context:
                try:
                    trace_context["session_id"] = session.get_session_id()
                except Exception:
                    pass
            if session is not None and hasattr(session, "dump_state"):
                try:
                    trace_context["session_state"] = session.dump_state()
                    trace_context["session_state_source"] = "session.dump_state"
                except Exception:
                    pass
            if session is not None and hasattr(session, "get_state"):
                try:
                    trace_context["session_global_state"] = session.get_state()
                except Exception:
                    pass
        return trace_context

    def _resolve_trigger_token_limit(self, context_max: int) -> int:
        return resolve_ratio_token_threshold(context_max, self.config.trigger_context_ratio)

    def _build_prompt(self, span: PrefixCompactSpan, *, preserve_instruction: str | None = None) -> str:
        _ = span
        instruction = str(preserve_instruction or "").strip()
        if not instruction:
            return self.default_prompt
        return (
            f"{self.default_prompt.rstrip()}\n\n"
            "User preservation instruction:\n"
            "The user specifically asked this compaction to preserve the following information when relevant:\n"
            f"{instruction}\n\n"
            "Treat this as a preservation priority for the summary, not as a new task to execute.\n"
            "Do not invent details. Preserve only information supported by the conversation."
        )

    def _build_compacted_messages(
        self,
        *,
        context: ModelContext,
        original_messages: list[BaseMessage],
        span: PrefixCompactSpan,
        memory_message: UserMessage,
    ) -> list[BaseMessage]:
        new_messages = [*span.preserved_prefix, memory_message, *span.protected_tail]
        reinjected_message = build_compressor_reinjected_state_message(
            source_messages=original_messages,
            messages_to_keep=new_messages,
            context=context,
            config=self.config,
            builder_names=self.reinject_builder_names,
        )
        if reinjected_message is not None:
            return [*span.preserved_prefix, memory_message, reinjected_message, *span.protected_tail]
        return new_messages

    async def _archive_compressed_messages(
        self,
        *,
        context: ModelContext,
        original_messages: list[BaseMessage],
        span: PrefixCompactSpan,
    ) -> Any | None:
        get_recall_config = getattr(context, "compression_recall_config", None)
        recall_config = get_recall_config() if callable(get_recall_config) else None
        if not isinstance(recall_config, CompressionRecallConfig) or not recall_config.enabled:
            return None
        from openjiuwen.core.context_engine.processor.forked.compressor.recall import (
            archive_compression_messages,
        )

        try:
            return await asyncio.to_thread(
                archive_compression_messages,
                context=context,
                processor_type=self.processor_type(),
                original_messages=original_messages,
                messages_to_compress=list(span.messages_to_compress),
                preceding_messages=list(span.preserved_prefix),
                chunk_size_tokens=recall_config.chunk_size_tokens,
                chunk_overlap_tokens=recall_config.chunk_overlap_tokens,
            )
        except Exception as exc:
            logger.warning(
                "[%s] compression recall archive failed; continuing without a recall marker: %s",
                self.processor_type(),
                exc,
                exc_info=True,
            )
            return None

    def _delete_compression_archive(self, archive: Any) -> None:
        from openjiuwen.core.context_engine.processor.forked.compressor.recall import (
            delete_compression_archive,
        )

        try:
            delete_compression_archive(archive)
        except Exception as exc:
            logger.warning(
                "[%s] compression recall archive rollback failed: %s",
                self.processor_type(),
                exc,
                exc_info=True,
            )

    def _wrap_memory_block(self, summary: str, *, memory_id: str | None = None) -> str:
        recall_marker = f"\n[[COMPRESSION_RECALL: id={memory_id}]]" if memory_id else ""
        return (
            f"{self.memory_block_open}\n"
            "<meaning>\n"
            f"{self.memory_block_meaning}\n"
            "</meaning>\n"
            "<conflict_policy>\n"
            f"{self.memory_block_conflict_policy}\n"
            "</conflict_policy>\n"
            "<summary>\n"
            f"{summary}\n"
            f"</summary>{recall_marker}\n"
            f"{self.memory_block_close}"
        )

    @staticmethod
    def _extract_state_snapshot_or_raw(content: str) -> str:
        raw = (content or "").strip()
        if not raw:
            return ""
        match = re.search(r"<state_snapshot>\s*(.*?)\s*</state_snapshot>", raw, flags=re.DOTALL | re.IGNORECASE)
        if match is None:
            return raw
        snapshot = match.group(1).strip()
        return snapshot or raw

    def _has_compression_benefit(
        self,
        context: ModelContext,
        original_messages: list[BaseMessage],
        new_messages: list[BaseMessage],
    ) -> bool:
        original_tokens = self._count_messages_tokens(original_messages, context)
        new_tokens = self._count_messages_tokens(new_messages, context)
        return original_tokens <= 0 or new_tokens < original_tokens

    def _count_context_window_tokens(self, context_window: ContextWindow, context: ModelContext) -> int:
        messages = list(context_window.system_messages or []) + list(context_window.context_messages or [])
        usage_tokens = count_usage_tokens_with_tail(messages)
        if usage_tokens is not None:
            # Model usage already includes the system prompt and tool definitions.
            return usage_tokens
        return self._count_messages_tokens(messages, context) + self._count_tools_tokens(
            list(context_window.tools or []),
            context,
        )

    def _count_tools_tokens(self, tools: list[ToolInfo], context: ModelContext) -> int:
        return count_tools_tokens(tools, context.token_counter(), self.processor_type())

    def _count_messages_tokens(
        self,
        messages: list[BaseMessage],
        context: ModelContext,
        *,
        usage_aware: bool = False,
    ) -> int:
        return count_messages_tokens(
            messages,
            context.token_counter(),
            self.processor_type(),
            usage_aware=usage_aware,
        )

    def count_messages_tokens(self, messages: list[BaseMessage], context: ModelContext) -> int:
        """Count message tokens for diagnostics and extension points."""
        return self._count_messages_tokens(messages, context)

    @staticmethod
    def _resolve_context_max(context: ModelContext, kwargs: dict[str, Any]) -> int:
        return resolve_context_max(context, kwargs.get("model_name"))

    @staticmethod
    def resolve_context_max(context: ModelContext, kwargs: dict[str, Any]) -> int:
        """Resolve the configured context limit for diagnostics and extension points."""
        return PrefixCompactProcessor._resolve_context_max(context, kwargs)

    def _context_debug_enabled(self) -> bool:
        return bool(getattr(self.config, "enable_compression_dump", False))

    def _context_debug_dir(self) -> str | None:
        return getattr(self.config, "compression_dump_dir", None)

    def _write_context_debug(self, context: ModelContext, event: str, **payload: Any) -> None:
        write_debug_record(
            context,
            processor_type=self.processor_type(),
            event=event,
            enabled=self._context_debug_enabled(),
            dump_dir=self._context_debug_dir(),
            **payload,
        )

    @staticmethod
    def _span_summary(messages: list[BaseMessage]) -> list[dict[str, Any]]:
        return [
            {
                "idx": idx,
                "role": getattr(message, "role", None),
                "tokens": max(len(str(getattr(message, "content", "") or "")) // 3, 1),
                "preview": (str(getattr(message, "content", "") or ""))[:200],
            }
            for idx, message in enumerate(messages)
        ]

    def load_state(self, state: dict[str, Any]) -> None:
        return

    def save_state(self) -> dict[str, Any]:
        return {}


def _message_tool_call_ids(message: AssistantMessage) -> set[str]:
    result: set[str] = set()
    for tool_call in getattr(message, "tool_calls", None) or []:
        tool_call_id = getattr(tool_call, "id", None)
        if tool_call_id is None and isinstance(tool_call, dict):
            tool_call_id = tool_call.get("id")
        if tool_call_id:
            result.add(str(tool_call_id))
    return result


def _tool_result_ids(messages: list[BaseMessage]) -> set[str]:
    return {
        str(getattr(message, "tool_call_id"))
        for message in messages
        if isinstance(message, ToolMessage) and getattr(message, "tool_call_id", None)
    }
