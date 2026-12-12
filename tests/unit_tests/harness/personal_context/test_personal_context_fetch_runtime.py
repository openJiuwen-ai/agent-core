from __future__ import annotations

import asyncio
import errno
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context import personal_context as personal_context_module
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
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.personal_context import PersonalContext
from openjiuwen.harness.personal_context.source_metadata import (
    read_source_metadata,
    source_id_for_locator,
    upsert_source_metadata,
)


@pytest.fixture(params=["completed", "skipped"])
def capacity_maintenance_result(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    result = {"status": "failed", "reason": "time_budget"} if request.param == "skipped" else {
        "status": "succeeded", "limit_bytes": 50_000_000, "before_bytes": 0,
        "after_bytes": 0, "removed_count": 0, "oversized_count": 0,
    }

    async def maintenance(*_args, **_kwargs):
        return dict(result)

    monkeypatch.setattr(
        "openjiuwen.harness.personal_context.context_capacity.run_capacity_maintenance", maintenance,
    )
    return result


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


async def _finish_manual_tasks(personal_context: PersonalContext, service_ids: tuple[str, ...]) -> None:
    tasks = [personal_context._manual_fetch_tasks[service_id] for service_id in service_ids]
    for service_id in service_ids:
        provider = _BlockingManualProvider.instances[service_id]
        await asyncio.wait_for(provider.started.wait(), timeout=1.0)
        provider.release.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_credential_replacement_keeps_active_manual_run_and_updates_next_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "github",
        _BlockingManualProvider,
    )
    original = _repository_runtime_config(token="old-token")
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    old_provider = _BlockingManualProvider(original.fetch_services[0], home=tmp_path)
    personal_context._fetch_providers["github-main"] = old_provider

    await personal_context.run_fetch(service_id="github-main")
    first_task = personal_context._manual_fetch_tasks["github-main"]
    await asyncio.wait_for(old_provider.started.wait(), timeout=1.0)

    replacement = _repository_runtime_config(token="new-token").fetch_services[0]
    try:
        await personal_context._replace_fetch_service_credentials((replacement,))
        new_provider = personal_context._fetch_providers["github-main"]

        assert isinstance(new_provider, _BlockingManualProvider)
        assert new_provider is not old_provider
        assert not new_provider.started.is_set()
        assert not first_task.done()

        old_provider.release.set()
        await asyncio.wait_for(first_task, timeout=1.0)
        await personal_context.run_fetch(service_id="github-main")
        second_task = personal_context._manual_fetch_tasks["github-main"]
        await asyncio.wait_for(new_provider.started.wait(), timeout=1.0)
        new_provider.release.set()
        await asyncio.wait_for(second_task, timeout=1.0)
    finally:
        old_provider.release.set()
        if not first_task.done():
            await asyncio.wait_for(first_task, timeout=1.0)


@pytest.mark.asyncio
async def test_scheduled_run_reads_current_provider_cache_each_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "github", _BlockingManualProvider)
    original = _repository_runtime_config(token="old-token", interval=0.01)
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    old_provider = _BlockingManualProvider(original.fetch_services[0], home=tmp_path)
    personal_context._fetch_providers["github-main"] = old_provider
    stop_event = asyncio.Event()
    scheduler = asyncio.create_task(personal_context._run_fetch_service("github-main", stop_event))

    try:
        await asyncio.wait_for(old_provider.started.wait(), timeout=1.0)
        replacement = _repository_runtime_config(token="new-token", interval=0.01).fetch_services[0]
        await personal_context._replace_fetch_service_credentials((replacement,))
        new_provider = personal_context._fetch_providers["github-main"]
        assert isinstance(new_provider, _BlockingManualProvider)
        old_provider.release.set()
        await asyncio.wait_for(new_provider.started.wait(), timeout=1.0)
        stop_event.set()
        new_provider.release.set()
        await asyncio.wait_for(scheduler, timeout=1.0)
    finally:
        stop_event.set()
        old_provider.release.set()
        cached = personal_context._fetch_providers.get("github-main")
        if isinstance(cached, _BlockingManualProvider):
            cached.release.set()
        if not scheduler.done():
            await asyncio.wait_for(scheduler, timeout=1.0)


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


class _Provider(_EmptyPreparedProvider):
    fetch_calls = 0
    commit_calls: list[str] = []
    abort_calls: list[str] = []

    async def fetch(
        self,
        *,
        run_id: str,
        cursor: dict[str, object] | None,
        candidates: tuple[dict[str, object], ...],
    ):
        del cursor, candidates
        type(self).fetch_calls += 1
        yield FetchBatch(
            batch_id=f"batch-{type(self).fetch_calls}", items=(), next_cursor={"n": type(self).fetch_calls}
        )

    async def commit_run(self, *, run_id: str) -> None:
        type(self).commit_calls.append(run_id)

    async def abort_run(self, *, run_id: str) -> None:
        type(self).abort_calls.append(run_id)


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


@pytest.mark.asyncio
async def test_public_partial_collection_retries_only_unpublished_versions(tmp_path: Path) -> None:
    from openjiuwen.core.foundation.llm import AssistantMessage, ModelClientConfig, ModelRequestConfig
    from openjiuwen.harness.personal_context.context_levels import read_levels

    source = tmp_path / "notes"
    source.mkdir()
    for index in range(10):
        marker = "RETRY_THIS_SOURCE" if index in {1, 6} else "ORDINARY_SOURCE"
        (source / f"note-{index}.md").write_text(f"# 资料 {index}\n\n{marker} 原始事实。\n", encoding="utf-8")
    home = tmp_path / "pcs"
    mode = "partial"
    requested: list[list[str]] = []

    class Model:
        async def invoke(self, messages):
            payload = json.loads(messages[0].content.rsplit("\n", 1)[1])
            items = payload.get("items", [])
            if items and "item_index" in items[0]:
                requested.append([item["preview"] for item in items])
                if mode == "timeout":
                    raise TimeoutError("network")
                if mode == "partial" and "Correct only" in messages[0].content:
                    raise TimeoutError("network")
                return AssistantMessage(content=json.dumps({"items": [
                    {"item_index": item["item_index"], "page_title": item["title"],
                     "summary": "已经核实的研究资料。", "keywords": ["研究资料"]}
                    for item in items if mode != "partial" or "RETRY_THIS_SOURCE" not in item["preview"]
                ]}, ensure_ascii=False))
            return AssistantMessage(content=json.dumps({"items": [
                {"directory_id": item["directory_id"], "directory_title": "研究资料",
                 "directory_description": "本目录收录研究资料。"}
                for item in payload.get("directories", [payload])
            ]}, ensure_ascii=False))

    config = _manual_config(tmp_path).model_copy(update={
        "strategy_profile": "balanced",
        "model_client": ModelClientConfig(client_provider="OpenAI", api_key="mock", api_base="https://example.invalid/v1"),
        "model_request": ModelRequestConfig(model="test"),
    })
    personal_context = PersonalContext(home=home, model_factory=lambda **kwargs: Model())
    await personal_context.set_configuration(config)
    await personal_context.activate_runtime()

    async def collect():
        accepted = await personal_context.run_fetch(service_id="notes")
        await asyncio.wait_for(personal_context._manual_fetch_tasks["notes"], timeout=30)
        return await personal_context.get_fetch_run_status("notes", run_id=accepted["runs"][0]["run_id"])

    try:
        first = await collect()
        assert (first["run_state"], first["completed_items"], first["failed_items"]) == ("partial_succeeded", 8, 2)
        assert first["quarantined_items"] == 0
        assert {item["message"] for item in first["item_errors"]} == {"PCS_ORGANIZATION_TIMEOUT"}
        cursor = personal_context._read_cursor("notes")["_selection"]
        assert len(cursor["completed"]) == 8 and len(cursor["pending"]) == 2
        assert len([path for path in read_levels(home) if not path.endswith("description.md")]) == 8
        mode = "success"
        requested.clear()
        second = await collect()
        assert (second["run_state"], second["completed_items"], second["failed_items"]) == ("succeeded", 2, 0)
        assert sum(len(items) for items in requested) == 2
        assert all("RETRY_THIS_SOURCE" in text for items in requested for text in items)
        assert not personal_context._read_cursor("notes")["_selection"]["pending"]

        # Retry an existing page's failed new revision. Source metadata was
        # already observed on the failed run, but its body was never published.
        target = source / "note-1.md"
        target.write_text("# 资料 1\n\nRETRY_THIS_SOURCE 新版本事实。\n", encoding="utf-8")
        mode = "timeout"
        third = await collect()
        assert (third["run_state"], third["completed_items"], third["failed_items"]) == ("failed", 0, 1)
        mode = "success"
        requested.clear()
        fourth = await collect()
        assert fourth["completed_items"] == 1 and fourth["failed_items"] == 0
        assert len(requested) == 1 and "新版本事实" in requested[0][0]
        pages = list((home / "workspace/context").rglob("*.md"))
        assert any("新版本事实" in path.read_text(encoding="utf-8") for path in pages)
    finally:
        await personal_context.deactivate_runtime(timeout_seconds=5)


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
@pytest.mark.parametrize(("image_fails", "summary_fails"), [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("native_support", [True, None])
async def test_visual_facts_reach_published_context_and_assets_are_removed(
    tmp_path: Path, monkeypatch, image_fails: bool, summary_fails: bool, native_support: bool | None,
) -> None:
    from io import BytesIO
    import threading
    from PIL import Image
    from openjiuwen.harness.personal_context import visual_input, visual_io
    from openjiuwen.harness import image_modality_probe
    from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig

    config = _config(tmp_path).model_copy(update={
        "strategy_profile": "balanced", "native_image_support": native_support,
        "model_client": ModelClientConfig(client_provider="OpenAI", api_key="test", api_base="https://example.test"),
        "model_request": ModelRequestConfig(model="test"),
    })
    pcs = PersonalContext(home=tmp_path)
    await pcs.set_configuration(config)
    cleanup_finished = asyncio.Event()
    cleanup_threads = []
    loop = asyncio.get_running_loop()
    original_cleanup = visual_io._cleanup

    def completed_cleanup(home, service_id, run_id):
        try:
            return original_cleanup(home, service_id, run_id)
        finally:
            if home == tmp_path and service_id == "notes":
                cleanup_threads.append(threading.current_thread())
                loop.call_soon_threadsafe(cleanup_finished.set)

    monkeypatch.setattr(visual_io, "_cleanup", completed_cleanup)
    image = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    source_text = "文字记录测试系统2026年的产量为37台。" if image_fails else ""

    source = tmp_path / "source"
    source.mkdir()
    (source / "figure.asset").write_bytes(image.getvalue())
    first_image = "" if summary_fails else "\n![图](figure.asset)"
    (source / "note.md").write_text(source_text + first_image, encoding="utf-8")
    marker = "RETRY_THIS_SOURCE " if summary_fails else ""
    (source / "second.md").write_text(marker + source_text + "\n![图](figure.asset)", encoding="utf-8")
    monkeypatch.setattr(local_files, "_BATCH_SIZE", 1)
    monkeypatch.setattr(context_pipeline, "_BALANCED_GROUP_SIZE", 1)
    config = config.model_copy(update={"fetch_services": (config.fetch_services[0].model_copy(
        update={"source": {"root_dir": str(source)}},
    ),)})
    await pcs.set_configuration(config)
    probes = []

    async def probe(_model):
        probes.append(True)
        return True

    monkeypatch.setattr(image_modality_probe, "probe_image_support", probe)

    seen_images = []

    async def invoke(*, messages):
        seen_images.append(messages[0].content[1]["image_url"]["url"])
        if image_fails:
            raise TimeoutError("Image model unavailable")
        return SimpleNamespace(content="图表中蓝色系列2026年的产量为42台。", usage_metadata=None)

    monkeypatch.setattr(visual_input, "_model", lambda *_a, **_k: SimpleNamespace(invoke=invoke))

    class SummaryModel:
        def __init__(self, **kwargs):
            pass

        async def invoke(self, messages, **kwargs):
            payload = json.loads(messages[0].content.rsplit("\n", 1)[1])
            if "items" in payload:
                items = []
                for item in payload["items"]:
                    assert ("产量为37台" if image_fails else "产量为42台") in item["preview"]
                    if summary_fails and "RETRY_THIS_SOURCE" in item["preview"]:
                        raise RuntimeError("Summary model unavailable for this source")
                    items.append({
                        "item_index": item["item_index"], "summary": item["preview"],
                        "keywords": ["产量"], "page_title": item["title"],
                    })
            else:
                items = [
                    {"directory_id": item["directory_id"], "directory_title": "产量记录",
                     "directory_description": "本目录收录产量记录。"}
                    for item in payload.get("directories", [payload])
                ]
            return SimpleNamespace(content=json.dumps({"items": items}, ensure_ascii=False), usage_metadata=None)

    monkeypatch.setattr(context_pipeline, "Model", SummaryModel)
    pipeline = context_pipeline.ContextPipelineService(home=tmp_path, config=config, input_queue=pcs._pipeline_queue)
    pcs._pipeline_service = pipeline
    await pipeline.start()
    provider = LocalFilesFetchService(config.fetch_services[0], home=tmp_path)
    try:
        await pcs._run_fetch_once("notes", provider)
        context_root = tmp_path / "workspace" / "context"
        texts = [page.read_text(encoding="utf-8") for page in context_root.rglob("*.md")]
        assert seen_images and seen_images[0].startswith("data:image/png;base64,")
        assert len(probes) == int(native_support is None)
        assert any(("产量为37台" if image_fails else "产量为42台") in text for text in texts)
        assert not any("figure.png" in text or "data:image" in text for text in texts)
        status = (await pcs.get_fetch_run_status("notes"))["runs"][0]
        assert status["run_state"] == ("partial_succeeded" if summary_fails else "succeeded")
        assert (status["completed_items"], status["failed_items"]) == (2 - int(summary_fails), int(summary_fails))
        visual_result = status["vision_processing"]
        assert visual_result["images_failed"] == (2 - int(summary_fails)) * int(image_fails)
        assert visual_result["text_succeeded_image_failed_items"] == (0 if summary_fails else 2 * int(image_fails))
        assert "_text_image_failed_ids" not in visual_result
        if summary_fails:
            assert not any("RETRY_THIS_SOURCE" in text for text in texts)
        cursor = pcs._read_cursor("notes")["_selection"]
        assert len(cursor["completed"]) == 2 - int(summary_fails)
        assert len(cursor.get("pending", {})) == int(summary_fails)
        # Wait for completion, including slot release; the timeout only guards against a hung test.
        await asyncio.wait_for(cleanup_finished.wait(), 30)
        for worker in cleanup_threads:
            await asyncio.to_thread(worker.join, 30)
            assert not worker.is_alive()
        assert not list((tmp_path / "state" / "vision-inputs").rglob("*.png"))
    finally:
        await pipeline.stop(timeout_seconds=1)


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
async def test_two_stage_run_freezes_candidates_and_reports_processing_progress(
    tmp_path: Path, capacity_maintenance_result: dict[str, object],
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    provider = _ProgressProvider(personal_context._config.fetch_services[0], home=tmp_path)
    submit_entered = [asyncio.Event() for _ in range(3)]
    submit_release = [asyncio.Event() for _ in range(3)]
    finish_entered = asyncio.Event()
    finish_release = asyncio.Event()
    submit_index = 0

    async def submit_batch(
        service_id: str,
        run_id: str,
        batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        nonlocal submit_index
        del service_id, run_id, batch
        if enqueued is not None:
            enqueued.set()
        current = submit_index
        submit_index += 1
        submit_entered[current].set()
        await submit_release[current].wait()

    async def finish_run(service_id: str, run_id: str) -> None:
        del service_id, run_id
        finish_entered.set()
        await finish_release.wait()

    personal_context._submit_batch = submit_batch  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish_run  # type: ignore[method-assign]
    task = asyncio.create_task(personal_context._run_fetch_once("notes", provider))

    await asyncio.wait_for(provider.prepare_started.wait(), timeout=1)
    assert (await personal_context.snapshot()).fetch_run_progress["notes"] == {
        "service_id": "notes",
        "run_state": "running",
        "progress_percent": 0,
        "total_items": 0,
        "completed_items": 0,
        "failed_items": 0,
        "quarantined_items": 0,
        "item_errors": [],
        "omitted_item_errors": 0,
        "last_error": None,
    }
    provider.release_prepare.set()
    await asyncio.wait_for(submit_entered[0].wait(), timeout=1)
    assert provider.events == ["prepare_started", "prepare_returned", "fetch_started"]
    assert isinstance(provider.received_candidates, tuple)
    assert len(provider.received_candidates) == 20
    discovered = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert (discovered["total_items"], discovered["progress_percent"]) == (20, 5)

    submit_release[0].set()
    await asyncio.wait_for(submit_entered[1].wait(), timeout=1)
    first = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert (first["completed_items"], first["progress_percent"]) == (0, 6)

    submit_release[1].set()
    await asyncio.wait_for(submit_entered[2].wait(), timeout=1)
    second = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert (second["completed_items"], second["progress_percent"]) == (0, 7)

    submit_release[2].set()
    await asyncio.wait_for(finish_entered.wait(), timeout=1)
    publishing = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert (publishing["completed_items"], publishing["progress_percent"]) == (0, 25)

    finish_release.set()
    await asyncio.wait_for(task, timeout=1)
    assert (await personal_context.snapshot()).fetch_run_progress["notes"] == {
        "capacity_maintenance": capacity_maintenance_result,
        "token_usage": {"total_tokens": 0, "has_estimate": False, "incomplete": False},
        "service_id": "notes",
        "run_state": "succeeded",
        "progress_percent": 100,
        "total_items": 20,
        "completed_items": 20,
        "created_node_count": 0,
        "updated_node_count": 0,
        "no_new_content": True,
        "failed_items": 0,
        "quarantined_items": 0,
        "item_errors": [],
        "omitted_item_errors": 0,
        "last_error": None,
    }
    committed_cursor = personal_context._read_cursor("notes")
    assert committed_cursor is not None
    assert committed_cursor["batch"] == 3
    selection = committed_cursor["_selection"]
    assert isinstance(selection, dict)
    assert len(selection["completed"]) == 20


@pytest.mark.asyncio
async def test_run_progress_preserves_counts_for_failure_and_cancellation(tmp_path: Path) -> None:
    class FailingProvider(_ProgressProvider):
        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(batch_id="completed", items=tuple(_run_item(index) for index in range(2)))
            raise RuntimeError("injected provider failure")

    class CancelledProvider(_ProgressProvider):
        def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
            super().__init__(config, home=home)
            self.blocked = asyncio.Event()

        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(batch_id="completed", items=tuple(_run_item(index) for index in range(2)))
            self.blocked.set()
            await asyncio.Event().wait()
            if False:
                yield FetchBatch(batch_id="unreachable")

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    service_config = personal_context._config.fetch_services[0]

    async def submit_batch(*_args: object, **_kwargs: object) -> None:
        return None

    personal_context._submit_batch = submit_batch  # type: ignore[method-assign]

    failed = FailingProvider(service_config, home=tmp_path)
    failed.release_prepare.set()
    with pytest.raises(Exception):
        await personal_context._run_fetch_once("notes", failed)
    failed_status = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert failed_status["run_state"] == "failed"
    assert (failed_status["completed_items"], failed_status["progress_percent"]) == (0, 6)
    assert isinstance(failed_status["last_error"], str)

    cancelled = CancelledProvider(service_config, home=tmp_path)
    cancelled.release_prepare.set()
    task = asyncio.create_task(personal_context._run_fetch_once("notes", cancelled))
    await asyncio.wait_for(cancelled.blocked.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cancelled_status = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert cancelled_status["run_state"] == "cancelled"
    assert (cancelled_status["completed_items"], cancelled_status["progress_percent"]) == (0, 6)
    assert cancelled_status["last_error"] is None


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
async def test_empty_run_succeeds_and_next_run_replaces_retained_progress(
    tmp_path: Path, capacity_maintenance_result: dict[str, object],
) -> None:
    class EmptyProvider(ContextFetchService):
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

        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(batch_id="empty", next_cursor={"checked": True})

    class BlockingPrepareProvider(EmptyProvider):
        def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
            super().__init__(config, home=home)
            self.started = asyncio.Event()

        async def prepare_run(
            self,
            *,
            run_id: str,
            run_started_at: datetime,
            cursor: dict[str, object] | None,
            include_failed: bool = False,
        ) -> tuple[dict[str, object], ...]:
            del run_id, run_started_at, cursor, include_failed
            self.started.set()
            await asyncio.Event().wait()
            return ()

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    initial = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert initial["run_state"] == "idle"
    assert initial["progress_percent"] == 0
    assert personal_context._config is not None
    service_config = personal_context._config.fetch_services[0]

    await personal_context._run_fetch_once("notes", EmptyProvider(service_config, home=tmp_path))
    assert (await personal_context.snapshot()).fetch_run_progress["notes"] == {
        "capacity_maintenance": capacity_maintenance_result,
        "token_usage": {"total_tokens": 0, "has_estimate": False, "incomplete": False},
        "service_id": "notes",
        "run_state": "succeeded",
        "progress_percent": 100,
        "total_items": 0,
        "completed_items": 0,
        "created_node_count": 0,
        "updated_node_count": 0,
        "no_new_content": True,
        "failed_items": 0,
        "quarantined_items": 0,
        "item_errors": [],
        "omitted_item_errors": 0,
        "last_error": None,
    }

    blocking = BlockingPrepareProvider(service_config, home=tmp_path)
    task = asyncio.create_task(personal_context._run_fetch_once("notes", blocking))
    await asyncio.wait_for(blocking.started.wait(), timeout=1)
    replacement = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert replacement["run_state"] == "running"
    assert replacement["progress_percent"] == 0
    assert replacement["total_items"] == 0
    assert "capacity_maintenance" not in replacement
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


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
async def test_run_fetch_all_accepts_only_enabled_services_and_returns_before_completion(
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
            services={"b": True, "disabled": False, "a": True},
        ),
    )

    result = await personal_context.run_fetch()

    assert result == {"state": "accepted", "service_ids": ["a", "b"], "runs": result["runs"]}
    assert [item["service_id"] for item in result["runs"]] == ["a", "b"]
    assert set(personal_context._manual_fetch_tasks) == {"a", "b"}
    assert all(not task.done() for task in personal_context._manual_fetch_tasks.values())
    assert "disabled" not in _BlockingManualProvider.instances
    await _finish_manual_tasks(personal_context, ("a", "b"))


@pytest.mark.asyncio
async def test_run_fetch_one_ignores_service_switch_when_collection_is_enabled(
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
            services={"disabled": False},
        ),
    )

    result = await personal_context.run_fetch(service_id="disabled")

    assert result == {
        "state": "accepted",
        "service_ids": ["disabled"],
        "runs": result["runs"],
    }
    await _finish_manual_tasks(personal_context, ("disabled",))


@pytest.mark.asyncio
async def test_run_fetch_rejects_disabled_core_stopped_runtime_or_dead_pipeline(
    tmp_path: Path,
) -> None:
    unconfigured = PersonalContext(home=tmp_path / "unconfigured")
    with pytest.raises(PersonalContext.Error):
        await unconfigured.run_fetch()

    disabled = PersonalContext(home=tmp_path / "disabled")
    await disabled.set_configuration(
        _manual_config(tmp_path, collection_enabled=False),
    )
    with pytest.raises(PersonalContext.Error):
        await disabled.run_fetch()

    stopped = PersonalContext(home=tmp_path / "stopped")
    await stopped.set_configuration(_manual_config(tmp_path))
    stopped._state = "STOPPED"
    stopped._pipeline_service = _RunningPipeline()  # type: ignore[assignment]
    await stopped.run_fetch()

    dead_pipeline = PersonalContext(home=tmp_path / "dead")
    await dead_pipeline.set_configuration(_manual_config(tmp_path))
    dead_pipeline._state = "RUNNING"
    dead_pipeline._pipeline_service = _RunningPipeline(  # type: ignore[assignment]
        running=False
    )
    with pytest.raises(PersonalContext.Error):
        await dead_pipeline.run_fetch()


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
async def test_run_fetch_rejects_same_service_when_manual_or_scheduled_round_is_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "local_files",
        _BlockingManualProvider,
    )
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    await personal_context.run_fetch(service_id="notes")

    with pytest.raises(PersonalContext.Error) as manual_error:
        await personal_context.run_fetch(service_id="notes")
    assert "notes" in str(manual_error.value)
    await _finish_manual_tasks(personal_context, ("notes",))

    personal_context._fetch_running.add("notes")
    with pytest.raises(PersonalContext.Error) as scheduled_error:
        await personal_context.run_fetch(service_id="notes")
    assert "notes" in str(scheduled_error.value)
    personal_context._fetch_running.clear()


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
async def test_run_fetch_allows_different_services_to_fetch_concurrently(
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
    queue = personal_context._pipeline_queue

    first = await personal_context.run_fetch(service_id="a")
    second = await personal_context.run_fetch(service_id="b")

    assert first["service_ids"] == ["a"]
    assert second["service_ids"] == ["b"]
    await asyncio.wait_for(
        _BlockingManualProvider.instances["a"].started.wait(),
        timeout=1.0,
    )
    await asyncio.wait_for(
        _BlockingManualProvider.instances["b"].started.wait(),
        timeout=1.0,
    )
    assert personal_context._pipeline_queue is queue
    assert personal_context._fetch_running == {"a", "b"}
    await _finish_manual_tasks(personal_context, ("a", "b"))


@pytest.mark.asyncio
async def test_stop_fetch_service_waits_for_manual_round_before_returning(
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
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)
    stop_task = asyncio.create_task(personal_context.stop_fetch_service("notes", timeout_seconds=1.0))

    try:
        await asyncio.sleep(0)
        assert not stop_task.done()
    finally:
        provider.release.set()
        await asyncio.gather(manual_task, stop_task, return_exceptions=True)

    assert "notes" not in personal_context._manual_fetch_tasks
    assert "notes" not in personal_context._fetch_running
    assert personal_context._fetch_states["notes"] == "STOPPED"
    assert (tmp_path / "state" / "cursors" / "notes.json").is_file()


@pytest.mark.asyncio
async def test_stop_collection_cancels_active_round_without_cursor_or_context_publish(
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
        _manual_config(tmp_path, services={"notes": False}),
    )
    cursor_path = tmp_path / "state" / "cursors" / "notes.json"
    description_path = tmp_path / "workspace" / "context" / "description.md"
    description_path.parent.mkdir(parents=True)
    description_path.write_text("last complete context", encoding="utf-8")

    await personal_context.run_fetch(service_id="notes")
    provider = _BlockingManualProvider.instances["notes"]
    manual_task = personal_context._manual_fetch_tasks["notes"]
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)

    await personal_context.stop_collection(timeout_seconds=1.0)

    assert manual_task.done()
    assert provider.commit_calls == []
    assert len(provider.abort_calls) == 1
    assert not cursor_path.exists()
    assert description_path.read_text(encoding="utf-8") == "last complete context"
    status = await personal_context.snapshot()
    assert status.collection_enabled is False
    assert status.pipeline_running is False
    assert status.state == "STOPPED"


@pytest.mark.asyncio
async def test_disabling_scheduled_service_lets_active_round_finish_and_stops_next_timer(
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
        _config(tmp_path, interval=0.01),
    )
    await personal_context.start_fetch_service("notes")
    scheduler = personal_context._fetch_tasks["notes"]
    provider = _BlockingManualProvider.instances["notes"]
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)

    await personal_context.set_fetch_service_enabled("notes", False)

    assert not scheduler.done()
    assert provider.abort_calls == []
    provider.release.set()
    await asyncio.wait_for(scheduler, timeout=1.0)
    assert len(provider.commit_calls) == 1
    assert personal_context._fetch_states["notes"] == "STOPPED"
    assert "notes" not in personal_context._fetch_tasks


@pytest.mark.asyncio
async def test_manual_fetch_stop_timeout_cancels_and_aborts_without_cursor(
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
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)

    try:
        with pytest.raises(PersonalContext.Error):
            await personal_context.stop_fetch_service("notes", timeout_seconds=0.01)
    finally:
        if not manual_task.done():
            manual_task.cancel()
        await asyncio.gather(manual_task, return_exceptions=True)

    assert provider.abort_calls
    assert not (tmp_path / "state" / "cursors" / "notes.json").exists()
    assert "notes" not in personal_context._manual_fetch_tasks
    assert "notes" not in personal_context._fetch_running


@pytest.mark.asyncio
async def test_deactivate_runtime_waits_for_manual_round_and_stops_pipeline_after_it(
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
    pipeline = personal_context._pipeline_service
    assert isinstance(pipeline, _RunningPipeline)
    order: list[str] = []

    async def commit_run(*, run_id: str) -> None:
        del run_id
        order.append("fetch")

    async def stop_pipeline(*, timeout_seconds: float) -> None:
        del timeout_seconds
        order.append("pipeline")
        pipeline.running = False

    await personal_context.run_fetch(service_id="notes")
    manual_task = personal_context._manual_fetch_tasks["notes"]
    provider = _BlockingManualProvider.instances["notes"]
    provider.commit_run = commit_run  # type: ignore[method-assign]
    pipeline.stop = stop_pipeline  # type: ignore[method-assign]
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)
    deactivate_task = asyncio.create_task(personal_context.deactivate_runtime(timeout_seconds=1.0))

    try:
        await asyncio.sleep(0)
        assert not deactivate_task.done()
        assert pipeline.running is True
    finally:
        provider.release.set()
        await asyncio.gather(
            manual_task,
            deactivate_task,
            return_exceptions=True,
        )

    assert order == ["fetch", "pipeline"]
    assert personal_context._state == "STOPPED"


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


@pytest.mark.asyncio
async def test_cancelling_provider_retry_wait_stops_without_submit_or_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context, provider, cursor_path = await _local_retry_run(tmp_path)
    attempts = 0
    sleep_started = asyncio.Event()
    pipeline_events: list[str] = []

    def always_busy(_candidate: dict[str, object]) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        raise OSError(errno.EBUSY, "still busy")

    async def blocking_sleep(_delay: float) -> None:
        sleep_started.set()
        await asyncio.Event().wait()

    async def unexpected(*_args: object, **_kwargs: object) -> None:
        pipeline_events.append("called")

    monkeypatch.setattr(local_files, "_materialize_candidate", always_busy)
    monkeypatch.setattr(retry_module, "_sleep", blocking_sleep)
    monkeypatch.setattr(retry_module, "_jitter_seconds", lambda: 0.0)
    personal_context._submit_batch = unexpected  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = unexpected  # type: ignore[method-assign]
    personal_context._abort_pipeline_run = unexpected  # type: ignore[method-assign]

    task = asyncio.create_task(personal_context._run_fetch_once("notes", provider))
    await asyncio.wait_for(sleep_started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert attempts == 1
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
async def test_first_fetch_waits_for_interval_and_commits_atomic_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Provider.fetch_calls = 0
    _Provider.commit_calls = []
    _Provider.abort_calls = []
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _Provider)
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    personal_context._state = "RUNNING"
    personal_context._pipeline_service = type("Pipeline", (), {"is_running": lambda self: True})()
    submitted: list[FetchBatch] = []

    async def submit(_service_id: str, _run_id: str, _batch: FetchBatch) -> None:
        submitted.append(_batch)

    personal_context._submit_batch = submit  # type: ignore[assignment]
    await personal_context.start_fetch_service("notes")
    await asyncio.sleep(0.003)
    assert _Provider.fetch_calls == 0
    await asyncio.sleep(0.03)
    assert _Provider.fetch_calls >= 1
    assert submitted == []
    await personal_context.stop_fetch_service("notes", timeout_seconds=1)
    cursor = tmp_path / "state" / "cursors" / "notes.json"
    assert cursor.is_file()
    assert cursor.read_text(encoding="utf-8").find('"source_fingerprint"') >= 0


@pytest.mark.asyncio
async def test_scheduler_remains_alive_after_fetch_state_becomes_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted = asyncio.Event()

    class FailingProvider(_EmptyPreparedProvider):
        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            attempted.set()
            if False:
                yield FetchBatch(batch_id="unreachable")
            raise RuntimeError("controlled fetch failure")

    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "local_files",
        FailingProvider,
    )
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    personal_context._state = "RUNNING"
    personal_context._pipeline_service = _RunningPipeline()  # type: ignore[assignment]

    await personal_context.start_fetch_service("notes")
    scheduler = personal_context._fetch_tasks["notes"]
    try:
        await asyncio.wait_for(attempted.wait(), timeout=1.0)
        async with asyncio.timeout(1.0):
            while (  # noqa: ASYNC110 - the public snapshot transition is the behavior under test.
                await personal_context.snapshot()
            ).fetch_service_states["notes"] != "FAILED":
                await asyncio.sleep(0)

        assert not scheduler.done()
        assert personal_context._fetch_tasks["notes"] is scheduler
    finally:
        await personal_context.stop_fetch_service("notes", timeout_seconds=1.0)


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
async def test_cancelled_before_first_batch_is_enqueued_does_not_submit_pipeline_abort(tmp_path: Path) -> None:
    personal_context, provider = await _two_batch_run(tmp_path)
    personal_context._pipeline_queue = asyncio.Queue(maxsize=1)
    sentinel = object()
    await personal_context._pipeline_queue.put(sentinel)
    pipeline_abort_calls: list[tuple[str, str]] = []

    async def pipeline_abort(service_id: str, run_id: str) -> None:
        pipeline_abort_calls.append((service_id, run_id))

    personal_context._abort_pipeline_run = pipeline_abort  # type: ignore[method-assign]
    task = asyncio.create_task(personal_context._run_fetch_once("notes", provider))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=0.5)

    assert pipeline_abort_calls == []
    assert len(provider.abort_calls) == 1
    assert personal_context._read_cursor("notes") == {"n": 0}
    assert personal_context._pipeline_queue.get_nowait() is sentinel
    assert personal_context._pipeline_queue.empty()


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


@pytest.mark.asyncio
async def test_stop_timeout_keeps_uncancellable_task_for_follow_up_cleanup(tmp_path: Path) -> None:
    release = asyncio.Event()

    async def stubborn_task() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path))
    assert personal_context._config is not None
    personal_context._state = "RUNNING"
    task = asyncio.create_task(stubborn_task())
    await asyncio.sleep(0)
    personal_context._fetch_tasks["notes"] = task
    personal_context._fetch_stop_events["notes"] = asyncio.Event()
    personal_context._fetch_providers["notes"] = _Provider(personal_context._config.fetch_services[0], home=tmp_path)
    personal_context._fetch_states["notes"] = "RUNNING"

    with pytest.raises(Exception):
        await personal_context.stop_fetch_service("notes", timeout_seconds=0.01)
    assert personal_context._fetch_tasks["notes"] is task
    assert (await personal_context.snapshot()).fetch_service_states["notes"] == "FAILED"

    release.set()
    await personal_context.stop_fetch_service("notes", timeout_seconds=1)
    assert "notes" not in personal_context._fetch_tasks


@pytest.mark.asyncio
async def test_second_stop_cleans_fetch_task_cancelled_after_pipeline_abort(tmp_path: Path) -> None:
    personal_context, provider = await _two_batch_run(tmp_path)
    personal_context._state = "RUNNING"
    task = asyncio.create_task(personal_context._run_fetch_once("notes", provider))
    personal_context._fetch_tasks["notes"] = task
    personal_context._fetch_stop_events["notes"] = asyncio.Event()
    personal_context._fetch_providers["notes"] = provider
    personal_context._fetch_states["notes"] = "RUNNING"

    batch_event, batch_completion = await _next_pipeline_event(personal_context)
    assert batch_event[0] == "batch"

    with pytest.raises(Exception):
        await personal_context.stop_fetch_service("notes", timeout_seconds=0.01)
    assert personal_context._fetch_tasks["notes"] is task
    assert batch_completion.cancelled()

    abort_event, abort_completion = await asyncio.wait_for(_next_pipeline_event(personal_context), timeout=0.5)
    assert abort_event[:4] == ("abort", "notes", batch_event[2], None)
    abort_completion.set_result(None)
    done, pending = await asyncio.wait({task}, timeout=0.5)
    assert pending == set()
    assert done == {task}
    assert task.cancelled()
    assert len(provider.abort_calls) == 1
    assert personal_context._read_cursor("notes") == {"n": 0}

    await personal_context.stop_fetch_service("notes", timeout_seconds=1)
    assert "notes" not in personal_context._fetch_tasks


@pytest.mark.asyncio
async def test_failed_finish_keeps_old_context_cursor_and_source_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SingleBatchProvider(ContextFetchService):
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
            return tuple(_item_candidate(item) for item in self.batch.items)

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

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path, interval=3600))
    assert personal_context._config is not None
    service_config = personal_context._config.fetch_services[0]
    monkeypatch.setattr(personal_context_module, "uuid4", lambda: SimpleNamespace(hex="run"))
    await personal_context.activate_runtime()
    try:
        upsert = SingleBatchProvider(
            service_config,
            home=tmp_path,
            batch=FetchBatch(
                batch_id="upsert",
                items=(
                    RawChangeItem(
                        logical_id="notes/one",
                        revision_id="rev-1",
                        operation="upsert",
                        title="One",
                        content="Original body.",
                        original_ref="file:///notes/one",
                    ),
                ),
                next_cursor={"n": 1},
            ),
        )
        await personal_context._run_fetch_once("notes", upsert)
        source_metadata = next((tmp_path / "workspace" / "source-meta").glob("src_*.md"))
        old_page = next(
            path for path in (tmp_path / "workspace" / "context").rglob("*.md") if path.name != "description.md"
        )
        committed_cursor = personal_context._read_cursor("notes")
        assert committed_cursor is not None
        assert committed_cursor["n"] == 1
        assert len(committed_cursor["_selection"]["completed"]) == 1

        original_publish = context_pipeline._copy_and_publish_tree

        def fail_context_publish(candidate: Path, target: Path, *, skip_relative: str | None = None) -> set[str]:
            if target == tmp_path / "workspace" / "context":
                raise OSError("injected context publication failure")
            return original_publish(candidate, target, skip_relative=skip_relative)

        monkeypatch.setattr(context_pipeline, "_copy_and_publish_tree", fail_context_publish)
        update = SingleBatchProvider(
            service_config,
            home=tmp_path,
            batch=FetchBatch(
                batch_id="update",
                items=(
                    RawChangeItem(
                        logical_id="notes/one",
                        revision_id="rev-2",
                        operation="upsert",
                        title="One updated",
                        content="Updated body.",
                        original_ref="file:///notes/one",
                    ),
                ),
                next_cursor={"n": 2},
            ),
        )

        with pytest.raises(Exception):
            await personal_context._run_fetch_once("notes", update)

        assert personal_context._read_cursor("notes") == committed_cursor
        assert update.commit_calls == []
        assert len(update.abort_calls) == 1
        assert old_page.is_file()
        assert source_metadata.is_file()
        assert not (tmp_path / "workspace" / "source-proofs").exists()
    finally:
        await personal_context.deactivate_runtime(timeout_seconds=1)


@pytest.mark.asyncio
async def test_retry_replaces_failed_same_revision_context_without_persistent_source_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SingleBatchProvider(ContextFetchService):
        def __init__(
            self,
            config: PersonalContextFetchServiceConfig,
            *,
            home: Path,
            content: str,
            next_cursor: int,
        ) -> None:
            super().__init__(config, home=home)
            self.content = content
            self.next_cursor = next_cursor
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
            return (
                {
                    "stable_id": "notes/one",
                    "revision_id": "rev-1",
                    "candidate_time": "2026-08-25T00:00:00Z",
                    "resource_lane": "test",
                    "locator": "file:///notes/one",
                },
            )

        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(
                batch_id=f"batch-{self.next_cursor}",
                items=(
                    RawChangeItem(
                        logical_id="notes/one",
                        revision_id="rev-1",
                        operation="upsert",
                        title="One",
                        content=self.content,
                        original_ref="file:///notes/one",
                    ),
                ),
                next_cursor={"n": self.next_cursor},
            )

        async def commit_run(self, *, run_id: str) -> None:
            self.commit_calls.append(run_id)

        async def abort_run(self, *, run_id: str) -> None:
            self.abort_calls.append(run_id)

    class DirectModel:
        outputs: list[str] = []

        def __init__(self, **_kwargs: object) -> None:
            pass

        async def invoke(self, _messages: list[object]) -> str:
            return self.outputs.pop(0)

    def processing_output(markdown: str) -> str:
        return json.dumps({"summaries": [{"item_index": 0, "markdown": markdown}]})

    agent_calls = 0

    async def filesystem_agent(*, sandbox_path: Path, **_kwargs: object) -> str:
        nonlocal agent_calls
        agent_calls += 1
        relative = f"topics/page-{agent_calls}.md"
        page = sandbox_path / "context" / relative
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f"# Page {agent_calls}\n\nAgent body {agent_calls}. [[ref:0]]\n", encoding="utf-8")
        (page.parent / "description.md").write_text(
            f"# Topics\n\n- [Page {agent_calls}](page-{agent_calls}.md)\n",
            encoding="utf-8",
        )
        (sandbox_path / "context" / "description.md").write_text(
            "# Context\n\n- [Topics](topics/description.md)\n",
            encoding="utf-8",
        )
        return "done"

    config = PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": "agent",
            "model_client": {
                "client_provider": "OpenAI",
                "api_key": "secret",
                "api_base": "https://example.test",
            },
            "model_request": {"model": "test"},
            "fetch_services": [
                {
                    "service_id": "notes",
                    "provider": "local_files",
                    "enabled": True,
                    "interval_seconds": 3600,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(tmp_path)},
                    "credentials": {},
                }
            ],
        }
    )
    DirectModel.outputs = [
        processing_output("First processed body."),
        processing_output("Second processed body."),
    ]
    monkeypatch.setattr(context_pipeline, "Model", DirectModel)
    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", filesystem_agent)
    monkeypatch.setattr(personal_context_module, "uuid4", lambda: SimpleNamespace(hex="run"))

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(config)
    personal_context._write_cursor("notes", {"n": 0})
    assert personal_context._config is not None
    service_config = personal_context._config.fetch_services[0]
    await personal_context.activate_runtime()
    try:
        original_publish = context_pipeline._copy_and_publish_tree
        fail_context_once = True

        def publish_with_one_failure(candidate: Path, target: Path, *, skip_relative: str | None = None) -> set[str]:
            nonlocal fail_context_once
            if fail_context_once and target == tmp_path / "workspace" / "context":
                fail_context_once = False
                raise OSError("injected first context publication failure")
            return original_publish(candidate, target, skip_relative=skip_relative)

        monkeypatch.setattr(context_pipeline, "_copy_and_publish_tree", publish_with_one_failure)
        first = SingleBatchProvider(
            service_config,
            home=tmp_path,
            content="First raw body.",
            next_cursor=1,
        )
        with pytest.raises(Exception):
            await personal_context._run_fetch_once("notes", first)
        assert personal_context._read_cursor("notes") == {"n": 0}
        assert list((tmp_path / "workspace" / "source-meta").glob("src_*.md"))
        assert not (tmp_path / "workspace" / "source-proofs").exists()
        assert not list((tmp_path / "workspace" / "sandboxes").rglob("content.md"))

        second = SingleBatchProvider(
            service_config,
            home=tmp_path,
            content="Second raw body.",
            next_cursor=2,
        )
        await personal_context._run_fetch_once("notes", second)

        workspace = tmp_path / "workspace"
        page = workspace / "context" / "topics" / "page-2.md"
        assert "Agent body 2." in page.read_text(encoding="utf-8")
        assert not (workspace / "context" / "topics" / "page-1.md").exists()
        assert not (workspace / "source-proofs").exists()
        assert not list((workspace / "sandboxes").rglob("content.md"))
        committed_cursor = personal_context._read_cursor("notes")
        assert committed_cursor is not None
        assert committed_cursor["n"] == 2
        assert len(committed_cursor["_selection"]["completed"]) == 1
        assert second.commit_calls
        assert second.abort_calls == []
    finally:
        await personal_context.deactivate_runtime(timeout_seconds=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile,exhausted", [("agent", True), ("balanced", True), ("balanced", False)])
async def test_public_fetch_model_retry_reports_failure_or_commits_recovered_result(
    tmp_path: Path, profile: str, exhausted: bool,
) -> None:
    from openjiuwen.core.foundation.llm import (
        AssistantMessage, AssistantMessageChunk, Model, ModelClientConfig, ModelRequestConfig,
    )
    from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error
    from openjiuwen.harness.rails.model_anomaly_detection_rail import ModelAnomalyDetectionRail

    source_root = tmp_path / "notes"
    source_root.mkdir()
    (source_root / "note.md").write_text("# 材料\n\n这份材料记录了项目的进展。\n", encoding="utf-8")
    home = tmp_path / "personal-context"
    config = _manual_config(tmp_path).model_copy(update={
        "strategy_profile": profile,
        "model_client": ModelClientConfig(
            client_provider="OpenAI", api_key="mock", api_base="https://example.invalid/v1",
        ),
        "model_request": ModelRequestConfig(model="personal-context-unknown-model"),
    })
    calls = 0
    constructed = 0

    def response(messages):
        nonlocal calls
        calls += 1
        if exhausted or calls == 1:
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="request timed out")
        payload = json.loads(messages[0].content.split("\n", 1)[1])
        if "items" in payload:
            items = [
                {"item_index": item["item_index"], "summary": "材料记录了项目进展。",
                 "keywords": ["项目"], "page_title": "项目记录"}
                for item in payload["items"]
            ]
        else:
            items = [
                {"directory_id": item["directory_id"], "directory_title": "项目",
                 "directory_description": "本目录收录项目记录。"}
                for item in payload.get("directories", [payload])
            ]
        return AssistantMessage(content=json.dumps({"items": items}, ensure_ascii=False))

    def model_factory(**kwargs):
        nonlocal constructed
        constructed += 1
        model = Model(**kwargs)

        async def invoke(messages, **_kwargs):
            return response(messages)

        async def stream(messages, **_kwargs):
            yield AssistantMessageChunk(content=response(messages).content)

        model.invoke = invoke
        model.stream = stream
        return model

    personal_context = PersonalContext(
        home=home, model_factory=model_factory,
        model_retry_factory=lambda: ModelAnomalyDetectionRail(transient_base_delay_seconds=0),
    )
    await personal_context.set_configuration(config)
    await personal_context.activate_runtime()
    try:
        accepted = await personal_context.run_fetch(service_id="notes")
        await asyncio.wait_for(personal_context._manual_fetch_tasks["notes"], timeout=30)
        result = await personal_context.get_fetch_run_status("notes", run_id=accepted["runs"][0]["run_id"])
        pages = [path for path in (home / "workspace" / "context").rglob("*.md")
                 if path.name != "description.md"]
        assert constructed == 1
        if exhausted:
            assert result["run_state"] == "failed"
            assert result["item_errors"][0]["message"] == "PCS_ORGANIZATION_TIMEOUT"
            assert result["completed_items"] == 0 and result["failed_items"] == 1
            assert calls == 4
            assert pages == []
            selection = personal_context._read_cursor("notes")["_selection"]
            assert selection["completed"] == []
            assert len(selection["pending"]) == 1
            assert selection["failed"]["tokens"] == []
        else:
            assert result["run_state"] == "succeeded"
            assert result["last_error"] is None
            assert len(pages) == 1
            assert "材料记录了项目进展。" in pages[0].read_text(encoding="utf-8")
            assert personal_context._read_cursor("notes")["_selection"]["completed"]
            previous_calls = calls
            await personal_context.run_fetch(service_id="notes")
            await asyncio.wait_for(personal_context._manual_fetch_tasks["notes"], timeout=30)
            assert calls == previous_calls
    finally:
        await personal_context.deactivate_runtime(timeout_seconds=5)


@pytest.mark.asyncio
async def test_public_lifecycle_publishes_deduplicated_atomic_sources_without_source_content(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "user-input"
    source_root.mkdir()
    shared = source_root / "shared.md"
    distinct = source_root / "distinct.md"
    shared.write_text("# Shared\n\nSHARED_SOURCE_BODY_SENTINEL\n", encoding="utf-8")
    distinct.write_text("# Distinct\n\nDISTINCT_SOURCE_BODY_SENTINEL\n", encoding="utf-8")
    input_snapshot = {path.name: path.read_bytes() for path in source_root.iterdir()}
    home = tmp_path / "personal-context-home"
    config = PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": service_id,
                    "provider": "local_files",
                    "enabled": True,
                    "interval_seconds": 3600.0,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(source_root)},
                    "credentials": {},
                }
                for service_id in ("notes-a", "notes-b")
            ],
        }
    )
    personal_context = PersonalContext(home=home)
    await personal_context.set_configuration(config)
    await personal_context.activate_runtime()
    try:
        accepted = await personal_context.run_fetch()
        assert accepted["state"] == "accepted"
        assert accepted["service_ids"] == ["notes-a", "notes-b"]
        assert [item["service_id"] for item in accepted["runs"]] == ["notes-a", "notes-b"]
        for _attempt in range(500):
            status = await personal_context.snapshot()
            cursor_files = sorted((home / "state" / "cursors").glob("*.json"))
            runs = [
                await personal_context.get_fetch_run_status(item["service_id"], run_id=item["run_id"])
                for item in accepted["runs"]
            ]
            if (
                status.context_ready
                and len(cursor_files) == 2
                and status.fetch_service_states == {"notes-a": "RUNNING", "notes-b": "RUNNING"}
                and all(run["run_state"] == "succeeded" for run in runs)
            ):
                break
            assert status.fetch_service_errors == {}
            await asyncio.sleep(0.01)
        else:
            pytest.fail(
                f"public PersonalContext fetch lifecycle did not finish: status={status!r}, cursors={cursor_files!r}"
            )

        expected_source_ids = {
            source_id_for_locator(str(shared.resolve())),
            source_id_for_locator(str(distinct.resolve())),
        }
        source_files = sorted((home / "workspace" / "source-meta").glob("src_*.md"))
        assert {path.stem for path in source_files} == expected_source_ids
        assert len(source_files) == 2
        for source_file in source_files:
            metadata = read_source_metadata(source_file)
            assert metadata["locator"] in {str(shared.resolve()), str(distinct.resolve())}
            source_markdown = source_file.read_text(encoding="utf-8")
            assert "SHARED_SOURCE_BODY_SENTINEL" not in source_markdown
            assert "DISTINCT_SOURCE_BODY_SENTINEL" not in source_markdown

        context_root = home / "workspace" / "context"
        context_files = sorted(path for path in context_root.rglob("*.md") if path.is_file())
        assert context_files
        for context_file in context_files:
            text = context_file.read_text(encoding="utf-8")
            assert "[[ref:" not in text
            assert "Source / Evidence" not in text
            assert "personal_context_logical_ids" not in text
            assert not text.startswith("---\n")

        graph = await personal_context.get_graph()
        nodes = {str(node["id"]): node for node in graph["nodes"]}
        edges = [(str(edge["source"]), str(edge["target"]), str(edge["kind"])) for edge in graph["edges"]]
        assert graph["context_ready"] is True
        assert all(node["kind"] in {"directory", "document"} for node in nodes.values())
        assert all(not node_id.startswith("source:") for node_id in nodes)
        assert all(kind in {"contains", "references"} for _source, _target, kind in edges)
        assert all(not source.startswith("source:") and not target.startswith("source:") for source, target, _ in edges)

        context_markdown = "\n".join(path.read_text(encoding="utf-8") for path in context_files)
        assert all(source_id in context_markdown for source_id in expected_source_ids)

        for source_id in expected_source_ids:
            detail = await personal_context.get_source(source_id)
            assert detail["source_id"] == source_id
            assert detail["locator"] in {str(shared.resolve()), str(distinct.resolve())}
            assert "markdown" not in detail

        cursor_files = sorted((home / "state" / "cursors").glob("*.json"))
        assert {path.stem for path in cursor_files} == {"notes-a", "notes-b"}
        assert all(
            json.loads(path.read_text(encoding="utf-8"))["cursor"]["_selection"]["completed"] for path in cursor_files
        )
        from openjiuwen.harness.personal_context.context_capacity import maintain_capacity
        from openjiuwen.harness.personal_context.context_retirement import is_sandbox_active

        lease_files = list((home / "state" / "context-sandboxes").glob("*.lock"))
        assert all(re.fullmatch(r"[0-9a-f]{64}-[0-9a-f]{32}", path.stem) for path in lease_files)
        assert all(not is_sandbox_active(home, path.stem) for path in lease_files)
        released_lease_paths = {path.relative_to(home).as_posix() for path in lease_files}
        # The run has finished. An independent maintenance pass can now remove
        # private arrangement copies, even if the collection's own budget expired.
        await asyncio.to_thread(maintain_capacity, home, limit_bytes=100_000_000)
        persistent_files = {path.relative_to(home).as_posix() for path in home.rglob("*") if path.is_file()}
        assert all(
            path.startswith(("workspace/context/", "workspace/source-meta/", "state/cursors/", "state/run-history/",
                             "state/run-token-usage/"))
            or path in {
                "state/context_usage.json", "state/context_levels.json", "state/context_usage.lock", "state/context_update.lock",
                "state/context_arrange.lock", "state/context_priority.lock", "state/context_sandbox_registry.lock",
                "state/context_sandbox_cleanup.lock",
            }
            or path in released_lease_paths
            for path in persistent_files
        )
        assert not list((home / "workspace" / "sandboxes").rglob("*"))
        assert not (home / "workspace" / "source-proofs").exists()
        assert not (home / "materialized-sources").exists()
        assert not any(
            path.name in {"content.md", "context-document.md", "blocks.jsonl", "manifest.json"}
            for path in home.rglob("*")
        )
        assert {path.name: path.read_bytes() for path in source_root.iterdir()} == input_snapshot
    finally:
        await personal_context.deactivate_runtime(timeout_seconds=5)


class _PartialStopProvider(ContextFetchService):
    instances: dict[str, "_PartialStopProvider"] = {}

    def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
        super().__init__(config, home=home)
        self.commit_calls: list[str] = []
        self.abort_calls: list[str] = []
        self.batches = (
            FetchBatch(batch_id="partial-1", items=(_run_item(1),), next_cursor={"n": 1}),
            FetchBatch(batch_id="partial-2", items=(_run_item(2),), next_cursor={"n": 2}),
        )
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
        return (_run_candidate(1), _run_candidate(2))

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


def test_stop_fetch_run_total_budget_is_sixty_seconds() -> None:
    assert personal_context_module._STOP_FINALIZE_TIMEOUT_SECONDS == 60.0
    assert personal_context_module._PIPELINE_CANCEL_GRACE_SECONDS == 5.0


@pytest.mark.asyncio
async def test_stop_fetch_run_keeps_completed_batch_and_discards_inflight_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _PartialStopProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _PartialStopProvider)
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    personal_context._write_cursor("notes", {"n": 0})
    second_entered = asyncio.Event()
    calls: list[tuple[str, str]] = []
    batch_calls: dict[str, int] = {}

    async def submit(
        _service_id: str,
        _run_id: str,
        batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        if enqueued is not None:
            enqueued.set()
        batch_calls[batch.batch_id] = batch_calls.get(batch.batch_id, 0) + 1
        calls.append(("batch", batch.batch_id))
        if batch.batch_id == "partial-2":
            second_entered.set()
            await asyncio.Event().wait()

    async def retain(_service_id: str, _run_id: str) -> None:
        calls.append(("retain", "run"))

    async def rollback(_service_id: str, _run_id: str) -> None:
        calls.append(("rollback", "run"))

    personal_context._submit_batch = submit  # type: ignore[method-assign]
    personal_context._retain_pipeline_run = retain  # type: ignore[attr-defined,method-assign]
    personal_context._rollback_pipeline_run = rollback  # type: ignore[method-assign]

    await personal_context.run_fetch(service_id="notes")
    await asyncio.wait_for(second_entered.wait(), timeout=1.0)
    await personal_context.stop_fetch_run("notes")

    provider = _PartialStopProvider.instances["notes"]
    assert calls == [
        ("batch", "partial-1"),
        ("batch", "partial-2"),
        ("retain", "run"),
    ]
    assert batch_calls == {"partial-1": 1, "partial-2": 1}
    assert len(provider.commit_calls) == 1
    assert provider.abort_calls == []
    cursor = personal_context._read_cursor("notes")
    assert cursor is not None
    assert cursor["n"] == 1
    assert [item["stable_id"] for item in cursor["_selection"]["completed"]] == ["item-1"]
    progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert (progress["run_state"], progress["completed_items"], progress["progress_percent"]) == (
        "cancelled",
        1,
        12,
    )
    assert personal_context._config is not None
    assert personal_context._config.fetch_services[0].enabled is True
    assert "notes" not in personal_context._fetch_running

    await personal_context.stop_fetch_run("notes")


@pytest.mark.asyncio
async def test_stop_timeout_during_retain_fences_late_cursor_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _PartialStopProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _PartialStopProvider)
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    personal_context._write_cursor("notes", {"n": 0})
    before = (tmp_path / "state" / "cursors" / "notes.json").read_bytes()
    second_entered = asyncio.Event()
    retain_entered = asyncio.Event()
    release_retain = asyncio.Event()

    async def submit(
        _service_id: str,
        _run_id: str,
        batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        if enqueued is not None:
            enqueued.set()
        if batch.batch_id == "partial-2":
            second_entered.set()
            await asyncio.Event().wait()

    async def retain(_service_id: str, _run_id: str) -> None:
        retain_entered.set()
        await release_retain.wait()

    async def no_op(_service_id: str, _run_id: str) -> None:
        return None

    personal_context._submit_batch = submit  # type: ignore[method-assign]
    personal_context._retain_pipeline_run = retain  # type: ignore[method-assign]
    personal_context._rollback_pipeline_run = no_op  # type: ignore[method-assign]
    personal_context._cancel_pipeline_run = no_op  # type: ignore[method-assign]
    monkeypatch.setattr(personal_context_module, "_STOP_FINALIZE_TIMEOUT_SECONDS", 0.05)

    await personal_context.run_fetch(service_id="notes")
    await asyncio.wait_for(second_entered.wait(), timeout=1)
    task = personal_context._active_fetch_run_tasks["notes"]
    try:
        with pytest.raises(BaseError, match="stage=retain_pipeline"):
            await personal_context.stop_fetch_run("notes")
        await asyncio.wait_for(retain_entered.wait(), timeout=1)
        assert (await personal_context.snapshot()).fetch_run_progress["notes"]["run_state"] == "failed"
    finally:
        release_retain.set()
        await asyncio.wait_for(task, timeout=1)

    progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert progress["run_state"] == "failed"
    assert "stage=retain_pipeline" in progress["last_error"]
    assert personal_context._read_run_history("notes")[0]["run_state"] == "failed"
    assert (tmp_path / "state" / "cursors" / "notes.json").read_bytes() == before
    assert _PartialStopProvider.instances["notes"].commit_calls == []


@pytest.mark.asyncio
async def test_stop_fetch_run_before_first_completed_batch_preserves_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    personal_context._write_cursor("notes", {"n": 0})
    cursor_path = tmp_path / "state" / "cursors" / "notes.json"
    before = cursor_path.read_bytes()

    await personal_context.run_fetch(service_id="notes")
    provider = _BlockingManualProvider.instances["notes"]
    await asyncio.wait_for(provider.started.wait(), timeout=1.0)
    await personal_context.stop_fetch_run("notes")

    assert len(provider.abort_calls) == 1
    assert provider.commit_calls == []
    assert cursor_path.read_bytes() == before
    progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert progress["run_state"] == "cancelled"
    assert progress["completed_items"] == 0


@pytest.mark.asyncio
async def test_stop_fetch_run_immediately_after_acceptance_reports_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))

    await personal_context.run_fetch(service_id="notes")
    await personal_context.stop_fetch_run("notes")

    progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert progress["run_state"] == "cancelled"
    assert progress["completed_items"] == 0
    assert "notes" not in personal_context._active_fetch_run_tasks


@pytest.mark.asyncio
async def test_stop_fetch_run_timeout_never_leaves_stopping_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    release = asyncio.Event()
    started = asyncio.Event()
    cancellation_seen = asyncio.Event()

    async def stubborn_run() -> None:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await release.wait()

    task = asyncio.create_task(stubborn_run())
    await started.wait()
    run_id = "a" * 32
    personal_context._active_fetch_run_tasks["notes"] = task
    personal_context._active_fetch_run_stop_events["notes"] = asyncio.Event()
    personal_context._fetch_run_identity["notes"] = {
        "run_id": run_id,
        "started_at": "2026-09-14T00:00:00Z",
        "finished_at": None,
    }
    personal_context._fetch_run_progress["notes"] = personal_context_module._fetch_run_status(
        "notes",
        run_state="running",
        total_items=20,
        completed_items=20,
        phase="organizing",
    )
    personal_context._fetch_states["notes"] = "RUNNING"
    monkeypatch.setattr(personal_context_module, "_PIPELINE_CANCEL_GRACE_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(personal_context_module, "_STOP_FINALIZE_TIMEOUT_SECONDS", 0.05, raising=False)

    async def ignore_pipeline_cancel(_service_id: str, _run_id: str) -> None:
        await asyncio.Event().wait()

    personal_context._cancel_pipeline_run = ignore_pipeline_cancel  # type: ignore[method-assign]
    try:
        with pytest.raises(BaseError, match="stage=cancel_requested"):
            await asyncio.wait_for(personal_context.stop_fetch_run("notes"), timeout=0.5)
        await asyncio.wait_for(cancellation_seen.wait(), timeout=0.1)
        progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
        assert progress["run_state"] == "failed"
        assert "stage=cancel_requested" in progress["last_error"]
        assert progress["progress_percent"] == 25
        assert personal_context._fetch_states["notes"] == "FAILED"
        assert "pipeline cancellation grace exceeded" in caplog.text
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=1)


def test_runtime_timeout_message_has_no_missing_template_parameter() -> None:
    error = personal_context_module._error(
        personal_context_module.StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT,
        "fetch run stop finalization timed out",
    )

    assert "fetch run stop finalization timed out" in str(error)
    assert "<missing:" not in str(error)


@pytest.mark.asyncio
async def test_stop_fetch_run_does_not_block_accepting_another_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(tmp_path, services={"a": True, "b": True}),
    )
    release = asyncio.Event()
    cancellation_seen = asyncio.Event()
    pipeline_cancel_started = asyncio.Event()
    pipeline_cancel_release = asyncio.Event()

    async def stubborn_run() -> None:
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await release.wait()

    async def stalled_pipeline_cancel(_service_id: str, _run_id: str) -> None:
        pipeline_cancel_started.set()
        await pipeline_cancel_release.wait()

    task = asyncio.create_task(stubborn_run())
    run_id = "a" * 32
    personal_context._active_fetch_run_tasks["a"] = task
    personal_context._active_fetch_run_stop_events["a"] = asyncio.Event()
    personal_context._fetch_run_identity["a"] = {
        "run_id": run_id,
        "started_at": "2026-09-14T00:00:00Z",
        "finished_at": None,
    }
    personal_context._fetch_run_progress["a"] = personal_context_module._fetch_run_status(
        "a",
        run_state="running",
        total_items=10,
        completed_items=5,
        phase="processing",
    )
    personal_context._fetch_states["a"] = "RUNNING"
    personal_context._cancel_pipeline_run = stalled_pipeline_cancel  # type: ignore[method-assign]
    stop_task = asyncio.create_task(personal_context.stop_fetch_run("a"))

    try:
        await asyncio.wait_for(cancellation_seen.wait(), timeout=1)
        await asyncio.wait_for(pipeline_cancel_started.wait(), timeout=1)
        accepted = await asyncio.wait_for(personal_context.run_fetch(service_id="b"), timeout=0.2)
        assert accepted["state"] == "accepted"
        assert accepted["service_ids"] == ["b"]
        assert not stop_task.done()
        await asyncio.wait_for(_BlockingManualProvider.instances["b"].started.wait(), timeout=1)
    finally:
        release.set()
        pipeline_cancel_release.set()
        provider = _BlockingManualProvider.instances.get("b")
        if provider is not None:
            provider.release.set()
        await asyncio.gather(
            stop_task,
            *personal_context._manual_fetch_tasks.values(),
            return_exceptions=True,
        )


@pytest.mark.asyncio
async def test_timed_out_run_cannot_commit_after_provider_ignores_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubbornProvider(ContextFetchService):
        instance: "StubbornProvider | None" = None

        def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
            super().__init__(config, home=home)
            self.started = asyncio.Event()
            self.cancelled = asyncio.Event()
            self.release = asyncio.Event()
            self.commit_calls: list[str] = []
            self.abort_calls: list[str] = []
            type(self).instance = self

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
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                await self.release.wait()
            yield FetchBatch(batch_id="late", items=(_run_item(1),), next_cursor={"n": 1})

        async def commit_run(self, *, run_id: str) -> None:
            self.commit_calls.append(run_id)

        async def abort_run(self, *, run_id: str) -> None:
            self.abort_calls.append(run_id)

    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", StubbornProvider)
    monkeypatch.setattr(personal_context_module, "_PIPELINE_CANCEL_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(personal_context_module, "_STOP_FINALIZE_TIMEOUT_SECONDS", 0.05)
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))

    async def no_op(*_args: object, **_kwargs: object) -> None:
        return None

    personal_context._submit_batch = no_op  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = no_op  # type: ignore[method-assign]
    personal_context._abort_pipeline_run = no_op  # type: ignore[method-assign]
    personal_context._cancel_pipeline_run = no_op  # type: ignore[method-assign]
    await personal_context.run_fetch(service_id="notes")
    provider = StubbornProvider.instance
    assert provider is not None
    await asyncio.wait_for(provider.started.wait(), timeout=1)

    with pytest.raises(BaseError):
        await personal_context.stop_fetch_run("notes")
    await asyncio.wait_for(provider.cancelled.wait(), timeout=0.1)
    provider.release.set()
    await asyncio.wait_for(personal_context._manual_fetch_tasks["notes"], timeout=1)

    assert provider.commit_calls == []
    assert len(provider.abort_calls) == 1
    assert personal_context._read_cursor("notes") is None
    progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert progress["run_state"] == "failed"


@pytest.mark.asyncio
async def test_stop_fetch_run_keeps_scheduler_and_allows_its_next_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ScheduledProvider(_EmptyPreparedProvider):
        instance: "ScheduledProvider | None" = None

        def __init__(self, config: PersonalContextFetchServiceConfig, *, home: Path) -> None:
            super().__init__(config, home=home)
            self.prepare_calls = 0
            self.first_started = asyncio.Event()
            self.second_started = asyncio.Event()
            self.abort_calls: list[str] = []
            type(self).instance = self

        async def prepare_run(
            self,
            *,
            run_id: str,
            run_started_at: datetime,
            cursor: dict[str, object] | None,
            include_failed: bool = False,
        ) -> tuple[dict[str, object], ...]:
            del run_id, run_started_at, cursor, include_failed
            self.prepare_calls += 1
            if self.prepare_calls == 1:
                self.first_started.set()
                await asyncio.Event().wait()
            self.second_started.set()
            return ()

        async def fetch(
            self,
            *,
            run_id: str,
            cursor: dict[str, object] | None,
            candidates: tuple[dict[str, object], ...],
        ):
            del run_id, cursor, candidates
            yield FetchBatch(
                batch_id=f"scheduled-{self.prepare_calls}",
                items=(),
                next_cursor={"round": self.prepare_calls},
            )

        async def abort_run(self, *, run_id: str) -> None:
            self.abort_calls.append(run_id)

    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", ScheduledProvider)
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path, interval=0.01))
    personal_context._state = "RUNNING"
    personal_context._pipeline_service = _RunningPipeline()  # type: ignore[assignment]

    await personal_context.start_fetch_service("notes")
    scheduler = personal_context._fetch_tasks["notes"]
    provider = ScheduledProvider.instance
    assert provider is not None
    try:
        await asyncio.wait_for(provider.first_started.wait(), timeout=1.0)
        await personal_context.stop_fetch_run("notes")
        assert not scheduler.done()
        assert personal_context._fetch_tasks["notes"] is scheduler
        assert personal_context._config is not None
        assert personal_context._config.fetch_services[0].enabled is True
        await asyncio.wait_for(provider.second_started.wait(), timeout=1.0)
        assert provider.prepare_calls >= 2
    finally:
        personal_context._fetch_stop_events["notes"].set()
        scheduler.cancel()
        await asyncio.gather(scheduler, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_fetch_run_isolated_to_one_run_all_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    personal_context = await _ready_manual_personal_context(
        tmp_path,
        _manual_config(tmp_path, services={"a": True, "b": True}),
    )

    await personal_context.run_fetch()
    first = _BlockingManualProvider.instances["a"]
    second = _BlockingManualProvider.instances["b"]
    await asyncio.wait_for(first.started.wait(), timeout=1.0)
    await asyncio.wait_for(second.started.wait(), timeout=1.0)

    await personal_context.stop_fetch_run("a")
    assert "a" not in personal_context._fetch_running
    assert "b" in personal_context._fetch_running
    assert not personal_context._active_fetch_run_tasks["b"].done()

    second.release.set()
    await asyncio.wait_for(personal_context._manual_fetch_tasks["b"], timeout=1.0)
    assert len(second.commit_calls) == 1


@pytest.mark.asyncio
async def test_stop_fetch_run_cancels_finish_and_retains_completed_batches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _PartialStopProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _PartialStopProvider)
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    finish_entered = asyncio.Event()
    finish_release = asyncio.Event()
    finish_cancelled = asyncio.Event()
    finish_calls = 0
    cancel_calls = 0
    retain_calls = 0

    async def submit(
        _service_id: str,
        _run_id: str,
        _batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        if enqueued is not None:
            enqueued.set()

    async def finish(_service_id: str, _run_id: str) -> None:
        nonlocal finish_calls
        finish_calls += 1
        finish_entered.set()
        try:
            await finish_release.wait()
        except asyncio.CancelledError:
            finish_cancelled.set()
            raise

    async def cancel(_service_id: str, _run_id: str) -> None:
        nonlocal cancel_calls
        cancel_calls += 1

    async def retain(_service_id: str, _run_id: str) -> None:
        nonlocal retain_calls
        retain_calls += 1

    async def rollback(_service_id: str, _run_id: str) -> None:
        return None

    personal_context._submit_batch = submit  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = finish  # type: ignore[method-assign]
    personal_context._cancel_pipeline_run = cancel  # type: ignore[attr-defined,method-assign]
    personal_context._retain_pipeline_run = retain  # type: ignore[attr-defined,method-assign]
    personal_context._rollback_pipeline_run = rollback  # type: ignore[method-assign]

    await personal_context.run_fetch(service_id="notes")
    await asyncio.wait_for(finish_entered.wait(), timeout=1.0)
    stop_task = asyncio.create_task(personal_context.stop_fetch_run("notes"))
    try:
        await asyncio.wait_for(asyncio.shield(stop_task), timeout=0.5)
    finally:
        finish_release.set()
        if not stop_task.done():
            await asyncio.wait_for(stop_task, timeout=1.0)

    provider = _PartialStopProvider.instances["notes"]
    assert finish_calls == 1
    assert cancel_calls == 1
    assert retain_calls == 1
    assert finish_cancelled.is_set()
    assert len(provider.commit_calls) == 1
    assert provider.abort_calls == []
    cursor = personal_context._read_cursor("notes")
    assert cursor is not None
    assert cursor["n"] == 2
    progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert (progress["run_state"], progress["completed_items"], progress["progress_percent"]) == (
        "cancelled",
        2,
        25,
    )


@pytest.mark.asyncio
async def test_stop_fetch_run_partial_publish_failure_keeps_old_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _PartialStopProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _PartialStopProvider)
    personal_context = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    personal_context._write_cursor("notes", {"n": 0})
    cursor_path = tmp_path / "state" / "cursors" / "notes.json"
    before = cursor_path.read_bytes()
    second_entered = asyncio.Event()

    async def submit(
        _service_id: str,
        _run_id: str,
        batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        if enqueued is not None:
            enqueued.set()
        if batch.batch_id == "partial-2":
            second_entered.set()
            await asyncio.Event().wait()

    async def no_op(*_args: object) -> None:
        return None

    async def fail_retain(*_args: object) -> None:
        raise RuntimeError("retain failed")

    personal_context._submit_batch = submit  # type: ignore[method-assign]
    personal_context._finish_pipeline_run = no_op  # type: ignore[method-assign]
    personal_context._abort_pipeline_run = no_op  # type: ignore[method-assign]
    personal_context._rollback_pipeline_run = no_op  # type: ignore[method-assign]
    personal_context._retain_pipeline_run = fail_retain  # type: ignore[method-assign]

    await personal_context.run_fetch(service_id="notes")
    await asyncio.wait_for(second_entered.wait(), timeout=1.0)
    with pytest.raises(Exception):
        await personal_context.stop_fetch_run("notes")

    provider = _PartialStopProvider.instances["notes"]
    assert provider.commit_calls == []
    assert len(provider.abort_calls) == 1
    assert cursor_path.read_bytes() == before
    progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
    assert progress["run_state"] == "failed"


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


def _original_run_records(records):
    """Compare original history fields independently of optional background usage loading."""
    return [{key: value for key, value in record.items() if key != "token_usage"} for record in records]


@pytest.mark.asyncio
async def test_retained_run_history_acceptance_retention_restart_and_active_slot(tmp_path, monkeypatch):
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    config = _manual_config(tmp_path)
    core = await _ready_manual_personal_context(tmp_path, config)
    run_ids = []
    for _ in range(7):
        accepted = await core.run_fetch(service_id="notes")
        run_id = accepted["runs"][0]["run_id"]
        run_ids.append(run_id)
        active = await core.get_fetch_run_status("notes", run_id=run_id)
        assert active["run_state"] == "running"
        assert active["finished_at"] is None
        await _finish_manual_tasks(core, ("notes",))
        finished = await core.get_fetch_run_status("notes", run_id=run_id)
        assert finished["run_state"] == "succeeded"
        assert finished["progress_percent"] == 100
        assert finished["completed_items"] == finished["total_items"] == 0
        assert finished["finished_at"] >= finished["started_at"]
        assert _BlockingManualProvider.instances["notes"].commit_calls == [run_id]
    assert len(set(run_ids)) == 7
    retained = await core.get_fetch_run_status("notes")
    assert [run["run_id"] for run in retained["runs"]] == run_ids[-5:][::-1]
    with pytest.raises(Exception, match="not found|expired"):
        await core.get_fetch_run_status("notes", run_id=run_ids[0])
    restored = PersonalContext(home=tmp_path)
    await restored.set_configuration(config)
    assert _original_run_records((await restored.get_fetch_run_status("notes"))["runs"]) == _original_run_records(
        retained["runs"]
    )
    accepted = await core.run_fetch(service_id="notes")
    assert len((await core.get_fetch_run_status("notes"))["runs"]) == 6
    await _finish_manual_tasks(core, ("notes",))
    assert len((await core.get_fetch_run_status("notes"))["runs"]) == 5
    assert accepted["runs"][0]["run_id"] != run_ids[-1]


@pytest.mark.asyncio
async def test_retained_run_history_failure_cancel_and_query_validation(tmp_path, monkeypatch):
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    core = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    for fail in (True, False):
        accepted = await core.run_fetch(service_id="notes")
        run_id = accepted["runs"][0]["run_id"]
        provider = _BlockingManualProvider.instances["notes"]
        await provider.started.wait()
        if fail:
            provider.fail = True
            await _finish_manual_tasks(core, ("notes",))
        else:
            await core.stop_fetch_run("notes")
            await asyncio.gather(*core._manual_fetch_tasks.values())
        result = await core.get_fetch_run_status("notes", run_id=run_id)
        assert result["run_state"] == ("failed" if fail else "cancelled")
        assert result["finished_at"] is not None
    for kwargs in ({"run_id": "abc"}, {"service_id": "notes", "run_id": ""}, {"service_id": "unknown"}):
        with pytest.raises(Exception):
            await core.get_fetch_run_status(**kwargs)
    group = await core.get_fetch_run_status()
    assert group["services"][0]["service_id"] == "notes"
    assert len(group["services"][0]["runs"]) == 2


@pytest.mark.asyncio
async def test_retained_run_history_stop_before_worker_starts(tmp_path, monkeypatch):
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    core = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    accepted = await core.run_fetch(service_id="notes")
    await core.stop_fetch_run("notes")
    record = await core.get_fetch_run_status("notes", run_id=accepted["runs"][0]["run_id"])
    assert record["run_state"] == "cancelled"
    assert record["finished_at"] is not None
    restored = PersonalContext(home=tmp_path)
    await restored.set_configuration(_manual_config(tmp_path))
    assert _original_run_records((await restored.get_fetch_run_status("notes"))["runs"]) == _original_run_records([record])


@pytest.mark.asyncio
async def test_retained_run_history_reconfigure_remove_restore_and_atomic_failure(tmp_path, monkeypatch):
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    core = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    accepted = await core.run_fetch(service_id="notes")
    await _finish_manual_tasks(core, ("notes",))
    record = await core.get_fetch_run_status("notes", run_id=accepted["runs"][0]["run_id"])
    restored = PersonalContext(home=tmp_path)
    await restored.set_configuration(_manual_config(tmp_path, collection_enabled=False))
    assert _original_run_records((await restored.get_fetch_run_status("notes"))["runs"]) == _original_run_records([record])
    backup = restored.remove_fetch_run_history("notes")
    assert (await restored.get_fetch_run_status("notes"))["runs"] == []
    restored.restore_fetch_run_history("notes", backup)
    assert _original_run_records((await restored.get_fetch_run_status("notes"))["runs"]) == _original_run_records([record])
    history_path = tmp_path / "state" / "run-history" / "notes.json"
    original = history_path.read_bytes()

    def fail_replace(*args):
        raise OSError("injected replace failure")

    monkeypatch.setattr(personal_context_module.os, "replace", fail_replace)
    with pytest.raises(Exception, match="history write failed"):
        restored._write_run_history("notes", [])
    assert history_path.read_bytes() == original
    assert list(history_path.parent.glob(".notes.json.*")) == []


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


@pytest.mark.asyncio
async def test_retained_run_history_stop_during_result_write_keeps_success(tmp_path, monkeypatch):
    import threading

    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    core = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    writing = threading.Event()
    release = threading.Event()
    original_write = core._write_run_history

    def blocked_write(service_id, records):
        writing.set()
        assert release.wait(3)
        original_write(service_id, records)

    monkeypatch.setattr(core, "_write_run_history", blocked_write)
    accepted = await core.run_fetch(service_id="notes")
    provider = _BlockingManualProvider.instances["notes"]
    await provider.started.wait()
    provider.release.set()
    assert await asyncio.to_thread(writing.wait, 3)
    stop_task = asyncio.create_task(core.stop_fetch_run("notes"))
    await asyncio.sleep(0)
    progress = (await core.snapshot()).fetch_run_progress["notes"]
    release.set()
    await stop_task
    await asyncio.gather(*core._manual_fetch_tasks.values())
    assert progress["run_state"] == "succeeded"
    result = await core.get_fetch_run_status("notes", run_id=accepted["runs"][0]["run_id"])
    assert result["run_state"] == "succeeded"


@pytest.mark.asyncio
async def test_stop_timeout_during_history_write_keeps_failed_history(tmp_path, monkeypatch):
    import threading

    _BlockingManualProvider.instances = {}
    monkeypatch.setitem(personal_context_module._PROVIDER_TYPES, "local_files", _BlockingManualProvider)
    core = await _ready_manual_personal_context(tmp_path, _manual_config(tmp_path))
    writing = threading.Event()
    release = threading.Event()
    original_write = core._write_run_history

    def blocked_write(service_id, records):
        writing.set()
        assert release.wait(3)
        original_write(service_id, records)

    monkeypatch.setattr(core, "_write_run_history", blocked_write)
    monkeypatch.setattr(personal_context_module, "_STOP_FINALIZE_TIMEOUT_SECONDS", 0.05)
    await core.run_fetch(service_id="notes")
    provider = _BlockingManualProvider.instances["notes"]
    await asyncio.wait_for(provider.started.wait(), timeout=1)
    core._fetch_run_results["notes"] = {
        "created_node_count": 3, "updated_node_count": 1, "no_new_content": False,
    }
    task = core._active_fetch_run_tasks["notes"]
    stop_task = asyncio.create_task(core.stop_fetch_run("notes"))
    try:
        assert await asyncio.to_thread(writing.wait, 1)
        with pytest.raises(BaseError, match="stage=history_write"):
            await asyncio.wait_for(stop_task, timeout=1)
        progress = (await core.snapshot()).fetch_run_progress["notes"]
        assert progress["run_state"] == "failed"
        assert progress["created_node_count"] == 3
        assert progress["updated_node_count"] == 1
        assert progress["no_new_content"] is False
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=1)

    history = core._read_run_history("notes")[0]
    assert history["run_state"] == "failed"
    assert history["created_node_count"] == progress["created_node_count"]
    assert history["updated_node_count"] == progress["updated_node_count"]


@pytest.mark.asyncio
async def test_report_pipeline_phase_never_moves_percent_backwards(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(tmp_path, interval=3600))
    await personal_context.activate_runtime()
    try:
        pipeline = personal_context._pipeline_service
        assert pipeline is not None
        report = pipeline._progress_callback
        assert report is not None
        personal_context._fetch_run_identity["notes"] = {"run_id": "run-1"}
        personal_context._fetch_run_progress["notes"] = personal_context_module._fetch_run_status(
            "notes",
            run_state="running",
            total_items=20,
            completed_items=20,
            phase="organizing",
        )

        report("notes", "run-1", "organizing", 60)
        progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
        assert progress["progress_percent"] == 60

        # Profile fallback replays lower milestones; the bar must not regress.
        report("notes", "run-1", "organizing", 30)
        progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
        assert progress["progress_percent"] == 60

        report("notes", "run-1", "organizing", 85)
        progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
        assert progress["progress_percent"] == 85

        # Stale run ids are still ignored entirely.
        report("notes", "run-other", "organizing", 99)
        progress = (await personal_context.snapshot()).fetch_run_progress["notes"]
        assert progress["progress_percent"] == 85
    finally:
        await personal_context.deactivate_runtime(timeout_seconds=1)
