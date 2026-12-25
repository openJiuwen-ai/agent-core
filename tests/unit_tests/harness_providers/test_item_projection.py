# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.schema.extension_spec import AgentTemplateSpec
from openjiuwen.harness_protocol import (
    PROTOCOL_VERSION,
    AbortMode,
    DeliveryMode,
    HarnessCapability,
    HarnessCard,
    HarnessContext,
    HarnessEvent,
    HarnessInput,
    HarnessMcpControl,
    HarnessModelControl,
    HarnessState,
    ItemEventKind,
    ItemLifecycleEvent,
    McpServerConfig,
    McpTransport,
    ModelEndpoint,
    ModelOption,
    ModelSelection,
    OutputChannel,
    OutputEvent,
    OutputKind,
    OutputOperation,
    SendReceipt,
    TurnEventKind,
    TurnLifecycleEvent,
    TurnResult,
    TurnStatus,
    TurnUsage,
    UnsupportedHarnessCapabilityError,
    UsageUpdatedEvent,
    UsageUpdateMode,
    freeze_json_object,
)
from openjiuwen.harness_providers.base import merge_model_selection
from openjiuwen.harness_providers.factory import build_harness_context
from openjiuwen.harness_providers.io_adapter import HarnessIOAdapter
from openjiuwen.harness_providers.item_projection import (
    FILE_DELIVERED,
    FILE_ITEM,
    REFERENCE_ITEM,
    REFERENCES_UPDATED,
    SUBAGENT_ACTIVITY,
    SUBAGENT_UPDATED,
    TODO_ITEM,
    TODO_UPDATED,
    file_payload,
    reference_payload,
    subagent_chunk,
    todo_payload,
)


def test_model_selection_accepts_endpoint_and_preserves_it_on_merge() -> None:
    endpoint = ModelEndpoint(api_base="https://api.example/v1", provider="openai")
    sel = ModelSelection(endpoint=endpoint)
    assert sel.model is None
    assert sel.effort is None
    assert sel.endpoint == endpoint

    with pytest.raises(ValueError, match="endpoint"):
        ModelSelection()

    with pytest.raises(ValueError, match="ModelEndpoint"):
        ModelSelection(endpoint="not-an-endpoint")  # type: ignore[arg-type]

    merged = merge_model_selection(
        ModelSelection(model="m1", effort="low", endpoint=endpoint),
        ModelSelection(effort="high"),
    )
    assert merged == ModelSelection(model="m1", effort="high", endpoint=endpoint)

    endpoint_b = ModelEndpoint(api_base="https://api2.example/v1", provider="openai")
    replaced = merge_model_selection(merged, ModelSelection(endpoint=endpoint_b))
    assert replaced == ModelSelection(model="m1", effort="high", endpoint=endpoint_b)


def test_build_harness_context_merges_extra_mcp_servers() -> None:
    template = AgentTemplateSpec(
        agent_card=AgentCard(id="analyst", name="Analyst", description="Analyzes data"),
    )
    extra = (
        McpServerConfig(name="docs", transport=McpTransport.HTTP, url="http://127.0.0.1:9001/mcp"),
        McpServerConfig(name="docs", transport=McpTransport.HTTP, url="http://127.0.0.1:9002/mcp"),
    )
    ctx = build_harness_context(
        template,
        provider="codex",
        host_session_id="sess-1",
        extra_mcp_servers=extra,
    )
    assert len(ctx.mcp_servers) == 1
    assert ctx.mcp_servers[0].url == "http://127.0.0.1:9002/mcp"


def test_item_projection_validators_and_file_confinement(tmp_path: Path) -> None:
    todos = todo_payload(
        {
            "todos": [
                {"id": "1", "content": "Check logs", "status": "in_progress"},
                {"id": "", "content": "Skipped"},
                {"id": "2", "content": "Fallback status", "status": "bogus"},
            ]
        }
    )
    assert todos == {
        "todos": [
            {"id": "1", "content": "Check logs", "activeForm": "Check logs", "status": "in_progress"},
            {"id": "2", "content": "Fallback status", "activeForm": "Fallback status", "status": "pending"},
        ]
    }
    assert todo_payload({"todos": "bad"}) is None

    refs = reference_payload(
        {
            "items": [
                {"id": "r1", "kind": "doc_source", "title": "Spec", "meta": "v1", "locked": True},
                {"kind": "INVALID KIND", "title": "Other"},
                {"kind": "doc", "title": ""},
            ]
        }
    )
    assert refs == {
        "items": [
            {"id": "r1", "kind": "doc_source", "title": "Spec", "meta": "v1", "locked": True},
            {"kind": "other", "title": "Other", "meta": "", "locked": False},
        ]
    }

    status_chunk = subagent_chunk(
        {"subagent_id": "sub-1", "status": "running", "display_name": "Worker", "can_send_input": True},
        parent_session_id="parent-1",
    )
    assert status_chunk is not None
    assert status_chunk[0] == SUBAGENT_UPDATED
    assert status_chunk[1][SUBAGENT_UPDATED]["parent_session_id"] == "parent-1"
    assert status_chunk[1][SUBAGENT_UPDATED]["can_send_input"] is False

    act_chunk = subagent_chunk(
        {"subagent_id": "sub-1", "activity": {"kind": "tool_call", "seq": 1, "summary": "run"}},
        parent_session_id="parent-1",
    )
    assert act_chunk is not None
    assert act_chunk[0] == SUBAGENT_ACTIVITY
    assert act_chunk[1][SUBAGENT_ACTIVITY]["parent_session_id"] == "parent-1"

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    good_file = work_dir / "report.txt"
    good_file.write_text("hello", encoding="utf-8")
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")
    escape_link = work_dir / "escape.txt"
    escape_link.symlink_to(outside_file)

    projected = file_payload({"path": str(good_file)}, cwd=str(work_dir))
    assert projected is not None
    assert projected["name"] == "report.txt"
    assert projected["size"] == 5

    assert file_payload({"path": str(outside_file)}, cwd=str(work_dir)) is None
    assert file_payload({"path": str(escape_link)}, cwd=str(work_dir)) is None
    assert file_payload({"path": "relative.txt"}, cwd=str(work_dir)) is None


class _FakeCursor:
    def __init__(self, queue: asyncio.Queue[HarnessEvent | None]) -> None:
        self._queue = queue

    def __aiter__(self) -> "_FakeCursor":
        return self

    async def __anext__(self) -> HarnessEvent:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def aclose(self) -> None:
        return None


class _ControllableFakeHarness:
    def __init__(self, capabilities: frozenset[HarnessCapability]) -> None:
        self.card = HarnessCard(
            name="fake-ext",
            protocol_version=PROTOCOL_VERSION,
            implementation_version="1.0.0",
            capabilities=capabilities,
        )
        self.state = HarnessState.IDLE
        self.provider_session_id: str | None = "prov-1"
        self.queue: asyncio.Queue[HarnessEvent | None] = asyncio.Queue()
        self.models_set: list[ModelSelection] = []
        self.synced_mcps: list[tuple[McpServerConfig, ...]] = []

    async def start(self, context: HarnessContext) -> None:
        self.state = HarnessState.IDLE

    async def stop(self) -> None:
        self.state = HarnessState.TERMINATED
        await self.queue.put(None)

    async def send(self, input: HarnessInput, *, mode: DeliveryMode = DeliveryMode.AUTO) -> SendReceipt:
        return SendReceipt(message_id="m1", turn_id="t1")

    async def abort(self, *, mode: AbortMode = AbortMode.GRACEFUL) -> None:
        return None

    async def pause(self) -> None:
        return None

    async def resume(self, *, query: HarnessInput | None = None) -> None:
        return None

    def events(self) -> _FakeCursor:
        return _FakeCursor(self.queue)

    def turn_events(self, turn_id: str) -> _FakeCursor:
        return _FakeCursor(self.queue)

    async def list_models(self) -> tuple[ModelOption, ...]:
        return ()

    async def set_model(self, selection: ModelSelection) -> None:
        self.models_set.append(selection)

    async def sync_mcp_servers(self, servers: tuple[McpServerConfig, ...] | list[McpServerConfig]) -> None:
        self.synced_mcps.append(tuple(servers))


@pytest.mark.asyncio
async def test_io_adapter_controls_and_projects_usage_notice_panel_and_files(tmp_path: Path) -> None:
    harness = _ControllableFakeHarness(
        frozenset({HarnessCapability.MODEL_SELECTION, HarnessCapability.DYNAMIC_MCP})
    )
    assert isinstance(harness, HarnessModelControl)
    assert isinstance(harness, HarnessMcpControl)
    adapter = HarnessIOAdapter(harness)  # type: ignore[arg-type]

    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    ok_file = work_dir / "out.csv"
    ok_file.write_text("a,b\n1,2\n", encoding="utf-8")
    outside = tmp_path / "nope.csv"
    outside.write_text("x", encoding="utf-8")

    ctx = HarnessContext(
        agent_name="demo",
        agent_id="demo-1",
        host_session_id="host-sess",
        system_prompt="",
        cwd=str(work_dir),
    )
    await adapter.start(ctx)

    endpoint = ModelEndpoint(api_base="https://llm.example/v1", provider="openai")
    await adapter.set_model(ModelSelection(model="m2", endpoint=endpoint))
    assert harness.models_set == [ModelSelection(model="m2", endpoint=endpoint)]

    mcp = McpServerConfig(name="srv", transport=McpTransport.HTTP, url="http://127.0.0.1:8080/mcp")
    await adapter.sync_mcp_servers([mcp])
    assert harness.synced_mcps == [(mcp,)]

    def _ev(seq: int, payload: Any, *, item_id: str | None = None) -> HarnessEvent:
        return HarnessEvent(
            sequence=seq,
            timestamp=float(seq),
            host_session_id="host-sess",
            provider_session_id="prov-1",
            agent_id="demo-1",
            turn_id="t1",
            item_id=item_id,
            event=payload,
        )

    events = [
        _ev(
            1,
            OutputEvent(
                output_id="n1",
                kind=OutputKind.TEXT,
                channel=OutputChannel.SYSTEM,
                operation=OutputOperation.FINAL,
                content="Initializing workspace",
            ),
        ),
        _ev(
            2,
            UsageUpdatedEvent(
                mode=UsageUpdateMode.DELTA,
                usage=TurnUsage(input_tokens=10, output_tokens=5, cached_input_tokens=3),
            ),
        ),
        _ev(
            3,
            ItemLifecycleEvent(
                kind=ItemEventKind.UPDATED,
                item_type=TODO_ITEM,
                data=freeze_json_object({"todos": [{"id": "a", "content": "step 1", "status": "completed"}]}),
            ),
            item_id="i-todo",
        ),
        _ev(
            4,
            ItemLifecycleEvent(
                kind=ItemEventKind.UPDATED,
                item_type=REFERENCE_ITEM,
                data=freeze_json_object({"items": [{"title": "Doc A", "kind": "doc"}]}),
            ),
            item_id="i-ref",
        ),
        _ev(
            5,
            ItemLifecycleEvent(
                kind=ItemEventKind.COMPLETED,
                item_type=FILE_ITEM,
                data=freeze_json_object({"path": str(ok_file)}),
            ),
            item_id="i-file-ok",
        ),
        _ev(
            6,
            ItemLifecycleEvent(
                kind=ItemEventKind.COMPLETED,
                item_type=FILE_ITEM,
                data=freeze_json_object({"path": str(outside)}),
            ),
            item_id="i-file-bad",
        ),
        _ev(
            7,
            TurnLifecycleEvent(
                kind=TurnEventKind.FINISHED,
                result=TurnResult(status=TurnStatus.COMPLETED),
            ),
        ),
    ]
    for ev in events:
        await harness.queue.put(ev)
    await adapter.stop()

    chunks: list[Any] = [chunk async for chunk in adapter.outputs()]

    types = [c.type for c in chunks]
    assert types == [
        "harness.notice",
        "harness.usage",
        TODO_UPDATED,
        REFERENCES_UPDATED,
        FILE_DELIVERED,
        "harness.notice",
    ]
    assert chunks[1].payload["usage"]["total_tokens"] == 15
    assert chunks[1].payload["usage"]["cache_tokens"] == 3
    assert chunks[4].payload["name"] == "out.csv"
    assert "FILE_WORKSPACE_REFUSED" in chunks[5].payload["content"]


@pytest.mark.asyncio
async def test_io_adapter_rejects_unsupported_model_and_mcp_control() -> None:
    harness = _ControllableFakeHarness(frozenset())
    adapter = HarnessIOAdapter(harness)  # type: ignore[arg-type]

    with pytest.raises(UnsupportedHarnessCapabilityError):
        await adapter.set_model(ModelSelection(model="m1"))

    with pytest.raises(UnsupportedHarnessCapabilityError):
        await adapter.sync_mcp_servers(())


@pytest.mark.asyncio
async def test_io_adapter_system_notice_preserves_append_only_semantics(tmp_path: Path) -> None:
    harness = _ControllableFakeHarness(frozenset())
    adapter = HarnessIOAdapter(harness)  # type: ignore[arg-type]
    ctx = HarnessContext(
        agent_name="demo",
        agent_id="demo-1",
        host_session_id="host-sess",
        system_prompt="",
        cwd=str(tmp_path),
    )
    await adapter.start(ctx)

    def _ev(seq: int, payload: Any) -> HarnessEvent:
        return HarnessEvent(
            sequence=seq,
            timestamp=float(seq),
            host_session_id="host-sess",
            provider_session_id="prov-1",
            agent_id="demo-1",
            turn_id="t1",
            event=payload,
        )

    for ev in (
        _ev(
            1,
            OutputEvent(
                output_id="n-stream",
                kind=OutputKind.TEXT,
                channel=OutputChannel.SYSTEM,
                operation=OutputOperation.DELTA,
                content="Init ",
            ),
        ),
        _ev(
            2,
            OutputEvent(
                output_id="n-stream",
                kind=OutputKind.TEXT,
                channel=OutputChannel.SYSTEM,
                operation=OutputOperation.FINAL,
                content="Init done",
            ),
        ),
        _ev(
            3,
            OutputEvent(
                output_id="n-stream",
                kind=OutputKind.TEXT,
                channel=OutputChannel.SYSTEM,
                operation=OutputOperation.FINAL,
                content="Init done",
            ),
        ),
        _ev(
            4,
            TurnLifecycleEvent(
                kind=TurnEventKind.FINISHED,
                result=TurnResult(status=TurnStatus.COMPLETED),
            ),
        ),
    ):
        await harness.queue.put(ev)
    await adapter.stop()

    notices = [chunk.payload["content"] async for chunk in adapter.outputs() if chunk.type == "harness.notice"]
    assert notices == ["Init ", "done"]


@pytest.mark.asyncio
async def test_builtin_cli_harnesses_reject_runtime_endpoint_switch() -> None:
    from openjiuwen.harness_providers.claudecode.config import ClaudeCodeHarnessConfig
    from openjiuwen.harness_providers.claudecode.harness import ClaudeCodeHarness
    from openjiuwen.harness_providers.codex.config import CodexHarnessConfig
    from openjiuwen.harness_providers.codex.harness import CodexHarness

    endpoint = ModelEndpoint(api_base="https://api.example/v1", provider="openai")
    codex = CodexHarness(CodexHarnessConfig())
    claude = ClaudeCodeHarness(ClaudeCodeHarnessConfig())

    with pytest.raises(UnsupportedHarnessCapabilityError, match="endpoint"):
        await codex._apply_model_selection(ModelSelection(endpoint=endpoint))
    with pytest.raises(UnsupportedHarnessCapabilityError, match="endpoint"):
        await claude._apply_model_selection(ModelSelection(endpoint=endpoint))
