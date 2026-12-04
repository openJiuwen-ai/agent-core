# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""refresh_read_state_after_trusted_update: host post-processors rewrite files in place."""

from __future__ import annotations

import pytest

from openjiuwen.harness.tools import filesystem as fs


@pytest.fixture(autouse=True)
def _isolated_registry(monkeypatch):
    monkeypatch.setattr(fs, "_FILE_READ_REGISTRY", {})


def _track(path, *, content, is_partial=False, total_lines=0, read_ranges=None):
    st = path.stat()
    fs._FILE_READ_REGISTRY[str(path)] = fs._FileReadState(
        mtime_ns=st.st_mtime_ns,
        size_bytes=st.st_size,
        is_partial=is_partial,
        content=content,
        total_lines=total_lines,
        read_ranges=read_ranges,
    )


def test_full_read_record_follows_rewritten_file(tmp_path):
    target = tmp_path / "a.py"
    target.write_text("print(1)\n", encoding="utf-8")
    _track(target, content="print(1)\n", total_lines=1, read_ranges=[(1, 1)])

    target.write_text("# header\nprint(1)\n", encoding="utf-8")
    refreshed = fs.refresh_read_state_after_trusted_update([str(target)])

    state = fs._FILE_READ_REGISTRY[str(target)]
    st = target.stat()
    assert refreshed == [str(target)]
    assert (state.mtime_ns, state.size_bytes) == (st.st_mtime_ns, st.st_size)
    assert state.content == "# header\nprint(1)\n"
    assert state.total_lines == 2
    assert state.read_ranges == [(1, 2)]
    assert state.is_partial is False


def test_partial_read_stays_partial(tmp_path):
    target = tmp_path / "big.txt"
    target.write_text("".join(f"line {i}\n" for i in range(10)), encoding="utf-8")
    _track(target, content=None, is_partial=True, total_lines=10, read_ranges=[(1, 3)])

    target.write_text("wm\n" + target.read_text(encoding="utf-8"), encoding="utf-8")
    fs.refresh_read_state_after_trusted_update([str(target)])

    state = fs._FILE_READ_REGISTRY[str(target)]
    assert state.is_partial is True
    assert state.content is None
    assert state.read_ranges == [(1, 3)]
    assert state.total_lines == 11
    assert state.size_bytes == target.stat().st_size


def test_untracked_unchanged_and_sandbox_records_are_left_alone(tmp_path):
    untracked = tmp_path / "new.txt"
    untracked.write_text("x", encoding="utf-8")
    unchanged = tmp_path / "same.txt"
    unchanged.write_text("same", encoding="utf-8")
    _track(unchanged, content="same")
    sandboxed = tmp_path / "box.txt"
    sandboxed.write_text("box", encoding="utf-8")
    fs._FILE_READ_REGISTRY[str(sandboxed)] = fs._FileReadState(
        mtime_ns=0, size_bytes=0, is_partial=False, content="box",
    )
    before = dict(fs._FILE_READ_REGISTRY)

    refreshed = fs.refresh_read_state_after_trusted_update(
        [str(untracked), str(unchanged), str(sandboxed), "", "\\\\host\\share\\x.txt"],
    )

    assert refreshed == []
    assert fs._FILE_READ_REGISTRY == before
    assert str(untracked) not in fs._FILE_READ_REGISTRY


def test_path_spelling_differences_still_match(tmp_path):
    target = tmp_path / "sub" / "b.md"
    target.parent.mkdir()
    target.write_text("hi\n", encoding="utf-8")
    _track(target, content="hi\n", total_lines=1, read_ranges=[(1, 1)])

    target.write_text("hi\nwatermark\n", encoding="utf-8")
    spelled = str(tmp_path / "sub" / "." / "b.md")
    assert fs.refresh_read_state_after_trusted_update([spelled]) == [str(target)]
