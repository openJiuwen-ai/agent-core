# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persist the current agent's reasoning so the workbench can show it."""

from __future__ import annotations

from contextlib import aclosing, nullcontext
from pathlib import Path
from typing import Any

_LIMIT = 16000


def thought_path(workspace: str | Path) -> Path:
    return Path(workspace) / "stage_thought.txt"


def read_thought(workspace: str | Path) -> str:
    path = thought_path(workspace)
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _chunk_parts(chunk: Any) -> tuple[str, Any]:
    kind = getattr(chunk, "type", None)
    payload = getattr(chunk, "payload", None)
    if isinstance(chunk, dict):
        kind = chunk.get("type", kind)
        payload = chunk.get("payload", payload)
    return str(kind or ""), payload


def _payload_text(payload: Any) -> str:
    if isinstance(payload, dict):
        return str(payload.get("content") or "")
    return str(payload or "")


def reasoning_piece(chunk: Any) -> str:
    kind, payload = _chunk_parts(chunk)
    if kind != "llm_reasoning":
        return ""
    return _payload_text(payload)


def answer_piece(chunk: Any) -> tuple[str, str]:
    """Return ``("answer", text)`` or ``("output", text)`` for the final reply."""
    kind, payload = _chunk_parts(chunk)
    if kind == "answer" and isinstance(payload, dict):
        text = payload.get("output", payload.get("content", ""))
        return "answer", str(text or "")
    if kind == "llm_output":
        return "output", _payload_text(payload)
    return "", ""


async def invoke_with_thought(agent: Any, inputs: dict, workspace: str | Path) -> Any:
    """Run the agent, keep its reasoning in stage_thought.txt, and return the reply."""
    path = thought_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    stream = getattr(agent, "stream", None)
    if not callable(stream):
        return await agent.invoke(inputs)
    parts: list[str] = []
    output_parts: list[str] = []
    answer = ""
    pending = 0
    chunks = stream(inputs)
    async with (aclosing(chunks) if hasattr(chunks, "aclose") else nullcontext()):
        async for chunk in chunks:
            piece = reasoning_piece(chunk)
            if piece:
                parts.append(piece)
                pending += len(piece)
                text = "".join(parts)
                if len(text) > _LIMIT:
                    text = text[-_LIMIT:]
                    parts[:] = [text]
                if pending >= 80:
                    path.write_text("".join(parts), encoding="utf-8")
                    pending = 0
            kind, text = answer_piece(chunk)
            if kind == "answer":
                answer = text
            elif kind == "output" and text:
                output_parts.append(text)
    if parts:
        path.write_text("".join(parts), encoding="utf-8")
    return {"output": answer or "".join(output_parts)}


__all__ = ["invoke_with_thought", "read_thought", "reasoning_piece", "thought_path"]
