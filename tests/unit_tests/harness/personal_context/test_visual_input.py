"""Visual preparation keeps text, cursor outcomes, and image evidence separate."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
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
    assert stats["images_total"] == stats["images_skipped"] == stats["images_failed"] == 0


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
    stale = _item(tmp_path, logical_id="stale")
    Path(stale.images[0]["path"]).unlink()
    unavailable = stale.model_copy(update={
        "images": (*stale.images, {"id": "outside", "path": "", "mime_type": "image/png",
                                   "error": "image_unavailable"}),
    })
    batch, stats = _prepare(tmp_path, [_item(tmp_path, image=False), unavailable], config)
    assert batch.items[1].visual_text == stale.text_content
    assert stats["images_total"] == 0
    assert not probes
    batch, stats = _prepare(tmp_path, [_item(tmp_path, text="")], config)
    assert probes == [model]
    assert stats["images_succeeded"] == int(supported is True)
    assert bool(batch.items) is (supported is True)
    assert batch.skipped_offsets == (() if supported is True else (0,))






@pytest.mark.parametrize("failure", [RuntimeError, TimeoutError])
def test_failures_preserve_text_but_do_not_succeed_image_only(tmp_path, monkeypatch, failure):
    async def fail(*_a, **_k):
        raise failure("network failure with private detail")

    monkeypatch.setattr(visual, "_read_image", fail)
    mixed = _item(tmp_path)
    mixed = mixed.model_copy(update={
        "images": (*mixed.images, {"id": "outside", "path": "", "mime_type": "image/png",
                                   "error": "image_unavailable"}),
    })
    result, stats = _prepare(tmp_path, [mixed, _item(tmp_path, logical_id="pure", text="")], _config())
    assert result.success_offsets == (0,)
    assert result.items[0].visual_text == "本文说明了测试系统。"
    assert result.failures[0]["offset"] == 1
    assert "private detail" not in str(result)
    assert stats["images_total"] == stats["images_failed"] == 2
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


def test_unexpected_image_input_error_keeps_text_and_logs_only_error_kind(tmp_path, monkeypatch):
    async def fail(*_args, **_kwargs):
        raise RuntimeError("private path or provider detail")

    warnings = []
    monkeypatch.setattr(visual, "run_visual_io", fail)
    monkeypatch.setattr(logger, "warning", lambda message, *args: warnings.append(message % args))
    monkeypatch.setattr(visual, "_model", lambda *_a, **_k: pytest.fail("model must not be created"))
    item = _item(tmp_path)
    result, stats = _prepare(tmp_path, [item], _config())

    assert result.success_offsets == (0,) and result.items[0].visual_text == item.text_content
    assert not result.failures and stats["images_total"] == stats["images_failed"] == 0
    assert warnings == ["PersonalContext image input read failed before visual processing (RuntimeError)"]


def test_plain_text_batch_does_not_touch_models_or_assets(tmp_path, monkeypatch):
    monkeypatch.setattr(visual, "read_visual_asset", lambda *_a, **_k: pytest.fail("no image read"))
    original = FetchBatch(batch_id="batch-1", items=(_item(tmp_path, image=False),))
    result, stats = asyncio.run(visual.prepare_visual_batch(
        original, config=_config(), home=tmp_path, service_id="source", run_id="run-1",
    ))
    assert result is original
    assert stats["images_total"] == 0
    assert not (tmp_path / "state").exists()






def test_model_clients_are_request_owned_without_forcing_a_protocol():
    model = visual._model(_config(native=False, auxiliary=True), auxiliary=True)
    assert not model.model_client_config.use_shared_llm_http_client
    assert model.model_client_config.api_mode is None
    assert model.model_client_config.timeout == visual._REQUEST_SECONDS




@pytest.mark.parametrize("configured,expected", [(12.0, 12.0), (60.0, 60.0), (120.0, 60.0)])
def test_native_visual_client_preserves_shorter_timeout_and_caps_long_requests(configured, expected):
    config = _config()
    config = config.model_copy(update={"model_client": config.model_client.model_copy(update={"timeout": configured})})
    assert visual._model(config).model_client_config.timeout == expected








