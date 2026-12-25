# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import asyncio
import os
import threading
from datetime import UTC, datetime

import pytest

from openjiuwen.core.session.checkpointer.jsonl import engine as engine_module
from openjiuwen.core.session.checkpointer.jsonl.codec import decode_line
from openjiuwen.core.session.checkpointer.jsonl.engine import (
    DEFAULT_MAX_SEGMENT_BYTES,
    SessionEngineBrokenError,
    SingleSessionJsonlEngine,
    SnapshotRequiredError,
)
from openjiuwen.core.session.checkpointer.jsonl.lock import SessionLockConflictError

pytestmark = pytest.mark.asyncio


def make_engine(root, session_id="s1", **kwargs):
    kwargs.setdefault("fsync", False)
    return SingleSessionJsonlEngine(root, session_id, **kwargs)


def read_frames(path):
    """Independent reader: decode every line of ``path`` with the public codec."""
    frames = []
    with open(path, "rb") as handle:
        for raw in handle:
            env = decode_line(raw)
            assert env is not None, f"invalid frame in {path}: {raw!r}"
            frames.append(env)
    return frames


def append_bytes(path, data: bytes) -> None:
    with open(path, "ab") as handle:
        handle.write(data)


class FakeClock:
    def __init__(self, start=1733000000.0, step=0.001):
        self.value = start
        self.step = step

    def __call__(self):
        self.value += self.step
        return self.value


class TestConstruction:
    async def test_defaults(self, tmp_path):
        eng = SingleSessionJsonlEngine(tmp_path, "s1")
        assert DEFAULT_MAX_SEGMENT_BYTES == 8 * 1024 * 1024
        assert eng._max_segment_bytes == 8 * 1024 * 1024
        assert eng._max_segment_events == 1000
        assert eng._fsync is True
        assert eng._offload_encode is False

    @pytest.mark.parametrize("bad", [0, -1, 1.5, "1", True, None])
    async def test_bad_thresholds_rejected(self, tmp_path, bad):
        with pytest.raises(ValueError):
            SingleSessionJsonlEngine(tmp_path, "s1", max_segment_bytes=bad)
        with pytest.raises(ValueError):
            SingleSessionJsonlEngine(tmp_path, "s1", max_segment_events=bad)

    @pytest.mark.parametrize("session_id", ["../x", "CON", "a b", "", "中"])
    async def test_invalid_session_id_raises_and_creates_nothing(self, tmp_path, session_id):
        root = tmp_path / "root"
        with pytest.raises(ValueError):
            SingleSessionJsonlEngine(root, session_id)
        assert not root.exists()

    async def test_construction_touches_no_files(self, tmp_path):
        root = tmp_path / "root"
        make_engine(root)
        assert not root.exists()


class TestAppend:
    async def test_append_and_reread(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            e0 = await eng.append("agent", "card-1", "step", {"i": 0})
            e1 = await eng.append("agent", "card-1", "final", {"i": 1})
            assert (e0.seq, e1.seq) == (0, 1)
            assert eng.next_seq == 2
            assert eng.events_since_snapshot == 2
            assert [f.seq for f in read_frames(eng.paths.active)] == [0, 1]

        async with make_engine(tmp_path) as eng2:
            result = await eng2.read_and_recover()
            assert [r.payload for r in result.records] == [{"i": 0}, {"i": 1}]
            assert not result.truncated
            assert not result.from_archive
            assert result.source_path == eng2.paths.active
            assert eng2.next_seq == 2
            e2 = await eng2.append("agent", "card-1", "step", {"i": 2})
            assert e2.seq == 2

    async def test_append_returns_only_after_durable_readable(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            env = await eng.append("agent", "c", "step", {"x": "durable"})
            # Independent handle, no flush/wait needed.
            frames = read_frames(eng.paths.active)
            assert frames == [env]

    async def test_append_auto_recovers_and_opens(self, tmp_path):
        eng = make_engine(tmp_path)
        try:
            await eng.append("agent", "c", "step", {})
            assert eng.is_open
            assert eng.paths.lock.exists()
        finally:
            await eng.close()

    async def test_root_created_if_missing(self, tmp_path):
        root = tmp_path / "a" / "b"
        async with make_engine(root) as eng:
            await eng.append("agent", "c", "step", {})
        assert (root / "s1.jsonl").exists()

    async def test_invalid_frame_does_not_touch_file_or_cursor(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {})
            before = eng.paths.active.read_bytes()
            with pytest.raises(ValueError):
                await eng.append("agent", "c", "step", {"bad": float("nan")})
            with pytest.raises(ValueError):
                await eng.append("", "c", "step", {})
            assert eng.paths.active.read_bytes() == before
            assert eng.next_seq == 1
            assert eng.events_since_snapshot == 1

    async def test_concurrent_appends_are_serialized_with_dense_seq(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            await asyncio.gather(*(eng.append("agent", f"e{i % 3}", "step", {"i": i}) for i in range(50)))
            frames = read_frames(eng.paths.active)
            assert [f.seq for f in frames] == list(range(50))

    async def test_multibyte_payload_offsets_match_file_size(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {"t": '你好🙂 "q" \\ \n\u2028'})
            await eng.append("agent", "c", "step", {"t": "日本語"})
            result = await eng.read_and_recover()
            assert result.valid_end_offset == eng.paths.active.stat().st_size
            assert eng.bytes_since_snapshot == result.valid_end_offset

    async def test_fsync_flag_controls_fsync_calls(self, tmp_path, monkeypatch):
        calls = []
        real = os.fsync
        monkeypatch.setattr(engine_module.os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
        async with SingleSessionJsonlEngine(tmp_path, "s_on", fsync=True) as eng:
            await eng.append("agent", "c", "step", {})
        assert calls
        calls.clear()
        async with SingleSessionJsonlEngine(tmp_path, "s_off", fsync=False) as eng:
            await eng.append("agent", "c", "step", {})
        assert not calls

    async def test_write_failure_keeps_cursor_and_file_clean(self, tmp_path, monkeypatch):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {"i": 0})
            good = eng.paths.active.read_bytes()
            seq, events, size = eng.next_seq, eng.events_since_snapshot, eng.bytes_since_snapshot

            real_write_all = engine_module._write_all

            def failing(fd, data, fsync):
                os.write(fd, data[: len(data) // 2])  # simulate a partial write, then fail
                raise OSError("disk full")

            monkeypatch.setattr(engine_module, "_write_all", failing)
            with pytest.raises(OSError, match="disk full"):
                await eng.append("agent", "c", "step", {"i": 1})
            monkeypatch.setattr(engine_module, "_write_all", real_write_all)

            assert (eng.next_seq, eng.events_since_snapshot, eng.bytes_since_snapshot) == (seq, events, size)
            assert eng.paths.active.read_bytes() == good  # partial bytes rolled back
            env = await eng.append("agent", "c", "step", {"i": 1})
            assert env.seq == seq
            assert [f.seq for f in read_frames(eng.paths.active)] == [0, 1]

    async def test_unrecoverable_write_failure_marks_engine_broken(self, tmp_path, monkeypatch):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {})

            def failing(fd, data, fsync):
                raise OSError("io")

            monkeypatch.setattr(engine_module, "_write_all", failing)
            monkeypatch.setattr(eng, "_restore_after_failed_write_sync", lambda: False)
            with pytest.raises(OSError):
                await eng.append("agent", "c", "step", {})
            with pytest.raises(SessionEngineBrokenError):
                await eng.append("agent", "c", "step", {})

    async def test_broken_engine_is_cleared_by_successful_recovery(self, tmp_path, monkeypatch):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {"i": 0})
            good = eng.paths.active.read_bytes()
            real_write_all = engine_module._write_all

            def partial_then_fail(fd, data, fsync):
                os.write(fd, data[:5])
                raise OSError("io")

            monkeypatch.setattr(engine_module, "_write_all", partial_then_fail)
            monkeypatch.setattr(eng, "_restore_after_failed_write_sync", lambda: False)
            with pytest.raises(OSError):
                await eng.append("agent", "c", "step", {"i": 1})
            with pytest.raises(SessionEngineBrokenError):
                await eng.append("agent", "c", "step", {"i": 1})

            monkeypatch.setattr(engine_module, "_write_all", real_write_all)
            result = await eng.read_and_recover()  # re-scan truncates the partial bytes
            assert result.truncated and eng.paths.active.read_bytes() == good
            env = await eng.append("agent", "c", "step", {"i": 1})
            assert env.seq == 1

    async def test_zero_byte_write_raises_instead_of_looping(self, tmp_path, monkeypatch):
        monkeypatch.setattr(engine_module.os, "write", lambda fd, data: 0)
        with pytest.raises(OSError, match="short write"):
            engine_module._write_all(0, b"abc", False)

    async def test_cancellation_does_not_leave_cursor_out_of_sync(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {"i": 0})
            task = asyncio.ensure_future(eng.append("agent", "c", "step", {"i": 1}))
            await asyncio.sleep(0)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            # Whether the cancelled write landed or not, disk and cursor must agree.
            frames = read_frames(eng.paths.active)
            assert eng.next_seq == len(frames)
            env = await eng.append("agent", "c", "step", {"i": 2})
            assert env.seq == len(frames)
            assert [f.seq for f in read_frames(eng.paths.active)] == list(range(len(frames) + 1))


class TestRecoverTruncation:
    async def _write_three(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            for i in range(3):
                await eng.append("agent", "c", "step", {"i": i})
            return eng.paths.active, eng.paths.active.read_bytes()

    async def test_half_line_tail_is_truncated(self, tmp_path):
        active, good = await self._write_three(tmp_path)
        append_bytes(active, b'{"v":1,"seq":3,"ts":1.0,"ns":"agent"')
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.truncated
            assert [r.payload["i"] for r in result.records] == [0, 1, 2]
            assert result.valid_end_offset == len(good)
            assert result.file_size_before > len(good)
            assert active.stat().st_size == len(good)  # physically truncated
            env = await eng.append("agent", "c", "step", {"i": 3})
            assert env.seq == 3
            assert [f.seq for f in read_frames(active)] == [0, 1, 2, 3]

    async def test_complete_line_but_bad_crc_tail_is_truncated(self, tmp_path):
        active, good = await self._write_three(tmp_path)
        append_bytes(active, b'{"v":1,"seq":3,"ts":1.0,"ns":"a","entity_id":"c","op":"step","payload":{},"crc":1}\n')
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.truncated and len(result.records) == 3
            assert active.read_bytes() == good

    async def test_middle_bad_frame_stops_reading_and_drops_everything_after(self, tmp_path):
        active, good = await self._write_three(tmp_path)
        lines = good.splitlines(keepends=True)
        offset_of_second = len(lines[0])
        raw = bytearray(good)
        crc_pos = raw.index(b'"crc":', offset_of_second) + len(b'"crc":')
        raw[crc_pos] = ord("9") if raw[crc_pos] != ord("9") else ord("8")
        active.write_bytes(bytes(raw))

        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.truncated
            assert len(result.records) == 1  # frame #3 is valid but must NOT be replayed
            assert result.valid_end_offset == len(lines[0])
            assert active.stat().st_size == len(lines[0])
            assert eng.next_seq == 1
            env = await eng.append("agent", "c", "step", {"i": "new"})
            assert env.seq == 1

    async def test_first_frame_corrupt_yields_empty_log(self, tmp_path):
        active, _ = await self._write_three(tmp_path)
        active.write_bytes(b"garbage-without-newline")
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.truncated and result.records == []
            assert active.stat().st_size == 0
            assert eng.next_seq == 0
            assert not eng.needs_snapshot
            env = await eng.append("agent", "c", "step", {})
            assert env.seq == 0

    async def test_non_increasing_seq_is_treated_as_corruption(self, tmp_path):
        active, good = await self._write_three(tmp_path)
        first_line = good.splitlines(keepends=True)[0]
        active.write_bytes(good + first_line)  # valid CRC but seq goes backwards
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.truncated and len(result.records) == 3
            assert active.read_bytes() == good

    async def test_clean_file_is_not_modified(self, tmp_path):
        active, good = await self._write_three(tmp_path)
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert not result.truncated
            assert active.read_bytes() == good
            assert result.valid_end_offset == len(good) == result.file_size_before

    async def test_new_session_recovers_empty_without_creating_files(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.records == [] and result.source_path is None and not result.truncated
            assert not eng.paths.active.exists()

    async def test_no_synthetic_tail_events_are_fabricated(self, tmp_path):
        active, good = await self._write_three(tmp_path)
        append_bytes(active, b"half")
        async with make_engine(tmp_path) as eng:
            await eng.read_and_recover()
        assert active.read_bytes() == good

    async def test_truncation_logs_warning_with_offsets(self, tmp_path, monkeypatch):
        active, good = await self._write_three(tmp_path)
        append_bytes(active, b"half")
        messages = []
        monkeypatch.setattr(
            engine_module.session_logger,
            "warning",
            lambda msg, *args, **kw: messages.append(msg % args if args else msg),
        )
        async with make_engine(tmp_path) as eng:
            await eng.read_and_recover()
        assert any(f"valid_end_offset={len(good)}" in m and f"file_size={len(good) + 4}" in m for m in messages)


class TestRotation:
    async def test_should_rotate_by_event_count(self, tmp_path):
        async with make_engine(tmp_path, max_segment_events=3, max_segment_bytes=10**9) as eng:
            for i in range(2):
                await eng.append("agent", "c", "step", {"i": i})
            assert not eng.should_rotate()
            await eng.append("agent", "c", "step", {"i": 2})
            assert eng.should_rotate()

    async def test_should_rotate_by_bytes(self, tmp_path):
        async with make_engine(tmp_path, max_segment_events=10**9, max_segment_bytes=500) as eng:
            await eng.append("agent", "c", "step", {"blob": "x" * 100})
            assert not eng.should_rotate()
            await eng.append("agent", "c", "step", {"blob": "x" * 500})
            assert eng.should_rotate()

    async def test_rotate_archives_old_segment_and_writes_snapshot_first(self, tmp_path):
        clock = FakeClock()
        async with make_engine(tmp_path, clock=clock) as eng:
            for i in range(3):
                await eng.append("agent", "c", "step", {"i": i})
            old_bytes = eng.paths.active.read_bytes()
            archive = await eng.rotate_with_snapshot(lambda: {"entities": {"agent/c": {"i": 2}}})

            expected_stamp = datetime.fromtimestamp(clock.value, tz=UTC).strftime("%Y%m%d_%H%M%S")
            assert archive.name == f"s1.{expected_stamp}.jsonl"
            assert archive.read_bytes() == old_bytes  # old segment retained untouched

            frames = read_frames(eng.paths.active)
            assert len(frames) == 1
            snapshot = frames[0]
            assert snapshot.op == "snapshot" and snapshot.ns == "session" and snapshot.entity_id == "*"
            assert snapshot.seq == 3  # seq continues across rotation
            assert snapshot.payload == {"entities": {"agent/c": {"i": 2}}}
            assert eng.next_seq == 4
            assert eng.bytes_since_snapshot == 0 and eng.events_since_snapshot == 0
            assert not eng.paths.snapshot_tmp.exists()

            env = await eng.append("agent", "c", "step", {"i": 3})
            assert env.seq == 4
            assert [f.seq for f in read_frames(eng.paths.active)] == [3, 4]

    async def test_recover_after_rotation_reads_only_latest_segment(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            for i in range(3):
                await eng.append("agent", "c", "step", {"i": i})
            await eng.rotate_with_snapshot(lambda: {"base": 1})
            await eng.append("agent", "c", "step", {"i": 3})
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert [r.op for r in result.records] == ["snapshot", "step"]
            assert result.source_path == eng.paths.active
            assert eng.next_seq == 5
            assert eng.events_since_snapshot == 1  # snapshot itself is not counted

    async def test_same_second_rotations_get_suffixes_and_never_overwrite(self, tmp_path):
        frozen = lambda: 1733000000.0
        async with make_engine(tmp_path, clock=frozen) as eng:
            archives = []
            for i in range(4):
                await eng.append("agent", "c", "step", {"i": i})
                archives.append(await eng.rotate_with_snapshot(lambda: {"n": 1}))
        stamp = datetime.fromtimestamp(1733000000.0, tz=UTC).strftime("%Y%m%d_%H%M%S")
        assert [a.name for a in archives] == [
            f"s1.{stamp}.jsonl",
            f"s1.{stamp}_1.jsonl",
            f"s1.{stamp}_2.jsonl",
            f"s1.{stamp}_3.jsonl",
        ]
        assert len({a.read_bytes() for a in archives}) == 4

    async def test_large_snapshot_does_not_cause_rotation_storm(self, tmp_path):
        async with make_engine(tmp_path, max_segment_bytes=300, max_segment_events=1000) as eng:
            await eng.append("agent", "c", "step", {})
            await eng.rotate_with_snapshot(lambda: {"blob": "x" * 5000})
            assert eng.paths.active.stat().st_size > 300  # snapshot alone exceeds the threshold
            assert not eng.should_rotate()
            await eng.append("agent", "c", "step", {"i": 1})
            assert not eng.should_rotate()
            await eng.append("agent", "c", "step", {"blob": "y" * 400})
            assert eng.should_rotate()  # needs a further max_segment_bytes of net increment

    async def test_large_snapshot_not_counted_after_restart(self, tmp_path):
        async with make_engine(tmp_path, max_segment_bytes=300) as eng:
            await eng.append("agent", "c", "step", {})
            await eng.rotate_with_snapshot(lambda: {"blob": "x" * 5000})
        async with make_engine(tmp_path, max_segment_bytes=300) as eng:
            await eng.read_and_recover()
            assert eng.bytes_since_snapshot == 0
            assert not eng.should_rotate()

    async def test_event_threshold_after_snapshot_resets_per_segment(self, tmp_path):
        async with make_engine(tmp_path, max_segment_events=2, max_segment_bytes=10**9) as eng:
            await eng.append("agent", "c", "step", {})
            await eng.append("agent", "c", "step", {})
            assert eng.should_rotate()
            await eng.rotate_with_snapshot(dict)
            assert not eng.should_rotate()
            await eng.append("agent", "c", "step", {})
            assert not eng.should_rotate()
            await eng.append("agent", "c", "step", {})
            assert eng.should_rotate()

    async def test_rotation_on_fresh_session_creates_snapshot_without_archive(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            archive = await eng.rotate_with_snapshot(lambda: {"b": 1})
            assert archive is None
            assert [f.op for f in read_frames(eng.paths.active)] == ["snapshot"]
            assert eng.paths.list_archives() == []

    async def test_snapshot_builder_failure_leaves_everything_untouched(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {})
            before = eng.paths.active.read_bytes()

            def boom():
                raise RuntimeError("builder failed")

            with pytest.raises(RuntimeError, match="builder failed"):
                await eng.rotate_with_snapshot(boom)
            assert eng.paths.active.read_bytes() == before
            assert eng.paths.list_archives() == []
            await eng.append("agent", "c", "step", {})

    async def test_unserializable_snapshot_leaves_everything_untouched(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {})
            before = eng.paths.active.read_bytes()
            with pytest.raises(ValueError):
                await eng.rotate_with_snapshot(lambda: {"x": float("nan")})
            assert eng.paths.active.read_bytes() == before
            assert not eng.paths.snapshot_tmp.exists()

    async def test_rotation_failure_after_tmp_forces_recovery_and_loses_nothing(self, tmp_path, monkeypatch):
        async with make_engine(tmp_path) as eng:
            await eng.append("agent", "c", "step", {"i": 0})

            def failing_replace(src, dst):
                raise OSError("replace failed")

            monkeypatch.setattr(engine_module.os, "replace", failing_replace)
            with pytest.raises(OSError, match="replace failed"):
                await eng.rotate_with_snapshot(lambda: {"b": 1})
            monkeypatch.undo()

            # Active was already renamed to an archive: next use must recover from it
            # and demand a snapshot instead of silently appending to a snapshot-less segment.
            with pytest.raises(SnapshotRequiredError):
                await eng.append("agent", "c", "step", {"i": 1})
            assert not eng.paths.snapshot_tmp.exists()
            await eng.rotate_with_snapshot(lambda: {"b": 2})
            await eng.append("agent", "c", "step", {"i": 1})
            assert [f.op for f in read_frames(eng.paths.active)] == ["snapshot", "step"]


class TestCrashWindowRecovery:
    async def _two_segments(self, tmp_path):
        async with make_engine(tmp_path) as eng:
            for i in range(2):
                await eng.append("agent", "c", "step", {"i": i})
            archive = await eng.rotate_with_snapshot(lambda: {"b": 1})
            await eng.append("agent", "c", "step", {"i": 2})
            return eng.paths, archive

    async def test_leftover_snapshot_tmp_is_removed(self, tmp_path):
        paths, _ = await self._two_segments(tmp_path)
        paths.snapshot_tmp.write_bytes(b"half-written snapshot")
        active_before = paths.active.read_bytes()
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert not paths.snapshot_tmp.exists()
            assert result.source_path == paths.active
            assert paths.active.read_bytes() == active_before

    async def test_missing_active_falls_back_to_latest_archive_and_requires_snapshot(self, tmp_path):
        paths, archive = await self._two_segments(tmp_path)
        paths.active.unlink()  # crash between rename and replace
        paths.snapshot_tmp.write_bytes(b"partial")
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.from_archive
            assert result.source_path == archive
            assert [r.payload.get("i") for r in result.records] == [0, 1]
            assert not paths.snapshot_tmp.exists()
            assert eng.needs_snapshot
            assert eng.next_seq == 2
            with pytest.raises(SnapshotRequiredError):
                await eng.append("agent", "c", "step", {})
            archived_again = await eng.rotate_with_snapshot(lambda: {"b": "rebuilt"})
            assert archived_again is None  # nothing to archive
            assert not eng.needs_snapshot
            frames = read_frames(paths.active)
            assert frames[0].op == "snapshot" and frames[0].seq == 2
            env = await eng.append("agent", "c", "step", {})
            assert env.seq == 3

    async def test_empty_active_falls_back_to_archive(self, tmp_path):
        paths, archive = await self._two_segments(tmp_path)
        paths.active.write_bytes(b"")
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.from_archive and result.source_path == archive

    async def test_corrupt_active_head_truncated_then_falls_back_to_archive(self, tmp_path):
        paths, archive = await self._two_segments(tmp_path)
        paths.active.write_bytes(b"\x00\x01garbage")
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.from_archive and result.truncated
            assert result.source_path == archive
            assert paths.active.stat().st_size == 0

    async def test_picks_newest_valid_archive_skipping_empty_ones(self, tmp_path):
        async with make_engine(tmp_path, clock=FakeClock(step=10.0)) as eng:
            await eng.append("agent", "c", "step", {"gen": 1})
            await eng.rotate_with_snapshot(lambda: {"gen": 2})
            await eng.append("agent", "c", "step", {"gen": 2})
            newest = await eng.rotate_with_snapshot(lambda: {"gen": 3})
            paths = eng.paths
        paths.active.unlink()
        # A bogus, newer, empty archive must be skipped.
        bogus = paths.archive_path("20991231_235959")
        bogus.write_bytes(b"")
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.source_path == newest

    async def test_archive_tail_corruption_is_tolerated_but_never_truncated(self, tmp_path):
        paths, archive = await self._two_segments(tmp_path)
        paths.active.unlink()
        append_bytes(archive, b"half")
        size = archive.stat().st_size
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.from_archive and len(result.records) == 2
            assert archive.stat().st_size == size  # archives are read-only history

    async def test_nothing_salvageable_starts_fresh(self, tmp_path):
        paths, archive = await self._two_segments(tmp_path)
        paths.active.unlink()
        archive.write_bytes(b"corrupt")
        async with make_engine(tmp_path) as eng:
            result = await eng.read_and_recover()
            assert result.records == [] and result.source_path is None
            assert eng.next_seq == 0 and not eng.needs_snapshot


class TestSingleWriterLock:
    async def test_second_engine_for_same_session_is_rejected(self, tmp_path):
        async with make_engine(tmp_path) as first:
            second = make_engine(tmp_path)
            with pytest.raises(SessionLockConflictError):
                await second.open()
            with pytest.raises(SessionLockConflictError):
                await second.append("agent", "c", "step", {})
            await first.append("agent", "c", "step", {})
            assert not second.is_open

    async def test_reopen_after_close(self, tmp_path):
        first = make_engine(tmp_path)
        await first.append("agent", "c", "step", {})
        await first.close()
        async with make_engine(tmp_path) as second:
            result = await second.read_and_recover()
            assert len(result.records) == 1

    async def test_different_sessions_in_same_root_are_independent(self, tmp_path):
        async with make_engine(tmp_path, "a") as a, make_engine(tmp_path, "b") as b:
            await a.append("agent", "c", "step", {"s": "a"})
            await b.append("agent", "c", "step", {"s": "b"})
            assert read_frames(a.paths.active)[0].payload == {"s": "a"}
            assert read_frames(b.paths.active)[0].payload == {"s": "b"}

    async def test_close_is_idempotent_and_keeps_files(self, tmp_path):
        eng = make_engine(tmp_path)
        await eng.append("agent", "c", "step", {})
        await eng.close()
        await eng.close()
        assert eng.paths.active.exists() and eng.paths.lock.exists()

    async def test_close_releases_fd_so_file_can_be_removed_on_windows(self, tmp_path):
        eng = make_engine(tmp_path)
        await eng.append("agent", "c", "step", {})
        await eng.close()
        eng.paths.active.unlink()  # would raise PermissionError if an fd leaked
        eng.paths.lock.unlink()

    async def test_engine_can_be_reused_after_close(self, tmp_path):
        eng = make_engine(tmp_path)
        await eng.append("agent", "c", "step", {"i": 0})
        await eng.close()
        env = await eng.append("agent", "c", "step", {"i": 1})
        assert env.seq == 1
        await eng.close()


class TestSegmentThresholdCompatibility:
    async def test_legacy_1mib_segment_recovers_cleanly_under_default_8mib(self, tmp_path):
        # Write a legacy 1 MiB segment containing a snapshot plus >1 MiB net delta (<1000 events).
        big_delta = "x" * (1024 * 1024 + 512)
        async with make_engine(tmp_path, max_segment_bytes=1024 * 1024) as legacy:
            await legacy.rotate_with_snapshot(lambda: {"entities": []})
            await legacy.append("agent", "c", "step", {"blob": big_delta})
            assert legacy.should_rotate() is True
            expected_bytes = legacy.bytes_since_snapshot
            expected_seq = legacy.next_seq

        async with SingleSessionJsonlEngine(tmp_path, "s1", fsync=False) as current:
            result = await current.read_and_recover()
            assert len(result.records) == 2
            assert result.records[1].payload == {"blob": big_delta}
            assert current.next_seq == expected_seq
            assert current.bytes_since_snapshot == expected_bytes
            assert current.events_since_snapshot == 1
            assert current.should_rotate() is False

    async def test_8mib_segment_recovers_under_1mib_and_marks_should_rotate(self, tmp_path):
        big_delta = "y" * (1024 * 1024 + 256)
        async with SingleSessionJsonlEngine(tmp_path, "s1", fsync=False) as eng8:
            await eng8.rotate_with_snapshot(lambda: {"entities": []})
            await eng8.append("agent", "c", "step", {"blob": big_delta})
            assert eng8.should_rotate() is False

        async with make_engine(tmp_path, max_segment_bytes=1024 * 1024) as eng1:
            result = await eng1.read_and_recover()
            assert len(result.records) == 2
            assert result.records[1].payload == {"blob": big_delta}
            assert eng1.should_rotate() is True


class TestOffloadEncode:
    async def test_public_engine_captures_mutable_payload_on_event_loop(self, tmp_path, monkeypatch):
        loop = asyncio.get_running_loop()
        loop_tid = threading.get_ident()
        encode_tids: list[int] = []
        entered_write = asyncio.Event()
        release_write = threading.Event()

        real_build = engine_module.build_envelope
        real_encode = engine_module.encode_line
        real_append_sync = SingleSessionJsonlEngine._append_sync

        def spy_build(*args, **kwargs):
            encode_tids.append(threading.get_ident())
            return real_build(*args, **kwargs)

        def spy_encode(*args, **kwargs):
            encode_tids.append(threading.get_ident())
            return real_encode(*args, **kwargs)

        def slow_append_sync(self, envelope, line):
            loop.call_soon_threadsafe(entered_write.set)
            assert release_write.wait(5)
            return real_append_sync(self, envelope, line)

        monkeypatch.setattr(engine_module, "build_envelope", spy_build)
        monkeypatch.setattr(engine_module, "encode_line", spy_encode)
        monkeypatch.setattr(SingleSessionJsonlEngine, "_append_sync", slow_append_sync)

        async with make_engine(tmp_path) as eng:
            await eng.read_and_recover()
            payload = {"nested": [1]}
            task = asyncio.create_task(eng.append("agent", "c", "step", payload))
            await asyncio.wait_for(entered_write.wait(), 5)
            payload["nested"].append(2)
            release_write.set()
            await task
            assert encode_tids == [loop_tid, loop_tid]
            assert read_frames(eng.paths.active)[0].payload == {"nested": [1]}

    async def test_for_checkpointer_offloads_encode_for_append_and_rotate(self, tmp_path, monkeypatch):
        loop_tid = threading.get_ident()
        build_tids: list[int] = []
        encode_tids: list[int] = []
        builder_tids: list[int] = []

        real_build = engine_module.build_envelope
        real_encode = engine_module.encode_line

        def spy_build(*args, **kwargs):
            build_tids.append(threading.get_ident())
            return real_build(*args, **kwargs)

        def spy_encode(*args, **kwargs):
            encode_tids.append(threading.get_ident())
            return real_encode(*args, **kwargs)

        monkeypatch.setattr(engine_module, "build_envelope", spy_build)
        monkeypatch.setattr(engine_module, "encode_line", spy_encode)

        async with SingleSessionJsonlEngine._for_checkpointer(tmp_path, "s1", fsync=False) as eng:
            await eng.read_and_recover()
            await eng.append("agent", "c", "step", {"k": "v"})

            def snapshot_builder():
                builder_tids.append(threading.get_ident())
                return {"entities": [{"ns": "agent", "entity_id": "c", "snapshot": {"k": "v"}}]}

            await eng.rotate_with_snapshot(snapshot_builder)

        assert builder_tids == [loop_tid]
        assert len(build_tids) == 2 and all(tid != loop_tid for tid in build_tids)
        assert len(encode_tids) == 2 and all(tid != loop_tid for tid in encode_tids)

    async def test_offloaded_and_inline_encode_produce_identical_bytes(self, tmp_path):
        nested_payload = {"z_key": 1, "a_key": {"y_inner": "first", "b_inner": "second"}}
        snap_payload = {"entities": [{"ns": "workflow", "entity_id": "wf", "snapshot": {"z": 1, "a": 2}}]}

        dir_inline = tmp_path / "inline"
        dir_offload = tmp_path / "offload"
        async with SingleSessionJsonlEngine(dir_inline, "s1", fsync=False, clock=FakeClock(1733000000.0, 1.0)) as e1:
            await e1.append("agent", "c", "step", nested_payload)
            arch1 = await e1.rotate_with_snapshot(lambda: snap_payload)
            await e1.append("agent", "c", "final", nested_payload)
            active1 = e1.paths.active.read_bytes()
            archive1 = arch1.read_bytes()

        async with SingleSessionJsonlEngine._for_checkpointer(
            dir_offload, "s1", fsync=False, clock=FakeClock(1733000000.0, 1.0)
        ) as e2:
            await e2.append("agent", "c", "step", nested_payload)
            arch2 = await e2.rotate_with_snapshot(lambda: snap_payload)
            await e2.append("agent", "c", "final", nested_payload)
            active2 = e2.paths.active.read_bytes()
            archive2 = arch2.read_bytes()

        assert active1 == active2
        assert archive1 == archive2

    async def test_offloaded_executor_dispatch_counts(self, tmp_path, monkeypatch):
        loop = asyncio.get_running_loop()
        dispatches = {"n": 0}
        real_run_in_executor = loop.run_in_executor

        def counted(*args, **kwargs):
            dispatches["n"] += 1
            return real_run_in_executor(*args, **kwargs)

        monkeypatch.setattr(loop, "run_in_executor", counted)

        # Cold open + append = 2 dispatches (1 recover + 1 combined encode/append).
        eng = SingleSessionJsonlEngine._for_checkpointer(tmp_path, "s1", fsync=False)
        await eng.append("agent", "c", "step", {"i": 0})
        assert dispatches["n"] == 2

        # Hot append = 1 dispatch.
        dispatches["n"] = 0
        await eng.append("agent", "c", "step", {"i": 1})
        assert dispatches["n"] == 1

        # Hot rotate = 1 dispatch.
        dispatches["n"] = 0
        await eng.rotate_with_snapshot(lambda: {"entities": []})
        assert dispatches["n"] == 1
        await eng.close()

    async def test_offloaded_clock_thread_affinity_and_archive_fallback_clock_count(self, tmp_path):
        loop_tid = threading.get_ident()
        clock_tids: list[int] = []
        now = {"v": 1733000000.0}

        def spy_clock() -> float:
            clock_tids.append(threading.get_ident())
            now["v"] += 1.0
            return now["v"]

        async with SingleSessionJsonlEngine._for_checkpointer(
            tmp_path, "s1", fsync=False, clock=spy_clock
        ) as eng:
            await eng.read_and_recover()
            await eng.append("agent", "c", "step", {"i": 0})
            assert clock_tids == [loop_tid]

            # Rotating a non-empty active calls clock on loop (snapshot ts) then worker (archive name).
            clock_tids.clear()
            await eng.rotate_with_snapshot(lambda: {"entities": []})
            assert len(clock_tids) == 2
            assert clock_tids[0] == loop_tid
            assert clock_tids[1] != loop_tid
            active_path = eng.paths.active

        # Archive fallback with missing active calls clock once (on loop) for snapshot ts only.
        active_path.unlink()
        clock_tids.clear()
        async with SingleSessionJsonlEngine._for_checkpointer(
            tmp_path, "s1", fsync=False, clock=spy_clock
        ) as eng2:
            rec = await eng2.read_and_recover()
            assert rec.from_archive is True
            await eng2.rotate_with_snapshot(lambda: {"entities": []})
            assert clock_tids == [loop_tid]

    async def test_offloaded_encode_value_error_never_touches_disk_or_marks_broken(self, tmp_path, monkeypatch):
        append_calls = {"n": 0}
        rotate_calls = {"n": 0}
        restore_calls = {"n": 0}

        real_append = SingleSessionJsonlEngine._append_sync
        real_rotate = SingleSessionJsonlEngine._rotate_sync
        real_restore = SingleSessionJsonlEngine._restore_after_failed_write_sync

        def spy_append(self, *args, **kwargs):
            append_calls["n"] += 1
            return real_append(self, *args, **kwargs)

        def spy_rotate(self, *args, **kwargs):
            rotate_calls["n"] += 1
            return real_rotate(self, *args, **kwargs)

        def spy_restore(self, *args, **kwargs):
            restore_calls["n"] += 1
            return real_restore(self, *args, **kwargs)

        monkeypatch.setattr(SingleSessionJsonlEngine, "_append_sync", spy_append)
        monkeypatch.setattr(SingleSessionJsonlEngine, "_rotate_sync", spy_rotate)
        monkeypatch.setattr(SingleSessionJsonlEngine, "_restore_after_failed_write_sync", spy_restore)

        async with SingleSessionJsonlEngine._for_checkpointer(tmp_path, "s1", fsync=False) as eng:
            await eng.append("agent", "c", "step", {"ok": 1})
            size_before = eng.paths.active.stat().st_size
            seq_before = eng.next_seq
            append_calls["n"] = 0

            with pytest.raises(ValueError):
                await eng.append("agent", "c", "step", {"bad": float("nan")})
            assert append_calls["n"] == 0
            assert restore_calls["n"] == 0
            assert eng._broken is False
            assert eng.next_seq == seq_before
            assert eng.paths.active.stat().st_size == size_before

            with pytest.raises(ValueError):
                await eng.rotate_with_snapshot(lambda: {"bad": float("inf")})
            assert rotate_calls["n"] == 0
            assert eng._recovered is True
            assert not eng.paths.snapshot_tmp.exists()
            assert eng.paths.active.stat().st_size == size_before

            # Also cover failure inside encode_line (after build_envelope succeeds).
            def failing_encode(_envelope):
                raise ValueError("forced encode_line failure")

            monkeypatch.setattr(engine_module, "encode_line", failing_encode)
            with pytest.raises(ValueError, match="forced encode_line failure"):
                await eng.append("agent", "c", "step", {"ok": 2})
            assert append_calls["n"] == 0
            assert restore_calls["n"] == 0
            assert eng._broken is False
            assert eng.next_seq == seq_before
            assert eng.paths.active.stat().st_size == size_before

            with pytest.raises(ValueError, match="forced encode_line failure"):
                await eng.rotate_with_snapshot(lambda: {"ok": 2})
            assert rotate_calls["n"] == 0
            assert eng._recovered is True
            assert not eng.paths.snapshot_tmp.exists()
            assert eng.paths.active.stat().st_size == size_before
            monkeypatch.undo()

            # Subsequent valid write succeeds cleanly.
            env = await eng.append("agent", "c", "final", {"ok": 2})
            assert env.seq == seq_before
            assert len(read_frames(eng.paths.active)) == 2
