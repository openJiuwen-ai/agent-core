# coding: utf-8
"""Tests for the CLI's model API mode: --api-mode, OPENJIUWEN_API_MODE and apiMode in settings.json."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from openjiuwen.core.foundation.llm.schema.config import LLMApiMode
from openjiuwen.harness.cli import cli as cli_module
from openjiuwen.harness.cli.agent import config as config_module
from openjiuwen.harness.cli.agent.config import API_MODES, CLIConfig, load_config
from openjiuwen.harness.cli.agent.factory import create_agent


@pytest.fixture
def no_user_settings(monkeypatch):
    """Keep the user's own settings.json and environment out of the test."""
    settings: dict = {}
    monkeypatch.setattr(config_module, "load_settings_json", lambda path=None: settings)
    for name in ("OPENJIUWEN_API_MODE", "OPENJIUWEN_API_KEY", "OPENJIUWEN_SERVER_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENJIUWEN_API_KEY", "test-key")
    return settings


def test_api_modes_match_the_sdk_values() -> None:
    assert API_MODES == tuple(mode.value for mode in LLMApiMode)


def test_api_mode_priority_is_argument_then_env_then_settings(no_user_settings, monkeypatch) -> None:
    # Unset everywhere: "" (Chat Completions).
    assert load_config().api_mode == ""

    no_user_settings["apiMode"] = "anthropic_messages"
    assert load_config().api_mode == "anthropic_messages"

    monkeypatch.setenv("OPENJIUWEN_API_MODE", "chat_completions")
    assert load_config().api_mode == "chat_completions"

    assert load_config(api_mode="responses").api_mode == "responses"


def test_unknown_api_mode_is_refused(no_user_settings, monkeypatch) -> None:
    monkeypatch.setenv("OPENJIUWEN_API_MODE", "response")
    with pytest.raises(ValueError, match="api_mode='response' is not one of"):
        load_config()


def test_api_mode_flag_reaches_the_config(no_user_settings) -> None:
    seen: list[CLIConfig] = []

    async def _fake_run_once(opts, prompt, output_format):
        seen.append(load_config(api_mode=opts.api_mode))
        return 0

    with patch.object(cli_module, "_run_once", _fake_run_once):
        result = CliRunner().invoke(cli_module.cli, ["--api-mode", "responses", "run", "hello"])

    assert result.exit_code == 0, result.output
    assert [cfg.api_mode for cfg in seen] == ["responses"]


@pytest.mark.parametrize(("api_mode", "expected"), [("responses", "responses"), ("", None)])
def test_create_agent_passes_api_mode_to_init_model(api_mode, expected) -> None:
    cfg = CLIConfig(api_key="test-key", api_mode=api_mode, workspace="/tmp/openjiuwen-cli-test")
    agent = SimpleNamespace(deep_config=SimpleNamespace(workspace=SimpleNamespace(root_path="")))
    factory = "openjiuwen.harness.cli.agent.factory"

    with patch(f"{factory}.init_model", return_value=object()) as init_model, patch(
        f"{factory}.build_system_prompt", return_value="system prompt"
    ), patch(f"{factory}._build_memory_rail", return_value=None), patch(
        f"{factory}._load_mcp_configs", return_value=[]
    ), patch(f"{factory}._load_vision_config", return_value=None), patch(
        f"{factory}._load_audio_config", return_value=None
    ), patch(f"{factory}._build_subagents", return_value=[]), patch(
        f"{factory}.create_web_tools", return_value=[]
    ), patch(f"{factory}.create_deep_agent", return_value=agent):
        create_agent(cfg)

    assert init_model.call_args.kwargs["api_mode"] == expected
