# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the new-deck PPT brief agent."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from openjiuwen.harness.rails import AskUserRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.brief import (
    create_ppt_brief_agent,
    parse_ppt_brief,
    resolve_template_route,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.brief import agent as agent_module
from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief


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
    monkeypatch.setattr(agent_module, "Model", _Model)
    monkeypatch.setenv("PPT_BRIEF_TEST_KEY", "sk-test")
    config_path = tmp_path / "model.yaml"
    _write_model_config(config_path)

    created = create_ppt_brief_agent(workspace=tmp_path / "workspace", model_config_ref=str(config_path))

    assert created["card"].name == "ppt_brief"
    assert captured["language"] == "cn"
    assert captured["enable_task_loop"] is False
    assert captured["max_iterations"] == 12
    assert captured["model"].model_client_config.api_key == "sk-test"
    rails = captured["rails"]
    assert len(rails) == 1
    assert isinstance(rails[0], AskUserRail)
    tools = captured["tools"]
    assert len(tools) == 1
    assert tools[0].card.name == "resolve_template_route"
    prompt = str(captured["system_prompt"])
    assert "不要写大纲" in prompt
    assert "material" in prompt
    assert "fill-direct" in prompt
    assert "edit" in prompt
    assert "不重问主题" in prompt


def test_parse_brief_keeps_unstated_fields_empty() -> None:
    brief = parse_ppt_brief(
        """```json
        {
          "input_kind": "material",
          "topic": "Agent 自演进",
          "material_paths": ["D:/notes.docx"],
          "hard_requirements": ["必须有一页架构"],
          "status": "confirmed"
        }
        ```"""
    )

    assert isinstance(brief, PptBrief)
    assert brief.input_kind == "material"
    assert brief.audience == ""
    assert brief.slide_count is None
    assert brief.template_branch is None
    assert brief.material_paths == ["D:/notes.docx"]


def test_parse_template_brief_keeps_branch() -> None:
    brief = parse_ppt_brief(
        json.dumps(
            {
                "input_kind": "template",
                "topic": "季度经营会",
                "slide_count": {"min": 10, "max": 12},
                "template_branch": "fill-direct",
                "template_reason": "raw_pptx_source",
                "status": "confirmed",
            }
        )
    )

    assert brief.template_branch == "fill-direct"
    assert brief.slide_count is not None
    assert brief.slide_count.max == 12


def test_parse_brief_rejects_style_and_page_default() -> None:
    with pytest.raises(ValueError):
        parse_ppt_brief(
            '{"input_kind":"topic","topic":"t","style_id":"business-classic","status":"confirmed"}'
        )


def test_slide_count_rejects_inverted_range() -> None:
    with pytest.raises(ValueError, match="cannot exceed"):
        parse_ppt_brief(
            '{"input_kind":"topic","topic":"t","slide_count":{"min":12,"max":8},"status":"confirmed"}'
        )


def test_parse_edit_brief_keeps_the_file_and_change() -> None:
    brief = parse_ppt_brief(
        json.dumps(
            {
                "input_kind": "edit",
                "source_pptx": "D:/deck.pptx",
                "hard_requirements": ["把第 3 页标题改成红色"],
                "status": "confirmed",
            }
        )
    )

    assert brief.input_kind == "edit"
    assert brief.topic == ""
    assert brief.source_pptx == "D:/deck.pptx"
    assert brief.audience == ""
    assert brief.slide_count is None


def test_edit_brief_requires_a_file() -> None:
    with pytest.raises(ValueError, match="source_pptx"):
        parse_ppt_brief('{"input_kind":"edit","topic":"改标题","status":"confirmed"}')


def test_topic_brief_rejects_template_branch() -> None:
    with pytest.raises(ValueError, match="template_branch"):
        parse_ppt_brief(
            '{"input_kind":"topic","topic":"t","template_branch":"preset","status":"confirmed"}'
        )


def test_resolve_template_route_drops_next_command(monkeypatch, tmp_path: Path) -> None:
    class _Completed:
        stdout = json.dumps(
            {
                "branch": "fill-direct",
                "reason": "raw_pptx_source",
                "warnings": [],
                "packDir": None,
                "sourcePath": str(tmp_path / "deck.pptx"),
                "next": "node build-fill-contract.mjs",
                "fillDir": str(tmp_path / "fill"),
            }
        )
        stderr = ""

    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.brief.template_route.subprocess.run",
        lambda *args, **kwargs: _Completed(),
    )

    result = resolve_template_route(source_path=str(tmp_path / "deck.pptx"))

    assert result["branch"] == "fill-direct"
    assert "next" not in result
    assert "fillDir" not in result


def test_resolve_template_route_rejects_relative_path() -> None:
    result = resolve_template_route(source_path="deck.pptx")

    assert result["branch"] == "error"
    assert result["reason"] == "path_not_absolute"
