from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, UserMessage
from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
from openjiuwen.harness.personal_context import agent_support
from openjiuwen.harness.personal_context.status_codes import StatusCode
from tests.unit_tests.harness.personal_context.agent_runtime_helpers import (
    _patch_agent_runtime,
)


@pytest.mark.asyncio
async def test_run_personal_context_agent_unclosed_tool_group_skips_in_place_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[AssistantMessage(content="bad")], [AssistantMessage(content="clean")]],
        events=events,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    messages = [
        UserMessage(content="summarize"),
        AssistantMessage(
            content="",
            tool_calls=[ToolCall(id="call-1", type="function", name="read", arguments="{}")],
        ),
    ]
    stale_proof = {"."}
    errors = iter([["invalid"], []])

    def validate(_text, _path):
        error = next(errors)
        if not error:
            assert not stale_proof
        return error

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=messages,
        validate_result=validate,
        sandbox_reset_hook=stale_proof.clear,
    )

    assert output == "clean"
    assert len(created["agents"]) == 2
    assert [type(message) for message in messages] == [UserMessage, AssistantMessage]


@pytest.mark.asyncio
async def test_cancel_during_clean_redo_restores_files_and_relocations(tmp_path, monkeypatch):
    _patch_agent_runtime(
        monkeypatch, outputs_by_agent=[[AssistantMessage(content="bad"), AssistantMessage(content="bad")]],
        events=[], materialize_context_workspace=True,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    moves = {"a": "b"}
    loop = asyncio.get_running_loop()
    owner = threading.get_ident()
    restore = agent_support._restore_sandbox
    remove = agent_support._remove_tree
    cleaned = []
    scopes = set()

    def check_cleanup(path, **kwargs):
        if path.name.startswith("agent-context-"):
            cleaned.append(threading.get_ident())
        remove(path, **kwargs)

    def cancel_after_restore(path, baseline):
        assert threading.get_ident() != owner
        restore(path, baseline)
        loop.call_soon_threadsafe(task.cancel)

    def invalid(_text, path):
        moves["a"] = "changed"
        scopes.add("draft scope")
        (path / "draft.md").write_text("draft", encoding="utf-8")
        return ["invalid"]

    monkeypatch.setattr(agent_support, "_restore_sandbox", cancel_after_restore)
    monkeypatch.setattr(agent_support, "_remove_tree", check_cleanup)
    task = asyncio.create_task(agent_support.run_personal_context_agent(
        model_client=cast(Any, object()), model_request=cast(Any, object()),
        sandbox_path=sandbox, messages=[UserMessage(content="summarize")],
        validate_result=invalid, relocations=moves, sandbox_reset_hook=scopes.clear,
    ))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned and owner not in cleaned
    assert not (sandbox / "draft.md").exists()
    assert moves == {"a": "b"}
    assert not scopes
    assert not list(tmp_path.glob("agent-baseline-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        PermissionError("denied"),
        BaseError(StatusCode.DEEPAGENT_RUNTIME_ERROR, msg="runtime failed"),
        asyncio.CancelledError(),
    ],
)
async def test_run_personal_context_agent_always_cleans_session_and_rail_on_disk_or_cancelled_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch, outputs_by_agent=[[failure]], events=events, materialize_context_workspace=True,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    (sandbox / "tmp").mkdir()
    caller_tmp = sandbox / "tmp" / "caller.txt"
    caller_tmp.write_text("keep", encoding="utf-8")

    expected = asyncio.CancelledError if isinstance(failure, asyncio.CancelledError) else BaseError
    with pytest.raises(expected) as caught:
        await agent_support.run_personal_context_agent(
            model_client=cast(Any, object()),
            model_request=cast(Any, object()),
            sandbox_path=sandbox,
            messages=[UserMessage(content="summarize")],
            validate_result=lambda _text, _path: [],
        )

    assert "clear_session" in [event[0] for event in events]
    assert all(not path.exists() for path in created["context_workspaces"])
    assert caller_tmp.read_text(encoding="utf-8") == "keep"
    assert "tool_teardown" in [event[0] for event in events]
    assert [event[0] for event in events].count("security_rail_uninit") == 1
    assert [event[0] for event in events].count("resilience_rail_uninit") == 1
    assert len(created["agents"][0].invocations) == 1
    assert created["agents"][0].react_agent.unregistered_callbacks == (
        created["agents"][0].react_agent.registered_callbacks
    )
    if isinstance(failure, PermissionError):
        assert caught.value.details == {"fallback_allowed": False}
    if isinstance(failure, BaseError):
        assert caught.value.status is StatusCode.DEEPAGENT_RUNTIME_ERROR


@pytest.mark.asyncio
async def test_run_personal_context_agent_configures_explicit_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(monkeypatch, outputs_by_agent=[[AssistantMessage(content="ok")]], events=events)
    monkeypatch.setattr(agent_support, "LocalWorkConfig", lambda **kwargs: kwargs)
    monkeypatch.setattr(agent_support, "SysOperationCard", lambda **kwargs: kwargs)
    monkeypatch.setattr(agent_support, "SysOperation", lambda card: ("sysop", card))
    monkeypatch.setattr(agent_support, "OperationMode", type("Mode", (), {"LOCAL": "local"}))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=[UserMessage(content="summarize")],
        validate_result=lambda _text, _path: [],
    )

    factory_kwargs = next(event[1] for event in events if event[0] == "create_agent")
    assert factory_kwargs["rails"] == [
        created["processor_rails"][0],
        created["security_rails"][0],
        created["resilience_rails"][0],
    ]
    assert [tool.card.name for tool in factory_kwargs["tools"]] == [
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "list_files",
        "grep",
        "move_path",
    ]
    system_prompt = factory_kwargs["system_prompt"]
    assert "inputs" in system_prompt
    assert "tmp" in system_prompt
    assert "briefing" in system_prompt
    assert "small runs" in system_prompt
    assert "bounded document previews" in system_prompt
    assert "every bounded source preview" not in system_prompt
    assert "large runs" in system_prompt
    assert "read_file, write_file, edit_file, glob, list_files, grep, and move_path" in system_prompt
    assert "Only description.md and directories may exist directly under context/" in system_prompt
    assert "Inspect a directory with list_files before choosing it" in system_prompt
    assert "Organize knowledge by topic across providers" in system_prompt
    assert "待整理" not in system_prompt
    assert "readable but isolated topic in its own semantic directory" in system_prompt
    assert "content-derived navigation directories" in system_prompt
    assert "fallback_route" not in system_prompt
    assert "16 to 19 ordinary Markdown pages" in system_prompt
    assert "20 or more ordinary Markdown pages" in system_prompt
    assert "manually update affected relative links and description.md navigation" in system_prompt
    assert "personal-context-managed-source" in system_prompt
    assert "at most 20 Unicode characters" in system_prompt
    assert "The final .md extension does not count" in system_prompt
    assert "Keep the complete display title in the Markdown H1" in system_prompt
    assert "no more than 4000 characters" in system_prompt
    assert "Write a concise page in one call when it fits this bound" in system_prompt
    assert "Update each affected description.md once" in system_prompt
    assert "repeatedly create temporary repeatedly" not in system_prompt
    assert "bash" not in system_prompt.casefold()
    assert "powershell" not in system_prompt.casefold()
    assert "delete that temporary file" not in system_prompt
    assert "validate.py" in system_prompt
    assert "one lightweight self-check" in system_prompt
    assert "personal_context_provenance_manifest.json" not in system_prompt
    assert "source-proofs" not in system_prompt
    assert "validate_manifest.ps1" not in system_prompt
    workspace = factory_kwargs["workspace"]
    assert Path(workspace.root_path).parent == agent_support._extended_path(sandbox.resolve() / "tmp")
    assert Path(workspace.root_path).name.startswith("agent-context-")
    assert factory_kwargs["cwd"] == str(sandbox.resolve())
    assert factory_kwargs["project_root"] == str(sandbox.resolve())
    assert factory_kwargs["context_engine_config"].enable_reload is True
    assert factory_kwargs["context_engine_config"].compression_recall_config.enabled is False
    assert workspace.directories == []
    assert factory_kwargs["auto_create_workspace"] is False
    assert factory_kwargs["restrict_to_work_dir"] is True
    assert factory_kwargs["enable_task_loop"] is False
    assert factory_kwargs["add_general_purpose_agent"] is False
    assert factory_kwargs["parallel_tool_calls"] is False
    assert factory_kwargs["enable_read_image_multimodal"] is False
    assert factory_kwargs[agent_support._DEFAULT_RETRY_RAIL_FLAG] is False
    assert factory_kwargs["max_iterations"] == 100
    _, sys_card = factory_kwargs["sys_operation"]
    assert sys_card["mode"] == "local"
    work_config = sys_card["work_config"]
    assert work_config["restrict_to_sandbox"] is True
    assert work_config["sandbox_root"] == [str(sandbox.resolve()), workspace.root_path]
    assert work_config["shell_allowlist"] == []
    assert work_config["dangerous_patterns"] == []


@pytest.mark.asyncio
async def test_agent_capacity_prompt_omits_reversed_near_limit_ranges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    _patch_agent_runtime(monkeypatch, outputs_by_agent=[[AssistantMessage(content="ok")]], events=events)
    monkeypatch.setattr(agent_support, "LocalWorkConfig", lambda **kwargs: kwargs)
    monkeypatch.setattr(agent_support, "SysOperationCard", lambda **kwargs: kwargs)
    monkeypatch.setattr(agent_support, "SysOperation", lambda card: ("sysop", card))
    monkeypatch.setattr(agent_support, "OperationMode", type("Mode", (), {"LOCAL": "local"}))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=[UserMessage(content="summarize")],
        validate_result=lambda _text, _path: [],
        max_pages_per_directory=1,
        max_subdirectories_per_directory=2,
    )

    factory_kwargs = next(event[1] for event in events if event[0] == "create_agent")
    system_prompt = factory_kwargs["system_prompt"]
    assert "1 to 0 ordinary Markdown pages" not in system_prompt
    assert "2 to 1 direct child directories" not in system_prompt
    assert "1 or more ordinary Markdown pages" in system_prompt
    assert "2 or more" in system_prompt


@pytest.mark.asyncio
async def test_register_agent_callbacks_reports_turn_progress(tmp_path: Path) -> None:
    reported: list[int] = []
    registered: dict[AgentCallbackEvent, object] = {}

    class _ReactAgent:
        @staticmethod
        def set_final_request_check(check: object) -> None:
            pass

        @staticmethod
        def register_callback(event: object, callback: object) -> None:
            registered[cast(AgentCallbackEvent, event)] = callback

    agent = SimpleNamespace(react_agent=_ReactAgent())
    _, state = await agent_support._register_agent_callbacks(agent, tmp_path, progress_hook=reported.append)

    assert state["turn_count"] == 0
    iteration_callback = registered[AgentCallbackEvent.AFTER_REACT_ITERATION]
    ctx = SimpleNamespace(context=None, inputs=None, push_steering=lambda message: None)
    await cast(Any, iteration_callback)(cast(Any, ctx))
    await cast(Any, iteration_callback)(cast(Any, ctx))

    assert reported == [1, 2]
    assert state["turn_count"] == 2


@pytest.mark.asyncio
async def test_register_agent_callbacks_without_progress_hook_still_counts_turns(tmp_path: Path) -> None:
    registered: dict[AgentCallbackEvent, object] = {}

    class _ReactAgent:
        @staticmethod
        def set_final_request_check(check: object) -> None:
            pass

        @staticmethod
        def register_callback(event: object, callback: object) -> None:
            registered[cast(AgentCallbackEvent, event)] = callback

    agent = SimpleNamespace(react_agent=_ReactAgent())
    _, state = await agent_support._register_agent_callbacks(agent, tmp_path)

    iteration_callback = registered[AgentCallbackEvent.AFTER_REACT_ITERATION]
    ctx = SimpleNamespace(context=None, inputs=None, push_steering=lambda message: None)
    await cast(Any, iteration_callback)(cast(Any, ctx))

    assert state["turn_count"] == 1


@pytest.mark.asyncio
async def test_collection_review_uses_isolated_read_only_agent_and_repairs_original_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []
    def reply(verdict: str, *, previous: bool = False) -> AssistantMessage:
        items = [{"id": "input:0", "verdict": verdict, "reason": "Read full input and candidate."}]
        if previous:
            items.append({"id": "previous:input:0", "verdict": verdict, "reason": "Rechecked fixed content."})
        return AssistantMessage(content=json.dumps({"checklist": items}))
    created = _patch_agent_runtime(monkeypatch, events=events, outputs_by_agent=[
        [AssistantMessage(content="draft"), AssistantMessage(content="fixed")],
        [reply("missing"), reply("pass", previous=True)],
    ])
    sandbox = tmp_path / "sandbox"
    (sandbox / "context").mkdir(parents=True)
    validation_calls, histories, phases = [], [], []
    outcome = {}
    result = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()), model_request=cast(Any, object()),
        sandbox_path=sandbox, messages=[UserMessage(content="organize")],
        validate_result=lambda text, path: validation_calls.append(text) or [],
        audit_sources=[{"logical_id": "a", "revision_id": "v1"}], audit_outcome=outcome,
        phase_hook=lambda phase, percent: phases.append((phase, percent)), history_sink=histories.append,
    )
    assert result == "fixed" and validation_calls == ["draft", "fixed"]
    writer, reviewer = created["agents"]
    assert len(writer.invocations) == 2 and len(reviewer.invocations) == 2
    assert writer.invocations[0][1] is writer.invocations[1][1]
    assert reviewer.invocations[0][1] is reviewer.invocations[1][1]
    assert writer.invocations[0][1] is not reviewer.invocations[0][1]
    options = [value for key, value in events if key == "create_agent"][1]
    assert [tool.card.name for tool in options["tools"]] == ["inspect_files"]
    assert options["subagents"] == [] and not options["enable_skill_discovery"]
    assert options["skills"] == [] and not options["add_general_purpose_agent"]
    assert outcome["completed"] and not outcome["failed_ids"]
    assert phases == [("reviewing", 60), ("repairing_1", 71), ("reviewing_1", 75)]
    assert len(histories) == 1
    agent_support.validate_personal_context_messages(histories[0])
    assert [event[0] for event in events].count("clear_session") == 2
