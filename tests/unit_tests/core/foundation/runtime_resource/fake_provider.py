# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""In-memory test doubles for the runtime resource protocol.

Shared by runtime resource, browser service and host lifecycle tests:

* ``FakeProvider`` implements all seven ``SessionRuntimeResourceProvider``
  methods with ``use_id`` CAS, scripted failures, expiry simulation and an
  ordered ``events`` audit log.
* ``FakeNoticeEmitter`` implements ``RuntimeResourceNoticeEmitter`` with a
  configurable result and ``notice_id`` de-duplication.
* ``registry_isolation`` / ``isolated_runtime_resource_registry`` snapshot and
  restore ``SessionRuntimeResourceRegistry`` global state.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterator, Mapping, Optional

import pytest

from openjiuwen.core.foundation.runtime_resource import (
    RuntimeResourceLease,
    RuntimeResourceNonRetryableError,
    RuntimeResourceScope,
    SessionRuntimeResourceRegistry,
)

__all__ = [
    "FakeProvider",
    "FakeNoticeEmitter",
    "registry_isolation",
    "isolated_runtime_resource_registry",
]


@dataclass
class _Binding:
    lease_id: str
    owner_scope: str
    revision: int
    delivered: bool = False
    current_use_id: Optional[str] = None
    current_notice_id: str = ""
    idle_since: Optional[float] = None


@dataclass
class _PendingNotice:
    owner_scope: str
    notice_id: str
    message: str


class FakeProvider:
    """Pure in-memory ``SessionRuntimeResourceProvider`` for contract tests.

    Same ``slot_key`` keeps a stable ``lease_id`` across uses and gets a new
    ``use_id`` on every ``acquire``. A busy slot makes later acquirers wait
    (FIFO via ``asyncio.Condition``). Late ``mark_ready`` / ``finish_use``
    calls carrying an old ``use_id`` are ignored and logged with ``stale=True``.
    """

    def __init__(self, name: str = "fake") -> None:
        self.name = name
        self.events: list[dict[str, Any]] = []
        self.started_config: Optional[Mapping[str, Any]] = None
        self.start_calls = 0
        self.shutdown_calls = 0
        self._bindings: dict[str, _Binding] = {}
        self._next_revision: dict[str, int] = {}
        self._pending: dict[str, _PendingNotice] = {}
        self._closed_scopes: set[str] = set()
        self._script: deque[Any] = deque()
        self._lease_seq = itertools.count(1)
        self._use_seq = itertools.count(1)
        self._cond: Optional[asyncio.Condition] = None
        self.release_delay: float = 0.0

    # -- scripting helpers ------------------------------------------------
    def script_acquire(self, *items: Any) -> None:
        """Queue acquire outcomes.

        Each item is either an exception (instance or class) to raise, or a
        mapping of lease field overrides (``lease_id``, ``use_id``,
        ``revision``, ``env``, ``headers``, ``extra_args``, ``args``,
        ``command``, ``recreated_notice``, ``metadata``, ...).
        """
        self._script.extend(items)

    def simulate_expired(self, slot_key: str, *, notice_id: str, message: str) -> bool:
        """Simulate the bound instance expiring remotely.

        Only an already delivered instance records a pending notice; an
        undelivered one is silently unbound (no false notice). Returns True
        when a notice was recorded.
        """
        binding = self._bindings.pop(slot_key, None)
        if binding is None:
            self._record("simulate_expired", slot_key=slot_key, applied=False)
            return False
        self._next_revision[slot_key] = binding.revision + 1
        recorded = binding.delivered
        if recorded:
            self._pending[slot_key] = _PendingNotice(binding.owner_scope, notice_id, message)
        self._record(
            "simulate_expired",
            slot_key=slot_key,
            lease_id=binding.lease_id,
            applied=True,
            notice_recorded=recorded,
        )
        self._notify()
        return recorded

    # -- inspection helpers -----------------------------------------------
    def pending_notice_id(self, slot_key: str) -> Optional[str]:
        pending = self._pending.get(slot_key)
        return pending.notice_id if pending else None

    def current_use_id(self, slot_key: str) -> Optional[str]:
        binding = self._bindings.get(slot_key)
        return binding.current_use_id if binding else None

    def binding_lease_id(self, slot_key: str) -> Optional[str]:
        binding = self._bindings.get(slot_key)
        return binding.lease_id if binding else None

    def is_delivered(self, slot_key: str) -> bool:
        binding = self._bindings.get(slot_key)
        return bool(binding and binding.delivered)

    def event_names(self) -> list[str]:
        return [event["event"] for event in self.events]

    # -- protocol ---------------------------------------------------------
    async def start(self, config: Mapping[str, Any] | None = None) -> None:
        self.start_calls += 1
        self.started_config = config
        self._record("start", config_keys=sorted((config or {}).keys()))

    async def acquire(
        self,
        scope: RuntimeResourceScope,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> RuntimeResourceLease:
        slot_key = scope.slot_key
        self._record("acquire", owner_scope=scope.owner_scope, slot_key=slot_key)
        self._raise_if_closed(scope.owner_scope)

        override: dict[str, Any] = {}
        if self._script:
            item = self._script.popleft()
            if isinstance(item, BaseException) or (isinstance(item, type) and issubclass(item, BaseException)):
                self._record("acquire_failed", slot_key=slot_key, error_type=_type_name(item))
                raise item
            override = dict(item)

        cond = self._condition()
        async with cond:
            while True:
                self._raise_if_closed(scope.owner_scope)
                binding = self._bindings.get(slot_key)
                if binding is None or binding.current_use_id is None:
                    break
                await cond.wait()

            binding = self._bindings.get(slot_key)
            if binding is None:
                revision = int(override.get("revision", self._next_revision.get(slot_key, 1)))
                binding = _Binding(
                    lease_id=str(override.get("lease_id") or f"{self.name}-lease-{next(self._lease_seq)}"),
                    owner_scope=scope.owner_scope,
                    revision=revision,
                )
                self._bindings[slot_key] = binding
                self._record(
                    "instance_created",
                    slot_key=slot_key,
                    lease_id=binding.lease_id,
                    revision=binding.revision,
                )

            previously_delivered = binding.delivered
            use_id = str(override.get("use_id") or f"{self.name}-use-{next(self._use_seq)}")
            binding.current_use_id = use_id
            pending = self._pending.get(slot_key)
            binding.current_notice_id = pending.notice_id if pending else ""

        metadata = {"previously_delivered": previously_delivered}
        if pending is not None:
            metadata["notice_id"] = pending.notice_id
        metadata.update(dict(override.get("metadata") or {}))
        lease = RuntimeResourceLease(
            lease_id=binding.lease_id,
            use_id=use_id,
            owner_scope=scope.owner_scope,
            slot_key=slot_key,
            provider_name=self.name,
            revision=binding.revision,
            env=override.get("env") or {},
            headers=override.get("headers") or {},
            command=override.get("command"),
            args=override.get("args"),
            extra_args=override.get("extra_args") or (),
            fingerprint=str(override.get("fingerprint", "")),
            expires_at=override.get("expires_at"),
            recreated_notice=str(override.get("recreated_notice", pending.message if pending else "")),
            metadata=metadata,
        )
        self._record(
            "acquired",
            slot_key=slot_key,
            lease_id=lease.lease_id,
            use_id=use_id,
            revision=lease.revision,
            notice_id=metadata.get("notice_id", ""),
        )
        return lease

    async def mark_ready(self, slot_key: str, use_id: str) -> None:
        binding = self._bindings.get(slot_key)
        if binding is None or binding.current_use_id != use_id:
            self._record("mark_ready", slot_key=slot_key, use_id=use_id, stale=True)
            return
        binding.delivered = True
        cleared = ""
        pending = self._pending.get(slot_key)
        if pending is not None and pending.notice_id == binding.current_notice_id:
            cleared = pending.notice_id
            self._pending.pop(slot_key, None)
        self._record(
            "mark_ready",
            slot_key=slot_key,
            use_id=use_id,
            stale=False,
            cleared_notice_id=cleared,
        )

    async def finish_use(self, slot_key: str, use_id: str, *, reason: str = "") -> None:
        binding = self._bindings.get(slot_key)
        if binding is None or binding.current_use_id != use_id:
            self._record("finish_use", slot_key=slot_key, use_id=use_id, reason=reason, stale=True)
            return
        binding.current_use_id = None
        binding.current_notice_id = ""
        binding.idle_since = time.monotonic()
        self._record("finish_use", slot_key=slot_key, use_id=use_id, reason=reason, stale=False)
        await self._notify_async()

    async def invalidate(
        self,
        slot_key: str,
        *,
        lease_id: str | None = None,
        use_id: str | None = None,
        reason: str = "",
    ) -> None:
        binding = self._bindings.get(slot_key)
        if (
            binding is None
            or (lease_id is not None and binding.lease_id != lease_id)
            or (use_id is not None and binding.current_use_id != use_id)
        ):
            self._record("invalidate", slot_key=slot_key, reason=reason, stale=True)
            return
        self._bindings.pop(slot_key, None)
        self._next_revision[slot_key] = binding.revision + 1
        self._record(
            "invalidate",
            slot_key=slot_key,
            lease_id=binding.lease_id,
            reason=reason,
            stale=False,
        )
        await self._notify_async()

    async def release_owner_scope(
        self,
        owner_scope: str,
        *,
        reason: str = "",
        on_close_local: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self._closed_scopes.add(owner_scope)
        for slot_key in [key for key, item in self._pending.items() if item.owner_scope == owner_scope]:
            self._pending.pop(slot_key, None)
        self._record("release_closing", owner_scope=owner_scope, reason=reason)
        await self._notify_async()
        if on_close_local is not None:
            await on_close_local()
            self._record("release_local_closed", owner_scope=owner_scope)
        if self.release_delay:
            await asyncio.sleep(self.release_delay)
        stopped = [key for key, item in self._bindings.items() if item.owner_scope == owner_scope]
        for slot_key in stopped:
            binding = self._bindings.pop(slot_key)
            self._record("release_stopped", owner_scope=owner_scope, slot_key=slot_key, lease_id=binding.lease_id)
        self._record("release_done", owner_scope=owner_scope, stopped=len(stopped))

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        stopped = len(self._bindings)
        self._bindings.clear()
        self._record("shutdown", stopped=stopped)
        await self._notify_async()

    # -- internals --------------------------------------------------------
    def _record(self, event: str, **fields: Any) -> None:
        self.events.append({"event": event, **fields})

    def _raise_if_closed(self, owner_scope: str) -> None:
        if owner_scope in self._closed_scopes:
            raise RuntimeResourceNonRetryableError("owner scope is closing")

    def _condition(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    def _notify(self) -> None:
        cond = self._cond
        if cond is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._notify_async())

    async def _notify_async(self) -> None:
        cond = self._cond
        if cond is None:
            return
        async with cond:
            cond.notify_all()


class FakeNoticeEmitter:
    """``RuntimeResourceNoticeEmitter`` double with configurable outcome.

    ``result`` may be ``True`` / ``False`` or an exception (instance or class)
    to raise. Successful writes are de-duplicated by ``notice_id`` in
    ``shown`` while every call is recorded in ``calls``.
    """

    def __init__(self, result: Any = True) -> None:
        self.result = result
        self.calls: list[tuple[str, str, str, str]] = []
        self.shown: list[tuple[str, str, str, str]] = []
        self._shown_ids: set[str] = set()

    async def emit_notice(self, owner_scope: str, slot_key: str, notice_id: str, message: str) -> bool:
        self.calls.append((owner_scope, slot_key, notice_id, message))
        outcome = self.result
        if isinstance(outcome, BaseException) or (isinstance(outcome, type) and issubclass(outcome, BaseException)):
            raise outcome
        if outcome is True and notice_id not in self._shown_ids:
            self._shown_ids.add(notice_id)
            self.shown.append((owner_scope, slot_key, notice_id, message))
        return outcome is True


@contextlib.contextmanager
def registry_isolation() -> Iterator[None]:
    """Snapshot, clear and always restore ``SessionRuntimeResourceRegistry``."""
    registry = SessionRuntimeResourceRegistry
    with registry._lock:
        saved_providers = dict(registry._providers)
        saved_emitter = registry._notice_emitter
    registry.clear()
    try:
        yield
    finally:
        with registry._lock:
            registry._providers.clear()
            registry._providers.update(saved_providers)
            registry._notice_emitter = saved_emitter


@pytest.fixture
def isolated_runtime_resource_registry() -> Iterator[type[SessionRuntimeResourceRegistry]]:
    """Pytest fixture form of :func:`registry_isolation`."""
    with registry_isolation():
        yield SessionRuntimeResourceRegistry


def _type_name(item: Any) -> str:
    return item.__name__ if isinstance(item, type) else type(item).__name__
