"""Public Toutiao profile article provider for the embedded PersonalContext core."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from typing import Any, Callable
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    candidate_in_time_range,
    select_latest_candidates,
)
from openjiuwen.harness.personal_context.fetch.retry import (
    classify_payload_error,
    classify_transport_error,
    is_candidate_read_error,
    root_provider_error,
    retry_provider_read,
)
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

_LOGGER = logging.getLogger(__name__)

_BATCH_SIZE = 20
_DEFAULT_MAX_ITEMS = 20
_MAX_PAGES = 100
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_RAW_BYTES = 2 * 1024 * 1024
_MAX_CONTENT_CHARS = 2_000_000
_MAX_TEXT_FIELD_CHARS = 4_096
_REQUEST_TIMEOUT_SECONDS = 30
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
_ARTICLE_ERROR_SCOPE = "article"
_SESSION_ERROR_SCOPE = "session"


def _validated_article_candidate(candidate: Mapping[str, object]) -> tuple[dict[str, object], str]:
    if not isinstance(candidate, Mapping):
        raise _article_error("Toutiao candidate is invalid")
    for field_name in ("stable_id", "revision_id", "candidate_time", "resource_lane", "locator"):
        value = candidate.get(field_name)
        if not isinstance(value, str) or not value.strip():
            raise _article_error("Toutiao candidate is invalid")
    raw_article = candidate.get("article")
    if not isinstance(raw_article, Mapping):
        raise _article_error("Toutiao candidate has no article metadata")
    article = dict(raw_article)
    article_id = _article_id(article)
    if not article_id or article_id != candidate["stable_id"] or len(article_id) > 256:
        raise _article_error("Toutiao candidate has no stable ID")
    return article, article_id


def _candidate_item_ref(candidate: object, *, offset: int) -> str:
    if isinstance(candidate, Mapping):
        for key in ("stable_id", "locator"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:256]
    return f"toutiao-candidate-{offset}"


def _scoped_error(message: str, *, scope: str, cause: BaseException | None = None) -> BaseError:
    return build_error(
        StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR,
        error_msg=message,
        details={"scope": scope},
        cause=cause,
    )


def _article_error(message: str, cause: BaseException | None = None) -> BaseError:
    return _scoped_error(message, scope=_ARTICLE_ERROR_SCOPE, cause=cause)


def _session_error(message: str, cause: BaseException | None = None) -> BaseError:
    return _scoped_error(message, scope=_SESSION_ERROR_SCOPE, cause=cause)


def _error_scope(exc: BaseError) -> object:
    details = getattr(exc, "details", None)
    return details.get("scope") if isinstance(details, Mapping) else None


def _is_isolatable_article_error(exc: BaseError) -> bool:
    """Keep session-wide failures fatal while isolating one article's own errors."""

    scope = _error_scope(exc)
    if scope == _SESSION_ERROR_SCOPE:
        return False
    return scope == _ARTICLE_ERROR_SCOPE or is_candidate_read_error(exc)


def _is_session_wide_error(exc: BaseError) -> bool:
    """Return whether an article read error invalidates the provider session."""

    if _error_scope(exc) == _SESSION_ERROR_SCOPE:
        return True
    root = root_provider_error(exc)
    if isinstance(root, aiohttp.ClientResponseError):
        return root.status in {401, 403}
    return isinstance(root, (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError))


def _article_failure(offset: int, item_ref: str) -> dict[str, object]:
    return {
        "offset": offset,
        "item_ref": item_ref,
        "code": StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR.code,
        "message": "条目读取或解析失败",
    }


class ToutiaoReaderFetchService(ContextFetchService):
    """Read public articles from one Toutiao profile without login or persistent cookies."""

    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id
        try:
            _validate_selection_cursor(cursor)
            source_url = _source_url(self._config)
            token = _profile_token(source_url)
            timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS)
            headers = {"Accept": "application/json,text/html", "User-Agent": _USER_AGENT}
            max_items = self._config.max_items_per_run or _DEFAULT_MAX_ITEMS

            def selected(articles: list[dict[str, Any]]) -> tuple[dict[str, object], ...]:
                candidates = tuple(
                    _candidate(
                        article,
                        profile_token=token,
                        source_url=source_url,
                        time_range=self._config.time_range,
                        run_started_at=run_started_at,
                    )
                    for article in articles
                )
                filtered = tuple(candidate for candidate in candidates if candidate is not None)
                return select_latest_candidates(
                    filtered, cursor, max_items, retry_quarantined=include_failed
                )

            async with aiohttp.ClientSession(
                timeout=timeout,
                headers=headers,
                cookie_jar=aiohttp.CookieJar(),
            ) as session:
                await _bootstrap_profile(session, source_url)
                profile_referer = f"https://www.toutiao.com/c/user/token/{token}/"
                articles = await _fetch_article_list(
                    session,
                    token,
                    referer=profile_referer,
                    stop_when=lambda records: len(selected(records)) >= max_items,
                )
            return selected(articles)
        except asyncio.CancelledError:
            raise
        except BaseError:
            raise
        except Exception as exc:
            raise _fetch_error("Toutiao article preparation failed", exc) from None

    async def fetch(
        self,
        *,
        run_id: str,
        cursor: dict[str, object] | None,
        candidates: tuple[dict[str, object], ...],
    ) -> AsyncIterator[FetchBatch]:
        try:
            source_url = _source_url(self._config)
            token = _profile_token(source_url)
            next_cursor = dict(cursor) if cursor is not None else {}

            timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS)
            headers = {"Accept": "application/json,text/html", "User-Agent": _USER_AGENT}
            async with aiohttp.ClientSession(
                timeout=timeout,
                headers=headers,
                cookie_jar=aiohttp.CookieJar(),
            ) as session:
                await _bootstrap_profile(session, source_url)
                profile_referer = f"https://www.toutiao.com/c/user/token/{token}/"
                if not candidates:
                    yield FetchBatch(batch_id="batch-0", items=(), next_cursor=next_cursor)
                    return
                for index in range(0, len(candidates), _BATCH_SIZE):
                    items: list[RawChangeItem] = []
                    success_offsets: list[int] = []
                    skipped_offsets: list[int] = []
                    failures: list[dict[str, object]] = []
                    end = index + _BATCH_SIZE
                    chunk = candidates[index:end]
                    for offset, candidate in enumerate(chunk):
                        item_ref = _candidate_item_ref(candidate, offset=offset)
                        try:
                            article, article_id = _validated_article_candidate(candidate)
                            (
                                article_body,
                                raw_snapshot,
                                updated_value,
                                content_truncated,
                                content_fallback,
                            ) = await _fetch_article_body(session, article, referer=profile_referer)
                            from openjiuwen.harness.personal_context.visual_assets import (
                                image_references, text_without_images, toutiao_assets,
                            )
                            references = image_references(article_body)
                            text_body = text_without_images(article_body) if references else article_body
                            if references and not text_body.strip() and not self._vision_enabled:
                                skipped_offsets.append(offset)
                                continue
                            images = ()
                            if references and self._vision_enabled:
                                images = await toutiao_assets(article_body, home=self._home,
                                                             service_id=self._config.service_id, run_id=run_id)
                            item = _change_item(
                                article,
                                article_id=article_id,
                                profile_token=token,
                                source_url=source_url,
                                body=article_body,
                                raw_snapshot=raw_snapshot,
                                updated_value=updated_value,
                                content_truncated=content_truncated,
                                content_fallback=content_fallback,
                            )
                            if references:
                                item = item.model_copy(update={"images": images, "text_content": text_body,
                                                              "visual_text": text_body if not images else None})
                            items.append(item)
                        except BaseError as exc:
                            if not _is_isolatable_article_error(exc):
                                raise
                            failures.append(_article_failure(offset, item_ref))
                            continue
                        except (TypeError, ValueError):
                            failures.append(_article_failure(offset, item_ref))
                            continue
                        success_offsets.append(offset)
                    yield FetchBatch(
                        batch_id=f"batch-{index // _BATCH_SIZE}",
                        items=tuple(items),
                        attempted_count=len(chunk),
                        success_offsets=tuple(success_offsets),
                        skipped_offsets=tuple(skipped_offsets),
                        failures=tuple(failures),
                        next_cursor=next_cursor,
                    )
        except asyncio.CancelledError:
            raise
        except BaseError:
            raise
        except Exception as exc:
            raise _fetch_error("Toutiao public article fetch failed", exc) from None


async def _fetch_article_list(
    session: Any,
    token: str,
    *,
    referer: str,
    stop_when: Callable[[list[dict[str, Any]]], bool],
) -> list[dict[str, Any]]:
    url = "https://www.toutiao.com/api/pc/feed/"
    articles: list[dict[str, Any]] = []
    article_ids: set[str] = set()
    max_behot_time = "0"
    seen_tokens = {max_behot_time}
    for _ in range(_MAX_PAGES):
        payload = await _request_json(
            session,
            url,
            params={
                "category": "pc_profile_article",
                "utm_source": "toutiao",
                "visit_user_token": token,
                "max_behot_time": max_behot_time,
            },
            headers={"Referer": referer},
        )
        if payload == {} and articles:
            return articles
        page, next_token = _list_page(payload)
        if not page:
            return articles
        for article in page:
            article_id = _article_id(article)
            if article_id and article_id in article_ids:
                continue
            if article_id:
                article_ids.add(article_id)
            articles.append(article)
        if not next_token:
            return articles
        if next_token in seen_tokens:
            raise _fetch_error("Toutiao article list pagination token did not advance")
        if stop_when(articles):
            return articles
        seen_tokens.add(next_token)
        max_behot_time = next_token
    raise _fetch_error("Toutiao article list pagination exceeded the limit")


async def _bootstrap_profile(session: Any, source_url: str) -> None:
    await _request_body(
        session,
        _with_wid(source_url),
        headers={"Referer": source_url},
    )


def _validate_selection_cursor(cursor: dict[str, object] | None) -> None:
    if cursor is None:
        return
    if not isinstance(cursor, Mapping) or set(cursor) - {"_selection"}:
        raise ValueError("Toutiao cursor contains unsupported fields")


def _candidate(
    article: Mapping[str, object],
    *,
    profile_token: str,
    source_url: str,
    time_range: Mapping[str, object],
    run_started_at: datetime,
) -> dict[str, object] | None:
    article_id = _article_id(article)
    if not article_id:
        raise _fetch_error("Toutiao article has no stable ID")
    timestamp = _effective_timestamp(article, now=run_started_at)
    if timestamp <= 0:
        # A single time-less card must not abort the whole run: the feed occasionally
        # omits every time field, and dropping one article is better than losing the
        # batch. The warning keeps the skip visible instead of a silent empty run.
        # Unfiltered runs keep an explicit "unknown, assume oldest" marker.
        if time_range.get("mode") != "all":
            _LOGGER.warning(
                "Toutiao article %s has no usable published or updated time; skipping it",
                article_id,
            )
            return None
        candidate_time = "1970-01-01T00:00:00Z"
    else:
        candidate_time = datetime.fromtimestamp(timestamp, tz=UTC).isoformat().replace("+00:00", "Z")
    if not candidate_in_time_range(candidate_time, time_range, run_started_at):
        return None
    updated_value = _updated_value(article)
    updated_timestamp = _timestamp_number(updated_value)
    revision_id = (
        str(updated_value)
        if updated_value is not None and updated_timestamp > 0
        else hashlib.sha256(
            json.dumps(dict(article), ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
    )
    return {
        "stable_id": article_id,
        "revision_id": revision_id,
        "candidate_time": candidate_time,
        "resource_lane": "article",
        "locator": _article_url(article, article_id),
        "article": dict(article),
        "profile_token": profile_token,
        "source_url": source_url,
    }


async def _fetch_article_body(
    session: Any,
    article: Mapping[str, object],
    *,
    referer: str,
) -> tuple[str, bytes | None, object | None, bool, bool]:
    inline = _content_value(article)
    abstract = _content_value({"content": article.get("abstract") or article.get("description")})
    fallback = inline or abstract
    try:
        article_id = _article_id(article)
        url = f"https://www.toutiao.com/article/{article_id}/"
        body = await _request_body(session, url, headers={"Referer": referer})
        record = _payload(body)
        record = _unwrap_record(record)
        content = _content_value(record)
        if not content:
            raise _article_error("Toutiao article body is unavailable")
        bounded, truncated = _bounded_content(content)
        return (
            bounded,
            body if len(body) <= _MAX_RAW_BYTES else None,
            _updated_value(record) or _updated_value(article),
            truncated,
            False,
        )
    except BaseError as exc:
        from openjiuwen.harness.personal_context.visual_assets import text_without_images
        if not fallback or not text_without_images(fallback).strip() or _is_session_wide_error(exc):
            raise
        raw = json.dumps(dict(article), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        content, truncated = _bounded_content(fallback)
        return content, raw if len(raw) <= _MAX_RAW_BYTES else None, _updated_value(article), truncated, True


def _source_url(config: PersonalContextFetchServiceConfig) -> str:
    value = config.source.get("profile_url")
    if not isinstance(value, str) or not value:
        raise _fetch_error("Toutiao profile URL is invalid")
    _profile_token(value)
    return value


def _profile_token(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.scheme.casefold() != "https" or not _is_allowed_host(host, "toutiao.com"):
        raise _fetch_error("Toutiao profile URL is invalid")
    if len(parts) != 4 or parts[:3] != ["c", "user", "token"]:
        raise _fetch_error("Toutiao profile URL is invalid")
    token = parts[3]
    # Public profile tokens are URL-safe base64-like values; historical
    # profile URLs can retain one or two ``=`` padding characters at the end.
    if len(token) > 256 or not re.fullmatch(r"[A-Za-z0-9._-]+={0,2}", token):
        raise _fetch_error("Toutiao profile URL is invalid")
    return token


def _with_wid(url: str) -> str:
    parsed = urlsplit(url)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    if not any(key == "wid" for key, _value in query):
        query.append(("wid", str(int(time.time() * 1000))))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


def _list_page(payload: object) -> tuple[list[dict[str, Any]], str | None]:
    if isinstance(payload, list):
        return [dict(item) for item in payload if isinstance(item, Mapping)], None
    if not isinstance(payload, Mapping):
        raise _fetch_error("Toutiao article list response is invalid")
    raw_data = payload.get("data")
    if isinstance(raw_data, list):
        page = [dict(item) for item in raw_data if isinstance(item, Mapping)]
    elif isinstance(raw_data, Mapping):
        nested = raw_data.get("data") or raw_data.get("list") or raw_data.get("items")
        if not isinstance(nested, list):
            raise _fetch_error("Toutiao article list response is invalid")
        page = [dict(item) for item in nested if isinstance(item, Mapping)]
    else:
        nested = payload.get("list") or payload.get("items")
        if not isinstance(nested, list):
            raise _fetch_error("Toutiao article list response is invalid")
        page = [dict(item) for item in nested if isinstance(item, Mapping)]
    next_token = _next_token(payload)
    return page, next_token


def _next_token(payload: Mapping[str, object]) -> str | None:
    for container_name in ("next", "next_info", "extra"):
        container = payload.get(container_name)
        if isinstance(container, Mapping):
            for key in ("max_behot_time", "max_behot_time_str", "behot_time", "next_max_behot_time"):
                value = container.get(key)
                if isinstance(value, (str, int, float)) and str(value):
                    return str(value)
    for key in ("max_behot_time", "max_behot_time_str", "next_max_behot_time"):
        value = payload.get(key)
        if isinstance(value, (str, int, float)) and str(value):
            return str(value)
    return None


def _unwrap_record(payload: object) -> dict[str, Any]:
    if isinstance(payload, Mapping):
        data = payload.get("data")
        if isinstance(data, Mapping):
            if isinstance(data.get("article"), Mapping):
                return dict(data["article"])
            if isinstance(data.get("articleInfo"), Mapping):
                return dict(data["articleInfo"])
            return dict(data)
        return dict(payload)
    raise _session_error("Toutiao article body response is invalid")


def _content_value(record: Mapping[str, object]) -> str:
    for key in ("content", "body", "html", "text"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return _html_to_text(value)
    return ""


def _bounded_content(value: str) -> tuple[str, bool]:
    text = _html_to_text(value)
    if not text:
        raise _article_error("Toutiao article body is empty")
    return text[:_MAX_CONTENT_CHARS], len(text) > _MAX_CONTENT_CHARS


def _html_to_text(value: str) -> str:
    text = html.unescape(value)

    def preserve_image(match: re.Match[str]) -> str:
        src = re.search(r'''\b(?:src|data-src)\s*=\s*["']([^"']+)["']''', match.group(0), re.IGNORECASE)
        if src is None:
            return ""
        url = src.group(1).replace(" ", "%20").replace(")", "%29").replace("(", "%28")
        return f"\n![]({url})\n"
    text = re.sub(r"<img\b[^>]*>", preserve_image, text, flags=re.IGNORECASE)
    text = re.sub(r"<(?:br\s*/?|/p|/div|/h[1-6]|/li)>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _change_item(
    article: Mapping[str, object],
    *,
    article_id: str,
    profile_token: str,
    source_url: str,
    body: str,
    raw_snapshot: bytes | None,
    updated_value: object | None,
    content_truncated: bool,
    content_fallback: bool,
) -> RawChangeItem:
    title = _bounded_text(article.get("title"), fallback=article_id)
    article_url = _article_url(article, article_id)
    updated_timestamp = _timestamp_number(updated_value)
    revision = _revision_id(body, updated_value, updated_timestamp)
    metadata: dict[str, object] = {
        "platform": "toutiao",
        "profile_token": profile_token,
        "article_id": article_id,
        "profile_url": source_url,
        "published_at": _timestamp_text(article.get("publish_time") or article.get("publishTime")),
        "updated_at": _timestamp_text(updated_value),
        "content_truncated": content_truncated,
        "content_fallback": content_fallback,
        "raw_snapshot_omitted": raw_snapshot is None,
    }
    return RawChangeItem(
        logical_id=f"toutiao_reader:article:{article_id}",
        revision_id=revision,
        operation="upsert",
        title=title,
        content=body,
        original_ref=article_url,
        metadata=metadata,
        raw_snapshot=raw_snapshot,
    )


def _article_url(article: Mapping[str, object], article_id: str) -> str:
    value = article.get("article_url") or article.get("url")
    if isinstance(value, str) and value.startswith("https://"):
        parsed = urlsplit(value)
        host = (parsed.hostname or "").casefold()
        if not parsed.username and not parsed.password and _is_allowed_host(host, "toutiao.com"):
            return value.split("?", 1)[0].split("#", 1)[0]
    return f"https://www.toutiao.com/article/{article_id}/"


def _article_id(article: Mapping[str, object]) -> str:
    for key in ("item_id", "group_id", "id", "itemId", "groupId", "article_id"):
        value = article.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            text = str(value).strip()
            if len(text) <= 256 and re.fullmatch(r"[A-Za-z0-9._-]+", text):
                return text
    return ""


def _updated_value(article: Mapping[str, object]) -> object | None:
    for key in ("updated", "updated_at", "updated_time", "update_time"):
        if article.get(key) is not None:
            return article[key]
    return None


def _effective_timestamp(article: Mapping[str, object], *, now: datetime) -> float:
    absolute: list[float] = []
    relative: list[float] = []
    for key in (
        "publish_time",
        "publishTime",
        "published_at",
        "behot_time",
        "create_time",
        "createTime",
        "datetime",
        "updated",
        "updated_at",
        "updated_time",
        "update_time",
    ):
        value = article.get(key)
        timestamp = _timestamp_number(value)
        if timestamp > 0:
            absolute.append(timestamp)
            continue
        # ``behot_time`` carries a relative label (``1天内``) on newer feed payloads
        # instead of an epoch. Prefer any absolute field when one exists, and only fall
        # back to the approximation when the label is the sole time information.
        timestamp = _relative_timestamp(value, now=now)
        if timestamp > 0:
            relative.append(timestamp)
    if absolute:
        return max(absolute)
    return max(relative, default=0.0)


def _timestamp_number(value: object) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            result = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return 0.0
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            result = parsed.timestamp()
    else:
        return 0.0
    if not math.isfinite(result):
        return 0.0
    for _ in range(6):
        if abs(result) < 100_000_000_000:
            break
        result /= 1000
    return result if math.isfinite(result) and 0 <= result < 100_000_000_000 else 0.0


_RELATIVE_TIME_PATTERN = re.compile(r"(\d+)\s*(秒|分钟|小时|天|周)(以前|前|内)")
_RELATIVE_UNIT_SECONDS = {"秒": 1.0, "分钟": 60.0, "小时": 3600.0, "天": 86_400.0, "周": 604_800.0}
_RELATIVE_FIXED_AGE_SECONDS = {"刚刚": 0.0, "昨天": 86_400.0, "前天": 172_800.0}


def _relative_timestamp(value: object, *, now: datetime) -> float:
    """Resolve a relative Toutiao time label (``1天内``, ``3小时前``, ``昨天``) to an epoch.

    The label is relative to the moment the feed was read, so the run start time is the
    anchor. ``N天内`` only gives an upper bound; it is anchored to the newest edge so a
    genuinely recent article is never dropped by a recent-days filter.
    """

    if not isinstance(value, str):
        return 0.0
    text = value.strip()
    age = _RELATIVE_FIXED_AGE_SECONDS.get(text)
    if age is None:
        matched = _RELATIVE_TIME_PATTERN.fullmatch(text)
        if matched is None:
            return 0.0
        if matched.group(3) == "内":
            age = 0.0
        else:
            age = float(matched.group(1)) * _RELATIVE_UNIT_SECONDS[matched.group(2)]
    anchor = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return anchor.timestamp() - age


def _is_allowed_host(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith(f".{suffix}")


def _timestamp_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _revision_id(body: str, updated_value: object | None, updated_timestamp: float) -> str:
    if updated_value is not None and updated_timestamp > 0:
        return str(updated_value)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _bounded_text(value: object, *, fallback: str) -> str:
    text = str(value).strip() if value is not None else ""
    return (text or fallback)[:_MAX_TEXT_FIELD_CHARS]


def _payload(body: bytes, *, allow_html: bool = True) -> object:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as parse_error:
        if not allow_html:
            raise _session_error("Toutiao response is not valid JSON") from parse_error
        text = body.decode("utf-8", errors="replace")
        match = re.search(r"<script[^>]+id=[\"']RENDER_DATA[\"'][^>]*>(.*?)</script>", text, re.DOTALL | re.IGNORECASE)
        if match:
            raw = match.group(1).strip()
            # Decode JSON before HTML entities in its article content.
            for candidate in (raw, unquote(raw)):
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    continue
            raw = html.unescape(raw)
            for candidate in (unquote(raw), raw):
                try:
                    return json.loads(html.unescape(candidate))
                except json.JSONDecodeError:
                    continue
            raise _session_error("Toutiao embedded page data is invalid", parse_error) from None
        lowered = text.casefold()
        if any(marker in lowered for marker in ("captcha", "verify", "robot", "访问验证", "安全验证")):
            raise _session_error("Toutiao page was rejected by the public endpoint") from parse_error
        raise _session_error("Toutiao response page structure is invalid") from parse_error


async def _request_body(
    session: Any,
    url: str,
    *,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    try:
        return await retry_provider_read(
            lambda: _request_body_once(session, url, params=params, headers=headers),
            provider="toutiao_reader",
            operation_name="body_http_read",
            classify=_reader_retry_reason,
        )
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _fetch_error("Toutiao request failed", exc) from None


async def _request_json(
    session: Any,
    url: str,
    *,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> object:
    async def read_and_parse_once() -> object:
        body = await _request_body_once(session, url, params=params, headers=headers)
        return _payload(body, allow_html=False)

    try:
        return await retry_provider_read(
            read_and_parse_once,
            provider="toutiao_reader",
            operation_name="list_json_http_read",
            classify=_reader_retry_reason,
        )
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _fetch_error("Toutiao request failed", exc) from None


def _reader_retry_reason(exc: BaseException) -> str | None:
    return classify_transport_error(exc) or classify_payload_error(exc)


async def _request_body_once(
    session: Any,
    url: str,
    *,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    try:
        current_url = url
        current_params = params
        for _redirect in range(6):
            async with session.get(
                current_url,
                params=current_params,
                headers=headers,
                allow_redirects=False,
            ) as response:
                status = int(getattr(response, "status", 0))
                if status in {301, 302, 303, 307, 308}:
                    location = getattr(response, "headers", {}).get("Location")
                    if not isinstance(location, str) or not location:
                        raise _fetch_error("Toutiao redirect is invalid")
                    redirected = urljoin(current_url, location)
                    parsed = urlsplit(redirected)
                    if parsed.scheme != "https" or not _is_allowed_host(
                        (parsed.hostname or "").casefold(), "toutiao.com"
                    ):
                        raise _fetch_error("Toutiao redirect left the allowed host")
                    current_url = redirected
                    current_params = None
                    continue
                if status < 200 or status >= 300:
                    response.raise_for_status()
                    raise RuntimeError("Toutiao request returned an unsuccessful HTTP status")
                body = await _read_response_body(response)
                if not body:
                    raise EOFError("Toutiao response body is empty")
                return body
        raise _fetch_error("Toutiao request redirected too many times")
    except asyncio.CancelledError:
        raise
    except BaseError:
        raise
    except Exception as exc:
        raise _fetch_error("Toutiao request failed", exc) from None


async def _read_response_body(response: Any) -> bytes:
    headers = getattr(response, "headers", {})
    content_length = headers.get("Content-Length") if hasattr(headers, "get") else None
    if content_length is not None:
        try:
            if int(content_length) > _MAX_RESPONSE_BYTES:
                raise _fetch_error("Toutiao response exceeds the size limit")
        except ValueError as exc:
            raise _fetch_error("Toutiao response size is invalid", exc) from None
    stream = getattr(response, "content", None)
    if stream is not None and hasattr(stream, "iter_chunked"):
        chunks: list[bytes] = []
        total = 0
        async for chunk in stream.iter_chunked(64 * 1024):
            if not isinstance(chunk, bytes):
                raise _fetch_error("Toutiao response body is invalid")
            total += len(chunk)
            if total > _MAX_RESPONSE_BYTES:
                raise _fetch_error("Toutiao response exceeds the size limit")
            chunks.append(chunk)
        return b"".join(chunks)
    read = getattr(response, "read", None)
    if callable(read):
        body = await read()
        if not isinstance(body, bytes) or len(body) > _MAX_RESPONSE_BYTES:
            raise _fetch_error("Toutiao response body is invalid or too large")
        return body
    json_method = getattr(response, "json", None)
    if callable(json_method):
        payload = await json_method()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if len(body) > _MAX_RESPONSE_BYTES:
            raise _fetch_error("Toutiao response exceeds the size limit")
        return body
    raise _fetch_error("Toutiao response body is unavailable")


def _fetch_error(message: str, cause: BaseException | None = None) -> BaseError:
    return build_error(StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR, error_msg=message, cause=cause)
