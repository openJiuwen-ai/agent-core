# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from unittest.mock import Mock

import fakeredis.aioredis
import pytest
import pytest_asyncio

from openjiuwen.core.session.checkpointer.step_storage import StepResume
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.extensions.checkpointer.redis.checkpointer import RedisCheckpointer
from openjiuwen.extensions.store.kv import RedisStore


def make_session(sid: str = "s1", aid: str = "agent-1") -> AgentSession:
    session = AgentSession(session_id=sid, config=Config())
    session.agent_id = Mock(return_value=aid)
    return session


@pytest_asyncio.fixture
async def store():
    s = RedisStore(fakeredis.aioredis.FakeRedis(decode_responses=False))
    yield s
    await s.redis.aclose()


@pytest_asyncio.fixture
async def cp(store):
    return RedisCheckpointer(store)


@pytest.mark.asyncio
async def test_save_agent_step_writes_key_without_ttl(cp):
    session = make_session()
    await cp.save_agent_step(session, iteration=0, query="q")

    prefix = cp._step_storage._prefix(session.session_id(), "agent-1")
    keys = await cp._redis_store.get_by_prefix(prefix)
    assert keys
    assert await cp._redis_store.redis.ttl(next(iter(keys))) == -1


@pytest.mark.asyncio
async def test_step_methods_exist_and_delegate(cp):
    session = make_session()
    await cp.save_agent_step(session, iteration=0, query="q")
    # On a live run there is no pending resume point: begin/peek return None
    # but still delegate without error. settle/forget/end also delegate.
    assert cp.peek_agent_step_resume(session) is None
    assert cp.begin_agent_steps(session) is None
    cp.settle_agent_steps(session)
    cp.forget_agent_steps(session.session_id())
    await cp.end_agent_steps(session, interrupted=False)

    prefix = cp._step_storage._prefix(session.session_id(), "agent-1")
    assert await cp._redis_store.get_by_prefix(prefix)


@pytest.mark.asyncio
async def test_settle_marks_replayed_resume_pending_idle(store):
    writer = make_session()
    cp = RedisCheckpointer(store)
    await cp.save_agent_step(writer, iteration=0, query="q")

    reader = make_session()
    restarted = RedisCheckpointer(store)
    await restarted.pre_agent_execute(reader, None)  # replayed -> resume_pending
    assert restarted._step_storage.status(reader) == "resume_pending"

    restarted.settle_agent_steps(reader)
    assert restarted._step_storage.status(reader) == "idle"
    assert restarted.peek_agent_step_resume(reader) is None


@pytest.mark.asyncio
async def test_pre_recovers_step_resume_point(store):
    writer = make_session()
    cp = RedisCheckpointer(store)
    await cp.save_agent_step(writer, iteration=0, query="q")

    reader = make_session()
    restarted = RedisCheckpointer(store)
    await restarted.pre_agent_execute(reader, None)
    assert restarted.peek_agent_step_resume(reader) == StepResume(iteration=0, query="q")
    # begin consumes the recovered resume point exactly once.
    assert restarted.begin_agent_steps(reader) == StepResume(iteration=0, query="q")
    assert restarted.peek_agent_step_resume(reader) is None


@pytest.mark.asyncio
async def test_post_merges_blob_and_clears_step(cp):
    session = make_session()
    await cp.save_agent_step(session, iteration=0, query="q")
    await cp.end_agent_steps(session, interrupted=False)
    await cp.post_agent_execute(session)

    prefix = cp._step_storage._prefix(session.session_id(), "agent-1")
    assert not await cp._redis_store.get_by_prefix(prefix)
    assert await cp._agent_storage.exists(session) is True


@pytest.mark.asyncio
async def test_interrupt_writes_step_not_blob(cp):
    session = make_session()
    await cp.interrupt_agent_execute(session)

    prefix = cp._step_storage._prefix(session.session_id(), "agent-1")
    assert await cp._redis_store.get_by_prefix(prefix)
    assert await cp._agent_storage.exists(session) is False


@pytest.mark.asyncio
async def test_release_clears_agent_step_keys(cp):
    session = make_session()
    await cp.save_agent_step(session, iteration=0, query="q")
    await cp.release(session.session_id(), agent_id="agent-1")

    prefix = cp._step_storage._prefix(session.session_id(), "agent-1")
    assert not await cp._redis_store.get_by_prefix(prefix)
