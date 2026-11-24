# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""License-cleared image search for deck images.

Searches Pexels and Pixabay when keyed, then Openverse and Wikimedia.
Only CC0, public domain, Pexels, Pixabay, CC BY, and CC BY-SA are kept.
One metadata-ranked original is downloaded and recorded in image_sources.json.
"""

from __future__ import annotations

import io
import ipaddress
import json
import os
import re
import socket
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlencode, urlsplit

from PIL import Image, ImageOps

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.tool.base import Tool, ToolCard
from openjiuwen.harness.prompts.tools import build_tool_card
from openjiuwen.harness.tools.web import _http

USER_AGENT = "openjiuwen-ppt/1.0 (image search)"
_NO_ATTRIBUTION = "no-attribution"
_ATTRIBUTION = "attribution-required"
_MIN_PIXELS = 800 * 600
_DEFAULT_MIN_WIDTH = 1200
_DEFAULT_MIN_HEIGHT = 800
_PAGE_SIZE = 8
_TIMEOUT = 12
_MAX_BYTES = 12 * 1024 * 1024
_ZERO_CONFIG = ("openverse", "wikimedia")
_KEYED = ("pexels", "pixabay")
_ACCEPTED_EXT = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
_FORMAT_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "TIFF": ".tif"}

_NO_ATTRIBUTION_TOKENS = (
    "cc0",
    "public domain",
    "publicdomain",
    "creativecommons.org/publicdomain/",
    "pexels license",
    "pixabay content license",
    "pixabay license",
)
_ATTRIBUTION_TOKENS = (
    "cc by",
    "cc-by",
    "by-sa",
    "by sa",
    "creativecommons.org/licenses/by/",
    "creativecommons.org/licenses/by-sa/",
)
_REJECTED_TOKENS = (
    "by-nc",
    "by nc",
    "noncommercial",
    "non-commercial",
    "by-nd",
    "by nd",
    "no derivatives",
    "noderivatives",
    "all rights reserved",
)
_LICENSE_CANON = {
    "cc0": "CC0",
    "cc 0": "CC0",
    "public domain": "Public Domain",
    "publicdomain": "Public Domain",
    "pdm": "Public Domain",
    "pexels license": "Pexels License",
    "pixabay content license": "Pixabay Content License",
    "pixabay license": "Pixabay Content License",
}
_CC_PATTERN = re.compile(
    r"^\s*cc[\s-]+(by(?:[\s-]+(?:sa|nc|nd))*)\s*([0-9.]*)\s*$",
    re.IGNORECASE,
)
_PROVIDER_LABELS = {
    "openverse": "Openverse",
    "wikimedia": "Wikimedia Commons",
    "pexels": "Pexels",
    "pixabay": "Pixabay",
}
_NOISE_WORDS = frozenset({
    "claude", "openai", "gpt", "gemini", "copilot", "chatgpt", "midjourney",
    "stable", "diffusion", "dall-e", "cursor", "anthropic", "microsoft",
    "google", "apple", "meta", "nvidia", "tesla",
    "using", "with", "from", "that", "this", "have", "been", "will",
    "into", "more", "also", "very", "some", "than", "them", "other",
})
_SOFT_NOISE = frozenset({
    "ai", "code", "software", "system", "digital", "platform", "solution",
    "application", "interface", "framework", "algorithm", "api", "sdk",
    "assistant", "tool", "service", "technology", "tech", "program",
    "professional", "editorial", "commercial", "premium", "stock",
    "photo", "photograph", "photography", "image", "picture", "visual",
    "background", "hero", "cover", "banner", "wallpaper",
    "high", "quality", "resolution", "sharp", "clean", "cinematic",
    "dramatic", "lighting", "light", "modern", "natural", "visible",
})
_TOKEN_STRIP = ".,;:!?\"'()[]{}，。；：！？、"
_MATCH_SPLIT = re.compile(r"""[\s\-_./:;,'"()[\]{}]+""")
_ASCII_TOKEN = re.compile(r"[a-z0-9]+")
_INFRA = re.compile(
    r"(?<![a-z])(?:stations?|subways?|metro|rail(?:way|road)?s?|transit"
    r"|airports?|bus(?:es)?)(?![a-z])|地铁|车站|轨道"
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_BLOCKED_HOSTS = {"localhost", "localhost.localdomain", "0.0.0.0", "::1"}


class DownloadQualityError(ValueError):
    """A downloaded file failed the size or readability check."""


class _MissingKey(RuntimeError):
    """A keyed provider was selected without its API key."""


@dataclass
class ImageQuery:
    """One image search passed to the providers."""

    query: str
    orientation: str = ""
    min_width: int = _DEFAULT_MIN_WIDTH
    min_height: int = _DEFAULT_MIN_HEIGHT
    required_terms: tuple[str, ...] = ()


@dataclass
class ImageHit:
    """One license-cleared provider result."""

    provider: str
    title: str
    download_url: str
    license_name: str
    license_tier: str
    author: str = ""
    source_page_url: str = ""
    license_url: str = ""
    width: int = 0
    height: int = 0
    discovery_query: str = ""
    raw: Any = field(default=None, repr=False)


def normalize_license_name(name: str) -> str:
    """Return the display form used in on-slide credit."""
    key = (name or "").strip().lower()
    if not key:
        return ""
    if key in _LICENSE_CANON:
        return _LICENSE_CANON[key]
    match = _CC_PATTERN.match(key)
    if match:
        suffix = match.group(1).replace(" ", "-").upper()
        version = match.group(2)
        return f"CC {suffix} {version}".strip()
    return name.strip()


def classify_license(license_name: str, license_url: str = "", provider: str = "") -> str | None:
    """Map a provider license to a tier, or reject it."""
    text = " ".join(part.strip().lower() for part in (license_name or "", license_url or "") if part)
    provider_key = (provider or "").strip().lower()
    if not text and not provider_key:
        return None
    if any(token in text for token in _REJECTED_TOKENS):
        return None
    if any(token in text for token in _NO_ATTRIBUTION_TOKENS):
        return _NO_ATTRIBUTION
    if (
        provider_key in {"pexels", "pixabay"}
        and provider_key in text
        and not any(token in text for token in _ATTRIBUTION_TOKENS)
    ):
        return _NO_ATTRIBUTION
    if any(token in text for token in _ATTRIBUTION_TOKENS):
        return _ATTRIBUTION
    return None


def _simplify(query: str, max_words: int) -> str:
    cleaned = re.sub(r"#[0-9a-fA-F]{3,8}", "", query)
    cleaned = re.sub(r"\([^)]*\)", "", cleaned)
    words = [word.strip(_TOKEN_STRIP) for word in cleaned.split()]
    words = [word for word in words if len(word) > 2]
    after_hard = [word for word in words if word.lower() not in _NOISE_WORDS]
    after_soft = [word for word in after_hard if word.lower() not in _SOFT_NOISE]
    filtered = after_soft or after_hard
    if not filtered:
        return query.strip()
    return " ".join(filtered[:max_words])


def build_query_progression(query: str) -> list[str]:
    """Try the full query, then shorter keyword forms."""
    seen: set[str] = set()
    queries: list[str] = []
    for candidate in (
        query,
        _simplify(query, 4),
        _simplify(query, 3),
        _simplify(query, 2),
    ):
        candidate = candidate.strip()
        if candidate and candidate not in seen:
            seen.add(candidate)
            queries.append(candidate)
    return queries


def _normalize_match_text(text: str) -> str:
    return _MATCH_SPLIT.sub(" ", (text or "").lower()).strip()


def _contains_term(term: str, text: str) -> bool:
    compact = term.replace(" ", "")
    if term.isascii():
        forms = "|".join(re.escape(form) for form in {term, compact})
        return re.search(rf"(?<![a-z0-9])(?:{forms})(?![a-z0-9])", text) is not None
    return term in text or compact in text.replace(" ", "")


def missing_required_terms(hit: ImageHit, required_terms: tuple[str, ...]) -> list[str]:
    """Return identity groups that the candidate metadata does not prove."""
    if not required_terms:
        return []
    text = _normalize_match_text(" ".join((hit.title, hit.author, hit.source_page_url)))
    missing: list[str] = []
    for group in required_terms:
        alternatives = [_normalize_match_text(part) for part in str(group).split("|")]
        alternatives = [part for part in alternatives if part]
        if alternatives and not any(_contains_term(part, text) for part in alternatives):
            missing.append(str(group))
    return missing


def _query_tokens(query: str) -> list[str]:
    cleaned = re.sub(r"#[0-9a-fA-F]{3,8}", "", query.lower())
    cleaned = re.sub(r"\([^)]*\)", "", cleaned)
    words = [word.strip(_TOKEN_STRIP) for word in cleaned.split()]
    words = [word for word in words if len(word) > 2 and word.isascii()]
    after_hard = [word for word in words if word not in _NOISE_WORDS]
    after_soft = [word for word in after_hard if word not in _SOFT_NOISE]
    return after_soft or after_hard


def _relevance(hit: ImageHit, query: str) -> float:
    tokens = _query_tokens(query)
    if not tokens:
        return 1.0
    text = " ".join((hit.title, hit.author, hit.source_page_url)).lower()
    found = set(_ASCII_TOKEN.findall(text))
    if not found:
        return 0.0
    return sum(1 for token in tokens if token in found) / len(tokens)


def _orientation(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "unknown"
    if width > height:
        return "landscape"
    if height > width:
        return "portrait"
    return "square"


def score_candidate(hit: ImageHit, request: ImageQuery) -> float:
    """Rank one candidate. Negative infinity rejects it."""
    if not hit.license_tier:
        return float("-inf")
    if hit.license_tier == _ATTRIBUTION and not hit.author.strip():
        return float("-inf")
    if missing_required_terms(hit, request.required_terms):
        return float("-inf")
    relevance = _relevance(hit, request.query)
    if relevance == 0.0 and not request.required_terms:
        return float("-inf")
    score = relevance * 10000.0
    title = _normalize_match_text(hit.title)
    for group in request.required_terms:
        alternatives = [_normalize_match_text(part) for part in group.split("|") if part.strip()]
        if any(_contains_term(part, title) for part in alternatives):
            score += 1500.0
    text = " ".join((hit.title, hit.author, hit.source_page_url)).lower()
    if not _INFRA.search(request.query.lower()) and _INFRA.search(text):
        score -= 5000.0
    requested = (request.orientation or "").strip().lower()
    if requested:
        score += 1000.0 if _orientation(hit.width, hit.height) == requested else -250.0
    if request.min_width and hit.width < request.min_width:
        score -= 500.0
    if request.min_height and hit.height < request.min_height:
        score -= 500.0
    if hit.license_tier == _NO_ATTRIBUTION:
        score += 250.0
    score += min(max(hit.width, 0) * max(hit.height, 0) / 1000.0, 1500.0)
    return score


def attribution_text(filename: str, hit: ImageHit) -> str:
    """Build the credit string stored beside the file."""
    provider = _PROVIDER_LABELS.get(hit.provider, hit.provider or "unknown")
    middle = []
    if hit.title:
        middle.append(f'"{hit.title}"')
    if hit.author:
        middle.append(f"by {hit.author}")
    middle.append(f"via {provider}")
    parts = [filename or hit.download_url or "image", " ".join(middle)]
    if hit.license_name and hit.license_url:
        parts.append(f"license: {hit.license_name} ({hit.license_url})")
    elif hit.license_name or hit.license_url:
        parts.append(f"license: {hit.license_name or hit.license_url}")
    return " — ".join(parts)


def _strip_html(value: str) -> str:
    text = _TAG_RE.sub(" ", value or "")
    return _WS_RE.sub(" ", text).strip()


def _as_strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, list):
        parts = [str(item) for item in value]
    else:
        return []
    return [part.strip() for part in parts if str(part).strip()]


def _bare_filename(value: str) -> str:
    name = value.strip()
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or ":" in name
        or Path(name).is_absolute()
    ):
        raise ValueError(f"filename must be a bare filename: {value!r}")
    return name


def _default_filename(query: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", query).strip("-").lower()[:40] or "image"
    return f"{slug}.jpg"


def _public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def is_public_http_url(url: str) -> bool:
    """Reject local, private, and non-HTTP download targets."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host or host in _BLOCKED_HOSTS or host.endswith(".local"):
        return False
    try:
        ipaddress.ip_address(host)
        return _public_ip(host)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    addresses = [item[4][0] for item in infos]
    return bool(addresses) and all(_public_ip(address.split("%", 1)[0]) for address in addresses)


def _measure(data: bytes) -> tuple[str, int, int]:
    with Image.open(io.BytesIO(data)) as image:
        oriented = ImageOps.exif_transpose(image)
        try:
            oriented.load()
            width, height = int(oriented.width), int(oriented.height)
            fmt = (oriented.format or image.format or "").upper()
        finally:
            if oriented is not image:
                oriented.close()
    extension = _FORMAT_EXT.get(fmt)
    if extension is None:
        raise DownloadQualityError(f"unsupported image format: {fmt or 'unknown'}")
    return extension, width, height


def _accept_size(width: int, height: int, request: ImageQuery) -> None:
    if width < request.min_width or height < request.min_height:
        raise DownloadQualityError(
            f"downloaded image {width}x{height} is below {request.min_width}x{request.min_height}"
        )
    if width * height < _MIN_PIXELS:
        raise DownloadQualityError(f"downloaded image {width}x{height} is below the size floor")


async def _get_json(session: Any, url: str, headers: dict[str, str]) -> dict:
    status, _headers, body, _final, truncated = await _http.request(
        session,
        "GET",
        url,
        headers=headers,
        timeout_seconds=_TIMEOUT,
        max_bytes=2 * 1024 * 1024,
    )
    if status != 200 or truncated:
        raise RuntimeError(f"provider status {status}")
    payload = json.loads(body.decode("utf-8", errors="replace"))
    if not isinstance(payload, dict):
        raise RuntimeError("provider payload is not an object")
    return payload


def _parse_openverse(payload: dict) -> list[ImageHit]:
    hits: list[ImageHit] = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        tier = classify_license(str(item.get("license") or ""), str(item.get("license_url") or ""), "openverse")
        download_url = str(item.get("url") or item.get("thumbnail") or "").strip()
        if not tier or not download_url:
            continue
        hits.append(ImageHit(
            provider="openverse",
            title=str(item.get("title") or "").strip() or "Untitled",
            download_url=download_url,
            source_page_url=str(item.get("foreign_landing_url") or item.get("detail_url") or "").strip(),
            license_name=normalize_license_name(str(item.get("license") or "")),
            license_url=str(item.get("license_url") or "").strip(),
            license_tier=tier,
            width=int(item.get("width") or 0),
            height=int(item.get("height") or 0),
            author=str(item.get("creator") or "").strip(),
        ))
    return hits


def _parse_wikimedia(payload: dict) -> list[ImageHit]:
    hits: list[ImageHit] = []
    pages = ((payload.get("query") or {}).get("pages") or {})
    if not isinstance(pages, dict):
        return hits
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        title = str(page.get("title") or "")
        if not any(title.lower().endswith(ext) for ext in _ACCEPTED_EXT):
            continue
        info = (page.get("imageinfo") or [{}])[0]
        if not isinstance(info, dict):
            continue
        meta = info.get("extmetadata") or {}

        def value(key: str) -> str:
            entry = meta.get(key) or {}
            raw = entry.get("value", "") if isinstance(entry, dict) else entry
            return _strip_html(str(raw))

        license_name = value("LicenseShortName") or value("License")
        license_url = value("LicenseUrl")
        tier = classify_license(license_name, license_url, "wikimedia")
        download_url = str(info.get("url") or "").strip()
        if not tier or not download_url:
            continue
        label = title.split(":", 1)[1].strip() if title.lower().startswith("file:") else title
        hits.append(ImageHit(
            provider="wikimedia",
            title=label or "Untitled",
            download_url=download_url,
            source_page_url=str(info.get("descriptionurl") or "").strip(),
            license_name=normalize_license_name(license_name),
            license_url=license_url,
            license_tier=tier,
            width=int(info.get("width") or 0),
            height=int(info.get("height") or 0),
            author=value("Artist"),
        ))
    return hits


def _parse_pexels(payload: dict) -> list[ImageHit]:
    hits: list[ImageHit] = []
    for item in payload.get("photos") or []:
        if not isinstance(item, dict):
            continue
        src = item.get("src") or {}
        download_url = str(src.get("original") or src.get("large2x") or src.get("large") or "").strip()
        if not download_url:
            continue
        hits.append(ImageHit(
            provider="pexels",
            title=str(item.get("alt") or "").strip() or "Pexels photo",
            download_url=download_url,
            source_page_url=str(item.get("url") or "").strip(),
            license_name="Pexels License",
            license_url="https://www.pexels.com/license/",
            license_tier=_NO_ATTRIBUTION,
            width=int(item.get("width") or 0),
            height=int(item.get("height") or 0),
            author=str(item.get("photographer") or "").strip(),
        ))
    return hits


def _parse_pixabay(payload: dict) -> list[ImageHit]:
    hits: list[ImageHit] = []
    for item in payload.get("hits") or []:
        if not isinstance(item, dict):
            continue
        download_url = str(item.get("largeImageURL") or item.get("webformatURL") or "").strip()
        if not download_url:
            continue
        hits.append(ImageHit(
            provider="pixabay",
            title=str(item.get("tags") or "").strip() or "Pixabay image",
            download_url=download_url,
            source_page_url=str(item.get("pageURL") or "").strip(),
            license_name="Pixabay Content License",
            license_url="https://pixabay.com/service/license-summary/",
            license_tier=_NO_ATTRIBUTION,
            width=int(item.get("imageWidth") or 0),
            height=int(item.get("imageHeight") or 0),
            author=str(item.get("user") or "").strip(),
        ))
    return hits


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if extra:
        headers.update(extra)
    return headers


async def _search_provider(session: Any, name: str, request: ImageQuery, license_filter: str) -> list[ImageHit]:
    if name == "pexels":
        key = (os.environ.get("PEXELS_API_KEY") or "").strip()
        if not key:
            raise _MissingKey("PEXELS_API_KEY is not set")
        orientation = {"landscape": "landscape", "portrait": "portrait", "square": "square"}.get(request.orientation, "")
        for query in build_query_progression(request.query):
            params = {"query": query, "per_page": _PAGE_SIZE, "size": "large"}
            if orientation:
                params["orientation"] = orientation
            payload = await _get_json(
                session,
                f"https://api.pexels.com/v1/search?{urlencode(params)}",
                _headers({"Authorization": key}),
            )
            hits = _parse_pexels(payload)
            if hits:
                return hits
        return []
    if name == "pixabay":
        key = (os.environ.get("PIXABAY_API_KEY") or "").strip()
        if not key:
            raise _MissingKey("PIXABAY_API_KEY is not set")
        orientation = {"landscape": "horizontal", "portrait": "vertical"}.get(request.orientation, "")
        for query in build_query_progression(request.query):
            params = {"key": key, "q": query, "image_type": "photo", "per_page": _PAGE_SIZE, "safesearch": "true"}
            if orientation:
                params["orientation"] = orientation
            payload = await _get_json(session, f"https://pixabay.com/api/?{urlencode(params)}", _headers())
            hits = _parse_pixabay(payload)
            if hits:
                return hits
        return []
    if name == "openverse":
        license_param = "cc0,pdm" if license_filter == "no-attribution-only" else "by,by-sa,cc0,pdm"
        aspect = {"landscape": "wide", "portrait": "tall", "square": "square"}.get(request.orientation, "")
        for query in build_query_progression(request.query):
            params = {"q": query, "page_size": _PAGE_SIZE, "license": license_param, "size": "large"}
            if aspect:
                params["aspect_ratio"] = aspect
            payload = await _get_json(
                session,
                f"https://api.openverse.org/v1/images/?{urlencode(params)}",
                _headers(),
            )
            hits = _parse_openverse(payload)
            if hits:
                return hits
        return []
    if name == "wikimedia":
        for query in build_query_progression(request.query):
            params = {
                "action": "query",
                "format": "json",
                "generator": "search",
                "gsrnamespace": "6",
                "gsrsearch": f"{query} filetype:bitmap",
                "gsrlimit": str(_PAGE_SIZE),
                "prop": "imageinfo",
                "iiprop": "url|size|extmetadata|mime",
                "iiurlwidth": "1024",
                "iiextmetadatafilter": "LicenseShortName|License|LicenseUrl|Artist",
            }
            payload = await _get_json(
                session,
                f"https://commons.wikimedia.org/w/api.php?{urlencode(params)}",
                _headers(),
            )
            hits = _parse_wikimedia(payload)
            if license_filter == "no-attribution-only":
                hits = [hit for hit in hits if hit.license_tier == _NO_ATTRIBUTION]
            if request.orientation:
                matching = [hit for hit in hits if _orientation(hit.width, hit.height) == request.orientation]
                hits = matching or hits
            if hits:
                return hits
        return []
    raise RuntimeError(f"unknown provider: {name}")


def _provider_chain(pinned: str) -> list[str]:
    if pinned:
        if pinned not in {*_ZERO_CONFIG, *_KEYED}:
            raise ValueError(f"unknown provider: {pinned}")
        return [pinned]
    chain: list[str] = []
    if (os.environ.get("PEXELS_API_KEY") or "").strip():
        chain.append("pexels")
    if (os.environ.get("PIXABAY_API_KEY") or "").strip():
        chain.append("pixabay")
    chain.extend(_ZERO_CONFIG)
    return chain


async def _download_bytes(session: Any, url: str) -> bytes:
    if not is_public_http_url(url):
        raise RuntimeError("download url is not public")
    status, _headers, body, final_url, truncated = await _http.request(
        session,
        "GET",
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8"},
        timeout_seconds=_TIMEOUT,
        max_bytes=_MAX_BYTES,
    )
    if not is_public_http_url(final_url):
        raise RuntimeError("download redirected to a non-public url")
    if status != 200 or truncated or not body:
        raise RuntimeError(f"download status {status}")
    return body


def _read_manifest(path: Path) -> dict:
    if not path.exists():
        return {"items": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"image_sources.json is unreadable: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise RuntimeError("image_sources.json must contain an items array")
    return payload


def _write_manifest(path: Path, item: dict) -> None:
    payload = _read_manifest(path)
    filename = _bare_filename(str(item.get("filename") or ""))
    items = [
        existing for existing in payload["items"]
        if not (isinstance(existing, dict) and str(existing.get("filename") or "").casefold() == filename.casefold())
    ]
    items.append(item)
    payload["items"] = items
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.close()
        os.replace(handle.name, path)
    except Exception:
        handle.close()
        Path(handle.name).unlink(missing_ok=True)
        raise


def _result_text(payload: dict[str, str]) -> str:
    return "\n".join(f"{key}: {value}" for key, value in payload.items() if value)


async def acquire_image(
    *,
    query: str,
    output_dir: str,
    filename: str = "",
    query_variants: list[str] | None = None,
    required_terms: list[str] | None = None,
    orientation: str = "",
    slide: str = "",
    purpose: str = "",
    provider: str = "",
    strict_no_attribution: bool = False,
    min_width: int = _DEFAULT_MIN_WIDTH,
    min_height: int = _DEFAULT_MIN_HEIGHT,
) -> dict[str, str]:
    """Search, download one accepted image, and record its license."""
    directory = Path(output_dir)
    manifest_path = directory / "image_sources.json"
    try:
        _read_manifest(manifest_path)
        chosen_name = _bare_filename(filename) if filename.strip() else _default_filename(query)
        providers = _provider_chain(provider.strip().lower())
    except (OSError, RuntimeError, ValueError) as exc:
        return {"status": "Failed", "reason": str(exc)}

    request = ImageQuery(
        query=query,
        orientation="" if orientation.strip().lower() in {"", "any"} else orientation.strip().lower(),
        min_width=min_width,
        min_height=min_height,
        required_terms=tuple(_as_strings(required_terms)),
    )
    variants = [query]
    for item in _as_strings(query_variants):
        if item.casefold() not in {existing.casefold() for existing in variants}:
            variants.append(item)
    license_filter = "no-attribution-only" if strict_no_attribution else "all"
    ranked: list[tuple[float, ImageHit]] = []
    errors: list[str] = []
    async with _http.new_session() as session:
        for variant in variants[:3]:
            current = ImageQuery(
                query=variant,
                orientation=request.orientation,
                min_width=request.min_width,
                min_height=request.min_height,
                required_terms=request.required_terms,
            )
            for name in providers:
                try:
                    hits = await _search_provider(session, name, current, license_filter)
                except _MissingKey as exc:
                    if provider:
                        errors.append(f"{name}: {exc}")
                    continue
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{name}: {exc}")
                    continue
                for hit in hits:
                    hit.discovery_query = variant
                    score = score_candidate(hit, current)
                    if score != float("-inf"):
                        ranked.append((score, hit))
        ranked.sort(key=lambda item: item[0], reverse=True)
        seen_urls: set[str] = set()
        quality_rejections = 0
        for _score, hit in ranked:
            if hit.download_url in seen_urls:
                continue
            seen_urls.add(hit.download_url)
            if len(seen_urls) > 4:
                break
            try:
                data = await _download_bytes(session, hit.download_url)
                extension, width, height = _measure(data)
                _accept_size(width, height, request)
            except DownloadQualityError:
                quality_rejections += 1
                continue
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{hit.provider}: {exc}")
                continue
            stem = Path(chosen_name).stem or "image"
            saved_name = f"{stem}{extension}"
            target = directory / saved_name
            directory.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            item = {
                "filename": saved_name,
                "slide": slide,
                "purpose": purpose,
                "search_query": query,
                "matched_query": hit.discovery_query or query,
                "orientation": request.orientation or "any",
                "provider": hit.provider,
                "title": hit.title,
                "author": hit.author,
                "source_page_url": hit.source_page_url,
                "download_url": hit.download_url,
                "license_name": hit.license_name,
                "license_url": hit.license_url,
                "license_tier": hit.license_tier,
                "attribution_required": hit.license_tier == _ATTRIBUTION,
                "width": width,
                "height": height,
                "attribution_text": attribution_text(saved_name, hit),
                "selection_method": "metadata-ranked",
                "status": "sourced",
            }
            if request.required_terms:
                item["required_terms"] = list(request.required_terms)
            try:
                _write_manifest(manifest_path, item)
            except (OSError, RuntimeError, ValueError) as exc:
                target.unlink(missing_ok=True)
                return {"status": "Failed", "reason": str(exc)}
            return {
                "status": "Sourced",
                "path": str(target),
                "filename": saved_name,
                "license_tier": hit.license_tier,
                "attribution_text": item["attribution_text"],
                "provider": hit.provider,
                "selection_method": "metadata-ranked",
            }
    if errors:
        return {"status": "Failed", "reason": "; ".join(errors)[:500]}
    reason = "no license-cleared image matched"
    if quality_rejections:
        reason += f"; {quality_rejections} download(s) were below the size floor"
    return {"status": "Needs-Manual", "reason": reason}


class WebImageSearchTool(Tool):
    """Search openly licensed images and save one file with its license."""

    def __init__(self, language: str = "cn", agent_id: str | None = None, card: ToolCard | None = None):
        super().__init__(card or build_tool_card("image_search", "WebImageSearchTool", language, agent_id=agent_id))

    async def invoke(self, inputs: dict[str, Any], **kwargs: Any) -> str:
        """Download one accepted image or report why none was saved."""
        query = str(inputs.get("query") or "").strip()
        output_dir = str(inputs.get("output_dir") or "").strip()
        if not query or not output_dir:
            return "status: Failed\nreason: query and output_dir are required"
        strict = inputs.get("strict_no_attribution")
        if not isinstance(strict, bool):
            strict = str(strict or "").strip().lower() in {"1", "true", "yes"}
        try:
            min_width = int(inputs.get("min_width") or _DEFAULT_MIN_WIDTH)
            min_height = int(inputs.get("min_height") or _DEFAULT_MIN_HEIGHT)
        except (TypeError, ValueError):
            return "status: Failed\nreason: min_width and min_height must be integers"
        payload = await acquire_image(
            query=query,
            output_dir=output_dir,
            filename=str(inputs.get("filename") or ""),
            query_variants=_as_strings(inputs.get("query_variants")),
            required_terms=_as_strings(inputs.get("required_terms")),
            orientation=str(inputs.get("orientation") or ""),
            slide=str(inputs.get("slide") or ""),
            purpose=str(inputs.get("purpose") or ""),
            provider=str(inputs.get("provider") or ""),
            strict_no_attribution=strict,
            min_width=max(1, min_width),
            min_height=max(1, min_height),
        )
        return _result_text(payload)

    async def stream(self, inputs: dict[str, Any], **kwargs: Any) -> AsyncIterator[Any]:
        """Stream is not supported for this tool."""
        yield "Stream is not supported for this tool."
        raise build_error(StatusCode.TOOL_STREAM_NOT_SUPPORTED, card=self._card)


__all__ = [
    "ImageHit",
    "ImageQuery",
    "WebImageSearchTool",
    "acquire_image",
    "classify_license",
    "missing_required_terms",
    "score_candidate",
]
