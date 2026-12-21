from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import personal_context as personal_context_module
from openjiuwen.harness.personal_context.config import PersonalContextConfig, PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.gitcode import GitCodeFetchService
from openjiuwen.harness.personal_context.models import FetchBatch
from openjiuwen.harness.personal_context.personal_context import PersonalContext
from tests.unit_tests.harness.personal_context.personal_context_fetch_runtime_helpers import (
    _EmptyPreparedProvider,
    _manual_config,
    _run_candidate,
    _run_item,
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


def test_gitcode_provider_is_registered_in_the_exact_nine_provider_factory(tmp_path: Path) -> None:
    assert set(personal_context_module._PROVIDER_TYPES) == {
        "local_files",
        "github",
        "gitcode",
        "feishu",
        "browser_bookmarks",
        "zhihu_reader",
        "toutiao_reader",
        "bilibili",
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
