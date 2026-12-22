from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch import local_files
from openjiuwen.harness.personal_context.fetch import retry as retry_module
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    record_completed_candidates,
    record_failed_candidates,
)
from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService
from tests.unit_tests.harness.personal_context.personal_context_fetch_runtime_helpers import summarize_fetch_batches
from openjiuwen.harness.personal_context.status_codes import StatusCode
from openjiuwen.harness.personal_context.personal_context import PersonalContext
from tests.unit_tests.harness.personal_context.personal_context_fetch_runtime_helpers import _config as runtime_config

VIDEO_EXTENSIONS = (
    ".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".flv", ".wmv", ".mpeg", ".mpg", ".ts",
)
VALID_SUBTITLES = {
    ".srt": "1\n00:00:00,000 --> 00:00:01,000\n字幕正文\n",
    ".vtt": "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n字幕正文\n",
    ".ass": "[Script Info]\nScriptType: v4.00+\n\n[Events]\nFormat: Start, End, Text\n"
           "Dialogue: 0:00:00.00,0:00:01.00,字幕正文\n",
    ".ssa": "[Script Info]\nScriptType: v4.00\n\n[Events]\nFormat: Start, End, Text\n"
           "Dialogue: 0:00:00.00,0:00:01.00,字幕正文\n",
    ".lrc": "[00:00.00]字幕正文\n",
}


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    async def _sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(retry_module, "_sleep", _sleep)


def _config(root: Path, *, time_range: dict[str, object] | None = None) -> PersonalContextFetchServiceConfig:
    return PersonalContextFetchServiceConfig(
        service_id="notes",
        provider="local_files",
        enabled=True,
        interval_seconds=60,
        time_range=time_range or {"mode": "all"},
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


def _offset_of(candidates, name: str) -> int:
    return next(index for index, candidate in enumerate(candidates) if candidate["relative_path"] == name)


def test_video_formats_transcribe_with_revision_and_metadata(tmp_path: Path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    raw_by_extension: dict[str, bytes] = {}
    for extension in VIDEO_EXTENSIONS:
        payload = (
            (b"\x47\x40\x00\x10" + b"\x00" * 184) * 5
            if extension == ".ts" else f"video-bytes{extension}".encode()
        )
        raw_by_extension[extension] = payload
        (root / f"clip{extension.upper()}").write_bytes(payload)

    def unexpected_read(_path):
        raise AssertionError("video must be streamed, not read in one piece")

    monkeypatch.setattr(Path, "read_bytes", unexpected_read)

    calls: list[tuple[Path, str, str]] = []
    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    candidates, batch = asyncio.run(_run_round(service))

    assert len(candidates) == len(VIDEO_EXTENSIONS)
    assert batch.failures == ()
    assert batch.skipped_offsets == ()
    assert len(batch.items) == len(VIDEO_EXTENSIONS)
    assert len(calls) == len(VIDEO_EXTENSIONS)

    called_extensions = {extension for _path, extension, _revision in calls}
    assert called_extensions == set(VIDEO_EXTENSIONS)
    for _path, extension, expected_revision_id in calls:
        assert expected_revision_id == hashlib.sha256(raw_by_extension[extension]).hexdigest()

    items_by_title = {item.title: item for item in batch.items}
    for extension in VIDEO_EXTENSIONS:
        title = f"clip{extension.upper()}"
        item = items_by_title[title]
        assert item.revision_id == hashlib.sha256(raw_by_extension[extension]).hexdigest()
        assert f"来源：{title}" in item.content
        assert item.raw_snapshot is None
        assert item.metadata["video_transcription"] is True
        assert item.metadata["video_extension"] == extension
        assert "audio_transcription" not in item.metadata
        assert "audio_extension" not in item.metadata
        assert item.metadata["segment_count"] == 1
        assert item.metadata["duration_seconds"] == 0.5
        assert item.metadata["model"] == "fake-asr"
        assert item.metadata["raw_snapshot_available"] is False


def test_video_rejected_before_transcriber_when_oversized(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(local_files, "_VIDEO_MAX_SIZE", 8)
    root = tmp_path / "source"
    root.mkdir()
    (root / "large.mp4").write_bytes(b"x" * 9)
    (root / "small.mp4").write_bytes(b"x" * 8)

    calls: list[tuple[Path, str, str]] = []
    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    candidates, batch = asyncio.run(_run_round(service))

    assert [item.title for item in batch.items] == ["small.mp4"]
    assert [call[0].name for call in calls] == ["small.mp4"]
    assert len(batch.failures) == 1
    failure = batch.failures[0]
    assert failure["item_ref"] == "large.mp4"
    assert failure["code"] == StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code
    assert set(failure) == {"offset", "item_ref", "code", "message"}
    assert failure["message"] == "视频转写失败：视频文件超过大小上限"
    assert _offset_of(candidates, "large.mp4") not in batch.skipped_offsets


@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "runtime_error",
        "detail_error",
        "empty_content",
        "blank_content",
        "non_string_content",
        "non_mapping_result",
    ],
)
def test_video_failure_is_isolated_as_a_visible_failure(tmp_path: Path, mode: str):
    root = tmp_path / "source"
    root.mkdir()
    (root / "broken.mp4").write_bytes(b"broken-video")
    (root / "note.txt").write_text("仍然成功", encoding="utf-8")

    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    if mode != "missing":
        async def transcriber(_path, *, extension, expected_revision_id):
            del extension, expected_revision_id
            if mode == "runtime_error":
                raise RuntimeError("解码器不可用")
            if mode == "detail_error":
                error = RuntimeError("wrapper")
                error.detail = "语音识别服务返回错误"
                raise error
            if mode == "empty_content":
                return {"content": ""}
            if mode == "blank_content":
                return {"content": "   \n"}
            if mode == "non_string_content":
                return {"content": 123}
            if mode == "non_mapping_result":
                return "not-a-mapping"
            raise AssertionError("unreachable")

        service.set_audio_transcriber(transcriber)

    _candidates, batch = asyncio.run(_run_round(service))

    assert batch.skipped_offsets == ()
    assert [item.title for item in batch.items] == ["note.txt"]
    assert len(batch.failures) == 1
    failure = batch.failures[0]
    assert failure["item_ref"] == "broken.mp4"
    assert failure["code"] == StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR.code
    assert set(failure) == {"offset", "item_ref", "code", "message"}
    assert str(failure["message"]).startswith("视频转写失败")
    assert str(failure["message"]).count("视频转写失败") == 1
    assert "context proactive_file" not in str(failure["message"])
    if mode == "missing":
        assert failure["message"] == "视频转写失败：未配置语音识别服务"
    if mode == "detail_error":
        assert "语音识别服务返回错误" in str(failure["message"])
    if mode == "runtime_error":
        assert "解码器不可用" in str(failure["message"])


@pytest.mark.parametrize("extension,payload", sorted(VALID_SUBTITLES.items()))
def test_video_skipped_when_matching_subtitle_exists_in_same_round(
    tmp_path: Path, extension: str, payload: str
):
    root = tmp_path / "source"
    root.mkdir()
    (root / "Clip.MP4").write_bytes(b"fake-video")
    (root / f"clip{extension}").write_text(payload, encoding="utf-8")

    calls: list[tuple[Path, str, str]] = []
    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    candidates, batch = asyncio.run(_run_round(service))

    assert batch.failures == ()
    assert [item.title for item in batch.items] == [f"clip{extension}"]
    assert "字幕正文" in batch.items[0].content
    assert batch.skipped_offsets == (_offset_of(candidates, "Clip.MP4"),)
    assert calls == []

    async def next_round():
        service_again = LocalFilesFetchService(_config(root), home=tmp_path / "home")
        service_again.set_audio_transcriber(_success_transcriber(calls))
        remaining = await service_again.prepare_run(
            run_id="run-2",
            run_started_at=datetime.now(UTC),
            cursor=record_completed_candidates(None, candidates),
        )
        assert remaining == ()

    asyncio.run(next_round())


def test_ts_source_is_ignored_without_losing_transport_streams(tmp_path: Path):
    (tmp_path / "app.ts").write_text("export const version = 1;", encoding="utf-8")
    (tmp_path / "note.txt").write_text("ordinary text", encoding="utf-8")
    packet = b"\x47\x40\x00\x10" + b"\x00" * 184
    (tmp_path / "video.ts").write_bytes(packet * 5)
    (tmp_path / "camera.ts").write_bytes((b"\x00" * 4 + packet) * 5)
    assert {item["relative_path"] for item in local_files._scan_files(tmp_path)} == {
        "video.ts", "camera.ts", "note.txt",
    }


@pytest.mark.parametrize("condition", ["degraded", "truncated", "read_failed"])
def test_incomplete_subtitle_does_not_suppress_video(tmp_path: Path, monkeypatch, condition):
    (tmp_path / "clip.mp4").write_bytes(b"video")
    subtitle = VALID_SUBTITLES[".srt"]
    if condition == "degraded":
        subtitle += "\n2\nbad --> time\nlost words\n"
    elif condition == "truncated":
        subtitle += "\n2\n00:00:02,000 --> 00:00:03,000\n" + "words " * 100
        monkeypatch.setattr(local_files, "_MAX_CONTENT_CHARS", 80)
    else:
        def fail_conversion(*args, **kwargs):
            raise ValueError("parser unavailable")
        monkeypatch.setattr(local_files, "convert_document", fail_conversion)
    (tmp_path / "clip.srt").write_text(subtitle, encoding="utf-8")
    calls = []
    service = LocalFilesFetchService(_config(tmp_path), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    candidates, batch = asyncio.run(_run_round(service))
    assert "clip.mp4" in {item.title for item in batch.items}
    assert [call[0].name for call in calls] == ["clip.mp4"]
    assert _offset_of(candidates, "clip.mp4") not in batch.skipped_offsets
    if condition == "read_failed":
        assert [failure["item_ref"] for failure in batch.failures] == ["clip.srt"]


def test_video_skipped_when_matching_subtitle_completion_exists(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.srt").write_text(VALID_SUBTITLES[".srt"], encoding="utf-8")

    async def scenario():
        service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
        subtitle_candidates = await service.prepare_run(
            run_id="run-1",
            run_started_at=datetime.now(UTC),
            cursor=None,
        )
        assert [candidate["relative_path"] for candidate in subtitle_candidates] == ["clip.srt"]
        first_batch = [
            batch
            async for batch in service.fetch(
                run_id="run-1", cursor=None, candidates=subtitle_candidates
            )
        ][0]
        assert [item.title for item in first_batch.items] == ["clip.srt"]
        cursor = record_completed_candidates(None, subtitle_candidates)

        (root / "clip.mp4").write_bytes(b"fake-video")
        calls: list[tuple[Path, str, str]] = []
        service.set_audio_transcriber(_success_transcriber(calls))
        video_candidates = await service.prepare_run(
            run_id="run-2",
            run_started_at=datetime.now(UTC),
            cursor=cursor,
        )
        assert [candidate["relative_path"] for candidate in video_candidates] == ["clip.mp4"]
        second_batch = [
            batch
            async for batch in service.fetch(
                run_id="run-2", cursor=cursor, candidates=video_candidates
            )
        ][0]
        assert second_batch.items == ()
        assert second_batch.failures == ()
        assert second_batch.skipped_offsets == (0,)
        assert calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "subtitle_extension,payload",
    [
        (".srt", b"\x00\x01binary"),
        (".srt", b"just stray text without cues\n"),
        (".vtt", "NOTVTT\n\n00:00:00.000 --> 00:00:01.000\n字幕\n".encode()),
    ],
)
def test_video_transcribed_when_matching_subtitle_is_unparseable(
    tmp_path: Path, subtitle_extension: str, payload: bytes
):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.mp4").write_bytes(b"fake-video")
    (root / f"clip{subtitle_extension}").write_bytes(payload)

    calls: list[tuple[Path, str, str]] = []
    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    candidates, batch = asyncio.run(_run_round(service))

    assert [item.title for item in batch.items] == ["clip.mp4"]
    assert calls and calls[0][0].name == "clip.mp4"
    assert _offset_of(candidates, "clip.mp4") not in batch.skipped_offsets
    assert [failure["item_ref"] for failure in batch.failures] == [f"clip{subtitle_extension}"]


def test_video_transcribed_when_matching_subtitle_failed_and_is_quarantined(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.srt").write_bytes(b"\x00\x01binary")

    async def scenario():
        service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
        first_candidates = await service.prepare_run(
            run_id="run-1", run_started_at=datetime.now(UTC), cursor=None
        )
        assert [candidate["relative_path"] for candidate in first_candidates] == ["clip.srt"]
        first_batch = [
            batch
            async for batch in service.fetch(
                run_id="run-1", cursor=None, candidates=first_candidates
            )
        ][0]
        assert len(first_batch.failures) == 1
        failed_cursor = record_failed_candidates(
            None,
            ({**first_candidates[0], **first_batch.failures[0]},),
            failed_at="2026-12-16T00:00:00Z",
        )

        (root / "clip.mp4").write_bytes(b"fake-video")
        calls: list[tuple[Path, str, str]] = []
        service.set_audio_transcriber(_success_transcriber(calls))
        second_candidates = await service.prepare_run(
            run_id="run-2", run_started_at=datetime.now(UTC), cursor=failed_cursor
        )
        assert [candidate["relative_path"] for candidate in second_candidates] == ["clip.mp4"]
        second_batch = [
            batch
            async for batch in service.fetch(
                run_id="run-2", cursor=failed_cursor, candidates=second_candidates
            )
        ][0]
        assert second_batch.failures == ()
        assert second_batch.skipped_offsets == ()
        assert [item.title for item in second_batch.items] == ["clip.mp4"]
        assert [call[0].name for call in calls] == ["clip.mp4"]

    asyncio.run(scenario())


def test_matching_subtitle_prefers_srt_and_does_not_fall_back(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.mp4").write_bytes(b"fake-video")
    (root / "clip.srt").write_bytes(b"\x00\x01binary")
    (root / "clip.vtt").write_text(VALID_SUBTITLES[".vtt"], encoding="utf-8")

    calls: list[tuple[Path, str, str]] = []
    service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
    service.set_audio_transcriber(_success_transcriber(calls))
    _candidates, batch = asyncio.run(_run_round(service))

    assert "clip.mp4" in {item.title for item in batch.items}
    assert [call[0].name for call in calls] == ["clip.mp4"]


def test_video_failure_quarantines_until_manual_retry_and_dedups_after_success(tmp_path: Path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "clip.mp4").write_bytes(b"video-content")

    async def scenario():
        service = LocalFilesFetchService(_config(root), home=tmp_path / "home")
        candidates = await service.prepare_run(
            run_id="run-1",
            run_started_at=datetime.now(UTC),
            cursor=None,
        )
        assert [candidate["relative_path"] for candidate in candidates] == ["clip.mp4"]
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
        assert [candidate["relative_path"] for candidate in retried] == ["clip.mp4"]

        calls: list[tuple[Path, str, str]] = []
        service.set_audio_transcriber(_success_transcriber(calls))
        retry_batch = [
            item
            async for item in service.fetch(run_id="run-3", cursor=failed_cursor, candidates=retried)
        ][0]
        assert retry_batch.failures == ()
        assert [item.title for item in retry_batch.items] == ["clip.mp4"]
        assert len(calls) == 1
        committed_cursor = record_completed_candidates(failed_cursor, retried)

        assert await service.prepare_run(
            run_id="run-4",
            run_started_at=datetime.now(UTC),
            cursor=committed_cursor,
        ) == ()
        assert len(calls) == 1

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_stopping_media_retains_previously_submitted_documents(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.txt").write_text("ordinary document", encoding="utf-8")
    for name in ("clip.mp4", "other.mp4"):
        (source / name).write_bytes(b"video")
    os.utime(source / "note.txt", (1_700_000_000, 1_700_000_000))
    core = PersonalContext(home=tmp_path / "home")
    config = runtime_config(source)
    service_config = config.fetch_services[0].model_copy(update={"max_items_per_run": 2})
    await core.set_configuration(config.model_copy(update={"fetch_services": (service_config,)}))
    provider = LocalFilesFetchService(service_config, home=tmp_path / "home")
    stop = asyncio.Event()
    submitted = []
    documents_at_media_start = []

    async def submit(service_id, run_id, batch, *, enqueued=None):
        submitted.extend(batch.items)
        if enqueued is not None:
            enqueued.set()

    async def retain(service_id, run_id):
        return {"completed_ids": {item.logical_id for item in submitted}, "errors": {}}

    async def transcribe(*args, **kwargs):
        documents_at_media_start.extend(item.title for item in submitted)
        stop.set()
        raise asyncio.CancelledError

    core._submit_batch = submit
    core._retain_pipeline_run = retain
    core._abort_pipeline_run = retain
    core._rollback_pipeline_run = retain
    provider.set_audio_transcriber(transcribe)
    await core._run_fetch_once("notes", provider, stop_event=stop)
    assert documents_at_media_start == ["note.txt"]
    cursor = core._read_cursor("notes")
    assert [Path(item["stable_id"]).name for item in cursor["_selection"]["completed"]] == ["note.txt"]
    remaining = await provider.prepare_run(run_id="next", run_started_at=datetime.now(UTC), cursor=cursor)
    assert {candidate["relative_path"] for candidate in remaining} == {"clip.mp4", "other.mp4"}


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [True, False])
async def test_video_completion_follows_subtitle_publication_and_failed_round_retries_asr(
    tmp_path: Path, published: bool,
):
    import json

    source = tmp_path / "source"
    source.mkdir()
    (source / "clip.mp4").write_bytes(b"video")
    (source / "clip.srt").write_text(VALID_SUBTITLES[".srt"], encoding="utf-8")
    core = PersonalContext(home=tmp_path / "home")
    await core.set_configuration(runtime_config(source))
    provider = LocalFilesFetchService(core._config.fetch_services[0], home=tmp_path / "home")
    calls = []
    submitted = []
    snapshots = []
    provider.set_audio_transcriber(_success_transcriber(calls))

    async def submit(service_id, run_id, batch, *, enqueued=None):
        submitted.extend(batch.items)
        if enqueued is not None:
            enqueued.set()

    async def finish(service_id, run_id):
        completed_ids = {item.logical_id for item in submitted} if published else set()
        plan = core._publication_plans[(service_id, run_id)]
        snapshots.append(json.loads(plan["cursor_builder"](completed_ids)[1])["cursor"])
        recovery = json.loads(plan["recovery_cursor"]()[1])["cursor"]
        assert len(recovery["_selection"]["pending"]) == 2
        return {"completed_ids": completed_ids, "errors": {}}

    async def abort(service_id, run_id):
        return None

    core._submit_batch = submit
    core._finish_pipeline_run = finish
    core._abort_pipeline_run = abort
    core._rollback_pipeline_run = abort
    await core._run_fetch_once("notes", provider)
    assert calls == []
    cursor = core._read_cursor("notes")
    assert snapshots[-1] == cursor
    remaining = await provider.prepare_run(run_id="next", run_started_at=datetime.now(UTC), cursor=cursor)
    if published:
        assert {Path(item["stable_id"]).name for item in cursor["_selection"]["completed"]} == {
            "clip.srt", "clip.mp4",
        }
        assert remaining == ()
    else:
        assert cursor["_selection"]["completed"] == []
        assert len(cursor["_selection"]["pending"]) == 2
        assert {candidate["relative_path"] for candidate in remaining} == {"clip.srt", "clip.mp4"}
        published = True
        submitted.clear()
        await core._run_fetch_once("notes", provider)
        assert [call[0].name for call in calls] == ["clip.mp4"]
        cursor = core._read_cursor("notes")
        assert await provider.prepare_run(run_id="third", run_started_at=datetime.now(UTC), cursor=cursor) == ()
