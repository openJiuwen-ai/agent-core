# coding: utf-8
"""Tests for CLI agent factory rails."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openjiuwen.harness.cli.agent.config import load_config
from openjiuwen.harness.cli.agent.factory import create_agent
from openjiuwen.harness.rails import ConfirmInterruptRail


@pytest.mark.parametrize("private_ca", [False, True])
def test_create_agent_only_requires_confirm_for_file_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_ca: bool,
) -> None:
    """CLI should not prompt for bash approval, only file writes/edits."""
    captured: dict[str, object] = {}

    def _fake_create_deep_agent(*args, **kwargs):
        captured.update(kwargs)
        captured["model"] = args[0]
        return SimpleNamespace(
            deep_config=SimpleNamespace(
                workspace=SimpleNamespace(root_path="")
            )
        )

    monkeypatch.setattr("openjiuwen.harness.cli.agent.config.load_settings_json", lambda: {})
    monkeypatch.delenv("OPENJIUWEN_SSL_CERT", raising=False)
    ca_file = tmp_path / "private-ca.pem"
    if private_ca:
        ca_file.touch()
        monkeypatch.setenv("OPENJIUWEN_SSL_CERT", str(ca_file))
    cfg = load_config(api_key="test-key", workspace=str(tmp_path / "workspace"))

    with patch(
        "openjiuwen.harness.cli.agent.factory.build_system_prompt",
        return_value="system prompt",
    ), patch(
        "openjiuwen.harness.cli.agent.factory._build_memory_rail",
        return_value=None,
    ), patch(
        "openjiuwen.harness.cli.agent.factory._load_mcp_configs",
        return_value=[],
    ), patch(
        "openjiuwen.harness.cli.agent.factory._load_vision_config",
        return_value=None,
    ), patch(
        "openjiuwen.harness.cli.agent.factory._load_audio_config",
        return_value=None,
    ), patch(
        "openjiuwen.harness.cli.agent.factory._build_subagents",
        return_value=[],
    ), patch(
        "openjiuwen.harness.cli.agent.factory.create_web_tools",
        return_value=[],
    ), patch(
        "openjiuwen.harness.cli.agent.factory.create_deep_agent",
        side_effect=_fake_create_deep_agent,
    ):
        create_agent(cfg)

    assert captured["model"].model_client_config.verify_ssl is True
    assert captured["model"].model_client_config.ssl_cert == (str(ca_file.resolve()) if private_ca else None)
    rails = captured["rails"]
    confirm_rails = [
        rail for rail in rails
        if isinstance(rail, ConfirmInterruptRail)
    ]
    assert len(confirm_rails) == 1
    assert confirm_rails[0].get_tools() == {
        "write_file",
        "edit_file",
    }
