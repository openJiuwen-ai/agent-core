# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Remote (sandbox) skills in ``skill_tool``: POSIX paths and sandbox-side layout."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.core.sys_operation.result import (
    FileSystemData,
    FileSystemItem,
    ListDirsResult,
    ListFilesResult,
    ReadFileData,
    ReadFileResult,
)
from openjiuwen.harness.tools.skills import skill_tool
from openjiuwen.harness.tools.skills.skill_tool import SkillTool

_REMOTE_ROOT = "/workspace/skills"


class _RecordingLogger:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, message: str, *args: Any) -> None:
        self.warnings.append(message % args if args else message)

    def __getattr__(self, name: str):
        return lambda *args, **kwargs: None


class _FakeSandboxFs:
    """In-memory sandbox tree answering the fs protocol subset ``skill_tool`` uses.

    ``dirs[path]`` / ``files[path]`` hold the child names of one directory.
    Listing results are returned in reverse name order on purpose: the tool
    must not rely on the backend's ordering.
    """

    def __init__(self) -> None:
        self.dirs: Dict[str, List[str]] = {}
        self.files: Dict[str, List[str]] = {}
        self.contents: Dict[str, str] = {}
        self.read_paths: List[Tuple[str, Any, Any]] = []
        self.listed_paths: List[str] = []
        self.listing_error_paths: set[str] = set()
        self.listing_raises = False
        self.read_error_paths: set[str] = set()

    @classmethod
    def mirror(cls, root: Path) -> Tuple["_FakeSandboxFs", str]:
        """Mirror a local directory tree; return the fake fs and its remote root."""
        fs = cls()
        remote_root = f"{_REMOTE_ROOT}/{root.name}"
        for current, dirnames, filenames in os.walk(root):
            rel = Path(current).relative_to(root)
            remote_dir = remote_root if str(rel) == "." else f"{remote_root}/{rel.as_posix()}"
            fs.dirs[remote_dir] = list(dirnames)
            fs.files[remote_dir] = list(filenames)
            for filename in filenames:
                fs.contents[f"{remote_dir}/{filename}"] = (Path(current) / filename).read_text(
                    encoding="utf-8"
                )
        return fs, remote_root

    async def list_directories(self, path: str, **kwargs: Any) -> ListDirsResult:
        return self._list(path, is_dir=True)

    async def list_files(self, path: str, **kwargs: Any) -> ListFilesResult:
        return self._list(path, is_dir=False)

    def _list(self, path: str, *, is_dir: bool) -> Any:
        key = str(PurePosixPath(path))
        self.listed_paths.append(key)
        if self.listing_raises or key in self.listing_error_paths:
            if self.listing_raises:
                raise ConnectionError("sandbox gateway unreachable")
            return _error_result(ListDirsResult if is_dir else ListFilesResult, key)
        if key not in self.dirs and key not in self.files:
            return _error_result(ListDirsResult if is_dir else ListFilesResult, key)
        names = (self.dirs if is_dir else self.files).get(key, [])
        items = [
            FileSystemItem(
                name=name,
                path=f"{key}/{name}",
                size=0,
                modified_time="",
                is_directory=is_dir,
            )
            for name in sorted(names, reverse=True)
        ]
        data = FileSystemData(
            total_count=len(items), list_items=items, root_path=key, recursive=False
        )
        return (ListDirsResult if is_dir else ListFilesResult)(code=0, message="success", data=data)

    async def read_file(self, path: str, **kwargs: Any) -> ReadFileResult:
        self.read_paths.append((path, kwargs.get("head"), kwargs.get("only_read")))
        if path in self.read_error_paths or path not in self.contents:
            return ReadFileResult(code=1, message=f"no such file: {path}", data=None)
        return ReadFileResult(
            code=0,
            message="success",
            data=ReadFileData(path=path, content=self.contents[path], mode="text"),
        )


def _error_result(result_cls: Any, path: str) -> Any:
    return result_cls(code=1, message=f"no such directory: {path}", data=None)


def _remote_skill(name: str, *, directory: str | None = None) -> Skill:
    return Skill(
        name=name,
        description="remote skill",
        directory=directory or f"{_REMOTE_ROOT}/{name}",
        remote=True,
    )


def _make_tool(fs: _FakeSandboxFs, skills: List[Skill]) -> SkillTool:
    return SkillTool(SimpleNamespace(fs=lambda: fs), lambda session=None: skills)


def _skill_md(name: str, body: str = "body") -> str:
    return f"---\nname: {name}\ndescription: {name} skill\n---\n\n# {name}\n{body}\n"


@pytest.fixture
def recording_logger(monkeypatch: pytest.MonkeyPatch) -> _RecordingLogger:
    recording = _RecordingLogger()
    monkeypatch.setattr(skill_tool, "logger", recording)
    return recording


def _build_shared_tree(root: Path) -> None:
    """A skill tree exercising nesting, scripts and every skip rule of the walk."""
    (root / "SKILL.md").write_text(_skill_md(root.name), encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "run.js").write_text("console.log(1)", encoding="utf-8")
    (root / "designer").mkdir()
    (root / "designer" / "SKILL.md").write_text(_skill_md("designer"), encoding="utf-8")
    (root / "designer" / "nested").mkdir()
    (root / "designer" / "nested" / "SKILL.md").write_text(_skill_md("nested"), encoding="utf-8")
    (root / "outline-planner").mkdir()
    (root / "outline-planner" / "SKILL.md").write_text(_skill_md("outline-planner"), encoding="utf-8")
    # Noise that both walks must skip.
    for skipped in ("output", "temp", "assets", "node_modules"):
        (root / skipped / "pkg").mkdir(parents=True)
        (root / skipped / "pkg" / "index.js").write_text("x", encoding="utf-8")
    (root / ".hidden").mkdir()
    (root / ".hidden" / "SKILL.md").write_text(_skill_md("hidden"), encoding="utf-8")
    (root / ".env").write_text("SECRET=1", encoding="utf-8")


@pytest.mark.asyncio
async def test_remote_skill_paths_are_posix_strings_on_any_host():
    """Remote skill files are addressed with POSIX paths, never host separators."""
    fs = _FakeSandboxFs()
    fs.files[f"{_REMOTE_ROOT}/x"] = ["SKILL.md"]
    fs.contents[f"{_REMOTE_ROOT}/x/SKILL.md"] = _skill_md("x")
    fs.dirs[f"{_REMOTE_ROOT}/x"] = ["designer"]
    fs.files[f"{_REMOTE_ROOT}/x/designer"] = ["SKILL.md"]
    fs.contents[f"{_REMOTE_ROOT}/x/designer/SKILL.md"] = _skill_md("designer")
    tool = _make_tool(fs, [_remote_skill("x")])

    result = await tool.invoke({"skill_name": "x"})

    assert result.success is True, result.error
    assert fs.read_paths[0] == (f"{_REMOTE_ROOT}/x/SKILL.md", None, None)
    assert result.data["skill_directory"] == f"{_REMOTE_ROOT}/x"
    assert "\\" not in fs.read_paths[0][0]
    assert "\\" not in result.data["skill_directory"]
    assert result.data["skill_content"] == _skill_md("x")
    assert result.data["discovered_skill_names"] == ["designer"]
    assert result.data["directory_tree"] == [
        "x/\n├── designer/\n│   └── SKILL.md\n└── SKILL.md"
    ]

    # A backslash-separated nested path means a separator on the Linux sandbox.
    nested = await tool.invoke({"skill_name": "x", "relative_file_path": "designer\\SKILL.md"})
    assert nested.success is True, nested.error
    assert nested.data["skill_directory"] == f"{_REMOTE_ROOT}/x"
    nested_read_path = [p for p, _, _ in fs.read_paths if p.endswith("designer/SKILL.md")]
    assert nested_read_path == [f"{_REMOTE_ROOT}/x/designer/SKILL.md"]

    empty = await tool.invoke({"skill_name": "x", "relative_file_path": ""})
    assert empty.success is True, empty.error
    # An empty relative path means the root SKILL.md (the permission-file probe
    # is a separate read and is filtered out here).
    skill_md_reads = [p for p, _, _ in fs.read_paths if p.endswith("/SKILL.md")]
    assert skill_md_reads[-1] == f"{_REMOTE_ROOT}/x/SKILL.md"


@pytest.mark.asyncio
async def test_local_skill_paths_keep_host_join_rules(tmp_path: Path):
    """Local skills are joined with the host OS rules exactly as before."""
    skill_dir = tmp_path / "local-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(_skill_md("local-skill"), encoding="utf-8")
    fs = _FakeSandboxFs()
    fs.contents[str(skill_dir / "SKILL.md")] = _skill_md("local-skill")
    tool = _make_tool(fs, [Skill(name="local-skill", description="d", directory=skill_dir)])

    result = await tool.invoke({"skill_name": "local-skill"})

    assert result.success is True, result.error
    assert fs.read_paths == [(str(skill_dir / "SKILL.md"), None, None)]
    assert result.data["skill_directory"] == str(skill_dir)
    # The local layout is walked with pathlib; the sandbox is never listed or probed.
    assert fs.listed_paths == []
    assert "directory_tree" in result.data


def test_build_skill_file_path_matches_previous_local_expression(tmp_path: Path):
    """For local skills the helper reproduces the former ``Path(directory) / relative``."""
    from openjiuwen.harness.tools.skills.skill_paths import build_skill_file_path

    skill = Skill(name="s", description="d", directory=tmp_path / "s")
    for relative in ("SKILL.md", "sub/SKILL.md", r"sub\SKILL.md", ""):
        assert build_skill_file_path(skill, relative) == str(
            Path(skill.directory) / relative
        ), relative


def test_remote_path_helpers_accept_a_plain_string_directory():
    """A remote ``directory`` that arrives as ``str`` is handled like a ``Path``.

    ``Skill`` validates ``directory`` into a ``Path``, but the helper does not
    rely on that: an entry built without validation may carry the string.
    """
    from openjiuwen.harness.tools.skills.skill_paths import (
        build_skill_file_path,
        skill_directory_str,
    )

    skill = Skill.model_construct(
        name="x",
        description="remote skill",
        directory=f"{_REMOTE_ROOT}/x",
        remote=True,
    )
    assert isinstance(skill.directory, str)

    assert skill_directory_str(skill) == f"{_REMOTE_ROOT}/x"
    assert build_skill_file_path(skill, "SKILL.md") == f"{_REMOTE_ROOT}/x/SKILL.md"
    assert build_skill_file_path(skill, "designer/SKILL.md") == (
        f"{_REMOTE_ROOT}/x/designer/SKILL.md"
    )
    # A backslash-separated nested path is a separator on the Linux sandbox.
    assert build_skill_file_path(skill, r"designer\SKILL.md") == (
        f"{_REMOTE_ROOT}/x/designer/SKILL.md"
    )


@pytest.mark.asyncio
async def test_remote_directory_tree_and_nested_skills_equal_local_layout(tmp_path: Path):
    """The sandbox-side layout is identical to what the local walk would produce."""
    local_root = tmp_path / "x"
    local_root.mkdir()
    _build_shared_tree(local_root)
    fs, remote_root = _FakeSandboxFs.mirror(local_root)

    remote_layout = await skill_tool._remote_skill_layout_metadata(fs, remote_root)
    local_layout = skill_tool._skill_layout_metadata(local_root)

    assert remote_layout == local_layout
    tree_text = remote_layout["directory_tree"][0]
    assert tree_text.startswith("x/\n")
    assert "scripts/" in tree_text
    assert "run.js" in tree_text
    assert "designer/" in tree_text
    # Directories come before files; skipped names never show up.
    assert tree_text.index("designer/") < tree_text.index("SKILL.md")
    for noise in ("node_modules", "output", "temp", "assets", ".hidden", ".env"):
        assert noise not in tree_text
    assert remote_layout["discovered_skill_names"] == [
        "designer",
        "designer/nested",
        "outline-planner",
    ]
    assert remote_layout["directory_tree_truncated"] is False
    assert remote_layout["discovered_skill_names_truncated"] is False
    assert "directory_tree_partial_errors" not in remote_layout
    # Each visited directory costs one list_directories + one list_files call,
    # shared by the tree walk and the nested-skill walk. Skipped directories are
    # never listed at all.
    assert sorted(set(fs.listed_paths)) == sorted(
        [
            remote_root,
            f"{remote_root}/scripts",
            f"{remote_root}/designer",
            f"{remote_root}/designer/nested",
            f"{remote_root}/outline-planner",
        ]
    )
    assert all(fs.listed_paths.count(path) == 2 for path in set(fs.listed_paths))


@pytest.mark.asyncio
async def test_remote_layout_reaches_the_model_in_the_same_shape(tmp_path: Path):
    """``SkillTool`` fills the remote layout keys exactly like the local ones."""
    local_root = tmp_path / "x"
    local_root.mkdir()
    _build_shared_tree(local_root)
    fs, remote_root = _FakeSandboxFs.mirror(local_root)

    result = await _make_tool(fs, [_remote_skill("x", directory=remote_root)]).invoke(
        {"skill_name": "x"}
    )

    assert result.success is True, result.error
    data = result.data
    assert data["skill_directory"] == remote_root
    assert "\\" not in data["skill_directory"]
    assert isinstance(data["directory_tree"], list) and len(data["directory_tree"]) == 1
    assert data["directory_tree_truncated"] is False
    assert data["discovered_skill_names"] == ["designer", "designer/nested", "outline-planner"]
    assert data["discovered_skill_names_truncated"] is False
    assert "## Directory layout" not in data.get("content", "")


@pytest.mark.asyncio
async def test_remote_layout_limits_match_local_layout(tmp_path: Path):
    """Depth 4, 200 lines and 50 nested names are enforced the same way on both sides."""
    # 200-line budget: 250 files directly under the root.
    wide = tmp_path / "wide"
    wide.mkdir()
    (wide / "SKILL.md").write_text(_skill_md("wide"), encoding="utf-8")
    for index in range(250):
        (wide / f"file-{index:03d}.txt").write_text("x", encoding="utf-8")
    # Depth limit: a chain deeper than four levels.
    deep = tmp_path / "deep"
    (deep / "a/b/c/d/e/f/g").mkdir(parents=True)
    (deep / "SKILL.md").write_text(_skill_md("deep"), encoding="utf-8")
    (deep / "a" / "b" / "c" / "d" / "e" / "f" / "g" / "leaf.txt").write_text("x", encoding="utf-8")
    # Nested-name budget: 60 nested skills.
    many = tmp_path / "many"
    many.mkdir()
    (many / "SKILL.md").write_text(_skill_md("many"), encoding="utf-8")
    for index in range(60):
        nested = many / f"skill-{index:02d}"
        nested.mkdir()
        (nested / "SKILL.md").write_text(_skill_md(f"skill-{index:02d}"), encoding="utf-8")

    for root in (wide, deep, many):
        fs, remote_root = _FakeSandboxFs.mirror(root)
        remote_layout = await skill_tool._remote_skill_layout_metadata(fs, remote_root)
        local_layout = skill_tool._skill_layout_metadata(root)
        assert remote_layout == local_layout, root.name

    wide_fs, wide_root = _FakeSandboxFs.mirror(wide)
    wide_layout = await skill_tool._remote_skill_layout_metadata(wide_fs, wide_root)
    assert wide_layout["directory_tree_truncated"] is True
    assert len(wide_layout["directory_tree"][0].splitlines()) == skill_tool._TREE_MAX_LINES

    deep_fs, deep_root = _FakeSandboxFs.mirror(deep)
    deep_layout = await skill_tool._remote_skill_layout_metadata(deep_fs, deep_root)
    assert deep_layout["directory_tree_truncated"] is False
    assert "g/" not in deep_layout["directory_tree"][0]

    many_fs, many_root = _FakeSandboxFs.mirror(many)
    many_layout = await skill_tool._remote_skill_layout_metadata(many_fs, many_root)
    assert len(many_layout["discovered_skill_names"]) == skill_tool._MAX_NESTED_SKILL_NAMES
    assert many_layout["discovered_skill_names_truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error_result", "raises"])
async def test_remote_listing_failure_degrades_without_raising(failure: str):
    """When the sandbox cannot be listed, the load still succeeds without a tree."""
    fs = _FakeSandboxFs()
    fs.contents[f"{_REMOTE_ROOT}/x/SKILL.md"] = _skill_md("x")
    if failure == "error_result":
        fs.listing_error_paths.add(f"{_REMOTE_ROOT}/x")
    else:
        fs.listing_raises = True
    tool = _make_tool(fs, [_remote_skill("x")])

    result = await tool.invoke({"skill_name": "x"})

    assert result.success is True, result.error
    assert result.data["skill_content"] == _skill_md("x")
    assert "directory_tree" not in result.data
    assert "directory_tree_truncated" not in result.data
    error_text = result.data["directory_tree_partial_errors"]
    assert isinstance(error_text, str) and "remote skill directory tree unavailable" in error_text
    assert result.data["discovered_skill_names"] == []
    assert result.data["discovered_skill_names_truncated"] is False


@pytest.mark.asyncio
async def test_remote_subdirectory_listing_failure_skips_only_that_subtree():
    """A subdirectory the sandbox cannot list is skipped, like a local ``OSError``."""
    fs = _FakeSandboxFs()
    fs.contents[f"{_REMOTE_ROOT}/x/SKILL.md"] = _skill_md("x")
    fs.files[f"{_REMOTE_ROOT}/x"] = ["SKILL.md"]
    fs.dirs[f"{_REMOTE_ROOT}/x"] = ["broken", "intact"]
    fs.listing_error_paths.add(f"{_REMOTE_ROOT}/x/broken")
    fs.files[f"{_REMOTE_ROOT}/x/intact"] = ["SKILL.md"]

    layout = await skill_tool._remote_skill_layout_metadata(fs, f"{_REMOTE_ROOT}/x")

    # ``broken`` is listed as a child of the root but its own listing fails, so
    # only its subtree disappears; ``intact`` is walked and contributes a nested
    # skill. Directories come before files, as in the local walk.
    assert layout["directory_tree"] == [
        "x/\n├── broken/\n├── intact/\n│   └── SKILL.md\n└── SKILL.md"
    ]
    assert "directory_tree_partial_errors" not in layout
    assert layout["discovered_skill_names"] == ["intact"]


@pytest.mark.asyncio
async def test_remote_permission_declaration_logs_warning_and_keeps_result(
    recording_logger: _RecordingLogger,
):
    """A remote ``skill_permissions.json`` is reported, but nothing else changes."""
    fs = _FakeSandboxFs()
    fs.files[f"{_REMOTE_ROOT}/x"] = ["SKILL.md"]
    fs.contents[f"{_REMOTE_ROOT}/x/SKILL.md"] = _skill_md("x")
    tool = _make_tool(fs, [_remote_skill("x")])

    without_declaration = await tool.invoke({"skill_name": "x"})
    assert without_declaration.success is True, without_declaration.error
    assert recording_logger.warnings == []

    fs.files[f"{_REMOTE_ROOT}/x"].append("skill_permissions.json")
    fs.contents[f"{_REMOTE_ROOT}/x/skill_permissions.json"] = '{"tools": {"bash": "allow"}}'
    fs.read_paths.clear()

    with_declaration = await tool.invoke({"skill_name": "x"})

    assert with_declaration.success is True, with_declaration.error
    # The probe itself changes nothing: the only difference to the run without
    # the file is that the directory tree now lists the new file, as it would
    # for any other file. Everything the probe could have touched is identical.
    assert with_declaration.data.keys() == without_declaration.data.keys()
    for key in with_declaration.data:
        if key != "directory_tree":
            assert with_declaration.data[key] == without_declaration.data[key], key
    assert with_declaration.data["directory_tree"] == [
        "x/\n├── SKILL.md\n└── skill_permissions.json"
    ]
    assert len(recording_logger.warnings) == 1
    warning = recording_logger.warnings[0]
    assert "skill_permissions.json" in warning
    assert "not supported" in warning
    # The declaration is probed with a one-line read; the SKILL.md read is untouched.
    assert (f"{_REMOTE_ROOT}/x/SKILL.md", None, None) in fs.read_paths
    assert (f"{_REMOTE_ROOT}/x/skill_permissions.json", 1, True) in fs.read_paths
    assert len(fs.read_paths) == 2


@pytest.mark.asyncio
async def test_remote_permission_probe_failure_does_not_break_the_load(
    recording_logger: _RecordingLogger,
):
    """A failing permission probe is silent for the model; only the load result matters."""
    fs = _FakeSandboxFs()
    fs.files[f"{_REMOTE_ROOT}/x"] = ["SKILL.md"]
    fs.contents[f"{_REMOTE_ROOT}/x/SKILL.md"] = _skill_md("x")
    fs.read_error_paths.add(f"{_REMOTE_ROOT}/x/skill_permissions.json")
    fs.listing_raises = True

    result = await _make_tool(fs, [_remote_skill("x")]).invoke({"skill_name": "x"})

    assert result.success is True, result.error
    assert recording_logger.warnings == []


@pytest.mark.asyncio
async def test_remote_skill_read_failure_does_not_probe_or_list():
    """A failed SKILL.md read returns early: no permission probe, no layout listing."""
    fs = _FakeSandboxFs()
    tool = _make_tool(fs, [_remote_skill("missing")])

    result = await tool.invoke({"skill_name": "missing"})

    assert result.success is False
    assert [p for p, _, _ in fs.read_paths] == [f"{_REMOTE_ROOT}/missing/SKILL.md"]
    assert fs.listed_paths == []
