# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the new-deck PPT brief agent."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.brief import create_ppt_brief_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import agent as agent_module
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import model as model_module


class _Model:
    def __init__(self, model_client_config, model_config=None):
        self.model_client_config = model_client_config
        self.model_config = model_config


def _write_model_config(path: Path) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "model_client_config": {
                    "client_provider": "OpenAI",
                    "api_key": "${PPT_BRIEF_TEST_KEY}",
                    "api_base": "http://localhost",
                    "verify_ssl": False,
                },
                "model_request_config": {"model": "ppt-brief-test", "temperature": 0},
            }
        ),
        encoding="utf-8",
    )


def test_brief_agent_stops_at_confirmation(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_create_deep_agent(*args, **kwargs):
        captured.update(kwargs)
        captured["model"] = args[0] if args else kwargs.get("model")
        return captured

    monkeypatch.setattr(agent_module, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(model_module, "Model", _Model)
    monkeypatch.setenv("PPT_BRIEF_TEST_KEY", "sk-test")
    config_path = tmp_path / "model.yaml"
    _write_model_config(config_path)

    created = create_ppt_brief_agent(workspace=tmp_path / "workspace", model_config_ref=str(config_path))

    assert created["card"].name == "ppt_brief"
    assert captured["language"] == "cn"
    assert captured["enable_task_loop"] is False
    assert captured["max_iterations"] == 16
    assert captured["model"].model_client_config.api_key == "sk-test"
    assert captured["tools"] == []
    assert captured["restrict_to_work_dir"] is False
    assert [item.__class__.__name__ for item in captured["rails"]] == ["SysOperationRail"]
    prompt = str(captured["system_prompt"])
    assert "不要生成演示文稿" in prompt
    assert "presentation_goal" in prompt
    assert "reference_materials" in prompt
    assert "templates" in prompt
    assert "other_notes" in prompt
    assert "read_file" in prompt
    assert "由 Agent 决定" in prompt


