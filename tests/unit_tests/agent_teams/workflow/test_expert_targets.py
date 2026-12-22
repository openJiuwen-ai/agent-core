# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Host catalog expert resolution and provenance across workflow boundaries."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openjiuwen.agent_teams.experts.catalog import PackageLocation
from openjiuwen.agent_teams.rails.team_context import TeamHandleKey
from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
from openjiuwen.agent_teams.schema.team import ExternalCliAgentSpec
from openjiuwen.agent_teams.schema.events import WorkflowProgressTeamEvent
from openjiuwen.agent_teams.workflow.backends.expert_specs import workflow_expert_loader
from openjiuwen.agent_teams.workflow.backends.team_worker_backend import TeamWorkerBackend
from openjiuwen.agent_teams.workflow.engine.errors import BackendError
from openjiuwen.agent_teams.workflow.tool_swarmflow import expert_progress_fields
from openjiuwen.agent_teams.tools.locales import make_translator


def package(root, name, provider=None):
    (root / "persona").mkdir(parents=True, exist_ok=True)
    (root / "persona" / "identity.md").write_text("Role: " + name, encoding="utf-8")
    payload = dict(package_type="agent_template", name=name, description="Reviewer",
                   category="Test", version="1.0.0", persona={"dir": "persona"})
    if provider:
        payload["runtime"] = {"provider_name": provider}
    (root / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")


def group(root, name, provider=None):
    package(root / "agents" / "leader", "leader")
    (root / "agents" / "leader" / "AGENT.md").write_text("Manage team", encoding="utf-8")
    package(root / "agents" / "reviewer", "reviewer", provider)
    (root / "manifest.json").write_text(json.dumps({
        "package_type": "agent_group", "name": name, "description": "Team",
        "instruction": "Review", "agents": ["leader", "reviewer"],
    }), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [None, "coding"])
@pytest.mark.parametrize("provider,cli", [(None, None), ("codex", "codex"), ("claudecode", "claude")])
async def test_expert_resolution_sources_and_harnesses(tmp_path, monkeypatch, bound, provider, cli):
    standalone = tmp_path / "standalone" / "reviewer"
    coding = tmp_path / "groups" / "coding"
    other = tmp_path / "groups" / "other"
    package(standalone, "reviewer", provider)
    group(coding, "coding", provider)
    group(other, "other", provider)
    groups = {"coding": coding, "other": other}
    catalog = SimpleNamespace(
        locate_expert=AsyncMock(return_value=PackageLocation("reviewer", standalone, "local")),
        locate_group=AsyncMock(side_effect=lambda name: PackageLocation(name, groups[name], "local")),
    )
    ctx = SimpleNamespace(extras={
        TeamHandleKey.EXPERT_CATALOG: catalog,
        TeamHandleKey.SWARMFLOW_GROUP: bound,
    })
    spec = DeepAgentSpec()
    backend = TeamWorkerBackend(
        model=None,
        worker_base_spec=spec,
        agent_group_name=bound,
        expert_loader=workflow_expert_loader(ctx, spec),
        external_cli_agents=[ExternalCliAgentSpec(cli_agent=cli)] if cli else [],
    )
    monkeypatch.setattr(
        "openjiuwen.agent_teams.external.cli_agent.backends.missing_sdk_requirement",
        lambda _: None,
    )

    bare = await backend.prepare_call({"agent_template": "reviewer"})
    independent = await backend.prepare_call({"agent_template": "*/reviewer"})
    named_group = await backend.prepare_call({"agent_template": "other/reviewer"})
    assert bare.identity["ref"]["group"] == bound
    assert independent.identity["ref"]["group"] is None
    assert named_group.identity["ref"]["group"] == "other"
    assert bare.expert is independent.expert if bound is None else bare.expert is not independent.expert
    assert bare.identity["cli"] == independent.identity["cli"] == named_group.identity["cli"] == cli
    assert bare.identity["origin"] == ("agent_group" if bound else "standalone")
    assert independent.identity["origin"] == "standalone"
    assert named_group.identity["origin"] == "agent_group"
    assert "Role: reviewer" in named_group.expert.persona
    assert catalog.locate_expert.await_count == 1
    assert catalog.locate_group.await_count == (2 if bound else 1)

    for invalid in ["coding/leader", "leader", "@reviewer", "../reviewer", "a/b/c", "/a", "a/", "*", "*/", "*/../x", ""]:
        with pytest.raises(BackendError):
            await backend.prepare_call({"agent_template": invalid})


@pytest.mark.asyncio
async def test_bound_bare_name_never_falls_back_to_same_named_standalone(tmp_path):
    standalone = tmp_path / "reviewer"
    package(standalone, "reviewer")
    catalog = SimpleNamespace(
        locate_expert=AsyncMock(return_value=PackageLocation("reviewer", standalone, "local")),
        locate_group=AsyncMock(side_effect=ValueError("agent_group package not installed: coding")),
    )
    context = SimpleNamespace(extras={
        TeamHandleKey.EXPERT_CATALOG: catalog,
        TeamHandleKey.SWARMFLOW_GROUP: "coding",
    })
    spec = DeepAgentSpec()
    backend = TeamWorkerBackend(
        model=None, worker_base_spec=spec, agent_group_name="coding",
        expert_loader=workflow_expert_loader(context, spec),
    )
    with pytest.raises(BackendError, match="not installed"):
        await backend.prepare_call({"agent_template": "reviewer"})
    catalog.locate_expert.assert_not_awaited()


@pytest.mark.asyncio
async def test_expert_cache_replay_checks_current_template_revision(tmp_path):
    standalone = tmp_path / "reviewer"
    package(standalone, "reviewer")
    catalog = SimpleNamespace(
        locate_expert=AsyncMock(return_value=PackageLocation("reviewer", standalone, "local")),
        locate_group=AsyncMock(),
    )
    context = SimpleNamespace(extras={TeamHandleKey.EXPERT_CATALOG: catalog})
    spec = DeepAgentSpec()

    def make_backend():
        return TeamWorkerBackend(model=None, worker_base_spec=spec,
                                 expert_loader=workflow_expert_loader(context, spec))

    first = await make_backend().prepare_call({"agent_template": "reviewer"})
    record = {"worker_identity": first.identity}
    resumed = make_backend()
    assert (await resumed.replay_call({"agent_template": "reviewer"}, record)).identity == first.identity

    manifest_path = standalone / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "2.0.0"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(BackendError, match="template.*changed"):
        await make_backend().replay_call({"agent_template": "reviewer"}, record)


@pytest.mark.asyncio
async def test_group_visibility_error_is_not_reported_as_missing():
    catalog = SimpleNamespace(
        locate_expert=AsyncMock(),
        locate_group=AsyncMock(side_effect=ValueError("package not allowed: agent_group private")),
    )
    context = SimpleNamespace(extras={
        TeamHandleKey.EXPERT_CATALOG: catalog,
        TeamHandleKey.SWARMFLOW_GROUP: None,
    })
    spec = DeepAgentSpec()
    backend = TeamWorkerBackend(
        model=None, worker_base_spec=spec, expert_loader=workflow_expert_loader(context, spec),
    )
    with pytest.raises(BackendError, match="not visible or authorized"):
        await backend.prepare_call({"agent_template": "private/reviewer"})


def test_swarmflow_instructions_describe_only_expert_resolution():
    for language in ("en", "cn"):
        body = make_translator(language)("swarmflow")
        assert "view_experts" in body and "view_expert_groups" in body
        assert "*/reviewer" in body
        assert "view_ai_colleagues" not in body and "colleague_id" not in body


def test_progress_event_preserves_canonical_expert_provenance():
    progress = SimpleNamespace(
        expert_name="reviewer",
        expert_group="security",
        expert_origin="agent_group",
        expert_source="local",
    )
    event = WorkflowProgressTeamEvent(
        team_name="team",
        kind="agent_started",
        **expert_progress_fields(progress),
    )
    assert {key: event.model_dump()[key] for key in (
        "expert_name", "expert_group", "expert_origin", "expert_source"
    )} == {
        "expert_name": "reviewer",
        "expert_group": "security",
        "expert_origin": "agent_group",
        "expert_source": "local",
    }


@pytest.mark.asyncio
async def test_failed_expert_load_can_be_retried_and_success_is_shared(tmp_path):
    root = tmp_path / "reviewer"
    package(root, "reviewer")
    catalog = SimpleNamespace(locate_expert=AsyncMock(side_effect=[
        ValueError("expert package not installed"), PackageLocation("reviewer", root, "local"),
    ]))
    base = DeepAgentSpec()
    context = SimpleNamespace(extras={TeamHandleKey.EXPERT_CATALOG: catalog})
    backend = TeamWorkerBackend(model=None, worker_base_spec=base,
                                expert_loader=workflow_expert_loader(context, base))
    with pytest.raises(BackendError):
        await backend.prepare_call({"agent_template": "reviewer"})
    plans = await asyncio.gather(*[
        backend.prepare_call({"agent_template": "reviewer"}) for _ in range(8)
    ])
    assert catalog.locate_expert.await_count == 2
    assert all(plan.expert is plans[0].expert for plan in plans)


@pytest.mark.asyncio
async def test_preloaded_group_member_and_explicit_reference_share_identity():
    from openjiuwen.agent_teams.workflow.backends.expert_specs import SwarmflowExpertEntry

    base = DeepAgentSpec()
    expert = SwarmflowExpertEntry(
        member_name="reviewer", display_name="Reviewer", persona="Review changes",
        spec=base, external_cli=None, group="coding",
    )
    backend = TeamWorkerBackend(model=None, worker_base_spec=base,
                                agent_group_name="coding", expert_specs={"reviewer": expert})
    bare = await backend.prepare_call({"agent_template": "reviewer"})
    qualified = await backend.prepare_call({"agent_template": "coding/reviewer"})
    assert bare.identity == qualified.identity
    assert bare.expert is qualified.expert is expert
    assert bare.identity["origin"] == "agent_group"
    with pytest.raises(BackendError):
        await backend.prepare_call({"agent_template": "*/reviewer"})


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,cli", [(None, None), ("codex", "codex"), ("claudecode", "claude")])
@pytest.mark.parametrize("target", ["reviewer", "coding/reviewer"])
async def test_workflow_catalog_target_executes_and_replays_without_starting_worker(
    tmp_path, monkeypatch, provider, cli, target,
):
    from openjiuwen.agent_teams.workflow.backends.external_turns import ExternalTurnOutcome
    from openjiuwen.agent_teams.workflow.engine import run_workflow

    root = tmp_path / ("coding" if "/" in target else "reviewer")
    if "/" in target:
        group(root, "coding", provider)
    else:
        package(root, "reviewer", provider)
    catalog = SimpleNamespace(
        locate_expert=AsyncMock(return_value=PackageLocation("reviewer", root, "local")),
        locate_group=AsyncMock(return_value=PackageLocation("coding", root, "local")),
    )
    context = SimpleNamespace(extras={TeamHandleKey.EXPERT_CATALOG: catalog})
    base = DeepAgentSpec()
    monkeypatch.setattr(
        "openjiuwen.agent_teams.external.cli_agent.backends.missing_sdk_requirement", lambda _: None,
    )
    calls = []

    async def native(prompt, tools, **kwargs):
        calls.append(kwargs)
        assert kwargs["expert"].persona.startswith("Role: reviewer")
        return "reviewed"

    async def external(prompt, **kwargs):
        calls.append(kwargs)
        assert kwargs["agent_type"] == cli
        assert kwargs["system_prompt"].startswith("Role: reviewer")
        return ExternalTurnOutcome(text="reviewed")

    def make_backend():
        backend = TeamWorkerBackend(
            model=None, worker_base_spec=base, run_id="expert-replay",
            expert_loader=workflow_expert_loader(context, base),
            external_cli_agents=[ExternalCliAgentSpec(cli_agent=cli)] if cli else [],
        )
        monkeypatch.setattr(backend._worktrees, "ensure", AsyncMock())
        monkeypatch.setattr(backend._worktrees, "finalize", AsyncMock())
        monkeypatch.setattr(backend, "_execute_worker", native)
        monkeypatch.setattr(backend, "_execute_external_worker", external)
        return backend

    script = tmp_path / "flow.py"
    script.write_text(
        'from swarmflow import agent\nMETA = {"name": "expert-replay", "description": "test"}\n'
        'async def run(args):\n'
        f'    return await agent("review", options={{"agent_template": {target!r}}})\n',
        encoding="utf-8",
    )
    journal = tmp_path / "journal.jsonl"
    events = []
    assert await run_workflow(str(script), backend=make_backend(), journal_path=str(journal),
                              run_id="expert-replay", progress_sink=events.append) == "reviewed"
    started = next(event for event in events if event.kind == "agent_started")
    assert started.expert_name == "reviewer"
    assert started.expert_group == ("coding" if "/" in target else None)
    assert started.expert_origin == ("agent_group" if "/" in target else "standalone")
    record = next(json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()
                  if "worker_identity" in json.loads(line))
    assert record["worker_identity"]["ref"] == {"name": "reviewer", "group": started.expert_group}
    assert await run_workflow(str(script), backend=make_backend(), resume=str(journal),
                              run_id="expert-replay") == "reviewed"
    assert len(calls) == 1
