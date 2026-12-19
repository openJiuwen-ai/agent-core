"""Bounded subtitle and audio-segment material collection."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
from urllib.parse import urlsplit

import aiohttp

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.fetch.bilibili_api import (
    api_session, check_state_io, fetch_error, read_state, request_bytes, request_json, run_state_io,
    state_path, validate_url, wbi_params, write_state,
)
from openjiuwen.harness.personal_context.path_safety import assert_existing_chain_is_plain, service_storage_segment

_LOGGER = logging.getLogger(__name__)
_HEAVY_MEDIA = asyncio.Lock()
_MAX_AUDIO_BYTES = 100 * 1024 * 1024
_TOTAL_AUDIO_BYTES = 512 * 1024 * 1024


def _timestamp(value: float, *, precise=False) -> str:
    if precise:
        milliseconds = int(value * 1000)
        seconds, fraction = divmod(milliseconds, 1000)
        return f"{seconds // 60:02d}:{seconds % 60:02d}.{fraction:03d}"
    seconds = int(value)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


async def _subtitles(session, bvid, cid, duration, *, aid=None, metadata=None):
    params = {"bvid": bvid, "cid": cid}
    endpoint = "x/player/v2"
    if aid is not None:
        nav = await request_json(session, "x/web-interface/nav")
        params = wbi_params({"aid": aid, "cid": cid}, nav)
        endpoint = "x/player/wbi/v2"
    data = await request_json(session, endpoint, params=params)
    subtitles = data.get("subtitle") or {}
    tracks = [v for v in subtitles.get("subtitles", []) if v.get("subtitle_url")]

    def language_family(value):
        return str(value).removeprefix("ai-").lower().replace("_", "-").split("-", 1)[0]

    original_language = language_family(subtitles.get("lan") or "zh-CN")
    tracks.sort(key=lambda v: (language_family(v.get("lan", "")) != original_language,
                               bool(v.get("ai_type") or str(v.get("lan", "")).startswith("ai-")),
                               str(v.get("lan", "")), str(v.get("id", ""))))
    if not tracks:
        return "", False
    track = tracks[0]
    mode = "automatic" if track.get("ai_type") or str(track.get("lan", "")).startswith("ai-") else "human"
    if metadata is not None:
        metadata["identity"] = [str(track.get("id", "")), str(track.get("lan", "")), mode,
                                urlsplit(str(track["subtitle_url"])).path]
    # Subtitle CDN requests never inherit the authenticated API session.
    async with api_session() as media:
        raw = await request_bytes(media, str(tracks[0]["subtitle_url"]), media=True, limit=4 * 1024 * 1024)
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise fetch_error("subtitle_unavailable")
    lines = payload.get("body") or []
    valid, previous_end, covered = [], 0.0, 0.0
    gap = False
    for line in lines:
        start, end = float(line.get("from", 0)), float(line.get("to", 0))
        text = str(line.get("content") or "").strip()
        if not text or not math.isfinite(start + end) or not 0 <= start < end <= duration + 10:
            continue
        gap = gap or start - previous_end > max(30, duration * 0.15)
        covered += max(0, end - max(start, previous_end))
        previous_end = max(previous_end, end)
        valid.append(f"[{_timestamp(start, precise=True)}–{_timestamp(end, precise=True)}] {text}")
    complete = bool(valid) and not gap and previous_end >= duration * 0.85 and covered >= duration * 0.5
    return f"Subtitles ({tracks[0].get('lan', 'unknown')}, {mode})\n" + "\n".join(valid) if valid else "", complete


def _cleanup_audio(root, home):
    """Only the media slot owner cleans this bounded pool; no active file is removed."""
    root.mkdir(parents=True, exist_ok=True)
    total = 0
    for index, path in enumerate(root.iterdir()):
        check_state_io()
        if index >= 1024:
            return _TOTAL_AUDIO_BYTES
        if path.suffix not in {".audio", ".part"}:
            continue
        assert_existing_chain_is_plain(path, stop=home)
        info = path.stat()
        if path.suffix == ".part" or time.time() - info.st_mtime > 7 * 86400:
            path.unlink(missing_ok=True)
        else:
            total += info.st_size
    return total


async def _audio_file(_session, url, path, *, available):
    return await run_state_io(_download_audio, url, path, available=available, timeout=300, media=True)


def _download_audio(url, path, *, available):
    try:
        return asyncio.run(_download_audio_owned(url, path, available=available))
    except (aiohttp.ClientError, TimeoutError):
        raise fetch_error("audio_unavailable") from None


async def _download_audio_owned(url, path, *, available):
    assert_existing_chain_is_plain(path, stop=path.parent)
    if path.exists():
        if 0 < path.stat().st_size <= _MAX_AUDIO_BYTES:
            return path
        path.unlink(missing_ok=True)
    if available <= 0:
        raise fetch_error("media_storage_full")
    temporary = path.with_suffix(".part")
    assert_existing_chain_is_plain(temporary, stop=path.parent)
    try:
        # Streaming avoids holding a complete long-video audio file in RAM.
        current = validate_url(url, media=True)
        async with api_session() as session:
            for _ in range(4):
                check_state_io()
                async with session.get(current, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        try:
                            current = validate_url(response.headers.get("Location", ""), media=True)
                        except ValueError:
                            raise fetch_error("untrusted_media") from None
                        continue
                    if response.status != 200:
                        raise fetch_error("audio_unavailable")
                    size = 0
                    with temporary.open("wb") as output:
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            check_state_io()
                            size += len(chunk)
                            if size > min(_MAX_AUDIO_BYTES, available):
                                raise fetch_error("media_storage_full")
                            output.write(chunk)
                    if not size:
                        raise fetch_error("empty_audio")
                    check_state_io()
                    temporary.replace(path)
                    return path
        raise fetch_error("too_many_redirects")
    finally:
        temporary.unlink(missing_ok=True)


async def _transcribe(reader, session, media_session, bvid, page, cache, *, source_revision=""):
    from openjiuwen.harness.personal_context.fetch.bilibili_reader import digest

    try:
        key = reader.audio_configuration_key() if reader.audio_configuration_key else ""
    except Exception:
        return "", False
    if not reader.audio_transcriber or not key:
        reader.speech_configuration_required = True
        return "", False
    duration = float(page["duration"])
    source_key = digest([bvid, str(page["cid"]), source_revision, duration, key])
    previous_audio = cache.get("audio_sources", {}).get(source_key)
    segments = cache.get(previous_audio, {}) if isinstance(previous_audio, str) else {}
    fallback = segments
    if _HEAVY_MEDIA.locked():
        return _segment_text(segments, duration), False
    await _HEAVY_MEDIA.acquire()
    path = None
    complete = False
    try:
        remaining = reader.media_budget["deadline"] - time.monotonic()
        if remaining <= 0 or reader.media_budget["audio_seconds"] <= 0:
            return _segment_text(segments, duration), False
        cid, duration = str(page["cid"]), float(page["duration"])
        async with asyncio.timeout(remaining):
            data = await request_json(session, "x/player/playurl", params={"bvid": bvid, "cid": cid, "fnval": 16})
            if data.get("is_preview"):
                raise fetch_error("preview_only")
            tracks = sorted((data.get("dash") or {}).get("audio") or [], key=lambda v: int(v.get("bandwidth") or 0))
            if not tracks:
                raise fetch_error("audio_unavailable")
            uid = reader.config.source["profile_url"].rstrip("/").rsplit("/", 1)[-1]
            choices = []
            for track in tracks:
                backups = track.get("backupUrl") or track.get("backup_url") or []
                candidates = [track.get("baseUrl") or track.get("base_url"),
                              *(backups if isinstance(backups, list) else [])]
                for candidate in candidates:
                    try:
                        url = validate_url(str(candidate or ""), media=True)
                    except (BaseError, ValueError):
                        continue
                    # CDN hosts and expiring signatures are not audio versions.
                    version = [track.get("id"), track.get("codecs"), track.get("bandwidth"), urlsplit(url).path,
                               track.get("segment_base") or track.get("SegmentBase")]
                    cache_key = digest([uid, bvid, cid, source_revision, duration, version, key])
                    if (url, cache_key) not in choices:
                        choices.append((url, cache_key))
            if not choices:
                raise fetch_error("untrusted_media")
            count = math.ceil(duration / 30)
            for _, cache_key in choices:
                cached = cache.get(cache_key, {})
                if isinstance(cached, dict) and all(str(i) in cached for i in range(count)):
                    segments = cached
                    break
            else:
                root, used = await run_state_io(_audio_pool, reader.home, media=True)
                for url, cache_key in choices:
                    try:
                        path = await _audio_file(media_session, url, root / f"{cache_key}.audio",
                                                 available=_TOTAL_AUDIO_BYTES - used)
                        break
                    except BaseError as exc:
                        if ((exc.details or {}).get("scope") == "session" or (exc.details or {}).get("reason") not in {
                                "untrusted_media", "audio_unavailable", "empty_audio", "too_many_redirects"}):
                            raise
                else:
                    raise fetch_error("audio_unavailable")
                segments = cache.get(cache_key, {})
                if not isinstance(segments, dict):
                    segments = {}
                cache[cache_key] = segments
                for index in range(count):
                    if str(index) in segments:
                        continue
                    start = max(0, index * 30 - (0.5 if index else 0))
                    length = min(duration - start, 30.5)
                    if reader.media_budget["audio_seconds"] < length:
                        break
                    if reader.audio_configuration_key() != key:
                        break
                    reader.media_budget["audio_seconds"] -= length
                    try:
                        text = await reader.audio_transcriber(path, start, length)
                    except Exception:
                        # One bad segment must not hide later speech in this P.
                        continue
                    # Empty recognition is not evidence that a spoken segment was covered.
                    if not isinstance(text, str) or not text.strip():
                        continue
                    if reader.audio_configuration_key() != key:
                        break
                    segments[str(index)] = text.strip()[:50_000]
                    if set(fallback).issubset(segments):
                        cache.setdefault("audio_sources", {})[source_key] = cache_key
                    await _save_cache(reader, bvid, cache)
            if set(fallback).issubset(segments):
                cache.setdefault("audio_sources", {})[source_key] = cache_key
        complete = all(str(i) in segments for i in range(count))
        return _segment_text(segments or fallback, duration), complete
    except BaseError as exc:
        if ((exc.details or {}).get("scope") == "session"
                or (exc.details or {}).get("reason") == "preview_only"):
            raise
        await _save_cache(reader, bvid, cache)
        return _segment_text(segments or fallback, duration), False
    except Exception:
        # Completed segments remain reusable, but do not turn into delivery receipts.
        await _save_cache(reader, bvid, cache)
        return _segment_text(segments or fallback, duration), False
    finally:
        try:
            if path is not None and complete:
                with contextlib.suppress(OSError):
                    await run_state_io(path.unlink, missing_ok=True, media=True)
        finally:
            _HEAVY_MEDIA.release()


def _segment_text(segments, duration):
    lines = []
    for index in range(math.ceil(duration / 30)):
        text = segments.get(str(index))
        if text:
            start = _timestamp(max(0, index * 30 - (0.5 if index else 0)))
            end = _timestamp(min(duration, (index + 1) * 30))
            lines.append(f"[{start}–{end}] {text}")
    return "Speech transcript (segment timestamps)\n" + "\n".join(lines) if lines else ""


def _subtitle_material(previous, current, complete):
    if complete:
        return current
    if not current:
        return previous
    if not previous:
        return current
    # Partial responses can add cues, but cannot erase cues acquired earlier.
    cues = {}
    for line in [*previous.splitlines()[1:], *current.splitlines()[1:]]:
        cues[line.split("]", 1)[0]] = line
    return current.splitlines()[0] + "\n" + "\n".join(line for _, line in sorted(cues.items()))


def _cache_path(reader, bvid):
    if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
        raise ValueError("invalid Bilibili video cache identity")
    return state_path(reader.home, "bilibili", service_storage_segment(reader.config.service_id), f"{bvid}.json")


def _audio_pool(home):
    root = state_path(home, "bilibili", "audio")
    return root, _cleanup_audio(root, home)


def _read_cache(reader, bvid):
    return read_state(_cache_path(reader, bvid))


def _write_cache(reader, bvid, cache):
    write_state(_cache_path(reader, bvid), cache)


async def _save_cache(reader, bvid, cache):
    try:
        await run_state_io(_write_cache, reader, bvid, cache)
    except (OSError, ValueError):
        _LOGGER.warning("PCS Bilibili transcript cache could not be saved")


async def video_materials(reader, session, media_session, data):
    from openjiuwen.harness.personal_context.fetch.bilibili_reader import _SPEECH_TRANSCRIPT_NOTICE, digest

    bvid = str(data["bvid"])
    if data.get("is_upower_exclusive") or (data.get("rights") or {}).get("pay"):
        raise fetch_error("restricted_video")
    try:
        cache = await run_state_io(_read_cache, reader, bvid)
    except (OSError, ValueError):
        cache = {}
    description = str(data.get("desc") or "").strip()
    sections = [f"Author description\n{description}"] if description else []
    incomplete = False
    has_transcript = False
    pages = data.get("pages") or []
    if not pages:
        return "\n\n".join(sections), [], True
    meaningful = bool(description)
    for page in pages[:100]:
        if time.monotonic() >= reader.media_budget["deadline"]:
            incomplete = True
            break
        duration = float(page.get("duration") or 0)
        if not math.isfinite(duration) or duration <= 0:
            incomplete = True
            continue
        try:
            async with asyncio.timeout(max(0, reader.media_budget["deadline"] - time.monotonic())):
                subtitle_metadata = {}
                try:
                    text, complete = await _subtitles(session, bvid, page["cid"], duration,
                                                      aid=data.get("aid"), metadata=subtitle_metadata)
                except BaseError as exc:
                    if (exc.details or {}).get("scope") == "session":
                        raise
                    text, complete = "", False
                except (OSError, ValueError, TypeError, KeyError):
                    text, complete = "", False
                material_key = "subtitle:" + digest([bvid, page["cid"], duration])
                track_key = "subtitle_track:" + digest([bvid, page["cid"], duration])
                identity = subtitle_metadata.get("identity")
                previous = cache.get(material_key, "")
                if identity is not None and identity != cache.get(track_key):
                    previous = ""
                text = _subtitle_material(previous, text, complete)
                if text:
                    cache[material_key] = text
                    if identity is not None:
                        cache[track_key] = identity
                heading = (f"## P{page['page']} {page.get('part', '')}\n"
                           f"https://www.bilibili.com/video/{bvid}?p={page['page']}\n")
                section_index = len(sections)
                sections.append(heading + (text or "[视频内容待补]"))
                meaningful = meaningful or bool(text)
                if not complete:
                    transcript, audio_complete = await _transcribe(
                        reader, session, media_session, bvid, page, cache,
                        source_revision=digest([bvid, page["cid"], duration]))
                    if transcript:
                        has_transcript = True
                        text = "\n\n".join(v for v in (text, transcript) if v)
                    complete = complete or audio_complete
                incomplete = incomplete or not complete
                meaningful = meaningful or bool(text)
                sections[section_index] = heading + (text or "[视频内容待补]")
        except BaseError as exc:
            if ((exc.details or {}).get("scope") == "session"
                    or (exc.details or {}).get("reason") == "preview_only"):
                raise
            incomplete = True
        except Exception:
            incomplete = True
    await _save_cache(reader, bvid, cache)
    body = "\n\n".join(sections) if meaningful else ""
    if has_transcript:
        body = f"{_SPEECH_TRANSCRIPT_NOTICE}\n\n{body}"
    return body, [], incomplete or len(pages) > 100
