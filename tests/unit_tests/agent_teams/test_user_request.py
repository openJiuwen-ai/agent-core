# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""USER_REQUEST.md persistence for team execution quality (C0)."""

from __future__ import annotations

from pathlib import Path

from openjiuwen.agent_teams.prompts.messages import build_team_info_text
from openjiuwen.agent_teams.user_request import (
    USER_REQUEST_FILENAME,
    user_request_path,
    write_user_request,
)


def test_write_user_request_creates_file_with_front_matter(tmp_path: Path):
    path = write_user_request(tmp_path, "Deliver scores.csv under /root/out")
    assert path is not None
    text = Path(path).read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "source: pending_user_query" in text
    assert "role: acceptance-baseline" in text
    assert "Deliver scores.csv under /root/out" in text
    assert Path(path).name == USER_REQUEST_FILENAME


def test_write_user_request_idempotent_for_same_body(tmp_path: Path):
    first = write_user_request(tmp_path, "same request")
    second = write_user_request(tmp_path, "same request")
    assert first == second
    body_count = Path(first).read_text(encoding="utf-8").count("same request")
    assert body_count == 1


def test_write_user_request_appends_follow_up(tmp_path: Path):
    write_user_request(tmp_path, "original requirement")
    path = write_user_request(tmp_path, "also write report.md")
    text = Path(path).read_text(encoding="utf-8")
    assert "original requirement" in text
    assert "## Follow-up" in text
    assert "also write report.md" in text


def test_write_user_request_skips_empty(tmp_path: Path):
    assert write_user_request(tmp_path, "  ") is None
    assert write_user_request(None, "hello") is None
    assert not user_request_path(tmp_path).exists()


def test_team_info_mentions_user_request_when_present(tmp_path: Path):
    write_user_request(tmp_path, "baseline text")
    body = build_team_info_text(
        team_info={"team_name": "t1", "display_name": "Team", "desc": "goal"},
        team_workspace_path=str(tmp_path),
        language="cn",
    )
    assert body is not None
    assert "用户原话（原始请求）真源" in body
    assert USER_REQUEST_FILENAME in body
    assert str(user_request_path(tmp_path)) in body
