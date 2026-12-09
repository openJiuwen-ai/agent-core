# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Remote-skill support of ``SkillUseRail`` (``skill_meta_provider`` injection)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, List

import pytest

from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.harness.rails.skills import skill_use_rail
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail


class _SessionState:
    """Minimal session double exposing only the state API the rail uses."""

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        self.state: dict[str, Any] = state or {}

    def get_state(self, key: str | None = None):
        return self.state if key is None else self.state.get(key)

    def update_state(self, data: dict[str, Any]) -> None:
        self.state.update(data)


class _RecordingLogger:
    """Captures ``warning`` calls so log expectations can be asserted."""

    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, message: str, *args: Any) -> None:
        self.warnings.append(message % args if args else message)

    def __getattr__(self, name: str):
        # Every other level is a no-op for these tests.
        return lambda *args, **kwargs: None


def _write_skill(root: Path, name: str, description: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
        encoding="utf-8",
    )
    return skill_dir


def _remote_skill(
    name: str,
    *,
    description: str = "remote skill",
    directory: str | None = None,
    remote: bool = False,
) -> Skill:
    """A provider entry; ``remote`` defaults to False to prove the rail forces it."""
    return Skill(
        name=name,
        description=description,
        directory=directory or f"/workspace/skills/{name}",
        remote=remote,
    )


def _names(skills: List[Skill]) -> List[str]:
    return [skill.name for skill in skills]


def _by_name(skills: List[Skill], name: str) -> Skill:
    return next(skill for skill in skills if skill.name == name)


@pytest.fixture(autouse=True)
def _clean_process_skill_index():
    SkillUseRail.clear_process_skill_index()
    yield
    SkillUseRail.clear_process_skill_index()


@pytest.fixture
def skills_root(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    root.mkdir()
    return root


def _make_rail(skills_root: Path, **kwargs: Any) -> SkillUseRail:
    return SkillUseRail(skills_dir=str(skills_root), skill_mode="all", include_tools=False, **kwargs)


@pytest.mark.asyncio
async def test_provider_entries_become_remote_skills_outside_local_caches(skills_root: Path):
    """Provider entries are merged as remote and never enter the local scan caches."""
    _write_skill(skills_root, "local-a", "local skill")
    provider_entry = _remote_skill("sandbox-x")
    rail = _make_rail(skills_root, skill_meta_provider=lambda: [provider_entry])

    await rail._prepare_skills()

    assert _names(rail.skills) == ["local-a", "sandbox-x"]
    remote = _by_name(rail.skills, "sandbox-x")
    assert remote.remote is True
    assert remote.directory.as_posix() == "/workspace/skills/sandbox-x"
    # The provider keeps ownership of its own object.
    assert provider_entry.remote is False
    # Only the locally scanned skill is cached; the remote entry is not.
    local_dir = str((skills_root / "local-a").resolve())
    assert list(rail._skill_cache) == [local_dir]
    assert rail._skill_order == [local_dir]
    assert list(skill_use_rail._PROCESS_SKILL_INDEX) == [local_dir]


@pytest.mark.asyncio
async def test_enabled_and_disabled_lists_apply_to_remote_entries(skills_root: Path):
    """Enable / disable lists filter remote entries just like local ones."""
    def provider() -> List[Skill]:
        return [_remote_skill("sandbox-x"), _remote_skill("sandbox-y")]

    enabled = _make_rail(skills_root, skill_meta_provider=provider, enabled_skills=["sandbox-x"])
    await enabled._prepare_skills()
    assert _names(enabled.skills) == ["sandbox-x"]

    disabled = _make_rail(skills_root, skill_meta_provider=provider, disabled_skills=["sandbox-x"])
    await disabled._prepare_skills()
    assert _names(disabled.skills) == ["sandbox-y"]

    unrestricted = _make_rail(skills_root, skill_meta_provider=provider)
    await unrestricted._prepare_skills()
    assert _names(unrestricted.skills) == ["sandbox-x", "sandbox-y"]


@pytest.mark.asyncio
async def test_remote_entries_are_filtered_by_skill_name_not_directory_basename(skills_root: Path):
    """A remote skill has no host directory, so the lists are matched against its name."""
    oddly_named_dir = _remote_skill("sandbox-x", directory="/workspace/skills/installed-0001")

    rail = _make_rail(
        skills_root,
        skill_meta_provider=lambda: [oddly_named_dir],
        disabled_skills=["sandbox-x"],
    )
    await rail._prepare_skills()
    assert _names(rail.skills) == []

    rail = _make_rail(
        skills_root,
        skill_meta_provider=lambda: [oddly_named_dir],
        enabled_skills=["sandbox-x"],
    )
    await rail._prepare_skills()
    assert _names(rail.skills) == ["sandbox-x"]


@pytest.mark.asyncio
async def test_local_skill_wins_over_remote_entry_with_same_name(
    skills_root: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A name clash keeps the locally scanned skill and skips the remote entry."""
    local_dir = _write_skill(skills_root, "dup", "local description")
    recording = _RecordingLogger()
    monkeypatch.setattr(skill_use_rail, "logger", recording)
    rail = _make_rail(
        skills_root,
        skill_meta_provider=lambda: [_remote_skill("dup", description="remote description")],
    )

    await rail._prepare_skills()

    assert _names(rail.skills) == ["dup"]
    kept = rail.skills[0]
    assert kept.directory == local_dir
    assert kept.remote is False
    assert kept.description == "local description"
    assert any("duplicate skill name detected: 'dup'" in text for text in recording.warnings)


@pytest.mark.asyncio
async def test_duplicate_remote_entries_keep_the_first_one(skills_root: Path):
    """Remote entries are deduplicated by name in provider order."""
    rail = _make_rail(
        skills_root,
        skill_meta_provider=lambda: [
            _remote_skill("sandbox-x", description="first"),
            _remote_skill("sandbox-x", description="second"),
        ],
    )

    await rail._prepare_skills()

    assert _names(rail.skills) == ["sandbox-x"]
    assert rail.skills[0].description == "first"


@pytest.mark.asyncio
async def test_provider_failure_is_logged_and_local_skills_are_unaffected(
    skills_root: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A raising provider degrades to an empty remote list; local skills stay intact."""
    _write_skill(skills_root, "local-a", "local skill")
    _write_skill(skills_root, "local-b", "other local skill")
    recording = _RecordingLogger()
    monkeypatch.setattr(skill_use_rail, "logger", recording)

    def broken_provider() -> List[Skill]:
        raise RuntimeError("sandbox metadata unavailable")

    rail = _make_rail(skills_root, skill_meta_provider=broken_provider)

    await rail._prepare_skills()

    assert _names(rail.skills) == ["local-a", "local-b"]
    assert all(skill.remote is False for skill in rail.skills)
    assert any("skill_meta_provider failed" in text for text in recording.warnings)


@pytest.mark.asyncio
async def test_invalid_provider_entries_are_skipped(skills_root: Path, monkeypatch: pytest.MonkeyPatch):
    """Entries that are not usable skills are dropped without affecting the rest."""
    recording = _RecordingLogger()
    monkeypatch.setattr(skill_use_rail, "logger", recording)
    rail = _make_rail(
        skills_root,
        skill_meta_provider=lambda: ["not-a-skill", _remote_skill(" "), _remote_skill("sandbox-x")],
    )

    await rail._prepare_skills()

    assert _names(rail.skills) == ["sandbox-x"]
    assert len(recording.warnings) == 2


@pytest.mark.asyncio
async def test_without_provider_behaviour_is_unchanged(skills_root: Path):
    """No provider means the rail keeps exactly its previous merge and filter results."""
    _write_skill(skills_root, "local-a", "local skill")
    rail = _make_rail(skills_root)
    assert rail.skill_meta_provider is None

    await rail._prepare_skills()

    assert _names(rail.skills) == ["local-a"]
    assert rail.skills[0].remote is False
    local_skills = rail._collect_skills_in_order()
    # The merge returns the very same list object when there is nothing to merge.
    assert rail._merge_remote_skills(local_skills) is local_skills


@pytest.mark.asyncio
async def test_session_baseline_persists_remote_flag(skills_root: Path):
    """The baseline records ``remote`` and restores it on load."""
    _write_skill(skills_root, "local-a", "local skill")
    rail = _make_rail(
        skills_root,
        skill_meta_provider=lambda: [_remote_skill("sandbox-x")],
    )
    session = _SessionState()

    await rail.before_invoke(AgentCallbackContext(agent=None, inputs=None, session=session))

    stored = session.get_state("skill_use")["baseline_skills"]
    assert stored == [
        {
            "name": "local-a",
            "description": "local skill",
            "directory": str(skills_root / "local-a"),
            "remote": False,
        },
        {
            "name": "sandbox-x",
            "description": "remote skill",
            "directory": str(Path("/workspace/skills/sandbox-x")),
            "remote": True,
        },
    ]

    restored = rail._load_session_baseline(session)
    assert [(skill.name, skill.remote) for skill in restored] == [
        ("local-a", False),
        ("sandbox-x", True),
    ]
    # The sandbox path survives the round trip in POSIX form on every host OS.
    assert _by_name(restored, "sandbox-x").directory.as_posix() == "/workspace/skills/sandbox-x"


@pytest.mark.asyncio
async def test_session_baseline_without_remote_keys_loads_as_local(skills_root: Path):
    """Baselines written before the fields existed still load, as local skills."""
    legacy_state = {
        "skill_use": {
            "schema_version": 1,
            "baseline_skills": [
                {
                    "name": "legacy-skill",
                    "description": "persisted before remote existed",
                    "directory": str(skills_root / "legacy-skill"),
                },
            ],
        }
    }
    rail = _make_rail(skills_root)

    restored = rail._load_session_baseline(_SessionState(legacy_state))

    assert [(skill.name, skill.remote) for skill in restored] == [
        ("legacy-skill", False),
    ]


def test_session_baseline_ignores_non_boolean_remote(skills_root: Path):
    """Only a real ``True`` marks a skill remote."""
    odd_state = {
        "skill_use": {
            "schema_version": 1,
            "baseline_skills": [
                {
                    "name": "odd-remote",
                    "description": "d",
                    "directory": str(skills_root / "odd-remote"),
                    "remote": "true",
                },
            ],
        }
    }

    restored = _make_rail(skills_root)._load_session_baseline(_SessionState(odd_state))

    assert [(skill.name, skill.remote) for skill in restored] == [
        ("odd-remote", False),
    ]


@pytest.mark.asyncio
async def test_get_skills_for_session_serves_current_remote_object_and_baseline_local_object(
    skills_root: Path,
):
    """Remote skills follow the current list; local skills keep the baseline object."""
    _write_skill(skills_root, "local-a", "baseline local description")
    provider_entries = [_remote_skill("sandbox-x", description="remote v1")]
    rail = _make_rail(skills_root, skill_meta_provider=lambda: list(provider_entries))
    await rail._prepare_skills()
    session = _SessionState()
    rail._save_session_baseline(session, rail.skills)

    # Both the remote metadata and the local SKILL.md change after the baseline.
    provider_entries[0] = _remote_skill("sandbox-x", description="remote v2")
    _write_skill(skills_root, "local-a", "changed local description")
    _write_skill(skills_root, "local-b", "added local skill")
    await rail._prepare_skills()
    current_local = _by_name(rail.skills, "local-a")
    assert current_local.description == "changed local description"
    current_remote = _by_name(rail.skills, "sandbox-x")

    merged = rail.get_skills_for_session(session)

    assert _names(merged) == ["local-a", "sandbox-x", "local-b"]
    # Remote: the current object, not the stale baseline copy.
    assert _by_name(merged, "sandbox-x") is current_remote
    assert _by_name(merged, "sandbox-x").description == "remote v2"
    # Local: still the baseline object, so the persisted description is served.
    served_local = _by_name(merged, "local-a")
    assert served_local is not current_local
    assert served_local.description == "baseline local description"
    assert served_local.remote is False


@pytest.mark.asyncio
async def test_get_skills_for_session_without_baseline_returns_current_skills(skills_root: Path):
    """Without a persisted baseline the current list is served as before."""
    rail = _make_rail(skills_root, skill_meta_provider=lambda: [_remote_skill("sandbox-x")])
    await rail._prepare_skills()

    served = rail.get_skills_for_session(_SessionState())

    assert served == rail.skills
    assert served is not rail.skills


@pytest.mark.asyncio
async def test_removed_remote_skill_is_not_served_to_session(skills_root: Path):
    """A remote skill that disappears from the provider is no longer resolvable."""
    provider_entries = [_remote_skill("sandbox-x"), _remote_skill("sandbox-y")]
    rail = _make_rail(skills_root, skill_meta_provider=lambda: list(provider_entries))
    await rail._prepare_skills()
    session = _SessionState()
    rail._save_session_baseline(session, rail.skills)

    provider_entries.pop(0)
    await rail._prepare_skills()

    assert _names(rail.get_skills_for_session(session)) == ["sandbox-y"]


@pytest.mark.asyncio
async def test_get_skills_for_session_follows_a_skill_that_switches_kind(skills_root: Path):
    """A same-named skill that switches between remote and local is served as it is now."""
    provider_entries = [_remote_skill("sandbox-x")]
    rail = _make_rail(skills_root, skill_meta_provider=lambda: list(provider_entries))
    await rail._prepare_skills()
    session = _SessionState()
    rail._save_session_baseline(session, rail.skills)

    # remote -> local: the provider drops the skill and a local one with the same name appears.
    provider_entries.clear()
    _write_skill(skills_root, "sandbox-x", "now a local skill")
    await rail._prepare_skills()
    served = _by_name(rail.get_skills_for_session(session), "sandbox-x")
    assert served is _by_name(rail.skills, "sandbox-x")
    assert served.remote is False
    assert served.description == "now a local skill"

    # local -> remote: the local skill is removed and the provider offers the name again.
    (skills_root / "sandbox-x" / "SKILL.md").unlink()
    (skills_root / "sandbox-x").rmdir()
    provider_entries.append(_remote_skill("sandbox-x", description="remote again"))
    await rail._prepare_skills()
    served = _by_name(rail.get_skills_for_session(session), "sandbox-x")
    assert served is _by_name(rail.skills, "sandbox-x")
    assert served.remote is True
    assert served.description == "remote again"


def test_skill_model_defaults_and_asdict_output(tmp_path: Path):
    """New ``Skill`` fields default off and do not change ``asdict()`` output."""
    skill = Skill(name="local", description="d", directory=tmp_path)

    assert skill.remote is False
    assert skill.asdict() == {
        "name": "local",
        "description": "d",
        "directory": str(tmp_path),
    }
    assert skill.asdict(include_directory=False) == {"name": "local", "description": "d"}


def test_skill_model_keeps_keyword_construction_without_new_fields(tmp_path: Path):
    """The existing keyword-only construction needs none of the new fields."""
    skill = Skill(name="name", description="description", directory=tmp_path)

    assert (skill.name, skill.description, skill.directory) == ("name", "description", tmp_path)
    assert skill.remote is False

    explicit = Skill(name="name", description="description", directory=tmp_path, remote=True)
    assert explicit.remote is True


def test_built_skill_directory_string_is_os_independent():
    """Document the host-OS quirk that makes POSIX joining necessary."""
    posix_dir = Path("/workspace/skills/x")
    if os.name == "nt":
        assert str(posix_dir) == "\\workspace\\skills\\x"
    assert posix_dir.as_posix() == "/workspace/skills/x"
