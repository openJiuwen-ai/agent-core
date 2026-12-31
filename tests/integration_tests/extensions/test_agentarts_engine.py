# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Read/write path tests for ``AgentArtsSessionEngine`` against a mock remote.

Covers: open idempotency and identity validation, conditional append
(prev_seq CAS), idempotent retry confirmation, contiguity validation,
snapshot rotation, explicit failures on remote faults / data corruption,
and loud errors on exceeding limits.
"""

import pytest

from openjiuwen.core.session.checkpointer.jsonl.codec import build_envelope
from openjiuwen.extensions.checkpointer.agentarts.client import AgentArtsMemoryClient
from openjiuwen.extensions.checkpointer.agentarts.engine import (
    AgentArtsEngineError,
    AgentArtsFrameTooLargeError,
    AgentArtsSessionEngine,
)
from openjiuwen.extensions.checkpointer.agentarts.message_codec import FORMAT, remote_session_id

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]  # real localhost socket (testing.md layering)


def make_client(server) -> AgentArtsMemoryClient:
    return AgentArtsMemoryClient(
        base_url=server.base_url,
        space_id="space-1",
        api_key="test-token",
        allow_insecure_http=True,
        timeout_seconds=5.0,
    )


async def make_engine(server, session_id="s1", **kwargs) -> AgentArtsSessionEngine:
    client = make_client(server)
    engine = AgentArtsSessionEngine(client, session_id, **kwargs)
    return engine


class TestOpen:
    async def test_open_creates_session_once_and_is_idempotent(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.open()
        rid = remote_session_id("s1")
        assert rid in mock_server.sessions
        assert mock_server.sessions[rid].meta["harness"]["format"] == FORMAT
        assert mock_server.sessions[rid].meta["harness"]["session_id"] == "s1"
        await engine.close()

    async def test_open_rejects_foreign_harness_meta(self, mock_server):
        # Pre-occupied: another plugin wrote a Session with a different format
        rid = remote_session_id("s1")
        mock_server.sessions[rid] = type(mock_server.sessions.get("x", None)) or None
        from tests.integration_tests.extensions.conftest import _StoredSession

        mock_server.sessions[rid] = _StoredSession(meta={"harness": {"format": "dsh/v1"}})
        engine = await make_engine(mock_server)
        with pytest.raises(RuntimeError, match="harness format"):
            await engine.open()

    async def test_open_rejects_mismatched_session_id(self, mock_server):
        from tests.integration_tests.extensions.conftest import _StoredSession

        rid = remote_session_id("s1")
        mock_server.sessions[rid] = _StoredSession(
            meta={"harness": {"format": FORMAT, "session_id": "another"}}
        )
        engine = await make_engine(mock_server)
        with pytest.raises(RuntimeError, match="belongs to session_id"):
            await engine.open()


class TestAppendAndRecover:
    async def test_append_assigns_sequential_offsets_and_recovers(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        for i in range(4):
            await engine.append("agent", "a1", "step", {"iteration": i})
        assert engine.next_seq == 4
        rid = remote_session_id("s1")
        rows = mock_server.server_rows(rid)
        assert [r["seq"] for r in rows] == [1, 2, 3, 4]
        assert [r["id"] for r in rows] == [f"hmsg-{i}" for i in range(4)]
        assert all(r["skip_extract"] for r in rows)

        result = await engine.read_and_recover()
        assert [e.seq for e in result.records] == [0, 1, 2, 3]
        assert result.from_archive is False and result.truncated is False
        await engine.close()

    async def test_second_engine_recovers_and_continues_appending(self, mock_server):
        first = await make_engine(mock_server)
        await first.open()
        await first.append("agent", "a1", "step", {"iteration": 0})
        await first.append("agent", "a1", "step", {"iteration": 1})
        await first.close()

        second = await make_engine(mock_server)
        result = await second.read_and_recover()
        assert len(result.records) == 2
        await second.append("agent", "a1", "final", {"iteration": 2})
        assert second.next_seq == 3
        rows = mock_server.server_rows(remote_session_id("s1"))
        assert len(rows) == 3
        await second.close()

    async def test_prev_seq_conflict_between_two_live_engines(self, mock_server):
        first = await make_engine(mock_server)
        second = await make_engine(mock_server)
        await first.open()
        await second.open()
        await first.append("agent", "a1", "step", {"i": 0, "writer": "first"})
        second._recovered = True  # second's open() saw an empty remote: no auto re-recovery
        # second still believes the tail seq is 0: the conditional append must fail
        # and the cursor must not advance (a same-offset write with different
        # content cannot be absorbed by idempotent confirmation)
        with pytest.raises(AgentArtsEngineError, match="prev_seq conflict"):
            await second.append("agent", "a1", "step", {"i": 0, "writer": "second"})
        assert second.next_seq == 0
        # Can continue after re-recovery
        await second.read_and_recover()
        await second.append("agent", "a1", "step", {"i": 1, "writer": "second"})
        await first.close()
        await second.close()

    async def test_server_error_propagates_and_cursor_stays(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        mock_server.fail_next_appends = 1
        with pytest.raises(AgentArtsEngineError, match="AgentArts append failed"):
            await engine.append("agent", "a1", "step", {"i": 1})
        assert engine.next_seq == 1
        await engine.append("agent", "a1", "step", {"i": 1})  # after recovery, rewrites at the original offset
        assert engine.next_seq == 2
        result = await engine.read_and_recover()
        assert [e.payload["i"] for e in result.records] == [0, 1]
        await engine.close()

    async def test_corrupted_row_fails_recovery_loudly(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        await engine.append("agent", "a1", "step", {"i": 1})
        mock_server.corrupt_row_offsets = {1}
        with pytest.raises(AgentArtsEngineError, match="failed validation"):
            await engine.read_and_recover()
        await engine.close()

    async def test_seq_gap_fails_recovery(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        # Inject a row directly into the server that is validly encoded but has a jumping offset
        rogue = build_envelope(5, 1787588000.0, "agent", "a1", "step", {"i": 99})
        from openjiuwen.extensions.checkpointer.agentarts.message_codec import encode_frame

        mock_server.sessions[remote_session_id("s1")].rows.append(encode_frame(rogue))
        # The server assigns seq by append position (2nd row gets seq=2) while the
        # row id is hmsg-5: identity validation fails before contiguity
        # validation — both failures must raise explicitly; skipping is not allowed.
        with pytest.raises(AgentArtsEngineError, match="not contiguous|does not match offset"):
            await engine.read_and_recover()
        await engine.close()


class TestCloseAndReuse:
    """After close(), the next use re-opens and recovers (cursor + projection baseline)."""

    async def test_append_after_close_recovers_cursor(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        await engine.close()

        appended = await engine.append("agent", "a1", "step", {"i": 1})
        assert appended.seq == 1
        rows = mock_server.server_rows(remote_session_id("s1"))
        assert [r["seq"] for r in rows] == [1, 2]
        await engine.close()

    async def test_open_and_append_after_close(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        await engine.close()

        await engine.open()
        appended = await engine.append("agent", "a1", "step", {"i": 1})
        assert appended.seq == 1
        assert engine.next_seq == 2
        rows = mock_server.server_rows(remote_session_id("s1"))
        assert len(rows) == 2
        await engine.close()

    async def test_close_then_append_same_payload_writes_new_frame(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        await engine.close()

        # Recovery moves next_seq past the committed row, so the same payload is
        # a new frame at seq=1 — not an idempotent confirmation of the old row.
        appended = await engine.append("agent", "a1", "step", {"i": 0})
        assert appended.seq == 1
        rows = mock_server.server_rows(remote_session_id("s1"))
        assert len(rows) == 2
        await engine.close()


class TestRotation:
    async def test_snapshot_rotation_resets_counters_and_replays(self, mock_server):
        engine = await make_engine(mock_server, max_segment_events=2)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        await engine.append("agent", "a1", "step", {"i": 1})
        assert engine.should_rotate() is True
        await engine.rotate_with_snapshot(lambda: {"entities": []})
        assert engine.should_rotate() is False
        assert engine.events_since_snapshot == 0
        rows = mock_server.server_rows(remote_session_id("s1"))
        assert len(rows) == 3 and rows[2]["seq"] == 3
        result = await engine.read_and_recover()
        assert result.records[-1].op == "snapshot"
        assert engine.should_rotate() is False
        await engine.close()


class TestLimits:
    async def test_oversized_frame_fails_loudly(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        huge = {"entities": [{"ns": "session", "entity_id": "*", "snapshot": {"blob": "z" * 1_200_000}}]}
        with pytest.raises((AgentArtsFrameTooLargeError, AgentArtsEngineError)):
            await engine.append("session", "*", "snapshot", huge)
        assert engine.next_seq == 0
        await engine.close()


class TestIdempotency:
    async def test_retry_after_ambiguous_failure_confirms_commit(self, mock_server):
        """Server already committed but the response was lost: the retry hits 409
        + the idempotency-key receipt -> confirmed, then the cursor advances.

        How it is simulated: use the client directly to replay the same frame
        with the same idempotency_key (the server first returns the idempotent
        receipt), then let the engine verify content consistency on the 409 path.
        """
        engine = await make_engine(mock_server)
        await engine.open()
        envelope = build_envelope(0, 1787588000.0, "agent", "a1", "step", {"i": 0})
        from openjiuwen.extensions.checkpointer.agentarts.message_codec import encode_frame, idempotency_key

        rid = remote_session_id("s1")
        row = encode_frame(envelope)
        await engine._client.add_messages(
            rid, [row], prev_seq=0, key=idempotency_key(rid, 0), timestamp_ms=1787588000000
        )
        engine._next_seq = 0
        engine._recovered = True  # external commit happened after recovery; replay at the same offset
        # The engine appends at the same offset: the server returns the idempotent
        # receipt instead of 409 -> receipt validation passes
        appended = await engine.append("agent", "a1", "step", {"i": 0})
        assert appended.seq == 0
        assert engine.next_seq == 1
        assert mock_server.append_calls == 2  # one external + one engine (idempotent replay)
        rows = mock_server.server_rows(rid)
        assert len(rows) == 1  # no duplicate write
        await engine.close()

    async def test_conflicting_rewrite_at_same_offset_is_rejected(self, mock_server):
        engine = await make_engine(mock_server)
        await engine.open()
        await engine.append("agent", "a1", "step", {"i": 0})
        # Fake local state: wind next_seq back and rewrite the same offset with different content
        engine._next_seq = 0
        with pytest.raises(AgentArtsEngineError, match="prev_seq conflict"):
            await engine.append("agent", "a1", "step", {"i": "different"})
        await engine.close()


async def test_messages_not_found_does_not_mean_empty(mock_server):
    from openjiuwen.extensions.checkpointer.agentarts.client import AgentArtsNotFoundError

    client = make_client(mock_server)
    try:
        assert await client.get_session("missing") is None
        with pytest.raises(AgentArtsNotFoundError):
            await client.collect_messages("missing")
    finally:
        await client.close()


async def test_react_propagates_remote_save_failure():
    from unittest.mock import AsyncMock

    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent

    session = AsyncMock()
    session.save_agent_step.side_effect = AgentArtsEngineError("remote unavailable")
    with pytest.raises(AgentArtsEngineError, match="remote unavailable"):
        await ReActAgent._save_agent_step(None, session, 0, "q")


async def test_react_propagates_remote_end_failure():
    from unittest.mock import AsyncMock

    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent

    session = AsyncMock()
    session.end_agent_steps.side_effect = AgentArtsEngineError("remote unavailable")
    with pytest.raises(AgentArtsEngineError, match="remote unavailable"):
        await ReActAgent._end_agent_steps(None, session, interrupted=False)


async def test_react_end_non_fatal_failure_only_warns():
    from unittest.mock import AsyncMock

    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent

    session = AsyncMock()
    session.end_agent_steps.side_effect = RuntimeError("non-fatal backend hiccup")
    # Non-fatal failures keep the old behavior: swallowed into a warning, no raise.
    await ReActAgent._end_agent_steps(None, session, interrupted=False)


class TestExtractionWiring:
    async def test_extract_enabled_engine_marks_projected_rows_false(self, mock_server):
        engine = await make_engine(mock_server, extract_enabled=True)
        await engine.open()
        # A single-message append delta contains the projection, skip_extract=false.
        delta = [
            {
                "__jws_serde__": "step_dataclass",
                "type": "MessageDelta",
                "fields": {
                    "kind": "append",
                    "context_id": "cid",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            }
        ]
        await engine.append("agent", "a1", "step", {"context": delta, "state": {}})
        rid = remote_session_id("s1")
        rows = mock_server.server_rows(rid)
        assert rows[-1]["skip_extract"] is False
        # An upsert frame contains only data segments, skip_extract=true.
        await engine.append("session", "*", "upsert", {"snapshot": {"a": 1}})
        rows = mock_server.server_rows(rid)
        assert rows[-1]["skip_extract"] is True
        await engine.close()

    async def test_receipt_skip_extract_mismatch_fails_loudly(self, mock_server):
        # The server receipt's skip_extract must match the request; on mismatch it fails and the cursor does not move
        engine = await make_engine(mock_server)
        await engine.open()

        original = mock_server._row_response

        def flipping_row_response(stored, sid, row, *, offset_index=None):
            response = original(stored, sid, row, offset_index=offset_index)
            response["skip_extract"] = not row["skip_extract"]
            return response

        mock_server._row_response = flipping_row_response
        try:
            with pytest.raises(Exception, match="skip_extract"):
                await engine.append("agent", "a1", "step", {"iteration": 0})
        finally:
            mock_server._row_response = original
        assert engine.next_seq == 0  # cursor did not advance

    async def test_recovery_tolerates_mixed_extract_history(self, mock_server):
        # Reading does not depend on the write switch: first write rows with
        # extraction on, then recover with an engine where it is off
        writer = await make_engine(mock_server, extract_enabled=True)
        await writer.open()
        delta = [
            {
                "__jws_serde__": "step_dataclass",
                "type": "MessageDelta",
                "fields": {
                    "kind": "append",
                    "context_id": "cid",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            }
        ]
        await writer.append("agent", "a1", "step", {"context": delta, "state": {}})
        await writer.close()

        reader = await make_engine(mock_server)
        result = await reader.read_and_recover()
        assert [e.seq for e in result.records] == [0]
        assert result.records[0].payload["context"][0]["fields"]["messages"][0]["content"] == "hello"
        await reader.close()


class TestIdempotentConfirmProjectionConflicts:
    """409 confirmation must check the projection and skip_extract of the row
    already committed at the same offset (gap 1)."""

    @staticmethod
    def _delta(messages, kind="append"):
        return {
            "context": [{
                "__jws_serde__": "step_dataclass", "type": "MessageDelta",
                "fields": {"context_id": "cid", "kind": kind, "messages": messages, "offload_messages": None},
            }],
            "state": {},
        }

    async def test_same_offset_different_skip_extract_not_confirmed(self, mock_server):
        # Writer A (extraction on) has committed a projected row at the same
        # offset; writer B (extraction off) retries: frame semantics are the
        # same but skip_extract differs → cannot confirm success → prev_seq conflict
        writer = await make_engine(mock_server, extract_enabled=True)
        await writer.open()
        await writer.append("agent", "a1", "step", self._delta([{"role": "user", "content": "q"}]))
        await writer.close()

        engine = await make_engine(mock_server, extract_enabled=False)
        await engine.read_and_recover()
        engine._next_seq = 0  # retry at the same offset: same frame semantics, different skip_extract
        with pytest.raises(AgentArtsEngineError, match="prev_seq conflict"):
            await engine.append("agent", "a1", "step", self._delta([{"role": "user", "content": "q"}]))
        await engine.close()

    async def test_same_offset_different_projection_not_confirmed(self, mock_server):
        # Different frame semantics (different message content → different projection) → conflict rejected
        writer = await make_engine(mock_server, extract_enabled=True)
        await writer.open()
        await writer.append("agent", "a1", "step", self._delta([{"role": "user", "content": "q1"}]))
        await writer.close()

        engine = await make_engine(mock_server, extract_enabled=True)
        await engine.read_and_recover()
        engine._next_seq = 0  # fake local state to rewrite the same offset with different projection content
        with pytest.raises(AgentArtsEngineError, match="prev_seq conflict"):
            await engine.append("agent", "a1", "step", self._delta([{"role": "user", "content": "different"}]))
        await engine.close()

    async def test_identical_retry_with_same_extraction_confirmed(self, mock_server):
        # Idempotent retry with the same config (simulating a resend after a lost response): confirmed, cursor advances
        engine = await make_engine(mock_server, extract_enabled=True)
        await engine.open()
        await engine.append("agent", "a1", "step", self._delta([{"role": "user", "content": "q"}]))
        engine._next_seq = 0  # retry the same offset with the same content
        await engine.append("agent", "a1", "step", self._delta([{"role": "user", "content": "q"}]))
        assert engine.next_seq == 1
        await engine.close()

    async def test_projection_state_rebuilt_consistently_after_recovery(self, mock_server):
        """The baseline rebuilt by recovery matches the writer-side advancement (interrupt advances it too)."""
        engine = await make_engine(mock_server, extract_enabled=True)
        await engine.open()
        await engine.append("agent", "a1", "step", self._delta([{"role": "user", "content": "q"}], kind="reset"))
        await engine.append("agent", "a1", "interrupt", self._delta([{"role": "assistant", "content": "x"}]))
        write_state = engine._projection_state
        await engine.close()

        second = await make_engine(mock_server, extract_enabled=True)
        await second.read_and_recover()
        assert second._projection_state == write_state
        # A later reset aligns: x is not re-projected, only the new addition is projected
        await second.append("agent", "a1", "step", self._delta(
            [{"role": "user", "content": "q"}, {"role": "assistant", "content": "x"},
             {"role": "assistant", "content": "y"}], kind="reset"
        ))
        rid = remote_session_id("s1")
        rows = mock_server.server_rows(rid)
        last = rows[-1]
        texts = [p.get("text") for p in last["parts"] if p.get("type") == "text"]
        assert texts == ["y"]
        await second.close()
