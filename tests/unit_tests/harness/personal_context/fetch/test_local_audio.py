from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openjiuwen.core.common.exception.errors import Termination
from openjiuwen.harness.personal_context import PersonalContext
from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch import local_files
from openjiuwen.harness.personal_context.fetch import retry as retry_module
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    record_completed_candidates,
    record_failed_candidates,
)
from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService
from tests.unit_tests.harness.personal_context.personal_context_fetch_runtime_helpers import summarize_fetch_batches
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

AUDIO_EXTENSIONS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr")


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    async def _sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(retry_module, "_sleep", _sleep)


def _config(root: Path) -> PersonalContextFetchServiceConfig:
    return PersonalContextFetchServiceConfig(
        service_id="notes",
        provider="local_files",
        enabled=True,
        interval_seconds=60,
        time_range={"mode": "all"},
        source={"root_dir": str(root)},
        credentials={},
    )


async def _run_round(service: LocalFilesFetchService, cursor=None):
    candidates = await service.prepare_run(
        run_id="run-1",
        run_started_at=datetime.now(UTC),
        cursor=cursor,
    )
    batches = [
        batch
        async for batch in service.fetch(run_id="run-1", cursor=cursor, candidates=candidates)
    ]
    start = 0
    for batch in batches:
        chunk = candidates[start:start + batch.attempted_count]
        if any(candidate.get("extension") in local_files._AUDIO_EXTENSIONS | local_files._VIDEO_EXTENSIONS
               for candidate in chunk):
            assert batch.attempted_count == 1
        start += batch.attempted_count
    summary = summarize_fetch_batches(batches)
    assert summary.attempted_count == len(candidates)
    return candidates, summary


def _success_transcriber(calls: list[tuple[Path, str, str]]):
    async def transcriber(path: Path, *, extension: str, expected_revision_id: str):
        calls.append((path, extension, expected_revision_id))
        return {
            "content": f"来源：{path.name}\n\n[00:00–00:01] 测试转写",
            "segment_count": 1,
            "duration_seconds": 0.5,
            "model": "fake-asr",
        }

    return transcriber


def test_audio_formats_transcribe_with_revision_and_metadata(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()
    raw_by_extension: dict[str, bytes] = {}
    for extension in AUDIO_EXTENSIONS:
        payload = f"audio-bytes{extension}".encode()
        raw_by_extension[extension] = payload
        (root / f"clip{extension.upper()}").write_bytes(payload)

    calls: list[tuple[Path, str, str]] = []
    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    candidates, batch = asyncio.run(_run_round(service))

    assert len(candidates) == len(AUDIO_EXTENSIONS)
    assert batch.failures == ()
    assert batch.skipped_offsets == ()
    assert len(batch.items) == len(AUDIO_EXTENSIONS)
    assert len(calls) == len(AUDIO_EXTENSIONS)

    by_extension = {extension: raw_by_extension[extension] for extension in AUDIO_EXTENSIONS}
    called_extensions = {extension for _path, extension, _revision in calls}
    assert called_extensions == set(AUDIO_EXTENSIONS)
    for _path, extension, expected_revision_id in calls:
        assert expected_revision_id == hashlib.sha256(by_extension[extension]).hexdigest()

    items_by_title = {item.title: item for item in batch.items}
    for extension in AUDIO_EXTENSIONS:
        title = f"clip{extension.upper()}"
        item = items_by_title[title]
        assert item.revision_id == hashlib.sha256(by_extension[extension]).hexdigest()
        assert f"来源：{title}" in item.content
        assert "[00:00–00:01] 测试转写" in item.content
        assert item.raw_snapshot is None
        assert item.metadata["audio_transcription"] is True
        assert item.metadata["audio_extension"] == extension
        assert item.metadata["segment_count"] == 1
        assert item.metadata["duration_seconds"] == 0.5
        assert item.metadata["model"] == "fake-asr"
        assert item.metadata["raw_snapshot_available"] is False


def test_audio_rejected_before_transcriber_when_oversized(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(local_files, "_AUDIO_MAX_SIZE", 8)
    root = tmp_path / "source"
    root.mkdir()
    (root / "large.mp3").write_bytes(b"x" * 9)

    calls: list[tuple[Path, str, str]] = []
    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    _candidates, batch = asyncio.run(_run_round(service))

    assert batch.items == ()
    assert batch.skipped_offsets == ()
    assert calls == []
    assert len(batch.failures) == 1
    failure = batch.failures[0]
    assert failure["code"] == StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code
    assert set(failure) == {"offset", "item_ref", "code", "message"}
    assert failure["message"] == "音频转写失败：音频文件超过大小上限"


def test_audio_failure_quarantines_until_manual_retry_and_dedups_after_success(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.mp3").write_bytes(b"audio-content")

    async def scenario():
        service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
        candidates = await service.prepare_run(
            run_id="run-1",
            run_started_at=datetime.now(UTC),
            cursor=None,
        )
        assert [candidate["relative_path"] for candidate in candidates] == ["clip.mp3"]
        batch = [
            item
            async for item in service.fetch(run_id="run-1", cursor=None, candidates=candidates)
        ][0]
        assert len(batch.failures) == 1
        failed_cursor = record_failed_candidates(
            None,
            ({**candidates[0], **batch.failures[0]},),
            failed_at="2026-12-16T00:00:00Z",
        )

        assert await service.prepare_run(
            run_id="run-2",
            run_started_at=datetime.now(UTC),
            cursor=failed_cursor,
        ) == ()
        retried = await service.prepare_run(
            run_id="run-3",
            run_started_at=datetime.now(UTC),
            cursor=failed_cursor,
            include_failed=True,
        )
        assert [candidate["relative_path"] for candidate in retried] == ["clip.mp3"]

        calls: list[tuple[Path, str, str]] = []
        service.set_audio_transcriber(_success_transcriber(calls))
        retry_batch = [
            item
            async for item in service.fetch(run_id="run-3", cursor=failed_cursor, candidates=retried)
        ][0]
        assert retry_batch.failures == ()
        assert [item.title for item in retry_batch.items] == ["clip.mp3"]
        assert len(calls) == 1
        committed_cursor = record_completed_candidates(failed_cursor, retried)

        assert await service.prepare_run(
            run_id="run-4",
            run_started_at=datetime.now(UTC),
            cursor=committed_cursor,
        ) == ()
        assert len(calls) == 1

    asyncio.run(scenario())


def test_audio_source_change_during_transcription_is_not_committed(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.mp3").write_bytes(b"original-audio")

    async def transcriber(path: Path, *, extension: str, expected_revision_id: str):
        del extension, expected_revision_id
        path.write_bytes(b"changed-audio-with-a-different-length")
        return {"content": "来源：clip.mp3\n\n[00:00–00:01] 旧成功"}

    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(transcriber)
    _candidates, batch = asyncio.run(_run_round(service))

    assert batch.items == ()
    assert batch.skipped_offsets == ()
    assert len(batch.failures) == 1
    failure = batch.failures[0]
    assert set(failure) == {"offset", "item_ref", "code", "message"}
    assert "变化" in str(failure["message"])


def test_host_media_errors_are_isolated_and_later_files_are_collected(tmp_path: Path):
    names = ("note.txt", "bad.mp3", "bad.mp4", "file-error.wav", "next.wav")
    for name in names:
        (tmp_path / name).write_bytes(b"fixture")
    service = LocalFilesFetchService(_config(tmp_path), home=tmp_path / "home")

    async def transcriber(path, *, extension, expected_revision_id):
        if path.stem == "bad":
            raise build_error(StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, error_msg="internal host detail")
        if path.stem == "file-error":
            raise build_error(StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR, error_msg="旧文件错误")
        return {"content": "healthy transcript"}

    async def run():
        service.set_audio_transcriber(transcriber)
        candidates = await service.prepare_run(run_id="mixed", run_started_at=datetime.now(UTC), cursor=None)
        by_name = {candidate["relative_path"]: candidate for candidate in candidates}
        ordered = tuple(by_name[name] for name in names)
        return summarize_fetch_batches([
            batch async for batch in service.fetch(run_id="mixed", cursor=None, candidates=ordered)
        ])

    result = asyncio.run(run())
    assert [item.title for item in result.items] == ["note.txt", "next.wav"]
    assert all(failure["code"] == StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code for failure in result.failures)
    code = StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID.code
    assert {failure["item_ref"]: failure["message"] for failure in result.failures} == {
        "bad.mp3": f"音频转写失败：语音识别服务返回错误（状态码 {code}）",
        "bad.mp4": f"视频转写失败：语音识别服务返回错误（状态码 {code}）",
        "file-error.wav": "音频转写失败：旧文件错误",
    }


@pytest.mark.parametrize("stop", [asyncio.CancelledError(), Termination(StatusCode.RUNNER_TERMINATION_ERROR)],
                         ids=["cancel", "termination"])
def test_audio_cancellation_propagates(tmp_path: Path, stop):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.mp3").write_bytes(b"audio")

    async def transcriber(_path, *, extension, expected_revision_id):
        del extension, expected_revision_id
        raise stop

    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(transcriber)
    with pytest.raises(type(stop)) as raised:
        asyncio.run(_run_round(service))
    assert raised.value is stop


def test_personal_context_injects_and_rebuilds_audio_transcriber(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()

    async def first(_path, *, extension, expected_revision_id):
        del extension, expected_revision_id
        return {"content": "first"}

    async def second(_path, *, extension, expected_revision_id):
        del extension, expected_revision_id
        return {"content": "second"}

    legacy = PersonalContext(home=tmp_path / "legacy")
    assert legacy._audio_transcriber is None
    legacy_provider = legacy._create_fetch_provider(_config(root))
    assert isinstance(legacy_provider, LocalFilesFetchService)
    assert legacy_provider._audio_transcriber is None

    context = PersonalContext(home=tmp_path / "home", audio_transcriber=first)
    provider = context._create_fetch_provider(_config(root))
    assert provider._audio_transcriber is first
    context._fetch_providers["notes"] = provider

    context.set_audio_transcriber(second)
    assert context._audio_transcriber is second
    assert provider._audio_transcriber is second

    context._fetch_providers.clear()
    rebuilt = context._create_fetch_provider(_config(root))
    context._fetch_providers["notes"] = rebuilt
    assert rebuilt._audio_transcriber is second

    context.set_audio_transcriber(None)
    assert rebuilt._audio_transcriber is None
    rebuilt_after_clear = context._create_fetch_provider(_config(root))
    assert rebuilt_after_clear._audio_transcriber is None
