# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ProgressiveToolRail for large-scale tool usage with progressive disclosure."""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from functools import partial
from typing import Any, Dict, List, Optional, Set

from pydantic import BaseModel

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import ToolCard, ToolExposure, ToolInfo
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.prompts.builder import SystemPromptBuilder
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PromptAttachmentKind,
    register_prompt_attachment_rebuild_callback,
)
from openjiuwen.harness.prompts.sections.progressive_tool_rail import (
    build_multilingual_progressive_tool_rules_section,
    render_deferred_tool_catalog_delta,
    render_deferred_tool_catalog_snapshot,
)
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.tools.tool_discovery.bm25 import BM25ToolIndex
from openjiuwen.harness.tools.tool_discovery.tool_call import RelayedToolOutput, ToolCallTool
from openjiuwen.harness.tools.tool_discovery.tool_search import (
    DEFAULT_TOOL_SEARCH_LIMIT,
    ToolSearchTool,
)

_DISCOVERED_TOOLS_KEY = "__progressive_discovered_tool_names__"
_DISCOVERED_TOOL_FINGERPRINTS_KEY = "__progressive_discovered_tool_fingerprints__"
_DISCOVERY_TRACE_KEY = "__progressive_tool_discovery_trace__"
_DEFERRED_TOOL_ATTACHMENT_SECTION = "progressive_deferred_tools"
_DEFERRED_TOOL_ATTACHMENT_SOURCE = "progressive_tool_rail"
_DEFERRED_TOOL_CATALOG_STATE_KEY = "__progressive_deferred_tool_catalog__"
_DEFERRED_TOOL_CATALOG_METADATA_KEY = "catalog_tools"
_DEFERRED_TOOL_CATALOG_FINGERPRINTS_METADATA_KEY = "catalog_fingerprints"
_DEFERRED_TOOL_CATALOG_INITIAL_FINGERPRINTS_STATE_KEY = "initial_fingerprints"
_DEFERRED_TOOL_CATALOG_FINGERPRINTS_STATE_KEY = "fingerprints"
_DEFERRED_TOOL_REGISTRY_REVISION_METADATA_KEY = "registry_revision"
_DEFERRED_TOOL_FULL_SNAPSHOT_INTERVAL = 10
_NESTED_TOOL_CALL_KEY = "__progressive_nested_tool_call__"
_PROGRESSIVE_DISCOVERY_PROPERTY = "progressive_discovery"
# Card property (under ``progressive_discovery`` metadata) marking a deferred
# tool as NOT discoverable through ``tool_search``: it is pre-activated by an
# explicit host mechanism (skill-gated disclosure) instead of by a search.
# Such tools stay out of the deferred catalog entirely — searching for them
# must return nothing — while ``tool_call`` dispatch (with authorization,
# fingerprint guard, trace) works exactly like any other discovered tool.
_PREACTIVATED_SEARCHABLE_FALSE = "searchable"
# Session state key holding the pre-activation ledger:
# ``{source: [tool name, ...]}`` — which source (e.g. a skill name) pre-
# activated which names, so revocation can be scoped per source without
# touching the user's own tool_search discoveries.
_PREACTIVATED_TOOLS_KEY = "__progressive_pre_activated_tool_names__"
# Session state key holding the pre-ACTIVATED name set (distinct from
# ``_DISCOVERED_TOOLS_KEY``): a pre-activation authorizes ``tool_call``
# exactly like a search hit, but revoking a skill's grants must never
# un-search what the user found — hence separate storage, union at
# authorization time.
_PREACTIVATED_NAMES_KEY = "__progressive_pre_activated_names__"


def _encode_name_map(value: Dict[str, Any]) -> str:
    """Encode a tool-name-keyed mapping for session state.

    Session state expands dots in dict keys as a nested path, which would
    split a tool name such as ``manage.folder_list``.
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _decode_name_map(value: Any) -> Optional[Dict[str, Any]]:
    """Decode a mapping written by ``_encode_name_map``; plain dicts are legacy."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class _DeferredToolDocument:
    """Raw callable schema plus model-locale discovery metadata."""

    tool_info: ToolInfo
    extra_search_text: str = ""
    display_description: str = ""


def _relayed_result(target_result: Any) -> Dict[str, Any]:
    """The wrapper's ``result`` and, when the target returned images, its ``multimodal``.

    The agent hands a tool's images to the model from the tool's own
    ``data["multimodal"]``, so the images move up out of the nested result
    instead of being carried twice.
    """
    target_data = getattr(target_result, "data", None)
    if not (isinstance(target_result, BaseModel) and isinstance(target_data, dict) and target_data.get("multimodal")):
        return {"result": target_result}
    rest = {key: value for key, value in target_data.items() if key != "multimodal"}
    return {
        "result": target_result.model_copy(update={"data": rest}),
        "multimodal": target_data["multimodal"],
    }


class ProgressiveToolRail(DeepAgentRail):
    """Rail that enables progressive tool discovery and callable-tool filtering."""

    priority = 90

    def __init__(self, config: DeepAgentConfig):
        """Initialize ProgressiveToolRail.

        Args:
            config: DeepAgentConfig containing progressive tool settings.
        """
        super().__init__()
        self._config = config
        self._catalog_in_attachment = False

        self._meta_tool_names: Set[str] = set()
        # Meta tools this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key, while
        # the card identity tells uninit whether this rail is still the owner or
        # another rail has since taken the name over.
        self._owned_tool_cards: Dict[str, ToolCard] = {}
        self._cached_all_tool_infos: List[ToolInfo] = []
        self._tool_search_index: Optional[BM25ToolIndex] = None
        self._tool_search_index_revision: Optional[int] = None
        self._tool_search_registry: Any = None

    def enable_catalog_attachment(self) -> None:
        """Publish the main agent's initial directory as an attachment."""
        self._catalog_in_attachment = True

    def _resolve_catalog_language(self, agent: Any = None) -> str:
        """Resolve the language shared by catalog content and rendering."""
        builder = getattr(agent, "system_prompt_builder", None)
        language = getattr(builder, "language", None) or getattr(
            self._config,
            "language",
            "cn",
        )
        normalized = str(language or "cn").strip().lower()
        return "en" if normalized == "en" else "cn"

    def init(self, agent) -> None:
        """Register progressive meta tools to resource manager and ability manager."""
        language = self._resolve_catalog_language(agent)
        agent_id = getattr(getattr(agent, "card", None), "id", None)

        tools = [
            ToolSearchTool(
                search_tools=self._search_tools,
                language=language,
                agent_id=agent_id,
                result_limit=getattr(
                    self._config,
                    "tool_search_limit",
                    DEFAULT_TOOL_SEARCH_LIMIT,
                ),
            ),
            ToolCallTool(
                call_tool=self._call_discovered_tool,
                language=language,
                agent_id=agent_id,
            ),
        ]

        # Meta tools are always directly callable.  Mark this explicitly on
        # the card so a progressive registration policy cannot accidentally
        # hide the wrapper that is needed to execute search results.
        for tool in tools:
            tool.card.exposure = ToolExposure.DIRECT
            tool.card.set_exposure_declared(True)

        self._meta_tool_names = {tool.card.name for tool in tools}

        if hasattr(agent, "ability_manager"):
            for tool in tools:
                try:
                    result = agent.ability_manager.add_ability(tool.card, tool)
                    if result.added:
                        self._owned_tool_cards[tool.card.name] = tool.card
                except Exception as exc:
                    logger.warning(
                        f"[ProgressiveToolRail] failed to register tool '{tool.card.name}': {exc}"
                    )

        # Keep the registry reference, but defer the initial BM25 build until
        # DeepAgent has initialized every startup-stage rail.  Tool exposure is
        # assigned by AbilityManager at registration time; this rail only
        # consumes that decision for visibility and indexing.
        self._tool_search_registry = getattr(agent, "ability_manager", None)

    def finalize_startup(self, agent: Any) -> None:
        """Build the initial BM25 catalog after startup registrations finish."""
        self._tool_search_registry = getattr(agent, "ability_manager", None)
        self._rebuild_tool_search_index(agent)

    async def finalize_startup_async(self, agent: Any) -> None:
        """Materialize lazy tool schemas, then build the startup catalog.

        MCP-backed cards are materialized by ``AbilityManager.list_tool_info``;
        calling it here ensures those startup tools are included before the
        first BM25 snapshot instead of waiting for the first model request.
        """
        ability_manager = getattr(agent, "ability_manager", None)
        list_tool_info = getattr(ability_manager, "list_tool_info", None)
        if callable(list_tool_info):
            try:
                await list_tool_info()
            except Exception as exc:
                logger.warning(
                    "[ProgressiveToolRail] failed to materialize startup tool schemas: %s",
                    exc,
                )
        self.finalize_startup(agent)

    def uninit(self, agent) -> None:
        """Remove the meta tools this rail still owns."""
        if hasattr(agent, "ability_manager"):
            for tool_name, tool_card in list(self._owned_tool_cards.items()):
                if agent.ability_manager.get(tool_name) is not tool_card:
                    # Another owner re-registered the name after this rail did
                    # and now holds both the card and the live instance; tearing
                    # it down here would unregister that owner's tool.
                    continue
                try:
                    agent.ability_manager.remove_ability(tool_name)
                except Exception as exc:
                    logger.warning(
                        f"[ProgressiveToolRail] failed to remove tool '{tool_name}' "
                        f"from ability_manager: {exc}"
                    )

        self._owned_tool_cards.clear()
        self._meta_tool_names.clear()
        self._cached_all_tool_infos = []
        self._tool_search_index = None
        self._tool_search_index_revision = None
        self._tool_search_registry = None
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section("tool_selection_and_discovery")

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Cache the full registered tool inventory for discovery authorization."""
        self._cached_all_tool_infos = await self._list_tool_infos(ctx.agent)
        self._ensure_initial_deferred_catalog(ctx)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        _ = ctx

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Update builder sections and filter callable tools for the current turn."""
        # --------------------------------------------------
        # DEBUG 1: ctx.agent 到底是谁，builder 挂没挂上
        # --------------------------------------------------
        logger.info(
            "[ProgressiveToolRail][DEBUG] before_model_call | agent_type=%s | has_system_prompt_builder=%s",
            type(getattr(ctx, "agent", None)).__name__,
            hasattr(getattr(ctx, "agent", None), "system_prompt_builder"),
        )

        builder = self._get_prompt_builder(ctx)
        agent = getattr(ctx, "agent", None)
        current_deferred_tools = self._collect_deferred_tool_descriptions(agent)
        catalog_in_attachment = (
            self._catalog_in_attachment and ctx.session is not None
            and getattr(agent, "prompt_attachment_manager", None) is not None
        )
        initial_deferred_tools = self._ensure_initial_deferred_catalog(
            ctx, current_tools=current_deferred_tools,
        )
        builder.remove_section("progressive_tool_rules")
        builder.add_section(build_multilingual_progressive_tool_rules_section(
            deferred_tool_descriptions=initial_deferred_tools,
            include_catalog=not catalog_in_attachment,
        ))
        await self._sync_deferred_tool_attachment(
            ctx, current_tools=current_deferred_tools, catalog_in_attachment=catalog_in_attachment,
        )
        if catalog_in_attachment:
            register_prompt_attachment_rebuild_callback(
                ctx.extra, _DEFERRED_TOOL_ATTACHMENT_SECTION,
                partial(self._sync_deferred_tool_attachment, ctx, catalog_in_attachment=True, force_rebuild=True),
            )

        inputs = getattr(ctx, "inputs", None)
        tools = getattr(inputs, "tools", None)
        if not isinstance(tools, list):
            logger.info(
                "[ProgressiveToolRail][DEBUG] before_model_call | inputs.tools is not a list: %s",
                type(tools).__name__,
            )
            return

        # --------------------------------------------------
        # DEBUG 2: 过滤前工具数量
        # --------------------------------------------------
        original_tool_names = [
            str(getattr(tool, "name", "") or "")
            for tool in tools
            if str(getattr(tool, "name", "") or "")
        ]
        logger.info(
            "[ProgressiveToolRail][DEBUG] before filter | tool_count=%s | first_20=%s",
            len(original_tool_names),
            original_tool_names[:20],
        )

        meta_visible_tools = set(self._meta_tool_names)
        direct_visible_tools = self._get_direct_tool_names(ctx.agent)

        logger.info(
            "[ProgressiveToolRail][DEBUG] visibility | meta=%s | direct=%s",
            sorted(meta_visible_tools),
            sorted(direct_visible_tools),
        )

        filtered_tools: List[ToolInfo] = []

        for tool in tools:
            tool_name = str(getattr(tool, "name", "") or "")
            if not tool_name:
                continue

            if tool_name in meta_visible_tools:
                filtered_tools.append(tool)
                continue

            if tool_name in direct_visible_tools:
                filtered_tools.append(tool)
                continue

        filtered_tool_names = [
            str(getattr(tool, "name", "") or "")
            for tool in filtered_tools
            if str(getattr(tool, "name", "") or "")
        ]

        # --------------------------------------------------
        # DEBUG 3: 过滤后工具数量
        # --------------------------------------------------
        logger.info(
            "[ProgressiveToolRail][DEBUG] after filter | tool_count=%s | tools=%s",
            len(filtered_tool_names),
            filtered_tool_names,
        )

        inputs.tools = filtered_tools

    @staticmethod
    def _get_direct_tool_names(agent: Any) -> Set[str]:
        """Return registered cards whose exposure policy is direct."""
        ability_manager = getattr(agent, "ability_manager", None)
        list_abilities = getattr(ability_manager, "list", None)
        if not callable(list_abilities):
            return set()
        try:
            abilities = list_abilities() or []
        except Exception:
            return set()
        if not isinstance(abilities, (list, tuple)):
            return set()
        direct_names: Set[str] = set()
        for card in abilities:
            if not isinstance(card, ToolCard):
                continue
            name = str(getattr(card, "name", "") or "")
            exposure = getattr(card, "exposure", ToolExposure.DIRECT)
            if name and exposure == ToolExposure.DIRECT:
                direct_names.add(name)
        return direct_names

    async def _list_tool_infos(self, agent) -> List[ToolInfo]:
        """List all tool infos currently registered on the agent."""
        if not hasattr(agent, "ability_manager"):
            return []
        try:
            tool_infos = await agent.ability_manager.list_tool_info()
            return list(tool_infos or [])
        except Exception as exc:
            logger.warning(f"[ProgressiveToolRail] failed to list tool infos: {exc}")
            return []

    async def _list_all_tool_infos(self) -> List[ToolInfo]:
        """Return cached full tool inventory."""
        return list(self._cached_all_tool_infos or [])

    def _list_registered_deferred_tool_documents(
        self,
        agent: Any,
    ) -> List[_DeferredToolDocument]:
        """Build raw deferred schemas with optional discovery-only metadata."""
        ability_manager = getattr(agent, "ability_manager", None) or self._tool_search_registry
        list_abilities = getattr(ability_manager, "list", None)
        if not callable(list_abilities):
            return []

        documents: List[_DeferredToolDocument] = []
        language = self._resolve_catalog_language(agent)
        try:
            abilities = list_abilities() or []
        except Exception as exc:
            logger.warning(
                f"[ProgressiveToolRail] failed to list registered cards for BM25: {exc}"
            )
            return []
        if not isinstance(abilities, (list, tuple)):
            return []

        for card in abilities:
            if not isinstance(card, ToolCard):
                continue
            if str(getattr(card, "name", "") or "") in self._meta_tool_names:
                continue

            exposure = getattr(card, "exposure", ToolExposure.DIRECT)
            if exposure != ToolExposure.DEFERRED:
                continue

            # Pre-activated tools (``searchable: False`` in their
            # ``progressive_discovery`` metadata) are unlocked by an explicit
            # host mechanism (skill-gated disclosure), not by search: they
            # never enter the searchable catalog, so ``tool_search`` cannot
            # find or leak them.
            if self._is_preactivated_card(card):
                continue

            try:
                tool_info = card.tool_info()
                extra_search_text, display_description = (
                    self._resolve_progressive_discovery(card, language=language)
                )
                documents.append(
                    _DeferredToolDocument(
                        tool_info=tool_info,
                        extra_search_text=extra_search_text,
                        display_description=display_description
                        or str(getattr(tool_info, "description", "") or ""),
                    )
                )
            except Exception as exc:
                logger.warning(
                    "[ProgressiveToolRail] failed to convert deferred card '%s' "
                    "to ToolInfo: %s",
                    getattr(card, "name", ""),
                    exc,
                )
        return documents

    def _list_registered_deferred_tool_infos(self, agent: Any) -> List[ToolInfo]:
        """Return raw ToolInfos for compatibility with existing rail helpers."""
        return [
            document.tool_info
            for document in self._list_registered_deferred_tool_documents(agent)
        ]

    @staticmethod
    def _is_preactivated_card(card: ToolCard) -> bool:
        """Whether a card is pre-activated (``searchable: False``).

        Reads the same ``progressive_discovery`` metadata the catalog already
        resolves; a pre-activated tool is unlocked by an explicit host
        mechanism (skill-gated disclosure) and must stay out of the
        searchable deferred catalog.
        """
        properties = getattr(card, "properties", None)
        metadata = (
            properties.get(_PROGRESSIVE_DISCOVERY_PROPERTY)
            if isinstance(properties, dict)
            else None
        )
        if not isinstance(metadata, dict):
            return False
        return metadata.get(_PREACTIVATED_SEARCHABLE_FALSE) is False

    def _resolve_progressive_discovery(
        self,
        card: ToolCard,
        *,
        language: str | None = None,
    ) -> tuple[str, str]:
        """Resolve optional aliases and localized catalog text from a ToolCard."""
        properties = getattr(card, "properties", None)
        metadata = (
            properties.get(_PROGRESSIVE_DISCOVERY_PROPERTY)
            if isinstance(properties, dict)
            else None
        )
        if not isinstance(metadata, dict):
            return "", ""

        display = metadata.get("display")
        display_values: list[str] = []
        display_description = ""
        if isinstance(display, dict):
            display_values = [
                str(value).strip()
                for value in display.values()
                if isinstance(value, str) and value.strip()
            ]
            language = language or self._resolve_catalog_language()
            normalized_display = {
                str(key).strip().lower(): value.strip()
                for key, value in display.items()
                if isinstance(value, str) and value.strip()
            }
            if language == "cn":
                language_candidates = ("cn", "zh")
            elif language == "zh":
                language_candidates = ("zh", "cn")
            else:
                language_candidates = (language,)
            for candidate in language_candidates:
                localized = normalized_display.get(candidate)
                if localized:
                    display_description = localized
                    break

        aliases = metadata.get("aliases")
        alias_values = (
            [
                str(value).strip()
                for value in aliases
                if isinstance(value, str) and value.strip()
            ]
            if isinstance(aliases, (list, tuple))
            else []
        )
        return " ".join((*display_values, *alias_values)), display_description

    def _rebuild_tool_search_index(
        self,
        agent: Any = None,
        documents: Optional[List[_DeferredToolDocument]] = None,
    ) -> None:
        """Build and store a new immutable BM25 index."""
        if documents is None:
            documents = self._get_current_tool_search_documents(agent)

        self._tool_search_index = BM25ToolIndex.build(
            [document.tool_info for document in documents],
            extra_search_texts=[document.extra_search_text for document in documents],
        )
        ability_manager = getattr(agent, "ability_manager", None) or self._tool_search_registry
        revision = getattr(ability_manager, "registry_revision", None)
        self._tool_search_index_revision = (
            int(revision) if isinstance(revision, int) else None
        )

    def _get_current_tool_search_documents(
        self,
        agent: Any = None,
    ) -> List[_DeferredToolDocument]:
        """Read the current deferred catalog used by BM25 and invalidation."""
        ability_manager = (
            getattr(agent, "ability_manager", None) or self._tool_search_registry
        )
        if callable(getattr(ability_manager, "list", None)):
            return self._list_registered_deferred_tool_documents(agent)

        return [
            _DeferredToolDocument(
                tool_info=tool,
                display_description=str(getattr(tool, "description", "") or ""),
            )
            for tool in self._cached_all_tool_infos
            if str(getattr(tool, "name", "") or "") not in self._meta_tool_names
        ]

    def _ensure_tool_search_index(self, agent: Any = None) -> None:
        """Reuse the index only while its complete deferred catalog is unchanged."""
        ability_manager = (
            getattr(agent, "ability_manager", None) or self._tool_search_registry
        )
        revision = getattr(ability_manager, "registry_revision", None)
        normalized_revision = int(revision) if isinstance(revision, int) else None
        current_documents = self._get_current_tool_search_documents(agent)
        current_fingerprint = BM25ToolIndex.fingerprint(
            [document.tool_info for document in current_documents],
            extra_search_texts=[
                document.extra_search_text for document in current_documents
            ],
        )

        if self._tool_search_index is not None and (
            self._tool_search_index.source_fingerprint == current_fingerprint
            and normalized_revision == self._tool_search_index_revision
        ):
            # The registry revision covers normal registration changes; the
            # metadata fingerprint additionally catches in-place schema edits
            # that do not advance that revision.
            return

        self._rebuild_tool_search_index(agent, documents=current_documents)

    async def _get_real_tool_infos(self) -> List[ToolInfo]:
        """Return non-meta tools from the cached inventory."""
        infos = await self._list_all_tool_infos()
        return [
            tool
            for tool in infos
            if getattr(tool, "name", "") not in self._meta_tool_names
        ]

    async def _search_tools(
        self,
        query: str,
        limit: int = 5,
        session: Any = None,
    ) -> List[Dict[str, Any]]:
        """Search BM25 and authorize matching tools for the wrapper call."""
        query = (query or "").strip().lower()
        if not query:
            return []

        self._ensure_tool_search_index()
        matched = (
            self._tool_search_index.search(query, limit=max(1, limit))
            if self._tool_search_index is not None
            else []
        )

        matched_names = [str(getattr(tool, "name", "") or "") for tool in matched]
        matched_fingerprints = {
            name: BM25ToolIndex.tool_fingerprint(tool)
            for name, tool in zip(matched_names, matched)
            if name
        }
        self._authorize_discovered_tools(
            session,
            matched_names,
            fingerprints=matched_fingerprints,
        )
        self._append_trace(
            session,
            {
                "action": "tool_search",
                "query": query,
                "limit": max(1, limit),
                "matched": matched_names,
            },
        )

        return [self._build_tool_schema(tool) for tool in matched]

    async def _call_discovered_tool(
        self,
        name: str,
        args: Dict[str, Any],
        session: Any,
        callback_context: AgentCallbackContext,
    ) -> ToolOutput:
        """Execute one searched deferred tool through AbilityManager.

        ``tool_call`` is a stable model-visible wrapper.  The target name is
        resolved only after checking the session's search authorization, then
        dispatched through the normal AbilityManager execution path so target
        tool rails, permissions, timeouts, and error handling remain active.
        """
        target_name = str(name or "").strip()
        if not target_name:
            return ToolOutput(success=False, error="tool_call requires a non-empty tool name.")

        authorized = set(self._get_discovered_tools(session)) | set(
            self._get_preactivated_names(session)
        )
        if target_name not in authorized:
            return ToolOutput(
                success=False,
                error=self._unauthorized_tool_hint(target_name),
            )

        ability_manager = getattr(callback_context.agent, "ability_manager", None)
        card = ability_manager.get(target_name) if ability_manager is not None else None
        if card is None:
            return ToolOutput(
                success=False,
                error=f"Deferred tool '{target_name}' is no longer registered.",
            )

        if isinstance(card, ToolCard) and getattr(card, "exposure", ToolExposure.DIRECT) != ToolExposure.DEFERRED:
            return ToolOutput(
                success=False,
                error=f"Tool '{target_name}' is not a deferred search result.",
            )

        discovered_fingerprints = self._get_discovered_tool_fingerprints(session)
        if discovered_fingerprints is not None:
            expected_fingerprint = discovered_fingerprints.get(target_name)
            if not expected_fingerprint:
                self._drop_stale_authorization(session, target_name)
                return ToolOutput(
                    success=False,
                    error=self._stale_authorization_hint(target_name),
                )
            try:
                current_fingerprint = BM25ToolIndex.tool_fingerprint(card.tool_info())
            except Exception as exc:
                self._drop_stale_authorization(session, target_name)
                return ToolOutput(
                    success=False,
                    error=(
                        f"{self._stale_authorization_hint(target_name)} "
                        f"(schema unavailable: {exc})"
                    ),
                )
            if current_fingerprint != expected_fingerprint:
                self._drop_stale_authorization(session, target_name)
                return ToolOutput(
                    success=False,
                    error=self._stale_authorization_hint(target_name),
                )

        self._append_trace(
            session,
            {
                "action": "tool_call",
                "name": target_name,
            },
        )

        outer_call = getattr(getattr(callback_context, "inputs", None), "tool_call", None)
        outer_call_id = str(getattr(outer_call, "id", "tool_call") or "tool_call")
        target_call = ToolCall(
            id=f"{outer_call_id}:target",
            type="function",
            name=target_name,
            arguments=json.dumps(args or {}, ensure_ascii=False),
        )

        callback_context.extra[_NESTED_TOOL_CALL_KEY] = True
        try:
            results = await ability_manager.execute(
                ctx=callback_context,
                tool_call=target_call,
                session=session,
                parallel_tool_calls=False,
            )
        except ToolInterruptException:
            raise
        except Exception as exc:
            return ToolOutput(success=False, error=str(exc))
        finally:
            callback_context.extra.pop(_NESTED_TOOL_CALL_KEY, None)

        if not results:
            return ToolOutput(
                success=False,
                error=f"Deferred tool '{target_name}' returned no execution result.",
            )

        target_result, target_message = results[0]
        if isinstance(target_result, ToolInterruptException):
            raise target_result

        # The target's message already holds its model-facing rendering (plus
        # any AFTER_TOOL_CALL rewrite). The wrapper relays that text to the
        # model out of band; the structured fields stay exactly what upper
        # layers stream as the tool result.
        target_message_content = str(getattr(target_message, "content", "") or "")
        target_success = getattr(target_result, "success", None)
        if target_success is False:
            return RelayedToolOutput(
                success=False,
                error=str(
                    getattr(target_result, "error", None)
                    or getattr(target_message, "content", None)
                    or target_result
                ),
                rendered_text=target_message_content,
            )

        if target_result is None and target_message_content.startswith(
            ("Ability execution error:", "Tool execution error:", "[Interrupted]")
        ):
            return ToolOutput(success=False, error=target_message_content)

        return RelayedToolOutput(
            success=True,
            data={
                "name": target_name,
                **_relayed_result(target_result),
            },
            rendered_text=target_message_content,
        )

    def _authorize_discovered_tools(
        self,
        session: Any,
        names: List[str],
        *,
        fingerprints: Optional[Dict[str, str]] = None,
    ) -> None:
        """Record search hits as callable through ``tool_call`` for this session."""
        if session is None:
            return
        current = self._get_discovered_tools(session)
        self._set_discovered_tools(
            session,
            list(dict.fromkeys(current + names)),
            fingerprints=fingerprints,
        )

    # ------------------------------------------------------------------
    # Pre-activation protocol (skill-gated disclosure and other hosts)
    # ------------------------------------------------------------------

    def _get_preactivated_map(self, session: Any) -> Dict[str, List[str]]:
        """The pre-activation ledger ``{source: [tool names]}`` from session."""
        if session is None:
            return {}
        state = _decode_name_map(session.get_state(_PREACTIVATED_TOOLS_KEY))
        if not isinstance(state, dict):
            return {}
        return {
            str(source): [str(n).strip() for n in names if str(n).strip()]
            for source, names in state.items()
            if isinstance(names, list)
        }

    def _set_preactivated_map(self, session: Any, mapping: Dict[str, List[str]]) -> None:
        """Persist the pre-activation ledger to session state."""
        if session is None:
            return
        session.update_state(
            {_PREACTIVATED_TOOLS_KEY: _encode_name_map(mapping)}
        )

    def _get_preactivated_names(self, session: Any) -> List[str]:
        """The pre-activated name set (union across sources), no sources."""
        if session is None:
            return []
        state = session.get_state(_PREACTIVATED_NAMES_KEY)
        if not isinstance(state, list):
            return []
        return [str(item).strip() for item in state if str(item).strip()]

    def _set_preactivated_names(self, session: Any, names: List[str]) -> None:
        """Persist the pre-activated name set to session state."""
        if session is None:
            return
        session.update_state(
            {_PREACTIVATED_NAMES_KEY: list(dict.fromkeys(names))}
        )

    def _preactivated_card_fingerprint(self, agent: Any, name: str) -> Optional[str]:
        """Current fingerprint of a registered card by name (None if absent)."""
        ability_manager = getattr(agent, "ability_manager", None) or self._tool_search_registry
        get = getattr(ability_manager, "get", None)
        card = get(name) if callable(get) else None
        if not isinstance(card, ToolCard):
            return None
        try:
            return BM25ToolIndex.tool_fingerprint(card.tool_info())
        except Exception:
            return None

    def pre_activate_tools(
        self,
        session: Any,
        names: List[str],
        *,
        source: str,
        agent: Any = None,
    ) -> List[str]:
        """Pre-activate deferred tools for this session WITHOUT a search.

        The skill-gated disclosure counterpart of a ``tool_search`` hit: the
        host (e.g. ``SkillUseRail``) has verified its own unlock condition
        (a skill was activated), and asks this rail to authorize the named
        pre-activated tools (``searchable: False``) through the SAME native
        channel a search hit uses — discovered-tools session state, the
        current schema fingerprint (drift guard), and the discovery trace —
        so subsequent ``tool_call`` dispatch gets the full native treatment
        (authorization, fingerprint validation, trace).

        Only registered DEFERRED cards are accepted — a DIRECT tool is
        not governed by this rail. Whether the card is searchable is a
        REGISTRATION-side concern (``skill_gated`` / ``searchable: False``
        hides it from tool_search); include_tools may pre-activate any
        deferred tool, searchable or not (a searchable tool simply gains an
        extra unlock path without changing its visibility). Names failing
        the guard are skipped with a warning (fail-closed), never raise —
        the caller activates what it can and reports the result.

        Args:
            session: The session whose discovery state to update.
            names: Candidate model-facing tool names.
            source: The pre-activating source (e.g. the skill name) —
                recorded in the per-source ledger so
                :meth:`revoke_pre_activated_tools` can revoke exactly this
                source's grants.
            agent: Optional agent for card lookups; falls back to the rail's
                captured registry.

        Returns:
            The names actually pre-activated (guard-passing subset).
        """
        if session is None or not names:
            return []
        normalized = [str(name).strip() for name in names if str(name).strip()]
        if not normalized:
            return []
        source = str(source or "").strip()
        if not source:
            logger.warning(
                "[ProgressiveToolRail] pre_activate_tools requires a non-empty source"
            )
            return []
        ability_manager = (
            getattr(agent, "ability_manager", None) or self._tool_search_registry
        )
        get = getattr(ability_manager, "get", None)
        if not callable(get):
            logger.warning(
                "[ProgressiveToolRail] pre_activate_tools found no ability manager"
            )
            return []
        accepted: List[str] = []
        fingerprints: Dict[str, str] = {}
        for name in normalized:
            card = get(name)
            if not isinstance(card, ToolCard):
                logger.warning(
                    "[ProgressiveToolRail] pre_activate_tools: '%s' is not a "
                    "registered tool card; skipped",
                    name,
                )
                continue
            if getattr(card, "exposure", ToolExposure.DIRECT) != ToolExposure.DEFERRED:
                logger.warning(
                    "[ProgressiveToolRail] pre_activate_tools: '%s' is not a "
                    "deferred tool; skipped",
                    name,
                )
                continue
            fingerprint = self._preactivated_card_fingerprint(agent, name)
            if fingerprint is None:
                logger.warning(
                    "[ProgressiveToolRail] pre_activate_tools: '%s' has no "
                    "computable schema fingerprint; skipped",
                    name,
                )
                continue
            accepted.append(name)
            fingerprints[name] = fingerprint
        if not accepted:
            return []
        # The ledger records the grants per source; the fingerprints ride the
        # shared fingerprint store (also used by search hits — both channels
        # drift-check the same way). The discovered set is NOT written:
        # pre-activation and search are separate authorization channels that
        # only meet at the union check in ``_call_discovered_tool``.
        ledger = self._get_preactivated_map(session)
        granted = ledger.get(source) or []
        ledger[source] = list(dict.fromkeys(granted + accepted))
        self._set_preactivated_map(session, ledger)
        self._set_preactivated_names(
            session,
            list(dict.fromkeys(self._get_preactivated_names(session) + accepted)),
        )
        existing_fingerprints = self._get_discovered_tool_fingerprints(session) or {}
        existing_fingerprints.update(fingerprints)
        self._set_discovered_tool_fingerprints(session, existing_fingerprints)
        self._append_trace(
            session,
            {
                "action": "pre_activate_tools",
                "source": source,
                "pre_activated": accepted,
            },
        )
        return accepted

    def revoke_pre_activated_tools(
        self,
        session: Any,
        source: Optional[str] = None,
    ) -> List[str]:
        """Revoke pre-activated tools for this session (per source, or all).

        The skill-gated counterpart of ending a skill: the source's grants
        are revoked, and a name keeps its ``tool_call`` authorization only
        while some OTHER source still pre-activates it. The user's own
        ``tool_search`` discoveries are NEVER touched — pre-activation and
        search share the authorization set, but only the pre-activation
        ledger is consulted here. ``source=None`` revokes every source
        (fail-closed path for an unresolvable completion).

        Args:
            session: The session whose pre-activation ledger to update.
            source: The revoking source (e.g. the completing skill name);
                None revokes every source.

        Returns:
            The names whose authorization was actually dropped.
        """
        if session is None:
            return []
        ledger = self._get_preactivated_map(session)
        if not ledger:
            return []
        if source is None:
            revoked_sources = {key: names for key, names in ledger.items()}
            revoked_names = sorted(
                {name for names in ledger.values() for name in names}
            )
            self._set_preactivated_map(session, {})
        else:
            source = str(source).strip()
            if source not in ledger:
                return []
            revoked_names = sorted(set(ledger[source]))
            revoked_sources = {source: ledger[source]}
            del ledger[source]
            self._set_preactivated_map(session, ledger)
        if not revoked_names:
            return []
        # A name's PRE-ACTIVATION authorization drops when no source still
        # grants it; the search channel is untouched (the user's tool_search
        # discoveries keep the name callable — separate storage makes the
        # revoke precise instead of filtered away). Fingerprints are cleaned
        # by reference: only names no channel still authorizes.
        still_granted = {
            name
            for names in self._get_preactivated_map(session).values()
            for name in names
        }
        preactivated = set(self._get_preactivated_names(session))
        to_drop = [name for name in revoked_names if name not in still_granted]
        if to_drop:
            self._set_preactivated_names(
                session, [n for n in preactivated if n not in to_drop]
            )
            # Fingerprint cleanup by reference: keep entries a still-live
            # channel (search or pre-activation) may still need.
            still_searched = set(self._get_discovered_tools(session))
            still_authorized = still_granted | still_searched
            fingerprints = self._get_discovered_tool_fingerprints(session) or {}
            cleaned = {
                name: fingerprint
                for name, fingerprint in fingerprints.items()
                if name in still_authorized
            }
            if cleaned != fingerprints:
                self._set_discovered_tool_fingerprints(session, cleaned)
        self._append_trace(
            session,
            {
                "action": "revoke_pre_activated_tools",
                "source": source,
                "revoked": revoked_names,
                "dropped": to_drop,
            },
        )
        return to_drop

    def _get_discovered_tools(self, session: Any) -> List[str]:
        if session is None:
            return []
        state = session.get_state(_DISCOVERED_TOOLS_KEY)
        if isinstance(state, list):
            return [str(item).strip() for item in state if str(item).strip()]
        return []

    def _get_discovered_tool_fingerprints(
        self,
        session: Any,
    ) -> Optional[Dict[str, str]]:
        if session is None:
            return None
        state = _decode_name_map(session.get_state(_DISCOVERED_TOOL_FINGERPRINTS_KEY))
        if state is None:
            return None
        return {
            str(name).strip(): fingerprint.strip()
            for name, fingerprint in state.items()
            if str(name).strip() and isinstance(fingerprint, str) and fingerprint.strip()
        }

    def _set_discovered_tool_fingerprints(self, session: Any, fingerprints: Dict[str, str]) -> None:
        """Persist the shared fingerprint store (search + pre-activation)."""
        if session is None:
            return
        session.update_state(
            {_DISCOVERED_TOOL_FINGERPRINTS_KEY: _encode_name_map(fingerprints)}
        )

    def _set_discovered_tools(
        self,
        session: Any,
        names: List[str],
        *,
        fingerprints: Optional[Dict[str, str]] = None,
    ) -> None:
        if session is None:
            return
        normalized_names = list(
            dict.fromkeys(str(name).strip() for name in names if str(name).strip())
        )
        discovered_fingerprints = self._get_discovered_tool_fingerprints(session) or {}
        if fingerprints is not None:
            discovered_fingerprints.update(
                {
                    str(name).strip(): str(fingerprint).strip()
                    for name, fingerprint in fingerprints.items()
                    if str(name).strip() and str(fingerprint).strip()
                }
            )
        # The fingerprint store is SHARED by both authorization channels
        # (search hits and skill pre-activations). Trimming to the search
        # list alone would erase a pre-activated tool's fingerprint — the
        # next tool_call would then see a missing expected fingerprint and
        # wrongly revoke the authorization. Keep every still-live channel's
        # entries: this search list plus the current pre-activated names.
        fingerprint_keep = set(normalized_names) | set(
            self._get_preactivated_names(session)
        )
        session.update_state(
            {
                _DISCOVERED_TOOLS_KEY: normalized_names,
                _DISCOVERED_TOOL_FINGERPRINTS_KEY: _encode_name_map(
                    {
                        name: discovered_fingerprints[name]
                        for name in fingerprint_keep
                        if name in discovered_fingerprints
                    }
                ),
            }
        )

    def _invalidate_discovered_tools(self, session: Any, names: Set[str]) -> None:
        """Forget search authorizations for changed or removed deferred tools."""

        if session is None or not names:
            return
        current = self._get_discovered_tools(session)
        retained = [tool_name for tool_name in current if tool_name not in names]
        if retained != current:
            self._set_discovered_tools(session, retained)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Allow direct tools and only wrapper-dispatched deferred tools."""
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        if not tool_name or tool_name in self._meta_tool_names:
            return

        session = getattr(ctx, "session", None)
        ability_manager = getattr(ctx.agent, "ability_manager", None)
        card = ability_manager.get(tool_name) if ability_manager is not None else None
        if not isinstance(card, ToolCard):
            if (
                ctx.extra.get(_NESTED_TOOL_CALL_KEY)
                and tool_name in self._get_discovered_tools(session)
                and tool_name in {
                    str(getattr(tool, "name", "") or "")
                    for tool in self._cached_all_tool_infos
                }
            ):
                return
            self._reject_tool_call(ctx, f"Unknown tool '{tool_name}'.")
            return

        exposure = getattr(card, "exposure", ToolExposure.DIRECT)
        if exposure == ToolExposure.DIRECT:
            return

        if (
            ctx.extra.get(_NESTED_TOOL_CALL_KEY)
            and tool_name in (
                set(self._get_discovered_tools(session))
                | set(self._get_preactivated_names(session))
            )
        ):
            # Isolated rail tests and lightweight adapters may expose only the
            # cached ToolInfo inventory. The real AbilityManager path still
            # requires a registered card above; the fallback only confirms
            # that the name came from one of this rail's two authorization
            # channels (a search hit or a skill pre-activation).
            return

        self._reject_tool_call(ctx, self._unauthorized_tool_hint(tool_name))

    def _stale_authorization_hint(self, tool_name: str) -> str:
        """Rejection message for a stale authorization (drifted/missing schema).

        A searchable tool is re-found through tool_search; a skill-gated
        (``searchable: False``) tool cannot be searched — its unlock path is
        re-activating the skill that lists it.
        """
        card = self._lookup_card(tool_name)
        if card is not None and self._is_preactivated_card(card):
            return (
                f"Skill-gated tool '{tool_name}' has changed. Activate the "
                "skill that lists it (skill_tool) again."
            )
        return (
            f"Deferred tool '{tool_name}' has changed; search it "
            "again before calling it."
        )

    def _lookup_card(self, tool_name: str) -> Optional[ToolCard]:
        """The registered card by name through the captured registry."""
        ability_manager = self._tool_search_registry
        get = getattr(ability_manager, "get", None)
        card = get(tool_name) if callable(get) else None
        return card if isinstance(card, ToolCard) else None

    def _drop_stale_authorization(self, session: Any, tool_name: str) -> None:
        """Drop a stale authorization precisely (both channels, by name)."""
        preactivated = [
            name for name in self._get_preactivated_names(session)
            if name != tool_name
        ]
        self._set_preactivated_names(session, preactivated)
        # Remove the tool from EVERY source's grant list in the per-source
        # ledger (not just the union name set) so a later revoke by source
        # does not resurrect or miscount it.
        ledger = self._get_preactivated_map(session)
        cleaned_ledger = {
            source: [name for name in names if name != tool_name]
            for source, names in ledger.items()
        }
        self._set_preactivated_map(session, cleaned_ledger)
        discovered = [
            name for name in self._get_discovered_tools(session)
            if name != tool_name
        ]
        self._set_discovered_tools(session, discovered)
        # Pop the one stale fingerprint directly: a re-trim through the
        # search write path is list-based and could again drop unrelated
        # pre-activated entries.
        fingerprints = self._get_discovered_tool_fingerprints(session) or {}
        if tool_name in fingerprints:
            fingerprints = {
                name: fp for name, fp in fingerprints.items() if name != tool_name
            }
            self._set_discovered_tool_fingerprints(session, fingerprints)

    def _unauthorized_tool_hint(self, tool_name: str) -> str:
        """Rejection message that tells the model how to unlock the tool.

        Pre-activated tools (``searchable: False``) are unlocked by
        activating the skill that lists them — pointing them at
        ``tool_search`` would be a dead end, since they never appear in
        search results. Ordinary deferred tools keep the search hint.
        """
        ability_manager = getattr(self, "_tool_search_registry", None)
        get = getattr(ability_manager, "get", None)
        card = get(tool_name) if callable(get) else None
        if isinstance(card, ToolCard) and self._is_preactivated_card(card):
            return (
                f"Skill-gated tool '{tool_name}' is not callable yet. "
                "Activate the skill that lists it (call skill_tool to read "
                "its SKILL.md) first."
            )
        return (
            f"Deferred tool '{tool_name}' must be returned by tool_search "
            "before it can be called."
        )

    @staticmethod
    def _reject_tool_call(ctx: AgentCallbackContext, message: str) -> None:
        """Prevent execution and provide a normal tool result to the model."""
        inputs = getattr(ctx, "inputs", None)
        tool_call = getattr(inputs, "tool_call", None)
        tool_call_id = str(getattr(tool_call, "id", "") or "")
        if not tool_call_id:
            tool_call_id = "unknown-tool-call"
        from openjiuwen.core.foundation.llm.schema.message import ToolMessage

        if hasattr(ctx, "extra"):
            ctx.extra["_skip_tool"] = True
        if inputs is not None:
            inputs.tool_result = {"error": message, "success": False}
            inputs.tool_msg = ToolMessage(content=message, tool_call_id=tool_call_id)

    @staticmethod
    def _build_tool_schema(tool: ToolInfo) -> Dict[str, Any]:
        """Return the exact model-callable schema represented by ToolInfo."""
        return {
            "name": str(getattr(tool, "name", "") or ""),
            "description": str(getattr(tool, "description", "") or ""),
            "parameters": ProgressiveToolRail._safe_serialize_parameters(
                getattr(tool, "parameters", None)
            ),
        }

    async def _sync_deferred_tool_attachment(
        self,
        ctx: AgentCallbackContext,
        *,
        current_tools: Optional[Dict[str, str]] = None,
        catalog_in_attachment: bool = False,
        force_rebuild: bool = False,
    ) -> None:
        """Publish only changes after the initial static catalog.

        The initial deferred-tool directory is captured in the stable system
        prompt for the session.  This attachment section is therefore empty on
        the first unchanged turn and is created only when the registered
        deferred catalog changes.  A full attachment snapshot is still used
        after context compaction or a bounded number of deltas.
        """

        session = getattr(ctx, "session", None)
        if session is None:
            return

        agent = getattr(ctx, "agent", None)
        manager = getattr(agent, "prompt_attachment_manager", None)
        add_section = getattr(manager, "add_section", None)
        if not callable(add_section):
            return

        session_id = self._get_attachment_session_id(ctx)
        if not session_id:
            return

        language = self._resolve_catalog_language(agent)
        current_tools = dict(
            current_tools
            if current_tools is not None
            else self._collect_deferred_tool_descriptions(agent)
        )
        current_tools = self._normalize_deferred_catalog(current_tools) or {}
        current_fingerprints = self._collect_deferred_tool_fingerprints(agent)
        registry_revision = self._get_registry_revision(agent)
        state = _decode_name_map(session.get_state(_DEFERRED_TOOL_CATALOG_STATE_KEY)) or {}

        initial_tools = self._normalize_deferred_catalog(state.get("initial_tools"))
        if initial_tools is None:
            initial_tools = dict(current_tools)
        initial_fingerprints = self._normalize_deferred_catalog(
            state.get(_DEFERRED_TOOL_CATALOG_INITIAL_FINGERPRINTS_STATE_KEY)
        )
        if initial_fingerprints is None:
            initial_fingerprints = dict(current_fingerprints)

        previous_tools = self._normalize_deferred_catalog(state.get("tools")) or {}
        previous_fingerprints = self._normalize_deferred_catalog(
            state.get(_DEFERRED_TOOL_CATALOG_FINGERPRINTS_STATE_KEY)
        )
        if previous_fingerprints is None:
            previous_fingerprints = {}
        initialized = bool(state.get("initialized"))
        previous_language = str(state.get("language") or "")
        try:
            # This is the last directory version, not the next attachment
            # write number.  It is incremented only after a real catalog diff
            # is found below.
            version = int(state.get("version", 1) or 1)
        except (TypeError, ValueError):
            version = 1
        version = max(version, 1)
        try:
            delta_count = int(state.get("delta_count", 0) or 0)
        except (TypeError, ValueError):
            delta_count = 0

        # Session state is normally persistent, but a hot reload, adapter
        # recreation, or a lightweight host can hand the rail a fresh Session
        # object.  The attachment manager still owns the latest materialized
        # directory in that case.  Recover that directory before calculating
        # the diff; otherwise the same removal/addition can be emitted again
        # with a new catalog version on every turn.
        existing_attachment = await self._get_deferred_tool_attachment(
            manager,
            session_id,
        )
        attachment_metadata = getattr(existing_attachment, "metadata", {}) or {}
        attachment_tools = self._normalize_deferred_catalog(
            attachment_metadata.get(_DEFERRED_TOOL_CATALOG_METADATA_KEY)
            if isinstance(attachment_metadata, dict)
            else None
        )
        if attachment_tools is not None:
            previous_tools = attachment_tools
            initialized = True
            attachment_fingerprints = self._normalize_deferred_catalog(
                attachment_metadata.get(_DEFERRED_TOOL_CATALOG_FINGERPRINTS_METADATA_KEY)
                if isinstance(attachment_metadata, dict)
                else None
            )
            if attachment_fingerprints is not None:
                previous_fingerprints = attachment_fingerprints
            attachment_language = (
                str(attachment_metadata.get("catalog_language") or "")
                if isinstance(attachment_metadata, dict)
                else ""
            )
            if attachment_language:
                previous_language = attachment_language
            try:
                attachment_version = int(
                    attachment_metadata.get("catalog_version", 0) or 0
                )
            except (TypeError, ValueError):
                attachment_version = 0
            if attachment_version:
                # The attachment stores the last materialized directory.  A
                # recovery snapshot must keep its directory version; only a
                # real diff below advances it.
                version = max(version, attachment_version)
            try:
                attachment_delta_count = int(
                    attachment_metadata.get("delta_count", 0) or 0
                )
            except (TypeError, ValueError):
                attachment_delta_count = 0
            if attachment_delta_count:
                delta_count = attachment_delta_count

        has_snapshot = False
        has_history_snapshot = getattr(manager, "has_history_snapshot", None)
        context = getattr(ctx, "context", None)
        if callable(has_history_snapshot) and context is not None:
            try:
                has_snapshot = bool(has_history_snapshot(context, session_id))
            except Exception as exc:
                logger.debug(
                    "[ProgressiveToolRail] failed to inspect attachment history: %s",
                    exc,
                )

        baseline_tools = previous_tools if initialized else initial_tools
        baseline_fingerprints = (
            previous_fingerprints if initialized else initial_fingerprints
        )
        added = {
            name: description
            for name, description in current_tools.items()
            if name not in baseline_tools
        }
        updated: Dict[str, str] = {}
        for name, description in current_tools.items():
            if name not in baseline_tools:
                continue
            if baseline_tools[name] != description:
                updated[name] = description
                continue
            if baseline_fingerprints.get(name) != current_fingerprints.get(name):
                updated[name] = description
        removed = sorted(name for name in baseline_tools if name not in current_tools)
        changed = bool(added or updated or removed)
        next_version = version + 1 if changed else version

        # Search authorizations are tied to the catalog entry that was
        # returned. Keep authorizations for unchanged tools, but invalidate
        # entries whose deferred card was modified or removed before the next
        # model call. This is the runtime counterpart of the directory update
        # wording: an old search result must not revive a changed/deleted tool.
        invalidated_names = set(updated) | set(removed)
        if invalidated_names:
            self._invalidate_discovered_tools(session, invalidated_names)

        missing_catalog = catalog_in_attachment and bool(current_tools) and existing_attachment is None
        if force_rebuild or missing_catalog:
            version = next_version
            next_delta_count = 0
            mode = "snapshot"
            content = render_deferred_tool_catalog_snapshot(current_tools, language=str(language), version=version)
        elif not initialized:
            # The initial static prompt is the baseline.  If registration
            # changed between startup and the first model call, report that
            # difference as the first attachment; otherwise emit nothing.
            if not changed:
                session.update_state(
                    {
                        _DEFERRED_TOOL_CATALOG_STATE_KEY: _encode_name_map(
                            {
                                **state,
                                "initialized": True,
                                "version": version,
                                "delta_count": 0,
                                "language": str(language),
                                "initial_tools": dict(initial_tools),
                                "tools": dict(current_tools),
                                _DEFERRED_TOOL_CATALOG_INITIAL_FINGERPRINTS_STATE_KEY: dict(
                                    initial_fingerprints
                                ),
                                _DEFERRED_TOOL_CATALOG_FINGERPRINTS_STATE_KEY: dict(
                                    current_fingerprints
                                ),
                                _DEFERRED_TOOL_REGISTRY_REVISION_METADATA_KEY: registry_revision,
                            }
                        )
                    }
                )
                return

            force_snapshot = False
            version = next_version
            next_delta_count = 1
            mode = "delta"
            content = render_deferred_tool_catalog_delta(
                added,
                updated,
                removed,
                language=str(language),
                version=version,
            )
        else:
            force_snapshot = (
                not has_snapshot
                or previous_language != str(language)
                or delta_count >= _DEFERRED_TOOL_FULL_SNAPSHOT_INTERVAL
            )
            if initialized and not force_snapshot and not changed:
                return

            if force_snapshot:
                version = next_version
                content = render_deferred_tool_catalog_snapshot(
                    current_tools,
                    language=str(language),
                    version=version,
                )
                mode = "snapshot"
                next_delta_count = 0
            else:
                version = next_version
                content = render_deferred_tool_catalog_delta(
                    added,
                    updated,
                    removed,
                    language=str(language),
                    version=version,
                )
                mode = "delta"
                next_delta_count = delta_count + 1

        try:
            await add_section(
                session_id=session_id,
                section=_DEFERRED_TOOL_ATTACHMENT_SECTION,
                content=content,
                kind=PromptAttachmentKind.TOOL,
                source=_DEFERRED_TOOL_ATTACHMENT_SOURCE,
                priority=75,
                metadata={
                    "catalog_version": version,
                    "catalog_mode": mode,
                    "catalog_language": str(language),
                    "delta_count": next_delta_count,
                    _DEFERRED_TOOL_CATALOG_METADATA_KEY: dict(current_tools),
                    _DEFERRED_TOOL_CATALOG_FINGERPRINTS_METADATA_KEY: dict(
                        current_fingerprints
                    ),
                    _DEFERRED_TOOL_REGISTRY_REVISION_METADATA_KEY: registry_revision,
                },
                content_kind="text/markdown",
            )
        except Exception as exc:
            if force_rebuild:
                raise
            logger.warning(
                "[ProgressiveToolRail] failed to update deferred-tool attachment: %s",
                exc,
            )
            return

        session.update_state(
            {
                _DEFERRED_TOOL_CATALOG_STATE_KEY: _encode_name_map(
                    {
                        "initialized": True,
                        "version": version,
                        "delta_count": next_delta_count,
                        "language": str(language),
                        "initial_tools": dict(initial_tools),
                        "tools": dict(current_tools),
                        _DEFERRED_TOOL_CATALOG_INITIAL_FINGERPRINTS_STATE_KEY: dict(
                            initial_fingerprints
                        ),
                        _DEFERRED_TOOL_CATALOG_FINGERPRINTS_STATE_KEY: dict(
                            current_fingerprints
                        ),
                        _DEFERRED_TOOL_REGISTRY_REVISION_METADATA_KEY: registry_revision,
                    }
                )
            }
        )

    @staticmethod
    def _normalize_deferred_catalog(value: Any) -> Optional[Dict[str, str]]:
        """Normalize a serialized deferred-tool directory.

        ``None`` means that no recoverable catalog was supplied.  An empty
        dictionary is a valid catalog: it represents a session whose current
        deferred registry is empty and must not be confused with missing
        state.
        """

        if value is None:
            return None
        if not isinstance(value, dict):
            return None
        # Nested dicts are dotted names expanded by legacy state; drop them.
        return dict(sorted({
            str(name): str(description or "")
            for name, description in value.items()
            if str(name).strip() and not isinstance(description, dict)
        }.items()))

    @staticmethod
    def _get_registry_revision(agent: Any = None) -> Optional[int]:
        """Return the ability-registry revision when the host provides it."""

        ability_manager = getattr(agent, "ability_manager", None)
        revision = getattr(ability_manager, "registry_revision", None)
        return int(revision) if isinstance(revision, int) else None

    @staticmethod
    async def _get_deferred_tool_attachment(
        manager: Any,
        session_id: str,
    ) -> Any:
        """Read the currently materialized deferred catalog attachment."""

        list_by_filter = getattr(manager, "list_by_filter", None)
        if not callable(list_by_filter):
            return None
        try:
            result = list_by_filter(
                session_id=session_id,
                section=_DEFERRED_TOOL_ATTACHMENT_SECTION,
                source=_DEFERRED_TOOL_ATTACHMENT_SOURCE,
            )
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, (list, tuple)) and result:
                return result[0]
        except Exception as exc:
            logger.debug(
                "[ProgressiveToolRail] failed to recover deferred-tool attachment: %s",
                exc,
            )
        return None

    @staticmethod
    def _get_attachment_session_id(ctx: AgentCallbackContext) -> Optional[str]:
        """Resolve a session id without requiring every callback test double."""

        session = getattr(ctx, "session", None)
        get_session_id = getattr(session, "get_session_id", None)
        if callable(get_session_id):
            try:
                session_id = get_session_id()
                if session_id:
                    return str(session_id)
            except Exception as exc:
                logger.debug(
                    "[ProgressiveToolRail] failed to resolve session id from "
                    "session.get_session_id: %s",
                    exc,
                )

        session_id = getattr(session, "session_id", None)
        if session_id:
            return str(session_id)

        context = getattr(ctx, "context", None)
        get_context_session_id = getattr(context, "session_id", None)
        if callable(get_context_session_id):
            try:
                session_id = get_context_session_id()
                if session_id:
                    return str(session_id)
            except Exception as exc:
                logger.debug(
                    "[ProgressiveToolRail] failed to resolve session id from "
                    "context.session_id: %s",
                    exc,
                )
        elif get_context_session_id:
            return str(get_context_session_id)
        return None

    def _collect_deferred_tool_descriptions(self, agent: Any = None) -> Dict[str, str]:
        """Read the current deferred-tool directory in deterministic order."""
        descriptions = {
            str(getattr(document.tool_info, "name", "") or ""): (
                document.display_description
            )
            for document in self._list_registered_deferred_tool_documents(agent)
            if str(getattr(document.tool_info, "name", "") or "")
        }
        return dict(sorted(descriptions.items()))

    def _collect_deferred_tool_fingerprints(self, agent: Any = None) -> Dict[str, str]:
        """Read schema-aware versions of the current deferred-tool directory."""
        fingerprints = {
            str(getattr(tool, "name", "") or ""): BM25ToolIndex.tool_fingerprint(tool)
            for tool in self._list_registered_deferred_tool_infos(agent)
            if str(getattr(tool, "name", "") or "")
        }
        return dict(sorted(fingerprints.items()))

    def _ensure_initial_deferred_catalog(
        self,
        ctx: AgentCallbackContext,
        *,
        current_tools: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """Capture the session's immutable initial deferred-tool directory."""
        session = getattr(ctx, "session", None)
        agent = getattr(ctx, "agent", None)
        if session is None:
            return dict(
                current_tools
                if current_tools is not None
                else self._collect_deferred_tool_descriptions(agent)
            )

        state = _decode_name_map(session.get_state(_DEFERRED_TOOL_CATALOG_STATE_KEY)) or {}

        initial_tools = self._normalize_deferred_catalog(state.get("initial_tools"))
        if initial_tools is not None:
            return initial_tools

        if current_tools is None:
            current_tools = self._collect_deferred_tool_descriptions(agent)
        seed_tools = (
            state.get("tools")
            if state.get("initialized") and isinstance(state.get("tools"), dict)
            else current_tools
        )
        initial_tools = self._normalize_deferred_catalog(seed_tools) or {}
        session.update_state(
            {
                _DEFERRED_TOOL_CATALOG_STATE_KEY: _encode_name_map(
                    {
                        **state,
                        "initial_tools": dict(initial_tools),
                    }
                )
            }
        )
        return initial_tools

    def _append_trace(self, session: Any, event: Dict[str, Any]) -> None:
        """Append progressive-tool discovery trace into session state."""
        if session is None:
            return
        trace = session.get_state(_DISCOVERY_TRACE_KEY)
        if not isinstance(trace, list):
            trace = []
        trace.append(event)
        session.update_state({_DISCOVERY_TRACE_KEY: trace})

    @staticmethod
    def _build_tool_summary(tool: ToolInfo, *, detail_level: int = 1) -> Dict[str, Any]:
        """Build structured tool summary payload."""
        name = str(getattr(tool, "name", "") or "")
        description = str(getattr(tool, "description", "") or "")
        parameters = getattr(tool, "parameters", None)

        payload: Dict[str, Any] = {
            "name": name,
            "description": description,
        }

        if detail_level >= 2:
            payload["parameter_summary"] = ProgressiveToolRail._parameters_summary(parameters)

        if detail_level >= 3:
            payload["parameters"] = ProgressiveToolRail._safe_serialize_parameters(parameters)

        return payload

    @staticmethod
    def _safe_serialize_parameters(parameters: Any) -> Any:
        """Safely serialize tool parameter schema."""
        try:
            if inspect.isclass(parameters) and issubclass(parameters, BaseModel):
                try:
                    return parameters.model_json_schema()
                except Exception:
                    return str(parameters)
            if isinstance(parameters, dict):
                return parameters
            return str(parameters)
        except Exception as exc:
            logger.warning(f"[ProgressiveToolRail] failed to serialize parameters: {exc}")
            return str(parameters)

    @staticmethod
    def _parameters_summary(parameters: Any) -> str:
        """Build a short textual summary of parameters."""
        try:
            if inspect.isclass(parameters) and issubclass(parameters, BaseModel):
                fields = getattr(parameters, "model_fields", None)
                if isinstance(fields, dict):
                    names = list(fields.keys())
                    return f"fields: {', '.join(names)}" if names else "no declared fields"

            if isinstance(parameters, dict):
                props = parameters.get("properties")
                if isinstance(props, dict) and props:
                    return f"fields: {', '.join(props.keys())}"
                if parameters:
                    return f"schema keys: {', '.join(parameters.keys())}"
                return "empty schema"

            if parameters is None:
                return "no parameters"

            return str(parameters)
        except Exception as exc:
            logger.warning(f"[ProgressiveToolRail] failed to summarize parameters: {exc}")
            return "parameter summary unavailable"

    @staticmethod
    def _parameters_to_text(parameters: Any) -> str:
        """Flatten parameter summary and raw schema into searchable text."""
        summary = ProgressiveToolRail._parameters_summary(parameters)
        raw = ProgressiveToolRail._safe_serialize_parameters(parameters)
        return f"{summary} {raw}"

    @staticmethod
    def _get_prompt_builder(ctx: AgentCallbackContext) -> SystemPromptBuilder:
        """Fetch persistent SystemPromptBuilder from agent."""
        agent = getattr(ctx, "agent", None)
        if agent is None:
            raise RuntimeError("ProgressiveToolRail requires ctx.agent to exist.")

        builder = getattr(agent, "system_prompt_builder", None)
        if not isinstance(builder, SystemPromptBuilder):
            raise RuntimeError(
                "ProgressiveToolRail requires agent.system_prompt_builder "
                "to be an instance of SystemPromptBuilder."
            )
        return builder

__all__ = [
    "ProgressiveToolRail",
]
