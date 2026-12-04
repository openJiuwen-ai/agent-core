# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillUseRail: the per-model-call skill directory check can be rate limited."""

from __future__ import annotations

import pytest

from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail


def _rail(tmp_path, monkeypatch, interval: str | None) -> tuple[SkillUseRail, list]:
    if interval is None:
        monkeypatch.delenv("SKILL_SIGNATURE_CHECK_INTERVAL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SKILL_SIGNATURE_CHECK_INTERVAL_SECONDS", interval)
    rail = SkillUseRail(str(tmp_path))
    calls: list = []

    def fake_signature():
        calls.append(1)
        return ()

    monkeypatch.setattr(rail, "_build_skills_snapshot_signature", fake_signature)
    rail._skills_snapshot_signature = ()
    return rail, calls


@pytest.mark.asyncio
async def test_default_checks_every_model_call(tmp_path, monkeypatch):
    rail, calls = _rail(tmp_path, monkeypatch, None)

    for _ in range(3):
        await rail._refresh_skill_prompt_if_changed(None)

    assert len(calls) == 3


@pytest.mark.asyncio
async def test_interval_skips_repeated_checks(tmp_path, monkeypatch):
    rail, calls = _rail(tmp_path, monkeypatch, "60")

    for _ in range(3):
        await rail._refresh_skill_prompt_if_changed(None)

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_changed_directory_is_picked_up_after_interval(tmp_path, monkeypatch):
    rail, calls = _rail(tmp_path, monkeypatch, "60")
    refreshed: list = []

    async def fake_refresh(ctx):
        refreshed.append(ctx)

    monkeypatch.setattr(rail, "refresh_skill_prompt", fake_refresh)
    rail._skills_snapshot_signature = (("old", 1.0),)

    await rail._refresh_skill_prompt_if_changed(None)
    assert refreshed == [None]

    rail._last_signature_check_ts -= 61
    await rail._refresh_skill_prompt_if_changed(None)
    assert len(calls) == 2
