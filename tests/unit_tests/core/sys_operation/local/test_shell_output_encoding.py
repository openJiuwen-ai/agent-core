# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for encoding-sniffing subprocess output decoding.

Shell children emit either UTF-8 (node, git-bash tools) or the ANSI code page
(cp936/GBK on Chinese Windows cmd builtins) depending on the grandchild
process, so a fixed decode always garbles one of the two. The handler must
sniff: invoke()/_drain_background_stderr() decode complete buffers by trying
UTF-8 first, and the streaming reader locks the encoding after sniffing the
leading bytes while still reassembling multi-byte sequences split across
chunks.
"""

import asyncio
import sys

import pytest

from openjiuwen.core.sys_operation.local.utils import AsyncProcessHandler
from openjiuwen.core.sys_operation.local.utils import StreamEventType
from openjiuwen.core.sys_operation.local.utils import _SniffingIncrementalDecoder
from openjiuwen.core.sys_operation.local.utils import _decode_stream_output


# ── _decode_stream_output (complete-buffer sniffing) ─────────


def test_utf8_bytes_decode_directly():
    assert _decode_stream_output("中文输出".encode("utf-8"), "cp936") == "中文输出"


def test_fallback_encoding_decodes_when_not_utf8():
    # '输出测试' GBK bytes are not valid UTF-8, so the fallback takes over.
    assert _decode_stream_output("输出测试".encode("gbk"), "cp936") == "输出测试"


def test_empty_bytes_return_empty():
    assert _decode_stream_output(b"", "cp936") == ""


def test_invalid_in_both_falls_back_to_replace():
    # 0xff/0xfe are invalid in UTF-8 and in cp936 alike.
    assert _decode_stream_output(b"\xff\xfe", "cp936") == "��"


def test_ascii_is_identity():
    assert _decode_stream_output(b"plain text 123", "cp936") == "plain text 123"


# ── _SniffingIncrementalDecoder (streaming sniffing) ─────────


def test_stream_sniffer_locks_fallback_on_gbk():
    payload = "输出测试".encode("gbk")
    decoder = _SniffingIncrementalDecoder("cp936")
    out = decoder.decode(payload[:3]) + decoder.decode(payload[3:]) + decoder.decode(b"", final=True)
    assert out == "输出测试"


def test_stream_sniffer_locks_utf8_after_limit():
    data = b"a" * 5000
    decoder = _SniffingIncrementalDecoder("cp936")
    out = decoder.decode(data[:4000]) + decoder.decode(data[4000:])
    assert out == "a" * 5000


def test_stream_sniffer_multibyte_truncation_across_chunks():
    payload = "中文".encode("utf-8")
    decoder = _SniffingIncrementalDecoder("cp936")
    # First chunk ends mid-character (E6 starts '文' but lacks its tail).
    out = decoder.decode(payload[:4]) + decoder.decode(payload[4:], final=True)
    assert out == "中文"


def test_stream_sniffer_flushes_partial_at_eof():
    decoder = _SniffingIncrementalDecoder("cp936")
    out = decoder.decode(b"a\xe4\xb8") + decoder.decode(b"", final=True)
    assert out == "a�"


# ── streaming reader end-to-end ──────────────────────────────


class _FakeStream:
    """Deterministic stand-in for asyncio.StreamReader returning fixed chunks."""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def read(self, n):
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class _FakeProcess:
    returncode = 0

    def __init__(self):
        self.pid = 4242


async def _collect_stdout(chunks, encoding="cp936", chunk_size=8):
    handler = AsyncProcessHandler(process=_FakeProcess(), chunk_size=chunk_size,
                                  encoding=encoding, timeout=5)
    task = asyncio.create_task(handler._reader(_FakeStream(chunks), StreamEventType.STDOUT))
    await task
    out = []
    while not handler._queue.empty():
        ev = handler._queue.get_nowait()
        if ev.type == StreamEventType.STDOUT:
            out.append(ev.data)
    return "".join(out)


@pytest.mark.asyncio
async def test_stream_reader_decodes_gbk_chunks():
    payload = "输出测试".encode("gbk")
    assert await _collect_stdout([payload[i:i + 8] for i in range(0, len(payload), 8)]) == "输出测试"


@pytest.mark.asyncio
async def test_stream_reader_decodes_utf8_chunks():
    payload = "中文输出".encode("utf-8")
    assert await _collect_stdout([payload[i:i + 8] for i in range(0, len(payload), 8)]) == "中文输出"


# ── real subprocess end-to-end (invoke / background) ─────────


@pytest.mark.asyncio
async def test_invoke_decodes_utf8_output():
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write('中文输出'.encode('utf-8'))",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    handler = AsyncProcessHandler(process, encoding="cp936", timeout=30)
    data = await handler.invoke()
    assert data.stdout == "中文输出"
    assert data.exit_code == 0


@pytest.mark.asyncio
async def test_invoke_decodes_ansi_output():
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write('输出测试'.encode('gbk'))",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    handler = AsyncProcessHandler(process, encoding="cp936", timeout=30)
    data = await handler.invoke()
    assert data.stdout == "输出测试"
    assert data.exit_code == 0


@pytest.mark.asyncio
async def test_background_stderr_sniffs_ansi_output():
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; sys.stderr.buffer.write('解析器错误'.encode('gbk')); raise SystemExit(7)",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, error = await AsyncProcessHandler(process, encoding="cp936").background(grace=2)
    assert error is not None
    assert "解析器错误" in error
