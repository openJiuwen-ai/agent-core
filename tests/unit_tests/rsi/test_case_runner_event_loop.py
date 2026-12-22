# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Case directory preparation and artifact harvesting must not block the event loop."""

import asyncio
import threading
import time
from pathlib import Path

import pytest

from openjiuwen.rsi.harness_rsi.evaluator import case_runner
from openjiuwen.rsi.harness_rsi.evaluator.case_backend import CaseExecutionResult
from openjiuwen.rsi.harness_rsi.evaluator.case_runner import CaseRunner
from openjiuwen.rsi.harness_rsi.evaluator.judger import ExactMatchJudger


class _Backend:
    async def execute(self, *, case, output_dir, **kwargs):
        workspace = Path(output_dir) / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        return CaseExecutionResult(
            response="ok",
            execution_status="passed",
            workspace_dir=str(workspace),
        )

    async def cleanup(self, team_name, session_id):
        pass


@pytest.mark.asyncio
async def test_case_directory_prep_and_artifact_harvest_run_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main_thread = threading.get_ident()
    calls: list[tuple[str, int]] = []
    ticks = 0

    def fake_prepare(case_dir):
        calls.append(("prepare", threading.get_ident()))
        time.sleep(0.05)
        Path(case_dir).mkdir(parents=True, exist_ok=True)

    def fake_harvest_artifacts(*, workspace_dir, dest_dir, expected_files=None):
        calls.append(("harvest", threading.get_ident()))
        time.sleep(0.01)
        return {"harvested": [], "missing": []}

    def fake_harvest_changed(*, workspace_dir, dest_dir, workspace_changes, expected_files=None):
        calls.append(("harvest_changed", threading.get_ident()))
        return {"harvested": [], "missing": []}

    monkeypatch.setattr(case_runner, "_prepare_case_dir", fake_prepare)
    monkeypatch.setattr(case_runner, "_harvest_artifacts", fake_harvest_artifacts)
    monkeypatch.setattr(case_runner, "_harvest_changed_workspace_files", fake_harvest_changed)

    async def heartbeat() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        runner = CaseRunner(backend=_Backend(), judger=ExactMatchJudger())
        result = await asyncio.wait_for(
            runner.execute(
                case={"case_id": "async-io", "input": "test", "reference": {"answer": "ok"}},
                output_dir=str(tmp_path / "async-io"),
            ),
            timeout=10,
        )
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)

    assert result.status == "passed"
    assert [name for name, _ in calls] == ["prepare", "harvest", "harvest_changed"]
    assert all(thread_id != main_thread for _, thread_id in calls)
    assert ticks >= 2


@pytest.mark.asyncio
async def test_cancellation_waits_for_artifact_harvest_before_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    harvest_started = threading.Event()
    release_harvest = threading.Event()

    def fake_prepare(case_dir):
        Path(case_dir).mkdir(parents=True, exist_ok=True)

    def fake_harvest_artifacts(*, workspace_dir, dest_dir, expected_files=None):
        events.append("harvest-started")
        harvest_started.set()
        release_harvest.wait(timeout=5)
        events.append("harvest-finished")
        return {"harvested": [], "missing": []}

    def fake_cleanup_scratch(case_dir, runtime_home_dir=None):
        events.append("scratch-cleanup")

    monkeypatch.setattr(case_runner, "_prepare_case_dir", fake_prepare)
    monkeypatch.setattr(case_runner, "_harvest_artifacts", fake_harvest_artifacts)
    monkeypatch.setattr(case_runner, "_cleanup_scratch", fake_cleanup_scratch)

    runner = CaseRunner(backend=_Backend(), judger=ExactMatchJudger())
    task = asyncio.create_task(
        runner.execute(
            case={"case_id": "cancel-io", "input": "test", "reference": {"answer": "ok"}},
            output_dir=str(tmp_path / "cancel-io"),
        )
    )

    async def wait_for_harvest() -> None:
        while not harvest_started.is_set():
            await asyncio.sleep(0.001)

    try:
        await asyncio.wait_for(wait_for_harvest(), timeout=5)
        task.cancel()
        await asyncio.sleep(0.01)
        assert events == ["harvest-started"]
        assert not task.done()
        release_harvest.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
    finally:
        release_harvest.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert events == ["harvest-started", "harvest-finished", "scratch-cleanup"]
