# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Frame <-> AgentArts Message row codec for the ``agentarts-memory`` checkpointer.

Each JSONL envelope (:class:`JsonlEnvelope`, one event frame of the ``jsonl``
checkpointer) is encoded as one row of the remote Session Messages:

- Row ``id = "hmsg-<offset>"`` where ``offset`` is the envelope's zero-based
  ``seq``; the server-side line number is ``seq = offset + 1``; a batch's
  ``prev_seq = offset``;
- ``encoding = "standard"``: the layout is "ordered projection parts (0..N) +
  trailing 1..N ``data.kind=custom`` segments". The data.content segments,
  concatenated in order, form the **complete native frame** (including
  ``seq`` / ``payload`` / ``state`` / ``state_full`` / ``crc``). Projections
  are generated one-way: they never remove fields from the native frame and
  never take part in recovery; recovery walks the data segments + CRC only;
- Every projection part carries its own explicit ``role``. The cloud side may
  strip that field; reads and receipt verification tolerate this. A row whose
  projections share one role takes that role as the outer ``role``; multi-role
  or empty-projection rows use ``system``;
- What gets projected is decided by the "context projection baseline" kept by
  the engine: appends project in full, the first reset covers the user's
  original words, later resets / replace_ranges project only the messages
  that are provably new;
- Native segments and projections share the part budget dynamically (limit
  10): the native frame is lossless-first; when projections do not fit, they
  degrade by priority  user input > final answer > paired tool call and
  result > the rest  and the degradation is logged.

Exact rules (and the test inventory) live in ``CODEC.md`` in this directory;
any change to the mapping must update that document together with
``tests/unit_tests/extensions/checkpointer_agentarts/``.
"""

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ValidationError
from openjiuwen.core.common.logging import session_logger
from openjiuwen.core.session.checkpointer.jsonl.checkpointer import (
    OP_FINAL,
    OP_INTERRUPT,
    OP_STEP,
)
from openjiuwen.core.session.checkpointer.jsonl.serde import (
    SERDE_KIND_DATACLASS,
    SERDE_MARKER,
)
from openjiuwen.core.session.checkpointer.jsonl.codec import JsonlEnvelope

FORMAT = "openjiuwen/v1"
"""Version identity written to the remote Session ``meta.harness.format`` and each row's ``meta.harness.codec``."""

CHAR_LIMIT = 100_000
"""Per-part length limit for data segments / text parts (UTF-16 units, matching the
platform's JS-style length counting)."""

PART_LIMIT = 10
"""Total parts per row; the engine enforces this and never sends an over-limit request to the platform."""

BATCH_MESSAGE_LIMIT = 100
"""Max message count per ``POST /messages`` call (the engine sends one frame per batch, so this is always 1)."""

BATCH_BYTES_LIMIT = 2 * 1024 * 1024
"""Request-body limit per ``POST /messages`` call (UTF-8 bytes)."""

REMOTE_ID_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
TOOL_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")

_DATA_KIND = "custom"
# Ops that project into dialogue rows: only step / final frames carry new
# messages (see the _BASELINE_OPS comment). Op values come from the core jsonl
# checkpointer's frame-type constants, not from a plugin-private protocol.
_PROJECTION_OPS = (OP_STEP, OP_FINAL)
_PROJECTION_TYPES = ("text", "tool_call", "tool_result")
_VALID_ROLES = ("user", "assistant", "tool", "system")


class AgentArtsFrameError(ValidationError, ValueError):
    """A Message row fails this codec's shape / identity / CRC checks.

    Unified exception system: reuses the framework-generic
    ``StatusCode.SCHEMA_VALIDATE_INVALID`` (ValidationError semantics: the
    data or a constraint is invalid, retrying is pointless). Extension-specific
    status detail lives in the plugin's own exception classes; no new codes
    are added to the common package. The ``ValueError`` inheritance and the
    ``fatal_checkpoint_error`` marker are kept — the jsonl checkpointer's
    re-raise list and existing test assertions depend on both.
    """

    fatal_checkpoint_error = True

    def __init__(self, reason: str, *, cause: BaseException | None = None) -> None:
        super().__init__(
            StatusCode.SCHEMA_VALIDATE_INVALID,
            msg=reason,
            cause=cause,
            reason=reason,
            data="checkpoint frame",  # static non-sensitive filler: no <missing:> in to_dict template rendering
        )
        self.args = (str(self.message),)  # keep str(exc) equal to message


class AgentArtsFrameTooLargeError(AgentArtsFrameError):
    """Encoded frame exceeds the parts or request-body limit.

    There is no large-object API, so fail explicitly instead of truncating.
    """


class AgentArtsConfError(ValidationError, ValueError):
    """conf / engine-parameter validation failure (reuses ``StatusCode.CHECKPOINTER_CONFIG_ERROR``).

    ``ValueError`` compatibility is kept: ``from_conf``'s documented contract
    and existing test assertions depend on it. Configuration errors (including
    a session_id longer than the remote 64-character limit) are deployment
    problems that cannot heal themselves — the same ``fatal_checkpoint_error``
    marker applies; the remote-only durable layer must not degrade silently.
    """

    fatal_checkpoint_error = True

    def __init__(self, reason: str) -> None:
        super().__init__(
            StatusCode.CHECKPOINTER_CONFIG_ERROR,
            msg=reason,
            reason=reason,
            session_id="N/A",  # static non-sensitive filler: conf validation happens before session binding
        )
        self.args = (str(self.message),)


def validate_part_limit(value: object) -> int:
    """Shared part-budget validation: an int in 1..PART_LIMIT, reused by conf and engine."""
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= PART_LIMIT:
        raise AgentArtsConfError(f"part_limit must be an int in [1, {PART_LIMIT}], got {value!r}")
    return value


def utf16_len(value: str) -> int:
    """UTF-16 unit count of ``value``.

    Characters outside the BMP count as 2, matching the remote's JS-style
    length counting.
    """
    return len(value.encode("utf-16-le")) // 2


def _text_fits(value: str) -> bool:
    if "\0" in value or utf16_len(value) > CHAR_LIMIT:
        return False
    try:
        value.encode("utf-8")  # lone surrogates (unsanitized content) are not deliverable
    except UnicodeEncodeError:
        return False
    return True


def message_id(offset: int) -> str:
    return f"hmsg-{offset}"


def remote_session_id(session_id: str) -> str:
    """Use the original ``session_id`` verbatim as the remote Session ID; never derive.

    agent-core session IDs match ``[A-Za-z0-9_-]{1,128}``, a character set
    inside the platform's ``[A-Za-z0-9_.-]{1,64}``; only lengths above 64
    cannot be used as-is — those raise ``ValueError`` explicitly (no silent
    hash derivation). Keeping the ID verbatim lets the agent side filter and
    recall memories of the current session directly by the original
    session_id (a memory's session attribution maps one-to-one to the remote
    Session it was written to).
    """
    if REMOTE_ID_PATTERN.fullmatch(session_id) and session_id not in (".", ".."):
        return session_id
    raise AgentArtsConfError(
        f"session_id {session_id[:16]!r}... cannot be used as a remote session id "
        f"(must match [A-Za-z0-9_.-]{{1,64}}); shorten the session id"
    )


def idempotency_key(remote_id: str, offset: int) -> str:
    """Stable per-batch idempotency key: retrying the same ``(session, offset)`` returns the original receipt."""
    import hashlib

    digest = hashlib.sha256(remote_id.encode("utf-8")).hexdigest()[:16]
    return f"icp-{digest}-{offset:012d}"


# --------------------------------------------------------------------------- projection state


def _delta_fields(item: Any) -> dict | None:
    """Accept both the serde container (``__jws_serde__`` wrapper) and the already-decoded bare-dataclass shape."""
    if not isinstance(item, dict):
        return None
    if item.get(SERDE_MARKER) == SERDE_KIND_DATACLASS:
        fields = item.get("fields")
        return fields if isinstance(fields, dict) else None
    if isinstance(item.get("fields"), dict):
        return item["fields"]
    return None


def _message_list(fields: dict) -> list[dict]:
    messages = fields.get("messages")
    if not isinstance(messages, list):
        return []
    return [m for m in messages if isinstance(m, dict)]


def _common_prefix(current: list[dict], incoming: list[dict]) -> int:
    """Length of the position-wise deep-equal common prefix (the basis for reset dedup)."""
    n = 0
    for a, b in zip(current, incoming):
        if a != b:
            break
        n += 1
    return n


def advance_projection_state(state: dict, payload: dict) -> list[dict]:
    """Apply one frame's context deltas to the projection baseline ``state``; return the new messages.

    ``state`` is ``{context_id: [message, ...]}`` (mutated in place).
    Conservative rules:

    - ``append``: every message counts as new (append semantics is new content);
    - ``reset``: only when the current baseline is a **prefix** of the reset
      list (pure tail-extension shape) project the tail after the prefix — the
      first reset (empty baseline) covers the user's original words; replaying
      the same context after a restart does not double-project; a
      **non-prefix rewrite (history rewritten or moved)** projects nothing;
    - ``replace_range[start:end)``: only when the replaced range touches or
      passes the old baseline tail (``end >= len(current)``, net growth from
      pure appending) project the spliced tail; rewrites inside history and
      **middle insertions** (moved history) never project.

    offload / state / state_full are irrelevant to projection and ignored.
    """
    new_messages: list[dict] = []
    context = payload.get("context")
    if not isinstance(context, list):
        return new_messages
    for item in context:
        fields = _delta_fields(item)
        if fields is None:
            continue
        delta_type = item.get("type") if isinstance(item, dict) else None
        context_id = fields.get("context_id")
        if not isinstance(context_id, str):
            continue
        current = state.get(context_id) or []
        if delta_type == "MessageDelta":
            kind = fields.get("kind")
            messages = _message_list(fields)
            if kind == "append":
                new_messages.extend(messages)
                state[context_id] = current + messages
            elif kind == "reset":
                # project the tail only for the prefix-extension shape; skip non-prefix rewrites
                if _common_prefix(current, messages) >= len(current):
                    new_messages.extend(messages[len(current):])
                state[context_id] = messages
        elif delta_type == "RangeDelta":
            start, end = fields.get("start"), fields.get("end")
            if not isinstance(start, int) or isinstance(start, bool):
                continue
            if not isinstance(end, int) or isinstance(end, bool):
                continue
            messages = _message_list(fields)
            spliced = current[:start] + messages + current[end:]
            if start >= len(current):
                # pure append (replace range starts after the old tail): all messages are new
                new_messages.extend(messages)
            # start < len(current): the replaced range falls inside history
            # (rewrite / move / mixed); old-vs-new in the spliced tail cannot
            # be decided from the delta alone -> conservatively project nothing
            state[context_id] = spliced
    return new_messages


# Ops that advance the baseline (one-to-one with the core jsonl checkpointer's
# frame types): step / final frames carry MessageDelta / RangeDelta context
# increments (projected into dialogue rows); interrupt frames do not project,
# but their context increments still advance the baseline.
_BASELINE_OPS = (OP_STEP, OP_FINAL, OP_INTERRUPT)
_NS_AGENT = "agent"


def _contexts_from_snapshot(snapshot: Any) -> dict:
    """Extract the {context_id: [messages]} baseline from a (json-safe) entity snapshot.

    Messages keep their native encoding shape, comparable with the messages
    in later deltas.
    """
    if not isinstance(snapshot, dict):
        return {}
    context = snapshot.get("context")
    if not isinstance(context, dict):
        return {}
    extracted: dict[str, list] = {}
    for cid, cstate in context.items():
        if not isinstance(cid, str) or not isinstance(cstate, dict):
            continue
        messages = cstate.get("messages")
        if isinstance(messages, list):
            extracted[cid] = list(messages)
    return extracted


def apply_frame_projection(state: dict, envelope: JsonlEnvelope) -> list[dict]:
    """Apply one frame to the **whole-entity** projection baseline per replay
    semantics; return this frame's projectable new messages.

    ``state`` is ``{(ns, entity_id): {context_id: [messages]}}`` (mutated in place):

    - ``step`` / ``final``: apply the context increments and return the new
      messages (for projection);
    - ``interrupt``: apply the increments to advance the baseline, but return
      no projection (interrupt frames are native-data only);
    - ``snapshot``: replace the whole entity table — drop every agent baseline
      and rebuild from the snapshot;
    - ``upsert``: whole-snapshot replacement for one entity; refresh its
      baseline to the snapshot's context;
    - ``clear``: delete that entity's baseline (tombstone).
    """
    key = (envelope.ns, envelope.entity_id)
    payload = envelope.payload if isinstance(envelope.payload, dict) else {}
    op = envelope.op
    if op == "snapshot":
        for existing in [k for k in state if k[0] == _NS_AGENT]:
            state.pop(existing, None)
        entities = payload.get("entities")
        if isinstance(entities, list):
            for item in entities:
                if not isinstance(item, dict) or item.get("ns") != _NS_AGENT:
                    continue
                entity_id = item.get("entity_id")
                if isinstance(entity_id, str):
                    state[(_NS_AGENT, entity_id)] = _contexts_from_snapshot(item.get("snapshot"))
        return []
    if op == "clear":
        state.pop(key, None)
        return []
    if op == "upsert":
        state[key] = _contexts_from_snapshot(payload.get("snapshot"))
        return []
    if op in _BASELINE_OPS:
        entity_state = state.setdefault(key, {})
        new_messages = advance_projection_state(entity_state, payload)
        return new_messages if op in _PROJECTION_OPS else []
    return []


def plan_projection(envelope: JsonlEnvelope, state: dict | None) -> tuple[list[dict], dict]:
    """Plan one frame's projection from the whole-entity baseline: returns ``(new messages, advanced baseline copy)``.

    The passed-in ``state`` is not modified. Baseline semantics lives in
    :func:`apply_frame_projection`; the recovery path (read_and_recover)
    replays through the same function so writes and recovery stay identical.
    """
    advanced = copy.deepcopy(state) if state else {}
    return apply_frame_projection(advanced, envelope), advanced


# --------------------------------------------------------------------------- candidates


@dataclass
class _Candidate:
    priority: int  # 0 user input / 1 final answer / 2 paired tools / 3 unpaired / 4 intermediate notes
    order: int
    position: int  # global occurrence index of the group's first part: group-level ordering for the byte / part budgets
    parts: list[tuple[int, dict]]  # (position, part): output keeps each part's original position


def _visible_text(message: dict) -> str | None:
    """Visible dialogue text (str, or list[str] joined); empty / non-text returns ``None``."""
    content = message.get("content")
    if isinstance(content, str):
        return content if content.strip() else None
    if isinstance(content, list) and content and all(isinstance(c, str) for c in content):
        joined = "\n".join(c for c in content if c and c.strip())
        return joined or None
    return None


def _projection_candidates(new_messages: list[dict]) -> list[_Candidate]:
    """Turn new messages into prioritized projection candidates.

    Excluded: internal roles such as ``system``, empty text, thinking /
    state / query duplicate text, offload tables (this function only consumes
    context messages, which never contain the latter). Messages with invalid
    tool ids or over-limit text are skipped (degradation logging is handled
    centrally at the budget stage).
    """
    candidates: list[_Candidate] = []
    tool_calls: dict[str, tuple[int, int, dict]] = {}   # id -> (order, position, part)
    tool_results: dict[str, tuple[int, int, dict]] = {}
    position = 0
    for order, message in enumerate(new_messages):
        role = message.get("role")
        if role == "user":
            text = _visible_text(message)
            if text and _text_fits(text):
                candidates.append(
                    _Candidate(0, order, position, [(position, {"type": "text", "role": "user", "text": text})])
                )
                position += 1
        elif role == "assistant":
            text = _visible_text(message)
            calls = message.get("tool_calls")
            # natural order inside a message: text before tool_calls (matches AssistantMessage field order)
            if text and _text_fits(text):
                has_calls = isinstance(calls, list) and bool(calls)
                priority = 4 if has_calls else 1  # a note accompanying calls is intermediate content
                candidates.append(
                    _Candidate(
                        priority, order, position,
                        [(position, {"type": "text", "role": "assistant", "text": text})],
                    )
                )
                position += 1
            if isinstance(calls, list) and calls:
                for call in calls:
                    part = _tool_call_part(call)
                    if part is None:
                        continue  # skip invalid items, keep valid ones from the same group
                    part["role"] = "assistant"
                    tool_calls.setdefault(part["tool_call"]["id"], (order, position, part))
                    position += 1
        elif role == "tool":
            content = message.get("content")
            call_id = message.get("tool_call_id")
            if not isinstance(content, str) or not content or not _text_fits(content):
                continue
            if not isinstance(call_id, str) or TOOL_ID_PATTERN.fullmatch(call_id) is None:
                continue
            part = {"type": "tool_result", "role": "tool", "tool_result": {"tool_call_id": call_id, "content": content}}
            tool_results.setdefault(call_id, (order, position, part))
            position += 1
    # pair into groups (group-level keep/drop); output positions come from each part's own position
    for call_id, (call_order, call_position, call_part) in tool_calls.items():
        paired = tool_results.pop(call_id, None)
        if paired is not None:
            result_order, result_position, result_part = paired
            candidates.append(
                _Candidate(
                    2, min(call_order, result_order), min(call_position, result_position),
                    [(call_position, call_part), (result_position, result_part)],
                )
            )
        else:
            candidates.append(_Candidate(3, call_order, call_position, [(call_position, call_part)]))
    for result_order, result_position, result_part in tool_results.values():
        candidates.append(_Candidate(3, result_order, result_position, [(result_position, result_part)]))
    return candidates


def _select_candidates(
    candidates: list[_Candidate], budget: int, *, degrade: list[str], seq: int, return_chosen: bool = False
):
    """Fill the budget by priority; return the projection in original order (or the
    chosen candidate groups with ``return_chosen``)."""
    if budget <= 0:
        for candidate in candidates:
            degrade.append(f"seq={seq} priority={candidate.priority} order={candidate.order} (no budget)")
        return [] if not return_chosen else []
    chosen: list[_Candidate] = []
    remaining = budget
    for candidate in sorted(candidates, key=lambda c: (c.priority, c.order)):
        if len(candidate.parts) <= remaining:
            chosen.append(candidate)
            remaining -= len(candidate.parts)
        else:
            degrade.append(
                f"seq={seq} priority={candidate.priority} order={candidate.order} "
                f"needs {len(candidate.parts)} parts, {remaining} left"
            )
    if return_chosen:
        return chosen
    flattened = [(pos, part) for candidate in chosen for pos, part in candidate.parts]
    flattened.sort(key=lambda item: item[0])  # output ordered by each part's original
    # position (restores cross-group interleaving)
    return [part for _, part in flattened]


# --------------------------------------------------------------------------- encode


def _split_data(serialized: str, limit: int) -> list[str]:
    """Split ``serialized`` into segments of at most ``limit`` UTF-16 units each.

    Never cuts inside a surrogate pair; there is no truncation point other
    than ``limit`` — going over is the caller's error to raise.
    """
    parts: list[str] = []
    start = 0
    total = len(serialized)
    while start < total:
        end = min(start + limit, total)
        segment = serialized[start:end]
        extra = utf16_len(segment) - limit
        while extra > 0:  # characters outside the BMP take 2 units: shrink as needed
            end -= (extra + 1) // 2
            if end <= start:
                raise AgentArtsFrameTooLargeError("data shard cannot fit the UTF-16 limit")
            segment = serialized[start:end]
            extra = utf16_len(segment) - limit
        if end < total and segment and _is_high_surrogate(segment[-1]):
            end -= 1
            if end <= start:
                raise AgentArtsFrameTooLargeError("data shard splits a surrogate pair")
        parts.append(serialized[start:end])
        start = end
    return parts


def _is_high_surrogate(char: str) -> bool:
    return "\ud800" <= char <= "\udbff"


def _data_parts(value: Any, limit: int) -> list[dict]:
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    try:
        serialized.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AgentArtsFrameError(f"frame payload contains lone surrogates: {exc}") from exc
    return [
        {"type": "data", "data": {"kind": _DATA_KIND, "content": shard}}
        for shard in _split_data(serialized, limit)
    ]


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _tool_call_part(call: Any) -> dict | None:
    """tool_call dict -> native ``tool_call`` part (validates only required fields, ignores extra keys).

    Projection is one-way: extra fields like ``response_item_id`` never enter
    the projection (the native frame already keeps them losslessly in the
    data segments); an item with missing fields or an invalid id returns
    ``None`` and is skipped item-wise by the caller — never whole-group.
    """
    if not isinstance(call, dict) or call.get("type") != "function":
        return None
    function = call.get("function")
    if not isinstance(function, dict):
        return None
    call_id, name, arguments = call.get("id"), function.get("name"), function.get("arguments")
    if not isinstance(call_id, str) or not isinstance(name, str):
        return None
    if TOOL_ID_PATTERN.fullmatch(call_id) is None or TOOL_ID_PATTERN.fullmatch(name) is None:
        return None
    if not isinstance(arguments, str) or not _text_fits(arguments):
        return None
    return {"type": "tool_call", "tool_call": {"id": call_id, "name": name, "arguments": arguments}}


def _validate_remote_payload(value: object) -> None:
    """CRC protects against corruption, not a writer supplying executable pickle."""
    if isinstance(value, dict):
        if value.get(SERDE_MARKER) == "pickle_b64":
            raise AgentArtsFrameError("pickle_b64 is not supported in remote checkpoints")
        for child in value.values():
            _validate_remote_payload(child)
    elif isinstance(value, list):
        for child in value:
            _validate_remote_payload(child)


def _dialogue_qualified_standard(projection_parts: list[dict], outer_role: str) -> bool:
    """Dialogue visibility of a standard row: some non-empty user/assistant text projection exists.

    When part.role is missing (stripped server-side) this falls back to the
    outer role — used only by the decode-side tolerant check.
    """
    for part in projection_parts:
        if part.get("type") != "text":
            continue
        text = part.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        role = part.get("role")
        if role is None:
            role = outer_role
        if role in ("user", "assistant"):
            return True
    return False


def _row_json_bytes(row: dict) -> int:
    try:
        return len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise AgentArtsFrameError(f"row contains lone surrogates: {exc}") from exc


_BODY_OVERHEAD_BYTES = 512
"""Conservative headroom for the request body's outer fields (prev_seq / idempotency_key / timestamp / wrapping)."""


def encode_frame(
    envelope: JsonlEnvelope,
    *,
    extract_enabled: bool = False,
    part_limit: int = PART_LIMIT,
    new_messages: list[dict] | None = None,
    byte_budget: int | None = None,
) -> dict:
    """Encode one CRC-complete envelope into a ``MessageInput`` row (standard layout).

    - The data segments are the **complete native frame** (including ``seq``);
      recovery depends on them + CRC alone; projections are generated
      one-way and do not affect recovery.
    - ``new_messages`` are the new messages :func:`plan_projection` derived
      from the context baseline; omitted means no projection (native data
      only).
    - Native lossless first: if the data segments do not fit
      ``part_limit`` raise :class:`AgentArtsFrameTooLargeError`; projections
      are filtered by priority inside the remaining part budget
      (user input > final answer > paired tools > unpaired > intermediate notes).
    - ``byte_budget`` (default: the whole-batch limit): when row bytes +
      outer headroom exceed it, first **shed projections in reverse
      priority** (group-level; paired tools are never split) and recompute
      roles / visibility / skip_extract; only when the budget still does not
      fit with zero projections (the native frame itself is over) does it
      fail explicitly.
    """
    _validate_remote_payload(envelope.payload)
    data_parts = _data_parts({**envelope.fields_without_crc(), "crc": envelope.crc}, CHAR_LIMIT)
    if len(data_parts) > part_limit:
        raise AgentArtsFrameTooLargeError(
            f"frame seq={envelope.seq} needs {len(data_parts)} data parts, limit is {part_limit}"
        )
    degrade: list[str] = []
    chosen = _select_candidates(
        _projection_candidates(new_messages or []),
        part_limit - len(data_parts),
        degrade=degrade,
        seq=envelope.seq,
        return_chosen=True,
    )

    def _build(chosen: list[_Candidate]) -> dict:
        flattened = [(pos, part) for candidate in chosen for pos, part in candidate.parts]
        flattened.sort(key=lambda item: item[0])
        projection_parts = [part for _, part in flattened]
        roles = {part.get("role") for part in projection_parts if isinstance(part.get("role"), str)}
        outer_role = next(iter(roles)) if len(roles) == 1 else "system"
        meta = {
            "harness": {
                "codec": FORMAT,
                "type": envelope.op,
                "encoding": "standard",
                "visibility": "dialogue" if _dialogue_qualified_standard(projection_parts, outer_role) else "runtime",
            }
        }
        parts = projection_parts + data_parts
        if len(parts) > part_limit:  # assert before send: never emit an over-limit request to the cloud
            raise AgentArtsFrameTooLargeError(
                f"frame seq={envelope.seq} encoded {len(parts)} parts, limit is {part_limit}"
            )
        return {
            "id": message_id(envelope.seq),
            "role": outer_role,
            "parts": parts,
            "meta": json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
            "skip_extract": not (extract_enabled and bool(projection_parts)),
        }

    row = _build(chosen)
    if byte_budget is not None:
        budget = byte_budget - _BODY_OVERHEAD_BYTES
        while chosen and _row_json_bytes(row) > budget:
            # shed the lowest-priority (highest number) candidate group first;
            # within one priority, the one appearing last
            victim = max(chosen, key=lambda c: (c.priority, -c.position))
            chosen.remove(victim)
            degrade.append(
                f"seq={envelope.seq} byte-budget priority={victim.priority} order={victim.order}"
            )
            row = _build(chosen)
        if not chosen and _row_json_bytes(row) > budget:
            raise AgentArtsFrameTooLargeError(
                f"frame seq={envelope.seq} native row is {_row_json_bytes(row)} bytes, "
                f"budget is {budget}; no projection left to shed"
            )
    if degrade:
        session_logger.warning(
            "[agentarts-codec] projection degraded for frame seq=%s: %s",
            envelope.seq,
            "; ".join(degrade),
        )
    return row


def encoded_frame_bytes(body_fields: dict) -> int:
    """Estimate the UTF-8 byte size of one ``POST /messages`` request body (including outer fields)."""
    try:
        return len(json.dumps(body_fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise AgentArtsFrameError(f"request body contains lone surrogates: {exc}") from exc


# --------------------------------------------------------------------------- receipt


def _projection_digest(part: dict) -> str:
    """Short digest of a projection's content (for error messages; never carries dialogue text)."""
    import hashlib

    if part.get("type") == "text":
        source = str(part.get("text") or "")
    elif part.get("type") == "tool_call":
        call = part.get("tool_call") or {}
        source = f"{call.get('id')}|{call.get('name')}|{call.get('arguments')}"
    else:
        result = part.get("tool_result") or {}
        source = f"{result.get('tool_call_id')}|{result.get('content')}"
    return hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()[:8]


def _projection_signature(part: dict) -> tuple:
    """Content signature of a projection part (type + content fields, no role; for order-sensitive comparison)."""
    part_type = part.get("type")
    if part_type == "text":
        return ("text", part.get("text"))
    if part_type == "tool_call":
        call = part.get("tool_call") or {}
        return ("tool_call", call.get("id"), call.get("name"), call.get("arguments"))
    if part_type == "tool_result":
        result = part.get("tool_result") or {}
        return ("tool_result", result.get("tool_call_id"), result.get("content"))
    return (part_type,)


def verify_receipt_projections(requested: dict, receipt: dict) -> None:
    """Receipt projection verification: check one by one, by order and by count.

    - The projection part count must match exactly (extras / misses both reject);
    - Content signatures are compared position-wise (type + text / tool ids);
    - ``part.role``: when the server keeps it, each position must match the
      request; when stripped (``None``), it is skipped;
    - The outer ``role`` must match; ``skip_extract`` must match;
    - Error messages carry only positions / types / roles / content digests,
      never the dialogue text.
    """
    if receipt.get("skip_extract") != requested.get("skip_extract"):
        raise AgentArtsFrameError(
            f"receipt skip_extract {receipt.get('skip_extract')!r} != requested {requested.get('skip_extract')!r}"
        )
    if receipt.get("role") != requested.get("role"):
        raise AgentArtsFrameError(
            f"receipt role {receipt.get('role')!r} != requested {requested.get('role')!r}"
        )
    requested_parts = [p for p in requested.get("parts") or [] if isinstance(p, dict) and p.get("type") != "data"]
    receipt_parts = [p for p in receipt.get("parts") or [] if isinstance(p, dict) and p.get("type") != "data"]
    if len(requested_parts) != len(receipt_parts):
        raise AgentArtsFrameError(
            f"receipt projection count {len(receipt_parts)} != requested {len(requested_parts)}"
        )
    for index, (req, rec) in enumerate(zip(requested_parts, receipt_parts)):
        req_sig, rec_sig = _projection_signature(req), _projection_signature(rec)
        if req_sig != rec_sig:
            raise AgentArtsFrameError(
                f"receipt projection[{index}] content mismatch: type={req.get('type')!r} "
                f"digest={_projection_digest(req)}/{_projection_digest(rec)}"
            )
        rec_role = rec.get("role")
        if rec_role is not None and rec_role != req.get("role"):
            raise AgentArtsFrameError(
                f"receipt projection[{index}] role {rec_role!r} != requested {req.get('role')!r}"
            )


# --------------------------------------------------------------------------- decode


def _parse_harness(row: dict) -> dict:
    meta = row.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError as exc:
            raise AgentArtsFrameError("row meta is not valid JSON") from exc
    if not isinstance(meta, dict):
        raise AgentArtsFrameError("row meta is not an object")
    harness = meta.get("harness")
    if not isinstance(harness, dict):
        raise AgentArtsFrameError("row meta.harness is missing")
    return harness


def _join_data_parts(parts: list[dict]) -> Any:
    shards = []
    for part in parts:
        data = part.get("data")
        if part.get("type") != "data" or not isinstance(data, dict) or data.get("kind") != _DATA_KIND:
            raise AgentArtsFrameError("invalid data part shape")
        content = data.get("content")
        if not isinstance(content, str):
            raise AgentArtsFrameError("invalid data part content")
        shards.append(content)
    try:
        return json.loads("".join(shards))
    except ValueError as exc:
        raise AgentArtsFrameError("joined data parts are not valid JSON") from exc


def _envelope_from_fields(fields: dict) -> JsonlEnvelope:
    import json as _json

    from openjiuwen.core.session.checkpointer.jsonl.codec import decode_line

    line = _json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    envelope = decode_line(line)
    if envelope is None:
        raise AgentArtsFrameError("frame fields failed the CRC / shape check of decode_line")
    return envelope


def decode_frame(row: dict) -> JsonlEnvelope:
    """Validate and decode one remote Message row (standard layout); mismatches raise :class:`AgentArtsFrameError`.

    Validation chain: row identity (codec / seq / id) -> parts shape (only
    projection parts allowed before the data segments) -> data segment shape
    and JSON parseability -> frame fields complete with a valid CRC32 (via
    :func:`decode_line`) -> embedded seq matches the row number ->
    skip_extract / roles / visibility recomputed (tolerant when part.role is
    stripped) -> ``meta.harness.type`` matches the frame ``op``.
    """
    harness = _parse_harness(row)
    if harness.get("codec") != FORMAT:
        raise AgentArtsFrameError(f"row codec {harness.get('codec')!r} is not {FORMAT!r}")
    seq = row.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise AgentArtsFrameError("row seq must be a positive int")
    offset = seq - 1
    if row.get("id") != message_id(offset):
        raise AgentArtsFrameError(f"row id {row.get('id')!r} does not match offset {offset}")
    parts = row.get("parts")
    if not isinstance(parts, list) or not parts or not all(isinstance(part, dict) for part in parts):
        raise AgentArtsFrameError("row parts must be a non-empty list")
    data_position = next(
        (i for i, part in enumerate(parts) if isinstance(part, dict) and part.get("type") == "data"), -1
    )
    encoding = harness.get("encoding")
    if encoding != "standard":
        raise AgentArtsFrameError(f"unknown encoding {encoding!r}")
    if data_position < 0:
        raise AgentArtsFrameError("standard row must carry data parts")
    for part in parts[:data_position]:
        if part.get("type") not in _PROJECTION_TYPES:
            raise AgentArtsFrameError(f"standard row holds non-projection part {part.get('type')!r} before data")
        role = part.get("role")
        if role is not None and role not in _VALID_ROLES:
            raise AgentArtsFrameError(f"projection part role {role!r} is invalid")

    data = _join_data_parts(parts[data_position:])
    if not isinstance(data, dict) or "payload" not in data or "seq" not in data:
        raise AgentArtsFrameError("standard data part must carry the full native frame (incl. seq)")
    if data.get("seq") != offset:
        raise AgentArtsFrameError(f"standard frame seq {data.get('seq')!r} does not match row offset {offset}")
    envelope = _envelope_from_fields(data)

    _validate_remote_payload(envelope.payload)
    skip_extract = row.get("skip_extract")
    if not isinstance(skip_extract, bool):
        raise AgentArtsFrameError("skip_extract must be a boolean")
    projections = parts[:data_position]
    outer_role = row.get("role")
    if outer_role not in _VALID_ROLES:
        raise AgentArtsFrameError(f"standard row role {outer_role!r} is invalid")
    if skip_extract is False and not projections:
        raise AgentArtsFrameError("skip_extract=false requires at least one projection part")
    # Roles and visibility can be strictly recomputed only when the server
    # kept part.role (tolerant when stripped)
    roles = [p.get("role") for p in projections]
    if projections and all(isinstance(r, str) for r in roles):
        expected_role = roles[0] if len(set(roles)) == 1 else "system"
        if outer_role != expected_role:
            raise AgentArtsFrameError("standard row role does not match its projection roles")
        expected_vis = "dialogue" if _dialogue_qualified_standard(projections, outer_role) else "runtime"
        if harness.get("visibility") != expected_vis:
            raise AgentArtsFrameError(
                f"row visibility {harness.get('visibility')!r} does not match the dialogue qualification of the row"
            )
    if harness.get("type") != envelope.op:
        raise AgentArtsFrameError(
            f"meta.harness.type {harness.get('type')!r} does not match frame op {envelope.op!r}"
        )
    return envelope
