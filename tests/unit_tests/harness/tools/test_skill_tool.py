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
    assert _data_contains_str(skill_res.data, skill.directory.as_posix())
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
async def test_skill_tool_rejects_non_skill_md_path(sys_op, temp_dir):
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
    assert skill_res.success is False
    assert skill_res.error is not None
    assert "SKILL.md" in skill_res.error

@pytest.mark.asyncio
async def test_skill_tool_reads_nested_skill_md(sys_op, temp_dir):
    skills_root = Path(temp_dir) / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    skill_list = []
    skill = _write_skill(skills_root, "test_skill_1", "skill description 1", "skill body 1")
    _write_skill_reference_file(skills_root, "test_skill_1", "subskill/SKILL.md", "nested skill body")
    skill_list.append(skill)

    def get_skill_list():
        return skill_list

    skill_tool = SkillTool(sys_op, get_skill_list)

    skill_res = await skill_tool.invoke({"skill_name": "test_skill_1", "relative_file_path": "subskill/SKILL.md"})
    assert skill_res.success is True
    assert _data_contains_str(skill_res.data, "nested skill body")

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
    assert "content" not in skill_res.data
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT not in skill_res.data["skill_content"]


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
    # The link back to the ancestor must be folded, not walked into: the tree
    # shows "back/" exactly once even though listings are lexical.
    assert skill_res.data["directory_tree"][0].count("back/") == 1
    assert skill_res.data["discovered_skill_names"] == []


@pytest.mark.asyncio
async def test_skill_tool_media_hint_content_keeps_directory_layout(sys_op, temp_dir):
    """AbilityManager uses data['content'] alone; layout must be embedded there."""
    from openjiuwen.core.single_agent.ability_manager import AbilityManager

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

    model_text = AbilityManager._build_tool_message_content(skill_res)
    assert "## Directory layout" in model_text
    assert "designer/SKILL.md" in model_text
    assert SKILL_TOOL_MARKDOWN_IMAGES_HINT in model_text


class _FakeFsItem:
    def __init__(self, name: str, path: str):
        self.name = name
        self.path = path


class _FakeFsResult:
    def __init__(self, items):
        self.code = 0
        self.message = "ok"
        self.data = SimpleNamespace(list_items=items)


class _CanonicalizingFakeFs:
    """Mimics a backend that resolves the queried path but reports its children.

    A real fs backend resolves the requested directory before listing it, so a
    symlink such as ``root/loop/back -> root`` lists ``root``'s children with
    ``root``-relative paths. This stands in for that behaviour where symlinks
    cannot be created (e.g. an unprivileged Windows run), so the cycle
    regression is covered on every platform.
    """

    def __init__(self, tree, links):
        self._tree = tree  # real path -> (dir names, file names)
        self._links = links  # requested path -> real path it points at

    async def list_directories(self, path, recursive=False):
        _dirs, canonical = self._resolve(path)
        return _FakeFsResult(
            [_FakeFsItem(name, f"{canonical}/{name}") for name in self._tree[canonical][0]]
        )

    async def list_files(self, path, recursive=False):
        _dirs, canonical = self._resolve(path)
        return _FakeFsResult(
            [_FakeFsItem(name, f"{canonical}/{name}") for name in self._tree[canonical][1]]
        )

    def _resolve(self, path):
        canonical = self._links.get(path, path)
        return self._tree[canonical], canonical


@pytest.mark.asyncio
async def test_collect_nested_skill_names_skips_symlink_cycle():
    from openjiuwen.harness.tools.skills.skill_tool import _collect_nested_skill_names

    root = "/skills/cyclic"
    fs = _CanonicalizingFakeFs(
        tree={
            root: (["loop", "designer"], ["SKILL.md"]),
            f"{root}/loop": (["back"], []),
            f"{root}/designer": ([], ["SKILL.md"]),
        },
        links={f"{root}/loop/back": root},
    )

    names, truncated = await _collect_nested_skill_names(fs, root, cache={})

    assert names == ["designer"]
    assert truncated is False


@pytest.mark.asyncio
async def test_collect_nested_skill_names_is_depth_bounded_when_paths_not_canonical():
    from openjiuwen.harness.tools.skills.skill_tool import (
        _NESTED_MAX_DEPTH,
        _collect_nested_skill_names,
    )

    root = "/skills/endless"

    class _EndlessFs:
        """Every listing reports fresh syntactic child paths: a cycle a backend
        without canonical paths cannot expose, so only the depth bound stops it."""

        async def list_directories(self, path, recursive=False):
            return _FakeFsResult([_FakeFsItem("back", f"{path}/back")])

        async def list_files(self, path, recursive=False):
            return _FakeFsResult([_FakeFsItem("SKILL.md", f"{path}/SKILL.md")])

    names, _truncated = await _collect_nested_skill_names(_EndlessFs(), root, cache={})

    assert len(names) == _NESTED_MAX_DEPTH
    assert names[0] == "back"


class _ReadRecordingFs:
    """fs double that serves ``SKILL.md`` and records every read, with an optional
    ``skill_permissions.json``."""

    def __init__(self, *, permission_declared: bool):
        self._permission_declared = permission_declared
        self.read_paths: list = []

    async def read_file(self, path, **kwargs):
        self.read_paths.append((path, kwargs))
        if path.endswith("SKILL.md"):
            return SimpleNamespace(code=0, message="ok", data=SimpleNamespace(content="---\nname: s\n---\nbody"))
        if path.endswith("skill_permissions.json") and self._permission_declared:
            return SimpleNamespace(code=0, message="ok", data=SimpleNamespace(content="{}"))
        return SimpleNamespace(code=1, message="not found", data=None)

    async def list_directories(self, path, recursive=False):
        return _FakeFsResult([])

    async def list_files(self, path, recursive=False):
        return _FakeFsResult([])


def _permission_warnings(monkeypatch) -> list:
    """Capture ``logger.warning`` of skill_tool (its logger is not a stdlib Logger)."""
    import importlib

    module = importlib.import_module("openjiuwen.harness.tools.skills.skill_tool")
    warnings: list = []
    monkeypatch.setattr(module.logger, "warning", lambda message, *args, **kwargs: warnings.append(message % args if args else message))
    return warnings


@pytest.mark.asyncio
async def test_skill_tool_warns_when_sandbox_skill_declares_permissions(monkeypatch):
    """A skill the host cannot read cannot be authorized there: do not drop its
    permission declaration silently."""
    skill = Skill(
        name="sandbox-report",
        description="sandbox skill",
        directory=Path("/definitely-not-on-this-host/skills/sandbox-report"),
    )
    fs = _ReadRecordingFs(permission_declared=True)
    skill_tool = SkillTool(SimpleNamespace(fs=lambda: fs), lambda: [skill])
    warnings = _permission_warnings(monkeypatch)

    skill_res = await skill_tool.invoke({"skill_name": "sandbox-report"})

    assert skill_res.success is True  # the probe is log-only
    probe = [entry for entry in fs.read_paths if entry[0].endswith("/skill_permissions.json")]
    assert probe == [
        (
            "/definitely-not-on-this-host/skills/sandbox-report/skill_permissions.json",
            {"head": 1, "only_read": True},
        )
    ]
    assert len(warnings) == 1
    assert "sandbox-report" in warnings[0]
    assert "skill_permissions.json" in warnings[0]


@pytest.mark.asyncio
async def test_skill_tool_skips_permission_probe_for_host_readable_skills(monkeypatch, tmp_path):
    """The authorization gate resolves host-readable skills itself; no extra fs round trip."""
    skill = _write_skill(tmp_path, "host-skill", "host skill", "body")
    assert Path(str(skill.directory)).is_dir()
    fs = _ReadRecordingFs(permission_declared=True)
    skill_tool = SkillTool(SimpleNamespace(fs=lambda: fs), lambda: [skill])
    warnings = _permission_warnings(monkeypatch)

    skill_res = await skill_tool.invoke({"skill_name": "host-skill"})

    assert skill_res.success is True
    assert [entry[0] for entry in fs.read_paths] == [f"{Path(str(skill.directory)).as_posix()}/SKILL.md"]
    assert warnings == []


@pytest.mark.asyncio
async def test_skill_tool_stays_silent_for_sandbox_skill_without_declaration(monkeypatch):
    skill = Skill(
        name="sandbox-report",
        description="sandbox skill",
        directory=Path("/definitely-not-on-this-host/skills/sandbox-report"),
    )
    fs = _ReadRecordingFs(permission_declared=False)
    skill_tool = SkillTool(SimpleNamespace(fs=lambda: fs), lambda: [skill])
    warnings = _permission_warnings(monkeypatch)

    skill_res = await skill_tool.invoke({"skill_name": "sandbox-report"})

    assert skill_res.success is True
    assert warnings == []
