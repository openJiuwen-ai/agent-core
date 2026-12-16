# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared fixtures; load harness dependencies only when MoA tests request them."""

import pytest
import pytest_asyncio


@pytest.fixture(autouse=True)
def _reset_termination_reason_carrier():
    """Keep the module-level termination-reason carrier from leaking across tests.

    The carrier lives in a ContextVar that the main thread keeps between tests,
    so a test that records a reason outside any invoke would otherwise be read
    by a later test's frame writer.
    """
    from openjiuwen.core.single_agent.rail.base import reset_termination_reason

    reset_termination_reason()
    yield
    reset_termination_reason()


@pytest.fixture(autouse=True)
def _clear_responses_client_caches():
    """Keep the shared Responses HTTP clients from leaking across tests.

    The OpenAI and OpenAI account clients cache one HTTP client per connection
    for the whole process. Each async test runs on a new event loop, so a client
    left by an earlier test would hold connections from a closed loop.
    """
    from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import OpenAIAccountModelClient
    from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient

    # getattr: a missing cache must not make every unit test fail at setup.
    caches = [
        cache
        for cache in (
            getattr(OpenAIModelClient, "_responses_client_cache", None),
            getattr(OpenAIAccountModelClient, "_responses_client_cache", None),
        )
        if cache is not None
    ]
    for cache in caches:
        cache.clear()
    # The Responses hand-off warns once per process; each test starts with it unsaid.
    OpenAIModelClient._responses_hand_off_warned = False
    yield
    for cache in caches:
        cache.clear()
    OpenAIModelClient._responses_hand_off_warned = False


@pytest_asyncio.fixture
async def deep_factory(tmp_path):
    from uuid import uuid4

    from openjiuwen.core.foundation.llm import AssistantMessage
    from openjiuwen.core.sys_operation import SysOperation, SysOperationCard
    from openjiuwen.harness import Workspace, create_deep_agent
    from openjiuwen.harness.moa import MoAConfig
    from tests.unit_tests.harness.moa.helpers import _REFERENCE_PROPOSAL, _unique_rails
    from tests.unit_tests.harness.moa.helpers import primary as mock_model

    created = []

    def build(
        primary,
        *,
        reference=None,
        rails=None,
        tools=None,
        operation=True,
        mode="aggregator_on_demand",
        task_loop=False,
        skill_dir=None,
        persist_reference_proposals=True,
    ):
        sys_operation = (
            SysOperation(SysOperationCard(id=f"moa-skill-operation-{uuid4().hex}"))
            if operation is True
            else operation or None
        )
        reference = reference or mock_model(AssistantMessage(content=_REFERENCE_PROPOSAL))
        moa = MoAConfig(
            persist_reference_proposals=persist_reference_proposals,
            reference_models=(reference,),
            mode=mode,
            scorer=(lambda *_: 0.5) if mode == "verifier_routed" else None,
            consultation_skill_dir=skill_dir,
        )
        agent = create_deep_agent(
            model=primary,
            moa=moa,
            rails=rails,
            tools=tools,
            workspace=Workspace(root_path=tmp_path),
            sys_operation=sys_operation,
            enable_sys_operation=sys_operation is not None,
            enable_task_loop=task_loop,
            language="en",
            auto_create_workspace=False,
            enable_read_image_multimodal=False,
            enable_security_rail=False,
            enable_model_anomaly_detection_rail=False,
            enable_tool_resilience_rail=False,
        )
        created.append(agent)
        return agent, reference

    yield build
    for agent in reversed(created):
        for rail in reversed(_unique_rails(agent, object)):
            await agent.unregister_rail(rail)
        for card in list(agent.ability_manager.list()):
            agent.ability_manager.remove_ability(card.name)
