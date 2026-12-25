# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the generic session runtime resource protocol and registry."""

from __future__ import annotations

import ast
import asyncio
import inspect
import sys
import threading
from pathlib import Path
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Optional

import pytest

import openjiuwen.core.foundation.runtime_resource as rr_pkg
from openjiuwen.core.foundation.runtime_resource import (
    RuntimeResourceError,
    RuntimeResourceLease,
    RuntimeResourceNonRetryableError,
    RuntimeResourceNoticeEmitter,
    RuntimeResourceProviderNotFoundError,
    RuntimeResourceScope,
    SessionRuntimeResourceProvider,
    SessionRuntimeResourceRegistry,
)
from tests.unit_tests.core.foundation.runtime_resource.fake_provider import (
    FakeNoticeEmitter,
    FakeProvider,
)


# ---------------------------------------------------------------------------
# 1. Architecture / dependency boundary (T12 pre-check)
# ---------------------------------------------------------------------------
class TestRuntimeResourceBoundaries:
    def test_public_exports_match_contract(self) -> None:
        expected = {
            "RuntimeResourceScope",
            "RuntimeResourceLease",
            "RuntimeResourceError",
            "RuntimeResourceProviderNotFoundError",
            "RuntimeResourceNonRetryableError",
            "SessionRuntimeResourceProvider",
            "RuntimeResourceNoticeEmitter",
            "SessionRuntimeResourceRegistry",
        }
        assert set(rr_pkg.__all__) == expected
        for symbol in expected:
            assert hasattr(rr_pkg, symbol)

    def test_zero_harness_host_third_party_or_vendor_coupling(self) -> None:
        pkg_dir = Path(inspect.getfile(rr_pkg)).parent
        stdlib = set(sys.stdlib_module_names)
        forbidden_tokens = (
            "agentarts",
            "huaweicloud",
            "browser",
            "playwright",
            "cdp",
            "jiuwenswarm",
        )

        for py_file in sorted(pkg_dir.glob("*.py")):
            source = py_file.read_text(encoding="utf-8")
            lowered = source.lower()
            for token in forbidden_tokens:
                assert token not in lowered, f"Forbidden token {token!r} found in {py_file.name}"

            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        assert top in stdlib, f"Non-stdlib import {alias.name!r} in {py_file.name}"
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    top = module.split(".", 1)[0]
                    if py_file.name == "protocol.py":
                        assert top in stdlib, f"protocol.py must be pure stdlib, got {module!r}"
                    else:
                        allowed_internal = module == "openjiuwen.core.common.logging" or module.startswith(
                            "openjiuwen.core.foundation.runtime_resource"
                        )
                        assert top in stdlib or allowed_internal, f"Disallowed import {module!r} in {py_file.name}"
                        assert not module.startswith("openjiuwen.harness")
                        assert not module.startswith("jiuwenswarm")


# ---------------------------------------------------------------------------
# 2. Scope, Lease immutability & redaction (T11 pre-check)
# ---------------------------------------------------------------------------
class TestScopeAndLease:
    @pytest.mark.parametrize("bad", ["", "   ", "\t\n", None, 123])
    def test_scope_rejects_empty_or_non_str_owner_scope(self, bad: Any) -> None:
        with pytest.raises(ValueError, match="owner_scope"):
            RuntimeResourceScope(owner_scope=bad, slot_key="slot-1")

    @pytest.mark.parametrize("bad", ["", "   ", "\t\n", None, 456])
    def test_scope_rejects_empty_or_non_str_slot_key(self, bad: Any) -> None:
        with pytest.raises(ValueError, match="slot_key"):
            RuntimeResourceScope(owner_scope="owner-1", slot_key=bad)

    def test_lease_freezes_containers_and_redacts_repr_str(self) -> None:
        raw_env = {"SECRET_TOKEN": "top-secret-env-val", "CA_FILE": "/tmp/ca.pem"}
        raw_headers = {"Authorization": "Bearer super-secret-key"}
        raw_meta = {"previously_delivered": False, "notice_id": "notice-xyz", "opaque": "meta-secret"}
        lease = RuntimeResourceLease(
            lease_id="lease-1",
            use_id="use-1",
            owner_scope="owner-1",
            slot_key="slot-1",
            provider_name="cloud",
            revision=2,
            env=raw_env,
            headers=raw_headers,
            args=["--endpoint", "wss://secret.example.com"],
            extra_args=["--config", "/tmp/private-use-1.json"],
            fingerprint="sha256:abcdef",
            recreated_notice="sensitive-notice-text",
            metadata=raw_meta,
        )

        # Mutating caller dicts must not mutate the lease.
        raw_env["SECRET_TOKEN"] = "mutated"
        raw_headers["Authorization"] = "mutated"
        raw_meta["opaque"] = "mutated"
        assert lease.env["SECRET_TOKEN"] == "top-secret-env-val"
        assert lease.headers["Authorization"] == "Bearer super-secret-key"
        assert lease.metadata["opaque"] == "meta-secret"

        assert isinstance(lease.env, MappingProxyType)
        assert isinstance(lease.headers, MappingProxyType)
        assert isinstance(lease.metadata, MappingProxyType)
        assert isinstance(lease.args, tuple)
        assert isinstance(lease.extra_args, tuple)

        with pytest.raises(TypeError):
            lease.env["NEW"] = "x"  # type: ignore[index]
        with pytest.raises(TypeError):
            lease.headers["NEW"] = "x"  # type: ignore[index]
        with pytest.raises(TypeError):
            lease.metadata["NEW"] = "x"  # type: ignore[index]

        rendered_repr = repr(lease)
        rendered_str = str(lease)
        assert rendered_repr == rendered_str
        for expected in (
            "lease-1",
            "use-1",
            "slot-1",
            "cloud",
            "rev=2",
            "sha256:abcdef",
            "CA_FILE",
            "SECRET_TOKEN",
            "Authorization",
            "extra_args_count=2",
        ):
            assert expected in rendered_repr
        for forbidden in (
            "top-secret-env-val",
            "/tmp/ca.pem",
            "Bearer super-secret-key",
            "wss://secret.example.com",
            "/tmp/private-use-1.json",
            "sensitive-notice-text",
            "meta-secret",
        ):
            assert forbidden not in rendered_repr

    def test_exception_hierarchy(self) -> None:
        assert issubclass(RuntimeResourceError, RuntimeError)
        assert issubclass(RuntimeResourceProviderNotFoundError, RuntimeResourceError)
        assert issubclass(RuntimeResourceNonRetryableError, RuntimeResourceError)

    def test_lease_rejects_bare_str_for_args_or_extra_args(self) -> None:
        with pytest.raises(TypeError, match="extra_args"):
            RuntimeResourceLease(
                lease_id="l1",
                use_id="u1",
                owner_scope="o1",
                slot_key="s1",
                provider_name="p",
                extra_args="--config",  # type: ignore[arg-type]
            )
        with pytest.raises(TypeError, match="args"):
            RuntimeResourceLease(
                lease_id="l1",
                use_id="u1",
                owner_scope="o1",
                slot_key="s1",
                provider_name="p",
                args="--endpoint",  # type: ignore[arg-type]
            )

    def test_runtime_checkable_protocols(self) -> None:
        assert isinstance(FakeProvider("p"), SessionRuntimeResourceProvider)
        assert isinstance(FakeNoticeEmitter(), RuntimeResourceNoticeEmitter)


# ---------------------------------------------------------------------------
# 3. Registry index, emitter, release_owner_scope_all & shutdown_all
# ---------------------------------------------------------------------------
class _FailingReleaseProvider(FakeProvider):
    async def release_owner_scope(
        self,
        owner_scope: str,
        *,
        reason: str = "",
        on_close_local: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self._record("release_entering", owner_scope=owner_scope)
        if on_close_local is not None:
            await on_close_local()
        raise RuntimeError("remote stop boom")

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        raise RuntimeError("shutdown boom")


class _NoCallbackProvider(FakeProvider):
    async def release_owner_scope(
        self,
        owner_scope: str,
        *,
        reason: str = "",
        on_close_local: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        del on_close_local
        self._record("release_without_calling_local", owner_scope=owner_scope, reason=reason)


class TestSessionRuntimeResourceRegistry:
    def test_register_lookup_require_unregister_and_list(
        self, isolated_runtime_resource_registry: type[SessionRuntimeResourceRegistry]
    ) -> None:
        reg = isolated_runtime_resource_registry
        p1 = FakeProvider("alpha")
        p2 = FakeProvider("beta")

        with pytest.raises(ValueError):
            reg.register("   ", p1)
        with pytest.raises(ValueError):
            reg.register("alpha", None)  # type: ignore[arg-type]

        reg.register(" alpha ", p1)
        reg.register("beta", p2)
        assert reg.list_names() == ["alpha", "beta"]
        assert reg.get("alpha") is p1
        assert reg.get("  ") is None
        assert reg.require("alpha") is p1

        with pytest.raises(RuntimeResourceError):
            reg.register("alpha", p2)

        reg.register("alpha", p2, overwrite=True)
        assert reg.get("alpha") is p2

        assert reg.unregister("alpha") is p2
        assert reg.unregister("alpha") is None
        assert reg.unregister("   ") is None
        with pytest.raises(RuntimeResourceProviderNotFoundError):
            reg.require("alpha")
        with pytest.raises(RuntimeResourceProviderNotFoundError):
            reg.require("   ")

    def test_notice_emitter_register_replace_and_clear(
        self, isolated_runtime_resource_registry: type[SessionRuntimeResourceRegistry]
    ) -> None:
        reg = isolated_runtime_resource_registry
        e1 = FakeNoticeEmitter(True)
        e2 = FakeNoticeEmitter(False)

        assert reg.get_notice_emitter() is None
        reg.register_notice_emitter(e1)
        assert reg.get_notice_emitter() is e1
        reg.register_notice_emitter(e2)
        assert reg.get_notice_emitter() is e2
        reg.register_notice_emitter(None)
        assert reg.get_notice_emitter() is None

    @pytest.mark.asyncio
    async def test_release_owner_scope_all_runs_on_close_local_once_and_isolates_errors(
        self, isolated_runtime_resource_registry: type[SessionRuntimeResourceRegistry]
    ) -> None:
        reg = isolated_runtime_resource_registry
        good = FakeProvider("good")
        bad = _FailingReleaseProvider("bad")
        reg.register("good", good)
        reg.register("bad", bad)

        await good.acquire(RuntimeResourceScope("owner-1", "owner-1::a"))

        close_calls = 0

        async def on_close_local() -> None:
            nonlocal close_calls
            close_calls += 1
            await asyncio.sleep(0.01)

        await reg.release_owner_scope_all("owner-1", reason="delete", on_close_local=on_close_local)

        assert close_calls == 1
        assert good.binding_lease_id("owner-1::a") is None
        assert any(e["event"] == "release_done" for e in good.events)
        assert any(e["event"] == "release_entering" for e in bad.events)

    @pytest.mark.asyncio
    async def test_release_owner_scope_all_local_error_does_not_block_remote(
        self, isolated_runtime_resource_registry: type[SessionRuntimeResourceRegistry]
    ) -> None:
        reg = isolated_runtime_resource_registry
        good = FakeProvider("good")
        reg.register("good", good)
        await good.acquire(RuntimeResourceScope("owner-2", "owner-2"))

        close_calls = 0

        async def failing_local() -> None:
            nonlocal close_calls
            close_calls += 1
            raise RuntimeError("local mcp close error")

        await reg.release_owner_scope_all("owner-2", reason="delete", on_close_local=failing_local)

        assert close_calls == 1
        assert good.binding_lease_id("owner-2") is None
        assert any(e["event"] == "release_done" for e in good.events)

    @pytest.mark.asyncio
    async def test_release_owner_scope_all_fallback_local_close_and_blank_noop(
        self, isolated_runtime_resource_registry: type[SessionRuntimeResourceRegistry]
    ) -> None:
        reg = isolated_runtime_resource_registry
        close_calls = 0

        async def on_close_local() -> None:
            nonlocal close_calls
            close_calls += 1

        # Blank owner_scope is a safe no-op.
        await reg.release_owner_scope_all("   ", on_close_local=on_close_local)
        assert close_calls == 0

        # No providers registered: on_close_local still executes once.
        await reg.release_owner_scope_all("owner-empty", on_close_local=on_close_local)
        assert close_calls == 1

        # Provider did not invoke on_close_local: registry runs it once as fallback.
        reg.register("nocb", _NoCallbackProvider("nocb"))
        await reg.release_owner_scope_all("owner-nocb", on_close_local=on_close_local)
        assert close_calls == 2

    @pytest.mark.asyncio
    async def test_shutdown_all_is_idempotent_error_isolated_and_non_blocking_on_lock(
        self, isolated_runtime_resource_registry: type[SessionRuntimeResourceRegistry]
    ) -> None:
        reg = isolated_runtime_resource_registry
        entered = asyncio.Event()
        release = asyncio.Event()

        class _BlockingShutdownProvider(FakeProvider):
            async def shutdown(self) -> None:
                self.shutdown_calls += 1
                entered.set()
                await release.wait()

        slow = _BlockingShutdownProvider("slow")
        bad = _FailingReleaseProvider("bad")
        reg.register("slow", slow)
        reg.register("bad", bad)

        shutdown_task = asyncio.create_task(reg.shutdown_all())
        await entered.wait()

        # Other threads must be able to read registry index while shutdown awaits.
        names_from_thread: list[str] = []

        def _reader() -> None:
            names_from_thread.extend(reg.list_names())

        t = threading.Thread(target=_reader)
        t.start()
        t.join(timeout=2.0)
        assert not t.is_alive(), "shutdown_all must not hold _lock across await"
        assert names_from_thread == ["bad", "slow"]

        release.set()
        await shutdown_task

        # Repeat shutdown is safe and registrations remain intact.
        await reg.shutdown_all()
        assert slow.shutdown_calls == 2
        assert bad.shutdown_calls == 2
        assert reg.list_names() == ["bad", "slow"]


# ---------------------------------------------------------------------------
# 4. FakeProvider + FakeNoticeEmitter end-to-end contract scenarios
# ---------------------------------------------------------------------------
class TestFakeProviderAndNoticeContract:
    @pytest.mark.asyncio
    async def test_same_slot_reuses_lease_id_with_distinct_use_id(self) -> None:
        provider = FakeProvider("fake")
        scope = RuntimeResourceScope("sess-A", "sess-A")

        lease1 = await provider.acquire(scope)
        assert lease1.metadata["previously_delivered"] is False
        await provider.mark_ready(scope.slot_key, lease1.use_id)
        await provider.finish_use(scope.slot_key, lease1.use_id, reason="done")

        lease2 = await provider.acquire(scope)
        assert lease2.lease_id == lease1.lease_id
        assert lease2.use_id != lease1.use_id
        assert lease2.metadata["previously_delivered"] is True
        await provider.finish_use(scope.slot_key, lease2.use_id, reason="done")

    @pytest.mark.asyncio
    async def test_failed_prepare_returns_use_and_stale_callbacks_are_ignored(self) -> None:
        provider = FakeProvider("fake")
        scope = RuntimeResourceScope("sess-A", "sess-A")

        lease1 = await provider.acquire(scope)
        # Simulated connect failure -> finish_use without mark_ready.
        await provider.finish_use(scope.slot_key, lease1.use_id, reason="connect_failed")
        assert provider.is_delivered(scope.slot_key) is False

        # Second task takes over the slot.
        lease2 = await provider.acquire(scope)
        assert lease2.use_id != lease1.use_id

        # Stale callbacks carrying lease1.use_id must NOT mutate lease2 state.
        await provider.mark_ready(scope.slot_key, lease1.use_id)
        await provider.finish_use(scope.slot_key, lease1.use_id, reason="late")
        assert provider.current_use_id(scope.slot_key) == lease2.use_id
        assert provider.is_delivered(scope.slot_key) is False
        assert any(
            e["event"] == "mark_ready" and e["use_id"] == lease1.use_id and e["stale"] is True for e in provider.events
        )
        assert any(
            e["event"] == "finish_use" and e["use_id"] == lease1.use_id and e["stale"] is True for e in provider.events
        )

        # Matching mark_ready + finish_use succeed cleanly.
        await provider.mark_ready(scope.slot_key, lease2.use_id)
        assert provider.is_delivered(scope.slot_key) is True
        await provider.finish_use(scope.slot_key, lease2.use_id, reason="done")

    @pytest.mark.asyncio
    async def test_expired_notice_persists_until_emitter_confirms_and_mark_ready(
        self, isolated_runtime_resource_registry: type[SessionRuntimeResourceRegistry]
    ) -> None:
        provider = FakeProvider("fake")
        emitter = FakeNoticeEmitter(result=False)
        isolated_runtime_resource_registry.register("fake", provider)
        isolated_runtime_resource_registry.register_notice_emitter(emitter)

        scope = RuntimeResourceScope("sess-A", "sess-A")
        first = await provider.acquire(scope)
        await provider.mark_ready(scope.slot_key, first.use_id)
        await provider.finish_use(scope.slot_key, first.use_id, reason="done")

        # Delivered instance expires -> pending notice is recorded.
        assert (
            provider.simulate_expired(
                scope.slot_key,
                notice_id="notice-1",
                message="cloud session recreated",
            )
            is True
        )

        # Retry 1: emitter fails (returns False) -> do NOT call mark_ready; finish_use keeps notice.
        rebuilt1 = await provider.acquire(scope)
        assert rebuilt1.lease_id != first.lease_id
        assert rebuilt1.revision == 2
        assert rebuilt1.recreated_notice == "cloud session recreated"
        assert rebuilt1.metadata["notice_id"] == "notice-1"
        assert rebuilt1.metadata["previously_delivered"] is False

        ok = await emitter.emit_notice(
            rebuilt1.owner_scope,
            rebuilt1.slot_key,
            rebuilt1.metadata["notice_id"],
            rebuilt1.recreated_notice,
        )
        assert ok is False
        await provider.finish_use(scope.slot_key, rebuilt1.use_id, reason="notice_unconfirmed")
        assert provider.pending_notice_id(scope.slot_key) == "notice-1"
        assert emitter.shown == []

        # Retry 2: emitter succeeds -> same notice_id -> mark_ready clears pending notice.
        emitter.result = True
        rebuilt2 = await provider.acquire(scope)
        assert rebuilt2.lease_id == rebuilt1.lease_id
        assert rebuilt2.metadata["notice_id"] == "notice-1"
        assert rebuilt2.recreated_notice == "cloud session recreated"

        ok = await emitter.emit_notice(
            rebuilt2.owner_scope,
            rebuilt2.slot_key,
            rebuilt2.metadata["notice_id"],
            rebuilt2.recreated_notice,
        )
        assert ok is True
        await provider.mark_ready(scope.slot_key, rebuilt2.use_id)
        await provider.finish_use(scope.slot_key, rebuilt2.use_id, reason="done")
        assert provider.pending_notice_id(scope.slot_key) is None
        assert len(emitter.shown) == 1

        # Next use carries no notice.
        next_use = await provider.acquire(scope)
        assert next_use.recreated_notice == ""
        assert "notice_id" not in next_use.metadata
        assert next_use.metadata["previously_delivered"] is True
        await provider.finish_use(scope.slot_key, next_use.use_id, reason="done")

    @pytest.mark.asyncio
    async def test_undelivered_instance_expiry_emits_no_false_notice(self) -> None:
        provider = FakeProvider("fake")
        scope = RuntimeResourceScope("sess-B", "sess-B")

        lease = await provider.acquire(scope)
        await provider.finish_use(scope.slot_key, lease.use_id, reason="init_failed")
        assert provider.is_delivered(scope.slot_key) is False

        recorded = provider.simulate_expired(
            scope.slot_key,
            notice_id="notice-false",
            message="should not appear",
        )
        assert recorded is False

        rebuilt = await provider.acquire(scope)
        assert rebuilt.recreated_notice == ""
        assert "notice_id" not in rebuilt.metadata
        await provider.finish_use(scope.slot_key, rebuilt.use_id, reason="done")

    @pytest.mark.asyncio
    async def test_release_owner_scope_rejects_new_acquire_and_clears_notices(self) -> None:
        provider = FakeProvider("fake")
        scope = RuntimeResourceScope("sess-C", "sess-C::alice")

        lease = await provider.acquire(scope)
        await provider.mark_ready(scope.slot_key, lease.use_id)
        await provider.finish_use(scope.slot_key, lease.use_id, reason="done")
        provider.simulate_expired(scope.slot_key, notice_id="notice-c", message="expired")
        assert provider.pending_notice_id(scope.slot_key) == "notice-c"

        order: list[str] = []

        async def close_local() -> None:
            order.append("local_closed")

        await provider.release_owner_scope("sess-C", reason="delete", on_close_local=close_local)

        assert order == ["local_closed"]
        assert provider.pending_notice_id(scope.slot_key) is None
        event_seq = [e["event"] for e in provider.events[-3:]]
        assert event_seq == ["release_closing", "release_local_closed", "release_done"]

        with pytest.raises(RuntimeResourceNonRetryableError):
            await provider.acquire(scope)
