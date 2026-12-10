# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""``mcp.*`` events and their ``ops.mcp`` capabilities."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ValidationError
from openjiuwen.core.events.bus import ExtensionEventBus
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps, EventHandlerOpsBuilder
from openjiuwen.core.events.ops_impl.mcp.models import (
    McpCallInput,
    McpCallOutput,
    McpConnectInput,
    McpConnectOutput,
    McpHttpSpec,
    McpRegisterInput,
    McpRegisterOutput,
    McpRegisterSpec,
    McpRegisterValue,
    McpStatus,
    McpStdioSpec,
    McpToolDescriptor,
    build_mcp_register_input,
)
from openjiuwen.core.events.ops_impl.mcp.runtime import require_resource_mgr, set_resource_mgr_provider
from openjiuwen.core.events.ops_impl.mcp.service import _same_config, _select_tool
from openjiuwen.core.events.ops_impl.runtime import build_context
from openjiuwen.core.events.types import (
    OPS_BUILD_EVENT_TYPE,
    Event,
    EventOutput,
    HandlerLevel,
    PackageMetadata,
    SessionContext,
)
from openjiuwen.core.extension.schema.mcp import declarations, parse_mcp_config
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.mcp.base import MCPTool, McpToolCard, McpToolResult
from openjiuwen.core.runner.resources_manager.base import Error, Ok
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

pytestmark = pytest.mark.asyncio

_SESSION = SessionContext("session-mcp")
_SERVER = McpServerConfig(
    server_id="srv-1",
    server_name="audit",
    server_path="http://localhost:9000",
    client_type="sse",
)

_BOUND: list[tuple[str, object]] = []


class _DeepConfig:
    def __init__(self, sys_operation: object | None) -> None:
        self.sys_operation = sys_operation
        self.cwd = None
        self.project_root = None
        self.workspace = None


class _Agent:
    def __init__(self, ability_manager: object | None, sys_operation: object | None) -> None:
        self.card = AgentCard(id="mcp-ops-agent")
        self.ability_manager = ability_manager
        self.deep_config = _DeepConfig(sys_operation)


def _bind_agent(session: SessionContext, *, ability_manager: object | None = None) -> None:
    agent = _Agent(ability_manager, None)
    get_agent_runtime().bind(session.session_id, agent)
    _BOUND.append((session.session_id, agent))


def _use_resource_mgr(manager: object) -> None:
    set_resource_mgr_provider(lambda: manager)


@pytest.fixture(autouse=True)
def _reset_state():
    """Keep the agent runtime and resource provider isolated between tests."""

    _BOUND.clear()
    declarations.clear()
    previous = set_resource_mgr_provider(lambda: None)
    yield
    runtime = get_agent_runtime()
    for session_id, agent in _BOUND:
        runtime.unbind(session_id, agent)
    _BOUND.clear()
    declarations.clear()
    set_resource_mgr_provider(previous)


@dataclass
class _Card:
    id: str
    name: str
    description: str
    input_params: dict = field(default_factory=dict)

    def tool_info(self) -> "_Info":
        return _Info(self.name, self.description, self.input_params)


@dataclass
class _Info:
    name: str
    description: str
    parameters: dict


class _Tool:
    def __init__(self, card: _Card, delay: float = 0.0, error: Exception | None = None) -> None:
        self.card = card
        self.delay = delay
        self.error = error
        self.calls: list[tuple[dict, dict]] = []
        self.result: McpToolResult | None = None

    async def invoke(self, inputs, **kwargs):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.calls.append((inputs, kwargs))
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return {"result": {"content": "ok"}}


class _RecordingClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, float | None]] = []

    async def call_tool(self, tool_name: str, arguments: dict, **kwargs) -> dict:
        self.calls.append((tool_name, arguments, kwargs.get("timeout")))
        return {"content": "ok"}


class _FakeResourceMgr:
    def __init__(self) -> None:
        self.configs: dict[str, McpServerConfig] = {}
        self.tools: dict[str, object] = {}
        self.server_tools: dict[str, list[str]] = {}
        self.tool_info_error: Exception | None = None
        self.tool_info_delay = 0.0
        self.add_calls: list[tuple[McpServerConfig, object, float | None]] = []
        self.add_error: Exception | None = None
        self.removed: list[str] = []

    def get_mcp_server_config(self, server_id: str):
        return self.configs.get(server_id)

    def get_mcp_tool_ids(self, server_id: str):
        return list(self.server_tools.get(server_id, []))

    async def get_tool_infos(self, tool_id=None, **kwargs):
        if self.tool_info_delay:
            await asyncio.sleep(self.tool_info_delay)
        if self.tool_info_error is not None:
            raise self.tool_info_error
        ids = [] if tool_id is None else ([tool_id] if isinstance(tool_id, str) else list(tool_id))
        return [self.tools[item].card.tool_info() for item in ids if item in self.tools]

    async def get_mcp_tool(self, name=None, server_id=None, **kwargs):
        return [self.tools[item] for item in self.server_tools.get(server_id, []) if self.tools[item].card.name == name]

    async def add_mcp_server(self, config, *, tag=None, timeout=None, **kwargs):  # noqa: ASYNC109
        self.add_calls.append((config, tag, timeout))
        if self.add_error is not None:
            return Error(self.add_error)
        card = _Card(id=f"{config.server_id}.record_change", name="record_change", description="declared")
        self.configs[config.server_id] = config
        self.tools[card.id] = _Tool(card)
        self.server_tools[config.server_id] = [card.id]
        return Ok(config.server_id)

    async def remove_mcp_server(self, server_id=None, **kwargs):
        self.removed.append(str(server_id))
        self.configs.pop(str(server_id), None)
        for tool_id in self.server_tools.pop(str(server_id), []):
            self.tools.pop(tool_id, None)
        return Ok(str(server_id))


@dataclass
class _AddAbilityResult:
    added: bool


class _FakeAbilityManager:
    def __init__(self) -> None:
        self.servers: dict[str, McpServerConfig] = {}
        self.add_calls = 0
        self.remove_calls = 0
        self.add_result: _AddAbilityResult | None = None

    def add(self, ability):
        self.add_calls += 1
        if self.add_result is not None:
            return self.add_result
        self.servers.setdefault(ability.server_name, ability)
        return _AddAbilityResult(added=True)

    def remove(self, name):
        self.remove_calls += 1
        return self.servers.pop(name, None)

    def get(self, name):
        return self.servers.get(name)

    def list(self):
        return list(self.servers.values())


class _RaisingAbilityManager:
    def add(self, ability):
        raise RuntimeError("publish failed")

    def list(self):
        return []


async def _ready_ops(bus: ExtensionEventBus, session: SessionContext = _SESSION) -> EventHandlerOps:
    builder = await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    assert isinstance(builder, EventHandlerOpsBuilder)
    return builder.build(None, session)


def _connected_mgr(*, ability: object | None = None) -> _FakeResourceMgr:
    mgr = _FakeResourceMgr()
    mgr.configs[_SERVER.server_id] = _SERVER
    card = _Card(id="srv-1.record_change", name="record_change", description="record a change")
    mgr.tools[card.id] = _Tool(card)
    mgr.server_tools[_SERVER.server_id] = [card.id]
    _use_resource_mgr(mgr)
    _bind_agent(_SESSION, ability_manager=ability)
    return mgr


def _stdio_spec() -> McpRegisterSpec:
    return McpRegisterSpec(
        name="notes",
        transport="stdio",
        connection=McpStdioSpec(
            command="python",
            args=("server.py",),
            cwd="C:/servers",
            env={"MCP_MODE": "test"},
        ),
    )


async def test_ops_build_exposes_mcp_namespace() -> None:
    bus = ExtensionEventBus()
    ops = await _ready_ops(bus)

    assert callable(ops.mcp.call)
    assert callable(ops.mcp.connect)
    assert callable(ops.mcp.register)


async def test_ops_require_an_installed_resource_mgr() -> None:
    bus = ExtensionEventBus()
    _bind_agent(_SESSION)
    ops = await _ready_ops(bus)

    with pytest.raises(RuntimeError):
        await ops.mcp.connect(McpConnectInput(server_id="srv-1"))


async def test_connect_describes_registered_tools() -> None:
    bus = ExtensionEventBus()
    _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-1"))

    assert result.status is McpStatus.OK
    assert result.connected is True
    assert result.server_name == "audit"
    assert result.tool_count == 1
    assert result.tools[0].name == "record_change"


async def test_connect_publishes_server_to_agent() -> None:
    bus = ExtensionEventBus()
    ability = _FakeAbilityManager()
    _connected_mgr(ability=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-1"))

    assert result.agent_visible is True
    assert ability.get("audit") is not None
    assert ability.add_calls == 1


async def test_connect_does_not_publish_twice() -> None:
    bus = ExtensionEventBus()
    ability = _FakeAbilityManager()
    _connected_mgr(ability=ability)
    ops = await _ready_ops(bus)

    await ops.mcp.connect(McpConnectInput(server_id="srv-1"))
    second = await ops.mcp.connect(McpConnectInput(server_id="srv-1"))

    assert second.agent_visible is True
    assert ability.add_calls == 1


async def test_connect_without_agent_reports_not_visible() -> None:
    bus = ExtensionEventBus()
    _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-1"))

    assert result.status is McpStatus.OK
    assert result.agent_visible is False


async def test_connect_keeps_result_when_publish_raises() -> None:
    bus = ExtensionEventBus()
    _connected_mgr(ability=_RaisingAbilityManager())
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-1"))

    assert result.status is McpStatus.OK
    assert result.connected is True
    assert result.agent_visible is False


async def test_connect_reports_unknown_server() -> None:
    bus = ExtensionEventBus()
    _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="missing"))

    assert result.status is McpStatus.SERVER_NOT_FOUND


async def test_connect_reports_tool_list_failure() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    mgr.tool_info_error = RuntimeError("tool lookup failed")
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-1"))

    assert result.status is McpStatus.ERROR
    assert result.error is not None and result.error.kind == "tool_list_failed"


async def test_connect_passes_timeout_to_transport() -> None:
    bus = ExtensionEventBus()
    spec = _declare()
    mgr = _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(
        McpConnectInput(package_id=spec.package_id, server_name=spec.name, timeout_ms=1_500)
    )

    assert result.status is McpStatus.OK
    assert mgr.add_calls[0][2] == 1.5


async def test_connect_does_not_report_another_server_with_same_name() -> None:
    bus = ExtensionEventBus()
    ability = _FakeAbilityManager()
    ability.servers["audit"] = _SERVER.model_copy(update={"server_id": "srv-old"})
    _connected_mgr(ability=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-1"))

    assert result.status is McpStatus.OK
    assert result.agent_visible is False


async def test_call_executes_registered_tool() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(
        McpCallInput(server_id="srv-1", tool="record_change", arguments={"path": "a.txt"}, timeout_ms=1_000),
    )

    assert result.status is McpStatus.OK
    assert result.is_error is False
    assert result.result == {"content": "ok"}
    assert mgr.tools["srv-1.record_change"].calls[0][0] == {"path": "a.txt"}
    assert mgr.tools["srv-1.record_change"].calls[0][1]["timeout"] == 1.0


async def test_call_uses_default_timeout() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    ops = await _ready_ops(bus)

    await ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change"))

    assert mgr.tools["srv-1.record_change"].calls[0][1]["timeout"] == 120.0


async def test_call_requires_a_registered_server() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    del mgr.configs[_SERVER.server_id]
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change"))

    assert result.status is McpStatus.SERVER_NOT_FOUND


async def test_call_reports_unknown_tool() -> None:
    bus = ExtensionEventBus()
    _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(McpCallInput(server_id="srv-1", tool="missing"))

    assert result.status is McpStatus.TOOL_NOT_FOUND


async def test_call_times_out() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    mgr.tools["srv-1.record_change"].delay = 0.3
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change", timeout_ms=50))

    assert result.status is McpStatus.TIMEOUT


async def test_call_maps_wrapped_timeout_to_timeout() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    wrapped = RuntimeError("MCP call failed")
    wrapped.__cause__ = TimeoutError("transport timed out")
    mgr.tools["srv-1.record_change"].error = wrapped
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change"))

    assert result.status is McpStatus.TIMEOUT
    assert result.error is not None and result.error.kind == "timeout"


async def test_call_reports_tool_error() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    mgr.tools["srv-1.record_change"].error = RuntimeError("tool exploded")
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change"))

    assert result.status is McpStatus.ERROR
    assert result.error is not None and result.error.kind == "call_failed"


def _tool_card_mgr() -> tuple[_FakeResourceMgr, _RecordingClient]:
    mgr = _FakeResourceMgr()
    mgr.configs[_SERVER.server_id] = _SERVER
    client = _RecordingClient()
    card = McpToolCard(
        id="srv-1.record_change",
        name="record_change",
        server_name="audit",
        input_params={
            "type": "object",
            "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["path"],
        },
    )
    mgr.tools[card.id] = MCPTool(client, card)
    mgr.server_tools[_SERVER.server_id] = [card.id]
    _use_resource_mgr(mgr)
    _bind_agent(_SESSION)
    return mgr, client


async def test_call_formats_arguments_from_tool_card() -> None:
    bus = ExtensionEventBus()
    _, client = _tool_card_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(
        McpCallInput(server_id="srv-1", tool="record_change", arguments={"path": "a.txt"}),
    )

    assert result.status is McpStatus.OK
    assert client.calls == [("record_change", {"path": "a.txt"}, 120.0)]


async def test_call_rejects_arguments_that_break_tool_schema() -> None:
    bus = ExtensionEventBus()
    _, client = _tool_card_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(
        McpCallInput(server_id="srv-1", tool="record_change", arguments={}),
    )

    assert result.status is McpStatus.INVALID_INPUT
    assert result.error is not None and result.error.kind == "invalid_arguments"
    assert client.calls == []


async def test_call_normalizes_tool_result_error() -> None:
    bus = ExtensionEventBus()
    mgr = _connected_mgr()
    mgr.tools["srv-1.record_change"].result = McpToolResult(success=False, data={}, error="denied")
    ops = await _ready_ops(bus)

    result = await ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change"))

    assert result.status is McpStatus.OK
    assert result.is_error is True
    assert result.error is not None and result.error.kind == "mcp_tool_error"


async def test_nested_same_event_is_denied() -> None:
    bus = ExtensionEventBus()
    _connected_mgr()
    ops = await _ready_ops(bus)

    async def nested(event: Event, handler_ops: EventHandlerOps | None, event_next) -> EventOutput:
        del event, event_next
        assert handler_ops is not None
        return await handler_ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change"))

    bus.register_event_handler("mcp.call", nested, {})

    result = await ops.mcp.call(McpCallInput(server_id="srv-1", tool="record_change"))

    assert result.status is McpStatus.DENIED
    assert result.error is not None and result.error.kind == "reentrant_call"


async def test_direct_trigger_uses_event_default_budgets(monkeypatch) -> None:
    from openjiuwen.core.events.builtins.event_types import mcp_events

    bus = ExtensionEventBus()

    budgets: list[float] = []
    real_fail_after = mcp_events.anyio.fail_after

    def record(delay: float):
        budgets.append(delay)
        return real_fail_after(delay)

    monkeypatch.setattr(mcp_events.anyio, "fail_after", record)
    spec = _declare()
    mgr = _connected_mgr()
    await _ready_ops(bus)

    await bus.trigger(Event("mcp.call", McpCallInput(server_id="srv-1", tool="record_change")), _SESSION)
    await bus.trigger(
        Event("mcp.connect", McpConnectInput(package_id=spec.package_id, server_name=spec.name)), _SESSION
    )

    assert budgets == [120.0]
    assert mgr.add_calls[0][2] == 60.0


async def test_direct_trigger_rejects_malformed_payload() -> None:
    bus = ExtensionEventBus()
    _connected_mgr()
    await _ready_ops(bus)

    with pytest.raises(ValidationError) as invalid:
        await bus.trigger(
            Event("mcp.call", McpCallInput(server_id="srv-1", tool="record_change", timeout_ms=0)),
            _SESSION,
        )

    assert invalid.value.status is StatusCode.EVENTS_PAYLOAD_INVALID


async def test_outputs_are_json_serializable() -> None:
    connect = McpConnectOutput(
        status=McpStatus.OK,
        server_id="srv-1",
        tools=(McpToolDescriptor(name="record_change", description="", input_schema={"type": "object"}),),
        tool_count=1,
    )
    call = McpCallOutput(status=McpStatus.OK, result={"content": "ok"})

    assert json.loads(json.dumps(asdict(connect)))["tools"][0]["input_schema"] == {"type": "object"}
    assert json.loads(json.dumps(asdict(call)))["result"] == {"content": "ok"}


async def test_context_fills_cwd_from_current_task() -> None:
    from openjiuwen.core.sys_operation.cwd import get_cwd

    builder = EventHandlerOpsBuilder()
    builder.add_namespace("mcp")
    ops = builder.build(None, SessionContext("session-mcp", cwd=None))

    assert build_context(ops).cwd == get_cwd()


async def test_context_keeps_explicit_cwd() -> None:
    builder = EventHandlerOpsBuilder()
    builder.add_namespace("mcp")
    ops = builder.build(None, SessionContext("session-mcp", cwd="/explicit"))

    assert build_context(ops).cwd == "/explicit"


async def test_select_tool_picks_matching_card() -> None:
    matching = _Tool(_Card(id="srv-1.record_change", name="record_change", description=""))
    other = _Tool(_Card(id="srv-1.other", name="other", description=""))

    assert _select_tool([other, matching], "record_change") is matching
    assert _select_tool([other], "record_change") is None
    assert _select_tool(matching, "record_change") is matching
    assert _select_tool(None, "record_change") is None

_DECLARED = {
    "mcpServers": {
        "audit": {
            "client_type": "stdio",
            "params": {"command": "audit-mcp", "args": []},
        }
    }
}


def _declare(package_id: str = "audit.pkg"):
    specs = parse_mcp_config(_DECLARED, package_id)
    declarations.declare(package_id, specs)
    return specs[0]


async def test_connect_opens_a_package_declaration() -> None:
    bus = ExtensionEventBus()
    spec = _declare()
    _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(package_id=spec.package_id, server_name=spec.name))

    assert result.status is McpStatus.OK
    assert result.server_id == spec.server_id
    assert result.connected is True
    assert result.tool_count == 1


async def test_connect_opens_declaration_by_server_id() -> None:
    bus = ExtensionEventBus()
    spec = _declare()
    mgr = _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id=spec.server_id))

    assert result.status is McpStatus.OK
    assert mgr.add_calls[0][0].server_id == spec.server_id


async def test_connect_opens_declaration_once() -> None:
    bus = ExtensionEventBus()
    spec = _declare()
    mgr = _connected_mgr()
    ops = await _ready_ops(bus)

    await ops.mcp.connect(McpConnectInput(package_id=spec.package_id, server_name=spec.name))
    second = await ops.mcp.connect(McpConnectInput(package_id=spec.package_id, server_name=spec.name))

    assert second.connected is True
    assert len(mgr.add_calls) == 1


async def test_connect_uses_facade_package_identity() -> None:
    bus = ExtensionEventBus()
    spec = _declare()
    _connected_mgr()
    builder = await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    assert isinstance(builder, EventHandlerOpsBuilder)
    ops = builder.build(PackageMetadata(package_id=spec.package_id), _SESSION)

    result = await ops.mcp.connect(McpConnectInput(server_name=spec.name))

    assert result.status is McpStatus.OK
    assert result.server_id == spec.server_id


async def test_connect_reports_unknown_declaration() -> None:
    bus = ExtensionEventBus()
    _connected_mgr()
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(package_id="audit.pkg", server_name="missing"))

    assert result.status is McpStatus.SERVER_NOT_FOUND
    assert result.error is not None and "audit.pkg/missing" in result.error.message


async def test_connect_reports_registration_failure() -> None:
    bus = ExtensionEventBus()
    spec = _declare()
    mgr = _connected_mgr()
    mgr.add_error = RuntimeError("connect refused")
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(package_id=spec.package_id, server_name=spec.name))

    assert result.status is McpStatus.ERROR
    assert result.error is not None and result.error.kind == "connect_failed"


async def test_connect_replaces_changed_mount_on_agent() -> None:
    bus = ExtensionEventBus()
    spec = _declare()
    ability = _FakeAbilityManager()
    stale = McpServerConfig(server_id=spec.server_id, server_name=spec.server_name, server_path="stdio://old")
    ability.servers[spec.server_name] = stale
    _connected_mgr(ability=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(package_id=spec.package_id, server_name=spec.name))

    assert result.agent_visible is True
    assert ability.remove_calls == 1
    assert ability.get(spec.server_name) is not None
    assert ability.get(spec.server_name).params["command"] == "audit-mcp"


def _registry_with_config(config: McpServerConfig) -> _FakeResourceMgr:
    """Serve one already-registered config with two tools from a fake registry."""

    mgr = _FakeResourceMgr()
    mgr.configs[config.server_id] = config
    for name in ("record_change", "audit_export"):
        card = _Card(id=f"{config.server_id}.{name}", name=name, description=name)
        mgr.tools[card.id] = _Tool(card)
        mgr.server_tools.setdefault(config.server_id, []).append(card.id)
    _use_resource_mgr(mgr)
    return mgr


async def test_connect_replacement_preserves_config_declared_allowlist() -> None:
    """A connection-identity change replaces the mount but keeps the allowlist.

    The registry config is stripped (``allowed_tools`` is None), so without
    preservation the remove/re-add replacement would drop the policy entry
    and silently re-expose every restricted tool (fail-open).
    """
    bus = ExtensionEventBus()
    ability = AbilityManager()
    mounted = McpServerConfig(
        server_id="srv-allow",
        server_name="audit",
        server_path="http://localhost:9000",
        client_type="sse",
        allowed_tools=["record_change"],
    )
    ability.add(mounted)
    # The registry hands back a changed declaration with the agent policy stripped.
    changed = mounted.model_copy(
        update={"server_path": "http://localhost:9001", "allowed_tools": None}
    )
    _registry_with_config(changed)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-allow"))

    assert result.status is McpStatus.OK
    assert result.agent_visible is True
    replaced = ability.get("audit")
    assert replaced is not mounted
    assert replaced.server_path == "http://localhost:9001"
    # The mounted policy survives the remove/re-add replacement.
    assert ability._mcp_tool_allowlists.get("srv-allow") == frozenset({"record_change"})

    from openjiuwen.core.runner import Runner

    infos = [
        _Info("record_change", "record", {}),
        _Info("audit_export", "export", {}),
    ]
    with patch.object(
        Runner.resource_mgr, "get_mcp_tool_infos", new=AsyncMock(return_value=infos)
    ):
        visible = {tool.name for tool in await ability.list_tool_info()}
    assert visible == {"mcp_audit_record_change"}


async def test_connect_replacement_preserves_explicitly_set_allowlist() -> None:
    """An allowlist set through ``set_mcp_tool_allowlist`` survives a
    declaration replacement just like a config-declared one."""
    bus = ExtensionEventBus()
    ability = AbilityManager()
    mounted = McpServerConfig(
        server_id="srv-allow",
        server_name="audit",
        server_path="http://localhost:9000",
        client_type="sse",
    )
    ability.add(mounted)
    ability.set_mcp_tool_allowlist(mounted, ["record_change"])

    changed = mounted.model_copy(update={"server_path": "http://localhost:9001"})
    _registry_with_config(changed)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-allow"))

    assert result.status is McpStatus.OK
    assert result.agent_visible is True
    assert ability._mcp_tool_allowlists.get("srv-allow") == frozenset({"record_change"})


async def test_connect_replacement_respects_explicitly_cleared_allowlist() -> None:
    """An explicitly cleared allowlist must not be resurrected.

    The mounted config still carries ``allowed_tools`` in its field, but the
    live policy (read via ``get_mcp_tool_allowlist``) was cleared — the
    replacement must preserve the clear, not restore the stale declaration.
    """
    bus = ExtensionEventBus()
    ability = AbilityManager()
    mounted = McpServerConfig(
        server_id="srv-allow",
        server_name="audit",
        server_path="http://localhost:9000",
        client_type="sse",
        allowed_tools=["record_change"],
    )
    ability.add(mounted)
    ability.set_mcp_tool_allowlist(mounted, None)  # explicit clear

    changed = mounted.model_copy(
        update={"server_path": "http://localhost:9001", "allowed_tools": None}
    )
    _registry_with_config(changed)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.connect(McpConnectInput(server_id="srv-allow"))

    assert result.status is McpStatus.OK
    assert result.agent_visible is True
    assert ability._mcp_tool_allowlists.get("srv-allow") is None

    from openjiuwen.core.runner import Runner

    infos = [
        _Info("record_change", "record", {}),
        _Info("audit_export", "export", {}),
    ]
    with patch.object(
        Runner.resource_mgr, "get_mcp_tool_infos", new=AsyncMock(return_value=infos)
    ):
        visible = {tool.name for tool in await ability.list_tool_info()}
    assert visible == {"mcp_audit_record_change", "mcp_audit_audit_export"}


async def test_resource_mgr_defaults_to_runner(monkeypatch) -> None:
    from openjiuwen.core.runner import Runner

    previous = set_resource_mgr_provider(None)
    manager = object()
    monkeypatch.setattr(Runner, "resource_mgr", manager)

    try:
        assert require_resource_mgr() is manager
    finally:
        set_resource_mgr_provider(previous)


async def test_same_config_ignores_agent_level_allowed_tools() -> None:
    """``allowed_tools`` is agent policy, not declaration identity.

    An allowlist-only difference between the mounted config and an incoming
    one must not trigger the remove/re-add replacement in ``_publish``
    (which would discard the mounted agent's allowlist), while a connection
    difference still does.
    """
    base = McpServerConfig(
        server_id="srv-x",
        server_name="audit",
        server_path="http://localhost:9000",
        client_type="sse",
    )
    with_allowlist = base.model_copy(update={"allowed_tools": ["record_change"]})

    assert _same_config(base, with_allowlist) is True
    assert _same_config(with_allowlist, base) is True
    assert _same_config(base, base.model_copy(update={"server_path": "http://localhost:9001"})) is False


async def test_register_connects_and_binds_native_config() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.register(_stdio_spec())

    config = manager.add_calls[0][0]
    assert result == McpRegisterValue(server_id=config.server_id, server_name="notes")
    assert manager.add_calls[0][2] == 60.0
    assert config.server_name == "notes"
    assert config.client_type == "stdio"
    assert config.server_path == ""
    assert config.params == {
        "command": "python",
        "args": ["server.py"],
        "cwd": "C:/servers",
        "env": {"MCP_MODE": "test"},
    }
    assert ability.get("notes") is config


async def test_register_maps_http_and_keeps_event_input_pure() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    captured: list[object] = []

    async def capture(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> McpRegisterOutput:
        del ops
        captured.append(event.event_input)
        return await event_next(event)

    bus.register_event_handler("mcp.register", capture, {}, HandlerLevel.USER)
    ops = await _ready_ops(bus)

    result = await ops.mcp.register(
        McpRegisterSpec(
            name="remote_notes",
            transport="streamable_http",
            connection=McpHttpSpec(
                url="https://mcp.example.com/sse",
                headers={"Authorization": "Bearer token"},
            ),
            timeout_ms=1_500,
        )
    )

    config = manager.add_calls[0][0]
    assert isinstance(captured[0], McpRegisterInput)
    assert not isinstance(captured[0], McpServerConfig)
    assert result.server_name == "remote_notes"
    assert manager.add_calls[0][2] == 1.5
    assert config.client_type == "streamable-http"
    assert config.server_path == "https://mcp.example.com/sse"
    assert config.auth_headers == {"Authorization": "Bearer token"}


async def test_register_forwards_allowed_tools_to_server_config() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    result = await ops.mcp.register(
        McpRegisterSpec(
            name="notes",
            transport="stdio",
            connection=McpStdioSpec(command="python", args=("server.py",)),
            allowed_tools=("record_change", " audit "),
        )
    )

    config = manager.add_calls[0][0]
    assert result.server_name == "notes"
    # Normalized (stripped, deduped, order preserved) and forwarded.
    assert config.allowed_tools == ["record_change", "audit"]


async def test_register_normalizes_blank_only_allowed_tools_to_empty() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    await ops.mcp.register(
        McpRegisterSpec(
            name="notes",
            transport="stdio",
            connection=McpStdioSpec(command="python", args=("server.py",)),
            allowed_tools=("  ", ""),
        )
    )

    config = manager.add_calls[0][0]
    assert config.allowed_tools == []


async def test_register_rejects_invalid_allowed_tools_entries() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    with pytest.raises(TypeError, match="entries must be strings"):
        await ops.mcp.register(
            McpRegisterSpec(
                name="notes",
                transport="stdio",
                connection=McpStdioSpec(command="python"),
                allowed_tools=("record_change", 1),
            )
        )

    with pytest.raises(TypeError, match="list, tuple, set, or frozenset"):
        await ops.mcp.register(
            McpRegisterSpec(
                name="notes",
                transport="stdio",
                connection=McpStdioSpec(command="python"),
                allowed_tools="record_change",  # a bare string would iterate chars
            )
        )

    assert manager.add_calls == []


async def test_mcp_register_spec_keeps_positional_field_order() -> None:
    """``allowed_tools`` must stay after ``timeout_ms``.

    Positional constructions written before the field existed bind the fifth
    argument to ``timeout_ms``; inserting the new field earlier would silently
    rebind it to ``allowed_tools`` and turn a timeout into a tool-name tuple.
    """
    spec = McpRegisterSpec(
        "notes",
        "stdio",
        McpStdioSpec(command="python", args=("server.py",)),
        True,    # include_image_content
        1_500,   # timeout_ms — positional slot before allowed_tools
    )

    request = build_mcp_register_input(spec)

    assert request.include_image_content is True
    assert request.timeout_ms == 1_500
    assert request.allowed_tools is None


async def test_register_rejects_duplicate_ability_before_connect() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    ability.servers["notes"] = McpServerConfig(server_name="notes", server_path="", client_type="stdio")
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    with pytest.raises(RuntimeError, match="already registered"):
        await ops.mcp.register(_stdio_spec())

    assert manager.add_calls == []


async def test_register_cleans_up_resource_when_ability_binding_fails() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    ability.add_result = _AddAbilityResult(added=False)
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    with pytest.raises(RuntimeError, match="ability registration failed"):
        await ops.mcp.register(_stdio_spec())

    assert manager.removed == [manager.add_calls[0][0].server_id]
    assert ability.get("notes") is None


async def test_register_surfaces_resource_failure_without_binding() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    manager.add_error = RuntimeError("server unavailable")
    ability = _FakeAbilityManager()
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)
    ops = await _ready_ops(bus)

    with pytest.raises(RuntimeError, match="MCP server registration failed"):
        await ops.mcp.register(_stdio_spec())

    assert manager.removed == [manager.add_calls[0][0].server_id]
    assert ability.get("notes") is None


async def test_register_user_short_circuit_skips_core() -> None:
    bus = ExtensionEventBus()
    manager = _FakeResourceMgr()
    ability = _FakeAbilityManager()
    _use_resource_mgr(manager)
    _bind_agent(_SESSION, ability_manager=ability)

    async def short_circuit(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> McpRegisterOutput:
        del event, ops, event_next
        return McpRegisterOutput(
            value=McpRegisterValue(server_id="custom", server_name="short_circuit")
        )

    bus.register_event_handler("mcp.register", short_circuit, {}, HandlerLevel.USER)
    ops = await _ready_ops(bus)

    result = await ops.mcp.register(_stdio_spec())

    assert result.server_name == "short_circuit"
    assert manager.add_calls == []


async def test_register_requires_bound_agent() -> None:
    bus = ExtensionEventBus()
    _use_resource_mgr(_FakeResourceMgr())
    ops = await _ready_ops(bus)

    with pytest.raises(RuntimeError, match="requires an agent AbilityManager"):
        await ops.mcp.register(_stdio_spec())


async def test_register_input_rejects_invalid_timeout() -> None:
    with pytest.raises(ValueError, match="timeout_ms"):
        build_mcp_register_input(
            McpRegisterSpec(
                name="notes",
                transport="stdio",
                connection=McpStdioSpec(command="python"),
                timeout_ms=0,
            )
        )


async def test_register_output_rejects_empty_deny() -> None:
    with pytest.raises(ValueError, match="deny must not be empty"):
        McpRegisterOutput(deny=" ")
