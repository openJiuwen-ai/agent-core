# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillUseRail implementation for DeepAgent."""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import time
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

import yaml

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.prompts.sections.skills import (
    build_all_mode_skill_prompt,
    build_skill_line,
    build_skill_lines,
    build_skills_section,
)
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentKind
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.rails._multimodal import should_enable_read_image_multimodal
from openjiuwen.harness.tools import BashTool, CodeTool, ReadFileTool, ListSkillTool, SkillTool
from openjiuwen.agent_evolving.checkpointing import EvolutionStore

# Per-task skill name for tool-call attribution.
# ContextVar is a same-task fast path; session state is the cross-tool source of
# truth (tool execution contexts often do not inherit the ContextVar binding).
# Set only after skill_tool succeeds; cleared at end of invoke.
_current_skill_name: ContextVar[Optional[str]] = ContextVar(
    "current_skill_name",
    default=None,
)

# Top-level AgentSession global_state key (not nested under skill_use baseline).
_CURRENT_SKILL_SESSION_KEY = "current_skill_name"


def _read_session_current_skill_name(session: Any) -> Optional[str]:
    """Read active skill name from session state, or None when unset/unavailable."""
    if session is None or not callable(getattr(session, "get_state", None)):
        return None
    try:
        stored = session.get_state(_CURRENT_SKILL_SESSION_KEY)
    except Exception:
        logger.debug("read current_skill_name from session failed", exc_info=True)
        return None
    if stored is None:
        return None
    cleaned = str(stored).strip()
    return cleaned or None


def _write_session_current_skill_name(session: Any, name: Optional[str]) -> None:
    """Persist or clear active skill name on session state when supported."""
    if session is None or not callable(getattr(session, "update_state", None)):
        return
    cleaned = str(name or "").strip() or None
    try:
        session.update_state({_CURRENT_SKILL_SESSION_KEY: cleaned})
    except Exception:
        logger.debug("write current_skill_name to session failed", exc_info=True)


def get_current_skill_name(session: Any = None) -> Optional[str]:
    """Return the active skill name, or None when unset.

    When ``session`` is provided, session state is preferred (survives tool
    execution context switches). ContextVar is used as a same-task fast path
    when session has no binding or is omitted.
    """
    if session is not None:
        stored = _read_session_current_skill_name(session)
        if stored is not None:
            return stored
    name = _current_skill_name.get()
    if name is None:
        return None
    cleaned = str(name).strip()
    return cleaned or None


def set_current_skill_name(name: str, session: Any = None) -> Token[Optional[str]]:
    """Bind the active skill name for the current task.

    Always updates the ContextVar. When ``session`` is provided, also persists
    to session state so later tool rails can resolve ``source_skill``.
    Returns a ContextVar reset token.
    """
    cleaned = str(name or "").strip() or None
    token = _current_skill_name.set(cleaned)
    if session is not None:
        _write_session_current_skill_name(session, cleaned)
    return token


def clear_current_skill_name(session: Any = None) -> Token[Optional[str]]:
    """Clear the active skill name.

    Always clears the ContextVar. When ``session`` is provided, also clears
    session state. Returns a ContextVar reset token.
    """
    token = _current_skill_name.set(None)
    if session is not None:
        _write_session_current_skill_name(session, None)
    return token

# Lines read when probing a SKILL.md for its YAML front matter. Bodies run to
# tens of KB while the front matter is a handful of lines; a file whose front
# matter does not fit within this budget falls back to a full read.
_FRONT_MATTER_PROBE_LINES = 64

# Catalog path reads only YAML frontmatter from SKILL.md (no markdown body).
_FRONTMATTER_READ_LIMIT = 65536

# Process-level catalog index: resolved skill dir → (mtime, Skill).
# Survives SkillUseRail rebuilds across sessions so cold-start ④ does not
# re-read every SKILL.md. Body stays lazy via SkillTool.
_PROCESS_SKILL_INDEX: Dict[str, Tuple[float, Skill]] = {}

# Errors pathlib's exists()/is_dir() report as "no such path"; any other OSError propagates.
_MISSING_PATH_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
_MISSING_PATH_WINERRORS = (21, 123, 1921)


def _is_missing_path_error(exc: OSError) -> bool:
    return exc.errno in _MISSING_PATH_ERRNOS or getattr(exc, "winerror", None) in _MISSING_PATH_WINERRORS


def _read_local_frontmatter_prefix(
    path: Path,
    *,
    limit: int = _FRONTMATTER_READ_LIMIT,
) -> str:
    """Read SKILL.md until the closing frontmatter ``---`` (catalog path; no body)."""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        first = handle.read(3)
        if first != "---":
            rest = handle.read(max(0, limit - len(first)))
            return first + rest
        parts: List[str] = [first]
        total = len(first)
        line = handle.readline()
        if line:
            parts.append(line)
            total += len(line)
        while total < limit:
            line = handle.readline()
            if not line:
                break
            parts.append(line)
            total += len(line)
            if line.strip() == "---":
                break
        return "".join(parts)


def _extract_frontmatter_yaml_and_body(text: str) -> tuple[Optional[str], str]:
    """Split SKILL.md on line-level ``---`` fences.

    Only a line whose strip is exactly ``---`` is a fence, so Markdown
    ``|---|---|`` inside a quoted description is not treated as a closer.
    No fence pair → ``(None, text)``; the skill is still indexed by folder name.
    """
    if not text:
        return None, text
    source = text[1:] if text.startswith("\ufeff") else text
    lines = source.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            body_start = index + 1
            return "\n".join(lines[1:index]), "\n".join(lines[body_start:])
    return None, text


def _load_frontmatter_mapping(yaml_block: str) -> Optional[dict]:
    """Parse a YAML frontmatter block; return None on malformed YAML."""
    try:
        yaml_data = yaml.safe_load(yaml_block) or {}
    except yaml.YAMLError:
        return None
    return yaml_data if isinstance(yaml_data, dict) else None


def _parse_frontmatter_yaml(text: str) -> Optional[dict]:
    """Load frontmatter mapping for catalog ``name`` / ``description``. Never raises."""
    yaml_block, _ = _extract_frontmatter_yaml_and_body(text)
    if yaml_block is None:
        return None
    return _load_frontmatter_mapping(yaml_block)


def clear_process_skill_index() -> None:
    """Clear the process-level skill catalog index (tests / forced refresh)."""
    _PROCESS_SKILL_INDEX.clear()


def _is_provider_baseline_entry(item: Any) -> bool:
    """Return whether a persisted baseline entry came from ``skill_meta_provider``.

    Baselines written before this version marked provider entries with
    ``remote: true`` instead of ``source``; ``schema_version`` did not change, so
    an upgraded session still loads them. Both markers therefore count: reading
    only the new one would make such an entry look host-scanned and serve its
    sandbox directory after the name switched to a host-scanned skill.
    """
    if not isinstance(item, dict):
        return False
    if not item.get("name"):
        return False
    if item.get("source") == "provider":
        return True
    return item.get("remote") is True


def _catalog_name_and_description(yaml_data: Optional[dict]) -> Optional[tuple[str, str]]:
    """Return ``(name, description)`` from frontmatter, or None if not a valid skill.

    Agent Skills (agentskills.io / Claude Skills) require both fields; missing or
    unparsable frontmatter means the directory is not indexed as a skill.
    """
    if not yaml_data:
        return None
    name = str(yaml_data.get("name") or "").strip()
    description = str(yaml_data.get("description") or "").strip()
    if not name or not description:
        return None
    return name, description


def _skill_from_frontmatter_local(
    skill_dir: Path, update_at: float
) -> Optional[Skill]:
    """Build a catalog Skill from local frontmatter only (no SysOp, no body).

    Returns None when SKILL.md has no usable ``name`` + ``description``.
    """
    skill_md_path = skill_dir / "SKILL.md"
    yaml_data = None
    try:
        prefix = _read_local_frontmatter_prefix(skill_md_path)
        yaml_data = _parse_frontmatter_yaml(prefix)
    except OSError as exc:
        logger.debug(
            "[SkillUseRail] local frontmatter read failed path=%s err=%s",
            skill_md_path,
            exc,
        )
        return None
    fields = _catalog_name_and_description(yaml_data)
    if fields is None:
        return None
    name, description = fields
    skill = Skill(
        name=name,
        description=description,
        directory=skill_dir,
    )
    try:
        setattr(skill, "update_at", update_at)
    except (AttributeError, TypeError, ValueError):
        pass
    return skill


def warmup_process_skill_index(
    skills_dir: Union[str, List[str]],
    *,
    enabled_skills: Optional[Union[str, List[str]]] = None,
    disabled_skills: Optional[Union[str, List[str]]] = None,
) -> Dict[str, Any]:
    """Warm the process skill index by reading frontmatter only (sync, no SysOp).

    Intended for AgentServer listen-after background warmup so the first chat
    can hit ``cache=hit``. Safe to call repeatedly; mtime mismatch refreshes.

    Returns:
        Stats dict: ``scanned``, ``kept``, ``filled``, ``hits``, ``cost_ms``.
    """
    t0 = time.perf_counter()
    enabled = SkillUseRail.normalize_name_set(enabled_skills)
    disabled = SkillUseRail.normalize_name_set(disabled_skills)
    roots = SkillUseRail.normalize_skill_dirs(skills_dir)
    scanned = 0
    kept = 0
    filled = 0
    hits = 0

    def _allowed(name: str) -> bool:
        if enabled and name not in enabled:
            return False
        if name in disabled:
            return False
        return True

    for root in roots:
        if not root.is_dir():
            continue
        for item in sorted(root.iterdir(), key=lambda p: p.name):
            if not item.is_dir():
                continue
            scanned += 1
            if not _allowed(item.name):
                continue
            skill_md = item / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                key = str(item.resolve())
                update_at = skill_md.stat().st_mtime
            except OSError:
                continue
            proc = _PROCESS_SKILL_INDEX.get(key)
            if proc is not None and proc[0] == update_at:
                kept += 1
                hits += 1
                continue
            try:
                skill = _skill_from_frontmatter_local(item, update_at)
            except Exception as exc:
                logger.debug(
                    "[SkillUseRail] skill_index_warmup skip path=%s err=%s",
                    item,
                    exc,
                )
                continue
            if skill is None:
                logger.debug(
                    "[SkillUseRail] skill_index_warmup skip path=%s: "
                    "missing frontmatter name/description",
                    item,
                )
                continue
            kept += 1
            _PROCESS_SKILL_INDEX[key] = (update_at, skill)
            filled += 1

    cost_ms = (time.perf_counter() - t0) * 1000
    stats = {
        "scanned": scanned,
        "kept": kept,
        "filled": filled,
        "hits": hits,
        "entries": len(_PROCESS_SKILL_INDEX),
        "cost_ms": round(cost_ms, 1),
    }
    logger.info(
        "[SkillUseRail] skill_index_warmup scanned=%s kept=%s filled=%s hits=%s "
        "entries=%s cost_ms=%.1f",
        scanned,
        kept,
        filled,
        hits,
        stats["entries"],
        cost_ms,
    )
    return stats


class SkillUseRail(DeepAgentRail):
    """Rail that manages skill prompt injection and tool registration."""

    # Below the filesystem toolset tier (SysOperationRail / WorktreeRail, 100)
    # on purpose: ``init`` checks whether read_file / code / bash already have
    # an owner before contributing its own fallback copies, and that check only
    # means anything once the rails that own them for real have initialized.
    # Level with McpRail / SubagentRail, which register their own tools and
    # neither read nor write anything this rail touches.
    priority = 95

    SKILL_MODE_ALL = "all"
    SKILL_MODE_AUTO_LIST = "auto_list"
    _VALID_SKILL_MODES = {SKILL_MODE_ALL, SKILL_MODE_AUTO_LIST}
    _SESSION_STATE_KEY = "skill_use"
    _SESSION_STATE_SCHEMA_VERSION = 1
    _RUNTIME_ATTACHMENT_SECTION = "skills.runtime_changes"

    def __init__(
        self,
        skills_dir: Union[str, List[str]],
        *,
        skill_mode: str = SKILL_MODE_AUTO_LIST,
        list_skill_model: Optional[Model] = None,
        enable_cache: bool = True,
        include_tools: bool = True,
        enabled_skills: Optional[Union[str, List[str]]] = None,
        disabled_skills: Optional[Union[str, List[str]]] = None,
        evolution_store: Optional[EvolutionStore] = None,
        multimodal_skill_mode: str = "hint",
        skill_meta_provider: Optional[Callable[[], List[Skill]]] = None,
    ):
        """Initialize SkillUseRail.

        Args:
            skills_dir: Skill root directory or directories.
            skill_mode: Skill expose mode, supports:
                - "all": inject all enabled skills into system prompt
                - "auto_list": add list_skill tool and let model decide when to inspect skills
            list_skill_model: Optional model used by list_skill tool.
            enable_cache: Whether to cache loaded skills across invokes.
            include_tools: Whether to register read_file / code / bash tools.
            enabled_skills: Optional allow-list of skill names. Supports str or List[str].
            disabled_skills: Optional deny-list of skill names. Supports str or List[str].
            evolution_store: Optional EvolutionStore for progressive disclosure experience text.
            multimodal_skill_mode: ``hint`` (default), ``attach``, or ``branch``.
            skill_meta_provider: Optional callable returning metadata of skills whose
                SKILL.md lives only in the sandbox. Entries are merged into
                ``skills`` on every refresh, local skills win on a name clash,
                and a failing provider is treated as an empty list.
        """
        super().__init__()

        if skill_mode not in self._VALID_SKILL_MODES:
            raise ValueError(
                f"Unsupported skill_mode: {skill_mode}. "
                f"Expected one of {sorted(self._VALID_SKILL_MODES)}"
            )

        self.skills_dir = skills_dir
        self.skill_mode = skill_mode
        self.list_skill_model = list_skill_model
        self.enable_cache = enable_cache
        self.include_tools = include_tools
        self.enabled_skills = self.normalize_name_set(enabled_skills)
        self.disabled_skills = self.normalize_name_set(disabled_skills)
        self.evolution_store: Optional[EvolutionStore] = evolution_store
        self.multimodal_skill_mode = multimodal_skill_mode
        self.skill_meta_provider = skill_meta_provider

        self.skills: List[Skill] = []
        self.system_prompt_builder = None
        self.attachment_manager = None

        # Cache loaded skills across invokes.
        self._skill_cache: Dict[str, Skill] = {}
        self._skill_update_at: Dict[str, float] = {}
        self._skill_order: List[str] = []

        # Names that came from ``skill_meta_provider`` in the last merge. Provider
        # entries own their name, while their directory may live in a sandbox and
        # need not end with that name, so enable/disable filtering keys them by
        # ``skill.name`` instead of the directory's last segment.
        self._provider_skill_names: Set[str] = set()

        # Cache evolution experience texts per skill name.
        self._evolution_texts: Dict[str, str] = {}

        # Abilities this rail actually registered, mapped from tool name to the
        # exact card that was stored. The name is the ability-manager key
        # (``add_ability`` rewrites card ids, so an id is not a stable handle),
        # while the card identity tells uninit whether this rail is still the
        # owner or another rail has since taken the name over.
        self._owned_tool_cards: Dict[str, ToolCard] = {}

        # Snapshot of visible skill directories and SKILL.md mtimes.
        self._skills_snapshot_signature: Optional[Tuple[Tuple[str, float], ...]] = None
        # [PERF] before_invoke 目录扫描 TTL 缓存:默认 0(关闭,保持每轮增量
        # 刷新的既有语义);性能敏感部署经 SKILL_REFRESH_TTL_SECONDS 显式开启
        # (如 30),窗口内复用上次扫描结果,新装技能最迟 TTL 秒后可见。
        self._last_full_refresh_ts: Optional[float] = None
        try:
            self._skill_refresh_ttl_s = max(
                0.0, float(os.environ.get("SKILL_REFRESH_TTL_SECONDS", "0") or 0)
            )
        except ValueError:
            self._skill_refresh_ttl_s = 0.0

    @staticmethod
    def clear_process_skill_index() -> None:
        """Clear the process-level skill catalog index (tests / forced refresh)."""
        _PROCESS_SKILL_INDEX.clear()

    @property
    def skills_meta(self) -> List[Skill]:
        """Return all managed skills."""
        return list(self.skills)

    async def reload_skills(self) -> None:
        """Refresh managed skills immediately after skills_dir changes."""
        signature = await self._prepare_skills()
        await self._fetch_evolution_texts()
        await self._record_skills_snapshot_signature(signature)

    async def _record_skills_snapshot_signature(
        self, signature: Optional[Tuple[Tuple[str, float], ...]] = None
    ) -> None:
        if signature is None:
            signature = await asyncio.to_thread(self._build_skills_snapshot_signature)
        self._skills_snapshot_signature = signature

    def clear_skills(self) -> None:
        """Clear loaded skills and the public rail-managed cache."""
        self._skill_cache.clear()
        self._skill_update_at.clear()
        self._skill_order.clear()
        self.skills = []
        self._skills_snapshot_signature = None
        self._last_full_refresh_ts = None

    async def _prepare_skills(self) -> Optional[Tuple[Tuple[str, float], ...]]:
        """Refresh skills incrementally from skills_dir and apply filters.

        Directory names are filtered by enabled/disabled lists before any
        SKILL.md read; ``_filter_skills`` remains a safety net on the result.
        Provider entries from ``skill_meta_provider`` are merged *before* that
        final filter so the enable/disable lists apply to them as well.

        Return the observed snapshot for the base signature algorithm, or None
        when a subclass needs its own signature calculation after preparation.
        """
        if not self.enable_cache:
            self._skill_cache.clear()
            self._skill_update_at.clear()
            self._skill_order.clear()

        signature = await self._refresh_skills_incrementally()
        self.skills = self._filter_skills(
            self._merge_provider_skills(self._collect_skills_in_order())
        )
        # Subclasses may extend the signature with policy state or unfiltered
        # library entries. Only reuse a scan for the base signature algorithm.
        if (
            getattr(self._build_skills_snapshot_signature, "__func__", None)
            is SkillUseRail._build_skills_snapshot_signature
        ):
            return signature
        return None

    def _merge_provider_skills(self, local_skills: List[Skill]) -> List[Skill]:
        """Append provider skills from ``skill_meta_provider`` to the scan result.

        Names already taken by a local skill (or by an earlier provider entry)
        are skipped with a warning. Provider entries never enter the local scan
        caches; they live only in the returned list (and therefore in
        ``self.skills``).
        """
        # The filter keys provider entries by name, so the set is rebuilt on
        # every merge (including the empty cases below) instead of accumulating.
        self._provider_skill_names = set()
        provider = self.skill_meta_provider
        if provider is None:
            return local_skills

        try:
            provider_entries = provider() or []
        except Exception as exc:
            logger.warning(
                f"[SkillUseRail] skill_meta_provider failed, treat as empty: {exc}"
            )
            return local_skills

        merged = list(local_skills)
        seen_names = {skill.name for skill in merged}
        for entry in provider_entries:
            if not isinstance(entry, Skill) or not str(entry.name or "").strip():
                logger.warning(
                    "[SkillUseRail] skip invalid provider skill entry from skill_meta_provider: "
                    f"{entry!r}"
                )
                continue
            if entry.name in seen_names:
                logger.warning(
                    f"[SkillUseRail] duplicate skill name detected: '{entry.name}'. "
                    f"keep first loaded skill, skip provider entry '{entry.directory}'."
                )
                continue
            seen_names.add(entry.name)
            # Copy so the rail owns its object and never mutates provider state.
            # ``directory`` is normalised here because a provider may build the
            # entry without model validation, leaving a plain string whose
            # ``.name`` would raise downstream.
            merged.append(
                entry.model_copy(update={"directory": Path(str(entry.directory))})
            )
            self._provider_skill_names.add(entry.name)
        return merged

    def _filter_key(self, skill: Skill) -> str:
        """Return the enable/disable key of ``skill``.

        Scanned skills keep the historic directory-name key. Provider entries
        use ``skill.name``, since the directory of a sandbox skill need not end
        with the name the provider registered.
        """
        name = str(getattr(skill, "name", "") or "")
        if name and name in self._provider_skill_names:
            return name
        directory = getattr(skill, "directory", None)
        if directory is None:
            return name
        return Path(str(directory)).name

    def _is_skill_name_allowed(self, name: str) -> bool:
        """Return whether a skill directory/name should be loaded into the rail."""
        if self.enabled_skills and name not in self.enabled_skills:
            return False
        if name in self.disabled_skills:
            return False
        return True

    async def _refresh_skills_incrementally(self) -> Tuple[Tuple[str, float], ...]:
        """Refresh skills by loading only new or updated SKILL.md files.

        When ``enabled_skills`` / ``disabled_skills`` are set, skip disallowed
        directories before reading SKILL.md (filter-then-load).

        Uses a process-level mtime index so a new ``SkillUseRail`` instance
        (new session) does not re-read every SKILL.md. Catalog path only loads
        frontmatter; markdown body stays lazy via ``skill_tool``.

        Returns:
            Base-signature entries in scan order, including candidates whose
            frontmatter is rejected. Each mtime is observed before the awaited
            load, so later file edits remain visible to the next signature check.
        """
        roots = self.normalize_skill_dirs(self.skills_dir)
        if not roots:
            raise ValueError("skills_dir is empty")

        t0 = time.perf_counter()
        logger.info(
            "[SkillUseRail] filter_before_load=1 enabled=%s disabled=%s roots=%s",
            sorted(self.enabled_skills) if self.enabled_skills else [],
            sorted(self.disabled_skills) if self.disabled_skills else [],
            [str(r) for r in roots],
        )

        discovered_keys: Set[str] = set()
        ordered_keys: List[str] = []
        signature_entries: List[Tuple[str, float]] = []
        scan_counts = {"scanned": 0, "skipped": 0}
        loaded_or_cached = 0
        cache_hits = 0
        cache_misses = 0

        # Off the event loop: the scan stats every candidate on each refresh.
        candidates = await asyncio.to_thread(lambda: list(self._iter_skill_candidates(roots, scan_counts)))

        for item, key, update_at in candidates:
            # Rejected metadata stays in the snapshot, but not the skill cache.
            signature_entries.append((key, update_at))
            discovered_keys.add(key)
            ordered_keys.append(key)

            cached_skill = self._skill_cache.get(key)
            cached_update_at = self._skill_update_at.get(key)

            if cached_skill is not None and cached_update_at == update_at:
                cache_hits += 1
            else:
                skill: Optional[Skill] = None
                if self.enable_cache:
                    proc = _PROCESS_SKILL_INDEX.get(key)
                    if proc is not None and proc[0] == update_at:
                        skill = proc[1]
                        cache_hits += 1
                if skill is None:
                    skill = await self._load_skill(item, update_at)
                    cache_misses += 1
                    if skill is None:
                        discovered_keys.discard(key)
                        if ordered_keys and ordered_keys[-1] == key:
                            ordered_keys.pop()
                        continue
                    if self.enable_cache:
                        _PROCESS_SKILL_INDEX[key] = (update_at, skill)
                self._skill_cache[key] = skill
                self._skill_update_at[key] = update_at

            loaded_or_cached += 1

        stale_keys = [key for key in self._skill_cache.keys() if key not in discovered_keys]
        for key in stale_keys:
            self._skill_cache.pop(key, None)
            self._skill_update_at.pop(key, None)
            _PROCESS_SKILL_INDEX.pop(key, None)

        self._skill_order = [key for key in ordered_keys if key in self._skill_cache]

        if cache_misses == 0 and cache_hits > 0:
            cache_label = "hit"
        elif cache_hits == 0:
            cache_label = "miss"
        else:
            cache_label = "mixed"
        cost_ms = (time.perf_counter() - t0) * 1000
        logger.info(
            "[SkillUseRail] filter_before_load done scanned=%s skipped=%s kept=%s",
            scan_counts["scanned"],
            scan_counts["skipped"],
            loaded_or_cached,
        )
        logger.info(
            "[SkillUseRail] skill_index cache=%s hits=%s misses=%s entries=%s cost_ms=%.1f",
            cache_label,
            cache_hits,
            cache_misses,
            loaded_or_cached,
            cost_ms,
        )
        return tuple(signature_entries)

    async def _load_skill(self, skill_dir: Path, update_at: float) -> Optional[Skill]:
        """Load one skill from a skill directory.

        Returns None when frontmatter lacks required ``name`` / ``description``.
        """
        skill_md_path = skill_dir / "SKILL.md"

        yaml_data = None
        try:
            yaml_data = await self._load_front_matter(skill_md_path)
        except Exception as exc:
            logger.warning(f"Failed to load frontmatter from {skill_md_path}: {exc}")
            return None

        fields = _catalog_name_and_description(yaml_data)
        if fields is None:
            logger.debug(
                "[SkillUseRail] skip skill path=%s: missing frontmatter name/description",
                skill_dir,
            )
            return None
        name, description = fields
        skill = Skill(
            name=name,
            description=description,
            directory=skill_dir,
        )
        try:
            setattr(skill, "update_at", update_at)
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug(
                "[SkillUseRail] skip setting update_at for skill '%s': %s",
                skill.name,
                exc,
            )
        return skill

    def _collect_skills_in_order(self) -> List[Skill]:
        """Collect cached skills in directory traversal order and deduplicate by name."""
        collected: List[Skill] = []
        seen_names: Set[str] = set()

        for key in self._skill_order:
            skill = self._skill_cache.get(key)
            if skill is None:
                continue

            if skill.name in seen_names:
                logger.warning(
                    f"[SkillUseRail] duplicate skill name detected: '{skill.name}'. "
                    f"keep first loaded skill, skip '{skill.directory}'."
                )
                continue

            seen_names.add(skill.name)
            collected.append(skill)

        return collected

    def _filter_skills(self, skills: List[Skill]) -> List[Skill]:
        """Filter skills by enabled_skills and disabled_skills.

        Scanned skills are keyed by directory name (the historic behaviour);
        provider entries are keyed by ``skill.name`` (see ``_filter_key``).
        """
        return [
            skill
            for skill in skills
            if self._is_skill_name_allowed(self._filter_key(skill))
        ]

    def init(self, agent):
        """Register this rail's tools through the agent ability manager.

        Every tool is registered with ``AbilityManager.add_ability`` (card plus
        concrete instance) so the ability-manager card id and the
        resource-manager key stay consistent. Abilities already owned by another
        rail are left untouched; see the loop comment for why.
        """
        self.system_prompt_builder = getattr(agent, "system_prompt_builder", None)
        self.attachment_manager = getattr(agent, "prompt_attachment_manager", None)

        tools = []

        lang = agent.system_prompt_builder.language
        agent_id = getattr(getattr(agent, "card", None), "id", None)
        enable_read_image_multimodal = should_enable_read_image_multimodal(agent)

        tools.append(
            SkillTool(
                operation=self.sys_operation,
                get_skills=lambda session=None: self.get_skills_for_session(session),
                language=lang,
                agent_id=agent_id,
                multimodal_skill_mode=self.multimodal_skill_mode,
                enable_read_image_multimodal=enable_read_image_multimodal,
            ),
        )

        if self.include_tools:
            tools.extend(
                [
                    ReadFileTool(
                        self.sys_operation,
                        language=lang,
                        agent_id=agent_id,
                        enable_image_multimodal=enable_read_image_multimodal,
                        # 运行时按当前模型能力重判，init 值仅作回退。
                        image_multimodal_resolver=(
                            lambda: should_enable_read_image_multimodal(agent)
                        ),
                    ),
                    CodeTool(self.sys_operation, language=lang, agent_id=agent_id),
                    BashTool(self.sys_operation, language=lang, agent_id=agent_id),
                ]
            )

        if self.skill_mode == self.SKILL_MODE_AUTO_LIST:
            tools.append(
                ListSkillTool(
                    get_skills=lambda session=None: self.get_skills_for_session(session),
                    list_skill_model=self.list_skill_model,
                    language=lang,
                    agent_id=agent_id,
                )
            )

        ability_manager = getattr(agent, "ability_manager", None)
        if ability_manager is None:
            logger.warning(
                "[SkillUseRail] agent has no ability_manager; skill tools are not registered"
            )
            return

        for tool in tools:
            # ``include_tools`` only provides a *fallback* read_file / code /
            # bash set for hosts that mount no filesystem rail. When another
            # rail (typically SysOperationRail) already owns the ability, that
            # owner's instance carries policy this rail cannot reproduce
            # (read-only mode, bash deny patterns, an explicit multimodal
            # override), so defer to it instead of rebinding the shared
            # resource-manager entry behind its back.
            if ability_manager.get(tool.card.name) is not None:
                logger.debug(
                    "[SkillUseRail] ability '%s' is already registered by another "
                    "owner; skip the fallback registration",
                    tool.card.name,
                )
                continue
            try:
                # Register card + instance through the single entry point so the
                # ability-manager card id and the resource-manager key stay
                # consistent (stateful tools get an agent-qualified id).
                result = ability_manager.add_ability(tool.card, tool)
                if result.added:
                    self._owned_tool_cards[tool.card.name] = tool.card
            except Exception as exc:
                logger.warning(
                    f"[SkillUseRail] failed to register tool '{tool.card.name}' "
                    f"on ability_manager: {exc}"
                )

    def uninit(self, agent):
        """Remove the abilities this rail still owns from the agent."""
        ability_manager = getattr(agent, "ability_manager", None)
        if ability_manager is not None:
            for tool_name, tool_card in list(self._owned_tool_cards.items()):
                if ability_manager.get(tool_name) is not tool_card:
                    # Another rail re-registered the name after this rail did
                    # and now owns both the card and the live instance; tearing
                    # it down here would unregister that rail's tool.
                    continue
                try:
                    # remove_ability mirrors add_ability: it drops the card and,
                    # for stateful tools, the agent-qualified resource entry.
                    ability_manager.remove_ability(tool_name)
                except Exception as exc:
                    logger.warning(
                        f"[SkillUseRail] failed to remove tool '{tool_name}' "
                        f"from ability_manager: {exc}"
                    )

        self._owned_tool_cards.clear()

    async def refresh_skill_prompt(self, ctx: AgentCallbackContext) -> None:
        """Regenerate the skills system prompt"""
        _ = ctx
        signature = await self._prepare_skills()
        await self._fetch_evolution_texts()
        await self._record_skills_snapshot_signature(signature)

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Prepare skills before invoke.

        [PERF] 技能目录扫描+签名实测 ~150ms/轮(即使 skills 为空)。技能安装
        是稀有事件,目录不可能每轮变化:会话内按 TTL 做全量刷新(默认 0=关闭,
        每轮全刷;性能敏感部署经 env SKILL_REFRESH_TTL_SECONDS 显式设 30 等
        值开启),窗口内直接复用上次结果。skill_tool 安装路径若主动失效缓存
        不受影响(只跳过目录扫描);刷新失败不推进 TTL,下一轮立即重试。
        """
        _ttl = self._skill_refresh_ttl_s
        now = time.monotonic()
        if _ttl > 0 and self._last_full_refresh_ts is not None and (now - self._last_full_refresh_ts) < _ttl:
            self._ensure_session_baseline(ctx)
            return
        try:
            await self.refresh_skill_prompt(ctx)
        except Exception:
            # 失败不得推进 TTL:否则整个窗口命中缓存,拿旧 self.skills 当
            # 会话基线且不再重试。置空让下一轮立即重新扫描(与 TTL=0 语义一致)。
            self._last_full_refresh_ts = None
            raise
        self._last_full_refresh_ts = time.monotonic()
        self._ensure_session_baseline(ctx)

    async def _fetch_evolution_texts(self, skills: Optional[List[Skill]] = None) -> None:
        """Fetch and cache evolution experience texts from EvolutionStore."""
        if self.evolution_store is None:
            return
        skills = self.skills if skills is None else skills
        seen_names: Set[str] = set()
        for skill in skills:
            if skill.name in seen_names:
                continue
            seen_names.add(skill.name)
            try:
                text = await self.evolution_store.format_desc_experience_text(skill.name)
                self._evolution_texts[skill.name] = text
            except Exception as exc:
                logger.warning(
                    "[SkillUseRail] failed to fetch evolution text for '%s': %s",
                    skill.name,
                    exc,
                )

    def _get_skill_description(self, skill: Skill) -> str:
        """Return description with evolution experience text appended if available."""
        desc = skill.description
        evo_text = self._evolution_texts.get(skill.name, "")
        if evo_text:
            desc = f"{desc}\n  演进经验:\n{evo_text}"
        return desc

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        """Drop skill activation at the end of an invoke to avoid cross-turn bleed."""
        clear_current_skill_name(session=getattr(ctx, "session", None))

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Update system_prompt_builder with current skills before model call.

        build() and get_context_window are deferred to _railed_model_call
        so that ContextProcessor has the accurate final token budget.
        """
        if self.system_prompt_builder is None:
            return

        await self._refresh_skill_prompt_if_changed(ctx)
        # Evolution records can change without changing the Skill.md snapshot.
        # Refresh them independently so the attachment always contains the
        # latest experience while the system prompt remains stable.
        # Some task-loop paths may enter model call without BEFORE_INVOKE.
        # Establish the durable baseline at the first point where skills are used.
        self._ensure_session_baseline(ctx)
        session_state = self._load_session_state(getattr(ctx, "session", None))
        baseline_skills = (
            self._get_session_baseline(ctx)
            if session_state is not None
            else list(self.skills)
        )
        await self._fetch_evolution_texts([*baseline_skills, *self.skills])
        skills_section = self._build_skills_section(baseline_skills)
        if skills_section is not None:
            self.system_prompt_builder.add_section(skills_section)
        else:
            self.system_prompt_builder.remove_section(SectionName.SKILLS)
        await self._update_runtime_skill_attachment(ctx, baseline_skills)

    async def _refresh_skill_prompt_if_changed(self, ctx: AgentCallbackContext) -> None:
        """Refresh skills when visible skill directories or SKILL.md mtimes changed."""
        # Off the event loop: one stat per SKILL.md, ~20ms for ~400 skills.
        current_signature = await asyncio.to_thread(self._build_skills_snapshot_signature)
        if current_signature == self._skills_snapshot_signature:
            return

        await self.refresh_skill_prompt(ctx)

    @staticmethod
    def _is_plain_skill_directory(item: Path) -> bool:
        """Allow the lexical path only for a freshly checked ordinary directory."""
        try:
            info = item.lstat()
        except OSError:
            # This optional probe must not introduce a new failure mode.
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        attributes = getattr(info, "st_file_attributes", None)
        if attributes is not None:
            return not bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        # Windows requires reparse-point metadata; unsupported platforms fall back.
        return os.name == "posix"

    @staticmethod
    def _is_plain_skill_entry(entry: os.DirEntry) -> bool:
        """Same check as ``_is_plain_skill_directory`` from listing metadata.

        On Windows ``DirEntry.stat(follow_symlinks=False)`` and on POSIX the
        ``d_type`` behind ``is_dir(follow_symlinks=False)`` come with the
        directory listing, so this costs no extra system call in the common case.
        """
        try:
            if not entry.is_dir(follow_symlinks=False):
                return False
            if os.name == "posix":
                return True
            info = entry.stat(follow_symlinks=False)
        except OSError:
            return False
        attributes = getattr(info, "st_file_attributes", None)
        if attributes is None:
            return False
        return not bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    def _iter_skill_candidates(
        self,
        roots: List[Path],
        scan_counts: Optional[Dict[str, int]] = None,
    ) -> Iterator[Tuple[Path, str, float]]:
        """Share candidate order, filtering and path identity across both scans."""
        for root in roots:
            if not root.exists():
                logger.debug("[SkillUseRail] skills_dir does not exist, skipping: %s", root)
                continue
            if not root.is_dir():
                logger.debug("[SkillUseRail] skills_dir is not a directory, skipping: %s", root)
                continue

            # scandir carries entry type (and reparse info on Windows) from the
            # listing; each candidate then costs one stat of its SKILL.md.
            with os.scandir(root) as listing:
                entries = sorted(listing, key=lambda e: e.name)
            for entry in entries:
                # Name filter first: a disallowed entry costs no filesystem call.
                if not self._is_skill_name_allowed(entry.name):
                    if scan_counts is not None:
                        scan_counts["skipped"] += 1
                    continue
                try:
                    is_dir = entry.is_dir()
                except OSError as exc:
                    if not _is_missing_path_error(exc):
                        raise
                    is_dir = False
                if not is_dir:
                    continue
                if scan_counts is not None:
                    scan_counts["scanned"] += 1
                try:
                    skill_md_mtime = os.stat(os.path.join(entry.path, "SKILL.md")).st_mtime
                except OSError as exc:
                    if not _is_missing_path_error(exc):
                        raise
                    continue

                # Roots are resolved each scan; the listing supplies the actual child name.
                item = root / entry.name
                if self._is_plain_skill_entry(entry):
                    key = str(item)
                else:
                    key = str(item.resolve())
                yield item, key, skill_md_mtime

    def _build_skills_snapshot_signature(self) -> Tuple[Tuple[str, float], ...]:
        """Build the same incremental-refresh signature used by _prepare_skills."""
        roots = self.normalize_skill_dirs(self.skills_dir)
        return tuple((key, mtime) for _, key, mtime in self._iter_skill_candidates(roots))

    def _build_skills_section(self, skills: Optional[List[Skill]] = None):
        """Build the stable system prompt section from session baseline skills."""
        skills = self.skills if skills is None else skills
        if self.skill_mode == self.SKILL_MODE_ALL:
            body_lines: List[str] = []
            for idx, skill in enumerate(skills):
                body_lines.append(
                    build_skill_line(
                        index=idx,
                        skill_name=skill.name,
                        description=skill.description,
                        # skill_md_path=str(self._skill_md_path(skill)), # No longer needed with SkillTool
                    )
                )
            return build_skills_section(
                skill_lines=build_skill_lines(body_lines),
                language=self.system_prompt_builder.language,
                mode="all",
            )
        else:
            return build_skills_section(
                skill_lines="",
                language=self.system_prompt_builder.language,
                mode="auto_list",
            )

    def get_skills_for_session(self, session: Any = None) -> List[Skill]:
        """Return the current skill view for a tool invocation.

        The persisted baseline is included even if the directory was changed after
        the session started. Newly discovered skills remain available as runtime
        additions for the current session. Skills explicitly disabled/removed from
        the current enabled set are excluded so a ``skill_tool`` lookup fails with
        ``Skill not found``, consistent with the runtime removal notice.

        The baseline object is served only for a skill that is host-scanned on
        both sides (prompt-cache stability). Provider metadata is re-read on every
        refresh and its directory is derived from the skills root, so a
        provider-provided skill always serves the current object; that also covers
        a skill that switches between provider and host-scanned with the same name.
        """
        baseline = self._load_session_baseline(session)
        if self._load_session_state(session) is None:
            return list(self.skills)

        baseline_provider_names = self._load_session_baseline_provider_names(session)
        current_by_name = {skill.name: skill for skill in self.skills}
        merged: List[Skill] = []
        for skill in baseline:
            current = current_by_name.get(skill.name)
            if current is None:
                continue
            if skill.name in self._provider_skill_names or skill.name in baseline_provider_names:
                merged.append(current)
            else:
                merged.append(skill)
        known_names = {skill.name for skill in merged}
        merged.extend(skill for skill in self.skills if skill.name not in known_names)
        return merged

    def _get_session_baseline(self, ctx: AgentCallbackContext) -> List[Skill]:
        return self._load_session_baseline(getattr(ctx, "session", None))

    def _ensure_session_baseline(self, ctx: AgentCallbackContext) -> None:
        session = getattr(ctx, "session", None)
        if session is None:
            return
        if self._load_session_state(session) is not None:
            return
        self._save_session_baseline(session, self.skills)

    def _load_session_baseline(self, session: Any) -> List[Skill]:
        state = self._load_session_state(session)
        if state is None:
            return []
        baseline = state.get("baseline_skills", [])
        if not isinstance(baseline, list):
            logger.warning("[SkillUseRail] invalid persisted baseline_skills; ignoring it")
            return []

        skills: List[Skill] = []
        for item in baseline:
            if not isinstance(item, dict) or not item.get("name") or not item.get("directory"):
                continue
            skills.append(
                Skill(
                    name=str(item["name"]),
                    description=str(item.get("description") or ""),
                    directory=Path(str(item["directory"])),
                )
            )
        return skills

    def _load_session_baseline_provider_names(self, session: Any) -> Set[str]:
        """Return the names of baseline entries that a provider supplied.

        Provenance is persisted with the baseline because ``Skill`` carries no
        source marker: a later refresh must still know that the entry was not
        host-scanned. Baselines written before the marker existed have none.
        """
        state = self._load_session_state(session)
        if state is None:
            return set()
        baseline = state.get("baseline_skills", [])
        if not isinstance(baseline, list):
            return set()
        names: Set[str] = set()
        for item in baseline:
            if _is_provider_baseline_entry(item):
                names.add(str(item["name"]))
        return names

    def _load_session_state(self, session: Any) -> Optional[dict]:
        if session is None or not callable(getattr(session, "get_state", None)):
            return None
        state = session.get_state(self._SESSION_STATE_KEY)
        if not isinstance(state, dict):
            return None
        if state.get("schema_version") != self._SESSION_STATE_SCHEMA_VERSION:
            logger.warning("[SkillUseRail] unsupported persisted state schema; ignoring it")
            return None
        return state

    def _save_session_baseline(self, session: Any, skills: List[Skill]) -> None:
        if not callable(getattr(session, "update_state", None)):
            return
        session.update_state(
            {
                self._SESSION_STATE_KEY: {
                    "schema_version": self._SESSION_STATE_SCHEMA_VERSION,
                    "baseline_skills": [
                        self._baseline_skill_item(skill) for skill in skills
                    ],
                }
            }
        )

    def _baseline_skill_item(self, skill: Skill) -> Dict[str, str]:
        """Serialise one baseline entry, tagging provider entries with their source."""
        item: Dict[str, str] = {
            "name": skill.name,
            "description": skill.description,
            "directory": str(skill.directory),
        }
        if skill.name in self._provider_skill_names:
            item["source"] = "provider"
        return item

    async def _update_runtime_skill_attachment(
        self,
        ctx: AgentCallbackContext,
        baseline_skills: List[Skill],
    ) -> None:
        manager = self.attachment_manager
        if manager is None:
            return
        baseline_by_name = {skill.name: skill for skill in baseline_skills}
        current_by_name = {skill.name: skill for skill in self.skills}
        additions = [skill for skill in self.skills if skill.name not in baseline_by_name]
        removals = [skill for skill in baseline_skills if skill.name not in current_by_name]
        writer = manager.bind_context(ctx)
        if not writer.session_id:
            return
        content = self._build_runtime_skill_change_content(
            additions,
            removals,
            baseline_skills,
        )
        if not content:
            await writer.clear_section(self._RUNTIME_ATTACHMENT_SECTION)
            return

        await writer.add_section(
            section=self._RUNTIME_ATTACHMENT_SECTION,
            content=content,
            kind=PromptAttachmentKind.SKILL,
            source="skill_use_rail",
        )

    def _build_runtime_skill_change_content(
        self,
        additions: List[Skill],
        removals: List[Skill],
        baseline_skills: List[Skill],
    ) -> str:
        """Render Skill changes and evolution experience in one attachment."""
        language = getattr(self.system_prompt_builder, "language", "cn")
        is_english = str(language).lower().startswith("en")
        evolution_skills: List[Skill] = []
        seen_names: Set[str] = set()
        for skill in [*baseline_skills, *additions]:
            if skill.name in seen_names:
                continue
            if self._evolution_texts.get(skill.name, "").strip():
                evolution_skills.append(skill)
                seen_names.add(skill.name)

        if not additions and not removals and not evolution_skills:
            return ""

        if is_english:
            lines = [
                "Skill environment status update. Invoke relevant skills only when needed for the current task.",
            ]
            if additions:
                lines.append("Newly available skills:")
                lines.extend(
                    build_skill_line(
                        index=index,
                        skill_name=skill.name,
                        description=skill.description,
                    )
                    for index, skill in enumerate(additions)
                )
            if removals:
                lines.append("Unavailable skills (removed from the environment):")
                lines.extend(f"- {skill.name}" for skill in removals)
            if evolution_skills:
                lines.append("Skill evolution experience reference:")
                for skill in evolution_skills:
                    lines.append(f"[Skill: {skill.name}]")
                    lines.append(self._evolution_texts[skill.name].strip())
            return "\n".join(lines)

        lines = ["Skill 环境状态更新。请根据当前任务需要，按需调用相关 Skill。"]
        if additions:
            lines.append("新增可用 Skill：")
            lines.extend(
                build_skill_line(
                    index=index,
                    skill_name=skill.name,
                    description=skill.description,
                )
                for index, skill in enumerate(additions)
            )
        if removals:
            lines.append("已移除、当前不可用的 Skill：")
            lines.extend(f"- {skill.name}" for skill in removals)
        if evolution_skills:
            lines.append("Skill 演进经验参考：")
            for skill in evolution_skills:
                lines.append(f"[Skill: {skill.name}]")
                lines.append(self._evolution_texts[skill.name].strip())
        return "\n".join(lines)

    def _build_all_mode_prompt(self) -> str:
        """Build skill prompt for all mode."""
        body_lines: List[str] = []

        for idx, skill in enumerate(self.skills):
            body_lines.append(
                build_skill_line(
                    index=idx,
                    skill_name=skill.name,
                    description=self._get_skill_description(skill),
                    # skill_md_path=str(self._skill_md_path(skill)), # No longer needed with SkillTool
                )
            )

        return build_all_mode_skill_prompt(build_skill_lines(body_lines), language=self.system_prompt_builder.language)

    @staticmethod
    def _normalize_name_list(raw: Optional[Union[str, List[str]]]) -> List[str]:
        """Normalize env-style or list-style skill name inputs."""
        if raw is None:
            return []

        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            normalized = text.replace(";", ",")
            return [item.strip() for item in normalized.split(",") if item.strip()]

        names: List[str] = []
        for item in raw:
            if not isinstance(item, str):
                continue
            text = item.strip()
            if not text:
                continue
            normalized = text.replace(";", ",")
            names.extend([part.strip() for part in normalized.split(",") if part.strip()])
        return names

    @classmethod
    def normalize_name_set(cls, raw: Optional[Union[str, List[str]]]) -> Set[str]:
        """Normalize skill names into a set."""
        return set(cls._normalize_name_list(raw))

    async def _read_skill_text(self, path: Path, *, head: Optional[int] = None) -> str:
        """Read SKILL.md text, optionally only its first *head* lines.

        Args:
            path: Path to the SKILL.md file.
            head: When set, read only that many leading lines. Skill metadata is
                read-only, so the cross-process file lock is waived.

        Returns:
            The file text that was read.

        Raises:
            FileNotFoundError: The read failed or returned no content.
        """
        result = await self.sys_operation.fs().read_file(
            str(path),
            mode="text",
            encoding="utf-8",
            head=head,
            only_read=True,
        )

        if getattr(result, "code", 0) != 0:
            raise FileNotFoundError(
                getattr(result, "message", f"read_file failed: {path}")
            )

        data = getattr(result, "data", None)
        content = getattr(data, "content", None) if data is not None else None
        if content is None:
            raise FileNotFoundError(f"read_file content is None: {path}")

        return content if isinstance(content, str) else str(content)

    @staticmethod
    def _split_front_matter(text: str) -> Optional[Tuple[dict, str]]:
        """Split YAML front matter from the markdown body.

        Args:
            text: File text starting at the top of the file.

        Returns:
            The parsed front matter and the remaining body, or None when the
            text does not open with a complete ``---`` delimited block.
        """
        yaml_block, body = _extract_frontmatter_yaml_and_body(text)
        if yaml_block is None:
            return None
        yaml_data = _load_frontmatter_mapping(yaml_block)
        if not yaml_data:
            return None
        return yaml_data, body.lstrip()

    async def _load_front_matter(self, path: Path) -> Optional[dict]:
        """Load only the YAML front matter of a SKILL.md.

        A SKILL.md body can be tens of KB while the front matter is a handful of
        lines. A local short read up to the closing ``---`` fence is tried first;
        otherwise a bounded SysOp head read is used, and only a file whose front
        matter does not fit falls back to reading the whole file.

        Args:
            path: Path to the SKILL.md file.

        Returns:
            The parsed front matter mapping, or None when the file has none.
        """
        try:
            # Off the event loop: a cold catalog reads every SKILL.md, which on a
            # slow disk stalls every session served by this process.
            prefix = await asyncio.to_thread(_read_local_frontmatter_prefix, path)
            yaml_data = _parse_frontmatter_yaml(prefix)
            if yaml_data is not None:
                return yaml_data
        except OSError:
            pass

        head_text = await self._read_skill_text(path, head=_FRONT_MATTER_PROBE_LINES)
        parsed = self._split_front_matter(head_text)
        if parsed is not None:
            return parsed[0]
        if not head_text.startswith("---"):
            return None
        yaml_data, _ = await self._load_yaml(path)
        return yaml_data

    async def _load_yaml(self, path: Path) -> Tuple[Optional[dict], str]:
        """Load YAML front matter and markdown body from SKILL.md."""
        result = await self.sys_operation.fs().read_file(
            str(path),
            mode="text",
            encoding="utf-8",
            only_read=True,
        )

        if getattr(result, "code", 0) != 0:
            raise FileNotFoundError(
                getattr(result, "message", f"read_file failed: {path}")
            )

        data = getattr(result, "data", None)
        content = getattr(data, "content", None) if data is not None else None
        if content is None:
            raise FileNotFoundError(f"read_file content is None: {path}")

        text = content if isinstance(content, str) else str(content)

        yaml_block, body = _extract_frontmatter_yaml_and_body(text)
        if yaml_block is None:
            return None, text
        yaml_data = _load_frontmatter_mapping(yaml_block)
        if yaml_data:
            return yaml_data, body.lstrip()
        return None, text

    async def _load_description(self, path: Path) -> str:
        """Load description from YAML front matter."""
        yaml_data = await self._load_front_matter(path)
        description = ""
        if yaml_data:
            description = str(yaml_data.get("description") or "").strip()
        if not description:
            raise KeyError("SKILL.md file does not contain a description field")
        return description

    @staticmethod
    def _skill_md_path(skill: Skill) -> Path:
        """Return SKILL.md path for a skill."""
        return skill.directory / "SKILL.md"

    @staticmethod
    def _parse_skill_dirs(raw: str) -> List[str]:
        """Parse env-style multi-skill-dir string."""
        if not raw or not raw.strip():
            return []
        normalized = raw.replace(",", ";")
        return [item.strip() for item in normalized.split(";") if item.strip()]

    @classmethod
    def normalize_skill_dirs(cls, skills_dir: Union[str, List[str]]) -> List[Path]:
        """Normalize one or more skill directories."""
        if isinstance(skills_dir, str):
            raw_dirs = cls._parse_skill_dirs(skills_dir)
            if not raw_dirs and skills_dir.strip():
                raw_dirs = [skills_dir.strip()]
        else:
            raw_dirs = []
            for item in skills_dir:
                if isinstance(item, str):
                    parsed = cls._parse_skill_dirs(item)
                    if parsed:
                        raw_dirs.extend(parsed)
                    elif item.strip():
                        raw_dirs.append(item.strip())

        normalized: List[Path] = []
        for raw in raw_dirs:
            if not raw or not str(raw).strip():
                continue
            normalized.append(Path(raw).expanduser().resolve())

        return normalized

    @classmethod
    async def load_skills_from_dir(
        cls,
        skills_dir: Union[str, List[str]],
    ) -> List[Skill]:
        """Load skills from one or more skills directories."""
        roots = cls.normalize_skill_dirs(skills_dir)
        if not roots:
            raise ValueError("skills_dir is empty")

        skill_map: Dict[str, Skill] = {}

        loader = cls(
            skills_dir=skills_dir,
            skill_mode=cls.SKILL_MODE_ALL,
            include_tools=False,
        )

        for root in roots:
            if not root.exists():
                logger.debug(
                    "[SkillUseRail] skills_dir does not exist, "
                    "skipping: %s",
                    root,
                )
                continue
            if not root.is_dir():
                logger.debug(
                    "[SkillUseRail] skills_dir is not a directory, "
                    "skipping: %s",
                    root,
                )
                continue

            for item in sorted(root.iterdir(), key=lambda p: p.name):
                if not item.is_dir():
                    continue

                skill_md_path = item / "SKILL.md"
                if not skill_md_path.exists():
                    continue

                update_at = skill_md_path.stat().st_mtime
                skill = await loader._load_skill(item, update_at)
                if skill is None:
                    continue

                if skill.name in skill_map:
                    prev_dir = skill_map[skill.name].directory
                    logger.warning(
                        f"[SkillUseRail] duplicate skill name detected: '{skill.name}'. "
                        f"keep='{prev_dir}', skip='{item}'."
                    )
                    continue

                skill_map[skill.name] = skill

        return list(skill_map.values())


__all__ = [
    "SkillUseRail",
]
