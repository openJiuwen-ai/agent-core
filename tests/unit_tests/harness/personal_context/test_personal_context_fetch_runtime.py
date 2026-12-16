from __future__ import annotations

import asyncio
import errno
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context import personal_context as personal_context_module
from openjiuwen.harness.personal_context._organization import organization_diagnostic
from openjiuwen.harness.personal_context.config import PersonalContextConfig, PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch import local_files
from openjiuwen.harness.personal_context.fetch import retry as retry_module
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    quarantined_candidate_diagnostics,
    record_completed_candidates,
    record_failed_candidates,
    select_latest_candidates,
)
from openjiuwen.harness.personal_context.fetch.gitcode import GitCodeFetchService
from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService
from openjiuwen.harness.personal_context.models import FetchBatch, PersonalContextStatus, RawChangeItem
from openjiuwen.harness.personal_context.personal_context import PersonalContext
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata


def _config(tmp_path: Path, *, interval: float = 0.01) -> PersonalContextConfig:
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": "notes",
                    "provider": "local_files",
                    "enabled": True,
                    "interval_seconds": interval,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(tmp_path)},
                    "credentials": {},
                }
            ],
        }
    )


def _manual_config(
    tmp_path: Path,
    *,
    collection_enabled: bool = True,
    services: dict[str, bool] | None = None,
) -> PersonalContextConfig:
    service_states = services or {"notes": True}
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": collection_enabled,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": service_id,
                    "provider": "local_files",
                    "enabled": service_enabled,
                    "interval_seconds": 3600.0,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(tmp_path / service_id)},
                    "credentials": {},
                }
                for service_id, service_enabled in service_states.items()
            ],
        }
    )


def _repository_runtime_config(
    *,
    token: str,
    interval: float = 3600.0,
) -> PersonalContextConfig:
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "fetch_services": [
                {
                    "service_id": "github-main",
                    "provider": "github",
                    "enabled": True,
                    "interval_seconds": interval,
                    "time_range": {"mode": "all"},
                    "source": {
                        "owner": "openJiuwen",
                        "repo": "agent-core",
                        "resources": ["issues"],
                    },
                    "credentials": {"token": token},
                }
            ],
        }
    )


class _RunningPipeline:
    def __init__(self, *, running: bool = True) -> None:
        self.running = running
        self.configurations: list[PersonalContextConfig] = []

    def is_running(self) -> bool:
        return self.running

    async def stop(self, *, timeout_seconds: float) -> None:
        del timeout_seconds
        self.running = False

    async def cancel_run(self, service_id: str, run_id: str) -> None:
        del service_id, run_id

    def invalidate_run(self, service_id: str, run_id: str) -> None:
        del service_id, run_id

    def replace_configuration(self, config: PersonalContextConfig) -> None:
        self.configurations.append(config)


class _EmptyPreparedProvider(ContextFetchService):
    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id, run_started_at, cursor, include_failed
        return ()


class _BlockingManualProvider(_EmptyPreparedProvider):
    instances: dict[str, "_BlockingManualProvider"] = {}

    def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
        super().__init__(config, home=home)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.fail = False
        self.commit_calls: list[str] = []
        self.abort_calls: list[str] = []
        type(self).instances[config.service_id] = self

    async def fetch(
        self,
        *,
        run_id: str,
        cursor: dict[str, object] | None,
        candidates: tuple[dict[str, object], ...],
    ):
        del run_id, cursor, candidates
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise RuntimeError("manual fetch failed")
        yield FetchBatch(
            batch_id="manual",
            items=(),
            next_cursor={"done": True},
        )

    async def commit_run(self, *, run_id: str) -> None:
        self.commit_calls.append(run_id)

    async def abort_run(self, *, run_id: str) -> None:
        self.abort_calls.append(run_id)


async def _ready_manual_personal_context(tmp_path: Path, config: PersonalContextConfig) -> PersonalContext:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(config)
    personal_context._state = "RUNNING"
    personal_context._pipeline_service = _RunningPipeline()  # type: ignore[assignment]
    return personal_context


@pytest.mark.asyncio
async def test_credential_replacement_provider_build_failure_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = _repository_runtime_config(token="old-token")
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    pipeline = personal_context._pipeline_service

    def fail_provider(_config: PersonalContextFetchServiceConfig) -> ContextFetchService:
        raise RuntimeError("provider build failed")

    monkeypatch.setattr(personal_context, "_create_fetch_provider", fail_provider)
    replacement = _repository_runtime_config(token="new-token").fetch_services[0]

    with pytest.raises(RuntimeError, match="provider build failed"):
        await personal_context._replace_fetch_service_credentials((replacement,))

    assert personal_context._config is original
    assert isinstance(pipeline, _RunningPipeline)
    assert pipeline.configurations == []


@pytest.mark.asyncio
async def test_append_fetch_service_updates_live_config_without_restarting_existing_runtime(
    tmp_path: Path,
) -> None:
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(tmp_path),
    )
    pipeline = personal_context._pipeline_service
    assert isinstance(pipeline, _RunningPipeline)
    new_service = _manual_config(
        tmp_path,
        services={"bookmarks": True},
    ).fetch_services[0]
    started: list[str] = []

    async def start_fetch_service(service_id: str) -> None:
        started.append(service_id)

    personal_context.start_fetch_service = start_fetch_service  # type: ignore[method-assign]

    await personal_context._append_fetch_service_config(new_service)

    assert personal_context._config is not None
    assert [service.service_id for service in personal_context._config.fetch_services] == [
        "notes",
        "bookmarks",
    ]
    assert started == ["bookmarks"]
    assert pipeline.configurations[-1] is personal_context._config
    assert personal_context._fetch_run_progress["bookmarks"]["run_state"] == "idle"

    await personal_context._remove_fetch_service_config("bookmarks")

    assert [service.service_id for service in personal_context._config.fetch_services] == ["notes"]
    assert pipeline.configurations[-1] is personal_context._config
    assert "bookmarks" not in personal_context._fetch_run_progress


@pytest.mark.asyncio
async def test_update_fetch_service_config_changes_only_named_service_schedule(
    tmp_path: Path,
) -> None:
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(tmp_path, services={"notes": True, "bookmarks": True}),
    )
    pipeline = personal_context._pipeline_service
    assert isinstance(pipeline, _RunningPipeline)
    original = personal_context._config
    notes = next(
        service
        for service in original.fetch_services
        if service.service_id == "notes"
    )
    updated = notes.model_copy(
        update={"interval_seconds": 7200.0, "max_items_per_run": 42}
    )

    await personal_context._update_fetch_service_config(updated)

    by_id = {
        service.service_id: service
        for service in personal_context._config.fetch_services
    }
    assert by_id["notes"].interval_seconds == 7200.0
    assert by_id["notes"].max_items_per_run == 42
    assert by_id["bookmarks"].interval_seconds == 3600.0
    assert pipeline.configurations[-1] is personal_context._config


@pytest.mark.asyncio
async def test_update_fetch_service_config_rejects_non_schedule_and_unknown_fields(
    tmp_path: Path,
) -> None:
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(tmp_path, services={"notes": True}),
    )
    original = personal_context._config
    notes = original.fetch_services[0]

    with pytest.raises(BaseError, match="only fetch service schedule fields"):
        await personal_context._update_fetch_service_config(
            notes.model_copy(update={"enabled": False})
        )

    with pytest.raises(BaseError, match="unknown fetch service"):
        await personal_context._update_fetch_service_config(
            notes.model_copy(update={"service_id": "missing"})
        )

    assert personal_context._config is original


def _gitcode_runtime_service() -> PersonalContextFetchServiceConfig:
    return PersonalContextFetchServiceConfig.model_validate(
        {
            "service_id": "gitcode-demo",
            "provider": "gitcode",
            "enabled": True,
            "interval_seconds": 3600,
            "time_range": {"mode": "all"},
            "source": {"owner": "acme", "repo": "demo", "resources": ["issues"]},
            "credentials": {"pat": "snapshot-pat"},
        }
    )


def test_gitcode_provider_is_registered_in_the_exact_eight_provider_factory(tmp_path: Path) -> None:
    assert set(personal_context_module._PROVIDER_TYPES) == {
        "local_files",
        "github",
        "gitcode",
        "feishu",
        "browser_bookmarks",
        "zhihu_reader",
        "toutiao_reader",
        "rss_feed",
    }

    provider = PersonalContext(home=tmp_path)._create_fetch_provider(_gitcode_runtime_service())

    assert isinstance(provider, GitCodeFetchService)


@pytest.mark.asyncio
async def test_gitcode_prepare_failure_isolated_from_other_manual_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SuccessfulProvider(ContextFetchService):
        instances: dict[str, "SuccessfulProvider"] = {}

        def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
            super().__init__(config, home=home)
            self.commit_calls: list[str] = []
            self.abort_calls: list[str] = []
            type(self).instances[config.service_id] = self

        async def prepare_run(
            self,
            *,
            run_id: str,
            run_started_at: datetime,
            cursor: dict[str, object] | None,
            include_failed: bool = False,
        ) -> tuple[dict[str, object], ...]:
            del run_id, run_started_at, cursor, include_failed
            return (_run_candidate(1),)

        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(batch_id="success", items=(_run_item(1),), next_cursor={"done": True})

        async def commit_run(self, *, run_id: str) -> None:
            self.commit_calls.append(run_id)

        async def abort_run(self, *, run_id: str) -> None:
            self.abort_calls.append(run_id)

    class FailingGitCodeProvider(SuccessfulProvider):
        async def prepare_run(
            self,
            *,
            run_id: str,
            run_started_at: datetime,
            cursor: dict[str, object] | None,
            include_failed: bool = False,
        ) -> tuple[dict[str, object], ...]:
            del run_id, run_started_at, cursor, include_failed
            raise RuntimeError("injected GitCode prepare failure")

    config = PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": "local-good",
                    "provider": "local_files",
                    "enabled": True,
                    "interval_seconds": 3600,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(tmp_path / "source")},
                    "credentials": {},
                },
                _gitcode_runtime_service().model_dump(mode="python"),
            ],
        }
    )
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", SuccessfulProvider)
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "gitcode", FailingGitCodeProvider)
    personal_context = await _ready_manual_personal_context(tmp_path, config)
    pipeline_events: list[tuple[str, str]] = []

    async def submit(
        service_id: str,
        run_id: str,
        batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        del run_id, batch
        if enqueued is not None:
            enqueued.set()
        pipeline_events.append(("batch", service_id))

    async def finish(service_id: str, run_id: str) -> None:
        del run_id
        pipeline_events.append(("finish", service_id))

    personal_context._submit_batch = submit  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish  # type: ignore[method-assign]

    result = await personal_context.run_fetch()
    tasks = list(personal_context._manual_fetch_tasks.values())
    await asyncio.gather(*tasks)

    assert result["state"] == "accepted"
    assert result["service_ids"] == ["gitcode-demo", "local-good"]
    assert personal_context._fetch_states["gitcode-demo"] == "FAILED"
    assert personal_context._fetch_states["local-good"] == "STOPPED"
    assert pipeline_events == [("batch", "local-good"), ("finish", "local-good")]
    assert personal_context._read_cursor("gitcode-demo") is None
    successful_cursor = personal_context._read_cursor("local-good")
    assert successful_cursor is not None
    assert len(successful_cursor["_selection"]["completed"]) == 1
    assert SuccessfulProvider.instances["local-good"].commit_calls
    assert not SuccessfulProvider.instances["local-good"].abort_calls
    assert FailingGitCodeProvider.instances["gitcode-demo"].abort_calls
    assert not FailingGitCodeProvider.instances["gitcode-demo"].commit_calls


def _run_candidate(index: int) -> dict[str, object]:
    return {
        "stable_id": f"item-{index}",
        "revision_id": f"revision-{index}",
        "candidate_time": "2026-08-25T00:00:00Z",
        "resource_lane": "document",
        "locator": f"file:///notes/item-{index}",
    }


def _run_item(index: int) -> RawChangeItem:
    return RawChangeItem(
        logical_id=f"notes/item-{index}",
        revision_id=f"revision-{index}",
        operation="upsert",
        title=f"Item {index}",
        content=f"Body {index}",
        original_ref=f"file:///notes/item-{index}",
    )


def _item_candidate(item: RawChangeItem) -> dict[str, object]:
    return {
        "stable_id": item.logical_id,
        "revision_id": item.revision_id,
        "candidate_time": "2026-08-25T00:00:00Z",
        "resource_lane": "test",
        "locator": item.original_ref,
    }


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
    cursor = personal_context._read_cursor("notes")
    assert len(cursor["_selection"]["completed"]) == 1
    assert quarantined_candidate_diagnostics(cursor)[0] == 1
    history = personal_context._read_run_history("notes")
    assert history[0]["vision_processing"] == stats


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
    assert automatic["quarantined_items"] == 1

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

    restored = PersonalContext(home=tmp_path)
    await restored.set_configuration(_config(tmp_path))

    progress = (await restored.snapshot()).fetch_run_progress["notes"]
    assert progress["run_state"] == "idle"
    assert progress["quarantined_items"] == 1
    assert progress["item_errors"] == [
        {
            "item_ref": "notes/broken.pdf",
            "code": 154002,
            "message": "文件读取或解析失败",
            "failed_at": "2026-09-21T08:00:00Z",
        }
    ]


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




@pytest.mark.asyncio
async def test_run_fetch_rejects_unknown_service_or_empty_all_target(
    tmp_path: Path,
) -> None:
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(tmp_path, services={"disabled": False}),
    )

    with pytest.raises(PersonalContext.Error):
        await personal_context.run_fetch()
    with pytest.raises(PersonalContext.Error):
        await personal_context.run_fetch(service_id="missing")


@pytest.mark.asyncio
async def test_run_fetch_all_rejects_atomically_when_one_target_is_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "local_files",
        _BlockingManualProvider,
    )
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(tmp_path, services={"a": True, "b": True}),
    )
    personal_context._fetch_running.add("a")

    with pytest.raises(PersonalContext.Error) as caught:
        await personal_context.run_fetch()

    assert "a" in str(caught.value)
    assert personal_context._manual_fetch_tasks == {}
    assert _BlockingManualProvider.instances == {}
    assert personal_context._fetch_running == {"a"}


@pytest.mark.asyncio
async def test_manual_fetch_failure_is_reported_without_task_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "local_files",
        _BlockingManualProvider,
    )
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(
            tmp_path,
            collection_enabled=True,
            services={"notes": False},
        ),
    )
    await personal_context.run_fetch(service_id="notes")
    manual_task = personal_context._manual_fetch_tasks["notes"]
    provider = _BlockingManualProvider.instances["notes"]
    provider.fail = True
    provider.release.set()

    await manual_task

    status = await personal_context.snapshot()
    assert status.fetch_service_errors["notes"]
    assert status.fetch_service_states["notes"] == "FAILED"
    assert "notes" not in personal_context._manual_fetch_tasks
    assert "notes" not in personal_context._fetch_running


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


def test_stop_fetch_run_total_budget_is_sixty_seconds() -> None:
    assert personal_context_module._STOP_FINALIZE_TIMEOUT_SECONDS == 60.0
    assert personal_context_module._PIPELINE_CANCEL_GRACE_SECONDS == 5.0




def test_runtime_timeout_message_has_no_missing_template_parameter() -> None:
    error = personal_context_module._error(
        personal_context_module.StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT,
        "fetch run stop finalization timed out",
    )

    assert "fetch run stop finalization timed out" in str(error)
    assert "<missing:" not in str(error)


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
    degraded = _terminal_history_record("b" * 32, actual_profile="balanced")
    history_path.write_text(
        json.dumps({"schema_version": 1, "runs": [degraded, legacy]}, ensure_ascii=False),
        encoding="utf-8",
    )
    core = PersonalContext(home=tmp_path)

    records = core._read_run_history("notes")

    # Both the legacy shape (no actual_profile) and the degraded-fallback
    # shape stay readable; the field is optional on purpose.
    assert records[0]["actual_profile"] == "balanced"
    assert "actual_profile" not in records[1]
    assert records[1]["failed_items"] == 0
    assert records[1]["quarantined_items"] == 0
    assert records[1]["item_errors"] == []
    assert records[1]["omitted_item_errors"] == 0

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


