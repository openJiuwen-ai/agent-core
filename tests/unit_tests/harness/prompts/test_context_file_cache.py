# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for caching context files by their on-disk identity."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.harness.prompts.sections import context as context_module
from openjiuwen.harness.prompts.sections.context import _read_context_file


class _FakeFs:
    """Filesystem double counting reads and serving current file contents."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    async def read_file(self, path: str):
        self.reads.append(path)
        try:
            content = Path(path).read_text(encoding="utf-8")
        except OSError:
            return SimpleNamespace(code=1, data=None)
        return SimpleNamespace(code=0, data=SimpleNamespace(content=content))


class _FakeSysOperation:
    """SysOperation double exposing only the mode and fs() the reader uses."""

    def __init__(self, mode=OperationMode.LOCAL) -> None:
        self.mode = mode
        self._fs = _FakeFs()

    def fs(self) -> _FakeFs:
        return self._fs


class _FakeWorkspace:
    """Workspace double mapping a file key straight to a path."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def get_node_path(self, file_key: str) -> Path:
        return self._path


@pytest.fixture(autouse=True)
def _clear_cache():
    context_module._CONTEXT_FILE_CACHE.clear()
    yield
    context_module._CONTEXT_FILE_CACHE.clear()


@pytest.fixture(name="agent_md")
def _agent_md(tmp_path: Path) -> Path:
    path = tmp_path / "AGENT.md"
    path.write_text("# Agent\n\nreal content that is not a template\n", encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_unchanged_file_is_read_once(agent_md: Path) -> None:
    """The whole point: an unchanged file must not be re-read every model call."""
    sys_op = _FakeSysOperation()
    workspace = _FakeWorkspace(agent_md)

    results = [await _read_context_file(sys_op, workspace, "AGENT.md") for _ in range(5)]

    assert len(sys_op.fs().reads) == 1
    assert all(item == results[0] for item in results)
    assert "real content" in results[0]


@pytest.mark.asyncio
async def test_replaced_workspace_file_with_preserved_timestamp(agent_md):
    op = _FakeSysOperation()
    workspace = _FakeWorkspace(agent_md)
    original = await _read_context_file(op, workspace, "AGENT.md")
    st = agent_md.stat()
    replacement = agent_md.with_suffix(".tmp")
    replacement.write_bytes(agent_md.read_bytes().replace(b"real", b"next"))
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    replacement.replace(agent_md)
    assert await _read_context_file(op, workspace, "AGENT.md") == original.replace("real", "next")
    assert len(op.fs().reads) == 2


@pytest.mark.asyncio
async def test_transient_local_read_failure_is_not_cached(agent_md, monkeypatch):
    op = _FakeSysOperation()
    workspace = _FakeWorkspace(agent_md)
    with monkeypatch.context() as patcher:
        async def failed_read(path):
            return SimpleNamespace(code=1, data=None)

        patcher.setattr(op.fs(), "read_file", failed_read)
        assert await _read_context_file(op, workspace, "AGENT.md") is None
    assert "real content" in await _read_context_file(op, workspace, "AGENT.md")


@pytest.mark.asyncio
async def test_edited_file_is_re_read(agent_md: Path) -> None:
    """A changed file must not be served from cache."""
    sys_op = _FakeSysOperation()
    workspace = _FakeWorkspace(agent_md)
    await _read_context_file(sys_op, workspace, "AGENT.md")

    agent_md.write_text("# Agent\n\ncompletely different content here\n", encoding="utf-8")
    result = await _read_context_file(sys_op, workspace, "AGENT.md")

    assert len(sys_op.fs().reads) == 2
    assert "completely different" in result


@pytest.mark.asyncio
async def test_same_size_edit_is_re_read(agent_md: Path) -> None:
    """Equal length must not defeat invalidation; mtime carries it."""
    agent_md.write_text("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n", encoding="utf-8")
    sys_op = _FakeSysOperation()
    workspace = _FakeWorkspace(agent_md)
    await _read_context_file(sys_op, workspace, "AGENT.md")

    stat_result = agent_md.stat()
    agent_md.write_text("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n", encoding="utf-8")
    os.utime(agent_md, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000))

    result = await _read_context_file(sys_op, workspace, "AGENT.md")
    assert len(sys_op.fs().reads) == 2
    assert result.startswith("bbbb")


@pytest.mark.asyncio
async def test_sandbox_reads_are_never_cached(agent_md: Path) -> None:
    """Under a sandbox the path names a file inside it, not this host's copy.

    Stamping against a same-named host file would serve content that was never
    read, so sandbox reads must stay on the uncached path.
    """
    sys_op = _FakeSysOperation(mode=OperationMode.SANDBOX)
    workspace = _FakeWorkspace(agent_md)

    for _ in range(3):
        await _read_context_file(sys_op, workspace, "AGENT.md")

    assert len(sys_op.fs().reads) == 3
    assert context_module._CONTEXT_FILE_CACHE == {}


@pytest.mark.asyncio
async def test_unfilled_template_result_is_cached(tmp_path: Path) -> None:
    """A rejected template resolves to None just as durably as content does."""
    path = tmp_path / "SOUL.md"
    path.write_text("<!-- TODO: fill me in -->\n", encoding="utf-8")
    sys_op = _FakeSysOperation()
    workspace = _FakeWorkspace(path)

    first = await _read_context_file(sys_op, workspace, "SOUL.md")
    second = await _read_context_file(sys_op, workspace, "SOUL.md")

    assert first is None and second is None
    # The None verdict came from a real read, so repeating it is wasted work.
    assert len(sys_op.fs().reads) == 1


@pytest.mark.asyncio
async def test_missing_file_is_not_cached(tmp_path: Path) -> None:
    """An absent file cannot be stamped, so it must stay retryable."""
    sys_op = _FakeSysOperation()
    workspace = _FakeWorkspace(tmp_path / "absent" / "AGENT.md")

    assert await _read_context_file(sys_op, workspace, "AGENT.md") is None
    assert await _read_context_file(sys_op, workspace, "AGENT.md") is None
    assert context_module._CONTEXT_FILE_CACHE == {}


@pytest.mark.asyncio
async def test_distinct_files_do_not_collide(tmp_path: Path) -> None:
    """Two context files must not serve each other's contents."""
    agent = tmp_path / "AGENT.md"
    soul = tmp_path / "SOUL.md"
    agent.write_text("agent file body, long enough to pass\n", encoding="utf-8")
    soul.write_text("soul file body, long enough to pass\n", encoding="utf-8")
    sys_op = _FakeSysOperation()

    agent_result = await _read_context_file(sys_op, _FakeWorkspace(agent), "AGENT.md")
    soul_result = await _read_context_file(sys_op, _FakeWorkspace(soul), "SOUL.md")

    assert "agent file body" in agent_result
    assert "soul file body" in soul_result


@pytest.mark.asyncio
async def test_local_prompt_reads_overlap_and_keep_section_order(tmp_path, monkeypatch):
    keys = context_module.CONTEXT_FILES
    sys_op = _FakeSysOperation()
    workspace = SimpleNamespace(get_node_path=lambda key: tmp_path / key)
    started = set()
    gates = {key: asyncio.Event() for key in keys}

    async def read(path):
        key = Path(path).name
        started.add(key)
        if len(started) == len(keys):
            gates[keys[-1]].set()
        await asyncio.wait_for(gates[key].wait(), 3)
        gates[keys[keys.index(key) - 1]].set()
        return SimpleNamespace(code=0, data=SimpleNamespace(content=f"custom workspace content for {key}"))

    monkeypatch.setattr(sys_op.fs(), "read_file", read)
    result = await context_module.build_context_file_sections(sys_op, workspace, language="en")
    assert list(result) == [context_module.CONTEXT_SECTION_BY_FILE[key] for key in keys]
    for key, section in zip(keys, result.values()):
        assert key in section.render("en")


@pytest.mark.asyncio
async def test_prompt_read_error_drains_siblings(monkeypatch):
    waiting, stopped = asyncio.Event(), asyncio.Event()

    async def read(_sys_op, _workspace, key):
        if key == "first":
            await waiting.wait()
            raise OSError("read failed")
        try:
            waiting.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(context_module, "_read_context_file", read)
    with pytest.raises(OSError, match="read failed"):
        await context_module._read_context_files(_FakeSysOperation(), object(), ["first", "second"])
    assert stopped.is_set()
