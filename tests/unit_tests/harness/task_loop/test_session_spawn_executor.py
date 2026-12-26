# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Legacy persisted browser tasks fail without creating a subagent."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.harness.task_loop.session_spawn_executor import SessionSpawnExecutor


@pytest.mark.asyncio
@pytest.mark.parametrize("subagent_type", ["browser_agent", "browser_runtime", "core.browser_agent"])
async def test_executor_rejects_persisted_browser_task_without_creation(subagent_type, monkeypatch) -> None:
    monkeypatch.setenv("BROWSER_DRIVER", "managed")
    monkeypatch.setenv("PLAYWRIGHT_RUNTIME_ENABLED", "1")
    task_manager = MagicMock()
    task_manager.get_task = AsyncMock(
        return_value=[
            SimpleNamespace(
                metadata={
                    "subagent_type": subagent_type,
                    "task_description": "save the page",
                    "sub_session_id": "browser-session",
                    "browser_capabilities": ["advanced_code", "unsafe_dev"],
                }
            )
        ]
    )
    deep_agent = MagicMock()
    deep_agent.create_subagent = MagicMock()
    dependencies = SimpleNamespace(
        config=MagicMock(),
        ability_manager=MagicMock(),
        context_engine=MagicMock(),
        task_manager=task_manager,
        event_queue=MagicMock(),
    )
    executor = SessionSpawnExecutor(dependencies, deep_agent)

    chunks = [chunk async for chunk in executor.execute_ability("task-1", MagicMock())]

    assert len(chunks) == 1
    assert "permanently disabled" in str(chunks[0])
    deep_agent.create_subagent.assert_not_called()
