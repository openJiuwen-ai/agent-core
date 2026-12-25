from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, UserMessage
from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
from openjiuwen.harness.personal_context import agent_support


class _FakeContext:
    def __init__(self, messages: list[BaseMessage]) -> None:
        self.messages = messages

    def get_messages(self) -> list[BaseMessage]:
        return list(self.messages)

    def pop_messages(self, size: int = 1) -> list[BaseMessage]:
        popped = self.messages[-size:]
        del self.messages[-size:]
        return popped


class _FakeModel:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeReactAgent:
    def __init__(self, events: list[tuple[str, Any]]) -> None:
        self._events = events
        self.agent_callback_manager = self
        self.registered_callbacks: list[tuple[AgentCallbackEvent, object]] = []
        self.unregistered_callbacks: list[tuple[AgentCallbackEvent, object]] = []
        self.final_request_check = None

    def set_final_request_check(self, check: object) -> None:
        self.final_request_check = check

    async def register_callback(
        self,
        event: AgentCallbackEvent,
        callback: object,
        priority: int = 100,
    ) -> None:
        self.registered_callbacks.append((event, callback))
        self._events.append(("register_callback", (event, callback, priority)))

    async def unregister(self, event: AgentCallbackEvent, callback: object) -> None:
        self.unregistered_callbacks.append((event, callback))
        self._events.append(("unregister_callback", (event, callback)))

    async def clear_session(self, session_id: str) -> None:
        self._events.append(("clear_session", session_id))


class _FakeAbilityManager:
    def __init__(self, events: list[tuple[str, Any]]) -> None:
        self._events = events

    def teardown_tools(self) -> None:
        self._events.append(("tool_teardown", None))


class _FakeAgent:
    def __init__(self, events: list[tuple[str, Any]], outputs: list[object]) -> None:
        self.card = object()
        self.react_agent = _FakeReactAgent(events)
        self.ability_manager = _FakeAbilityManager(events)
        self._events = events
        self._outputs = outputs
        self.invocations: list[tuple[object, object]] = []
        self.seeded_context: list[BaseMessage] | None = None
        self.context = _FakeContext([])

    @property
    def context_history(self) -> list[BaseMessage]:
        return self.context.messages

    @context_history.setter
    def context_history(self, messages: list[BaseMessage]) -> None:
        self.context.messages = messages

    async def create_new_context_engine(self, *, session_id: str, messages: list[BaseMessage]) -> str:
        self.seeded_context = list(messages)
        self.context_history = list(messages)
        self._events.append(("seed_context", (session_id, list(messages))))
        return session_id

    def get_current_context(self, *, session_id: str) -> list[BaseMessage]:
        self._events.append(("get_context", session_id))
        return list(self.context_history)

    def _get_context_or_error(self, *, session_id: str) -> _FakeContext:
        self._events.append(("get_context_object", session_id))
        return self.context

    async def invoke(self, request: object, *, session: object) -> object:
        self.invocations.append((request, session))
        self._events.append(("invoke", request))
        output = self._outputs.pop(0)
        if isinstance(output, BaseException):
            raise output
        query = request.get("query") if isinstance(request, dict) else ""
        if query:
            self.context_history.append(UserMessage(content=str(query)))
        if isinstance(output, AssistantMessage):
            self.context_history.append(output)
        return output


class _FakeSession:
    def __init__(self, session_id: str, events: list[tuple[str, Any]]) -> None:
        self.session_id = session_id
        self._events = events

    def get_session_id(self) -> str:
        return self.session_id

    async def pre_run(self, **_kwargs: object) -> None:
        self._events.append(("pre_run", self.session_id))


def _patch_agent_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    outputs_by_agent: list[list[object]],
    events: list[tuple[str, Any]],
    materialize_context_workspace: bool = False,
) -> dict[str, Any]:
    created: dict[str, Any] = {
        "agents": [],
        "sessions": [],
        "processor_rails": [],
        "security_rails": [],
        "resilience_rails": [],
        "configs": [],
        "context_workspaces": [],
    }

    def fake_create_deep_agent(model: object, **kwargs: object) -> _FakeAgent:
        events.append(("create_agent", kwargs))
        workspace = Path(cast(Any, kwargs["workspace"]).root_path)
        created["context_workspaces"].append(workspace)
        if materialize_context_workspace:
            (workspace / "context").mkdir(parents=True)
            (workspace / "context" / "offload.json").write_text("temporary original", encoding="utf-8")
        agent = _FakeAgent(events, outputs_by_agent.pop(0))
        created["agents"].append(agent)
        return agent

    def fake_create_session(*, session_id: str, card: object, close_stream_on_post_run: bool) -> _FakeSession:
        events.append(("create_session", (session_id, card, close_stream_on_post_run)))
        session = _FakeSession(session_id, events)
        created["sessions"].append(session)
        return session

    def fake_context_processor_rail(model_client: object, model_request: object) -> object:
        events.append(("context_processor_rail", (model_client, model_request)))

        class Rail:
            def uninit(self, agent: object) -> None:
                events.append(("context_processor_rail_uninit", agent))

        rail = Rail()
        created["processor_rails"].append(rail)
        return rail

    def fake_security_rail() -> object:
        events.append(("security_rail", None))

        class Rail:
            def uninit(self, agent: object) -> None:
                events.append(("security_rail_uninit", agent))

        rail = Rail()
        created["security_rails"].append(rail)
        return rail

    def fake_resilience_rail() -> object:
        events.append(("resilience_rail", None))

        class Rail:
            def uninit(self, agent: object) -> None:
                events.append(("resilience_rail_uninit", agent))

        rail = Rail()
        created["resilience_rails"].append(rail)
        return rail

    monkeypatch.setattr(agent_support, "Model", _FakeModel)
    monkeypatch.setattr(agent_support, "create_deep_agent", fake_create_deep_agent)
    monkeypatch.setattr(agent_support, "create_agent_session", fake_create_session)
    monkeypatch.setattr(agent_support, "SecurityRail", fake_security_rail)
    monkeypatch.setattr(agent_support, "ToolCallResilienceRail", fake_resilience_rail)
    monkeypatch.setattr(agent_support, "_make_context_processor_rail", fake_context_processor_rail)
    return created
