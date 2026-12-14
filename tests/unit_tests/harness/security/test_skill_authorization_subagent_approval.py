# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Delegated subagent approval routing: resolve, timeout, cancel and capacity."""

from __future__ import annotations

import asyncio

import pytest

from openjiuwen.harness.security.skill_authorization.subagent_approval_registry import (
    SubagentApprovalCancelled,
    SubagentApprovalCapacityError,
    SubagentApprovalDispatchTimeout,
    SubagentApprovalKind,
    SubagentApprovalQueueTimeout,
    SubagentApprovalRegistry,
    SubagentApprovalTimeout,
    get_subagent_approval_registry,
)


def _kind() -> SubagentApprovalKind:
    return SubagentApprovalKind.SKILL_LOAD


async def _make_registry_request(
    registry: SubagentApprovalRegistry,
    *,
    scope: str = "main",
    session: str = "session-1",
    timeout: float = 5.0,
    expiry_sender=None,
):
    started = asyncio.Event()

    async def sender(_request) -> None:
        started.set()

    task = asyncio.create_task(
        registry.request(
            kind=_kind(),
            session_id=session,
            agent_scope_id=scope,
            tool_call_id="call-1",
            payload={"k": "v"},
            sender=sender,
            expiry_sender=expiry_sender,
            timeout=timeout,
        ),
    )
    await asyncio.wait_for(started.wait(), timeout=1.0)
    return task


@pytest.mark.asyncio
async def test_request_waits_for_resolve() -> None:
    registry = SubagentApprovalRegistry()
    task = await _make_registry_request(registry)

    assert registry.pending_count == 1
    pending = registry.pending_requests()
    assert len(pending) == 1
    assert pending[0].payload == {"k": "v"}
    assert pending[0].approval_id.startswith("subagent_skill_load_")

    assert registry.resolve(
        session_id="session-1",
        approval_id=pending[0].approval_id,
        kind=_kind(),
        answer={"approved": True},
    )
    assert await asyncio.wait_for(task, timeout=1.0) == {"approved": True}
    assert registry.pending_count == 0


@pytest.mark.asyncio
async def test_resolve_rejects_wrong_session_or_kind() -> None:
    registry = SubagentApprovalRegistry()
    task = await _make_registry_request(registry)
    approval_id = registry.pending_requests()[0].approval_id

    assert not registry.resolve(
        session_id="other-session",
        approval_id=approval_id,
        kind=_kind(),
        answer=True,
    )
    assert not registry.resolve(
        session_id="session-1",
        approval_id=approval_id,
        kind=SubagentApprovalKind.TOOL_PERMISSION,
        answer=True,
    )
    assert registry.resolve(
        session_id="session-1",
        approval_id=approval_id,
        kind=_kind(),
        answer=True,
    )
    assert await asyncio.wait_for(task, timeout=1.0) is True


@pytest.mark.asyncio
async def test_response_timeout_notifies_expiry_sender() -> None:
    registry = SubagentApprovalRegistry()
    reasons: list[str] = []

    async def expiry_sender(_request, reason: str) -> None:
        reasons.append(reason)

    with pytest.raises(SubagentApprovalTimeout):
        await registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-1",
            payload={},
            sender=_noop_sender,
            expiry_sender=expiry_sender,
            timeout=0.01,
        )

    assert reasons == ["timeout"]
    assert registry.pending_count == 0


async def _noop_sender(_request) -> None:
    return None


@pytest.mark.asyncio
async def test_cancel_scope_raises_cancelled_and_notifies_expiry() -> None:
    registry = SubagentApprovalRegistry()
    reasons: list[str] = []

    async def expiry_sender(_request, reason: str) -> None:
        reasons.append(reason)

    task = await _make_registry_request(registry, expiry_sender=expiry_sender)
    assert registry.cancel_scope("session-1", "main") == 1

    with pytest.raises(SubagentApprovalCancelled):
        await asyncio.wait_for(task, timeout=1.0)
    assert reasons == ["cancelled"]


@pytest.mark.asyncio
async def test_capacity_per_scope_and_per_session() -> None:
    registry = SubagentApprovalRegistry(
        max_pending_per_session=1,
        max_pending_per_scope=1,
    )
    task = await _make_registry_request(registry, scope="main")

    with pytest.raises(SubagentApprovalCapacityError, match="scope pending approval limit reached"):
        await registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-2",
            payload={},
            sender=_noop_sender,
            timeout=1.0,
        )
    with pytest.raises(SubagentApprovalCapacityError, match="limit reached"):
        await registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="other",
            tool_call_id="call-3",
            payload={},
            sender=_noop_sender,
            timeout=1.0,
        )

    registry.cancel_session("session-1")
    with pytest.raises(SubagentApprovalCancelled):
        await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_parallel_same_scope_requests_queue_instead_of_capacity_deny() -> None:
    """一个 batch 内的并行工具审批：同 scope 多张卡排队，不再直接 DENY。"""
    registry = SubagentApprovalRegistry(
        max_pending_per_session=4,
        max_pending_per_scope=4,
    )
    sent: list[str] = []
    first_sent = asyncio.Event()
    second_sent = asyncio.Event()

    async def sender(request) -> None:  # noqa: ANN001
        sent.append(request.approval_id)
        if len(sent) == 1:
            first_sent.set()
        else:
            second_sent.set()

    first = asyncio.create_task(
        registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-1",
            payload={},
            sender=sender,
            timeout=5.0,
        )
    )
    await asyncio.wait_for(first_sent.wait(), timeout=1.0)
    second = asyncio.create_task(
        registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-2",
            payload={},
            sender=sender,
            timeout=5.0,
        )
    )
    for _ in range(100):
        if registry.pending_count == 2:
            break
        await asyncio.sleep(0.01)
    assert registry.pending_count == 2
    # 第二张已登记但没发：发卡仍由 session 锁串行化，一次只展示一张。
    assert len(sent) == 1

    first_request = registry.pending_requests()[0]
    assert registry.resolve(
        session_id="session-1",
        approval_id=first_request.approval_id,
        kind=_kind(),
        answer="answer-1",
    )
    assert await asyncio.wait_for(first, timeout=1.0) == "answer-1"

    await asyncio.wait_for(second_sent.wait(), timeout=1.0)
    second_request = next(
        item for item in registry.pending_requests() if item.approval_id != first_request.approval_id
    )
    assert registry.resolve(
        session_id="session-1",
        approval_id=second_request.approval_id,
        kind=_kind(),
        answer="answer-2",
    )
    assert await asyncio.wait_for(second, timeout=1.0) == "answer-2"
    assert registry.pending_count == 0


@pytest.mark.asyncio
async def test_request_validates_required_fields() -> None:
    registry = SubagentApprovalRegistry()
    with pytest.raises(ValueError):
        await registry.request(
            kind=_kind(),
            session_id="",
            agent_scope_id="main",
            tool_call_id="call-1",
            payload={},
            sender=_noop_sender,
            timeout=1.0,
        )
    with pytest.raises(ValueError, match="timeout"):
        await registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-1",
            payload={},
            sender=_noop_sender,
            timeout=0,
        )


def test_constructor_rejects_invalid_capacity() -> None:
    with pytest.raises(ValueError):
        SubagentApprovalRegistry(max_pending_per_session=0)
    with pytest.raises(ValueError):
        SubagentApprovalRegistry(max_pending_per_scope=0)


def test_singleton_lifecycle() -> None:
    SubagentApprovalRegistry.reset_instance_for_tests()
    try:
        assert SubagentApprovalRegistry.peek_instance() is None
        instance = get_subagent_approval_registry()
        assert SubagentApprovalRegistry.peek_instance() is instance
        assert SubagentApprovalRegistry.get_instance() is instance
    finally:
        SubagentApprovalRegistry.reset_instance_for_tests()


@pytest.mark.asyncio
async def test_queued_same_scope_request_times_out_waiting_for_lock() -> None:
    """排队等 session 锁的时间受请求 timeout 约束，不能无限挂起。"""
    registry = SubagentApprovalRegistry(max_pending_per_session=4, max_pending_per_scope=4)
    first_sent = asyncio.Event()

    async def sender(_request) -> None:
        first_sent.set()

    first = asyncio.create_task(
        registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-1",
            payload={},
            sender=sender,
            timeout=5.0,
        )
    )
    await asyncio.wait_for(first_sent.wait(), timeout=1.0)

    with pytest.raises(SubagentApprovalQueueTimeout, match="queue wait timed out"):
        await registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-2",
            payload={},
            sender=sender,
            timeout=0.05,
        )

    registry.cancel_session("session-1")
    with pytest.raises(SubagentApprovalCancelled):
        await asyncio.wait_for(first, timeout=1.0)


@pytest.mark.asyncio
async def test_hanging_sender_times_out_instead_of_holding_lock() -> None:
    """队首 sender 卡住时按 dispatch 超时收口，不无限持有 session 锁。"""
    registry = SubagentApprovalRegistry(max_pending_per_session=4, max_pending_per_scope=4)
    release = asyncio.Event()

    async def hanging_sender(_request) -> None:
        await release.wait()

    with pytest.raises(SubagentApprovalDispatchTimeout, match="dispatch timed out"):
        await registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-1",
            payload={},
            sender=hanging_sender,
            timeout=0.05,
        )
    assert registry.pending_count == 0
    release.set()


@pytest.mark.asyncio
async def test_queued_same_scope_requests_cancel_together() -> None:
    """已登记但未发卡的排队请求必须能被 cancel_scope 正常取消。"""
    registry = SubagentApprovalRegistry(max_pending_per_session=4, max_pending_per_scope=4)

    async def sender(_request) -> None:
        return None

    tasks = [
        asyncio.create_task(
            registry.request(
                kind=_kind(),
                session_id="session-1",
                agent_scope_id="main",
                tool_call_id=f"call-{index}",
                payload={},
                sender=sender,
                timeout=5.0,
            )
        )
        for index in range(2)
    ]
    for _ in range(100):
        if registry.pending_count == 2:
            break
        await asyncio.sleep(0.01)
    assert registry.pending_count == 2

    assert registry.cancel_scope("session-1", "main") == 2
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(item, SubagentApprovalCancelled) for item in results)
    assert registry.pending_count == 0


@pytest.mark.asyncio
async def test_default_per_scope_limit_rejects_ninth_queued_request() -> None:
    """默认 per-scope=8：第 9 张同 scope 审批仍按容量拒绝。"""
    registry = SubagentApprovalRegistry()

    async def sender(_request) -> None:
        return None

    tasks = [
        asyncio.create_task(
            registry.request(
                kind=_kind(),
                session_id="session-1",
                agent_scope_id="main",
                tool_call_id=f"call-{index}",
                payload={},
                sender=sender,
                timeout=5.0,
            )
        )
        for index in range(8)
    ]
    for _ in range(100):
        if registry.pending_count == 8:
            break
        await asyncio.sleep(0.01)
    assert registry.pending_count == 8

    with pytest.raises(SubagentApprovalCapacityError, match="scope pending approval limit reached"):
        await registry.request(
            kind=_kind(),
            session_id="session-1",
            agent_scope_id="main",
            tool_call_id="call-9",
            payload={},
            sender=sender,
            timeout=5.0,
        )

    registry.cancel_session("session-1")
    await asyncio.gather(*tasks, return_exceptions=True)
