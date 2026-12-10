"""Behavior contracts for the fixed Bilibili source, without network or timers."""

import json
from contextlib import asynccontextmanager
import pytest
from pydantic import ValidationError

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.config import PersonalContextConfig, PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch import bilibili_api as api
from openjiuwen.harness.personal_context.fetch import bilibili_media as media
from openjiuwen.harness.personal_context.fetch import bilibili_reader as reader
def config(url="https://space.bilibili.com/123", maximum=2):
    return PersonalContextFetchServiceConfig(service_id="UP", provider="bilibili", enabled=False,
                                            interval_seconds=3600, max_items_per_run=maximum,
                                            time_range={"mode": "all"}, source={"profile_url": url})


@asynccontextmanager
async def session(*_args):
    yield object()


@pytest.mark.parametrize("url,valid", [
    ("https://space.bilibili.com/123/upload/video?spm_id_from=abc", True),
    ("https://space.bilibili.com/123/dynamic", True),
    ("http://space.bilibili.com/123", False),
    ("https://space.bilibili.com.evil.test/123", False),
    ("https://space.bilibili.com:443/123", False),
    ("https://space.bilibili.com/123/../../456", False),
    ("https://www.bilibili.com/video/BV1RyyfzpEZm", False),
])
def test_one_profile_is_canonical_and_rejects_other_resources(url, valid):
    if valid:
        assert config(url).source == {"profile_url": "https://space.bilibili.com/123"}
    else:
        with pytest.raises(ValidationError):
            config(url)


def test_same_up_cannot_be_added_twice_under_different_names():
    first = config()
    second = first.model_copy(update={"service_id": "another"})
    with pytest.raises(ValidationError, match="only one"):
        PersonalContextConfig(strategy_profile="rules", fetch_services=(first, second))






@pytest.mark.asyncio
@pytest.mark.parametrize("payload,reason,scope", [
    ([], "content_unavailable", "item"),
    (None, "content_unavailable", "item"),
    ("unexpected", "content_unavailable", "item"),
    (1, "content_unavailable", "item"),
    ({"code": -101}, "authorization_required", "session"),
    ({"code": 0, "data": {}}, None, None),
])
async def test_api_response_shape_preserves_item_and_session_errors(monkeypatch, payload, reason, scope):
    async def response(*_args, **_kwargs):
        return json.dumps(payload).encode()

    monkeypatch.setattr(api, "request_bytes", response)
    if reason is None:
        assert await api.request_json(object(), "endpoint") == {}
    else:
        with pytest.raises(BaseError) as caught:
            await api.request_json(object(), "endpoint")
        assert caught.value.details == {"reason": reason, "scope": scope}








@pytest.mark.asyncio
@pytest.mark.parametrize("original_language", ["zh-CN", "ai-zh-CN"])
@pytest.mark.parametrize("signed", [False, True])
async def test_subtitle_language_order_and_real_time_coverage(monkeypatch, original_language, signed):
    monkeypatch.setattr(media, "api_session", session)
    human_available = [True]

    async def info(_session, path, **kwargs):
        if path == "x/web-interface/nav":
            return {"wbi_img": {"img_url": "https://i.hdslb.com/" + "a" * 32 + ".png",
                                "sub_url": "https://i.hdslb.com/" + "b" * 32 + ".png"}}
        assert path == ("x/player/wbi/v2" if signed else "x/player/v2")
        if signed:
            assert kwargs["params"]["aid"] == "123" and "w_rid" in kwargs["params"]
        tracks = [
            {"lan": "ai-ar", "subtitle_url": "https://i.hdslb.com/arabic.json", "ai_type": 1},
            {"lan": "ai-zh", "subtitle_url": "https://i.hdslb.com/auto.json", "ai_type": 1},
            {"lan": "en", "subtitle_url": "https://i.hdslb.com/english.json"},
        ]
        if human_available[0]:
            tracks.append({"lan": "zh-CN", "subtitle_url": "https://i.hdslb.com/human.json"})
        return {"subtitle": {"lan": original_language, "subtitles": tracks}}

    async def download(_session, url, **_kwargs):
        assert url.endswith("/human.json" if human_available[0] else "/auto.json")
        return json.dumps({"body": [{"from": 0, "to": 40, "content": "first fact"},
                                     {"from": 40, "to": 100, "content": "last fact"}]}).encode()

    monkeypatch.setattr(media, "request_json", info)
    monkeypatch.setattr(media, "request_bytes", download)
    text, complete = await media._subtitles(object(), "BV1RyyfzpEZm", "456", 100, aid=123 if signed else None)
    assert complete and "last fact" in text and "01:40" in text and "human" in text
    human_available[0] = False
    text, complete = await media._subtitles(object(), "BV1RyyfzpEZm", "456", 100, aid=123 if signed else None)
    assert complete and "Subtitles (ai-zh, automatic)" in text


def test_credentials_are_private_and_media_never_accepts_foreign_urls(tmp_path):
    api.write_state(api.state_path(tmp_path, api.AUTH_FILENAME), {"cookies": {"SESSDATA": "test", "bili_jct": "test"}})
    assert api.authorized_cookies(tmp_path)["SESSDATA"] == "test"
    for url in ("https://127.0.0.1/audio", "https://hdslb.com.evil.test/audio", "http://a.bilivideo.com/audio"):
        with pytest.raises(Exception, match="untrusted"):
            api.validate_url(url, media=True)
    service = reader.BilibiliReaderFetchService(config(), home=tmp_path)
    assert media._cache_path(service, "BV1RyyfzpEZm").parent == api.state_path(tmp_path, "bilibili", "UP")
    for bvid in ("../outside", "../../outside", "/outside", "BV1RyyfzpEZm/../../outside"):
        with pytest.raises(ValueError, match="invalid Bilibili video"):
            media._cache_path(service, bvid)


def test_failed_private_permissions_preserve_the_previous_connection(monkeypatch, tmp_path):
    path = api.state_path(tmp_path, api.AUTH_FILENAME)
    api.write_state(path, {"cookies": {"SESSDATA": "old", "bili_jct": "csrf"}})

    def denied(*_args):
        raise PermissionError("read only")

    monkeypatch.setattr(type(path), "chmod", denied)
    with pytest.raises(PermissionError):
        api.write_state(path, {"cookies": {"SESSDATA": "new", "bili_jct": "csrf"}})
    assert api.authorized_cookies(tmp_path)["SESSDATA"] == "old"
    assert not list(path.parent.glob(".bilibili-*"))






