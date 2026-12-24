# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.session.checkpointer.inmemory import InMemoryCheckpointer, WorkflowStorage
from openjiuwen.core.session.checkpointer.persistence import PersistenceCheckpointer
from openjiuwen.core.session.config.base import Config, workflow_session_vars
from openjiuwen.core.session.constants import (
    FORCE_DEL_WORKFLOW_STATE_ENV_KEY,
    FORCE_DEL_WORKFLOW_STATE_KEY,
    WORKFLOW_STATE_CLEANUP_DISABLED_REASON,
)
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.internal.workflow import WorkflowSession
from tests.unit_tests.core.session.checkpointer.test_persistence_storage import MockKVStore


def _new_workflow_session(session_id: str) -> WorkflowSession:
    config = Config()
    parent = AgentSession(session_id=session_id, config=config)
    return WorkflowSession(workflow_id="wf-hint", parent=parent, session_id=session_id)


async def _save_inmemory_workflow_state(checkpointer: InMemoryCheckpointer, session_id: str) -> None:
    session = _new_workflow_session(session_id)
    session.state().update({"progress": "half-done"})
    session.state().commit()
    await checkpointer._workflow_stores.setdefault(session_id, WorkflowStorage()).save(session)


@pytest.mark.asyncio
async def test_inmemory_pre_workflow_cleanup_disabled_error_has_recovery_hint():
    checkpointer = InMemoryCheckpointer()
    session_id = "hint-inmemory"
    await _save_inmemory_workflow_state(checkpointer, session_id)

    with pytest.raises(BaseError) as exc_info:
        await checkpointer.pre_workflow_execute(_new_workflow_session(session_id), {"inputs": {"a": 1}})

    message = str(exc_info.value)
    assert WORKFLOW_STATE_CLEANUP_DISABLED_REASON in message
    assert "InteractiveInput" in message
    assert "_force_del_workflow_state=True" in message
    assert "workflow_session_vars" in message
    assert "await Runner.release(session_id)" in message
    assert "process env FORCE_DEL_WORKFLOW_STATE=true" in message
    assert "other sessions' workflow state" in message
    assert "reset/unset it after the run" in message
    assert "set env FORCE_DEL_WORKFLOW_STATE=true" not in message


@pytest.mark.asyncio
async def test_persistence_pre_workflow_cleanup_disabled_error_has_recovery_hint():
    checkpointer = PersistenceCheckpointer(MockKVStore())
    checkpointer._workflow_storage.exists = AsyncMock(return_value=True)

    with pytest.raises(BaseError) as exc_info:
        await checkpointer.pre_workflow_execute(_new_workflow_session("hint-persistence"), {"inputs": {"a": 1}})

    message = str(exc_info.value)
    assert WORKFLOW_STATE_CLEANUP_DISABLED_REASON in message
    assert "InteractiveInput" in message
    assert "_force_del_workflow_state=True" in message
    assert "await Runner.release(session_id)" in message
    assert "process env FORCE_DEL_WORKFLOW_STATE=true" in message


def test_session_scoped_force_del_env_only_affects_current_context(monkeypatch):
    monkeypatch.delenv(FORCE_DEL_WORKFLOW_STATE_ENV_KEY, raising=False)
    assert Config().get_env(FORCE_DEL_WORKFLOW_STATE_KEY, False) is False

    token = workflow_session_vars.set({FORCE_DEL_WORKFLOW_STATE_ENV_KEY: True})
    try:
        assert Config().get_env(FORCE_DEL_WORKFLOW_STATE_KEY, False) is True
    finally:
        workflow_session_vars.reset(token)

    assert Config().get_env(FORCE_DEL_WORKFLOW_STATE_KEY, False) is False


def test_process_force_del_env_applies_to_all_new_configs(monkeypatch):
    monkeypatch.delenv(FORCE_DEL_WORKFLOW_STATE_ENV_KEY, raising=False)
    monkeypatch.setenv(FORCE_DEL_WORKFLOW_STATE_ENV_KEY, "true")

    assert Config().get_env(FORCE_DEL_WORKFLOW_STATE_KEY, False) is True
    assert Config().get_env(FORCE_DEL_WORKFLOW_STATE_KEY, False) is True
