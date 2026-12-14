# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Package sensitive_paths: YAML action on file_guard axes; overlay cannot widen."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from openjiuwen.harness.security.permission_engine.fileguard.sensitive_paths import (
    load_package_sensitive_paths,
    merge_package_sensitive_paths,
)


def test_sensitive_paths_use_yaml_action_on_axes(tmp_path: Path) -> None:
    from openjiuwen.harness.security.permission_engine.fileguard import sensitive_paths as paths_mod

    paths_mod._SENSITIVE_PATHS_CACHE = None
    with patch.object(Path, "home", return_value=tmp_path):
        entries = load_package_sensitive_paths()
    paths_mod._SENSITIVE_PATHS_CACHE = None
    assert entries
    ssh = next(e for e in entries if e.get("id") == "home_ssh")
    assert ssh["read"] == ssh["write"] == ssh["exec"] == "deny"
    assert ssh.get("layer") == "builtin"
    assert str(ssh["path"]).replace("\\", "/").startswith(tmp_path.as_posix())
    npmrc = next(e for e in entries if e.get("id") == "home_npmrc")
    assert npmrc["read"] == npmrc["write"] == npmrc["exec"] == "ask"


def test_engine_merges_sensitive_paths_for_legacy_host_file_guard() -> None:
    from openjiuwen.harness.security.permission_engine.core import PermissionEngine

    engine = PermissionEngine(
        {
            "enabled": True,
            "tools": {"read_file": "allow"},
            "file_guard": {
                "enabled": True,
                "defaults": {"read": "allow", "write": "allow", "exec": "ask"},
                "paths": [],
            },
        }
    )
    paths = (engine.config.get("file_guard") or {}).get("paths") or []
    builtin_paths = [p for p in paths if isinstance(p, dict) and p.get("layer") == "builtin"]
    assert builtin_paths
    ids = {p.get("id") for p in builtin_paths}
    assert "any_env" in ids
    assert "home_ssh" in ids


def test_overlay_cannot_widen_package_sensitive_path() -> None:
    effective = merge_package_sensitive_paths(
        {
            "file_guard": {
                "enabled": True,
                "paths": [
                    {
                        "path": "**/.ssh/**",
                        "match": "glob",
                        "read": "allow",
                        "write": "allow",
                        "exec": "allow",
                    }
                ],
            }
        }
    )
    ssh = next(
        p
        for p in effective["file_guard"]["paths"]
        if str(p.get("path", "")).replace("\\", "/").endswith(".ssh/**")
        or p.get("id") == "any_ssh"
        or str(p.get("path")) == "**/.ssh/**"
    )
    assert ssh["read"] == "deny"
    assert ssh["write"] == "deny"
    assert ssh["exec"] == "deny"


@pytest.mark.parametrize("name,denied", [("certifi/cacert.pem", False), ("ca-bundle.pem", False),
                                       ("server-key.pem", True), ("privkey.pem", True),
                                       ("private.pem", True), (".ssh/certificate.pem", True)])
def test_public_ca_and_private_key_paths(tmp_path: Path, name: str, denied: bool) -> None:
    from openjiuwen.harness.security.permission_engine.core import PermissionEngine

    engine = PermissionEngine({"enabled": True, "file_guard": {"enabled": True,
        "defaults": {"read": "allow", "write": "allow", "exec": "allow"}}}, workspace_root=tmp_path)
    assert engine.check_file_accesses([(tmp_path / name, "read")]).is_denied is denied


def test_public_ca_explicit_deny_is_retained(tmp_path: Path) -> None:
    from openjiuwen.harness.security.permission_engine.core import PermissionEngine

    ca = tmp_path / "certifi/cacert.pem"
    engine = PermissionEngine({"enabled": True, "file_guard": {"enabled": True,
        "defaults": {"read": "allow", "write": "allow", "exec": "allow"},
        "paths": [{"path": str(ca), "read": "deny"}]}}, workspace_root=tmp_path)
    assert engine.check_file_accesses([(ca, "read")]).is_denied


@pytest.mark.parametrize("action", ["read", "write", "exec"])
@pytest.mark.parametrize("name", ["server-key.pem", "private.pem", ".ssh/certificate.pem"])
def test_protected_pem_paths_deny_every_axis(tmp_path: Path, name: str, action: str) -> None:
    from openjiuwen.harness.security.permission_engine.core import PermissionEngine

    engine = PermissionEngine({"enabled": True, "file_guard": {"enabled": True,
        "defaults": {"read": "allow", "write": "allow", "exec": "allow"}}}, workspace_root=tmp_path)
    assert engine.check_file_accesses([(tmp_path / name, action)]).is_denied


@pytest.mark.parametrize("decision", ["allow", "ask", "deny"])
def test_other_pem_files_follow_configured_policy(tmp_path: Path, decision: str) -> None:
    from openjiuwen.harness.security.permission_engine.core import PermissionEngine

    engine = PermissionEngine({"enabled": True, "file_guard": {"enabled": True,
        "defaults": {"read": decision, "write": "allow", "exec": "allow"}}}, workspace_root=tmp_path)
    assert engine.check_file_accesses([(tmp_path / "bundle.pem", "read")]).permission.value == decision


@pytest.mark.parametrize("name,rule_id", [
    (".bash_history", "any_bash_history"),
    (".zsh_history", "any_zsh_history"),
    (".python_history", "any_python_history"),
    ("ConsoleHost_history.txt", "any_powershell_history"),
])
def test_command_history_native_reads_require_approval(tmp_path: Path, name: str, rule_id: str) -> None:
    from openjiuwen.harness.security.permission_engine.core import PermissionEngine

    engine = PermissionEngine({"enabled": True, "file_guard": {"enabled": True,
        "defaults": {"read": "allow", "write": "allow", "exec": "allow"}}}, workspace_root=tmp_path)
    result = engine.check_file_accesses([(tmp_path / name, "read")])
    assert result.needs_approval
    assert rule_id in {entry.get("id") for entry in load_package_sensitive_paths()}
    assert any(match.rule_id.endswith(name) for match in result.matches)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name,arguments,name", [
    ("read_file", {"path": ".bash_history"}, ".bash_history"),
    ("bash", {"command": "cat .bash_history"}, ".bash_history"),
    ("powershell", {"command": "Get-Content ConsoleHost_history.txt"}, "ConsoleHost_history.txt"),
])
async def test_command_history_tool_reads_require_approval(tmp_path: Path, tool_name, arguments, name) -> None:
    from openjiuwen.harness.security.permission_engine.core import PermissionEngine

    engine = PermissionEngine({"enabled": True, "tools": {tool_name: "allow"},
        "file_guard": {"enabled": True,
            "defaults": {"read": "allow", "write": "allow", "exec": "allow"}}}, workspace_root=tmp_path)
    result = await engine.check_permission(tool_name, arguments)
    assert result.needs_approval
    assert name in " ".join(result.external_paths or [])
