"""Fixed author-feed collection for Bilibili, without an Agent/browser loop."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import time
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path

from lxml import etree

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.bilibili_api import (
    api_session, authorized_cookies, check_state_io, fetch_error, read_state, request_bytes, request_json, run_state_io,
    state_path, wbi_params, write_state,
)
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    _failure_resource_prefix, candidate_in_time_range, pending_candidate_resources,
    record_completed_candidates, select_latest_candidates,
)
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.path_safety import service_storage_segment
from openjiuwen.harness.personal_context.status_codes import StatusCode

_LOGGER = logging.getLogger(__name__)
_LANES = ("video", "dynamic", "article")
_MAX_BACKLOG = 300
_SPEECH_TRANSCRIPT_NOTICE = "本文含语音识别内容，可能存在同音词、专有名词或数字识别错误，请结合上下文核对。"


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _candidate(kind: str, identity: object, timestamp: object, title: object, revision: object,
               *, updated_at: object = None) -> dict | None:
    identity = str(identity or "")
    pattern = r"BV[0-9A-Za-z]{10}" if kind == "video" else r"[0-9]{1,24}"
    if not re.fullmatch(pattern, identity):
        return None
    times = []
    for value in (timestamp, updated_at):
        try:
            times.append(datetime.fromtimestamp(int(value), UTC))
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    if not times:
        return None
    candidate_time = max(times).isoformat().replace("+00:00", "Z")
    return {
        "resource_lane": kind, "stable_id": identity, "revision_id": digest(revision),
        "candidate_time": candidate_time, "locator": f"bilibili:{kind}:{identity}",
        "title": str(title or "")[:512],
    }


def _record_key(candidate: dict) -> str:
    return f"{candidate['resource_lane']}:{candidate['stable_id']}"


def _plain_text(value: object) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", str(value or ""))).strip()


def _snapshot_path(home, service_id, kind, identity):
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise ValueError("invalid Bilibili state reference")
    return state_path(home, "bilibili", service_storage_segment(service_id), kind, f"{identity}.json")


def _restore_pending(home, service_id, state):
    pending = dict(state.get("pending", {}))
    for reference in state.get("pending_shards", []):
        shard = read_state(_snapshot_path(home, service_id, "pending", reference))
        if digest(shard) != reference:
            raise ValueError("invalid Bilibili pending snapshot")
        pending.update(shard)
    # The supplied durable cursor protects its references. Only old, unreachable
    # snapshots are eligible; current-run files are retained across cancellation.
    for kind, references in (
        ("pending", set(state.get("pending_shards", []))),
        ("material", {v.get("material") for v in state.get("published", {}).values()}),
    ):
        try:
            root = state_path(home, "bilibili", service_storage_segment(service_id), kind)
            if not root.exists():
                continue
            for path in islice(root.iterdir(), 256):
                check_state_io()
                if path.stem in references or not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                    continue
                checked = _snapshot_path(home, service_id, kind, path.stem)
                if time.time() - checked.stat().st_mtime > 7 * 86400:
                    checked.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    return pending


def _checkpoint(home, service_id, state):
    """Keep receipts small without discarding unfinished source material.

    Immutable files are written before their cursor reference is yielded. An
    aborted run therefore cannot overwrite the previous committed queue.
    """
    result = deepcopy(state)
    entries = sorted(result["pending"].items())
    result["pending"] = dict(entries[:300])
    result["pending_count"] = sum(not value.get("organization_only") for _, value in entries)
    result["pending_shards"] = []
    for offset in range(300, len(entries), 300):
        shard = dict(entries[offset:offset + 300])
        reference = digest(shard)
        path = _snapshot_path(home, service_id, "pending", reference)
        if not path.exists():
            write_state(path, shard)
        result["pending_shards"].append(reference)
    return result


def _material_snapshot(item):
    # Read ordering/coverage markers do not constitute source facts.
    lines = []
    for line in item.content.splitlines():
        if (line.strip() and line != _SPEECH_TRANSCRIPT_NOTICE
                and not line.startswith(("#", "[部分内容尚未取得", "[视频内容待补]"))):
            lines.append(line)
    images = [(Path(str(image.get("path", ""))).name, image.get("caption"))
              for image in getattr(item, "images", ())]
    return {"lines": lines, "images": images}


def _save_material(home, service_id, item, previous, incomplete):
    """Allow a partial enrichment only when it retains previously delivered facts."""
    material = _material_snapshot(item)
    if incomplete and previous.get("body"):
        reference = previous.get("material")
        if not reference:
            return None
        before = read_state(_snapshot_path(home, service_id, "material", reference))
        if digest(before) != reference:
            raise ValueError("invalid Bilibili material snapshot")
        # Millisecond display adds precision without removing a delivered cue.
        timestamp = re.compile(r"^(\[\d+:\d{2})(?:\.\d+)?(–\d+:\d{2})(?:\.\d+)?(\])")
        if not {timestamp.sub(r"\1\2\3", line) for line in before["lines"]}.issubset(
                timestamp.sub(r"\1\2\3", line) for line in material["lines"]):
            return None
        if not {tuple(value) for value in before["images"]}.issubset(map(tuple, material["images"])):
            return None
    reference = digest(material)
    path = _snapshot_path(home, service_id, "material", reference)
    if not path.exists():
        write_state(path, material)
    return reference


def _dynamic_candidate(item: dict, uid: str) -> dict | None:
    modules = item.get("modules") or {}
    author = modules.get("module_author") or {}
    if str(author.get("mid")) != uid:
        return None
    body = modules.get("module_dynamic") or {}
    major = body.get("major") or {}
    archive = major.get("archive") or {}
    if archive.get("bvid") and item.get("type") == "DYNAMIC_TYPE_AV":
        return _candidate("video", archive["bvid"], author.get("pub_ts"), archive.get("title"),
                          [archive.get("title"), archive.get("desc")])
    article = major.get("article") or {}
    if article.get("id"):
        return _candidate("article", article["id"], author.get("pub_ts"), article.get("title"),
                          [article.get("title"), article.get("desc")])
    desc = body.get("desc") or {}
    opus = major.get("opus") or {}
    return _candidate("dynamic", item.get("id_str"), author.get("pub_ts"),
                      opus.get("title") or desc.get("text"), [desc, opus.get("summary"), opus.get("pics")])


async def _list_page(session, lane: str, marker: object, uid: str, nav: dict) -> tuple[list[dict], object]:
    if lane == "video":
        params = wbi_params({"mid": uid, "pn": int(marker or 1), "ps": 30, "order": "pubdate"}, nav)
        data = await request_json(session, "x/space/wbi/arc/search", params=params)
        records = (data.get("list") or {}).get("vlist") or []
        candidates = [_candidate("video", v.get("bvid"), v.get("created"), v.get("title"),
                                 [v.get("title"), v.get("description"), v.get("length")])
                      for v in records if str(v.get("mid", uid)) == uid]
        count = (data.get("page") or {}).get("count")
        more = int(marker or 1) * 30 < count if isinstance(count, int) else len(records) == 30
        following = int(marker or 1) + 1 if more else None
    elif lane == "article":
        params = wbi_params({"mid": uid, "pn": int(marker or 1), "ps": 30, "sort": "publish_time"}, nav)
        data = await request_json(session, "x/space/wbi/article", params=params)
        records = data.get("articles") or []
        candidates = [_candidate("article", v.get("id"), v.get("publish_time"), v.get("title"),
                                 [v.get("title"), v.get("summary"), v.get("update_time")],
                                 updated_at=v.get("update_time")) for v in records]
        following = int(marker or 1) + 1 if len(records) == 30 else None
    else:
        data = await request_json(
            session, "x/polymer/web-dynamic/v1/feed/space", params={"host_mid": uid, "offset": marker or ""},
        )
        candidates = [_dynamic_candidate(v, uid) for v in data.get("items", [])]
        following = data.get("offset") if data.get("has_more") else None
        if data.get("has_more") and not following:
            raise fetch_error("pagination_incomplete")
    return [v for v in candidates if v is not None], following


class BilibiliReaderFetchService(ContextFetchService):
    """Read one UP's public works using the Host-owned shared login session."""

    def __init__(self, config, *, home: Path, audio_transcriber=None, audio_configuration_key=None):
        super().__init__(config, home=home)
        self.audio_transcriber = audio_transcriber
        self.audio_configuration_key = audio_configuration_key
        self._prepared_state: dict = {}
        self._pending_material_resources: set[str] = set()
        self.media_budget: dict = {}

    @property
    def home(self) -> Path:
        return self._home

    @property
    def config(self):
        return self._config

    @property
    def pending_material_resources(self) -> frozenset[str]:
        """Material still pending at the last yielded checkpoint, including shards."""
        return frozenset(self._pending_material_resources)

    async def prepare_run(self, *, run_id, run_started_at, cursor, include_failed=False):
        del run_id
        uid = self._config.source["profile_url"].rstrip("/").rsplit("/", 1)[-1]
        previous = deepcopy((cursor or {}).get("_bilibili", {}))
        try:
            pending = await run_state_io(_restore_pending, self._home, self._config.service_id, previous)
        except (OSError, ValueError, TypeError):
            raise fetch_error("invalid_state") from None
        state = {"pages": dict(previous.get("pages", {})), "pending": pending,
                 "published": dict(previous.get("published", {})), "warnings": [], "backlog": []}
        organization_pending = pending_candidate_resources(cursor)
        retained_pending = {}
        for key, value in state["pending"].items():
            candidate = value["candidate"]
            if value.get("organization_only") and _failure_resource_prefix(candidate) not in organization_pending:
                continue
            if candidate_in_time_range(candidate["candidate_time"], self._config.time_range, run_started_at):
                retained_pending[key] = value
        state["pending"] = retained_pending
        backlog = []
        for candidate in previous.get("backlog", []):
            if candidate_in_time_range(candidate["candidate_time"], self._config.time_range, run_started_at):
                backlog.append(candidate)
        selected = select_latest_candidates(tuple(backlog), cursor, _MAX_BACKLOG, retry_quarantined=include_failed)
        records = {_record_key(candidate): candidate for candidate in selected}
        maximum = self._config.max_items_per_run or 20
        try:
            async with asyncio.timeout(60):
                async with api_session(await run_state_io(authorized_cookies, self._home)) as session:
                    nav = await request_json(session, "x/web-interface/nav")
                    if not nav.get("isLogin"):
                        raise fetch_error("authorization_required", session=True)
                    # Refresh every lane's latest page before continuing historical pages.
                    queue = [(lane, "" if lane == "dynamic" else 1) for lane in _LANES]
                    queue.extend((lane, marker) for lane, marker in state["pages"].items()
                                 if lane in _LANES and marker not in {None, "", 1})
                    seen = set()
                    for _ in range(18):
                        if not queue:
                            break
                        lane, marker = queue.pop(0)
                        if marker not in {"", 1} and len(records) >= _MAX_BACKLOG - 30:
                            state["warnings"].append("discovery_incomplete")
                            continue
                        token = (lane, str(marker))
                        if token in seen:
                            state["warnings"].append(f"{lane}_pagination_repeated")
                            continue
                        seen.add(token)
                        try:
                            page, following = await _list_page(session, lane, marker, uid, nav)
                        except BaseError as exc:
                            state["warnings"].append(f"{lane}_unavailable")
                            if (exc.details or {}).get("scope") == "session":
                                raise
                            continue
                        for candidate in page:
                            if not candidate_in_time_range(
                                candidate["candidate_time"], self._config.time_range, run_started_at,
                            ):
                                continue
                            key = _record_key(candidate)
                            # Prefer the posting-list revision when a dynamic repeats a video.
                            if key not in records or lane == candidate["resource_lane"]:
                                records[key] = candidate
                        if following == marker:
                            state["warnings"].append(f"{lane}_pagination_repeated")
                            continue
                        # A full time boundary is safe only when every page item is older.
                        window = self._config.time_range
                        lower_bound = None
                        if window["mode"] == "recent":
                            lower_bound = run_started_at - timedelta(days=window["recent_days"])
                        elif window["mode"] == "fixed":
                            lower_bound = datetime.fromisoformat(str(window["start_at"]).replace("Z", "+00:00"))
                        older = lower_bound is not None and page and all(
                            datetime.fromisoformat(v["candidate_time"].replace("Z", "+00:00")) < lower_bound
                            for v in page)
                        if older:
                            following = None
                        if marker not in {"", 1} or state["pages"].get(lane) in {None, "", 1}:
                            state["pages"][lane] = following
                        enough = len(select_latest_candidates(tuple(records.values()), cursor, maximum,
                                                              retry_quarantined=include_failed)) >= maximum
                        if following is not None and not enough:
                            queue.append((lane, following))
                    if queue:
                        state["warnings"].append("discovery_incomplete")
        except TimeoutError:
            state["warnings"].append("discovery_incomplete")
        except (OSError, ValueError, TypeError):
            raise fetch_error("invalid_state") from None
        if not records and state["warnings"]:
            raise fetch_error(state["warnings"][0])
        candidates = list(select_latest_candidates(tuple(records.values()), cursor, maximum,
                                                  retry_quarantined=include_failed))
        pending = []
        for value in state["pending"].values():
            candidate = value.get("candidate")
            if not isinstance(candidate, dict):
                continue
            retry_due = (include_failed or value.get("retry_after", 0) <= time.time()
                         or _failure_resource_prefix(candidate) in organization_pending)
            if retry_due and candidate_in_time_range(
                candidate["candidate_time"], self._config.time_range, run_started_at,
            ):
                pending.append(candidate)
                records.setdefault(_record_key(candidate), candidate)
        pending.sort(key=lambda v: state["pending"][_record_key(v)].get("retry_after", 0))
        pending_quota = max(1, maximum // 2)
        chosen = {_record_key(v): v for v in pending[:pending_quota]}
        fresh = [v for v in candidates if _record_key(v) not in state["pending"]]
        chosen.update({_record_key(v): v for v in fresh})
        # Unused new-work slots may be used to finish older deferred material.
        if len(chosen) < maximum:
            chosen.update({_record_key(v): v for v in pending if _record_key(v) not in chosen})
        candidates = list(chosen.values())[:maximum]
        # Rotate a small detail recheck window without repeating completed media work.
        if len(candidates) < maximum:
            known = []
            for key, candidate in records.items():
                if key not in chosen and key in state["published"] and key not in state["pending"]:
                    known.append(candidate)
            known.sort(key=lambda v: state["published"][_record_key(v)].get("checked", 0))
            candidates.extend(known[:min(2, maximum - len(candidates))])
        eligible_candidates = select_latest_candidates(
            tuple(records.values()), cursor, max(1, len(records)), retry_quarantined=include_failed)
        eligible = {_record_key(candidate) for candidate in eligible_candidates}
        # Keep historical backlog first. Overflow from latest pages is discoverable next round.
        remaining = [v for k, v in records.items() if k in eligible][:_MAX_BACKLOG]
        state["backlog"] = [{k: value for k, value in v.items() if k != "title"} for v in remaining]
        self._prepared_state = state
        self._pending_material_resources = {
            _failure_resource_prefix(value["candidate"])
            for value in state["pending"].values() if not value.get("organization_only")
        }
        self.media_budget = {"deadline": time.monotonic() + 300, "audio_seconds": 1800}
        self.speech_configuration_required = bool(previous.get("speech_configuration_required"))
        if self.audio_configuration_key:
            try:
                if self.audio_configuration_key():
                    self.speech_configuration_required = False
            except Exception:
                _LOGGER.warning("PCS Bilibili speech configuration could not be inspected")
        state["speech_configuration_required"] = self.speech_configuration_required
        return tuple(candidates)

    async def fetch(self, *, run_id, cursor, candidates):
        uid = self._config.source["profile_url"].rstrip("/").rsplit("/", 1)[-1]
        next_cursor = deepcopy(cursor or {})
        state = deepcopy(self._prepared_state)
        organization_pending = pending_candidate_resources(cursor)
        if not candidates:
            next_cursor["_bilibili"] = await run_state_io(_checkpoint, self._home, self._config.service_id, state)
            yield FetchBatch(batch_id="batch-0", items=(), next_cursor=next_cursor)
            return
        async with (
            api_session(await run_state_io(authorized_cookies, self._home)) as session,
            api_session() as media_session,
        ):
            for index, candidate in enumerate(candidates):
                key = _record_key(candidate)
                failures, items, successes, skipped = [], [], [], []
                try:
                    item, incomplete = await self._read_item(session, media_session, candidate, uid, run_id)
                    previous = state["published"].get(key, {})
                    if item is not None:
                        source_revision = item.metadata.get("source_version", candidate["revision_id"])
                        guard = previous if previous.get("source_revision", source_revision) == source_revision else {}
                        try:
                            material = await run_state_io(_save_material, self._home, self._config.service_id,
                                                          item, guard, incomplete)
                        except (OSError, ValueError):
                            # Snapshot bookkeeping may postpone an enrichment, but
                            # must not block a first publication or a complete update.
                            material = None if incomplete and guard.get("body") else ""
                        if material is not None and (item.revision_id != previous.get("body")
                                                     or _failure_resource_prefix(candidate) in organization_pending):
                            items.append(item)
                            successes.append(0)
                        else:
                            skipped.append(0)
                        state["published"][key] = {
                            "body": item.revision_id if material is not None else previous.get("body"),
                            "material": material if material is not None else previous.get("material"),
                            "source_revision": source_revision,
                            "checked": time.time(),
                        }
                    elif not incomplete:
                        skipped.append(0)
                        # A complete textless work is intentionally skipped, rather
                        # than a deferred organization retry.
                        next_cursor = record_completed_candidates(next_cursor, (candidate,))
                    if incomplete:
                        state["pending"][key] = {"candidate": {k: v for k, v in candidate.items() if k != "title"},
                                                 "retry_after": time.time() + 600}
                        if item is None:
                            # A deferred item is not a quarantined error version.
                            skipped.append(0)
                    elif items:
                        # Keep the candidate until Core's durable organization
                        # receipt confirms publication, even after its feed page moves on.
                        state["pending"][key] = {"candidate": {k: v for k, v in candidate.items() if k != "title"},
                                                 "retry_after": 0, "organization_only": True}
                    else:
                        state["pending"].pop(key, None)
                except BaseError as exc:
                    if (exc.details or {}).get("scope") == "session":
                        raise
                    if (exc.details or {}).get("reason") == "request_failed":
                        state["pending"][key] = {"candidate": {k: v for k, v in candidate.items() if k != "title"},
                                                 "retry_after": time.time() + 600}
                    elif (exc.details or {}).get("reason") in {
                        "content_unavailable", "author_mismatch", "restricted_video", "preview_only",
                    }:
                        state["pending"].pop(key, None)
                    failures.append({"offset": 0, "item_ref": key,
                                     "code": StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR.code,
                                     "message": "Bilibili item unavailable"})
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    if isinstance(exc, OSError):
                        state["pending"][key] = {"candidate": {k: v for k, v in candidate.items() if k != "title"},
                                                 "retry_after": time.time() + 600}
                    failures.append({"offset": 0, "item_ref": key,
                                     "code": StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR.code,
                                     "message": "Bilibili item could not be read"})
                state["backlog"] = [v for v in state["backlog"] if _record_key(v) != key]
                # Bound provider-specific state independently of Core's 512 KB cursor cap.
                state["published"] = dict(list(state["published"].items())[-800:])
                state["speech_configuration_required"] = self.speech_configuration_required
                next_cursor["_bilibili"] = await run_state_io(_checkpoint, self._home, self._config.service_id, state)
                resource = _failure_resource_prefix(candidate)
                pending = state["pending"].get(key)
                if pending is not None and not pending.get("organization_only"):
                    self._pending_material_resources.add(resource)
                else:
                    self._pending_material_resources.discard(resource)
                yield FetchBatch(batch_id=f"batch-{index}", items=tuple(items), attempted_count=1,
                                 success_offsets=tuple(successes), skipped_offsets=tuple(skipped),
                                 failures=tuple(failures), next_cursor=deepcopy(next_cursor))

    async def _read_item(self, session, media_session, candidate, uid, run_id):
        kind, identity = candidate["resource_lane"], candidate["stable_id"]
        source_version = candidate["revision_id"]
        if kind == "video":
            from openjiuwen.harness.personal_context.fetch.bilibili_media import video_materials

            data = await request_json(session, "x/web-interface/view", params={"bvid": identity})
            if str((data.get("owner") or {}).get("mid")) != uid or data.get("bvid") != identity:
                raise fetch_error("author_mismatch")
            title = _plain_text(data.get("title"))
            source_version = digest([title, data.get("desc"),
                                     [(page.get("cid"), page.get("duration")) for page in data.get("pages", [])]])
            body, image_refs, incomplete = await video_materials(self, session, media_session, data)
            original = f"https://www.bilibili.com/video/{identity}"
        elif kind == "article":
            data = await request_json(session, "x/article/viewinfo", params={"id": identity})
            if str(data.get("mid")) != uid:
                raise fetch_error("author_mismatch")
            raw = await request_bytes(session, f"https://www.bilibili.com/read/cv{identity}")
            try:
                document = etree.HTML(raw)
            except etree.LxmlError:
                raise fetch_error("article_body_unavailable") from None
            if document is None:
                raise fetch_error("article_body_unavailable")
            nodes = document.xpath('//*[contains(concat(" ", normalize-space(@class), " "), " article-holder ")]')
            if not nodes:
                raise fetch_error("article_body_unavailable")
            node = nodes[0]
            for unwanted in node.xpath(".//script|.//style"):
                unwanted.getparent().remove(unwanted)
            image_refs = []
            for image in node.xpath(".//img"):
                url = image.get("data-src") or image.get("src")
                if url:
                    image_refs.append((str(url), f"Image {len(image_refs) + 1}"))
                    image.tail = f"\n[Image {len(image_refs)}]\n" + (image.tail or "")
            body = "\n".join(text.strip() for text in node.itertext() if text.strip())
            title = _plain_text(data.get("title"))
            original, incomplete = f"https://www.bilibili.com/read/cv{identity}", False
        else:
            data = await request_json(session, "x/polymer/web-dynamic/v1/detail", params={"id": identity})
            item = data.get("item") or {}
            if str((item.get("modules", {}).get("module_author") or {}).get("mid")) != uid:
                raise fetch_error("author_mismatch")
            dynamic = item.get("modules", {}).get("module_dynamic") or {}
            major = dynamic.get("major") or {}
            opus = major.get("opus") or {}
            body = _plain_text((dynamic.get("desc") or {}).get("text") or (opus.get("summary") or {}).get("text"))
            title = _plain_text(opus.get("title")) or body[:80]
            pictures = (major.get("draw") or {}).get("items") or opus.get("pics") or []
            image_refs = [(str(v.get("src") or v.get("url") or ""), f"Image {i + 1}") for i, v in enumerate(pictures)]
            original, incomplete = f"https://www.bilibili.com/opus/{identity}", bool(opus.get("is_fold"))
            if opus:
                try:
                    full_text, full_images = await _opus_body(session, str(opus.get("opus_id") or identity), uid)
                    if full_text:
                        body, image_refs, incomplete = full_text, full_images, False
                    else:
                        incomplete = True
                except BaseError as exc:
                    if (exc.details or {}).get("scope") == "session":
                        raise
                    incomplete = True
            if item.get("type") == "DYNAMIC_TYPE_FORWARD":
                if not incomplete and not re.sub(r"\[Image \d+\]", "", body).strip():
                    return None, False
                origin = (item.get("orig") or {}).get("id_str")
                if origin and str(origin).isdigit():
                    body += f"\n\nForwarded work https://www.bilibili.com/opus/{origin}"
        if not re.sub(r"\[Image \d+\]", "", body).strip():
            if image_refs and not incomplete:
                return None, False
            return None, True
        content = f"# {title}\n\n{body}"[:1_900_000]
        if incomplete:
            content += "\n\n[部分内容尚未取得，后续采集将继续补充。]"
        metadata = {"provider": "bilibili", "uid": uid, "work_type": kind,
                    "source_version": source_version,
                    "published_at": candidate["candidate_time"], "incomplete": incomplete,
                    "image_count": len(image_refs), "image_captions": [caption for _, caption in image_refs[:8]]}
        revision = digest([content, [], len(image_refs)])
        values = dict(logical_id=f"bilibili:{kind}:{identity}", revision_id=revision, operation="upsert",
                      title=title, content=content, original_ref=original, metadata=metadata,
                      raw_snapshot=content)
        return RawChangeItem(**values), incomplete


async def _opus_body(session, identity, uid):
    data = await request_json(session, "x/polymer/web-dynamic/v1/opus/detail", params={"id": identity})
    item = data.get("item") or {}
    modules = item.get("modules") or []
    if not isinstance(modules, list):
        return "", []
    authors = [module.get("module_author") for module in modules if module.get("module_author")]
    if not authors or any(str(author.get("mid")) != uid for author in authors):
        raise fetch_error("author_mismatch")
    sections, images = [], []
    for module in modules:
        content = module.get("module_content") or {}
        for paragraph in content.get("paragraphs", []):
            text = paragraph.get("text") or {}
            words = "".join(str((node.get("word") or {}).get("words") or (node.get("rich") or {}).get("text") or "")
                            for node in text.get("nodes", []))
            if words.strip():
                sections.append(words.strip())
            for picture in (paragraph.get("pic") or {}).get("pics", []):
                url = picture.get("url")
                if url:
                    images.append((str(url), f"Image {len(images) + 1}"))
                    sections.append(f"[Image {len(images)}]")
    return "\n\n".join(sections), images
