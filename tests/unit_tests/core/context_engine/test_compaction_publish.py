# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.context_engine.compaction import CompactionDraft, CompactionError


class _Message:
    def __init__(self, content: str) -> None:
        self._content = content

    def model_dump(self, *, mode: str = "json") -> dict[str, str]:
        del mode
        return {"content": self._content}


class _FakeFs:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, bytes, str]] = []

    async def write_file(self, path: str, content: bytes, *, mode: str = "text", **kwargs) -> SimpleNamespace:
        del kwargs
        if self.fail:
            raise OSError("disk full")
        self.calls.append((path, content, mode))
        Path(path).write_bytes(content)
        return SimpleNamespace(code=0)


class _FakeSysOperation:
    def __init__(self, fs: _FakeFs) -> None:
        self._fs = fs

    def fs(self) -> _FakeFs:
        return self._fs


def _draft(tmp_path: Path, fs: _FakeFs) -> CompactionDraft:
    draft = object.__new__(CompactionDraft)
    draft.root = tmp_path / "staging"
    draft.workspace = tmp_path / "workspace"
    draft.seeded_files = set()
    draft.original = SimpleNamespace(sys_operation=lambda: _FakeSysOperation(fs))
    draft.root.mkdir()
    return draft


@pytest.mark.asyncio
async def test_publish_files_writes_binary_resources_as_bytes(tmp_path: Path) -> None:
    fs = _FakeFs()
    draft = _draft(tmp_path, fs)
    source = draft.root / "chart.png"
    payload = b"\x89PNG\r\n\x1a\n\xff\x00"
    source.write_bytes(payload)

    await draft.publish_files([_Message("see chart")])

    target = draft.workspace / "chart.png"
    assert target.read_bytes() == payload
    assert fs.calls == [(str(target), payload, "bytes")]


@pytest.mark.asyncio
async def test_publish_files_wraps_write_failure_as_compaction_error(tmp_path: Path) -> None:
    draft = _draft(tmp_path, _FakeFs(fail=True))
    (draft.root / "chart.png").write_bytes(b"\xff\x00")

    with pytest.raises(CompactionError) as error:
        await draft.publish_files([_Message("see chart")])

    assert error.value.code == "COMPACT_RESOURCE_WRITE_FAILED"
