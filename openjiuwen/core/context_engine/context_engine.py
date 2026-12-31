# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import functools
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional, Set, Tuple

from pydantic import BaseModel

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import LogEventType, context_engine_logger
from openjiuwen.core.context_engine.base import ContextWindow, ModelContext
from openjiuwen.core.context_engine.compaction import (
    CompactionDecision,
    CompactionError,
    CompactionHook,
    CompactionTrigger,
)
from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.context_engine.context.context_utils import ContextUtils
from openjiuwen.core.context_engine.processor.base import ContextProcessor
from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
from openjiuwen.core.context_engine.token.base import TokenCounter
from openjiuwen.core.context_engine.token.string_length_counter import StringLengthCounter
from openjiuwen.core.context_engine.token.tokenizer_manager import TokenizerArtifactManager
from openjiuwen.core.context_engine.token.tokenizer_registry import TokenizerRegistry
from openjiuwen.core.context_engine.token.tokenizer_selector import TokenizerSelector
from openjiuwen.core.foundation.llm import BaseMessage
from openjiuwen.core.runner.callback import lazy_callback_framework as _fw
from openjiuwen.core.runner.callback import trigger as callback_trigger
from openjiuwen.core.runner.callback.events import ContextEvents
from openjiuwen.core.session.agent import Session


class ContextEngine:
    """
    Manages the lifecycle and processing of conversational context.

    ContextEngine acts as the central entry-point for:
    1. Registering and configuring message processors.
    2. Creating isolated ModelContext instances tied to a session.
    3. Applying processor chains to enforce window limits, compression, etc.

    Parameters
    ----------
    config : ContextEngineConfig, optional
        Global engine settings (message/token limits, processor defaults).
        If omitted, a default configuration is used.
    """

    _PROCESSOR_MAP: Dict[str, type[ContextProcessor]] = dict()

    # Provider-specific error codes are not consistent enough to identify a
    # context overflow on their own. Keep the detection message-based and
    # inspect both wrapped exception fields and the exception cause chain.
    _CONTEXT_OVERFLOW_PHRASES = (
        "context length",
        "context window",
        "maximum context",
        "context limit",
        "prompt is too long",
        "prompt too long",
        "input is too long",
        "input too long",
        # Alibaba Cloud Bailian (DashScope) OpenAI-compatible endpoint:
        # "Range of input length should be [1, 1000000]".
        "range of input length",
    )
    _CONTEXT_OVERFLOW_FIELDS = (
        "message",
        "body",
        "details",
        "error",
        "errors",
        "response",
        "code",
        "type",
        "param",
        "status_code",
        "status",
        "text",
        "content",
        "cause",
        "__cause__",
        "__context__",
    )

    def __init__(
        self,
        config: ContextEngineConfig = None,
        workspace=None,
        sys_operation=None,
    ):
        self._config = config or ContextEngineConfig()
        self._workspace = workspace
        self._sys_operation = sys_operation
        self._context_pool: Dict[str, ModelContext] = dict()
        # Consecutive "noop" results of recover_from_model_exception per
        # context. A context that repeatedly fails to shrink must not keep
        # triggering futile compression+retry cycles.
        self._recovery_noop_counts: Dict[str, int] = dict()
        # Message count recorded at the last noop, so a context that grew since
        # then gets a fresh recovery attempt instead of staying tripped forever.
        self._recovery_noop_message_counts: Dict[str, int] = dict()
        from openjiuwen.core.context_engine.compaction import CompactionCoordinator

        self._compaction = CompactionCoordinator(self)
        self._window_mutators: List[Callable[[ModelContext, ContextWindow], Awaitable[ContextWindow]]] = []

    def register_window_mutator(
        self,
        mutator: Callable[[ModelContext, ContextWindow], Awaitable[ContextWindow]],
    ) -> None:
        """Register an instance-level final-window mutator."""
        self._window_mutators.append(mutator)

    def register_compaction_hook(self, hook: CompactionHook) -> Callable[[], None]:
        """Register a host hook for explicit compact_context calls.

        Legacy/manual/automatic entry-point integration is deliberately deferred.

        Returns:
            An idempotent function removing this registration and its cache.
        """
        return self._compaction.register(hook)

    def invalidate_compaction_candidates(self) -> None:
        """Discard speculative candidates after host policy or model changes."""
        self._compaction.clear()

    async def compact_context(
        self,
        context_id: str = "default_context_id",
        session: Session = None,
        *,
        session_id: str = None,
        trigger: CompactionTrigger = "manual",
        instructions: str | None = None,
        processor_types: List[str] = None,
    ) -> CompactionDecision:
        """Prepare, intercept and persist a native compaction exactly once."""
        resolved_id = session.get_session_id() if session else (session_id or "default_session_id")
        context = self.get_context(context_id=context_id, session_id=resolved_id)
        if not isinstance(context, SessionModelContext) or context.compaction_uncertain():
            raise CompactionError("COMPACT_SESSION_UNAVAILABLE")
        key = (resolved_id, context_id)
        if key in self._compaction.active:
            raise CompactionError("COMPACT_REENTRANT")
        if context.processor_lock_held():
            raise CompactionError("COMPACT_BUSY")

        async def prepare(draft):
            await draft.compress_context(processor_types=processor_types)

        async def persist():
            effective_session = session or context.get_session_ref()
            if effective_session is not None:
                await self.save_contexts(effective_session, context_ids=[context_id])
                await effective_session.commit()

        if trigger == "precompute":
            return await self._compaction.run(context, trigger, instructions, prepare, processor_types=processor_types)
        async with context.processor_guard("compact_context"):
            return await self._compaction.run(
                context, trigger, instructions, prepare, persist=persist, processor_types=processor_types
            )

    def clear_window_mutators(self) -> None:
        """Clear instance-level final-window mutators."""
        self._window_mutators.clear()

    @staticmethod
    def _select_token_counter(config: ContextEngineConfig) -> TokenCounter:
        """Select a local-only counter for a context-engine configuration."""
        has_model_tokenizer_target = bool(
            config.model_name or config.model_provider or config.tokenizer_spec or config.tokenizer_registry
        )
        try:
            return TokenizerSelector(
                provider=config.model_provider or "",
                model=config.model_name or "",
                spec=config.tokenizer_spec,
                registry=TokenizerRegistry(config.tokenizer_registry),
                # Context creation and model rebinding are deliberately
                # read-only.  The application warm-up service owns downloads.
                manager=TokenizerArtifactManager(
                    cache_dir=config.tokenizer_cache_dir,
                    enable_download=False,
                    offline=True,
                ),
                # This switch is only meaningful for a model-less historical
                # context. Configured model contexts use native-or-string
                # resolution and never initialize a remote/default tiktoken
                # counter here.
                allow_tiktoken_fallback=(config.enable_tiktoken_counter and not has_model_tokenizer_target),
            ).select()
        except Exception as exc:  # noqa: BLE001 - context must fail open
            context_engine_logger.warning(
                "local tokenizer selection failed; using string-length fallback: %s",
                exc,
            )
            return StringLengthCounter(
                model=config.model_name or "",
                fallback_reason="local_tokenizer_selection_failed",
            )

    def update_model_context(
        self,
        *,
        model_name: Optional[str] = None,
        context_window_tokens: Optional[int] = None,
        model: Any = None,
        model_config: Any = None,
        model_client_config: Any = None,
    ) -> None:
        """Update selected-model metadata for this engine and cached contexts.

        ``ContextEngineConfig.context_window_tokens`` is deliberately not
        changed here: it is the global override and remains the highest
        priority source. Only the selected model name and model-level window
        are refreshed, including on contexts already cached for a session.
        """
        context_updates = {
            "model_name": model_name or None,
            "model_context_window_tokens_override": (
                context_window_tokens if isinstance(context_window_tokens, int) and context_window_tokens > 0 else None
            ),
        }
        model_provider = getattr(model_client_config, "client_provider", None)
        model_provider = getattr(model_provider, "value", model_provider)
        if model_provider:
            context_updates["model_provider"] = str(model_provider)
        self._config = self._config.model_copy(update=context_updates)
        token_counter = self._select_token_counter(self._config) if self._context_pool else None
        for context in self._context_pool.values():
            rebound = False
            rebind = getattr(context, "rebind_model", None)
            if callable(rebind):
                try:
                    rebound = bool(
                        rebind(
                            self._config,
                            token_counter=token_counter,
                            model=model,
                            model_config=model_config,
                            model_client_config=model_client_config,
                        )
                    )
                except TypeError:
                    # Keep third-party ModelContext implementations with the
                    # pre-rebind signature source-compatible.
                    rebound = bool(rebind(self._config, token_counter=token_counter))
            if not rebound:
                update_context = getattr(context, "update_model_context", None)
                if callable(update_context):
                    update_context(
                        model_name=model_name,
                        context_window_tokens=context_window_tokens,
                    )

    @_fw.emit_after(ContextEvents.CONTEXT_RETRIEVED, result_key="context")
    async def create_context(
        self,
        context_id: str = "default_context_id",
        session: Session = None,
        *,
        processors: List[Tuple[str, BaseModel]] = None,
        history_messages: List[BaseMessage] = None,
        token_counter: TokenCounter = None,
    ) -> ModelContext:
        """
        Create or retrieve a ModelContext for the given session & context ID.

        Token counting: an explicitly provided ``token_counter`` is always used.
        Otherwise a configured local tokenizer is used when available; an
        unavailable local tokenizer falls back to ``StringLengthCounter``
        without downloading anything. The application-level warm-up service is
        responsible for remote downloads before context creation.

        Message seeding:
        - if `history_messages` is provided, it is used as-is;
        - else if `mem_scope_id` is given, the engine attempts to restore
          previous messages from long-term memory under that scope;
        - otherwise an empty message list is adopted.

        Args:
            context_id: Unique identifier for this context within the session.
            session: Session object supplying session_id; if None, a default
                     session ID is used.
            history_messages: Initial message list.
            token_counter: Strategy for counting tokens. If omitted, the
                           selector only reads local tokenizer artifacts and
                           falls back to character-length counting for a
                           configured model.

        Returns:
            ModelContext: The newly created or cached context instance.
        """
        context_id = self._process_context_id(context_id)
        session_id = session.get_session_id() if session else "default_session_id"
        full_context_id = f"{session_id}_{context_id}"
        if full_context_id in self._context_pool:
            context = self._context_pool.get(full_context_id)
            if processors and isinstance(context, SessionModelContext) and not context.has_processors():
                # The context was first created without processors (e.g. to seed
                # history); without this the caller's processors are silently lost.
                context.attach_processors([
                    self._create_processor(processor_type, processor_config)
                    for processor_type, processor_config in processors
                ])
                context_engine_logger.info(
                    "attached %d processor(s) to cached context %s, which was created without processors",
                    len(processors), full_context_id,
                )
            context.set_session_ref(session)
            self._load_state_from_session(context, session, history_messages)
            return context

        processor_instances = [
            self._create_processor(processor_type, processor_config)
            for processor_type, processor_config in (processors or [])
        ]

        if token_counter is None:
            token_counter = self._select_token_counter(self._config)

        if self._config.enable_openrouter_model_context_window_tokens:
            # Scheduled, not awaited: this is the first-turn critical path and the
            # fetch is a ~600KB cross-region download. This context falls back to
            # the built-in window table; later contexts pick up the fetched values.
            ContextUtils.prefetch_openrouter_model_context_window_tokens(
                self._config.openrouter_request_timeout,
            )

        context = SessionModelContext(
            context_id,
            session_id,
            self._config,
            history_messages=history_messages or [],
            processors=processor_instances,
            token_counter=token_counter,
            session_ref=session,
            workspace=self._workspace,
            sys_operation=self._sys_operation,
            window_mutators=self._window_mutators,
        )
        self._load_state_from_session(context, session, history_messages)
        context.set_compaction_coordinator(self._compaction)
        self._context_pool[full_context_id] = context
        return context

    def rebind_context_model(
        self,
        config: ContextEngineConfig,
        *,
        session_id: str | None = None,
        context_id: str | None = None,
        model: Any = None,
        model_config: Any = None,
        model_client_config: Any = None,
    ) -> int:
        """Apply a new model binding to cached contexts without losing history.

        ``config`` becomes the configuration for contexts created after this
        call.  Existing contexts can be narrowed by ``session_id`` and/or
        ``context_id``; only contexts that implement the built-in rebinding
        contract are updated.  The return value is the number of contexts
        successfully rebound.
        """
        if not isinstance(config, ContextEngineConfig):
            raise TypeError("config must be a ContextEngineConfig")

        self._config = config
        normalized_context_id = self._process_context_id(context_id) if context_id is not None else None
        token_counter = self._select_token_counter(config)
        rebound = 0
        for context in self._context_pool.values():
            if session_id is not None and context.session_id() != session_id:
                continue
            if normalized_context_id is not None and context.context_id() != normalized_context_id:
                continue
            rebind = getattr(context, "rebind_model", None)
            if not callable(rebind):
                continue
            try:
                try:
                    did_rebind = rebind(
                        config,
                        token_counter=token_counter,
                        model=model,
                        model_config=model_config,
                        model_client_config=model_client_config,
                    )
                except TypeError:
                    # Keep third-party ModelContext implementations with the
                    # pre-rebind signature source-compatible.
                    did_rebind = rebind(config, token_counter=token_counter)
                if did_rebind:
                    rebound += 1
            except Exception:  # noqa: BLE001 - one custom context must not block switching
                context_engine_logger.warning(
                    "failed to rebind context model, session_id=%s context_id=%s",
                    context.session_id(),
                    context.context_id(),
                    exc_info=True,
                )
        return rebound

    def get_context(
        self, context_id: str = "default_context_id", session_id: str = "default_session_id"
    ) -> Optional[ModelContext]:
        """
        Retrieve an existing ModelContext from the pool.

        Args:
            context_id: Context identifier within the session.
            session_id: Session identifier.

        Returns:
            ModelContext instance if found, otherwise None.
        """
        context_id = self._process_context_id(context_id)
        full_context_id = f"{session_id}_{context_id}"
        return self._context_pool.get(full_context_id, None)

    async def compress_context(
        self,
        context_id: str = "default_context_id",
        session: Session = None,
        *,
        session_id: str = None,
        processor_types: List[str] = None,
        **kwargs,
    ) -> str | dict[str, Any]:
        """
        Actively run registered compression processors for an existing context.

        Args:
            context_id: Target context identifier.
            session: Optional session object used to resolve session_id.
            session_id: Optional explicit session identifier. If both `session`
                        and `session_id` are provided, `session` takes precedence.
            processor_types: Optional compression processor allowlist.
            **kwargs: Extra arguments forwarded to the processor hook.

        Returns:
            Compression result code:
            - ``"busy"``: passive compression is already in progress.
            - ``"compressed"``: active compression ran and changed context.
            - ``"noop"``: active compression ran but nothing changed, or no
              compression processor is registered.

        A successful compression is saved to the resolved session and committed
        before this method returns. Contexts without a session remain in-memory only.
        """
        # TODO(compact): Native compress_context does not enter the extension bridge in this stage.
        # if self._compaction.hook is not None:
        # from openjiuwen.core.context_engine.compaction import CompactionCandidate, CompactionError
        # trigger_name = kwargs.pop("compression_trigger", "manual")
        # trigger_name = "auto" if trigger_name in ("passive", "model_context_overflow") else trigger_name
        # try:
        # decision = await self.compact_context(
        # context_id, session, session_id=session_id, trigger=trigger_name,
        # instructions=kwargs.pop("instructions", None), processor_types=processor_types,
        # )
        # except CompactionError as error:
        # if error.code != "COMPACT_BUSY":
        # raise
        # return {"result": "busy"} if kwargs.get("return_state") else "busy"
        # code = "compressed" if isinstance(decision, CompactionCandidate) else "noop"
        # if kwargs.get("return_state"):
        #     session_id_for_ctx = (
        #         session.get_session_id() if session else (session_id or "default_session_id")
        #     )
        #     context = self.get_context(
        #         context_id=context_id, session_id=session_id_for_ctx
        #     )
        #     state = (
        #         getattr(context, "_last_compaction", {}) if code == "compressed" else {}
        #     )
        #     return {
        #         "result": code,
        #         "skip": getattr(decision, "skip", None),
        #         "state": state,
        #         "compact_summary": state.get("compact_summary"),
        #     }
        # return code
        resolved_session_id = session.get_session_id() if session else (session_id or "default_session_id")
        context = self.get_context(context_id=context_id, session_id=resolved_session_id)
        if context is None:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR,
                error_msg=f"cannot find context '{context_id}' in session '{resolved_session_id}'",
            )
        if not hasattr(context, "compress_context"):
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR,
                error_msg=f"context '{context_id}' does not support active compression",
            )
        result = await context.compress_context(
            processor_types=processor_types,
            sys_operation=self._sys_operation,
            **kwargs,
        )
        result_code = result.get("result") if isinstance(result, dict) else result
        if result_code == "compressed":
            get_session_ref = getattr(context, "get_session_ref", None)
            effective_session = session or (get_session_ref() if callable(get_session_ref) else None)
            if effective_session is not None:
                await self.save_contexts(effective_session, context_ids=[context_id])
                await effective_session.commit()
        return result

    async def recover_from_model_exception(
        self,
        *,
        context_id: str = "default_context_id",
        session: Session = None,
        context: ModelContext = None,
        exception: Exception = None,
        streaming: bool = False,
        stream_chunks_emitted: int = 0,
        **kwargs,
    ) -> bool:
        """Recover from a model context-window rejection by compressing once.

        ReAct agents call this hook after model-call rail retries are
        exhausted. A retry is requested when the provider error clearly
        describes an input/context limit and ``compress_context`` returns
        ``"compressed"``. A missing or ineffective processor preserves the
        original model exception.
        """
        del context

        # A streaming response may already have been sent to the caller when
        # the provider reports an overflow. Retrying after compression would
        # emit the already-sent prefix again, so only recover before the first
        # stream chunk is visible.
        if streaming and stream_chunks_emitted > 0:
            context_engine_logger.warning(
                "skip model context recovery after streaming output was emitted, stream_chunks_emitted=%s",
                stream_chunks_emitted,
            )
            return False

        if not self.is_context_overflow_error(exception):
            return False

        # A context whose recovery keeps returning "noop" cannot be shrunk;
        # repeated retries only burn model calls. Give up after consecutive
        # noops instead of looping forever.
        pool_key, noop_count, message_count = self._recovery_breaker_state(
            context_id, session
        )
        if noop_count >= 2:
            context_engine_logger.warning(
                "model context recovery gave up on context_id=%s after %s consecutive noop results",
                context_id,
                noop_count,
            )
            return False

        compression_kwargs = dict(kwargs)
        compression_kwargs.setdefault("compression_trigger", "model_context_overflow")
        result = await self.compress_context(
            context_id=context_id,
            session=session,
            **compression_kwargs,
        )
        result_code = result.get("result") if isinstance(result, dict) else result
        if result_code != "compressed":
            self._recovery_noop_counts[pool_key] = noop_count + 1
            if message_count is not None:
                self._recovery_noop_message_counts[pool_key] = message_count
            context_engine_logger.warning(
                "model context recovery did not change context, result=%s, context_id=%s, "
                "consecutive_noop=%s, %s",
                result_code,
                context_id,
                noop_count + 1,
                self._describe_recovery_noop_context(context_id, session),
            )
            return False

        self._recovery_noop_counts.pop(pool_key, None)
        self._recovery_noop_message_counts.pop(pool_key, None)
        context_engine_logger.info("model context recovery compressed context")
        return True

    def _recovery_breaker_state(
        self, context_id: str, session: Session = None
    ) -> tuple[str, int, int | None]:
        """Return the breaker key, the consecutive-noop count and the message count.

        Keyed by the same session+id pool key the rest of this class uses: a bare
        context_id would mix contexts from different sessions. A context that
        changed since the last noop may be compressible again, so its breaker is
        re-armed; otherwise a tripped breaker would disable recovery for that
        context for the rest of the process lifetime.
        """
        pool_key = self._recovery_pool_key(context_id, session)
        message_count = self._recovery_message_count(context_id, session)
        noop_count = self._recovery_noop_counts.get(pool_key, 0)
        if (
            noop_count
            and message_count is not None
            and message_count != self._recovery_noop_message_counts.get(pool_key)
        ):
            self._recovery_noop_counts.pop(pool_key, None)
            self._recovery_noop_message_counts.pop(pool_key, None)
            noop_count = 0
        return pool_key, noop_count, message_count

    @staticmethod
    def _recovery_pool_key(context_id: str, session: Session = None) -> str:
        """Pool key shared with ``get_context``: every context is session-scoped."""
        resolved_session_id = session.get_session_id() if session else "default_session_id"
        return f"{resolved_session_id}_{context_id}"

    def _recovery_message_count(self, context_id: str, session: Session = None) -> int | None:
        """Current message count for the context, or None when it is not cached.

        Reads only in-memory state (pool lookup + buffer length), so it cannot
        fail on I/O; an unknown context simply has nothing to compare against.
        """
        resolved_session_id = session.get_session_id() if session else "default_session_id"
        context = self.get_context(context_id=context_id, session_id=resolved_session_id)
        if context is None:
            return None
        return len(context.get_messages())

    def _describe_recovery_noop_context(self, context_id: str, session: Session = None) -> str:
        """Summarize token estimate and largest messages for a noop recovery.

        Without this breakdown a context that cannot be compressed (e.g. one
        oversized message) is impossible to diagnose from logs alone.
        """
        try:
            resolved_session_id = (
                session.get_session_id() if session else "default_session_id"
            )
            context = self.get_context(context_id=context_id, session_id=resolved_session_id)
            messages = list(context.get_messages()) if context is not None else []
            from openjiuwen.core.context_engine.usage.context_tokens import estimate_content_tokens

            total_tokens = 0
            sized: List[tuple[int, str, int, int]] = []
            for index, message in enumerate(messages):
                content = getattr(message, "content", "")
                tokens = estimate_content_tokens(content)
                total_tokens += tokens
                sized.append((index, type(message).__name__, len(str(content)), tokens))
            sized.sort(key=lambda item: item[3], reverse=True)
            top = [
                "index=%s role=%s chars=%s tokens=%s head=%r"
                % (index, role, chars, tokens, str(messages[index].content)[:100])
                for index, role, chars, tokens in sized[:3]
            ]
            return "estimated_tokens=%s messages=%s top_blocks=[%s]" % (
                total_tokens,
                len(messages),
                "; ".join(top),
            )
        except Exception as error:
            return "context summary unavailable: %s" % error

    @classmethod
    def is_context_overflow_error(cls, exception: Exception) -> bool:
        """Return whether an exception describes an input context overflow.

        Model clients commonly wrap the provider response several times. The
        matcher therefore checks structured error fields, response text, and
        the Python cause/context chain. It intentionally avoids treating a
        generic quota, authentication, or network error as recoverable.
        """
        if exception is None:
            return False

        for value in cls._iter_exception_texts(exception):
            message = value.casefold().replace("_", " ").replace("-", " ")
            if any(phrase in message for phrase in cls._CONTEXT_OVERFLOW_PHRASES):
                return True
            if "token limit" in message and not any(term in message for term in ("output", "completion", "response")):
                return True
            if "too long" in message and any(term in message for term in ("context", "prompt", "input")):
                return True
            if ("exceed" in message or "over limit" in message) and any(
                term in message for term in ("context", "prompt", "input")
            ):
                return True
        return False

    @classmethod
    def _iter_exception_texts(
        cls,
        value: Any,
        *,
        depth: int = 0,
        seen: Set[int] = None,
    ) -> Iterator[str]:
        """Yield text from common provider error wrappers without recursion loops."""
        if value is None or depth > 6:
            return
        if seen is None:
            seen = set()

        if isinstance(value, str):
            yield value
            return
        if isinstance(value, (bytes, bytearray)):
            yield bytes(value).decode("utf-8", errors="replace")
            return

        value_id = id(value)
        if value_id in seen:
            return
        seen.add(value_id)

        if isinstance(value, BaseException):
            try:
                value_text = str(value)
            except Exception:
                value_text = ""
            if value_text:
                yield value_text
            fields = cls._CONTEXT_OVERFLOW_FIELDS
        elif isinstance(value, dict):
            fields = ()
            for key, nested_value in value.items():
                yield from cls._iter_exception_texts(key, depth=depth + 1, seen=seen)
                yield from cls._iter_exception_texts(nested_value, depth=depth + 1, seen=seen)
        elif isinstance(value, (list, tuple, set, frozenset)):
            fields = ()
            for nested_value in value:
                yield from cls._iter_exception_texts(nested_value, depth=depth + 1, seen=seen)
        else:
            fields = cls._CONTEXT_OVERFLOW_FIELDS

        for field in fields:
            try:
                nested_value = getattr(value, field, None)
            except Exception as exc:
                # Reading one field must not abort the context-length check.
                # An unread streaming response raises when its body is touched.
                context_engine_logger.warning(
                    "Could not read field '%s' while checking the model error. Reason: %s",
                    field,
                    exc,
                )
                continue
            if nested_value is None or nested_value is value or callable(nested_value):
                continue
            yield from cls._iter_exception_texts(nested_value, depth=depth + 1, seen=seen)

    def list_context_ids(self, session_id: str) -> list[str]:
        """Return ids of live contexts owned by one session without saving state."""
        return [
            context.context_id() for context in self._context_pool.values()
            if context.session_id() == session_id
        ]

    async def clear_context(
        self,
        context_id: str = None,
        session_id: str = None,
    ):
        """
        Remove contexts from the internal pool.

        Behavior depends on the arguments provided:
        1. Neither argument supplied  -> delete the all context.
        2. Only `session_id` supplied -> delete every context belonging to that session.
        3. Both arguments supplied    -> delete the single context identified..

        Parameters
        ----------
        context_id : str, optional
            Logical context identifier.  When provided, `session_id` must also
            be supplied and only the exact matching context is removed.
        session_id : str, optional
            Session identifier used to scope the deletion.  If omitted, the
            operation targets all contexts.

        Warnings
        --------
        Logs a warning when the requested session or context cannot be found.
        """
        if self._compaction.active:
            raise CompactionError("COMPACT_BUSY")
        self._compaction.clear()
        if session_id is None:
            cleared_count = len(self._context_pool)
            self._context_pool.clear()
            await callback_trigger(
                ContextEvents.CONTEXT_CLEARED, context_id=context_id, session_id=session_id, cleared_count=cleared_count
            )
            return

        if context_id is None:
            delete_context_list = [
                context.context_id() for _, context in self._context_pool.items() if context.session_id() == session_id
            ]

            if not delete_context_list:
                context_engine_logger.warning(
                    "Delete context failed, session does not exist",
                    event_type=LogEventType.CONTEXT_CLEAR,
                    metadata={"session_id": session_id},
                )
                return

            for context_id in delete_context_list:
                full_context_id = f"{session_id}_{context_id}"
                del self._context_pool[full_context_id]
            await callback_trigger(
                ContextEvents.CONTEXT_CLEARED,
                context_id=context_id,
                session_id=session_id,
                cleared_count=len(delete_context_list),
            )
            return

        context_id = self._process_context_id(context_id)
        full_context_id = f"{session_id}_{context_id}"
        if full_context_id not in self._context_pool:
            context_engine_logger.warning(
                "Delete context failed, context does not exist",
                event_type=LogEventType.CONTEXT_CLEAR,
                metadata={"session_id": session_id},
            )
            return

        del self._context_pool[full_context_id]
        await callback_trigger(ContextEvents.CONTEXT_CLEARED, context_id=context_id, session_id=session_id)

    @_fw.emit_after(ContextEvents.CONTEXT_OFFLOADED, result_key="result")
    async def save_contexts(self, session: Session, context_ids: List[str] = None):
        """
        Batch-persist multiple contexts and their runtime states.

        Each context's messages, sliding-window position, token count and statistics
        are saved locally.

        Args:
            context_ids: List of target context identifiers to save.
            session: Session object;
        """
        if not session:
            context_engine_logger.warning(
                "Save context failed, session cannot be None",
                event_type=LogEventType.CONTEXT_SAVE,
            )
            return
        session_id = session.get_session_id()
        states = dict()
        explicit_ids = context_ids is not None
        if explicit_ids:
            # Partial save: start from the complete persisted mapping so a
            # batch save never erases contexts that are persisted but not
            # loaded in this session (e.g. another sub-agent's context).
            # Entries actually saved below overwrite their persisted
            # snapshots; requested-but-not-loaded contexts keep their old
            # state instead of being dropped.
            if hasattr(session, "get_state"):
                existing_states = session.get_state("context")
            elif hasattr(session, "_inner"):
                existing_states = getattr(session, "_inner").get_state("context") if session else None
            else:
                existing_states = None
            if isinstance(existing_states, dict):
                states.update(existing_states)
        else:
            context_ids = [
                context.context_id()
                for context_id, context in self._context_pool.items()
                if context.session_id() == session_id
            ]

        for context_id in context_ids:
            context_id = self._process_context_id(context_id)
            full_context_id = f"{session_id}_{context_id}"
            context = self._context_pool.get(full_context_id)
            if context is None or not hasattr(context, "save_state"):
                continue
            context_state = context.save_state()
            states[context_id] = context_state
        self._save_state_to_session(session, states)
        return states

    @classmethod
    def register_processor(cls, processor_class=None):
        """
        Class-method decorator for plugging a new ContextProcessor into the engine.

        Usage
        -----
        @register_processor(MyProcessorConfig)
        class MyProcessor(ContextProcessor):
            ...

        The decorator performs two book-keeping actions:
        1. Maps `processor_class.processor_type()` -> `processor_class`
           so the engine can instantiate the processor at runtime.
        2. Maps `processor_class.processor_type()` -> `config`
           so the engine can validate/convert the user-supplied config dict.

        Parameters
        ----------
        config : subclass of ContextProcessorConfig
            Configuration schema that belongs to the processor being decorated.
        processor_class : subclass of ContextProcessor, optional
            When used as a **parameter-less** decorator this argument is None;
            the inner function receives the real class object.

        Returns
        -------
        callable
            A decorator that accepts the processor class and returns it unchanged
            after registration (allowing normal class-definition syntax).
        """

        @functools.wraps(processor_class)
        def register_processor_class(processor_class: type[ContextProcessor]):
            processor_type = processor_class.processor_type()
            existing = cls._PROCESSOR_MAP.get(processor_type)
            if existing is not None and existing is not processor_class:
                context_engine_logger.warning(
                    "processor_type %s re-registered: %s replaced by %s",
                    processor_type, existing.__name__, processor_class.__name__,
                )
            cls._PROCESSOR_MAP[processor_type] = processor_class
            return processor_class

        return register_processor_class

    def _create_processor(self, processor_type: str, config: BaseModel):
        processor_class = self._PROCESSOR_MAP.get(processor_type)
        if not processor_class:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg=f"cannot find processor type '{processor_type}'"
            )
        # Configs are not built from dicts, and a dict in ReActAgentConfig.context_processors
        # is validated into a bare BaseModel with no fields; either way every setting is lost.
        if isinstance(config, dict) or config.__class__ is BaseModel:
            got = "a dict" if isinstance(config, dict) else "a bare BaseModel (a dict converted by pydantic)"
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR,
                error_msg=(
                    f"config for processor type '{processor_type}' must be an instance of its config class, "
                    f"got {got}"
                ),
            )

        try:
            processor = processor_class(config)
        except Exception as e:
            raise build_error(
                StatusCode.CONTEXT_EXECUTION_ERROR, error_msg=f"init processor type '{processor_type}' failed", cause=e
            ) from e

        return processor

    @staticmethod
    def _load_state_from_session(context: ModelContext, session: Session, history_messages: List[BaseMessage] = None):
        if not session:
            return
        states = None
        if hasattr(session, "get_state"):
            states = session.get_state("context")
        elif hasattr(session, "_inner"):
            states = getattr(session, "_inner").get_state("context") if session else None

        if states is None:
            return

        if not hasattr(context, "load_state"):
            return

        if history_messages is not None:
            context_id = context.context_id()
            states.setdefault(context_id, {})["messages"] = history_messages

        context.load_state(states)

    @staticmethod
    def _save_state_to_session(session, states: dict):
        if not session:
            return
        if hasattr(session, "update_state"):
            session.update_state({"context": None})
            session.update_state({"context": states})
        elif hasattr(session, "_inner"):
            getattr(session, "_inner").update_state({"context": None})
            getattr(session, "_inner").update_state({"context": states})

    @staticmethod
    def _process_context_id(context_id: str) -> str:
        return context_id.replace(".", "_")
