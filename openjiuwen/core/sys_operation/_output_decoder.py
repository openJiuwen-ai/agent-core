# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Incremental decoding of subprocess output whose encoding is not known up front."""

import codecs
from typing import Protocol

# Text held back because its encoding is still ambiguous never grows beyond this.
_MAX_AMBIGUOUS_BYTES = 4096


class OutputDecoder(Protocol):
    """The part of ``codecs.IncrementalDecoder`` that output readers rely on."""

    def decode(self, data: bytes, final: bool = False) -> str:
        """Decode the next chunk; ``final`` flushes everything still buffered."""


class Utf8FirstDecoder:
    """Decode each line as UTF-8, or with the fallback encoding if it is not valid UTF-8.

    One Windows command can mix both: Git Bash tools print UTF-8 while native
    programs such as ``ping`` print the system code page. The choice is therefore
    made per line instead of once for the whole output.
    """

    def __init__(self, fallback_encoding: str) -> None:
        self._fallback = codecs.getincrementaldecoder(fallback_encoding)(errors="replace")
        self._pending = b""
        self._line_uses_fallback = False

    def decode(self, data: bytes, final: bool = False) -> str:
        """Decode the next chunk; ``final`` flushes everything still buffered."""
        data = self._pending + data
        self._pending = b""
        # Progress output may overwrite a line with CR alone. Both CR and LF
        # are single-byte delimiters in UTF-8 and Windows ANSI code pages.
        boundary = max(data.rfind(b"\r"), data.rfind(b"\n")) + 1
        return self._decode_lines(data[:boundary]) + self._decode_tail(data[boundary:], final)

    def _decode_lines(self, data: bytes) -> str:
        if not data:
            return ""
        prefix = ""
        if self._line_uses_fallback:
            line = data.splitlines(keepends=True)[0]
            prefix = self._fallback.decode(line, True)
            data = data[len(line):]
            self._line_uses_fallback = False
        try:
            return prefix + data.decode("utf-8")
        except UnicodeDecodeError:
            return prefix + "".join(self._decode_line(line) for line in data.splitlines(keepends=True))

    def _decode_line(self, line: bytes) -> str:
        try:
            return line.decode("utf-8")
        except UnicodeDecodeError:
            return self._fallback.decode(line, True)

    def _decode_tail(self, tail: bytes, final: bool) -> str:
        """Decode an unfinished line without waiting for its end where that is safe."""
        if self._line_uses_fallback:
            return self._fallback.decode(tail, final)
        incomplete = b""
        try:
            text = tail.decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.reason != "unexpected end of data":
                self._line_uses_fallback = True
                return self._fallback.decode(tail, final)
            # Only the last character is cut off, e.g. at a chunk boundary.
            text, incomplete = tail[:exc.start].decode("utf-8"), tail[exc.start:]
        if final:
            return text + incomplete.decode("utf-8", errors="replace")
        # A few code page bytes can look like two-byte UTF-8 characters. Longer
        # sequences are reliable evidence, so prompts and progress show up at once.
        if text.isascii() or max(text) >= "\u0800" or len(tail) > _MAX_AMBIGUOUS_BYTES:
            self._pending = incomplete
            return text
        ascii_length = next(index for index, char in enumerate(text) if not char.isascii())
        self._pending = tail[ascii_length:]
        return text[:ascii_length]


def create_output_decoder(encoding: str, fallback_encoding: str | None = None) -> OutputDecoder:
    """Return a decoder for ``encoding``; a fallback applies only to UTF-8 output."""
    if fallback_encoding is not None and codecs.lookup(encoding).name == "utf-8":
        return Utf8FirstDecoder(fallback_encoding)
    return codecs.getincrementaldecoder(encoding)(errors="replace")
