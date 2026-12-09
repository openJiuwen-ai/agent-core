# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""``build_skill_registry_resolver`` must not read sandbox skill paths on the host."""

from pathlib import Path
from types import SimpleNamespace

from openjiuwen.harness.rails.skills.skill_authorization_rail import (
    build_skill_registry_resolver,
)


def test_sandbox_skill_is_not_resolved_on_the_host(tmp_path: Path) -> None:
    """A skill whose directory only exists in the sandbox stays unresolved.

    It must not fall back to a same-named local directory either: the host
    cannot see the sandbox manifest, so treating the local one as the skill's
    identity would authorize the wrong content.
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

    assert resolve("sandbox-only") is None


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
