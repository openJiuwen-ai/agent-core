# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for ACH evaluation trajectory storage."""

from __future__ import annotations

import json

from openjiuwen.agent_evolving.trajectory.model import Trajectory
from openjiuwen.agent_evolving.trajectory.schema import TRAJECTORY_ID
from openjiuwen.agent_evolving.trajectory.spans import attributes_from_map, write_llm_exchange
from openjiuwen.rsi.harness_rsi.evaluator.case_backend import (
    _is_runtime_workspace_metadata,
    _skip_trace_snapshot_path,
)
from openjiuwen.rsi.harness_rsi.evaluator.case_runner import (
    _messages_from_role_trajectory,
    _skip_harvest_path,
)
from openjiuwen.rsi.harness_rsi.evaluator.trajectory_paths import (
    RoleFileTrajectoryStore,
)
from openjiuwen.extensions.observability import semconv


def _trajectory(trajectory_id: str, spans: list[dict]) -> Trajectory:
    return Trajectory.from_otlp(
        {
            "resourceSpans": [
                {
                    "resource": {"attributes": attributes_from_map({TRAJECTORY_ID: trajectory_id})},
                    "scopeSpans": [{"scope": {}, "spans": spans}],
                }
            ]
        }
    )


def test_role_file_trajectory_store_writes_bounded_latest_snapshot(tmp_path) -> None:
    store = RoleFileTrajectoryStore(tmp_path, "ui-designer")
    large_text = "x" * 20_000
    large_tool_schema = {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": large_text,
            "parameters": {"type": "object", "properties": {"content": {"description": large_text}}},
        },
    }
    first = _trajectory(
        "first",
        [
            {
                "traceId": "1" * 32,
                "spanId": "1" * 16,
                "name": "chat deepseek-v4-flash",
                "attributes": attributes_from_map(
                    {
                        semconv.GEN_AI_OPERATION_NAME: "chat",
                        semconv.GEN_AI_REQUEST_MODEL: "deepseek-v4-flash",
                        semconv.GEN_AI_TOOL_DEFINITIONS: [large_tool_schema],
                        **write_llm_exchange(
                            [
                                {"role": "system", "content": large_text},
                                {"role": "user", "content": "task"},
                                {"role": "assistant", "content": large_text},
                                {"role": "tool", "content": large_text},
                                {"role": "user", "content": "latest"},
                            ],
                            [{"role": "assistant", "content": large_text}],
                        ),
                    }
                ),
            },
            {
                "traceId": "1" * 32,
                "spanId": "2" * 16,
                "name": "execute_tool write_file",
                "attributes": attributes_from_map(
                    {
                        semconv.GEN_AI_OPERATION_NAME: "execute_tool",
                        semconv.GEN_AI_TOOL_NAME: "write_file",
                        semconv.GEN_AI_TOOL_CALL_ARGUMENTS: {"content": large_text},
                        semconv.GEN_AI_TOOL_CALL_RESULT: {"ok": True, "content": large_text},
                    }
                ),
            },
        ],
    )
    second = _trajectory("second", [])

    store.save(first)
    store.save(second)

    path = tmp_path / "ui-designer.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    saved = json.loads(lines[0])
    assert saved["execution_id"] == "second"

    store.save(first)
    saved = json.loads(path.read_text(encoding="utf-8"))
    llm_detail = saved["steps"][0]["detail"]
    tool_detail = saved["steps"][1]["detail"]

    assert len(json.dumps(saved, ensure_ascii=False)) < 30_000
    assert llm_detail["tools"] == [{"name": "write_file", "type": "function"}]
    assert "description" not in llm_detail["tools"][0]
    assert llm_detail["meta"]["omitted_message_count"] == 1
    assert all(len(message.get("content", "")) <= 1600 for message in llm_detail["messages"])
    assert len(tool_detail["call_args"]["content"]) <= 1600
    assert len(tool_detail["call_result"]["content"]) <= 1600


def _chat_span(span_id: str, extra_attributes: dict) -> dict:
    return {
        "traceId": "1" * 32,
        "spanId": span_id * 16,
        "name": "chat deepseek-v4-flash",
        "attributes": attributes_from_map(
            {
                semconv.GEN_AI_OPERATION_NAME: "chat",
                semconv.GEN_AI_REQUEST_MODEL: "deepseek-v4-flash",
                **extra_attributes,
                **write_llm_exchange(
                    [{"role": "user", "content": "task"}],
                    [{"role": "assistant", "content": "ok"}],
                ),
            }
        ),
    }


def test_role_store_decodes_json_string_tool_definitions(tmp_path) -> None:
    store = RoleFileTrajectoryStore(tmp_path, "ui-designer")
    tools_json = json.dumps([{"type": "function", "function": {"name": "search"}}])
    store.save(_trajectory("with-tools", [_chat_span("1", {semconv.GEN_AI_TOOL_DEFINITIONS: tools_json})]))

    saved = json.loads((tmp_path / "ui-designer.jsonl").read_text(encoding="utf-8"))
    assert saved["steps"][0]["detail"]["tools"] == [{"name": "search", "type": "function"}]


def test_role_store_decodes_empty_json_tool_definitions_as_list(tmp_path) -> None:
    store = RoleFileTrajectoryStore(tmp_path, "ui-designer")
    store.save(_trajectory("no-tools", [_chat_span("2", {semconv.GEN_AI_TOOL_DEFINITIONS: "[]"})]))

    saved = json.loads((tmp_path / "ui-designer.jsonl").read_text(encoding="utf-8"))
    assert saved["steps"][0]["detail"]["tools"] == []


def test_role_trajectory_reader_uses_tool_call_args_and_results() -> None:
    messages = _messages_from_role_trajectory(
        {
            "steps": [
                {
                    "kind": "tool",
                    "detail": {
                        "tool_name": "write_file",
                        "call_args": {"file_path": "artifacts/index.html"},
                        "call_result": {"success": True},
                    },
                }
            ]
        }
    )

    tool_call = messages[0]["tool_calls"][0]
    assert tool_call["name"] == "write_file"
    assert "artifacts/index.html" in tool_call["input"]
    assert "true" in tool_call["output"].lower()


def test_role_trajectory_reader_preserves_middle_decisions_without_cumulative_duplicates() -> None:
    steps = []
    cumulative_messages = [
        {"role": "system", "content": "system policy"},
        {"role": "user", "content": "fix the task"},
    ]
    for index in range(20):
        if index == 10:
            cumulative_messages.append({"role": "user", "content": "recovery after an empty turn"})
        steps.append(
            {
                "kind": "llm",
                "detail": {
                    "messages": [*cumulative_messages],
                    "response": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": f"causal decision {index}",
                    },
                },
            }
        )
        cumulative_messages.append({"role": "assistant", "content": f"causal decision {index}"})

    messages = _messages_from_role_trajectory({"steps": steps})
    serialized = json.dumps(messages, ensure_ascii=False)

    assert len(messages) == 23
    assert serialized.count("system policy") == 1
    assert serialized.count("fix the task") == 1
    assert "causal decision 10" in serialized
    assert "trajectory_step_11:response" in serialized
    assert "recovery after an empty turn" in serialized


def test_runtime_workspace_metadata_is_not_solver_evidence() -> None:
    runtime_paths = [
        "AGENT.md",
        "HEARTBEAT.md",
        "context/session.json",
        "memory/notes.md",
        "messages/turn.json",
        "skills/.workspace",
        "agents/solver/.workspace",
    ]
    for path in runtime_paths:
        assert _is_runtime_workspace_metadata(path)
        assert _skip_trace_snapshot_path(path)
        assert _skip_harvest_path(path)

    assert not _is_runtime_workspace_metadata("src/agent.py")
    assert not _skip_trace_snapshot_path("src/agent.py")
    assert not _skip_harvest_path("src/agent.py")


def test_role_store_can_preserve_recovery_invocations(tmp_path):
    store = RoleFileTrajectoryStore(tmp_path, "solver", merge_invocations=True)
    for index in (1, 2):
        store.save(_trajectory(str(index), [{
            "traceId": "1" * 32, "spanId": str(index) * 16,
            "name": "execute_tool probe", "attributes": attributes_from_map({
                semconv.GEN_AI_OPERATION_NAME: "execute_tool",
                semconv.GEN_AI_TOOL_NAME: f"probe_{index}",
                semconv.GEN_AI_TOOL_CALL_ARGUMENTS: {}, semconv.GEN_AI_TOOL_CALL_RESULT: "ok",
            }),
        }]))
    saved = json.loads((tmp_path / "solver.jsonl").read_text())
    assert [step["detail"]["tool_name"] for step in saved["steps"]] == ["probe_1", "probe_2"]


def test_role_projection_does_not_invent_an_unobserved_tool_result(tmp_path):
    from openjiuwen.rsi.harness_rsi.evaluator.trajectory_usage import collect_successful_tool_names

    store = RoleFileTrajectoryStore(tmp_path, "solver")
    store.save(_trajectory("partial", [{
        "traceId": "1" * 32, "spanId": "1" * 16,
        "name": "execute_tool probe", "attributes": attributes_from_map({
            semconv.GEN_AI_OPERATION_NAME: "execute_tool",
            semconv.GEN_AI_TOOL_NAME: "probe",
            semconv.GEN_AI_TOOL_CALL_ARGUMENTS: {},
        }),
    }]))
    archive = json.loads((tmp_path / "solver.jsonl").read_text())
    names = set()
    collect_successful_tool_names(archive, names)
    assert names == set()
    assert "call_result" not in archive["steps"][0]["detail"]
