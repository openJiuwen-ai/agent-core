# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Decide what team state a member still needs to be told, and remember it.

Team state -- the member's own identity, the team metadata, the peer roster --
used to ride the per-round prompt attachment: re-collected, re-rendered and
re-appended to the model input on *every* model call. An attachment sits at the
tail of the window and is never written to the conversation, so it never
invalidates the prefix cache -- but it is also re-encoded every single call and
can never be served *from* that cache. For content that is constant (identity),
near-constant (team metadata) or unchanged most of the time (the roster), that
is pure waste.

This module drives the replacement: state is delivered **into the conversation**
as it appears, and only the part that is new. Two things fall out of that:

* **Timing is data-driven, not startup-driven.** A leader has no team on its
  first model call -- ``build_team`` has not run yet -- so there is nothing to
  announce until it does. Each channel fires on the call where its own probe
  first yields content, and again whenever that probe advances.
* **The baseline has to be persisted.** ``TeamPolicyRail`` is rebuilt on *every*
  round (the native harness terminates at round end and is reconstructed on the
  next start), never mind pause/resume, so an in-memory baseline would re-announce
  everything every round. It lives in the member's own child ``AgentSession``
  state instead, which is checkpointed per ``agent_id`` and restored on
  ``pre_run`` -- the same bucket the member's conversation history is saved into,
  so the two can never drift apart.

Delivery itself is *not* here: an in-process member folds the text into its
context (``rails/team_policy_rail.py``), an external CLI member folds it into
the next message sent to its SDK (``external/runtime.py``). Both use the same
two calls:

    text = await tracker.pending_text(session)
    if text:
        ...place it...
        await tracker.commit(session)

Committing only *after* delivery is the load-bearing part of that order: advance
the baseline first and a failed delivery loses the announcement for good.

A member whose agent owns a prompt attachment manager delivers through a
*current-state* channel: every boundary must re-register the section, and one
that is missing reads as withdrawn. The incremental text is still what gets
registered when something changed, so roster changes keep their join/leave
form. When nothing changed, the content committed last time
(``commit(..., delivered_text=...)``) is registered again unchanged, so the
content hash holds and nothing is announced. When the history holds no
attachment snapshot at all (first delivery, or compaction dropped it),
:meth:`TeamContextTracker.snapshot_text` supplies the complete current state.

The tracker is not thread- or task-safe and deliberately holds no lock: one
member's rail hook, CLI send and event handler all run on the same coroutine, so
there is no concurrent entry to guard against. Introducing a second entry point
that can interleave means revisiting this.
"""

from __future__ import annotations

import hashlib
import weakref
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, ClassVar

from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.inbound_render import (
    render_event,
    render_team_context,
    render_team_context_with_identity,
)
from openjiuwen.agent_teams.prompts.messages import (
    build_identity_conversion,
    build_identity_prompt_delta,
    build_identity_text,
    build_roster_delta_text,
    build_roster_snapshot_text,
    build_team_info_text,
    diff_roster,
)
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.timefmt import format_absolute_time
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.agent_teams.tools.member_options import MemberServedModel, get_member_served_models
from openjiuwen.core.common.logging import team_logger

if TYPE_CHECKING:
    from openjiuwen.agent_teams.tools.team import TeamBackend

# Session state key holding this member's delivery baseline.
TEAM_CONTEXT_STATE_KEY = "team_prompt_context"

# Baseline fields.
_IDENTITY_EMITTED = "identity_emitted"
_TEAM_INFO_MTIME = "team_info_mtime"
_ROSTER_MTIME = "roster_mtime"
_ROSTER = "roster"
_MEMBER_PROMPT_MTIME = "member_prompt_mtime"
# sha256 of the collaboration policy last delivered (framework-built teams,
# F_122). A hash rather than a flag: an evolved policy template re-renders to
# different text, and that is a reason to deliver it again.
_POLICY_HASH = "policy_hash"
# Content last registered in a current-state channel (the attachment section).
_LAST_DELIVERED_TEXT = "last_delivered_text"

# Stable contract tokens for the <team-event> ``kind`` attribute.
ROSTER_EVENT_KIND = "roster"
ROSTER_CHANGE_EVENT_KIND = "roster-change"

# <team-note> kind carried by every roster message.
ROSTER_NOTE_KIND = "announcement-only"


def _render_served_models(history: list[MemberServedModel]) -> str:
    """Render a member's served-model history for the leader's roster.

    Oldest first, each with the absolute time it took over (the roster stays
    in the conversation, so no relative time); the newest one is marked as
    the model of the member's latest call.
    """
    if not history:
        return "none yet"
    parts = [f"{item.model} (since {format_absolute_time(item.since)})" for item in history]
    parts[-1] = parts[-1][:-1] + ", latest call)"
    return ", ".join(parts)


class TeamContextTracker:
    """Render the team state one member has not been told about yet.

    Args:
        team_backend: Backend used for the metadata / roster probes and reads.
            ``None`` degrades the tracker to the identity channel only (unit
            tests that only care about the static content).
        member_name: This member's semantic identifier.
        role: This member's team role; gates the ``[human]`` roster tag
            (the tag itself covers both human flavors — ``human_agent``
            avatars and ``passive_human`` members).
        display_name: This member's human-readable label.
        member_workspace_path: This member's own artifact directory.
        member_prompt: This member's private working agreement.
        team_workspace_path: Absolute path of the shared workspace.
        team_outputs_dir: Absolute path of the shared final-deliverables
            directory, surfaced in the team info body for projectless members
            only. Members bound to a project pass ``None`` and the bullet is
            suppressed (they keep deliverables in the project).
        expose_human_agents_to_teammates: Team switch letting teammates see the
            ``[human]`` tag (leaders and human members always see it; the tag
            marks both the avatar and passive flavors).
        language: Rendering language ('cn' or 'en').
        fork_source: When this member was forked from another (spawned with
            ``fork="..."``), the source member's name. ``None`` for a normal
            spawn. Rendered into the identity body as a conversion notice.
        policy_text: The leader's collaboration policy, already rendered as a
            ``<team-policy>`` block, for a framework-built team (F_122). It
            is delivered once — ahead of the first input, between the team
            context and the roster — and again only when its text changes.
            ``None`` (every other member, and a leader that receives the
            policy from its ``build_team`` result) disables the channel.
    """

    def __init__(
        self,
        *,
        team_backend: "TeamBackend | None",
        member_name: str | None,
        role: TeamRole,
        display_name: str = "",
        member_workspace_path: str | None = None,
        member_prompt: str = "",
        team_workspace_path: str | None = None,
        team_outputs_dir: str | None = None,
        expose_human_agents_to_teammates: bool = False,
        language: str = "cn",
        fork_source: str | None = None,
        policy_text: str | None = None,
    ) -> None:
        self._policy_text: str | None = None
        self._team_backend = team_backend
        self._policy_text = policy_text
        self._member_name = member_name
        self._role = role
        self._display_name = display_name
        self._member_workspace_path = member_workspace_path
        self._member_prompt = member_prompt
        self._team_workspace_path = team_workspace_path
        self._team_outputs_dir = team_outputs_dir
        self._mark_humans = role in (TeamRole.LEADER, TeamRole.HUMAN_AGENT) or expose_human_agents_to_teammates
        self._language = language
        self._fork_source = fork_source
        # ``enable_fork`` decides whether the identity body carries the
        # conversion capability statement AND whether the block is wrapped in a
        # nested ``<identity>`` element. When off, the render path must stay
        # byte-identical to the pre-fork one (``render_team_context``) so
        # non-fork teams keep their KV prefix and prompt bytes untouched.
        # ``getattr`` keeps backends without the fork surface (test fakes,
        # external runtimes) on the off path.
        self._fork_capable = bool(team_backend and getattr(team_backend, "fork_enabled", lambda: False)())
        # Baseline computed by the last pending_text call, held until the caller
        # confirms delivery. None means there is nothing awaiting a commit.
        self._uncommitted: dict[str, Any] | None = None

    def set_policy_text(self, policy_text: str | None) -> None:
        """Install framework policy after the asynchronous extension build."""
        self._policy_text = policy_text

    async def snapshot_text(self) -> str | None:
        """Render this member's complete current team state, ignoring any baseline.

        The incremental :meth:`pending_text` only says what is new since the
        persisted baseline. When the conversation no longer holds what was said
        before (a first delivery, or compaction dropped the earlier snapshot),
        a current-state channel needs the whole state instead.

        Reads nothing persisted and writes nothing.

        Returns:
            The full rendered state, or ``None`` when there is nothing to say
            yet (the member's own row or the team does not exist).
        """
        identity_body = await self._full_identity_body()
        info_body = await self._full_team_info_body()
        roster_block = None
        if self._team_backend is not None:
            roster_block = self._render_roster_snapshot(await self._list_roster())
        blocks = self._compose_blocks(identity_body, info_body, roster_block, policy_block=self._policy_text)
        return "\n\n".join(blocks) if blocks else None

    async def pending_text(self, session: Any) -> str | None:
        """Render everything this member has not been told yet.

        Advances nothing: the caller must call :meth:`commit` once the returned
        text has actually been delivered. When a probe moved but produced no
        text to say (an empty roster, or a team that does not exist yet), the baseline
        is advanced right here instead -- there is nothing that could fail to
        deliver, and leaving it unadvanced would re-read the DB on every call.

        Args:
            session: The member's own child ``AgentSession``. ``None`` disables
                the tracker (nothing is rendered and nothing is persisted).

        Returns:
            The rendered text, or ``None`` when the member is already up to date.
        """
        self._uncommitted = None
        if session is None:
            return None
        baseline = self._read_baseline(session)
        updated = dict(baseline)
        identity_body = await self._identity_body(baseline, updated)
        info_body = await self._team_info_body(baseline, updated)
        policy_block = self._policy_block(baseline, updated)
        roster_block = await self._roster_block(baseline, updated)
        blocks = self._compose_blocks(identity_body, info_body, roster_block, policy_block=policy_block)

        if blocks:
            self._uncommitted = updated
            return "\n\n".join(blocks)
        if updated != baseline:
            await self._persist(session, updated)
        return None

    async def commit(self, session: Any, *, delivered_text: str | None = None) -> None:
        """Persist the baseline for the text the caller just delivered.

        A no-op when the last :meth:`pending_text` returned nothing and no
        ``delivered_text`` is given, so callers never have to guard the call.

        Args:
            session: The member's own child ``AgentSession``.
            delivered_text: Content the caller registered in a current-state
                channel, remembered so a rebuilt member can register the very
                same content again (see :meth:`last_delivered_text`).
        """
        pending = self._uncommitted
        self._uncommitted = None
        if session is None:
            return
        if delivered_text is not None:
            if pending is None:
                pending = dict(self._read_baseline(session))
            pending[_LAST_DELIVERED_TEXT] = delivered_text
        if pending is None:
            return
        await self._persist(session, pending)

    def last_delivered_text(self, session: Any) -> str | None:
        """Return the content last committed through ``delivered_text``.

        A current-state channel reads a section that is not re-registered as
        withdrawn, while :meth:`pending_text` has nothing to say once the member
        is up to date. Re-registering this exact content keeps the section
        active with an unchanged content hash, so no update is announced.

        Args:
            session: The member's own child ``AgentSession``.

        Returns:
            The remembered content, or ``None`` when nothing was recorded.
        """
        if session is None:
            return None
        value = self._read_baseline(session).get(_LAST_DELIVERED_TEXT)
        return value if isinstance(value, str) else None

    def _compose_blocks(
        self,
        identity_body: str | None,
        info_body: str | None,
        roster_block: str | None,
        *,
        policy_block: str | None = None,
    ) -> list[str]:
        """Assemble rendered channel bodies into the delivered blocks, in order.

        Order: ``<team-context>`` (who I am, what team this is), then the
        ``<team-policy>`` block when there is one (how this team works), then
        the roster (who else is here). A leader reads its identity before the
        rules and the rules before the people it can hand work to.
        """
        blocks: list[str] = []
        # Identity and team info are both standing facts about the team, so when
        # they surface together they belong in one <team-context> rather than two
        # adjacent ones saying the same kind of thing.
        if identity_body or info_body:
            if self._fork_capable and identity_body:
                # Fork-enabled teams get a nested <identity> element (with an
                # optional <identity-conversion> child) so the current identity
                # is distinguishable from an inherited, earlier one. Only when
                # the identity body itself is present: a team-info-only update
                # (identity already emitted) must not render an empty
                # <identity>, so it falls through to the plain path below.
                blocks.append(
                    render_team_context_with_identity(
                        identity_body=identity_body,
                        identity_conversion=(
                            build_identity_conversion(
                                source=self._fork_source,
                                member_name=self._member_name,
                                language=self._language,
                            )
                            if self._fork_source
                            else None
                        ),
                        info_body=info_body,
                    )
                )
            else:
                # Byte-identical to the pre-fork path: non-fork teams, and
                # fork-enabled teams on a team-info-only update, keep their KV
                # prefix and prompt bytes untouched.
                standing = [part for part in (identity_body, info_body) if part]
                blocks.append(render_team_context(body="\n".join(standing)))

        if policy_block:
            blocks.append(policy_block)
        if roster_block:
            blocks.append(roster_block)
        return blocks

    def _policy_block(self, baseline: dict[str, Any], updated: dict[str, Any]) -> str | None:
        """Return the policy block when its text has not been delivered yet.

        The baseline records the sha256 of the delivered text. Same digest →
        nothing to say; a different one (first delivery, or the evolved
        policy templates re-rendered to new text) → deliver and record. The
        block is already rendered, so it is returned as is.
        """
        if self._policy_text is None:
            return None
        digest = hashlib.sha256(self._policy_text.encode("utf-8")).hexdigest()
        if baseline.get(_POLICY_HASH) == digest:
            return None
        updated[_POLICY_HASH] = digest
        return self._policy_text

    # ------------------------------------------------------------------
    # Channels
    # ------------------------------------------------------------------

    async def _identity_body(self, baseline: dict[str, Any], updated: dict[str, Any]) -> str | None:
        """Render the identity body, re-announcing only the prompt on change.

        The constant fields (member_name / display_name / member_workspace_path)
        are fixed at spawn and never change, so they are delivered exactly once
        by :func:`build_identity_text` and gated by the ``identity_emitted``
        flag. The private working agreement (``member_prompt.md``) is the one
        identity field that *can* be hand-evolved mid-session, and its only
        model-side channel is this body — so once emitted, the body probes the
        member_prompt ``updated_at`` and re-announces **only** the prompt
        subsection (via :func:`build_identity_prompt_delta`) when that mtime
        moves. The constants are never restated. A backend without the single-
        member probe (older fakes, evolution off) keeps the one-shot behaviour
        — ``getattr`` returns ``None`` and nothing is re-announced.

        **Waits for the member's own DB row**, because that row is what
        ``display_name`` has to come from. The constructor value is only a
        spec-time default: a leader is registered by ``build_team`` under the
        label the caller passed *there*, so telling it the spec default would
        tell it a name the rest of the team does not use. A teammate's row
        already exists when it spawns, so this gate costs it nothing; a leader
        is told who it is on the call right after it builds the team, alongside
        the team info that appears at the same moment.

        Without a backend at all (unit tests that only exercise static content)
        the constructor values are used as-is.
        """
        if baseline.get(_IDENTITY_EMITTED):
            # Re-announce an evolved prompt without restating the constants.
            if self._team_backend is None or not self._member_name:
                return None
            mtime, present = await self._team_backend.get_member_updated_at_state(self._member_name, "prompt")
            if present:
                # A stamped ``updated_at`` keeps the wall-clock comparison: only
                # a moved mtime re-fires, and the baseline records the probe
                # value so a stable file does not loop.
                if mtime == baseline.get(_MEMBER_PROMPT_MTIME):
                    return None
                baseline_mtime = mtime
            else:
                # ``present=False`` (a blank ``updated_at`` — the evolution
                # party edited the body without stamping the field) is an
                # explicit "must update" signal: re-announce regardless of the
                # baseline. A single timestamp T is then stamped into the file
                # (meta only, the evolved body is preserved) and recorded as
                # the new baseline — both share T, so the next probe reads
                # ``present=True, mtime=T`` → ``T == baseline`` → no re-fire:
                # a blank field forces exactly one re-delivery, never a loop.
                baseline_mtime = get_current_time()
                await self._team_backend.stamp_member_prompt_updated_at(self._member_name, baseline_mtime)
            member = await self._team_backend.get_member(self._member_name)
            if member is None:
                return None
            delta = build_identity_prompt_delta(
                member_prompt=member.prompt,
                language=self._language,
            )
            if delta is None:
                return None
            updated[_MEMBER_PROMPT_MTIME] = baseline_mtime
            return delta
        body = await self._full_identity_body()
        if body is None:
            return None
        updated[_IDENTITY_EMITTED] = True
        # Record the prompt mtime so a later hand-evolve moves the probe and the
        # delta path above re-announces only the prompt subsection.
        if self._team_backend is not None and self._member_name:
            mtime, _ = await self._team_backend.get_member_updated_at_state(self._member_name, "prompt")
            updated[_MEMBER_PROMPT_MTIME] = mtime
        return body

    async def _full_identity_body(self) -> str | None:
        """Render the complete identity body from the member's current DB row.

        Returns ``None`` while the member's own row does not exist yet; without
        a backend the constructor values are used as-is.
        """
        display_name = self._display_name
        # The constructor snapshot is the spec-time DB baseline (pre-evolution).
        # ``get_member`` returns the overlay-merged row, whose ``prompt`` may
        # carry an evolved value (``member_prompt.md`` with ``evolved: true``).
        # Prefer that over the snapshot so an evolved prompt reaches the
        # identity body instead of being dropped at the last step (F_84 gap #1).
        # ``display_name`` is read from the same row one line up.
        member_prompt = self._member_prompt
        if self._team_backend is not None and self._member_name:
            member = await self._team_backend.get_member(self._member_name)
            if member is None:
                return None
            display_name = member.display_name or ""
            if member.prompt:
                member_prompt = member.prompt
        return build_identity_text(
            member_name=self._member_name,
            display_name=display_name,
            member_workspace_path=self._member_workspace_path,
            member_prompt=member_prompt,
            language=self._language,
            fork_capable=self._fork_capable,
        )

    async def _team_info_body(self, baseline: dict[str, Any], updated: dict[str, Any]) -> str | None:
        """Render team metadata when its ``updated_at`` probe has moved.

        Re-announced rather than replaced on change: the previous block stays in
        history as the fact it was at the time.

        **Nothing is announced until the team row exists.** A leader has no team
        on its first model calls -- ``build_team`` has not run yet -- while the
        workspace paths are constructor arguments and are always available. Left
        ungated, that renders a "team info" block with no team in it, and the
        real one lands moments later: the member is told the same thing twice,
        the first time wrongly. The probe reads 0 while the row is missing, so it
        moves on its own once the team is created.

        Probe + stamp fallback are symmetric with :meth:`_identity_body`: a
        stamped ``updated_at`` keeps the wall-clock comparison (only a moved
        mtime re-fires), while a *blank* field (``present=False`` — the
        evolution party edited ``team_card.md`` without stamping it) is an
        explicit "must update" signal that re-announces regardless of the
        baseline and stamps a single timestamp back into the file + baseline
        in one move (next probe is stable, no re-fire). Without this the
        member_prompt/roster channels absorb a blank field fine but team_card
        alone never re-delivered: ``max(db, 0)`` floored on the DB column and
        never moved, so the evolved team desc never reached any member. The
        probe source is the team_card md alone (not the ``get_team_updated_at``
        max that also folds in team_prompt + the DB column): team_prompt's body
        never enters the block, and the DB column advances on its own via a
        ``build_team`` mutation which the team_card md probe stays under.
        """
        if self._team_backend is None:
            return None
        mtime, present = await self._team_backend.get_team_updated_at_state()
        if present:
            # A stamped ``updated_at`` keeps the wall-clock comparison: only a
            # moved mtime re-fires, and the baseline records the probe value so
            # a stable file does not loop.
            if mtime == baseline.get(_TEAM_INFO_MTIME):
                return None
            baseline_mtime = mtime
        else:
            # ``present=False`` (a blank ``updated_at`` — the evolution party
            # edited the ``team_card.md`` body without stamping the field) is an
            # explicit "must update" signal: re-announce regardless of the
            # baseline. A single timestamp T is then stamped into the file (meta
            # only, the evolved body is preserved) and recorded as the new
            # baseline — both share T, so the next probe reads ``present=True,
            # mtime=T`` → ``T == baseline`` → no re-fire: a blank field forces
            # exactly one re-delivery, never a loop.
            baseline_mtime = get_current_time()
            await self._team_backend.stamp_team_card_updated_at(baseline_mtime)
        updated[_TEAM_INFO_MTIME] = baseline_mtime
        return await self._full_team_info_body()

    async def _full_team_info_body(self) -> str | None:
        """Render the team metadata body, or ``None`` while the team row is missing."""
        if self._team_backend is None:
            return None
        info = await self._team_backend.get_team_info()
        if info is None:
            return None
        return build_team_info_text(
            team_info={
                "team_name": info.team_name,
                "display_name": info.display_name,
                "desc": info.desc or "",
            },
            team_workspace_path=self._team_workspace_path,
            team_outputs_dir=self._team_outputs_dir,
            can_write_outputs=await self._member_can_write_outputs(),
            language=self._language,
        )

    async def _member_can_write_outputs(self) -> bool:
        """Whether this member writes the shared outputs directory directly.

        External CLI / host-managed / passive members deliver files through
        their runtime's projection channel instead of host paths (#28 P1).
        """
        if self._role in (TeamRole.HOST_MANAGED, TeamRole.PASSIVE_HUMAN):
            return False
        backend = self._team_backend
        name = self._member_name
        if backend is None or not name:
            return True
        checker = getattr(backend, "is_external_cli_agent", None)
        if checker is not None:
            try:
                if await checker(name):
                    return False
            except Exception:  # noqa: BLE001 - capability probe is best effort
                pass
        db = getattr(backend, "db", None)
        team_name = getattr(backend, "team_name", None)
        if db is not None and team_name:
            try:
                member = await db.member.get_member(name, team_name)
                role = getattr(member, "role", None)
                if role in (TeamRole.EXTERNAL_CLI.value, TeamRole.HOST_MANAGED.value, TeamRole.PASSIVE_HUMAN.value):
                    return False
            except Exception:  # noqa: BLE001
                pass
        return True

    async def _roster_block(self, baseline: dict[str, Any], updated: dict[str, Any]) -> str | None:
        """Render a roster snapshot the first time, deltas after that.

        ``TeamBackend.list_members`` already drops the member itself, so the
        stored roster is exactly the peer list the member was last told about
        and the delta is computed against that. A baseline with no ``roster``
        key means nothing has been announced yet -- an empty stored roster is a
        different thing and still takes the delta path.
        """
        if self._team_backend is None:
            return None
        mtime = await self._team_backend.get_members_max_updated_at()
        if mtime == baseline.get(_ROSTER_MTIME):
            return None
        roster = await self._list_roster()
        previous = baseline.get(_ROSTER)
        updated[_ROSTER_MTIME] = mtime
        if previous is None:
            block = self._render_roster_snapshot(roster)
            # Nothing worth announcing (no peers yet). Only record the roster
            # once there is a delivered snapshot to diff against, so the first
            # peer that does show up is announced as a full roster rather than
            # a delta.
            if block is not None:
                updated[_ROSTER] = roster
            return block
        body = build_roster_delta_text(
            delta=diff_roster(previous, roster),
            mark_humans=self._mark_humans,
            language=self._language,
        )
        # A probe that moved on a field the member does not see still advances
        # the stored roster, so the next delta diffs against the latest state.
        updated[_ROSTER] = roster
        if body is None:
            return None
        return self._render_roster_event(ROSTER_CHANGE_EVENT_KIND, body)

    async def _list_roster(self) -> list[dict[str, Any]]:
        """Read the peer roster (the backend already excludes this member).

        On a model-group pool the leader's roster also lists the models each
        member's calls were routed to, with when each took over -- the pool's
        ``"*"`` hides which model a member actually runs on, and the leader
        answers "which model does X use" from here. The leader's own model is
        not listed: its runtime prompt names the model of each call.
        """
        if self._team_backend is None:
            return []
        members = await self._team_backend.list_members()
        label = self._team_backend.model_group_label() if self._role == TeamRole.LEADER else None
        roster = []
        for member in members:
            entry = {
                "member_name": member.member_name,
                "display_name": member.display_name,
                "desc": member.desc or "",
                "role": member.role,
            }
            if label is not None:
                entry["model_group"] = label
                entry["models_used"] = _render_served_models(get_member_served_models(member))
            roster.append(entry)
        return roster

    def _render_roster_snapshot(self, roster: list[dict[str, Any]]) -> str | None:
        """Render a full roster event, or ``None`` when there are no peers."""
        body = build_roster_snapshot_text(
            members=roster,
            mark_humans=self._mark_humans,
            language=self._language,
        )
        if body is None:
            return None
        return self._render_roster_event(ROSTER_EVENT_KIND, body)

    @staticmethod
    def _render_roster_event(kind: str, body: str) -> str:
        """Wrap a roster body in its event tag with the announcement-only note."""
        return render_event(
            kind=kind,
            body=body,
            note_kind=ROSTER_NOTE_KIND,
            note_text=t("team_context.roster_announcement_note"),
        )

    # ------------------------------------------------------------------
    # Baseline persistence
    # ------------------------------------------------------------------

    @staticmethod
    def _read_baseline(session: Any) -> dict[str, Any]:
        """Read this member's persisted baseline, or an empty one."""
        state = session.get_state(TEAM_CONTEXT_STATE_KEY)
        if not isinstance(state, dict):
            return {}
        return state

    async def _persist(self, session: Any, state: dict[str, Any]) -> None:
        """Write the baseline into the member checkpoint and flush it.

        The commit is what makes a mid-round crash / pause land on a consistent
        pair: the member's conversation and this baseline share one agent-session
        state bucket, so they are written by the same ``AgentStorage.save``.
        """
        try:
            session.update_state({TEAM_CONTEXT_STATE_KEY: state})
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - never break a model call over a checkpoint write
            team_logger.warning(
                "[{}] failed to persist team context baseline: {}",
                self._member_name or "?",
                exc,
            )


# Session state key holding the ids of verified tasks this member was told about.
TASK_OUTCOME_STATE_KEY = "task_outcome_announced"

# Stable contract token for the <team-event> ``kind`` attribute.
TASK_VERIFIED_EVENT_KIND = "task-verified"
# Session-state key and event kind of the autonomous edit notice (F_129).
TASK_REVISION_STATE_KEY = "task_revision_announced"
TASK_REVISED_EVENT_KIND = "task-revised"


@dataclass(frozen=True)
class ClaimedNotice:
    """A task notice claimed for delivery: the text to send and the entries it covers."""

    text: str
    entries: tuple[str, ...]


class _TaskNoticeTracker:
    """Shared baseline of the next-input task notices (F_119 / F_129).

    One instance per member, held by its ``TeamAgent`` and borrowed by every
    path that can tell the member something: the policy rail on each admitted
    input, the member runtime when a task event asks it to speak now, an
    external runtime on each send. Whichever path claims an entry first
    delivers it; the others find nothing.

    The baseline is an in-memory ordered set of entries already announced,
    bound to one member session *object*: every call names the session it acts
    for, and any other object resets the set and reloads it from that object's
    state. Every run cycle, resume into another team session, restart and
    checkpoint restore hands in a fresh child session, so the baseline is
    always the one that session's history goes with — one session's
    announcements never suppress another's, and a rolled-back state is never
    overwritten with entries from after the rollback. The object is held by a
    weak reference: a session the runtime has let go is not kept alive here,
    and once collected the next call simply reloads. Nothing claimed is lost
    on the switch: every claim is persisted right after delivery, and an entry
    whose persist failed is carried into the next object of the *same* session
    id (the next run cycle) and written there — a different session drops it.
    Were a failed persist and a rollback to meet, that one notice is not
    repeated: a repeat is avoided at the cost of the rolled-back history.

    ``claim`` checks and marks with no ``await`` in between, and every caller
    runs on the member's one event loop, so two paths can never claim the same
    entry. All callers of one member hand in the same live child session (the
    rail's ``ctx.session`` is the runtime's current session — the native passes
    its session straight into the callback context), so persisting it never
    overwrites anything; were they ever two objects, the reloads would show up
    as repeated notices. A crash between a claim and its persist can repeat
    that notice after a restart.

    Claim before delivering, :meth:`release` the claim if delivery raises —
    or let :meth:`announce` do all three steps.
    """

    STATE_KEY: ClassVar[str] = ""
    # Whether the notice may go out as an input of its own (waking an idle
    # member). A passed review must not wake its author (F_119).
    WAKES: ClassVar[bool] = False

    def __init__(
        self,
        *,
        team_backend: "TeamBackend | None",
        member_name: str | None,
    ) -> None:
        self._team_backend = team_backend
        self._member_name = member_name
        self._announced: dict[str, None] = {}
        self._session_ref: weakref.ref | None = None
        self._session_id: str | None = None
        self._persisted: list[str] | None = None
        # Claimed entries not yet written to any session state.
        self._pending: dict[str, None] = {}

    def _bind(self, session: Any) -> None:
        """Make ``session``'s stored baseline the current one, unless it is already bound."""
        bound = self._session_ref() if self._session_ref is not None else None
        if session is bound:
            return
        get_session_id = getattr(session, "get_session_id", None)
        session_id = get_session_id() if callable(get_session_id) else None
        carried = self._pending if session_id is not None and session_id == self._session_id else {}
        stored = _read_announced(session, self.STATE_KEY)
        self._session_ref = weakref.ref(session)
        self._session_id = session_id
        self._pending = dict(carried)
        self._announced = dict.fromkeys([*stored, *carried])
        self._compact()
        self._persisted = list(stored)

    async def claim(self, session: Any) -> ClaimedNotice | None:
        """Mark this member's not-yet-announced entries as announced and render them.

        Args:
            session: The member session the notice is for. ``None`` claims
                nothing: without its baseline, a claim could repeat a notice.

        Returns:
            The claimed notice (its ``text`` is the ``<team-event>`` block to
            deliver), or ``None`` when there is nothing new (or the tracker is
            unbound).
        """
        if session is None or self._team_backend is None or not self._member_name:
            return None
        task_manager = getattr(self._team_backend, "task_manager", None)
        if task_manager is None:
            return None
        rows = await self._candidates(task_manager)
        # From here on no await: binding, the check and the mark are one step.
        self._bind(session)
        fresh = [row for row in rows if self._entry(row) not in self._announced]
        if not fresh:
            return None
        entries = tuple(self._entry(row) for row in fresh)
        self._announced.update(dict.fromkeys(entries))
        self._pending.update(dict.fromkeys(entries))
        self._compact()
        return ClaimedNotice(text=self._render(fresh), entries=entries)

    def release(self, notice: ClaimedNotice) -> None:
        """Give ``notice``'s entries back, after its delivery failed."""
        for entry in notice.entries:
            self._announced.pop(entry, None)
            self._pending.pop(entry, None)

    async def persist(self, session: Any) -> None:
        """Write the baseline into ``session`` when it changed since the last write."""
        if session is None:
            return
        self._bind(session)
        current = list(self._announced)
        if current == self._persisted:
            return
        try:
            session.update_state({self.STATE_KEY: current})
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - never break a model call over a checkpoint write
            team_logger.warning(
                "[{}] failed to persist {}: {}",
                self._member_name or "?",
                self.STATE_KEY,
                exc,
            )
            return
        self._persisted = current
        self._pending.clear()

    async def announce(self, session: Any, send: Callable[[str], Awaitable[Any]]) -> bool:
        """Deliver the pending notice as an input of its own: claim, ``send``, persist.

        ``send`` should do the delivery and nothing else: whatever it raises
        gives the claim back. A cancelled delivery is given back too, since
        it may or may not have gone out — a repeated notice is cheaper than
        a lost one. A tracker whose notice must not wake the member
        (``WAKES`` false) claims and sends nothing; the next input carries it.

        Returns:
            Whether a notice was sent.
        """
        if not self.WAKES:
            return False
        notice = await self.claim(session)
        if notice is None:
            return False
        try:
            await send(notice.text)
        except BaseException:
            self.release(notice)
            raise
        await self.persist(session)
        return True

    def _compact(self) -> None:
        """Drop the entries ``_superseded`` says can never match again."""
        dropped = self._superseded(self._announced)
        if not dropped:
            return
        self._announced = {entry: None for entry in self._announced if entry not in dropped}
        self._pending = {entry: None for entry in self._pending if entry not in dropped}

    @staticmethod
    def _superseded(entries: Iterable[str]) -> set[str]:
        """Entries that can never match again (none by default)."""
        return set()

    async def _candidates(self, task_manager: Any) -> list[Any]:
        raise NotImplementedError

    def _entry(self, task: Any) -> str:
        raise NotImplementedError

    def _render(self, tasks: list[Any]) -> str:
        raise NotImplementedError


class TaskOutcomeTracker(_TaskNoticeTracker):
    """Tell a member, on its next input, which of its submitted tasks passed review.

    Under scheduled dispatch a passed review does not wake the author (F_119):
    it has nothing to act on, and waking it would only delay its retirement.
    The fact still reaches it, late — whatever wakes the member next (a start
    notice, a leader or user message) carries it.

    This is an *event*, not standing state, so it is folded into the admitted
    input itself and never into the ``team.context`` attachment (a
    current-state channel). The source of truth is the task table — the
    member's completed tasks that carry reviewers — and an entry is a task id.
    A task completed without review is never announced: the member completed
    it itself.

    The notice text follows the process-global runtime language (``i18n.t``),
    like the roster note.

    Args:
        team_backend: Backend whose task manager answers the board query.
            ``None`` disables the tracker.
        member_name: This member's semantic identifier.
    """

    STATE_KEY = TASK_OUTCOME_STATE_KEY

    async def _candidates(self, task_manager: Any) -> list[Any]:
        completed = await task_manager.get_tasks_by_assignee(self._member_name, status="completed")
        return [task for task in completed if task.reviewers()]

    def _entry(self, task: Any) -> str:
        return task.task_id

    def _render(self, tasks: list[Any]) -> str:
        lines = [t("team_context.task_verified_intro")]
        lines.extend(f"- {task.task_id} · {task.title or ''}" for task in tasks)
        return render_event(kind=TASK_VERIFIED_EVENT_KIND, body="\n".join(lines))


def _read_announced(session: Any, key: str = TASK_OUTCOME_STATE_KEY) -> list[str]:
    """Read the entries already announced to this member under ``key``."""
    state = session.get_state(key)
    if not isinstance(state, list):
        return []
    return [str(entry) for entry in state]


class TaskRevisionTracker(_TaskNoticeTracker):
    """Tell an autonomous member which of its working tasks were edited (F_129).

    The single source of the edit notice: a ``<team-event kind="task-revised">``
    naming each edited task, the revisions it missed and the edit notes, and
    asking it to re-read the task. The edit's ``TASK_UPDATED`` event only
    prompts an early claim (the member runtime's ``announce_task_revisions``);
    a member that was down when the leader edited is told on its next admitted
    input, since the edit still stands on the row as
    ``revision > observed_revision``.
    Scheduled dispatch has no use for it: the scheduler pushes the latest
    content as a durable mail.

    The notice does not count as seeing the revision — it carries no body.
    "Seen" stays the DB's ``observed_revision``; an entry is
    ``task_id@revision`` and only stops the same revision being announced
    twice, so only each task's newest entry is kept.

    Args:
        team_backend: Backend whose task manager answers the board query.
            ``None`` disables the tracker.
        member_name: This member's semantic identifier.
    """

    STATE_KEY = TASK_REVISION_STATE_KEY
    WAKES = True

    async def _candidates(self, task_manager: Any) -> list[Any]:
        return await task_manager.unseen_edits(self._member_name)

    @staticmethod
    def _superseded(entries: Iterable[str]) -> set[str]:
        """All but each task's newest revision: revisions only grow, so older ones never match again."""
        entries = list(entries)
        newest: dict[str, tuple[int, str]] = {}
        for entry in entries:
            task_id, _, revision = entry.rpartition("@")
            number = int(revision) if revision.isdigit() else -1
            if task_id not in newest or number > newest[task_id][0]:
                newest[task_id] = (number, entry)
        keep = {entry for _number, entry in newest.values()}
        return {entry for entry in entries if entry not in keep}

    def _entry(self, task: Any) -> str:
        return f"{task.task_id}@{task.revision}"

    def _render(self, tasks: list[Any]) -> str:
        from openjiuwen.agent_teams.message_template import change_notes_lines

        lines = [t("team_context.task_revised_intro")]
        for task in tasks:
            lines.append(f"- {task.task_id} · {task.title or ''} · r{task.observed_revision or 0} → r{task.revision}")
            lines.extend(f"  {line}" for line in change_notes_lines(task))
        return render_event(kind=TASK_REVISED_EVENT_KIND, body="\n".join(lines))


def build_task_event_tracker(
    dispatch_mode: str,
    *,
    team_backend: "TeamBackend | None",
    member_name: str | None,
) -> "TaskOutcomeTracker | TaskRevisionTracker | None":
    """The next-input task notice a non-leader member needs under ``dispatch_mode``.

    Scheduled members are told late about passed reviews (F_119); autonomous
    members are told late about edits they missed (F_129). Each mode needs
    exactly one; the other mode covers that case on its own channel.
    """
    if team_backend is None:
        return None
    if dispatch_mode == "scheduled":
        return TaskOutcomeTracker(team_backend=team_backend, member_name=member_name)
    return TaskRevisionTracker(team_backend=team_backend, member_name=member_name)


__all__ = [
    "ClaimedNotice",
    "ROSTER_CHANGE_EVENT_KIND",
    "ROSTER_EVENT_KIND",
    "ROSTER_NOTE_KIND",
    "TASK_OUTCOME_STATE_KEY",
    "TASK_REVISED_EVENT_KIND",
    "TASK_REVISION_STATE_KEY",
    "TASK_VERIFIED_EVENT_KIND",
    "TEAM_CONTEXT_STATE_KEY",
    "TaskOutcomeTracker",
    "TaskRevisionTracker",
    "TeamContextTracker",
    "build_task_event_tracker",
]
