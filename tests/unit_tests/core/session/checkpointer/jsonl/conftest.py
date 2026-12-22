# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Shared fixtures for the jsonl checkpointer tests."""

from unittest.mock import Mock

import pytest
import pytest_asyncio

from openjiuwen.core.foundation.llm.schema.message import UserMessage
from openjiuwen.core.session.checkpointer.jsonl import JsonlCheckpointer, JsonlCheckpointerOptions
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession


class SessionKit:
    """Small helpers to build sessions and read/write messages."""

    @staticmethod
    def agent_session(sid: str = "s1", aid: str | None = "agent-1", team_id: str | None = None) -> AgentSession:
        session = AgentSession(session_id=sid, config=Config())
        session.agent_id = Mock(return_value=aid)
        if team_id is not None:
            session.team_id = Mock(return_value=team_id)
        return session

    @staticmethod
    def set_msgs(session: AgentSession, texts: list[str], cid: str = "cid") -> None:
        session.state().update_global(
            {"context": {cid: {"messages": [UserMessage(content=t) for t in texts], "offload_messages": {}}}}
        )

    @staticmethod
    def contents(session: AgentSession, cid: str = "cid") -> list[str]:
        state = session.state().get_global("context") or {}
        return [m.content for m in (state.get(cid) or {}).get("messages", [])]


@pytest.fixture
def kit() -> SessionKit:
    return SessionKit()


@pytest_asyncio.fixture
async def make_cp(tmp_path):
    """Factory ``make_cp(**conf_overrides)`` -> JsonlCheckpointer rooted at ``tmp_path/cp`` (closed on teardown)."""
    created: list[JsonlCheckpointer] = []

    def _make(root=None, **overrides) -> JsonlCheckpointer:
        conf = {"root": str(root if root is not None else tmp_path / "cp"), "fsync": False}
        conf.update(overrides)
        cp = JsonlCheckpointer(JsonlCheckpointerOptions.from_conf(conf))
        created.append(cp)
        return cp

    yield _make
    for cp in created:
        await cp.close()
