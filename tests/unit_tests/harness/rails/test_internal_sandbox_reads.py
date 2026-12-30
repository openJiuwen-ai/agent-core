# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Internal rails must host-read bind-mounted files instead of sandbox download."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.harness.rails.memory.coding_memory_rail import CodingMemoryRail
from openjiuwen.harness.rails.memory.memory_rail import MemoryRail
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail
from openjiuwen.harness.workspace.workspace import Workspace


class _CountingFs:
    def __init__(self) -> None:
        self.reads: list[str] = []

    async def read_file(self, path: str, **kwargs):
        self.reads.append(path)
        return SimpleNamespace(code=0, data=SimpleNamespace(content="from-sandbox"))


class _SandboxSysOp:
    def __init__(self) -> None:
        self.mode = OperationMode.SANDBOX
        self._fs = _CountingFs()

    def fs(self) -> _CountingFs:
        return self._fs


class _LocalSysOp:
    def __init__(self) -> None:
        self.mode = OperationMode.LOCAL
        self._fs = _CountingFs()

    def fs(self) -> _CountingFs:
        return self._fs


def _write_skill(root: Path) -> Path:
    skill_dir = root / "demo-skill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\ndescription: demo\n---\n\n# demo\n", encoding="utf-8")
    return skill_md


@pytest.mark.asyncio
async def test_memory_rail_reads_host_daily_file_under_sandbox(tmp_path: Path) -> None:
    today = datetime.now(tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    daily_dir = tmp_path / "memory" / "daily_memory"
    daily_dir.mkdir(parents=True)
    (daily_dir / f"{today}.md").write_text("host daily fact\n", encoding="utf-8")

    rail = MemoryRail(embedding_config=Mock())
    rail.workspace = Workspace(root_path=str(tmp_path))
    sys_op = _SandboxSysOp()
    rail.sys_operation = sys_op

    content = await rail._load_recent_daily_memory()

    assert content is not None
    assert "host daily fact" in content
    assert sys_op.fs().reads == []


@pytest.mark.asyncio
async def test_memory_rail_keeps_local_sys_operation(tmp_path: Path) -> None:
    today = datetime.now(tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    daily_dir = tmp_path / "memory" / "daily_memory"
    daily_dir.mkdir(parents=True)
    (daily_dir / f"{today}.md").write_text("host daily fact\n", encoding="utf-8")

    rail = MemoryRail(embedding_config=Mock())
    rail.workspace = Workspace(root_path=str(tmp_path))
    sys_op = _LocalSysOp()
    rail.sys_operation = sys_op

    content = await rail._load_recent_daily_memory()

    assert content is not None
    assert "from-sandbox" in content
    assert sys_op.fs().reads


@pytest.mark.asyncio
async def test_memory_rail_falls_back_when_host_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = datetime.now(tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    daily_dir = tmp_path / "memory" / "daily_memory"
    daily_dir.mkdir(parents=True)
    (daily_dir / f"{today}.md").write_text("host daily fact\n", encoding="utf-8")

    async def _boom(*_args, **_kwargs):
        raise OSError("host read failed")

    monkeypatch.setattr(
        "openjiuwen.harness.rails.memory.memory_rail.read_host_text",
        _boom,
    )
    rail = MemoryRail(embedding_config=Mock())
    rail.workspace = Workspace(root_path=str(tmp_path))
    sys_op = _SandboxSysOp()
    rail.sys_operation = sys_op

    content = await rail._load_recent_daily_memory()

    assert content is not None
    assert "from-sandbox" in content
    assert sys_op.fs().reads


@pytest.mark.asyncio
async def test_coding_memory_reads_host_file_under_sandbox(tmp_path: Path) -> None:
    memory_dir = tmp_path / "coding_memory"
    memory_dir.mkdir()
    memory_file = memory_dir / "MEMORY.md"
    memory_file.write_text("index from host\n", encoding="utf-8")

    rail = CodingMemoryRail(str(memory_dir), embedding_config=Mock())
    sys_op = _SandboxSysOp()
    rail.sys_operation = sys_op

    index = await rail._read_memory_index()
    body = await rail._read_file_safe(str(memory_file))

    assert index == "index from host"
    assert body == "index from host\n"
    assert sys_op.fs().reads == []


@pytest.mark.asyncio
async def test_coding_memory_falls_back_when_host_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_dir = tmp_path / "coding_memory"
    memory_dir.mkdir()
    memory_file = memory_dir / "MEMORY.md"
    memory_file.write_text("index from host\n", encoding="utf-8")

    async def _boom(*_args, **_kwargs):
        raise OSError("host read failed")

    monkeypatch.setattr(
        "openjiuwen.harness.rails.memory.coding_memory_rail.read_host_text",
        _boom,
    )
    rail = CodingMemoryRail(str(memory_dir), embedding_config=Mock())
    sys_op = _SandboxSysOp()
    rail.sys_operation = sys_op

    index = await rail._read_memory_index()
    body = await rail._read_file_safe(str(memory_file))

    assert index == "from-sandbox"
    assert body == "from-sandbox"
    assert sys_op.fs().reads


@pytest.mark.asyncio
async def test_skill_rail_reads_host_skill_under_sandbox(tmp_path: Path) -> None:
    skill_md = _write_skill(tmp_path)
    rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
    sys_op = _SandboxSysOp()
    rail.sys_operation = sys_op

    text = await rail._read_skill_text(skill_md, head=4)

    assert "description: demo" in text
    assert sys_op.fs().reads == []


@pytest.mark.asyncio
async def test_skill_rail_falls_back_when_skill_symlink_escapes_host(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("HOST_SECRET\n", encoding="utf-8")
    skill_dir = tmp_path / "demo-skill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    try:
        skill_md.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation not supported on this platform/user")

    rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
    sys_op = _SandboxSysOp()
    rail.sys_operation = sys_op

    text = await rail._read_skill_text(skill_md)

    assert text == "from-sandbox"
    assert "HOST_SECRET" not in text
    assert sys_op.fs().reads == [str(skill_md)]


@pytest.mark.asyncio
async def test_skill_rail_falls_back_when_sandbox_host_file_missing(tmp_path: Path) -> None:
    missing = tmp_path / "ghost" / "SKILL.md"
    rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
    sys_op = _SandboxSysOp()
    rail.sys_operation = sys_op

    text = await rail._read_skill_text(missing)

    assert text == "from-sandbox"
    assert sys_op.fs().reads == [str(missing)]


@pytest.mark.asyncio
async def test_skill_rail_keeps_local_sys_operation(tmp_path: Path) -> None:
    skill_md = _write_skill(tmp_path)
    rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
    sys_op = _LocalSysOp()
    rail.sys_operation = sys_op

    text = await rail._read_skill_text(skill_md)

    assert text == "from-sandbox"
    assert sys_op.fs().reads == [str(skill_md)]
