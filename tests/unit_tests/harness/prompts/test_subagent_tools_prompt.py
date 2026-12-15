# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for runtime subagent tool prompt metadata."""

from openjiuwen.harness.prompts.sections.subagent_tools import (
    build_subagent_tools_system_prompt,
)
from openjiuwen.harness.prompts.tools.subagent_tools import (
    SUBAGENT_SPAWN_DESCRIPTION,
)


def test_subagent_system_prompt_includes_spawn_trigger_rules_cn() -> None:
    prompt = build_subagent_tools_system_prompt("cn")

    assert "用户或适用的 AGENTS.md、技能明确要求委派时" in prompt
    assert "独立任务并行发起，分开写入范围" in prompt
    assert "自己完成阻塞下一步的工作" in prompt
    assert "同轮收齐并核验结果" in prompt


def test_subagent_system_prompt_includes_spawn_trigger_rules_en() -> None:
    prompt = build_subagent_tools_system_prompt("en")

    assert "only when the user or applicable AGENTS.md or skill instructions request delegation" in prompt
    assert "Launch independent work together, separate write scopes" in prompt
    assert "keep blocking work local" in prompt
    assert "collect and verify the results in the same turn" in prompt


def test_spawn_description_states_delegation_authorization_cn() -> None:
    desc = SUBAGENT_SPAWN_DESCRIPTION["cn"]

    assert "AGENTS.md" in desc
    assert "spawn 条件" in desc or "不能单凭" in desc
    assert "同一 turn 用 subagent_wait 取结果" in desc
    assert "干等" in desc or "并行" in desc


def test_spawn_description_states_delegation_authorization_en() -> None:
    desc = SUBAGENT_SPAWN_DESCRIPTION["en"]

    assert "authorized persistent independent task" in desc
    assert "only when the user or AGENTS.md/skill explicitly requests delegation" in desc
    assert "Wait in the same turn" in desc
    assert "selection, not authorization" in desc
