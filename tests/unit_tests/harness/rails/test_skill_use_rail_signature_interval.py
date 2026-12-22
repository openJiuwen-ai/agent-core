# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillUseRail: the per-model-call skill directory check."""

from __future__ import annotations

import os

import pytest

from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail


def _rail(tmp_path, monkeypatch) -> tuple[SkillUseRail, list]:
    rail = SkillUseRail(str(tmp_path))
    calls: list = []

    def fake_signature():
        calls.append(1)
        return ()

    monkeypatch.setattr(rail, "_build_skills_snapshot_signature", fake_signature)
    rail._skills_snapshot_signature = ()
    return rail, calls


@pytest.mark.asyncio
async def test_checks_every_model_call(tmp_path, monkeypatch):
    rail, calls = _rail(tmp_path, monkeypatch)

    for _ in range(3):
        await rail._refresh_skill_prompt_if_changed(None)

    assert len(calls) == 3


@pytest.mark.asyncio
async def test_changed_directory_triggers_refresh(tmp_path, monkeypatch):
    rail, _calls = _rail(tmp_path, monkeypatch)
    refreshed: list = []

    async def fake_refresh(ctx):
        refreshed.append(ctx)

    monkeypatch.setattr(rail, "refresh_skill_prompt", fake_refresh)
    rail._skills_snapshot_signature = (("old", 1.0),)

    await rail._refresh_skill_prompt_if_changed(None)
    assert refreshed == [None]


def _write_skill(path, name: str) -> None:
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n", encoding="utf-8")


def test_signature_skips_files_and_dirs_without_skill_md(tmp_path):
    _write_skill(tmp_path / "beta", "beta")
    _write_skill(tmp_path / "alpha", "alpha")
    (tmp_path / "no-skill").mkdir()
    (tmp_path / "loose.md").write_text("x", encoding="utf-8")

    signature = SkillUseRail(str(tmp_path))._build_skills_snapshot_signature()

    assert [key for key, _ in signature] == [str(tmp_path / "alpha"), str(tmp_path / "beta")]
    assert signature[0][1] == os.stat(tmp_path / "alpha" / "SKILL.md").st_mtime


def test_signature_resolves_linked_skill_directory(tmp_path):
    real = tmp_path / "real" / "linked"
    _write_skill(real, "linked")
    root = tmp_path / "skills"
    root.mkdir()
    try:
        os.symlink(real, root / "alias", target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted")

    signature = SkillUseRail(str(root))._build_skills_snapshot_signature()

    assert [key for key, _ in signature] == [str(real.resolve())]
