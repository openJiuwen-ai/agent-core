# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RSI ``harness_provider`` backend: cases answered by a third-party harness provider."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml

from openjiuwen.harness_protocol import (
    PROTOCOL_VERSION,
    AbortMode,
    HarnessCapability,
    HarnessCard,
    HarnessContext,
    ItemEventKind,
    ItemLifecycleEvent,
    OutputEvent,
    OutputKind,
    OutputOperation,
    TurnError,
    TurnEventKind,
    TurnResult,
    TurnStatus,
    json_value_to_builtin,
)
from openjiuwen.harness_providers import register_harness_provider, unregister_harness_provider
from openjiuwen.harness_providers.base import PendingTurn, SerializedTurnHarness, TurnTiming, interrupted_result
from openjiuwen.rsi.harness_rsi.config import AutoCoordinatingHarnessConfig, EvaluatorConfig
from openjiuwen.rsi.harness_rsi.config.config import HarnessProviderTargetConfig, evaluator_protocol_config
from openjiuwen.rsi.harness_rsi.evaluator import TeamEvaluator
from openjiuwen.rsi.harness_rsi.evaluator import provider_backend
from openjiuwen.rsi.harness_rsi.evaluator.case_backend import build_backend
from openjiuwen.rsi.harness_rsi.evaluator.errors import EvaluationInfrastructureError
from openjiuwen.rsi.harness_rsi.evaluator.provider_backend import (
    HarnessProviderExecutionBackend,
    ensure_prompt_only_plugin,
    render_plugin_prompt,
)
from openjiuwen.rsi.harness_rsi.evaluator.transport import transient_transport_error
from openjiuwen.rsi.harness_rsi.single_harness.iterative import SingleHarnessIterativeOptimizationOrchestrator

_PROVIDER = "rsi-fake-provider"
_PERSONA = "You answer questions about the warehouse inventory."


class _FakeHarness(SerializedTurnHarness):
    """Scripted provider harness; every instance is recorded for assertions."""

    card = HarnessCard(
        name=_PROVIDER,
        implementation_version="0.1.0",
        protocol_version=PROTOCOL_VERSION,
        capabilities=frozenset({HarnessCapability.GRACEFUL_ABORT}),
    )
    created: list["_FakeHarness"] = []

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(event_buffer_capacity=64)
        self.config = dict(config)
        self.contexts: list[HarnessContext] = []
        self.inputs: list[Any] = []
        self.closed = 0
        self.interrupted: list[AbortMode] = []
        self._release = asyncio.Event()
        _FakeHarness.created.append(self)

    async def _open_session(self, context: HarnessContext) -> str | None:
        self.contexts.append(context)
        if self.config.get("mode") == "start_auth":
            from openjiuwen.harness_providers.base import ProviderStartupError

            raise ProviderStartupError("ticket refused", error=TurnError(message="ticket refused",
                                                                        category="auth_required"))
        return "fake-session"

    async def _close_session(self) -> None:
        self.closed += 1
        self._release.set()

    async def _execute_turn(self, turn: PendingTurn) -> tuple[TurnEventKind, TurnResult]:
        timing = TurnTiming()
        self.inputs.append(json_value_to_builtin(turn.content.content))
        mode = self.config.get("mode", "answer")
        await self._emit(
            ItemLifecycleEvent(kind=ItemEventKind.STARTED, item_type="tool",
                               data={"name": "query_data", "arguments": {"sql": "select 1"}}),
            turn=turn, item_id="tool-1",
        )
        await self._emit(
            ItemLifecycleEvent(kind=ItemEventKind.COMPLETED, item_type="tool",
                               data={"tool_name": "query_data", "result": {"rows": 1}}),
            turn=turn, item_id="tool-1",
        )
        answer = str(self.config.get("answer", "Paris"))
        await self._emit(
            OutputEvent(output_id="answer", kind=OutputKind.TEXT, content=answer, operation=OutputOperation.DELTA),
            turn=turn,
        )
        if mode == "hang":
            await self._release.wait()
            return TurnEventKind.ABORTED, interrupted_result(turn, provider_name=_PROVIDER, timing=timing)
        if mode in {"fail_agent", "fail_outage"}:
            category = "sdk_error" if mode == "fail_agent" else "server_unavailable"
            return TurnEventKind.FAILED, TurnResult(
                status=TurnStatus.FAILED, error=TurnError(message="upstream said no", category=category),
            )
        final = None if mode == "stream_only" else answer
        return TurnEventKind.FINISHED, TurnResult(status=TurnStatus.COMPLETED, final_output=final)

    async def _interrupt_turn(self, turn: PendingTurn, mode: AbortMode) -> None:
        _ = turn
        self.interrupted.append(mode)
        self._release.set()


class _FakeProvider:
    @property
    def card(self) -> HarnessCard:
        return _FakeHarness.card

    @staticmethod
    def create(config: dict[str, Any]) -> _FakeHarness:
        return _FakeHarness(config)


@pytest.fixture(autouse=True)
def _fake_provider(monkeypatch: pytest.MonkeyPatch):
    _FakeHarness.created = []
    register_harness_provider(_PROVIDER, _FakeProvider)
    monkeypatch.setattr(provider_backend.Runner, "start", AsyncMock(return_value=True))
    yield
    unregister_harness_provider(_PROVIDER)


def _template(root: Path) -> Path:
    package = root / "expert"
    (package / "persona").mkdir(parents=True)
    (package / "persona" / "persona.md").write_text(_PERSONA, encoding="utf-8")
    (package / "manifest.json").write_text(
        json.dumps({
            "package_type": "agent_template",
            "name": "consumer-expert",
            "description": "Answers with package knowledge.",
            "persona": {"dir": "persona"},
            "runtime": {"provider_name": _PROVIDER},
        }),
        encoding="utf-8",
    )
    return package


def _plugin(root: Path, sections: list[tuple[str, int, str]], *, extra: dict[str, Any] | None = None) -> Path:
    package = root / "plugin"
    files = package / "prompt_sections" / "files"
    files.mkdir(parents=True)
    entries = []
    for name, priority, text in sections:
        (files / f"{name}.md").write_text(text, encoding="utf-8")
        entries.append({"name": name, "priority": priority, "file": f"{name}.md"})
    (package / "prompt_sections" / "sections.yaml").write_text(yaml.safe_dump({"sections": entries}),
                                                                encoding="utf-8")
    manifest = {"schema_version": "1.0", "id": "rsi-candidate", "name": "Candidate"}
    manifest.update(extra or {})
    (package / "harness_config.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return package


def _config(template: Path, **target: Any) -> EvaluatorConfig:
    return EvaluatorConfig(
        backend="harness_provider",
        evaluation_method="exact_match",
        harness_provider=HarnessProviderTargetConfig(
            provider_name=_PROVIDER,
            agent_template_path=str(template),
            provider_config=target.pop("provider_config", {}),
            metadata=target.pop("metadata", {}),
            turn_timeout_sec=target.pop("turn_timeout_sec", 30),
        ),
    )


# ---- configuration --------------------------------------------------------------------------------


def test_target_config_round_trips_and_validates() -> None:
    config = EvaluatorConfig.from_dict({
        "backend": "harness_provider",
        "harness_provider": {
            "provider_name": "answer-service", "agent_template_path": "/tmp/expert",
            "provider_config": {"mode": "x"}, "metadata": {"session_context": {"dataset": "inventory"}},
            "turn_timeout_sec": 60,
        },
    })
    assert config.harness_provider.provider_name == "answer-service"
    assert config.harness_provider.metadata == {"session_context": {"dataset": "inventory"}}
    assert config.harness_provider.turn_timeout_sec == 60
    with pytest.raises(ValueError, match="provider_name and agent_template_path"):
        EvaluatorConfig.from_dict({"backend": "harness_provider"})
    with pytest.raises(ValueError, match="reserved"):
        HarnessProviderTargetConfig(provider_name="p", agent_template_path="t", metadata={"rsi": {}})
    with pytest.raises(ValueError, match="mapping"):
        EvaluatorConfig.from_dict({"harness_provider": {"metadata": ["x"]}})


def test_native_evaluator_fingerprint_is_unchanged() -> None:
    native = evaluator_protocol_config(EvaluatorConfig())
    assert "harness_provider" not in native
    target = evaluator_protocol_config(EvaluatorConfig(
        backend="harness_provider",
        harness_provider=HarnessProviderTargetConfig(provider_name="p", agent_template_path="t"),
    ))
    assert target["harness_provider"]["provider_name"] == "p"


def test_build_backend_selects_the_provider_backend(tmp_path: Path) -> None:
    backend = build_backend(_config(_template(tmp_path)))
    assert isinstance(backend, HarnessProviderExecutionBackend)
    with pytest.raises(ValueError, match="harness_provider"):
        build_backend(EvaluatorConfig(backend="nope"))


def test_orchestrator_opens_only_prompt_actions_for_the_provider_backend(tmp_path: Path) -> None:
    template = _template(tmp_path)
    provider_config = AutoCoordinatingHarnessConfig.from_dict({
        "evaluator": {"backend": "harness_provider",
                      "harness_provider": {"provider_name": _PROVIDER, "agent_template_path": str(template)}},
    })
    orchestrator = SingleHarnessIterativeOptimizationOrchestrator(provider_config)
    assert orchestrator.config.member_optimizer.allowed_action_groups == ["prompt"]
    assert orchestrator.config.member_optimizer.action_group_configs == ["prompt"]
    assert orchestrator.config.member_optimizer.allowed_prompt_surfaces == ["prompt_section"]
    native = SingleHarnessIterativeOptimizationOrchestrator(AutoCoordinatingHarnessConfig.from_dict({}))
    assert native.config.member_optimizer.allowed_action_groups == ["prompt", "skill", "tool", "rail", "config"]
    with pytest.raises(ValueError, match="harness_provider"):
        SingleHarnessIterativeOptimizationOrchestrator(
            AutoCoordinatingHarnessConfig.from_dict({"evaluator": {"backend": "team"}})
        )


# ---- prompt rendering -----------------------------------------------------------------------------


def test_render_plugin_prompt_orders_sections_by_priority(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, [("late", 200, "Cite the table."), ("early", 50, "Query before answering.")])
    assert render_plugin_prompt(plugin) == "Query before answering.\n\nCite the table."
    empty = _plugin(tmp_path / "empty", [])
    assert render_plugin_prompt(empty) == ""


def test_plugins_with_non_prompt_capabilities_are_rejected(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, [], extra={"mcps": [{"type": "stdio", "server_name": "x", "command": "echo"}]})
    with pytest.raises(ValueError, match="mcps"):
        ensure_prompt_only_plugin(plugin)


# ---- execution ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_case_starts_a_fresh_provider_with_the_candidate_prompt(tmp_path: Path) -> None:
    template = _template(tmp_path)
    plugin = _plugin(tmp_path, [("guide", 100, "Always query the data before answering.")])
    seen_env: list[dict[str, str]] = []

    def environment() -> dict[str, str]:
        env = {"PROVIDER_ENDPOINT": "https://provider.example.com", "HOST_TICKET": "ticket-for-case"}
        seen_env.append(env)
        return env

    backend = HarnessProviderExecutionBackend(
        _config(template, provider_config={"base": "x"}, metadata={"session_context": {"dataset": "inventory"}}),
        environment=environment,
    )
    results = []
    for case_id, question in (("q1", "Capital of France?"), ("q2", "Pump count?")):
        results.append(await backend.execute(
            case={"case_id": case_id, "input": question},
            output_dir=str(tmp_path / case_id),
            session_id=f"eval_{case_id}",
            harness_refs={"validation_harness": str(plugin)},
        ))

    assert len(_FakeHarness.created) == 2
    first, second = _FakeHarness.created
    assert first is not second
    assert [first.inputs, second.inputs] == [["Capital of France?"], ["Pump count?"]]
    assert first.closed == 1 and second.closed == 1
    assert first.config == {"base": "x"}
    context = first.contexts[0]
    assert context.system_prompt == _PERSONA + "\n\nAlways query the data before answering."
    assert context.host_session_id == "eval_q1"
    assert context.env["HOST_TICKET"] == "ticket-for-case"
    assert len(seen_env) == 2
    metadata = json_value_to_builtin(context.metadata)
    assert metadata["session_context"] == {"dataset": "inventory"}
    assert metadata["rsi"] == {"case_id": "q1", "evaluation": True}

    result = results[0]
    assert result.execution_status == "passed"
    assert result.response == {"result_type": "answer", "output": "Paris", "termination_reason": "completed"}
    trace = json.loads((tmp_path / "q1" / "tr" / "validation_harness.jsonl").read_text(encoding="utf-8"))
    assert trace["steps"][0] == {
        "kind": "tool",
        "detail": {"tool_name": "query_data", "call_args": {"sql": "select 1"}, "call_result": {"rows": 1}},
    }
    assert trace["steps"][-1]["detail"]["response"]["content"] == "Paris"
    assert result.metadata["execution_evidence"]["tool_call_count"] == 1


@pytest.mark.asyncio
async def test_baseline_without_prompt_sections_reproduces_the_chat_prompt(tmp_path: Path) -> None:
    backend = HarnessProviderExecutionBackend(_config(_template(tmp_path)))
    await backend.execute(
        case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
        harness_refs={"r": str(_plugin(tmp_path, []))},
    )
    assert _FakeHarness.created[0].contexts[0].system_prompt == _PERSONA


@pytest.mark.asyncio
async def test_streamed_answer_is_used_without_a_final_output(tmp_path: Path) -> None:
    backend = HarnessProviderExecutionBackend(
        _config(_template(tmp_path), provider_config={"mode": "stream_only", "answer": "Lyon"}),
    )
    result = await backend.execute(
        case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
        harness_refs={"r": str(_plugin(tmp_path, []))},
    )
    assert result.response["output"] == "Lyon"


@pytest.mark.asyncio
async def test_agent_failure_fails_only_the_case(tmp_path: Path) -> None:
    backend = HarnessProviderExecutionBackend(_config(_template(tmp_path), provider_config={"mode": "fail_agent"}))
    result = await backend.execute(
        case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
        harness_refs={"r": str(_plugin(tmp_path, []))},
    )
    assert result.execution_status == "failed"
    assert result.response["result_type"] == "error"
    assert "upstream said no" in result.error
    assert transient_transport_error(result.error) == ""


@pytest.mark.asyncio
async def test_provider_outage_is_a_retryable_infrastructure_error(tmp_path: Path) -> None:
    backend = HarnessProviderExecutionBackend(_config(_template(tmp_path), provider_config={"mode": "fail_outage"}))
    with pytest.raises(EvaluationInfrastructureError) as raised:
        await backend.execute(
            case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
            harness_refs={"r": str(_plugin(tmp_path, []))},
        )
    assert transient_transport_error(str(raised.value))
    assert _FakeHarness.created[0].closed == 1


@pytest.mark.asyncio
async def test_refused_identity_stops_the_evaluation(tmp_path: Path) -> None:
    backend = HarnessProviderExecutionBackend(_config(_template(tmp_path), provider_config={"mode": "start_auth"}))
    with pytest.raises(EvaluationInfrastructureError, match="auth_required") as raised:
        await backend.execute(
            case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
            harness_refs={"r": str(_plugin(tmp_path, []))},
        )
    assert transient_transport_error(str(raised.value)) == ""


@pytest.mark.asyncio
async def test_slow_turn_is_aborted_and_fails_the_case(tmp_path: Path) -> None:
    backend = HarnessProviderExecutionBackend(
        _config(_template(tmp_path), provider_config={"mode": "hang"}, turn_timeout_sec=1),
    )
    result = await backend.execute(
        case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
        harness_refs={"r": str(_plugin(tmp_path, []))},
    )
    harness = _FakeHarness.created[0]
    assert result.execution_status == "failed"
    assert result.response["termination_reason"] == "turn_time_limit"
    assert harness.interrupted == [AbortMode.GRACEFUL]
    assert harness.closed == 1
    assert transient_transport_error(result.error) == ""


@pytest.mark.asyncio
async def test_unavailable_host_environment_stops_the_evaluation(tmp_path: Path) -> None:
    def environment() -> dict[str, str]:
        raise RuntimeError("no ticket for this user")

    backend = HarnessProviderExecutionBackend(_config(_template(tmp_path)), environment=environment)
    with pytest.raises(EvaluationInfrastructureError, match="no ticket"):
        await backend.execute(
            case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
            harness_refs={"r": str(_plugin(tmp_path, []))},
        )
    assert _FakeHarness.created == []


@pytest.mark.asyncio
async def test_non_prompt_plugin_stops_the_evaluation(tmp_path: Path) -> None:
    plugin = _plugin(tmp_path, [], extra={"mcps": [{"type": "stdio", "server_name": "x", "command": "echo"}]})
    backend = HarnessProviderExecutionBackend(_config(_template(tmp_path)))
    with pytest.raises(EvaluationInfrastructureError, match="prompt sections"):
        await backend.execute(
            case={"case_id": "q1", "input": "hi"}, output_dir=str(tmp_path / "q1"), session_id="s",
            harness_refs={"r": str(plugin)},
        )


@pytest.mark.asyncio
async def test_answers_reach_the_unchanged_judger(tmp_path: Path) -> None:
    template = _template(tmp_path)
    refs = tmp_path / "harness_refs.yaml"
    refs.write_text(yaml.safe_dump({"harness_refs": {"validation_harness": str(_plugin(tmp_path, []))}}),
                    encoding="utf-8")
    config = _config(template)
    evaluator = TeamEvaluator(config, backend=HarnessProviderExecutionBackend(config))
    eval_ref = await evaluator.evaluate_batch(
        cases=[
            {"case_id": "right", "input": "Capital of France?", "reference": {"answer": "Paris"}},
            {"case_id": "wrong", "input": "Capital of Spain?", "reference": {"answer": "Madrid"}},
        ],
        team_skill_ref_path="",
        harness_refs_path=str(refs),
        output_dir=str(tmp_path / "evaluation"),
    )
    payload = yaml.safe_load(Path(eval_ref).read_text(encoding="utf-8"))
    scores = {}
    for case in payload["cases"]:
        result_path = Path(case["result_path"])
        if not result_path.is_absolute():
            result_path = Path(eval_ref).parent / result_path
        scores[case["case_id"]] = json.loads(result_path.read_text(encoding="utf-8"))["score"]
    assert scores == {"right": 1.0, "wrong": 0.0}
    assert len(_FakeHarness.created) == 2
