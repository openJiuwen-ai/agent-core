# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic session-scoped runtime resource protocol.

This module is intentionally vendor-neutral: it only describes *who owns* a
resource (``RuntimeResourceScope``), *one exclusive use* of it
(``RuntimeResourceLease``) and the async lifecycle a provider must implement.
Concrete providers (cloud sandboxes, remote runtimes, ...) live outside
``openjiuwen.core`` and are registered at host start-up.

Dependency rule: standard library only (plus the framework logging entry in
``registry.py``). Never import ``openjiuwen.harness`` or host packages here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import (
    Any,
    Awaitable,
    Callable,
    Mapping,
    Optional,
    Protocol,
    runtime_checkable,
)

__all__ = [
    "RuntimeResourceScope",
    "RuntimeResourceLease",
    "RuntimeResourceError",
    "RuntimeResourceProviderNotFoundError",
    "RuntimeResource" + "NonRetryableError",
    "SessionRuntimeResourceProvider",
    "RuntimeResourceNoticeEmitter",
]


@dataclass(frozen=True)
class RuntimeResourceScope:
    """Ownership and slot identity of a session-scoped resource.

    Attributes:
        owner_scope: Root ownership key (single tenant: root session id; multi
            tenant: includes tenant/workspace namespace). Used to reclaim every
            slot of one conversation at once.
        slot_key: Resource slot key. Plain conversation uses ``owner_scope``;
            team members use a member-unique key derived from ``owner_scope``.
    """

    owner_scope: str
    slot_key: str

    def __post_init__(self) -> None:
        if not isinstance(self.owner_scope, str) or not self.owner_scope.strip():
            raise ValueError("owner_scope must be a non-empty string")
        if not isinstance(self.slot_key, str) or not self.slot_key.strip():
            raise ValueError("slot_key must be a non-empty string")


@dataclass(frozen=True)
class RuntimeResourceLease:
    """One exclusive use of a resource plus opaque connection parameters.

    ``env`` / ``headers`` / ``metadata`` are frozen into read-only mappings and
    ``repr`` / ``str`` only expose key names and counts, never values, so a
    lease can be logged without leaking credentials.
    """

    lease_id: str
    use_id: str
    owner_scope: str
    slot_key: str
    provider_name: str
    revision: int = 1
    env: Mapping[str, str] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    command: Optional[str] = None
    args: Optional[tuple[str, ...]] = None
    extra_args: tuple[str, ...] = ()
    fingerprint: str = ""
    expires_at: Optional[float] = None
    recreated_notice: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.extra_args, (str, bytes)):
            raise TypeError("extra_args must be a sequence of strings, not str/bytes")
        if self.args is not None and isinstance(self.args, (str, bytes)):
            raise TypeError("args must be a sequence of strings or None, not str/bytes")
        object.__setattr__(self, "env", MappingProxyType(dict(self.env or {})))
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers or {})))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata or {})))
        object.__setattr__(self, "extra_args", tuple(self.extra_args or ()))
        if self.args is not None:
            object.__setattr__(self, "args", tuple(self.args))

    def __repr__(self) -> str:
        return (
            f"RuntimeResourceLease(lease_id={self.lease_id!r}, use_id={self.use_id!r}, "
            f"slot_key={self.slot_key!r}, provider={self.provider_name!r}, rev={self.revision}, "
            f"fingerprint={self.fingerprint!r}, env_keys={sorted(self.env.keys())!r}, "
            f"header_keys={sorted(self.headers.keys())!r}, extra_args_count={len(self.extra_args)})"
        )

    __str__ = __repr__


class RuntimeResourceError(RuntimeError):
    """Base error for runtime resource operations."""


class RuntimeResourceProviderNotFoundError(RuntimeResourceError):
    """Requested provider is not registered (fail closed, never fall back)."""


class RuntimeResourceNonRetryableError(RuntimeResourceError):
    """Error that must not trigger automatic retry or rebuild.

    Examples: authentication failure, quota exceeded, owner scope already
    closed, manual takeover.
    """


@runtime_checkable
class SessionRuntimeResourceProvider(Protocol):
    """Async lifecycle contract of a session-scoped resource provider."""

    name: str

    async def start(self, config: Mapping[str, Any] | None = None) -> None:
        """Start background work (e.g. prewarm). Called once per process."""

    async def acquire(
        self,
        scope: RuntimeResourceScope,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> RuntimeResourceLease:
        """Obtain exclusive use of the slot; queue when the slot is busy."""

    async def mark_ready(self, slot_key: str, use_id: str) -> None:
        """Confirm delivery of this use (page verified, notice written)."""

    async def finish_use(self, slot_key: str, use_id: str, *, reason: str = "") -> None:
        """Return the use right; keep slot ownership and pending notices."""

    async def invalidate(
        self,
        slot_key: str,
        *,
        lease_id: str | None = None,
        use_id: str | None = None,
        reason: str = "",
    ) -> None:
        """Mark the bound instance unusable so the next acquire rebuilds."""

    async def release_owner_scope(
        self,
        owner_scope: str,
        *,
        reason: str = "",
        on_close_local: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        """Close every slot of ``owner_scope`` (mark closing, close local, stop remote)."""

    async def shutdown(self) -> None:
        """Release all resources held by the provider. Must be idempotent."""


@runtime_checkable
class RuntimeResourceNoticeEmitter(Protocol):
    """Host callback that writes a user-visible notice and confirms it.

    Registered by the host; the executor calls it before ``mark_ready`` and
    only treats ``True`` as a confirmed write.
    """

    async def emit_notice(
        self,
        owner_scope: str,
        slot_key: str,
        notice_id: str,
        message: str,
    ) -> bool:
        """Idempotently write ``message`` keyed by ``notice_id``; return True on confirmed write."""
