# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for cross-turn compacted context snapshots and digest guards."""

from __future__ import annotations

import pytest

from openjiuwen.core.context_engine.snapshot import (
    SNAPSHOT_SCHEMA,
    ContextSnapshot,
    SnapshotCommitPolicy,
    SnapshotWatermark,
    can_commit_snapshot,
    message_digest,
    normalize_message,
    prefix_digest,
    slice_turn,
    summarized_turn_range,
    trim_compactions,
    trim_offload_index,
    turn_number_for_index,
    user_turn_starts,
    verify_snapshot,
)
from openjiuwen.core.foundation.llm import AssistantMessage, SystemMessage, UserMessage


def _sample_history() -> list[dict]:
    return [
        {"role": "system", "content": "Follow policy", "extra_noise": "ignored"},
        {"role": "user", "content": "Turn 1 part A"},
        {"role": "user", "content": "Turn 1 part B"},
        {"role": "assistant", "content": "Answer 1"},
        {"role": "user", "content": "Turn 2 question"},
        {"role": "assistant", "content": "Answer 2"},
    ]


class TestContextSnapshot:
    """Verify snapshot serialization, domain-separated digests, and commit guards."""

    def test_normalize_message_supports_dict_and_pydantic_messages(self) -> None:
        raw = {"role": "user", "content": "hello", "transient_ts": 123, "name": None}
        assert normalize_message(raw) == {"role": "user", "content": "hello"}

        msg = UserMessage(content="hello")
        normalized = normalize_message(msg)
        assert normalized["role"] == "user"
        assert normalized["content"] == "hello"

        assistant = AssistantMessage(content="ok", parser_content=object(), logprobs=object())
        assert normalize_message(assistant)["role"] == "assistant"
        assert normalize_message(SystemMessage(content="sys"))["role"] == "system"

        with pytest.raises(TypeError):
            normalize_message(object())  # type: ignore[arg-type]

    def test_domain_separation_between_prefix_and_single_message_digest(self) -> None:
        single = [{"role": "user", "content": "same payload"}]
        p_digest = prefix_digest(single, 1)
        m_digest = message_digest(single[0])
        assert p_digest.startswith("sha256:")
        assert m_digest.startswith("sha256:")
        assert p_digest != m_digest

    def test_prefix_digest_ignores_extra_non_identity_fields(self) -> None:
        h1 = [{"role": "user", "content": "query", "trace_id": "a"}]
        h2 = [{"role": "user", "content": "query", "trace_id": "b"}]
        assert prefix_digest(h1, 1) == prefix_digest(h2, 1)

    def test_snapshot_and_watermark_roundtrip(self) -> None:
        history = _sample_history()
        digest = prefix_digest(history, 4)
        snapshot = ContextSnapshot(
            revision=3,
            covered_count=4,
            covered_digest=digest,
            engine_version="0.1.22",
            messages=[{"role": "system", "content": "compacted summary"}],
            offload_index={"h1": {"turn": 1}},
            summarized_turns={"from": 1, "to": 1},
            usage={"prompt_tokens": 120},
            compactions=[{"trigger": "auto"}],
            metadata={"lang": "zh"},
            token_ratio=0.42,
            auto_compact_paused=True,
            context_id="ctx-01",
        )
        encoded = snapshot.to_dict()
        assert encoded["schema"] == SNAPSHOT_SCHEMA
        restored = ContextSnapshot.from_dict(encoded)
        assert restored == snapshot

        wm = snapshot.watermark()
        assert SnapshotWatermark.from_dict(wm.to_dict()) == wm
        assert ContextSnapshot.from_dict({"schema": "wrong.v0"}) is None
        assert ContextSnapshot.from_dict(None) is None
        assert SnapshotWatermark.from_dict({"revision": "bad"}) is None

    def test_verify_snapshot_accepts_valid_and_explains_every_rejection(self) -> None:
        history = _sample_history()
        digest = prefix_digest(history, 4)
        snap = ContextSnapshot(
            revision=2,
            covered_count=4,
            covered_digest=digest,
            engine_version="0.1.22",
        )
        wm = snap.watermark()

        assert verify_snapshot(snap, wm, history, engine_version="0.1.22") == (True, "")
        assert verify_snapshot(snap, None, history, engine_version="0.1.22") == (
            False,
            "missing_watermark",
        )
        assert verify_snapshot(
            snap,
            SnapshotWatermark(1, 4, digest, "0.1.22"),
            history,
            engine_version="0.1.22",
        ) == (False, "revision_mismatch")
        assert verify_snapshot(snap, wm, history, engine_version="0.1.23") == (
            False,
            "engine_version_mismatch",
        )
        assert verify_snapshot(
            snap,
            SnapshotWatermark(2, 3, digest, "0.1.22"),
            history,
            engine_version="0.1.22",
        ) == (False, "covered_count_mismatch")
        assert verify_snapshot(snap, wm, history[:2], engine_version="0.1.22") == (
            False,
            "history_shorter_than_snapshot",
        )

        tampered = list(history)
        tampered[1] = {"role": "user", "content": "Rewritten Turn 1"}
        assert verify_snapshot(snap, wm, tampered, engine_version="0.1.22") == (
            False,
            "digest_mismatch",
        )

        # Snapshot's own covered_digest must also match, even if watermark matches history.
        corrupted_snap = ContextSnapshot(
            revision=2,
            covered_count=4,
            covered_digest="sha256:stale_other_snapshot_digest",
            engine_version="0.1.22",
            context_id="ctx-a",
        )
        assert verify_snapshot(corrupted_snap, wm, history, engine_version="0.1.22") == (
            False,
            "digest_mismatch",
        )
        assert verify_snapshot(
            snap,
            wm,
            history,
            engine_version="0.1.22",
            context_id="other-ctx",
        ) == (False, "context_id_mismatch")

        # Unsupported message types and non-JSON-serializable values fail closed with explicit codes.
        unsupported_history = [object(), *history[1:]]
        assert verify_snapshot(
            snap,
            wm,
            unsupported_history,  # type: ignore[arg-type]
            engine_version="0.1.22",
        ) == (False, "unsupported_message_type")

        nan_history = [{"role": "system", "content": float("nan")}, *history[1:]]
        assert verify_snapshot(snap, wm, nan_history, engine_version="0.1.22") == (
            False,
            "unserializable_message",
        )
        unserializable_history = [{"role": "system", "content": object()}, *history[1:]]
        assert verify_snapshot(snap, wm, unserializable_history, engine_version="0.1.22") == (
            False,
            "unserializable_message",
        )

    def test_can_commit_snapshot_guards_optimistic_concurrency_and_alignment(self) -> None:
        ok_policy = SnapshotCommitPolicy(
            candidate_covered_count=6,
            final_history_length=6,
            current_revision=4,
            revision_at_turn_start=4,
            restored_from_snapshot=True,
            restored_covered_count=4,
            restored_prefix_unchanged=True,
        )
        assert can_commit_snapshot(ok_policy) == (True, "")

        assert can_commit_snapshot(
            SnapshotCommitPolicy(
                candidate_covered_count=6,
                final_history_length=6,
                current_revision=5,
                revision_at_turn_start=4,
            )
        ) == (False, "concurrent_commit")

        assert can_commit_snapshot(
            SnapshotCommitPolicy(
                candidate_covered_count=6,
                final_history_length=6,
                current_revision=4,
                revision_at_turn_start=4,
                restored_from_snapshot=True,
                restored_covered_count=4,
                restored_prefix_unchanged=False,
            )
        ) == (False, "restored_prefix_rewritten")

        assert can_commit_snapshot(
            SnapshotCommitPolicy(
                candidate_covered_count=7,
                final_history_length=6,
                current_revision=4,
                revision_at_turn_start=4,
            )
        ) == (False, "candidate_does_not_cover_history")

    def test_turn_numbering_and_slicing_group_consecutive_user_messages(self) -> None:
        history = _sample_history()
        assert user_turn_starts(history) == [1, 4]
        assert turn_number_for_index(history, 0) is None
        assert turn_number_for_index(history, 1) == 1
        assert turn_number_for_index(history, 2) == 1
        assert turn_number_for_index(history, 3) == 1
        assert turn_number_for_index(history, 4) == 2
        assert turn_number_for_index(history, len(history)) is None
        assert turn_number_for_index(history, 99) is None
        assert summarized_turn_range(history, 0) is None
        assert summarized_turn_range(history, 1) is None
        assert summarized_turn_range(history, 4) == {"from": 1, "to": 1}
        assert summarized_turn_range(history, 6) == {"from": 1, "to": 2}

        turn1 = slice_turn(history, 1)
        assert [m["content"] for m in turn1] == ["Turn 1 part A", "Turn 1 part B", "Answer 1"]
        assert slice_turn(history, 3) == []

    def test_trim_helpers_keep_newest_entries(self) -> None:
        index = {f"k{i}": i for i in range(6)}
        assert trim_offload_index(index, max_entries=3) == {"k3": 3, "k4": 4, "k5": 5}
        assert trim_offload_index(index, max_entries=0) == {}

        # In-place updates with explicit recency metadata retain genuinely newest entries.
        stamped = {
            "h_updated_early_slot": {"turn": 5},
            "h_oldest": {"turn": 1},
            "h_middle": {"turn": 3},
        }
        assert trim_offload_index(stamped, max_entries=2) == {
            "h_middle": {"turn": 3},
            "h_updated_early_slot": {"turn": 5},
        }

        records = [{"seq": i} for i in range(5)]
        assert trim_compactions(records, max_records=2) == [{"seq": 3}, {"seq": 4}]
        assert trim_compactions(records, max_records=0) == []
