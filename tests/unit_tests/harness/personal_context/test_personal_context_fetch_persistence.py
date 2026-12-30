from __future__ import annotations

import asyncio
import errno
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context import personal_context as personal_context_module
from openjiuwen.harness.personal_context._organization import organization_diagnostic
from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch import local_files
from openjiuwen.harness.personal_context.fetch import retry as retry_module
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.cursor_selection import record_completed_candidates
from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService
from openjiuwen.harness.personal_context.models import FetchBatch, PersonalContextStatus
from openjiuwen.harness.personal_context.personal_context import PersonalContext

from tests.unit_tests.harness.personal_context.personal_context_fetch_runtime_helpers import (
    _config,
    _manual_config,
    _run_candidate,
    _run_item,
)


class _ProgressProvider(ContextFetchService):
    def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
        super().__init__(config, home=home)
        self.prepare_started = asyncio.Event()
        self.release_prepare = asyncio.Event()
        self.events: list[str] = []
        self.received_candidates: tuple[dict[str, object], ...] | None = None

    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id, run_started_at, cursor, include_failed
        self.events.append("prepare_started")
        self.prepare_started.set()
        await self.release_prepare.wait()
        self.events.append("prepare_returned")
        return tuple(_run_candidate(index) for index in range(20))

    async def fetch(
        self,
        *,
        run_id: str,
        cursor: dict[str, object] | None,
        candidates: tuple[dict[str, object], ...],
    ):
        del run_id, cursor
        self.events.append("fetch_started")
        self.received_candidates = candidates
        for batch_index, indexes in enumerate((range(0, 2), range(2, 3), range(3, 20)), start=1):
            yield FetchBatch(
                batch_id=f"progress-{batch_index}",
                items=tuple(_run_item(index) for index in indexes),
                next_cursor={"batch": batch_index},
            )


@pytest.mark.asyncio
async def test_run_progress_names_message_less_failure(tmp_path: Path) -> None:
    class MessageLessProvider(_ProgressProvider):
        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(batch_id="completed", items=tuple(_run_item(index) for index in range(2)))
            raise TimeoutError

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    service_config = personal_context._config.fetch_services[0]

    async def submit_batch(*_args: object, **_kwargs: object) -> None:
        return None

    personal_context._submit_batch = submit_batch  # type: ignore[method-assign]

    provider = MessageLessProvider(service_config, home=tmp_path)
    provider.release_prepare.set()
    with pytest.raises(Exception):
        await personal_context._run_fetch_once("notes", provider)
    status = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert status["run_state"] == "failed"
    assert status["last_error"] == "TimeoutError (no message)"


def test_write_cursor_compacts_selection_and_atomically_preserves_old_bytes_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    asyncio.run(personal_context.set_configuration(_config(tmp_path)))
    base_time = datetime(2026, 8, 1, tzinfo=UTC)
    candidates = tuple(
        {
            **_run_candidate(index),
            "candidate_time": (base_time + timedelta(minutes=index // 20)).isoformat().replace("+00:00", "Z"),
        }
        for index in range(6000)
    )
    cursor = record_completed_candidates(None, candidates)
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = personal_context_module.os.replace

    def recording_replace(source: str | Path, target: str | Path) -> None:
        replace_calls.append((Path(source), Path(target)))
        real_replace(source, target)

    monkeypatch.setattr(personal_context_module.os, "replace", recording_replace)

    personal_context._write_cursor("notes", cursor)

    cursor_path = tmp_path / "state" / "cursors" / "notes.json"
    payload = cursor_path.read_bytes()
    stored = json.loads(payload)
    compacted_cursor = stored["cursor"]
    compacted_bytes = json.dumps(
        compacted_cursor,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(payload) <= 512 * 1024
    assert len(compacted_bytes) <= 384 * 1024
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == cursor_path

    before = cursor_path.read_bytes()
    with pytest.raises(Exception):
        personal_context._write_cursor("notes", {"provider_state": "x" * (512 * 1024)})
    assert cursor_path.read_bytes() == before
    assert len(replace_calls) == 1


async def _local_retry_run(tmp_path: Path) -> tuple[PersonalContext, LocalFilesFetchService, Path]:
    source = tmp_path / "source"
    source.mkdir()
    note = source / "note.md"
    note.write_text("# Note\n\nBody", encoding="utf-8")
    home = tmp_path / "home"
    personal_context = PersonalContext(home=home)
    await personal_context.set_configuration(_config(source))
    assert personal_context._config is not None
    provider = LocalFilesFetchService(personal_context._config.fetch_services[0], home=home)
    return personal_context, provider, home / "state" / "cursors" / "notes.json"


@pytest.mark.asyncio
async def test_transient_provider_read_recovery_submits_once_and_commits_cursor_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context, provider, cursor_path = await _local_retry_run(tmp_path)
    original_materialize = local_files._materialize_candidate
    attempts = 0
    pipeline_events: list[tuple[str, str]] = []

    def flaky_materialize(candidate: dict[str, object]) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.EBUSY, "temporarily busy")
        return original_materialize(candidate)

    async def no_sleep(_delay: float) -> None:
        return None

    async def submit(
        _service_id: str,
        run_id: str,
        batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        assert len(batch.items) == 1
        if enqueued is not None:
            enqueued.set()
        pipeline_events.append(("batch", run_id))

    async def finish(_service_id: str, run_id: str) -> None:
        pipeline_events.append(("finish", run_id))

    monkeypatch.setattr(local_files, "_materialize_candidate", flaky_materialize)
    monkeypatch.setattr(retry_module, "_sleep", no_sleep)
    monkeypatch.setattr(retry_module, "_jitter_seconds", lambda: 0.0)
    personal_context._submit_batch = submit  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish  # type: ignore[method-assign]

    await personal_context._run_fetch_once("notes", provider)

    assert attempts == 2
    assert [event[0] for event in pipeline_events] == ["batch", "finish"]
    assert pipeline_events[0][1] == pipeline_events[1][1]
    assert json.loads(cursor_path.read_text(encoding="utf-8"))["service_id"] == "notes"
    committed_cursor = personal_context._read_cursor("notes")
    assert committed_cursor is not None
    assert len(committed_cursor["_selection"]["completed"]) == 1


@pytest.mark.asyncio
async def test_exhausted_provider_read_does_not_submit_or_commit_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context, provider, cursor_path = await _local_retry_run(tmp_path)
    attempts = 0
    pipeline_events: list[str] = []

    def always_busy(_candidate: dict[str, object]) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        raise OSError(errno.EBUSY, "still busy")

    async def no_sleep(_delay: float) -> None:
        return None

    async def unexpected(*_args: object, **_kwargs: object) -> None:
        pipeline_events.append("called")

    monkeypatch.setattr(local_files, "_materialize_candidate", always_busy)
    monkeypatch.setattr(retry_module, "_sleep", no_sleep)
    monkeypatch.setattr(retry_module, "_jitter_seconds", lambda: 0.0)
    personal_context._submit_batch = unexpected  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = unexpected  # type: ignore[method-assign]
    personal_context._abort_pipeline_run = unexpected  # type: ignore[method-assign]

    with pytest.raises(Exception):
        await personal_context._run_fetch_once("notes", provider)

    assert attempts == 3
    assert pipeline_events == []
    assert not cursor_path.exists()


@pytest.mark.asyncio
async def test_retained_run_history_rejects_corrupt_file(tmp_path):
    history_path = tmp_path / "state" / "run-history" / "notes.json"
    history_path.parent.mkdir(parents=True)
    history_path.write_text('{"schema_version":1,"runs":[{"credentials":"must-not-return"}]}')
    core = PersonalContext(home=tmp_path)
    with pytest.raises(Exception, match="history is invalid"):
        await core.set_configuration(_manual_config(tmp_path))


def _terminal_history_record(run_id: str, **extra: object) -> dict[str, object]:
    record: dict[str, object] = {
        **personal_context_module._fetch_run_status("notes", run_state="succeeded"),
        "run_id": run_id,
        "started_at": "2026-09-16T02:00:00+00:00",
        "finished_at": "2026-09-16T02:01:00+00:00",
    }
    record.update(extra)
    return record


@pytest.mark.asyncio
async def test_retained_run_history_round_trips_optional_actual_profile(tmp_path):
    history_path = tmp_path / "state" / "run-history" / "notes.json"
    history_path.parent.mkdir(parents=True)
    legacy = _terminal_history_record("a" * 32)
    for field_name in ("failed_items", "quarantined_items", "item_errors", "omitted_item_errors"):
        legacy.pop(field_name)
    def error(path, failed_at):
        return {"item_ref": path, "failed_at": failed_at, "code": 154002, "message": "read failure"}

    current = error("current.md", "2026-09-16T02:00:10+00:00")
    previous = error("old.md", "2026-09-16T01:59:59+00:00")
    degraded = _terminal_history_record(
        "b" * 32, actual_profile="balanced", run_state="partial_succeeded",
        total_items=2, completed_items=1, failed_items=1, quarantined_items=4,
        item_errors=[previous, current], omitted_item_errors=2,
        capacity_maintenance={"status": "failed", "reason": "time_budget"},
        vision_processing={
            "images_total": 6, "images_failed": 6, "images_succeeded": 0, "images_skipped": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "unknown_calls": 0},
        },
        collection_coverage={"pending_items": 0, "incomplete_lanes": []},
    )
    history_path.write_text(
        json.dumps({"schema_version": 1, "runs": [degraded, legacy]}, ensure_ascii=False),
        encoding="utf-8",
    )
    core = PersonalContext(home=tmp_path)

    records = core._read_run_history("notes")

    # Both the legacy shape (no actual_profile) and the degraded-fallback
    # shape stay readable; the field is optional on purpose.
    assert records[0]["actual_profile"] == "balanced"
    assert records[0]["collection_coverage"] == {"pending_items": 0, "incomplete_lanes": []}
    assert "actual_profile" not in records[1]
    assert records[1]["failed_items"] == 0
    assert records[1]["quarantined_items"] == 0
    assert records[1]["item_errors"] == []
    assert records[1]["omitted_item_errors"] == 0
    before = history_path.read_bytes()
    await core.set_configuration(_config(tmp_path))
    latest = (await core.get_fetch_run_status("notes"))["runs"][0]
    assert latest["item_errors"] == [current]
    assert latest["failed_items"] == 1 and latest["omitted_item_errors"] == 0
    assert "capacity_maintenance" not in latest and "vision_processing" not in latest
    assert history_path.read_bytes() == before
    core.shutdown()

    core._write_run_history("notes", records)
    assert core._read_run_history("notes") == records
    assert json.loads(history_path.read_text(encoding="utf-8"))["schema_version"] == 5

    history_path.write_text(
        json.dumps(
            {"schema_version": 1, "runs": [_terminal_history_record("c" * 32, actual_profile="unknown")]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(Exception, match="history is invalid"):
        core._read_run_history("notes")


@pytest.mark.asyncio
async def test_organization_diagnostic_detail_survives_the_status_chain(tmp_path):
    core = PersonalContext(home=tmp_path)
    await core.set_configuration(_config(tmp_path))
    failure = context_pipeline._integrity_error(
        "agent move lost the sources of its original page",
        reason="move_sources_lost", path="主题甲/移动页.md",
    )
    projected = organization_diagnostic(
        failure, item_ref="notes/one", failed_at="2026-09-21T08:00:00+00:00",
    )
    # The message stays one exact token: hosts localize by full match.
    assert projected["message"] == "PCS_ORGANIZATION_FAILED"
    assert projected["detail"] == {
        "stage": "candidate_validation",
        "reason": "move_sources_lost",
        "path": "主题甲/移动页.md",
        "impact": "run_failed",
    }

    core._fetch_run_progress["notes"] = personal_context_module._fetch_run_status(
        "notes",
        run_state="failed",
        total_items=1,
        failed_items=1,
        quarantined_items=1,
        item_errors=[projected],
    )
    core._fetch_run_identity["notes"] = {
        "run_id": "a" * 32,
        "started_at": personal_context_module._utc_now(),
        "finished_at": None,
    }

    status = (await core.snapshot()).fetch_run_progress["notes"]
    assert status["item_errors"] == [projected]

    await core._retain_fetch_run("notes")
    retained = core._read_run_history("notes")[0]
    assert retained["item_errors"] == [projected]


@pytest.mark.parametrize(
    "detail",
    [
        {"stage": "candidate_validation", "reason": "page_missing", "path": "/etc/passwd", "impact": "run_failed"},
        {"stage": "candidate_validation", "reason": "page_missing", "path": "../越界.md", "impact": "run_failed"},
        {"stage": "candidate_validation", "reason": "page_missing", "impact": "run_failed", "body": "正文"},
        {"stage": "candidate_validation", "reason": "page_missing", "impact": "run_failed", "limit": 20},
        {"stage": "candidate_validation", "reason": "page_missing", "impact": "run_failed 机密"},
        "candidate_validation",
    ],
)
def test_status_rejects_item_error_details_outside_the_bounded_contract(detail):
    item_error = {
        "item_ref": "notes/one",
        "code": 154002,
        "message": "PCS_ORGANIZATION_FAILED",
        "failed_at": "2026-09-21T08:00:00+00:00",
        "detail": detail,
    }
    with pytest.raises(ValueError, match="detail"):
        PersonalContextStatus.validate_fetch_run_progress(
            {
                "notes": {
                    **personal_context_module._fetch_run_status(
                        "notes",
                        run_state="failed",
                        total_items=1,
                        failed_items=1,
                        quarantined_items=1,
                        item_errors=[item_error],
                    ),
                },
            }
        )


def test_status_still_accepts_legacy_four_field_item_errors():
    legacy = {
        "item_ref": "notes/one",
        "code": 154002,
        "message": "文件读取或解析失败",
        "failed_at": "2026-09-21T08:00:00Z",
    }
    PersonalContextStatus.validate_fetch_run_progress(
        {
            "notes": {
                **personal_context_module._fetch_run_status(
                    "notes",
                    run_state="failed",
                    total_items=1,
                    failed_items=1,
                    quarantined_items=1,
                    item_errors=[legacy],
                ),
            },
        }
    )


@pytest.mark.asyncio
async def test_retain_fetch_run_records_actual_profile_only_when_reported(tmp_path):
    core = PersonalContext(home=tmp_path)

    async def retain(run_id: str) -> dict[str, object]:
        core._fetch_run_identity["notes"] = {
            "run_id": run_id,
            "started_at": personal_context_module._utc_now(),
            "finished_at": None,
        }
        core._fetch_run_progress["notes"] = personal_context_module._fetch_run_status(
            "notes",
            run_state="succeeded",
        )
        await core._retain_fetch_run("notes")
        return core._read_run_history("notes")[0]

    core._fetch_run_profile["notes"] = "balanced"
    degraded = await retain("a" * 32)
    assert degraded["actual_profile"] == "balanced"
    assert core._fetch_run_profile == {}

    clean = await retain("b" * 32)
    assert "actual_profile" not in clean
