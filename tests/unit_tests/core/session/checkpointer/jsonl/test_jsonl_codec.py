# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import json
import subprocess
import sys

import pytest

from openjiuwen.core.session.checkpointer.jsonl.codec import (
    build_envelope,
    compute_crc,
    decode_line,
    encode_line,
)

# json.loads hits the interpreter recursion limit deep inside the C scanner;
# whether the resulting interpreter-managed unraisable events surface depends
# on the ambient pytest stack depth. The probe therefore runs in a child
# interpreter so the verdict is deterministic: exit 0 proves the decode raised
# nothing and did not crash, stdout "None" proves the corrupt frame is rejected.
_DEEP_NEST_PROBE = (
    "from openjiuwen.core.session.checkpointer.jsonl.codec import decode_line\n"
    "raw = b'{\"payload\":' + b'[' * 100000 + b'\\n'\n"
    "print(\"RESULT\", repr(decode_line(raw)))\n"
)


def _line(**overrides) -> bytes:
    env = build_envelope(1, 1733000000.123, "agent", "card-1", "step", {"k": "v"})
    data = {**env.fields_without_crc(), "crc": env.crc, **overrides}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


class TestRoundTrip:
    def test_encode_is_single_line_with_trailing_newline(self):
        env = build_envelope(0, 1.5, "agent", "e1", "upsert", {"text": "a\nb\r\n\u2028"})
        raw = encode_line(env)
        assert raw.endswith(b"\n")
        assert raw.count(b"\n") == 1

    def test_roundtrip_preserves_all_fields(self):
        payload = {"msg": '你好, "quote" \\ \n \t', "n": [1, 2.5, None, True], "nested": {"a": {"b": []}}}
        env = build_envelope(7, 1733000000.123, "agent_team", "x", "snapshot", payload)
        decoded = decode_line(encode_line(env))
        assert decoded == env
        assert decoded.payload == payload
        assert decoded.v == 1

    def test_crc_matches_canonical_definition(self):
        env = build_envelope(3, 2.0, "ns", "id", "op", {"b": 1, "a": 2})
        assert env.crc == compute_crc(env.fields_without_crc())
        assert 0 <= env.crc <= 0xFFFFFFFF
        reordered = compute_crc(
            {"payload": {"a": 2, "b": 1}, **{k: v for k, v in env.fields_without_crc().items() if k != "payload"}}
        )
        assert reordered == env.crc  # key order independent (sort_keys)

    def test_integer_ts_is_accepted(self):
        env = build_envelope(0, 5, "ns", "id", "op", {})
        assert decode_line(encode_line(env)) == env


class TestBuildValidation:
    @pytest.mark.parametrize("seq", [-1, 1.5, "1", None, True])
    def test_bad_seq(self, seq):
        with pytest.raises(ValueError):
            build_envelope(seq, 1.0, "ns", "id", "op", {})

    @pytest.mark.parametrize("ts", [float("nan"), float("inf"), "1", None, True])
    def test_bad_ts(self, ts):
        with pytest.raises(ValueError):
            build_envelope(0, ts, "ns", "id", "op", {})

    @pytest.mark.parametrize("field", ["ns", "entity_id", "op"])
    @pytest.mark.parametrize("value", ["", None, 1])
    def test_bad_string_fields(self, field, value):
        kwargs = {"ns": "ns", "entity_id": "id", "op": "op"}
        kwargs[field] = value
        with pytest.raises(ValueError):
            build_envelope(0, 1.0, payload={}, **kwargs)

    def test_non_dict_payload(self):
        with pytest.raises(ValueError):
            build_envelope(0, 1.0, "ns", "id", "op", [1, 2])

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_nan_infinity_rejected(self, bad):
        with pytest.raises(ValueError):
            build_envelope(0, 1.0, "ns", "id", "op", {"x": bad})

    def test_non_json_object_rejected(self):
        with pytest.raises(ValueError):
            build_envelope(0, 1.0, "ns", "id", "op", {"x": object()})

    def test_lone_surrogate_rejected(self):
        with pytest.raises(ValueError):
            build_envelope(0, 1.0, "ns", "id", "op", {"x": "\ud800"})


class TestDecodeRejectsCorruptFrames:
    def test_valid_line_decodes(self):
        assert decode_line(_line()) is not None

    def test_missing_trailing_newline(self):
        assert decode_line(_line()[:-1]) is None

    def test_half_line(self):
        raw = _line()
        assert decode_line(raw[: len(raw) // 2]) is None

    def test_empty_and_blank(self):
        assert decode_line(b"") is None
        assert decode_line(b"\n") is None

    def test_invalid_utf8(self):
        raw = bytearray(_line())
        raw[10] = 0xFF
        assert decode_line(bytes(raw)) is None

    def test_invalid_json(self):
        assert decode_line(b"{not json}\n") is None

    def test_json_but_not_object(self):
        assert decode_line(b"[1,2,3]\n") is None

    def test_crc_mismatch(self):
        assert decode_line(_line(crc=1)) is None

    def test_payload_tampered(self):
        raw = _line().replace(b'"k":"v"', b'"k":"w"')
        assert decode_line(raw) is None

    def test_one_byte_flip_in_crc_digit(self):
        raw = bytearray(_line())
        idx = raw.rindex(b'"crc":') + len(b'"crc":')
        raw[idx] = ord("1") if raw[idx] != ord("1") else ord("2")
        assert decode_line(bytes(raw)) is None

    @pytest.mark.parametrize("field", ["v", "seq", "ts", "ns", "entity_id", "op", "payload", "crc"])
    def test_missing_field(self, field):
        data = json.loads(_line())
        del data[field]
        raw = json.dumps(data, separators=(",", ":")).encode() + b"\n"
        assert decode_line(raw) is None

    def test_extra_field(self):
        assert decode_line(_line(extra=1)) is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"v": 2},
            {"v": True},
            {"seq": "1"},
            {"seq": -1},
            {"seq": True},
            {"ts": "x"},
            {"ts": None},
            {"ns": ""},
            {"entity_id": 3},
            {"op": None},
            {"payload": []},
            {"crc": "1"},
            {"crc": -1},
            {"crc": 2**32},
            {"crc": True},
        ],
    )
    def test_bad_field_types(self, overrides):
        assert decode_line(_line(**overrides)) is None

    @pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
    def test_non_finite_constants_rejected(self, constant):
        raw = _line().replace(b'"k":"v"', f'"k":{constant}'.encode())
        assert decode_line(raw) is None

    def test_embedded_deep_nesting_does_not_raise(self):
        result = subprocess.run(
            [sys.executable, "-c", _DEEP_NEST_PROBE],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        # Importing the package emits logging lines on the child's stdout, so
        # the verdict matches the unique marker line instead of full output.
        assert result.returncode == 0, result.stderr
        assert "RESULT None" in result.stdout, result.stdout
