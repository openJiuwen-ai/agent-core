# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The short workspace path refers to the same files for all local tools."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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
@pytest.mark.parametrize("parent_name", ["links", "用户 Temp"])
def test_same_workspace_in_file_and_shell_tools(workspace, monkeypatch, parent_name):
    real, root = workspace
    alias_root = root.with_name(parent_name)
    monkeypatch.setattr(access, "_alias_root", lambda: alias_root)
    short = Path(access.team_workspace_access_path(str(real)))
    assert short.parent == alias_root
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
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700)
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


def test_windows_junction_failure_inherits_directory_acl_and_logs(workspace, monkeypatch):
    real, root = workspace
    windows_os = Mock(wraps=os)
    windows_os.name = "nt"
    monkeypatch.setattr(access, "os", windows_os)
    monkeypatch.setattr(access, "_private_root", lambda path: path.is_dir())
    mkdir = Mock(side_effect=Path.mkdir)
    monkeypatch.setattr(Path, "mkdir", lambda path, **kwargs: mkdir(path, **kwargs))
    create = Mock(side_effect=PermissionError(13, "junction creation denied"))
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(CreateJunction=create))
    warning = Mock()
    monkeypatch.setattr(access, "team_logger", SimpleNamespace(warning=warning))

    assert access.team_workspace_access_path(str(real)) == str(real)
    mkdir.assert_called_once_with(root, exist_ok=True)
    create.assert_called_once()
    warning.assert_called_once()
    assert warning.call_args.args[1:] == ("PermissionError", 13, None)


def test_windows_shared_temp_uses_profile_temp(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    local_app_data = home / "AppData" / "Local"
    profile_temp = local_app_data / "Temp"
    profile_temp.mkdir(parents=True)
    monkeypatch.setattr(access, "os", SimpleNamespace(name="nt", environ={"LOCALAPPDATA": str(local_app_data)}))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(access.tempfile, "gettempdir", lambda: str(tmp_path / "shared-temp"))

    assert access._alias_root() == profile_temp / "ojt"


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX mode bits")
def test_posix_alias_root_honors_trusted_temp_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(access.tempfile, "gettempdir", lambda: str(tmp_path))
    tmp_path.chmod(0o700)
    assert access._alias_root() == tmp_path.resolve() / f"ojt-{os.getuid()}"
    tmp_path.chmod(0o777)
    assert access._alias_root() is None
