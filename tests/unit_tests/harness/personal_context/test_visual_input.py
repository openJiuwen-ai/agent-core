"""Visual preparation keeps text, cursor outcomes, and image evidence separate."""

import asyncio
import base64
import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from openjiuwen.core.foundation.llm import AssistantMessage, ModelClientConfig, ModelRequestConfig
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context import visual_input as visual
from openjiuwen.harness.personal_context.visual_assets import visual_run_root
from openjiuwen.harness.schema.config import VisionModelConfig


def _config(profile="balanced", *, native=True, auxiliary=False, mode="auto"):
    return PersonalContextConfig(
        strategy_profile=profile, fetch_services=(), vision_mode=mode, native_image_support=native,
        model_client=ModelClientConfig(client_provider="OpenAI", api_key="test", api_base="https://example.test/v1"),
        model_request=ModelRequestConfig(model="organizer"),
        vision_model_config=VisionModelConfig(
            api_key="test", base_url="https://example.test/v1", model="vision",
        ) if auxiliary else None,
    )


def _item(tmp_path, *, logical_id="article", text="本文说明了测试系统。", image=True):
    images = ()
    if image:
        root = visual_run_root(tmp_path, "source", "run-1")
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{logical_id}.png"
        Image.new("RGB", (8, 8), "blue").save(path)
        images = ({"id": "figure-1", "path": str(path), "mime_type": "image/png", "page": 3},)
    return RawChangeItem(
        logical_id=logical_id, revision_id="revision", operation="upsert", original_ref="https://example.test/article",
        title="Title", content=text + "\n![图](figure-1)" if image else text,
        text_content=text if image else None, images=images,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode,api_key", [("api_key", "original-key"), ("custom_headers", ""), ("none", "")])
@pytest.mark.parametrize("verify_ssl", [True, False])
async def test_auxiliary_preserves_configured_connection_on_actual_image_request(monkeypatch, auth_mode, api_key, verify_ssl):
    from openjiuwen.core.common.security.ssl_utils import SslUtils
    from openjiuwen.core.common.security.url_utils import UrlUtils
    from openjiuwen.core.foundation.llm import UserMessage

    requests, clients, options, certificates = [], [], [], []
    client_type = httpx.AsyncClient
    sentinel_context = object()

    def ssl_context(cert):
        certificates.append(cert)
        return sentinel_context

    monkeypatch.setattr(SslUtils, "create_strict_ssl_context", ssl_context)
    monkeypatch.setattr(UrlUtils, "get_global_proxy_url", lambda _url: None)

    def handle(request):
        requests.append(request)
        assert json.loads(request.content)["messages"][0]["content"][1]["type"] == "image_url"
        return httpx.Response(200, json={
            "id": "visual-reply", "object": "chat.completion", "created": 1, "model": "vision",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "17 kPa"}, "finish_reason": "stop"}],
        })

    class ImageClient(client_type):
        def __init__(self, **kwargs):
            options.append(dict(kwargs))
            kwargs["verify"] = False
            super().__init__(transport=httpx.MockTransport(handle), **kwargs)
            clients.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", ImageClient)
    original = _config(native=False, auxiliary=True).model_dump()
    original["vision_model_config"].update(api_key=api_key, base_url=" https://example.test/v1/chat/completions/ ")
    original["vision_model_client"] = {
        "client_provider": "OpenAI", "api_key": api_key, "auth_mode": auth_mode,
        "api_base": " https://example.test/v1/chat/completions/ ", "verify_ssl": verify_ssl, "ssl_cert": "ca.pem",
        "custom_headers": {"X-Workspace": "configured-workspace", "authorization": "untrusted-override", "Host": "wrong.test"},
    }
    config = PersonalContextConfig.from_dict(original)
    model = visual._model(config, auxiliary=True)
    assert model.model_client_config.custom_headers == config.vision_model_client.custom_headers
    assert model.model_client_config.timeout <= visual._REQUEST_SECONDS
    assert not model.model_client_config.use_shared_llm_http_client
    assert model.model_client_config.max_retries == 0
    response = await model.invoke(messages=[UserMessage(content=[
        {"type": "text", "text": "Read the measurement"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,test"}},
    ])])
    assert response.content == "17 kPa"
    assert str(requests[0].url) == "https://example.test/v1/chat/completions"
    assert requests[0].headers["X-Workspace"] == "configured-workspace"
    assert requests[0].headers["Host"] == "example.test"
    assert requests[0].headers.get("Authorization") == ("Bearer original-key" if api_key else None)
    assert options[0]["verify"] is (sentinel_context if verify_ssl else False)
    assert certificates == (["ca.pem"] if verify_ssl else [])
    assert all(client.is_closed for client in clients)
    assert config.vision_model_client.timeout == 360


def test_auxiliary_client_requires_matching_tool_configuration():
    from openjiuwen.core.common.exception.errors import BaseError

    value = _config(native=False, auxiliary=True).model_dump()
    value["vision_model_client"] = {
        "client_provider": "OpenAI", "api_key": "other-key", "api_base": "https://example.test/v1",
    }
    with pytest.raises(BaseError):
        PersonalContextConfig.from_dict(value)


def _prepare(tmp_path, items, config):
    return asyncio.run(visual.prepare_visual_batch(
        FetchBatch(batch_id="batch-1", items=tuple(items)), config=config,
        home=tmp_path, service_id="source", run_id="run-1",
    ))


@pytest.mark.parametrize("profile,mode,native", [("rules", "auto", True), ("balanced", "off", True),
                                                    ("balanced", "auto", False)])
def test_no_vision_keeps_text_and_skips_image_only(tmp_path, monkeypatch, profile, mode, native):
    monkeypatch.setattr(visual, "_model", lambda *_a, **_k: pytest.fail("model must not be created"))
    mixed = _item(tmp_path)
    result, stats = _prepare(tmp_path, [mixed, _item(tmp_path, logical_id="pure", text="")],
                             _config(profile, native=native, mode=mode))
    assert result.success_offsets == (0,)
    assert result.skipped_offsets == (1,)
    assert result.items[0].visual_text == mixed.text_content
    assert result.items[0].content == mixed.content
    assert stats["images_skipped"] == 2
    assert stats["images_failed"] == 0


@pytest.mark.parametrize("supported", [True, False, None])
def test_unknown_native_capability_reuses_probe_only_for_image_input(tmp_path, monkeypatch, supported):
    from openjiuwen.harness import image_modality_probe

    probes = []
    model = object()

    async def probe(selected):
        probes.append(selected)
        return supported

    async def read(*_args, **_kwargs):
        return "图中上限为17 kPa。"

    monkeypatch.setattr(image_modality_probe, "probe_image_support", probe)
    monkeypatch.setattr(visual, "_model", lambda *_a, **_k: model)
    monkeypatch.setattr(visual, "_read_image", read)
    config = _config(native=None)
    _prepare(tmp_path, [_item(tmp_path, image=False)], config)
    assert not probes
    batch, stats = _prepare(tmp_path, [_item(tmp_path, text="")], config)
    assert probes == [model]
    assert stats["images_succeeded"] == int(supported is True)
    assert bool(batch.items) is (supported is True)
    assert batch.skipped_offsets == (() if supported is True else (0,))


def test_native_model_gets_image_and_facts_enter_body(tmp_path, monkeypatch):
    calls = []

    async def invoke(*, messages):
        calls.append(messages)
        return SimpleNamespace(content="图中箭头表示只有校验通过才能发布。", usage_metadata={
            "input_tokens": 23, "output_tokens": 12,
        })

    monkeypatch.setattr(visual, "_model", lambda _config, *, auxiliary=False, model_factory=None: (
        pytest.fail("native model must take priority") if auxiliary else SimpleNamespace(invoke=invoke)
    ))
    original = _item(tmp_path)
    result, stats = _prepare(tmp_path, [original], _config(auxiliary=True))
    assert calls[0][0].content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "只有校验通过才能发布" in result.items[0].visual_text
    assert "第3页" in result.items[0].visual_text
    assert result.items[0].content == original.content
    assert result.items[0].raw_snapshot is None
    assert not result.items[0].images
    assert stats["usage"] == {"input_tokens": 23, "output_tokens": 12, "unknown_calls": 0}


def test_auxiliary_uses_vqa_once_without_ocr_duplication(tmp_path, monkeypatch):
    calls = []

    async def invoke(*, messages):
        calls.append(messages)
        return SimpleNamespace(content="柱状图数值为17。", usage_metadata=None)

    def model(_config, *, auxiliary=False, model_factory=None):
        assert auxiliary
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(visual, "_model", model)
    result, stats = _prepare(tmp_path, [_item(tmp_path, text="")], _config(native=False, auxiliary=True))
    assert len(calls) == 1
    assert "数值为17" in result.items[0].visual_text
    assert stats["usage"]["unknown_calls"] == 1


@pytest.mark.parametrize("failure", [RuntimeError, TimeoutError])
def test_failures_preserve_text_but_do_not_succeed_image_only(tmp_path, monkeypatch, failure):
    async def fail(*_a, **_k):
        raise failure("network failure with private detail")

    monkeypatch.setattr(visual, "_read_image", fail)
    result, stats = _prepare(tmp_path, [_item(tmp_path), _item(tmp_path, logical_id="pure", text="")], _config())
    assert result.success_offsets == (0,)
    assert result.items[0].visual_text == "本文说明了测试系统。"
    assert result.failures[0]["offset"] == 1
    assert "private detail" not in str(result)
    assert stats["images_failed"] == 2
    assert stats["text_succeeded_image_failed_items"] == 0
    assert stats["_text_image_failed_ids"] == [result.items[0].logical_id]


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("content", [
    '![chart](missing.png)',
    '[![chart](missing.png)](https://example.test/article)',
    '<picture><source srcset="missing.png"><img src="missing.png"></picture>',
])
def test_image_only_without_explicit_text_is_not_success(tmp_path, monkeypatch, native, content):
    async def fail(*_args, **_kwargs):
        raise ValueError("image unavailable")

    monkeypatch.setattr(visual, "_read_image", fail)
    item = _item(tmp_path, text="").model_copy(update={"content": content, "text_content": None})
    result, stats = _prepare(tmp_path, [item], _config(native=native))
    assert not result.items
    assert not result.success_offsets
    assert stats["text_succeeded_image_failed_items"] == 0
    if native:
        assert result.failures[0]["offset"] == 0
    else:
        assert result.skipped_offsets == (0,)


def test_visual_facts_cannot_discard_text_near_existing_size_limit(tmp_path, monkeypatch):
    async def read(*_args, **_kwargs):
        return "visual fact " * 20

    monkeypatch.setattr(visual, "_read_image", read)
    item = _item(tmp_path, text="a" * 1_999_980)
    result, stats = _prepare(tmp_path, [item], _config())
    assert result.items[0].visual_text == item.text_content
    assert result.items[0].content == item.content
    assert stats["images_failed"] == 1
    assert stats["text_succeeded_image_failed_items"] == 0
    assert stats["_text_image_failed_ids"] == [item.logical_id]


def test_cancel_propagates_without_partial_batch(tmp_path, monkeypatch):
    async def cancelled(*_a, **_k):
        raise asyncio.CancelledError

    monkeypatch.setattr(visual, "_read_image", cancelled)
    with pytest.raises(asyncio.CancelledError):
        _prepare(tmp_path, [_item(tmp_path)], _config())


def test_plain_text_batch_does_not_touch_models_or_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(visual, "read_visual_asset", lambda *_a, **_k: pytest.fail("no image read"))
    original = FetchBatch(batch_id="batch-1", items=(_item(tmp_path, image=False),))
    result, stats = asyncio.run(visual.prepare_visual_batch(
        original, config=_config(), home=tmp_path, service_id="source", run_id="run-1",
    ))
    assert result is original
    assert stats["images_total"] == 0
    assert not (tmp_path / "state").exists()


def test_outside_asset_is_failed_before_model_call(tmp_path, monkeypatch):
    item = _item(tmp_path)
    outside = tmp_path / "secret.png"
    Image.new("RGB", (8, 8)).save(outside)
    item = item.model_copy(update={"images": ({**item.images[0], "path": str(outside)},)})
    monkeypatch.setattr(visual, "_model", lambda *_a, **_k: pytest.fail("must reject outside path first"))
    result, stats = _prepare(tmp_path, [item], _config())
    assert result.items[0].visual_text == item.text_content
    assert stats["images_failed"] == 1


def test_image_output_cannot_reintroduce_embeds(tmp_path, monkeypatch):
    async def invoke(*, messages):
        return SimpleNamespace(content="![image](https://example.test/a.png)", usage_metadata=None)

    monkeypatch.setattr(visual, "_model", lambda *_a, **_k: SimpleNamespace(invoke=invoke))
    result, stats = _prepare(tmp_path, [_item(tmp_path, text="")], _config())
    assert not result.items
    assert len(result.failures) == 1
    assert stats["images_failed"] == 1


def test_model_clients_are_request_owned_without_forcing_a_protocol():
    model = visual._model(_config(native=False, auxiliary=True), auxiliary=True)
    assert not model.model_client_config.use_shared_llm_http_client
    assert model.model_client_config.api_mode is None
    assert model.model_client_config.timeout == visual._REQUEST_SECONDS


@pytest.mark.parametrize("native", [True, False])
def test_visual_request_uses_host_factory_and_counts_usage_once(tmp_path, monkeypatch, native):
    from openjiuwen.core.foundation.llm import Model, model as model_module
    from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
    from openjiuwen.core.runner.callback.events import LLMCallEvents
    from openjiuwen.core.runner.callback.utils import trigger
    from openjiuwen.harness.personal_context._run_token_usage import run_usage_scope, summarize_run_usage

    calls, built = [], []

    async def invoke(**kwargs):
        calls.append(kwargs)
        usage = UsageMetadata(input_tokens=20, output_tokens=7, total_tokens=27)
        await trigger(LLMCallEvents.LLM_OUTPUT, usage=usage)
        return AssistantMessage(content="图中压力上限为17 kPa。", usage_metadata=usage)

    monkeypatch.setattr(model_module, "create_model_client", lambda **_: SimpleNamespace(invoke=invoke, stream=None))

    def factory(*, model_client_config, model_config):
        built.append((model_client_config, model_config))
        return Model(model_client_config=model_client_config, model_config=model_config)

    value = _config(native=native).model_dump()
    value["model_client"].update(api_mode="responses", custom_headers={"X-Tenant": "configured"})
    value["model_request"]["temperature"] = 0.2
    if not native:
        value["vision_model_client"] = dict(value["model_client"])
        value["vision_model_request"] = {"model": "auxiliary", "temperature": 0.1, "extra_body": {"enabled": True}}
    config = PersonalContextConfig.from_dict(value)
    meter = {}
    with run_usage_scope(meter):
        result, stats = asyncio.run(visual.prepare_visual_batch(
            FetchBatch(batch_id="batch-1", items=(_item(tmp_path, text=""),)), config=config,
            home=tmp_path, service_id="source", run_id="run-1", model_factory=factory,
        ))
    assert result.items and "17 kPa" in result.items[0].visual_text
    assert len(built) == len(calls) == 1
    client, request = built[0]
    assert client.api_mode.value == "responses"
    assert client.custom_headers == {"X-Tenant": "configured"}
    assert request == (config.model_request if native else config.vision_model_request)
    assert calls[0]["messages"][0].content[1]["type"] == "image_url"
    summary, phases = summarize_run_usage(meter)
    assert summary == {"total_tokens": 27, "has_estimate": False, "incomplete": False}
    assert phases[0]["phase"] == "vision" and phases[0]["actual_tokens"] == 27
    assert stats["usage"]["input_tokens"] == 20


@pytest.mark.parametrize("configured,expected", [(12.0, 12.0), (60.0, 60.0), (120.0, 60.0)])
def test_native_visual_client_preserves_shorter_timeout_and_caps_long_requests(configured, expected):
    config = _config()
    config = config.model_copy(update={"model_client": config.model_client.model_copy(update={"timeout": configured})})
    assert visual._model(config).model_client_config.timeout == expected


@pytest.mark.asyncio
async def test_visual_cleanup_continues_after_each_owned_resource_times_out(monkeypatch):
    from openjiuwen.harness.personal_context import agent_support

    closed = []

    async def slow(*_args):
        try:
            raise TimeoutError("controlled cleanup failure")
        finally:
            closed.append(True)

    monkeypatch.setattr(agent_support, "_unregister_agent_callbacks", slow)
    monkeypatch.setattr(agent_support, "_clear_agent_session", slow)
    agent = SimpleNamespace(unregister_rail=slow, ability_manager=SimpleNamespace(teardown_tools=slow))
    await agent_support._cleanup_runtime(agent, [object()], "session", [], None, step_timeout=0.5)
    assert len(closed) == 4


@pytest.mark.asyncio
async def test_visual_agents_release_their_callback_namespaces(tmp_path, monkeypatch):
    from openjiuwen.core.foundation.llm import Model
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.personal_context import agent_support

    namespaces = []
    create_agent = agent_support.create_deep_agent

    def capture(*args, **kwargs):
        agent = create_agent(*args, **kwargs)
        namespaces.extend([agent.agent_callback_manager.event_namespace,
                           agent.react_agent.agent_callback_manager.event_namespace])
        return agent

    async def invoke(self, messages, **kwargs):
        return AssistantMessage(content="The visible value is 17 kPa.")

    monkeypatch.setattr(agent_support, "create_deep_agent", capture)
    monkeypatch.setattr(Model, "invoke", invoke)
    config = _config("agent")
    model = Model(model_client_config=config.model_client, model_config=config.model_request)
    await Runner.start()
    try:
        for _ in range(3):
            answer = await agent_support.run_personal_context_visual_agent(
                model=model, sandbox=tmp_path, tools=[], query="Read image", native_images=False,
                record_usage=lambda _: None,
            )
            assert "17 kPa" in answer
            assert not any(callbacks for event, callbacks in Runner.callback_framework.callbacks.items()
                           if any(namespace in event for namespace in namespaces))
    finally:
        await Runner.stop()


def test_native_agent_image_read_does_not_block_ordinary_executor(tmp_path, monkeypatch):
    import aiofiles.threadpool
    from openjiuwen.harness.personal_context import agent_support

    item = _item(tmp_path)
    second_reads = []
    original_open = aiofiles.threadpool.sync_open

    def blocked_open(path, *args, **kwargs):
        if str(path) == item.images[0]["path"]:
            second_reads.append(threading.current_thread().name)
            raise AssertionError("image reading must not use the ordinary executor")
        return original_open(path, *args, **kwargs)

    async def read_with_tool(*, tools, **_kwargs):
        result = await tools[0].invoke({"file_path": item.images[0]["path"]})
        assert result.success
        return "The measured value is 17 kPa."

    async def run():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        async with asyncio.timeout(5):
            result, stats = await visual.prepare_visual_batch(
                FetchBatch(batch_id="batch-1", items=(item,)), config=_config("agent"),
                home=tmp_path, service_id="source", run_id="run-1",
            )
            assert await asyncio.to_thread(lambda: "ordinary task") == "ordinary task"
            assert stats["images_succeeded"] == 1
            assert "17 kPa" in result.items[0].visual_text
            assert second_reads == []

    monkeypatch.setattr(aiofiles.threadpool, "sync_open", blocked_open)
    monkeypatch.setattr(visual, "_model", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(agent_support, "run_personal_context_visual_agent", read_with_tool)
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [True, False])
async def test_actual_agent_loop_reads_registered_image_and_preserves_tool_pairs(tmp_path, monkeypatch, native):
    from openjiuwen.core.foundation.llm import ToolCall, ToolMessage, UserMessage
    from openjiuwen.core.foundation.llm.model import Model
    from openjiuwen.core.runner import Runner

    item = _item(tmp_path, text="")
    expected_image_url = "data:image/png;base64," + base64.b64encode(
        Path(item.images[0]["path"]).read_bytes()
    ).decode("ascii")
    calls = []
    errors = []
    original_read = visual._read_image

    async def read_with_diagnostics(*args, **kwargs):
        try:
            return await original_read(*args, **kwargs)
        except Exception as exc:
            errors.append(repr(exc))
            raise

    monkeypatch.setattr(visual, "_read_image", read_with_diagnostics)

    async def invoke(self, messages, **_kwargs):
        calls.append((self.model_config.model_name, copy.deepcopy(messages)))
        if self.model_config.model_name == "vision":
            assert isinstance(messages[0].content, list)
            return AssistantMessage(content="The measured value is 17 kPa.")
        has_tool_result = any(isinstance(message, ToolMessage) for message in messages)
        if not has_tool_result:
            name = "read_file" if native else "visual_question_answering"
            arguments = {"file_path": item.images[0]["path"]} if native else {
                "image_path_or_url": item.images[0]["path"], "question": "Read this measurement",
                "include_ocr": False,
            }
            return AssistantMessage(content="", tool_calls=[ToolCall(
                id="read-1", type="function", name=name, arguments=json.dumps(arguments),
            )])
        return AssistantMessage(content="The measured value is 17 kPa.")

    monkeypatch.setattr(Model, "invoke", invoke)
    await Runner.start()
    try:
        result, stats = await visual.prepare_visual_batch(
            FetchBatch(batch_id="batch-1", items=(item,)), config=_config("agent", native=native, auxiliary=True),
            home=tmp_path, service_id="source", run_id="run-1",
        )
    finally:
        await Runner.stop()
    assert stats["images_succeeded"] == 1, (stats, errors, [
        message.content for _name, messages in calls for message in messages if isinstance(message, ToolMessage)
    ])
    assert "17 kPa" in result.items[0].visual_text
    organizer = [messages for name, messages in calls if name == "organizer"]
    assert len(organizer) == 2
    messages = organizer[-1]
    call_index = next(index for index, message in enumerate(messages) if getattr(message, "tool_calls", None))
    assert isinstance(messages[call_index + 1], ToolMessage)
    assert messages[call_index + 1].tool_call_id == "read-1"
    assert "base64," not in messages[call_index + 1].content
    image_messages = [message for message in messages if isinstance(message, UserMessage)
                      and isinstance(message.content, list)]
    assert bool(image_messages) == native
    if native:
        assert messages.index(image_messages[0]) > call_index + 1
        image_urls = [part["image_url"]["url"] for message in image_messages
                      for part in message.content if part.get("type") == "image_url"]
        assert image_urls == [expected_image_url]
        assert all(not isinstance(message.content, list) for message in organizer[0])
    assert len([name for name, _ in calls if name == "vision"]) == (0 if native else 1)


@pytest.mark.parametrize("wrong_path", [False, True])
def test_native_agent_must_call_tool_for_registered_image(tmp_path, monkeypatch, wrong_path):
    from openjiuwen.harness.personal_context import agent_support

    async def no_successful_read(*, tools, **_kwargs):
        if wrong_path:
            result = await tools[0].invoke({"file_path": str(tmp_path / "other.png")})
            assert not result.success
            assert not result.data
        return "Unsupported image claim"

    monkeypatch.setattr(visual, "_model", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(agent_support, "run_personal_context_visual_agent", no_successful_read)
    result, stats = _prepare(tmp_path, [_item(tmp_path, text="")], _config("agent"))
    assert not result.items
    assert result.failures[0]["offset"] == 0
    assert stats["images_failed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_native_agent_failure_after_image_read_cleans_runtime(tmp_path, monkeypatch, cancel):
    from openjiuwen.core.foundation.llm import ToolCall, ToolMessage
    from openjiuwen.core.foundation.llm.model import Model
    from openjiuwen.core.runner import Runner
    from openjiuwen.harness.personal_context import agent_support

    item = _item(tmp_path)
    image_received = asyncio.Event()
    cleaned = []
    original_cleanup = agent_support._cleanup_runtime

    async def cleanup(*args, **kwargs):
        await original_cleanup(*args, **kwargs)
        cleaned.append(True)

    async def invoke(self, messages, **_kwargs):
        if not any(isinstance(message, ToolMessage) for message in messages):
            return AssistantMessage(content="", tool_calls=[ToolCall(
                id="read-1", type="function", name="read_file",
                arguments=json.dumps({"file_path": item.images[0]["path"]}),
            )])
        image_received.set()
        if cancel:
            await asyncio.Future()
        raise RuntimeError("model failed after image delivery")

    monkeypatch.setattr(Model, "invoke", invoke)
    monkeypatch.setattr(agent_support, "_cleanup_runtime", cleanup)
    await Runner.start()
    task = asyncio.create_task(visual.prepare_visual_batch(
        FetchBatch(batch_id="batch-1", items=(item,)), config=_config("agent"),
        home=tmp_path, service_id="source", run_id="run-1",
    ))
    try:
        await asyncio.wait_for(image_received.wait(), 2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        else:
            result, stats = await asyncio.wait_for(task, 2)
            assert result.items[0].visual_text == item.text_content
            assert stats["images_failed"] == 1
        assert cleaned == [True]
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await Runner.stop()
