# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.single_agent.request_model import RequestModelLease, RequestModelBinding, request_agent


def model(name):
    return SimpleNamespace(
        model_config=SimpleNamespace(model_name=name, context_window=8192),
        model_client_config=SimpleNamespace(client_provider="openai"),
    )


@pytest.mark.asyncio
async def test_concurrent_request_views_restore_and_expire():
    owner = ReActAgent(AgentCard(name="test", description="test"))
    original = owner._config
    owner.set_llm(model("base"))

    async def run(name, window):
        lease = RequestModelLease(owner, RequestModelBinding(model(name), lambda: True, window))
        inputs = lease.attach({"query": "test"})
        forwarded = {"run_context": SimpleNamespace(**inputs["run"]["context"])}
        assert request_agent(owner, forwarded) is lease.view
        with lease.activate() as view:
            await asyncio.sleep(0)
            assert request_agent(owner, {}) is view
            assert view.context_engine is not owner.context_engine
            assert view._config.model_name == view.get_llm().model_config.model_name == name
            assert view._config.context_engine_config.model_context_window_tokens_override == window
            from openjiuwen.core.common.run_context import RunContext
            typed = RunContext(extra={"foo": True})
            scoped = lease.attach({"run_context": typed})
            assert typed.extra == {"foo": True}
            assert request_agent(owner, scoped) is view
        lease.close()
        with pytest.raises(PermissionError):
            request_agent(owner, forwarded)
        assert request_agent(owner, {}) is owner

    await asyncio.gather(run("one", 16000), run("two", 32000))
    assert owner._config is original and original.model_name == "base"


def test_recheck_and_owner_isolation():
    owner = ReActAgent(AgentCard(name="test", description="test"))
    allowed = True
    lease = RequestModelLease(owner, RequestModelBinding(model("x"), lambda: allowed))
    with pytest.raises(PermissionError):
        request_agent(object(), lease.attach({}))
    allowed = False
    with pytest.raises(PermissionError):
        lease.check()
    lease.close()


@pytest.mark.asyncio
async def test_member_preparer_stays_local():
    from openjiuwen.core.single_agent.request_model import (
        RequestModelPreparer, inherited_model, prepare_request_agent,
    )

    owner = ReActAgent(AgentCard(name="member", description="test"))
    lease = RequestModelLease(owner, RequestModelBinding(model("b"), lambda: True))
    prepare = AsyncMock(return_value=lease)
    handle = RequestModelPreparer(prepare)
    inputs = {"run_context": handle.attach(None)}
    assert await prepare_request_agent(owner, inputs) is lease.view
    base = model("a")
    with lease.activate():
        assert inherited_model(owner, None, base) is lease.binding.model
        assert inherited_model(owner, base, base) is lease.binding.model
        assert inherited_model(owner, base, None) is base
    handle.close()
    with pytest.raises(PermissionError):
        await prepare_request_agent(owner, inputs)
    assert await prepare_request_agent(owner, {}) is owner

    async def expire_during_prepare(agent, data):
        expiring.close()
        return None

    expiring = RequestModelPreparer(expire_during_prepare)
    with pytest.raises(PermissionError):
        await prepare_request_agent(owner, {"run_context": expiring.attach(None)})
    lease.close()
