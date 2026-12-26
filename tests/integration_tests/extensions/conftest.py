# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared fixtures: an in-process AgentArts Memory mock server + session kit.

The mock server implements Sessions / Messages per the key contracts of
``api-memory-access.yml``:

- ``POST sessions``: duplicate IDs return 409 ``already_exists``;
- ``GET/DELETE sessions/{id}``: detail / soft-delete (all reads and writes
  return 404 after deletion);
- ``POST messages``: conditional append by ``prev_seq`` (mismatch returns 409
  and rejects the whole batch); when an ``idempotency_key`` hits an already
  accepted batch, the receipt is replayed as-is (a content digest mismatch
  returns 409); mainline row numbers increase from 1;
- ``GET messages``: ``sort_by=seq&order=asc`` + ``offset``/``limit``/``total``/
  ``has_more``.

It also provides fault-injection hooks (``fail_append``, ``corrupt_row``,
append counts) for engine / checkpointer tests to verify that remote failures
are not silent and data corruption fails loudly.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from unittest.mock import Mock

import pytest
import pytest_asyncio
from aiohttp import web

from openjiuwen.core.session.checkpointer.jsonl.codec import JsonlEnvelope  # noqa: F401 - re-exported for tests
from openjiuwen.extensions.checkpointer.agentarts.checkpointer import (
    AgentArtsCheckpointer,
    AgentArtsCheckpointerOptions,
)
from openjiuwen.core.session.config.base import Config
from openjiuwen.core.session.internal.agent import AgentSession


class SessionKit:
    """Build real agent sessions and context messages (same shape as jsonl tests)."""

    @staticmethod
    def agent_session(sid: str = "s1", aid: str | None = "agent-1", team_id: str | None = None) -> AgentSession:
        session = AgentSession(session_id=sid, config=Config())
        session.agent_id = Mock(return_value=aid)
        if team_id is not None:
            session.team_id = Mock(return_value=team_id)
        return session

    @staticmethod
    def set_messages(session: AgentSession, messages, cid: str = "cid") -> None:
        session.state().update_global(
            {"context": {cid: {"messages": list(messages), "offload_messages": {}}}}
        )

    @staticmethod
    def contents(session: AgentSession, cid: str = "cid") -> list:
        state = session.state().get_global("context") or {}
        return list((state.get(cid) or {}).get("messages", []))


@dataclass
class _StoredSession:
    meta: dict
    deleted: bool = False
    rows: list[dict] = field(default_factory=list)
    receipts: dict[str, dict] = field(default_factory=dict)


class MockAgentArtsServer:
    """In-process AgentArts data-plane with the contract subset used by the plugin."""

    def __init__(self) -> None:
        self.sessions: dict[str, _StoredSession] = {}
        self.append_calls = 0
        self.fail_next_appends = 0  # next POST /messages call(s) return 500 directly
        self.corrupt_row_offsets: set[int] = set()  # tamper with these rows on read (simulates corrupted data)
        self.max_body_bytes = 2 * 1024 * 1024
        self._runner: web.AppRunner | None = None
        self.base_url: str = ""

    # -- lifecycle -----------------------------------------------------------

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/v1/core/spaces/{space_id}/sessions", self._create_session)
        app.router.add_get("/v1/core/spaces/{space_id}/sessions/{sid}", self._get_session)
        app.router.add_delete("/v1/core/spaces/{space_id}/sessions/{sid}", self._delete_session)
        app.router.add_post("/v1/core/spaces/{space_id}/sessions/{sid}/messages", self._add_messages)
        app.router.add_get("/v1/core/spaces/{space_id}/sessions/{sid}/messages", self._list_messages)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        host, port = self._runner.addresses[0][:2]
        self.base_url = f"http://127.0.0.1:{port}"
        return self.base_url

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # -- handlers ---------------------------------------------------------------

    async def _create_session(self, request: web.Request) -> web.Response:
        body = await request.json()
        session_id = body.get("id") or ""
        if not session_id or session_id in (".", ".."):
            return self._error(400, "AgentArts.01020001", "invalid session id")
        if session_id in self.sessions:
            return self._error(409, "AgentArts.01020006", "session already exists")
        self.sessions[session_id] = _StoredSession(meta=body.get("meta") or {})
        return web.json_response(
            {"id": session_id, "space_id": request.match_info["space_id"], "meta": body.get("meta") or {}},
            status=201,
        )

    async def _get_session(self, request: web.Request) -> web.Response:
        stored = self.sessions.get(request.match_info["sid"])
        if stored is None or stored.deleted:
            return self._error(404, "AgentArts.01020005", "session does not exist")
        return web.json_response(
            {"id": request.match_info["sid"], "space_id": request.match_info["space_id"], "meta": stored.meta}
        )

    async def _delete_session(self, request: web.Request) -> web.Response:
        stored = self.sessions.get(request.match_info["sid"])
        if stored is None or stored.deleted:
            return self._error(404, "AgentArts.01020005", "session does not exist")
        stored.deleted = True
        return web.Response(status=204)

    async def _add_messages(self, request: web.Request) -> web.Response:
        self.append_calls += 1
        if self.fail_next_appends > 0:
            self.fail_next_appends -= 1
            return self._error(500, "AgentArts.01020004", "injected failure")
        raw = await request.read()
        if len(raw) > self.max_body_bytes:
            return self._error(413, "AgentArts.01020007", "request body exceeds 2 MiB")
        body = json.loads(raw)
        stored = self.sessions.get(request.match_info["sid"])
        if stored is None or stored.deleted:
            return self._error(404, "AgentArts.01020005", "session does not exist")
        messages = body.get("messages") or []
        if not 1 <= len(messages) <= 100:
            return self._error(413, "AgentArts.01020007", "message count out of range")

        key = body.get("idempotency_key")
        if key:
            digest = hashlib.sha256(raw).hexdigest()
            receipt = stored.receipts.get(key)
            if receipt is not None:
                if receipt["digest"] != digest:
                    return self._error(409, "AgentArts.01020006", "idempotency_key reused with different content")
                first, count = receipt["first"], receipt["count"]
                return web.json_response(
                    {
                        "messages": [
                            self._row_response(stored, request.match_info["sid"], row)
                            for row in stored.rows[first:first + count]
                        ],
                        "count": count,
                    },
                    status=201,
                )
        last_seq = len(stored.rows)
        if "prev_seq" in body and body["prev_seq"] != last_seq:
            return self._error(
                409, "AgentArts.01020006",
                f"prev_seq={body['prev_seq']} does not match current seq={last_seq}",
            )
        first = last_seq
        for message in messages:
            if any(row["id"] == message.get("id") for row in stored.rows):
                return self._error(409, "AgentArts.01020006", "message id already exists")
            stored.rows.append(json.loads(json.dumps(message)))
        if key:
            stored.receipts[key] = {
                "digest": hashlib.sha256(raw).hexdigest(), "first": first, "count": len(messages)
            }
        return web.json_response(
            {
                "messages": [
                    self._row_response(stored, request.match_info["sid"], row)
                    for row in stored.rows[first:]
                ],
                "count": len(messages),
            },
            status=201,
        )

    async def _list_messages(self, request: web.Request) -> web.Response:
        stored = self.sessions.get(request.match_info["sid"])
        if stored is None or stored.deleted:
            return self._error(404, "AgentArts.01020005", "session does not exist")
        limit = int(request.query.get("limit", 20))
        offset = int(request.query.get("offset", 0))
        rows = [
            self._row_response(stored, request.match_info["sid"], row, offset_index=i)
            for i, row in enumerate(stored.rows)
        ]
        page = rows[offset:offset + limit]
        return web.json_response(
            {"items": page, "total": len(rows), "limit": limit, "offset": offset,
             "has_more": offset + len(page) < len(rows)}
        )

    # -- helpers -----------------------------------------------------------------

    def _row_response(self, stored: _StoredSession, sid: str, row: dict, *, offset_index: int | None = None) -> dict:
        seq = (offset_index if offset_index is not None else stored.rows.index(row)) + 1
        response = {
            "id": row["id"],
            "session_id": sid,
            "seq": seq,
            "role": row["role"],
            "parts": row["parts"],
            "skip_extract": row.get("skip_extract", False),
        }
        if seq - 1 in self.corrupt_row_offsets:
            response["parts"] = [dict(p) for p in row["parts"]]
            response["parts"][0] = {"type": "data", "data": {"kind": "custom", "content": "corrupted"}}
        meta = row.get("meta")
        if isinstance(meta, str):
            response["meta"] = json.loads(meta)
        elif meta is not None:
            response["meta"] = meta
        return response

    @staticmethod
    def _error(status: int, code: str, message: str) -> web.Response:
        return web.json_response({"error_code": code, "error_msg": message}, status=status)

    # -- test introspection ---------------------------------------------------

    def server_rows(self, session_id: str) -> list[dict]:
        stored = self.sessions[session_id]
        return [self._row_response(stored, session_id, row, offset_index=i) for i, row in enumerate(stored.rows)]

    def decoded_lines(self, session_id: str) -> list:
        """Decode rows read back into original JSONL lines via the codec (aligned with local file frames)."""
        envelopes = []
        from openjiuwen.extensions.checkpointer.agentarts.message_codec import decode_frame

        for row in self.server_rows(session_id):
            envelopes.append(decode_frame(row))
        return envelopes


@pytest_asyncio.fixture
async def mock_server():
    server = MockAgentArtsServer()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
def kit() -> SessionKit:
    return SessionKit()


def _arts_options(server: MockAgentArtsServer, **overrides) -> dict:
    conf = {
        "base_url": server.base_url,
        "space_id": "space-1",
        "api_key": "test-token",
        "allow_insecure_http": True,
        "timeout_seconds": 5.0,
    }
    conf.update(overrides)
    return conf


@pytest_asyncio.fixture
async def make_arts_cp(mock_server):
    """Factory ``make_arts_cp(**conf_overrides)`` -> AgentArtsCheckpointer (closed on teardown)."""
    created: list[AgentArtsCheckpointer] = []

    def _make(**overrides) -> AgentArtsCheckpointer:
        cp = AgentArtsCheckpointer(AgentArtsCheckpointerOptions.from_conf(_arts_options(mock_server, **overrides)))
        created.append(cp)
        return cp

    yield _make
    for cp in created:
        await cp.close()
