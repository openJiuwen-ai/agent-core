# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Async HTTP client for the AgentArts Memory data-plane Session/Messages API.

Wraps only the five operations this plugin uses (create / get / delete
Session, append / paginated query Messages); the contract comes from
``api-memory-access.yml`` in ``docs``:

- ``POST   /v1/core/spaces/{space_id}/sessions``
- ``GET    /v1/core/spaces/{space_id}/sessions/{session_id}``
- ``DELETE /v1/core/spaces/{space_id}/sessions/{session_id}``
- ``POST   /v1/core/spaces/{space_id}/sessions/{session_id}/messages``
- ``GET    /v1/core/spaces/{space_id}/sessions/{session_id}/messages``

Failure semantics: any non-2xx raises an :class:`AgentArtsApiError` subclass
(404 → ``AgentArtsNotFoundError``, 409 → ``AgentArtsConflictError``);
network-layer exceptions propagate as-is — never degrade silently, never
swallow errors, never cache write results locally.

HTTPS endpoints are accepted by default; plaintext HTTP is only for test
environments explicitly opting in.
"""

import json
from typing import Any
from urllib.parse import quote

import aiohttp

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ExecutionError
from openjiuwen.extensions.checkpointer.agentarts.message_codec import FORMAT
from openjiuwen.extensions.checkpointer.agentarts.message_codec import AgentArtsConfError as _conf_error

DEFAULT_TIMEOUT_SECONDS = 30.0
_LIST_PAGE_LIMIT = 100


class AgentArtsApiError(ExecutionError, RuntimeError):
    """The AgentArts data plane returned a non-2xx (identity / status / payload details in ``error_code``).

    Reuses the framework-global ``StatusCode.ERROR`` (HTTP call failures are
    not mislabeled with a scenario code); the concrete error description is
    carried by ``message``, ``http_status`` and ``error_code`` keep the HTTP
    status code and the server-side error code respectively, and
    extension-specific details add no new error codes to the common package.
    """

    def __init__(
        self, status: int, error_code: str, error_msg: str, path: str, *, cause: BaseException | None = None
    ) -> None:
        super().__init__(
            StatusCode.ERROR,
            msg=f"AgentArts API {path} failed: HTTP {status} {error_code}: {error_msg}",
            cause=cause,
            http_status=status,
            reason=error_msg,
        )
        # ExecutionError(BaseError) does not go through RuntimeError.__init__'s
        # args assignment path; explicitly restore str(exc) compatibility
        # (existing logs and tests concatenate exception text).
        self.args = (str(self.message),)
        self.http_status = status  # HTTP status code (``status`` is already taken by StatusCode)
        self.error_code = error_code
        self.error_msg = error_msg
        self.path = path


class AgentArtsNotFoundError(AgentArtsApiError):
    """Target Session / Space does not exist (HTTP 404)."""


class AgentArtsConflictError(AgentArtsApiError):
    """prev_seq mismatch, idempotency-key or message-ID conflict (HTTP 409); the whole batch was not written."""


def session_harness_meta(session_id: str) -> dict:
    """``meta.harness`` of a remote Session: format version and original session identity."""
    return {
        "harness": {
            "format": FORMAT,
            "kind": "agent-core-checkpointer",
            "session_id": session_id,
        }
    }


class AgentArtsMemoryClient:
    """Shared client for one ``(base_url, space_id, api_key)`` combination.

    Thread / task safety: all coroutines share one :class:`aiohttp.ClientSession`
    and must use it within the same event loop (consistent with the
    ``JsonlCheckpointer`` handle pool).
    """

    def __init__(
        self,
        *,
        base_url: str,
        space_id: str,
        api_key: str,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        allow_insecure_http: bool = False,
    ) -> None:
        base_url = (base_url or "").strip().rstrip("/")
        if not base_url:
            raise _conf_error("agentarts checkpointer requires conf['base_url']")
        if not (base_url.startswith("https://") or (allow_insecure_http and base_url.startswith("http://"))):
            raise _conf_error(
                f"agentarts checkpointer base_url must be https:// (got {base_url!r}); "
                "checkpoint payloads are unpickled on read and require an authenticated channel"
            )
        if not api_key or not str(api_key).strip():
            raise _conf_error("agentarts checkpointer requires a non-empty api_key")
        if not space_id or not str(space_id).strip():
            raise _conf_error("agentarts checkpointer requires a non-empty space_id")
        self._base_url = base_url
        self._space_id = str(space_id).strip()
        self._api_key = str(api_key).strip()
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    @property
    def endpoint_key(self) -> str:
        """In-process deduplication key (api_key excluded)."""
        return f"{self._base_url}|{self._space_id}"

    @property
    def closed(self) -> bool:
        """Whether explicitly closed (for in-process cache invalidation).

        A lazily created session that was never built does not count as closed.
        """
        return self._closed

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                json_serialize=lambda body: json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                headers={"Authorization": f"Bearer {self._api_key}"},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._closed = True

    async def _request(
        self, method: str, path: str, *, json_body: dict | None = None, params: dict | None = None
    ) -> Any:
        http = await self._http()
        url = f"{self._base_url}{path}"
        try:
            async with http.request(method, url, json=json_body, params=params) as response:
                if response.status == 204:
                    return None
                body = await response.json(content_type=None)
                if response.status >= 400:
                    error_code = str(body.get("error_code", "")) if isinstance(body, dict) else ""
                    error_msg = str(body.get("error_msg", "")) if isinstance(body, dict) else str(body)
                    error_type = (
                        AgentArtsNotFoundError if response.status == 404
                        else AgentArtsConflictError if response.status == 409
                        else AgentArtsApiError
                    )
                    raise error_type(response.status, error_code, error_msg, path)
                return body
        except aiohttp.ClientResponseError as exc:
            raise AgentArtsApiError(exc.status, "client_error", str(exc), path, cause=exc) from exc

    # NOTE: aiohttp network / protocol exceptions are uniformly converted to
    # AgentArtsEngineError at the engine.append boundary (the cause=exc chain
    # preserves the original exception).

    def _space_path(self) -> str:
        return f"/v1/core/spaces/{quote(self._space_id, safe='')}/sessions"

    def _session_path(self, remote_session_id: str) -> str:
        return f"{self._space_path()}/{quote(remote_session_id, safe='')}"

    # ------------------------------------------------------------------ sessions

    async def create_session(self, remote_session_id: str, meta: dict) -> dict:
        return await self._request(
            "POST", self._space_path(), json_body={"id": remote_session_id, "meta": meta}
        )

    async def get_session(self, remote_session_id: str) -> dict | None:
        try:
            return await self._request("GET", self._session_path(remote_session_id))
        except AgentArtsNotFoundError as exc:
            if exc.error_code != "AgentArts.01020005":
                raise
            return None

    async def delete_session(self, remote_session_id: str) -> None:
        try:
            await self._request("DELETE", self._session_path(remote_session_id))
        except AgentArtsNotFoundError as exc:
            if exc.error_code != "AgentArts.01020005":
                raise
            return  # already deleted: idempotent

    async def ensure_session(self, remote_session_id: str, session_id: str) -> None:
        """Ensure the remote Session exists and belongs to this codec (create, or validate ``meta.harness``).

        If it exists but the ``meta.harness`` identity does not match (written
        by another plugin, or an incompatible version), raise — never treat a
        foreign Session as this checkpointer's log.
        """
        meta = session_harness_meta(session_id)
        existing = await self.get_session(remote_session_id)
        if existing is None:
            try:
                await self.create_session(remote_session_id, meta)
                return
            except AgentArtsConflictError:
                existing = await self.get_session(remote_session_id)
                if existing is None:
                    raise
        self.validate_owner(existing, remote_session_id, session_id)

    @staticmethod
    def validate_owner(existing: dict, remote_session_id: str, session_id: str) -> None:
        stored = existing.get("meta") if isinstance(existing, dict) else None
        harness = stored.get("harness") if isinstance(stored, dict) else None
        from openjiuwen.extensions.checkpointer.agentarts.engine import AgentArtsEngineError

        if not isinstance(harness, dict):
            raise AgentArtsEngineError(
                f"AgentArts session {remote_session_id!r} has no meta.harness; "
                "refusing to reuse it as an agent-core checkpoint log"
            )
        if harness.get("format") != FORMAT:
            raise AgentArtsEngineError(
                f"AgentArts session {remote_session_id!r} harness format "
                f"{harness.get('format')!r} is not {FORMAT!r}"
            )
        if harness.get("session_id") != session_id:
            raise AgentArtsEngineError(
                f"AgentArts session {remote_session_id!r} belongs to session_id "
                f"{harness.get('session_id')!r}, not {session_id!r}"
            )

    # ------------------------------------------------------------------ messages

    async def add_messages(
        self,
        remote_session_id: str,
        messages: list[dict],
        *,
        prev_seq: int,
        key: str,
        timestamp_ms: int,
    ) -> list[dict]:
        body = {
            "messages": messages,
            "prev_seq": prev_seq,
            "idempotency_key": key,
            "timestamp": timestamp_ms,
        }
        result = await self._request(
            "POST", f"{self._session_path(remote_session_id)}/messages", json_body=body
        )
        rows = result.get("messages") if isinstance(result, dict) else None
        if not isinstance(rows, list) or len(rows) != len(messages):
            raise AgentArtsApiError(500, "BadResponse", "add_messages returned no receipt", path="/messages")
        return rows

    async def list_messages(self, remote_session_id: str, *, limit: int = _LIST_PAGE_LIMIT, offset: int = 0) -> dict:
        return await self._request(
            "GET",
            f"{self._session_path(remote_session_id)}/messages",
            params={"sort_by": "seq", "order": "asc", "limit": str(limit), "offset": str(offset)},
        )

    async def collect_messages(self, remote_session_id: str) -> list[dict]:
        """Read the initial tail completely. A Messages 404 is never an empty session."""
        first_page = await self.list_messages(remote_session_id)
        rows: list[dict] = []
        page = first_page
        offset = 0
        total: int | None = None
        while True:
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise AgentArtsApiError(500, "BadResponse", "list_messages returned no items", path="/messages")
            if total is None:
                total = page.get("total")
                if type(total) is not int or total < 0:
                    raise AgentArtsApiError(500, "BadResponse", "list_messages returned no total", path="/messages")
            rows.extend(items)
            offset += len(items)
            if offset >= total:
                return rows[:total]
            if not items or page.get("has_more") is False:
                raise AgentArtsApiError(500, "BadResponse", "incomplete message list", path="/messages")
            page = await self.list_messages(remote_session_id, limit=_LIST_PAGE_LIMIT, offset=offset)
