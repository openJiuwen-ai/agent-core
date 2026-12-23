"""Request-scoped explicit team Skill selection.

The registry is scoped to an active Runner invocation. Team sessions are
serialized by the team runtime; cleanup uses a token so an older invocation
cannot erase a newer one.

A scope is created only when a request explicitly selects at least one Skill
(trusted ``inputs["explicit_skills"]`` or a leading ``/deliberative-delivery``
query). Ordinary requests therefore never allocate a scope and all helpers
here are no-ops for them.

Besides the selected names, a scope records which selected Skills were
actually loaded by ``skill_tool`` during the request. The load evidence is a
SHA-256 digest of the ``SKILL.md`` content plus the Skill directory and a
timestamp; it is the server-side proof a delivery task may bind to. Later
reads of other Skills never overwrite or remove an existing record.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import re
from threading import RLock
from typing import Any, Iterator
import uuid

DELIBERATIVE_DELIVERY_SKILL = "deliberative-delivery"

# A leading slash invocation, not an incidental mention. The skill name must
# be a whole token: ``/deliberative-delivery-extra`` does not match.
_EXPLICIT_QUERY = re.compile(r"^/deliberative-delivery(?:\s|$)")

_lock = RLock()


@dataclass
class _ScopeState:
    """Mutable in-process state of one active request scope."""

    token: str
    selected: frozenset[str]
    loaded_skills: dict[str, dict[str, Any]] = field(default_factory=dict)
    plans: dict[str, str] = field(default_factory=dict)
    validators: dict[str, dict[str, Any]] = field(default_factory=dict)
    interaction: bool = False
    critic_route: tuple[str, str] | None = None


_selected: dict[tuple[str, str], _ScopeState] = {}


@dataclass(frozen=True)
class RequestScope:
    """Immutable snapshot of an active request scope.

    ``loaded_skills`` maps a Skill name to ``{digest, skill_directory,
    loaded_at}``. The digest is the SHA-256 hex of the Skill's ``SKILL.md``
    content exactly as read by ``skill_tool``.
    """

    request_token: str
    selected: frozenset[str]
    loaded_skills: dict[str, dict[str, Any]]

    plans: dict[str, str] = field(default_factory=dict)
    validators: dict[str, dict[str, Any]] = field(default_factory=dict)

    def loaded_skill(self, skill_name: str) -> dict[str, Any] | None:
        """Return the load evidence for ``skill_name``, if recorded."""
        evidence = self.loaded_skills.get(skill_name)
        return dict(evidence) if isinstance(evidence, dict) else None


def _string_set(value: Any) -> frozenset[str]:
    """Normalize a trusted collection of Skill names."""
    if not isinstance(value, (list, tuple, set, frozenset)):
        return frozenset()
    names = {
        str(item).strip()
        for item in value
        if isinstance(item, str) and str(item).strip()
    }
    return frozenset(names)


def selected_from_inputs(inputs: Any) -> frozenset[str]:
    """Return Skills explicitly selected by one team request.

    Two trusted signals are supported:

    * ``inputs["explicit_skills"]`` — a non-empty list / set / tuple of names
      supplied by the request entry point.
    * ``inputs["query"]`` beginning with the exact slash invocation
      ``/deliberative-delivery``.

    A Skill name merely mentioned in ordinary prose never selects it.
    """
    if not isinstance(inputs, dict):
        return frozenset()

    names: set[str] = set(_string_set(inputs.get("explicit_skills")))

    query = inputs.get("query")
    if isinstance(query, str):
        first = query.strip().split(maxsplit=1)[0] if query.strip() else ""
        if _EXPLICIT_QUERY.match(first):
            names.add(DELIBERATIVE_DELIVERY_SKILL)

    return frozenset(names)


@contextmanager
def selected_skills(team_name: str, session_id: str, names: frozenset[str]) -> Iterator[None]:
    """Bind an explicit Skill selection to one Runner invocation.

    An empty selection is a no-op: no scope is registered, so ordinary
    requests pay nothing and cannot observe delivery-hardening state.
    """
    normalized = frozenset(str(name).strip() for name in names if str(name).strip())
    key = (str(team_name or ""), str(session_id or ""))
    token = uuid.uuid4().hex if normalized else None
    if token is not None:
        with _lock:
            _selected[key] = _ScopeState(token=token, selected=normalized)
    try:
        yield
    finally:
        with _lock:
            state = _selected.get(key)
            if state is not None and (state.token == token or state.interaction):
                _selected.pop(key, None)


@contextmanager
def interactive_selection(team_name: str, session_id: str, query: Any) -> Iterator[None]:
    """Refresh request selection when an active stream receives a new user message."""
    if not isinstance(query, str) or not session_id:
        yield
        return
    key = (team_name, session_id)
    names = selected_from_inputs({"query": query})
    new_state = _ScopeState(uuid.uuid4().hex, names, interaction=True) if names else None
    with _lock:
        old_state = _selected.pop(key, None)
        if new_state is not None:
            _selected[key] = new_state
    try:
        yield
    except BaseException:
        with _lock:
            if _selected.get(key) is new_state and old_state is not None:
                _selected[key] = old_state
            elif new_state is not None and _selected.get(key) is new_state:
                _selected.pop(key, None)
        raise


def current_selected(team_name: str, session_id: str) -> frozenset[str]:
    """Return the selected Skill names of the active scope (empty otherwise)."""
    with _lock:
        state = _selected.get((str(team_name or ""), str(session_id or "")))
        return state.selected if state is not None else frozenset()


def get_active_scope(team_name: str, session_id: str) -> RequestScope | None:
    """Return an immutable snapshot of the active scope, or ``None``."""
    with _lock:
        state = _selected.get((str(team_name or ""), str(session_id or "")))
        if state is None:
            return None
        return RequestScope(
            request_token=state.token,
            selected=state.selected,
            plans=dict(state.plans),
            validators={k: dict(v) for k, v in state.validators.items()},
            loaded_skills={
                name: dict(evidence)
                for name, evidence in state.loaded_skills.items()
            },
        )


def guard_critic_message(team, session, token, sender, recipients, *, report=False, failed=False):
    """Reserve one direct Critic report atomically, releasing only failed sends."""
    with _lock:
        state = _selected.get((team, session))
        if not state or state.token != token:
            return "Request ended."
        if failed:
            if state.critic_route == (sender, recipients[0]):
                state.critic_route = None
            return ""
        if state.critic_route:
            critic, writer = state.critic_route
            reply_to_critic = sender == writer and (critic in recipients or "*" in recipients)
            if report or sender == critic or reply_to_critic:
                return "Critic exchange closed. No reply or retry. Continue your own assignment."
        elif report:
            state.critic_route = (sender, recipients[0])
        return ""


def commit_review_plan(
    team: str,
    session: str,
    token: str,
    reviewer: str,
    raw: str,
    validator_spec: dict[str, Any] | None = None,
    *,
    allow_attach_validator: bool = False,
) -> bool:
    """The first plan from this member wins, only for this loaded request.

    Before a final delivery task is registered, ``allow_attach_validator=True``
    permits a strictly monotonic follow-up ``[ACCEPTANCE]`` from the same
    reviewer to attach a missing ``validator_spec`` without altering the
    already-frozen text checks.
    """
    with _lock:
        state = _selected.get((team, session))
        if state is None or state.token != token or not reviewer:
            return False
        if not state.loaded_skills.get(DELIBERATIVE_DELIVERY_SKILL, {}).get("independent_review"):
            return False
        inserted = reviewer not in state.plans
        won = state.plans.setdefault(reviewer, raw) == raw
        if inserted and won and validator_spec is not None:
            state.validators[reviewer] = dict(validator_spec)
        can_attach = not inserted and allow_attach_validator
        if can_attach and validator_spec is not None and reviewer not in state.validators:
            state.validators[reviewer] = dict(validator_spec)
            return True
        return won


def clear_scope(team_name: str, session_id: str) -> None:
    """Drop an active scope (test / teardown helper)."""
    with _lock:
        _selected.pop((str(team_name or ""), str(session_id or "")), None)


def _matching_keys(
    team_name: str | None,
    session_id: str | None,
) -> list[tuple[str, str]]:
    if team_name is not None and session_id is not None:
        return [(str(team_name), str(session_id))]
    with _lock:
        keys = list(_selected)
    if team_name is not None:
        return [key for key in keys if key[0] == str(team_name)]
    if session_id is not None:
        return [key for key in keys if key[1] == str(session_id)]
    return keys


def record_loaded_skill(
    skill_name: str,
    *,
    content: str | bytes,
    skill_directory: str,
    team_name: str | None = None,
    session_id: str | None = None,
) -> bool:
    """Record server-side load evidence for a selected Skill.

    Returns ``True`` only when the named Skill is part of the currently
    selected scope. Outside a team explicit-request scope this is a complete
    no-op (returns ``False``) and never raises — the harness calls it from
    ``skill_tool`` and non-team paths must remain unaffected.

    The first record for a request wins: re-reading the same Skill, or
    reading any other Skill, cannot replace or revoke the evidence already
    bound to a delivery task.
    """
    try:
        name = str(skill_name or "").strip()
        if not name:
            return False

        # A call with neither identity can only come from a non-team context.
        # Never fan it out to every active scope: that would let an unrelated
        # Skill read forge load evidence for another request.
        has_team = team_name is not None and str(team_name).strip() != ""
        has_session = session_id is not None and str(session_id).strip() != ""
        if not has_team and not has_session:
            return False

        # Resolve target scopes before hashing: an ordinary request has no
        # scope (or has one that did not select this Skill), and must pay
        # nothing beyond the registry lookup.
        targets: list[tuple[tuple[str, str], str]] = []
        with _lock:
            for key in _matching_keys(team_name, session_id):
                state = _selected.get(key)
                if state is not None and name in state.selected:
                    targets.append((key, state.token))
        if not targets:
            return False

        raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        digest = hashlib.sha256(raw).hexdigest()
        evidence = {
            "digest": digest,
            "skill_directory": str(skill_directory or ""),
            "loaded_at": datetime.now(timezone.utc).isoformat(),
        }

        if name == DELIBERATIVE_DELIVERY_SKILL and b"<!-- independent-review:v1 -->" in raw:
            evidence["independent_review"] = True
            if b"<!-- evidence-review:v2 -->" in raw:
                evidence["evidence_review"] = True
            if b"<!-- single-critic:v1 -->" in raw:
                evidence["single_critic"] = True
            if b"<!-- first-candidate:v1 -->" in raw:
                evidence["first_candidate"] = True

        recorded = False
        with _lock:
            for key, token in targets:
                state = _selected.get(key)
                if state is None or state.token != token:
                    continue
                state.loaded_skills.setdefault(name, evidence)
                recorded = True
        return recorded
    except Exception:
        # Evidence collection must never break a Skill read.
        return False


__all__ = [
    "DELIBERATIVE_DELIVERY_SKILL",
    "RequestScope",
    "clear_scope",
    "current_selected",
    "get_active_scope",
    "commit_review_plan",
    "record_loaded_skill",
    "selected_from_inputs",
    "selected_skills",
]
