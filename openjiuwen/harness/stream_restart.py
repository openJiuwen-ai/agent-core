# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Drop the text of a model answer that restarts, for readers that join a stream's text,
and the one line that tells a user the answer restarts.

``ReActAgent`` writes an ``llm_stream_restart`` frame when a model call is asked again after
its stream showed something; the answer shown so far is then streamed again from the start.
"""

from __future__ import annotations

from typing import Any

LLM_STREAM_RESTART = "llm_stream_restart"
# Chunks a model answer streams, one after another.
_MODEL_ANSWER_CHUNKS = frozenset({"llm_output", "llm_reasoning", "llm_stream_event"})


def restart_notice(payload: Any) -> str:
    """The one line that says a model answer restarts, from an ``llm_stream_restart`` payload."""
    reason = payload.get("reason") if isinstance(payload, dict) else None
    if reason == "connection_lost":
        return "connection lost, retrying"
    return "answer interrupted, retrying"


class AnswerStart:
    """Where the latest model answer starts in the lists of text parts a reader joins.

    The reader calls :meth:`see` for every chunk, before it adds the chunk's text to its parts.
    The answer starts at the first of a run of answer chunks (``llm_output``, ``llm_reasoning``,
    ``llm_stream_event``). A tool call, tool result or final answer commits that text.
    A usage report preserves the start so a restart can still drop the partial answer.
    """

    def __init__(self) -> None:
        self._starts: tuple[int, ...] = ()
        self._in_answer = False

    def see(self, chunk_type: Any, *parts: list) -> None:
        """Note a chunk; on a restart, drop from each list in ``parts`` the latest answer's text."""
        if chunk_type == LLM_STREAM_RESTART:
            for start, texts in zip(self._starts, parts):
                del texts[start:]
            self._starts = ()
            self._in_answer = False
        elif chunk_type in _MODEL_ANSWER_CHUNKS:
            # Tool-call deltas also arrive as llm_output, so a tool-only attempt gets its own start.
            if not self._in_answer:
                self._starts = tuple(len(texts) for texts in parts)
            self._in_answer = True
        else:
            if chunk_type in ("tool_call", "tool_result", "answer"):
                self._starts = ()
            self._in_answer = False
