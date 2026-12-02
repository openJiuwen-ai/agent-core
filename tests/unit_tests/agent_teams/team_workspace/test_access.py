# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The short workspace path refers to the same files for all local tools."""

import os
import subprocess
from pathlib import Path

import pytest

from openjiuwen.agent_teams.team_workspace import access


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "links"
    real = tmp_path / "long storage directory" / "per-member data" / "team-workspace"
    real.mkdir(parents=True)
    monkeypatch.setattr(access, "_alias_root", lambda: root)
    return real, root


@pytest.mark.skipif(os.name not in {"posix", "nt"}, reason="requires native directory links")
def test_same_workspace_in_file_and_shell_tools(workspace):
    real, _ = workspace
    short = Path(access.team_workspace_access_path(str(real)))
    assert short != real
    assert short == Path(access.team_workspace_access_path(str(real)))
    (short / "artifact.txt").write_text("shared", encoding="utf-8")
    assert (real / "artifact.txt").read_text(encoding="utf-8") == "shared"
    command = ["cmd", "/c", "type", "artifact.txt"] if os.name == "nt" else ["cat", "artifact.txt"]
    result = subprocess.run(command, cwd=short, check=True, capture_output=True, text=True)
    assert result.stdout.strip() == "shared"

    access.remove_team_workspace_alias(real)
    assert not short.exists() and not short.is_symlink()
    assert (real / "artifact.txt").is_file()
    assert short == Path(access.team_workspace_access_path(str(real)))


def test_existing_directory_is_preserved(workspace):
    real, root = workspace
    root.mkdir(mode=0o700)
    occupied = access._alias_for(root, real.resolve())
    occupied.mkdir()
    (occupied / "data").touch()
    assert access.team_workspace_access_path(str(real)) == str(real)
    access.remove_team_workspace_alias(real)
    assert (occupied / "data").is_file()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX mode bits")
def test_world_accessible_alias_directory_is_rejected(workspace):
    real, root = workspace
    root.mkdir()
    root.chmod(0o755)
    assert access.team_workspace_access_path(str(real)) == str(real)
    assert list(root.iterdir()) == []
