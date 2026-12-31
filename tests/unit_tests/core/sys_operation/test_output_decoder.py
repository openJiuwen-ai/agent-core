# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Decoding of subprocess output that mixes UTF-8 with a Windows code page."""

import pytest

from openjiuwen.core.sys_operation._output_decoder import create_output_decoder

UTF8_LINE = "# 项目周报：本周进展\n"
GBK_LINE = "正在 Ping 127.0.0.1 具有 32 字节的数据:\r\n"
MIXED = UTF8_LINE.encode("utf-8") + GBK_LINE.encode("gbk") + b"plain\n" + UTF8_LINE.encode("utf-8")
MIXED_TEXT = UTF8_LINE + GBK_LINE + "plain\n" + UTF8_LINE


def _decode(payload: bytes, size: int, fallback: str | None = "cp936") -> str:
    decoder = create_output_decoder("utf-8", fallback)
    chunks = [payload[i:i + size] for i in range(0, len(payload), size)]
    return "".join(decoder.decode(chunk) for chunk in chunks) + decoder.decode(b"", True)


@pytest.mark.parametrize("size", [1, 2, 4, 5, 8, 1024])
def test_carriage_return_resets_the_output_encoding(size: int) -> None:
    payload = "完成".encode("gbk") + b"\r" + "下载中".encode("utf-8") + b"\r\n"
    assert _decode(payload, size) == "完成\r下载中\r\n"


@pytest.mark.parametrize("size", [*range(1, 12), 1024])
def test_each_line_uses_its_own_encoding_at_any_chunk_size(size: int) -> None:
    assert _decode(MIXED, size) == MIXED_TEXT


@pytest.mark.parametrize("size", [1, 2, 3, 5, 1024])
def test_last_line_without_newline_is_decoded(size: int) -> None:
    assert _decode("完成".encode("gbk"), size) == "完成"
    assert _decode("完成 ✅".encode("utf-8"), size) == "完成 ✅"


def test_output_cut_inside_a_utf8_character_stays_utf8() -> None:
    """A size limit or a killed process must not turn the whole line into mojibake."""
    assert _decode("项目周报".encode("utf-8")[:-1], 1024) == "项目周\ufffd"


def test_unfinished_utf8_line_is_shown_immediately() -> None:
    decoder = create_output_decoder("utf-8", "cp936")
    assert decoder.decode("下载中 10%".encode("utf-8")) == "下载中 10%"
    assert decoder.decode(b" 20%") == " 20%"


def test_ambiguous_bytes_wait_for_more_evidence() -> None:
    """The first GBK character of this line is also a valid two-byte UTF-8 character."""
    payload = "ok 目的\n".encode("gbk")
    decoder = create_output_decoder("utf-8", "cp936")
    assert decoder.decode(payload[:5]) == "ok "
    assert decoder.decode(payload[5:]) == "目的\n"


def test_ambiguous_line_is_not_buffered_without_limit() -> None:
    assert create_output_decoder("utf-8", "cp936").decode("é".encode("utf-8") * 5000) == "é" * 5000


def test_without_fallback_invalid_bytes_are_replaced() -> None:
    assert _decode(b"ok \xff end", 1024, fallback=None) == "ok \ufffd end"


def test_explicit_other_encoding_ignores_the_fallback() -> None:
    decoder = create_output_decoder("gbk", "cp1252")
    assert decoder.decode("中文".encode("gbk"), True) == "中文"
