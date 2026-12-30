# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the evolvable-workspace frontmatter primitives (design-v5 block A).

Covers ``body_sha256`` (the evolution baseline comparison value),
``read_frontmatter`` (hand-written bodies, malformed frontmatter raising
``ValueError``), ``write_frontmatter`` round-trip and ``atomic_write``.
"""

import sys

import pytest

from openjiuwen.agent_teams.team_workspace.frontmatter import (
    atomic_write,
    body_sha256,
    read_frontmatter,
    write_frontmatter,
)


class TestBodySha256:
    """The body hash is the single evolution comparison value."""

    def test_deterministic(self):
        assert body_sha256("hello") == body_sha256("hello")

    def test_differs_by_content(self):
        assert body_sha256("hello") != body_sha256("hello world")


class TestReadFrontmatter:
    """Frontmatter splitting and degradation rules."""

    def test_parses_meta_and_body(self):
        text = "---\nkind: prompt\nname: x\n---\nbody line"
        meta, body = read_frontmatter(text)
        assert meta == {"kind": "prompt", "name": "x"}
        assert body == "body line"

    def test_no_frontmatter_is_handwritten_body(self):
        text = "plain body"
        meta, body = read_frontmatter(text)
        assert meta == {}
        assert body == "plain body"

    def test_unterminated_delimiter_yields_full_text(self):
        text = "---\nkind: prompt\nbody line"
        meta, body = read_frontmatter(text)
        assert meta == {}
        assert body == text

    def test_malformed_yaml_raises(self):
        text = "---\nkind: [unclosed\n---\nbody"
        with pytest.raises(ValueError):
            read_frontmatter(text)

    def test_non_dict_meta_raises(self):
        text = "---\n- list\n- item\n---\nbody"
        with pytest.raises(ValueError):
            read_frontmatter(text)


class TestWriteFrontmatter:
    """Write → read round-trip keeps meta and body byte-faithfully."""

    def test_round_trip(self):
        meta = {"kind": "prompt", "name": "x", "baseline_sha256": "abc", "evolved": False}
        text = write_frontmatter(meta, "the body")
        parsed_meta, body = read_frontmatter(text)
        assert parsed_meta == meta
        assert body == "the body"

    def test_round_trip_preserves_trailing_newline(self):
        """A body-final ``\\n`` must survive the round-trip.

        ``body_sha256`` feeds the evolution judgement: if the write side hashed
        a body with a trailing newline and the read side returned it without,
        the hashes would never match and an untouched file would read as
        evolved. Byte-faithful body extraction keeps write → read hash-identical.
        """
        meta = {"kind": "prompt", "name": "x", "baseline_sha256": "abc", "evolved": False}
        body = "line1\nline2\n"
        text = write_frontmatter(meta, body)
        parsed_meta, round_tripped = read_frontmatter(text)
        assert parsed_meta == meta
        assert round_tripped == body
        assert body_sha256(round_tripped) == body_sha256(body)

    def test_round_trip_preserves_crlf(self):
        """Line endings inside the body are preserved byte-faithfully."""
        meta = {"kind": "prompt", "name": "x", "baseline_sha256": "abc", "evolved": False}
        body = "line1\r\nline2\r\n"
        text = write_frontmatter(meta, body)
        parsed_meta, round_tripped = read_frontmatter(text)
        assert parsed_meta == meta
        assert round_tripped == body


class TestAtomicWrite:
    """Atomic write lands the file at the target path."""

    def test_writes_file_and_creates_parents(self, tmp_path):
        target = tmp_path / "a" / "b" / "f.md"
        atomic_write(target, "content")
        assert target.read_text(encoding="utf-8") == "content"

    def test_replaces_existing(self, tmp_path):
        target = tmp_path / "f.md"
        atomic_write(target, "first")
        atomic_write(target, "second")
        assert target.read_text(encoding="utf-8") == "second"

    def test_concurrent_writers_do_not_share_temp_name(self, tmp_path):
        """Concurrent writers to one target must not collide on a shared .tmp.

        Regression for GitCode #2994 / GitHub #4500: a fixed ``<name>.tmp``
        caused FileNotFoundError on replace, published another writer's
        content, and exposed empty/torn reads.
        """
        import threading

        target = tmp_path / "member_prompt.md"
        text_a = "A" * 20000
        text_b = "B" * 20000
        errors, torn = [], []
        lock = threading.Lock()
        stop, ready = threading.Event(), threading.Event()

        def writer(text):
            ready.wait()
            for _ in range(60):
                try:
                    atomic_write(target, text)
                except Exception as exc:
                    with lock:
                        errors.append(f"{type(exc).__name__}: {exc}")

        def reader():
            ready.wait()
            while not stop.is_set():
                try:
                    data = target.read_text(encoding="utf-8")
                except FileNotFoundError:
                    continue
                except PermissionError:
                    # Windows sharing violation while a writer replaces target.
                    continue
                except OSError as exc:
                    with lock:
                        errors.append(f"reader {type(exc).__name__}: {exc}")
                    continue
                # Empty/torn reads are exactly the #2994 symptom: never allow "".
                if data not in (text_a, text_b):
                    with lock:
                        torn.append(len(data))

        writers = [threading.Thread(target=writer, args=(text_a,)),
                   threading.Thread(target=writer, args=(text_b,))]
        rd = threading.Thread(target=reader)
        for th in writers + [rd]:
            th.start()
        ready.set()
        for th in writers:
            th.join(timeout=30)
        stop.set()
        for th in writers + [rd]:
            th.join(timeout=10)
            assert not th.is_alive(), "worker thread did not finish"

        assert not errors, errors[:5]
        assert not torn, torn[:5]
        assert target.read_text(encoding="utf-8") in (text_a, text_b)
        assert not [q for q in tmp_path.iterdir() if q.name.endswith(".tmp")], (
            "temp files must be cleaned up"
        )

    def test_multiline_text_roundtrip(self, tmp_path):
        """Multiline text must round-trip without double newline translation."""
        target = tmp_path / "multiline.md"
        text = "---\nkind: member\n---\nline1\nline2\n"
        atomic_write(target, text)
        assert target.read_text(encoding="utf-8") == text
        # CRLF on Windows / LF on POSIX: at most one translation, matching Path.write_text.
        expected_raw = text.replace("\n", "\r\n") if sys.platform == "win32" else text
        assert target.read_bytes() == expected_raw.encode("utf-8")

    def test_no_shared_fixed_tmp_name_left_behind(self, tmp_path):
        """Each call uses a unique temp name and leaves no fixed <name>.tmp."""
        target = tmp_path / "f.md"
        atomic_write(target, "one")
        atomic_write(target, "two")
        assert target.read_text(encoding="utf-8") == "two"
        assert not (tmp_path / "f.md.tmp").exists()
        assert list(tmp_path.iterdir()) == [target]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
    def test_preserves_existing_mode_and_umask_default(self, tmp_path):
        """New and existing modes match Path.write_text (umask baseline)."""
        import os
        import stat

        reference = tmp_path / "reference.md"
        reference.write_text("x", encoding="utf-8")
        expected_mode = stat.S_IMODE(reference.stat().st_mode)

        target = tmp_path / "f.md"
        atomic_write(target, "first")
        assert stat.S_IMODE(target.stat().st_mode) == expected_mode
        os.chmod(target, 0o640)
        atomic_write(target, "second")
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
