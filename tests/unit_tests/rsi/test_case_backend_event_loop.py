# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Case workspace preparation and snapshots must not block the event loop."""

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.rsi.harness_rsi.config import EvaluatorConfig
from openjiuwen.rsi.harness_rsi.evaluator import case_backend


@pytest.mark.asyncio
async def test_workspace_preparation_and_snapshots_run_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main_thread = threading.get_ident()
    calls: list[tuple[str, int]] = []
    ticks = 0

    monkeypatch.setattr(Runner, "start", AsyncMock())
    monkeypatch.setattr(case_backend, "_resolve_single_harness_ref", lambda refs: ("solver", "unused"))
    monkeypatch.setattr(case_backend, "load_member_optimizer_model", Mock())
    monkeypatch.setattr(case_backend, "_single_harness_rails", lambda *args, **kwargs: [])
    monkeypatch.setattr(case_backend, "_attach_single_harness_trajectory_rail", Mock(return_value=None))

    def fake_prepare(case, workspace_dir):
        calls.append(("prepare", threading.get_ident()))
        time.sleep(0.05)
        Path(workspace_dir).mkdir(parents=True, exist_ok=True)

    def fake_stage(case, workspace_dir, container_name=""):
        calls.append(("stage", threading.get_ident()))

    def fake_snapshot(workspace_dir):
        calls.append(("snapshot", threading.get_ident()))
        time.sleep(0.01)
        return {}

    monkeypatch.setattr(case_backend, "_prepare_single_harness_workspace", fake_prepare)
    monkeypatch.setattr(case_backend, "_stage_case_assets", fake_stage)
    monkeypatch.setattr(case_backend, "_snapshot_workspace", fake_snapshot)

    def factory(**kwargs):
        card = kwargs["card"]
        return SimpleNamespace(
            card=card,
            ability_manager=AbilityManager(owner_id=card.id),
            cleanup_task_resources=AsyncMock(),
            load_plugin=AsyncMock(),
        )

    monkeypatch.setattr(case_backend, "create_deep_agent", factory)
    monkeypatch.setattr(
        case_backend,
        "run_agent_with_empty_response_recovery",
        AsyncMock(return_value="done"),
    )

    async def heartbeat() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        backend = case_backend.SingleHarnessExecutionBackend(EvaluatorConfig())
        result = await asyncio.wait_for(
            backend.execute(
                case={"case_id": "async-io", "input": "test"},
                output_dir=str(tmp_path / "async-io"),
                session_id="async-io",
            ),
            timeout=10,
        )
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)

    assert result.execution_status == "passed"
    assert result.response == "done"
    assert {name for name, _ in calls} == {"prepare", "stage", "snapshot"}
    assert [name for name, _ in calls].count("snapshot") == 2
    assert all(thread_id != main_thread for _, thread_id in calls)
    assert ticks >= 2
