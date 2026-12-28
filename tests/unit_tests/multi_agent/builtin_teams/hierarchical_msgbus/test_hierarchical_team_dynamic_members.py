# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Unit tests for HierarchicalTeam dynamic sub-agent membership (PR #3119).

Covers the provider-wrapper behaviour added to ``HierarchicalTeam.add_agent``:
every supervisor instance created through the real ``Runner.resource_mgr``
path rebuilds its sub-agent ability surface from the runtime's *current*
member list, so ``add_agent`` / ``remove_agent`` take effect on the next
instantiation (the next invoke), not on an already-running instance.

Isolation strategy: ``Runner.resource_mgr`` is a process-global singleton, so
the spike's tests collided when run jointly with ``test_hierarchical_msgbus.py``
(``resource already exist``).  Here each test uses uuid-unique team/agent ids
and patches ``Runner.resource_mgr`` with a fake that reproduces the real
``AgentMgr`` semantics -- ``add_agent`` stores the provider (a duplicate id
returns an ``Error``), ``remove_agent`` drops it, and ``get_agent`` goes
through ``_get_resource`` which *invokes the provider* and returns a fresh
instance every call.  Teardown removes every registered agent so the global
state is left clean for joint runs.
"""
from __future__ import annotations

import inspect
import uuid
from typing import Callable
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.multi_agent.schema.team_card import TeamCard
from openjiuwen.core.multi_agent.team_runtime.communicable_agent import CommunicableAgent
from openjiuwen.core.multi_agent.teams.hierarchical_msgbus import (
    HierarchicalTeam,
    HierarchicalTeamConfig,
    SupervisorAgent,
)
from openjiuwen.core.multi_agent.teams.hierarchical_msgbus.hierarchical_team import (
    _DYNAMIC_WRAPPED_FLAG,
)
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.resources_manager.base import Error, Ok
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

# ---------------------------------------------------------------------------
# Fake resource manager (real AgentMgr semantics, isolated global state)
# ---------------------------------------------------------------------------

class _FakeAgentMgr:
    """Minimal stand-in for ``Runner.resource_mgr``'s agent facade.

    Mirrors the real ``AgentMgr``/``AbstractManager`` contract used by
    ``TeamRuntime.register_agent`` and ``Runner.run_agent``:
    - ``add_agent(card, provider)`` stores the provider; a duplicate id returns
      an ``Error`` (matching the runtime treating ``is_err()`` as "already
      exists, reuse").
    - ``remove_agent(agent_id)`` drops the provider.
    - ``get_agent(agent_id)`` resolves through ``_get_resource`` and *calls the
      provider*, returning a fresh instance on every call (no caching) -- the
      exact property the provider wrapper relies on.
    """

    def __init__(self) -> None:
        self._providers: dict[str, Callable] = {}

    def add_agent(self, card: AgentCard, provider: Callable, **_kwargs):
        agent_id = card.id
        if agent_id in self._providers:
            return Error(f"add resource failed, {agent_id} is already exist")
        self._providers[agent_id] = provider
        return Ok(card)

    def remove_agent(self, agent_id: str, **_kwargs):
        return Ok(self._providers.pop(agent_id, None))

    async def _get_resource(self, resource_id: str):
        provider = self._providers.get(resource_id)
        if not provider:
            return None
        if inspect.iscoroutinefunction(provider):
            return await provider()
        return provider()

    async def get_agent(self, agent_id: str = None, **_kwargs):
        return await self._get_resource(agent_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _sv_card(sid: str) -> AgentCard:
    return AgentCard(id=sid, name=sid, description="supervisor agent")


def _sub_card(aid: str) -> AgentCard:
    return AgentCard(id=aid, name=aid, description=f"sub-agent {aid}")


def _team_card(tid: str) -> TeamCard:
    return TeamCard(id=tid, name=tid, description="hierarchical team")


def _mock_llm_configs():
    mc = MagicMock()
    mc.client_provider = "openai"
    mc.api_key = "test-key"
    mc.api_base = "https://api.example.com"
    mr = MagicMock()
    mr.model_name = "gpt-4"
    return mc, mr


def _worker_provider(aid: str):
    """A real CommunicableAgent provider for a sub-agent (production-shaped)."""
    card = _sub_card(aid)

    def _provider() -> CommunicableAgent:
        class _Worker(CommunicableAgent):
            def __init__(self):
                super().__init__(card=card)

            async def invoke(self, inputs=None, **kwargs):
                return {"worker": aid}

        return _Worker()

    return _provider


def _agent_ability_names(agent) -> set[str]:
    """Return the AgentCard ability names (sub-agent surface) of an instance."""
    mgr = getattr(agent, "_ability_manager", None)
    assert mgr is not None, "instance must expose an ability manager"
    return {
        ability.name
        for ability in mgr.list()
        if isinstance(ability, AgentCard)
    }


@pytest.fixture
def fake_resource_mgr():
    """Patch Runner.resource_mgr with an isolated fake for the whole test."""
    fake = _FakeAgentMgr()
    with patch.object(Runner, "resource_mgr", fake):
        yield fake


@pytest.fixture
def team_factory(fake_resource_mgr):
    """Build uuid-isolated teams and guarantee Runner cleanup on teardown."""
    created: list[HierarchicalTeam] = []

    def _factory(initial_sub_ids: list[str]) -> tuple[HierarchicalTeam, str, str]:
        tid = _uid("dyn_team")
        sid = _uid("dyn_sup")
        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=_sv_card(sid)),
        )

        if initial_sub_ids:
            # SupervisorAgent.create captures the initial sub-agent cards in its
            # provider closure; the wrapper must rebuild from runtime state.
            mc, mr = _mock_llm_configs()
            initial_cards = [_sub_card(aid) for aid in initial_sub_ids]
            ret_card, sup_provider = SupervisorAgent.create(
                agents=initial_cards,
                model_client_config=mc,
                model_request_config=mr,
                agent_card=_sv_card(sid),
                system_prompt="You are a supervisor.",
            )
            team.add_agent(ret_card, sup_provider)
        else:
            # SupervisorAgent.create rejects an empty agents list (public
            # contract), so use a plain closure provider that captures nothing;
            # every sub-agent is added dynamically afterwards.
            def empty_provider() -> SupervisorAgent:
                return SupervisorAgent(card=_sv_card(sid))

            team.add_agent(_sv_card(sid), empty_provider)
        for aid in initial_sub_ids:
            team.add_agent(_sub_card(aid), _worker_provider(aid))

        created.append(team)
        return team, tid, sid

    yield _factory

    # Teardown: drop every agent this factory registered in Runner.resource_mgr
    # (the fake) so the process-global state stays clean for joint runs.
    for team in created:
        for agent_id in list(team.runtime.list_agents()):
            fake_resource_mgr.remove_agent(agent_id)


# ---------------------------------------------------------------------------
# SECTION 1 -- dynamic add is visible in a fresh Runner-path instance
# ---------------------------------------------------------------------------

class TestDynamicAdd:
    @pytest.mark.asyncio
    async def test_initial_sub_agent_present_in_runner_instance(self, team_factory):
        """The closure-captured initial sub-agent appears in the new instance.

        Also asserts the exact surface contract: the rebuilt surface equals the
        runtime member cards and never includes the supervisor's own card (the
        real ``SupervisorAgent.create`` registers only the ``agents`` argument,
        never the supervisor itself), so nothing is mis-deleted or mis-added.
        """
        team, _tid, sid = team_factory(["worker0"])

        instance = await Runner.resource_mgr.get_agent(agent_id=sid)

        assert instance is not None
        assert _agent_ability_names(instance) == {"worker0"}
        # Exact-set contract: member cards only, supervisor's own card excluded.
        expected = {
            team.runtime.get_agent_card(mid).name
            for mid in team.runtime.list_agents()
            if mid != sid
        }
        assert _agent_ability_names(instance) == expected
        assert sid not in _agent_ability_names(instance), (
            "supervisor's own card must not appear in its sub-agent surface"
        )

    @pytest.mark.asyncio
    async def test_dynamically_added_sub_agent_in_next_instance(self, team_factory):
        """A sub-agent added after supervisor registration shows up next time."""
        team, _tid, sid = team_factory(["worker0"])

        # First instance: only the initial worker0.
        first = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(first) == {"worker0"}

        # Dynamically add worker1 after the supervisor was registered.
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        # A fresh Runner-path instance must include worker1 (not a cached one).
        second = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert second is not first, "each get_agent must build a new instance"
        assert _agent_ability_names(second) == {"worker0", "worker1"}

    @pytest.mark.asyncio
    async def test_multiple_adds_all_visible_in_next_instance(self, team_factory):
        """Several dynamic additions are all reflected in the next instance."""
        team, _tid, sid = team_factory([])

        for aid in ("w_a", "w_b", "w_c"):
            team.add_agent(_sub_card(aid), _worker_provider(aid))

        instance = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(instance) == {"w_a", "w_b", "w_c"}


# ---------------------------------------------------------------------------
# SECTION 2 -- dynamic remove is visible in the next instance
# ---------------------------------------------------------------------------

class TestDynamicRemove:
    @pytest.mark.asyncio
    async def test_removed_dynamic_sub_agent_absent_in_next_instance(self, team_factory):
        """Removing a dynamically added sub-agent drops it from the next instance."""
        team, _tid, sid = team_factory(["worker0"])
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        before = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(before) == {"worker0", "worker1"}

        team.remove_agent("worker1")

        after = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert after is not before
        assert _agent_ability_names(after) == {"worker0"}

    @pytest.mark.asyncio
    async def test_removed_initial_sub_agent_absent_in_next_instance(self, team_factory):
        """Removing a closure-captured initial sub-agent drops it too."""
        team, _tid, sid = team_factory(["worker0", "worker1"])

        before = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(before) == {"worker0", "worker1"}

        team.remove_agent("worker0")

        after = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(after) == {"worker1"}


# ---------------------------------------------------------------------------
# SECTION 3 -- idempotence across repeated instantiation
# ---------------------------------------------------------------------------

class TestIdempotence:
    @pytest.mark.asyncio
    async def test_repeated_get_agent_no_duplicate_or_stale_cards(self, team_factory):
        """Repeated instantiation keeps a stable, duplicate-free surface."""
        team, _tid, sid = team_factory(["worker0"])
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        surfaces = set()
        for _ in range(3):
            instance = await Runner.resource_mgr.get_agent(agent_id=sid)
            names = _agent_ability_names(instance)
            assert names == {"worker0", "worker1"}
            surfaces.add(frozenset(names))

        assert len(surfaces) == 1, "every instance must expose the same surface"


# ---------------------------------------------------------------------------
# SECTION 3b -- wrapper idempotence on repeated supervisor add_agent
# ---------------------------------------------------------------------------

class TestWrapperIdempotence:
    @pytest.mark.asyncio
    async def test_double_add_agent_supervisor_not_double_wrapped(self, team_factory):
        """Calling add_agent(supervisor) twice must not stack the wrapper.

        BaseTeam skips the duplicate registration, but the wrapper guard must
        also prevent wrapping the provider a second time (which would build the
        instance twice per get_agent and risk double side effects).  After the
        second add_agent, get_agent still yields one normal instance with the
        correct surface, and the original provider ran exactly once.
        """
        team, _tid, sid = team_factory(["worker0"])

        # The fake resource mgr stores the (already wrapped-once) supervisor
        # provider under its id.  Wrap it with an invocation counter, then call
        # add_agent(supervisor) again -- the guard must NOT re-wrap it.
        original_provider = Runner.resource_mgr._providers[sid]
        assert original_provider is not None, "supervisor provider must be registered"

        call_count = {"n": 0}

        def counting_provider():
            call_count["n"] += 1
            return original_provider()

        Runner.resource_mgr._providers[sid] = counting_provider
        team.add_agent(_sv_card(sid), _worker_provider("unused"))

        # The guard is on the wrapper function object, not an instance flag:
        # re-adding the supervisor with a fresh (unwrapped) provider would wrap
        # again, but BaseTeam skips the duplicate registration so the stored
        # counting provider is untouched and never double-wrapped.
        assert Runner.resource_mgr._providers[sid] is counting_provider, (
            "duplicate add_agent must not replace the registered provider"
        )
        instance = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert call_count["n"] == 1, (
            "the supervisor provider must run exactly once per get_agent "
            "(wrapper not stacked)"
        )
        assert _agent_ability_names(instance) == {"worker0"}

    @pytest.mark.asyncio
    async def test_readd_after_remove_still_dynamic_sync(self, fake_resource_mgr):
        """Removing the supervisor then re-adding it must re-wrap and sync.

        The guard lives on the wrapper function object, so a fresh (unwrapped)
        provider passed on re-add is wrapped again -- unlike the old instance
        boolean, which would silently skip wrapping forever after the first
        registration.  After re-add, dynamic add/remove must still reflect on
        the next instance.
        """
        tid = _uid("dyn_team_readd")
        sid = _uid("dyn_sup_readd")
        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=_sv_card(sid)),
        )

        def original_provider() -> SupervisorAgent:
            inst = SupervisorAgent(card=_sv_card(sid))
            inst.register_sub_agent_card(_sub_card("worker0"))
            return inst

        # First registration: wrapper stamped on the function object.
        team.add_agent(_sv_card(sid), original_provider)
        team.add_agent(_sub_card("worker0"), _worker_provider("worker0"))
        first = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(first) == {"worker0"}

        # Remove the supervisor from the runtime, then re-add the SAME original
        # provider object.  The original is unwrapped (the stamp was on the
        # discarded wrapper), so add_agent must wrap it again.
        team.remove_agent(sid)
        fake_resource_mgr.remove_agent(sid)
        assert not getattr(original_provider, _DYNAMIC_WRAPPED_FLAG, False), (
            "the original provider itself must never carry the wrapper stamp"
        )

        team.add_agent(_sv_card(sid), original_provider)
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        after = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert after is not first, "re-add must build a fresh instance"
        assert _agent_ability_names(after) == {"worker0", "worker1"}, (
            "dynamic sync must work after remove + re-add"
        )

        # Teardown cleanup.
        for agent_id in list(team.runtime.list_agents()):
            fake_resource_mgr.remove_agent(agent_id)

    @pytest.mark.asyncio
    async def test_failed_add_retries_still_wrapped(self, fake_resource_mgr):
        """A failed super().add_agent() must not poison later retries.

        With the old instance boolean, the flag was set before super().add_agent()
        ran; a failure (e.g. max_agents exceeded) left it True forever, so a
        retry silently skipped wrapping and dynamic sync broke.  The wrapper-object
        stamp is only consumed by a *successful* registration path, so the retry
        wraps again and syncs correctly.
        """
        tid = _uid("dyn_team_retry")
        sid = _uid("dyn_sup_retry")
        config = HierarchicalTeamConfig(supervisor_agent=_sv_card(sid))
        config.configure_max_agents(0)  # any add_agent now raises
        team = HierarchicalTeam(card=_team_card(tid), config=config)

        def original_provider() -> SupervisorAgent:
            return SupervisorAgent(card=_sv_card(sid))

        # First attempt fails at the max_agents check inside super().add_agent.
        with pytest.raises(Exception):
            team.add_agent(_sv_card(sid), original_provider)

        # Retry after lifting the limit: wrapping must happen again (the failed
        # attempt must not have permanently disabled it).
        config.configure_max_agents(10)
        team.add_agent(_sv_card(sid), original_provider)
        team.add_agent(_sub_card("worker0"), _worker_provider("worker0"))

        instance = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(instance) == {"worker0"}, (
            "retry after a failed add must still produce a wrapped, syncing "
            "supervisor"
        )

        # Teardown cleanup.
        for agent_id in list(team.runtime.list_agents()):
            fake_resource_mgr.remove_agent(agent_id)

    @pytest.mark.asyncio
    async def test_provider_without_ability_manager_returned_unchanged(self, fake_resource_mgr):
        """A provider whose instance lacks _ability_manager / register_sub_agent_card
        is returned as-is by the wrapper (no rebuild attempted, no error).
        """
        tid = _uid("dyn_team")
        sid = _uid("dyn_sup")
        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=_sv_card(sid)),
        )

        sentinel = object()

        def plain_provider():
            return sentinel

        team.add_agent(_sv_card(sid), plain_provider)
        team.add_agent(_sub_card("worker0"), _worker_provider("worker0"))

        result = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert result is sentinel, (
            "instances without _ability_manager must pass through unchanged"
        )

        # Teardown cleanup.
        for agent_id in list(team.runtime.list_agents()):
            fake_resource_mgr.remove_agent(agent_id)


# ---------------------------------------------------------------------------
# SECTION 4 -- non-sub-agent abilities are preserved
# ---------------------------------------------------------------------------

class TestNonAgentAbilitiesPreserved:
    @pytest.mark.asyncio
    async def test_tool_ability_survives_rebuild(self, fake_resource_mgr):
        """A non-AgentCard ability registered by the provider is kept."""
        from openjiuwen.core.foundation.tool import ToolCard

        tid = _uid("dyn_team")
        sid = _uid("dyn_sup")
        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=_sv_card(sid)),
        )

        def tool_bearing_provider() -> SupervisorAgent:
            inst = SupervisorAgent(card=_sv_card(sid))
            tool_card = ToolCard(id=_uid("tool"), name=_uid("tool"), description="t")
            inst._ability_manager.add(tool_card)
            # Closure also captures an initial sub-agent the wrapper must manage.
            inst.register_sub_agent_card(_sub_card("worker0"))
            return inst

        team.add_agent(_sv_card(sid), tool_bearing_provider)
        team.add_agent(_sub_card("worker0"), _worker_provider("worker0"))
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        instance = await Runner.resource_mgr.get_agent(agent_id=sid)
        # AgentCard surface rebuilt from runtime (worker0 + worker1)...
        assert _agent_ability_names(instance) == {"worker0", "worker1"}
        # ...while the tool ability (not an AgentCard) is preserved.
        tool_names = {
            a.name for a in instance._ability_manager.list()
            if not isinstance(a, AgentCard)
        }
        assert tool_names, "non-sub-agent ability must be preserved"

        # Teardown cleanup.
        for agent_id in list(team.runtime.list_agents()):
            fake_resource_mgr.remove_agent(agent_id)


# ---------------------------------------------------------------------------
# SECTION 5 -- real invoke path routes through a fresh supervisor instance
# ---------------------------------------------------------------------------

class TestInvokePathUsesFreshInstance:
    @pytest.mark.asyncio
    async def test_run_agent_path_includes_dynamically_added_member(self, team_factory):
        """Runner.run_agent-style resolution sees the dynamic member, not a cache."""
        team, _tid, sid = team_factory(["worker0"])

        # Simulate the real invoke path: MessageRouter -> Runner.run_agent ->
        # resource_mgr.get_agent.  The fake's get_agent invokes the wrapped
        # provider, so the captured instance reflects current runtime state.
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        captured = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(captured) == {"worker0", "worker1"}

        # Prove it is not a cached instance: a second resolution is a distinct
        # object yet exposes the same current surface.
        captured2 = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert captured2 is not captured
        assert _agent_ability_names(captured2) == {"worker0", "worker1"}

    @pytest.mark.asyncio
    async def test_team_invoke_routes_to_dynamically_added_sub_agent(self, team_factory):
        """Real team.invoke path resolves a fresh supervisor instance carrying the
        dynamically added member.

        Drives the genuine chain team.invoke -> runtime.send -> MessageBus ->
        MessageRouter -> Runner.run_agent.  Only the final ``Runner.run_agent``
        is mocked (the real one would need an LLM); the mock resolves the
        recipient through ``resource_mgr.get_agent`` -- the same resolution the
        real router performs -- and captures the instance's sub-agent surface.
        This proves the invoke-path instance is a *fresh* one built from current
        runtime state (not a cached instance), so it includes worker1.
        """
        team, _tid, sid = team_factory(["worker0"])
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        resolved: list[tuple[str, set[str]]] = []

        async def fake_run_agent(agent, inputs, **kwargs):
            agent_id = agent if isinstance(agent, str) else getattr(agent, "id", "?")
            inst = await Runner.resource_mgr.get_agent(agent_id=agent_id)
            if inst is not None:
                resolved.append((agent_id, _agent_ability_names(inst)))
            return {"output": "done", "result_type": "answer"}

        with patch.object(Runner, "run_agent", fake_run_agent):
            await team.runtime.start()
            try:
                result = await team.invoke({"q": "hello"}, timeout=5)
            finally:
                await team.runtime.stop()

        assert result is not None, "team.invoke must return the supervisor result"
        assert resolved, "the invoke path must resolve the supervisor instance"
        sup_surface = dict(resolved)[sid]
        assert sup_surface == {"worker0", "worker1"}, (
            "the invoke-path supervisor instance must include the dynamic member"
        )


# ---------------------------------------------------------------------------
# SECTION 6 -- async supervisor provider keeps coroutine-ness and syncs
# ---------------------------------------------------------------------------

class TestAsyncSupervisorProvider:
    """An async supervisor provider must stay a coroutine function after wrapping.

    ``AbstractManager._get_resource`` (and the fake's ``_get_resource``) await
    the provider only when ``inspect.iscoroutinefunction(provider)`` is true.  A
    naive sync wrapper would drop that property and hand back an un-awaited
    coroutine; these tests prove the async wrapper preserves coroutine-ness and
    still differential-syncs the ability surface (add + remove).
    """

    @pytest.mark.asyncio
    async def test_async_provider_returns_real_instance_not_coroutine(self, team_factory):
        """get_agent on an async-provider supervisor yields a real instance."""
        team, _tid, sid = team_factory(["worker0"])

        # Replace the registered (wrapped) provider with an async variant and
        # re-wrap through the real add_agent path on a fresh supervisor id.
        sid2 = _uid("dyn_sup_async")
        team2 = HierarchicalTeam(
            card=_team_card(_uid("dyn_team_async")),
            config=HierarchicalTeamConfig(supervisor_agent=_sv_card(sid2)),
        )

        async def async_sup_provider() -> SupervisorAgent:
            return SupervisorAgent(card=_sv_card(sid2))

        # Verify the HierarchicalTeam wrapper itself stays a coroutine function
        # for an async provider (the P2 fix).  The provider stored in the fake
        # is TeamRuntime._wrap_provider's outer sync ``wrapped`` (which binds the
        # runtime); the inner wrapper is exercised through get_agent below.
        team2.add_agent(_sv_card(sid2), async_sup_provider)

        team2.add_agent(_sub_card("worker0"), _worker_provider("worker0"))
        team2.add_agent(_sub_card("worker1"), _worker_provider("worker1"))

        # get_agent -> fake._get_resource -> iscoroutinefunction branch -> await.
        # Because the inner wrapper pre-binds the runtime, the outer sync
        # ``wrapped``'s bind_runtime hits its idempotent branch and the inner
        # async wrapper's coroutine-ness survives to be awaited here.
        instance = await Runner.resource_mgr.get_agent(agent_id=sid2)
        assert not inspect.iscoroutine(instance), (
            "get_agent must await the async provider, not return a coroutine"
        )
        assert isinstance(instance, SupervisorAgent)
        assert _agent_ability_names(instance) == {"worker0", "worker1"}

        # Teardown cleanup.
        for agent_id in list(team2.runtime.list_agents()):
            Runner.resource_mgr.remove_agent(agent_id)
        # (team from factory also cleaned by its own fixture teardown.)

    @pytest.mark.asyncio
    async def test_async_provider_dynamic_add_and_remove(self, team_factory):
        """Async wrapper syncs dynamic add and remove like the sync wrapper."""
        tid = _uid("dyn_team_async2")
        sid = _uid("dyn_sup_async2")
        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=_sv_card(sid)),
        )

        async def async_sup_provider() -> SupervisorAgent:
            inst = SupervisorAgent(card=_sv_card(sid))
            # Closure captures an initial sub-agent the wrapper must reconcile.
            inst.register_sub_agent_card(_sub_card("worker0"))
            return inst

        team.add_agent(_sv_card(sid), async_sup_provider)
        team.add_agent(_sub_card("worker0"), _worker_provider("worker0"))

        before = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(before) == {"worker0"}

        # Dynamic add.
        team.add_agent(_sub_card("worker1"), _worker_provider("worker1"))
        after_add = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert after_add is not before
        assert _agent_ability_names(after_add) == {"worker0", "worker1"}

        # Dynamic remove.
        team.remove_agent("worker0")
        after_remove = await Runner.resource_mgr.get_agent(agent_id=sid)
        assert _agent_ability_names(after_remove) == {"worker1"}

        # Teardown cleanup.
        for agent_id in list(team.runtime.list_agents()):
            Runner.resource_mgr.remove_agent(agent_id)

# ---------------------------------------------------------------------------
# SECTION 7 -- follow-up of !4805: direct hierarchy, same-name safety, replace
# ---------------------------------------------------------------------------

def _provider_with_card(card: AgentCard):
    """Provider returning a CommunicableAgent carrying the given card."""
    def _provider() -> CommunicableAgent:
        class _Worker(CommunicableAgent):
            def __init__(self):
                super().__init__(card=card)

            async def invoke(self, inputs=None, **kwargs):
                return {"worker": card.id}

        return _Worker()

    return _provider


class TestFollowupHierarchyAndReplacement:
    @pytest.mark.asyncio
    async def test_three_level_top_does_not_see_grandchild(self, fake_resource_mgr):
        """Provider-declared cards and explicit parent links keep grandchildren
        out of the top supervisor's surface."""
        tid = _uid("followup_team")
        top_id, mid_id, peer_id, leaf_id = (_uid("top"), _uid("mid"),
                                            _uid("peer"), _uid("leaf"))
        top_card = _sv_card(top_id)
        mid_card = AgentCard(id=mid_id, name=mid_id, description="mid supervisor")
        peer_card = AgentCard(id=peer_id, name=peer_id, description="peer worker")
        leaf_card = AgentCard(id=leaf_id, name=leaf_id, description="mid worker")

        def top_provider():
            inst = SupervisorAgent(card=top_card)
            inst.register_sub_agent_card(mid_card)
            inst.register_sub_agent_card(peer_card)
            return inst

        def mid_provider():
            inst = SupervisorAgent(card=mid_card)
            inst.register_sub_agent_card(leaf_card)
            return inst

        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=top_card),
        )
        try:
            team.add_agent(top_card, top_provider)
            team.add_agent(mid_card, mid_provider, parent_agent_id=top_id)
            team.add_agent(peer_card, _provider_with_card(peer_card),
                           parent_agent_id=top_id)
            team.add_agent(leaf_card, _provider_with_card(leaf_card),
                           parent_agent_id=mid_id)

            top_inst = await Runner.resource_mgr.get_agent(agent_id=top_id)
            assert _agent_ability_names(top_inst) == {mid_id, peer_id}, (
                "top supervisor must keep its declared direct children only"
            )
            mid_inst = await Runner.resource_mgr.get_agent(agent_id=mid_id)
            assert _agent_ability_names(mid_inst) == {leaf_id}
        finally:
            for aid in list(team.runtime.list_agents()):
                fake_resource_mgr.remove_agent(aid)

    @pytest.mark.asyncio
    async def test_same_named_tool_survives_member_replacement_and_new_id(self, fake_resource_mgr):
        """Removing/replacing a member must not delete a same-named ToolCard;
        a same-name sub-agent with a new id must replace the old card."""
        from openjiuwen.core.foundation.tool import ToolCard
        from openjiuwen.core.workflow import WorkflowCard

        tid = _uid("followup_team")
        sid = _uid("followup_sup")
        sv_card = _sv_card(sid)
        shared_name = "shared_name_" + uuid.uuid4().hex[:8]
        old_id = _uid("old_worker")
        new_id = _uid("new_worker")
        tool_id = _uid("tool")
        workflow_id = _uid("workflow")

        def supervisor_provider():
            inst = SupervisorAgent(card=sv_card)
            inst._ability_manager.add(
                ToolCard(id=tool_id, name=shared_name, description="same-name tool")
            )
            inst._ability_manager.add(
                WorkflowCard(id=workflow_id, name=shared_name, description="same-name workflow")
            )
            inst.register_sub_agent_card(
                AgentCard(id=old_id, name=shared_name, description="old worker")
            )
            return inst

        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=sv_card),
        )
        try:
            team.add_agent(sv_card, supervisor_provider)
            new_card = AgentCard(id=new_id, name=shared_name, description="new worker")
            team.add_agent(new_card, _provider_with_card(new_card),
                           parent_agent_id=sid)

            inst = await Runner.resource_mgr.get_agent(agent_id=sid)
            abilities = inst._ability_manager.list()
            agents = [a for a in abilities
                      if isinstance(a, AgentCard) and a.name == shared_name]
            tools = [a for a in abilities
                     if isinstance(a, ToolCard) and a.name == shared_name]
            workflows = [a for a in abilities
                         if isinstance(a, WorkflowCard) and a.name == shared_name]
            assert [a.id for a in agents] == [new_id], (
                "same-name sub-agent with a new id must replace the old AgentCard"
            )
            assert [a.id for a in tools] == [tool_id], (
                "same-named ToolCard must survive AgentCard remove/add"
            )
            assert [a.id for a in workflows] == [workflow_id], (
                "same-named WorkflowCard must survive AgentCard remove/add"
            )
        finally:
            for aid in list(team.runtime.list_agents()):
                fake_resource_mgr.remove_agent(aid)

    @pytest.mark.asyncio
    async def test_same_id_updated_description_replaces_card(self, fake_resource_mgr):
        """A runtime card with the same id but updated description must be
        reflected in the next supervisor instance."""
        tid = _uid("followup_team")
        sid = _uid("followup_sup")
        wid = _uid("worker")
        sv_card = _sv_card(sid)
        old_card = AgentCard(id=wid, name=wid, description="old description")
        new_card = AgentCard(id=wid, name=wid, description="new description")

        def supervisor_provider():
            inst = SupervisorAgent(card=sv_card)
            inst.register_sub_agent_card(old_card)
            return inst

        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=sv_card),
        )
        try:
            team.add_agent(sv_card, supervisor_provider)
            team.add_agent(new_card, _provider_with_card(new_card),
                           parent_agent_id=sid)

            inst = await Runner.resource_mgr.get_agent(agent_id=sid)
            cards = [a for a in inst._ability_manager.list()
                     if isinstance(a, AgentCard) and a.name == wid]
            assert len(cards) == 1
            assert cards[0].description == "new description"
        finally:
            for aid in list(team.runtime.list_agents()):
                fake_resource_mgr.remove_agent(aid)

    @pytest.mark.asyncio
    async def test_runtime_registered_member_without_parent_is_adopted_by_top(self, fake_resource_mgr):
        """A member registered directly in the runtime (no add_agent parent record)
        keeps !4805's top-supervisor behaviour and is not silently dropped."""
        tid = _uid("followup_team")
        sid = _uid("followup_sup")
        sv_card = _sv_card(sid)
        worker_id = _uid("direct_worker")
        worker_card = _sub_card(worker_id)

        def supervisor_provider():
            return SupervisorAgent(card=sv_card)

        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=sv_card),
        )
        try:
            team.add_agent(sv_card, supervisor_provider)
            # Bypass HierarchicalTeam.add_agent: directly register in runtime.
            team.runtime.register_agent(worker_card, _provider_with_card(worker_card))

            inst = await Runner.resource_mgr.get_agent(agent_id=sid)
            assert _agent_ability_names(inst) == {worker_id}, (
                "unrecorded runtime member must still default to top supervisor"
            )
        finally:
            for aid in list(team.runtime.list_agents()):
                fake_resource_mgr.remove_agent(aid)

    @pytest.mark.asyncio
    async def test_provider_declared_grandchild_reassigned_to_mid_excluded_from_top(self, fake_resource_mgr):
        """Even if a top provider historically declared all cards (including a
        grandchild), an explicit parent_agent_id assignment to a nested
        supervisor must keep that grandchild out of the top surface."""
        tid = _uid("followup_team")
        top_id, mid_id, leaf_id = _uid("top"), _uid("mid"), _uid("leaf")
        top_card = _sv_card(top_id)
        mid_card = AgentCard(id=mid_id, name=mid_id, description="mid supervisor")
        leaf_card = AgentCard(id=leaf_id, name=leaf_id, description="leaf worker")

        def top_provider():
            inst = SupervisorAgent(card=top_card)
            # Historical style: root provider declares every member.
            inst.register_sub_agent_card(mid_card)
            inst.register_sub_agent_card(leaf_card)
            return inst

        def mid_provider():
            inst = SupervisorAgent(card=mid_card)
            inst.register_sub_agent_card(leaf_card)
            return inst

        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=top_card),
        )
        try:
            team.add_agent(top_card, top_provider)
            team.add_agent(mid_card, mid_provider, parent_agent_id=top_id)
            team.add_agent(leaf_card, _provider_with_card(leaf_card),
                           parent_agent_id=mid_id)

            top_inst = await Runner.resource_mgr.get_agent(agent_id=top_id)
            assert _agent_ability_names(top_inst) == {mid_id}, (
                "explicit parent_agent_id must override a legacy top declaration"
            )
            mid_inst = await Runner.resource_mgr.get_agent(agent_id=mid_id)
            assert _agent_ability_names(mid_inst) == {leaf_id}
        finally:
            for aid in list(team.runtime.list_agents()):
                fake_resource_mgr.remove_agent(aid)

    @pytest.mark.asyncio
    async def test_remove_nested_supervisor_reparents_leaf_and_removes_agent_card(
        self, fake_resource_mgr
    ):
        """Removing a nested supervisor must reparent its leaf to the top and
        remove only the AgentCard, never a same-named ToolCard."""
        from openjiuwen.core.foundation.tool import ToolCard

        tid, top_id, mid_id, leaf_id = (_uid(x) for x in
                                       ("reparent_team", "top", "mid", "leaf"))
        top_card = _sv_card(top_id)
        mid_card = AgentCard(id=mid_id, name=mid_id, description="mid supervisor")
        leaf_card = AgentCard(id=leaf_id, name=leaf_id, description="leaf worker")
        shared_name = "reparent_shared_" + uuid.uuid4().hex[:8]
        tool_id = _uid("tool")

        def top_provider():
            inst = SupervisorAgent(card=top_card)
            inst._ability_manager.add(
                ToolCard(id=tool_id, name=shared_name, description="same-name tool")
            )
            return inst

        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=top_card),
        )
        try:
            team.add_agent(top_card, top_provider)
            team.add_agent(mid_card, _provider_with_card(mid_card),
                           parent_agent_id=top_id)
            team.add_agent(leaf_card, _provider_with_card(leaf_card),
                           parent_agent_id=mid_id)
            team.remove_agent(mid_id)

            top_inst = await Runner.resource_mgr.get_agent(agent_id=top_id)
            abilities = top_inst._ability_manager.list()
            agents = [a for a in abilities if isinstance(a, AgentCard)]
            tools = [a for a in abilities
                     if isinstance(a, ToolCard) and a.name == shared_name]
            assert {a.id for a in agents} == {leaf_id}, (
                "leaf must be reparented to top after mid supervisor removal"
            )
            assert [a.id for a in tools] == [tool_id], (
                "same-named ToolCard must survive nested supervisor removal"
            )
        finally:
            for aid in list(team.runtime.list_agents()):
                fake_resource_mgr.remove_agent(aid)

    @pytest.mark.asyncio
    async def test_remove_agent_with_stale_parent_falls_back_to_active_top(
        self, fake_resource_mgr
    ):
        """If a nested supervisor's recorded parent is stale/gone, its children
        are reparented to the active top supervisor rather than disappearing."""
        tid, top_id, mid_id, leaf_id = (_uid(x) for x in
                                       ("stale_parent_team", "top", "mid", "leaf"))
        top_card = _sv_card(top_id)
        mid_card = AgentCard(id=mid_id, name=mid_id, description="mid supervisor")
        leaf_card = AgentCard(id=leaf_id, name=leaf_id, description="leaf worker")

        def top_provider():
            return SupervisorAgent(card=top_card)

        team = HierarchicalTeam(
            card=_team_card(tid),
            config=HierarchicalTeamConfig(supervisor_agent=top_card),
        )
        try:
            team.add_agent(top_card, top_provider)
            team.add_agent(mid_card, _provider_with_card(mid_card),
                           parent_agent_id=top_id)
            team.add_agent(leaf_card, _provider_with_card(leaf_card),
                           parent_agent_id=mid_id)
            # Simulate a stale parent link left by an earlier removal.
            team._agent_parents[mid_id] = _uid("already_removed_parent")
            team.remove_agent(mid_id)

            top_inst = await Runner.resource_mgr.get_agent(agent_id=top_id)
            assert _agent_ability_names(top_inst) == {leaf_id}, (
                "leaf must be reparented to active top when parent link is stale"
            )
        finally:
            for aid in list(team.runtime.list_agents()):
                fake_resource_mgr.remove_agent(aid)
