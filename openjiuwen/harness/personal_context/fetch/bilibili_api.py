"""Bounded, read-only Bilibili requests and private PCS state helpers."""

from __future__ import annotations

import hashlib
import asyncio
import contextlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import aiohttp

from openjiuwen.harness.personal_context.fetch.retry import classify_transport_error, retry_provider_read

from openjiuwen.harness.personal_context.path_safety import assert_existing_chain_is_plain
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"
AUTH_FILENAME = "bilibili-authorization.json"
_API_HOSTS = {"api.bilibili.com", "passport.bilibili.com", "www.bilibili.com"}
_IO_SLOT = threading.BoundedSemaphore(4)
_MEDIA_IO_SLOT = threading.BoundedSemaphore(1)
_AUTH_WRITE_SLOT = threading.BoundedSemaphore(1)
_IO_LOCAL = threading.local()
_MIXIN = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)


def fetch_error(reason: str, *, session: bool = False):
    """Keep private response bodies, URLs and cookies out of public errors."""
    return build_error(
        StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR,
        error_msg=f"Bilibili {reason}",
        details={"scope": "session" if session else "item", "reason": reason},
    )


def state_path(home: Path, *parts: str) -> Path:
    path = home / "state" / Path(*parts)
    assert_existing_chain_is_plain(path, stop=home)
    return path


def read_state(path: Path, *, max_bytes: int = 2 * 1024 * 1024) -> dict:
    if path.stat().st_size > max_bytes:
        raise ValueError("Bilibili state exceeds its size limit")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Bilibili state must be an object")
    return value


def write_state(path: Path, value: dict) -> None:
    """Atomically replace private state without a shared business lock."""
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("Bilibili state exceeds its size limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=".bilibili-", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        temporary.chmod(0o600)
        check_state_io()
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)


def check_state_io() -> None:
    cancellation = getattr(_IO_LOCAL, "cancellation", None)
    if cancellation is not None and cancellation.is_set():
        raise OSError("Bilibili I/O cancelled")


async def run_state_io(function, *args, timeout=3.0, media=False, auth_write=False, **kwargs):
    """Keep slow Bilibili disks off the shared event loop and executor.

    A timed-out worker retains the slot until its disk operation exits. Later
    callers fail without queuing, so cleanup cannot delete an active audio file.
    """
    slot = _AUTH_WRITE_SLOT if auth_write else _MEDIA_IO_SLOT if media else _IO_SLOT
    if not slot.acquire(blocking=False):
        raise OSError("Bilibili I/O busy")
    cancelled = threading.Event()
    loop = asyncio.get_running_loop()
    result = loop.create_future()

    def deliver(value, error):
        if not result.done():
            result.set_exception(error) if error else result.set_result(value)

    def work():
        _IO_LOCAL.cancellation = cancelled
        value, error = None, None
        try:
            check_state_io()
            value = function(*args, **kwargs)
            check_state_io()
        except Exception as exc:
            error = exc
        finally:
            _IO_LOCAL.cancellation = None
            slot.release()
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(deliver, value, error)

    try:
        threading.Thread(target=work, name="pcs-bilibili-io", daemon=True).start()
    except Exception:
        slot.release()
        raise
    try:
        return await asyncio.wait_for(result, timeout=max(0.01, timeout))
    finally:
        cancelled.set()


def authorized_cookies(home: Path) -> dict[str, str]:
    try:
        value = read_state(state_path(home, AUTH_FILENAME), max_bytes=32 * 1024)
        cookies = value["cookies"]
        allowed = {"SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid", "buvid3", "buvid4"}
        if not isinstance(cookies, dict) or not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
            raise ValueError("missing login state")
        if any(k not in allowed or not isinstance(v, str) or re.search(r"[\r\n;]", v) for k, v in cookies.items()):
            raise ValueError("invalid login state")
        return cookies
    except (OSError, ValueError, KeyError):
        raise fetch_error("authorization_required", session=True) from None


def api_session(cookies: dict[str, str] | None = None) -> aiohttp.ClientSession:
    # A dummy jar prevents credentials from migrating through Set-Cookie/redirects.
    headers = {"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"}
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15), headers=headers, cookie_jar=aiohttp.DummyCookieJar(),
    )


def validate_url(url: str, *, media: bool = False) -> str:
    parsed = urlsplit("https:" + url if url.startswith("//") else url)
    host = (parsed.hostname or "").lower()
    allowed = (
        any(host == suffix or host.endswith("." + suffix) for suffix in ("hdslb.com", "bilivideo.com", "bilivideo.cn"))
        if media else host in _API_HOSTS
    )
    if parsed.scheme != "https" or not allowed:
        raise fetch_error("untrusted_media" if media else "untrusted_api")
    if parsed.username or parsed.password or parsed.port:
        raise fetch_error("untrusted_media" if media else "untrusted_api")
    return parsed.geturl()


async def request_bytes(session, url: str, *, media: bool = False, limit: int = 8 * 1024 * 1024, params=None) -> bytes:
    async def read():
        return await _request_bytes_once(session, url, media=media, limit=limit, params=params)

    try:
        return await retry_provider_read(
            read, provider="bilibili", operation_name="content", classify=classify_transport_error,
        )
    except (aiohttp.ClientError, TimeoutError):
        raise fetch_error("request_failed") from None


async def _request_bytes_once(session, url: str, *, media: bool, limit: int, params) -> bytes:
    current = validate_url(url, media=media)
    for _ in range(4):
        async with session.get(current, params=params, allow_redirects=False) as response:
            if response.status in {301, 302, 303, 307, 308}:
                current = validate_url(response.headers.get("Location", ""), media=media)
                params = None
                continue
            if response.status in {401, 403, 412, 429}:
                raise fetch_error("verification_required", session=not media)
            if response.status != 200:
                if response.status == 408 or response.status >= 500:
                    response.raise_for_status()
                raise fetch_error("content_unavailable")
            content = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                content.extend(chunk)
                if len(content) > limit:
                    raise fetch_error("response_too_large")
            return bytes(content)
    raise fetch_error("too_many_redirects")


async def request_json(session, path: str, *, params=None) -> dict:
    try:
        raw = await request_bytes(session, "https://api.bilibili.com/" + path.lstrip("/"), params=params)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise fetch_error("content_unavailable")
        code = payload.get("code")
        if code in {-101, -111, -352, -412, -509}:
            raise fetch_error("authorization_required" if code == -101 else "verification_required", session=True)
        if code != 0 or not isinstance(payload.get("data"), dict):
            raise fetch_error("content_unavailable")
        return payload["data"]
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError):
        raise fetch_error("request_failed") from None


def wbi_params(params: dict, nav: dict) -> dict:
    """Sign the public WBI query format, without persisting its short-lived keys."""
    images = nav.get("wbi_img", {})
    key = "".join(str(images.get(name, "")).rsplit("/", 1)[-1].split(".")[0] for name in ("img_url", "sub_url"))
    if len(key) < 64:
        raise fetch_error("invalid_wbi_keys")
    mixin = "".join(key[index] for index in _MIXIN)[:32]
    values = {**params, "wts": int(time.time())}
    values = {k: re.sub(r"[!'()*]", "", str(v)) for k, v in sorted(values.items())}
    values["w_rid"] = hashlib.md5((urlencode(values) + mixin).encode(), usedforsecurity=False).hexdigest()
    return values
