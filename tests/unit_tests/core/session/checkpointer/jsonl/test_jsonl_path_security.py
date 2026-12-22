# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import stat
from datetime import UTC, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.session.checkpointer.jsonl import path_security
from openjiuwen.core.session.checkpointer.jsonl.path_security import (
    resolve_session_files,
    validate_session_id,
)


@pytest.mark.parametrize("suffix", [".jsonl", ".snapshot.tmp", ".lock"])
def test_posix_leaf_links_still_require_containment(tmp_path, monkeypatch, suffix):
    root = tmp_path.resolve()
    leaf = root / ("s1" + suffix)
    resolve, lstat = Path.resolve, Path.lstat
    monkeypatch.setattr(path_security, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=stat.S_IFLNK) if p == leaf else lstat(p))
    monkeypatch.setattr(Path, "resolve", lambda p, **kw: root.parent / "escape" if p == leaf else resolve(p, **kw))
    with pytest.raises(ValueError, match="escapes root"):
        resolve_session_files(root, "s1")


def test_posix_regular_files_share_ancestor_checks_and_reject_root_redirect(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "s1.jsonl").touch()
    calls = []

    def resolve(path, **kw):
        calls.append(path)
        return path if len(calls) < 4 else root.parent

    monkeypatch.setattr(path_security, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(Path, "resolve", resolve)
    assert resolve_session_files(root, "s1").active == root / "s1.jsonl"
    assert calls == [root, root]
    with pytest.raises(ValueError, match="root changed"):
        resolve_session_files(root, "s1")


class TestValidateSessionId:
    @pytest.mark.parametrize("session_id", ["a", "sess_01", "A-b_C-9", "x" * 128, "conx", "COM10", "LPT0", "nul1"])
    def test_valid(self, session_id):
        validate_session_id(session_id)

    @pytest.mark.parametrize(
        "session_id",
        [
            "",
            ".",
            "..",
            "../x",
            "a/b",
            "a\\b",
            "/abs",
            "C:\\x",
            "a.b",
            "a b",
            "中文",
            "a\x00b",
            "a\nb",
            "abc\n",
            "a\tb",
            "x" * 129,
            None,
            123,
            b"abc",
        ],
    )
    def test_invalid_raises_value_error(self, session_id):
        with pytest.raises(ValueError):
            validate_session_id(session_id)

    @pytest.mark.parametrize(
        "session_id",
        ["CON", "con", "Prn", "AUX", "NUL", "nul", "COM1", "com9", "LPT1", "lpt9"],
    )
    def test_windows_reserved_names_rejected(self, session_id):
        with pytest.raises(ValueError):
            validate_session_id(session_id)


class TestResolveSessionFiles:
    def test_file_set_inside_root(self, tmp_path):
        paths = resolve_session_files(tmp_path, "sess_01")
        root = tmp_path.resolve()
        assert paths.active == root / "sess_01.jsonl"
        assert paths.snapshot_tmp == root / "sess_01.snapshot.tmp"
        assert paths.lock == root / "sess_01.lock"
        for p in (paths.active, paths.snapshot_tmp, paths.lock):
            p.relative_to(root)

    def test_pure_computation_creates_nothing(self, tmp_path):
        root = tmp_path / "not_created"
        resolve_session_files(root, "sess_01")
        assert not root.exists()

    @pytest.mark.parametrize("session_id", ["../evil", "CON", "a\x00b", "中文", "a b", "/etc/passwd"])
    def test_invalid_id_raises_and_creates_nothing(self, tmp_path, session_id):
        with pytest.raises(ValueError):
            resolve_session_files(tmp_path, session_id)
        assert list(tmp_path.iterdir()) == []

    def test_archive_path_format(self, tmp_path):
        paths = resolve_session_files(tmp_path, "sess_01")
        assert paths.archive_path("20261203_202849").name == "sess_01.20261203_202849.jsonl"
        assert paths.archive_path("20261203_202849", 2).name == "sess_01.20261203_202849_2.jsonl"

    def test_next_archive_path_uses_utc_and_suffix_on_collision(self, tmp_path):
        paths = resolve_session_files(tmp_path, "sess_01")
        moment = datetime(2026, 12, 3, 20, 28, 49, tzinfo=UTC)
        first = paths.next_archive_path(moment)
        assert first.name == "sess_01.20261203_202849.jsonl"
        first.write_text("x")
        second = paths.next_archive_path(moment)
        assert second.name == "sess_01.20261203_202849_1.jsonl"
        second.write_text("x")
        assert paths.next_archive_path(moment).name == "sess_01.20261203_202849_2.jsonl"

    def test_next_archive_path_converts_aware_local_time_to_utc(self, tmp_path):
        from datetime import timedelta

        paths = resolve_session_files(tmp_path, "s1")
        moment = datetime(2026, 12, 4, 4, 28, 49, tzinfo=timezone(timedelta(hours=8)))
        assert paths.next_archive_path(moment).name == "s1.20261203_202849.jsonl"

    def test_list_archives_sorted_and_isolated_per_session(self, tmp_path):
        paths = resolve_session_files(tmp_path, "s1")
        names = [
            "s1.20261203_202850.jsonl",
            "s1.20261203_202849_10.jsonl",
            "s1.20261203_202849.jsonl",
            "s1.20261203_202849_2.jsonl",
            # noise that must not match
            "s1.jsonl",
            "s1.snapshot.tmp",
            "s1.lock",
            "s1.2026_1.jsonl",
            "s10.20261203_202851.jsonl",
            "xs1.20261203_202851.jsonl",
            "s1.20261203_202851.jsonl.bak",
        ]
        for name in names:
            (tmp_path / name).write_text("x")
        assert [p.name for p in paths.list_archives()] == [
            "s1.20261203_202849.jsonl",
            "s1.20261203_202849_2.jsonl",
            "s1.20261203_202849_10.jsonl",
            "s1.20261203_202850.jsonl",
        ]

    def test_list_archives_without_root(self, tmp_path):
        assert resolve_session_files(tmp_path / "missing", "s1").list_archives() == []

    def test_symlink_escape_is_blocked(self, tmp_path):
        root = tmp_path / "root"
        outside = tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        link = root / "s1.jsonl"
        try:
            link.symlink_to(outside / "target.jsonl")
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation not permitted on this platform")
        with pytest.raises(ValueError):
            resolve_session_files(root, "s1")

    def test_list_archives_skips_symlink_escaping_root(self, tmp_path):
        root = tmp_path / "root"
        outside = tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        real = root / "s1.20261203_202849.jsonl"
        real.write_text("x")
        target = outside / "evil.jsonl"
        target.write_text("evil")
        link = root / "s1.20261203_202850.jsonl"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation not permitted on this platform")
        paths = resolve_session_files(root, "s1")
        assert [p.name for p in paths.list_archives()] == [real.name]

    def test_accepts_str_root(self, tmp_path):
        assert resolve_session_files(str(tmp_path), "s1").root == Path(tmp_path).resolve()
