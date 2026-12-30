# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team-scoped Skill rail: one physical library, per-member visibility.

Skills exist exactly once on disk, in the library returned by
``openjiuwen.agent_teams.paths.global_skills_dir``. A team member owns no Skill
directory, no symlink view and no sandbox copy of it; what it may see is
declared in ``skills-visibility.json`` at its own workspace root, composed with
the team-wide document (see ``openjiuwen.agent_teams.skill.visibility``).

:class:`TeamSkillUseRail` is the team's own subclass of the shared
``SkillUseRail``. It changes three things and inherits everything else:

- visibility is applied *before* the base filter-before-load scan, so a grant
  written mid-session is eligible for loading on the next ``_prepare_skills``;
- the allow / deny sets are recomputed again on every filter pass, snapshot
  signature build, and ``get_skills_for_session`` call, so a grant or revoke
  from another process lands without rebuilding the agent;
- the snapshot signature carries the composed decision itself, so a change of
  grants forces a prompt rebuild even when nothing under the library moved.

Empty allow keeps its inherited meaning: "do not filter", i.e. inherit the whole
library. Deny always wins over allow.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import json

from openjiuwen.harness.skills.library_state import collect_disabled_skills
from openjiuwen.agent_teams.skill.visibility import (
    SCOPE_MEMBER,
    SkillVisibilityProvider,
    bootstrap_skill_visibility,
    build_skill_visibility_provider,
)
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, ToolMessage
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail, get_current_skill_name
from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.skill.request_scope import DELIBERATIVE_DELIVERY_SKILL, current_selected

# Provenance recorded in a member declaration seeded from the team blueprint.
# Decisions read the document's ``authority`` field, never this string.
MEMBER_BOOTSTRAP_SOURCE = "config:agents.skills"

# Filler timestamp for the synthetic allow / deny entries appended to the
# snapshot signature. The signature is a tuple of ``(token, mtime)`` pairs used
# only for equality comparison, and a grant carries no mtime of its own.
_VISIBILITY_SIGNATURE_MTIME = 0.0


class TeamSkillUseRail(SkillUseRail):
    """SkillUseRail narrowed by the member's and the team's visibility documents.

    The rail always scans the one shared Skill library. Which of the Skills it
    finds there reach the model is decided by a
    :class:`~openjiuwen.agent_teams.skill.visibility.SkillVisibilityProvider`,
    re-read on every refresh rather than frozen at construction.
    """

    def __init__(
        self,
        *,
        skills_dir: str | list[str],
        visibility_provider: SkillVisibilityProvider,
        skill_mode: str = "all",
        include_tools: bool = True,
        team_name: str = "",
        is_leader: bool = False,
    ) -> None:
        """Initialize the team Skill rail.

        Args:
            skills_dir: The shared Skill library root (or roots).
            visibility_provider: Recomputes ``(enabled, disabled)`` from the
                member and team visibility declarations.
            skill_mode: ``all`` (list every visible Skill in the system prompt)
                or ``auto_list``; same meaning as on the base rail.
            include_tools: Whether the rail registers its own read_file / bash
                fallback tools. Off when a system-operation rail already owns
                them, otherwise every build logs duplicate-ability warnings.
        """
        super().__init__(
            skills_dir=skills_dir,
            skill_mode=skill_mode,
            include_tools=include_tools,
        )
        self.visibility_provider = visibility_provider
        self.team_name = team_name
        self._is_leader = is_leader
        self._explicit_prompt = None
        # Until the first successful provider read, empty allow must NOT mean
        # "whole library" (base-rail semantics) — that would leak Skills on a
        # first-read failure. See ``_visibility_ready``.
        self._visibility_ready = False
        # Seed the sets before the first refresh so an early call to
        # ``get_skills_for_session`` already sees the member's real view.
        self._apply_visibility()

    def _apply_visibility(self) -> None:
        """Recompute the allow / deny sets from the visibility provider.

        After a successful read, a failing provider keeps the last known-good
        sets. Before any successful read, failure stays fail-closed (no Skill
        visible): falling back to base-rail "empty allow = unrestricted" would
        leak the whole library across members.
        """
        try:
            enabled, disabled = self.visibility_provider()
        except Exception as exc:  # noqa: BLE001 - a broken declaration must not stop the member
            if self._visibility_ready:
                team_logger.warning(
                    "Skill visibility provider failed ({}); keeping the previous allow/deny sets",
                    exc,
                )
            else:
                team_logger.warning(
                    "Skill visibility provider failed on first read ({}); "
                    "fail-closed until a successful refresh",
                    exc,
                )
            return
        self.enabled_skills = set(enabled)
        selected = current_selected(self.team_name, get_session_id())
        self.disabled_skills = set(disabled) | (self._explicit_only_names() - selected)
        self._visibility_ready = True

    def _explicit_only_names(self) -> set[str]:
        names: set[str] = set()
        for root in self.normalize_skill_dirs(self.skills_dir):
            try:
                names.update(
                    item.name for item in root.iterdir()
                    if item.is_dir() and (
                        item.name == DELIBERATIVE_DELIVERY_SKILL or (item / "TEAM_EXPLICIT_ONLY").is_file()
                    )
                )
            except FileNotFoundError:
                continue
            except OSError as exc:
                team_logger.warning("Unable to inspect explicit team skills in {}: {}", root, exc)
        return names

    def _is_skill_name_visible(self, skill_name: str) -> bool:
        """Return whether one Skill name survives the current allow / deny sets.

        Args:
            skill_name: Skill name, which is also its directory name.

        Returns:
            True when the member may see the Skill. An empty allow set means
            "no allow filtering" **only after** a successful visibility read;
            deny always wins.
        """
        if not self._visibility_ready:
            return False
        if self.enabled_skills and skill_name not in self.enabled_skills:
            return False
        return skill_name not in self.disabled_skills

    async def _prepare_skills(self) -> None:
        """Refresh visibility before the base filter-before-load scan.

        The base ``_prepare_skills`` uses ``enabled_skills`` while discovering
        directories, then runs ``_filter_skills``. Applying visibility only
        inside ``_filter_skills`` is too late for mid-session grants: the new
        name was never loaded, so the rebuilt prompt has nothing to show.
        """
        self._apply_visibility()
        await super()._prepare_skills()

    def _filter_skills(self, skills: list[Skill]) -> list[Skill]:
        """Apply the freshly composed visibility before the inherited filter."""
        self._apply_visibility()
        # Base SkillUseRail treats empty allow as unrestricted; before the
        # first successful provider read we must not fall through to that.
        if not self._visibility_ready:
            return []
        return super()._filter_skills(skills)

    def _build_library_snapshot_signature(self) -> list[tuple[str, float]]:
        """Scan every Skill directory under ``skills_dir``, ignoring allow/deny.

        ``SkillUseRail._build_skills_snapshot_signature`` now mirrors
        filter-before-load and skips names outside ``enabled_skills``. That is
        wrong for the team rail: empty allow means inherit-all, so a newly
        installed Skill must move the signature even when the grant sets did
        not change. Scanning here keeps the library half of the signature as
        the full physical inventory.
        """
        entries: list[tuple[str, float]] = []
        for root in self.normalize_skill_dirs(self.skills_dir):
            if not root.exists() or not root.is_dir():
                continue
            for item in sorted(root.iterdir(), key=lambda p: p.name):
                if not item.is_dir():
                    continue
                skill_md_path = item / "SKILL.md"
                if not skill_md_path.exists():
                    continue
                if item.name in self.disabled_skills and (
                    item.name == DELIBERATIVE_DELIVERY_SKILL or (item / "TEAM_EXPLICIT_ONLY").is_file()
                ):
                    continue
                if self._is_plain_skill_directory(item):
                    key = str(item)
                else:
                    key = str(item.resolve())
                entries.append((key, skill_md_path.stat().st_mtime))
        return entries

    def _build_skills_snapshot_signature(self) -> tuple[tuple[str, float], ...]:
        """Extend the full-library snapshot with the composed visibility decision.

        The library half tracks every Skill directory and SKILL.md mtime (not
        the allow-filtered subset the base rail may walk). Appending the
        composed allow / deny sets makes a grant change force a prompt rebuild
        even when nothing under the library moved.
        """
        self._apply_visibility()
        entries = self._build_library_snapshot_signature()
        entries.extend(
            (f"skill-visibility.allow:{name}", _VISIBILITY_SIGNATURE_MTIME)
            for name in sorted(self.enabled_skills)
        )
        entries.extend(
            (f"skill-visibility.deny:{name}", _VISIBILITY_SIGNATURE_MTIME)
            for name in sorted(self.disabled_skills)
        )
        return tuple(entries)

    def get_skills_for_session(self, session: Any = None) -> list[Skill]:
        """Return the session's Skill view, re-checked against current grants.

        This is the path the ``skill`` and ``list_skill`` tools resolve a name
        through, and the session baseline is persisted state: without this
        re-check a revoked Skill would stay invokable until the session ended.
        The system prompt keeps quoting the unfiltered baseline for cache
        stability; the runtime attachment already announces the removal.

        Args:
            session: The session whose baseline is being resolved, or None.

        Returns:
            The visible subset of the merged baseline / current Skill view.
        """
        # Re-read declarations here: tool lookup can land after an external
        # revoke without another ``_prepare_skills`` in between.
        self._apply_visibility()
        merged = super().get_skills_for_session(session)
        return [skill for skill in merged if self._is_skill_name_visible(skill.name)]

    def _load_session_baseline(self, session: Any) -> list[Skill]:
        baseline = super()._load_session_baseline(session)
        self._apply_visibility()
        explicit_only = self._explicit_only_names()
        return [
            skill for skill in baseline
            if skill.name not in explicit_only or self._is_skill_name_visible(skill.name)
        ]

    async def before_model_call(self, ctx: Any) -> None:
        await super().before_model_call(ctx)
        explicit_only = self._explicit_only_names()
        selected = current_selected(self.team_name, get_session_id())
        session = getattr(ctx, "session", None)
        get_state = getattr(session, "get_state", None)
        update_state = getattr(session, "update_state", None)
        history_key = "team_explicit_skill_history"
        remembered = get_state(history_key) if callable(get_state) else None
        remembered = set(remembered) if isinstance(remembered, list) else set()
        loaded = get_current_skill_name(session=session)
        if loaded in selected and loaded in explicit_only and callable(update_state):
            remembered.add(loaded)
            update_state({history_key: sorted(remembered)})
        hidden = (explicit_only | remembered) - selected
        if hidden:
            ctx.extra["team_explicit_skill_message_filter"] = (
                lambda messages: self._filter_explicit_skill_history(messages, hidden)
            )
        else:
            ctx.extra.pop("team_explicit_skill_message_filter", None)

        from openjiuwen.agent_teams.skill.request_scope import get_active_scope
        from openjiuwen.agent_teams.delivery.validator_contract import instructions

        scope = get_active_scope(self.team_name, get_session_id())
        protected = scope and (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get("independent_review")
        if (self._is_leader and DELIBERATIVE_DELIVERY_SKILL in selected) or protected:
            # Model input only. Never persist the body in conversation history.
            previous = ctx.extra.get("team_explicit_skill_message_filter")
            try:
                body = ""
                if self._is_leader:
                    body = await self._load_requested_delivery(session)
                    # Loading records the marker after the original scope snapshot.
                    scope = get_active_scope(self.team_name, get_session_id())
                    protected = scope and (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get(
                        "independent_review"
                    )
                if protected:
                    evidence_review = bool(scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL).get("evidence_review"))
                    body = (body + "\n\n" + instructions(evidence_review=evidence_review)).strip()
            except Exception as exc:
                # Some rail runners log hook errors and continue. Enforce failure
                # at the final model boundary too, before any unprotected turn.
                reason = f"Explicit deliberative-delivery load failed: {exc}"

                def reject(messages):
                    raise RuntimeError(reason)

                ctx.extra["team_explicit_skill_message_filter"] = reject
                raise RuntimeError(reason) from exc

            def inject(messages):
                from openjiuwen.core.foundation.llm.schema.message import SystemMessage

                items = list(previous(messages) if previous else messages)
                if items and isinstance(items[0], SystemMessage) and isinstance(items[0].content, str):
                    items[0] = items[0].model_copy(update={"content": items[0].content + "\n\n" + body})
                else:
                    items.insert(0, SystemMessage(content=body))
                return items

            ctx.extra["team_explicit_skill_message_filter"] = inject
        else:
            self._explicit_prompt = None

    async def _load_requested_delivery(self, session: Any) -> str:
        import hashlib
        from openjiuwen.agent_teams.skill.request_scope import get_active_scope, record_loaded_skill
        from openjiuwen.harness.tools.skills.skill_tool import SkillTool

        name = DELIBERATIVE_DELIVERY_SKILL
        sid = get_session_id()
        scope = get_active_scope(self.team_name, sid)
        if not scope or name not in scope.selected:
            raise RuntimeError("request scope missing")
        if not any(skill.name == name for skill in self.get_skills_for_session(session)):
            raise RuntimeError("Skill missing or not granted to leader")
        if self._explicit_prompt and self._explicit_prompt[0] == scope.request_token:
            return self._explicit_prompt[1]
        tool = SkillTool(operation=self.sys_operation, get_skills=self.get_skills_for_session)
        result = await tool.invoke({"skill_name": name}, session=session)
        if not result.success:
            raise RuntimeError(result.error)
        content = result.data["skill_content"]
        directory = result.data["skill_directory"]
        if not content.strip():
            raise RuntimeError("empty SKILL.md")
        record_loaded_skill(name, content=content, skill_directory=directory,
                            team_name=self.team_name, session_id=sid)
        active = get_active_scope(self.team_name, sid)
        digest = hashlib.sha256(content.encode()).hexdigest()
        if (not active or active.request_token != scope.request_token
                or (active.loaded_skill(name) or {}).get("digest") != digest):
            raise RuntimeError("request or Skill changed during load")
        body = f"Explicitly requested Skill /{name} (already loaded). Directory: {directory}\n{content}"
        self._explicit_prompt = (scope.request_token, body)
        team_logger.info("Preloaded explicit Skill {} team={} sha256={}", name, self.team_name, digest)
        return body

    @staticmethod
    def _filter_explicit_skill_history(messages: list[Any], hidden: set[str]) -> list[Any]:
        hidden_calls: dict[str, bool] = {}
        filtered: list[Any] = []
        for message in messages:
            if isinstance(message, AssistantMessage):
                for call in message.tool_calls or ():
                    if not call.id:
                        continue
                    is_hidden = False
                    if call.name == "skill_tool":
                        try:
                            if isinstance(call.arguments, dict):
                                arguments = call.arguments
                            else:
                                arguments = json.loads(call.arguments)
                            is_hidden = isinstance(arguments, dict) and arguments.get("skill_name") in hidden
                        except (TypeError, ValueError):
                            pass
                    hidden_calls[call.id] = is_hidden
            if isinstance(message, ToolMessage) and hidden_calls.get(message.tool_call_id):
                message = message.model_copy(
                    update={"content": "[Skill instructions were used in a previous request.]"},
                )
            filtered.append(message)
        return filtered


def global_disabled_skills(skills_dir: list[str]) -> list[str]:
    """Return the Skill names switched off globally in the shared library.

    The library-wide on/off switch lives in ``skills_state.json`` next to the
    Skills themselves and is written by the marketplace / install flow, not by
    any team. It is read through the team package's own reader
    (:func:`openjiuwen.harness.skills.library_state.collect_disabled_skills`)
    rather than through another layer's private helper, so a refactor there
    cannot break the team rail silently.

    Args:
        skills_dir: The Skill library roots to inspect.

    Returns:
        Sorted Skill names whose stored config says ``enabled: false``.
    """
    return collect_disabled_skills(list(skills_dir))


def create_team_skill_use_rail(
    *,
    is_leader: bool = False,
    member_name: str,
    team_name: str,
    member_visibility_path: str | Path,
    team_visibility_path: str | Path | None,
    skills_dir: list[str],
    bootstrap_allow: list[str],
    skill_mode: str = "all",
    include_tools: bool = False,
) -> TeamSkillUseRail:
    """Seed the member declaration and build the rail over the shared library.

    This is the *only* writer of a member's seed declaration. Every assembly
    path — the team ``AgentConfigurator``, the swarmflow worker backend and an
    embedder that declares ``core.team.skill_use`` in its own catalogue —
    reaches the member's Skill rail through here, so the seed is written once
    per build, by the component that also consumes the document. An embedder
    must not seed the same file from a second provider of its own: the two
    writers would contend for the same lock and their skip rules would drift.

    Seeding follows :func:`bootstrap_skill_visibility`: same-rank ``config:…``
    seeds refresh ``allow`` from the latest blueprint while preserving any
    stored ``deny``. A document with higher authority
    (:data:`~openjiuwen.agent_teams.skill.visibility.AUTHORITY_EXPLICIT` /
    migration) is left untouched, so an operator or migration grant is never
    rolled back by a stale config value. An empty allow-list seeds an
    unrestricted document, which lets a member with no configured Skills pick
    up newly installed ones without any metadata change.

    A seeding failure is logged and swallowed: a missing declaration reads back
    as "no restriction", which beats refusing to start the member.

    Args:
        member_name: Member identity; also the declaration's entity id.
        team_name: Team identity; the team declaration's entity id.
        member_visibility_path: Declaration path at the member workspace root.
        team_visibility_path: Declaration path at the team workspace root, or
            None when the team has no shared workspace.
        skills_dir: The shared Skill library roots.
        bootstrap_allow: Seed allow-list from the blueprint.
        skill_mode: ``all`` or ``auto_list``.
        include_tools: Whether the rail registers its read_file / bash fallback.

    Returns:
        A configured :class:`TeamSkillUseRail`.
    """
    try:
        bootstrap_skill_visibility(
            member_visibility_path,
            scope=SCOPE_MEMBER,
            entity_id=member_name,
            allow=bootstrap_allow,
            bootstrapped_from=MEMBER_BOOTSTRAP_SOURCE,
        )
    except Exception as exc:  # noqa: BLE001 - seeding must not stop the member
        # Lock timeouts, JSON/parse errors, and OS errors are all swallowed:
        # a missing declaration reads back as unrestricted at runtime, which
        # beats refusing to start the member (see docstring above). Log loudly:
        # on a shared high-sensitivity library this is an authorization widening.
        team_logger.error(
            "Failed to seed Skill visibility for member {} at {} ({}); "
            "member will inherit the whole library until a declaration exists",
            member_name,
            member_visibility_path,
            exc,
        )

    provider = build_skill_visibility_provider(
        member_path=member_visibility_path,
        member_id=member_name,
        team_path=team_visibility_path,
        team_id=team_name,
        global_disabled_loader=lambda: global_disabled_skills(skills_dir),
    )
    return TeamSkillUseRail(
        is_leader=is_leader,
        skills_dir=skills_dir,
        visibility_provider=provider,
        skill_mode=skill_mode,
        include_tools=include_tools,
        team_name=team_name,
    )


__all__ = [
    "MEMBER_BOOTSTRAP_SOURCE",
    "TeamSkillUseRail",
    "create_team_skill_use_rail",
    "global_disabled_skills",
]
