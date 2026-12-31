# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import asyncio
import copy
import hashlib
import json
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, AsyncContextManager, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

import openjiuwen.core.context_engine.compaction as compaction
import openjiuwen.core.context_engine.context.compression_scope as compression_scope
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.context_engine.base import ContextStats, ContextWindow, ContextWindowChange, ModelContext
from openjiuwen.core.context_engine.context.cancellation import (
    CancellationCause,
    resolve_cancellation_cause,
)
from openjiuwen.core.context_engine.context.context_utils import CONTEXT_MESSAGE_ID_KEY, ContextUtils
from openjiuwen.core.context_engine.context.message_buffer import ContextMessageBuffer, OffloadMessageBuffer
from openjiuwen.core.context_engine.context.processor_state_recorder import (
    ContextProcessorStateInput,
    ContextProcessorStateRecorder,
)
from openjiuwen.core.context_engine.processor.base import ContextProcessor
from openjiuwen.core.context_engine.schema.config import CompressionRecallConfig, ContextEngineConfig
from openjiuwen.core.context_engine.token.base import TokenCounter, TokenMeasurement
from openjiuwen.core.context_engine.usage.models import ContextWindowTokenReport
from openjiuwen.core.foundation.llm import BaseMessage
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.kv_cache.kv_cache_metadata import first_changed_index
from openjiuwen.core.runner.callback import lazy_callback_framework as _fw
from openjiuwen.core.runner.callback.events import ContextEvents

# Preserve the context module's existing hook names and patch points.
CompactionCandidate = compaction.CompactionCandidate
CompactionError = compaction.CompactionError
context_compression_operation = compression_scope.context_compression_operation

_ACTIVE_COMPRESSION_RESULT_BUSY = "busy"
_ACTIVE_COMPRESSION_RESULT_COMPRESSED = "compressed"
_ACTIVE_COMPRESSION_RESULT_NOOP = "noop"

# How long a processor-lock acquire may block before it is worth a warning.
# The lock itself has no timeout: a holder wedged on a never-completing await
# silently hangs every later add_messages / get_context_window on the same
# context. The guarded acquire keeps retrying (behavior is unchanged once the
# holder releases) but logs a WARNING per interval so the stall is visible.
_PROCESSOR_LOCK_WARN_INTERVAL_SECONDS = 120.0


@dataclass
class _ActiveCompression:
    """Reserve one compression and protect its bypass-appended suffix across processor writes."""

    operation_id: str | None = None
    appended: int = 0
    invalidated: bool = False

    def merge_tail(self, messages: list[BaseMessage], buffer: ContextMessageBuffer) -> list[BaseMessage]:
        if not self.appended:
            # The buffer adopts its input list. Keep a hook's working list separate from later appends.
            return list(messages)
        # Read the retained suffix, so the buffer's cap and tool-group boundaries still apply.
        tail = buffer.get_back(self.appended, with_history=False)
        self.appended = len(tail)
        # Keep each arrival in FIFO order, substituting a processor copy when it already saw that ID.
        positions: Dict[str, List[int]] = {}
        for index, msg in enumerate(tail):
            msg_id = (msg.metadata or {}).get(CONTEXT_MESSAGE_ID_KEY)
            if msg_id is not None:
                positions.setdefault(str(msg_id), []).append(index)
        prefix = []
        for message in messages:
            msg_id = (message.metadata or {}).get(CONTEXT_MESSAGE_ID_KEY)
            slots = positions.get(str(msg_id)) if msg_id is not None else None
            if slots:
                tail[slots.pop(0)] = message
            else:
                prefix.append(message)
        return prefix + tail


class SessionModelContext(ModelContext):
    def __init__(
        self,
        context_id: str,
        session_id: str,
        config: ContextEngineConfig,
        *,
        history_messages: List[BaseMessage] = None,
        processors: List[ContextProcessor] = None,
        token_counter: TokenCounter = None,
        session_ref=None,
        workspace=None,
        sys_operation=None,
        window_mutators: List[Callable[[ModelContext, ContextWindow], Awaitable[ContextWindow]]] = None,
    ):
        self._message_id = 0
        ContextUtils.validate_messages(history_messages)
        history_messages = ContextUtils.ensure_context_message_ids(history_messages or [])
        self._context_id = context_id
        self._session_id = session_id
        self._message_buffer = ContextMessageBuffer(history_messages or [], config.max_context_message_num)
        self._default_window_size = config.default_window_message_num
        self._global_context_window_tokens = config.context_window_tokens
        self._model_context_window_tokens_override = config.model_context_window_tokens_override
        self._context_window_tokens = (
            self._global_context_window_tokens
            if isinstance(self._global_context_window_tokens, int) and self._global_context_window_tokens > 0
            else self._model_context_window_tokens_override
        )
        self._model_name = config.model_name
        self._model_context_window_tokens = ContextUtils.build_model_context_window_tokens(
            config.model_context_window_tokens,
            enable_openrouter_model_context_window_tokens=config.enable_openrouter_model_context_window_tokens,
            openrouter_request_timeout=config.openrouter_request_timeout,
        )
        self._workspace = workspace
        self._sys_operation = sys_operation
        self._window_mutators = window_mutators if window_mutators is not None else []
        self._session_ref = session_ref
        self._default_dialogue_round = config.default_window_round_num
        self._compression_recall_config = config.compression_recall_config.model_copy(deep=True)
        self._token_counter = token_counter
        self._processors = processors
        self._processor_state_recorder = ContextProcessorStateRecorder(
            session_id=session_id,
            context_id=context_id,
            get_session_ref=self.get_session_ref,
            token_counter=token_counter,
        )
        self._processor_lock = asyncio.Lock()
        self._active_compression: _ActiveCompression | None = None
        self._active_compression_in_progress = False
        self._compression_timeout = config.compression_timeout
        self._compaction_coordinator = None
        self._compaction_draft = False
        self._compaction_uncertain = False
        self._compaction_window: ContextWindow | None = None
        self._last_compaction: dict[str, Any] = {}
        self.summary_compaction_id: str | None = None
        self._last_context_window_access_at: float | None = None
        self._last_llm_bound_context_window: ContextWindow | None = None
        self._offload_message_buffer = OffloadMessageBuffer()
        self._message_revision = 0
        self._last_message_mutation = "initial"
        self._usage_measurement_cache: dict[str, TokenMeasurement] = {}
        self._usage_report_cache: dict[str, ContextWindowTokenReport] = {}
        self._last_usage_report: ContextWindowTokenReport | None = None
        self._usage_component_revisions = {
            "system_prompt": 0,
            "skills": 0,
            "attachments": 0,
            "tools": 0,
        }
        self._usage_owner_id = f"{self._session_id}|{self._context_id}"
        self._configure_offload_message_buffer()

    def _configure_offload_message_buffer(self) -> None:
        self._offload_message_buffer.set_sys_operation(self._sys_operation)
        self._offload_message_buffer.set_workspace_info(
            self._workspace.root_path if self._workspace else "",
            self._session_id,
        )

    def __len__(self):
        return self._message_buffer.size()

    def session_id(self) -> str:
        return self._session_id

    def context_id(self) -> str:
        return self._context_id

    def compression_recall_config(self) -> CompressionRecallConfig:
        return self._compression_recall_config

    def last_context_window_access_at(self) -> float | None:
        return self._last_context_window_access_at

    def set_last_context_window_access_at(self, timestamp: float) -> None:
        self._last_context_window_access_at = timestamp

    def update_model_context(
        self,
        *,
        model_name: Optional[str] = None,
        context_window_tokens: Optional[int] = None,
    ) -> None:
        """Update the selected model metadata used by context-window resolution.

        The global context-window value remains untouched and therefore keeps
        its higher priority. A missing or invalid model value clears the
        model-specific override so automatic model-name resolution can resume.
        """
        self._model_name = model_name or None
        self._model_context_window_tokens_override = (
            context_window_tokens if isinstance(context_window_tokens, int) and context_window_tokens > 0 else None
        )
        self._context_window_tokens = (
            self._global_context_window_tokens
            if isinstance(self._global_context_window_tokens, int) and self._global_context_window_tokens > 0
            else self._model_context_window_tokens_override
        )

    def context_window_tokens(self) -> int:
        return ContextUtils.resolve_context_max(
            model_name=self._model_name,
            fallback_context_window_tokens=self._context_window_tokens,
            model_context_window_tokens=self._model_context_window_tokens,
        )

    def has_processors(self) -> bool:
        """Whether this context has any processors."""
        return bool(self._processors)

    def attach_processors(self, processors: List[ContextProcessor]) -> bool:
        """Give a context created without processors the ones a later caller configures.

        ``ContextEngine`` caches contexts by session/context ID, so a context
        first created to seed history (with no processors) is the one an agent
        later receives. Processors already present are kept: they carry state.

        Returns:
            Whether the processors were attached.
        """
        if self._processors or not processors:
            return False
        self._processors = list(processors)
        return True

    def rebind_model(
        self,
        config: ContextEngineConfig,
        *,
        token_counter: TokenCounter = None,
        model: Any = None,
        model_config: Any = None,
        model_client_config: Any = None,
    ) -> bool:
        """Switch model-specific state while retaining this context history.

        A ``ContextEngine`` caches ``SessionModelContext`` instances by
        session/context ID.  Replacing the model on the owning agent must not
        leave that cached context counting with the previous model's tokenizer
        or context window.  Message history, processors and session identity
        are intentionally preserved.
        """
        if not isinstance(config, ContextEngineConfig):
            raise TypeError("config must be a ContextEngineConfig")

        next_model_context_window_tokens = ContextUtils.build_model_context_window_tokens(
            config.model_context_window_tokens,
            enable_openrouter_model_context_window_tokens=config.enable_openrouter_model_context_window_tokens,
            openrouter_request_timeout=config.openrouter_request_timeout,
        )
        next_model_context_window_tokens_override = config.model_context_window_tokens_override
        next_context_window_tokens = (
            config.context_window_tokens
            if isinstance(config.context_window_tokens, int) and config.context_window_tokens > 0
            else next_model_context_window_tokens_override
        )
        processors_rebound = False
        if model is not None or model_config is not None or model_client_config is not None:
            for processor in self._processors or []:
                rebind_processor = getattr(processor, "rebind_model", None)
                if not callable(rebind_processor):
                    continue
                try:
                    processors_rebound = (
                        bool(
                            rebind_processor(
                                model=model,
                                model_config=model_config,
                                model_client_config=model_client_config,
                            )
                        )
                        or processors_rebound
                    )
                except TypeError:
                    # Third-party processors may not implement the optional
                    # model-rebind hook with the full keyword signature.
                    continue

        current_model_state = (
            self._default_window_size,
            self._context_window_tokens,
            self._model_context_window_tokens_override,
            self._model_name,
            self._model_context_window_tokens,
            self._default_dialogue_round,
            self._compression_recall_config,
            self._token_counter_binding(self._token_counter),
        )
        next_model_state = (
            config.default_window_message_num,
            next_context_window_tokens,
            next_model_context_window_tokens_override,
            config.model_name,
            next_model_context_window_tokens,
            config.default_window_round_num,
            config.compression_recall_config,
            self._token_counter_binding(token_counter),
        )
        if current_model_state == next_model_state and not processors_rebound:
            return False

        self._default_window_size = config.default_window_message_num
        self._context_window_tokens = next_context_window_tokens
        self._model_context_window_tokens_override = next_model_context_window_tokens_override
        self._model_name = config.model_name
        self._model_context_window_tokens = next_model_context_window_tokens
        self._default_dialogue_round = config.default_window_round_num
        self._compression_timeout = config.compression_timeout
        self._compression_recall_config = config.compression_recall_config.model_copy(deep=True)
        self._token_counter = token_counter
        self._processor_state_recorder.set_token_counter(token_counter)

        # Cached token measurements/report snapshots are model-dependent.  The
        # retained messages remain valid, but every usage report must be
        # measured under the new model binding.
        self._usage_measurement_cache.clear()
        self._usage_report_cache.clear()
        self._last_usage_report = None
        self._last_llm_bound_context_window = None
        ContextUtils.invalidate_usage_metadata(self._message_buffer.get_back())
        return True

    @staticmethod
    def _token_counter_binding(token_counter: TokenCounter = None) -> tuple[Any, ...]:
        """Return stable provenance for deciding whether a counter changed."""
        if token_counter is None:
            return (None,)
        values = (
            type(token_counter),
            getattr(token_counter, "measurement_source", None),
            getattr(token_counter, "measurement_tokenizer", None),
            getattr(token_counter, "measurement_fallback_reason", None),
            getattr(token_counter, "measurement_fallback_tokenizer_model", None),
        )
        if all(value is None or isinstance(value, (str, int, float, bool)) for value in values[1:]):
            return values
        # Test/custom counters may expose dynamic metadata objects.  Preserve
        # their normal object-identity semantics instead of treating two
        # unrelated counters as equivalent.
        return (type(token_counter), id(token_counter))

    def workspace_dir(self) -> str:
        if self._workspace:
            return self._workspace.root_path
        return ""

    def get_session_ref(self):
        return self._session_ref

    def set_session_ref(self, session_ref):
        self._session_ref = session_ref

    def sys_operation(self) -> Any:
        """Return the system-operation provider used to publish staged resources."""
        return self._sys_operation

    def set_compaction_coordinator(self, coordinator: Any) -> None:
        """Bind this context to its owning engine's compaction coordinator."""
        self._compaction_coordinator = coordinator

    def compaction_uncertain(self) -> bool:
        """Return whether a failed commit requires authoritative state reload."""
        return self._compaction_uncertain

    def mark_compaction_uncertain(self) -> None:
        """Freeze mutations after a compaction commit with an unknown outcome."""
        self._compaction_uncertain = True

    def processor_lock_held(self) -> bool:
        """Return whether a processor operation currently owns this context."""
        return self._processor_lock.locked()

    def processor_guard(self, caller: str) -> AsyncContextManager[None]:
        """Serialize an operation using the existing guarded processor lock."""
        return self._guarded_processor_lock(caller)

    def compaction_dependencies(self, processor_types: list[str] | None = None) -> str:
        """Snapshot dependencies that invalidate a speculative candidate."""
        from openjiuwen.core.context_engine.context.session_memory_manager import get_session_memory_runtime

        return repr(
            (
                self._model_name,
                processor_types,
                [processor.config for processor in self._processors or []],
                get_session_memory_runtime(self.get_session_ref()),
            )
        )

    def fork_compaction(
        self,
        messages: Iterable[BaseMessage],
        *,
        workspace: str,
        session_ref: Any,
        instructions: str | None,
        failures: list,
        processor_types: list[str] | None = None,
    ) -> "SessionModelContext":
        """Create an isolated candidate context while borrowing shared clients."""
        draft = copy.copy(self)
        draft.configure_compaction(
            messages,
            workspace=workspace,
            session_ref=session_ref,
            instructions=instructions,
            failures=failures,
            processor_types=processor_types,
        )
        return draft

    def configure_compaction(
        self,
        messages: Iterable[BaseMessage],
        *,
        workspace: str,
        session_ref: Any,
        instructions: str | None,
        failures: list,
        processor_types: list[str] | None = None,
    ) -> None:
        """Initialize the copied context's buffers, processors and deferred session."""
        self._message_buffer = copy.deepcopy(self._message_buffer)
        self._offload_message_buffer = OffloadMessageBuffer(copy.deepcopy(self._offload_message_buffer.get_all()))
        self._workspace = SimpleNamespace(root_path=workspace)
        self._sys_operation = None
        self._processor_lock = asyncio.Lock()
        self._active_compression = None
        self._active_compression_in_progress = False
        self._compaction_coordinator = None
        self._compaction_draft = True
        self._compaction_window = None
        self._usage_measurement_cache = {}
        self._usage_report_cache = {}
        self._session_ref = session_ref

        def selected(processor):
            return (processor_types is None or processor.processor_type() in processor_types) and (
                ContextUtils.is_compression_processor(processor) or ContextUtils.is_offload_processor(processor)
            )

        self._processors = [
            processor.fork_compaction(instructions, failures) if selected(processor) else processor
            for processor in self._processors or []
        ]
        self.set_messages(copy.deepcopy(list(messages)))
        self._configure_offload_message_buffer()

    async def prepare_auto_compaction(
        self,
        processor_indices: Iterable[int],
        *,
        window: ContextWindow | None = None,
        **kwargs: Any,
    ) -> None:
        """Run the selected draft processors with an optional protected window."""
        if window is not None:
            self._compaction_window = copy.deepcopy(window)
        processors = [self._processors[index] for index in processor_indices]
        await self._run_active_compression_processors(processors, **kwargs)

    def restore_compaction_state(self, draft: "SessionModelContext", *, restore_processors: bool) -> None:
        """Install draft offloads and restore only the state matching the final candidate."""
        offload_buffer, processors = draft.compaction_state()
        self._offload_message_buffer = offload_buffer
        self._configure_offload_message_buffer()
        if restore_processors:
            for original, forked in zip(self._processors or [], processors):
                if original is not forked:
                    original.load_state(copy.deepcopy(forked.save_state()))
            draft_session = draft.get_session_ref()
            if draft_session is not None and self._session_ref is not None:
                self._session_ref.update_state(draft_session.updates)
        else:
            for processor in self._processors or []:
                processor.load_state({})

    def compaction_state(self) -> tuple[OffloadMessageBuffer, tuple[ContextProcessor, ...]]:
        """Return draft-owned state for installation by the live context."""
        return self._offload_message_buffer, tuple(self._processors or [])

    async def record_compaction(self, receipt: dict[str, Any], state: ContextProcessorStateInput) -> None:
        """Record a committed receipt and emit its compression-state notification."""
        self._last_compaction = receipt
        await self._build_and_emit_compression_state(state)

    def _resolve_context_model_name(self, kwargs: dict) -> Optional[str]:
        return kwargs.get("model_name") or self._model_name

    async def _acquire_processor_lock(self, caller: str) -> None:
        """Acquire ``_processor_lock``, warning periodically while blocked.

        Args:
            caller: Short label of the acquiring operation, included in the
                warning so a stall points at who is blocked (the holder is
                then found via the surrounding log context / a stack dump).
        """
        waited = 0.0
        while True:
            try:
                await asyncio.wait_for(
                    self._processor_lock.acquire(),
                    timeout=_PROCESSOR_LOCK_WARN_INTERVAL_SECONDS,
                )
                if waited:
                    logger.warning(
                        "context %s (session %s): %s acquired the processor lock after waiting %.0fs",
                        self._context_id,
                        self._session_id,
                        caller,
                        waited,
                    )
                return
            except asyncio.TimeoutError:
                waited += _PROCESSOR_LOCK_WARN_INTERVAL_SECONDS
                logger.warning(
                    "context %s (session %s): %s has been blocked %.0fs waiting for "
                    "the processor lock; its holder may be wedged",
                    self._context_id,
                    self._session_id,
                    caller,
                    waited,
                )

    @asynccontextmanager
    async def _guarded_processor_lock(self, caller: str):
        """``async with`` wrapper around :meth:`_acquire_processor_lock`."""
        if self._compaction_uncertain:
            raise CompactionError("COMPACT_COMMIT_UNCERTAIN")
        await self._acquire_processor_lock(caller)
        try:
            yield
        finally:
            self._processor_lock.release()

    @_fw.emit_after(ContextEvents.CONTEXT_UPDATED, result_key="messages")
    async def add_messages(self, messages: BaseMessage | List[BaseMessage], **kwargs) -> List[BaseMessage]:
        if self._compaction_uncertain:
            raise CompactionError("COMPACT_COMMIT_UNCERTAIN")
        ContextUtils.validate_messages(messages)
        messages_to_add = messages if isinstance(messages, list) else [messages]
        messages_to_add = ContextUtils.ensure_context_message_ids(messages_to_add)
        kwargs.setdefault("sys_operation", self._sys_operation)

        # Active compaction wins the lock, so concurrent appends bypass passive processors and only enqueue messages.
        if self._active_compression_in_progress and self._processor_lock.locked():
            logger.info("skip passive compression because active compression is already in progress")
            retained_messages = self._message_buffer.get_back()
            self._message_buffer.add_back(messages_to_add)
            if messages_to_add:
                if self._active_compression is not None:
                    self._active_compression.appended += len(messages_to_add)
                self._mark_message_changed("append")
                self._invalidate_usage_if_append_changed_retained_prefix(retained_messages)
            return messages_to_add

        async with self._guarded_processor_lock("add_messages"):
            _, messages_to_add = await self._run_add_processors(
                messages_to_add,
                force=False,
                processor_types=None,
                **kwargs,
            )
            retained_messages = self._message_buffer.get_back()
            self._message_buffer.add_back(messages_to_add)
            if messages_to_add:
                self._mark_message_changed("append")
                self._invalidate_usage_if_append_changed_retained_prefix(retained_messages)
            return messages_to_add

    def _invalidate_usage_if_append_changed_retained_prefix(
        self,
        retained_messages_before_append: List[BaseMessage],
    ) -> None:
        """Invalidate usage only when an append also changed old context.

        A provider usage record is a cumulative baseline for the messages that
        were present at the corresponding model call.  Pure append operations
        are safe because compressor counters add the messages after that
        assistant as a tail estimate.  Context processors may rewrite the
        existing buffer, and ``max_context_message_num`` may roll the buffer
        forward after an append; both cases make the old cumulative baseline
        invalid and must retain the stale marker.
        """
        current_messages = self._message_buffer.get_back()
        if not self._retained_message_prefix_preserved(
            retained_messages_before_append,
            current_messages,
        ):
            ContextUtils.invalidate_usage_metadata(current_messages)

    @staticmethod
    def _retained_message_prefix_preserved(
        previous_messages: List[BaseMessage],
        current_messages: List[BaseMessage],
    ) -> bool:
        """Return whether the old retained messages remain an unchanged prefix."""
        if len(current_messages) < len(previous_messages):
            return False
        return all(current is previous for current, previous in zip(current_messages, previous_messages))

    async def compress_context(
        self,
        processor_types: List[str] = None,
        **kwargs,
    ) -> str | dict[str, Any]:
        # TODO(compact): Keep direct native compression on the original path.
        # if self._has_compaction_hook():
        #     return await self._compaction_coordinator.engine.compress_context(
        #         self.context_id(), self.get_session_ref(), session_id=self.session_id(),
        #         processor_types=processor_types, **kwargs,
        #     )
        return_state = bool(kwargs.pop("return_state", False))
        compression_trigger = kwargs.get("compression_trigger")
        if compression_trigger is None:
            compression_trigger = "manual"
        if self._active_compression is not None or self._processor_lock.locked():
            history_start = len(self._processor_state_recorder.history())
            logger.info("skip active compression because context processor is already running")
            await self._build_and_emit_compression_state(
                ContextProcessorStateInput(
                    operation_id=uuid.uuid4().hex,
                    status="skipped",
                    phase="active_compress",
                    trigger=compression_trigger,
                    processor=None,
                    reason="busy",
                    before_messages=self.get_messages(),
                    after_messages=None,
                    started_at=time.time(),
                    ended_at=time.time(),
                    error=None,
                    messages_to_modify=[],
                    force=True,
                    context_max=ContextUtils.resolve_context_max(
                        model_name=self._resolve_context_model_name(kwargs),
                        fallback_context_window_tokens=self._context_window_tokens,
                        model_context_window_tokens=self._model_context_window_tokens,
                    ),
                )
            )
            return self._build_active_compression_result(
                _ACTIVE_COMPRESSION_RESULT_BUSY,
                return_state,
                history_start=history_start,
            )

        # Reserve before the first await, but enable bypass appends only once we own the lock.
        self._active_compression = _ActiveCompression()
        try:
            await self._acquire_processor_lock("compress_context")
            self._active_compression_in_progress = True
            history_start = len(self._processor_state_recorder.history())
            kwargs.setdefault("sys_operation", self._sys_operation)
            offload_processors = self._select_processors(
                processor_types=processor_types,
                offload_only=True,
            )
            compression_processors = self._select_processors(
                processor_types=processor_types,
                compression_only=True,
            )
            processors = [*offload_processors, *compression_processors]
            if not processors:
                logger.info(
                    "skip active compression because no matching compact processor is available; "
                    "possible reasons: no offload/compression processor is registered on this context, "
                    "or requested processor_types do not overlap with registered compression processors; "
                    f"requested={processor_types}, "
                    f"registered={[processor.processor_type() for processor in self._processors]}"
                )
                await self._build_and_emit_compression_state(
                    ContextProcessorStateInput(
                        operation_id=uuid.uuid4().hex,
                        status="skipped",
                        phase="active_compress",
                        trigger=compression_trigger,
                        processor=None,
                        reason="no_matching_processor",
                        before_messages=self.get_messages(),
                        after_messages=None,
                        started_at=time.time(),
                        ended_at=time.time(),
                        error=None,
                        messages_to_modify=[],
                        force=True,
                        context_max=ContextUtils.resolve_context_max(
                            model_name=self._resolve_context_model_name(kwargs),
                            fallback_context_window_tokens=self._context_window_tokens,
                            model_context_window_tokens=self._model_context_window_tokens,
                        ),
                    )
                )
                return self._build_active_compression_result(
                    _ACTIVE_COMPRESSION_RESULT_NOOP,
                    return_state,
                    history_start=history_start,
                )

            changed = await self._run_active_compression_processors(
                processors,
                **kwargs,
            )
            if changed:
                logger.info("active compression finished and changed context messages")
                self._last_message_mutation = "compress"
                return self._build_active_compression_result(
                    _ACTIVE_COMPRESSION_RESULT_COMPRESSED,
                    return_state,
                    history_start=history_start,
                )
            logger.info("active compression finished without changing context messages")
            return self._build_active_compression_result(
                _ACTIVE_COMPRESSION_RESULT_NOOP,
                return_state,
                history_start=history_start,
            )
        finally:
            self._active_compression = None
            if self._active_compression_in_progress:
                self._active_compression_in_progress = False
                self._processor_lock.release()

    def pop_messages(self, size: int = 1, with_history: bool = True) -> List[BaseMessage]:
        if size is not None and size < 0:
            raise build_error(StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="pop size should be larger than 0")

        popped_messages = self._message_buffer.pop_back(size, with_history)

        if popped_messages:
            ContextUtils.invalidate_usage_metadata(self._message_buffer.get_back())
            self._mark_message_changed("remove")

        return popped_messages

    def get_messages(self, size: Optional[int] = None, with_history: bool = True) -> List[BaseMessage]:
        if size is not None and size < 0:
            raise build_error(StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="get size should be larger than 0")

        messages = self._message_buffer.get_back(size, with_history=with_history)
        return messages

    def set_messages(self, messages: List[BaseMessage], with_history: bool = True):
        ContextUtils.validate_messages(messages)
        messages = ContextUtils.ensure_context_message_ids(messages)
        active = self._active_compression
        if active is not None and self._active_compression_in_progress:
            # The operation scope follows the hook into wait_for's task, unlike task identity.
            if compression_scope.current_context_compression_operation_id() != active.operation_id:
                active.invalidated = True
            elif active.invalidated:
                return
            else:
                messages = active.merge_tail(messages, self._message_buffer)
        self._message_buffer.set_messages(messages, with_history)
        ContextUtils.invalidate_usage_metadata(self._message_buffer.get_back())
        self._mark_message_changed("replace")

    def detect_context_window_change(
        self,
        new_window: ContextWindow,
    ) -> ContextWindowChange | None:
        """
        Compare the current LLM-bound window with the previous tracked window.

        This method is an explicit KV cache diff primitive. Callers decide
        whether any KV cache management path is enabled before invoking it.
        """
        old_window = self._last_llm_bound_context_window
        self._last_llm_bound_context_window = new_window.model_copy(deep=True)
        if old_window is None:
            return None

        old_messages = old_window.get_messages()
        new_messages = new_window.get_messages()
        old_tools = old_window.get_tools()
        new_tools = new_window.get_tools()
        msg_start = first_changed_index(old_messages, new_messages)
        tools_start = first_changed_index(old_tools, new_tools)

        # Tool definitions are serialized immediately after the system prompt.
        # first_changed_index intentionally treats append-only lists as unchanged,
        # which is correct for messages but not for tools: appending a tool moves
        # every following conversation token. In that case invalidate the old
        # message suffix following the system prompt. There is no old tool index
        # to use as a legal old-window range for the appended item itself.
        tools_appended = len(new_tools) > len(old_tools) and new_tools[: len(old_tools)] == old_tools
        if tools_appended:
            first_context_message = len(old_window.system_messages)
            if first_context_message < len(old_messages):
                if msg_start is None:
                    msg_start = first_context_message
                else:
                    msg_start = min(msg_start, first_context_message)
            tools_start = None

        if msg_start is None and tools_start is None:
            return None

        return ContextWindowChange(
            old_messages=old_messages,
            old_tools=old_tools,
            msg_start=msg_start,
            msg_end=len(old_messages) if msg_start is not None else None,
            tools_start=tools_start,
            tools_end=len(old_tools) if tools_start is not None else None,
        )

    @_fw.emit_before(ContextEvents.CONTEXT_CLEARED, pass_args=False)
    async def clear_messages(self, with_history: bool = True):
        # 使用 ContextMessageBuffer.clear 真正清空底层缓冲：
        # 原先 pop_messages(len(self)) 因 len(self) 被 max_buffer_size 截断，
        # 无法清空窗口外的历史消息。
        popped_messages = self._message_buffer.clear(with_history=with_history)
        if popped_messages:
            # 直接递增修订号并将 mutation 标签置为 clear，与基线终态一致
            # （基线由 pop_messages 递增修订号后再在外层覆写标签为 clear）。
            ContextUtils.invalidate_usage_metadata(self._message_buffer.get_back())
            self._mark_message_changed("clear")
        self._offload_message_buffer = OffloadMessageBuffer()
        self._configure_offload_message_buffer()
        return

    @_fw.emit_after(ContextEvents.CONTEXT_RETRIEVED, result_key="window")
    async def get_context_window(
        self,
        system_messages: List[BaseMessage] = None,
        tools: List[ToolInfo] = None,
        window_size: Optional[int] = None,
        dialogue_round: Optional[int] = None,
        **kwargs,
    ) -> ContextWindow:
        if window_size is not None and window_size <= 0:
            raise build_error(StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="window size should be larger than 0")

        if dialogue_round is not None and dialogue_round <= 0:
            raise build_error(StatusCode.CONTEXT_EXECUTION_ERROR, error_msg="dialogue round should be larger than 0")

        async with self._guarded_processor_lock("get_context_window"):
            system_messages = (system_messages or [])[:]

            # with specific context size
            system_messages, context_messages = self._get_window_messages(system_messages, window_size, dialogue_round)

            window = ContextWindow(
                system_messages=system_messages, context_messages=context_messages, tools=tools or []
            )

            call_window_mutators = kwargs.pop("window_mutators", None) or []
            run_processors = kwargs.pop("run_processors", True)
            kwargs.update({"window_size": window_size})
            kwargs.setdefault("sys_operation", self._sys_operation)
            # TODO(compact): Automatic GET integration is deferred.
            # compaction_handled = False
            for processor in (self._processors or ()) if run_processors else ():
                # TODO(compact): Retain original processor iteration until automatic GET integration.
                # if compaction_handled and self._is_summary_processor(processor):
                #     continue
                operation_id = None
                started_at = None
                before_messages = None
                started_emitted = False
                try:
                    if await processor.trigger_get_context_window(self, window):
                        # TODO(compact): Do not intercept native automatic GET compression yet.
                        # if self._has_compaction_hook() and self._is_summary_processor(processor):
                        #     await self._intercept_auto_compaction([], window=window, **kwargs)
                        #     window.system_messages, window.context_messages = self._get_window_messages(
                        #         window.system_messages, window_size, dialogue_round,
                        #     )
                        #     compaction_handled = True
                        #     continue
                        logger.info(f"trigger context processor {processor.processor_type()} on GET")
                        operation_id = uuid.uuid4().hex
                        started_at = time.time()
                        before_messages = list(window.context_messages)
                        context_max = ContextUtils.resolve_context_max(
                            model_name=self._resolve_context_model_name(kwargs),
                            fallback_context_window_tokens=self._context_window_tokens,
                            model_context_window_tokens=self._model_context_window_tokens,
                        )
                        await self._build_and_emit_compression_state(
                            ContextProcessorStateInput(
                                operation_id=operation_id,
                                status="started",
                                phase="get_context_window",
                                trigger="passive",
                                processor=processor,
                                reason="processor_triggered",
                                before_messages=before_messages,
                                after_messages=None,
                                started_at=started_at,
                                ended_at=None,
                                error=None,
                                messages_to_modify=[],
                                force=False,
                                context_max=context_max,
                            )
                        )
                        started_emitted = True
                        with context_compression_operation(operation_id):
                            event, window = await asyncio.wait_for(
                                processor.on_get_context_window(self, window, **kwargs),
                                timeout=self._compression_timeout,
                            )
                        status = "completed" if event is not None else "noop"
                        await self._build_and_emit_compression_state(
                            ContextProcessorStateInput(
                                operation_id=operation_id,
                                status=status,
                                phase="get_context_window",
                                trigger="passive",
                                processor=processor,
                                reason="processor_completed" if event is not None else "processor_noop",
                                before_messages=before_messages,
                                after_messages=list(window.context_messages),
                                started_at=started_at,
                                ended_at=time.time(),
                                error=None,
                                messages_to_modify=list(getattr(event, "messages_to_modify", []) or []),
                                force=False,
                                context_max=context_max,
                                compact_summary=str(getattr(event, "compact_summary", "") or ""),
                                compression_usage=getattr(event, "compression_usage", None),
                            )
                        )
                # TODO(compact): The legacy processor error policy remains active.
                # except CompactionError:
                # raise
                except asyncio.CancelledError as cancelled:
                    if started_emitted:
                        await self._build_and_emit_processor_cancelled_state(
                            operation_id=operation_id,
                            phase="get_context_window",
                            trigger="passive",
                            processor=processor,
                            before_messages=before_messages or list(window.context_messages),
                            after_messages=list(window.context_messages),
                            started_at=started_at,
                            force=False,
                            context_max=ContextUtils.resolve_context_max(
                                model_name=self._resolve_context_model_name(kwargs),
                                fallback_context_window_tokens=self._context_window_tokens,
                                model_context_window_tokens=self._model_context_window_tokens,
                            ),
                        )
                    raise cancelled
                except Exception as e:
                    await self._build_and_emit_compression_state(
                        ContextProcessorStateInput(
                            operation_id=operation_id or uuid.uuid4().hex,
                            status="failed",
                            phase="get_context_window",
                            trigger="passive",
                            processor=processor,
                            reason="processor_error",
                            before_messages=before_messages or list(window.context_messages),
                            after_messages=list(window.context_messages),
                            started_at=started_at or time.time(),
                            ended_at=time.time(),
                            error=str(e),
                            messages_to_modify=[],
                            force=False,
                            context_max=ContextUtils.resolve_context_max(
                                model_name=self._resolve_context_model_name(kwargs),
                                fallback_context_window_tokens=self._context_window_tokens,
                                model_context_window_tokens=self._model_context_window_tokens,
                            ),
                        )
                    )
                    logger.warning(
                        f"Failed to process GET messages by using processor {processor.processor_type()},"
                        f"reason: {str(e)}"
                    )

            ContextUtils.validate_and_fix_context_window(window)
            window_mutators = [*self._window_mutators, *call_window_mutators]
            for mutator in window_mutators:
                try:
                    window = await mutator(self, window)
                except Exception as e:
                    logger.warning(
                        f"Failed to mutate context window before KV release by using {mutator}, reason: {str(e)}"
                    )
            ContextUtils.validate_and_fix_context_window(window)
            window.statistic = self._stat_context_window(window)
            return window

    def _get_window_messages(
        self,
        system_messages: List[BaseMessage],
        window_size: Optional[int] = None,
        dialogue_round: Optional[int] = None,
    ) -> Tuple[List[BaseMessage], List[BaseMessage]]:
        if dialogue_round is not None or self._default_dialogue_round is not None:
            dialogue_round = dialogue_round if dialogue_round is not None else self._default_dialogue_round
            context_messages = self._message_buffer.get_back()
            round_index = ContextUtils.find_last_n_dialogue_round(context_messages, dialogue_round)
            if round_index >= 0:
                context_messages = context_messages[round_index:]
        else:
            context_messages = self._message_buffer.get_back()

        # with specific context size
        if window_size is not None or self._default_window_size is not None:
            window_size = window_size if window_size is not None else self._default_window_size

            system_messages_size = min(len(system_messages), window_size)
            system_messages = system_messages[-system_messages_size:]

            context_messages_size = window_size - system_messages_size
            context_messages = context_messages[-context_messages_size:] if context_messages_size > 0 else []

        return system_messages, context_messages

    def statistic(self) -> ContextStats:
        messages = self.get_messages()
        stat = ContextStats()
        self._stat_messages(stat, messages)
        return stat

    def _stat_context_window(self, context_window: ContextWindow) -> ContextStats:
        messages = context_window.get_messages()
        tools = context_window.get_tools()
        stat = ContextStats()
        usage_baseline_used = self._stat_messages(stat, messages)
        # Provider input_tokens already covers the tool definitions sent with
        # the request. Keep tool_tokens visible, but do not add them to the
        # cumulative total a second time.
        self._stat_tools(stat, tools, add_to_total=not usage_baseline_used)
        stat.total_dialogues = len(ContextUtils.find_all_dialogue_round(messages))
        return stat

    def _count_tool_tokens(self, tool_info: ToolInfo) -> int:
        """
        Calculate token count for a single tool, using two-level priority:
        1. Use _token_counter (if available)
        2. Fallback: text string length / 3
        """
        # Priority 1: Use _token_counter
        if self._token_counter is not None:
            return self._token_counter.count_tools([tool_info])

        # Priority 2: Fallback - estimate based on text string length / 3
        # Calculate text length of tool name + description + parameters
        text_content = f"{tool_info.name or ''} {tool_info.description or ''}"
        if tool_info.parameters:
            # Convert parameters dict to string for estimation
            text_content += json.dumps(tool_info.parameters, ensure_ascii=False)
        return len(text_content) // 3

    def _stat_tools(self, stat: ContextStats, tools: List[ToolInfo], *, add_to_total: bool = True):
        stat.tools = len(tools)
        for t in tools:
            stat.tool_tokens += self._count_tool_tokens(t)
        if add_to_total:
            stat.total_tokens += stat.tool_tokens

    def _count_single_message_tokens(self, message: BaseMessage) -> int:
        """
        Calculate token count for a single message (without usage_metadata):
        1. Use _token_counter (if available)
        2. Fallback: text string length / 3
        """
        if self._token_counter is not None:
            return self._token_counter.count_messages([message])

        content = message.content
        if isinstance(content, str):
            return len(content) // 3
        elif isinstance(content, list):
            total = 0
            for part in content:
                if isinstance(part, str):
                    total += len(part) // 3
                elif isinstance(part, dict) and "text" in part:
                    total += len(part["text"]) // 3
            return total
        return 0

    def _get_last_assistant_usage_tokens(self, messages: List[BaseMessage]) -> Optional[int]:
        """
        Get cumulative input token count from the usage_metadata of the last AssistantMessage.
        ``total_tokens`` includes output tokens and must not be used as the context
        input size.

        Returns:
            input_tokens value (cumulative input tokens), or None if not available
        """
        # Search backwards for the last AssistantMessage
        for msg in reversed(messages):
            if ContextUtils.has_valid_usage_metadata(msg):
                usage = msg.usage_metadata
                if usage.input_tokens > 0:
                    return usage.input_tokens
        return None

    def _stat_messages(self, stat: ContextStats, messages: List[BaseMessage]) -> bool:
        stat.total_messages = len(messages)
        stat.total_dialogues = len(ContextUtils.find_all_dialogue_round(messages))
        for msg in messages:
            if msg.role == "assistant":
                stat.assistant_messages += 1
            elif msg.role == "user":
                stat.user_messages += 1
            elif msg.role == "system":
                stat.system_messages += 1
            elif msg.role == "tool":
                stat.tool_messages += 1

        # Priority 1: Get cumulative tokens from usage_metadata of the last AssistantMessage
        usage_tokens = self._get_last_assistant_usage_tokens(messages)

        if usage_tokens is not None:
            # usage_metadata.input_tokens is cumulative for entire conversation input, use directly
            stat.total_tokens = usage_tokens
            return True

        # Priority 2/3: Count tokens message by message (TiktokenCounter or fallback)
        for msg in messages:
            msg_tokens = self._count_single_message_tokens(msg)
            if msg.role == "assistant":
                stat.assistant_message_tokens += msg_tokens
            elif msg.role == "user":
                stat.user_message_tokens += msg_tokens
            elif msg.role == "system":
                stat.system_message_tokens += msg_tokens
            elif msg.role == "tool":
                stat.tool_message_tokens += msg_tokens

        stat.total_tokens += (
            stat.assistant_message_tokens
            + stat.user_message_tokens
            + stat.system_message_tokens
            + stat.tool_message_tokens
        )
        return False

    def token_counter(self) -> TokenCounter:
        return self._token_counter

    def message_revision(self) -> int:
        """Return the monotonic revision of the retained context messages."""
        return self._message_revision

    def _mark_message_changed(self, kind: str) -> None:
        if self._active_compression is not None and self._active_compression_in_progress and kind in (
            "remove", "clear", "load"
        ):
            # A stale snapshot may itself contain the removed messages, even after a reread.
            self._active_compression.invalidated = True
        self._message_revision += 1
        self._last_message_mutation = kind

    def build_context_usage_report(
        self,
        context_window: ContextWindow,
        *,
        system_prompt_sections: Iterable[tuple[Any, str] | tuple[Any, str, str]] | None = None,
        model: str | None = None,
        provider: str | None = None,
        deployment: str | None = None,
        context_snapshot_id: str | None = None,
        attribution: dict[str, Any] | None = None,
    ) -> ContextWindowTokenReport:
        """Build or reuse the local token report for a final ContextWindow.

        Context processors and window mutators run before this method.  The
        report cache only skips tokenizer calls; it never skips final-window
        assembly or context processors.  The returned report contains copied
        Pydantic values and can safely be retained by one model-call request
        while this SessionModelContext moves on to a later window.
        """
        from openjiuwen.core.context_engine.usage.analyzer import ContextUsageAnalyzer

        frozen_sections = tuple(system_prompt_sections or ())
        signatures = self._usage_component_signatures(context_window, frozen_sections)
        attribution = dict(attribution or {})
        context_owner_id = str(attribution.get("context_owner_id") or self._usage_owner_id)
        attribution["context_owner_id"] = context_owner_id
        resolved_model = model or self._model_name or ""
        measurement_counter = self._token_counter
        if measurement_counter is None:
            # ContextEngine normally installs a selector-backed counter.  A
            # custom ModelContext may still omit one; usage telemetry must
            # remain available with an explicitly estimated fallback.
            from openjiuwen.core.context_engine.token.string_length_counter import StringLengthCounter

            measurement_counter = StringLengthCounter(model=resolved_model, fallback_reason="counter_unavailable")
        cache_identity = ":".join(
            (
                context_owner_id,
                resolved_model,
                provider or "",
                deployment or "",
                type(measurement_counter).__name__,
                str(getattr(measurement_counter, "measurement_tokenizer", None) or ""),
                str(self.context_window_tokens()),
                json.dumps(signatures, ensure_ascii=False, sort_keys=True),
            )
        )
        cache_key = hashlib.sha256(cache_identity.encode("utf-8")).hexdigest()
        previous = self._last_usage_report
        changes = self._usage_context_changes(previous, signatures)
        component_revisions = self._update_usage_component_revisions(previous, signatures)
        snapshot_id = context_snapshot_id or uuid.uuid4().hex

        cached = self._usage_report_cache.get(cache_key)
        if cached is not None:
            report = cached.model_copy(
                deep=True,
                update={
                    "context_snapshot_id": snapshot_id,
                    "message_revision": self._message_revision,
                    "component_signatures": signatures,
                    "context_stats": context_window.statistic.model_copy(deep=True),
                    "context_owner_id": context_owner_id,
                    "product_session_id": attribution.get("product_session_id"),
                    "execution_session_id": attribution.get("execution_session_id") or self._session_id,
                    "agent_id": attribution.get("agent_id"),
                    "team_id": attribution.get("team_id"),
                    "member_name": attribution.get("member_name"),
                    "invocation_id": attribution.get("invocation_id"),
                    "parent_invocation_id": attribution.get("parent_invocation_id"),
                    "delegation_id": attribution.get("delegation_id"),
                    "agent_path": list(attribution.get("agent_path") or []),
                    "depth": int(attribution.get("depth") or 0),
                    "cache_identity": attribution.get("cache_identity"),
                    "parent_cache_identity": attribution.get("parent_cache_identity"),
                    "cache_mode": attribution.get("cache_mode"),
                    "cache_scope": attribution.get("cache_scope"),
                    "prompt_revision": component_revisions["system_prompt"],
                    "skills_revision": component_revisions["skills"],
                    "attachment_revision": component_revisions["attachments"],
                    "tools_signature": signatures["tools"],
                    "tokenizer_identity": str(getattr(measurement_counter, "measurement_tokenizer", None) or ""),
                    "context_changes": changes,
                    "measurement_cache": {
                        "hit": "full",
                        "reused_parts": sorted(
                            name for name, part in cached.parts.items() if part.source != "not_reported"
                        ),
                        "recomputed_parts": [],
                        "message_revision": self._message_revision,
                        "measurement_version": cached.measurement.measurement_version,
                    },
                },
            )
            report.context_window.context_snapshot_id = snapshot_id
            self._last_usage_report = report
            return report

        cache_info: dict[str, Any] = {}
        snapshot = ContextUsageAnalyzer(
            measurement_counter,
            model=resolved_model,
            context_window_limit=self.context_window_tokens(),
        ).analyze(
            context_window,
            request_id="",
            session_id=self._session_id,
            phase="pre_call",
            provider=provider,
            provider_input_tokens=None,
            system_prompt_sections=frozen_sections or None,
            deployment=deployment,
            measurement_cache=self._usage_measurement_cache,
            measurement_cache_info=cache_info,
            context_snapshot_id=snapshot_id,
            context_changes=changes,
            attribution=attribution,
        )
        report = ContextWindowTokenReport(
            context_snapshot_id=snapshot_id,
            context_id=self._context_id,
            session_id=self._session_id,
            product_session_id=attribution.get("product_session_id"),
            execution_session_id=attribution.get("execution_session_id") or self._session_id,
            context_owner_id=context_owner_id,
            agent_id=attribution.get("agent_id"),
            team_id=attribution.get("team_id"),
            member_name=attribution.get("member_name"),
            invocation_id=attribution.get("invocation_id"),
            parent_invocation_id=attribution.get("parent_invocation_id"),
            delegation_id=attribution.get("delegation_id"),
            agent_path=list(attribution.get("agent_path") or []),
            depth=int(attribution.get("depth") or 0),
            cache_identity=attribution.get("cache_identity"),
            parent_cache_identity=attribution.get("parent_cache_identity"),
            cache_mode=attribution.get("cache_mode"),
            cache_scope=attribution.get("cache_scope"),
            message_revision=self._message_revision,
            prompt_revision=component_revisions["system_prompt"],
            skills_revision=component_revisions["skills"],
            attachment_revision=component_revisions["attachments"],
            tools_signature=signatures["tools"],
            tokenizer_identity=str(getattr(measurement_counter, "measurement_tokenizer", None) or ""),
            component_signatures=signatures,
            context_window=snapshot.context_window,
            parts=snapshot.parts,
            context_stats=context_window.statistic.model_copy(deep=True),
            measurement=snapshot.measurement,
            context_changes=changes,
            measurement_cache={
                **snapshot.measurement_cache,
                "message_revision": self._message_revision,
                "measurement_version": snapshot.measurement.measurement_version,
            },
        )
        self._usage_report_cache[cache_key] = report.model_copy(deep=True)
        if len(self._usage_report_cache) > 32:
            self._usage_report_cache.pop(next(iter(self._usage_report_cache)))
        self._last_usage_report = report
        if len(self._usage_measurement_cache) > 512:
            for key in list(self._usage_measurement_cache)[:128]:
                self._usage_measurement_cache.pop(key, None)
        return report

    def set_context_usage_owner(self, context_owner_id: str) -> None:
        """Set the default namespace for this context's local usage cache."""
        if isinstance(context_owner_id, str) and context_owner_id.strip():
            self._usage_owner_id = context_owner_id.strip()

    def _update_usage_component_revisions(
        self,
        previous: ContextWindowTokenReport | None,
        signatures: dict[str, str],
    ) -> dict[str, int]:
        for name in self._usage_component_revisions:
            if previous is None or previous.component_signatures.get(name) != signatures.get(name):
                self._usage_component_revisions[name] += 1
        return dict(self._usage_component_revisions)

    def _usage_component_signatures(
        self,
        context_window: ContextWindow,
        system_prompt_sections: tuple[tuple[Any, str] | tuple[Any, str, str], ...],
    ) -> dict[str, str]:
        attachment_messages: list[Any] = []
        ordinary_messages: list[Any] = []
        for message in context_window.context_messages:
            metadata = getattr(message, "metadata", {}) or {}
            if metadata.get("_context_usage_category") is not None:
                attachment_messages.append(message)
            else:
                ordinary_messages.append(message)
        return {
            "system_prompt": self._usage_signature(
                {"messages": context_window.system_messages, "sections": system_prompt_sections}
            ),
            "skills": self._usage_signature(
                [
                    section
                    for section in system_prompt_sections
                    if str(getattr(section[0], "value", section[0])) == "skills"
                ]
            ),
            "attachments": self._usage_signature(attachment_messages),
            "tools": self._usage_signature(context_window.tools),
            "messages": self._usage_signature(ordinary_messages),
        }

    @classmethod
    def _usage_signature(cls, value: Any) -> str:
        payload = json.dumps(cls._usage_canonicalize(value), ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @classmethod
    def _usage_canonicalize(cls, value: Any) -> Any:
        if hasattr(value, "model_dump"):
            return cls._usage_canonicalize(value.model_dump(mode="json"))
        if isinstance(value, dict):
            return {
                str(key): cls._usage_canonicalize(item)
                for key, item in sorted(value.items(), key=lambda item: str(item[0]))
            }
        if isinstance(value, (list, tuple)):
            return [cls._usage_canonicalize(item) for item in value]
        if isinstance(value, set):
            return sorted(cls._usage_canonicalize(item) for item in value)
        return value

    def _usage_context_changes(
        self,
        previous: ContextWindowTokenReport | None,
        signatures: dict[str, str],
    ) -> dict[str, Any]:
        if previous is None:
            event = "initial"
            changed = {name: False for name in ("system_prompt", "skills", "attachments", "tools")}
        else:
            old = previous.component_signatures
            changed = {
                name: old.get(name) != signatures.get(name)
                for name in ("system_prompt", "skills", "attachments", "tools")
            }
            event = self._last_message_mutation if old.get("messages") != signatures.get("messages") else "unchanged"
            if event == "initial":
                event = "replace"
        return {
            "message_event": event,
            "system_prompt_changed": changed["system_prompt"],
            "skills_changed": changed["skills"],
            "attachments_changed": changed["attachments"],
            "tools_changed": changed["tools"],
            "stable_prefix_changed": any(changed.values()),
        }

    def _has_compaction_hook(self) -> bool:
        return self._compaction_coordinator is not None and self._compaction_coordinator.hook is not None

    @staticmethod
    def _is_summary_processor(processor) -> bool:
        return ContextUtils.is_compression_processor(processor) and processor.processor_type() not in (
            "MicroCompactProcessor",
            "SymphonyRetrievalCompactProcessor",
        )

    async def _intercept_auto_compaction(self, pending, *, window=None, **kwargs) -> bool:
        """Reserved ADD/GET bridge; native call sites are deliberately disabled."""
        coordinator = self._compaction_coordinator
        source = [*self.get_messages(), *pending]
        indices = []
        for index, processor in enumerate(self._processors or []):
            if not self._is_summary_processor(processor):
                continue
            if window is not None:
                eligible = await processor.trigger_get_context_window(self, window, **kwargs)
            else:
                eligible = await processor.trigger_add_messages(self, pending, **kwargs)
            if eligible:
                indices.append(index)

        async def prepare(draft):
            await draft.prepare_auto_compaction(indices, window=window, **kwargs)

        async def persist():
            session = self.get_session_ref()
            if session is not None:
                await coordinator.engine.save_contexts(session, context_ids=[self.context_id()])
                await session.commit()

        try:
            result = await coordinator.run(
                self,
                "auto",
                None,
                prepare,
                messages=source,
                persist=persist,
                processor_types=[self._processors[index].processor_type() for index in indices],
            )
        except CompactionError as error:
            raise error
        except Exception as error:
            raise CompactionError("COMPACT_EXECUTION_FAILED") from error
        return isinstance(result, CompactionCandidate)

    async def _run_add_processors(
        self,
        messages_to_add: List[BaseMessage],
        *,
        force: bool,
        processor_types: List[str] = None,
        compression_only: bool = False,
        **kwargs,
    ) -> Tuple[bool, List[BaseMessage]]:
        processors = self._select_processors(
            processor_types=processor_types,
            compression_only=compression_only,
        )
        changed = False
        # TODO(compact): Automatic ADD integration is deferred.
        # compaction_handled = False
        for processor in processors:
            # TODO(compact): Retain original processor iteration until automatic ADD integration.
            # if compaction_handled and self._is_summary_processor(processor):
            #     continue
            operation_id = None
            started_at = None
            before_messages = None
            started_emitted = False
            phase = "active_compress" if force else "add_messages"
            trigger = kwargs.get("compression_trigger")
            if trigger is None:
                trigger = "manual" if force else "passive"
            try:
                should_run = force or await processor.trigger_add_messages(self, messages_to_add, **kwargs)
                if should_run:
                    # TODO(compact): Do not intercept native automatic ADD compression yet.
                    # if self._has_compaction_hook() and self._is_summary_processor(processor):
                    #     installed = await self._intercept_auto_compaction(messages_to_add, **kwargs)
                    #     if installed:
                    #         messages_to_add = []
                    #         changed = True
                    #         compaction_handled = True
                    #         continue
                    logger.info(
                        f"{'force trigger' if force else 'trigger'} "
                        f"context processor {processor.processor_type()} on ADD"
                    )
                    operation_id = uuid.uuid4().hex
                    started_at = time.time()
                    before_messages = self.get_messages() + messages_to_add
                    context_max = ContextUtils.resolve_context_max(
                        model_name=self._resolve_context_model_name(kwargs),
                        fallback_context_window_tokens=self._context_window_tokens,
                        model_context_window_tokens=self._model_context_window_tokens,
                    )
                    await self._build_and_emit_compression_state(
                        ContextProcessorStateInput(
                            operation_id=operation_id,
                            status="started",
                            phase=phase,
                            trigger=trigger,
                            processor=processor,
                            reason="processor_triggered",
                            before_messages=before_messages,
                            after_messages=None,
                            started_at=started_at,
                            ended_at=None,
                            error=None,
                            messages_to_modify=[],
                            force=force,
                            context_max=context_max,
                        )
                    )
                    started_emitted = True
                    with context_compression_operation(operation_id):
                        event, messages_to_add = await asyncio.wait_for(
                            processor.on_add_messages(
                                self,
                                messages_to_add,
                                force=force,
                                **kwargs,
                            ),
                            timeout=self._compression_timeout,
                        )
                    after_messages = self.get_messages() + messages_to_add
                    status = "completed" if event is not None else "noop"
                    await self._build_and_emit_compression_state(
                        ContextProcessorStateInput(
                            operation_id=operation_id,
                            status=status,
                            phase=phase,
                            trigger=trigger,
                            processor=processor,
                            reason="processor_completed" if event is not None else "processor_noop",
                            before_messages=before_messages,
                            after_messages=after_messages,
                            started_at=started_at,
                            ended_at=time.time(),
                            error=None,
                            messages_to_modify=list(getattr(event, "messages_to_modify", []) or []),
                            force=force,
                            context_max=context_max,
                            compact_summary=str(getattr(event, "compact_summary", "") or ""),
                            compression_usage=getattr(event, "compression_usage", None),
                        )
                    )
                    if event is not None:
                        changed = True
            # TODO(compact): The legacy processor error policy remains active.
            # except CompactionError:
            # raise
            except asyncio.CancelledError as cancelled:
                if started_emitted:
                    await self._build_and_emit_processor_cancelled_state(
                        operation_id=operation_id,
                        phase=phase,
                        trigger=trigger,
                        processor=processor,
                        before_messages=before_messages or self.get_messages() + messages_to_add,
                        after_messages=self.get_messages() + messages_to_add,
                        started_at=started_at,
                        force=force,
                        context_max=ContextUtils.resolve_context_max(
                            model_name=self._resolve_context_model_name(kwargs),
                            fallback_context_window_tokens=self._context_window_tokens,
                            model_context_window_tokens=self._model_context_window_tokens,
                        ),
                    )
                raise cancelled
            except Exception as e:
                await self._build_and_emit_compression_state(
                    ContextProcessorStateInput(
                        operation_id=operation_id or uuid.uuid4().hex,
                        status="failed",
                        phase=phase,
                        trigger=trigger,
                        processor=processor,
                        reason="processor_error",
                        before_messages=before_messages or self.get_messages() + messages_to_add,
                        after_messages=self.get_messages() + messages_to_add,
                        started_at=started_at or time.time(),
                        ended_at=time.time(),
                        error=str(e),
                        messages_to_modify=[],
                        force=force,
                        context_max=ContextUtils.resolve_context_max(
                            model_name=self._resolve_context_model_name(kwargs),
                            fallback_context_window_tokens=self._context_window_tokens,
                            model_context_window_tokens=self._model_context_window_tokens,
                        ),
                    )
                )
                logger.warning(
                    f"Failed to process ADD messages by using processor {processor.processor_type()},reason: {str(e)}"
                )
        return changed, messages_to_add

    async def _run_active_compression_processors(
        self,
        processors: List[ContextProcessor],
        **kwargs,
    ) -> bool:
        changed = False
        window = ContextWindow()
        if self._compaction_window is not None:
            window.system_messages = list(self._compaction_window.system_messages)
            window.tools = list(self._compaction_window.tools)
        trigger = kwargs.get("compression_trigger")
        if trigger is None:
            trigger = "manual"
        for processor in processors:
            if self._active_compression is not None:
                if self._active_compression.invalidated:
                    break
                self._active_compression.appended = 0
            # A skipped trigger or state callback may have yielded since the preceding snapshot.
            window.context_messages = self.get_messages()
            operation_id = uuid.uuid4().hex
            started_at = None
            before_messages = list(window.context_messages)
            started_emitted = False
            use_window_hook = self._processor_overrides_get_context_window(processor)
            try:
                if use_window_hook and (
                    ContextUtils.is_offload_processor(processor) or processor.processor_type() == "DialogueCompressor"
                ):
                    if not await processor.trigger_get_context_window(self, window, **kwargs):
                        logger.info(
                            "skip active processor %s because trigger conditions are not met",
                            processor.processor_type(),
                        )
                        continue
                logger.info(
                    "force trigger context processor %s on %s",
                    processor.processor_type(),
                    "GET" if use_window_hook else "ADD",
                )
                started_at = time.time()
                context_max = ContextUtils.resolve_context_max(
                    model_name=self._resolve_context_model_name(kwargs),
                    fallback_context_window_tokens=self._context_window_tokens,
                    model_context_window_tokens=self._model_context_window_tokens,
                )
                await self._build_and_emit_compression_state(
                    ContextProcessorStateInput(
                        operation_id=operation_id,
                        status="started",
                        phase="active_compress",
                        trigger=trigger,
                        processor=processor,
                        reason="processor_triggered",
                        before_messages=before_messages,
                        after_messages=None,
                        started_at=started_at,
                        ended_at=None,
                        error=None,
                        messages_to_modify=[],
                        force=True,
                        context_max=context_max,
                    )
                )
                started_emitted = True

                if self._active_compression is not None:
                    self._active_compression.operation_id = operation_id
                with context_compression_operation(operation_id):
                    if use_window_hook:
                        event, window = await asyncio.wait_for(
                            processor.on_get_context_window(
                                self,
                                window,
                                force=True,
                                **kwargs,
                            ),
                            timeout=self._compression_timeout,
                        )
                        if event is not None:
                            ContextUtils.validate_and_fix_context_window(window)
                            self.set_messages(window.context_messages)
                    else:
                        event, _ = await asyncio.wait_for(
                            processor.on_add_messages(
                                self,
                                [],
                                force=True,
                                **kwargs,
                            ),
                            timeout=self._compression_timeout,
                        )
                if self._active_compression is not None and self._active_compression.invalidated:
                    event = None
                window.context_messages = self.get_messages()
                await self._build_and_emit_compression_state(
                    ContextProcessorStateInput(
                        operation_id=operation_id,
                        status="completed" if event is not None else "noop",
                        phase="active_compress",
                        trigger=trigger,
                        processor=processor,
                        reason="processor_completed" if event is not None else "processor_noop",
                        before_messages=before_messages,
                        after_messages=window.context_messages,
                        started_at=started_at,
                        ended_at=time.time(),
                        error=None,
                        messages_to_modify=list(getattr(event, "messages_to_modify", []) or []),
                        force=True,
                        context_max=context_max,
                        compact_summary=str(getattr(event, "compact_summary", "") or ""),
                        compression_usage=getattr(event, "compression_usage", None),
                    )
                )
                if event is not None:
                    changed = True
            except asyncio.CancelledError:
                if started_emitted:
                    await self._build_and_emit_processor_cancelled_state(
                        operation_id=operation_id,
                        phase="active_compress",
                        trigger=trigger,
                        processor=processor,
                        before_messages=before_messages,
                        after_messages=self.get_messages(),
                        started_at=started_at,
                        force=True,
                        context_max=ContextUtils.resolve_context_max(
                            model_name=self._resolve_context_model_name(kwargs),
                            fallback_context_window_tokens=self._context_window_tokens,
                            model_context_window_tokens=self._model_context_window_tokens,
                        ),
                    )
                raise
            except Exception as e:
                if self._compaction_draft:
                    raise e
                await self._build_and_emit_compression_state(
                    ContextProcessorStateInput(
                        operation_id=operation_id,
                        status="failed",
                        phase="active_compress",
                        trigger=trigger,
                        processor=processor,
                        reason="processor_error",
                        before_messages=before_messages,
                        after_messages=self.get_messages(),
                        started_at=started_at or time.time(),
                        ended_at=time.time(),
                        error=str(e),
                        messages_to_modify=[],
                        force=True,
                        context_max=ContextUtils.resolve_context_max(
                            model_name=self._resolve_context_model_name(kwargs),
                            fallback_context_window_tokens=self._context_window_tokens,
                            model_context_window_tokens=self._model_context_window_tokens,
                        ),
                    )
                )
                logger.warning(
                    "Failed to actively compress context by using processor %s, reason: %s",
                    processor.processor_type(),
                    str(e),
                )
        return changed

    @staticmethod
    def _processor_overrides_get_context_window(processor: ContextProcessor) -> bool:
        return type(processor).on_get_context_window is not ContextProcessor.on_get_context_window

    async def _build_and_emit_compression_state(
        self,
        state_input: ContextProcessorStateInput,
    ) -> None:
        if self._compaction_draft:
            return
        if state_input.status == "completed":
            summary_operation = state_input.reason == "compaction_committed" or (
                state_input.processor is not None and self._is_summary_processor(state_input.processor)
            )
            after_messages = state_input.after_messages
            if summary_operation and after_messages is not None and state_input.before_messages != after_messages:
                self.summary_compaction_id = state_input.operation_id
        state = self._processor_state_recorder.build_state(state_input)
        await self._processor_state_recorder.emit(self, state)

    def _resolve_cancelled_state(self) -> tuple[str, str, Optional[str]]:
        """Map a cancellation origin to ``(status, reason, error)``.

        A host or SDK entry point marks pause/cancel before cancelling; an
        unmarked cancellation keeps the legacy ``failed`` state so existing
        consumers see no behaviour change.
        """
        cause = resolve_cancellation_cause(self.session_id())
        if cause is CancellationCause.PAUSE:
            return "paused", "user_pause", None
        if cause is CancellationCause.CANCEL:
            return "cancelled", "user_cancel", None
        return "failed", "processor_cancelled", "cancelled"

    async def _build_and_emit_processor_cancelled_state(
        self,
        *,
        operation_id: str,
        phase: str,
        trigger: str,
        processor: ContextProcessor,
        before_messages: list[BaseMessage],
        after_messages: list[BaseMessage],
        started_at: float,
        force: bool,
        context_max: Optional[int],
    ) -> None:
        status, reason, error = self._resolve_cancelled_state()
        await self._build_and_emit_compression_state(
            ContextProcessorStateInput(
                operation_id=operation_id,
                status=status,
                phase=phase,
                trigger=trigger,
                processor=processor,
                reason=reason,
                before_messages=before_messages,
                after_messages=after_messages,
                started_at=started_at,
                ended_at=time.time(),
                error=error,
                messages_to_modify=[],
                force=force,
                context_max=context_max,
            )
        )

    def _build_active_compression_result(
        self,
        result: str,
        include_state: bool,
        *,
        history_start: int = 0,
    ) -> str | dict[str, Any]:
        if not include_state:
            return result
        history = self._processor_state_recorder.history()
        active_history = history[history_start:] if history_start > 0 else history
        state = self._select_active_compression_result_state(active_history)
        payload: dict[str, Any] = {"result": result}
        if isinstance(state, dict):
            payload["state"] = state
            compact_summary = state.get("compact_summary")
            if isinstance(compact_summary, str) and compact_summary:
                payload["compact_summary"] = compact_summary
        return payload

    @staticmethod
    def _select_active_compression_result_state(
        history: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        for state in reversed(history):
            compact_summary = state.get("compact_summary")
            if state.get("status") == "completed" and isinstance(compact_summary, str) and compact_summary:
                return state
        return history[-1] if history else None

    def _select_processors(
        self,
        *,
        processor_types: List[str] = None,
        compression_only: bool = False,
        offload_only: bool = False,
    ) -> List[ContextProcessor]:
        processors = list(self._processors or [])
        if processor_types is not None:
            processor_types = set(processor_types)
            processors = [processor for processor in processors if processor.processor_type() in processor_types]
        if offload_only:
            processors = [processor for processor in processors if ContextUtils.is_offload_processor(processor)]
        if compression_only:
            processors = [processor for processor in processors if ContextUtils.is_compression_processor(processor)]
        return processors

    def offload_messages(self, offload_handle: str, messages: List[BaseMessage]):
        self._offload_message_buffer.offload(offload_handle, "in_memory", messages)

    def save_state(self) -> Dict[str, Any]:
        state = {
            "messages": self._message_buffer.get_back(),
            "offload_messages": self._offload_message_buffer.get_all(),
            "last_context_window_access_at": self._last_context_window_access_at,
        }
        if self.summary_compaction_id is not None:
            state["summary_compaction_id"] = self.summary_compaction_id
        return state

    def load_state(self, state: Dict[str, Any]):
        context_state = state.get(self._context_id, {})
        operation_id = context_state.get("summary_compaction_id")
        self.summary_compaction_id = operation_id if isinstance(operation_id, str) else None
        messages = context_state.get("messages", [])
        ContextUtils.validate_messages(messages)
        messages = ContextUtils.ensure_context_message_ids(messages)
        previous_messages = self._message_buffer.get_back()
        self._message_buffer.rebulid(messages)  # codespell:ignore rebulid
        if previous_messages != messages:
            self._mark_message_changed("load")
            # A restored context starts a new report lifecycle.  Retaining a
            # report keyed by identical message content would incorrectly
            # make a post-load window look like the pre-load snapshot.
            self._usage_report_cache.clear()
            self._last_usage_report = None
            ContextUtils.invalidate_usage_metadata(self._message_buffer.get_back())
        last_access_at = context_state.get("last_context_window_access_at")
        self._last_context_window_access_at = (
            float(last_access_at) if isinstance(last_access_at, (int, float)) else None
        )
        offload_messages = context_state.get("offload_messages")
        self._offload_message_buffer = OffloadMessageBuffer()
        if offload_messages:
            for _, msg_list in offload_messages.items():
                ContextUtils.validate_messages(msg_list)
            self._offload_message_buffer = OffloadMessageBuffer(offload_messages)
        self._configure_offload_message_buffer()
        self._compaction_uncertain = False
