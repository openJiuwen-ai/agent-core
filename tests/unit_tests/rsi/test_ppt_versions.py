# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Artifact versions are assigned once and resolve back to the stored file."""

from pathlib import Path

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import assign_artifact, commit_run, resolve_artifact


def test_a_successful_run_is_not_reused(tmp_path: Path) -> None:
    first = assign_artifact(tmp_path, operation="generate")
    commit_run(
        tmp_path,
        request_id="one",
        operation="generate",
        status="success",
        artifact_id=first.artifact_id,
        version=first.version,
        file_uri=first.file_uri,
    )
    second = assign_artifact(tmp_path, operation="generate")

    assert first.artifact_id == "ppt-v0"
    assert second.artifact_id == "ppt-v1"
    assert second.file_uri == "artifact://ppt-v1"


def test_modify_keeps_the_next_deck_number_when_the_plan_id_ends_in_a_version(tmp_path: Path) -> None:
    first = assign_artifact(tmp_path, operation="generate")
    commit_run(
        tmp_path,
        request_id="one",
        operation="generate",
        status="success",
        artifact_id=first.artifact_id,
        version=first.version,
        file_uri=first.file_uri,
    )
    repaired = assign_artifact(tmp_path, operation="modify", plan_id="plan-eval-v2")

    assert repaired.artifact_id == "ppt-v1"
    assert repaired.version == "V1"


def test_resolve_artifact_points_at_the_stored_pptx(tmp_path: Path) -> None:
    assigned = assign_artifact(tmp_path, operation="generate")
    path = resolve_artifact(tmp_path, assigned.file_uri)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"pptx")

    assert resolve_artifact(tmp_path, "artifact://ppt-v0") == path
    with pytest.raises(ValueError):
        resolve_artifact(tmp_path, "file://ppt-v0")
