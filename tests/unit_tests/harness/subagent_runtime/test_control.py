# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for subagent_runtime SubagentControl."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import AgentError, ExecutionError, ValidationError, build_error
from openjiuwen.core.session.agent import Session
from openjiuwen.harness.subagent_runtime.config import SubagentRuntimeConfig
from openjiuwen.harness.subagent_runtime.control import SubagentControl
from openjiuwen.harness.subagent_runtime.instance import SubagentInstance
from openjiuwen.harness.subagent_runtime.models import (
    SpawnResult,
    SubagentCreateOptions,
    SubagentRecord,
    SubagentStatus,
    SubagentStatusKind,
    UserInputOp,
)
from openjiuwen.harness.subagent_runtime.persistence import merge_subagent_bucket, read_subagent_bucket
from openjiuwen.harness.tools.subagent._control_registry import get_subagent_control, release_subagent_control
from openjiuwen.harness.tools.subagent.thinking_hook import register_subagent_thinking_hook
from tests.unit_tests.harness.subagent_runtime.test_instance import MockAgent
from tests.unit_tests.harness.subagent_runtime.test_session_manager import MockParentAgent, MockSession as ManagerSession


@dataclass
class ControlParentAgent(MockParentAgent):
    mock_agent: MockAgent = field(default_factory=MockAgent)
    workspace_root: str | None = None

    @property
    def deep_config(self):
        if self.workspace_root is None:
            return None
        return SimpleNamespace(workspace=self.workspace_root)

    def create_subagent(
        self,
        subagent_type: str,
        subsession_id: str,
        browser_capabilities: list[str] | None = None,
        parent_session_id: str | None = None,
    ) -> MockAgent:
        super().create_subagent(
            subagent_type,
            subsession_id,
            browser_capabilities,
            parent_session_id=parent_session_id,
        )
        return MockAgent(
            output=self.mock_agent.output,
            delay_s=self.mock_agent.delay_s,
            stream_error=self.mock_agent.stream_error,
            prepare_error=self.mock_agent.prepare_error,
        )


def _control(
    *,
    parent: ControlParentAgent | None = None,
    config: SubagentRuntimeConfig | None = None,
    parent_session_id: str = "parent",
) -> SubagentControl:
    return SubagentControl(
        parent or ControlParentAgent(),
        parent_session_id,
        config=config,
    )


def _patch_create_session(session: ManagerSession | None = None):
    def _factory(**kwargs) -> ManagerSession:
        return session or ManagerSession()

    return patch(
        "openjiuwen.harness.subagent_runtime.session_manager.create_agent_session",
        side_effect=_factory,
    )


@asynccontextmanager
async def _patched_control(*, parent: ControlParentAgent | None = None, config: SubagentRuntimeConfig | None = None):
    control = _control(parent=parent, config=config)
    with _patch_create_session(), patch(
        "openjiuwen.harness.subagent_runtime.control.WAIT_TIMEOUT_MS_MIN",
        100,
    ):
        try:
            yield control
        finally:
            for sid in list(control._manager.list_ids()):
                await control._manager.remove(sid, reason="test_cleanup")
                control._registry.release(sid)


async def _wait_for_turn(agent: MockAgent, *, extra_s: float = 0.05) -> None:
    await asyncio.sleep(agent.delay_s + extra_s)


@pytest.mark.asyncio
async def test_spawn_returns_pending_init() -> None:
    async with _patched_control() as control:
        result = await control.spawn("explore", "hello")

        assert result.status.kind is SubagentStatusKind.PENDING_INIT
        assert control.get_status(result.subagent_id).kind is SubagentStatusKind.PENDING_INIT
        assert control._registry.find_metadata(result.subagent_id) is not None


@pytest.mark.asyncio
async def test_spawn_create_failure_rolls_back_quota() -> None:
    parent = ControlParentAgent(
        create_error=build_error(
            StatusCode.DEEPAGENT_CREATE_SUBAGENT_NOT_FOUND,
            error_msg="missing",
        ),
    )
    control = _control(parent=parent, config=SubagentRuntimeConfig(max_subagents=1))

    with pytest.raises(AgentError):
        await control.spawn("explore", "hello")

    assert control._registry.count == 0


@pytest.mark.asyncio
async def test_spawn_enqueue_failure_releases_quota_and_removes_instance() -> None:
    control = _control(config=SubagentRuntimeConfig(max_subagents=1))
    calls = {"count": 0}
    original_enqueue = SubagentInstance.enqueue

    async def enqueue_maybe_fail(self, op: UserInputOp) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("enqueue failed")
        await original_enqueue(self, op)

    with _patch_create_session():
        with patch.object(SubagentInstance, "enqueue", enqueue_maybe_fail):
            with pytest.raises(RuntimeError, match="enqueue failed"):
                await control.spawn("explore", "hello")

    assert control._registry.count == 0
    assert control._manager.list_ids() == []


@pytest.mark.asyncio
async def test_wait_all_semantics() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.05))
    async with _patched_control(parent=parent) as control:
        first = await control.spawn("explore", "one")
        second = await control.spawn("explore", "two")
        await _wait_for_turn(parent.mock_agent)

        wait_result = await control.wait([first.subagent_id, second.subagent_id], timeout_ms=500)

        assert wait_result.timed_out is False
        assert wait_result.statuses[first.subagent_id].kind is SubagentStatusKind.COMPLETED
        assert wait_result.statuses[second.subagent_id].kind is SubagentStatusKind.COMPLETED
        assert set(wait_result.results) == {first.subagent_id, second.subagent_id}


@pytest.mark.asyncio
async def test_wait_not_found_does_not_short_circuit() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.05))
    async with _patched_control(parent=parent) as control:
        live = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)

        wait_result = await control.wait(["missing-id", live.subagent_id], timeout_ms=500)

        assert wait_result.statuses["missing-id"].kind is SubagentStatusKind.NOT_FOUND
        assert wait_result.statuses[live.subagent_id].kind is SubagentStatusKind.COMPLETED
        assert wait_result.timed_out is False


@pytest.mark.asyncio
async def test_wait_timeout_keeps_subagent_running() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.2))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "slow")

        with patch("openjiuwen.harness.subagent_runtime.control.WAIT_TIMEOUT_MS_MIN", 50):
            first_wait = await control.wait([spawned.subagent_id], timeout_ms=50)
        assert first_wait.timed_out is True
        assert first_wait.statuses[spawned.subagent_id].kind is SubagentStatusKind.RUNNING

        await _wait_for_turn(parent.mock_agent)
        second_wait = await control.wait([spawned.subagent_id], timeout_ms=500)
        assert second_wait.timed_out is False
        assert second_wait.statuses[spawned.subagent_id].kind is SubagentStatusKind.COMPLETED


@pytest.mark.asyncio
async def test_wait_deduplicates_ids() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)

        wait_result = await control.wait([spawned.subagent_id, spawned.subagent_id], timeout_ms=500)

        assert set(wait_result.statuses) == {spawned.subagent_id}
        assert wait_result.timed_out is False


@pytest.mark.asyncio
async def test_get_status_and_subscribe_status() -> None:
    async with _patched_control() as control:
        assert control.get_status("missing").kind is SubagentStatusKind.NOT_FOUND

        with pytest.raises(AgentError):
            control.subscribe_status("missing")

        spawned = await control.spawn("explore", "hello")
        receiver = control.subscribe_status(spawned.subagent_id)
        assert receiver.current().kind is SubagentStatusKind.PENDING_INIT


@pytest.mark.asyncio
async def test_close_idle_instance() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent, config=SubagentRuntimeConfig(max_subagents=1)) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)

        previous = await control.close(spawned.subagent_id, reason="manual")

        assert previous.kind is SubagentStatusKind.COMPLETED
        assert control.get_status(spawned.subagent_id).kind is SubagentStatusKind.NOT_FOUND
        assert control._registry.count == 0
        assert control.list_live() == []


@pytest.mark.asyncio
async def test_close_running_instance_raises() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.2))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)

        with pytest.raises(ExecutionError, match="cannot close running subagent"):
            await control.close(spawned.subagent_id)

        assert control._manager.find(spawned.subagent_id) is not None


@pytest.mark.asyncio
async def test_lru_evicts_idle_instance_when_full() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True)
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent, config=config) as control:
        first = await control.spawn("explore", "first")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([first.subagent_id], timeout_ms=500)
        second = await control.spawn("explore", "second")

        assert first.subagent_id != second.subagent_id
        assert control.get_status(first.subagent_id).kind is SubagentStatusKind.NOT_FOUND
        assert control._registry.find_metadata(first.subagent_id) is None
        assert control._registry.find_metadata(second.subagent_id) is not None


@pytest.mark.asyncio
async def test_lru_does_not_evict_running_instance() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True, spawn_slot_wait_timeout_s=0)
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.2))
    async with _patched_control(parent=parent, config=config) as control:
        running = await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)

        with pytest.raises(ValidationError):
            await control.spawn("explore", "blocked")

        assert control._manager.find(running.subagent_id) is not None
        assert control._registry.count == 1


@pytest.mark.asyncio
async def test_spawn_waits_for_running_slot_and_keeps_evicted_result() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True)
    parent = ControlParentAgent(mock_agent=MockAgent(output="first done", delay_s=0.2))
    async with _patched_control(parent=parent, config=config) as control:
        first = await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)
        loop = asyncio.get_running_loop()
        started = loop.time()
        second = await control.spawn("explore", "queued")
        assert loop.time() - started >= 0.1
        assert control._manager.find(first.subagent_id) is None
        result = await control.wait([first.subagent_id], timeout_ms=500)
        assert result.statuses[first.subagent_id].kind is SubagentStatusKind.COMPLETED
        assert result.results[first.subagent_id] == "first done"
        assert control._registry.find_metadata(second.subagent_id) is not None


@pytest.mark.asyncio
async def test_spawn_slot_wait_times_out_without_leaking_quota() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True, spawn_slot_wait_timeout_s=0.15)
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=1.0))
    async with _patched_control(parent=parent, config=config) as control:
        await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)
        with pytest.raises(ValidationError):
            await control.spawn("explore", "blocked")
        assert control._registry.count == 1
        assert control._slot_waiters == []


@pytest.mark.asyncio
async def test_parallel_spawns_beyond_running_cap_are_rejected() -> None:
    config = SubagentRuntimeConfig(max_subagents=2, max_concurrent_running=2, enable_lru_eviction=True)
    parent = ControlParentAgent(mock_agent=MockAgent(output="ok", delay_s=0.2))
    async with _patched_control(parent=parent, config=config) as control:
        outcomes = await asyncio.gather(
            *(control.spawn("explore", f"task {i}") for i in range(5)),
            return_exceptions=True,
        )
        spawned = [item for item in outcomes if isinstance(item, SpawnResult)]
        rejected = [item for item in outcomes if isinstance(item, BaseException)]
        assert len(spawned) == 2
        assert len(rejected) == 3
        assert all("Concurrent subagent limit reached" in str(item) for item in rejected)
        assert control._registry.count == 2


@pytest.mark.asyncio
async def test_cancelled_slot_wait_leaves_no_reservation() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True)
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=1.0))
    async with _patched_control(parent=parent, config=config) as control:
        await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)
        pending = asyncio.create_task(control.spawn("explore", "blocked"))
        await asyncio.sleep(0.05)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert control._registry.count == 1
        assert control._slot_waiters == []


@pytest.mark.asyncio
async def test_concurrent_sticky_spawns_waiting_for_slot_create_one_instance() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True)
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.1))
    async with _patched_control(parent=parent, config=config) as control:
        await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)
        results = await asyncio.gather(
            control.spawn("verification_agent", "a"),
            control.spawn("verification_agent", "b"),
            return_exceptions=True,
        )
        errors = [item for item in results if isinstance(item, Exception)]
        assert len(errors) == 1
        assert "subagent already live" in str(errors[0])
        assert control._registry.count == 1
        assert len(control._manager.list_ids()) == 1
        assert control._claimed_sids == set()


@pytest.mark.asyncio
async def test_cancel_all_fails_spawn_waiting_for_slot() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True)
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=1.0))
    async with _patched_control(parent=parent, config=config) as control:
        await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)
        pending = asyncio.create_task(control.spawn("explore", "blocked"))
        await asyncio.sleep(0.05)
        await control.cancel_all(reason="parent_ended")
        with pytest.raises(Exception, match="subagent spawn cancelled"):
            await pending
        assert control._registry.count == 0
        assert control._manager.list_ids() == []


@pytest.mark.asyncio
async def test_spawn_cancelled_after_slot_reserved_releases_reservation() -> None:
    async with _patched_control() as control:
        entered = asyncio.Event()
        async def hanging_create(**kwargs):
            entered.set()
            await asyncio.sleep(10)
        with patch.object(control._manager, "create", side_effect=hanging_create):
            pending = asyncio.create_task(control.spawn("explore", "x"))
            await entered.wait()
            assert control._registry.count == 1
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert control._registry.count == 0
        assert control._claimed_sids == set()


@pytest.mark.asyncio
async def test_resume_cancelled_after_slot_reserved_releases_reservation() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)
        await control.close(spawned.subagent_id)
        assert control._registry.count == 0
        entered = asyncio.Event()
        async def hanging_restore(**kwargs):
            entered.set()
            await asyncio.sleep(10)
        with patch(
            "openjiuwen.harness.subagent_runtime.control.CheckpointerFactory.get_checkpointer",
        ) as get_checkpointer, patch.object(control._manager, "restore", side_effect=hanging_restore):
            checkpointer = AsyncMock()
            checkpointer.session_exists = AsyncMock(return_value=True)
            get_checkpointer.return_value = checkpointer
            pending = asyncio.create_task(control.resume(spawned.subagent_id))
            await entered.wait()
            assert control._registry.count == 1
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert control._registry.count == 0
        assert control._claimed_sids == set()
        assert spawned.subagent_id in control._closed_records


@pytest.mark.asyncio
async def test_cancel_all_during_create_discards_new_instance() -> None:
    async with _patched_control() as control:
        original_create = control._manager.create
        entered = asyncio.Event()
        gate = asyncio.Event()
        async def gated_create(**kwargs):
            entered.set()
            await gate.wait()
            return await original_create(**kwargs)
        with patch.object(control._manager, "create", side_effect=gated_create):
            pending = asyncio.create_task(control.spawn("explore", "x"))
            await entered.wait()
            await control.cancel_all(reason="parent_ended")
            gate.set()
            with pytest.raises(Exception, match="subagent spawn cancelled"):
                await pending
        assert control._manager.list_ids() == []
        assert control._registry.count == 0


@pytest.mark.asyncio
async def test_waiting_spawn_takes_slot_when_turn_is_released() -> None:
    config = SubagentRuntimeConfig(max_subagents=1, enable_lru_eviction=True)
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.1))
    async with _patched_control(parent=parent, config=config) as control:
        await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await control.spawn("explore", "queued")
        assert loop.time() - started < 0.5


@pytest.mark.asyncio
async def test_list_live_matches_spawned_metadata() -> None:
    async with _patched_control() as control:
        spawned = await control.spawn("explore", "hello", display_name="Explorer", role="researcher")

        live = control.list_live()
        assert len(live) == 1
        assert live[0].subagent_id == spawned.subagent_id
        assert live[0].display_name == "Explorer"
        assert live[0].role == "researcher"


@pytest.mark.asyncio
async def test_wait_timeout_ms_is_clamped() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.2))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "slow")

        with patch("openjiuwen.harness.subagent_runtime.control.WAIT_TIMEOUT_MS_MIN", 50):
            short_wait = await control.wait([spawned.subagent_id], timeout_ms=1)
        assert short_wait.timed_out is True
        assert short_wait.statuses[spawned.subagent_id].kind is SubagentStatusKind.RUNNING

        with patch("openjiuwen.harness.subagent_runtime.control.WAIT_TIMEOUT_MS_MAX", 100):
            missing = await control.wait(["missing"], timeout_ms=999_999)
        assert missing.statuses["missing"].kind is SubagentStatusKind.NOT_FOUND
        assert missing.timed_out is False


# ---------------------------------------------------------------------------
# Flow tests: Control multi-step lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flow_spawn_wait_single() -> None:
    """spawn → wait：秒回只有 id/status，wait 才拿到 output。"""
    parent = ControlParentAgent(mock_agent=MockAgent(output="analysis done"))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "analyze this")

        assert spawned.status.kind is SubagentStatusKind.PENDING_INIT
        assert spawned.subagent_id
        assert spawned.task_id
        assert control._registry.count == 1

        await _wait_for_turn(parent.mock_agent)
        waited = await control.wait([spawned.subagent_id], timeout_ms=500)

        assert waited.timed_out is False
        assert waited.statuses[spawned.subagent_id].kind is SubagentStatusKind.COMPLETED
        assert waited.results[spawned.subagent_id] == "analysis done"
        instance = control._manager.get(spawned.subagent_id)
        assert instance._agent.stream_calls == 1


@pytest.mark.asyncio
async def test_flow_spawn_wait_close_release() -> None:
    """spawn → wait → close → release → 再次 spawn 成功（名额复用）。"""
    config = SubagentRuntimeConfig(max_subagents=1)
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent, config=config) as control:
        first = await control.spawn("explore", "first")
        await _wait_for_turn(parent.mock_agent)
        first_wait = await control.wait([first.subagent_id], timeout_ms=500)
        assert first_wait.timed_out is False
        assert first_wait.statuses[first.subagent_id].kind is SubagentStatusKind.COMPLETED

        previous = await control.close(first.subagent_id, reason="manual")
        assert previous.kind is SubagentStatusKind.COMPLETED
        assert control._registry.count == 0
        assert control._manager.list_ids() == []
        assert control.get_status(first.subagent_id).kind is SubagentStatusKind.NOT_FOUND

        second = await control.spawn("explore", "second")
        await _wait_for_turn(parent.mock_agent)
        second_wait = await control.wait([second.subagent_id], timeout_ms=500)

        assert second.subagent_id != first.subagent_id
        assert control._registry.count == 1
        assert control._manager.find(first.subagent_id) is None
        assert control._manager.find(second.subagent_id) is not None
        assert second_wait.timed_out is False
        assert second_wait.statuses[second.subagent_id].kind is SubagentStatusKind.COMPLETED
        assert second_wait.results[second.subagent_id] == "done"


@pytest.mark.asyncio
async def test_flow_spawn_failure_then_success() -> None:
    """create 失败 rollback 后，同 session 可再次 spawn 成功。"""
    parent = ControlParentAgent()
    parent.create_error = build_error(
        StatusCode.DEEPAGENT_CREATE_SUBAGENT_NOT_FOUND,
        error_msg="missing",
    )
    control = _control(parent=parent, config=SubagentRuntimeConfig(max_subagents=1))
    with _patch_create_session():
        with pytest.raises(AgentError):
            await control.spawn("explore", "will fail")
    assert control._registry.count == 0

    parent.create_error = None
    parent.mock_agent = MockAgent(output="recovered")
    async with _patched_control(parent=parent, config=SubagentRuntimeConfig(max_subagents=1)) as control:
        succeeded = await control.spawn("explore", "retry")
        await _wait_for_turn(parent.mock_agent)
        waited = await control.wait([succeeded.subagent_id], timeout_ms=500)

        assert waited.timed_out is False
        assert waited.results[succeeded.subagent_id] == "recovered"
        assert control._registry.count == 1


@pytest.mark.asyncio
async def test_capacity_and_describe_live() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    config = SubagentRuntimeConfig(max_subagents=3)
    async with _patched_control(parent=parent, config=config) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)

        assert control.capacity() == {"used": 1, "max": 3}
        rows = control.describe_live()
        assert len(rows) == 1
        assert rows[0]["subagent_id"] == spawned.subagent_id
        assert rows[0]["status"] == "idle"
        assert rows[0]["turn_outcome"] == "completed"
        assert rows[0]["can_send_input"] is True
        assert rows[0]["needs_resume"] is False
        assert rows[0]["revision"] >= 1
        assert rows[0]["task_description"] == "hello"
        assert "result" not in rows[0]


@pytest.mark.asyncio
async def test_cancel_all_closes_running_subagents() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.2))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "running")
        await asyncio.sleep(0.05)
        assert control.get_status(spawned.subagent_id).kind is SubagentStatusKind.RUNNING

        closed = await control.cancel_all(reason="parent_ended")

        assert spawned.subagent_id in closed
        assert control._registry.count == 0
        assert control._manager.list_ids() == []


@pytest.mark.asyncio
async def test_duplicate_sticky_spawn_rejected() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        first = await control.spawn("verification_agent", "first")
        await _wait_for_turn(parent.mock_agent)

        with pytest.raises(Exception, match="subagent already live"):
            await control.spawn("verification_agent", "second")

        assert control._manager.find(first.subagent_id) is not None


@pytest.mark.asyncio
async def test_browser_spawn_uses_fresh_subagent_session() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        first = await control.spawn("browser_agent", "first")
        second = await control.spawn("browser_agent", "second")

        assert first.subagent_id != second.subagent_id
        assert control._manager.find(first.subagent_id) is not None
        assert control._manager.find(second.subagent_id) is not None


@pytest.mark.asyncio
async def test_cancel_all_releases_slots_when_one_remove_fails() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.05))
    async with _patched_control(
        parent=parent,
        config=SubagentRuntimeConfig(max_subagents=2),
    ) as control:
        first = await control.spawn("explore", "one")
        second = await control.spawn("explore", "two")
        await asyncio.sleep(0.02)

        original_remove = control._manager.remove
        calls = {"count": 0}

        async def remove_maybe_fail(sid: str, reason: str = "manual"):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("remove failed")
            return await original_remove(sid, reason=reason)

        with patch.object(control._manager, "remove", side_effect=remove_maybe_fail):
            closed = await control.cancel_all(reason="parent_ended")

        assert first.subagent_id in closed
        assert second.subagent_id in closed
        assert control._registry.count == 0
        # Registry slots are always released; a failed remove may leave a ghost instance.
        assert len(control._manager.list_ids()) <= 1


@pytest.mark.asyncio
async def test_describe_one_returns_external_payload() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)

        payload = control.describe_one(spawned.subagent_id)
        assert payload is not None
        assert payload["subagent_id"] == spawned.subagent_id
        assert payload["status"] == "idle"
        assert payload["turn_outcome"] == "completed"
        assert payload["can_send_input"] is True
        assert payload["task_description"] == "hello"
        assert payload["parent_session_id"] == "parent"


@pytest.mark.asyncio
async def test_describe_one_missing_returns_none() -> None:
    control = _control()
    assert control.describe_one("missing") is None


@pytest.mark.asyncio
async def test_worker_terminal_emits_without_wait() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.05))
    session = Session(session_id="parent")
    session.write_stream = AsyncMock()
    control = SubagentControl(parent, "parent", parent_session=session)

    with _patch_create_session():
        spawned = await control.spawn("explore", "background")
        await _wait_for_turn(parent.mock_agent)
        try:
            assert session.write_stream.await_count >= 1
            payloads = [
                call.args[0].payload["subagent_updated"]
                for call in session.write_stream.await_args_list
                if "subagent_updated" in call.args[0].payload
            ]
            terminal_payloads = [
                item for item in payloads if item.get("status") in ("idle", "closed")
            ]
            assert terminal_payloads
            assert terminal_payloads[-1]["subagent_id"] == spawned.subagent_id
        finally:
            for sid in list(control._manager.list_ids()):
                await control._manager.remove(sid, reason="test_cleanup")
                control._registry.release(sid)


@pytest.mark.asyncio
async def test_close_writes_closed_record_and_describe_one_returns_closed() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello", display_name="Explorer", role="researcher")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)

        await control.close(spawned.subagent_id, reason="manual")

        assert spawned.subagent_id in control._closed_records
        payload = control.describe_one(spawned.subagent_id)
        assert payload is not None
        assert payload["status"] == "closed"
        assert payload["closed_reason"] == "manual"
        assert payload["display_name"] == "Explorer"

        listed = control.describe_list()
        assert listed["summary"] == {"live_count": 0, "closed_count": 1}
        assert listed["subagents"] == []
        assert listed["subagents"] == listed["live_subagents"]
        assert listed["closed_subagents"][0]["subagent_id"] == spawned.subagent_id
        assert listed["closed_subagents"][0]["status"] == "closed"


@pytest.mark.asyncio
async def test_send_input_on_completed_instance() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(output="first", delay_s=0.05))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "first")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)

        parent.mock_agent.output = "second"
        instance = control._manager.get(spawned.subagent_id)
        assert instance.agent_status().kind is SubagentStatusKind.COMPLETED
        instance._agent.output = "second"

        task_id = await control.send_input(spawned.subagent_id, "continue")
        assert task_id
        assert instance.agent_status().kind is SubagentStatusKind.PENDING_INIT
        await _wait_for_turn(parent.mock_agent)
        waited = await control.wait([spawned.subagent_id], timeout_ms=500)
        assert waited.results[spawned.subagent_id] == "second"
        instance = control._manager.get(spawned.subagent_id)
        assert instance._agent.stream_calls == 2


@pytest.mark.asyncio
async def test_send_input_on_closed_instance_raises() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)
        await control.close(spawned.subagent_id)

        with pytest.raises(ExecutionError, match="subagent_resume first"):
            await control.send_input(spawned.subagent_id, "too late")


@pytest.mark.asyncio
async def test_send_input_interrupt_redirects_running_turn() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(output="wrong", delay_s=0.2))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "slow")
        await asyncio.sleep(0.02)

        parent.mock_agent.output = "redirected"
        parent.mock_agent.delay_s = 0.05
        instance = control._manager.get(spawned.subagent_id)
        instance._agent.output = "redirected"
        instance._agent.delay_s = 0.05
        await control.send_input(spawned.subagent_id, "change direction", interrupt=True)
        waited = await control.wait([spawned.subagent_id], timeout_ms=500)

        assert waited.timed_out is False
        assert waited.results[spawned.subagent_id] == "redirected"


@pytest.mark.asyncio
async def test_resume_live_instance_returns_not_restored() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)

        result = await control.resume(spawned.subagent_id)

        assert result.restored is False
        assert result.status.kind is SubagentStatusKind.COMPLETED
        assert "send_input" in (result.message or "")


@pytest.mark.asyncio
async def test_resume_does_not_normalize_turn_waiting_for_concurrency_slot() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(delay_s=0.3))
    config = SubagentRuntimeConfig(max_concurrent_running=1)
    async with _patched_control(parent=parent, config=config) as control:
        first = await control.spawn("explore", "finish first")
        await control.wait([first.subagent_id], timeout_ms=2000)
        first_instance = control._manager.get(first.subagent_id)
        while first_instance.has_active_turn():
            await asyncio.sleep(0)
        running = await control.spawn("explore", "occupy slot")
        await asyncio.sleep(0.02)
        await control.send_input(first.subagent_id, "wait for the running slot")
        instance = control._manager.get(first.subagent_id)

        async def wait_until_worker_claims_turn() -> None:
            while instance.current_task_id is None or not instance.has_active_turn():
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_until_worker_claims_turn(), timeout=1.0)
        assert instance.agent_status().kind is SubagentStatusKind.PENDING_INIT
        assert control._manager.find(running.subagent_id) is not None

        result = await control.resume(first.subagent_id)

        assert result.restored is False
        assert result.status.kind is SubagentStatusKind.PENDING_INIT


@pytest.mark.asyncio
async def test_resume_restores_closed_instance() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)
        await control.close(spawned.subagent_id)

        with patch(
            "openjiuwen.harness.subagent_runtime.control.CheckpointerFactory.get_checkpointer",
        ) as get_checkpointer:
            checkpointer = AsyncMock()
            checkpointer.session_exists = AsyncMock(return_value=True)
            get_checkpointer.return_value = checkpointer

            result = await control.resume(spawned.subagent_id)

        assert result.restored is True
        assert result.status.kind is SubagentStatusKind.COMPLETED
        assert control._manager.find(spawned.subagent_id) is not None
        assert spawned.subagent_id not in control._closed_records
        assert control._registry.find_metadata(spawned.subagent_id) is not None
        payload = control.describe_one(spawned.subagent_id)
        assert payload is not None
        assert payload["status"] == "idle"
        assert payload["can_send_input"] is True


@pytest.mark.asyncio
async def test_resume_replays_spawn_create_options() -> None:
    thinking_calls: list[str] = []

    def _hook(subagent, *, thinking: str, model=None) -> None:
        thinking_calls.append(thinking)

    register_subagent_thinking_hook(_hook)
    parent = ControlParentAgent(mock_agent=MockAgent())
    try:
        async with _patched_control(parent=parent) as control:
            spawned = await control.spawn(
                "explore",
                "hello",
                create_options=SubagentCreateOptions(thinking="off"),
            )
            await _wait_for_turn(parent.mock_agent)
            await control.wait([spawned.subagent_id], timeout_ms=500)
            await control.close(spawned.subagent_id)
            assert control._closed_records[spawned.subagent_id].create_options.thinking == "off"

            with patch(
                "openjiuwen.harness.subagent_runtime.control.CheckpointerFactory.get_checkpointer",
            ) as get_checkpointer:
                checkpointer = AsyncMock()
                checkpointer.session_exists = AsyncMock(return_value=True)
                get_checkpointer.return_value = checkpointer

                await control.resume(spawned.subagent_id)

            metadata = control._registry.find_metadata(spawned.subagent_id)
            assert metadata is not None
            assert metadata.create_options.thinking == "off"

            await control.close(spawned.subagent_id)
            assert control._closed_records[spawned.subagent_id].create_options.thinking == "off"
            with patch(
                "openjiuwen.harness.subagent_runtime.control.CheckpointerFactory.get_checkpointer",
            ) as get_checkpointer:
                checkpointer = AsyncMock()
                checkpointer.session_exists = AsyncMock(return_value=True)
                get_checkpointer.return_value = checkpointer

                await control.resume(spawned.subagent_id)
    finally:
        register_subagent_thinking_hook(None)

    assert thinking_calls == ["off", "off", "off"]


@pytest.mark.asyncio
async def test_resume_normalizes_quiescent_pending_init_on_live_instance() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)
        await control.close(spawned.subagent_id)

        with patch(
            "openjiuwen.harness.subagent_runtime.control.CheckpointerFactory.get_checkpointer",
        ) as get_checkpointer:
            checkpointer = AsyncMock()
            checkpointer.session_exists = AsyncMock(return_value=True)
            get_checkpointer.return_value = checkpointer

            restored = await control.resume(spawned.subagent_id)
            assert restored.restored is True
            assert restored.status.kind is SubagentStatusKind.COMPLETED

            instance = control._manager.get(spawned.subagent_id)
            await instance.status.set(SubagentStatus.pending_init())

            result = await control.resume(spawned.subagent_id)
            assert result.restored is False
            assert result.status.kind is SubagentStatusKind.COMPLETED

        payload = control.describe_one(spawned.subagent_id)
        assert payload is not None
        assert payload["status"] == "idle"
        assert payload["can_send_input"] is True


@pytest.mark.asyncio
async def test_resume_missing_closed_record_raises_not_found() -> None:
    async with _patched_control() as control:
        with pytest.raises(AgentError):
            await control.resume("missing-id")



@pytest.mark.asyncio
async def test_append_turn_without_wait() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(output="done", delay_s=0.05))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "background")
        await _wait_for_turn(parent.mock_agent)

        turns = control._turns.get(spawned.subagent_id) or []
        assert len(turns) == 1
        assert turns[0].prompt == "background"
        assert turns[0].answer == "done"
        assert turns[0].closed_reason == "completed"


@pytest.mark.asyncio
async def test_send_input_records_distinct_turns() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(output="first", delay_s=0.05))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "first")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)

        parent.mock_agent.output = "second"
        instance = control._manager.get(spawned.subagent_id)
        instance._agent.output = "second"
        await control.send_input(spawned.subagent_id, "second prompt")
        await _wait_for_turn(parent.mock_agent)

        turns = control._turns[spawned.subagent_id]
        assert len(turns) == 2
        assert turns[0].prompt == "first"
        assert turns[1].prompt == "second prompt"


@pytest.mark.asyncio
async def test_close_flushes_record_to_parent_session() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    session = Session(session_id="parent")
    async with _patched_control(parent=parent) as control:
        control.set_parent_session(session)
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)
        await control.close(spawned.subagent_id, reason="manual")

        bucket = read_subagent_bucket(session)
        assert spawned.subagent_id in bucket["records"]
        assert bucket["records"][spawned.subagent_id]["closed_reason"] == "manual"
        assert spawned.subagent_id in bucket["turns"]


@pytest.mark.asyncio
async def test_list_shows_closed_subagent_after_adapter_release() -> None:
    """Simulate idle adapter eviction: list must still return the subagent."""
    parent = ControlParentAgent(mock_agent=MockAgent())
    session = Session(session_id="parent")
    session.commit = AsyncMock()
    control = get_subagent_control(parent, session)
    spawned = await control.spawn("explore", "hello")
    await _wait_for_turn(parent.mock_agent)
    await control.wait([spawned.subagent_id], timeout_ms=500)

    live_list = control.describe_list()
    assert live_list["summary"]["live_count"] == 1
    assert live_list["summary"]["closed_count"] == 0

    await release_subagent_control(parent, "parent", reason="adapter_cleanup")

    control_after = get_subagent_control(parent, session)
    listed = control_after.describe_list()
    assert listed["summary"]["live_count"] == 0
    assert listed["summary"]["closed_count"] == 1
    assert listed["closed_subagents"][0]["subagent_id"] == spawned.subagent_id
    assert listed["closed_subagents"][0]["status"] == "closed"
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_hydrate_restores_closed_records_and_turns() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    session = Session(session_id="parent")
    async with _patched_control(parent=parent) as control:
        control.set_parent_session(session)
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)
        await control.close(spawned.subagent_id, reason="manual")

    fresh = SubagentControl(parent, "parent", parent_session=session)
    fresh.hydrate()

    assert spawned.subagent_id in fresh._closed_records
    assert fresh._turns[spawned.subagent_id][0].prompt == "hello"


@pytest.mark.asyncio
async def test_snapshot_returns_subagents_and_turns() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)

        snapshot = control.snapshot()
        assert any(row["subagent_id"] == spawned.subagent_id for row in snapshot.subagents)
        assert len(snapshot.turns) == 1
        assert snapshot.turns[0].prompt == "hello"


@pytest.mark.asyncio
async def test_snapshot_pagination_cursor() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent(output="done", delay_s=0.02))
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "one")
        await _wait_for_turn(parent.mock_agent)
        instance = control._manager.get(spawned.subagent_id)
        instance._agent.output = "two"
        await control.send_input(spawned.subagent_id, "two")
        await _wait_for_turn(parent.mock_agent)
        instance._agent.output = "three"
        await control.send_input(spawned.subagent_id, "three")
        await _wait_for_turn(parent.mock_agent)

        first_page = control.snapshot(page_size=2)
        assert len(first_page.turns) == 2
        assert first_page.cursor is not None

        second_page = control.snapshot(cursor=first_page.cursor, page_size=2)
        assert len(second_page.turns) == 1
        assert second_page.cursor is None


@pytest.mark.asyncio
async def test_flush_without_parent_session_is_noop() -> None:
    control = _control()
    control.flush()


@pytest.mark.asyncio
async def test_hydrate_live_record_becomes_parent_ended() -> None:
    session = Session(session_id="parent")
    merge_subagent_bucket(
        session,
        {
            "records": {
                "sid-live": SubagentRecord(
                    subagent_id="sid-live",
                    subagent_type="explore",
                    display_name="Explorer",
                    role="r",
                    task_description="hello",
                    created_at_ms=1.0,
                    updated_at_ms=2.0,
                    parent_id="gp-1",
                    depth=2,
                    kind="fork",
                ).to_dict(),
            },
        },
    )
    control = SubagentControl(ControlParentAgent(), "parent", parent_session=session)
    control.hydrate()

    record = control._closed_records["sid-live"]
    assert record.closed_reason == "parent_ended"
    assert record.parent_id == "gp-1"
    assert record.depth == 2
    assert record.kind == "fork"
    payload = control.describe_one("sid-live")
    assert payload is not None
    assert payload["closed_reason"] == "parent_ended"


@pytest.mark.asyncio
async def test_merge_persisted_records_skips_unchanged_bucket_revision() -> None:
    session = Session(session_id="parent")
    initial = SubagentRecord(
        subagent_id="sid-closed",
        subagent_type="explore",
        display_name="Explorer",
        role="r",
        task_description="initial",
        created_at_ms=1.0,
        updated_at_ms=2.0,
        closed_at_ms=2.0,
        closed_reason="manual",
    )
    merge_subagent_bucket(
        session,
        {"records": {initial.subagent_id: initial.to_dict()}, "revision": 1},
    )
    control = SubagentControl(ControlParentAgent(), "parent", parent_session=session)
    control.hydrate()
    first_object = control._closed_records[initial.subagent_id]

    control.merge_persisted_records()

    assert control._closed_records[initial.subagent_id] is first_object

    updated = SubagentRecord(
        subagent_id=initial.subagent_id,
        subagent_type="explore",
        display_name="Explorer",
        role="r",
        task_description="updated",
        created_at_ms=1.0,
        updated_at_ms=3.0,
        closed_at_ms=3.0,
        closed_reason="manual",
    )
    merge_subagent_bucket(
        session,
        {"records": {updated.subagent_id: updated.to_dict()}, "revision": 2},
    )

    control.merge_persisted_records()

    assert control._closed_records[updated.subagent_id].task_description == "updated"
    assert control._closed_records[updated.subagent_id] is not first_object

    replacement_session = Session(session_id="parent")
    replacement = SubagentRecord(
        subagent_id="sid-replacement",
        subagent_type="explore",
        display_name="Replacement",
        role="r",
        task_description="same revision, new session object",
        created_at_ms=4.0,
        updated_at_ms=5.0,
        closed_at_ms=5.0,
        closed_reason="manual",
    )
    merge_subagent_bucket(
        replacement_session,
        {"records": {replacement.subagent_id: replacement.to_dict()}, "revision": 2},
    )

    control.set_parent_session(replacement_session)
    control.merge_persisted_records()

    assert replacement.subagent_id in control._closed_records


@pytest.mark.asyncio
async def test_resume_no_checkpointer_history_raises_not_found() -> None:
    parent = ControlParentAgent(mock_agent=MockAgent())
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)
        await control.wait([spawned.subagent_id], timeout_ms=500)
        await control.close(spawned.subagent_id)

        with patch(
            "openjiuwen.harness.subagent_runtime.control.CheckpointerFactory.get_checkpointer",
        ) as get_checkpointer:
            checkpointer = AsyncMock()
            checkpointer.session_exists = AsyncMock(return_value=False)
            get_checkpointer.return_value = checkpointer

            with pytest.raises(AgentError):
                await control.resume(spawned.subagent_id)


@pytest.mark.asyncio
async def test_wait_returns_output_file_and_writes_answer(tmp_path: Path) -> None:
    parent = ControlParentAgent(
        mock_agent=MockAgent(output="analysis done"),
        workspace_root=str(tmp_path),
    )
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "analyze this")
        await _wait_for_turn(parent.mock_agent)
        waited = await control.wait([spawned.subagent_id], timeout_ms=500)

        output_path = Path(waited.output_files[spawned.subagent_id])
        assert output_path.is_file()
        assert output_path.read_text(encoding="utf-8") == "analysis done"
        assert waited.results[spawned.subagent_id] == "analysis done"
        assert output_path.name == f"{spawned.task_id}.md"


@pytest.mark.asyncio
async def test_send_input_wait_writes_distinct_output_files(tmp_path: Path) -> None:
    parent = ControlParentAgent(
        mock_agent=MockAgent(output="first", delay_s=0.05),
        workspace_root=str(tmp_path),
    )
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "first")
        await _wait_for_turn(parent.mock_agent)
        first_wait = await control.wait([spawned.subagent_id], timeout_ms=500)
        first_path = Path(first_wait.output_files[spawned.subagent_id])

        parent.mock_agent.output = "second"
        instance = control._manager.get(spawned.subagent_id)
        instance._agent.output = "second"
        second_task_id = await control.send_input(spawned.subagent_id, "second prompt")
        await _wait_for_turn(parent.mock_agent)
        second_wait = await control.wait([spawned.subagent_id], timeout_ms=500)
        second_path = Path(second_wait.output_files[spawned.subagent_id])

        assert first_path != second_path
        assert first_path.read_text(encoding="utf-8") == "first"
        assert second_path.read_text(encoding="utf-8") == "second"
        assert second_path.name == f"{second_task_id}.md"


@pytest.mark.asyncio
async def test_wait_not_found_has_no_output_file(tmp_path: Path) -> None:
    parent = ControlParentAgent(
        mock_agent=MockAgent(output="done", delay_s=0.05),
        workspace_root=str(tmp_path),
    )
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "hello")
        await _wait_for_turn(parent.mock_agent)

        wait_result = await control.wait(["missing-id", spawned.subagent_id], timeout_ms=500)

        assert "missing-id" not in wait_result.output_files
        assert spawned.subagent_id in wait_result.output_files


@pytest.mark.asyncio
async def test_wait_write_failure_still_returns_results(tmp_path: Path) -> None:
    parent = ControlParentAgent(
        mock_agent=MockAgent(output="analysis done"),
        workspace_root=str(tmp_path),
    )
    async with _patched_control(parent=parent) as control:
        spawned = await control.spawn("explore", "analyze this")

        with patch(
            "openjiuwen.harness.subagent_runtime.control.write_turn_output",
            side_effect=OSError("disk full"),
        ):
            await _wait_for_turn(parent.mock_agent)
            waited = await control.wait([spawned.subagent_id], timeout_ms=500)

        assert waited.results[spawned.subagent_id] == "analysis done"
        assert spawned.subagent_id not in waited.output_files


@pytest.mark.asyncio
async def test_in_memory_turns_are_capped() -> None:
    from openjiuwen.harness.subagent_runtime.models import SubagentMetadata
    from openjiuwen.harness.subagent_runtime.persistence import MAX_TURNS_PER_INSTANCE

    async with _patched_control() as control:
        metadata = SubagentMetadata(
            subagent_id="sid-cap",
            subagent_type="explore",
            display_name="Explorer",
            role="researcher",
            parent_session_id="parent",
            created_at=0.0,
            last_used_at=0.0,
        )
        instance = SimpleNamespace(last_task_id="", last_output="answer")
        for index in range(MAX_TURNS_PER_INSTANCE + 7):
            instance.last_task_id = f"task-{index}"
            control._append_turn(
                "sid-cap",
                metadata,
                instance,
                SubagentStatus.completed("answer"),
            )
        assert len(control._turns["sid-cap"]) == MAX_TURNS_PER_INSTANCE
        assert control._turns["sid-cap"][0].task_id == "task-7"


@pytest.mark.asyncio
async def test_trim_closed_records_drops_in_memory_turns() -> None:
    from openjiuwen.harness.subagent_runtime.models import SubagentRecord, SubagentTurn

    config = SubagentRuntimeConfig(max_subagents=1)
    async with _patched_control(config=config) as control:
        for index in range(3):
            sid = f"closed-{index}"
            control._closed_records[sid] = SubagentRecord(
                subagent_id=sid,
                subagent_type="explore",
                display_name="Explorer",
                role="researcher",
                task_description="t",
                created_at_ms=float(index),
                updated_at_ms=float(index),
                closed_at_ms=float(index),
                closed_reason="manual",
            )
            control._turns[sid] = control._turns_bucket(sid)
            control._turns[sid].append(
                SubagentTurn(
                    subagent_id=sid,
                    task_id=f"task-{index}",
                    seq=1,
                    prompt="p",
                    answer="a",
                    closed_reason="completed",
                    created_at_ms=float(index),
                )
            )
        control._trim_closed_records()
        assert "closed-0" not in control._closed_records
        assert "closed-0" not in control._turns
        assert "closed-1" in control._closed_records
        assert "closed-2" in control._closed_records

