# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""(Re)resolution of a skill's directory must not depend on host reachability."""

from pathlib import Path
from types import SimpleNamespace

from openjiuwen.harness.rails.skills.skill_authorization_rail import (
    build_skill_registry_resolver,
)


def test_sandbox_skill_resolves_from_the_registry_not_the_host(tmp_path: Path) -> None:
    """A sandbox-only skill resolves to its registered directory, never to a host lookalike.

    Whether the files can be read is decided later, through ``sys_operation``: the
    resolver must not fall back to a same-named local directory, because that would
    authorize a different skill's content.
    """
    local_root = tmp_path / "skills"
    local_skill = local_root / "sandbox-only"
    local_skill.mkdir(parents=True)
    (local_skill / "SKILL.md").write_text(
        "---\nname: sandbox-only\ndescription: local copy\n---\n\n# local\n",
        encoding="utf-8",
    )

    sandbox_skill = SimpleNamespace(
        name="sandbox-only",
        directory=Path("/workspace/skills/sandbox-only"),
    )
    resolve = build_skill_registry_resolver(
        lambda: [sandbox_skill],
        skill_dirs_provider=lambda: [str(local_root)],
    )

    location = resolve("sandbox-only")

    assert location is not None
    assert str(location[0]) == str(Path("/workspace/skills/sandbox-only"))
    assert str(location[0]) != str(local_skill)


def test_host_skill_is_resolved_from_the_registry(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "host-skill"
    skill_dir.mkdir(parents=True)

    resolve = build_skill_registry_resolver(
        lambda: [SimpleNamespace(name="host-skill", directory=skill_dir)]
    )

    location = resolve("host-skill")

    assert location is not None
    assert location[0] == skill_dir
    assert location[1] == str(skill_dir)


def test_directory_fallback_still_resolves_unregistered_local_skill(tmp_path: Path) -> None:
    """The scanned-directory fallback keeps working for host-side skills."""
    local_root = tmp_path / "skills"
    skill_dir = local_root / "scanned-only"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: scanned-only\ndescription: scanned\n---\n\n# scanned\n",
        encoding="utf-8",
    )

    resolve = build_skill_registry_resolver(
        lambda: [],
        skill_dirs_provider=lambda: [str(local_root)],
    )

    location = resolve("scanned-only")

    assert location is not None
    assert location[0] == skill_dir
