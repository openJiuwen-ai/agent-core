# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for skills published through directory symlinks."""

import errno
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.skills import SkillManager
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.core.sys_operation.cwd import get_cwd, init_cwd, set_cwd
from tests.unit_tests.agent.skill.test_skill_system_mock import MockFS, _make_skill_md

pytestmark = pytest.mark.asyncio


def _write_skill(directory: Path, version: str) -> None:
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(f"---\ndescription: {version}\n---\nDemo instructions\n", encoding="utf-8")


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except NotImplementedError as exc:
        pytest.skip(f"Directory symlinks unavailable: {exc}")
    except OSError as exc:
        unsupported = (errno.EPERM, errno.EACCES, errno.ENOSYS, errno.ENOTSUP)
        if exc.errno not in unsupported and getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip(f"Directory symlinks unavailable: {exc}")


@pytest.fixture
def local_operation(tmp_path):
    work = tmp_path.resolve() / "work"
    (work / "sub").mkdir(parents=True)
    _write_skill(work / "agent_skills/.versions/demo/sha111", "v1")
    card = SysOperationCard(
        id=f"skill_symlink_{uuid4().hex}",
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(restrict_to_sandbox=True, sandbox_root=[str(work)]),
    )
    assert Runner.resource_mgr.add_sys_operation(card).is_ok()
    try:
        yield work, Runner.resource_mgr.get_sys_operation(card.id)
    finally:
        assert Runner.resource_mgr.remove_sys_operation(card.id).is_ok()


@pytest.fixture
def linked_skill(local_operation):
    work, sys_op = local_operation
    _symlink(work / "agent_skills/demo", Path(".versions/demo/sha111"))
    return work, sys_op


@pytest.mark.parametrize(
    ("cwd", "entry"),
    [
        (".", "agent_skills"),
        (".", "{work}/agent_skills"),
        (".", "agent_skills/demo"),
        (".", "{work}/agent_skills/demo"),
        ("sub", "../agent_skills/demo"),
    ],
)
async def test_register_keeps_logical_directory(linked_skill, cwd, entry):
    work, sys_op = linked_skill
    init_cwd(str(work / cwd))
    mgr = SkillManager(sys_op.id)

    await mgr.register(Path(entry.format(work=work)))

    assert mgr.get_names() == ["demo"]
    assert mgr.get("demo").directory == work / "agent_skills/demo"


@pytest.mark.parametrize("absolute", [False, True])
async def test_direct_file_keeps_input_parent(linked_skill, absolute):
    work, sys_op = linked_skill
    init_cwd(str(work))
    directory = Path("agent_skills/demo")
    if absolute:
        directory = work / directory
    mgr = SkillManager(sys_op.id)

    await mgr.register(directory / "SKILL.md")

    assert mgr.get_names() == ["demo"]
    assert mgr.get("demo").directory == directory


async def test_register_from_logical_skill_cwd(local_operation):
    work, sys_op = local_operation
    demo = work / "agent_skills/demo"
    # init_cwd resolves existing symlinks. Publish the link after the task has entered demo.
    demo.mkdir()
    init_cwd(str(demo))
    demo.rmdir()
    _symlink(demo, Path(".versions/demo/sha111"))
    mgr = SkillManager(sys_op.id)

    await mgr.register(Path("."))

    assert mgr.get_names() == ["demo"]
    assert mgr.get("demo").directory == demo


@pytest.mark.parametrize("entry", ["link/../demo", "discarded\x00/../demo"])
async def test_local_parent_traversal_precedes_symlink_resolution(local_operation, entry):
    work, sys_op = local_operation
    init_cwd(str(work))
    (work / "versions/v1").mkdir(parents=True)
    _symlink(work / "link", Path("versions/v1"))
    _write_skill(work / "demo", "root demo")
    _write_skill(work / "versions/demo", "nested demo")
    mgr = SkillManager(sys_op.id)

    await mgr.register(Path(entry))

    skill = mgr.get("demo")
    assert skill.description == "root demo"
    assert skill.directory == work / "demo"
    result = await sys_op.fs().read_file(str(skill.directory / "SKILL.md"))
    assert result.code == 0
    assert "description: root demo" in result.data.content


async def test_direct_file_symlink_loop_keeps_fs_error(local_operation):
    work, sys_op = local_operation
    init_cwd(str(work))
    _symlink(work / "loop", Path("loop"))
    mgr = SkillManager(sys_op.id)

    with pytest.raises(FileNotFoundError):
        await mgr.register(Path("sub/../loop/demo/SKILL.md"))
    assert mgr.get_names() == []


@pytest.mark.parametrize("operation", ["list_directories", "list_files"])
async def test_local_registration_keeps_initial_cwd(linked_skill, operation):
    work, sys_op = linked_skill
    init_cwd(str(work))
    fs = sys_op.fs()
    original = getattr(fs, operation)

    async def list_then_change_cwd(path, *, recursive):
        result = await original(path, recursive=recursive)
        set_cwd(str(work / "sub"))
        return result

    mgr = SkillManager(sys_op.id)
    with patch.object(fs, operation, list_then_change_cwd):
        await mgr.register(Path("agent_skills/demo"))

    assert Path(get_cwd()) == work / "sub"
    assert mgr.get_names() == ["demo"]
    skill = mgr.get("demo")
    assert skill.directory == work / "agent_skills/demo"
    result = await fs.read_file(str(skill.directory / "SKILL.md"))
    assert result.code == 0
    assert "description: v1" in result.data.content


async def test_agent_prompt_and_read_after_cwd_change(linked_skill):
    work, sys_op = linked_skill
    init_cwd(str(work))
    agent = ReActAgent(card=AgentCard(name="skill-demo", description="Skill registration"))
    try:
        agent.configure(ReActAgentConfig(sys_operation_id=sys_op.id))
        await agent.register_skill("agent_skills")
        prompt = agent._skill_util.get_skill_prompt()
        assert "Skill name: demo" in prompt
        assert f"Skill directory: {work / 'agent_skills/demo'}" in prompt
        assert "sha111" not in prompt

        skill = agent._skill_util.skill_manager.get("demo")
        set_cwd(str(work / "sub"))
        result = await sys_op.fs().read_file(str(skill.directory / "SKILL.md"))
        assert result.code == 0
        assert "Demo instructions" in result.data.content
    finally:
        await agent.aclose()


async def test_atomic_switch_requires_overwrite_and_refreshes_description(linked_skill):
    work, sys_op = linked_skill
    init_cwd(str(work))
    mgr = SkillManager(sys_op.id)
    root = Path("agent_skills")
    await mgr.register(root)
    assert mgr.get_names() == ["demo"]
    assert mgr.get("demo").description == "v1"

    new_version = Path(".versions/demo/sha222")
    _write_skill(work / root / new_version, "v2")
    link = work / root / "demo"
    if os.name == "nt":
        link.unlink()
        _symlink(link, new_version)
    else:
        temporary = work / root / "demo.next"
        _symlink(temporary, new_version)
        os.replace(temporary, link)

    with pytest.raises(ValueError, match="^Skill already exists: demo$"):
        await mgr.register(root, overwrite=False)
    assert mgr.get("demo").description == "v1"
    await mgr.register(root, overwrite=True)
    assert mgr.get_names() == ["demo"]
    assert mgr.get("demo").directory == work / root / "demo"
    assert mgr.get("demo").description == "v2"


async def test_sandbox_rejects_symlink_outside_root(linked_skill):
    work, sys_op = linked_skill
    init_cwd(str(work))
    outside = work.parent / "outside"
    _write_skill(outside, "outside")
    _symlink(work / "agent_skills/escape", outside)
    mgr = SkillManager(sys_op.id)

    await mgr.register(Path("agent_skills"))
    assert mgr.get_names() == ["demo"]
    with pytest.raises(FileNotFoundError, match="outside sandbox"):
        await mgr.register(Path("agent_skills/escape"))
    assert mgr.get_names() == ["demo"]


async def test_register_through_parent_symlink(linked_skill):
    work, sys_op = linked_skill
    init_cwd(str(work))
    _symlink(work / "catalog", Path("agent_skills"))
    mgr = SkillManager(sys_op.id)

    await mgr.register(Path("catalog/demo"))

    assert mgr.get_names() == ["demo"]
    assert mgr.get("demo").directory == work / "catalog/demo"


@pytest.fixture
def remote_operation():
    fs = MockFS()
    sys_op = SimpleNamespace(fs=lambda: fs)
    with (
        patch.object(Runner.resource_mgr, "get_sys_operation", return_value=sys_op),
        patch("openjiuwen.core.sys_operation.cwd.get_cwd", side_effect=AssertionError("Unexpected host CWD lookup")),
    ):
        yield sys_op


@pytest.mark.parametrize("mode", [None, OperationMode.SANDBOX])
async def test_remote_read_path_and_logical_identity(remote_operation, mode):
    if mode is not None:
        remote_operation.mode = mode
    fs = remote_operation.fs()
    root = "/workspace/agent_skills"
    demo = f"{root}/demo"
    version_md = f"{root}/.versions/demo/sha111/SKILL.md"
    plain_md = "/workspace/skills/plain/SKILL.md"
    fs.add_subdir(root, demo)
    fs.add_file(demo, version_md, _make_skill_md("v1"))
    fs.add_file("agent_skills/demo", version_md, _make_skill_md("v1"))
    fs.add_file("skills/plain", plain_md, _make_skill_md("plain"))
    mgr = SkillManager("remote")
    with patch.object(fs, "read_file", wraps=fs.read_file) as read_file:
        await mgr.register(Path(root))
        read_file.assert_awaited_once_with(str(Path(version_md)), mode="text", encoding="utf-8")
        assert mgr.get_names() == ["demo"]
        assert mgr.get("demo").directory == Path(demo)

        await mgr.register(Path("agent_skills/demo"), overwrite=True)
        read_file.assert_awaited_with(str(Path(version_md)), mode="text", encoding="utf-8")
        assert mgr.get("demo").directory == Path("agent_skills/demo")

        await mgr.register(Path("skills/plain"))
        read_file.assert_awaited_with(str(Path(plain_md)), mode="text", encoding="utf-8")
        assert mgr.get("plain").directory == Path(plain_md).parent


@pytest.mark.parametrize(
    ("entry", "name"),
    [
        (r"C:\virtual\single_skill", "single_skill"),
        (r"skills\demo", "demo"),
        (r"C:/virtual\single_skill", "single_skill"),
        (r"\\srv\share\demo", "demo"),
    ],
)
async def test_mock_fs_mixed_separators(remote_operation, entry, name):
    remote_operation.fs().add_file(entry, f"{entry}/SKILL.md", _make_skill_md())
    mgr = SkillManager("remote")

    await mgr.register(Path(entry))

    assert mgr.get_names() == [name]
    assert mgr.get(name).directory == Path(entry.replace("\\", "/"))


@pytest.mark.parametrize("entry", ["C:\\", "\\\\srv\\share\\", "/", "."])
async def test_remote_root_uses_discovered_directory(remote_operation, entry):
    remote_operation.fs().add_file(entry, "/ws/demo/SKILL.md", _make_skill_md())
    mgr = SkillManager("remote")

    await mgr.register(Path(entry))

    assert mgr.get_names() == ["demo"]
    assert mgr.get("demo").directory == Path("/ws/demo")


async def test_sandbox_parent_traversal_uses_gateway_directory(remote_operation):
    remote_operation.mode = OperationMode.SANDBOX
    fs = remote_operation.fs()
    entry = "/ws/link/../demo"
    fs.add_file(entry, "/ws/versions/demo/SKILL.md", _make_skill_md("versions demo"))
    fs.add_file("/ws/demo", "/ws/demo/SKILL.md", _make_skill_md("wrong demo"))
    mgr = SkillManager("remote")

    await mgr.register(Path(entry))

    skill = mgr.get("demo")
    assert skill.description == "versions demo"
    result = await fs.read_file(str(skill.directory / "SKILL.md"))
    assert result.code == 0
    assert result.data.content == _make_skill_md("versions demo")
    assert skill.directory == Path("/ws/versions/demo")
