from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.personal_context import PersonalContext
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata

from tests.unit_tests.harness.personal_context.personal_context_fetch_runtime_helpers import (
    _EmptyPreparedProvider,
    _config,
)


def _item_candidate(item: RawChangeItem) -> dict[str, object]:
    return {
        "stable_id": item.logical_id,
        "revision_id": item.revision_id,
        "candidate_time": "2026-08-25T00:00:00Z",
        "resource_lane": "test",
        "locator": item.original_ref,
    }


class _TwoBatchProvider(ContextFetchService):
    def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
        super().__init__(config, home=home)
        self.commit_calls: list[str] = []
        self.abort_calls: list[str] = []
        self.batches = tuple(
            FetchBatch(
                batch_id=f"batch-{number}",
                items=(
                    RawChangeItem(
                        logical_id=f"notes/{number}",
                        revision_id=f"rev-{number}",
                        operation="upsert",
                        title=f"Note {number}",
                        content=f"Body {number}",
                        original_ref=f"file:///notes/{number}",
                    ),
                ),
                next_cursor={"n": number},
            )
            for number in (1, 2)
        )

    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id, run_started_at, cursor, include_failed
        return tuple(_item_candidate(item) for batch in self.batches for item in batch.items)

    async def fetch(
        self,
        *,
        run_id: str,
        cursor: dict[str, object] | None,
        candidates: tuple[dict[str, object], ...],
    ):
        del run_id, cursor, candidates
        for batch in self.batches:
            yield batch

    async def commit_run(self, *, run_id: str) -> None:
        self.commit_calls.append(run_id)

    async def abort_run(self, *, run_id: str) -> None:
        self.abort_calls.append(run_id)


async def _two_batch_run(tmp_path: Path) -> tuple[PersonalContext, _TwoBatchProvider]:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    provider = _TwoBatchProvider(personal_context._config.fetch_services[0], home=tmp_path)
    personal_context._write_cursor("notes", {"n": 0})
    return personal_context, provider


async def _next_pipeline_event(personal_context: PersonalContext) -> tuple[tuple[object, ...], asyncio.Future[None]]:
    event = await personal_context._pipeline_queue.get()
    assert isinstance(event, tuple) and len(event) == 5
    completion = event[4]
    assert isinstance(completion, asyncio.Future)
    return event, completion


def _record_abort_order(personal_context: PersonalContext, provider: _TwoBatchProvider) -> list[str]:
    order: list[str] = []

    async def pipeline_abort(_service_id: str, _run_id: str) -> None:
        order.append("pipeline")

    async def provider_abort(*, run_id: str) -> None:
        del run_id
        order.append("provider")

    personal_context._abort_pipeline_run = pipeline_abort  # type: ignore[method-assign]
    provider.abort_run = provider_abort  # type: ignore[method-assign]
    return order


def _record_pipeline_calls(
    personal_context: PersonalContext,
    provider: _TwoBatchProvider,
    *,
    failure_stage: str | None = None,
) -> list[tuple[object, ...]]:
    events: list[tuple[object, ...]] = []

    async def submit(service_id: str, run_id: str, batch: FetchBatch, *, enqueued: asyncio.Event | None = None) -> None:
        if enqueued is not None:
            enqueued.set()
        events.append(("batch", service_id, run_id, batch))
        if failure_stage == "second_batch" and batch.batch_id == "batch-2":
            raise RuntimeError("second batch failed")

    async def finish(service_id: str, run_id: str) -> None:
        events.append(("finish", service_id, run_id))
        assert provider.commit_calls == []
        assert personal_context._read_cursor("notes") == {"n": 0}
        if failure_stage == "finish":
            raise RuntimeError("finish failed")

    async def abort(service_id: str, run_id: str) -> None:
        events.append(("abort", service_id, run_id))

    personal_context._submit_batch = submit  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish  # type: ignore[method-assign]
    personal_context._abort_pipeline_run = abort  # type: ignore[method-assign]
    return events


@pytest.mark.asyncio
async def test_cancelled_round_aborts_without_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class BlockingProvider(_EmptyPreparedProvider):
        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del cursor, candidates
            yield FetchBatch(batch_id="batch-1", items=(), next_cursor={"n": 1})
            await asyncio.Event().wait()

        async def abort_run(self, *, run_id: str) -> None:
            self.aborted = run_id

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    provider = BlockingProvider(personal_context._config.fetch_services[0], home=tmp_path)
    task = asyncio.create_task(personal_context._run_fetch_once("notes", provider))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (tmp_path / "state" / "cursors" / "notes.json").exists()


@pytest.mark.asyncio
async def test_multi_batch_run_finishes_pipeline_before_provider_commit_and_cursor(tmp_path: Path) -> None:
    personal_context, provider = await _two_batch_run(tmp_path)
    events = _record_pipeline_calls(personal_context, provider)

    await personal_context._run_fetch_once("notes", provider)

    run_id = provider.commit_calls[0]
    batches = [event[3] for event in events if event[0] == "batch"]
    assert events == [
        ("batch", "notes", run_id, batches[0]),
        ("batch", "notes", run_id, batches[1]),
        ("finish", "notes", run_id),
    ]
    assert provider.abort_calls == []
    committed_cursor = personal_context._read_cursor("notes")
    assert committed_cursor is not None
    assert committed_cursor["n"] == 2
    assert len(committed_cursor["_selection"]["completed"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["second_batch", "finish"])
async def test_multi_batch_failure_aborts_pipeline_and_preserves_old_cursor(
    tmp_path: Path,
    failure_stage: str,
) -> None:
    personal_context, provider = await _two_batch_run(tmp_path)
    events = _record_pipeline_calls(personal_context, provider, failure_stage=failure_stage)
    cursor_path = tmp_path / "state" / "cursors" / "notes.json"
    before = cursor_path.read_bytes()

    with pytest.raises(Exception):
        await personal_context._run_fetch_once("notes", provider)

    run_id = provider.abort_calls[0]
    expected = [
        ("batch", "notes", run_id, provider.batches[0]),
        ("batch", "notes", run_id, provider.batches[1]),
    ]
    if failure_stage == "finish":
        expected.append(("finish", "notes", run_id))
    expected.append(("abort", "notes", run_id))
    assert events == expected
    assert provider.commit_calls == []
    assert provider.abort_calls == [run_id]
    assert personal_context._read_cursor("notes") == {"n": 0}
    assert cursor_path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("guidance_failure", [None, OSError, asyncio.CancelledError])
async def test_empty_only_run_commits_cursor_without_pipeline_or_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guidance_failure,
) -> None:
    from openjiuwen.harness.personal_context import context_guidance, context_levels
    from openjiuwen.harness.personal_context.context_pipeline import _render_context_navigation, _ROOT_NAVIGATION_START

    class EmptyProvider(_EmptyPreparedProvider):
        def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
            super().__init__(config, home=home)
            self.commit_calls: list[str] = []

        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(batch_id="empty", items=(), next_cursor={"n": 1})

        async def commit_run(self, *, run_id: str) -> None:
            self.commit_calls.append(run_id)

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    root = tmp_path / "workspace/context"
    topic = root / "资料"
    topic.mkdir(parents=True)
    (topic / "正文.md").write_text("# 正文\n\n已有知识。\n", encoding="utf-8")
    _render_context_navigation(root)
    description = root / "description.md"
    unique = "旧根中独有的事实与条件。\n" * 400
    description.write_text(description.read_text(encoding="utf-8") + "\n" + unique, encoding="utf-8")
    context_levels.write_levels(tmp_path, {"description.md": "agent", "资料/正文.md": "balanced"})
    before = description.read_bytes()
    refresh_callbacks = []
    if guidance_failure is not None:
        def unavailable(*_args, **_kwargs):
            refresh_callbacks.append(_kwargs["cancelled"])
            raise guidance_failure("controlled optional failure")

        monkeypatch.setattr(context_guidance, "refresh_guidance", unavailable)
    assert personal_context._config is not None
    provider = EmptyProvider(personal_context._config.fetch_services[0], home=tmp_path)
    pipeline_calls: list[str] = []

    async def unexpected(*_args: object) -> None:
        pipeline_calls.append("called")

    personal_context._submit_batch = unexpected  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = unexpected  # type: ignore[attr-defined]
    personal_context._abort_pipeline_run = unexpected  # type: ignore[attr-defined]

    await personal_context._run_fetch_once("notes", provider)

    assert len(provider.commit_calls) == 1
    assert pipeline_calls == []
    committed_cursor = personal_context._read_cursor("notes")
    assert committed_cursor is not None
    assert committed_cursor["n"] == 1
    assert committed_cursor["_selection"]["completed"] == []
    assert not (tmp_path / "workspace" / "sandboxes").exists()
    assert (topic / "正文.md").read_text(encoding="utf-8") == "# 正文\n\n已有知识。\n"
    if guidance_failure is None:
        assert len(description.read_text(encoding="utf-8").split(_ROOT_NAVIGATION_START)[0]) < 2048
        [detail] = root.rglob("说明详情.md")
        assert unique in detail.read_text(encoding="utf-8")
        levels = context_levels.read_levels(tmp_path)
        assert levels[detail.relative_to(root).as_posix()] == "agent"
        assert levels[(detail.parent / "description.md").relative_to(root).as_posix()] == "rules"
        assert levels["资料/正文.md"] == "balanced"
    else:
        assert description.read_bytes() == before
        assert refresh_callbacks and refresh_callbacks[0]()


@pytest.mark.asyncio
async def test_private_pipeline_helpers_submit_one_tagged_queue_contract(tmp_path: Path) -> None:
    personal_context, provider = await _two_batch_run(tmp_path)

    for submit, expected_tag, expected_payload in (
        (lambda: personal_context._submit_batch("notes", "run-1", provider.batches[0]), "batch", provider.batches[0]),
        (lambda: personal_context._finish_pipeline_run("notes", "run-1"), "finish", None),
        (lambda: personal_context._abort_pipeline_run("notes", "run-1"), "abort", None),
        (lambda: personal_context._rollback_pipeline_run("notes", "run-1"), "rollback", None),
    ):
        task = asyncio.create_task(submit())
        event, completion = await _next_pipeline_event(personal_context)
        tag, service_id, run_id, payload, _ = event
        assert (tag, service_id, run_id, payload) == (expected_tag, "notes", "run-1", expected_payload)
        completion.set_result(None)
        await task


@pytest.mark.asyncio
async def test_cancelled_during_pipeline_batch_aborts_in_order(tmp_path: Path) -> None:
    personal_context, provider = await _two_batch_run(tmp_path)
    abort_order = _record_abort_order(personal_context, provider)
    cursor_path = tmp_path / "state" / "cursors" / "notes.json"
    before = cursor_path.read_bytes()
    task = asyncio.create_task(personal_context._run_fetch_once("notes", provider))
    pending_event, pending_completion = await _next_pipeline_event(personal_context)
    assert isinstance(pending_event[2], str)
    run_id = pending_event[2]
    assert pending_event[:4] == ("batch", "notes", run_id, provider.batches[0])

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert abort_order == ["pipeline", "provider"]
    assert pending_completion.cancelled()
    assert not pending_completion.cancel()
    assert provider.commit_calls == []
    assert personal_context._read_cursor("notes") == {"n": 0}
    assert cursor_path.read_bytes() == before


@pytest.mark.asyncio
async def test_cancelled_during_pipeline_finish_aborts_before_commit(tmp_path: Path) -> None:
    personal_context, provider = await _two_batch_run(tmp_path)
    abort_order = _record_abort_order(personal_context, provider)
    task = asyncio.create_task(personal_context._run_fetch_once("notes", provider))
    run_id: str | None = None
    for batch in provider.batches:
        event, completion = await _next_pipeline_event(personal_context)
        if run_id is None:
            assert isinstance(event[2], str)
            run_id = event[2]
        assert event[:4] == ("batch", "notes", run_id, batch)
        completion.set_result(None)

    finish_event, finish_completion = await _next_pipeline_event(personal_context)
    assert finish_event[:3] == ("finish", "notes", run_id)
    assert callable(finish_event[3]["cursor_builder"])
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert finish_completion.cancelled()
    assert abort_order == ["pipeline", "provider"]
    assert provider.commit_calls == []
    assert personal_context._read_cursor("notes") == {"n": 0}


def test_strict_rollback_removes_source_metadata_created_by_unpublished_run(tmp_path: Path) -> None:
    pipeline = context_pipeline.ContextPipelineService(
        home=tmp_path,
        config=_config(tmp_path),
        input_queue=asyncio.Queue(),
    )
    item = RawChangeItem(
        logical_id="notes/inflight",
        revision_id="rev-1",
        operation="upsert",
        title="Inflight",
        content="new unpublished metadata",
        original_ref="file:///notes/inflight",
    )
    source_id = upsert_source_metadata(
        pipeline._source_meta_root,
        item,
        provider="local_files",
        service_id="notes",
        observed_at="2026-09-08T00:00:00Z",
    )
    metadata_path = pipeline._source_meta_root / f"{source_id}.md"
    written = metadata_path.read_bytes()

    pipeline._restore_unpublished_source_metadata(
        {
            "status": "processing",
            "source_metadata_before": {},
            "source_metadata_written": {source_id: written},
        },
        discard_new_source_metadata=True,
    )

    assert not metadata_path.exists()


def test_strict_rollback_restores_preexisting_source_metadata(tmp_path: Path) -> None:
    pipeline = context_pipeline.ContextPipelineService(
        home=tmp_path,
        config=_config(tmp_path),
        input_queue=asyncio.Queue(),
    )
    old_item = RawChangeItem(
        logical_id="notes/existing",
        revision_id="rev-1",
        operation="upsert",
        title="Existing",
        content="published metadata",
        original_ref="file:///notes/existing",
    )
    source_id = upsert_source_metadata(
        pipeline._source_meta_root,
        old_item,
        provider="local_files",
        service_id="notes",
        observed_at="2026-09-08T00:00:00Z",
    )
    metadata_path = pipeline._source_meta_root / f"{source_id}.md"
    before = metadata_path.read_bytes()
    new_item = RawChangeItem(
        logical_id="notes/existing",
        revision_id="rev-2",
        operation="upsert",
        title="Existing updated",
        content="unpublished metadata",
        original_ref="file:///notes/existing",
    )
    upsert_source_metadata(
        pipeline._source_meta_root,
        new_item,
        provider="local_files",
        service_id="notes",
        observed_at="2026-09-08T01:00:00Z",
    )
    written = metadata_path.read_bytes()

    pipeline._restore_unpublished_source_metadata(
        {
            "status": "processing",
            "source_metadata_before": {source_id: before},
            "source_metadata_written": {source_id: written},
        },
        discard_new_source_metadata=True,
    )

    assert metadata_path.read_bytes() == before
