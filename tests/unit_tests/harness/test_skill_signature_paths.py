# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Skill path shortcuts must preserve canonical identity and live refresh."""

import errno
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs
from openjiuwen.harness.prompts.builder import SystemPromptBuilder
from openjiuwen.harness.rails.skills import skill_use_rail as skill_module
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail


@pytest.mark.parametrize(
    "platform,mode,attributes,expected",
    [
        ("nt", stat.S_IFDIR, 0, True),
        ("nt", stat.S_IFDIR, 0x400, False),  # FILE_ATTRIBUTE_REPARSE_POINT
        ("nt", stat.S_IFDIR, None, False),
        ("posix", stat.S_IFDIR, None, True),
        ("posix", stat.S_IFLNK, None, False),
        ("posix", stat.S_IFREG, None, False),
        ("unknown", stat.S_IFDIR, None, False),
    ],
)
def test_plain_directory_requires_reliable_metadata(monkeypatch, platform, mode, attributes, expected):
    info = SimpleNamespace(st_mode=mode)
    if attributes is not None:
        info.st_file_attributes = attributes
    path = SimpleNamespace(lstat=lambda: info)
    monkeypatch.setattr(skill_module, "os", SimpleNamespace(name=platform))
    assert SkillUseRail._is_plain_skill_directory(path) is expected


class _ProbeFailingEntry:
    """DirEntry stand-in whose no-follow metadata probe fails."""

    def __init__(self, entry):
        self._entry = entry
        self.name = entry.name
        self.path = entry.path

    def is_dir(self, *, follow_symlinks=True):
        if not follow_symlinks:
            raise PermissionError("optional attributes probe failed")
        return self._entry.is_dir()

    def stat(self, *, follow_symlinks=True):
        if not follow_symlinks:
            raise PermissionError("optional attributes probe failed")
        return self._entry.stat()


def _fail_entry_probe(monkeypatch, root: Path, name: str) -> None:
    original = os.scandir

    class _Listing:
        def __init__(self, path):
            self._listing = original(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            self._listing.close()

        def __iter__(self):
            for entry in self._listing:
                yield _ProbeFailingEntry(entry) if entry.name == name else entry

    def scandir(path="."):
        if Path(path) == root:
            return _Listing(path)
        return original(path)

    monkeypatch.setattr(os, "scandir", scandir)


@pytest.mark.parametrize(
    "platform,is_dir,attributes,expected",
    [
        ("nt", True, 0, True),
        ("nt", True, 0x400, False),  # FILE_ATTRIBUTE_REPARSE_POINT
        ("nt", True, None, False),
        ("nt", False, 0, False),
        ("posix", True, None, True),
        ("posix", False, None, False),  # symlink or file: d_type is not a directory
        ("unknown", True, None, False),
    ],
)
def test_plain_entry_requires_reliable_metadata(monkeypatch, platform, is_dir, attributes, expected):
    info = SimpleNamespace()
    if attributes is not None:
        info.st_file_attributes = attributes
    entry = SimpleNamespace(is_dir=lambda follow_symlinks=True: is_dir, stat=lambda follow_symlinks=True: info)
    monkeypatch.setattr(skill_module, "os", SimpleNamespace(name=platform))
    assert SkillUseRail._is_plain_skill_entry(entry) is expected


def test_signature_falls_back_when_directory_attributes_are_unavailable(tmp_path, monkeypatch):
    skill = tmp_path / "example"
    skill.mkdir()
    md = skill / "SKILL.md"
    md.write_text("skill", encoding="utf-8")
    expected = ((str(skill.resolve()), md.stat().st_mtime),)
    original_resolve = Path.resolve
    resolved = []

    def resolve(path, *args, **kwargs):
        resolved.append(path)
        return original_resolve(path, *args, **kwargs)

    _fail_entry_probe(monkeypatch, tmp_path, "example")
    monkeypatch.setattr(Path, "resolve", resolve)
    rail = SkillUseRail(skills_dir=str(tmp_path))
    assert rail._build_skills_snapshot_signature() == expected
    assert skill in resolved


def _link_directory(link: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi

        # A real junction exercises Windows reparse points without admin privileges.
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_directory_link(link: Path) -> None:
    # Remove only the link created by this test, never its target directory.
    if os.name == "nt":
        assert link.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        link.rmdir()
    else:
        assert link.is_symlink()
        link.unlink()


@pytest.mark.asyncio
@pytest.mark.parametrize("link_location", ["root", "child"])
async def test_link_target_switch_with_identical_mtime_refreshes_before_model(tmp_path, monkeypatch, link_location):
    targets = []
    for name in ("first", "second"):
        target = tmp_path / name
        skill = target / "example"
        skill.mkdir(parents=True)
        md = skill / "SKILL.md"
        md.write_text(
            f"---\nname: example\ndescription: {name} description\n---\n# Example\n",
            encoding="utf-8",
        )
        os.utime(md, (1700000000, 1700000000))
        targets.append(target)

    root = tmp_path / "skills"
    if link_location == "root":
        link = root
        destinations = targets
    else:
        root.mkdir()
        link = root / "example"
        destinations = [target / "example" for target in targets]
    _link_directory(link, destinations[0])

    rail = SkillUseRail(skills_dir=str(root), skill_mode="all", include_tools=False)
    rail.system_prompt_builder = SystemPromptBuilder()
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=None)
    signatures = []
    original_signature = rail._build_skills_snapshot_signature

    def capture_signature():
        result = original_signature()
        signatures.append(result)
        return result

    monkeypatch.setattr(rail, "_build_skills_snapshot_signature", capture_signature)
    try:
        await rail.before_invoke(ctx)
        old_signature = rail._skills_snapshot_signature
        assert rail.skills[0].description == "first description"

        _remove_directory_link(link)
        _link_directory(link, destinations[1])
        await rail.before_model_call(ctx)

        assert rail.skills[0].description == "second description"
        expected_key = str((targets[1] / "example").resolve())
        assert rail._skills_snapshot_signature == ((expected_key, 1700000000.0),)
        assert rail._skills_snapshot_signature != old_signature
        assert "second description" in rail.system_prompt_builder.build()
        # Initial baseline, before-model recheck, then a refreshed baseline.
        assert len(signatures) == 3
        assert signatures[0] == old_signature
        assert signatures[1] == signatures[2] == rail._skills_snapshot_signature
        assert all((target / "example" / "SKILL.md").is_file() for target in targets)
    finally:
        if link.exists():
            _remove_directory_link(link)


def test_plain_directory_signature_matches_resolved_walk_without_child_resolve(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    root.mkdir()
    for name in ("z-example", "a-example"):
        skill = root / name
        skill.mkdir()
        (skill / "SKILL.md").write_text("skill", encoding="utf-8")
    (root / "empty").mkdir()
    (root / "file").write_text("not a directory", encoding="utf-8")
    file_root = tmp_path / "file-root"
    file_root.write_text("not a root directory", encoding="utf-8")
    rail = SkillUseRail(skills_dir=[str(root), str(tmp_path / "missing"), str(file_root)])
    expected = tuple(
        (str(item.resolve()), (item / "SKILL.md").stat().st_mtime)
        for item in sorted(root.iterdir(), key=lambda path: path.name)
        if item.is_dir() and (item / "SKILL.md").exists()
    )
    original_resolve = Path.resolve
    resolved = []

    def resolve(path, *args, **kwargs):
        resolved.append(path)
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert rail._build_skills_snapshot_signature() == expected
    assert root in resolved
    assert root / "a-example" not in resolved
    assert root / "z-example" not in resolved


@pytest.mark.parametrize("operation", ["resolve", "mtime_stat"])
def test_signature_preserves_filesystem_errors(tmp_path, monkeypatch, operation):
    skill = tmp_path / "example"
    skill.mkdir()
    skill_md = skill / "SKILL.md"
    skill_md.write_text("skill", encoding="utf-8")
    rail = SkillUseRail(skills_dir=str(tmp_path))
    failure = OSError("signature probe failure")

    if operation == "resolve":
        original_resolve = Path.resolve

        def failing_resolve(path, *args, **kwargs):
            if path == skill:
                raise failure
            return original_resolve(path, *args, **kwargs)

        _fail_entry_probe(monkeypatch, tmp_path, "example")
        monkeypatch.setattr(Path, "resolve", failing_resolve)
    else:
        original_stat = os.stat

        def failing_stat(path, *args, **kwargs):
            if Path(path) == skill_md:
                raise failure
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", failing_stat)
    with pytest.raises(OSError) as caught:
        rail._build_skills_snapshot_signature()
    assert caught.value is failure


def test_signature_skips_skill_md_that_vanished(tmp_path, monkeypatch):
    _make_skills(tmp_path, ["kept", "gone"])
    gone_md = tmp_path / "gone" / "SKILL.md"
    original_stat = os.stat

    def stat(path, *args, **kwargs):
        if Path(path) == gone_md:
            raise FileNotFoundError(errno.ENOENT, "removed during scan", str(path))
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    signature = SkillUseRail(skills_dir=str(tmp_path))._build_skills_snapshot_signature()
    assert [Path(key).name for key, _ in signature] == ["kept"]


def _make_skills(root: Path, names) -> None:
    for name in names:
        skill = root / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} description\n---\n# {name}\n", encoding="utf-8"
        )


def _record_is_dir(monkeypatch) -> list:
    """Record the names whose SKILL.md the scan stats."""
    checked = []
    original = os.stat

    def stat(path, *args, **kwargs):
        candidate = Path(path)
        if candidate.name == "SKILL.md":
            checked.append(candidate.parent.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    return checked


@pytest.mark.parametrize("filters", [{"enabled_skills": ["kept"]}, {"disabled_skills": ["retired", "other"]}])
def test_signature_skips_disallowed_names_without_filesystem_calls(tmp_path, monkeypatch, filters):
    _make_skills(tmp_path, ["kept", "retired", "other"])
    rail = SkillUseRail(skills_dir=str(tmp_path), **filters)
    checked = _record_is_dir(monkeypatch)
    signature = rail._build_skills_snapshot_signature()
    assert [Path(key).name for key, _ in signature] == ["kept"]
    assert "retired" not in checked and "other" not in checked


def test_signature_ignores_disallowed_skill_edits(tmp_path):
    _make_skills(tmp_path, ["kept", "retired"])
    rail = SkillUseRail(skills_dir=str(tmp_path), disabled_skills=["retired"])
    before = rail._build_skills_snapshot_signature()
    os.utime(tmp_path / "retired" / "SKILL.md", (1700000000, 1700000000))
    assert rail._build_skills_snapshot_signature() == before
    os.utime(tmp_path / "kept" / "SKILL.md", (1700000000, 1700000000))
    assert rail._build_skills_snapshot_signature() != before


@pytest.mark.asyncio
async def test_refresh_skips_disallowed_names_without_filesystem_calls(tmp_path, monkeypatch):
    _make_skills(tmp_path, ["kept", "retired"])
    rail = SkillUseRail(skills_dir=str(tmp_path), enabled_skills=["kept"])
    checked = _record_is_dir(monkeypatch)
    await rail._prepare_skills()
    assert [skill.name for skill in rail.skills] == ["kept"]
    assert "retired" not in checked


@pytest.mark.asyncio
async def test_disabling_skill_at_runtime_refreshes_before_model_call(tmp_path):
    _make_skills(tmp_path, ["kept", "retired"])
    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all", include_tools=False)
    rail.system_prompt_builder = SystemPromptBuilder()
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=None)
    await rail.before_invoke(ctx)
    assert sorted(skill.name for skill in rail.skills) == ["kept", "retired"]
    rail.disabled_skills = {"retired"}
    await rail.before_model_call(ctx)
    assert [skill.name for skill in rail.skills] == ["kept"]


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", ["before_invoke", "reload_skills"])
async def test_refresh_reuses_scan_without_resolving_plain_children(tmp_path, monkeypatch, refresh):
    _make_skills(tmp_path, ["first", "second"])
    rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
    expected = rail._build_skills_snapshot_signature()
    original_scandir = os.scandir
    original_resolve = Path.resolve
    walks = []
    resolved = []

    def scandir(path="."):
        if Path(path) == tmp_path:
            walks.append(path)
        return original_scandir(path)

    def resolve(path, *args, **kwargs):
        resolved.append(path)
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(Path, "resolve", resolve)
    if refresh == "before_invoke":
        await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=None))
    else:
        await rail.reload_skills()

    assert len(walks) == 1
    assert tmp_path in resolved
    assert tmp_path / "first" not in resolved
    assert tmp_path / "second" not in resolved
    assert rail._skills_snapshot_signature == expected
    assert [skill.name for skill in rail.skills] == ["first", "second"]


@pytest.mark.asyncio
async def test_reused_signature_includes_rejected_metadata_and_retries_it(tmp_path, monkeypatch):
    _make_skills(tmp_path, ["valid"])
    rejected = tmp_path / "rejected"
    rejected.mkdir()
    (rejected / "SKILL.md").write_text("---\nname: rejected\n---\n", encoding="utf-8")
    rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
    expected = rail._build_skills_snapshot_signature()
    original_load = rail._load_skill
    loads = []

    async def load(directory, update_at):
        loads.append(directory.name)
        return await original_load(directory, update_at)

    monkeypatch.setattr(rail, "_load_skill", load)
    await rail.reload_skills()
    assert rail._skills_snapshot_signature == expected
    assert [skill.name for skill in rail.skills] == ["valid"]
    loads.clear()
    await rail.reload_skills()
    assert loads == ["rejected"]
    assert rail._skills_snapshot_signature == expected


@pytest.mark.asyncio
async def test_failed_refresh_does_not_commit_prepared_signature(tmp_path, monkeypatch):
    _make_skills(tmp_path, ["example"])
    rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
    await rail.reload_skills()
    previous = rail._skills_snapshot_signature
    skill_md = tmp_path / "example" / "SKILL.md"
    os.utime(skill_md, (1700000000, 1700000000))

    async def fail_evolution():
        raise RuntimeError("refresh failed after loading skills")

    with monkeypatch.context() as patch:
        patch.setattr(rail, "_fetch_evolution_texts", fail_evolution)
        with pytest.raises(RuntimeError, match="refresh failed"):
            await rail.reload_skills()
    assert rail._skills_snapshot_signature == previous
    await rail.reload_skills()
    assert rail._skills_snapshot_signature == rail._build_skills_snapshot_signature()
    assert rail._skills_snapshot_signature != previous


@pytest.mark.asyncio
async def test_refresh_preserves_subclass_signature(tmp_path):
    _make_skills(tmp_path, ["example"])

    class ExtendedSignatureRail(SkillUseRail):
        def _build_skills_snapshot_signature(self):
            return (*super()._build_skills_snapshot_signature(), ("external-policy", 1.0))

    rail = ExtendedSignatureRail(skills_dir=str(tmp_path), include_tools=False)
    await rail.reload_skills()
    assert rail._skills_snapshot_signature == rail._build_skills_snapshot_signature()
    assert rail._skills_snapshot_signature[-1] == ("external-policy", 1.0)


@pytest.mark.asyncio
async def test_edit_during_load_is_discovered_before_next_model_call(tmp_path, monkeypatch):
    _make_skills(tmp_path, ["example"])
    rail = SkillUseRail(skills_dir=str(tmp_path), skill_mode="all", include_tools=False)
    rail.system_prompt_builder = SystemPromptBuilder()
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=None)
    original_load = rail._load_skill
    skill_md = tmp_path / "example" / "SKILL.md"
    initial_mtime = skill_md.stat().st_mtime

    async def load_then_edit(directory, update_at):
        skill = await original_load(directory, update_at)
        text = skill_md.read_text(encoding="utf-8")
        skill_md.write_text(text.replace("example description", "updated description"), encoding="utf-8")
        os.utime(skill_md, (initial_mtime + 2, initial_mtime + 2))
        return skill

    with monkeypatch.context() as patch:
        patch.setattr(rail, "_load_skill", load_then_edit)
        await rail.before_invoke(ctx)
    assert rail.skills[0].description == "example description"
    await rail.before_model_call(ctx)
    assert rail.skills[0].description == "updated description"
    assert rail._skills_snapshot_signature == rail._build_skills_snapshot_signature()


@pytest.mark.asyncio
async def test_candidate_filter_is_shared_by_refresh_and_signature(tmp_path, monkeypatch):
    _make_skills(tmp_path, ["kept", "ignored"])

    class FilteredCandidatesRail(SkillUseRail):
        def _iter_skill_candidates(self, roots, scan_counts=None):
            for item, key, mtime in super()._iter_skill_candidates(roots, scan_counts):
                if item.name != "ignored":
                    yield item, key, mtime

    rail = FilteredCandidatesRail(skills_dir=str(tmp_path), include_tools=False)
    rail.system_prompt_builder = SystemPromptBuilder()
    ctx = AgentCallbackContext(agent=None, inputs=ModelCallInputs(tools=[]), session=None)
    refreshes = []
    original_refresh = rail.refresh_skill_prompt

    async def refresh(context):
        refreshes.append(context)
        await original_refresh(context)

    monkeypatch.setattr(rail, "refresh_skill_prompt", refresh)
    await rail.before_invoke(ctx)
    assert [skill.name for skill in rail.skills] == ["kept"]
    assert rail._skills_snapshot_signature == rail._build_skills_snapshot_signature()
    await rail.before_model_call(ctx)
    await rail.before_model_call(ctx)
    assert len(refreshes) == 1
