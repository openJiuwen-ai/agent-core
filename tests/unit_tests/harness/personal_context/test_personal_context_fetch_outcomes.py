from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    quarantined_candidate_diagnostics,
    record_failed_candidates,
    select_latest_candidates,
)
from openjiuwen.harness.personal_context.models import FetchBatch
from openjiuwen.harness.personal_context.personal_context import PersonalContext

from tests.unit_tests.harness.personal_context.personal_context_fetch_runtime_helpers import (
    _config,
    _run_candidate,
    _run_item,
)


class _OutcomeProvider(ContextFetchService):
    def __init__(
        self,
        config: PersonalContextFetchServiceConfig,
        *,
        home: Path,
        batch: FetchBatch,
    ) -> None:
        super().__init__(config, home=home)
        self.batch = batch
        self.commit_calls: list[str] = []
        self.abort_calls: list[str] = []

    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id, run_started_at, cursor, include_failed
        return tuple(_run_candidate(index) for index in range(self.batch.attempted_count))

    async def fetch(
        self,
        *,
        run_id: str,
        cursor: dict[str, object] | None,
        candidates: tuple[dict[str, object], ...],
    ):
        del run_id, cursor, candidates
        yield self.batch

    async def commit_run(self, *, run_id: str) -> None:
        self.commit_calls.append(run_id)

    async def abort_run(self, *, run_id: str) -> None:
        self.abort_calls.append(run_id)


@pytest.mark.asyncio
async def test_partial_item_failure_publishes_success_and_commits_quarantine(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    batch = FetchBatch(
        batch_id="partial",
        items=(_run_item(0), _run_item(2)),
        attempted_count=3,
        success_offsets=(0, 2),
        failures=(
            {
                "offset": 1,
                "item_ref": "file:///notes/item-1",
                "code": 154002,
                "message": "文件读取或解析失败",
            },
        ),
        next_cursor={"provider_page": "done"},
    )
    provider = _OutcomeProvider(
        personal_context._config.fetch_services[0],
        home=tmp_path,
        batch=batch,
    )
    submitted: list[FetchBatch] = []
    finished: list[tuple[str, str]] = []

    async def submit_batch(service_id, run_id, submitted_batch, *, enqueued=None):
        del service_id, run_id
        submitted.append(submitted_batch)
        if enqueued is not None:
            enqueued.set()

    async def finish_run(service_id, run_id):
        finished.append((service_id, run_id))

    personal_context._submit_batch = submit_batch  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish_run  # type: ignore[method-assign]

    await personal_context._run_fetch_once("notes", provider)

    status = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert status["run_state"] == "partial_succeeded"
    assert (status["completed_items"], status["failed_items"], status["progress_percent"]) == (2, 1, 100)
    assert status["last_error"] is None
    assert len(submitted) == 1
    assert len(finished) == 1
    assert len(provider.commit_calls) == 1
    assert provider.abort_calls == []
    cursor = personal_context._read_cursor("notes")
    assert cursor is not None
    assert cursor["provider_page"] == "done"
    selection = cursor["_selection"]
    assert isinstance(selection, dict)
    assert len(selection["completed"]) == 2
    assert quarantined_candidate_diagnostics(cursor)[0] == 1


@pytest.mark.asyncio
async def test_invalid_cursor_is_rejected_before_pipeline_publication(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    provider = _OutcomeProvider(
        personal_context._config.fetch_services[0],
        home=tmp_path,
        batch=FetchBatch(
            batch_id="invalid-cursor",
            items=(_run_item(0),),
            next_cursor={"too_large": "x" * (600 * 1024)},
        ),
    )
    pipeline_events: list[str] = []

    async def submit_batch(_service_id, _run_id, _batch, *, enqueued=None):
        pipeline_events.append("submit")
        if enqueued is not None:
            enqueued.set()

    async def finish_run(*_args, **_kwargs):
        pipeline_events.append("finish")

    async def abort_run(*_args, **_kwargs):
        pipeline_events.append("abort")

    personal_context._submit_batch = submit_batch  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish_run  # type: ignore[method-assign]
    personal_context._abort_pipeline_run = abort_run  # type: ignore[method-assign]

    with pytest.raises(Exception):
        await personal_context._run_fetch_once("notes", provider)

    assert pipeline_events == ["submit", "abort"]
    assert provider.commit_calls == []
    assert len(provider.abort_calls) == 1
    assert personal_context._read_cursor("notes") is None


@pytest.mark.asyncio
async def test_all_item_failures_commit_quarantine_without_waking_pipeline(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    batch = FetchBatch(
        batch_id="failed",
        items=(),
        attempted_count=2,
        failures=tuple(
            {
                "offset": index,
                "item_ref": f"file:///notes/item-{index}",
                "code": 154002,
                "message": "文件读取或解析失败",
            }
            for index in range(2)
        ),
        next_cursor={"provider_page": "done"},
    )
    provider = _OutcomeProvider(
        personal_context._config.fetch_services[0],
        home=tmp_path,
        batch=batch,
    )

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("all-item failure must not wake the pipeline")

    personal_context._submit_batch = unexpected  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = unexpected  # type: ignore[method-assign]

    await personal_context._run_fetch_once("notes", provider)

    status = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert status["run_state"] == "failed"
    assert (status["completed_items"], status["failed_items"], status["progress_percent"]) == (0, 2, 100)
    assert status["last_error"] is None
    assert len(provider.commit_calls) == 1
    assert provider.abort_calls == []
    cursor = personal_context._read_cursor("notes")
    assert cursor is not None
    assert quarantined_candidate_diagnostics(cursor)[0] == 2


@pytest.mark.asyncio
async def test_skipped_candidate_commits_without_waking_pipeline(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    batch = FetchBatch(
        batch_id="skipped",
        items=(),
        attempted_count=1,
        skipped_offsets=(0,),
        next_cursor={"provider_page": "done"},
    )
    provider = _OutcomeProvider(
        personal_context._config.fetch_services[0],
        home=tmp_path,
        batch=batch,
    )

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("skipped content must not wake the pipeline")

    personal_context._submit_batch = unexpected  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = unexpected  # type: ignore[method-assign]

    await personal_context._run_fetch_once("notes", provider)

    status = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert status["run_state"] == "succeeded"
    assert (status["completed_items"], status["failed_items"]) == (1, 0)
    cursor = personal_context._read_cursor("notes")
    assert cursor is not None
    selection = cursor["_selection"]
    assert isinstance(selection, dict)
    assert len(selection["completed"]) == 1


@pytest.mark.asyncio
async def test_visual_failure_updates_cursor_before_publication(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    items = tuple(
        _run_item(index).model_copy(update={
            "images": ({"id": "figure", "path": str(tmp_path / "figure.png"), "mime_type": "image/png"},),
        })
        for index in range(2)
    )
    batch = FetchBatch(batch_id="images", items=items, attempted_count=2, success_offsets=(0, 1))
    provider = _OutcomeProvider(personal_context._config.fetch_services[0], home=tmp_path, batch=batch)
    submitted = []
    stats = {
        "images_total": 2, "images_succeeded": 1, "images_failed": 1, "images_skipped": 0,
        "usage": {"input_tokens": 10, "output_tokens": 5, "unknown_calls": 1},
    }

    async def prepare(incoming, **kwargs):
        assert incoming is batch
        assert kwargs["config"] is personal_context._config
        return FetchBatch(
            batch_id=batch.batch_id, items=(items[0].model_copy(update={"images": (), "visual_text": "图中事实"}),),
            attempted_count=2, success_offsets=(0,),
            failures=({"offset": 1, "item_ref": "file:///notes/item-1", "code": 154002,
                       "message": "图像处理失败"},),
        ), stats

    async def submit(_service, _run, processed, *, enqueued=None):
        submitted.append(processed)
        enqueued.set()

    async def finish(*_args):
        assert submitted[0].success_offsets == (0,)

    personal_context._pipeline_service = SimpleNamespace(prepare_visual_batch=prepare)
    personal_context._submit_batch = submit
    personal_context._finish_pipeline_run = finish
    await personal_context._run_fetch_once("notes", provider)
    status = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert status["run_state"] == "partial_succeeded"
    assert (status["completed_items"], status["failed_items"]) == (1, 1)
    assert status["vision_processing"] == stats
    assert [error["item_ref"] for error in status["item_errors"]] == ["file:///notes/item-1"]
    cursor = personal_context._read_cursor("notes")
    assert len(cursor["_selection"]["completed"]) == 1
    assert quarantined_candidate_diagnostics(cursor)[0] == 1
    history = personal_context._read_run_history("notes")
    assert history[0]["vision_processing"] == stats
    restored = PersonalContext(home=tmp_path)
    try:
        await restored.set_configuration(_config(tmp_path))
        latest = (await restored.get_fetch_run_status("notes"))["runs"][0]
        assert latest["item_errors"] == status["item_errors"]
        assert latest["vision_processing"] == stats
    finally:
        restored.shutdown()
        personal_context.shutdown()


@pytest.mark.asyncio
async def test_visual_processing_preserves_raw_input_and_changes_blocks(tmp_path: Path) -> None:
    pipeline = context_pipeline.ContextPipelineService(
        home=tmp_path, config=_config(tmp_path), input_queue=asyncio.Queue(),
    )
    item = _run_item(0).model_copy(update={
        "content": "原文\n\n![图](figure.png)", "visual_text": "原文\n\n图中事实是产量增加42%。",
    })
    batch = FetchBatch(batch_id="images", items=(item,), attempted_count=1, success_offsets=(0,))
    records = pipeline._write_batch_records(tmp_path / "sandbox", batch)
    content_files = list((tmp_path / "sandbox").rglob("content.md"))
    assert len(records) == len(content_files) == 1
    assert content_files[0].read_text(encoding="utf-8") == item.content
    processed = await pipeline._process_deterministic(batch)
    assert "42%" in processed["documents"][0]["markdown"]
    assert "figure.png" not in processed["documents"][0]["markdown"]
    assert any("42%" in block["text"] for block in processed["blocks"])


@pytest.mark.asyncio
async def test_manual_run_retries_a_quarantined_revision(tmp_path: Path) -> None:
    class SelectingProvider(ContextFetchService):
        async def prepare_run(
            self,
            *,
            run_id: str,
            run_started_at: datetime,
            cursor: dict[str, object] | None,
            include_failed: bool = False,
        ) -> tuple[dict[str, object], ...]:
            del run_id, run_started_at
            return select_latest_candidates(
                (_run_candidate(0),),
                cursor,
                20,
                retry_quarantined=include_failed,
            )

        async def fetch(self, *, run_id, cursor, candidates):
            del run_id
            if not candidates:
                yield FetchBatch(batch_id="empty", next_cursor=cursor or {})
                return
            yield FetchBatch(
                batch_id="retry",
                items=(_run_item(0),),
                next_cursor=cursor or {},
            )

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    candidate = _run_candidate(0)
    cursor = record_failed_candidates(
        None,
        (
            {
                **candidate,
                "item_ref": str(candidate["locator"]),
                "code": 154002,
                "message": "文件读取或解析失败",
            },
        ),
        failed_at="2026-09-21T12:00:00Z",
    )
    personal_context._write_cursor("notes", cursor)
    provider = SelectingProvider(personal_context._config.fetch_services[0], home=tmp_path)

    await personal_context._run_fetch_once("notes", provider)
    automatic = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert automatic["total_items"] == 0
    assert automatic["quarantined_items"] == 0 and automatic["item_errors"] == []
    latest = (await personal_context.get_fetch_run_status("notes"))["runs"][0]
    assert latest["failed_items"] == 0 and latest["item_errors"] == []
    assert quarantined_candidate_diagnostics(personal_context._read_cursor("notes"))[0] == 1

    async def submit_batch(*_args, **kwargs):
        enqueued = kwargs.get("enqueued")
        if isinstance(enqueued, asyncio.Event):
            enqueued.set()

    async def finish_run(*_args):
        return None

    personal_context._submit_batch = submit_batch  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish_run  # type: ignore[method-assign]
    await personal_context._run_fetch_once("notes", provider, retry_quarantined=True)

    manual = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert (manual["run_state"], manual["total_items"], manual["completed_items"]) == (
        "succeeded",
        1,
        1,
    )
    assert manual["quarantined_items"] == 0
    assert quarantined_candidate_diagnostics(personal_context._read_cursor("notes"))[0] == 0


@pytest.mark.asyncio
async def test_restart_restores_idle_quarantine_from_cursor(tmp_path: Path) -> None:
    configured = PersonalContext(home=tmp_path)
    await configured.set_configuration(_config(tmp_path))
    failed_candidate = {
        **_run_candidate(0),
        "item_ref": "notes/broken.pdf",
        "code": 154002,
        "message": "文件读取或解析失败",
    }
    cursor = record_failed_candidates(
        None,
        (failed_candidate,),
        failed_at="2026-09-21T08:00:00+00:00",
    )
    configured._write_cursor("notes", cursor)
    configured.shutdown()

    restored = PersonalContext(home=tmp_path)
    await restored.set_configuration(_config(tmp_path))

    progress = (await restored.snapshot()).fetch_run_progress["notes"]
    assert progress["run_state"] == "idle"
    assert progress["quarantined_items"] == 0 and progress["item_errors"] == []
    assert (await restored.get_fetch_run_status("notes"))["runs"] == []
    quarantined, errors = quarantined_candidate_diagnostics(restored._read_cursor("notes"))
    assert quarantined == 1
    assert list(errors) == [
        {
            "item_ref": "notes/broken.pdf",
            "code": 154002,
            "message": "文件读取或解析失败",
            "failed_at": "2026-09-21T08:00:00Z",
        }
    ]
    restored.shutdown()
