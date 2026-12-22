# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from unittest.mock import Mock

import fakeredis.aioredis
import pytest
import pytest_asyncio

from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.extensions.checkpointer.redis.checkpointer import RedisCheckpointer
from openjiuwen.extensions.store.kv import RedisStore


def make_session(sid: str = "s1", aid: str = "agent-1") -> AgentSession:
    session = AgentSession(session_id=sid, config=Config())
    session.agent_id = Mock(return_value=aid)
    return session


@pytest_asyncio.fixture
async def cp():
    store = RedisStore(fakeredis.aioredis.FakeRedis(decode_responses=False))
    yield RedisCheckpointer(store)
    await store.redis.aclose()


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
    # save writes a durable record; the rest delegate without raising.
    await cp.save_agent_step(session, iteration=0, query="q")
    cp.settle_agent_steps(session)
    cp.forget_agent_steps(session.session_id())
    cp.begin_agent_steps(session)
    cp.peek_agent_step_resume(session)
    await cp.end_agent_steps(session, interrupted=False)

    prefix = cp._step_storage._prefix(session.session_id(), "agent-1")
    assert await cp._redis_store.get_by_prefix(prefix)
