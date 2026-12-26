# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static web-artifact evaluation never launches a local browser."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from openjiuwen.rsi.evaluator.evidence_adapters import registry
from openjiuwen.rsi.evaluator.judge_skills import (
    format_judge_skill_instructions,
    resolve_judge_skills,
    resolve_judge_skills_for_task,
)
from openjiuwen.rsi.evaluator.judger import llm_as_judge
from openjiuwen.rsi.evaluator.judger.llm_as_judge import (
    _artifact_runtime_score_ceiling,
)


def test_registry_returns_not_applicable_without_starting_browser_or_cdp(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    evidence_dir = tmp_path / "judge" / "evidence"
    artifacts.mkdir()
    (artifacts / "index.html").write_text("<!doctype html>", encoding="utf-8")

    with (
        patch("asyncio.create_subprocess_exec") as process,
        patch("socket.create_connection") as connect,
    ):
        evidence = registry.collect_artifact_runtime_evidence(artifacts, evidence_dir)

    assert evidence["adapter"] == "none"
    assert evidence["status"] == "not_applicable"
    assert evidence["observations"] == []
    process.assert_not_called()
    connect.assert_not_called()


def test_registry_reuses_cached_non_browser_evidence(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    evidence_dir = tmp_path / "judge" / "evidence"
    artifacts.mkdir()
    evidence_dir.mkdir(parents=True)
    expected = {"adapter": "none", "status": "not_applicable", "observations": []}
    (evidence_dir / "artifact_runtime_evidence.json").write_text(
        json.dumps(expected),
        encoding="utf-8",
    )

    assert registry.collect_artifact_runtime_evidence(artifacts, evidence_dir) == expected


def test_registry_does_not_reuse_legacy_browser_evidence(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    evidence_dir = tmp_path / "judge" / "evidence"
    artifacts.mkdir()
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "artifact_runtime_evidence.json").write_text(
        json.dumps({"adapter": "web", "status": "collected", "observations": []}),
        encoding="utf-8",
    )

    evidence = registry.collect_artifact_runtime_evidence(artifacts, evidence_dir)

    assert evidence["adapter"] == "none"
    assert evidence["status"] == "not_applicable"


def test_web_runtime_score_ceiling_distinguishes_smoke_from_failure() -> None:
    smoke = {
        "adapter": "web",
        "status": "collected",
        "score_policy": {"failure_ceiling": 0.65, "smoke_only_ceiling": 0.85},
        "observations": [
            {"type": "browser_execution", "status": "passed"},
            {"type": "runtime_errors", "status": "passed"},
        ],
    }
    broken = {
        "adapter": "web",
        "status": "collected",
        "score_policy": {"failure_ceiling": 0.65, "smoke_only_ceiling": 0.85},
        "observations": [{"type": "runtime_errors", "status": "failed"}],
    }

    assert _artifact_runtime_score_ceiling(smoke) == 0.85
    assert _artifact_runtime_score_ceiling(broken) == 0.65
    assert _artifact_runtime_score_ceiling({"adapter": "none"}) is None


def test_web_judge_skill_is_discovered_for_static_artifacts(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    assert resolve_judge_skills(artifacts) == []

    (artifacts / "index.html").write_text("<!doctype html>", encoding="utf-8")
    skills = resolve_judge_skills(artifacts)

    assert [skill.name for skill in skills] == ["web"]
    assert skills[0].evidence_profile == ""
    assert skills[0].required_case_evidence == ()
    assert skills[0].runtime_failure_ceiling is None
    instructions = format_judge_skill_instructions(skills)
    assert "Web Judge Skill" in instructions
    assert "Local browser execution is not available" in instructions
    assert [skill.name for skill in resolve_judge_skills_for_task("Build a browser game")] == ["web"]
    assert resolve_judge_skills_for_task("Create an investor memo") == []


def test_registry_attaches_active_judge_skill_policy_without_browser_collection(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    evidence_dir = tmp_path / "judge" / "evidence"
    artifacts.mkdir()
    (artifacts / "index.html").write_text("<!doctype html>", encoding="utf-8")

    evidence = registry.collect_artifact_runtime_evidence(
        artifacts,
        evidence_dir,
        judge_skills=["web"],
        score_policy={"failure_ceiling": 0.65, "smoke_only_ceiling": 0.85},
    )

    assert evidence["adapter"] == "none"
    assert evidence["judge_skills"] == ["web"]
    assert evidence["score_policy"]["smoke_only_ceiling"] == 0.85


def test_direct_judge_prompt_mounts_static_web_skill(tmp_path: Path, monkeypatch) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "index.html").write_text("<!doctype html><button>Play</button>", encoding="utf-8")
    monkeypatch.setattr(
        llm_as_judge,
        "collect_artifact_runtime_evidence",
        lambda *_args, **_kwargs: {
            "adapter": "none",
            "status": "not_applicable",
            "observations": [],
        },
    )

    prompt = llm_as_judge._build_direct_judge_prompt(
        base_prompt="judge this artifact",
        case_dir=tmp_path,
    )

    assert "### Active domain judge skills" in prompt
    assert "#### Judge skill: web" in prompt
    assert "Local browser execution is not available" in prompt
    assert "## Quality contract" in prompt
