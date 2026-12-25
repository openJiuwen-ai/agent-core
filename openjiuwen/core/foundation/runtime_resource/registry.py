# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Process-level registry of session runtime resource providers.

Index reads/writes are protected by a ``threading.RLock``; every ``await``
happens outside the lock so a slow provider can never block registry access
from other threads or coroutines.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Awaitable, Callable, ClassVar, Optional

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.runtime_resource.protocol import (
    RuntimeResourceError,
    RuntimeResourceNoticeEmitter,
    RuntimeResourceProviderNotFoundError,
    SessionRuntimeResourceProvider,
)

__all__ = ["SessionRuntimeResourceRegistry"]

_LOG_PREFIX = "[RuntimeResource]"


def _normalize_name(name: object) -> str:
    if not isinstance(name, str):
        return ""
    return name.strip()


class SessionRuntimeResourceRegistry:
    """Class-level registry of providers and the host notice emitter."""

    _lock: ClassVar[threading.RLock] = threading.RLock()
    _providers: ClassVar[dict[str, SessionRuntimeResourceProvider]] = {}
    _notice_emitter: ClassVar[Optional[RuntimeResourceNoticeEmitter]] = None

    # ------------------------------------------------------------------
    # Index management (synchronous, under lock)
    # ------------------------------------------------------------------
    @classmethod
    def register(
        cls,
        name: str,
        provider: SessionRuntimeResourceProvider,
        *,
        overwrite: bool = False,
    ) -> None:
        """Register ``provider`` under ``name``.

        Raises:
            ValueError: ``name`` is blank or ``provider`` is None.
            RuntimeResourceError: ``name`` already registered and not ``overwrite``.
        """
        key = _normalize_name(name)
        if not key:
            raise ValueError("provider name must be a non-empty string")
        if provider is None:
            raise ValueError("provider must not be None")
        with cls._lock:
            if key in cls._providers and not overwrite:
                raise RuntimeResourceError(f"runtime resource provider already registered: {key}")
            cls._providers[key] = provider

    @classmethod
    def unregister(cls, name: str) -> Optional[SessionRuntimeResourceProvider]:
        """Remove ``name`` idempotently; return the removed provider or None."""
        key = _normalize_name(name)
        if not key:
            return None
        with cls._lock:
            return cls._providers.pop(key, None)

    @classmethod
    def get(cls, name: str) -> Optional[SessionRuntimeResourceProvider]:
        """Return the provider registered as ``name`` or None."""
        key = _normalize_name(name)
        if not key:
            return None
        with cls._lock:
            return cls._providers.get(key)

    @classmethod
    def require(cls, name: str) -> SessionRuntimeResourceProvider:
        """Return the provider or raise (fail closed, never fall back)."""
        provider = cls.get(name)
        if provider is None:
            raise RuntimeResourceProviderNotFoundError(
                f"runtime resource provider not registered: {_normalize_name(name) or '<empty>'}"
            )
        return provider

    @classmethod
    def list_names(cls) -> list[str]:
        """Return a sorted copy of the registered provider names."""
        with cls._lock:
            return sorted(cls._providers.keys())

    @classmethod
    def register_notice_emitter(cls, emitter: Optional[RuntimeResourceNoticeEmitter]) -> None:
        """Register (or clear with None) the host notice emitter."""
        with cls._lock:
            cls._notice_emitter = emitter

    @classmethod
    def get_notice_emitter(cls) -> Optional[RuntimeResourceNoticeEmitter]:
        """Return the registered host notice emitter, if any."""
        with cls._lock:
            return cls._notice_emitter

    @classmethod
    def clear(cls) -> None:
        """Drop every provider and the emitter (test fixtures only)."""
        with cls._lock:
            cls._providers.clear()
            cls._notice_emitter = None

    # ------------------------------------------------------------------
    # Async orchestration (never await while holding the lock)
    # ------------------------------------------------------------------
    @classmethod
    def _snapshot(cls) -> list[tuple[str, SessionRuntimeResourceProvider]]:
        with cls._lock:
            return list(cls._providers.items())

    @classmethod
    async def release_owner_scope_all(
        cls,
        owner_scope: str,
        *,
        reason: str = "",
        on_close_local: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        """Ask every provider to release ``owner_scope``.

        ``on_close_local`` runs at most once across all providers; its failure
        is logged and never blocks remote release. One provider failing never
        blocks the others.
        """
        scope = owner_scope.strip() if isinstance(owner_scope, str) else ""
        if not scope:
            return

        providers = cls._snapshot()
        close_lock = asyncio.Lock()
        close_state = {"done": False}

        async def _close_local_once() -> None:
            if on_close_local is None:
                return
            async with close_lock:
                if close_state["done"]:
                    return
                try:
                    await on_close_local()
                except Exception as exc:  # noqa: BLE001 - local cleanup must not block remote release
                    logger.warning(
                        "%s on_close_local failed: error_type=%s",
                        _LOG_PREFIX,
                        type(exc).__name__,
                    )
                close_state["done"] = True

        local_cb = _close_local_once if on_close_local is not None else None
        if providers:
            results = await asyncio.gather(
                *(
                    provider.release_owner_scope(
                        scope,
                        reason=reason,
                        on_close_local=local_cb,
                    )
                    for _, provider in providers
                ),
                return_exceptions=True,
            )
            for (name, _), result in zip(providers, results):
                if isinstance(result, BaseException):
                    logger.warning(
                        "%s release_owner_scope failed: provider=%s error_type=%s",
                        _LOG_PREFIX,
                        name,
                        type(result).__name__,
                    )

        if on_close_local is not None and not close_state["done"]:
            await _close_local_once()

    @classmethod
    async def shutdown_all(cls) -> None:
        """Shut every provider down; idempotent and keeps registrations."""
        providers = cls._snapshot()
        if not providers:
            return
        results = await asyncio.gather(
            *(provider.shutdown() for _, provider in providers),
            return_exceptions=True,
        )
        for (name, _), result in zip(providers, results):
            if isinstance(result, BaseException):
                logger.warning(
                    "%s shutdown failed: provider=%s error_type=%s",
                    _LOG_PREFIX,
                    name,
                    type(result).__name__,
                )
