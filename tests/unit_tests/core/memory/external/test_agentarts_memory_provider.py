# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for AgentArtsMemoryProvider."""

from __future__ import annotations

import json
import sys
import types
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest

import openjiuwen.core.memory.external as external_memory
from openjiuwen.core.foundation.store.kv.in_memory_kv_store import InMemoryKVStore
from openjiuwen.core.memory.external import AgentArtsMemoryProvider


class FakeRecord:
    def __init__(self, content: str, created_at: str = "2026-10-22T00:00:00Z"):
        self.content = content
        self.created_at = created_at


class FakeSearchResult:
    def __init__(self, content: str, score: float, created_at: str = "2026-10-22T00:00:00Z"):
        self.record = FakeRecord(content, created_at)
        self.score = score


class FakeSearchResponse:
    def __init__(self, results=None):
        self.results = results if results is not None else [FakeSearchResult("remember this", 0.91)]


class FakeSession:
    def __init__(self, session_id: str):
        self.id = session_id


@dataclass
class FakeMemorySearchFilter:
    """Match the constructor fields and defaults of agentarts-sdk 0.1.9."""

    query: str | None = None
    strategy_type: str | None = None
    strategy_id: str | None = None
    actor_id: str | None = None
    assistant_id: str | None = None
    session_id: str | None = None
    memory_type: Literal["memory", "episode", "reflection"] | None = None
    start_time: int | None = None
    end_time: int | None = None
    top_k: int | None = None
    min_score: float | None = None
    only_actived: bool = False
    rerank: bool = True


class FakeTextMessage:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class FakeAgentArtsClient:
    def __init__(self, search_response=None):
        self.search_response = search_response or FakeSearchResponse()
        self.search_calls = []
        self.session_calls = []
        self.message_calls = []
        self.session_call = None
        self.message_call = None
        self._next_session = 0

    def search_memories(self, **kwargs):
        self.search_calls.append(kwargs)
        return self.search_response

    def create_memory_session(self, **kwargs):
        self.session_calls.append(kwargs)
        self.session_call = kwargs
        if "id" in kwargs:
            uuid.UUID(kwargs["id"])
            return FakeSession(kwargs["id"])
        self._next_session += 1
        return FakeSession(f"server-session-{self._next_session}")

    def add_messages(self, **kwargs):
        self.message_calls.append(kwargs)
        self.message_call = kwargs
        return {"ok": True}


class FailingAgentArtsClient:
    def search_memories(self, **kwargs):
        raise RuntimeError("search failed")

    def create_memory_session(self, **kwargs):
        raise RuntimeError("session failed")


@pytest.fixture(autouse=True)
def install_fake_agentarts_config(monkeypatch):
    for module_name in ("agentarts", "agentarts.sdk", "agentarts.sdk.memory", "agentarts.sdk.memory.inner"):
        module = types.ModuleType(module_name)
        setattr(module, "__path__", [])
        monkeypatch.setitem(sys.modules, module_name, module)

    memory_module = types.ModuleType("agentarts.sdk.memory")

    class FakeMemoryClient(FakeAgentArtsClient):
        def __init__(self, **kwargs):
            super().__init__()
            self.init_kwargs = kwargs

    setattr(memory_module, "MemoryClient", FakeMemoryClient)
    monkeypatch.setitem(sys.modules, "agentarts.sdk.memory", memory_module)

    config_module = types.ModuleType("agentarts.sdk.memory.inner.config")
    setattr(config_module, "MemorySearchFilter", FakeMemorySearchFilter)
    setattr(config_module, "TextMessage", FakeTextMessage)
    monkeypatch.setitem(sys.modules, "agentarts.sdk.memory.inner.config", config_module)


def test_fake_memory_search_filter_accepts_provider_fields():
    values = {
        "query": "q",
        "strategy_type": "semantic",
        "strategy_id": "strategy",
        "actor_id": "user",
        "assistant_id": "assistant",
        "session_id": "session",
        "memory_type": "memory",
        "start_time": 1,
        "end_time": 2,
        "top_k": 3,
        "min_score": 0.5,
        "only_actived": True,
        "rerank": False,
    }

    assert vars(FakeMemorySearchFilter(**values)) == values


def test_fake_memory_search_filter_defaults_optional_fields():
    filters = FakeMemorySearchFilter(query="q")

    assert filters.start_time is None
    assert filters.end_time is None
    assert filters.only_actived is False
    assert filters.rerank is True


@pytest.mark.parametrize("field_name", ["rerank_enabled", "top_kk", "unknown_filter"])
def test_fake_memory_search_filter_rejects_unknown_fields(field_name):
    with pytest.raises(TypeError, match=f"unexpected keyword argument '{field_name}'"):
        FakeMemorySearchFilter(query="q", **{field_name: False})


def test_exported_provider_imports_without_sdk():
    assert AgentArtsMemoryProvider.__name__ == "AgentArtsMemoryProvider"


def test_external_memory_does_not_export_mapping_abc_or_default_store():
    assert not hasattr(external_memory, "MemorySessionMappingStore")
    assert not hasattr(external_memory, "InMemorySessionMappingStore")


def test_name_returns_agentarts():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    assert provider.name == "agentarts"


def test_default_base_url_and_availability():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    assert provider._base_url == "https://memory.cn-southwest-2.huaweicloud-agentarts.com"
    assert provider.is_available() is True


def test_custom_base_url_is_preserved_for_sdk_endpoint():
    provider = AgentArtsMemoryProvider(base_url="https://custom.example.com/", api_key="k", space_id="space")
    assert provider._base_url == "https://custom.example.com"


def test_is_available_requires_api_key_and_space_id():
    assert AgentArtsMemoryProvider(api_key="", space_id="space").is_available() is False
    assert AgentArtsMemoryProvider(api_key="k", space_id="").is_available() is False


@pytest.mark.asyncio
async def test_initialize_does_not_recheck_required_static_config():
    provider = AgentArtsMemoryProvider(api_key="", space_id="space")
    await provider.initialize(session_id="runtime-session")

    assert provider.is_available() is False
    assert provider.is_initialized is True


@pytest.mark.asyncio
async def test_initialize_creates_uuid_session_and_keeps_static_config():
    provider = AgentArtsMemoryProvider(
        base_url="https://configured.example.com",
        api_key="configured-key",
        space_id="configured-space",
        actor_id="configured-actor",
        assistant_id="configured-assistant",
    )
    fake = FakeAgentArtsClient()
    provider._client = fake

    await provider.initialize(
        user_id="runtime-user",
        scope_id="runtime-scope",
        session_id="runtime-session",
        base_url="https://ignored.example.com",
        api_key="ignored-key",
        space_id="ignored-space",
        actor_id="ignored-actor",
        assistant_id="runtime-assistant",
    )

    assert provider._base_url == "https://configured.example.com"
    assert provider._api_key == "configured-key"
    assert provider._space_id == "configured-space"
    assert provider._actor_id == "runtime-user"
    assert provider._assistant_id == "runtime-assistant"
    assert provider._session_id == "runtime-session"
    assert "id" not in fake.session_call
    assert fake.session_call["actor_id"] == "runtime-user"
    assert fake.session_call["assistant_id"] == "runtime-assistant"
    assert not hasattr(provider, "_agentarts_session_id")


@pytest.mark.asyncio
async def test_static_service_config_is_read_only_after_construction():
    provider = AgentArtsMemoryProvider(
        base_url="https://configured.example.com",
        api_key="configured-key",
        space_id="configured-space",
    )
    fake = FakeAgentArtsClient()
    provider._client = fake

    await provider.initialize(
        session_id="init-session",
        base_url="https://ignored-init.example.com",
        api_key="ignored-init-key",
        space_id="ignored-init-space",
    )
    await provider.sync_turn(
        "u-msg",
        "a-msg",
        session_id="call-session",
        base_url="https://ignored-call.example.com",
        api_key="ignored-call-key",
        space_id="ignored-call-space",
    )

    assert provider._base_url == "https://configured.example.com"
    assert provider._api_key == "configured-key"
    assert provider._space_id == "configured-space"
    assert [call["space_id"] for call in fake.session_calls] == ["configured-space", "configured-space"]
    assert fake.message_call["space_id"] == "configured-space"


def test_agentarts_extra_is_declared_in_pyproject():
    project_root = Path(__file__).resolve().parents[5]
    pyproject = (project_root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'agentarts = ["agentarts-sdk>=0.1.9,<0.2"]' in pyproject


def test_get_client_uses_sdk_api_key_and_configures_client_endpoint(monkeypatch):
    calls = []

    class FakeHttpService:
        def _get_base_url(self, space_id=None):
            return "https://original.example.com"

    class FakeMemoryClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self._data_plane = types.SimpleNamespace(client=FakeHttpService())

    memory_module = types.ModuleType("agentarts.sdk.memory")
    setattr(memory_module, "MemoryClient", FakeMemoryClient)
    monkeypatch.setitem(sys.modules, "agentarts", types.ModuleType("agentarts"))
    monkeypatch.setitem(sys.modules, "agentarts.sdk", types.ModuleType("agentarts.sdk"))
    monkeypatch.setitem(sys.modules, "agentarts.sdk.memory", memory_module)

    provider = AgentArtsMemoryProvider(base_url="https://custom.example.com", api_key="k", space_id="space")
    client = provider._get_client()

    assert client is provider._client
    # Base provider defaults to verify_ssl=True.
    assert calls == [{"api_key": "k", "verify_ssl": True}]
    assert client._data_plane.client._get_base_url() == "https://custom.example.com"


def test_get_client_respects_constructor_verify_ssl_false(monkeypatch):
    calls = []

    class FakeHttpService:
        def _get_base_url(self, space_id=None):
            return "https://original.example.com"

    class FakeMemoryClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self._data_plane = types.SimpleNamespace(client=FakeHttpService())

    memory_module = types.ModuleType("agentarts.sdk.memory")
    setattr(memory_module, "MemoryClient", FakeMemoryClient)
    monkeypatch.setitem(sys.modules, "agentarts", types.ModuleType("agentarts"))
    monkeypatch.setitem(sys.modules, "agentarts.sdk", types.ModuleType("agentarts.sdk"))
    monkeypatch.setitem(sys.modules, "agentarts.sdk.memory", memory_module)

    provider = AgentArtsMemoryProvider(
        base_url="https://custom.example.com", api_key="k", space_id="space", verify_ssl=False
    )
    client = provider._get_client()

    assert client is provider._client
    assert calls == [{"api_key": "k", "verify_ssl": False}]


def test_missing_sdk_error_is_actionable(monkeypatch):
    monkeypatch.setitem(sys.modules, "agentarts.sdk.memory", types.ModuleType("agentarts.sdk.memory"))

    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")

    with pytest.raises(RuntimeError, match="openjiuwen\\[agentarts\\]") as exc_info:
        provider._get_client()
    assert "agentarts-sdk" in str(exc_info.value)
    assert ">=0.1.2" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_prefetch_searches_agentarts_and_formats_backend_neutral_context():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", actor_id="u1", assistant_id="a1")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="prefetch-session")

    result = await provider.prefetch("who am I", top_k=3)

    assert "## External Memory" in result
    assert "- remember this" in result
    call = fake.search_calls[-1]
    assert call["space_id"] == "space"
    filters = call["filters"]
    assert filters.query == "who am I"
    assert filters.rerank is False
    assert filters.top_k == 3
    assert filters.actor_id == "u1"
    assert filters.assistant_id is None
    assert "AgentArts" not in result
    assert "agentarts" not in result


@pytest.mark.asyncio
async def test_prefetch_uses_call_runtime_scope_over_initialized_scope():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(user_id="init-user", scope_id="init-scope", session_id="init-session")

    await provider.prefetch(
        "who am I",
        user_id="call-user",
        scope_id="call-scope",
        session_id="call-session",
    )

    filters = fake.search_calls[-1]["filters"]
    assert filters.actor_id == "call-user"
    assert filters.assistant_id is None


@pytest.mark.asyncio
async def test_assistant_id_precedence_prefers_call_then_initialize_then_constructor_default():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", assistant_id="default-assistant")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(assistant_id="init-assistant", session_id="init-session")

    await provider.prefetch("who am I", assistant_id="call-assistant")

    assert fake.session_call["assistant_id"] == "init-assistant"
    assert fake.search_calls[-1]["filters"].assistant_id is None

    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", assistant_id="default-assistant")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")

    await provider.prefetch("who am I")

    assert fake.session_call["assistant_id"] == "default-assistant"
    assert fake.search_calls[-1]["filters"].assistant_id is None


@pytest.mark.asyncio
async def test_prefetch_without_results_returns_empty_string():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    provider._client = FakeAgentArtsClient(search_response=FakeSearchResponse(results=[]))
    await provider.initialize(session_id="empty-result-session")

    assert await provider.prefetch("missing") == ""


@pytest.mark.asyncio
async def test_prefetch_failure_returns_empty_string():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    await provider.initialize(session_id="prefetch-failure-session")
    provider._client = FailingAgentArtsClient()

    assert await provider.prefetch("x") == ""


@pytest.mark.asyncio
async def test_search_tool_returns_json_results_and_filters():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", actor_id="u1")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="search-session")

    output = await provider.handle_tool_call(
        "external_memory_search",
        {"query": "x", "top_k": 2, "strategy_type": "semantic", "min_score": 0.7},
    )
    data = json.loads(output)

    assert data["count"] == 1
    assert data["results"][0]["memory"] == "remember this"
    assert data["results"][0]["score"] == 0.91
    assert data["results"][0]["created_at"] == "2026-10-22T00:00:00Z"
    filters = fake.search_calls[-1]["filters"]
    assert filters.query == "x"
    assert filters.rerank is False
    assert filters.top_k == 2
    assert filters.strategy_type == "semantic"
    assert filters.min_score == 0.7
    assert filters.actor_id == "u1"


@pytest.mark.asyncio
async def test_search_tool_normalizes_missing_created_at_to_empty_string():
    # FakeRecord defaults created_at to a timestamp; override to "" to model
    # records without a creation time. _search must coerce that to "".
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient(
        search_response=FakeSearchResponse(
            results=[FakeSearchResult("no-timestamp memory", 0.8, created_at="")],
        ),
    )
    provider._client = fake
    await provider.initialize(session_id="search-session")

    data = json.loads(
        await provider.handle_tool_call("external_memory_search", {"query": "x"})
    )
    assert data["results"][0]["created_at"] == ""


@pytest.mark.asyncio
async def test_search_tool_treats_null_top_k_as_default():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="search-session")

    output = await provider.handle_tool_call("external_memory_search", {"query": "x", "top_k": None})
    data = json.loads(output)

    assert data["count"] == 1
    assert fake.search_calls[-1]["filters"].top_k == 10


@pytest.mark.asyncio
async def test_search_tool_defaults_min_score_to_half_when_omitted_or_null():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="search-session")

    await provider.handle_tool_call("external_memory_search", {"query": "x"})
    assert fake.search_calls[-1]["filters"].min_score == 0.5

    await provider.handle_tool_call("external_memory_search", {"query": "x", "min_score": None})
    assert fake.search_calls[-1]["filters"].min_score == 0.5


@pytest.mark.asyncio
async def test_search_tool_passes_time_range_and_activation_filters():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", actor_id="u1")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="search-session")

    await provider.handle_tool_call(
        "external_memory_search",
        {"query": "x", "start_time": 1700000000000, "end_time": 1700086400000, "only_actived": True},
    )

    filters = fake.search_calls[-1]["filters"]
    assert filters.start_time == 1700000000000
    assert filters.end_time == 1700086400000
    assert filters.only_actived is True


@pytest.mark.asyncio
async def test_search_tool_omits_time_range_and_activation_filters_when_unset():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", actor_id="u1")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="search-session")

    await provider.handle_tool_call("external_memory_search", {"query": "x"})

    filters = fake.search_calls[-1]["filters"]
    assert filters.start_time is None
    assert filters.end_time is None
    assert filters.only_actived is False
    assert filters.rerank is False


@pytest.mark.asyncio
async def test_search_tool_uses_call_runtime_scope_over_initialized_scope():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(user_id="init-user", scope_id="init-scope", session_id="init-session")

    output = await provider.handle_tool_call(
        "external_memory_search",
        {
            "query": "x",
            "user_id": "call-user",
            "scope_id": "call-scope",
            "session_id": "call-session",
        },
    )
    data = json.loads(output)

    assert data["count"] == 1
    filters = fake.search_calls[-1]["filters"]
    assert filters.actor_id == "call-user"
    assert filters.assistant_id is None


@pytest.mark.asyncio
async def test_search_tool_rejects_unknown_tool_and_missing_query():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    await provider.initialize(session_id="tool-validation-session")

    assert "Unknown tool" in json.loads(await provider.handle_tool_call("other", {}))["error"]
    assert "query" in json.loads(await provider.handle_tool_call("external_memory_search", {}))["error"]


@pytest.mark.asyncio
async def test_search_tool_failure_returns_json_error():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    await provider.initialize(session_id="tool-failure-session")
    provider._client = FailingAgentArtsClient()

    data = json.loads(await provider.handle_tool_call("external_memory_search", {"query": "x"}))

    assert "search failed" in data["error"]


def test_tool_schema_and_prompt_are_backend_neutral():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    schemas = provider.get_tool_schemas()
    properties = schemas[0]["parameters"]["properties"]

    assert schemas[0]["name"] == "external_memory_search"
    assert "external memory" in schemas[0]["description"]
    assert "AgentArts" not in schemas[0]["description"]
    assert "agentarts" not in schemas[0]["description"]
    assert schemas[0]["parameters"]["required"] == ["query"]
    assert "session_id" not in properties
    assert "memory_type" not in properties
    assert "semantic" in properties["strategy_type"]["description"]
    assert "custom" in properties["strategy_type"]["description"]
    assert properties["strategy_type"]["enum"] == [
        "semantic",
        "summary",
        "user_preference",
        "episodic",
        "event",
        "custom",
    ]
    # Time-range / activation filters surfaced to the model.
    assert properties["start_time"]["type"] == "integer"
    assert "milliseconds" in properties["start_time"]["description"]
    assert properties["end_time"]["type"] == "integer"
    assert "milliseconds" in properties["end_time"]["description"]
    assert properties["only_actived"]["type"] == "boolean"
    assert "activated" in properties["only_actived"]["description"]

    prompt = provider.system_prompt_block()
    assert "External Memory" in prompt
    assert "external_memory_search" in prompt
    assert "AgentArts" not in prompt
    assert "agentarts" not in prompt


@pytest.mark.asyncio
async def test_sync_turn_creates_session_and_appends_messages():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", actor_id="u1", assistant_id="a1")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="sync-session")

    await provider.sync_turn("u-msg", "a-msg")

    assert fake.session_call["space_id"] == "space"
    assert fake.session_call["actor_id"] == "u1"
    assert fake.session_call["assistant_id"] == "a1"
    assert fake.message_call["space_id"] == "space"
    assert fake.message_call["session_id"] == "server-session-1"
    messages = fake.message_call["messages"]
    assert messages[0].role == "user"
    assert messages[0].content == "u-msg"
    assert messages[0].actor_id == "u1"
    assert messages[0].assistant_id == "a1"
    assert messages[1].role == "assistant"
    assert messages[1].content == "a-msg"


@pytest.mark.asyncio
async def test_sync_turn_uses_caller_session_id():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")

    await provider.sync_turn("u-msg", "a-msg", session_id="session-1")

    assert "id" not in fake.session_call
    assert fake.message_call["session_id"] == "server-session-2"


@pytest.mark.asyncio
async def test_sync_turn_reuses_memory_session_mapping_store_entry():
    mapping_store = InMemoryKVStore()
    await mapping_store.set("agentarts/session_mapping/session-1", "existing-memory-session")
    provider = AgentArtsMemoryProvider(
        api_key="k",
        space_id="space",
        session_mapping_store=mapping_store,
    )
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")

    await provider.sync_turn("u-msg", "a-msg", session_id="session-1")

    assert len(fake.session_calls) == 1
    assert fake.message_call["session_id"] == "existing-memory-session"


@pytest.mark.asyncio
async def test_sync_turn_records_server_assigned_memory_session_mapping():
    mapping_store = InMemoryKVStore()
    provider = AgentArtsMemoryProvider(
        api_key="k",
        space_id="space",
        session_mapping_store=mapping_store,
    )
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")

    await provider.sync_turn("u-msg", "a-msg", session_id="session-1")
    await provider.sync_turn("u-msg-2", "a-msg-2", session_id="session-1")
    stored_session_id = await mapping_store.get("agentarts/session_mapping/session-1")

    assert fake.session_calls[-1] == {"space_id": "space"}
    assert len(fake.session_calls) == 2
    assert stored_session_id == "server-session-2"
    assert fake.message_calls[-2]["session_id"] == "server-session-2"
    assert fake.message_calls[-1]["session_id"] == "server-session-2"


@pytest.mark.asyncio
async def test_sync_turn_decodes_bytes_memory_session_mapping():
    mapping_store = InMemoryKVStore()
    await mapping_store.set("agentarts/session_mapping/session-1", b"existing-memory-session")
    provider = AgentArtsMemoryProvider(
        api_key="k",
        space_id="space",
        session_mapping_store=mapping_store,
    )
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")

    await provider.sync_turn("u-msg", "a-msg", session_id="session-1")

    assert len(fake.session_calls) == 1
    assert fake.message_call["session_id"] == "existing-memory-session"


@pytest.mark.asyncio
async def test_default_mapping_store_reuses_runtime_session():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")

    await provider.sync_turn("u-msg-1", "a-msg-1", session_id="session-1")
    await provider.sync_turn("u-msg-2", "a-msg-2", session_id="session-1")

    assert len(fake.session_calls) == 2
    assert fake.message_calls[-2]["session_id"] == "server-session-2"
    assert fake.message_calls[-1]["session_id"] == "server-session-2"


@pytest.mark.asyncio
async def test_sync_turn_call_session_does_not_replace_initialized_default_session():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")
    init_agentarts_session_id = "server-session-1"

    await provider.sync_turn("u-msg-1", "a-msg-1", session_id="call-session")
    call_agentarts_session_id = fake.message_call["session_id"]
    await provider.sync_turn("u-msg-2", "a-msg-2")

    assert call_agentarts_session_id != init_agentarts_session_id
    assert fake.message_calls[-1]["session_id"] == init_agentarts_session_id


@pytest.mark.asyncio
async def test_sync_turn_empty_or_none_session_id_falls_back_to_initialized_session_id():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="init-session")
    init_agentarts_session_id = "server-session-1"

    await provider.sync_turn("u-msg-1", "a-msg-1", session_id="")
    await provider.sync_turn("u-msg-2", "a-msg-2", session_id=None)

    assert fake.message_calls[-2]["session_id"] == init_agentarts_session_id
    assert fake.message_calls[-1]["session_id"] == init_agentarts_session_id


@pytest.mark.asyncio
async def test_sync_turn_uses_initialized_runtime_ids_by_default():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(user_id="runtime-user", scope_id="runtime-scope", session_id="session-from-init")
    agentarts_session_id = "server-session-1"

    await provider.sync_turn("u-msg", "a-msg")

    assert agentarts_session_id != "session-from-init"
    assert fake.session_call["actor_id"] == "runtime-user"
    assert fake.session_call["assistant_id"] == "runtime-scope"
    assert fake.message_call["session_id"] == agentarts_session_id


@pytest.mark.asyncio
async def test_sync_failure_does_not_raise():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    await provider.initialize(session_id="sync-failure-session")
    provider._client = FailingAgentArtsClient()

    await provider.sync_turn("u", "a")


@pytest.mark.asyncio
async def test_shutdown_resets_state():
    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    await provider.initialize(session_id="shutdown-session")
    provider._client = FakeAgentArtsClient()

    await provider.shutdown()

    assert provider.is_initialized is False
    assert provider._client is None


@pytest.mark.asyncio
async def test_sync_turn_disabled_is_noop():
    """sync_turn_enabled=False：不上报、不建会话（会话日志流承担对话上传）。"""
    provider = AgentArtsMemoryProvider(
        api_key="k", space_id="space", actor_id="u1", assistant_id="a1", sync_turn_enabled=False
    )
    fake = FakeAgentArtsClient()
    provider._client = fake
    await provider.initialize(session_id="sync-session")
    session_call_after_init = dict(fake.session_call)
    assert fake.message_call is None

    await provider.sync_turn("u-msg", "a-msg")

    # initialize 的建会话调用不被回滚；sync_turn 不产生任何新调用
    assert fake.session_call == session_call_after_init
    assert fake.message_call is None



# ---------------------------------------------------------------- capability probing (PR #4844 review)


@pytest.mark.asyncio
async def test_search_tool_tolerates_old_sdk_dataclass_without_optional_fields(monkeypatch):
    """Old SDK (0.1.6): MemorySearchFilter lacks rerank/only_actived — search must not raise TypeError."""
    config_module = sys.modules["agentarts.sdk.memory.inner.config"]

    @dataclass
    class OldSdkFilter:
        query: str | None = None
        strategy_type: str | None = None
        actor_id: str | None = None
        start_time: int | None = None
        end_time: int | None = None
        top_k: int | None = None
        min_score: float | None = None

    monkeypatch.setattr(config_module, "MemorySearchFilter", OldSdkFilter)

    provider = AgentArtsMemoryProvider(api_key="k", space_id="space", actor_id="u1")
    fake = FakeAgentArtsClient()
    provider._client = fake

    data = json.loads(
        await provider.handle_tool_call(
            "external_memory_search",
            {"query": "x", "only_actived": True, "strategy_type": "semantic"},
        )
    )
    assert data["count"] == 1
    filters = fake.search_calls[-1]["filters"]
    assert isinstance(filters, OldSdkFilter)
    assert filters.query == "x"
    assert filters.actor_id == "u1"  # scope conditions always forwarded
    assert filters.strategy_type == "semantic"
    assert "rerank" not in vars(filters)  # capability-probed out (0.1.6 lacks the field)
    assert "only_actived" not in vars(filters)


@pytest.mark.asyncio
async def test_search_tool_probes_plain_class_constructor_capabilities(monkeypatch):
    """Non-dataclass filter (e.g. an OfficeAce-style fake): probe the constructor, not dataclasses.fields."""
    config_module = sys.modules["agentarts.sdk.memory.inner.config"]

    class PlainKwargsFilter:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setattr(config_module, "MemorySearchFilter", PlainKwargsFilter)

    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake

    await provider.handle_tool_call(
        "external_memory_search",
        {"query": "x", "only_actived": True, "user_id": "call-user", "start_time": 1},
    )
    kwargs = fake.search_calls[-1]["filters"].kwargs
    assert kwargs["query"] == "x"
    assert kwargs["only_actived"] is True  # **kwargs accepts options: pre-review passthrough behavior
    assert kwargs["rerank"] is False
    assert kwargs["start_time"] == 1  # **kwargs forwards probed optional names verbatim


@pytest.mark.asyncio
async def test_search_tool_opaque_signature_forwards_scope_conditions(monkeypatch):
    """Uninspectable constructor: scope/condition filters stay forwarded; only rerank/only_actived are gated."""
    config_module = sys.modules["agentarts.sdk.memory.inner.config"]

    class OpaqueFilter:
        # C-implemented or otherwise opaque __init__: inspect.signature raises ValueError.
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    import openjiuwen.core.memory.external.agentarts_memory_provider as provider_module

    real_signature = provider_module.inspect.signature

    def raising_signature(*_args, **_kwargs):
        raise ValueError("no signature found for builtin-type __init__")

    monkeypatch.setattr(provider_module.inspect, "signature", raising_signature)
    monkeypatch.setattr(config_module, "MemorySearchFilter", OpaqueFilter)

    provider = AgentArtsMemoryProvider(api_key="k", space_id="space")
    fake = FakeAgentArtsClient()
    provider._client = fake

    await provider.handle_tool_call(
        "external_memory_search",
        {
            "query": "x",
            "only_actived": True,
            "user_id": "call-user",
            "strategy_type": "semantic",
            "start_time": 1700000000000,
            "end_time": 1700086400000,
        },
    )
    kwargs = fake.search_calls[-1]["filters"].kwargs
    assert kwargs["query"] == "x"
    assert kwargs["actor_id"] == "call-user"  # scope preserved, never silently dropped
    assert kwargs["strategy_type"] == "semantic"
    assert kwargs["start_time"] == 1700000000000
    assert kwargs["end_time"] == 1700086400000
    assert kwargs["only_actived"] is True  # opaque path treated as supporting the options
    assert kwargs["rerank"] is False
    monkeypatch.setattr(provider_module.inspect, "signature", real_signature)
