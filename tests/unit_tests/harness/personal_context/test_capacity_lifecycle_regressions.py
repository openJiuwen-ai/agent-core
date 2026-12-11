# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Capacity settings and maintenance must not disrupt the existing runtime."""

import asyncio
from pathlib import Path

import pytest
from filelock import FileLock

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import PersonalContext, context_capacity
from tests.unit_tests.harness.personal_context.capacity_worker_helpers import inject_worker, ready_worker, until


def _config(*, source: Path | None = None, with_model: bool = False):
    value = {
        "collection_enabled": True, "strategy_profile": "rules", "fetch_services": [],
    }
    if source is not None:
        source.mkdir()
        value["fetch_services"] = [{
            "service_id": "notes", "provider": "local_files", "enabled": False,
            "interval_seconds": 3600, "time_range": {"mode": "all"},
            "source": {"root_dir": str(source)},
        }]
    if with_model:
        value.update(
            model_client={
                "client_provider": "OpenAI", "api_key": "test-only", "api_base": "https://example.invalid/v1",
            },
            model_request={"model": "test-model"},
        )
    return PersonalContext.Config.from_dict(value)


@pytest.mark.asyncio
async def test_capacity_update_accepts_regenerated_model_id_without_replacing_live_model(tmp_path):
    core = PersonalContext(home=tmp_path)
    value = _config(with_model=True).model_dump()
    value.update(
        vision_model_config={"api_key": "visual-key", "base_url": "https://example.invalid/v1", "model": "vision"},
        vision_model_client={
            "client_provider": "OpenAI", "api_key": "visual-key", "api_base": "https://example.invalid/v1",
            "custom_headers": {"X-Workspace": "existing"},
        },
    )
    original = PersonalContext.Config.from_dict(value)
    try:
        await core.set_configuration(original)
        await core.activate_runtime()
        pipeline = core._pipeline_service
        replacement = PersonalContext.Config.from_dict({
            **original.model_dump(exclude={"model_client": {"client_id"}, "vision_model_client": {"client_id"}}),
            "max_context_size_mb": 75,
        })
        assert replacement.model_client.client_id != original.model_client.client_id
        assert replacement.vision_model_client.client_id != original.vision_model_client.client_id
        await core.set_configuration(replacement)
        assert core._config.max_context_size_mb == 75
        assert core._config.model_client is original.model_client
        assert core._config.model_request is original.model_request
        assert core._config.vision_model_client is original.vision_model_client
        assert core._pipeline_service is pipeline
        assert pipeline._config is core._config
        # Host retries may resolve the same settings to another new client ID.
        await core.set_configuration(replacement)
        assert core._state == "RUNNING"
        assert core._config.model_client is original.model_client
        assert core._config.vision_model_client is original.vision_model_client
        changed = replacement.model_copy(update={"vision_model_client": replacement.vision_model_client.model_copy(
            update={"custom_headers": {"X-Workspace": "changed"}},
        )})
        with pytest.raises(BaseError, match="must be stopped"):
            await core.set_configuration(changed)
    finally:
        await core.deactivate_runtime()
        core.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [
    {"collection_enabled": False},
    {"agent_use_enabled": True},
    {"model_request": {"model": "different-model"}},
    {"model_client": {
        "client_provider": "OpenAI", "api_key": "changed-key", "api_base": "https://example.invalid/v1",
    }},
])
async def test_capacity_update_does_not_hide_actual_running_config_changes(tmp_path, changed):
    core = PersonalContext(home=tmp_path)
    original = _config(with_model=True)
    try:
        await core.set_configuration(original)
        await core.activate_runtime()
        candidate = PersonalContext.Config.from_dict({
            **original.model_dump(exclude={"model_client": {"client_id"}}),
            "max_context_size_mb": 75, **changed,
        })
        with pytest.raises(BaseError, match="must be stopped"):
            await core.set_configuration(candidate)
        assert core._config is original
        assert core._state == "RUNNING"
    finally:
        await core.deactivate_runtime()
        core.shutdown()


async def _start_empty_run(tmp_path):
    core = PersonalContext(home=tmp_path / "home")
    await core.set_configuration(_config(source=tmp_path / "source"))
    await core.activate_runtime()
    return core


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_kind", ["raised", "task_cancelled"])
async def test_maintenance_cancellation_keeps_committed_run_and_next_incremental_cursor(tmp_path, monkeypatch, cancel_kind):
    from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService

    core = await _start_empty_run(tmp_path)
    config = core._config
    (tmp_path / "source/note.md").write_text("# Durable note\nkeep this published evidence", encoding="utf-8")
    commits = []
    aborts = []
    original_commit = LocalFilesFetchService.commit_run
    original_abort = LocalFilesFetchService.abort_run
    original_maintenance = context_capacity.run_capacity_maintenance

    async def commit(provider, **kwargs):
        commits.append(kwargs["run_id"])
        await original_commit(provider, **kwargs)

    async def abort(provider, **kwargs):
        aborts.append(kwargs["run_id"])
        await original_abort(provider, **kwargs)

    async def cancelled_maintenance(*_args, **_kwargs):
        assert core._read_cursor("notes") is not None
        if cancel_kind == "task_cancelled":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        raise asyncio.CancelledError

    monkeypatch.setattr(LocalFilesFetchService, "commit_run", commit)
    monkeypatch.setattr(LocalFilesFetchService, "abort_run", abort)
    monkeypatch.setattr(context_capacity, "run_capacity_maintenance", cancelled_maintenance)
    try:
        await core.run_fetch(service_id="notes")
        await asyncio.wait_for(asyncio.shield(core._manual_fetch_tasks["notes"]), timeout=30)
        record = (await core.get_fetch_run_status("notes"))["runs"][0]
        assert record["run_state"] == "succeeded"
        assert record["capacity_maintenance"] == {"status": "failed", "reason": "CancelledError"}
        assert len(commits) == 1 and aborts == []
        cursor = core._read_cursor("notes")
        root = core._home / "workspace/context"
        published = {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*.md")}
        assert any(b"keep this published evidence" in value for value in published.values())
        monkeypatch.setattr(context_capacity, "run_capacity_maintenance", original_maintenance)
        await core.run_fetch(service_id="notes")
        await asyncio.wait_for(asyncio.shield(core._manual_fetch_tasks["notes"]), timeout=30)
        next_record = (await core.get_fetch_run_status("notes"))["runs"][0]
        assert next_record["run_state"] == "succeeded" and next_record["total_items"] == 0
        assert core._read_cursor("notes") == cursor and aborts == []
        assert {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*.md")} == published
    finally:
        await core.deactivate_runtime()
        core.shutdown()
    restored = PersonalContext(home=tmp_path / "home")
    try:
        await restored.set_configuration(config)
        assert restored._read_cursor("notes") == cursor
        records = (await restored.get_fetch_run_status("notes"))["runs"]
        assert records[1]["run_state"] == "succeeded"
        assert records[1]["capacity_maintenance"]["reason"] == "CancelledError"
    finally:
        restored.shutdown()


@pytest.mark.asyncio
async def test_stalled_preparation_does_not_hold_writers_or_delay_stop(tmp_path, monkeypatch):
    core = await _start_empty_run(tmp_path)
    (tmp_path / "source/note.md").write_text("# Note\nPublished before reclamation.", encoding="utf-8")
    started = tmp_path / "preparation-started"

    run_maintenance = context_capacity.run_capacity_maintenance

    async def blocked_maintenance(home, *, limit_bytes, cancelled, **_kwargs):
        return await run_maintenance(home, limit_bytes=1, timeout=float("inf"), cancelled=cancelled)

    monkeypatch.setattr(context_capacity, "run_capacity_maintenance", blocked_maintenance)
    inject_worker(monkeypatch, tmp_path,
                  "def maintain(*args, **kwargs):\n"
                  f"    Path({str(started)!r}).touch()\n"
                  "    threading.Event().wait()\n"
                  "capacity.maintain_capacity = maintain")
    worker = await ready_worker(core._home)
    try:
        await core.run_fetch(service_id="notes")
        manual = core._manual_fetch_tasks["notes"]
        await until(started.exists)
        with FileLock(core._home / "state/context_update.lock", timeout=0):
            assert not manual.done()
        await asyncio.wait_for(core.stop_fetch_run("notes"), timeout=30)
        await asyncio.wait_for(asyncio.shield(manual), timeout=30)
        await until(lambda: worker["process"].poll() is not None)
        monkeypatch.setattr(context_capacity, "run_capacity_maintenance", run_maintenance)
        record = (await core.get_fetch_run_status("notes"))["runs"][0]
        assert record["run_state"] in {"succeeded", "cancelled"}
        assert core._read_cursor("notes") is not None
        # A second run remains usable after the old optional job is terminated.
        await core.run_fetch(service_id="notes")
        await asyncio.wait_for(asyncio.shield(core._manual_fetch_tasks["notes"]), timeout=30)
        assert (await core.get_fetch_run_status("notes"))["runs"][0]["run_state"] == "succeeded"
    finally:
        await core.deactivate_runtime()
        core.shutdown()
