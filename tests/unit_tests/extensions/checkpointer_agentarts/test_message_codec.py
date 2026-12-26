# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for ``message_codec``: standard layout, projection planning,
budget degradation, round-trip consistency, identity / CRC validation,
oversize failures, receipt verification, and session replay.

The test list corresponds one-to-one to the "test guardrails" section in
``CODEC.md``.
"""

import json

import pytest

from openjiuwen.core.session.checkpointer.jsonl.codec import build_envelope
from openjiuwen.extensions.checkpointer.agentarts import message_codec as mc
from tests.unit_tests.extensions.checkpointer_agentarts.fixtures_rows import CAPTURED_SESSIONS


def make_env(seq=0, op="step", payload=None, ns="agent", entity_id="agent-1", ts=1787588000.25):
    return build_envelope(seq, ts, ns, entity_id, op, payload if payload is not None else {})


def serde_message_delta(messages, kind="append", context_id="cid", offload=None):
    return {
        "__jws_serde__": "step_dataclass",
        "type": "MessageDelta",
        "fields": {"context_id": context_id, "kind": kind, "messages": messages, "offload_messages": offload},
    }


def range_delta(start, end, messages, context_id="cid"):
    return {
        "__jws_serde__": "step_dataclass",
        "type": "RangeDelta",
        "fields": {"context_id": context_id, "start": start, "end": end,
                   "messages": messages, "offload_messages": None, "kind": "replace_range"},
    }


def step_payload(context, iteration=0, query="q", state=None, state_full=None):
    return {"iteration": iteration, "query": query, "context": context, "state": state, "state_full": state_full}


ENTITY_KEY = ("agent", "agent-1")


def plan_row(payload, op="step", contexts=None, seq=0, ns="agent", entity_id="agent-1", **encode_kw):
    """plan_projection + encode_frame in one step: returns
    (row, new_messages, the advanced baseline for that entity)."""
    envelope = make_env(seq=seq, op=op, payload=payload, ns=ns, entity_id=entity_id)
    full_state = {(ns, entity_id): contexts} if contexts is not None else {}
    new_messages, advanced = mc.plan_projection(envelope, full_state)
    row = mc.encode_frame(envelope, new_messages=new_messages, **encode_kw)
    return row, new_messages, advanced.get((ns, entity_id), {})


def roundtrip(envelope, **encode_kw):
    """encode → remote row (server-side view: seq=offset+1, meta as an object) → decode."""
    row = mc.encode_frame(envelope, **encode_kw)
    server_row = dict(row)
    server_row["seq"] = envelope.seq + 1
    server_row["meta"] = json.loads(row["meta"])
    decoded = mc.decode_frame(server_row)
    assert decoded == envelope
    return row, decoded


def server_row_of(row, seq):
    out = dict(row)
    out["seq"] = seq + 1
    out["meta"] = json.loads(row["meta"])
    return out


def harness_of(row):
    meta = row.get("meta")
    return (json.loads(meta) if isinstance(meta, str) else meta)["harness"]


def data_payload(row):
    return json.loads("".join(p["data"]["content"] for p in row["parts"] if p.get("type") == "data"))


def projection_parts(row):
    return [p for p in row["parts"] if p.get("type") != "data"]


# --------------------------------------------------------------------------- standard row shape


class TestStandardRowShape:
    def test_single_user_message_row(self):
        payload = step_payload([serde_message_delta([{"role": "user", "content": "hello"}])])
        row, new_messages, _ = plan_row(payload)
        assert row["id"] == "hmsg-0"
        assert row["role"] == "user"
        assert len(new_messages) == 1
        # projection parts carry their own role explicitly; data sits at the end
        # and is the complete native frame (seq included)
        assert row["parts"][0] == {"type": "text", "role": "user", "text": "hello"}
        data_parts = row["parts"][1:]
        assert all(p["type"] == "data" and p["data"]["kind"] == "custom" for p in data_parts)
        data = data_payload(row)
        assert data["seq"] == 0 and data["op"] == "step"
        assert data["payload"]["context"][0]["fields"]["messages"][0]["content"] == "hello"
        assert harness_of(row) == {
            "codec": mc.FORMAT, "type": "step", "encoding": "standard", "visibility": "dialogue",
        }
        roundtrip(make_env(payload=payload))

    def test_assistant_text_and_tool_calls_each_carry_role(self):
        message = {
            "role": "assistant", "content": "calling tools",
            "tool_calls": [
                {"id": "call-1", "type": "function", "function": {"name": "search", "arguments": "{}"}},
                {"id": "call-2", "type": "function", "function": {"name": "read", "arguments": "{}"}},
            ],
        }
        payload = step_payload([serde_message_delta([message])])
        row, new_messages, _ = plan_row(payload, op="final")
        assert row["role"] == "assistant"
        types = [p["type"] for p in projection_parts(row)]
        assert types == ["text", "tool_call", "tool_call"]
        assert all(p.get("role") == "assistant" for p in projection_parts(row))
        # the native frame drops no fields: the full message is still in the data section
        data = data_payload(row)
        restored = data["payload"]["context"][0]["fields"]["messages"][0]
        assert restored["content"] == "calling tools" and len(restored["tool_calls"]) == 2

    def test_tool_result_projection(self):
        payload = step_payload(
            [serde_message_delta([{"role": "tool", "content": "result body", "tool_call_id": "call-9"}])]
        )
        row, _, _ = plan_row(payload)
        assert row["role"] == "tool"
        assert row["parts"][0] == {
            "type": "tool_result", "role": "tool",
            "tool_result": {"tool_call_id": "call-9", "content": "result body"},
        }

    def test_multi_role_row_outer_is_system(self):
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "q"}, {"role": "assistant", "content": "a"},
        ])])
        row, new_messages, _ = plan_row(payload)
        assert row["role"] == "system"
        assert [p["role"] for p in projection_parts(row)] == ["user", "assistant"]
        assert len(new_messages) == 2

    def test_data_only_rows_for_non_projection_ops(self):
        for op, payload in [
            ("snapshot", {"entities": [{"ns": "agent", "entity_id": "a", "snapshot": {"x": 1}}]}),
            ("upsert", {"snapshot": {"y": 2}}),
            ("clear", {}),
            ("interrupt", step_payload([serde_message_delta([{"role": "user", "content": "x"}])], iteration=2)),
            ("step", step_payload([])),  # empty context
        ]:
            row, new_messages, _ = plan_row(payload, op=op)
            assert row["role"] == "system", op
            assert projection_parts(row) == [], op
            assert row["skip_extract"] is True, op
            assert harness_of(row)["encoding"] == "standard", op
            assert new_messages == [], op

    def test_system_messages_excluded_from_projection(self):
        payload = step_payload([serde_message_delta([
            {"role": "system", "content": "internal instructions"}, {"role": "user", "content": "real question"},
        ])])
        row, _, _ = plan_row(payload)
        texts = [p["text"] for p in projection_parts(row) if p["type"] == "text"]
        assert texts == ["real question"]
        # the native frame still keeps system messages
        assert len(data_payload(row)["payload"]["context"][0]["fields"]["messages"]) == 2

    def test_state_delta_stays_native(self):
        payload = step_payload(
            [serde_message_delta([{"role": "user", "content": "hi"}])],
            state={"set": {"global_state.done": True}, "removed": []},
        )
        row, _, _ = plan_row(payload)
        assert data_payload(row)["payload"]["state"] == {"set": {"global_state.done": True}, "removed": []}


# --------------------------------------------------------------------------- projection planning (baseline)


class TestProjectionPlanning:
    def test_append_projects_all_messages(self):
        payload = step_payload(
            [serde_message_delta([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])]
        )
        _, new_messages, state = plan_row(payload)
        assert [m["role"] for m in new_messages] == ["user", "assistant"]
        assert len(state["cid"]) == 2

    def test_first_reset_covers_user_statement(self):
        # jws-e2e-mem-54096309e53e hmsg-0 scenario: the user's original words in
        # the first reset frame must enter the projection
        statement = "我在做端到端测试，我的测试代号是 abc123，我住在杭州。"
        payload = step_payload([serde_message_delta([{"role": "user", "content": statement}], kind="reset")])
        row, new_messages, _ = plan_row(payload)
        assert len(new_messages) == 1
        assert projection_parts(row) == [{"type": "text", "role": "user", "text": statement}]

    def test_duplicate_reset_after_restart_skips_history(self):
        # restart replay: a reset with identical content yields no new messages relative to the baseline
        baseline = {"cid": [{"role": "user", "content": "same"}, {"role": "assistant", "content": "reply"}]}
        payload = step_payload([serde_message_delta(
            [{"role": "user", "content": "same"}, {"role": "assistant", "content": "reply"}], kind="reset"
        )])
        row, new_messages, _ = plan_row(payload, contexts=baseline)
        assert new_messages == []
        assert projection_parts(row) == []

    def test_reset_with_extended_tail_projects_tail_only(self):
        baseline = {"cid": [{"role": "user", "content": "q1"}]}
        payload = step_payload([serde_message_delta(
            [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"}], kind="reset"
        )])
        _, new_messages, state = plan_row(payload, contexts=baseline)
        assert [m.get("content") for m in new_messages] == ["a1"]
        assert len(state["cid"]) == 2

    def test_replace_range_rewrite_only_is_not_new(self):
        # jws-e2e-08e2d074ec52 hmsg-3 scenario: [1,2) replaced by 1 message = compressing rewrite, not projected
        baseline = {"cid": [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "old long answer"},
            {"role": "assistant", "content": "final"},
        ]}
        payload = step_payload([range_delta(1, 2, [{"role": "assistant", "content": "compressed"}])])
        row, new_messages, _ = plan_row(payload, contexts=baseline)
        assert new_messages == []
        assert projection_parts(row) == []

    def test_replace_range_tail_insertion_is_new(self):
        # jws-e2e-2c01be039d26 hmsg-4 scenario: the tail beyond the original length
        # after splicing (new user+assistant) is projected
        baseline = {"cid": [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "old"},
        ]}
        payload = step_payload([range_delta(2, 2, [
            {"role": "user", "content": "next q"}, {"role": "assistant", "content": "next a"},
        ])])
        _, new_messages, state = plan_row(payload, contexts=baseline)
        assert [m["content"] for m in new_messages] == ["next q", "next a"]
        assert len(state["cid"]) == 4

    def test_multi_delta_frame_merges_new_messages_in_order(self):
        baseline = {"cid": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a1"}]}
        payload = step_payload([
            range_delta(1, 2, [{"role": "assistant", "content": "rewritten a1"}]),  # rewrite: skipped
            serde_message_delta([{"role": "user", "content": "q2"}, {"role": "assistant", "content": "a2"}]),
        ])
        _, new_messages, _ = plan_row(payload, contexts=baseline)
        assert [m["content"] for m in new_messages] == ["q2", "a2"]

    def test_baseline_advances_across_frames_and_survives_restart(self):
        # frame sequence: reset(q) → append(a) → under the new baseline, reset(q,a) yields no new messages
        payload1 = step_payload([serde_message_delta([{"role": "user", "content": "q"}], kind="reset")])
        row1, _, state1 = plan_row(payload1, seq=0)
        payload2 = step_payload([serde_message_delta([{"role": "assistant", "content": "a"}])])
        row2, _, state2 = plan_row(payload2, contexts=state1, seq=1)
        payload3 = step_payload([serde_message_delta(
            [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}], kind="reset"
        )])
        row3, new3, _ = plan_row(payload3, contexts=state2, seq=2)
        assert new3 == [] and projection_parts(row3) == []

    def test_invalid_content_yields_no_projection_but_row_keeps_native(self):
        for message in (
            {"role": "user", "content": "has\x00nul"},
            {"role": "user", "content": [{"type": "image", "url": "u"}]},
            {"role": "user", "content": ""},
            {"role": "developer", "content": "x"},
            {"role": "tool", "content": "r", "tool_call_id": "spaces id"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "bad id!", "type": "function", "function": {"name": "x", "arguments": "{}"}}]},
        ):
            payload = step_payload([serde_message_delta([message])])
            row, _, _ = plan_row(payload)
            assert projection_parts(row) == [], message.get("role")
            # the native frame is lossless
            assert data_payload(row)["payload"]["context"][0]["fields"]["messages"][0] == message
            roundtrip(make_env(payload=payload))

    def test_lone_surrogate_rejected_upstream(self):
        with pytest.raises(ValueError):
            make_env(
                op="step",
                payload=step_payload(
                    [serde_message_delta([{"role": "user", "content": "lone\ud800surrogate"}])]
                ),
            )


# --------------------------------------------------------------------------- budget and degradation


class TestBudgetAndDegradation:
    def test_native_lossless_priority_over_projection(self):
        # when data segments consume the whole budget, all projections degrade;
        # the native frame is still written in full
        message = {"role": "user", "content": "x" * 50}
        payload = step_payload([serde_message_delta([message])])
        payload["state_full"] = {"big": "y" * 400_000}  # ≈ 5 data segments
        row, _, _ = plan_row(payload, part_limit=5)
        assert projection_parts(row) == []
        assert len([p for p in row["parts"] if p["type"] == "data"]) == 5
        roundtrip(make_env(payload=payload), part_limit=5)

    def test_projection_fits_in_remaining_budget(self):
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "interim", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "content": "r", "tool_call_id": "c1"},
            {"role": "assistant", "content": "final answer"},
        ])])
        row, _, _ = plan_row(payload, part_limit=10)
        # 1 data segment + projections ≤ 9: every candidate should fit
        types = [p["type"] for p in projection_parts(row)]
        assert "text" in types and "tool_call" in types and "tool_result" in types

    def test_degradation_priority_keeps_user_input_first(self):
        # the budget fits only 1 projection part: user input is kept, the rest degrade
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "user statement"},
            {"role": "assistant", "content": "interim", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "content": "result", "tool_call_id": "c1"},
            {"role": "assistant", "content": "final answer"},
        ])])
        payload["state_full"] = {"big": "z" * 250_000}  # 3 data segments; part_limit=4 → projection budget 1
        row, _, _ = plan_row(payload, part_limit=4)
        assert projection_parts(row) == [{"type": "text", "role": "user", "text": "user statement"}]
        assert len([p for p in row["parts"] if p["type"] == "data"]) == 3

    def test_selected_candidates_keep_original_order(self):
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "interim note", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "content": "r", "tool_call_id": "c1"},
            {"role": "assistant", "content": "final answer"},
        ])])
        payload["state_full"] = {"big": "z" * 150_000}  # 2 data segments; part_limit=4 → projection budget 2
        row, _, _ = plan_row(payload, part_limit=4)
        # budget 2: user(0) + final answer(1) are selected; paired tools (2 parts)
        # and the interim note (4) degrade; original order preserved
        assert [p["text"] for p in projection_parts(row) if p["type"] == "text"] == ["q", "final answer"]

    def test_send_time_assert_never_exceeds_part_limit(self):
        payload = {"entities": [{"ns": "session", "entity_id": "*", "snapshot": {"blob": "z" * 1_200_000}}]}
        envelope = make_env(op="snapshot", payload=payload)
        with pytest.raises(mc.AgentArtsFrameTooLargeError, match="data parts"):
            mc.encode_frame(envelope)

    def test_part_limit_validated_by_engine_side_conf(self):
        from openjiuwen.extensions.checkpointer.agentarts.checkpointer import AgentArtsCheckpointerOptions

        with pytest.raises(ValueError, match="part_limit"):
            AgentArtsCheckpointerOptions.from_conf(
                {"base_url": "https://x", "space_id": "s", "api_key": "k", "part_limit": mc.PART_LIMIT + 1}
            )


# --------------------------------------------------------------------------- round-trip consistency


class TestRoundTrip:
    @pytest.mark.parametrize("role,content", [
        ("user", "你好，世界"),
        ("user", ["multi", "block", "文本"]),
        ("assistant", "纯文本回复"),
        ("assistant", ["a", "b"]),
        ("system", "system prompt"),
        ("tool", "工具输出"),
    ])
    def test_roundtrip_simple_messages(self, role, content):
        message = {"role": role, "content": content}
        if role == "tool":
            message["tool_call_id"] = "call-1"
        payload = step_payload([serde_message_delta([message])])
        envelope = make_env(payload=payload)
        row = mc.encode_frame(envelope)
        # pass new_messages explicitly to simulate engine-side planning (no baseline → reset/append in full)
        new_messages, _ = mc.plan_projection(envelope, None)
        row = mc.encode_frame(envelope, new_messages=new_messages)
        decoded = mc.decode_frame(server_row_of(row, envelope.seq))
        assert decoded == envelope

    def test_roundtrip_preserves_extra_message_fields(self):
        message = {
            "role": "assistant", "content": "reply",
            "metadata": {"k": "v"}, "usage_metadata": {"input_tokens": 5}, "finish_reason": "stop",
        }
        envelope = make_env(op="final", payload=step_payload([serde_message_delta([message])]))
        roundtrip(envelope)

    def test_roundtrip_large_payload_shards_data_parts(self):
        message = {"role": "user", "content": "x" * 50}
        payload = step_payload([serde_message_delta([message])])
        payload["state_full"] = {"big": "y" * 400_000}
        envelope = make_env(payload=payload)
        row = mc.encode_frame(envelope)
        data_parts = [p for p in row["parts"] if p["type"] == "data"]
        assert len(data_parts) > 1
        assert all(mc.utf16_len(p["data"]["content"]) <= mc.CHAR_LIMIT for p in data_parts)
        roundtrip(envelope)

    def test_roundtrip_snapshot_and_tombstones(self):
        payload = {"entities": [
            {"ns": "agent", "entity_id": "a1", "snapshot": {"context": {}, "state": {}},
             "track_meta": {
                 "last_iteration": 4, "last_query": "q", "last_kind": "step", "status": "idle", "resume": None
             }},
            {"ns": "workflow", "entity_id": "wf-1", "snapshot": {"state": {"a": 1}}},
        ]}
        roundtrip(make_env(seq=7, op="snapshot", ns="session", entity_id="*", payload=payload))
        roundtrip(make_env(seq=8, op="clear", ns="workflow-graph", entity_id="wf-1", payload={}))


# --------------------------------------------------------------------------- decode validation


class TestDecodeValidation:
    def _row(self, **kw):
        payload = kw.pop("payload", step_payload([serde_message_delta([{"role": "user", "content": "hi"}])]))
        envelope = make_env(**kw, payload=payload) if kw else make_env(payload=payload)
        new_messages, _ = mc.plan_projection(envelope, None)
        row = mc.encode_frame(envelope, new_messages=new_messages)
        return server_row_of(row, envelope.seq)

    def test_rejects_wrong_codec(self):
        row = self._row()
        row["meta"]["harness"]["codec"] = "dsh/v1"
        with pytest.raises(mc.AgentArtsFrameError, match="codec"):
            mc.decode_frame(row)

    @pytest.mark.parametrize("encoding", ["raw", "projected", None])
    def test_rejects_nonstandard_or_missing_encoding(self, encoding):
        row = self._row()
        harness = row["meta"]["harness"]
        if encoding is None:
            del harness["encoding"]
        else:
            harness["encoding"] = encoding
        with pytest.raises(mc.AgentArtsFrameError, match="unknown encoding"):
            mc.decode_frame(row)

    def test_rejects_id_seq_mismatch(self):
        row = self._row(seq=3)
        row["id"] = "hmsg-9"
        with pytest.raises(mc.AgentArtsFrameError, match="does not match offset"):
            mc.decode_frame(row)

    def test_rejects_embedded_seq_mismatch(self):
        row = self._row()
        data = json.loads("".join(p["data"]["content"] for p in row["parts"] if p["type"] == "data"))
        data["seq"] = 42  # the seq inside the data section does not match the row number
        shards = mc._split_data(json.dumps(data, separators=(",", ":")), mc.CHAR_LIMIT)
        row["parts"] = row["parts"][:1] + [
            {"type": "data", "data": {"kind": "custom", "content": s}} for s in shards
        ]
        # recompute the CRC so frame-field validation passes, exposing the seq consistency check
        from openjiuwen.core.session.checkpointer.jsonl.codec import compute_crc

        fields = {k: v for k, v in data.items() if k != "crc"}
        data["crc"] = compute_crc(fields)
        shards = mc._split_data(json.dumps(data, separators=(",", ":")), mc.CHAR_LIMIT)
        row["parts"] = row["parts"][:1] + [
            {"type": "data", "data": {"kind": "custom", "content": s}} for s in shards
        ]
        with pytest.raises(mc.AgentArtsFrameError, match="does not match row offset"):
            mc.decode_frame(row)

    def test_rejects_crc_tampering(self):
        row = self._row()
        row["parts"][0] = {"type": "text", "role": "user", "text": "tampered"}
        # a rewritten projection does not affect recovery
        assert mc.decode_frame(row).payload  # projection is one-way: still decodable
        data = json.loads("".join(p["data"]["content"] for p in row["parts"] if p["type"] == "data"))
        data["payload"]["query"] = "tampered"
        shards = mc._split_data(json.dumps(data, separators=(",", ":")), mc.CHAR_LIMIT)
        row["parts"] = row["parts"][:1] + [
            {"type": "data", "data": {"kind": "custom", "content": s}} for s in shards
        ]
        with pytest.raises(mc.AgentArtsFrameError, match="CRC"):
            mc.decode_frame(row)

    def test_rejects_unknown_projection_part_type(self):
        row = self._row(op="clear", payload={})
        row["parts"] = [{"type": "video", "role": "user"}] + row["parts"]
        row["meta"]["harness"]["encoding"] = "standard"
        with pytest.raises(mc.AgentArtsFrameError, match="non-projection part"):
            mc.decode_frame(row)

    def test_rejects_invalid_projection_role(self):
        row = self._row()
        row["parts"][0]["role"] = "narrator"
        with pytest.raises(mc.AgentArtsFrameError, match="role"):
            mc.decode_frame(row)

    def test_tolerates_stripped_part_roles(self):
        # the server strips part.role: lenient decoding (outer role and visibility checks are skipped)
        row = self._row()
        for part in row["parts"]:
            part.pop("role", None)
        assert mc.decode_frame(row).op == "step"

    def test_rejects_outer_role_mismatch_when_roles_present(self):
        row = self._row()
        row["role"] = "assistant"
        with pytest.raises(mc.AgentArtsFrameError, match="role does not match"):
            mc.decode_frame(row)

    def test_rejects_false_without_projections(self):
        row = self._row(op="upsert", payload={"snapshot": {}})
        row["skip_extract"] = False
        with pytest.raises(mc.AgentArtsFrameError, match="at least one projection"):
            mc.decode_frame(row)

    def test_rejects_non_boolean_skip_extract(self):
        row = self._row()
        for bad in (None, "false", 0):
            row["skip_extract"] = bad
            with pytest.raises(mc.AgentArtsFrameError, match="skip_extract"):
                mc.decode_frame(row)

    def test_rejects_meta_type_mismatch(self):
        row = self._row()
        row["meta"]["harness"]["type"] = "final"
        with pytest.raises(mc.AgentArtsFrameError, match="does not match frame op"):
            mc.decode_frame(row)

    def test_rejects_corrupted_data_join(self):
        row = self._row(op="clear", payload={})
        row["parts"][0]["data"]["content"] = "not json{"
        with pytest.raises(mc.AgentArtsFrameError, match="not valid JSON"):
            mc.decode_frame(row)


# --------------------------------------------------------------------------- extraction semantics


class TestMemoryExtraction:
    def test_extract_disabled_keeps_all_rows_true(self):
        payload = step_payload([serde_message_delta([{"role": "user", "content": "hi"}])])
        row, _, _ = plan_row(payload)
        assert row["skip_extract"] is True

    def test_extract_enabled_marks_rows_with_projection_false(self):
        payload = step_payload([serde_message_delta([{"role": "user", "content": "hi"}])])
        row, _, _ = plan_row(payload, extract_enabled=True)
        assert row["skip_extract"] is False

    def test_extract_enabled_keeps_data_only_rows_true(self):
        for op, payload in (
            ("upsert", {"snapshot": {"a": 1}}),
            ("snapshot", {"entities": []}),
            ("interrupt", step_payload([serde_message_delta([{"role": "user", "content": "x"}])])),
        ):
            row, _, _ = plan_row(payload, op=op, extract_enabled=True)
            assert row["skip_extract"] is True, op

    def test_visibility_dialogue_for_user_assistant_text(self):
        payload = step_payload([serde_message_delta([{"role": "user", "content": "hi"}])])
        for enabled in (False, True):
            row, _, _ = plan_row(payload, extract_enabled=enabled)
            assert harness_of(row)["visibility"] == "dialogue", enabled

    def test_visibility_runtime_for_tool_only_and_data_only(self):
        tool_payload = step_payload(
            [serde_message_delta([{"role": "tool", "content": "42", "tool_call_id": "call-1"}])]
        )
        row, _, _ = plan_row(tool_payload)
        assert row["role"] == "tool"
        assert harness_of(row)["visibility"] == "runtime"
        raw = mc.encode_frame(make_env(op="upsert", payload={"snapshot": {}}))
        assert harness_of(raw)["visibility"] == "runtime"

    def test_user_statement_survives_without_assistant_echo(self):
        # "user statement not echoed by the assistant" scenario: the statement appears only in the user projection
        statement = "我的测试代号是 deadbeef1234，我住在杭州。"
        baseline = {"cid": [{"role": "user", "content": statement}]}
        payload = step_payload([serde_message_delta([{"role": "assistant", "content": "好的，已记录。"}])])
        row, new_messages, _ = plan_row(payload, contexts=baseline, extract_enabled=True)
        assert new_messages == [{"role": "assistant", "content": "好的，已记录。"}]
        # this frame carries only the assistant projection; the statement lives
        # solely in the earlier user frame (baseline dedup), no assistant echo
        texts = [(p["role"], p["text"]) for p in projection_parts(row) if p["type"] == "text"]
        assert texts == [("assistant", "好的，已记录。")]
        assert all(statement not in text for _, text in texts)


# --------------------------------------------------------------------------- receipt verification


class TestReceiptVerification:
    def _requested(self):
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "content": "r", "tool_call_id": "c1"},
        ])])
        row, _, _ = plan_row(payload, extract_enabled=True)
        return row

    def test_exact_receipt_passes(self):
        row = self._requested()
        mc.verify_receipt_projections(row, dict(row))

    def test_stripped_roles_tolerated(self):
        row = self._requested()
        receipt = dict(row)
        receipt["parts"] = [{k: v for k, v in p.items() if k != "role"} for p in row["parts"]]
        mc.verify_receipt_projections(row, receipt)

    def test_missing_projection_part_rejected(self):
        row = self._requested()
        receipt = dict(row)
        receipt["parts"] = [p for p in row["parts"] if not (p.get("type") == "text" and p.get("role") == "user")]
        with pytest.raises(mc.AgentArtsFrameError, match="projection count"):
            mc.verify_receipt_projections(row, receipt)

    def test_role_mismatch_rejected_when_server_keeps_roles(self):
        row = self._requested()
        receipt = dict(row)
        receipt["parts"] = [
            {**p, "role": "assistant"} if p.get("type") == "text" and p.get("role") == "user" else p
            for p in row["parts"]
        ]
        with pytest.raises(mc.AgentArtsFrameError, match="role"):
            mc.verify_receipt_projections(row, receipt)

    def test_skip_extract_mismatch_rejected(self):
        row = self._requested()
        receipt = dict(row, skip_extract=not row["skip_extract"])
        with pytest.raises(mc.AgentArtsFrameError, match="skip_extract"):
            mc.verify_receipt_projections(row, receipt)


# --------------------------------------------------------------------------- limits and utility functions


class TestLimits:
    def test_shard_never_splits_surrogate_pair(self):
        text = "🎉" * 60_000  # 60k code points = 120k UTF-16 units: must be segmented without splitting surrogate pairs
        assert mc.utf16_len(text) == 120_000
        shards = mc._split_data(text, mc.CHAR_LIMIT)
        assert len(shards) == 2
        assert mc.utf16_len(shards[0]) == mc.CHAR_LIMIT
        assert shards[0].endswith("\ud83c") is False or shards[0][-1] == "🎉"
        assert "".join(shards) == text

    def test_request_body_budget_helper(self):
        body = {"messages": [mc.encode_frame(make_env())], "prev_seq": 0}
        assert mc.encoded_frame_bytes(body) < mc.BATCH_BYTES_LIMIT

    def test_remote_session_id_is_raw_and_overlong_rejected(self):
        # no derivation: the remote Session ID is the raw session_id, so the
        # agent side can use it to filter recall precisely
        assert mc.remote_session_id("abc-123") == "abc-123"
        assert mc.remote_session_id("s" * 64) == "s" * 64  # kept as-is within the platform limit
        with pytest.raises(ValueError, match="remote session id"):
            mc.remote_session_id("s" * 65)  # overlong fails explicitly, no silent hashing
        with pytest.raises(ValueError, match="remote session id"):
            mc.remote_session_id("bad/id")  # illegal character (outside the openjiuwen whitelist)

    def test_idempotency_key_shape(self):
        key = mc.idempotency_key("abc", 41)
        assert key.startswith("icp-") and len(key) <= 255
        assert mc.idempotency_key("abc", 41) == key
        assert mc.idempotency_key("abc", 42) != key


class TestEncodeDoesNotMutateEnvelope:
    def test_encode_keeps_payload_intact(self):
        payload = step_payload([serde_message_delta([{"role": "user", "content": "keep"}])])
        before = json.dumps(payload, sort_keys=True)
        envelope = make_env(payload=payload)
        mc.encode_frame(envelope)
        assert json.dumps(envelope.payload, sort_keys=True) == before


def test_remote_pickle_rejected_even_with_valid_crc(monkeypatch):
    env = make_env(payload={"nested": [{"__jws_serde__": "pickle_b64", "data": "AA=="}]})
    with pytest.raises(mc.AgentArtsFrameError, match="pickle_b64"):
        mc.encode_frame(env)
    with monkeypatch.context() as patch:
        patch.setattr(mc, "_validate_remote_payload", lambda value: None)
        row = mc.encode_frame(env)
    with pytest.raises(mc.AgentArtsFrameError, match="pickle_b64"):
        mc.decode_frame({**row, "seq": 1})


# --------------------------------------------------------------------------- real cloud row snapshots


class TestE2ECapturedRowsFixture:
    """Row-snapshot guardrails for a real cloud e2e session (standard layout).

    The data comes from a 2026-12-25 agentarts-e2e real-environment run
    capture, converted offline to the standard layout (legacy raw/projected
    readers were removed before release; see the fixture's _source note).
    Guards decode, row identity and extraction flag not drifting across
    re-encode, and whole-session replay rebuilding the message sequence.
    """

    @classmethod
    def _rows(cls, name: str) -> list[dict]:
        rows = []
        for row in CAPTURED_SESSIONS[name]["rows"]:
            row = dict(row)
            if isinstance(row.get("meta"), dict):
                row["meta"] = json.dumps(row["meta"], ensure_ascii=False, separators=(",", ":"))
            rows.append(row)
        return rows

    def test_all_captured_rows_decode(self):
        for name in ("legacy_all_raw_5rows", "tool_dialog_6rows", "extraction_3rows"):
            rows = self._rows(name)
            envelopes = [mc.decode_frame(row) for row in rows]
            assert [e.seq for e in envelopes] == list(range(len(rows))), name

    def test_all_rows_use_standard_encoding(self):
        for name in ("legacy_all_raw_5rows", "tool_dialog_6rows", "extraction_3rows"):
            for row in self._rows(name):
                harness = json.loads(row["meta"])["harness"]
                assert harness["encoding"] == "standard", (name, row["id"])

    def test_tool_dialog_row_shapes_and_flags(self):
        rows = self._rows("tool_dialog_6rows")
        shapes = [(json.loads(r["meta"])["harness"]["encoding"], r["role"], r["skip_extract"]) for r in rows]
        # real shapes after conversion: a reset frame (multi-role projection, skip decided by
        # the switch at conversion time), a tool result frame (skip=False), a summary frame,
        # and empty final / snapshot frames (data only)
        assert shapes[1] == ("standard", "tool", False)
        assert shapes[2] == ("standard", "assistant", False)
        assert shapes[3:] == [("standard", "system", True)] * 3
        assert all(e == "standard" for e, _, _ in shapes), shapes

    def test_extraction_session_projected_row_is_dialogue(self):
        rows = self._rows("extraction_3rows")
        projected = [r for r in rows if r["parts"] and r["parts"][0].get("type") != "data"]
        row = next(r for r in projected if r["role"] == "assistant")
        assert row["parts"][0]["type"] == "text"
        assert row["skip_extract"] is False
        assert json.loads(row["meta"])["harness"]["visibility"] == "dialogue"
        # the first frame (the user-statement reset frame) is likewise projected and decodable
        assert rows[0]["parts"][0].get("type") == "text" and rows[0]["role"] == "user"

    def test_captured_rows_survive_reencode_roundtrip(self):
        """Verify that re-encoding a standard snapshot preserves row IDs,
        extraction flags, and the complete native frame."""
        for name in ("legacy_all_raw_5rows", "tool_dialog_6rows", "extraction_3rows"):
            for row in self._rows(name):
                envelope = mc.decode_frame(row)
                extract_on = row["skip_extract"] is False
                new_messages, _ = mc.plan_projection(envelope, None)
                reencoded = mc.encode_frame(
                    envelope, extract_enabled=extract_on, part_limit=mc.PART_LIMIT, new_messages=new_messages
                )
                assert reencoded["id"] == row["id"], (name, row["id"])
                assert reencoded["skip_extract"] == row["skip_extract"], (name, row["id"])
                # the data section still carries the complete native frame
                data = json.loads("".join(
                    p["data"]["content"] for p in reencoded["parts"] if p.get("type") == "data"
                ))
                assert data["payload"] == envelope.payload, (name, row["id"])
                again = mc.decode_frame(server_row_of(reencoded, envelope.seq))
                assert again == envelope, (name, row["id"])

    def test_recovered_session_replays_to_same_state(self):
        rows = self._rows("tool_dialog_6rows")
        envelopes = [mc.decode_frame(row) for row in rows]
        from openjiuwen.core.session.checkpointer.jsonl.checkpointer import _replay

        replayed = _replay(envelopes)
        context = (replayed.get(("agent", "agent-e2e")) or {}).snapshot or {}
        state = context.get("context") or {}
        messages = ((state.get("cid") or {}).get("messages") or [])
        contents = [m.get("content") for m in messages]
        assert any("nonce" in str(c) for c in contents), contents
        entity = replayed.get(("agent", "agent-e2e"))
        assert entity is not None and entity.last_kind in ("final", None)


class TestConservativeBaselineRules:
    """Conservative handling of history rewrites / mid-insertions (shifted history is not projected)."""

    def test_mid_insertion_does_not_project_shifted_history(self):
        # [A,B,C] with X inserted mid at [1,1) → [A,X,B,C]: C shifts position, nothing is projected
        baseline = {"cid": [
            {"role": "user", "content": "A"}, {"role": "assistant", "content": "B"},
            {"role": "assistant", "content": "C"},
        ]}
        payload = step_payload([range_delta(1, 1, [{"role": "assistant", "content": "X"}])])
        row, new_messages, state = plan_row(payload, contexts=baseline)
        assert new_messages == [] and projection_parts(row) == []
        assert [m["content"] for m in state["cid"]] == ["A", "X", "B", "C"]  # the baseline still splices faithfully

    def test_non_prefix_reset_rewrite_does_not_project(self):
        # baseline [A,B], reset [A,X] (mid rewrite): non-prefix shape → not projected
        baseline = {"cid": [{"role": "user", "content": "A"}, {"role": "assistant", "content": "B"}]}
        payload = step_payload([serde_message_delta(
            [{"role": "user", "content": "A"}, {"role": "assistant", "content": "X"}], kind="reset"
        )])
        row, new_messages, _ = plan_row(payload, contexts=baseline)
        assert new_messages == [] and projection_parts(row) == []

    def test_interrupt_advances_baseline_without_projection(self):
        # step(user) → interrupt frame append(assistant x): interrupt is not projected but advances the baseline;
        # the subsequent reset [user, x, y] extends the prefix → only y is projected
        payload1 = step_payload([serde_message_delta([{"role": "user", "content": "q"}], kind="reset")])
        _, _, state1 = plan_row(payload1, seq=0)
        payload2 = step_payload([serde_message_delta([{"role": "assistant", "content": "x"}])])
        row2, new2, state2 = plan_row(payload2, op="interrupt", contexts=state1, seq=1)
        assert new2 == [] and projection_parts(row2) == []  # interrupt is not projected
        payload3 = step_payload([serde_message_delta(
            [{"role": "user", "content": "q"}, {"role": "assistant", "content": "x"},
             {"role": "assistant", "content": "y"}], kind="reset"
        )])
        row3, new3, _ = plan_row(payload3, contexts=state2, seq=2)
        assert [m["content"] for m in new3] == ["y"]
        assert projection_parts(row3) == [{"type": "text", "role": "assistant", "text": "y"}]


class TestBaselineReplaySemantics:
    """Baseline and _replay semantics alignment for snapshot / upsert / clear."""

    @staticmethod
    def _snapshot_payload(contexts_by_entity):
        return {"entities": [
            {"ns": "agent", "entity_id": eid, "snapshot": {"context": ctx, "state": {}},
             "track_meta": {"last_iteration": 0, "last_query": "", "last_kind": None, "status": "idle", "resume": None}}
            for eid, ctx in contexts_by_entity.items()
        ] + [
            {"ns": "workflow", "entity_id": "wf", "snapshot": {"state": 1}},
        ]}

    def test_snapshot_replaces_agent_baselines(self):
        # the baseline holds old messages + an entity absent from the snapshot
        # -> after snapshot, only the contexts inside the snapshot remain
        baseline_full = {
            ("agent", "agent-1"): {"cid": [{"role": "user", "content": "old"}]},
            ("agent", "ghost"): {"cid": [{"role": "user", "content": "gone"}]},
        }
        snap_ctx = {"cid": {"messages": [{"role": "user", "content": "q"}], "offload_messages": {}}}
        envelope = make_env(seq=5, op="snapshot", ns="session", entity_id="*",
                            payload=self._snapshot_payload({"agent-1": snap_ctx}))
        new_messages, advanced = mc.plan_projection(envelope, baseline_full)
        assert new_messages == []
        assert advanced == {("agent", "agent-1"): {"cid": [{"role": "user", "content": "q"}]}}  # ghost is cleared

    def test_post_snapshot_reset_aligns_without_reprojection(self):
        snap_ctx = {"cid": {"messages": [{"role": "user", "content": "q"}], "offload_messages": {}}}
        envelope = make_env(seq=5, op="snapshot", ns="session", entity_id="*",
                            payload=self._snapshot_payload({"agent-1": snap_ctx}))
        _, state = mc.plan_projection(envelope, None)
        payload = step_payload([serde_message_delta(
            [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}], kind="reset"
        )])
        row, new_messages, _ = plan_row(payload, contexts=state[("agent", "agent-1")], seq=6)
        assert [m["content"] for m in new_messages] == ["a"]  # snapshot baseline aligned: q is not re-projected

    def test_clear_removes_entity_baseline(self):
        baseline_full = {("agent", "agent-1"): {"cid": [{"role": "user", "content": "q"}]}}
        envelope = make_env(seq=3, op="clear", ns="agent", entity_id="agent-1", payload={})
        new_messages, advanced = mc.plan_projection(envelope, baseline_full)
        assert new_messages == [] and advanced == {}

    def test_upsert_refreshes_entity_baseline(self):
        upsert_ctx = {"cid": {"messages": [{"role": "assistant", "content": "u"}], "offload_messages": {}}}
        envelope = make_env(seq=4, op="upsert", ns="agent", entity_id="agent-1",
                            payload={"snapshot": {"context": upsert_ctx, "state": {}}})
        new_messages, advanced = mc.plan_projection(envelope, {("agent", "agent-1"): {"cid": []}})
        assert new_messages == []
        assert advanced[("agent", "agent-1")] == {"cid": [{"role": "assistant", "content": "u"}]}

    def test_write_and_recovery_baselines_agree(self):
        """Frame-by-frame advance on the write side and frame-by-frame replay on
        the recovery side yield the same baseline (incl. interrupt/snapshot/clear)."""
        frames = [
            make_env(seq=0, op="step", payload=step_payload([serde_message_delta(
                [{"role": "user", "content": "q"}], kind="reset")])),
            make_env(seq=1, op="interrupt", payload=step_payload([serde_message_delta(
                [{"role": "assistant", "content": "x"}])])),
            make_env(seq=2, op="final", payload=step_payload([serde_message_delta(
                [{"role": "assistant", "content": "y"}])])),
            make_env(seq=3, op="clear", ns="workflow", entity_id="wf", payload={}),
        ]
        write_state: dict = {}
        for envelope in frames:
            _, write_state = mc.plan_projection(envelope, write_state)
        replay_state: dict = {}
        for envelope in frames:
            mc.apply_frame_projection(replay_state, envelope)
        assert write_state == replay_state == {
            ("agent", "agent-1"): {"cid": [
                {"role": "user", "content": "q"},
                {"role": "assistant", "content": "x"},
                {"role": "assistant", "content": "y"},
            ]}
        }


class TestReceiptOrderSensitivity:
    def _requested(self):
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "second"},
        ])])
        row, _, _ = plan_row(payload, extract_enabled=True)
        return row

    def test_reordered_projections_rejected(self):
        row = self._requested()
        receipt = dict(row)
        projs = [p for p in row["parts"] if p.get("type") != "data"]
        receipt["parts"] = [projs[1], projs[0]] + [p for p in row["parts"] if p.get("type") == "data"]
        with pytest.raises(mc.AgentArtsFrameError, match="content mismatch"):
            mc.verify_receipt_projections(row, receipt)

    def test_extra_projection_appended_rejected(self):
        row = self._requested()
        receipt = dict(row)
        receipt["parts"] = row["parts"][:-1] + [
            {"type": "text", "role": "user", "text": "extra"}, row["parts"][-1]
        ]
        with pytest.raises(mc.AgentArtsFrameError, match="projection count"):
            mc.verify_receipt_projections(row, receipt)

    def test_outer_role_mismatch_rejected(self):
        row = self._requested()
        receipt = dict(row, role="assistant")
        with pytest.raises(mc.AgentArtsFrameError, match="role"):
            mc.verify_receipt_projections(row, receipt)

    def test_error_message_never_contains_conversation_text(self):
        row = self._requested()
        receipt = dict(row)
        projs = [p for p in row["parts"] if p.get("type") != "data"]
        receipt["parts"] = [{**projs[0], "text": "tampered content"}, projs[1]] + [
            p for p in row["parts"] if p.get("type") == "data"
        ]
        with pytest.raises(mc.AgentArtsFrameError) as excinfo:
            mc.verify_receipt_projections(row, receipt)
        assert "first" not in str(excinfo.value) and "tampered" not in str(excinfo.value)
        assert "digest=" in str(excinfo.value)  # digest only


class TestByteBudgetShedding:
    def test_sheds_low_priority_projections_first(self):
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "user statement"},
            {"role": "assistant", "content": "interim", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "content": "result", "tool_call_id": "c1"},
            {"role": "assistant", "content": "final answer"},
        ])])
        payload["state_full"] = {"big": "z" * 2000}
        row, _, _ = plan_row(payload, extract_enabled=True, byte_budget=3600)
        # the budget fits only the user: low-priority items (paired tools / interim note / final answer) are shed
        texts = [p["text"] for p in projection_parts(row) if p["type"] == "text"]
        assert "user statement" in texts
        assert all(t != "interim" for t in texts)
        assert len(json.dumps(row, separators=(",", ":"))) <= 3600 - 512
        # the remaining projection row's skip/role are recomputed after shedding
        if projection_parts(row):
            assert row["skip_extract"] is False

    def test_native_only_over_budget_fails_loudly(self):
        payload = {"entities": [{"ns": "session", "entity_id": "*", "snapshot": {"blob": "z" * 4000}}]}
        envelope = make_env(op="snapshot", payload=payload)
        with pytest.raises(mc.AgentArtsFrameTooLargeError, match="native row"):
            mc.encode_frame(envelope, byte_budget=2000)

    def test_no_budget_constraint_when_none(self):
        payload = step_payload([serde_message_delta([{"role": "user", "content": "hi"}])])
        row, _, _ = plan_row(payload, byte_budget=None)
        assert projection_parts(row)


class TestReviewFixes:
    """Targeted guardrails for the 12 review fixes (Spec 3/4/5)."""

    def test_range_mixed_rewrite_with_growth_does_not_project(self):
        # Spec 3: [1,3) of [A,B,C] → [X,B,C,D] (ABC→AXBCD): C shifts and D is new,
        # old-vs-new is undecidable → the whole delta is skipped conservatively, and the baseline splices faithfully
        baseline = {"cid": [
            {"role": "user", "content": "A"}, {"role": "assistant", "content": "B"},
            {"role": "assistant", "content": "C"},
        ]}
        payload = step_payload([range_delta(1, 3, [
            {"role": "assistant", "content": "X"}, {"role": "assistant", "content": "B"},
            {"role": "assistant", "content": "C"}, {"role": "assistant", "content": "D"},
        ])])
        row, new_messages, state = plan_row(payload, contexts=baseline)
        assert new_messages == [] and projection_parts(row) == []
        assert [m["content"] for m in state["cid"]] == ["A", "X", "B", "C", "D"]

    def test_range_pure_append_after_tail_projects_all(self):
        # Spec 3: start >= len(baseline) (pure append) → all messages are projected
        baseline = {"cid": [{"role": "user", "content": "A"}]}
        payload = step_payload([range_delta(1, 1, [
            {"role": "assistant", "content": "B"}, {"role": "user", "content": "C"},
        ])])
        _, new_messages, _ = plan_row(payload, contexts=baseline)
        assert [m["content"] for m in new_messages] == ["B", "C"]

    def test_tool_call_with_extra_keys_still_projects(self):
        # Spec 4: extra keys like response_item_id no longer clear the whole group
        payload = step_payload([serde_message_delta([
            {"role": "assistant", "content": "go", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"},
                 "response_item_id": "ri-1"},
            ]},
            {"role": "tool", "content": "r1", "tool_call_id": "c1"},
        ])])
        row, _, _ = plan_row(payload, extract_enabled=True)
        types = [p["type"] for p in projection_parts(row)]
        assert "text" in types and "tool_call" in types and "tool_result" in types

    def test_mixed_legal_and_illegal_calls_keep_legal(self):
        # Spec 4: same group [legal, illegal id] → only the illegal item is skipped
        payload = step_payload([serde_message_delta([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "good-1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
                {"id": "bad id!", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ]},
        ])])
        row, _, _ = plan_row(payload)
        calls = [p for p in projection_parts(row) if p["type"] == "tool_call"]
        assert [c["tool_call"]["id"] for c in calls] == ["good-1"]

    def test_parallel_calls_results_interleave_by_original_position(self):
        # Spec 5: CallA,CallB,ResultA,ResultB → output A,B,RA,RB (by original part position)
        payload = step_payload([serde_message_delta([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "ca", "type": "function", "function": {"name": "fa", "arguments": "{}"}},
                {"id": "cb", "type": "function", "function": {"name": "fb", "arguments": "{}"}},
            ]},
            {"role": "tool", "content": "ra", "tool_call_id": "ca"},
            {"role": "tool", "content": "rb", "tool_call_id": "cb"},
        ])])
        row, _, _ = plan_row(payload)
        seq = []
        for p in projection_parts(row):
            if p["type"] == "tool_call":
                seq.append(p["tool_call"]["id"])
            else:
                seq.append(p["tool_result"]["tool_call_id"] + ":r")
        assert seq == ["ca", "cb", "ca:r", "cb:r"], seq

    def test_pair_group_shed_keeps_group_intact(self):
        # Spec 5: budget shedding works per group (paired tools are not split
        # apart): budget 2 -> keep one whole pair rather than two half pairs
        payload = step_payload([serde_message_delta([
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "ca", "type": "function", "function": {"name": "fa", "arguments": "{}"}},
                {"id": "cb", "type": "function", "function": {"name": "fb", "arguments": "{}"}},
            ]},
            {"role": "tool", "content": "ra", "tool_call_id": "ca"},
            {"role": "tool", "content": "rb", "tool_call_id": "cb"},
        ])])
        payload["state_full"] = {"big": "z" * 150_000}  # 2 data segments
        # part_limit=5: projection budget 3 → user(1) + one whole pair(2); the other pair degrades
        row, _, _ = plan_row(payload, part_limit=5)
        types = [p["type"] for p in projection_parts(row)]
        assert types.count("text") == 1
        assert types.count("tool_call") == 1 and types.count("tool_result") == 1


class TestUnifiedExceptionSystem:
    """Spec 8: plugin exceptions integrate into the unified StatusCode/BaseError while preserving caller semantics."""

    def test_frame_error_carries_status_and_legacy_bases(self):
        from openjiuwen.core.common.exception.codes import StatusCode as _SC

        err = mc.AgentArtsFrameError("bad shape")
        assert err.status is _SC.SCHEMA_VALIDATE_INVALID  # reuses the generic code
        assert isinstance(err, ValueError)  # compatible with the jsonl re-raise list
        assert err.fatal_checkpoint_error is True
        assert "bad shape" in str(err)
        # the to_dict template renders without <missing:> and holds no sensitive data
        rendered = err.to_dict()["message"]
        assert "<missing:" not in rendered
        assert err.params["data"] == "checkpoint frame"
    def test_engine_error_carries_status_and_broken_base(self):
        from openjiuwen.extensions.checkpointer.agentarts.engine import AgentArtsEngineError
        from openjiuwen.core.session.checkpointer.jsonl.engine import SessionEngineBrokenError
        from openjiuwen.core.common.exception.errors import ExecutionError

        cause = RuntimeError("http dropped")
        err = AgentArtsEngineError("boom", cause=cause)
        from openjiuwen.core.common.exception.codes import StatusCode as _SC
        assert err.status is _SC.ERROR
        # the framework-wide generic code; the extension-private class carries the details
        assert "<missing:" not in err.message and "boom" in err.message  # the template renders with no missing params
        assert isinstance(err, SessionEngineBrokenError)  # hit by the JsonlCheckpointer re-raise
        assert isinstance(err, ExecutionError) and err.recoverable is True
        assert err.cause is cause  # cause is preserved
        assert err.fatal_checkpoint_error is True

    def test_conf_error_template_renders_without_missing(self):
        err = mc.AgentArtsConfError("bad conf")
        rendered = err.to_dict()["message"]
        assert "<missing:" not in rendered
        assert err.params["session_id"] == "N/A"

    def test_api_error_keeps_structured_fields(self):
        from openjiuwen.extensions.checkpointer.agentarts.client import AgentArtsConflictError

        err = AgentArtsConflictError(409, "AgentArts.01020006", "dup", "/v1/core/spaces/x/sessions/y/messages")
        from openjiuwen.core.common.exception.codes import StatusCode as _SC
        assert err.status is _SC.ERROR
        assert err.http_status == 409 and err.error_code == "AgentArts.01020006"
        # the engine 409 branch depends on this
        assert isinstance(err, RuntimeError)
        assert "HTTP 409" in str(err)
