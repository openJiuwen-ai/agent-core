from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from datetime import datetime, timedelta, timezone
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


@pytest.mark.asyncio
async def test_update_fetch_service_config_time_range_change_rebuilds_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "github",
        _BlockingManualProvider,
    )
    original = _repository_runtime_config(token="demo-token")
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    old_provider = _BlockingManualProvider(original.fetch_services[0], home=tmp_path)
    personal_context._fetch_providers["github-main"] = old_provider

    updated = original.fetch_services[0].model_copy(
        update={"time_range": {"mode": "recent", "recent_days": 90}}
    )

    await personal_context._update_fetch_service_config(updated)

    new_provider = personal_context._fetch_providers["github-main"]
    assert isinstance(new_provider, _BlockingManualProvider)
    assert new_provider is not old_provider
    assert new_provider._config.time_range == updated.time_range


@pytest.mark.asyncio
async def test_update_fetch_service_config_max_items_change_rebuilds_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "github",
        _BlockingManualProvider,
    )
    original = _repository_runtime_config(token="demo-token")
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    old_provider = _BlockingManualProvider(original.fetch_services[0], home=tmp_path)
    personal_context._fetch_providers["github-main"] = old_provider

    updated = original.fetch_services[0].model_copy(update={"max_items_per_run": 42})

    await personal_context._update_fetch_service_config(updated)

    new_provider = personal_context._fetch_providers["github-main"]
    assert isinstance(new_provider, _BlockingManualProvider)
    assert new_provider is not old_provider
    assert new_provider._config.max_items_per_run == 42


@pytest.mark.asyncio
async def test_update_fetch_service_config_interval_only_change_keeps_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "github",
        _BlockingManualProvider,
    )
    original = _repository_runtime_config(token="demo-token")
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    old_provider = _BlockingManualProvider(original.fetch_services[0], home=tmp_path)
    personal_context._fetch_providers["github-main"] = old_provider

    # 模拟该服务的调度任务正在运行：interval 变化应触发调度重启
    scheduler_task = asyncio.create_task(asyncio.sleep(3600))
    personal_context._fetch_tasks["github-main"] = scheduler_task
    restart_calls: list[str] = []

    async def record_stop(service_id: str) -> None:
        restart_calls.append(f"stop:{service_id}")

    async def record_start(service_id: str) -> None:
        restart_calls.append(f"start:{service_id}")

    monkeypatch.setattr(personal_context, "stop_fetch_service", record_stop)
    monkeypatch.setattr(personal_context, "start_fetch_service", record_start)

    updated = original.fetch_services[0].model_copy(update={"interval_seconds": 7200.0})

    try:
        await personal_context._update_fetch_service_config(updated)

        # provider 不替换（同一实例），但调度任务先停后启
        assert personal_context._fetch_providers["github-main"] is old_provider
        assert old_provider._config.time_range == original.fetch_services[0].time_range
        assert restart_calls == ["stop:github-main", "start:github-main"]
    finally:
        scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await scheduler_task


@pytest.mark.asyncio
async def test_update_fetch_service_config_time_range_change_affects_prepare_run_results(
    tmp_path: Path,
) -> None:
    """重建出的 provider 必须按新 time_range 产出候选：旧窗口 0 条，新窗口包含全部文件。"""
    source = tmp_path / "notes"
    source.mkdir()
    old_note = source / "old.md"
    old_note.write_text("old content", encoding="utf-8")
    mid_note = source / "mid.md"
    mid_note.write_text("mid content", encoding="utf-8")
    now = datetime.now(tz=timezone.utc)
    old_timestamp = (now - timedelta(days=400)).timestamp()
    os.utime(old_note, (old_timestamp, old_timestamp))
    mid_timestamp = (now - timedelta(days=40)).timestamp()
    os.utime(mid_note, (mid_timestamp, mid_timestamp))

    config = PersonalContextConfig.from_dict(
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
                    "interval_seconds": 3600,
                    "time_range": {"mode": "recent", "recent_days": 30},
                    "source": {"root_dir": str(source)},
                    "credentials": {},
                }
            ],
        }
    )
    personal_context = await _ready_manual_personal_context(tmp_path, config)
    service = personal_context._config.fetch_services[0]

    # 模拟已跑过一次采集后的状态：旧配置的 provider 已在缓存里
    old_provider = personal_context._create_fetch_provider(service)
    personal_context._fetch_providers["notes"] = old_provider
    old_candidates = await old_provider.prepare_run(
        run_id="old-run",
        run_started_at=now,
        cursor=None,
    )
    # 两个文件都在旧窗口（最近 30 天）之外：旧 provider 产出 0 条
    assert old_candidates == ()

    updated = service.model_copy(update={"time_range": {"mode": "all"}})
    await personal_context._update_fetch_service_config(updated)

    new_provider = personal_context._fetch_providers["notes"]
    assert isinstance(new_provider, ContextFetchService)
    assert new_provider is not old_provider
    new_candidates = await new_provider.prepare_run(
        run_id="new-run",
        run_started_at=now,
        cursor=None,
    )
    # 新窗口（全部）产出 > 0 条：两个文件都进入候选
    assert {Path(candidate["stable_id"]).name for candidate in new_candidates} == {
        "old.md",
        "mid.md",
    }


@pytest.mark.asyncio
async def test_update_fetch_service_config_keeps_transcriber_set_while_waiting_for_fetch_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待 _fetch_lock 期间宿主安装的新 ASR 回调，不得被 provider 创建时捕获的旧回调覆盖。"""
    source = tmp_path / "notes"
    source.mkdir()
    (source / "note.md").write_text("content", encoding="utf-8")

    config = PersonalContextConfig.from_dict(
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
                    "interval_seconds": 3600,
                    "time_range": {"mode": "recent", "recent_days": 30},
                    "source": {"root_dir": str(source)},
                    "credentials": {},
                }
            ],
        }
    )
    personal_context = await _ready_manual_personal_context(tmp_path, config)
    service = personal_context._config.fetch_services[0]

    async def old_transcriber(candidate: object) -> dict[str, object]:
        return {}

    async def new_transcriber(candidate: object) -> dict[str, object]:
        return {}

    old_provider = personal_context._create_fetch_provider(service)
    personal_context._fetch_providers["notes"] = old_provider
    personal_context.set_audio_transcriber(old_transcriber)

    # 记录 provider 创建瞬间捕获的回调
    captured: list[object] = []
    original_create = personal_context._create_fetch_provider

    def spy_create(fetch_config: PersonalContextFetchServiceConfig) -> object:
        captured.append(personal_context._audio_transcriber)
        return original_create(fetch_config)

    monkeypatch.setattr(personal_context, "_create_fetch_provider", spy_create)

    # 门闸式包装 _fetch_lock：update 协程到达锁入口时挂起，让主协程先安装新回调，
    # 精确复现"等待锁期间宿主更新回调"的并发交错（事件驱动，无 sleep）
    real_fetch_lock = personal_context._fetch_lock
    reached_lock = asyncio.Event()
    release_lock = asyncio.Event()
    gate_open = False

    class _GatedFetchLock:
        async def acquire(self) -> None:
            nonlocal gate_open
            if not gate_open:
                gate_open = True
                reached_lock.set()
                await release_lock.wait()
            await real_fetch_lock.acquire()

        def release(self) -> None:
            real_fetch_lock.release()

    monkeypatch.setattr(personal_context, "_fetch_lock", _GatedFetchLock())

    updated = service.model_copy(update={"time_range": {"mode": "all"}})
    update_task = asyncio.create_task(personal_context._update_fetch_service_config(updated))
    await asyncio.wait_for(reached_lock.wait(), timeout=10)

    # update 协程正挂在锁入口：此刻宿主安装新回调（旧实现会在之后用旧快照覆盖它）
    personal_context.set_audio_transcriber(new_transcriber)
    release_lock.set()
    await asyncio.wait_for(update_task, timeout=10)

    rebuilt = personal_context._fetch_providers["notes"]
    assert rebuilt is not old_provider
    assert captured == [new_transcriber]
    assert rebuilt._audio_transcriber is new_transcriber
    assert personal_context._audio_transcriber is new_transcriber


@pytest.mark.asyncio
async def test_update_fetch_service_config_source_change_rebuilds_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "github",
        _BlockingManualProvider,
    )
    original = _repository_runtime_config(token="demo-token")
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    old_provider = _BlockingManualProvider(original.fetch_services[0], home=tmp_path)
    personal_context._fetch_providers["github-main"] = old_provider

    updated = original.fetch_services[0].model_copy(
        update={"source": {"owner": "openJiuwen", "repo": "other-repo", "resources": ["issues"]}}
    )

    await personal_context._update_fetch_service_config(updated)

    new_provider = personal_context._fetch_providers["github-main"]
    assert isinstance(new_provider, _BlockingManualProvider)
    assert new_provider is not old_provider
    assert new_provider._config.source == updated.source


@pytest.mark.asyncio
async def test_update_fetch_service_config_while_run_in_progress_replaces_provider_after_finish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运行中的采集继续用旧 provider 完成，更新不阻塞、不报错，缓存指向新实例。"""
    monkeypatch.setitem(
        personal_context_module._PROVIDER_TYPES,
        "github",
        _BlockingManualProvider,
    )
    original = _repository_runtime_config(token="demo-token")
    personal_context = await _ready_manual_personal_context(tmp_path, original)
    original_provider = _BlockingManualProvider(original.fetch_services[0], home=tmp_path)
    personal_context._fetch_providers["github-main"] = original_provider

    run_task = asyncio.create_task(personal_context.run_fetch(service_id="github-main"))
    await asyncio.wait_for(original_provider.started.wait(), timeout=10)

    updated = original.fetch_services[0].model_copy(
        update={"time_range": {"mode": "recent", "recent_days": 90}}
    )
    await personal_context._update_fetch_service_config(updated)

    replaced_provider = personal_context._fetch_providers["github-main"]
    assert replaced_provider is not original_provider
    assert replaced_provider._config.time_range == updated.time_range

    original_provider.release.set()
    await asyncio.wait_for(run_task, timeout=10)
    await asyncio.gather(*list(personal_context._manual_fetch_tasks.values()))

    assert original_provider.commit_calls
    assert not original_provider.abort_calls
    assert personal_context._fetch_states["github-main"] == "STOPPED"
    assert personal_context._fetch_providers["github-main"] is replaced_provider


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
