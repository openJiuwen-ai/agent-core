# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.messager import InProcessMessager, MessagerTransportConfig, PyZmqMessager
from openjiuwen.agent_teams.organization import (
    NegotiationRequest,
    OrganizationRuntimeManager,
    OrgTaskCreator,
    OrgUnclaimedTaskPolicy,
    TeamOrganizationManager,
    TransportAPI,
    set_process_org_messager_resolver,
)
from openjiuwen.agent_teams.organization.pool import get_process_org_manager
from openjiuwen.agent_teams.organization.runtime import _TeamNotificationState
from openjiuwen.agent_teams.runtime.pool import RuntimeState
from openjiuwen.agent_teams.schema.events import EventMessage
from openjiuwen.agent_teams.tools.database import DatabaseConfig, TeamDatabase
from openjiuwen.agent_teams.tools.models import _get_task_model, _sanitize_session_id_for_table


@pytest.mark.asyncio
async def test_review_workers_use_their_own_session_for_idle_checks():
    entries = {}
    host = SimpleNamespace(pool=SimpleNamespace(get=AsyncMock(side_effect=entries.get)), interact=AsyncMock())
    runtime = OrganizationRuntimeManager(host)
    caller = get_session_id()
    probes = set()

    async def settled(owner):
        probes.add((owner, _get_task_model().__tablename__))
        return True

    for sid in ("first", "second"):
        team = f"owner-{sid}"
        agent = SimpleNamespace(_state=SimpleNamespace(member_registry=Mock()),
                                is_task_board_settled=lambda owner=team: settled(owner))
        entries[team] = SimpleNamespace(current_session_id=sid, state=RuntimeState.RUNNING, agent=agent)
        runtime._team_organizations[sid, team] = "org"
        runtime._distributed_org_teams[sid, "org", team] = _TeamNotificationState(set())
        runtime._schedule_parent_review_turn(
            team_id=team, session_id=sid, child_task_id="child", parent_task_id="root", organization_id="org",
        )
    await asyncio.wait_for(asyncio.gather(*runtime._leader_turn_workers.values()), timeout=5)
    assert probes == {
        (f"owner-{sid}", f"team_task_{_sanitize_session_id_for_table(sid)}") for sid in ("first", "second")
    }
    assert host.interact.await_count == 2
    assert get_session_id() == caller


@pytest.mark.asyncio
async def test_reconcile_isolates_bad_notices_and_retries_failed_delivery(monkeypatch):
    entry = SimpleNamespace(current_session_id="s")
    runtime = OrganizationRuntimeManager(SimpleNamespace(pool=SimpleNamespace(get=AsyncMock(return_value=entry))))
    runtime._ensure_leader_turn_worker = Mock()
    db = TeamDatabase(DatabaseConfig(connection_string=":memory:"))
    manager = TeamOrganizationManager(db=db, organization_id="org", session_id="s")
    try:
        await manager.initialize()
        for team in ("a", "b"):
            await manager.register_leader(team_id=team, leader_id=team)
            runtime._team_organizations["s", team] = "org"
            runtime._distributed_org_teams["s", "org", team] = _TeamNotificationState(set())
        for sender, target in (("b", "a"), ("a", "b")):
            sent = await manager.message_service.send_leader_message(
                from_team_id=sender, from_leader_id=sender, to_team_id=target, content="test",
                metadata={"kind": "root_completed"} if target == "a" else {},
            )
            assert sent.ok

        deliver = runtime._schedule_leader_message_turn
        with monkeypatch.context() as patch:
            def fail_first(**kwargs):
                if kwargs["team_id"] == "a":
                    raise RuntimeError("temporary failure")
                deliver(**kwargs)

            patch.setattr(runtime, "_schedule_leader_message_turn", fail_first)
            await runtime._reconcile_org_notifications(manager, "s")
            assert len(runtime._leader_turn_queues["s", "b"]) == 1

        await runtime._reconcile_org_notifications(manager, "s")
        assert runtime._leader_turn_queues["s", "a"][0]["query"].startswith("Leader message ")
        assert len(runtime._leader_turn_queues["s", "b"]) == 1
    finally:
        await runtime.close()
        await db.close()


async def _wait_for(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_shared_topic_and_missed_notifications(unused_tcp_port_factory):
    pytest.importorskip("zmq")
    publish_addr, subscribe_addr = (f"tcp://127.0.0.1:{unused_tcp_port_factory()}" for _ in range(2))

    def transport(node_id, *, bind=False):
        return PyZmqMessager(MessagerTransportConfig(
            node_id=node_id, pubsub_publish_addr=publish_addr, pubsub_subscribe_addr=subscribe_addr,
            metadata={"pubsub_bind": bind},
        ))

    broker, sender, receiver = transport("a", bind=True), transport("b"), transport("c")
    team_bus = InProcessMessager(config=MessagerTransportConfig(node_id="team-bus"))
    db = TeamDatabase(DatabaseConfig(connection_string=":memory:"))
    session_id, organization_id = "session", "org"
    entry = SimpleNamespace(current_session_id=session_id)
    runtime = OrganizationRuntimeManager(SimpleNamespace(pool=SimpleNamespace(get=AsyncMock(return_value=entry))))
    runtime._ensure_leader_turn_worker = Mock()
    set_process_org_messager_resolver(lambda sid: receiver if sid == session_id else None)

    def prompts(team_id):
        return [item["query"] for item in runtime._leader_turn_queues.get((session_id, team_id), ())]

    try:
        await broker.start()
        publisher = TeamOrganizationManager(
            db=db, organization_id=organization_id, session_id=session_id, messager=sender,
        )
        await publisher.initialize(unclaimed_task_policy=OrgUnclaimedTaskPolicy(scan_interval_seconds=1))
        for team_id in ("source", "research", "review"):
            await publisher.register_leader(team_id=team_id, leader_id=team_id)
        manager = get_process_org_manager(
            db=db, organization_id=organization_id, session_id=session_id, messager=team_bus,
        )
        assert manager.messager is manager.task_pool.messager is manager.message_service.messager is receiver
        api = TransportAPI(
            organization_id=organization_id, session_id=session_id, from_team_id="source", messager=sender,
        )
        assert (await api.negotiate(NegotiationRequest("source", "review"))).transport_type == "pyzmq"

        for team_id in ("research", "review"):
            runtime._team_organizations[(session_id, team_id)] = organization_id
            backend = SimpleNamespace(team_name=team_id, messager=team_bus)
            await runtime._subscribe_team_events(backend, manager, session_id, capabilities={"research"})

        ready = asyncio.Event()

        async def mark_ready(_):
            ready.set()

        await receiver.subscribe("ready", mark_ready)
        async with asyncio.timeout(5):
            while not ready.is_set():
                await sender.publish("ready", EventMessage(event_type="ready", payload={}))
                await asyncio.sleep(0.02)
        await receiver.unsubscribe("ready")

        creator = OrgTaskCreator(organization_id=organization_id, creator_id="source", team_id="source")

        async def create(owner, task_id, delegated_to=None):
            result = await owner.task_pool.create_task(
                title=task_id, description="Read the report", required_capabilities=["research"],
                created_by=creator, task_id=task_id, delegated_to_team_id=delegated_to,
            )
            assert result.ok

        await create(publisher, "first-task")
        await _wait_for(
            lambda: all(any("first-task" in prompt for prompt in prompts(team)) for team in ("research", "review"))
        )
        await runtime.release_team(team_id="research", session_id=session_id)
        await create(publisher, "second-task")
        await _wait_for(lambda: any("second-task" in prompt for prompt in prompts("review")))
        assert not prompts("research")

        sent = await publisher.message_service.send_leader_message(
            from_team_id="source", from_leader_id="source", to_team_id="review", content="live body",
        )
        assert sent.ok
        await _wait_for(lambda: any(sent.data["message_id"] in prompt for prompt in prompts("review")))

        await runtime._ensure_unclaimed_service(manager, session_id)
        await broker.stop()
        offline = TeamOrganizationManager(db=db, organization_id=organization_id, session_id=session_id)
        await create(offline, "missed-open")
        await create(offline, "missed-delegated", delegated_to="review")
        missed = await offline.message_service.send_leader_message(
            from_team_id="source", from_leader_id="source", to_team_id="review", content="persisted only",
        )
        assert missed.ok
        notices = []
        for kind in ("summary_provision_failed", "summary_submission_blocked"):
            notice = await offline.message_service.send_leader_message(
                from_team_id="__organization__", from_leader_id="__organization__", to_team_id="review",
                content=kind, metadata={"kind": kind, "task_id": "summary"},
            )
            assert notice.ok
            notices.append(notice.data["message_id"])
        expected = ("missed-open", "missed-delegated", missed.data["message_id"], *notices)
        await _wait_for(lambda: all(any(item in prompt for prompt in prompts("review")) for item in expected))
        scanner = runtime._unclaimed_services[session_id, organization_id]
        await scanner.stop()
        await scanner.scan_once()
        await runtime._reconcile_org_notifications(manager, session_id)
        assert all(sum(item in prompt for prompt in prompts("review")) == 1 for item in expected)
        unread = await manager.message_service.list_leader_messages(team_id="review", unread_only=True)
        assert set(notices) <= {message["message_id"] for message in unread}
        assert any(f"Summary submission blocker notice {notices[1]}" in prompt for prompt in prompts("review"))
    finally:
        await runtime.close()
        set_process_org_messager_resolver(None)
        await asyncio.gather(receiver.stop(), sender.stop(), broker.stop())
        await db.close()
