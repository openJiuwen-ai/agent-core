# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One scripted agent task gives the same result in Chat and Responses mode.

The task: the model calls a tool, the tool returns a picture, the model
answers. A real ReActAgent and the real model client run against the shared
fake server, on the plain call path and on the streaming path. Both modes must
make the same tool call, show the model the same conversation, give the same
answer, and never send the other protocol's keys.

MCP tests check that a Chat model receives a browser screenshot as an image.
Tool audio and files reach the model as notes or native parts, without base64
in tool text. The tests stub the MCP session through the client's private
``_session``. The last test checks where the agent retains a tool's PDF.
"""

from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from mcp.types import AudioContent, BlobResourceContents, CallToolResult, EmbeddedResource, ImageContent
from PIL import Image

from openjiuwen.core.context_engine.context_engine import ContextEngine
from openjiuwen.core.foundation.llm import AssistantMessage, Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_ATTACHMENTS_METADATA
from openjiuwen.core.foundation.tool import (
    LocalFunction,
    McpServerConfig,
    McpToolCard,
    StdioClient,
    ToolCard,
    make_tool_attachment,
    tool_output_with_attachments,
)
from openjiuwen.core.foundation.tool.base import EMPTY_SUCCESS_TEXT
from openjiuwen.core.foundation.tool.mcp.base import MCPTool
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.agents import react_agent
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.tools.browser_move.clients.stdio_client import BrowserMoveStdioClient
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import build_playwright_mcp_config
from tests.unit_tests.fixtures.fake_llm_servers import (  # noqa: F401  (fake_model_server is a fixture)
    FakeToolCall,
    fake_model_server,
)
from tests.unit_tests.fixtures.tiny_pdf import tiny_pdf

_SYSTEM_PROMPT = "You are a camera bot."
_QUERY = "Take a picture of a cat."
_IMAGE_URL = "data:image/png;base64,iVBORw0KGgo="
_ANSWER = "A cat sits on a mat."
_CAMERA_PARAMS = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}
_AUDIO_BASE64 = "UklGRiQAAABXQVZF"  # the start of a WAV file
_PDF_BASE64 = base64.b64encode(tiny_pdf("")).decode()  # a page with no text, as a scan has

# Top-level request keys that only one protocol uses.
_CHAT_ONLY_KEYS = frozenset(
    {"messages", "stream_options", "max_tokens", "max_completion_tokens", "reasoning_effort", "response_format"}
)
_RESPONSES_ONLY_KEYS = frozenset(
    {"input", "instructions", "store", "include", "max_output_tokens", "text", "previous_response_id"}
)
# Content part and input item types that only one protocol uses.
_CHAT_ONLY_TYPES = frozenset({"text", "image_url"})
_RESPONSES_ONLY_TYPES = frozenset(
    {"input_text", "input_image", "input_file", "output_text", "function_call", "function_call_output", "reasoning"}
)
# agent-core settings that must never reach a provider (with KV-cache affinity off).
_INTERNAL_KEYS = frozenset(
    {"api_mode", "context_window", "session_id", "parent_session_id", "agent_hint", "stream_events",
     "responses_items"}
)


@pytest_asyncio.fixture
async def runner():
    await Runner.start()
    yield
    await Runner.stop()


def _model(api_mode: Optional[str], api_base: str = "https://api.example.test/v1") -> Model:
    return Model(
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="mock-api-key",
            api_base=api_base,
            verify_ssl=False,
            api_mode=api_mode,
        ),
        ModelRequestConfig(model="gpt-test"),
    )


def _agent(agent_id: str, api_mode: Optional[str], api_base: Optional[str] = None, **config: Any) -> ReActAgent:
    agent = ReActAgent(card=AgentCard(id=agent_id))
    agent.configure(ReActAgentConfig(model_name="gpt-test", max_iterations=4, **config))
    agent.set_llm(_model(api_mode, api_base) if api_base else _model(api_mode))
    return agent


async def _answer(agent: ReActAgent, query: str, *, streaming: bool, conversation_id: str) -> str:
    if not streaming:
        result = await agent.invoke({"query": query}, session=None)
        return result["output"]
    frames = [frame async for frame in agent.stream({"query": query, "conversation_id": conversation_id})]
    return frames[-1].payload["output"]


def _conversation(body: dict[str, Any]) -> list[tuple]:
    """What the model is shown, written the same way for both protocols."""
    shown: list[tuple] = []

    def add_content(role: str, content: Any) -> None:
        if isinstance(content, str):
            if content:
                shown.append((role, content))
            return
        for part in content or []:
            if part["type"] in {"text", "input_text", "output_text"}:
                shown.append((role, part["text"]))
            elif part["type"] == "image_url":
                shown.append((role, "image", part["image_url"]["url"]))
            elif part["type"] == "input_image":
                shown.append((role, "image", part["image_url"]))

    if "messages" in body:
        for message in body["messages"]:
            if message["role"] == "tool":
                shown.append(("tool result", message["tool_call_id"], message["content"]))
                continue
            add_content(message["role"], message.get("content"))
            for call in message.get("tool_calls") or []:
                function = call["function"]
                shown.append(("tool call", call["id"], function["name"], json.loads(function["arguments"])))
        return shown

    add_content("system", body.get("instructions"))
    for item in body["input"]:
        if item.get("type") == "function_call":
            shown.append(("tool call", item["call_id"], item["name"], json.loads(item["arguments"])))
        elif item.get("type") == "function_call_output":
            shown.append(("tool result", item["call_id"], item["output"]))
        else:
            add_content(item["role"], item["content"])
    return shown


def _offered_tools(body: dict[str, Any]) -> tuple[list[tuple], Any]:
    """The tools the model is offered and the tool choice, the same way for both protocols."""
    tools = []
    for tool in body.get("tools") or []:
        function = tool.get("function", tool)  # Chat nests the definition; Responses does not
        tools.append((function["name"], function.get("description"), function.get("parameters")))
    return tools, body.get("tool_choice")


def _keys_and_types(value: Any, keys: set[str], types: set[str]) -> None:
    if isinstance(value, dict):
        keys.update(value)
        if isinstance(value.get("type"), str):
            types.add(value["type"])
        for item in value.values():
            _keys_and_types(item, keys, types)
    elif isinstance(value, list):
        for item in value:
            _keys_and_types(item, keys, types)


async def _run_camera_task(
    fake_model_server,
    api_mode: Optional[str],
    *,
    streaming: bool,
    tag: str = "",
    api_base: Optional[str] = None,
    image_url: str = _IMAGE_URL,
):
    pictures: list[str] = []

    def take_picture(label: str) -> ToolOutput:
        pictures.append(label)
        return ToolOutput(
            success=True,
            data={
                "content": f"Picture of {label} taken.",
                "multimodal": [{"type": "image", "source_path": "camera.png", "data_url": image_url}],
            },
        )

    suffix = f"{api_mode or 'chat'}_{'stream' if streaming else 'invoke'}{tag}"
    card = ToolCard(
        id=f"take_picture_{suffix}",
        name="take_picture",
        description="Take a picture of something.",
        input_params=_CAMERA_PARAMS,
    )
    agent = _agent(
        f"camera_agent_{suffix}", api_mode, api_base, prompt_template=[{"role": "system", "content": _SYSTEM_PROMPT}]
    )
    Runner.resource_mgr.add_tool(LocalFunction(card=card, func=take_picture), tag=agent.card.id)
    agent.ability_manager.add(card)
    fake_model_server.add_reply(tool_calls=[FakeToolCall(name="take_picture", arguments={"label": "cat"})])
    fake_model_server.add_reply(text=_ANSWER)
    try:
        answer = await _answer(agent, _QUERY, streaming=streaming, conversation_id=f"camera_{suffix}")
    finally:
        Runner.resource_mgr.remove_tool(card.id)
    return answer, pictures, [request.body for request in fake_model_server.requests]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["invoke", "stream"])
async def test_camera_task_is_the_same_in_chat_and_responses_mode(fake_model_server, runner, streaming):
    chat = await _run_camera_task(fake_model_server, None, streaming=streaming)
    fake_model_server.requests.clear()
    responses = await _run_camera_task(fake_model_server, "responses", streaming=streaming)

    chat_answer, chat_pictures, chat_bodies = chat
    responses_answer, responses_pictures, responses_bodies = responses
    assert chat_answer == responses_answer == _ANSWER
    assert chat_pictures == responses_pictures == ["cat"]
    assert [_conversation(body) for body in chat_bodies] == [_conversation(body) for body in responses_bodies]
    assert [_offered_tools(body) for body in chat_bodies] == [_offered_tools(body) for body in responses_bodies]
    camera_tool = ("take_picture", "Take a picture of something.", _CAMERA_PARAMS)
    assert _offered_tools(chat_bodies[0]) == ([camera_tool], "auto")
    assert _conversation(chat_bodies[-1]) == [
        ("system", _SYSTEM_PROMPT),
        ("user", _QUERY),
        ("tool call", "call_1", "take_picture", {"label": "cat"}),
        ("tool result", "call_1", "Picture of cat taken."),
        ("user", "Image loaded from tool: camera.png"),
        ("user", "image", _IMAGE_URL),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["invoke", "stream"])
@pytest.mark.parametrize(
    ("api_mode", "other_keys", "other_types"),
    [
        pytest.param(None, _RESPONSES_ONLY_KEYS, _RESPONSES_ONLY_TYPES, id="chat"),
        pytest.param("responses", _CHAT_ONLY_KEYS, _CHAT_ONLY_TYPES, id="responses"),
    ],
)
async def test_camera_task_sends_no_key_of_the_other_protocol(
    fake_model_server, runner, streaming, api_mode, other_keys, other_types,
):
    _, _, bodies = await _run_camera_task(fake_model_server, api_mode, streaming=streaming)

    assert len(bodies) == 2
    for body in bodies:
        nested_keys: set[str] = set()
        types: set[str] = set()
        _keys_and_types(body, nested_keys, types)
        assert not set(body) & other_keys
        assert not types & other_types
        assert not nested_keys & _INTERNAL_KEYS


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["invoke", "stream"])
@pytest.mark.parametrize(
    ("api_mode", "response_id", "provider_metadata", "saved_items"),
    [
        pytest.param(None, "chatcmpl-fake-{}", {}, [None, None], id="chat"),
        pytest.param("responses", "resp_fake_{}", {"status": "completed"}, [
            [{"type": "function_call", "call_id": "call_1", "name": "take_picture", "status": "completed"}],
            [{"type": "message", "role": "assistant", "status": "completed"}],
        ], id="responses"),
    ],
)
async def test_stored_replies_keep_what_the_model_returned(
    fake_model_server, runner, monkeypatch, streaming, api_mode, response_id, provider_metadata, saved_items,
):
    contexts = []
    create_context = ContextEngine.create_context

    async def keep_context(engine, *args, **kwargs):
        contexts.append(await create_context(engine, *args, **kwargs))
        return contexts[-1]

    monkeypatch.setattr(ContextEngine, "create_context", keep_context)
    # Its own agent: the history of an agent the other tests ran is still kept.
    await _run_camera_task(fake_model_server, api_mode, streaming=streaming, tag="_stored")

    replies = [message for message in contexts[-1].get_messages() if isinstance(message, AssistantMessage)]
    assert [(reply.response_id, reply.response_model) for reply in replies] == [
        (response_id.format(1), "gpt-test"), (response_id.format(2), "gpt-test"),
    ]
    assert [reply.provider_metadata for reply in replies] == [provider_metadata] * 2
    assert [reply.metadata.get("responses_items", {}).get("items") for reply in replies] == saved_items


_LOOKUP_PARAMS = {"type": "object", "properties": {"company": {"type": "string"}}, "required": ["company"]}
_PRICE_PARAMS = {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["invoke", "stream"])
async def test_tool_added_mid_task_is_announced_in_place(fake_model_server, runner, streaming):
    """A tool the task adds after round 1 is announced in the input; each request starts as the one before.

    On OpenAI's own host, where the item is documented: the top-level tools and the instructions stay
    the same, each request's input starts with the whole input of the one before, the announcement sits
    just before the reply it came with, and the model can call the new tool.
    """
    suffix = "stream" if streaming else "invoke"
    agent = ReActAgent(card=AgentCard(id=f"stock_agent_{suffix}"))
    agent.configure(ReActAgentConfig(
        model_name="gpt-test", max_iterations=4, prompt_template=[{"role": "system", "content": "You trade."}]
    ))
    agent.set_llm(Model(
        ModelClientConfig(
            client_provider="OpenAI", api_key="mock-api-key", api_base="https://api.openai.com/v1",
            verify_ssl=False, api_mode="responses",
        ),
        ModelRequestConfig(model="gpt-test"),
    ))
    prices: list[str] = []
    price_card = ToolCard(
        id=f"get_price_{suffix}", name="get_price", description="Latest price of a stock code.",
        input_params=_PRICE_PARAMS,
    )

    def get_price(code: str) -> str:
        prices.append(code)
        return "12.5"

    def lookup_code(company: str) -> str:
        # The task finds it needs another tool and adds it while it runs.
        Runner.resource_mgr.add_tool(LocalFunction(card=price_card, func=get_price), tag=agent.card.id)
        agent.ability_manager.add(price_card)
        return f"{company}-7731"

    lookup_card = ToolCard(
        id=f"lookup_code_{suffix}", name="lookup_code", description="Stock code of a company.",
        input_params=_LOOKUP_PARAMS,
    )
    Runner.resource_mgr.add_tool(LocalFunction(card=lookup_card, func=lookup_code), tag=agent.card.id)
    agent.ability_manager.add(lookup_card)
    fake_model_server.add_reply(tool_calls=[FakeToolCall(name="lookup_code", arguments={"company": "ACME"})])
    fake_model_server.add_reply(
        tool_calls=[FakeToolCall(name="get_price", arguments={"code": "ACME-7731"}, call_id="call_2")]
    )
    fake_model_server.add_reply(text="ACME-7731 trades at 12.5.")
    try:
        answer = await _answer(
            agent, "Find the stock code of ACME, then its price.",
            streaming=streaming, conversation_id=f"stock_{suffix}",
        )
    finally:
        Runner.resource_mgr.remove_tool([lookup_card.id, price_card.id])

    first, second, third = [request.body for request in fake_model_server.requests]
    assert (answer, prices) == ("ACME-7731 trades at 12.5.", ["ACME-7731"])
    assert [tool["name"] for tool in first["tools"]] == ["lookup_code"]
    assert second["tools"] == third["tools"] == first["tools"]
    assert second["instructions"] == third["instructions"] == first["instructions"]
    assert second["input"][:len(first["input"])] == first["input"]
    assert third["input"][:len(second["input"])] == second["input"]
    announcement = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [{"type": "function", "name": "get_price", "description": "Latest price of a stock code.",
                   "parameters": _PRICE_PARAMS}],
    }
    assert second["input"][-1] == announcement
    # In the third request it stays where it was, just before reply 2's call to the new tool.
    position = len(second["input"]) - 1
    assert third["input"][position] == announcement
    reply_call = third["input"][position + 1]
    assert (reply_call["type"], reply_call["name"]) == ("function_call", "get_price")


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["invoke", "stream"])
async def test_camera_task_puts_the_picture_inside_its_call_output_on_openai(
    fake_model_server, runner, monkeypatch, streaming,
):
    contexts = []
    create_context = ContextEngine.create_context

    async def keep_context(engine, *args, **kwargs):
        contexts.append(await create_context(engine, *args, **kwargs))
        return contexts[-1]

    monkeypatch.setattr(ContextEngine, "create_context", keep_context)
    picture = Image.new("RGB", (32, 16), (10, 120, 200))
    buffer = io.BytesIO()
    picture.save(buffer, format="PNG")
    image_url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()

    answer, _, bodies = await _run_camera_task(
        fake_model_server, "responses", streaming=streaming, tag="_openai",
        api_base="https://api.openai.com/v1", image_url=image_url,
    )

    assert answer == _ANSWER
    assert _conversation(bodies[-1])[-1] == ("tool result", "call_1", [
        {"type": "input_text", "text": "Picture of cat taken."},
        {"type": "input_text", "text": "Image loaded from tool: camera.png"},
        {"type": "input_image", "image_url": image_url},
    ])
    stored = contexts[-1].get_messages()
    assert [message.role for message in stored[-3:]] == ["tool", "user", "assistant"]
    assert stored[-2].content[-1] == {"type": "image_url", "image_url": {"url": image_url}}


@pytest.mark.asyncio
async def test_browser_screenshot_reaches_chat_as_an_image(fake_model_server, runner):
    # The browser agent's Playwright config asks for image content, so the
    # browser client keeps the screenshot: the tool result says an image is
    # attached, and the image follows it in the next Chat request.
    config = build_playwright_mcp_config()
    client = BrowserMoveStdioClient(config)
    screenshot = CallToolResult(content=[ImageContent(type="image", data="iVBORw0KGgo=", mimeType="image/png")])
    client._session = SimpleNamespace(call_tool=AsyncMock(return_value=screenshot))
    card = McpToolCard(
        id="browser_take_screenshot_image",
        name="browser_take_screenshot",
        server_name=config.server_name,
        description="Take a screenshot of the page.",
        input_params={"type": "object", "properties": {}},
    )
    agent = _agent("browser_screenshot_agent", None)
    Runner.resource_mgr.add_tool(MCPTool(client, card), tag=agent.card.id)
    agent.ability_manager.add(card)
    fake_model_server.add_reply(tool_calls=[FakeToolCall(name="browser_take_screenshot")])
    fake_model_server.add_reply(text="The page shows a cat.")
    try:
        await _answer(agent, "What does the page show?", streaming=False, conversation_id="browser_screenshot")
    finally:
        Runner.resource_mgr.remove_tool(card.id)

    last_request = fake_model_server.requests[-1].body
    assert _conversation(last_request)[-3:] == [
        ("tool result", "call_1", "1 image(s) attached as multimodal input."),
        ("user", "Image loaded from mcp: browser_take_screenshot"),
        ("user", "image", _IMAGE_URL),
    ]


_AUDIO_NOTE = "[Audio fetch_files.wav (audio/wav) not attached: this model can't take audio here.]"
_FILE_NOTE = (
    "[File report.pdf (application/pdf) not attached: this model can't take files here, and it has no text to show.]"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_mode", "api_base", "expected"),
    [
        pytest.param(None, None, f"{EMPTY_SUCCESS_TEXT}\n\n{_AUDIO_NOTE}\n\n{_FILE_NOTE}", id="chat"),
        pytest.param("responses", "https://api.openai.com/v1", [
            {"type": "input_text", "text": f"{EMPTY_SUCCESS_TEXT}\n\n{_AUDIO_NOTE}"},
            {"type": "input_text", "text": "File loaded from mcp: file:///report.pdf"},
            {"type": "input_file", "filename": "report.pdf", "file_data": f"data:application/pdf;base64,{_PDF_BASE64}"},
        ], id="responses_openai"),
    ],
)
async def test_mcp_audio_and_file_reach_the_model_as_a_note_or_the_file(
    fake_model_server, runner, api_mode, api_base, expected,
):
    # Audio becomes a note everywhere; the PDF (a page with no text) a note, or the file itself
    # where the provider takes files in tool results. No base64 data reaches the tool text.
    client = StdioClient(
        McpServerConfig(
            server_id="recorder", server_name="recorder", server_path="stdio://recorder", client_type="stdio",
        )
    )
    files = CallToolResult(
        content=[
            AudioContent(type="audio", data=_AUDIO_BASE64, mimeType="audio/wav"),
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(uri="file:///report.pdf", mimeType="application/pdf", blob=_PDF_BASE64),
            ),
        ]
    )
    client._session = SimpleNamespace(call_tool=AsyncMock(return_value=files))
    card = McpToolCard(
        id=f"recorder_fetch_files_{api_mode or 'chat'}",
        name="fetch_files",
        server_name="recorder",
        description="Fetch a recording and a report.",
        input_params={"type": "object", "properties": {}},
    )
    agent = _agent(f"mcp_files_agent_{api_mode or 'chat'}", api_mode, api_base)
    Runner.resource_mgr.add_tool(MCPTool(client, card), tag=agent.card.id)
    agent.ability_manager.add(card)
    fake_model_server.add_reply(tool_calls=[FakeToolCall(name="fetch_files")])
    fake_model_server.add_reply(text="I cannot open these.")
    try:
        await _answer(
            agent, "Fetch the recording and the report.", streaming=False, conversation_id=f"mcp_files_{api_mode}"
        )
    finally:
        Runner.resource_mgr.remove_tool(card.id)

    last_request = fake_model_server.requests[-1].body
    assert _conversation(last_request)[-1] == ("tool result", "call_1", expected)
    assert _AUDIO_BASE64 not in json.dumps(last_request)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_mode", "api_base", "kept"),
    [
        pytest.param(None, None, False, id="chat"),
        pytest.param("responses", "https://api.deepseek.com", False, id="responses_without_files"),
        pytest.param("responses", "https://api.openai.com/v1", True, id="responses_openai"),
    ],
)
async def test_a_tool_pdf_is_kept_only_where_the_model_sends_it(
    fake_model_server, runner, monkeypatch, api_mode, api_base, kept,
):
    # Kept nowhere else, its base64 can't reach compaction fingerprints, offload files or saved
    # sessions. Where it is kept, every later request still sends it natively.
    pdf = base64.b64encode(tiny_pdf("The code is K7")).decode()
    stored = []
    add_tool_attachments = react_agent.add_tool_attachments

    def recording(tool_message, tool_result, **kwargs):
        add_tool_attachments(tool_message, tool_result, **kwargs)
        stored.append(tool_message)

    def fetch_report() -> Any:
        report = make_tool_attachment(pdf, source="reports", source_path="q3.pdf")
        return tool_output_with_attachments("Report fetched.", [report])

    monkeypatch.setattr(react_agent, "add_tool_attachments", recording)
    suffix = api_base.split("/")[2].replace(".", "_") if api_base else "chat"
    card = ToolCard(id=f"fetch_report_{suffix}", name="fetch_report", description="Fetch the report.",
                    input_params={"type": "object", "properties": {}})
    agent = _agent(f"kept_files_agent_{suffix}", api_mode, api_base)
    Runner.resource_mgr.add_tool(LocalFunction(card=card, func=fetch_report), tag=agent.card.id)
    agent.ability_manager.add(card)
    fake_model_server.add_reply(tool_calls=[FakeToolCall(name="fetch_report", call_id="call_1")])
    fake_model_server.add_reply(tool_calls=[FakeToolCall(name="fetch_report", call_id="call_2")])
    fake_model_server.add_reply(text="The code is K7.")
    try:
        await _answer(agent, "Read the report twice.", streaming=False, conversation_id=f"kept_files_{suffix}")
    finally:
        Runner.resource_mgr.remove_tool(card.id)

    assert [OPENJIUWEN_TOOL_ATTACHMENTS_METADATA in message.metadata for message in stored] == [kept, kept]
    first_result = next(item for item in _conversation(fake_model_server.requests[-1].body) if item[:2] == (
        "tool result", "call_1"))
    if kept:
        assert first_result[2][-1] == {
            "type": "input_file", "filename": "q3.pdf", "file_data": f"data:application/pdf;base64,{pdf}",
        }
    else:
        assert "shown as its text" in str(first_result[2])
        assert pdf not in json.dumps([request.body for request in fake_model_server.requests])
