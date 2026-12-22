# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Structured progress events emitted by the engine during a run.

This is the engine's only observability seam beyond the plain-text ``log_sink``.
The ``phase()`` / ``log()`` primitives and the ``agent()`` start/end hooks emit
:class:`WorkflowProgressEvent` to ``Runtime.progress_sink``; an embedder
(``workflow/observer.py``) consumes them to (a) drive the leader's spectator
broadcast and (b) accumulate the 4-layer ``WorkflowRun`` structure.

The event is deliberately **business-agnostic and timestamp-free**: the engine
forbids wall-clock reads (they break deterministic resume — see ``loader``'s
determinism lint), so the embedder stamps time when it consumes an event, not
the engine when it emits one.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True, slots=True)
class PhasePlan:
    """One phase entry from the script's META ``phases`` list.

    The engine normalizes raw META phases (plain strings or dicts with
    ``title`` / ``description``) into this uniform structure before emitting
    ``WORKFLOW_STARTED``. Downstream consumers no longer need ``isinstance``
    checks.
    """

    title: str
    description: str | None = None


class ProgressKind:
    """The ``kind`` discriminator on :class:`WorkflowProgressEvent`."""

    WORKFLOW_STARTED = "workflow_started"
    PHASE = "phase"
    AGENT_STARTED = "agent_started"
    AGENT_COMPLETED = "agent_completed"
    AGENT_FAILED = "agent_failed"
    #: Live mid-run activity from a single-shot worker (tool calls etc.). Carries
    #: the node's ``agent_id`` / ``phase`` / ``label`` and a short narration in
    #: ``message`` so a spectator UI can show what a worker is doing right now.
    AGENT_ACTIVITY = "agent_activity"
    HUMAN_PROMPT = "human_prompt"
    HUMAN_REPLIED = "human_replied"
    VERIFY_STARTED = "verify_started"
    VERIFY_COMPLETED = "verify_completed"
    #: Back-compat alias for ``VERIFY_COMPLETED`` — old runs in flight after an
    #: upgrade still replay ``verify_settled``; consumers route both to one handler.
    VERIFY_SETTLED = "verify_settled"
    LOG = "log"
    WORKFLOW_COMPLETED = "workflow_completed"
    WORKFLOW_FAILED = "workflow_failed"
    WORKFLOW_PAUSED = "workflow_paused"
    WORKFLOW_STOPPED = "workflow_stopped"


@dataclass(frozen=True, slots=True)
class WorkflowProgressEvent:
    """One structured progress signal from a running workflow.

    Fields are populated per ``kind``:

    * ``name``                — the workflow script's META ``name`` (``WORKFLOW_STARTED``
      / ``WORKFLOW_COMPLETED``); ``None`` on all other kinds.
    * ``description``         — the workflow script's META ``description``
      (``WORKFLOW_STARTED`` / ``WORKFLOW_COMPLETED``); ``None`` on all other kinds.
    * ``phase``               — set by ``PHASE`` (the new phase title) and echoed
      on ``AGENT_STARTED`` / ``AGENT_COMPLETED`` / ``AGENT_FAILED`` /
      ``AGENT_ACTIVITY`` so a consumer can group agents under their phase
      without tracking state.
    * ``label``               — the ``agent()`` call's label (``AGENT_*``).
    * ``prompt``              — the agent's rendered prompt (``AGENT_STARTED``).
    * ``model``               — the ``agent(model=...)`` name hint
      (``AGENT_STARTED``); ``AGENT_COMPLETED`` / ``AGENT_FAILED`` carry the
      model the provider reported actually running the call (an external CLI),
      so the endpoint that served (or failed) a call is visible. ``None`` on
      native calls and cache-hit replays (never journaled).
    * ``outcome``             — a short preview of the agent's result
      (``AGENT_COMPLETED``); absent on ``AGENT_FAILED`` (use ``message`` instead).
    * ``message``             — free narration text (``LOG``); a short "what the
      worker is doing" line such as ``tool: write_file`` (``AGENT_ACTIVITY``); a
      human-readable term on ``WORKFLOW_STARTED`` / ``WORKFLOW_COMPLETED`` (e.g.
      "Workflow started", "Workflow completed"), and the error description on
      ``WORKFLOW_FAILED`` / ``AGENT_FAILED``.
    * ``activity_type`` / ``tool_call_id`` / ``tool_name`` / ``content`` — the
      structured payload of ``AGENT_ACTIVITY`` tool activity. ``activity_type``
      is ``"tool_call"`` (before a tool runs) or ``"tool_result"`` (after); the
      two events of one tool execution pair on ``tool_call_id`` and share
      ``tool_name``. ``content`` is the full payload up to a guard bound
      (``ACTIVITY_CONTENT_LIMIT``, 64 KiB; an ``…(truncated)`` suffix marks
      the cut) — the tool's compacted arguments on ``"tool_call"``, the
      result / exception text on ``"tool_result"``.
      ``message`` stays for legacy consumers.
    * ``phases``              — the static phase plan from the script's ``META``
      dict (``WORKFLOW_STARTED``); ``None`` on all other kinds.
    * ``correlation_id``      — a pending human turn's id (``HUMAN_PROMPT`` /
      ``HUMAN_REPLIED``), so a UI can route the person's reply back. The id is
      **deterministic** (``{phase}:{label}:{turn}``, assigned by the engine), so it
      stays valid across a resume. The event itself fires from the backend wait
      path (only when actually waiting on a person), so it is absent on cache-hit
      replays; ``HUMAN_PROMPT`` also carries ``label`` (the avatar member) and
      ``prompt`` (the question). ``AGENT_STARTED`` also carries it — precomputed
      for ``agent_session`` / ``human_session`` / ``human`` turns (every session
      send, agent or human; NOT plain ``agent()``, which keys only on
      ``agent_id``) — so a consumer can locate the node by ``correlation_id``
      when ``HUMAN_PROMPT`` / ``HUMAN_REPLIED`` arrive (they carry no ``phase``).
    * ``node_type``           — set only on ``AGENT_STARTED`` to the exact
      primitive type: ``agent``, ``agent_session``, ``human``, or
      ``human_session``. This is the sole source of node kind: a consumer
      derives ``kind="human"`` iff ``node_type in {"human","human_session"}``,
      else ``kind="agent"`` (``None`` defaults to ``"agent"``); no separate
      ``is_human`` flag is emitted.
    * ``agent_id``            — a deterministic, resume-stable per-node id
      (``AGENT_STARTED`` / ``AGENT_COMPLETED`` / ``AGENT_FAILED`` /
      ``AGENT_ACTIVITY``), reused from the journal cache key. A consumer matches
      terminal / activity events to its node by this id — the only sound way to
      disambiguate same-label nodes in for-loops, multi-turn sessions, and
      ``parallel``.
    * ``answer``              — the person's raw reply text (``HUMAN_REPLIED``).
      Absent on all other kinds.
    * ``parent_session_id`` — the parent session's avatar member name carried
      by a fork child's ``AGENT_STARTED`` turns (``node_type="agent_session_fork"``),
      so a UI can draw the parent→child fork edge. Unique per session (unlike
      the label, which a fork inherits by default), so chained and same-label
      forks resolve to the exact parent. ``None`` on non-fork nodes.
    * ``member_name`` — the session's avatar member name on session-node
      ``AGENT_STARTED`` turns (``agent_session`` / ``agent_session_fork`` /
      ``human_session``); constant across a session's turns. The join key a
      UI uses to map ``parent_session_id`` back to the parent session card.
      ``None`` on one-shot ``agent()`` / ``human()`` turns.
    * ``verify_reviewers`` / ``verify_threshold`` — the reviewer count and the
      score threshold (``VERIFY_STARTED`` / ``VERIFY_COMPLETED``).
    * ``verify_reviewer_labels`` — the reviewers' unique label roster
      (``VERIFY_STARTED``): one label per reviewer, in fan-out order. Labels are
      normalized inside ``verify()`` to carry the round's base label as a
      prefix, so they are globally unique across rounds and match both the
      reviewer agent nodes' labels and the settled votes' ``name``.
    * ``verify_reviewer_roles`` — the reviewers' business role roster
      (``VERIFY_STARTED``), same fan-out order as ``verify_reviewer_labels``:
      ``verifier`` / ``inspector`` / ``challenger``. Display-only — judgement
      reads the vote ``kind``, never a role.
    * ``verify_verdict`` / ``verify_votes`` — the round verdict (``"pass"`` /
      ``"fail"`` / ``None`` = undecided) and per-reviewer vote dicts
      ``{name, agent_id, kind, role, decision, score, feedback, voted}``
      (``VERIFY_COMPLETED``); ``agent_id`` is the reviewer ``agent()`` call's
      deterministic node id — a second, name-independent join key. The complete
      round output (``VerifyResult`` JSON) rides the generic ``outcome`` field.
    * ``verify_id`` — the verify() call's own node id (``VERIFY_STARTED`` /
      ``VERIFY_COMPLETED``), the verify analog of an agent node's ``agent_id``:
      the structural call position. Concurrent same-label rounds stay
      distinct by it; a consumer pairs started/completed by id, never by label.
    * ``cache_tokens`` — prompt-cache-hit tokens of the call
      (``AGENT_COMPLETED``), from ``AgentResult.cache_tokens``; ``None`` when
      the provider reported none. A subset of ``tokens``, never billed twice.
    * ``token_input`` / ``token_output`` — the prompt / completion split of
      ``tokens`` for display (``AGENT_COMPLETED``); ``None`` when the provider
      reported no split.
    * ``agent_type``          — external provider name (claude / codex) on AGENT_STARTED; None for native workers.
    * ``agent_template``      — the AgentGroup member picked via ``options.agent_template``
      on AGENT_STARTED; None for the generic native worker.
    * ``display_name``        — that expert's display name as the backend describes it
      (AGENT_STARTED); None when no expert or the backend cannot name it.
    """

    kind: str
    name: str | None = None
    description: str | None = None
    phase: str | None = None
    label: str | None = None
    prompt: str | None = None
    model: str | None = None
    outcome: str | None = None
    message: str | None = None
    phases: list[PhasePlan] | None = None
    correlation_id: str | None = None
    node_type: str | None = None
    agent_id: str | None = None
    answer: str | None = None
    tokens: int | None = None
    budget: dict | None = None
    workflow_budget: dict | None = None
    budget_exhausted_scope: str | None = None
    phase_type: str | None = None
    nested_phase: str | None = None
    parent_phase: str | None = None
    script_path: str | None = None
    parent_session_id: str | None = None
    member_name: str | None = None
    verify_reviewers: int | None = None
    verify_verdict: str | None = None
    verify_threshold: float | None = None
    verify_votes: list[dict] | None = None
    verify_reviewer_labels: list[str] | None = None
    verify_reviewer_roles: list[str | None] | None = None
    verify_id: str | None = None
    cache_tokens: int | None = None
    token_input: int | None = None
    token_output: int | None = None
    agent_type: str | None = None
    agent_template: str | None = None
    display_name: str | None = None
    expert_name: str | None = None
    expert_group: str | None = None
    expert_origin: str | None = None
    expert_source: str | None = None
    activity_type: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    content: str | None = None


#: Signature of ``Runtime.progress_sink``. Default is a no-op so the engine has
#: zero observability dependency; embedders inject a real sink.
ProgressSink = Callable[[WorkflowProgressEvent], None]


def noop_progress_sink(event: WorkflowProgressEvent) -> None:
    """Default ``progress_sink``: drop the event. Embedders override this."""
    return None
