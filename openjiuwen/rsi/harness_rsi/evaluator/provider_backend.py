# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Answer evaluation cases with a third-party harness provider.

The ``harness_provider`` backend lets RSI optimize an agent that does not run
in-process: each case starts a fresh harness by provider name, sends the case
input as one turn, and hands the final answer to the unchanged judger.

Only prompt sections of the candidate Plugin reach a third-party provider.
They are rendered after the agent template's persona prompt, in the place a
host puts ``extra_system_prompt`` in a chat, so an empty baseline Plugin
reproduces the chat system prompt exactly and an adopted Plugin is a pure
addition to it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.runner import Runner
from openjiuwen.harness.resources.extension_loader import find_plugin_manifest, load_plugin_package
from openjiuwen.harness.resources.extension_resolver import render_prompt_content
from openjiuwen.harness.schema.extension_spec import AgentTemplateSpec, PluginSpec
from openjiuwen.harness_protocol import (
    AbortMode,
    HarnessEvent,
    HarnessInput,
    HarnessProtocol,
    ItemEventKind,
    ItemLifecycleEvent,
    OutputChannel,
    OutputEvent,
    OutputOperation,
    TurnLifecycleEvent,
    TurnResult,
    TurnStatus,
    json_value_to_builtin,
)
from openjiuwen.harness_providers.factory import build_harness_context, create_harness, load_manifest
from openjiuwen.rsi.harness_rsi.config import EvaluatorConfig
from openjiuwen.rsi.harness_rsi.data_loader.case_files import task_input
from openjiuwen.rsi.harness_rsi.evaluator.case_backend import (
    CaseExecutionResult,
    _resolve_single_harness_ref,
    _stage_case_assets,
)
from openjiuwen.rsi.harness_rsi.evaluator.errors import EvaluationInfrastructureError
from openjiuwen.rsi.harness_rsi.evaluator.trajectory_paths import ROLE_TRAJECTORY_DIR_NAME, _safe_role_file_stem

ContextEnvironment = Callable[[], Mapping[str, str]]
"""Returns the ``HarnessContext.env`` of one case; called once per case."""

_UNSUPPORTED_PLUGIN_SECTIONS = ("tools", "mcps", "rails", "skills")
# Failure categories shared by providers (harness_providers/AGENTS.md) whose
# retry is worth it; the words match evaluator.transport markers.
_TRANSIENT_CATEGORY_TEXT = {
    "rate_limited": "rate limit",
    "server_unavailable": "service unavailable",
    "network_timeout": "timed out",
}
# Failures that say nothing about the answer: they stop the evaluation instead
# of scoring the case 0 (transient ones are retried first).
_INFRASTRUCTURE_CATEGORIES = frozenset(
    {*_TRANSIENT_CATEGORY_TEXT, "auth_required", "quota_exceeded", "process_start_failed"}
)
_MAX_TRACE_TEXT_CHARS = 4000
_MAX_TRACE_TOOL_STEPS = 200


def ensure_prompt_only_plugin(plugin_path: str | Path) -> PluginSpec:
    """Load a Plugin package and reject capabilities a third-party provider cannot apply.

    Raises:
        ValueError: When the package carries tools, MCP servers, rails or skills.
    """
    spec = load_plugin_package(find_plugin_manifest(plugin_path))
    unsupported = [name for name in _UNSUPPORTED_PLUGIN_SECTIONS if getattr(spec, name)]
    if unsupported:
        raise ValueError(
            f"Plugin {spec.id!r} declares {', '.join(unsupported)}; "
            "a harness provider only receives prompt sections"
        )
    return spec


def render_plugin_prompt(plugin: PluginSpec | str | Path, *, language: str = "cn") -> str:
    """Render a prompt-only Plugin's sections, by priority, into the text a provider receives.

    This is the exact text the ``harness_provider`` backend appends after the
    agent template's persona prompt; an empty Plugin renders to ``""``.
    """
    spec = plugin if isinstance(plugin, PluginSpec) else ensure_prompt_only_plugin(plugin)
    ordered = sorted(spec.prompt_sections, key=lambda section: section.priority)
    rendered = [
        render_prompt_content(section.content, language=language, params=dict(section.render_params))
        for section in ordered
    ]
    return "\n\n".join(text for text in rendered if text)


@dataclass(slots=True)
class HarnessProviderExecutionBackend:
    """Run each evaluation case as one turn of a freshly started provider harness.

    Args:
        config: Evaluator configuration; ``config.harness_provider`` names the
            provider and the agent template.
        environment: Host hook returning ``HarnessContext.env`` for one case.
            It runs at execution time so credentials never enter task files.
            A failure aborts the evaluation instead of running unauthenticated.
    """

    config: EvaluatorConfig
    environment: ContextEnvironment | None = field(default=None)

    async def execute(
        self,
        *,
        case: dict[str, Any],
        output_dir: str,
        session_id: str,
        team_skill_ref_path: str | Path | None = None,
        harness_refs: dict[str, str] | None = None,
    ) -> CaseExecutionResult:
        """Answer one case on the provider and leave scoring to CaseRunner."""
        _ = team_skill_ref_path
        target = self.config.harness_provider
        case_id = str(case.get("case_id", ""))
        case_root = Path(output_dir).expanduser().resolve()
        workspace_dir = case_root / "workspace"
        question = task_input(case)
        role_name, template, instructions = self._prepare(harness_refs or {})
        case_root.mkdir(parents=True, exist_ok=True)
        workspace_dir.mkdir(parents=True, exist_ok=True)
        _stage_case_assets(case, workspace_dir)
        runtime_config = {
            "provider_name": target.provider_name,
            "agent_template": template.agent_card.name,
            "turn_timeout_sec": target.turn_timeout_sec,
            "language": target.language,
        }
        _write_json(case_root / "runtime_config.json", runtime_config)
        harness, context = self._build(case_id, session_id, template, instructions, workspace_dir)

        logger.info("[HarnessProviderExecutionBackend] begin to execute case: %s", case_id)
        collector = _TurnCollector()
        status = "passed"
        error = ""
        category: str | None = None
        termination_reason = "completed"
        await Runner.start()
        try:
            await harness.start(context)
            await _run_turn(harness, question, collector, timeout_sec=target.turn_timeout_sec)
            error, category = _turn_failure(collector.result)
        except _TurnLimitExceeded as exc:
            error = str(exc)
            termination_reason = "turn_time_limit"
        except Exception as exc:  # noqa: BLE001 - classified below; an agent failure fails only this case
            error, category = _exception_failure(exc)
        finally:
            await _stop_quietly(harness)
        if category in _INFRASTRUCTURE_CATEGORIES:
            # Not the agent's answer: a down, throttled or unauthorized provider would score
            # baseline and candidate on noise. Transient ones are retried by TeamEvaluator.
            raise EvaluationInfrastructureError(_with_category(error, category))
        if error:
            error = _with_category(error, category)
            status = "failed"
            termination_reason = "exception" if termination_reason == "completed" else termination_reason
        logger.info("[HarnessProviderExecutionBackend] end to execute case: %s", case_id)

        answer = collector.answer_text()
        response: dict[str, Any] = {
            "result_type": "error" if error else "answer",
            "output": answer,
            "termination_reason": termination_reason,
        }
        termination = {"termination_reason": termination_reason, "result_type": response["result_type"]}
        _write_json(case_root / "termination.json", termination)
        trace_path = _write_role_trace(
            case_root / ROLE_TRAJECTORY_DIR_NAME,
            role_name,
            session_id=session_id,
            task=question,
            collector=collector,
        )
        return CaseExecutionResult(
            response=response,
            execution_status=status,
            error=error,
            judge_result=None,
            workspace_dir=str(workspace_dir),
            metadata={
                "member_id": role_name,
                "member_role": role_name,
                "runtime_config": runtime_config,
                "execution_termination": termination,
                "provider_usage": collector.usage(),
                "execution_evidence": {
                    "status": "incomplete",
                    "reasons": ["external_provider_trajectory"],
                    "role_trace_path": str(trace_path),
                    "llm_call_count": None,
                    "tool_call_count": len(collector.tool_order),
                    "timing_complete": False,
                },
            },
        )

    async def cleanup(self, team_name: str, session_id: str) -> None:
        """No-op; each case stops its own harness."""

    def _prepare(self, harness_refs: dict[str, str]) -> tuple[str, AgentTemplateSpec, str]:
        target = self.config.harness_provider
        try:
            role_name, plugin_path = _resolve_single_harness_ref(harness_refs)
            instructions = render_plugin_prompt(plugin_path, language=target.language)
            template = load_manifest(target.agent_template_path)
        except (OSError, ValueError) as exc:
            raise EvaluationInfrastructureError(f"harness_provider backend cannot prepare the case: {exc}") from exc
        return role_name, template, instructions

    def _build(
        self,
        case_id: str,
        session_id: str,
        template: AgentTemplateSpec,
        instructions: str,
        workspace_dir: Path,
    ) -> tuple[HarnessProtocol, Any]:
        target = self.config.harness_provider
        try:
            env = dict(self.environment()) if self.environment is not None else {}
        except Exception as exc:
            raise EvaluationInfrastructureError(f"harness_provider host environment is unavailable: {exc}") from exc
        name = template.agent_card.name
        try:
            harness = create_harness(
                template,
                provider=target.provider_name,
                config=target.provider_config,
                language=target.language,
            )
            context = build_harness_context(
                template,
                provider=target.provider_name,
                host_session_id=session_id,
                agent_id=f"rsi:{target.provider_name}:{name}",
                agent_name=name,
                language=target.language,
                cwd=str(workspace_dir),
                env=env,
                extra_system_prompt=instructions or None,
                metadata={**target.metadata, "rsi": {"case_id": case_id, "evaluation": True}},
            )
        except (TypeError, ValueError) as exc:
            raise EvaluationInfrastructureError(f"harness provider {target.provider_name!r} cannot start: {exc}") from exc
        return harness, context


class _TurnLimitExceeded(Exception):
    """The provider did not finish the turn within ``turn_timeout_sec``."""


class _TurnCollector:
    """Accumulate one turn's answer text, tool calls and terminal result."""

    def __init__(self) -> None:
        self._outputs: dict[str, str] = {}
        self._output_order: list[str] = []
        self.tools: dict[str, dict[str, Any]] = {}
        self.tool_order: list[str] = []
        self.result: TurnResult | None = None

    def observe(self, envelope: HarnessEvent) -> None:
        payload = envelope.event
        if isinstance(payload, OutputEvent):
            self._observe_output(payload)
        elif isinstance(payload, ItemLifecycleEvent) and payload.item_type == "tool":
            self._observe_tool(envelope.item_id, payload)
        elif isinstance(payload, TurnLifecycleEvent) and payload.result is not None:
            self.result = payload.result

    def answer_text(self) -> str:
        """The final answer, else the streamed answer blocks in order."""
        result = self.result
        if result is not None:
            final = json_value_to_builtin(result.final_output)
            if isinstance(final, str) and final.strip():
                return final
        return "\n\n".join(self._outputs[key] for key in self._output_order if self._outputs[key])

    def usage(self) -> dict[str, Any] | None:
        usage = self.result.usage if self.result is not None else None
        if usage is None:
            return None
        return {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "total_tokens": usage.total_tokens,
        }

    def _observe_output(self, output: OutputEvent) -> None:
        if output.channel is not OutputChannel.ANSWER:
            return
        value = json_value_to_builtin(output.content)
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if output.output_id not in self._outputs:
            self._outputs[output.output_id] = ""
            self._output_order.append(output.output_id)
        if output.operation is OutputOperation.DELTA:
            self._outputs[output.output_id] += text
        else:
            self._outputs[output.output_id] = text

    def _observe_tool(self, item_id: str | None, item: ItemLifecycleEvent) -> None:
        data = json_value_to_builtin(item.data)
        if not isinstance(data, dict):
            return
        key = item_id or f"tool-{len(self.tool_order) + 1}"
        if key not in self.tools:
            if len(self.tool_order) >= _MAX_TRACE_TOOL_STEPS:
                return
            self.tools[key] = {"tool_name": "unknown"}
            self.tool_order.append(key)
        detail = self.tools[key]
        name = data.get("name") or data.get("tool_name")
        if name:
            detail["tool_name"] = str(name)
        if item.kind is ItemEventKind.STARTED and "arguments" in data:
            detail["call_args"] = _bounded(data.get("arguments"))
        if item.kind is ItemEventKind.COMPLETED:
            rendered = data.get("rendered_result")
            detail["call_result"] = _bounded(rendered if isinstance(rendered, str) else data.get("result"))


async def _run_turn(
    harness: HarnessProtocol,
    value: Any,
    collector: _TurnCollector,
    *,
    timeout_sec: int,
) -> None:
    receipt = await harness.send(HarnessInput(content=value))
    cursor = harness.turn_events(receipt.turn_id)

    async def consume() -> None:
        async for envelope in cursor:
            collector.observe(envelope)

    try:
        await asyncio.wait_for(consume(), timeout=timeout_sec)
    except asyncio.TimeoutError as exc:
        await _abort_quietly(harness)
        raise _TurnLimitExceeded(f"provider turn exceeded the {timeout_sec} s limit") from exc
    finally:
        await cursor.aclose()


def _turn_failure(result: TurnResult | None) -> tuple[str, str | None]:
    """Return the failure message and provider category of a finished turn ("" when it completed)."""
    if result is None:
        return "provider turn ended without a result", None
    if result.status is TurnStatus.COMPLETED:
        return "", None
    if result.status is TurnStatus.INTERRUPTED:
        return "provider turn was interrupted", None
    error = result.error
    if error is None:
        return "provider turn failed", None
    return error.message, error.category


def _exception_failure(exc: BaseException) -> tuple[str, str | None]:
    """Startup failures carry a ``TurnError`` (``ProviderStartupError.error``)."""
    error = getattr(exc, "error", None)
    return str(exc) or type(exc).__name__, getattr(error, "category", None)


def _with_category(message: str, category: str | None) -> str:
    """Prefix the provider failure category; transient ones carry a retryable marker."""
    if not category:
        return message
    hint = _TRANSIENT_CATEGORY_TEXT.get(category)
    return f"[{category}] {hint}: {message}" if hint else f"[{category}] {message}"


async def _abort_quietly(harness: HarnessProtocol) -> None:
    for mode in (AbortMode.GRACEFUL, AbortMode.FORCE):
        try:
            await harness.abort(mode=mode)
            return
        except Exception:  # noqa: BLE001 - stop() still ends the cycle
            continue


async def _stop_quietly(harness: HarnessProtocol) -> None:
    try:
        await harness.stop()
    except Exception:  # noqa: BLE001 - the case outcome is already decided
        logger.warning("[HarnessProviderExecutionBackend] harness stop failed", exc_info=True)


def _bounded(value: Any) -> Any:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= _MAX_TRACE_TEXT_CHARS:
        return value
    return text[:_MAX_TRACE_TEXT_CHARS] + f"... [truncated {len(text) - _MAX_TRACE_TEXT_CHARS} chars]"


def _write_role_trace(
    trace_dir: Path,
    role_name: str,
    *,
    session_id: str,
    task: Any,
    collector: _TurnCollector,
) -> Path:
    """Write the observed tool calls in the native compact role-trace shape."""
    steps: list[dict[str, Any]] = [
        {"kind": "tool", "detail": dict(collector.tools[key])} for key in collector.tool_order
    ]
    task_text = task if isinstance(task, str) else json.dumps(task, ensure_ascii=False)
    steps.append(
        {
            "kind": "llm",
            "detail": {
                "model": "",
                "messages": [{"role": "user", "content": _bounded(task_text)}],
                "response": {"role": "assistant", "content": _bounded(collector.answer_text())},
                "tools": [],
            },
        }
    )
    path = trace_dir / f"{_safe_role_file_stem(role_name)}.jsonl"
    trace_dir.mkdir(parents=True, exist_ok=True)
    payload = {"execution_id": session_id, "session_id": session_id, "steps": steps}
    path.write_text(json.dumps(payload, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return path


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


__all__ = [
    "ContextEnvironment",
    "HarnessProviderExecutionBackend",
    "ensure_prompt_only_plugin",
    "render_plugin_prompt",
]
