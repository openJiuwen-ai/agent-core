"""Behavior contracts for the fixed Bilibili source, without network or timers."""

import asyncio
import json
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.config import PersonalContextConfig, PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch import bilibili_api as api
from openjiuwen.harness.personal_context.fetch import bilibili_media as media
from openjiuwen.harness.personal_context.fetch import bilibili_reader as reader
from openjiuwen.harness.personal_context.fetch.cursor_selection import record_completed_candidates
from openjiuwen.harness.personal_context.models import RawChangeItem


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
@pytest.mark.parametrize("mode", ["recent", "fixed"])
async def test_article_ranges_use_latest_valid_published_or_updated_time(monkeypatch, tmp_path, mode):
    started = datetime(2026, 12, 8, 12, tzinfo=UTC)
    end = int(started.timestamp())
    start = end - 7 * 86400
    window = {"mode": "recent", "recent_days": 7} if mode == "recent" else {
        "mode": "fixed", "start_at": datetime.fromtimestamp(start, UTC).isoformat(),
        "end_at": started.isoformat(),
    }
    service = reader.BilibiliReaderFetchService(
        config(maximum=10).model_copy(update={"time_range": window}), home=tmp_path)
    articles = [
        {"id": 200, "publish_time": start - 100, "update_time": str(end - 1)},
        {"id": 201, "publish_time": start, "update_time": start - 200},
        {"id": 202, "publish_time": start},
        {"id": 203, "publish_time": start, "update_time": "invalid"},
        {"id": 204, "publish_time": start - 100, "update_time": start - 1},
        {"id": 205, "publish_time": start, "update_time": end + 1},
        {"id": 206, "publish_time": start - 100, "update_time": end},
    ]

    async def response(_session, endpoint, **kwargs):
        if endpoint == "x/space/wbi/article":
            assert kwargs["params"] == {
                "mid": "123", "pn": 1, "ps": 30, "sort": "publish_time", "w_rid": "signed",
            }
        return {"x/web-interface/nav": {"isLogin": True},
                "x/space/wbi/arc/search": {"list": {"vlist": []}},
                "x/space/wbi/article": {"articles": articles},
                "x/polymer/web-dynamic/v1/feed/space": {"items": []}}[endpoint]

    monkeypatch.setattr(reader, "api_session", session)
    monkeypatch.setattr(reader, "authorized_cookies", lambda _: {})
    monkeypatch.setattr(reader, "wbi_params", lambda value, _nav: {**value, "w_rid": "signed"})
    monkeypatch.setattr(reader, "request_json", response)
    candidates = await service.prepare_run(run_id="range", run_started_at=started, cursor=None)
    expected = {"200", "201", "202", "203"} | ({"206"} if mode == "recent" else set())
    assert {candidate["stable_id"] for candidate in candidates} == expected
    assert next(candidate for candidate in candidates if candidate["stable_id"] == "200")[
        "candidate_time"] == datetime.fromtimestamp(end - 1, UTC).isoformat().replace("+00:00", "Z")


@pytest.mark.asyncio
async def test_last_page_backlog_dedup_and_unchanged_recheck(monkeypatch, tmp_path):
    service = reader.BilibiliReaderFetchService(config(), home=tmp_path)
    monkeypatch.setattr(reader, "api_session", session)
    monkeypatch.setattr(reader, "authorized_cookies", lambda _: {})

    async def nav(*_args, **_kwargs):
        return {"isLogin": True}

    monkeypatch.setattr(reader, "request_json", nav)
    first = reader._candidate("video", "BV1RyyfzpEZm", 1700000003, "video", "version")
    second = reader._candidate("dynamic", "100", 1700000002, "post", "version")
    last = reader._candidate("article", "200", 1700000001, "article", "version")

    async def page(_session, lane, marker, _uid, _nav):
        return ({"video": [first], "dynamic": [first, second], "article": [last]}[lane], None)

    monkeypatch.setattr(reader, "_list_page", page)

    async def body(_session, _media, candidate, _uid, _run):
        return RawChangeItem(logical_id=candidate["locator"], revision_id="body-v1", operation="upsert",
                             content="Verified author text", original_ref="https://www.bilibili.com/opus/100"), False

    monkeypatch.setattr(service, "_read_item", body)
    candidates = await service.prepare_run(run_id="a", run_started_at=datetime.now(UTC), cursor=None)
    assert [v["stable_id"] for v in candidates] == [first["stable_id"], "100"]
    batches = [batch async for batch in service.fetch(run_id="a", cursor=None, candidates=candidates)]
    assert [batch.attempted_count for batch in batches] == [1, 1]
    committed = record_completed_candidates(batches[-1].next_cursor, candidates)
    next_candidates = await service.prepare_run(run_id="b", run_started_at=datetime.now(UTC), cursor=committed)
    next_batches = [batch async for batch in service.fetch(run_id="b", cursor=committed, candidates=next_candidates)]
    assert [item.logical_id for batch in next_batches for item in batch.items] == ["bilibili:article:200"]
    assert sum(len(batch.skipped_offsets) for batch in next_batches) == 1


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
@pytest.mark.parametrize("session_failure", [False, True])
async def test_empty_discovery_does_not_misclassify_authorization(monkeypatch, tmp_path, session_failure):
    service = reader.BilibiliReaderFetchService(config(), home=tmp_path)
    monkeypatch.setattr(reader, "api_session", session)
    monkeypatch.setattr(reader, "authorized_cookies", lambda _: {})

    async def nav(*_args, **_kwargs):
        if session_failure:
            raise api.fetch_error("authorization_required", session=True)
        return {"isLogin": True}

    async def unavailable(*_args):
        raise api.fetch_error("content_unavailable")

    monkeypatch.setattr(reader, "request_json", nav)
    monkeypatch.setattr(reader, "_list_page", unavailable)
    with pytest.raises(BaseError) as caught:
        await service.prepare_run(run_id="discovery", run_started_at=datetime.now(UTC), cursor=None)
    assert caught.value.details == {
        "reason": "authorization_required" if session_failure else "video_unavailable",
        "scope": "session" if session_failure else "item",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("parse_error", [False, True])
async def test_unreadable_article_does_not_discard_later_article(monkeypatch, tmp_path, parse_error):
    service = reader.BilibiliReaderFetchService(config(), home=tmp_path)
    candidates = tuple(reader._candidate("article", identity, 1700000000, "Article", "v1")
                       for identity in ("200", "201"))
    monkeypatch.setattr(reader, "api_session", session)
    monkeypatch.setattr(reader, "authorized_cookies", lambda _: {})

    async def nav(*_args, **_kwargs):
        return {"isLogin": True}

    async def page(_session, lane, *_args):
        return list(candidates) if lane == "article" else [], None

    monkeypatch.setattr(reader, "request_json", nav)
    monkeypatch.setattr(reader, "_list_page", page)
    prepared = await service.prepare_run(run_id="articles", run_started_at=datetime.now(UTC), cursor=None)

    async def details(*_args, **_kwargs):
        return {"mid": "123", "title": "Article"}

    async def body(_session, url, **_kwargs):
        return b"" if url.endswith("200") else b'<div class="article-holder">Retained article facts</div>'

    parse = reader.etree.HTML

    def parse_body(raw):
        if not raw and parse_error:
            raise reader.etree.LxmlError("controlled parse failure")
        return parse(raw)

    monkeypatch.setattr(reader, "request_json", details)
    monkeypatch.setattr(reader, "request_bytes", body)
    monkeypatch.setattr(reader.etree, "HTML", parse_body)
    batches = [batch async for batch in service.fetch(run_id="articles", cursor=None, candidates=prepared)]
    assert len(batches) == 2 and len(batches[0].failures) == 1
    assert batches[0].failures[0]["item_ref"] == "article:200"
    assert "Retained article facts" in batches[1].items[0].content
    assert batches[1].next_cursor["_bilibili"]["published"]["article:201"]["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_partial_publication_is_revisited_automatically_without_failed_retry(monkeypatch, tmp_path, failure):
    service = reader.BilibiliReaderFetchService(config(maximum=1), home=tmp_path)
    candidate = reader._candidate("dynamic", "100", 1700000000, "post", "version")
    monkeypatch.setattr(reader, "api_session", session)
    monkeypatch.setattr(reader, "authorized_cookies", lambda _: {})

    async def nav(*_args, **_kwargs):
        return {"isLogin": True}

    async def page(*_args):
        return [candidate], None

    async def partial(*_args):
        if failure:
            raise api.fetch_error("request_failed")
        return RawChangeItem(logical_id="bilibili:dynamic:100", revision_id="partial", operation="upsert",
                             content="Available paragraph", original_ref="https://www.bilibili.com/opus/100"), True

    monkeypatch.setattr(reader, "request_json", nav)
    monkeypatch.setattr(reader, "_list_page", page)
    monkeypatch.setattr(service, "_read_item", partial)
    candidates = await service.prepare_run(run_id="a", run_started_at=datetime.now(UTC), cursor=None)
    batch = [v async for v in service.fetch(run_id="a", cursor=None, candidates=candidates)][0]
    committed = record_completed_candidates(batch.next_cursor, candidates)
    committed["_bilibili"]["pending"]["dynamic:100"]["retry_after"] = 0
    retried = await service.prepare_run(run_id="b", run_started_at=datetime.now(UTC), cursor=committed)
    assert [v["stable_id"] for v in retried] == ["100"]
    assert bool(batch.failures) == failure

    if not failure:
        async def enriched(*_args):
            return RawChangeItem(logical_id="bilibili:dynamic:100", revision_id="enriched", operation="upsert",
                                 content="Available paragraph\nNewly acquired fact", original_ref="https://www.bilibili.com/opus/100"), True

        monkeypatch.setattr(service, "_read_item", enriched)
        enriched_batch = [v async for v in service.fetch(run_id="b", cursor=committed, candidates=retried)][0]
        assert enriched_batch.items[0].content.endswith("Newly acquired fact")
        committed = enriched_batch.next_cursor
        committed["_bilibili"]["pending"]["dynamic:100"]["retry_after"] = 0
        retried = await service.prepare_run(run_id="c", run_started_at=datetime.now(UTC), cursor=committed)

        async def reduced(*_args):
            return RawChangeItem(logical_id="bilibili:dynamic:100", revision_id="reduced", operation="upsert",
                                 content="Only a title remains", original_ref="https://www.bilibili.com/opus/100"), True

        monkeypatch.setattr(service, "_read_item", reduced)
        reduced_batch = [v async for v in service.fetch(run_id="b", cursor=committed, candidates=retried)][0]
        assert not reduced_batch.items
        assert reduced_batch.next_cursor["_bilibili"]["published"]["dynamic:100"]["body"] == "enriched"
        reference = committed["_bilibili"]["published"]["dynamic:100"]["material"]
        api.write_state(reader._snapshot_path(tmp_path, "UP", "material", reference), {"lines": [], "images": []})
        corrupt_batch = [v async for v in service.fetch(run_id="b", cursor=committed, candidates=retried)][0]
        assert not corrupt_batch.items
        assert corrupt_batch.next_cursor["_bilibili"]["published"]["dynamic:100"]["body"] == "enriched"

        async def replacement(*_args):
            return RawChangeItem(logical_id="bilibili:dynamic:100", revision_id="changed-part", operation="upsert",
                                 content="Replacement source facts", metadata={"source_version": "changed-source"},
                                 original_ref="https://www.bilibili.com/opus/100"), True

        monkeypatch.setattr(service, "_read_item", replacement)
        replaced_batch = [v async for v in service.fetch(run_id="b", cursor=committed, candidates=retried)][0]
        assert replaced_batch.items[0].revision_id == "changed-part"

    async def deleted(*_args):
        raise api.fetch_error("content_unavailable")

    monkeypatch.setattr(service, "_read_item", deleted)
    batch = [v async for v in service.fetch(run_id="b", cursor=committed, candidates=retried)][0]
    assert "dynamic:100" not in batch.next_cursor["_bilibili"]["pending"]


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", ["same_body", "missing", "guarded", "empty"])
async def test_organization_retry_retains_historical_candidate_and_existing_page(monkeypatch, tmp_path, deferred):
    from openjiuwen.core.foundation.llm import AssistantMessage, ModelClientConfig, ModelRequestConfig
    from openjiuwen.harness.personal_context.fetch.cursor_selection import pending_candidate_resources
    from openjiuwen.harness.personal_context.personal_context import PersonalContext

    phase = "baseline"
    target = reader._candidate("dynamic", "100", 1700000000, "Target", "source-v1")
    fresh = reader._candidate("dynamic", "200", 1700000001, "Fresh", "source-v1")
    submitted = []
    recovery_cursors = []

    async def nav(*_args, **_kwargs):
        return {"isLogin": True}

    async def page(_session, lane, *_args):
        visible = [target] if phase in {"baseline", "fail"} else [fresh]
        return (visible if lane == "dynamic" else []), None

    async def body(_service, _session, _media, candidate, _uid, _run):
        if candidate["stable_id"] == "100":
            if phase == "deferred" and deferred in {"missing", "empty"}:
                return None, deferred == "missing"
            content = "RETRY_TARGET Original author facts"
            revision = "old-body" if phase == "baseline" else "new-body"
            if phase != "baseline":
                content += "\nAdditional source fact"
            if phase == "deferred" and deferred == "guarded":
                content, revision = "Reduced material", "reduced-body"
        else:
            content, revision = "Fresh source facts", "fresh-body"
        submitted.append(candidate["stable_id"])
        return RawChangeItem(logical_id=candidate["locator"], revision_id=revision, operation="upsert",
                             title=candidate.get("title", "Target"), content=content,
                             metadata={"source_version": candidate["revision_id"]},
                             original_ref=f"https://www.bilibili.com/opus/{candidate['stable_id']}"), (
                                 phase == "deferred" and deferred == "guarded"
                             )

    class Model:
        async def invoke(self, messages):
            payload = json.loads(messages[0].content.rsplit("\n", 1)[1])
            items = payload.get("items", [])
            if items and "item_index" in items[0]:
                if phase == "fail" and "Correct only" in messages[0].content:
                    raise TimeoutError("controlled organization failure")
                return AssistantMessage(content=json.dumps({"items": [
                    {"item_index": item["item_index"], "page_title": item["title"],
                     "summary": "Old summary" if phase == "baseline" else "Updated verified summary",
                     "keywords": ["knowledge"]}
                    for item in items if phase != "fail" or "RETRY_TARGET" not in item["preview"]
                ]}))
            return AssistantMessage(content=json.dumps({"items": [
                {"directory_id": item["directory_id"], "directory_title": "Knowledge",
                 "directory_description": "Verified source knowledge."}
                for item in payload.get("directories", [payload])
            ]}))

    monkeypatch.setattr(reader, "api_session", session)
    monkeypatch.setattr(reader, "authorized_cookies", lambda _: {})
    monkeypatch.setattr(reader, "request_json", nav)
    monkeypatch.setattr(reader, "_list_page", page)
    monkeypatch.setattr(reader.BilibiliReaderFetchService, "_read_item", body)
    home = tmp_path / "pcs"
    context = PersonalContext(home=home, model_factory=lambda **_kwargs: Model())
    await context.set_configuration(PersonalContextConfig(
        collection_enabled=True, agent_use_enabled=False, strategy_profile="balanced",
        model_client=ModelClientConfig(client_provider="OpenAI", api_key="mock", api_base="https://example.invalid/v1"),
        model_request=ModelRequestConfig(model="test"), fetch_services=(config(),),
    ))
    await context.activate_runtime()
    finish = context._finish_pipeline_run

    async def observe_finish(service_id, run_id):
        if phase == "fail":
            plan = context._publication_plans[(service_id, run_id)]
            recovery_cursors.append(json.loads(plan["recovery_cursor"]()[1])["cursor"])
            recovery_cursors.append(json.loads(plan["cursor_builder"](set())[1])["cursor"])
        return await finish(service_id, run_id)

    monkeypatch.setattr(context, "_finish_pipeline_run", observe_finish)
    retain = context._retain_fetch_run_impl

    async def observe_retention(service_id):
        await context.snapshot()
        await retain(service_id)

    monkeypatch.setattr(context, "_retain_fetch_run_impl", observe_retention)

    async def collect():
        accepted = await context.run_fetch(service_id="UP")
        await asyncio.wait_for(context._manual_fetch_tasks["UP"], timeout=30)
        result = await context.get_fetch_run_status("UP", run_id=accepted["runs"][0]["run_id"])
        await context.snapshot()
        return result

    try:
        assert (await collect())["run_state"] == "succeeded"
        pages = [path for path in (home / "workspace" / "context").rglob("*.md") if path.name != "description.md"]
        target_page = next(path for path in pages if "Old summary" in path.read_text(encoding="utf-8"))
        phase = "fail"
        assert (await collect())["run_state"] == "failed"
        assert pending_candidate_resources(context._read_cursor("UP"))
        assert all(cursor["_bilibili"]["pending"]["dynamic:100"]["candidate"]["stable_id"] == "100"
                   for cursor in recovery_cursors)
        phase = "deferred"
        submitted.clear()
        result = await collect()
        cursor = context._read_cursor("UP")
        if deferred in {"missing", "guarded"}:
            assert pending_candidate_resources(cursor)
            assert result["run_state"] == "partial_succeeded"
            assert "Old summary" in target_page.read_text(encoding="utf-8")
            phase = "restored"
            submitted.clear()
            assert (await collect())["run_state"] == "succeeded"
        if deferred == "empty":
            assert "Old summary" in target_page.read_text(encoding="utf-8")
        else:
            assert "100" in submitted
            assert "Updated verified summary" in target_page.read_text(encoding="utf-8")
        assert not pending_candidate_resources(context._read_cursor("UP"))
        phase = "unchanged"
        result = await collect()
        assert result["run_state"] == "succeeded" and result["no_new_content"]
        assert "dynamic:100" not in context._read_cursor("UP")["_bilibili"]["pending"]
    finally:
        await context.deactivate_runtime(timeout_seconds=5)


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


@pytest.mark.asyncio
async def test_audio_cancel_releases_owned_slot_and_retains_completed_segments(monkeypatch, tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def transcribe(_path, start, _length):
        calls.append(start)
        if start > 0:
            entered.set()
            await release.wait()
        return "recognized words"

    async def play(*_args, **_kwargs):
        return {"dash": {"audio": [{"baseUrl": "https://a.bilivideo.com/audio.m4s", "bandwidth": 1}]}}

    async def audio(_session, _url, path, **_kwargs):
        path.write_bytes(b"audio")
        return path

    monkeypatch.setattr(media, "request_json", play)
    monkeypatch.setattr(media, "_audio_file", audio)
    state = SimpleNamespace(home=tmp_path, config=config(), audio_transcriber=transcribe,
                            audio_configuration_key=lambda: "nonsecret-config-hash",
                            media_budget={"deadline": time.monotonic() + 1000, "audio_seconds": 1800})
    cache = {}
    task = asyncio.create_task(media._transcribe(state, object(), object(), "BV1RyyfzpEZm",
                                               {"cid": 456, "duration": 60}, cache))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not media._HEAVY_MEDIA.locked()
    assert list(cache.values())[0]["0"] == "recognized words"
    release.set()
    text, complete = await media._transcribe(state, object(), object(), "BV1RyyfzpEZm",
                                            {"cid": 456, "duration": 60}, cache)
    assert complete and text.count("recognized words") == 2
    assert calls.count(0) == 1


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


@pytest.mark.asyncio
async def test_full_backlog_still_refreshes_latest_lanes_and_rotates_pending(monkeypatch, tmp_path):
    service = reader.BilibiliReaderFetchService(config(maximum=2), home=tmp_path)
    monkeypatch.setattr(reader, "api_session", session)
    monkeypatch.setattr(reader, "authorized_cookies", lambda _: {})

    async def nav(*_args, **_kwargs):
        return {"isLogin": True}

    visited = []
    newest = reader._candidate("dynamic", "999", 1700000999, "new", "v")

    async def page(_session, lane, *_args):
        visited.append(lane)
        return ([newest] if lane == "dynamic" else []), None

    monkeypatch.setattr(reader, "request_json", nav)
    monkeypatch.setattr(reader, "_list_page", page)
    backlog = [reader._candidate("dynamic", str(i), 1700000000 + i, "old", "v") for i in range(1, 271)]
    pending = {f"dynamic:{i}": {"candidate": backlog[i - 1], "retry_after": i} for i in (1, 2, 3)}
    cursor = {"_bilibili": {"backlog": backlog, "pending": pending}}
    candidates = await service.prepare_run(run_id="a", run_started_at=datetime.now(UTC), cursor=cursor)
    assert visited == ["video", "dynamic", "article"]
    assert [v["stable_id"] for v in candidates] == ["1", "999"]
    assert len(service._prepared_state["backlog"]) == 271
    # With no new work, older pending items can use the rest of the quota.
    cursor = record_completed_candidates(cursor, tuple([*backlog, newest]))
    cursor["_bilibili"]["pending"]["dynamic:1"]["retry_after"] = time.time() - 1
    candidates = await service.prepare_run(run_id="b", run_started_at=datetime.now(UTC), cursor=cursor)
    assert [v["stable_id"] for v in candidates] == ["2", "3"]

    cursor = {"_bilibili": {"pending": {
        f"dynamic:{i}": {"candidate": reader._candidate("dynamic", str(i), 1700000000 + i, "old", "v"),
                          "retry_after": i} for i in range(1, 301)
    }}}
    candidates = await service.prepare_run(run_id="c", run_started_at=datetime.now(UTC), cursor=cursor)
    assert [v["stable_id"] for v in candidates] == ["1", "999"]
    assert len(service._prepared_state["pending"]) == 300

    async def body(_session, _media, candidate, _uid, _run):
        return RawChangeItem(logical_id=candidate["locator"], revision_id="v1", operation="upsert",
                             content="Available author facts", original_ref="https://www.bilibili.com/opus/999"), candidate["stable_id"] != "999"

    monkeypatch.setattr(service, "_read_item", body)
    batches = [batch async for batch in service.fetch(run_id="c", cursor=cursor, candidates=candidates)]
    assert any(item.logical_id == newest["locator"] for batch in batches for item in batch.items)
    state = batches[-1].next_cursor["_bilibili"]
    state["pending"]["dynamic:999"] = {"candidate": newest, "retry_after": 0}
    checkpoint = reader._checkpoint(tmp_path, "UP", state)
    assert checkpoint["pending_count"] == 301 and len(checkpoint["pending"]) == 300
    assert checkpoint["pending_shards"]
    assert reader._restore_pending(tmp_path, "UP", checkpoint) == state["pending"]
    # Later snapshots cannot rewrite the pending queue referenced by an older cursor.
    state["pending"].pop("dynamic:999")
    reader._checkpoint(tmp_path, "UP", state)
    assert "dynamic:999" in reader._restore_pending(tmp_path, "UP", checkpoint)


@pytest.mark.asyncio
async def test_slow_state_io_does_not_block_the_loop_or_queue_other_jobs():
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def disk():
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(5):
            raise OSError("test cleanup")
        return "saved"

    task = asyncio.create_task(api.run_state_io(disk, media=True))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(OSError, match="busy"):
            await api.run_state_io(lambda: "must not start", media=True)
        assert await api.run_state_io(lambda: "normal state read") == "normal state read"
    finally:
        release.set()
    assert await task == "saved"


@pytest.mark.asyncio
@pytest.mark.parametrize("backup_field", [None, "backupUrl", "backup_url"])
async def test_partial_audio_cache_uses_current_track_and_configuration(monkeypatch, tmp_path, backup_field):
    calls, track, setting = [], ["original", "first-signature"], ["model-a"]
    rejected = [False]

    async def play(*_args, **_kwargs):
        trusted = f"https://a.bilivideo.com/{track[0]}?token={track[1]}"
        unsafe = "https://p2p.example.test:4483/audio"
        result = {"baseUrl": unsafe if backup_field or rejected[0] else trusted, "id": 1}
        result[backup_field or "backupUrl"] = [None, "https://a.bilivideo.com:invalid/audio", unsafe,
                                               unsafe if rejected[0] or not backup_field else trusted]
        return {"dash": {"audio": [result]}}

    async def audio(_session, url, path, **_kwargs):
        assert url.startswith("https://a.bilivideo.com/")
        path.write_bytes(b"audio")
        return path

    async def transcribe(_path, start, _duration):
        calls.append(start)
        if len(calls) == 1:
            return ""
        return "first spoken fact" if start == 0 else "later spoken fact"

    monkeypatch.setattr(media, "request_json", play)
    monkeypatch.setattr(media, "_audio_file", audio)
    state = SimpleNamespace(home=tmp_path, config=config(), audio_transcriber=transcribe,
                            audio_configuration_key=lambda: setting[0],
                            media_budget={"deadline": time.monotonic() + 1000, "audio_seconds": 1800})
    page = {"cid": 456, "duration": 60}
    cache = {}
    text, complete = await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", page, cache)
    assert not complete and "later spoken fact" in text and len(calls) == 2
    _, complete = await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", page, cache)
    assert complete and len(calls) == 3
    rejected[0] = True
    text, complete = await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", page, cache)
    assert not complete and "first spoken fact" in text and len(calls) == 3
    rejected[0] = False
    track[1] = "refreshed-signature"
    await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", page, cache)
    assert len(calls) == 3
    async def unavailable(*_args, **_kwargs):
        raise api.fetch_error("request_failed")

    monkeypatch.setattr(media, "request_json", unavailable)
    text, complete = await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", page, cache)
    assert not complete and "first spoken fact" in text and "later spoken fact" in text
    monkeypatch.setattr(media, "request_json", play)
    track[0] = "changed-audio"
    await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", page, cache)
    assert len(calls) == 5

    async def reconfigured(*_args):
        setting[0] = "model-c"
        return "must not enter the old configuration cache"

    setting[0] = "model-b"
    state.audio_transcriber = reconfigured
    _, complete = await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", page, cache)
    assert not complete and "must not enter" not in json.dumps(cache)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["same_track", "next_track", "media_storage_full", "io_busy", "session", "cancelled"])
async def test_audio_rotates_only_recoverable_cdn_failures(monkeypatch, tmp_path, outcome):
    downloads = []

    async def play(*_args, **_kwargs):
        return {"dash": {"audio": [
            {"id": 1, "bandwidth": 1, "baseUrl": "https://a.bilivideo.com/low",
             "backupUrl": ["https://foreign.test/audio", "https://b.bilivideo.com/low"]},
            {"id": 2, "bandwidth": 2, "baseUrl": "https://a.bilivideo.com/high"},
        ]}}

    async def audio(_session, url, path, **_kwargs):
        downloads.append(url)
        if url == "https://a.bilivideo.com/low" or outcome == "next_track" and url.endswith("/low"):
            if outcome == "io_busy":
                raise OSError("Bilibili I/O busy")
            if outcome == "cancelled":
                raise asyncio.CancelledError
            reason = "media_storage_full" if outcome == "media_storage_full" else "untrusted_media"
            raise api.fetch_error(reason, session=outcome == "session")
        path.write_bytes(b"audio")
        return path

    async def transcribe(*_args):
        return "Verified spoken fact"

    monkeypatch.setattr(media, "request_json", play)
    monkeypatch.setattr(media, "_audio_file", audio)
    state = SimpleNamespace(home=tmp_path, config=config(), audio_transcriber=transcribe,
                            audio_configuration_key=lambda: "local",
                            media_budget={"deadline": time.monotonic() + 1000, "audio_seconds": 1800})
    cache = {}
    if outcome in {"session", "cancelled"}:
        with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else BaseError):
            await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", {"cid": 456, "duration": 30}, cache)
    else:
        text, complete = await media._transcribe(
            state, object(), object(), "BV1RyyfzpEZm", {"cid": 456, "duration": 30}, cache)
        assert complete == (outcome in {"same_track", "next_track"})
        if complete:
            assert "Verified spoken fact" in text
            count = len(downloads)
            await media._transcribe(state, object(), object(), "BV1RyyfzpEZm", {"cid": 456, "duration": 30}, cache)
            assert len(downloads) == count
    expected = ["https://a.bilivideo.com/low"]
    if outcome in {"same_track", "next_track"}:
        expected.append("https://b.bilivideo.com/low")
    if outcome == "next_track":
        expected.append("https://a.bilivideo.com/high")
    assert downloads == expected
    assert not media._HEAVY_MEDIA.locked()


@pytest.mark.asyncio
async def test_partial_audio_fallback_survives_an_empty_new_track(monkeypatch, tmp_path):
    phase = [0]

    async def play(*_args, **_kwargs):
        return {"dash": {"audio": [
            {"id": 1, "bandwidth": 1, "baseUrl": "https://a.bilivideo.com/low"},
            {"id": 2, "bandwidth": 2, "baseUrl": "https://a.bilivideo.com/high"}]}}

    async def audio(_session, url, path, **_kwargs):
        if phase[0] == 2 or phase[0] == 0 and url.endswith("/low"):
            raise api.fetch_error("audio_unavailable")
        path.write_bytes(b"audio")
        return path

    async def transcribe(_path, start, _duration):
        return "Previously acquired fact" if phase[0] == 0 and start == 0 else ""

    monkeypatch.setattr(media, "request_json", play)
    monkeypatch.setattr(media, "_audio_file", audio)
    state = SimpleNamespace(home=tmp_path, config=config(), audio_transcriber=transcribe,
                            audio_configuration_key=lambda: "local",
                            media_budget={"deadline": time.monotonic() + 1000, "audio_seconds": 1800})
    cache = {}
    for current in range(3):
        phase[0] = current
        text, complete = await media._transcribe(
            state, object(), object(), "BV1RyyfzpEZm", {"cid": 456, "duration": 60}, cache)
        assert not complete and "Previously acquired fact" in text
    assert not media._HEAVY_MEDIA.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same", "language", "track", "revision"])
async def test_partial_subtitle_cache_preserves_track_identity_and_short_cues(monkeypatch, tmp_path, change):
    track = {"id": 1, "lan": "en", "subtitle_url": "https://i.hdslb.com/one.json"}
    lines = [{"from": 0.1, "to": 0.4, "content": "First old cue"},
             {"from": 0.5, "to": 0.9, "content": "Second old cue"}]

    async def info(*_args, **_kwargs):
        return {"subtitle": {"lan": track["lan"], "subtitles": [dict(track)]}}

    async def subtitle(*_args, **_kwargs):
        return json.dumps({"body": lines}).encode()

    async def no_audio(*_args, **_kwargs):
        return "", False

    monkeypatch.setattr(media, "api_session", session)
    monkeypatch.setattr(media, "request_json", info)
    monkeypatch.setattr(media, "request_bytes", subtitle)
    monkeypatch.setattr(media, "_transcribe", no_audio)
    service = reader.BilibiliReaderFetchService(config(), home=tmp_path)
    service.media_budget = {"deadline": time.monotonic() + 1000, "audio_seconds": 1800}
    data = {"bvid": "BV1RyyfzpEZm", "pages": [{"page": 1, "cid": 456, "duration": 100}]}
    text, _, incomplete = await media.video_materials(service, object(), object(), data)
    assert incomplete and "First old cue" in text and "Second old cue" in text
    assert "本文含语音识别内容" not in text
    previous = {}
    if change == "same":
        legacy = re.sub(r"(\d{2}:\d{2})\.\d{3}", r"\1", text)
        item = RawChangeItem(logical_id="video", revision_id="legacy", operation="upsert", content=legacy,
                             original_ref="https://www.bilibili.com/video/BV1RyyfzpEZm")
        previous = {"body": "legacy", "material": reader._save_material(tmp_path, "UP", item, {}, True)}
    if change == "language":
        track["lan"] = "zh-CN"
    elif change == "track":
        track["id"] = 2
    elif change == "revision":
        track["subtitle_url"] = "https://i.hdslb.com/two.json"
    lines[:] = [{"from": 1.1, "to": 1.4, "content": "Current cue"}]
    text, _, incomplete = await media.video_materials(service, object(), object(), data)
    assert incomplete and "Current cue" in text
    assert ("First old cue" in text) == (change == "same")
    assert ("Second old cue" in text) == (change == "same")
    if change == "same":
        item = RawChangeItem(logical_id="video", revision_id="current", operation="upsert", content=text,
                             original_ref="https://www.bilibili.com/video/BV1RyyfzpEZm")
        assert reader._save_material(tmp_path, "UP", item, previous, True) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["article", "dynamic", "forward"])
@pytest.mark.parametrize("text_available", [True, False])
async def test_text_only_works_preserve_full_body_without_fetching_pictures(monkeypatch, tmp_path, kind, text_available):
    picture = "https://i0.hdslb.com/text-only-test.jpg"
    paragraphs = [{"pic": {"pics": [{"url": picture}]}}]
    if text_available:
        paragraphs.insert(0, {"text": {"nodes": [{"word": {"words": "First verified fact"}}]}})
        paragraphs.append({"text": {"nodes": [{"word": {"words": "Last verified fact"}}]}})

    async def detail(_session, endpoint, **_kwargs):
        if endpoint == "x/article/viewinfo":
            return {"mid": 123, "title": "Author's work"}
        if endpoint == "x/polymer/web-dynamic/v1/detail":
            if kind == "forward":
                text = "First verified fact\nLast verified fact" if text_available else ""
                return {"item": {"type": "DYNAMIC_TYPE_FORWARD", "orig": {"id_str": "900"},
                                 "modules": {"module_author": {"mid": 123},
                                             "module_dynamic": {"desc": {"text": text}}}}}
            return {"item": {"modules": {"module_author": {"mid": 123}, "module_dynamic": {"major": {
                "opus": {"opus_id": "100", "title": "Author's work", "is_fold": True,
                         "summary": {"text": "List summary"}, "pics": [{"url": picture}]},
            }}}}}
        if endpoint == "x/polymer/web-dynamic/v1/opus/detail":
            return {"item": {"modules": [{"module_author": {"mid": 123}},
                                          {"module_content": {"paragraphs": paragraphs}}]}}
        pytest.fail(f"Unexpected request {endpoint}")

    async def article(_session, url, **_kwargs):
        assert url == "https://www.bilibili.com/read/cv100"
        before = "<p>First verified fact</p>" if text_available else ""
        after = "<p>Last verified fact</p>" if text_available else ""
        return f'<div class="article-holder">{before}<img src="{picture}">{after}</div>'.encode()

    monkeypatch.setattr(reader, "request_json", detail)
    monkeypatch.setattr(reader, "request_bytes", article)
    service = reader.BilibiliReaderFetchService(config(), home=tmp_path)
    service.media_budget = {"deadline": time.monotonic() + 1000, "audio_seconds": 1800}
    candidate = reader._candidate("dynamic" if kind == "forward" else kind,
                                  "100", 1700000000, "Author's work", "version")
    item, incomplete = await service._read_item(object(), object(), candidate, "123", "run")
    assert not incomplete
    if text_available:
        assert "First verified fact" in item.content and "Last verified fact" in item.content
        assert "本文含语音识别内容" not in item.content
        if kind == "forward":
            assert "Forwarded work https://www.bilibili.com/opus/900" in item.content
            assert item.metadata["image_count"] == 0
        else:
            assert "[Image 1]" in item.content and "List summary" not in item.content
            assert item.metadata["image_count"] == 1
    else:
        assert item is None


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,spoken,audio_complete", [
    (b"", "Verified spoken facts", True), (b"[]", "Verified spoken facts", False), (b"null", "", False),
    (b"1", "Verified spoken facts", False), (b'"text"', "Verified spoken facts", True),
    (b'{"body":[]}', "Verified spoken facts", True),
])
async def test_failed_subtitles_fall_back_to_audio_without_discarding_text(
        monkeypatch, tmp_path, payload, spoken, audio_complete):
    async def subtitle_info(*_args, **_kwargs):
        return {"subtitle": {"subtitles": [{"lan": "zh-CN", "subtitle_url": "https://i.hdslb.com/subtitle.json"}]}}

    async def subtitle_body(*_args, **_kwargs):
        if not payload:
            raise api.fetch_error("request_failed")
        return payload

    async def transcript(*_args, **_kwargs):
        return spoken, audio_complete

    monkeypatch.setattr(media, "api_session", session)
    monkeypatch.setattr(media, "request_json", subtitle_info)
    monkeypatch.setattr(media, "request_bytes", subtitle_body)
    monkeypatch.setattr(media, "_transcribe", transcript)
    service = reader.BilibiliReaderFetchService(config(), home=tmp_path)
    service.media_budget = {"deadline": time.monotonic() + 1000, "audio_seconds": 1800}
    text, _, incomplete = await media.video_materials(service, object(), object(), {
        "bvid": "BV1RyyfzpEZm", "desc": "Author facts", "pages": [{"page": 1, "cid": 456, "duration": 30}],
    })
    notice = "本文含语音识别内容，可能存在同音词、专有名词或数字识别错误，请结合上下文核对。"
    assert "Author facts" in text and incomplete is not audio_complete
    assert ("Verified spoken facts" in text) == bool(spoken)
    assert text.startswith(notice + "\n\n") == bool(spoken)
    assert text.count(notice) == int(bool(spoken))

    data = {"bvid": "BV1RyyfzpEZm", "title": "same", "desc": "same", "owner": {"mid": 123},
            "pages": [{"page": 1, "cid": 456, "duration": 30}]}

    async def detail(*_args, **_kwargs):
        return data

    monkeypatch.setattr(reader, "request_json", detail)
    candidate = reader._candidate("video", data["bvid"], 1700000000, "same", "same-list-version")
    first, _ = await service._read_item(object(), object(), candidate, "123", "first")
    assert first.content.startswith("# same\n\n" + notice + "\n\n") == bool(spoken)
    assert first.raw_snapshot == first.content
    reference = reader._save_material(tmp_path, "UP", first, {}, False)
    assert notice not in reader._material_snapshot(first)["lines"]
    unmarked = RawChangeItem(logical_id=first.logical_id, revision_id="unmarked", operation="upsert",
                             content=first.content.replace(notice + "\n\n", ""), original_ref=first.original_ref)
    previous = {"body": first.revision_id, "material": reference}
    assert reader._save_material(tmp_path, "UP", unmarked, previous, True) is not None
    missing = RawChangeItem(logical_id=first.logical_id, revision_id="missing", operation="upsert",
                            content=notice, original_ref=first.original_ref)
    assert reader._save_material(tmp_path, "UP", missing, previous, True) is None
    data["pages"][0]["cid"] = 789
    second, _ = await service._read_item(object(), object(), candidate, "123", "second")
    assert first.metadata["source_version"] != second.metadata["source_version"]
