# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for launching a CLI subprocess and driving it via ExternalCliRuntime."""

import asyncio
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.extensions.events import TEAM_CREATE_HARNESS, register_team_event_types
from openjiuwen.agent_teams.extensions.models import TeamHarnessCreateOutput
from openjiuwen.agent_teams.external.cli_agent.backends import available_backends, backend_for
from openjiuwen.agent_teams.external.cli_agent.spawn import (
    build_cli_runtime,
    descriptor_from_context,
)
from openjiuwen.agent_teams.external.member_runtime import ExternalHarnessMemberRuntime
from openjiuwen.agent_teams.external.runtime import ExternalCliRuntime, ReinvokeCliRuntime
from openjiuwen.agent_teams.messager.base import MessagerTransportConfig
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.build_context import BuildContext
from openjiuwen.agent_teams.schema.ssh_transport import SshTransportConfig
from openjiuwen.agent_teams.schema.team import (
    ExternalCliAgentSpec,
    ExternalCliMemberSpec,
    ExternalCliModelConfig,
    TeamRole,
    TeamRuntimeContext,
    TeamSpec,
)
from openjiuwen.agent_teams.spawn.external_cli_spawn import (
    _external_cli_config_for_member,
    external_cli_spawn,
)
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel
from openjiuwen.harness_protocol import HarnessCapability, HarnessCard, McpTransport, ModelChoice, ModelSelection
from openjiuwen.harness_providers import register_harness_provider, unregister_harness_provider
from openjiuwen.harness_providers.claudecode import ClaudeCodeHarness
from openjiuwen.harness_providers.codex import CodexHarness
from tests.test_logger import logger

# A streaming stand-in CLI: read a line from stdin, echo it, then emit the
# generic adapter's turn-completion marker. Exercises the real subprocess +
# stdin + stdout-until-completion path without a third-party binary.
_FAKE_CLI = (
    sys.executable,
    "-u",
    "-c",
    "import sys\nfor line in sys.stdin:\n    print('echo:', line.strip())\n    print('<<END_OF_TURN>>')\n",
)

# A one-shot stand-in CLI: print the trailing argv prompt, then exit.
_FAKE_ONESHOT = (sys.executable, "-u", "-c", "import sys\nprint('oneshot:', sys.argv[-1])\n")

# A one-shot CLI that emits one line, sleeps, then emits another before exiting.
# Used to prove the re-invoke runtime surfaces chunks live during the turn (the
# first line must reach the consumer well before the process exits).
_FAKE_ONESHOT_DRIBBLE = (
    sys.executable,
    "-u",
    "-c",
    "import time\nprint('early', flush=True)\ntime.sleep(0.4)\nprint('late', flush=True)\n",
)

_EVENT_WS_URL = "ws://gateway:19000/ws"


def test_predefined_member_config_wins_over_dynamic_kind_config() -> None:
    member_config = ExternalCliAgentSpec(
        cli_agent="codex",
        skills=[{"dir": "/member-skill"}],
    )
    spec = TeamAgentSpec(
        agents={},
        predefined_members=[
            ExternalCliMemberSpec(
                member_name="reviewer",
                display_name="Reviewer",
                external_cli=member_config,
            )
        ],
        external_cli_agents=[
            ExternalCliAgentSpec(cli_agent="codex", skills=[{"dir": "/dynamic-skill"}])
        ],
    )

    assert _external_cli_config_for_member(spec, "reviewer", "codex") is member_config
    assert _external_cli_config_for_member(spec, "other", "codex") is spec.external_cli_agents[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli_agent", "relative"),
    [("codex", ".agents/skills"), ("claude", ".claude/skills")],
)
async def test_predefined_member_installs_skills_in_project_with_worktree(
    tmp_path, monkeypatch, cli_agent, relative,
):
    from openjiuwen.agent_teams.agent import team_agent as team_agent_module
    from openjiuwen.agent_teams.spawn import external_cli_spawn as spawn_module
    from openjiuwen.core.runner.runner import Runner

    project, worktree, source = (tmp_path / name for name in ("project", "worktree", "source"))
    for path in (project, worktree, source):
        path.mkdir()
    (source / "SKILL.md").write_text("---\nname: expert-proof\ndescription: Test skill\n---\nUse me.\n")
    existing = project / relative / "expert-proof"
    existing.mkdir(parents=True)
    (existing / "SKILL.md").write_text("---\nname: expert-proof\ndescription: Existing\n---\nKeep me.\n")
    config = ExternalCliAgentSpec(cli_agent=cli_agent, skills=[{"dir": str(source)}], skill_conflict="append")
    spec = TeamAgentSpec(
        agents={},
        predefined_members=[ExternalCliMemberSpec(member_name="dev-1", display_name="Developer", external_cli=config)],
        build_context=BuildContext(project_dir=str(project)),
    )
    ctx = _ctx(member="dev-1", cli_agent=cli_agent)
    ctx.worktree_path = str(worktree)
    captured = {}

    class FakeRuntime:
        def bind_team_context_tracker(self, _tracker):
            pass

        def bind_task_outcome_tracker(self, _tracker):
            pass

        async def stop(self):
            pass

    class FakeTeamAgent:
        team_backend = None

        def __init__(self, _card):
            pass

        def configure(self, _spec, _ctx, *, member_runtime):
            assert isinstance(member_runtime, FakeRuntime)

    async def fake_build_cli_runtime(_ctx, **kwargs):
        captured.update(kwargs)
        return FakeRuntime()

    async def fake_run_agent_team(*_args, **_kwargs):
        return None

    async def fake_prompt(*_args, **_kwargs):
        return None

    monkeypatch.setattr(team_agent_module, "TeamAgent", FakeTeamAgent)
    monkeypatch.setattr(spawn_module, "build_cli_runtime", fake_build_cli_runtime)
    monkeypatch.setattr(spawn_module, "_build_member_system_prompt", fake_prompt)
    monkeypatch.setattr(Runner, "run_agent_team", fake_run_agent_team)
    leader = SimpleNamespace(team_backend=None, share_workspace_cache_with=lambda _member: None)

    handle = await external_cli_spawn(team_agent=leader, spec=spec, ctx=ctx, hitt_enabled=False)
    await handle._task

    assert captured["cwd"] == str(worktree)
    assert (project / relative / "expert-proof" / "SKILL.md").is_file()
    assert "Keep me." in (existing / "SKILL.md").read_text()
    assert "name: expert-proof-2" in (project / relative / "expert-proof-2" / "SKILL.md").read_text()


def _ctx(
    member: str = "dev-1",
    cli_agent: str = "generic",
    messager_config: MessagerTransportConfig | None = None,
    use_external_transport: bool = True,
    teammate_mode: str = "build_mode",
) -> TeamRuntimeContext:
    external_messager_config = None
    if use_external_transport:
        external_messager_config = MessagerTransportConfig(
            backend="hybrid",
            team_name="ext_team",
            external_publish_url=_EVENT_WS_URL,
        )
    return TeamRuntimeContext(
        role=TeamRole.EXTERNAL_CLI,
        member_name=member,
        cli_agent=cli_agent,
        team_spec=TeamSpec(
            team_name="ext_team",
            display_name="Ext",
            language="en",
            teammate_mode=teammate_mode,
            external_messager_config=external_messager_config,
        ),
        db_config=DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"),
        messager_config=messager_config
        or MessagerTransportConfig(
            backend="inprocess",
            team_name="ext_team",
        ),
    )


@pytest.mark.level0
def test_descriptor_from_context_carries_identity():
    ctx = _ctx(member="dev-1")
    token = set_session_id("sess-1")
    try:
        descriptor = descriptor_from_context(ctx)
    finally:
        reset_session_id(token)
    assert descriptor.session_id == "sess-1"
    assert descriptor.team_name == "ext_team"
    assert descriptor.member_name == "dev-1"
    assert descriptor.role == "external_cli"
    assert descriptor.language == "en"
    assert descriptor.teammate_mode == "build_mode"
    transport = descriptor.transport_config
    assert transport.backend == "hybrid"
    assert transport.external_publish_url == _EVENT_WS_URL
    assert transport.node_id == "dev-1"
    assert transport.direct_addr is None
    assert transport.pubsub_publish_addr is None
    assert transport.pubsub_subscribe_addr is None
    assert transport.listen_addrs == []
    assert transport.metadata == {}


@pytest.mark.level0
def test_descriptor_from_context_carries_teammate_mode():
    ctx = _ctx(member="dev-1", teammate_mode="plan_mode")
    token = set_session_id("sess-1")
    try:
        descriptor = descriptor_from_context(ctx)
    finally:
        reset_session_id(token)

    assert descriptor.teammate_mode == "plan_mode"


@pytest.mark.level0
def test_descriptor_from_context_preserves_standard_messager() -> None:
    ctx = _ctx(
        messager_config=MessagerTransportConfig(
            backend="pyzmq",
            team_name="ext_team",
            direct_addr="tcp://127.0.0.1:15555",
            pubsub_publish_addr="tcp://127.0.0.1:15556",
            pubsub_subscribe_addr="tcp://127.0.0.1:15557",
        ),
        use_external_transport=False,
    )
    token = set_session_id("sess-1")
    try:
        descriptor = descriptor_from_context(ctx)
    finally:
        reset_session_id(token)

    transport = descriptor.transport_config
    assert transport.backend == "pyzmq"
    assert transport.external_publish_url is None
    assert transport.node_id == "dev-1"
    assert transport.direct_addr == "tcp://127.0.0.1:*"
    assert transport.pubsub_publish_addr == "tcp://127.0.0.1:15556"
    assert transport.pubsub_subscribe_addr == "tcp://127.0.0.1:15557"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_build_cli_runtime_streaming_drives_a_turn():
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(),
            command_override=_FAKE_CLI,
        )
    finally:
        reset_session_id(token)
    assert isinstance(runtime, ExternalCliRuntime)

    async def _drain() -> list:
        return [chunk async for chunk in runtime._drive({"query": "hello"})]

    try:
        # _drive writes the input and consumes stdout until the generic adapter
        # sees the end-of-turn marker; it must not hang. The echoed line is
        # surfaced as an output chunk.
        chunks = await asyncio.wait_for(_drain(), timeout=5.0)
        assert "echo: hello" in [c.payload["content"] for c in chunks]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_build_cli_runtime_oneshot_reinvokes_per_turn():
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(cli_agent="hermes"),
            command_override=_FAKE_ONESHOT,
        )
    finally:
        reset_session_id(token)
    assert isinstance(runtime, ReinvokeCliRuntime)

    async def _drain(query: str) -> list:
        return [chunk async for chunk in runtime._drive({"query": query})]

    try:
        # Each turn launches a fresh subprocess that prints the argv prompt
        # and exits; the turn completes at stdout EOF without hanging. The
        # per-turn output is surfaced as a chunk after the re-invocation.
        first = await asyncio.wait_for(_drain("first"), timeout=5.0)
        assert [c.payload["content"] for c in first] == ["oneshot: first"]
        second = await asyncio.wait_for(_drain("second"), timeout=5.0)
        assert [c.payload["content"] for c in second] == ["oneshot: second"]
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_reinvoke_surfaces_chunks_live_during_turn():
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(cli_agent="hermes"),
            command_override=_FAKE_ONESHOT_DRIBBLE,
            inject_mcp=False,
        )
    finally:
        reset_session_id(token)
    assert isinstance(runtime, ReinvokeCliRuntime)

    loop = asyncio.get_event_loop()
    start = loop.time()
    arrivals: list = []
    try:
        async for chunk in runtime._drive({"query": "go"}):
            arrivals.append((chunk.payload["content"], loop.time() - start))
    finally:
        await runtime.aclose()

    assert [content for content, _ in arrivals] == ["early", "late"]
    # The first chunk must arrive while the subprocess is still running — well
    # before the ~0.4s it sleeps before its second line / exit — proving chunks
    # are bridged live through the queue, not batched at turn end.
    early_at = arrivals[0][1]
    assert early_at < 0.3, f"first chunk arrived at {early_at:.2f}s: not surfaced live"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_dispatches_codex_to_protocol_harness():
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(member="dev-1", cli_agent="codex"),
            cwd="/workspace",
            cli_path="/opt/codex-cli",
            codex_bin="/opt/codex",
            inject_mcp=True,
            mcp_default_tools_approval_mode="approve",
            codex_bypass_approvals_and_sandbox=True,
            codex_turn_idle_timeout_s=45.0,
            codex_turn_idle_retries=2,
            system_prompt="ROLE: isolated developer",
            system_prompt_mode="append",
            skills=({"dir": "/portable-skills"},),
            skill_conflict="replace",
            member_agent_id="ext_team_dev-1",
        )
    finally:
        reset_session_id(token)

    assert isinstance(runtime, ExternalHarnessMemberRuntime)
    assert isinstance(runtime.harness, CodexHarness)
    assert runtime.provider_name == "codex"
    assert runtime.reliability_agent_kind == "codex"
    assert runtime.inject_mcp is True
    config = runtime.harness._config
    assert config.skills[0].dir == "/portable-skills"
    assert config.skill_conflict == "replace"
    assert config.system_prompt_mode == "append"
    assert config.cwd == "/workspace"
    assert config.codex_bin == "/opt/codex-cli"
    assert config.bypass_approvals_and_sandbox is True
    assert config.turn_idle_timeout_s == 45.0
    assert config.turn_idle_retries == 2
    assert config.mcp_default_tools_approval_mode == "approve"
    assert "OPENJIUWEN_TEAM_JOIN" in config.env
    assert runtime._extra_mcp_servers == []
    context = runtime._context_source
    assert context.tools is None
    assert runtime._bound_tools is None
    assert context.agent_id == "ext_team_dev-1"
    assert context.system_prompt == "ROLE: isolated developer"
    assert context.host_session_id == "sess-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_dispatches_claude_to_protocol_harness():
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(member="dev-1", cli_agent="claude"),
            cwd="/workspace",
            add_dirs=("/shared",),
            cli_path="/opt/claude",
            inject_mcp=True,
            system_prompt="ROLE: isolated developer",
            member_agent_id="ext_team_dev-1",
        )
    finally:
        reset_session_id(token)

    assert isinstance(runtime, ExternalHarnessMemberRuntime)
    assert isinstance(runtime.harness, ClaudeCodeHarness)
    assert runtime.provider_name == "claude-code"
    assert runtime.reliability_agent_kind == "claude"
    config = runtime.harness._config
    assert config.cwd == "/workspace"
    assert config.add_dirs == ("/shared",)
    assert config.cli_path == "/opt/claude"
    assert config.inherit_process_env is False
    assert "OPENJIUWEN_TEAM_JOIN" in config.env
    assert not any(key.startswith("CLAUDECODE") for key in config.env)
    # Claude mounts the team MCP server in process after configure; nothing yet.
    assert runtime._extra_mcp_servers == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_codex_requires_stable_member_agent_id():
    token = set_session_id("sess-1")
    try:
        with pytest.raises(BaseError, match="stable member_agent_id"):
            await build_cli_runtime(
                _ctx(member="dev-1", cli_agent="codex"),
                inject_mcp=False,
                resume_external_backend=True,
            )
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_codex_rejects_full_command_override():
    token = set_session_id("sess-1")
    try:
        with pytest.raises(BaseError, match="configure cli_path instead"):
            await build_cli_runtime(
                _ctx(member="dev-1", cli_agent="codex"),
                command_override=("codex", "app-server", "--listen", "stdio://"),
                inject_mcp=False,
                member_agent_id="ext_team_dev-1",
            )
    finally:
        reset_session_id(token)


_POOL_FALLBACK = ExternalCliModelConfig(provider="jiuwen", model="pool-model", api_base="https://pool", api_key="k")


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("cli_agent", ["claude", "codex"])
async def test_builtin_model_reaches_the_provider_and_keeps_the_auth_fallback(cli_agent: str):
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(member="dev-1", cli_agent=cli_agent),
            inject_mcp=False,
            external_model_config=ExternalCliModelConfig(model="small", effort="low"),
            fallback_external_model_config=_POOL_FALLBACK,
            member_agent_id="ext_team_dev-1",
        )
    finally:
        reset_session_id(token)

    config = runtime.harness._config
    assert (config.model.model, config.model.effort) == ("small", "low")
    assert config.model.api_base is None
    # A built-in model runs on the CLI's own login, which the fallback guards.
    assert config.fallback_model is not None and config.fallback_model.model == "pool-model"
    # Picking the model and effort does not change the harness until it runs.
    assert await runtime.set_model_selection(ModelSelection(effort="high")) is False


@pytest.mark.asyncio
@pytest.mark.level1
@pytest.mark.parametrize("cli_agent", ["claude", "codex"])
async def test_member_on_an_endpoint_takes_no_auth_fallback(cli_agent: str):
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(member="dev-1", cli_agent=cli_agent),
            inject_mcp=False,
            external_model_config=ExternalCliModelConfig(provider="jiuwen", model="m", api_base="https://gw"),
            fallback_external_model_config=_POOL_FALLBACK,
            member_agent_id="ext_team_dev-1",
        )
    finally:
        reset_session_id(token)

    assert runtime.harness._config.fallback_model is None
    logger.info("%s member on an endpoint runs without an auth fallback", cli_agent)


class _RecordingProviderHarness:
    """Stands in for a third-party provider harness; records its creation config."""

    def __init__(self, config: dict, card: HarnessCard) -> None:
        self.config = config
        self.card = card


class _ThirdPartyProvider:
    """A third-party provider registered in process, with or without MCP tools."""

    def __init__(self, *, mcp_tools: bool) -> None:
        capabilities = frozenset({HarnessCapability.MCP_TOOLS}) if mcp_tools else frozenset()
        self._card = HarnessCard(name="acme", implementation_version="0.1.0", capabilities=capabilities)

    @property
    def card(self) -> HarnessCard:
        return self._card

    def create(self, config: dict) -> _RecordingProviderHarness:
        return _RecordingProviderHarness(dict(config), self._card)


@pytest.fixture
def acme_provider():
    provider = _ThirdPartyProvider(mcp_tools=True)
    register_harness_provider("acme", lambda: provider)
    yield provider
    unregister_harness_provider("acme")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_dispatches_third_party_provider(acme_provider):
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(member="dev-1", cli_agent="acme"),
            cwd="/workspace",
            cli_path="/opt/acme",
            inject_mcp=True,
            mcp_server_name="team",
            system_prompt="ROLE: isolated developer",
            system_prompt_mode="replace",
            skills=({"dir": "/portable-skills"},),
            skill_conflict="replace",
            member_agent_id="ext_team_dev-1",
        )
    finally:
        reset_session_id(token)

    assert isinstance(runtime, ExternalHarnessMemberRuntime)
    assert runtime.reliability_agent_kind == "acme"
    config = runtime.harness.config
    assert config["cwd"] == "/workspace"
    assert config["cli_path"] == "/opt/acme"
    assert config["system_prompt_mode"] == "replace"
    assert config["inherit_process_env"] is False
    assert config["skill_conflict"] == "replace"
    assert config["skills"] == ({"dir": "/portable-skills"},)
    assert "OPENJIUWEN_TEAM_JOIN" in config["env"]
    (server,) = runtime._extra_mcp_servers
    assert server.name == "team"
    assert server.transport is McpTransport.STDIO
    assert server.command == ("openjiuwen-team-mcp",)
    assert set(server.env) == {"OPENJIUWEN_TEAM_JOIN", "OPENJIUWEN_HOME"}
    context = runtime._context_source
    assert context.system_prompt == "ROLE: isolated developer"
    assert context.agent_id == "ext_team_dev-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_third_party_provider_without_mcp_tools_gets_no_team_server():
    register_harness_provider("acme", lambda: _ThirdPartyProvider(mcp_tools=False))
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(_ctx(member="dev-1", cli_agent="acme"), inject_mcp=True)
    finally:
        reset_session_id(token)
        unregister_harness_provider("acme")

    assert "cli_path" not in runtime.harness.config
    assert "system_prompt_mode" not in runtime.harness.config
    assert runtime._extra_mcp_servers == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_third_party_provider_rejects_backend_specific_options(acme_provider):
    token = set_session_id("sess-1")
    try:
        with pytest.raises(BaseError, match="does not support: codex_bin, ssh_transport"):
            await build_cli_runtime(
                _ctx(member="dev-1", cli_agent="acme"),
                codex_bin="/opt/codex",
                ssh_transport=SshTransportConfig(host="remote", agent=True),
            )
    finally:
        reset_session_id(token)


def test_third_party_provider_is_a_known_backend_and_accepts_cli_path(acme_provider):
    backend = backend_for("acme")

    assert backend is not None
    assert backend.kind == "provider"
    assert "acme" in available_backends()
    assert ExternalCliAgentSpec(cli_agent="acme", cli_path="/opt/acme").cli_path == "/opt/acme"
    with pytest.raises(ValueError, match="adapter-backed"):
        ExternalCliAgentSpec(cli_agent="gemini", cli_path="/opt/gemini")


class _SuppliedAgentHarness:
    """A plugin-supplied harness stand-in: unstarted, carries a card."""

    def __init__(self, config: dict, card: HarnessCard) -> None:
        self.config = config
        self.card = card


async def _ready_extension_bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    register_team_event_types(bus)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


def _register_supply_handler(bus: ExtensionEventBus, card: HarnessCard) -> Any:
    """Register a plugin supply handler for ``acme.my_agent``; return its id."""

    async def supply(event: Any, ops: Any, next_handler: Any) -> TeamHarnessCreateOutput:
        del ops, next_handler
        return TeamHarnessCreateOutput(harness=_SuppliedAgentHarness(dict(event.event_input.config), card))

    return bus.register_event_handler(
        TEAM_CREATE_HARNESS,
        supply,
        {"provider": "acme.my_agent"},
        handler_level=HandlerLevel.USER,
    )


_PLUGIN_CARD = HarnessCard(
    name="acme.my_agent",
    implementation_version="0.1.0",
    capabilities=frozenset({HarnessCapability.MCP_TOOLS}),
)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_supplies_plugin_agent_via_create_harness():
    """A spec-declared name no backend knows resolves through the chain."""
    bus = await _ready_extension_bus()
    handler_id = _register_supply_handler(bus, _PLUGIN_CARD)
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(member="dev-1", cli_agent="acme.my_agent"),
            extension_bus=bus,
            cwd="/workspace",
            inject_mcp=True,
            mcp_server_name="team",
            member_agent_id="ext_team_dev-1",
        )
    finally:
        reset_session_id(token)
        bus.unregister_event_handler(handler_id)

    assert isinstance(runtime, ExternalHarnessMemberRuntime)
    assert runtime.reliability_agent_kind == "acme.my_agent"
    assert runtime.harness.card is _PLUGIN_CARD
    assert runtime.harness.config["cwd"] == "/workspace"
    assert "OPENJIUWEN_TEAM_JOIN" in runtime.harness.config["env"]
    (server,) = runtime._extra_mcp_servers
    assert server.name == "team"
    assert server.transport is McpTransport.STDIO


@pytest.mark.asyncio
@pytest.mark.level0
async def test_extension_config_env_carries_only_host_declared_environment(monkeypatch):
    """The event config never leaks the inherited process environment.

    ``env`` is the host-declared set (join descriptor + spec extra_env +
    home); credentials living in the process env stay off the event
    surface — handlers read ``os.environ`` themselves if their harness
    needs it.
    """
    monkeypatch.setenv("JIUWEN_TEST_SECRET", "do-not-leak")
    bus = await _ready_extension_bus()
    handler_id = _register_supply_handler(bus, _PLUGIN_CARD)
    token = set_session_id("sess-1")
    try:
        runtime = await build_cli_runtime(
            _ctx(member="dev-1", cli_agent="acme.my_agent"),
            extension_bus=bus,
            extra_env={"ACME_HOST_ONLY": "1"},
        )
    finally:
        reset_session_id(token)
        bus.unregister_event_handler(handler_id)

    env = runtime.harness.config["env"]
    assert "OPENJIUWEN_TEAM_JOIN" in env
    assert env.get("ACME_HOST_ONLY") == "1"
    assert "JIUWEN_TEST_SECRET" not in env
    assert "PATH" not in env


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_plugin_agent_without_bus_fails():
    """A host without the extension bus rejects plugin agents explicitly."""
    token = set_session_id("sess-1")
    try:
        with pytest.raises(BaseError, match="needs the extension bus"):
            await build_cli_runtime(_ctx(member="dev-1", cli_agent="acme.my_agent"))
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_plugin_agent_without_handler_fails():
    """No matching handler and no default creator: the CORE's explicit failure."""
    bus = await _ready_extension_bus()
    token = set_session_id("sess-1")
    try:
        with pytest.raises(BaseError, match="no handler supplied"):
            await build_cli_runtime(_ctx(member="dev-1", cli_agent="acme.my_agent"), extension_bus=bus)
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_plugin_agent_fails_after_handler_removal():
    """Removing the supply handler (plugin uninstall) fails the next creation."""
    bus = await _ready_extension_bus()
    handler_id = _register_supply_handler(bus, _PLUGIN_CARD)
    bus.unregister_event_handler(handler_id)
    token = set_session_id("sess-1")
    try:
        with pytest.raises(BaseError, match="no handler supplied"):
            await build_cli_runtime(_ctx(member="dev-1", cli_agent="acme.my_agent"), extension_bus=bus)
    finally:
        reset_session_id(token)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_cli_runtime_plugin_agent_rejects_backend_specific_options():
    token = set_session_id("sess-1")
    try:
        with pytest.raises(BaseError, match="does not support: codex_bin, ssh_transport"):
            await build_cli_runtime(
                _ctx(member="dev-1", cli_agent="acme.my_agent"),
                codex_bin="/opt/codex",
                ssh_transport=SshTransportConfig(host="remote", agent=True),
            )
    finally:
        reset_session_id(token)


class _ModelAwareProvider(_ThirdPartyProvider):
    """A third-party provider mapping models through ``model_config``."""

    def __init__(self, *, endpoints: bool, auth_fallback: bool = False) -> None:
        super().__init__(mcp_tools=False)
        capabilities = {HarnessCapability.ENDPOINT_MODELS} if endpoints else set()
        if auth_fallback:
            capabilities.add(HarnessCapability.AUTH_FALLBACK)
        self._card = HarnessCard(name="acme", implementation_version="0.1.0", capabilities=frozenset(capabilities))

    @staticmethod
    def model_config(choice: ModelChoice, *, fallback: ModelChoice | None = None) -> dict:
        if choice.effort is not None:
            raise ValueError("acme has no effort selector")
        fragment = {"model": choice.model}
        if choice.endpoint is not None:
            fragment.update(base_url=choice.endpoint.api_base, token=choice.endpoint.api_key)
        if fallback is not None:
            fragment["fallback"] = {"model": fallback.model, "base_url": fallback.endpoint.api_base}
        return fragment


async def _provider_runtime(
    provider: _ThirdPartyProvider,
    model: ExternalCliModelConfig | None,
    *,
    fallback: ExternalCliModelConfig | None = None,
    promote: Any = None,
) -> object:
    register_harness_provider("acme", lambda: provider)
    token = set_session_id("sess-1")
    try:
        return await build_cli_runtime(
            _ctx(member="dev-1", cli_agent="acme"),
            inject_mcp=False,
            external_model_config=model,
            fallback_external_model_config=fallback,
            promote_fallback_model=promote,
            member_agent_id="ext_team_dev-1",
        )
    finally:
        reset_session_id(token)
        unregister_harness_provider("acme")


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (ExternalCliModelConfig(model="vendor/model-x"), {"model": "vendor/model-x"}),
        (
            ExternalCliModelConfig(provider="openai", model="gpt-x", api_base="https://gw", api_key="k"),
            {"model": "gpt-x", "base_url": "https://gw", "token": "k"},
        ),
    ],
)
async def test_provider_member_model_goes_through_model_config(model: ExternalCliModelConfig, expected: dict):
    runtime = await _provider_runtime(_ModelAwareProvider(endpoints=True), model)

    config = runtime.harness.config
    assert {key: config[key] for key in expected} == expected


@pytest.mark.asyncio
@pytest.mark.level1
@pytest.mark.parametrize(
    ("provider", "model", "message"),
    [
        (_ThirdPartyProvider(mcp_tools=False), ExternalCliModelConfig(model="m"), "does not configure models"),
        (_ModelAwareProvider(endpoints=True), ExternalCliModelConfig(model="m", effort="high"), "no effort selector"),
        (
            _ModelAwareProvider(endpoints=False),
            ExternalCliModelConfig(model="gpt-x", api_base="https://gw"),
            "does not take endpoint models",
        ),
    ],
)
async def test_provider_member_rejects_models_it_cannot_take(
    provider: _ThirdPartyProvider,
    model: ExternalCliModelConfig,
    message: str,
):
    with pytest.raises(BaseError, match=message):
        await _provider_runtime(provider, model)


@pytest.mark.level0
@pytest.mark.parametrize(("endpoints", "kept"), [(True, True), (False, False)])
def test_spawn_hands_endpoint_models_only_to_providers_that_take_them(endpoints: bool, kept: bool):
    from openjiuwen.agent_teams.spawn.external_cli_spawn import _negotiate_provider_endpoint
    from openjiuwen.agent_teams.tools.tool_member import _provider_filter_for_cli

    endpoint = ExternalCliModelConfig(provider="openai", model="gpt-x", api_base="https://gw")
    builtin = ExternalCliModelConfig(model="vendor/model-x")
    register_harness_provider("acme", lambda: _ModelAwareProvider(endpoints=endpoints))
    try:
        ctx = _ctx(member="dev-1", cli_agent="acme")
        assert (_negotiate_provider_endpoint(ctx, endpoint) is endpoint) is kept
        assert _negotiate_provider_endpoint(ctx, builtin) is builtin
        provider_filter = _provider_filter_for_cli("acme")
        assert (provider_filter is None) is kept
        if provider_filter is not None:
            assert provider_filter("openai") is False
    finally:
        unregister_harness_provider("acme")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_provider_member_with_auth_fallback_gets_the_pool_fallback():
    fallback = ExternalCliModelConfig(provider="openai", model="pool-model", api_base="https://pool", api_key="k")

    async def promote() -> bool:
        return True

    runtime = await _provider_runtime(
        _ModelAwareProvider(endpoints=True, auth_fallback=True),
        None,
        fallback=fallback,
        promote=promote,
    )

    assert runtime.harness.config["fallback"] == {"model": "pool-model", "base_url": "https://pool"}
    assert "model" not in runtime.harness.config, "only the fallback was chosen; the CLI keeps its default model"
    assert runtime._promote_fallback_model is promote


@pytest.mark.asyncio
@pytest.mark.level1
async def test_provider_member_without_auth_fallback_rejects_a_fallback():
    fallback = ExternalCliModelConfig(provider="openai", model="pool-model", api_base="https://pool")

    with pytest.raises(BaseError, match="no authentication fallback"):
        await _provider_runtime(_ModelAwareProvider(endpoints=True), None, fallback=fallback)


@pytest.mark.level0
@pytest.mark.parametrize(
    ("endpoints", "auth_fallback", "kept"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_spawn_hands_the_fallback_only_to_providers_with_auth_fallback(
    endpoints: bool,
    auth_fallback: bool,
    kept: bool,
):
    from openjiuwen.agent_teams.external.cli_agent.backends import takes_auth_fallback
    from openjiuwen.agent_teams.spawn.external_cli_spawn import _negotiate_provider_fallback

    fallback = ExternalCliModelConfig(provider="openai", model="pool-model", api_base="https://pool")
    # The fallback is a pool entry: AUTH_FALLBACK without ENDPOINT_MODELS cannot take it.
    register_harness_provider("acme", lambda: _ModelAwareProvider(endpoints=endpoints, auth_fallback=auth_fallback))
    try:
        assert takes_auth_fallback("acme") is kept
        assert (_negotiate_provider_fallback(_ctx(member="dev-1", cli_agent="acme"), fallback) is fallback) is kept
    finally:
        unregister_harness_provider("acme")
    assert takes_auth_fallback("claude")
    assert takes_auth_fallback("codex")
    assert not takes_auth_fallback("gemini")
