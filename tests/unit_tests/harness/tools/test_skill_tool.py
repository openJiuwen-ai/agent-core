# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from pathlib import Path
import tempfile
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.core.sys_operation import SysOperationCard, OperationMode, LocalWorkConfig
from openjiuwen.harness.tools import SkillTool
from openjiuwen.harness.tools.skills.skill_tool import (
    SKILL_TOOL_MARKDOWN_IMAGES_HINT,
    SKILL_TOOL_MARKDOWN_IMAGES_VISION_HINT,
    SKILL_TOOL_MARKDOWN_VIDEOS_HINT,
    _build_skill_directory_ascii_tree,
)


@pytest.fixture
def temp_dir():
    dir_path = tempfile.mkdtemp()
    yield dir_path
    shutil.rmtree(dir_path)

@pytest_asyncio.fixture(name="sys_op")
async def sys_op_fixture():
    await Runner.start()
    card_id = "test_skill_tool_op"
    card = SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=LocalWorkConfig(
        shell_allowlist=[]
    ))
    Runner.resource_mgr.add_sys_operation(card)
    op = Runner.resource_mgr.get_sys_operation(card_id)
    yield op
    Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
    await Runner.stop()

def _write_skill(
    root: Path,
    name: str,
    description: str,
    body: str,
) -> Path:
    """Create a minimal skill directory with SKILL.md."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\n"
        f"description: {description}\n"
        "---\n\n"
        f"# {name}\n{body}",
        encoding="utf-8",
    )
    return Skill(name=name, description=description, directory=skill_dir)

def _write_skill_reference_file(
    root: Path,
    skill_name: str,
    relative_directory: str,
    body: str,
) -> Path:
    """Create a minimal skill directory with SKILL.md."""
    file_dir = root / skill_name / relative_directory
    file_dir.parent.mkdir(parents=True, exist_ok=True)
    file_dir.write_text(
        f"{body}",
        encoding="utf-8",
    )

def _data_contains_str(data: dict, query_str: str):
    for val in data.values():
        if query_str in val:
            return True
    return False

@pytest.mark.asyncio
async def test_skill_tool(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    skill_list = []
    skill = _write_skill(skills_root, "test_skill_1", "skill description 1", "skill body 1")
    skill_list.append(skill)

    def get_skill_list():
        return skill_list
    
    skill_tool = SkillTool(sys_op, get_skill_list)

    skill_res = await skill_tool.invoke({"skill_name": "test_skill_1", "relative_file_path": ""})
    assert skill_res.success is True
    assert _data_contains_str(skill_res.data, str(skill.directory))
    assert _data_contains_str(skill_res.data, "skill body 1")

@pytest.mark.asyncio
async def test_skill_tool_invalid_skill(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    skill_list = []
    skill = _write_skill(skills_root, "test_skill_1", "skill description 1", "skill body 1")
    skill_list.append(skill)

    def get_skill_list():
        return skill_list
    
    skill_tool = SkillTool(sys_op, get_skill_list)

    skill_res = await skill_tool.invoke({"skill_name": "test_skill_2", "relative_file_path": ""})
    assert skill_res.success is False
    assert skill_res.error is not None

@pytest.mark.asyncio
async def test_skill_tool_reference_file(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    skill_list = []
    skill = _write_skill(skills_root, "test_skill_1", "skill description 1", "skill body 1")
    _write_skill_reference_file(skills_root, "test_skill_1", "reference/temp_file.md", "test_skill_1 temp file content")
    skill_list.append(skill)

    def get_skill_list():
        return skill_list
    
    skill_tool = SkillTool(sys_op, get_skill_list)

    skill_res = await skill_tool.invoke({"skill_name": "test_skill_1", "relative_file_path": "reference/temp_file.md"})
    assert skill_res.success is True
    assert _data_contains_str(skill_res.data, "test_skill_1 temp file content")

@pytest.mark.asyncio
async def test_skill_tool_invalid_reference_file(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    skill_list = []
    skill = _write_skill(skills_root, "test_skill_1", "skill description 1", "skill body 1")
    _write_skill_reference_file(skills_root, "test_skill_1", "reference/temp_file.md", "test_skill_1 temp file content")
    skill_list.append(skill)

    def get_skill_list():
        return skill_list
    
    skill_tool = SkillTool(sys_op, get_skill_list)

    skill_res = await skill_tool.invoke({"skill_name": "test_skill_1", "relative_file_path": "reference/unknown_file.md"})
    assert skill_res.success is False
    assert skill_res.error is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "relative_file_path",
    [
        "../outside.md",
        "reference/../../outside.md",
        r"reference\..\..\outside.md",
        "/absolute/outside.md",
        r"C:\absolute\outside.md",
    ],
)
async def test_skill_tool_rejects_unsafe_reference_paths(temp_dir, relative_file_path):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    skill = _write_skill(skills_root, "test_skill_1", "description", "body")
    read_file = AsyncMock()
    operation = SimpleNamespace(fs=lambda: SimpleNamespace(read_file=read_file))
    skill_tool = SkillTool(operation, lambda: [skill])

    skill_res = await skill_tool.invoke(
        {
            "skill_name": "test_skill_1",
            "relative_file_path": relative_file_path,
        }
    )

    assert skill_res.success is False
    assert "Invalid relative_file_path" in skill_res.error
    read_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_skill_tool_hint_mode_adds_image_and_video_hints(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    body = (
        "See ![landing](images/landing.png) and "
        "![demo](videos/demo.mp4) in this skill."
    )
    skill = _write_skill(skills_root, "media_skill", "skill with media", body)
    skill_tool = SkillTool(sys_op, lambda: [skill], multimodal_skill_mode="hint")

    skill_res = await skill_tool.invoke({"skill_name": "media_skill"})

    assert skill_res.success is True
    assert "content" in skill_res.data
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT in skill_res.data["content"]
    assert SKILL_TOOL_MARKDOWN_VIDEOS_HINT in skill_res.data["content"]
    assert "images/landing.png" in skill_res.data["content"]


@pytest.mark.asyncio
async def test_skill_tool_hint_mode_uses_vision_hint_when_image_multimodal_disabled(
    sys_op,
    temp_dir,
):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    body = "See ![landing](images/landing.png) in this skill."
    skill = _write_skill(skills_root, "media_skill", "skill with media", body)
    skill_tool = SkillTool(
        sys_op,
        lambda: [skill],
        multimodal_skill_mode="hint",
        enable_read_image_multimodal=False,
    )

    skill_res = await skill_tool.invoke({"skill_name": "media_skill"})

    assert skill_res.success is True
    assert "content" in skill_res.data
    assert SKILL_TOOL_MARKDOWN_IMAGES_VISION_HINT in skill_res.data["content"]
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT not in skill_res.data["content"]


@pytest.mark.asyncio
async def test_skill_tool_non_hint_mode_skips_media_hints(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    body = "See ![landing](images/landing.png) in this skill."
    skill = _write_skill(skills_root, "media_skill", "skill with media", body)
    skill_tool = SkillTool(sys_op, lambda: [skill], multimodal_skill_mode="attach")

    skill_res = await skill_tool.invoke({"skill_name": "media_skill"})

    assert skill_res.success is True
    # ``content`` is always present now; what "attach" mode must not do is put
    # the markdown-images hint into the text the model reads.
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT not in skill_res.data["skill_content"]
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT not in skill_res.data["content"]


@pytest.mark.asyncio
async def test_skill_tool_includes_directory_tree_and_nested_skills(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    parent = _write_skill(skills_root, "pptx-craft", "parent skill", "parent body")
    _write_skill(parent.directory, "designer", "designer skill", "designer body")
    _write_skill(parent.directory, "outline-planner", "planner skill", "planner body")
    (parent.directory / "scripts").mkdir()
    (parent.directory / "scripts" / "run.js").write_text("console.log(1)", encoding="utf-8")
    # Skipped noise dirs should not appear in the tree.
    (parent.directory / "node_modules").mkdir()
    (parent.directory / "node_modules" / "pkg").mkdir()
    (parent.directory / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")

    skill_tool = SkillTool(sys_op, lambda: [parent])
    skill_res = await skill_tool.invoke({"skill_name": "pptx-craft"})

    assert skill_res.success is True
    tree = skill_res.data["directory_tree"]
    assert isinstance(tree, list) and len(tree) == 1
    tree_text = tree[0]
    assert "pptx-craft/" in tree_text
    assert "designer/" in tree_text
    assert "outline-planner/" in tree_text
    assert "scripts/" in tree_text
    assert "run.js" in tree_text
    assert "node_modules" not in tree_text
    assert skill_res.data["directory_tree_truncated"] is False
    assert skill_res.data["discovered_skill_names"] == [
        "designer",
        "outline-planner",
    ]
    assert skill_res.data["discovered_skill_names_truncated"] is False


@pytest.mark.asyncio
async def test_skill_tool_nested_skill_hint_spells_a_call_that_works(sys_op, temp_dir):
    """The nested-skill note must steer away from the call that fails.

    A nested directory is not registered as a top-level skill, so
    ``skill_tool(skill_name="designer")`` is both the obvious next step and an
    error. The note names the parent explicitly and shows the working call.
    """
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    parent = _write_skill(skills_root, "pptx-craft", "parent skill", "parent body")
    _write_skill(parent.directory, "designer", "designer skill", "designer body")

    skill_tool = SkillTool(sys_op, lambda: [parent])
    skill_res = await skill_tool.invoke({"skill_name": "pptx-craft"})

    content = skill_res.data["content"]
    # The skill body itself still leads.
    assert "parent body" in content
    assert 'skill_tool(skill_name="pptx-craft", relative_file_path="designer/SKILL.md")' in content
    assert 'skill_tool(skill_name="designer")' in content
    assert "not** top-level skills" in content


@pytest.mark.asyncio
async def test_skill_tool_loads_nested_skill_via_relative_path(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    parent = _write_skill(skills_root, "pptx-craft", "parent skill", "parent body")
    _write_skill(parent.directory, "designer", "designer skill", "designer body")

    skill_tool = SkillTool(sys_op, lambda: [parent])
    skill_res = await skill_tool.invoke(
        {
            "skill_name": "pptx-craft",
            "relative_file_path": "designer/SKILL.md",
        }
    )

    assert skill_res.success is True
    assert "designer body" in skill_res.data["skill_content"]
    assert "designer" in skill_res.data["discovered_skill_names"]


@pytest.fixture
def versioned_skill_link(tmp_path: Path) -> Path:
    import errno

    target = Path(".versions/demo/sha111")
    (tmp_path / target).mkdir(parents=True)
    link = tmp_path / "skills" / "demo"
    link.parent.mkdir()
    try:
        link.symlink_to(Path("..") / target, target_is_directory=True)
    except NotImplementedError:
        pytest.skip("symlink creation not supported on this platform")
    except OSError as exc:
        skip_errnos = (errno.EPERM, errno.EACCES, errno.ENOSYS, errno.ENOTSUP)
        if exc.errno in skip_errnos or getattr(exc, "winerror", None) == 1314:
            pytest.skip(f"symlink creation unavailable: {exc}")
        raise
    return link


@pytest.mark.asyncio
async def test_skill_tool_keeps_symlink_name_in_directory_layout(sys_op, versioned_skill_link):
    skill = Skill(name="demo", description="demo skill", directory=versioned_skill_link)
    (skill.directory / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    (skill.directory / "references").mkdir()
    (skill.directory / "references" / "contract.json").write_text("{}", encoding="utf-8")
    _write_skill(skill.directory, "designer", "designer skill", "designer body")

    skill_tool = SkillTool(sys_op, lambda: [skill])
    res = await skill_tool.invoke({"skill_name": "demo"})

    assert res.success is True
    tree = res.data["directory_tree"][0]
    assert tree.splitlines()[0] == "demo/"
    assert "sha111/" not in tree
    assert tree.count("SKILL.md") == 2
    assert "references/" in tree
    assert "contract.json" in tree
    assert "designer/" in tree
    assert res.data["discovered_skill_names"] == ["designer"]

    model_text = skill_tool.render_for_llm(res)
    assert "## Directory layout\n```\ndemo/\n" in model_text
    assert "sha111/" not in model_text


def test_skill_directory_tree_keeps_relative_symlink_name(versioned_skill_link, monkeypatch):
    monkeypatch.chdir(versioned_skill_link.parent)
    tree, _, error = _build_skill_directory_ascii_tree(Path("demo"))
    assert error is None
    assert tree[0].splitlines()[0] == "demo/"


def test_skill_directory_tree_resolves_dot_and_parent_names(tmp_path, monkeypatch):
    child = tmp_path / "sha111" / "designer"
    child.mkdir(parents=True)
    monkeypatch.chdir(child)

    current, _, current_error = _build_skill_directory_ascii_tree(Path("."))
    parent, _, parent_error = _build_skill_directory_ascii_tree(Path(".."))
    assert current_error is None
    assert parent_error is None
    assert current[0].splitlines()[0] == "designer/"
    assert parent[0].splitlines()[0] == "sha111/"


@pytest.mark.asyncio
async def test_skill_tool_directory_walk_tolerates_symlink_cycles(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    parent = _write_skill(skills_root, "cyclic", "cyclic skill", "body")
    loop_dir = parent.directory / "loop"
    loop_dir.mkdir()
    try:
        (loop_dir / "back").symlink_to(parent.directory, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not supported on this platform/user")

    skill_tool = SkillTool(sys_op, lambda: [parent])
    skill_res = await skill_tool.invoke({"skill_name": "cyclic"})

    assert skill_res.success is True
    assert "cyclic/" in skill_res.data["directory_tree"][0]
    assert skill_res.data["discovered_skill_names"] == []


@pytest.mark.asyncio
async def test_skill_tool_media_hint_content_keeps_directory_layout(sys_op, temp_dir):
    """The model reads data['content'] alone; layout must be embedded there."""
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    parent = _write_skill(
        skills_root,
        "pptx-craft",
        "parent skill",
        "See ![landing](images/landing.png) and use nested skills.",
    )
    _write_skill(parent.directory, "designer", "designer skill", "designer body")

    skill_tool = SkillTool(sys_op, lambda: [parent], multimodal_skill_mode="hint")
    skill_res = await skill_tool.invoke({"skill_name": "pptx-craft"})

    assert skill_res.success is True
    assert "content" in skill_res.data
    assert "directory_tree" in skill_res.data
    assert "designer" in skill_res.data["discovered_skill_names"]
    assert "## Directory layout" in skill_res.data["content"]
    assert "designer/" in skill_res.data["content"]
    assert "## Nested skills" in skill_res.data["content"]
    assert "designer/SKILL.md" in skill_res.data["content"]

    model_text = skill_tool.render_for_llm(skill_res)
    assert "## Directory layout" in model_text
    assert "designer/SKILL.md" in model_text
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT in model_text
