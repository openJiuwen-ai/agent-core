# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Remote-skill handling of the ``SkillAuthorizationRail`` gate (``before_tool_call``)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ToolCallInputs
from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.harness.rails.skills import skill_authorization_rail
from openjiuwen.harness.rails.skills.skill_authorization_rail import (
    SkillAuthorizationRail,
    build_remote_skill_detector,
    build_skill_registry_resolver,
)
from openjiuwen.harness.rails.skills.skill_lifecycle_events import (
    SKILL_AUTHORIZATION_GATE_HANDLED_KEY,
)

_FEATURE_ON: dict[str, Any] = {"skill_authorization": {"enabled": True}}


class _RecordingLogger:
    def __init__(self) -> None:
        self.infos: List[str] = []
        self.warnings: List[str] = []

    def info(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.infos.append(message % args if args else message)

    def warning(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.warnings.append(message % args if args else message)

    def __getattr__(self, name: str):
        return lambda *args, **kwargs: None


def _remote_skill(name: str) -> Skill:
    return Skill(
        name=name,
        description="remote skill",
        directory=f"/workspace/skills/{name}",
        remote=True,
    )


def _local_skill(name: str) -> Skill:
    return Skill(name=name, description="local skill", directory=f"/opt/skills/{name}")


def _gate_ctx(skill_name: str, *, relative_file_path: str | None = None) -> AgentCallbackContext:
    arguments: dict[str, Any] = {"skill_name": skill_name}
    if relative_file_path is not None:
        arguments["relative_file_path"] = relative_file_path
    return AgentCallbackContext(
        agent=None,
        inputs=ToolCallInputs(
            tool_name="skill_tool",
            tool_call=SimpleNamespace(id="call-1", arguments=arguments),
        ),
    )


class _GateUnderTest(SkillAuthorizationRail):
    """Records which template hooks and manifest steps the gate actually uses.

    Mirrors how the subagent version overrides the hooks: only the hook methods
    are replaced, the ``before_tool_call`` skeleton itself is the real one.
    """

    def __init__(self, *, deny_rule: str | None = None, **kwargs: Any) -> None:
        super().__init__(config_provider=lambda: _FEATURE_ON, **kwargs)
        self.deny_rule = deny_rule
        self.proceeded: List[str] = []
        self.manifest_resolves: List[str] = []
        self.identity_refreshes: List[str] = []

    async def _evaluate_skill_tool_deny(self, tool_args, *, ctx=None):
        return self.deny_rule

    def _resolve_manifest_for_call(self, skill_name: str):
        self.manifest_resolves.append(skill_name)
        return None

    def _proceed_tool_call(self, ctx, tool_call, tool_name) -> None:
        self.proceeded.append(tool_call.id)

    async def _refresh_skill_identity_for_call(self, skill_name: str) -> None:
        self.identity_refreshes.append(skill_name)


@pytest.fixture
def recording_logger(monkeypatch: pytest.MonkeyPatch) -> _RecordingLogger:
    recording = _RecordingLogger()
    monkeypatch.setattr(skill_authorization_rail, "logger", recording)
    return recording


def _registry() -> List[Skill]:
    return [_remote_skill("sandbox-x"), _local_skill("local-a")]


# ---------- build_remote_skill_detector ----------


def test_detector_matches_remote_skills_by_name():
    detect = build_remote_skill_detector(_registry)

    assert detect("sandbox-x") is True
    assert detect("local-a") is False
    assert detect("unknown") is False
    assert detect("") is False


def test_detector_returns_false_when_registry_read_fails(recording_logger: _RecordingLogger):
    def broken_registry() -> List[Skill]:
        raise RuntimeError("registry unavailable")

    detect = build_remote_skill_detector(broken_registry)

    assert detect("sandbox-x") is False
    assert len(recording_logger.warnings) == 1


def test_detector_reads_the_registry_on_every_call():
    """A later registry change is reflected without rebuilding the detector."""
    skills = [_local_skill("local-a")]
    detect = build_remote_skill_detector(lambda: skills)
    assert detect("sandbox-x") is False

    skills.append(_remote_skill("sandbox-x"))

    assert detect("sandbox-x") is True


# ---------- before_tool_call ----------


@pytest.mark.asyncio
async def test_remote_skill_load_is_released_explicitly_without_manifest(
    recording_logger: _RecordingLogger,
):
    """A remote skill is released as "no declaration" before any manifest work."""
    rail = _GateUnderTest(remote_skill_detector=build_remote_skill_detector(_registry))
    ctx = _gate_ctx("sandbox-x")

    await rail.before_tool_call(ctx)

    # Released through the same hooks as the other no-overlay branches.
    assert rail.proceeded == ["call-1"]
    assert ctx.extra[SKILL_AUTHORIZATION_GATE_HANDLED_KEY] == "call-1"
    # The manifest is never resolved and no enterprise identity refresh runs.
    assert rail.manifest_resolves == []
    assert rail.identity_refreshes == []
    assert any(
        "gate.no_overlay skill=sandbox-x session=None reason=remote_skill_no_overlay" in text
        for text in recording_logger.infos
    )


@pytest.mark.asyncio
async def test_without_detector_the_manifest_flow_is_unchanged(recording_logger: _RecordingLogger):
    """No detector keeps the previous implicit path: manifest resolution, then release."""
    rail = _GateUnderTest()
    ctx = _gate_ctx("sandbox-x")

    await rail.before_tool_call(ctx)

    assert rail.manifest_resolves == ["sandbox-x"]
    assert rail.proceeded == ["call-1"]
    assert ctx.extra[SKILL_AUTHORIZATION_GATE_HANDLED_KEY] == "call-1"
    assert any("reason=manifest_unresolved" in text for text in recording_logger.warnings)
    assert not any("remote_skill_no_overlay" in text for text in recording_logger.infos)


@pytest.mark.asyncio
async def test_local_skill_keeps_manifest_flow_when_detector_is_configured():
    """With a detector configured, a non-remote skill still goes through the manifest flow."""
    rail = _GateUnderTest(remote_skill_detector=build_remote_skill_detector(_registry))

    await rail.before_tool_call(_gate_ctx("local-a"))

    assert rail.manifest_resolves == ["local-a"]
    assert rail.identity_refreshes == ["local-a"]
    assert rail.proceeded == ["call-1"]


@pytest.mark.asyncio
async def test_denied_remote_skill_load_is_rejected_before_the_remote_branch():
    """The original permission verdict comes first: DENY still rejects a remote skill."""
    rail = _GateUnderTest(
        deny_rule="tiered_policy",
        remote_skill_detector=build_remote_skill_detector(_registry),
    )
    ctx = _gate_ctx("sandbox-x")

    await rail.before_tool_call(ctx)

    assert rail.proceeded == []
    assert rail.manifest_resolves == []
    assert "[PERMISSION_DENIED]" in str(ctx.inputs.tool_result)
    assert ctx.extra[SKILL_AUTHORIZATION_GATE_HANDLED_KEY] == "call-1"


@pytest.mark.asyncio
async def test_failing_detector_falls_back_to_manifest_flow(recording_logger: _RecordingLogger):
    """A detector that raises is treated as "not remote" and logged."""
    def broken_detector(skill_name: str) -> bool:
        raise RuntimeError("detector unavailable")

    rail = _GateUnderTest(remote_skill_detector=broken_detector)

    await rail.before_tool_call(_gate_ctx("sandbox-x"))

    assert rail.manifest_resolves == ["sandbox-x"]
    assert rail.proceeded == ["call-1"]
    assert any("remote skill detect failed" in text for text in recording_logger.warnings)


@pytest.mark.asyncio
async def test_nested_skill_load_is_not_gated_as_root_load():
    """Only the root SKILL.md load is gated; a nested load is left alone, as before."""
    rail = _GateUnderTest(remote_skill_detector=build_remote_skill_detector(_registry))
    ctx = _gate_ctx("sandbox-x", relative_file_path="designer/SKILL.md")

    await rail.before_tool_call(ctx)

    assert rail.proceeded == []
    assert rail.manifest_resolves == []
    assert SKILL_AUTHORIZATION_GATE_HANDLED_KEY not in ctx.extra


@pytest.mark.asyncio
async def test_feature_disabled_skips_the_gate_for_remote_skills():
    """With the feature off the gate does nothing, detector or not."""
    rail = SkillAuthorizationRail(
        config_provider=lambda: {"skill_authorization": {"enabled": False}},
        remote_skill_detector=build_remote_skill_detector(_registry),
    )
    ctx = _gate_ctx("sandbox-x")

    await rail.before_tool_call(ctx)

    assert SKILL_AUTHORIZATION_GATE_HANDLED_KEY not in ctx.extra
    assert ctx.inputs.tool_result is None


# ---------- registry resolver: remote skills are never resolved on the host ----------


def test_registry_resolver_does_not_resolve_remote_skills_on_the_host(tmp_path):
    """Remote entries resolve to None and never fall back to a same-named host directory."""
    from pathlib import Path

    from openjiuwen.harness.rails.skills.skill_authorization_rail import (
        build_skill_registry_resolver,
    )

    # A host directory that happens to share the sandbox skill's name must not be picked up.
    host_copy = tmp_path / "sandbox-x"
    host_copy.mkdir()
    (host_copy / "SKILL.md").write_text("---\nname: sandbox-x\n---\n", encoding="utf-8")

    resolve = build_skill_registry_resolver(_registry, skill_dirs_provider=lambda: [tmp_path])

    assert resolve("sandbox-x") is None
    location = resolve("local-a")
    assert location is not None
    assert Path(location[0]) == Path("/opt/skills/local-a")


def test_gate_without_detector_never_reads_remote_skill_files_on_the_host():
    """Without a detector the gate still treats a remote skill as unresolvable on the host."""
    rail = SkillAuthorizationRail(
        config_provider=lambda: _FEATURE_ON,
        skill_resolver=build_skill_registry_resolver(_registry),
    )

    assert rail._is_remote_skill("sandbox-x") is False  # no detector configured
    assert rail._resolve_manifest_for_call("sandbox-x") is None
    assert rail._read_skill_md_bytes("sandbox-x") is None


# ---------- after_tool_call ----------


class _AfterHookGate(_GateUnderTest):
    """Records scope retirement reasons; scope resolution is stubbed to a fixed value."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.retired: List[str] = []

    def _resolve_scope(self, ctx) -> tuple[str, str]:
        return "session-1", "main"

    def _retire_scope_after_ungranted_load(self, session_id, agent_scope_id, *, reason) -> None:
        self.retired.append(reason)


def _body_loaded_event(skill_name: str) -> SimpleNamespace:
    return SimpleNamespace(
        tool_name="skill_tool",
        relative_file_path="SKILL.md",
        is_skill_body=True,
        skill_name=skill_name,
        tool_call_id="call-1",
    )


@pytest.mark.asyncio
async def test_remote_body_load_retires_previous_grant_without_manifest_check(
    monkeypatch: pytest.MonkeyPatch,
    recording_logger: _RecordingLogger,
):
    """After a remote body load only the previous skill's grants are retired.

    The manifest cannot be resolved on the host for a remote skill, so the
    after-hook must not run the manifest re-check and report it as a mismatch.
    """
    event = _body_loaded_event("sandbox-x")
    monkeypatch.setattr(skill_authorization_rail, "extract_skill_lifecycle_event", lambda ctx: event)
    rail = _AfterHookGate(remote_skill_detector=build_remote_skill_detector(_registry))

    await rail.after_tool_call(_gate_ctx("sandbox-x"))

    assert rail.manifest_resolves == []
    assert rail.retired == ["remote_skill_no_overlay"]


@pytest.mark.asyncio
async def test_without_detector_after_hook_keeps_manifest_recheck(
    monkeypatch: pytest.MonkeyPatch,
    recording_logger: _RecordingLogger,
):
    """Without a detector the after-hook keeps the previous manifest re-check path."""
    event = _body_loaded_event("local-a")
    monkeypatch.setattr(skill_authorization_rail, "extract_skill_lifecycle_event", lambda ctx: event)
    rail = _AfterHookGate()

    await rail.after_tool_call(_gate_ctx("local-a"))

    assert rail.manifest_resolves == ["local-a"]
    assert rail.retired == ["skill_load_manifest_mismatch"]
