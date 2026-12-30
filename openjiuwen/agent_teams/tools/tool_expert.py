# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Leader tools over the installed experts: browse them, spawn one as a teammate.

* ``view_experts`` — single experts (``agent_template`` packages);
* ``view_expert_groups`` — AgentGroups, with their member roster on ``get``;
* ``spawn_expert`` — register a teammate that runs as an expert template.

The host only locates packages (``ExpertCatalog``); every manifest is parsed
here through agent-core: browsing reads cards only, spawning loads the full
package. Package reads run in a worker thread, never on the event loop. The
tools are wired only when the host injected a catalog.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable
from collections.abc import Awaitable

from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.experts.agent_group import (
    LEADER_MEMBER,
    AgentGroupCard,
    AgentGroupMemberCard,
    aload_agent_group_package,
    read_agent_group_card,
)
from openjiuwen.agent_teams.experts.bound_group import BoundAgentGroup
from openjiuwen.agent_teams.experts.catalog import ExpertCatalog, ExpertRef, PackageLocation
from openjiuwen.agent_teams.experts.template_member import render_template_persona, template_snapshot
from openjiuwen.agent_teams.tools.locales import Translator
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.agent_teams.tools.tool_base import TeamTool
from openjiuwen.agent_teams.tools.tool_member import (
    _optional_text,
    _SpawnToolBase,
    check_model_selectable,
    external_cli_option_properties,
    model_name_description,
    register_external_cli_member,
    register_teammate,
    validate_member_name,
)
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.context_engine.processor.forked.compressor.recall.bm25 import BM25Index
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.harness.resources import (
    AgentTemplateCard,
    aload_agent_template_package,
    read_agent_template_card,
)
from openjiuwen.harness.tools.base_tool import ToolOutput

if TYPE_CHECKING:
    from openjiuwen.agent_teams.models.allocator import Allocation
    from openjiuwen.agent_teams.schema.team import ExternalCliAgentSpec
    from openjiuwen.agent_teams.tools.member_options import MemberAgentTemplate
    from openjiuwen.harness.schema.extension_spec import AgentTemplateSpec

_MANIFEST = "manifest.json"

#: ``view_experts(group=...)`` value that leaves every AgentGroup and browses the single experts.
STANDALONE_EXPERTS = "*"

#: Description slot of ``view_experts`` that documents the bound-group default scope.
_BOUND_SCOPE_SLOT = "view_experts_bound_scope"

#: Field weights of the ``list`` search documents (see ``_search_document``).
_NAME_WEIGHT = 3
_DISPLAY_NAME_WEIGHT = 3
_TAG_WEIGHT = 2
_TEXT_WEIGHT = 1


def _first_line(text: str) -> str:
    """First non-empty line, for one-row listings."""
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _localized_values(value: Any) -> list[str]:
    """Every language's text of a card field (str, i18n dict, or a sequence of either)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [str(text) for text in value.values()]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _localized_values(item)]
    return []


def _search_document(weighted_fields: list[tuple[Any, int]]) -> str:
    """Join each field's text (all languages) repeated by its weight.

    BM25 term frequency grows with repetition, so repeating a field N times
    weighs it N times.
    """
    parts: list[str] = []
    for value, weight in weighted_fields:
        text = " ".join(_localized_values(value))
        if text:
            parts.extend([text] * weight)
    return " ".join(parts)


def _expert_document(name: str, card: AgentTemplateCard) -> str:
    """Weighted ``list`` search document of one single expert."""
    return _search_document(
        [
            (name, _NAME_WEIGHT),
            (card.display_name, _DISPLAY_NAME_WEIGHT),
            (card.tags, _TAG_WEIGHT),
            (card.category, _TEXT_WEIGHT),
            (card.description, _TEXT_WEIGHT),
            (card.display_description, _TEXT_WEIGHT),
        ]
    )


def _group_document(name: str, card: AgentGroupCard) -> str:
    """Weighted ``list`` search document of one AgentGroup, members included.

    Spawnable members contribute their names and texts so a group is found by
    the experts it contains; the leader is not spawnable and adds nothing.
    """
    fields: list[tuple[Any, int]] = [
        (name, _NAME_WEIGHT),
        (card.display_name, _DISPLAY_NAME_WEIGHT),
        (card.tags, _TAG_WEIGHT),
        (list(card.capabilities), _TEXT_WEIGHT),
        (card.category, _TEXT_WEIGHT),
        (card.description, _TEXT_WEIGHT),
        (card.display_description, _TEXT_WEIGHT),
    ]
    for member in card.members:
        if member.is_leader:
            continue
        fields.extend(
            [
                (member.name, _TEXT_WEIGHT),
                (member.card.display_name, _TEXT_WEIGHT),
                (member.card.description, _TEXT_WEIGHT),
                (member.card.display_description, _TEXT_WEIGHT),
            ]
        )
    return _search_document(fields)


def _rank_by_query(query: str | None, names: list[str], documents: list[str]) -> list[int]:
    """Indices of the entries matching ``query``, most relevant first.

    An entry matches when its name equals the query (case-insensitive), when
    its document shares a BM25 token with the query, or when the query is a
    substring of its document — BM25 matches whole tokens only, and the
    substring rule keeps prefix queries such as ``fin`` working. Exact names
    lead, then descending BM25 score (substring-only hits score 0); ties keep
    the catalog order.

    Args:
        query: The stripped user query, or ``None`` to keep every entry.
        names: Package or group name of each entry.
        documents: Weighted search document of each entry, aligned with ``names``.

    Returns:
        The matching entry indices in relevance order.
    """
    if not query:
        return list(range(len(names)))
    needle = query.casefold()
    scores = BM25Index.build(documents).scores(needle)
    ranked: list[tuple[bool, float, int]] = []
    for index, (name, document, score) in enumerate(zip(names, documents, scores)):
        exact = name.casefold() == needle
        if exact or score > 0 or needle in document.casefold():
            ranked.append((not exact, -score, index))
    ranked.sort()
    return [entry[2] for entry in ranked]


def _runtime_label(card: AgentTemplateCard) -> str:
    """``native`` or the external runtime provider name."""
    if card.runtime == "native":
        return "native"
    return card.runtime_provider or "external"


async def _read_cards(
    locations: list[PackageLocation],
    reader: Callable[[PackageLocation], Any],
    *,
    kind: str,
) -> list[tuple[PackageLocation, Any]]:
    """Read every card concurrently; a package whose card cannot be read is skipped with a warning."""
    results = await asyncio.gather(*(reader(location) for location in locations), return_exceptions=True)
    cards: list[tuple[PackageLocation, Any]] = []
    for location, result in zip(locations, results):
        if isinstance(result, BaseException):
            team_logger.warning(
                "[expert] skip unreadable {} {!r} at {}: {}", kind, location.name, location.path, result
            )
            continue
        cards.append((location, result))
    return cards


async def _expert_card(location: PackageLocation) -> AgentTemplateCard:
    return await read_agent_template_card(location.path / _MANIFEST)


async def _group_card(location: PackageLocation) -> AgentGroupCard:
    return await read_agent_group_card(location.path)


def _expert_detail(name: str, card: AgentTemplateCard, language: str, *, source: str | None) -> dict[str, Any]:
    """Every card field of one expert, rendered in ``language``."""
    detail: dict[str, Any] = {
        "name": name,
        "display_name": card.display_label(language) or name,
        "description": card.description,
        "display_description": card.display_text(language),
        "category": card.category,
        "tags": list(card.tag_labels(language)),
        "version": card.version,
        "runtime": _runtime_label(card),
        "skills": list(card.skills),
    }
    if source is not None:
        detail["source"] = source
    return detail


def _render_expert_detail(detail: dict[str, Any], *, header: str) -> str:
    lines = [header]
    for key in ("name", "display_name", "source", "category", "version", "runtime"):
        if detail.get(key):
            lines.append(f"{key}: {detail[key]}")
    if detail.get("tags"):
        lines.append(f"tags: {', '.join(detail['tags'])}")
    if detail.get("skills"):
        lines.append(f"skills: {', '.join(detail['skills'])}")
    lines.append(f"description: {detail.get('description') or ''}")
    if detail.get("display_description") and detail["display_description"] != detail.get("description"):
        lines.append(f"display_description: {detail['display_description']}")
    return "\n".join(lines)


async def _read_installed_group(catalog: ExpertCatalog, name: str) -> tuple[PackageLocation, AgentGroupCard]:
    """Locate and read one installed AgentGroup card.

    Raises:
        ValueError: The group is not installed or its card cannot be read; the
            message is the model-facing reason.
    """
    try:
        location = await catalog.locate_group(name)
    except ValueError:
        installed = [item.name for item in await catalog.list_group_packages()]
        raise ValueError(
            f"Expert group '{name}' is not installed (installed: {', '.join(installed) or '<none>'})"
        ) from None
    try:
        card = await _group_card(location)
    except ValueError as exc:
        team_logger.warning("[expert] unreadable expert group {!r} at {}: {}", name, location.path, exc)
        raise ValueError(f"Expert group '{name}' cannot be read: {exc}") from exc
    return location, card


def _is_predefined_member(group: str, member: str, bound_group: BoundAgentGroup | None) -> bool:
    """Whether ``group/member`` is a predefined member of this team's bound AgentGroup."""
    return bound_group is not None and bound_group.name == group and bound_group.member(member) is not None


def _group_member_detail(
    location: PackageLocation,
    entry: AgentGroupMemberCard,
    language: str,
    *,
    bound_group: BoundAgentGroup | None,
    declared_cli_kinds: frozenset[str],
) -> dict[str, Any]:
    """Every card field of one AgentGroup member plus its group / spawnable / predefined flags."""
    detail = _expert_detail(entry.name, entry.card, language, source=None)
    detail.update(
        {
            "group": location.name,
            "display_name": entry.display_label(language),
            "spawnable": _is_spawnable(entry, declared_cli_kinds),
            "predefined": _is_predefined_member(location.name, entry.name, bound_group),
        }
    )
    return detail


def _render_group_member_detail(member: dict[str, Any]) -> str:
    text = _render_expert_detail(member, header=f"Expert group member {member['group']}/{member['name']}:")
    text += f"\nspawnable: {str(member['spawnable']).lower()}"
    if member["predefined"]:
        text += (
            f"\nThis team already has the predefined member '{member['name']}'; "
            "spawn_expert creates another instance of the same expert under a new member_name."
        )
    return text


def _missing_member_error(name: str, location: PackageLocation, card: AgentGroupCard) -> str:
    names = ", ".join(item.name for item in card.members)
    return f"Member '{name}' is not in expert group '{location.name}' (members: {names})"


def _is_spawnable(member: AgentGroupMemberCard, declared_cli_kinds: frozenset[str]) -> bool:
    """Whether ``spawn_expert`` can run this member: native, or an external runtime the team declared."""
    from openjiuwen.agent_teams.external.manifest import cli_agent_for_provider

    if member.is_leader:
        return False
    if member.card.runtime == "native":
        return True
    return cli_agent_for_provider(member.card.runtime_provider) in declared_cli_kinds


class ViewExpertsTool(TeamTool):
    """List / inspect the single experts (``agent_template`` packages) installed on this machine."""

    def __init__(
        self,
        catalog: ExpertCatalog,
        t: Translator,
        *,
        language: str,
        bound_group: BoundAgentGroup | None = None,
        dispatch_mode: str = "autonomous",
        declared_cli_kinds: frozenset[str] = frozenset(),
    ):
        """Build the view_experts tool.

        Args:
            catalog: Host catalog that locates the installed packages.
            t: Locale-bound translator.
            language: Language the card texts are rendered in.
            bound_group: The AgentGroup this team was assembled from, if any.
            dispatch_mode: The team's dispatch mode. Under ``scheduled`` with a
                bound group, a call without ``group`` is scoped to that group;
                the description slot documenting it is gated on the same signal.
            declared_cli_kinds: External CLI kinds this team declared (the
                ``spawnable`` flag of external-runtime group members).
        """
        scoped = dispatch_mode == "scheduled" and bound_group is not None
        super().__init__(
            ToolCard(
                id="team.view_experts",
                name="view_experts",
                description=t("view_experts", omit=None if scoped else frozenset({_BOUND_SCOPE_SLOT})),
            )
        )
        self._catalog = catalog
        self._language = language
        self._bound_group = bound_group
        self._declared_cli_kinds = declared_cli_kinds
        self._default_group = bound_group.name if scoped else None
        self.card.input_params = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "get"],
                    "default": "list",
                    "description": t("view_experts", "action"),
                },
                "query": {"type": "string", "description": t("view_experts", "query")},
                "group": {"type": "string", "description": t("view_experts", "group")},
                "name": {"type": "string", "description": t("view_experts", "name")},
            },
            "required": [],
        }

    def _scope(self, group: str | None) -> str | None:
        """The AgentGroup a call browses, or ``None`` for the single experts.

        ``group="*"`` always means the single experts; an omitted ``group``
        falls back to the bound group when this team scopes to it.
        """
        if group == STANDALONE_EXPERTS:
            return None
        return group or self._default_group

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        action = inputs.get("action") or "list"
        group = self._scope(_optional_text(inputs.get("group")))
        try:
            if action == "list":
                query = _optional_text(inputs.get("query"))
                return await (self._list(query) if group is None else self._list_group(group, query))
            if action == "get":
                name = _optional_text(inputs.get("name"))
                return await (self._get(name) if group is None else self._get_group_member(group, name))
        except Exception as exc:
            team_logger.error("view_experts failed: {}", exc)
            return ToolOutput(success=False, error=f"Internal error: {exc}")
        return ToolOutput(success=False, error=f"Unknown action '{action}'; expected 'list' or 'get'")

    async def _list_group(self, group: str, query: str | None) -> ToolOutput:
        try:
            location, card = await _read_installed_group(self._catalog, group)
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))
        members = [entry for entry in card.members if not entry.is_leader]
        order = _rank_by_query(
            query,
            [entry.name for entry in members],
            [_expert_document(entry.name, entry.card) for entry in members],
        )
        ranked = [members[index] for index in order]
        language = self._language
        items = [
            {
                "name": entry.name,
                "display_name": entry.display_label(language),
                "category": entry.card.category,
                "runtime": _runtime_label(entry.card),
                "description": _first_line(entry.card.display_text(language)),
                "spawnable": _is_spawnable(entry, self._declared_cli_kinds),
                "predefined": _is_predefined_member(location.name, entry.name, self._bound_group),
            }
            for entry in ranked
        ]
        bound = self._bound_group is not None and self._bound_group.name == location.name
        return ToolOutput(
            success=True,
            data={"action": "list", "query": query, "group": location.name, "bound": bound, "experts": items},
        )

    async def _get_group_member(self, group: str, name: str | None) -> ToolOutput:
        if name is None:
            return ToolOutput(success=False, error="'name' is required for action 'get'")
        try:
            location, card = await _read_installed_group(self._catalog, group)
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))
        entry = card.member(name)
        if entry is None:
            error = _missing_member_error(name, location, card)
            if group == self._default_group:
                error += f"; pass group='{STANDALONE_EXPERTS}' to view a single expert outside the group"
            return ToolOutput(success=False, error=error)
        detail = _group_member_detail(
            location,
            entry,
            self._language,
            bound_group=self._bound_group,
            declared_cli_kinds=self._declared_cli_kinds,
        )
        return ToolOutput(success=True, data={"action": "get", "member": detail})

    async def _list(self, query: str | None) -> ToolOutput:
        cards = await _read_cards(await self._catalog.list_expert_packages(), _expert_card, kind="expert")
        order = _rank_by_query(
            query,
            [location.name for location, _ in cards],
            [_expert_document(location.name, card) for location, card in cards],
        )
        ranked = [cards[index] for index in order]
        language = self._language
        items = [
            {
                "name": location.name,
                "display_name": card.display_label(language) or location.name,
                "category": card.category,
                "runtime": _runtime_label(card),
                "description": _first_line(card.display_text(language)),
            }
            for location, card in ranked
        ]
        return ToolOutput(success=True, data={"action": "list", "query": query, "group": None, "experts": items})

    async def _get(self, name: str | None) -> ToolOutput:
        if name is None:
            return ToolOutput(success=False, error="'name' is required for action 'get'")
        try:
            location = await self._catalog.locate_expert(name)
        except ValueError:
            installed = [item.name for item in await self._catalog.list_expert_packages()]
            return ToolOutput(
                success=False,
                error=f"Expert '{name}' is not installed (installed: {', '.join(installed) or '<none>'})",
            )
        try:
            card = await _expert_card(location)
        except ValueError as exc:
            team_logger.warning("[expert] unreadable expert {!r} at {}: {}", name, location.path, exc)
            return ToolOutput(success=False, error=f"Expert '{name}' cannot be read: {exc}")
        detail = _expert_detail(location.name, card, self._language, source=location.source)
        return ToolOutput(success=True, data={"action": "get", "expert": detail})

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to view experts"
        data = output.data
        if data["action"] == "get" and "member" in data:
            return _render_group_member_detail(data["member"])
        if data["action"] == "get":
            return _render_expert_detail(data["expert"], header="Expert:")
        if data["group"] is not None:
            return self._render_group_list(data)
        experts = data["experts"]
        if not experts:
            return f"No installed expert matches '{data['query']}'" if data["query"] else "No experts installed"
        return "\n".join(
            f"name={item['name']} display_name={item['display_name']} category={item['category'] or '-'} "
            f"runtime={item['runtime']} — {item['description']}"
            for item in experts
        )

    @staticmethod
    def _render_group_list(data: dict[str, Any]) -> str:
        """One line per member of the browsed AgentGroup, headed by the group and how to spawn from it."""
        group = data["group"]
        experts = data["experts"]
        if not experts:
            if data["query"]:
                return f"No expert in expert group '{group}' matches '{data['query']}'"
            return f"Expert group '{group}' has no spawnable members"
        bound = " (the group this team was assembled from)" if data["bound"] else ""
        lines = [
            f"Experts in expert group '{group}'{bound}; "
            f"spawn one with spawn_expert(expert=<name>, group='{group}'):"
        ]
        for item in experts:
            note = " predefined=true" if item["predefined"] else ""
            lines.append(
                f"name={item['name']} display_name={item['display_name']} category={item['category'] or '-'} "
                f"runtime={item['runtime']} spawnable={str(item['spawnable']).lower()}{note} — {item['description']}"
            )
        return "\n".join(lines)


_OrgGroupDiscovery = Callable[[str, dict[str, Any], str], Awaitable[ToolOutput | None]]
_org_group_discovery: _OrgGroupDiscovery | None = None


def set_process_org_group_discovery(provider: _OrgGroupDiscovery | None) -> None:
    """Install host-owned group discovery for distributed organization sessions."""
    global _org_group_discovery
    _org_group_discovery = provider


class ViewExpertGroupsTool(TeamTool):
    """List / inspect the AgentGroups installed on this machine, with their member rosters."""

    def __init__(
        self,
        catalog: ExpertCatalog,
        t: Translator,
        *,
        language: str,
        bound_group: BoundAgentGroup | None = None,
        declared_cli_kinds: frozenset[str] = frozenset(),
    ):
        super().__init__(
            ToolCard(id="team.view_expert_groups", name="view_expert_groups", description=t("view_expert_groups"))
        )
        self._catalog = catalog
        self._language = language
        self._bound_group = bound_group
        self._declared_cli_kinds = declared_cli_kinds
        self.card.input_params = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "get"],
                    "default": "list",
                    "description": t("view_expert_groups", "action"),
                },
                "query": {"type": "string", "description": t("view_expert_groups", "query")},
                "capabilities": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": t("view_expert_groups", "capabilities"),
                },
                "name": {"type": "string", "description": t("view_expert_groups", "name")},
                "member": {"type": "string", "description": t("view_expert_groups", "member")},
            },
            "required": [],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        session_id = get_session_id()
        if session_id and _org_group_discovery is not None:
            result = await _org_group_discovery(session_id, inputs, self._language)
            if result is not None:
                if result.success and isinstance(result.data, dict):
                    groups = result.data.get("groups") or [result.data.get("group")]
                    for group in groups:
                        if isinstance(group, dict) and "bound" in group:
                            group["bound"] = group.get("name") == self._bound_name()
                return result
        return await self.browse_local(inputs)

    async def browse_local(self, inputs: dict[str, Any]) -> ToolOutput:
        action = inputs.get("action") or "list"
        try:
            if action == "list":
                capabilities = inputs.get("capabilities") or []
                if not isinstance(capabilities, list):
                    return ToolOutput(success=False, error="'capabilities' must be a list of capability names")
                return await self._list(_optional_text(inputs.get("query")), [str(item) for item in capabilities])
            if action == "get":
                return await self._get(_optional_text(inputs.get("name")), _optional_text(inputs.get("member")))
        except Exception as exc:
            team_logger.error("view_expert_groups failed: {}", exc)
            return ToolOutput(success=False, error=f"Internal error: {exc}")
        return ToolOutput(success=False, error=f"Unknown action '{action}'; expected 'list' or 'get'")

    def _bound_name(self) -> str | None:
        return self._bound_group.name if self._bound_group is not None else None

    async def _list(self, query: str | None, capabilities: list[str]) -> ToolOutput:
        cards = await _read_cards(await self._catalog.list_group_packages(), _group_card, kind="expert group")
        required = set(capabilities)
        candidates = [(location, card) for location, card in cards if required <= set(card.capabilities)]
        order = _rank_by_query(
            query,
            [location.name for location, _ in candidates],
            [_group_document(location.name, card) for location, card in candidates],
        )
        language = self._language
        items = []
        for location, card in (candidates[index] for index in order):
            items.append(
                {
                    "name": location.name,
                    "display_name": card.display_label(language) or location.name,
                    "members": sum(1 for member in card.members if not member.is_leader),
                    "capabilities": list(card.capabilities),
                    "description": _first_line(card.display_text(language)),
                    "bound": location.name == self._bound_name(),
                }
            )
        return ToolOutput(
            success=True,
            data={"action": "list", "query": query, "capabilities": capabilities, "groups": items},
        )

    async def _get(self, name: str | None, member: str | None) -> ToolOutput:
        if name is None:
            return ToolOutput(success=False, error="'name' is required for action 'get'")
        try:
            location, card = await _read_installed_group(self._catalog, name)
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))
        language = self._language
        bound = location.name == self._bound_name()
        if member is not None:
            entry = card.member(member)
            if entry is None:
                return ToolOutput(success=False, error=_missing_member_error(member, location, card))
            detail = _group_member_detail(
                location,
                entry,
                language,
                bound_group=self._bound_group,
                declared_cli_kinds=self._declared_cli_kinds,
            )
            return ToolOutput(success=True, data={"action": "get", "member": detail})
        group = {
            "name": location.name,
            "display_name": card.display_label(language) or location.name,
            "description": card.display_text(language),
            "capabilities": list(card.capabilities),
            "version": card.version,
            "source": location.source,
            "bound": bound,
            "members": [
                {
                    "name": entry.name,
                    "display_name": entry.display_label(language),
                    "description": _first_line(entry.card.display_text(language)),
                    "runtime": _runtime_label(entry.card),
                    "spawnable": _is_spawnable(entry, self._declared_cli_kinds),
                    "predefined": _is_predefined_member(location.name, entry.name, self._bound_group),
                }
                for entry in card.members
            ],
        }
        return ToolOutput(success=True, data={"action": "get", "group": group})

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to view expert groups"
        data = output.data
        if data["action"] == "get" and "member" in data:
            return _render_group_member_detail(data["member"])
        if data["action"] == "get":
            group = data["group"]
            lines = [f"Expert group: {group['name']} ({group['display_name']})"]
            if group["bound"]:
                lines.append("bound: true — this team was assembled from this group")
            if group["capabilities"]:
                lines.append(f"capabilities: {', '.join(group['capabilities'])}")
            if group["version"]:
                lines.append(f"version: {group['version']}")
            lines.append(f"description: {group['description']}")
            lines.append("members:")
            for member in group["members"]:
                note = " predefined=true" if member["predefined"] else ""
                lines.append(
                    f"- name={member['name']} display_name={member['display_name']} runtime={member['runtime']} "
                    f"spawnable={str(member['spawnable']).lower()}{note} — {member['description']}"
                )
            return "\n".join(lines)
        groups = data["groups"]
        if not groups:
            return "No installed expert group matches" if data["query"] or data["capabilities"] else (
                "No expert groups installed"
            )
        return "\n".join(
            f"name={item['name']} display_name={item['display_name']} members={item['members']} "
            f"capabilities={','.join(item['capabilities']) or '-'}{' bound=true' if item['bound'] else ''} "
            f"— {item['description']}"
            for item in groups
        )


@dataclass(frozen=True)
class ExpertTemplate:
    """What a spawn needs from an expert template, whatever its source."""

    ref: ExpertRef
    version: str
    display_name: str
    desc: str
    persona: str
    snapshot: dict[str, Any] | None
    external_cli: "ExternalCliAgentSpec | None"


@dataclass(frozen=True)
class _ExpertMemberIdentity:
    """Name and texts of the member one ``spawn_expert`` call registers."""

    member_name: str
    display_name: str
    desc: str
    prompt: str


class ExpertUnavailable(Exception):
    """The requested expert template cannot be resolved; the message is model-facing."""


class ExpertTemplateResolver:
    """Resolves an expert template for a new member: ``spawn_expert`` and scheduled ``create_task``'s inline member.

    A member of the team's bound AgentGroup that the host assembled into the
    team spec is taken from that spec (no disk access, same snapshot and
    persona as the predefined member). Every other template — including a
    bound-group member left out of the spec, as in a scheduled team that
    starts with an empty roster — is loaded on demand through the catalog +
    core loaders. Personas render in
    ``persona_language`` (the base spec's, as ``compose_template_member``
    does); display names in the leader's ``language``.
    """

    def __init__(
        self,
        *,
        catalog: ExpertCatalog,
        language: str,
        bound_group: BoundAgentGroup | None = None,
        restrict_to_bound_group: bool = False,
        persona_workspace: str | None = None,
        persona_language: str | None = None,
        list_on_miss: bool = True,
    ):
        self._catalog = catalog
        self._language = language
        self._bound_group = bound_group
        self.restrict_to_bound_group = restrict_to_bound_group
        self._persona_workspace = persona_workspace
        self._persona_language = persona_language
        self._list_on_miss = list_on_miss

    async def resolve(self, expert: str, group: str | None) -> ExpertTemplate:
        """Resolve one expert template; ``ExpertUnavailable`` (model-facing message) when it cannot be."""
        if self.restrict_to_bound_group:
            bound_name = self._bound_group.name if self._bound_group is not None else None
            if bound_name is None or (group is not None and group != bound_name):
                raise ExpertUnavailable("Select an expert from the bound AgentGroup")
            group = bound_name
        if group is not None and expert == LEADER_MEMBER:
            raise ExpertUnavailable(f"The leader of expert group '{group}' cannot be spawned as a teammate")
        bound = self._bound_group
        # A bound member the host assembled into the team spec is spawned from
        # that spec, same-source as its predefined instance. A bound group
        # whose members were left out of the spec (a scheduled team starts
        # with an empty roster) is loaded on demand like any other group.
        member = bound.member(expert) if group is not None and bound is not None and group == bound.name else None
        if member is not None:
            return ExpertTemplate(
                ref=ExpertRef(name=expert, group=group),
                version="",
                display_name=member.display_name,
                desc=member.desc,
                persona=member.persona,
                snapshot=member.snapshot,
                external_cli=member.external_cli,
            )
        if group is not None:
            return await self._group_member_template(expert, group)
        return await self._single_expert_template(expert)

    async def _single_expert_template(self, expert: str) -> ExpertTemplate:
        try:
            location = await self._catalog.locate_expert(expert)
        except ValueError as exc:
            if not self._list_on_miss:
                raise ExpertUnavailable(f"Expert '{expert}' is not available") from exc
            installed = [item.name for item in await self._catalog.list_expert_packages()]
            team_logger.warning("[expert] spawn_expert cannot locate expert {!r}: {}", expert, exc)
            raise ExpertUnavailable(
                f"Expert '{expert}' is not installed (installed: {', '.join(installed) or '<none>'})"
            ) from exc
        manifest = location.path / _MANIFEST
        try:
            template = await aload_agent_template_package(manifest)
            card = await read_agent_template_card(manifest)
        except (OSError, ValueError) as exc:
            team_logger.warning("[expert] spawn_expert cannot load expert {!r} at {}: {}", expert, location.path, exc)
            raise ExpertUnavailable(f"Expert '{expert}' cannot be loaded: {exc}") from exc
        return self._from_package(ExpertRef(name=expert), template, card)

    async def _group_member_template(self, expert: str, group: str) -> ExpertTemplate:
        try:
            location = await self._catalog.locate_group(group)
        except ValueError as exc:
            if not self._list_on_miss:
                raise ExpertUnavailable(f"Expert group '{group}' is not available") from exc
            installed = [item.name for item in await self._catalog.list_group_packages()]
            team_logger.warning("[expert] spawn_expert cannot locate expert group {!r}: {}", group, exc)
            raise ExpertUnavailable(
                f"Expert group '{group}' is not installed (installed: {', '.join(installed) or '<none>'})"
            ) from exc
        try:
            package = await aload_agent_group_package(location.path)
        except (OSError, ValueError) as exc:
            team_logger.warning(
                "[expert] spawn_expert cannot load expert group {!r} at {}: {}", group, location.path, exc
            )
            raise ExpertUnavailable(f"Expert group '{group}' cannot be loaded: {exc}") from exc
        template = package.templates.get(expert)
        if template is None or expert == LEADER_MEMBER:
            members = [name for name in package.templates if name != LEADER_MEMBER]
            raise ExpertUnavailable(
                f"'{expert}' is not a member of expert group '{group}' (members: {', '.join(members)})"
            )
        try:
            card = await read_agent_template_card(package.package_dir / "agents" / expert / _MANIFEST)
        except ValueError as exc:
            raise ExpertUnavailable(f"Expert '{group}/{expert}' cannot be loaded: {exc}") from exc
        return self._from_package(ExpertRef(name=expert, group=group), template, card)

    def _from_package(self, ref: ExpertRef, template: "AgentTemplateSpec", card: AgentTemplateCard) -> ExpertTemplate:
        from openjiuwen.agent_teams.external.manifest import external_cli_agent_spec_from_template

        try:
            external_cli = external_cli_agent_spec_from_template(template)
        except ValueError as exc:
            raise ExpertUnavailable(f"Expert '{ref.label()}' has an unsupported runtime: {exc}") from exc
        return ExpertTemplate(
            ref=ref,
            version=card.version,
            display_name=card.display_label(self._language) or template.agent_card.name or ref.name,
            desc=card.description or template.agent_card.description,
            persona=render_template_persona(
                template, language=self._persona_language, workspace=self._persona_workspace
            ),
            snapshot=template_snapshot(template) if external_cli is None else None,
            external_cli=external_cli,
        )

    async def unique_display_name(
        self,
        team: TeamBackend,
        display_name: str,
        member_name: str,
        *,
        also_taken: frozenset[str] = frozenset(),
    ) -> str:
        """Template display name; suffixed with the member name when a teammate already uses it.

        ``also_taken`` adds display names of members being registered in the same call.
        """
        taken = {entry.display_name for entry in await team.list_member_roster()} | also_taken
        if display_name not in taken:
            return display_name
        suffix = f"（{member_name}）" if self._language == "cn" else f" ({member_name})"
        return f"{display_name}{suffix}"



def expert_member_texts(template: ExpertTemplate, *, desc: Any, prompt: Any) -> tuple[str, str]:
    """Member ``desc`` / ``prompt``: the template's own, then what the leader adds (never replaced)."""
    return (
        "\n\n".join(part for part in (template.desc, _optional_text(desc)) if part),
        "\n\n".join(part for part in (template.persona, _optional_text(prompt)) if part),
    )


def expert_member_record(template: ExpertTemplate) -> "MemberAgentTemplate":
    """The ``options.agent_template`` record of a member spawned from ``template``."""
    from openjiuwen.agent_teams.tools.member_options import MemberAgentTemplate

    return MemberAgentTemplate(ref=template.ref.to_dict(), version=template.version, snapshot=template.snapshot)


def expert_member_cli_config(team: TeamBackend, template: ExpertTemplate) -> "ExternalCliAgentSpec | None":
    """Launch config of an external-CLI member spawned from ``template``: the template's over the declared kind's.

    ``None`` when the kind is not declared; registration then rejects it.
    """
    from openjiuwen.agent_teams.external.manifest import merge_external_cli_config

    declared = team.external_cli_config(template.external_cli.cli_agent)
    if declared is None:
        return None
    return merge_external_cli_config(declared, template.external_cli)


class SpawnExpertTool(_SpawnToolBase):
    """Register a teammate that runs as an installed expert template (``role_type`` teammate / external_cli).

    The template comes from the team's own bound AgentGroup when ``group``
    names it (no disk access, same snapshot and persona as the predefined
    member), otherwise from the catalog + core loaders. The member row stores
    the persona in ``prompt`` and the capability snapshot (or the external
    CLI launch config) in ``options.agent_template``, so it is rebuilt from
    the row alone. ``desc`` / ``prompt`` only add to the template's own.
    Native experts can also inherit the leader's live context or an idle
    teammate's last completed turn at registration.
    """

    _FORK_SLOT = frozenset({"spawn_expert_fork"})
    #: Fork prose for a leader without a local conversation to inherit.
    _MEMBER_SOURCE_FORK_SLOT = frozenset({"spawn_expert_fork_member_source"})

    def __init__(
        self,
        team: TeamBackend,
        t: Translator,
        *,
        catalog: ExpertCatalog,
        language: str,
        bound_group: BoundAgentGroup | None = None,
        persona_workspace: str | None = None,
        persona_language: str | None = None,
        model_config_allocator: Callable[..., "Allocation | None"] | None = None,
        resolver: "ExpertTemplateResolver | None" = None,
    ):
        fork_enabled = team.expert_fork_enabled()
        omit_slots = frozenset().union(
            () if fork_enabled else self._FORK_SLOT,
            () if fork_enabled and not team.leader_forkable() else self._MEMBER_SOURCE_FORK_SLOT,
        )
        super().__init__(team, t, "spawn_expert", omit_slots=omit_slots or None)
        self._resolver = resolver or ExpertTemplateResolver(
            catalog=catalog,
            language=language,
            bound_group=bound_group,
            persona_workspace=persona_workspace,
            persona_language=persona_language,
        )
        self._allocate_model_config = model_config_allocator
        external_cli_properties = external_cli_option_properties(
            team, t, builtin_model_description=t("spawn_expert", "external_cli.builtin_model")
        )
        model_description = t("spawn_expert", "model_name")
        if team.is_model_group_pool():
            # Inside a model group a native expert takes a route tag; list them.
            model_description = f"{model_description}\n\n{model_name_description(team, t)}"
        self.card.input_params = {
            "type": "object",
            "properties": {
                "expert": {"type": "string", "description": t("spawn_expert", "expert")},
                "group": {"type": "string", "description": t("spawn_expert", "group")},
                "member_name": {"type": "string", "description": t("spawn_expert", "member_name")},
                "display_name": {"type": "string", "description": t("spawn_expert", "display_name")},
                "desc": {"type": "string", "description": t("spawn_expert", "desc")},
                "prompt": {"type": "string", "description": t("spawn_expert", "prompt")},
                "model_name": {"type": "string", "description": model_description},
                "external_cli": {
                    "type": "object",
                    "description": t("spawn_expert", "external_cli"),
                    "properties": external_cli_properties,
                },
                "isolation": {
                    "type": "string",
                    "enum": ["worktree"],
                    "description": t("spawn_expert", "isolation"),
                },
                "permissions": {"type": "object", "description": t("spawn_expert", "permissions")},
            },
            "required": ["expert", "member_name"],
        }
        if fork_enabled:
            self.card.input_params["properties"].update({
                "fork": {"type": "boolean", "description": t("spawn_expert", "fork")},
                "fork_source": {
                    "type": "string",
                    "description": t(
                        "spawn_expert",
                        "fork_source" if team.leader_forkable() else "fork_source_member_only",
                    ),
                },
            })

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        try:
            return await self._invoke(inputs)
        except Exception as exc:
            team_logger.error("spawn_expert failed: {}", exc)
            return self._fail(f"Internal error: {exc}")

    async def _invoke(self, inputs: dict[str, Any]) -> ToolOutput:
        err = validate_member_name(inputs.get("member_name"))
        if err:
            return self._fail(err)
        expert = _optional_text(inputs.get("expert"))
        if expert is None:
            return self._fail("'expert' is required: an installed expert package name, or a member name with 'group'")
        fork = inputs.get("fork")
        fork_source = inputs.get("fork_source")
        if (fork is not None or fork_source is not None) and not self.team.expert_fork_enabled():
            return self._fail("Expert fork requires enable_fork=True and in-process member spawning")
        if fork is not None and not isinstance(fork, bool):
            return self._fail("'fork' must be a boolean")
        if fork_source is not None and (fork is not True or _optional_text(fork_source) is None):
            return self._fail("'fork_source' must be a non-empty member name and requires fork=true")
        if fork:
            err = self.team.fork_source_error(_optional_text(fork_source) or self.team.leader_member_name)
            if err:
                return self._fail(err)
        group = _optional_text(inputs.get("group"))
        external_args = inputs.get("external_cli")
        if external_args is not None and not isinstance(external_args, dict):
            return self._fail("'external_cli' must be an object")
        try:
            template = await self._resolver.resolve(expert, group)
        except ExpertUnavailable as exc:
            return self._fail(str(exc))
        if fork and template.external_cli is not None:
            return self._fail("Expert fork requires a native expert; external CLI experts cannot inherit team context")
        if template.external_cli is None and external_args:
            return self._fail(
                f"Expert '{template.ref.label()}' runs natively; 'external_cli' applies only to experts with an "
                "external runtime — omit it"
            )

        member_name = inputs["member_name"]
        display_name = _optional_text(inputs.get("display_name")) or await self._resolver.unique_display_name(
            self.team, template.display_name, member_name
        )
        desc, prompt = expert_member_texts(template, desc=inputs.get("desc"), prompt=inputs.get("prompt"))
        identity = _ExpertMemberIdentity(member_name=member_name, display_name=display_name, desc=desc, prompt=prompt)
        if template.external_cli is not None:
            return await self._spawn_external(template, inputs, external_args or {}, identity)
        return await self._spawn_native(template, inputs, identity)

    async def _spawn_native(
        self,
        template: ExpertTemplate,
        inputs: dict[str, Any],
        identity: _ExpertMemberIdentity,
    ) -> ToolOutput:
        model_name = inputs.get("model_name")
        allocation = self._allocate_model_config(model_name) if self._allocate_model_config else None
        err = check_model_selectable(self.team, model_name, allocation)
        if err:
            return self._fail(err)
        snapshot = None
        source = _optional_text(inputs.get("fork_source")) or self.team.leader_member_name
        if inputs.get("fork"):
            try:
                snapshot = self.team.capture_expert_fork(source)
            except ValueError as exc:
                return self._fail(str(exc))
        result = await register_teammate(
            self.team,
            member_name=identity.member_name,
            display_name=identity.display_name,
            desc=identity.desc,
            prompt=identity.prompt,
            allocation=allocation,
            isolation=inputs.get("isolation"),
            permissions_override=inputs.get("permissions"),
            agent_template=expert_member_record(template),
        )
        if result.ok and self.team.on_explicit_member_change is not None:
            await self.team.notify_explicit_member_change(identity.member_name, added=True)
        if result.ok and snapshot is not None:
            self.team.mark_fork_on_spawn(identity.member_name, True, fork_source=source, snapshot=snapshot)
        return self._registered(result, template, identity.member_name, identity.display_name, role_type="teammate")

    async def _spawn_external(
        self,
        template: ExpertTemplate,
        inputs: dict[str, Any],
        external_args: dict[str, Any],
        identity: _ExpertMemberIdentity,
    ) -> ToolOutput:
        unsupported = [key for key in ("isolation", "permissions") if inputs.get(key) is not None]
        if unsupported:
            return self._fail(
                f"{', '.join(unsupported)} cannot be set for expert '{template.ref.label()}': it runs on an "
                "external CLI runtime"
            )
        cli_agent = template.external_cli.cli_agent
        result = await register_external_cli_member(
            self.team,
            tool_name="spawn_expert",
            allocate_model_config=self._allocate_model_config,
            cli_agent=cli_agent,
            member_name=identity.member_name,
            display_name=identity.display_name,
            desc=identity.desc,
            prompt=identity.prompt,
            model_name=inputs.get("model_name"),
            fallback_model_name=external_args.get("fallback_model_name"),
            builtin_model=external_args.get("builtin_model"),
            effort=external_args.get("effort"),
            member_config=expert_member_cli_config(self.team, template),
            agent_template=expert_member_record(template),
        )
        return self._registered(
            result,
            template,
            identity.member_name,
            identity.display_name,
            role_type="external_cli",
            cli_agent=cli_agent,
        )

    def _registered(
        self,
        result: Any,
        template: ExpertTemplate,
        member_name: str,
        display_name: str,
        **extra: Any,
    ) -> ToolOutput:
        if result.ok:
            team_logger.info(
                "[expert] spawn_expert registered member={} ref={} version={}",
                member_name,
                template.ref.label(),
                template.version or "-",
            )
        else:
            team_logger.warning(
                "[expert] spawn_expert rejected member={} ref={}: {}", member_name, template.ref.label(), result.reason
            )
        return self._from_result(
            result,
            member_name=member_name,
            display_name=display_name,
            expert=template.ref.label(),
            **extra,
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to spawn expert"
        d = output.data
        cli_agent = d.get("cli_agent")
        suffix = f" cli_agent={cli_agent}" if cli_agent else ""
        return (
            f"Expert member registered: member_name={d['member_name']} display_name={d['display_name']} "
            f"expert={d['expert']} role={d['role_type']}{suffix}"
        )


__all__ = [
    "ExpertTemplate",
    "ExpertTemplateResolver",
    "ExpertUnavailable",
    "SpawnExpertTool",
    "ViewExpertGroupsTool",
    "ViewExpertsTool",
    "expert_member_cli_config",
    "expert_member_record",
    "expert_member_texts",
]
