# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""
Comprehensive Async Callback Framework

Main framework class for production-ready async callback management.
"""

import asyncio
import inspect
import json
import logging
import time
from collections import (
    defaultdict,
    deque,
)
from functools import lru_cache
from datetime import datetime
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Set,
)

import anyio

from openjiuwen.core.runner.callback.chain import CallbackChain
from openjiuwen.core.runner.callback.decorator import (
    _TRANSFORM_NOOP,
    _signature_cache_key,
    create_emit_after_decorator,
    create_emit_around_decorator,
    create_emit_before_decorator,
    create_on_decorator,
    create_on_wrap_decorator,
    create_transform_io_by_events_decorator,
    create_transform_io_decorator,
    create_wrap_by_event_decorator,
    InputTransform,
    OutputTransform,
    WrapHandler,
)
from openjiuwen.core.runner.callback.enums import (
    ChainAction,
    FilterAction,
    HookType,
)
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.runner.callback.filters import (
    CircuitBreakerFilter,
    EventFilter,
)
from openjiuwen.core.common.logging import runner_logger
from openjiuwen.core.runner.callback.models import (
    CallbackInfo,
    CallbackMetrics,
    ChainContext,
    ChainResult,
    FilterResult,
)

_LiveCallbacks = tuple[Set[Callable], List[Callable]]

# Above this, a single callback is reported at INFO so a slow hook is visible
# without enabling debug logging. Mirrors ``SLOW_RAIL_CHAIN_SECONDS`` on the
# rail side; kept local so this low-level module does not import from
# ``single_agent``. Keep the two values in step.
SLOW_CALLBACK_SECONDS = 1.0

# Above this, an event's whole callback chain is reported at INFO with a
# per-callback split. A dozen-plus rails each doing modest work add up without
# any one of them crossing ``SLOW_CALLBACK_SECONDS``, which is exactly the case
# a single total cannot explain — so this bar sits far below the per-callback
# one. Mirrors ``SLOW_RAIL_INIT_BATCH_SECONDS`` on the rail-init side.
SLOW_CALLBACK_CHAIN_SECONDS = 0.05


def _callback_owner_name(callback: Callable) -> str:
    """Name a callback by its owning rail for a chain breakdown.

    Rail hooks arrive as bound methods, so the instance they are bound to names
    them: the event is already in the log line, and the class alone keeps a
    fifteen-entry breakdown on one readable line. Read the owner off
    ``__self__`` rather than splitting ``__qualname__``, which would yield
    ``<locals>`` for a closure.

    Args:
        callback: Callback to name.

    Returns:
        The owning class name for a bound method, otherwise the callback's own
        name.
    """
    owner = getattr(callback, "__self__", None)
    if owner is not None:
        return type(owner).__name__
    return getattr(callback, "__name__", "") or "<unknown>"


def _log_callback_chain_breakdown(event: str, timings: List[tuple]) -> None:
    """Report what an event's callback chain cost, slowest callback first.

    Args:
        event: Event whose chain just ran.
        timings: ``(owner name, elapsed seconds)`` in execution order; an empty
            list logs nothing.
    """
    if not timings:
        return
    total = sum(elapsed for _, elapsed in timings)
    ranked = sorted(timings, key=lambda item: item[1], reverse=True)
    breakdown = " ".join("%s=%.1f" % (name, elapsed * 1000) for name, elapsed in ranked)
    log = runner_logger.info if total >= SLOW_CALLBACK_CHAIN_SECONDS else runner_logger.debug
    log(
        "[RailChain] %s callbacks=%d total_ms=%.1f %s",
        event,
        len(timings),
        total * 1000,
        breakdown,
    )


@lru_cache(maxsize=4096)
def _signature_from_source(source: Callable) -> Optional[inspect.Signature]:
    """Cached ``inspect.signature`` of an instance-free callable key."""
    try:
        return inspect.signature(source)
    except (ValueError, TypeError):
        return None


@lru_cache(maxsize=4096)
def _signature_without_first(source: Callable) -> Optional[inspect.Signature]:
    """Cached signature of *source* with its bound ``self`` parameter dropped.

    Mirror ``inspect.signature`` on a bound method: only a leading
    positional-only or positional-or-keyword parameter is the instance. A
    leading ``*args`` belongs to the callable itself (e.g. a decorator wrapper
    defined as ``wrapper(*args, **kwargs)`` without ``functools.wraps``) and
    must be kept. Dropping it would make :func:`_narrow_call` believe the
    callback accepts no positional arguments and silently trim them all.
    """
    sig = _signature_from_source(source)
    if sig is None:
        return None
    params = list(sig.parameters.values())
    if params and params[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        params = params[1:]
    return sig.replace(parameters=params)


def _get_signature(func: Callable) -> Optional[inspect.Signature]:
    """Get the signature of a callable, caching only instance-free keys."""
    key, drop_first = _signature_cache_key(func)
    if drop_first:
        return _signature_without_first(key)
    return _signature_from_source(key)


def _narrow_call(
    func: Callable,
    args: tuple,
    kwargs: dict[str, Any],
) -> tuple[tuple, dict[str, Any]]:
    """Trim *args* and *kwargs* to only what *func* actually accepts.

    Positional arguments are truncated to the number of positional-or-keyword /
    positional-only parameters the function declares (unless it has *args).
    Keyword arguments are filtered to declared parameter names (unless it has
    **kwargs).
    """
    sig = _get_signature(func)
    if sig is None:
        return args, kwargs

    has_var_positional = False
    has_var_keyword = False
    positional_count = 0

    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            has_var_positional = True
        elif param.kind == inspect.Parameter.VAR_KEYWORD:
            has_var_keyword = True
        elif param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional_count += 1

    narrowed_args = args if has_var_positional else args[:positional_count]

    if has_var_keyword:
        narrowed_kwargs = kwargs
    else:
        skip_kinds = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        accepted: set[str] = set()
        for name, p in sig.parameters.items():
            if p.kind not in skip_kinds:
                accepted.add(name)
        narrowed_kwargs = {k: v for k, v in kwargs.items() if k in accepted}

    return narrowed_args, narrowed_kwargs


def _resolve_filtered_args(
    modified_args: Optional[tuple],
    args: tuple,
    modified_kwargs: Optional[dict[str, Any]],
    kwargs: dict[str, Any],
    copy_kwargs: bool = False,
) -> tuple[tuple, dict[str, Any]]:
    """Resolve the call arguments a filter produced.

    ``None`` means the filter did not touch this argument, so the original is
    used. An **empty** tuple/dict is a real value — e.g. a ``ParamModifyFilter``
    modifier returning ``(args, {})`` clears every keyword argument — and must
    not fall back to the originals. Testing with ``or`` conflates the two cases
    and makes the same filter behave differently from ``_apply_filters``, which
    already compares against ``None``.

    ``copy_kwargs`` additionally detaches the dict from the caller's. Parallel
    execution needs it: the session injection performed by each task would
    otherwise be shared by, and leak into, sibling callbacks and the caller.
    """
    resolved_args = args if modified_args is None else tuple(modified_args)
    resolved_kwargs = kwargs if modified_kwargs is None else modified_kwargs
    if copy_kwargs:
        resolved_kwargs = dict(resolved_kwargs)
    return resolved_args, resolved_kwargs


def _inject_session_if_needed(callback, narrowed_args, narrowed_kwargs):
    """
    Inject session parameter into narrowed_kwargs if the callback needs it

    Args:
        callback: Target function
        narrowed_args: Positional arguments
        narrowed_kwargs: Keyword arguments
    """
    # Check if session injection is needed
    need_session = False

    sig = _get_signature(callback)
    if sig is not None:
        # Check if callback has explicit 'session' parameter
        if 'session' in sig.parameters:
            need_session = True
        # Check if callback has **kwargs parameter
        elif any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            need_session = True

    # Inject session if needed and not already provided
    if need_session:
        session = narrowed_kwargs.get("session", None)
        if not session:
            from openjiuwen.core.session import get_current_session
            narrowed_kwargs['session'] = get_current_session()


class AsyncCallbackFramework:
    """Production-ready async callback framework.

    A comprehensive event-driven framework with support for:
    - Priority-based callback execution
    - Filtering and validation
    - Callback chains with rollback
    - Performance metrics
    - Lifecycle hooks
    - Circuit breakers
    - Rate limiting

    All operations are async-only and designed for asyncio environments.

    Attributes:
        enable_metrics: Whether to collect performance metrics
        enable_logging: Whether to enable logging
        logger: Logger instance
    """

    def __init__(
            self,
            enable_metrics: bool = True,
            enable_logging: bool = True
    ):
        """Initialize the callback framework.

        Args:
            enable_metrics: Enable performance metric collection
            enable_logging: Enable logging output
        """
        # Core storage
        self._callbacks: Dict[str, List[CallbackInfo]] = defaultdict(list)
        self._chains: Dict[str, CallbackChain] = {}

        # Filters
        self._filters: Dict[str, List[EventFilter]] = defaultdict(list)
        self._global_filters: List[EventFilter] = []
        self._callback_filters: Dict[Callable, List[EventFilter]] = {}

        # Hooks
        self._hooks: Dict[str, Dict[HookType, List[Callable]]] = defaultdict(
            lambda: defaultdict(list)
        )

        # Metrics
        self.enable_metrics = enable_metrics
        self._metrics: Dict[str, CallbackMetrics] = defaultdict(CallbackMetrics)

        # Logging
        self.enable_logging = enable_logging
        self.logger = logging.getLogger(__name__)

        # Circuit breakers
        self._circuit_breakers: Dict[str, CircuitBreakerFilter] = {}

        # Event history
        self._event_history: deque = deque(maxlen=1000)
        self._enable_history = False

        # Async locks
        self._locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    @property
    def callbacks(self):
        return self._callbacks

    @property
    def chains(self):
        return self._chains

    @property
    def circuit_breakers(self):
        return self._circuit_breakers

    @property
    def callback_filters(self):
        return self._callback_filters

    def has_subscribers(self, event: str) -> bool:
        """Return True if anything would observe *event* when triggered.

        Filters are not observers: they only run inside the per-callback loop,
        so an event without callbacks never reaches a filter.
        """
        if self._enable_history:
            return True
        if event in self._callbacks and self._callbacks[event]:
            return True
        if event in self._hooks and self._hooks[event]:
            return True
        return False

    def _log_abort(self, callback: Callable, error: AbortError) -> None:
        """Log an aborted callback: an expected abort at info, any other as an error."""
        if not error.is_error:
            self.logger.info("Callback execution interrupted: %s - %s", callback.__name__, error.reason)
        elif error.cause:
            self.logger.error(
                f"Callback execution aborted: {callback.__name__} - {error.reason} "
                f"(caused by {type(error.cause).__name__}: {error.cause})"
            )
        else:
            self.logger.error(
                f"Callback execution aborted: {callback.__name__} - {error.reason}"
            )

    # ========== Registration ==========

    def on(
            self,
            event: str,
            *,
            priority: int = 0,
            once: bool = False,
            namespace: str = "default",
            tags: Optional[Set[str]] = None,
            filters: Optional[List[EventFilter]] = None,
            max_retries: int = 0,
            retry_delay: float = 0.0,
            timeout: Optional[float] = None,
            callback_type: str = "",
    ):
        """Decorator to register an async callback.

        Example:
            >>> framework = AsyncCallbackFramework()
            >>> @framework.on("user_login", priority=10)
            >>> async def handle_login(username: str):
            >>>     print(f"User logged in: {username}")

        Args:
            event: Event name to listen for
            priority: Execution priority (higher first)
            once: Execute only once then disable
            namespace: Namespace for grouping
            tags: Set of tags for filtering
            filters: List of filters to apply
            rollback_handler: Function to call on rollback
            error_handler: Function to call on error
            max_retries: Maximum retry attempts
            retry_delay: Delay between retries in seconds
            timeout: Execution timeout in seconds
            callback_type: Semantic type marker, e.g. "transform"

        Returns:
            Decorator function
        """
        return create_on_decorator(
            self,
            event,
            priority=priority,
            once=once,
            namespace=namespace,
            tags=tags,
            filters=filters,
            rollback_handler=None,
            error_handler=None,
            max_retries=max_retries,
            retry_delay=retry_delay,
            timeout=timeout,
            callback_type=callback_type,
        )

    def on_chain(
            self,
            event: str,
            *,
            priority: int = 0,
            once: bool = False,
            namespace: str = "default",
            tags: Optional[Set[str]] = None,
            rollback_handler: Optional[Callable] = None,
            error_handler: Optional[Callable] = None,
            max_retries: int = 0,
            retry_delay: float = 0.0,
            timeout: Optional[float] = None,
            callback_type: str = "",
    ):
        """Decorator to register an async callback specifically for callback chains.

        This method is similar to `on()` but is designed specifically for use with
        callback chains. All chain-related parameters should be provided here instead
        of in the regular `on()` method.

        Example:
            >>> framework = AsyncCallbackFramework()
            >>> @framework.on_chain("order_process", rollback_handler=rollback_order)
            >>> async def process_payment(order_id: str):
            >>>     print(f"Processing payment for order: {order_id}")

        Args:
            event: Event name to listen for
            priority: Execution priority (higher first)
            once: Execute only once then disable
            namespace: Namespace for grouping
            tags: Set of tags for filtering
            rollback_handler: Function to call on rollback
            error_handler: Function to call on error
            max_retries: Maximum retry attempts
            retry_delay: Delay between retries in seconds
            timeout: Execution timeout in seconds
            callback_type: Semantic type marker, e.g. "transform"

        Returns:
            Decorator function
        """
        return create_on_decorator(
            self,
            event,
            priority=priority,
            once=once,
            namespace=namespace,
            tags=tags,
            filters=None,
            rollback_handler=rollback_handler,
            error_handler=error_handler,
            max_retries=max_retries,
            retry_delay=retry_delay,
            timeout=timeout,
            callback_type=callback_type,
        )

    def register_sync(
            self,
            event: str,
            callback: Callable[..., Awaitable[Any]],
            *,
            priority: int = 0,
            once: bool = False,
            namespace: str = "default",
            tags: Optional[Set[str]] = None,
            filters: Optional[List[EventFilter]] = None,
            rollback_handler: Optional[Callable] = None,
            error_handler: Optional[Callable] = None,
            max_retries: int = 0,
            retry_delay: float = 0.0,
            timeout: Optional[float] = None,
            callback_type: str = "",
    ) -> 'CallbackInfo':
        """Synchronous registration method for decorator use.

        This is an internal method used by the decorator to register callbacks
        synchronously during module loading.

        Returns:
            The registered CallbackInfo instance
        """
        callback_info = CallbackInfo(
            callback=callback,
            priority=priority,
            once=once,
            namespace=namespace,
            tags=tags or set(),
            max_retries=max_retries,
            retry_delay=retry_delay,
            timeout=timeout,
            callback_type=callback_type,
        )

        self._callbacks[event].append(callback_info)
        self._callbacks[event].sort(key=lambda x: x.priority, reverse=True)

        if filters:
            self._callback_filters[callback] = filters

        # Add to chain if rollback/error handlers provided
        if rollback_handler or error_handler:
            if event not in self._chains:
                self._chains[event] = CallbackChain(event)
            self._chains[event].add(
                callback_info,
                rollback_handler,
                error_handler
            )

        if self.enable_logging:
            self.logger.info(f"Registered callback: {event} -> {callback.__name__}")

        return callback_info

    def emit_before(
            self,
            event: str,
            *,
            pass_args: bool = True,
            extra_kwargs: Optional[dict[str, Any]] = None,
    ):
        """Decorator to trigger event BEFORE the decorated function is called.

        Supports async functions, async generators, sync functions (promoted
        to async), and sync generators (promoted to async generators).

        Example (async):
            >>> @framework.emit_before("processing_started")
            >>> async def process_data(data):
            >>>     return {"processed": data}

        Example (sync — promoted to async):
            >>> @framework.emit_before("processing_started")
            >>> def process_data(data):
            >>>     return {"processed": data}
            >>> # Must be awaited: result = await process_data(data)

        Args:
            event: Event name to trigger
            pass_args: Whether to pass function arguments to callbacks
            extra_kwargs: Additional keyword arguments merged into every trigger call

        Returns:
            Decorator function
        """
        return create_emit_before_decorator(self, event, pass_args=pass_args,
                                            extra_kwargs=extra_kwargs)

    def emit_after(
            self,
            event: str,
            *,
            result_key: str = "result",
            item_key: str = "item",
            pass_args: bool = False,
            stream_mode: Literal["per_item", "once"] = "per_item",
            extra_kwargs: Optional[dict[str, Any]] = None,
    ):
        """Decorator to trigger event AFTER the decorated function completes.

        For regular functions: triggers event with the result.
        For generators: triggers event for each yielded item (per_item mode)
        or once with all collected items (once mode).

        Supports async functions, async generators, sync functions (promoted
        to async), and sync generators (promoted to async generators).

        Example (regular function):
            >>> @framework.emit_after("data_processed")
            >>> async def process_data(data):
            >>>     return {"processed": data}
            >>> # Callbacks receive: result={"processed": data}

        Example (stream per_item):
            >>> @framework.on("chunk_ready")
            >>> async def save_chunk(item: dict):
            >>>     print(f"Saving: {item}")
            >>>
            >>> @framework.emit_after("chunk_ready")
            >>> async def process_file(filepath: str):
            >>>     with open(filepath, 'r') as f:
            >>>         for line in f:
            >>>             await asyncio.sleep(0.01)
            >>>             yield {"line": line.strip()}
            >>>
            >>> async for chunk in process_file("data.txt"):
            >>>     pass  # chunk_ready event triggered for each chunk

        Example (stream once):
            >>> @framework.emit_after("all_chunks_done", stream_mode="once")
            >>> async def process_file(filepath: str):
            >>>     for line in open(filepath):
            >>>         yield {"line": line.strip()}
            >>> # Callbacks receive: result=[{"line": ...}, {"line": ...}, ...]

        Args:
            event: Event name to trigger
            result_key: Keyword argument name for the result (regular functions)
            item_key: Keyword argument name for each yielded item (generators)
            pass_args: Whether to include original args in event
            stream_mode: For generators - "per_item" triggers per item, "once"
                triggers after all items are yielded with collected results
            extra_kwargs: Additional keyword arguments merged into every trigger call

        Returns:
            Decorator function
        """
        return create_emit_after_decorator(
            self, event,
            result_key=result_key,
            item_key=item_key,
            pass_args=pass_args,
            stream_mode=stream_mode,
            extra_kwargs=extra_kwargs,
        )

    def emit_around(
            self,
            before_event: str,
            after_event: str,
            pass_args: bool = True,
            pass_result: bool = True,
            on_error_event: Optional[str] = None
    ):
        """Decorator to trigger events before and after function execution.

        Triggers before_event before execution and after_event after completion.
        Optionally triggers on_error_event if an exception occurs.

        Supports async functions, async generators, sync functions (promoted
        to async), and sync generators (promoted to async generators).

        Example (async):
            >>> @framework.emit_around("process_start", "process_end",
            >>>                        on_error_event="process_error")
            >>> async def process_data(data):
            >>>     return {"processed": data}

        Example (sync — promoted to async):
            >>> @framework.emit_around("start", "end")
            >>> def compute(x):
            >>>     return x * 2
            >>> # Must be awaited: result = await compute(5)

        Args:
            before_event: Event to trigger before execution
            after_event: Event to trigger after successful execution
            pass_args: Whether to pass function arguments to events
            pass_result: Whether to pass result to after_event
            on_error_event: Optional event to trigger on error

        Returns:
            Decorator function
        """
        return create_emit_around_decorator(
            self,
            before_event,
            after_event,
            pass_args=pass_args,
            pass_result=pass_result,
            on_error_event=on_error_event,
        )

    def transform_io(
            self,
            *,
            input_event: Optional[str] = None,
            output_event: Optional[str] = None,
            result_key: str = "result",
            input_transform: Optional[InputTransform] = None,
            output_transform: Optional[OutputTransform] = None,
            output_mode: Literal["frame", "generator"] = "frame",
    ):
        """Decorator to transform function inputs and outputs via callbacks.

        Supports two modes: event-based or direct callable. When
        input_event/output_event are set, the framework triggers those
        events and uses the last callback return value as the transformed
        input or output. Otherwise uses input_transform/output_transform
        callables directly.

        ``output_mode`` controls how the output transform is applied to
        generator functions:

        * ``'frame'`` (default): output transform is applied once per yielded
          item. For event mode, output_event fires per item.
        * ``'generator'``: output transform receives the entire source async
          iterator. For direct callable mode, output_transform must be an
          async generator function. For event mode, output_event fires once
          with the source; the callback should return an async iterable.
          Sync generator functions are automatically promoted to async.

        Event-based example:
            >>> @framework.on("transform_input")
            ... async def normalize(*args, **kwargs):
            ...     return (args, {**kwargs, "limit": kwargs.get("limit", 10)})
            >>> @framework.on("transform_output")
            ... async def serialize(result):
            ...     return json.dumps(result) if isinstance(result, dict) else result
            >>> @framework.transform_io(
            ...     input_event="transform_input",
            ...     output_event="transform_output",
            ... )
            ... async def fetch_data(limit: int):
            ...     return {"count": limit}

        Direct callable example:
            >>> @framework.transform_io(
            ...     input_transform=normalize_input,
            ...     output_transform=serialize_output,
            ... )
            ... async def fetch_data(limit: int):
            ...     return {"count": limit}

        Args:
            input_event: Optional event name for input transform. When
                triggered, callbacks receive (*args, **kwargs) and must
                return (new_args, new_kwargs). Last result is used.
            output_event: Optional event name for output transform. When
                triggered, callbacks receive result_key=<value> and must
                return the transformed value. Last result is used.
            result_key: Keyword for output_event payload (default: "result").
            input_transform: Optional direct callback (args, kwargs) ->
                (new_args, new_kwargs). Used when input_event is not set.
            output_transform: Optional direct callback value -> new_value.
                Used when output_event is not set.
            output_mode: ``'frame'`` (default) or ``'generator'``. Controls
                how output transform is applied to generator functions.
                Raises ``ValueError`` if used with non-generator functions.

        Returns:
            Decorator that applies input/output transformation via
            events or callbacks.
        """
        if input_event is not None or output_event is not None:
            return create_transform_io_by_events_decorator(
                self,
                input_event=input_event,
                output_event=output_event,
                result_key=result_key,
                output_mode=output_mode,
            )
        return create_transform_io_decorator(
            input_transform=input_transform,
            output_transform=output_transform,
            output_mode=output_mode,
        )

    def on_wrap(
        self,
        event: str,
        *,
        priority: int = 0,
    ) -> Callable[[WrapHandler], WrapHandler]:
        """Decorator that registers a WrapHandler for *event*.

        WrapHandlers form an explicit call chain around the function decorated
        with :meth:`wrap`.  Each handler receives ``call_next`` as its first
        argument and decides when (and whether) to invoke the rest of the chain.

        Handlers are stored in the framework's standard ``_callbacks`` registry
        under ``"__wrap__:{event}"``, so they participate in the same priority
        sorting and can be removed via :meth:`unregister` /
        :meth:`unregister_event`.

        For regular (non-generator) functions::

            @framework.on_wrap("fetch")
            async def auth_handler(call_next, *args, **kwargs):
                if not kwargs.get("token"):
                    raise PermissionError("missing token")
                return await call_next(*args, **kwargs)

        For async/sync generator functions the handler must itself be an
        async generator that iterates ``call_next``::

            @framework.on_wrap("stream_data")
            async def log_handler(call_next, *args, **kwargs):
                async for item in call_next(*args, **kwargs):
                    print("item:", item)
                    yield item

        Args:
            event: Logical event name shared with the matching :meth:`wrap`
                decorator.
            priority: Higher-priority handlers are outermost (called first)
                in the chain.

        Returns:
            Decorator that registers the function and returns it unchanged.
        """
        return create_on_wrap_decorator(self, event, priority=priority)

    def wrap(
        self,
        event: str,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator that wraps a function with event-registered WrapHandlers.

        At each call, the framework retrieves all enabled WrapHandlers
        registered for *event* via :meth:`on_wrap` and executes them as a
        chain around the decorated function.  Because the handler list is
        resolved at call time, handlers registered after decoration are
        automatically included.

        Supports async functions, sync functions (promoted to async), async
        generators, and sync generators (promoted to async generators).

        Example::

            @framework.on_wrap("fetch", priority=10)
            async def log_handler(call_next, *args, **kwargs):
                print("before fetch")
                result = await call_next(*args, **kwargs)
                print("after fetch")
                return result

            @framework.wrap("fetch")
            async def fetch_data(url: str) -> dict:
                ...

        For a static chain (handlers fixed at decoration time, no framework
        involvement) use :func:`create_wrap_decorator` directly.

        Args:
            event: Logical event name shared with the matching :meth:`on_wrap`
                decorators.

        Returns:
            Decorator that wraps the function with the dynamic handler chain.
        """
        return create_wrap_by_event_decorator(self, event)

    def on_transform(
        self,
        event: str,
        *,
        priority: int = 0,
    ):
        """Convenience decorator that registers a transform-type callback.

        Equivalent to ``on(event, callback_type="transform", priority=priority)``.
        Transform callbacks are exclusively invoked by :meth:`trigger_transform`
        and are used by :meth:`transform_io` to modify inputs and outputs.

        Example::

            @framework.on_transform(ToolCallEvents.TOOL_INVOKE_INPUT)
            async def preprocess(inputs, **kwargs):
                return ((modified_inputs,), kwargs)

        Args:
            event: Event name to listen for.
            priority: Execution priority (higher first).

        Returns:
            Decorator function.
        """
        return self.on(event, callback_type="transform", priority=priority)

    async def trigger_transform(self, event: str, *args, **kwargs) -> Any:
        """Trigger only transform-type callbacks and return the last result.

        Unlike :meth:`trigger`, this method runs only callbacks registered with
        ``callback_type="transform"``.  When no such callbacks exist, returns the
        sentinel :data:`_TRANSFORM_NOOP` so callers can detect a no-op and pass
        through the original value unchanged.  Registered filters are applied to
        each callback (``SKIP`` skips it, ``STOP`` ends processing, ``MODIFY``
        replaces its arguments), and callbacks registered with ``once=True`` are
        claimed before invocation, including failed or cancelled invocations.
        If every callback is skipped or stopped before
        any runs, :data:`_TRANSFORM_NOOP` is returned.

        Args:
            event: Event name to trigger.
            *args: Positional arguments forwarded to callbacks.
            **kwargs: Keyword arguments forwarded to callbacks.

        Returns:
            The return value of the last transform callback, or
            ``_TRANSFORM_NOOP`` when no transform callbacks are registered.
        """
        callbacks = [
            info for info in self._callbacks.get(event, [])
            if info.enabled and info.callback_type == "transform"
        ]
        if not callbacks:
            return _TRANSFORM_NOOP
        result: Any = _TRANSFORM_NOOP
        for info in callbacks:
            if not info.enabled:
                continue
            callback = info.callback

            # Apply filters the same way trigger() does, so per-callback
            # filters registered on transform callbacks are honoured.
            filter_result = await self._apply_filters(event, callback, args, kwargs)
            if filter_result.action == FilterAction.STOP:
                if self.enable_logging:
                    self.logger.info(f"Filter stopped transform processing: {event}")
                break
            if filter_result.action == FilterAction.SKIP:
                if self.enable_logging:
                    self.logger.debug(
                        f"Filter skipped transform callback {callback.__name__}: "
                        f"{filter_result.reason}"
                    )
                continue

            final_args, final_kwargs = _resolve_filtered_args(
                filter_result.modified_args, args,
                filter_result.modified_kwargs, kwargs,
            )
            narrowed_args, narrowed_kwargs = _narrow_call(callback, final_args, final_kwargs)
            _inject_session_if_needed(callback, narrowed_args, narrowed_kwargs)
            # Claim without yielding after filters: another trigger may hold the
            # same snapshot while this invocation is suspended in the callback.
            if not info.enabled:
                continue
            if info.once:
                info.enabled = False
            result = await callback(*narrowed_args, **narrowed_kwargs)
        return result

    async def register(
            self,
            event: str,
            callback: Callable[..., Awaitable[Any]],
            *,
            priority: int = 0,
            once: bool = False,
            namespace: str = "default",
            tags: Optional[Set[str]] = None,
            filters: Optional[List[EventFilter]] = None,
            rollback_handler: Optional[Callable] = None,
            error_handler: Optional[Callable] = None,
            max_retries: int = 0,
            retry_delay: float = 0.0,
            timeout: Optional[float] = None,
            callback_type: str = "",
    ) -> CallbackInfo:
        """Register a callback for an event.

        Args:
            event: Event name to listen for
            callback: Async callback function
            priority: Execution priority (higher first)
            once: Execute only once then disable
            namespace: Namespace for grouping
            tags: Set of tags for filtering
            filters: List of filters to apply
            rollback_handler: Function to call on rollback
            error_handler: Function to call on error
            max_retries: Maximum retry attempts
            retry_delay: Delay between retries in seconds
            timeout: Execution timeout in seconds
            callback_type:
        """
        async with self._locks["registration"]:
            return self.register_sync(
                event,
                callback,
                priority=priority,
                once=once,
                namespace=namespace,
                tags=tags,
                filters=filters,
                rollback_handler=rollback_handler,
                error_handler=error_handler,
                max_retries=max_retries,
                retry_delay=retry_delay,
                timeout=timeout,
                callback_type=callback_type,
            )

    def _collect_live_callbacks(self) -> _LiveCallbacks:
        """Collect remaining registrations once, including unhashable callables."""
        live: Set[Callable] = set()
        unhashable: List[Callable] = []
        for callbacks in self._callbacks.values():
            for ci in callbacks:
                try:
                    live.add(ci.callback)
                except TypeError:
                    unhashable.append(ci.callback)
        return live, unhashable

    def _remove_unused_callback_filters(self, callback: Callable, live_callbacks: Optional[_LiveCallbacks]) -> None:
        """Callback filters are shared across all registrations of a callable."""
        if not self._callback_filters:
            return
        try:
            if callback not in self._callback_filters:
                return
        except TypeError:
            # Unhashable callables cannot own a callback filter entry.
            return
        live, unhashable = live_callbacks if live_callbacks is not None else self._collect_live_callbacks()
        if callback not in live and callback not in unhashable:
            self._callback_filters.pop(callback, None)

    def _detach_callbacks(self, event: str, matches: Callable[[CallbackInfo], bool]) -> List[CallbackInfo]:
        """Disable removed registrations so in-flight dispatches skip them in old snapshots."""
        removed: List[CallbackInfo] = []
        kept: List[CallbackInfo] = []
        for ci in self._callbacks[event]:
            if matches(ci):
                ci.enabled = False
                removed.append(ci)
            else:
                kept.append(ci)
        if removed:
            if kept:
                self._callbacks[event] = kept
            else:
                del self._callbacks[event]
        return removed

    @staticmethod
    def _hashable_chain_callbacks(infos: List[CallbackInfo]) -> Set[Callable]:
        """Only hashable callbacks can own entries in the chain's handler maps."""
        callbacks: Set[Callable] = set()
        for ci in infos:
            try:
                callbacks.add(ci.callback)
            except TypeError:
                continue
        return callbacks

    def _cleanup_removed_names(self, event: str, removed_names: Set[str]) -> None:
        """Remove metrics and breakers only after the last registration of each name."""
        live_names = {getattr(ci.callback, "__name__", "") for ci in self._callbacks.get(event, ())}
        removed_breaker_ids = set()
        for cb_name in removed_names - live_names:
            cb_key = f"{event}:{cb_name}"
            self._metrics.pop(cb_key, None)
            breaker = self._circuit_breakers.pop(cb_key, None)
            if breaker is not None:
                removed_breaker_ids.add(id(breaker))
        if removed_breaker_ids and event in self._filters:
            remaining = [f for f in self._filters[event] if id(f) not in removed_breaker_ids]
            if remaining:
                self._filters[event] = remaining
            else:
                del self._filters[event]

    def _cleanup_removed_callback(self, event: str, callback: Callable) -> None:
        """Drop auxiliary state after removing every registration of a callable in an event."""
        self._remove_unused_callback_filters(callback, None)
        self._cleanup_removed_names(event, {getattr(callback, "__name__", "")})

        if event in self._chains:
            try:
                hash(callback)
            except TypeError:
                # Chain handler maps can only contain hashable callbacks.
                return
            self._chains[event].remove(callback)
            if not self._chains[event].callbacks:
                del self._chains[event]

    def unregister_sync(self, event: str, callback: Callable) -> None:
        """Synchronous unregistration method for internal use.

        Supports unregistering by either the original callback function or
        the wrapper function returned by the @framework.on decorator.

        Args:
            event: Event name
            callback: Callback to remove (can be original function or decorator wrapper)
        """
        # Check if event exists
        if event not in self._callbacks:
            return

        # Find the CallbackInfo to remove
        callback_to_remove = None
        for callback_info in self._callbacks[event]:
            # Check if callback matches the original function
            if callback_info.callback == callback:
                callback_to_remove = callback_info.callback
                break
            # Check if callback matches the wrapper function
            elif callback_info.wrapper == callback:
                callback_to_remove = callback_info.callback
                break
            # Check if callback is a wrapper with __wrapped__ pointing to the original
            elif hasattr(callback, '__wrapped__'):
                wrapped_func = getattr(callback, '__wrapped__', None)
                if wrapped_func is not None and callback_info.callback == wrapped_func:
                    callback_to_remove = callback_info.callback
                    break

        if callback_to_remove is not None:
            self._detach_callbacks(event, lambda ci: ci.callback == callback_to_remove)
            self._cleanup_removed_callback(event, callback_to_remove)

            if self.enable_logging:
                callback_name = getattr(callback_to_remove, '__name__', 'unknown')
                self.logger.info(f"Unregistered callback: {event} -> {callback_name}")

    async def unregister(self, event: str, callback: Callable) -> None:
        """Unregister a callback from an event.

        Supports unregistering by either the original callback function or
        the wrapper function returned by the @framework.on decorator.

        Args:
            event: Event name
            callback: Callback to remove (can be original function or decorator wrapper)
        """
        async with self._locks["registration"]:
            self.unregister_sync(event, callback)

    def _unregister_matching(self, matches: Callable[[CallbackInfo], bool]) -> None:
        """Update all affected events before checking which callbacks still have registrations."""
        removed_by_event: Dict[str, List[CallbackInfo]] = {}
        for event in list(self._callbacks):
            removed = self._detach_callbacks(event, matches)
            if removed:
                removed_by_event[event] = removed

        if not removed_by_event:
            return
        live_callbacks = self._collect_live_callbacks() if self._callback_filters else None
        for event, removed in removed_by_event.items():
            removed_names = set()
            for ci in removed:
                self._remove_unused_callback_filters(ci.callback, live_callbacks)
                removed_names.add(getattr(ci.callback, "__name__", ""))
            self._cleanup_removed_names(event, removed_names)

            chain = self._chains.get(event)
            if chain is None:
                continue
            # Chain entries belong to registrations, but handlers are shared by callable.
            removed_info_ids = {id(ci) for ci in removed}
            chain.callbacks = [ci for ci in chain.callbacks if id(ci) not in removed_info_ids]
            if not chain.callbacks:
                del self._chains[event]
                continue
            live_chain_callbacks = self._hashable_chain_callbacks(chain.callbacks)
            for cb in self._hashable_chain_callbacks(removed) - live_chain_callbacks:
                chain.rollback_handlers.pop(cb, None)
                chain.error_handlers.pop(cb, None)

    async def unregister_namespace(self, namespace: str) -> None:
        """Unregister all callbacks in a namespace.

        Args:
            namespace: Namespace to clear
        """
        async with self._locks["registration"]:
            self._unregister_matching(lambda ci: ci.namespace == namespace)

    async def unregister_by_tags(self, tags: Set[str]) -> None:
        """Unregister callbacks matching any of the given tags.

        Args:
            tags: Set of tags to match
        """
        async with self._locks["registration"]:
            self._unregister_matching(lambda ci: not ci.tags.isdisjoint(tags))

    async def unregister_event(self, event: str) -> None:
        """Unregister all callbacks for a specific event.

        Removes all callbacks, filters, chains, hooks, and circuit breakers
        associated with the event.

        Args:
            event: Event name to clear
        """
        async with self._locks["registration"]:
            removed_infos = self._callbacks.pop(event, None)
            if removed_infos:
                live_callbacks = self._collect_live_callbacks() if self._callback_filters else None
                for ci in removed_infos:
                    ci.enabled = False
                    callback = ci.callback
                    self._remove_unused_callback_filters(callback, live_callbacks)
                    cb_key = f"{event}:{getattr(callback, '__name__', '')}"
                    self._circuit_breakers.pop(cb_key, None)

            # Drop metrics recorded for this event so they don't leak after unregister
            for _k in [k for k in self._metrics if k.split(":", 1)[0] == event]:
                self._metrics.pop(_k, None)

            # Remove chain if exists
            if event in self._chains:
                del self._chains[event]

            # Remove hooks for this event
            if event in self._hooks:
                del self._hooks[event]

            # Remove event-specific filters
            if event in self._filters:
                del self._filters[event]

            if self.enable_logging:
                self.logger.info(f"Unregistered all callbacks for event: {event}")

    # ========== Triggering ==========

    async def trigger(self, event: str, *args, **kwargs) -> List[Any]:
        """Trigger an event and execute all registered callbacks.

        Executes callbacks in priority order, applying filters and collecting
        metrics. Handles errors gracefully and executes lifecycle hooks.

        Example:
            >>> await framework.trigger("user_login", username="alice")

        Args:
            event: Event name to trigger
            *args: Positional arguments for callbacks
            **kwargs: Keyword arguments for callbacks

        Returns:
            List of results from all executed callbacks
        """
        results = []

        # Record history
        if self._enable_history:
            self._event_history.append({
                "event": event,
                "args": args,
                "kwargs": kwargs,
                "timestamp": time.time()
            })

        # Execute BEFORE hooks
        await self._execute_hooks(event, HookType.BEFORE, *args, **kwargs)

        callbacks = self._callbacks.get(event, [])
        # Per-callback timings for the chain breakdown emitted below.
        chain_timings: List[tuple] = []

        for callback_info in callbacks:
            if not callback_info.enabled:
                continue

            if callback_info.callback_type == "transform":
                continue

            callback = callback_info.callback

            # Start the clock before the filters: every path below subtracts
            # start_time, and a filter can raise before the callback runs.
            start_time = time.time()

            try:
                # Apply filters
                filter_result = await self._apply_filters(
                    event, callback, args, kwargs
                )

                if filter_result.action == FilterAction.STOP:
                    if self.enable_logging:
                        self.logger.info(f"Filter stopped event processing: {event}")
                    break
                elif filter_result.action == FilterAction.SKIP:
                    if self.enable_logging:
                        self.logger.debug(
                            f"Filter skipped callback {callback.__name__}: "
                            f"{filter_result.reason}"
                        )
                    continue

                final_args, final_kwargs = _resolve_filtered_args(
                    filter_result.modified_args, args,
                    filter_result.modified_kwargs, kwargs,
                )

                # Call callback (might return coroutine or async generator)
                narrowed_args, narrowed_kwargs = _narrow_call(callback, final_args, final_kwargs)
                _inject_session_if_needed(callback, narrowed_args, narrowed_kwargs)
                callback_result = callback(*narrowed_args, **narrowed_kwargs)

                # Check if it's an async generator
                if inspect.isasyncgen(callback_result):
                    # Don't await async generators, return them directly
                    result = callback_result
                else:
                    # It's a coroutine, await it
                    result = await callback_result

                execution_time = time.time() - start_time
                chain_timings.append((_callback_owner_name(callback), execution_time))

                # Name the individual slow callback, so a slow rail chain can be
                # attributed to one hook instead of the whole event.
                if execution_time >= SLOW_CALLBACK_SECONDS:
                    # ``__qualname__`` carries the owning class for a bound rail
                    # method, so "before_invoke" points at one rail instead of
                    # every rail that implements the hook.
                    runner_logger.info(
                        "[RailChain] slow callback: event=%s callback=%s elapsed_ms=%.1f",
                        event,
                        getattr(callback, "__qualname__", None) or callback.__name__,
                        execution_time * 1000,
                    )

                # Update metrics
                if self.enable_metrics:
                    key = f"{event}:{callback.__name__}"
                    self._metrics[key].update(execution_time, is_error=False)

                # Record circuit breaker success
                cb_key = f"{event}:{callback.__name__}"
                if cb_key in self._circuit_breakers:
                    await self._circuit_breakers[cb_key].record_success(
                        event, callback
                    )

                results.append(result)

                # Handle once-only callbacks
                if callback_info.once:
                    callback_info.enabled = False

            except AbortError as e:
                execution_time = time.time() - start_time

                if self.enable_metrics:
                    key = f"{event}:{callback.__name__}"
                    self._metrics[key].update(execution_time, is_error=e.is_error)

                # An expected abort (an interrupt) is control flow, not a failure:
                # no breaker failure and no ERROR hooks.
                if e.is_error:
                    cb_key = f"{event}:{callback.__name__}"
                    if cb_key in self._circuit_breakers:
                        await self._circuit_breakers[cb_key].record_failure(event, callback)
                    await self._execute_hooks(event, HookType.ERROR, e.cause or e, *args, **kwargs)

                if self.enable_logging:
                    self._log_abort(callback, e)

                # An aborted chain is exactly when the split matters, so report
                # what ran before reraising.
                _log_callback_chain_breakdown(event, chain_timings)
                if e.cause is not None:
                    raise e.cause
                raise

            except Exception as e:
                execution_time = time.time() - start_time
                # A callback that fails slowly still owns its share of the chain.
                chain_timings.append((_callback_owner_name(callback), execution_time))

                # Update metrics
                if self.enable_metrics:
                    key = f"{event}:{callback.__name__}"
                    self._metrics[key].update(execution_time, is_error=True)

                # Record circuit breaker failure
                cb_key = f"{event}:{callback.__name__}"
                if cb_key in self._circuit_breakers:
                    await self._circuit_breakers[cb_key].record_failure(
                        event, callback
                    )

                # Execute ERROR hooks
                await self._execute_hooks(event, HookType.ERROR, e, *args, **kwargs)

                if self.enable_logging:
                    self.logger.error(
                        f"Callback execution failed: {callback.__name__} - {e}",
                        exc_info=True
                    )

        _log_callback_chain_breakdown(event, chain_timings)

        # Execute AFTER hooks
        await self._execute_hooks(event, HookType.AFTER, results, *args, **kwargs)

        return results

    async def trigger_delayed(
            self,
            event: str,
            delay: float,
            *args,
            **kwargs
    ) -> List[Any]:
        """Trigger an event after a delay.

        Args:
            event: Event name
            delay: Delay in seconds
            *args: Positional arguments
            **kwargs: Keyword arguments

        Returns:
            List of callback results
        """
        await asyncio.sleep(delay)
        return await self.trigger(event, *args, **kwargs)

    async def trigger_chain(self, event: str, *args, **kwargs) -> ChainResult:
        """Trigger callbacks as a chain with data flow.

        Executes callbacks sequentially, passing each result to the next.
        Supports rollback on failure.

        Example:
            >>> result = await framework.trigger_chain(
            >>>     "order_process",
            >>>     order_id="123"
            >>> )
            >>> if result.action == ChainAction.ROLLBACK:
            >>>     print("Order processing failed and was rolled back")

        Args:
            event: Event name
            *args: Initial positional arguments
            **kwargs: Initial keyword arguments

        Returns:
            ChainResult with execution outcome
        """
        if event not in self._chains:
            chain = CallbackChain(event)
            for callback_info in self._callbacks.get(event, []):
                chain.add(callback_info)
        else:
            chain = self._chains[event]

        context = ChainContext(
            event=event,
            initial_args=args,
            initial_kwargs=kwargs
        )

        return await chain.execute(context)

    async def trigger_parallel(self, event: str, *args, **kwargs) -> List[Any]:
        """Trigger callbacks in parallel (concurrent execution).

        All callbacks execute concurrently using asyncio.gather.
        Significantly faster than sequential trigger when callbacks
        involve I/O operations.

        Example:
            >>> # All three callbacks run concurrently
            >>> results = await framework.trigger_parallel(
            >>>     "fetch_data",
            >>>     url="https://api.example.com"
            >>> )

        Args:
            event: Event name to trigger
            *args: Positional arguments for callbacks
            **kwargs: Keyword arguments for callbacks

        Returns:
            List of results from all callbacks (excluding failed ones)
        """
        callbacks = self._callbacks.get(event, [])
        if not callbacks:
            return []

        tasks = []

        for callback_info in callbacks:
            if not callback_info.enabled:
                continue

            callback = callback_info.callback

            # Create task for each callback
            async def execute_callback(cb_info=callback_info, cb=callback):
                try:
                    # Apply filters
                    filter_result = await self._apply_filters(
                        event, cb, args, kwargs
                    )

                    if filter_result.action == FilterAction.STOP:
                        if self.enable_logging:
                            self.logger.info(f"Filter stopped processing for {event}")
                        return None
                    elif filter_result.action == FilterAction.SKIP:
                        if self.enable_logging:
                            self.logger.debug(
                                f"Filter skipped {cb.__name__}: "
                                f"{filter_result.reason}"
                            )
                        return None

                    # ``None`` means "filter left it alone"; an empty tuple/dict is a
                    # real value and must be honoured. The kwargs are copied too:
                    # without a filter they would alias the caller's dict, and the
                    # session injection below would leak into siblings and the caller.
                    final_args, final_kwargs = _resolve_filtered_args(
                        filter_result.modified_args, args,
                        filter_result.modified_kwargs, kwargs,
                        copy_kwargs=True,
                    )
                    # ``callback`` is the loop variable of the enclosing scope and is
                    # late-bound: by the time these tasks run it holds the last
                    # registered callback. Use the per-task default argument instead.
                    _inject_session_if_needed(cb, final_args, final_kwargs)

                    # Execute with timeout if specified
                    if cb_info.timeout:
                        with anyio.fail_after(cb_info.timeout):
                            result = await cb(*final_args, **final_kwargs)
                    else:
                        result = await cb(*final_args, **final_kwargs)

                    # Handle once-only callbacks
                    if cb_info.once:
                        cb_info.enabled = False

                    return result

                except Exception as e:
                    if self.enable_logging:
                        self.logger.error(
                            f"Callback {cb.__name__} failed in parallel execution: {e}"
                        )
                    return None

            tasks.append(execute_callback())

        # Execute all tasks concurrently
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Filter out None and exceptions
        clean_results = []
        for result in results:
            if result is not None and not isinstance(result, Exception):
                clean_results.append(result)
            elif isinstance(result, Exception):
                if self.enable_logging:
                    self.logger.error(f"Parallel execution exception: {result}")

        return clean_results

    async def trigger_until(
            self,
            event: str,
            condition: Callable[[Any], bool],
            *args,
            **kwargs
    ) -> Optional[Any]:
        """Trigger callbacks until a condition is satisfied.

        Executes callbacks in priority order, stopping when one returns
        a result that satisfies the condition function.

        Example:
            >>> # Stop at first result > 10
            >>> result = await framework.trigger_until(
            >>>     "compute",
            >>>     lambda x: x > 10,
            >>>     value=5
            >>> )

        Args:
            event: Event name to trigger
            condition: Function that takes result and returns bool
            *args: Positional arguments for callbacks
            **kwargs: Keyword arguments for callbacks

        Returns:
            First result that satisfies condition, or None
        """
        callbacks = self._callbacks.get(event, [])
        if not callbacks:
            return None

        for callback_info in callbacks:
            if not callback_info.enabled:
                continue

            callback = callback_info.callback

            try:
                # Apply filters
                filter_result = await self._apply_filters(
                    event, callback, args, kwargs
                )

                if filter_result.action == FilterAction.STOP:
                    break
                elif filter_result.action == FilterAction.SKIP:
                    continue

                final_args, final_kwargs = _resolve_filtered_args(
                    filter_result.modified_args, args,
                    filter_result.modified_kwargs, kwargs,
                )

                # Execute callback
                narrowed_args, narrowed_kwargs = _narrow_call(callback, final_args, final_kwargs)
                _inject_session_if_needed(callback, narrowed_args, narrowed_kwargs)
                result = await callback(*narrowed_args, **narrowed_kwargs)

                # Check condition
                if condition(result):
                    if self.enable_logging:
                        self.logger.info(
                            f"Condition satisfied by {callback.__name__}: {result}"
                        )

                    # Handle once-only callbacks
                    if callback_info.once:
                        callback_info.enabled = False

                    return result

                # Handle once-only callbacks even if condition not met
                if callback_info.once:
                    callback_info.enabled = False

            except Exception as e:
                if self.enable_logging:
                    self.logger.error(
                        f"Callback {callback.__name__} failed in trigger_until: {e}"
                    )

        return None

    async def trigger_with_timeout(
            self,
            event: str,
            timeout: float,
            *args,
            **kwargs
    ) -> List[Any]:
        """Trigger event with timeout control.

        Executes all callbacks but will abort if total execution
        time exceeds the timeout.

        Example:
            >>> results = await framework.trigger_with_timeout(
            >>>     "slow_task",
            >>>     timeout=5.0,  # 5 seconds max
            >>>     data="process_me"
            >>> )

        Args:
            event: Event name to trigger
            timeout: Maximum execution time in seconds
            *args: Positional arguments for callbacks
            **kwargs: Keyword arguments for callbacks

        Returns:
            List of callback results (may be incomplete if timeout)
        """
        try:
            with anyio.fail_after(timeout):
                return await self.trigger(event, *args, **kwargs)
        except TimeoutError:
            if self.enable_logging:
                self.logger.warning(
                    f"Event '{event}' execution timeout after {timeout}s"
                )
            return []

    async def trigger_stream(
            self,
            event: str,
            input_stream: AsyncIterator[Any],
            *args,
            **kwargs
    ) -> AsyncIterator[Any]:
        """Trigger event for each item in an async input stream.

        Processes each item from the input stream through registered callbacks,
        yielding results as they are produced. Supports callbacks that return
        regular values or async generators.

        Example:
            >>> async def data_source():
            >>>     for i in range(5):
            >>>         await asyncio.sleep(0.1)
            >>>         yield {"value": i}
            >>>
            >>> async for result in framework.trigger_stream(
            >>>     "process_item",
            >>>     data_source()
            >>> ):
            >>>     print(result)

        Args:
            event: Event name to trigger
            input_stream: Async iterator providing input items
            *args: Additional positional arguments for callbacks
            **kwargs: Additional keyword arguments for callbacks

        Yields:
            Results from callback executions for each stream item
        """
        try:
            async for item in input_stream:
                # Trigger event for this item
                results = await self.trigger(event, item, *args, **kwargs)

                # Yield each result
                for result in results:
                    # Check if result is an async generator
                    if inspect.isasyncgen(result):
                        # Yield all items from the generator
                        async for sub_item in result:
                            yield sub_item
                    else:
                        yield result

        except Exception as e:
            if self.enable_logging:
                self.logger.error(f"Stream processing error for event '{event}': {e}")
            raise

    async def trigger_generator(
            self,
            event: str,
            *args,
            **kwargs
    ) -> AsyncIterator[Any]:
        """Trigger event and aggregate async generator outputs from callbacks.

        Executes all callbacks for an event and yields items from any callbacks
        that return async generators. Regular return values are also yielded.

        Example:
            >>> @framework.on("data_stream")
            >>> async def streaming_callback():
            >>>     for i in range(10):
            >>>         await asyncio.sleep(0.05)
            >>>         yield {"data": i}
            >>>
            >>> async for item in framework.trigger_generator("data_stream"):
            >>>     print(item)

        Args:
            event: Event name to trigger
            *args: Positional arguments for callbacks
            **kwargs: Keyword arguments for callbacks

        Yields:
            All items from callbacks, including async generator outputs
        """
        # Execute BEFORE hooks
        await self._execute_hooks(event, HookType.BEFORE, *args, **kwargs)

        callbacks = self._callbacks.get(event, [])

        try:
            for callback_info in callbacks:
                if not callback_info.enabled:
                    continue

                callback = callback_info.callback

                # Same as trigger(): the error path below subtracts start_time,
                # and a filter can raise before the callback runs.
                start_time = time.time()

                try:
                    # Apply filters
                    filter_result = await self._apply_filters(
                        event, callback, args, kwargs
                    )

                    if filter_result.action == FilterAction.STOP:
                        if self.enable_logging:
                            self.logger.info(f"Filter stopped event processing: {event}")
                        break
                    elif filter_result.action == FilterAction.SKIP:
                        if self.enable_logging:
                            self.logger.debug(
                                f"Filter skipped callback {callback.__name__}: "
                                f"{filter_result.reason}"
                            )
                        continue

                    final_args, final_kwargs = _resolve_filtered_args(
                        filter_result.modified_args, args,
                        filter_result.modified_kwargs, kwargs,
                    )

                    # Execute callback
                    narrowed_args, narrowed_kwargs = _narrow_call(callback, final_args, final_kwargs)
                    _inject_session_if_needed(callback, narrowed_args, narrowed_kwargs)
                    result = callback(*narrowed_args, **narrowed_kwargs)

                    # Check if result is an async generator function (not yet called)
                    # or an async generator object
                    if inspect.isasyncgen(result):
                        # It's an async generator, iterate and yield items
                        async for item in result:
                            yield item
                    elif inspect.iscoroutine(result):
                        # It's a coroutine, await it
                        awaited_result = await result
                        # Check if awaited result is async gen
                        if inspect.isasyncgen(awaited_result):
                            async for item in awaited_result:
                                yield item
                        else:
                            yield awaited_result
                    else:
                        # Regular result
                        yield result

                    execution_time = time.time() - start_time

                    # Update metrics
                    if self.enable_metrics:
                        key = f"{event}:{callback.__name__}"
                        self._metrics[key].update(execution_time, is_error=False)

                    # Handle once-only callbacks
                    if callback_info.once:
                        callback_info.enabled = False

                except Exception as e:
                    execution_time = time.time() - start_time

                    # Update metrics
                    if self.enable_metrics:
                        key = f"{event}:{callback.__name__}"
                        self._metrics[key].update(execution_time, is_error=True)

                    if self.enable_logging:
                        self.logger.error(
                            f"Callback {callback.__name__} failed in generator mode: {e}"
                        )

                    # Execute ERROR hooks
                    await self._execute_hooks(event, HookType.ERROR, e, *args, **kwargs)

            # Execute AFTER hooks
            await self._execute_hooks(event, HookType.AFTER, *args, **kwargs)

        finally:
            # Execute CLEANUP hooks
            await self._execute_hooks(event, HookType.CLEANUP, *args, **kwargs)

    # ========== Filters ==========

    def add_filter(self, event: str, filter_obj: EventFilter) -> None:
        """Add a filter to a specific event.

        Args:
            event: Event name
            filter_obj: Filter instance
        """
        self._filters[event].append(filter_obj)

    def add_global_filter(self, filter_obj: EventFilter) -> None:
        """Add a filter that applies to all events.

        Args:
            filter_obj: Filter instance
        """
        self._global_filters.append(filter_obj)

    def add_circuit_breaker(
            self,
            event: str,
            callback: Callable,
            failure_threshold: int = 5,
            timeout: float = 60.0
    ) -> None:
        """Add circuit breaker protection to a callback.

        Args:
            event: Event name
            callback: Callback to protect
            failure_threshold: Failures before opening circuit
            timeout: Seconds before reset attempt
        """
        key = f"{event}:{callback.__name__}"
        breaker = CircuitBreakerFilter(failure_threshold, timeout)
        previous = self._circuit_breakers.get(key)
        if previous is not None and event in self._filters:
            self._filters[event] = [f for f in self._filters[event] if f is not previous]
        self._circuit_breakers[key] = breaker
        self.add_filter(event, breaker)

    async def _apply_filters(
            self,
            event: str,
            callback: Callable,
            args: tuple,
            kwargs: dict
    ) -> FilterResult:
        """Apply all relevant filters to a callback.

        Filters are applied in order: global -> event -> callback-specific.

        Args:
            event: Event name
            callback: Callback being executed
            args: Positional arguments
            kwargs: Keyword arguments

        Returns:
            FilterResult with final action and possibly modified arguments
        """
        current_args = args
        current_kwargs = kwargs

        # Collect all applicable filters
        all_filters = []
        all_filters.extend(self._global_filters)
        all_filters.extend(self._filters.get(event, []))
        all_filters.extend(self._callback_filters.get(callback, []))

        # Apply filters sequentially
        for filter_obj in all_filters:
            result = await filter_obj.filter(
                event, callback, *current_args, **current_kwargs
            )

            if result.action in [FilterAction.STOP, FilterAction.SKIP]:
                return result
            elif result.action == FilterAction.MODIFY:
                if result.modified_args is not None:
                    current_args = result.modified_args
                if result.modified_kwargs is not None:
                    current_kwargs = result.modified_kwargs

        return FilterResult(
            FilterAction.CONTINUE,
            modified_args=current_args,
            modified_kwargs=current_kwargs
        )

    # ========== Hooks ==========

    def add_hook(
            self,
            event: str,
            hook_type: HookType,
            hook: Callable
    ) -> None:
        """Add a lifecycle hook to an event.

        Args:
            event: Event name
            hook_type: Type of hook (BEFORE, AFTER, ERROR, CLEANUP)
            hook: Async function to execute
        """
        self._hooks[event][hook_type].append(hook)

    async def _execute_hooks(
            self,
            event: str,
            hook_type: HookType,
            *args,
            **kwargs
    ) -> None:
        """Execute all hooks of a specific type for an event.

        Args:
            event: Event name
            hook_type: Type of hooks to execute
            *args: Arguments to pass to hooks
            **kwargs: Keyword arguments to pass to hooks
        """
        for hook in self._hooks.get(event, {}).get(hook_type, []):
            try:
                if asyncio.iscoroutinefunction(hook):
                    await hook(*args, **kwargs)
                else:
                    hook(*args, **kwargs)
            except Exception as e:
                self.logger.error(f"Hook execution failed: {hook.__name__} - {e}")

    # ========== Metrics ==========

    def get_metrics(
            self,
            event: Optional[str] = None,
            callback: Optional[str] = None
    ) -> Dict[str, Dict[str, Any]]:
        """Get performance metrics for callbacks.

        Args:
            event: Optional event name filter
            callback: Optional callback name filter

        Returns:
            Dictionary mapping callback keys to metric dictionaries
        """
        result = {}

        for key, metrics in self._metrics.items():
            event_name, callback_name = key.split(":", 1)

            if event and event != event_name:
                continue
            if callback and callback != callback_name:
                continue

            result[key] = metrics.to_dict()

        return result

    def reset_metrics(self) -> None:
        """Reset all performance metrics."""
        self._metrics.clear()

    def get_slow_callbacks(self, threshold: float = 1.0) -> List[Dict[str, Any]]:
        """Get callbacks with average execution time above threshold.

        Args:
            threshold: Minimum average time in seconds

        Returns:
            List of slow callback information, sorted by avg_time
        """
        slow_callbacks = []

        for key, metrics in self._metrics.items():
            if metrics.avg_time > threshold:
                slow_callbacks.append({
                    "callback": key,
                    "avg_time": metrics.avg_time,
                    "max_time": metrics.max_time,
                    "call_count": metrics.call_count
                })

        return sorted(slow_callbacks, key=lambda x: x["avg_time"], reverse=True)

    # ========== History & Replay ==========

    def enable_event_history(self, enabled: bool = True) -> None:
        """Enable or disable event history recording.

        Args:
            enabled: Whether to record event history
        """
        self._enable_history = enabled

    def get_event_history(
            self,
            event: Optional[str] = None,
            since: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        """Get recorded event history.

        Args:
            event: Optional event name filter
            since: Optional datetime filter

        Returns:
            List of event records
        """
        history = list(self._event_history)

        if event:
            history = [h for h in history if h["event"] == event]

        if since:
            since_timestamp = since.timestamp()
            history = [h for h in history if h["timestamp"] >= since_timestamp]

        return history

    async def replay_events(self, since: Optional[datetime] = None) -> None:
        """Replay recorded events.

        Args:
            since: Optional datetime to replay from
        """
        history = self.get_event_history(since=since)

        for record in history:
            await self.trigger(
                record["event"],
                *record["args"],
                **record["kwargs"]
            )

    # ========== Persistence ==========

    def save_state(self, filepath: str) -> None:
        """Save framework state to file.

        Note: Does not save actual callback functions, only metadata.

        Args:
            filepath: Path to save state file
        """
        state = {
            "callbacks": {},
            "metrics": {k: v.to_dict() for k, v in self._metrics.items()},
            "history": list(self._event_history)
        }

        # Serialize callback metadata
        for event, callback_list in self._callbacks.items():
            state["callbacks"][event] = [
                {
                    "name": ci.callback.__name__,
                    "priority": ci.priority,
                    "namespace": ci.namespace,
                    "tags": list(ci.tags),
                    "enabled": ci.enabled
                }
                for ci in callback_list
            ]

        with open(filepath, 'w') as f:
            json.dump(state, f, indent=2)

    # ========== Queries ==========

    def list_events(self, namespace: Optional[str] = None) -> List[str]:
        """List all registered events.

        Args:
            namespace: Optional namespace filter

        Returns:
            List of event names
        """
        events = list(self._callbacks.keys())

        if namespace:
            filtered_events = []
            for event in events:
                if any(ci.namespace == namespace for ci in self._callbacks[event]):
                    filtered_events.append(event)
            return filtered_events

        return events

    def list_callbacks(self, event: str) -> List[Dict[str, Any]]:
        """List all callbacks registered for an event.

        Args:
            event: Event name

        Returns:
            List of callback information dictionaries
        """
        callbacks = []

        for ci in self._callbacks.get(event, []):
            info = {
                "name": ci.callback.__name__,
                "priority": ci.priority,
                "enabled": ci.enabled,
                "namespace": ci.namespace,
                "tags": list(ci.tags),
                "once": ci.once,
                "max_retries": ci.max_retries,
                "timeout": ci.timeout
            }
            callbacks.append(info)

        return callbacks

    def get_statistics(self) -> Dict[str, Any]:
        """Get overall framework statistics.

        Returns:
            Dictionary with various statistics
        """
        total_callbacks = sum(len(cbs) for cbs in self._callbacks.values())
        total_events = len(self._callbacks)

        namespaces = set()
        for callback_list in self._callbacks.values():
            for ci in callback_list:
                namespaces.add(ci.namespace)

        return {
            "total_events": total_events,
            "total_callbacks": total_callbacks,
            "namespaces": list(namespaces),
            "total_filters": len(self._global_filters) + sum(
                len(filters) for filters in self._filters.values()
            ),
            "total_chains": len(self._chains),
            "history_size": len(self._event_history),
            "metrics_collected": len(self._metrics)
        }
