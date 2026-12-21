"""Live in-memory Skill directory backed by Symphony's retriever tree."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

import portalocker

from openjiuwen.symphony.retrieval.build.io import load_tree_preset
from openjiuwen.symphony.retrieval.common.models import RetrieverItem, RetrieverNode
from openjiuwen.symphony.retrieval.search.artifacts import CatalogRecord, build_tree_root, load_retriever_index
from openjiuwen.symphony.retrieval.search.runtime.lexical import LexicalDocument, LexicalIndex

from openjiuwen.symphony.config import RetrievalConfig
from openjiuwen.symphony.shared.fingerprint import FingerprintService

from .capability_search import fingerprint_text, read_fingerprints
from .models import SkillInventory, SkillRecord, inventory_from_records, sanitize_model_text

SkillRecordsProvider = Callable[[], Iterable[SkillRecord]]
VisibleSkillNames = set[str] | frozenset[str] | Callable[[], set[str] | frozenset[str] | None] | None
_UNSET_SNAPSHOT = object()
_INDEX_LOCK_FILENAME = ".skill-index.publish.lock"
_OVERLAY_SEGMENT = "newly_installed_skills"
_OVERLAY_NODE_ID = "__SYMPHONY_LIVE_SKILL_OVERLAY__"
_SAFE_SEGMENT = re.compile(r"[^0-9A-Za-z._+\-\u3400-\u9fff]+")
_LEXICAL_CACHE_LOCK = threading.Lock()
_LEXICAL_CACHE: OrderedDict[str, LexicalIndex] = OrderedDict()
_LEXICAL_CACHE_MAX_ENTRIES = 4
_INDEX_SNAPSHOT_CACHE: OrderedDict[tuple[str, tuple[tuple[int, int, int, int], ...]], SkillIndexSnapshot] = (
    OrderedDict()
)
_INDEX_SNAPSHOT_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class SkillIndexSnapshot:
    """Serializable taxonomy generation pinned by one logical session."""

    nodes: tuple[dict[str, Any], ...]
    record_hashes: tuple[tuple[str, str], ...]
    fingerprint: str
    taxonomy_fingerprint: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        payload = json.dumps(self.nodes, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        object.__setattr__(self, "taxonomy_fingerprint", hashlib.sha256(payload.encode("utf-8")).hexdigest())

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [dict(node) for node in self.nodes],
            "record_hashes": dict(self.record_hashes),
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SkillIndexSnapshot":
        if not isinstance(payload, Mapping):
            raise TypeError("pinned index snapshot must be a mapping")
        raw_nodes = payload.get("nodes")
        raw_hashes = payload.get("record_hashes")
        fingerprint = str(payload.get("fingerprint") or "").strip()
        if not isinstance(raw_nodes, list) or any(not isinstance(node, Mapping) for node in raw_nodes):
            raise ValueError("pinned index snapshot nodes must be an array of objects")
        if (
            not isinstance(raw_hashes, Mapping)
            or not raw_hashes
            or any(not str(key).strip() or not str(value).strip() for key, value in raw_hashes.items())
        ):
            raise ValueError("pinned index snapshot record_hashes must be a non-empty string mapping")
        if not fingerprint:
            raise ValueError("pinned index snapshot fingerprint is required")
        nodes = tuple(dict(node) for node in raw_nodes)
        record_hashes = tuple(sorted((str(key), str(value)) for key, value in raw_hashes.items()))
        _validate_taxonomy_nodes(nodes, expected_worker_ids={key for key, _ in record_hashes})
        return cls(
            nodes=nodes,
            record_hashes=record_hashes,
            fingerprint=fingerprint,
        )


@dataclass(frozen=True)
class SkillFSArtifact:
    """Current live inventory projected through one taxonomy generation."""

    root: Path
    layout: str
    index_state: str
    inventory: SkillInventory
    items: tuple[SkillRecord, ...]
    fingerprint: str


@dataclass(frozen=True)
class SkillPromptEntry:
    worker_id: str
    description: str
    source: str


@dataclass(frozen=True)
class SkillPromptBranch:
    path: str
    label: str
    description: str


@dataclass(frozen=True)
class SkillPromptSnapshot:
    mode: str
    total_count: int
    entries: tuple[SkillPromptEntry, ...]
    estimated_candidate_tokens: int
    candidate_budget_tokens: int
    index_state: str
    branches: tuple[SkillPromptBranch, ...] = ()
    omitted_branch_count: int = 0

    @property
    def all_candidates_included(self) -> bool:
        return self.mode == "small"

    @property
    def omitted_count(self) -> int:
        return max(0, self.total_count - len(self.entries))


@dataclass(frozen=True)
class DirectoryEntry:
    """One model-visible row in the in-memory directory."""

    path: str
    kind: str
    label: str
    description: str
    worker_id: str = ""
    depth: int = 0


class SkillDirectoryView:
    """Path projection of a standard ``RetrieverNode`` tree."""

    def __init__(
        self,
        *,
        root: RetrieverNode,
        records: tuple[SkillRecord, ...],
        catalog_by_payload: Mapping[str, CatalogRecord],
    ) -> None:
        self.root = root
        self.record_by_id = {record.worker_id: record for record in records}
        self._catalog_by_payload = dict(catalog_by_payload)
        self.node_by_path: dict[str, RetrieverNode] = {"/": root}
        self.record_path_by_id: dict[str, str] = {}
        self.record_id_by_meta_path: dict[str, str] = {}
        self._children: dict[str, tuple[DirectoryEntry, ...]] = {}
        self._skill_counts: dict[str, int] = {}
        self._index_paths()

    @staticmethod
    def normalize_path(value: str) -> str:
        raw = str(value or "/").strip() or "/"
        path = PurePosixPath("/" + raw.lstrip("/"))
        if ".." in path.parts:
            raise ValueError("Skill directory paths must not contain '..'")
        normalized = "/" + "/".join(part for part in path.parts if part != "/")
        return normalized.rstrip("/") or "/"

    def children(self, path: str) -> tuple[DirectoryEntry, ...]:
        normalized = self.normalize_path(path)
        if normalized not in self.node_by_path:
            raise ValueError(f"No such Skill directory: {normalized}")
        return self._children.get(normalized, ())

    def skill_count(self, path: str) -> int:
        """Count visible Skills in this category and all its descendants."""
        return self._skill_counts[self.normalize_path(path)]

    def entries(
        self,
        paths: Iterable[str],
        *,
        recursive: bool,
        max_depth: int | None = None,
        directories_only: bool = False,
        directory_entry: bool = False,
    ) -> tuple[DirectoryEntry, ...]:
        return self._scoped_entries(
            paths,
            max_depth,
            include_root=directory_entry,
            recursive=None if directory_entry else recursive,
            directories_only=directories_only,
        )

    def tree_entries(
        self,
        paths: Iterable[str],
        *,
        max_depth: int | None = None,
        directories_only: bool = False,
    ) -> tuple[DirectoryEntry, ...]:
        """Return each scope root followed by its descendants in tree order."""

        return self._scoped_entries(paths, max_depth, directories_only=directories_only)

    def searchable_entries(
        self,
        paths: Iterable[str],
        *,
        max_depth: int | None = None,
    ) -> tuple[DirectoryEntry, ...]:
        """Return visible directory and Skill entries in the requested scopes."""

        return self._scoped_entries(paths, max_depth, allow_metadata=True)

    def scoped_records(self, paths: Iterable[str], *, max_depth: int | None = None) -> tuple[SkillRecord, ...]:
        entries = self.searchable_entries(paths, max_depth=max_depth)
        identifiers = dict.fromkeys(entry.worker_id for entry in entries if entry.worker_id)
        return tuple(self.record_by_id[worker_id] for worker_id in identifiers)

    def metadata_path(self, worker_id: str) -> str:
        try:
            return f"{self.record_path_by_id[worker_id]}/META.md"
        except KeyError as exc:
            raise ValueError(f"Unknown Skill ID: {worker_id}") from exc

    def resolve_metadata_path(self, path: str) -> SkillRecord:
        normalized = self.normalize_path(path)
        worker_id = self.record_id_by_meta_path.get(normalized)
        if worker_id is None:
            raise ValueError(f"No such Skill metadata path: {normalized}")
        return self.record_by_id[worker_id]

    def category_text(self, worker_id: str) -> str:
        """Return ordered category names and descriptions for one Skill."""

        path = str(PurePosixPath(self.record_path_by_id[worker_id]).parent)
        levels: list[tuple[str, str]] = []
        while path not in {"", ".", "/"}:
            node = self.node_by_path.get(path)
            if node is not None:
                levels.append((node.label, _searchable_category_description(node.description)))
            path = str(PurePosixPath(path).parent)
        parts = []
        for level in reversed(levels):
            parts.extend(part for part in level if part)
        return "\n".join(parts)

    def _scoped_entries(
        self,
        paths: Iterable[str],
        max_depth: int | None,
        *,
        include_root: bool = True,
        recursive: bool | None = True,
        directories_only: bool = False,
        allow_metadata: bool = False,
    ) -> tuple[DirectoryEntry, ...]:
        rows: list[DirectoryEntry] = []
        seen: set[tuple[str, str]] = set()
        for raw_path in paths:
            path = self.normalize_path(raw_path)
            worker_id = self.record_id_by_meta_path.get(path) if allow_metadata else None
            if worker_id is not None:
                record = self.record_by_id[worker_id]
                candidates = (
                    DirectoryEntry(
                        self.record_path_by_id[worker_id],
                        "skill",
                        record.name or worker_id,
                        record.description,
                        worker_id=worker_id,
                    ),
                )
            else:
                node = self.node_by_path.get(path)
                if node is None:
                    raise ValueError(f"No such Skill directory: {path}")
                candidates = []
                if include_root:
                    description = node.description or ("Installed Skills" if recursive is True and path == "/" else "")
                    candidates.append(DirectoryEntry(path, "dir", node.label, description, depth=0))
                if recursive is not None:
                    candidates.extend(self._walk(path, recursive=recursive, max_depth=max_depth))
            for entry in candidates:
                if directories_only and entry.kind != "dir":
                    continue
                key = (entry.kind, entry.path)
                if key in seen:
                    continue
                seen.add(key)
                rows.append(entry)
        return tuple(rows)

    def _walk(self, path: str, *, recursive: bool, max_depth: int | None) -> tuple[DirectoryEntry, ...]:
        rows: list[DirectoryEntry] = []

        def visit(current: str, depth: int) -> None:
            for entry in self._children.get(current, ()):
                relative_depth = depth + 1
                if max_depth is not None and relative_depth > max_depth:
                    continue
                rows.append(replace(entry, depth=relative_depth))
                if recursive and entry.kind == "dir":
                    visit(entry.path, relative_depth)

        visit(path, 0)
        return tuple(rows)

    def _index_paths(self) -> None:
        def visit(node: RetrieverNode, path: str) -> None:
            candidates: list[tuple[str, str, str, RetrieverNode | SkillRecord]] = []
            for child in node.children:
                preferred = (
                    _OVERLAY_SEGMENT
                    if child.node_id == _OVERLAY_NODE_ID
                    else child.label or child.node_id.rsplit(".", 1)[-1]
                )
                candidates.append((preferred, "dir", child.node_id, child))
            for item in node.items:
                catalog = self._catalog_by_payload.get(item.payload)
                if catalog is None:
                    continue
                worker_id = str(catalog.worker_id).strip()
                record = self.record_by_id.get(worker_id)
                if record is None:
                    continue
                candidates.append((worker_id, "skill", worker_id, record))

            candidates.sort(
                key=lambda candidate: (
                    _segment_base(candidate[0]).casefold(),
                    _segment_base(candidate[0]),
                    candidate[1],
                    candidate[2].casefold(),
                    candidate[2],
                )
            )
            overlay_present = any(kind == "dir" and identity == _OVERLAY_NODE_ID for _, kind, identity, _ in candidates)
            used: set[str] = {_OVERLAY_SEGMENT.casefold()} if overlay_present else set()
            resolved: list[tuple[str, str, RetrieverNode | SkillRecord]] = []
            for preferred, kind, identity, value in candidates:
                segment = (
                    _OVERLAY_SEGMENT
                    if kind == "dir" and identity == _OVERLAY_NODE_ID
                    else _unique_segment(preferred, identity, used)
                )
                resolved.append((segment, kind, value))
            resolved.sort(key=lambda item: (item[0].casefold(), item[0], item[1]))

            entries: list[DirectoryEntry] = []
            child_nodes: list[tuple[RetrieverNode, str]] = []
            for segment, kind, value in resolved:
                entry_path = _join_path(path, segment)
                if kind == "dir":
                    if not isinstance(value, RetrieverNode):
                        raise TypeError("Skill directory entry must contain a RetrieverNode")
                    self.node_by_path[entry_path] = value
                    entries.append(DirectoryEntry(entry_path, "dir", value.label or segment, value.description))
                    child_nodes.append((value, entry_path))
                    continue
                if not isinstance(value, SkillRecord):
                    raise TypeError("Skill entry must contain a SkillRecord")
                metadata_path = f"{entry_path}/META.md"
                self.record_path_by_id[value.worker_id] = entry_path
                self.record_id_by_meta_path[metadata_path] = value.worker_id
                entries.append(
                    DirectoryEntry(
                        entry_path,
                        "skill",
                        value.name or value.worker_id,
                        value.description,
                        worker_id=value.worker_id,
                    )
                )
            self._children[path] = tuple(entries)
            self._skill_counts[path] = sum(entry.kind == "skill" for entry in entries)
            for child, child_path in child_nodes:
                visit(child, child_path)
                self._skill_counts[path] += self._skill_counts[child_path]

        visit(self.root, "/")


class SkillFS:
    """Session-local live catalog using the existing Symphony retriever tree."""

    def __init__(
        self,
        records_provider: SkillRecordsProvider,
        *,
        settings: RetrievalConfig,
        visible_skill_names: VisibleSkillNames = None,
        artifact_root: Path | str,
        index_root: Path | str | None = None,
        pin_index_revision: bool = False,
        pinned_index_snapshot: SkillIndexSnapshot | Mapping[str, Any] | None | object = _UNSET_SNAPSHOT,
        pinned_expert_index_snapshot: SkillIndexSnapshot | None = None,
        fingerprint_service: FingerprintService | None = None,
        fingerprint_source_root: str = "",
        fingerprint_source_roots: tuple[str, ...] = (),
        index_snapshot_loader: Callable[[], SkillIndexSnapshot | None] | None = None,
        **_: Any,
    ) -> None:
        if not callable(records_provider):
            raise TypeError("records_provider must be callable")
        self._view_lock = threading.RLock()
        self._search_descriptions: dict[str, str] = {}
        self._records_provider = records_provider
        self._pinned_expert_index_snapshot = pinned_expert_index_snapshot
        self._settings = settings
        self._visible_skill_names = visible_skill_names
        self._fingerprint_service = fingerprint_service
        self._fingerprint_source_roots = frozenset(fingerprint_source_roots or (fingerprint_source_root,))
        self._artifact_root = Path(artifact_root).expanduser().resolve()
        self._index_root = Path(index_root).expanduser().resolve() if index_root is not None else self._artifact_root
        self._load_index_snapshot = index_snapshot_loader or (lambda: capture_index_snapshot(self._index_root))
        snapshot_provided = pinned_index_snapshot is not _UNSET_SNAPSHOT
        supplied = (
            SkillIndexSnapshot.from_dict(pinned_index_snapshot)
            if isinstance(pinned_index_snapshot, Mapping)
            else pinned_index_snapshot
            if snapshot_provided
            else None
        )
        if supplied is not None and not isinstance(supplied, SkillIndexSnapshot):
            raise TypeError("pinned_index_snapshot must be a SkillIndexSnapshot, mapping, or None")
        self._pin_index_revision = bool(pin_index_revision or snapshot_provided)
        self._index_snapshot = (
            supplied
            if snapshot_provided
            else self._load_index_snapshot()
            if self._pin_index_revision and settings.use_existing_index
            else None
        )
        self._body_cache: dict[tuple[str, str], str] = {}
        self._lexical_cache_key = ""
        self._lexical_index: LexicalIndex | None = None
        self._artifact: SkillFSArtifact
        self._view: SkillDirectoryView
        self._refresh()

    @property
    def artifact(self) -> SkillFSArtifact:
        return self._artifact

    @property
    def settings(self) -> RetrievalConfig:
        return self._settings

    @property
    def pinned_index_snapshot(self) -> SkillIndexSnapshot | None:
        return self._index_snapshot

    @property
    def pinned_expert_index_snapshot(self) -> SkillIndexSnapshot | None:
        return self._pinned_expert_index_snapshot

    def records(self) -> tuple[SkillRecord, ...]:
        """Read the current source inventory before applying prompt visibility."""
        return tuple(self._records_provider())

    @property
    def directory(self) -> SkillDirectoryView:
        self._refresh()
        return self._view

    def selection_cards(self, *, refresh: bool = True) -> dict[str, dict[str, str]]:
        if refresh:
            with self._view_lock:
                self._refresh()
                return self.selection_cards(refresh=False)
        return {
            record.worker_id: {
                "name": record.worker_id,
                "description": record.description or record.name or record.worker_id,
            }
            for record in self._artifact.items
        }

    def prompt_snapshot(self, *, refresh: bool = True) -> SkillPromptSnapshot:
        if refresh:
            self._refresh()
        documents = tuple(sorted(self._artifact.items, key=lambda item: (item.worker_id.casefold(), item.worker_id)))
        estimated = estimate_candidate_tokens((item.worker_id, item.description) for item in documents)
        small = estimated < self._settings.prompt.candidate_budget_tokens
        selected = documents if small else self._large_prompt_items(documents)
        mode = (
            "small"
            if small
            else "indexed"
            if self._artifact.layout == "tree" and self._artifact.index_state == "fresh"
            else "indexed-stale"
            if self._artifact.layout == "tree"
            else "large-flat"
        )
        branches: tuple[SkillPromptBranch, ...] = ()
        omitted = 0
        if not small and self._artifact.layout == "tree":
            branches, omitted = self._prompt_branches()
        return SkillPromptSnapshot(
            mode=mode,
            total_count=len(documents),
            entries=tuple(
                SkillPromptEntry(item.worker_id, item.description or item.name, item.source) for item in selected
            ),
            estimated_candidate_tokens=estimated,
            candidate_budget_tokens=self._settings.prompt.candidate_budget_tokens,
            index_state=self._artifact.index_state,
            branches=branches,
            omitted_branch_count=omitted,
        )

    def _prompt_branches(self) -> tuple[tuple[SkillPromptBranch, ...], int]:
        directories = tuple(entry for entry in self._view.children("/") if entry.kind == "dir")
        limit = self._settings.output.max_list_entries
        frontier = tuple(SkillPromptBranch(entry.path, entry.label, entry.description) for entry in directories[:limit])
        omitted = max(0, len(directories) - len(frontier))
        if omitted:
            return frontier, omitted
        while True:
            expanded = []
            for branch in frontier:
                children = self._view.children(branch.path)
                # Expose a deeper complete navigation menu, never hide direct Skills or a sibling branch.
                if children and all(entry.kind == "dir" for entry in children):
                    expanded.extend(
                        SkillPromptBranch(entry.path, f"{branch.label} > {entry.label}", entry.description)
                        for entry in children
                    )
                else:
                    expanded.append(branch)
            next_frontier = tuple(expanded)
            if next_frontier == frontier or len(next_frontier) > limit:
                return frontier, 0
            frontier = next_frontier

    def read_body(self, record: SkillRecord) -> str:
        key = (record.worker_id, record.content_hash)
        cached = self._body_cache.get(key)
        if cached is not None:
            return cached
        try:
            resolved = Path(record.skill_file).expanduser().resolve(strict=True)
            if record.source_root:
                root = Path(record.source_root).expanduser().resolve(strict=True)
                if not resolved.is_relative_to(root):
                    raise ValueError("Skill source escapes its authorized root")
            body = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError, ValueError):
            body = ""
        self._body_cache = {
            cache_key: value for cache_key, value in self._body_cache.items() if cache_key[0] != record.worker_id
        }
        self._body_cache[key] = body
        return body

    def search_content(
        self,
        records: Iterable[SkillRecord],
        query: str,
        *,
        case_insensitive: bool,
        fixed_strings: bool,
        term_mode: bool = False,
    ) -> tuple[str, ...]:
        """Search one live scope using corpus statistics cached by inventory hash."""

        cache_key = self._artifact.fingerprint
        if self._lexical_index is None or cache_key != self._lexical_cache_key:
            with _LEXICAL_CACHE_LOCK:
                self._lexical_index = _LEXICAL_CACHE.get(cache_key)
                if self._lexical_index is None:
                    self._lexical_index = LexicalIndex(
                        tuple(
                            LexicalDocument(
                                item.worker_id,
                                item.name,
                                self._search_descriptions.get(item.worker_id, item.description),
                                self.read_body(item),
                                item.aliases,
                                self._view.category_text(item.worker_id),
                            )
                            for item in self._artifact.items
                        )
                    )
                    _LEXICAL_CACHE[cache_key] = self._lexical_index
                    while len(_LEXICAL_CACHE) > _LEXICAL_CACHE_MAX_ENTRIES:
                        _LEXICAL_CACHE.popitem(last=False)
                else:
                    _LEXICAL_CACHE.move_to_end(cache_key)
            self._lexical_cache_key = cache_key
        keys = tuple(record.worker_id for record in records)
        hits = (
            self._lexical_index.search_terms(query, keys=keys)
            if term_mode
            else self._lexical_index.search(
                query,
                keys=keys,
                case_insensitive=case_insensitive,
                fixed_strings=fixed_strings,
            )
        )
        return tuple(hit.key for hit in hits)

    def content_match_snippet(self, record: SkillRecord, queries: tuple[str, ...]) -> str:
        """Return bounded evidence hidden by the compact result row."""

        if self._lexical_index is None:
            return ""
        return self._lexical_index.match_snippet(record.worker_id, queries)

    def missing_content_terms(self, query: str) -> tuple[str, ...]:
        """Return natural query terms absent from the current content index."""

        if self._lexical_index is None:
            return ()
        return self._lexical_index.missing_terms(query)

    def read_view(self):
        """Serialize worker-side refreshes with an entire search page, including its cursor."""
        return self._view_lock

    def _refresh(self) -> None:
        with self._view_lock:
            self._refresh_locked()

    def _refresh_locked(self) -> None:
        inventory = inventory_from_records(self.records())
        visible = self._visible_skill_names() if callable(self._visible_skill_names) else self._visible_skill_names
        visible_set = None if visible is None else {str(item) for item in visible}
        items = tuple(item for item in inventory.items if visible_set is None or item.worker_id in visible_set)
        scoped = tuple(item for item in items if item.source_root in self._fingerprint_source_roots)
        fingerprints = read_fingerprints(self._fingerprint_service) if scoped else {}
        descriptions = {}
        for item in scoped:
            summary, text = fingerprint_text(
                fingerprints.get(("skill", item.worker_id)), item.content_hash, item.description,
            )
            if summary != item.description or text != item.description:
                descriptions[item.worker_id] = (sanitize_model_text(summary), text)
        self._search_descriptions = {key: text for key, (_, text) in descriptions.items()}
        items = tuple(
            replace(item, description=descriptions[item.worker_id][0])
            if item.worker_id in descriptions else item for item in items
        )
        snapshot = self._index_snapshot
        if self._settings.use_existing_index and not self._pin_index_revision:
            snapshot = self._load_index_snapshot()
        current_hashes = {item.worker_id: item.content_hash for item in inventory.items}
        index_state = (
            "missing" if snapshot is None else "fresh" if dict(snapshot.record_hashes) == current_hashes else "stale"
        )
        root, catalog = _build_live_tree(items, snapshot)
        view = SkillDirectoryView(root=root, records=items, catalog_by_payload=catalog)
        fingerprint_payload = {
            "inventory": inventory.fingerprint,
            "visible": [item.worker_id for item in items],
            "index": snapshot.fingerprint if snapshot is not None else "",
            "taxonomy": snapshot.taxonomy_fingerprint if snapshot is not None else "",
            "state": index_state,
        }
        if descriptions:
            fingerprint_payload["descriptions"] = descriptions
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        self._artifact = SkillFSArtifact(
            root=self._artifact_root,
            layout="tree" if snapshot is not None else "flat",
            index_state=index_state,
            inventory=inventory,
            items=items,
            fingerprint=fingerprint,
        )
        self._view = view

    def _large_prompt_items(self, items: tuple[SkillRecord, ...]) -> tuple[SkillRecord, ...]:
        preferred = {name.casefold() for name in self._settings.prompt.preferred_capability_ids}
        selected = [
            item for item in items if item.worker_id.casefold() in preferred or item.name.casefold() in preferred
        ]
        return tuple(selected[: self._settings.output.max_list_entries])


def capture_index_snapshot(root: Path | str) -> SkillIndexSnapshot | None:
    """Read one committed taxonomy generation under the builder's publish lock."""

    index_root = Path(root).expanduser().resolve()
    index_dir = index_root / "index"
    if not index_root.is_dir():
        return None
    with portalocker.Lock(str(index_root / _INDEX_LOCK_FILENAME), mode="a+", timeout=30):
        from openjiuwen.symphony.agent.retrieval_toolkit import _recover_index_directory_unlocked

        snapshot = _load_index_snapshot(index_dir)
        if snapshot is not None:
            return snapshot
        recovered = _recover_index_directory_unlocked(
            index_dir,
            replace_invalid=True,
            validator=lambda candidate: _load_index_snapshot(candidate) is not None,
        )
        return _load_index_snapshot(index_dir) if recovered else None


def _visible_taxonomy_nodes(
    nodes: tuple[dict[str, Any], ...], visible_leaves: set[str],
) -> list[dict[str, Any]]:
    """Keep guidance only on branches whose entire indexed subtree is visible."""
    visible_branches: set[str] = set()
    hidden_branches: set[str] = set()
    for node in nodes:
        if str(node.get("type") or "").strip().lower() != "leaf":
            continue
        cid = str(node["cid"]).strip()
        branches = visible_branches if cid in visible_leaves else hidden_branches
        parent = cid.rpartition(".")[0]
        while parent and parent not in branches:
            branches.add(parent)
            parent = parent.rpartition(".")[0]

    projected = []
    for node in nodes:
        cid = str(node["cid"]).strip()
        if cid in visible_leaves or cid in visible_branches:
            if cid in hidden_branches:
                node = {**node, "description": "", "select_when": "", "dont_select_when": ""}
            projected.append(node)
    return projected


def project_index_snapshot(snapshot: SkillIndexSnapshot | None, kind: str) -> SkillIndexSnapshot | None:
    """Project one committed taxonomy to the bare IDs used by a typed session view."""
    if snapshot is None:
        return None
    prefix = kind + ":"
    hashes = tuple((key.removeprefix(prefix), value) for key, value in snapshot.record_hashes if key.startswith(prefix))
    if not hashes:
        return None
    leaves = {
        str(node["cid"]).strip() for node in snapshot.nodes
        if str(node.get("type") or "").strip().lower() == "leaf" and str(node.get("worker_id") or "").startswith(prefix)
    }
    nodes = tuple(
        {**node, "worker_id": node["worker_id"].removeprefix(prefix)} if str(node["cid"]).strip() in leaves else node
        for node in _visible_taxonomy_nodes(snapshot.nodes, leaves)
    )
    return SkillIndexSnapshot(nodes, hashes, snapshot.fingerprint)


def _load_index_snapshot(index_dir: Path) -> SkillIndexSnapshot | None:
    """Load and cross-check one generation without mutating publication state."""

    required = (
        index_dir / "tree_index.yaml",
        index_dir / "catalog.jsonl",
        index_dir / "manifest.json",
        index_dir / "commit.json",
    )
    if not all(path.is_file() for path in required):
        return None
    try:
        signatures = tuple(
            (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            for path in required
            for stat in (path.stat(),)
        )
        cache_key = (str(index_dir), signatures)
        with _INDEX_SNAPSHOT_CACHE_LOCK:
            cached = _INDEX_SNAPSHOT_CACHE.get(cache_key)
            if cached is not None:
                _INDEX_SNAPSHOT_CACHE.move_to_end(cache_key)
                return cached
        state = json.loads((index_dir / "commit.json").read_text(encoding="utf-8"))
        tree = load_tree_preset(index_dir / "tree_index.yaml")
        nodes = tree.get("nodes")
        hashes = state.get("source_file_hashes") or state.get("record_hashes")
        fingerprint = str(state.get("fingerprint") or "").strip()
        if not isinstance(nodes, list) or not isinstance(hashes, Mapping) or not fingerprint:
            return None
        snapshot = SkillIndexSnapshot.from_dict({"nodes": nodes, "record_hashes": hashes, "fingerprint": fingerprint})
        loaded = load_retriever_index(index_dir)
        catalog_ids = [str(record.worker_id or "").strip() for record in loaded.catalog_records]
        manifest_ids = loaded.manifest.get("worker_ids")
        expected_ids = set(dict(snapshot.record_hashes))
        if len(catalog_ids) != len(expected_ids) or len(set(catalog_ids)) != len(catalog_ids):
            return None
        if set(catalog_ids) != expected_ids or not isinstance(manifest_ids, list):
            return None
        normalized_manifest_ids = tuple(map(str, manifest_ids))
        if len(normalized_manifest_ids) != len(expected_ids):
            return None
        if len(set(normalized_manifest_ids)) != len(normalized_manifest_ids):
            return None
        if set(normalized_manifest_ids) != expected_ids:
            return None
        if int(loaded.manifest.get("count", -1)) != len(expected_ids):
            return None
        with _INDEX_SNAPSHOT_CACHE_LOCK:
            _INDEX_SNAPSHOT_CACHE[cache_key] = snapshot
            _INDEX_SNAPSHOT_CACHE.move_to_end(cache_key)
            while len(_INDEX_SNAPSHOT_CACHE) > 16:
                _INDEX_SNAPSHOT_CACHE.popitem(last=False)
        return snapshot
    except Exception:
        return None


def _build_live_tree(
    items: tuple[SkillRecord, ...],
    snapshot: SkillIndexSnapshot | None,
    *,
    item_label: str = "Skills",
    categories_by_id: Mapping[str, str] | None = None,
) -> tuple[RetrieverNode, dict[str, CatalogRecord]]:
    if snapshot is None:
        groups: dict[str, list[RetrieverItem]] = {}
        categories = {
            identifier: " > ".join(part.strip() for part in label.split(">") if part.strip())
            for identifier, label in (categories_by_id or {}).items()
        }
        for item in items:
            category = categories.get(item.worker_id, "")
            if category in {"/", "ROOT"}:
                category = ""
            groups.setdefault(category, []).append(
                RetrieverItem(item.worker_id, item.worker_id, item.name or item.worker_id, item.description)
            )
        ungrouped = groups.pop("", [])
        root = RetrieverNode(
            node_id="ROOT",
            label="ROOT",
            description=f"Installed {item_label}",
            items=tuple(ungrouped),
            children=tuple(
                RetrieverNode(node_id=f"category:{label}", label=label, items=tuple(members))
                for label, members in sorted(groups.items())
            ),
        )
        return root, {
            item.worker_id: CatalogRecord(
                item.worker_id,
                item.worker_id,
                worker_id=item.worker_id,
                name=item.name,
                description=item.description,
            )
            for item in items
        }

    leaf_cid_by_worker: dict[str, str] = {}
    for node in snapshot.nodes:
        worker_id = str(node.get("worker_id") or "").strip()
        cid = str(node.get("cid") or "").strip()
        if str(node.get("type") or "").strip().lower() == "leaf" and worker_id and cid:
            leaf_cid_by_worker[worker_id] = cid
    indexed_records: list[CatalogRecord] = []
    catalog: dict[str, CatalogRecord] = {}
    overlay_items: list[RetrieverItem] = []
    for item in items:
        cid = leaf_cid_by_worker.get(item.worker_id)
        if cid:
            record = CatalogRecord(
                choice_id=item.worker_id,
                payload=cid,
                worker_id=item.worker_id,
                name=item.name,
                description=item.description,
            )
            indexed_records.append(record)
            catalog[cid] = record
        else:
            overlay_items.append(RetrieverItem(item.worker_id, item.worker_id, item.name, item.description))
            catalog[item.worker_id] = CatalogRecord(
                item.worker_id,
                item.worker_id,
                worker_id=item.worker_id,
                name=item.name,
                description=item.description,
            )
    visible_nodes = _visible_taxonomy_nodes(snapshot.nodes, {record.payload for record in indexed_records})
    safe_nodes = tuple(
        {
            **node,
            **{
                key: sanitize_model_text(node.get(key) or "")
                for key in ("description", "select_when", "dont_select_when")
                if key in node
            },
        }
        for node in visible_nodes
    )
    root = build_tree_root(safe_nodes, catalog_records=indexed_records)
    if overlay_items:
        overlay = RetrieverNode(
            node_id=_OVERLAY_NODE_ID,
            label=_OVERLAY_SEGMENT,
            description=(
                f"{len(overlay_items)} of {len(items)} {item_label} are not in the other categories. "
                f"Search here or omit category to search all {item_label}, including these."
            ),
            items=tuple(sorted(overlay_items, key=lambda item: (item.item_id.casefold(), item.item_id))),
        )
        root = RetrieverNode(
            node_id=root.node_id,
            label=root.label,
            description=root.description,
            children=tuple(root.children) + (overlay,),
            items=root.items,
        )
    return root, catalog


def _searchable_category_description(value: str) -> str:
    lines = []
    for raw_line in str(value or "").splitlines():
        line = raw_line.strip()
        if not line or line.casefold().startswith(("covers ", "representative ", "don't select when:")):
            continue
        lines.append(line)
    return " ".join(lines)


def _validate_taxonomy_nodes(nodes: tuple[dict[str, Any], ...], *, expected_worker_ids: set[str]) -> None:
    identifiers: set[str] = set()
    branch_ids: set[str] = set()
    leaf_worker_ids: set[str] = set()
    for node in nodes:
        cid = str(node.get("cid") or "").strip()
        kind = str(node.get("type") or "").strip().lower()
        worker_id = str(node.get("worker_id") or "").strip()
        if not cid or cid == _OVERLAY_NODE_ID or kind not in {"branch", "leaf"}:
            raise ValueError("pinned index snapshot contains invalid taxonomy nodes")
        if cid in identifiers:
            raise ValueError("pinned index snapshot contains invalid taxonomy nodes")
        if kind == "leaf" and (not worker_id or worker_id in leaf_worker_ids):
            raise ValueError("pinned index snapshot contains invalid taxonomy nodes")
        identifiers.add(cid)
        if kind == "branch":
            branch_ids.add(cid)
        else:
            leaf_worker_ids.add(worker_id)
    for cid in identifiers:
        if "." in cid and cid.rsplit(".", 1)[0] not in branch_ids:
            raise ValueError("pinned index snapshot contains an orphan taxonomy node")
    if leaf_worker_ids != expected_worker_ids:
        raise ValueError("pinned index snapshot does not match its record hashes")


def _unique_segment(value: str, identity: str, used: set[str]) -> str:
    base = _segment_base(value)
    candidate = base
    if candidate.casefold() in used:
        candidate = f"{base}-{hashlib.sha256(identity.encode('utf-8', errors='surrogatepass')).hexdigest()[:8]}"
    index = 2
    while candidate.casefold() in used:
        candidate = f"{base}-{index}"
        index += 1
    used.add(candidate.casefold())
    return candidate


def _segment_base(value: str) -> str:
    return _SAFE_SEGMENT.sub("-", str(value or "").strip()).strip(".-") or "unnamed"


def _join_path(parent: str, segment: str) -> str:
    return f"/{segment}" if parent == "/" else f"{parent}/{segment}"


def estimate_candidate_tokens(candidates: Iterable[tuple[str, str]]) -> int:
    """Estimate the token cost of newline-separated candidate metadata rows."""
    rendered = "\n".join(f"- {identifier}: {' '.join(description.split())}" for identifier, description in candidates)
    return (len(rendered) + 3) // 4


__all__ = [
    "DirectoryEntry",
    "SkillDirectoryView",
    "SkillFS",
    "SkillFSArtifact",
    "SkillIndexSnapshot",
    "SkillPromptBranch",
    "SkillPromptEntry",
    "SkillPromptSnapshot",
    "SkillRecordsProvider",
    "VisibleSkillNames",
    "capture_index_snapshot",
]
