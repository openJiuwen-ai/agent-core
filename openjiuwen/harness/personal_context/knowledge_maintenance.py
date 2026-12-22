# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded, independent maintenance of published PCS knowledge.

Models never hold the collection arrange lock. Each batch is an atomic edit
against explicitly tracked read dependencies, never a preferred-side merge.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import inspect
import json
import re
import shutil
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from functools import partial

from filelock import FileLock, Timeout
from markdown_it import MarkdownIt

from openjiuwen.core.foundation.llm import Model, UserMessage
from openjiuwen.core.common.exception.errors import BaseError

from . import context_levels
from . import context_pipeline as fs
from ._collection_audit import context_diff
from ._model_retry import invoke_model
from ._publication import commit_publication
from ._run_token_usage import model_usage_phase, run_usage_scope, summarize_run_usage
from .agent_support import _result_text, readonly_knowledge_review, run_personal_context_agent
from .context_guidance import DESCRIPTION_CHARS, DESCRIPTION_TARGET, PAGE_CHARS, _usage, _visit_count
from .context_retirement import create_run_sandbox, release_sandbox
from .context_usage import context_arrange_lock, context_update_lock, publish_with_usage, maintenance_commit_lease

DEFAULT_DIRECTORIES = 5
DEFAULT_DOCUMENTS = 50
MAX_DIRECTORIES = 50
MAX_DOCUMENTS = 500
LOCAL_DIRECTORIES = 2
LOCAL_DOCUMENTS = 10
INDEPENDENT_BATCH = 5
MODEL_RECHECK_MINUTES = 30
STATE_NAME = "knowledge_maintenance.json"


def now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def read_state(home: Path) -> dict:
    path = home / "state" / STATE_NAME
    fs._assert_path_chain_no_symlinks(path)
    try:
        value = json.loads(fs._extended_path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "pending": {}, "exceptions": {}, "history": [], "queue": []}
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError("invalid knowledge maintenance state")
    return value


def state_lock(home: Path):
    path = home / "state" / "knowledge_maintenance.lock"
    fs._assert_path_chain_no_symlinks(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(path, timeout=0, thread_local=False)


def update_state(home: Path, change: Callable[[dict], None]) -> dict:
    with state_lock(home):
        state = read_state(home)
        change(state)
        fs._atomic_write(home / "state" / STATE_NAME, json.dumps(state, ensure_ascii=False).encode("utf-8"))
        return state


async def initialize_legacy_levels(home: Path) -> None:
    """Mark only the pre-update inventory, atomically with a one-time marker."""
    if await fs._cancel_safe_to_thread(lambda: read_state(home).get("legacy_initialized", False)):
        return
    inventory = await fs._cancel_safe_to_thread(context_levels.fingerprints, home / "workspace" / "context")
    async with context_update_lock(home):
        def initialize():
            with maintenance_commit_lease(home), state_lock(home):
                state = read_state(home)
                if state.get("legacy_initialized"):
                    return
                values = context_levels.read_levels(home)
                for relative in inventory:
                    if values.get(relative, "unknown") == "unknown":
                        values[relative] = "agent"
                state["legacy_initialized"] = True
                commit_publication(home, changed_paths=set(), levels=values, publish=lambda: None,
                                   maintenance_state=json.dumps(state, ensure_ascii=False).encode("utf-8"))
        await fs._cancel_safe_to_thread(initialize)


def _body(text: str) -> str:
    # Program navigation is not authored knowledge and is rebuilt after merging.
    for start, end in ((fs._DIRECTORY_OVERVIEW_START, fs._DIRECTORY_OVERVIEW_END),
                       (fs._ROOT_NAVIGATION_START, fs._ROOT_NAVIGATION_END)):
        bounds = fs._managed_block_bounds(text, start=start, end=end)
        if bounds is not None:
            text = text[:bounds[0]] + text[bounds[1]:]
    return re.sub(r"(?m)^- 呈现(?:版本|签名)：.*\n?", "", text)


def length_version(relative: str, text: str) -> str:
    body = _body(text) if PurePosixPath(relative).name.casefold() == "description.md" else text
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _description_has_authored_body(text: str) -> bool:
    return bool(re.sub(r"\A# [^\r\n]*(?:\r?\n|$)", "", _body(text)).strip())


def is_long(relative: str, text: str) -> bool:
    if PurePosixPath(relative).name.casefold() == "description.md":
        return len(_body(text)) > DESCRIPTION_CHARS
    return len(text) > PAGE_CHARS


def scan(home: Path, config, *, scope: Sequence[str] | None = None, local: bool = False) -> list[dict]:
    """No models, usage events or implicit upgrades during discovery."""
    root = home / "workspace" / "context"
    if not fs._path_is_dir(root):
        return []
    state = read_state(home)
    levels = context_levels.read_levels(home)
    usage = _usage(home)
    def visits(path):
        return _visit_count(usage.get(path, {}))
    results = []
    pending = state.get("pending", {})
    for directory in [root, *(p for p in fs._walk_tree_paths(root) if fs._path_is_dir(p))]:
        relative = directory.relative_to(root).as_posix()
        if scope is not None and relative not in scope:
            continue
        fs._assert_path_chain_no_symlinks(directory)
        entries = [directory / path.name for path in fs._extended_path(directory).iterdir()]
        pages = [p for p in entries if fs._path_is_file(p) and p.suffix.casefold() == ".md"
                 and p.name.casefold() != "description.md"]
        children = [p for p in entries if fs._path_is_dir(p)]
        pressure = [max(0, len(pages) - config.max_pages_per_directory),
                    max(0, len(children) - config.max_subdirectories_per_directory)]
        documents = []
        for page in [*pages, directory / "description.md"]:
            if not fs._path_is_file(page):
                continue
            path = page.relative_to(root).as_posix()
            text = fs._extended_path(page).read_text(encoding="utf-8")
            low = levels.get(path) in {"rules", "balanced"}
            long = not local and is_long(path, text) and length_version(path, text) not in state.get("exceptions", {})
            if low or long:
                documents.append({"path": path, "low": low, "long": long,
                                  "version": length_version(path, text), "visits": visits(path)})
        if not any(pressure) and not documents:
            continue
        old = pending.get(relative, {})
        structure_versions = []
        if any(pressure):
            for page in fs._walk_tree_paths(directory):
                if fs._path_is_file(page) and page.suffix.casefold() == ".md":
                    text = _body(fs._extended_path(page).read_text(encoding="utf-8"))
                    structure_versions.append((page.relative_to(root).as_posix(), hashlib.sha256(text.encode()).hexdigest()))
        signature = hashlib.sha256(json.dumps([pressure, sorted(p.name for p in children), sorted(structure_versions),
            [(d["path"], d["version"], levels.get(d["path"])) for d in documents]],
            ensure_ascii=False).encode("utf-8")).hexdigest()
        if old.get("signature") != signature:
            old = {}
        seen = datetime.fromisoformat(old.get("seen", now().isoformat()))
        age = max(0, (now() - seen).days)
        penalty = old.get("penalized_until", "") > now().isoformat()
        score = 4 * sum(pressure) + 4 * (bool(documents) + sum(bool(p) for p in pressure)) + 2 * age
        score += sum(sorted((min(visits(p.relative_to(root).as_posix()), 5) for p in pages), reverse=True)[:5])
        results.append({"path": relative, "pressure": pressure,
                        "signature": signature,
                        "documents": sorted(documents, key=lambda d: (not d["long"], -d["visits"], d["path"])),
                        "priority": (penalty, -score, relative)})
    return sorted(results, key=lambda item: item["priority"])


def record_pending(home: Path, candidates: list[dict], batches: list[dict], round_id: str) -> None:
    """One failure per round, only for content validation, never model outages."""
    def change(state):
        pending = state.setdefault("pending", {})
        current = {item["path"]: item for item in candidates}
        for path in list(pending):
            if path not in current:
                del pending[path]
        for path, candidate in current.items():
            old = pending.get(path, {})
            if old.get("signature") != candidate["signature"]:
                old = {"seen": now().isoformat(), "failures": 0, "signature": candidate["signature"]}
            related = [item for item in batches if item.get("directory") == path]
            if any(item.get("validation_failed") for item in related) and old.get("failed_round") != round_id:
                old["failures"] = old.get("failures", 0) + 1
                old["failed_round"] = round_id
                if old["failures"] >= 2:
                    old["penalized_until"] = (now() + timedelta(days=3)).isoformat()
            elif related and all(item.get("status") == "completed" for item in related):
                old["failures"] = 0
                old.pop("penalized_until", None)
            pending[path] = old
    update_state(home, change)


def read_dependencies(baseline: Path):
    """Track read ranges and write prerequisites for one maintenance sandbox."""
    # The writer may consult this observer on its owning loop. Classify reads
    # from the private baseline inventory instead of performing a stat per tool call.
    directories = {Path("."), *(path.relative_to(baseline) for path in fs._walk_tree_paths(baseline)
                                if fs._path_is_dir(path))}
    return SimpleNamespace(baseline=baseline, baseline_directories=directories,
                           files=set(), trees=set(), directories=set(), sources=set())


def observe(deps, tool: str, args: Mapping[str, object]) -> None:
    values = [args.get(key) for key in ("file_path", "path", "source_path", "destination_path")]
    values.extend(args.get("scope_paths", []) or [])
    for value in values:
        if not isinstance(value, str):
            continue
        value = value.replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        # File tools may normalize to the current sandbox's absolute path.
        if "/context/" in value:
            value = "context/" + value.split("/context/", 1)[1]
        if "/materialized-source/" in value:
            value = "materialized-source/" + value.split("/materialized-source/", 1)[1]
        if tool in {"recluster_context", "plan", "apply"} and not value.startswith("context/"):
            value = "context/" + value
        if value in {"context", "context/"}:
            value = "context/"
        if value.startswith("materialized-source/"):
            deps.sources.add(value.split("/", 1)[1])
        elif value.startswith("context/"):
            relative = value[8:].rstrip("/") or "."
            if tool in {"grep", "glob", "search"}:
                deps.trees.add(relative)
            elif tool in {"list_files", "list"}:
                deps.directories.add(relative)
            elif Path(relative) in deps.baseline_directories:
                deps.trees.add(relative)
            else:
                deps.files.add(relative)
        elif tool in {"grep", "glob", "search", "list_files", "list"} and not value:
            deps.trees.add(".")
    if tool in {"grep", "glob"} and not any(values):
        deps.trees.add(".")


def observe_review(deps, action: str, path: str) -> None:
    observe(deps, action, {"path": path or "context/"})


def _bytes(root: Path, relative: str) -> bytes | None:
    path = root / relative
    fs._assert_path_chain_no_symlinks(path)
    if not fs._path_is_file(path):
        return None
    data = fs._extended_path(path).read_bytes()
    return _body(data.decode("utf-8")).encode("utf-8") if path.name.casefold() == "description.md" else data


def _members(root: Path, relative: str, recursive: bool) -> dict:
    directory = root / relative
    if not fs._path_is_dir(directory):
        return {}
    fs._assert_no_symlinks(directory)
    paths = fs._walk_tree_paths(directory) if recursive else [directory / p.name for p in fs._extended_path(directory).iterdir()]
    return {p.relative_to(root).as_posix(): ("directory" if fs._path_is_dir(p) else
            _bytes(root, p.relative_to(root).as_posix()) if recursive else "file") for p in paths}


def conflicts(deps, live: Path, changed: set[str], reviewed: set[str], moved: Mapping[str, str]) -> bool:
    for relative in deps.files | changed | reviewed | set(moved) | set(moved.values()):
        if _bytes(deps.baseline, relative) != _bytes(live, relative):
            return True
    for relative in deps.trees:
        if _members(deps.baseline, relative, True) != _members(live, relative, True):
            return True
    for relative in deps.directories:
        if _members(deps.baseline, relative, False) != _members(live, relative, False):
            return True
    # A newly added incoming link to a moved/deleted target was not rebased
    # by the old sandbox, even if the incoming page itself was never read.
    removed = set(changed)
    removed.update(moved)
    if removed:
        for page in fs._walk_tree_paths(live):
            if fs._path_is_file(page) and page.suffix.casefold() == ".md":
                relative = page.relative_to(live).as_posix()
                if fs._context_markdown_targets(page, context_root=live).intersection(removed):
                    if _bytes(deps.baseline, relative) != _bytes(live, relative):
                        return True
    return False


def local_scope(home: Path, collection: dict) -> tuple[list[str], list[str]]:
    root = home / "workspace" / "context"
    good, failed = set(collection["source_ids"]), set(collection.get("failed_source_ids", []))
    scope, blocked, cache = set(), set(), {}
    for page in fs._walk_tree_paths(root):
        if not fs._path_is_file(page) or page.suffix.casefold() != ".md" or page.name.casefold() == "description.md":
            continue
        relative = page.relative_to(root).as_posix()
        sources = fs._agent_page_source_ids(root, relative, final_context_root=root,
                                           source_root=home / "workspace" / "source-meta",
                                           alias_targets=None, cache=cache) or set()
        if sources.intersection(failed):
            blocked.add(relative)
        if sources.intersection(good) and not sources.intersection(failed):
            scope.add(PurePosixPath(relative).parent.as_posix())
    return sorted(scope), sorted(blocked)


def _statements(markdown: str) -> list[str]:
    """Visible statements including code/tables, excluding comments and generated navigation."""
    values = []
    for token in MarkdownIt("commonmark", {"html": True}).enable("table").parse(_body(markdown)):
        if token.type in {"fence", "code_block"}:
            values.append(token.content.strip())
        elif token.type == "inline":
            text = "".join(c.content if c.type not in {"html_inline", "image"} else ""
                           for c in token.children or [])
            values.extend(s.strip() for s in re.split(r"(?<=[。！？])|(?<=[.!?])\s+", text) if s.strip())
    return values


def _json(text: str) -> dict:
    value = text.strip()
    if value.startswith("```") and "\n" in value:
        value = value.split("\n", 1)[1].rsplit("```", 1)[0]
    result = json.loads(value)
    if not isinstance(result, dict):
        raise ValueError("maintenance result must be an object")
    return result


_SCORE_RULES = (
    "0 contradicts valid evidence or fabricates the opposite; 1 an entire fact disappears; "
    "2 a permission, object, quantity, unit, time or exception is lost/wrong; "
    "3 primary fact and conditions remain but another independent fact is lost; "
    "4 unresolved contradictory rules; 5 substantive uncertainty can change understanding or use; "
    "6 core facts and necessary conditions have evidence, minor uncertainty does not affect normal use; "
    "7 main information complete with minor nonessential differences; 8 complete with valid synthesis; "
    "9 meaning fully retained and almost unambiguous; 10 every fact, condition and detail is verifiable. "
    "Use integer scores. EACH concern must score above 5, never average."
)


def _validation(sandbox: Path, baseline: Path, home: Path, config, moved: dict, allowed: set[str],
                baseline_files: Mapping[str, tuple[int, str]], baseline_sources: Mapping[str, str]) -> set[str]:
    root = sandbox / "context"
    changed = fs._changed_context_paths(root, baseline_files)
    fs._assert_no_symlinks(sandbox)
    fs._validate_new_context_path_segments(changed, baseline_paths=set(baseline_files))
    # New knowledge only belongs to the chosen target scope. Incoming link
    # repairs outside it are permitted, semantic edits outside it are not.
    for path in changed:
        if not any(PurePosixPath(path).is_relative_to(PurePosixPath(scope)) for scope in allowed):
            if path not in moved.values():
                before = _bytes(baseline, path)
                after = _bytes(root, path)
                if (path.endswith("description.md") and before is not None and after is not None
                        and _body(before.decode("utf-8")) == _body(after.decode("utf-8"))):
                    continue
                if before is None:
                    raise ValueError("maintenance edit exceeds the chosen batch scope")
                if before != after and not fs._context_markdown_targets(baseline / path, context_root=baseline).intersection(moved):
                    raise ValueError("maintenance edit exceeds the chosen batch scope")
    fs._render_context_navigation(root, affected_directories={Path(p).parent for p in changed}, prune_empty=False)
    changed = fs._changed_context_paths(root, baseline_files)
    fs._validate_candidate(root, final_context_root=home / "workspace" / "context",
                           source_root=home / "workspace" / "source-meta", changed_paths=changed,
                           capacity_baseline_root=baseline, relocations=moved,
                           max_pages_per_directory=config.max_pages_per_directory,
                           max_subdirectories_per_directory=config.max_subdirectories_per_directory)
    fs._validate_reference_graph(root, final_context_root=home / "workspace" / "context",
                                source_root=home / "workspace" / "source-meta", repairable=True,
                                changed_paths=changed, baseline_root=baseline)
    fs._validate_agent_managed_source_identity(root, baseline_managed_pages_by_source=baseline_sources,
                                               deleted_source_ids=set(), source_root=home / "workspace" / "source-meta")
    return changed


def _index_private_baseline(baseline):
    owners = {source: path.relative_to(baseline).as_posix()
              for source, path in fs._managed_pages_by_source(baseline).items()}
    return read_dependencies(baseline), owners


def _prepare_briefing(baseline, baseline_files, inputs, records):
    """Read the immutable selected originals once, not once per candidate revision."""
    scope = PurePosixPath(records["scope"])
    selected = {doc["path"] for doc in records["documents"]}
    statements = {}
    for relative in baseline_files:
        if (relative.casefold().endswith(".md") and
                (relative in selected or records["structure"] and PurePosixPath(relative).is_relative_to(scope))):
            body = fs._extended_path(baseline / relative).read_text(encoding="utf-8")
            for index, text in enumerate(_statements(body)):
                statements[f"old:{relative}:{index}"] = text
    fs._extended_path(inputs / "briefing.md").write_text(
        json.dumps({**records, "statements": statements}, ensure_ascii=False), encoding="utf-8")
    return statements, json.dumps(records, ensure_ascii=False), fs._snapshot_managed_files(inputs)


def _candidate_evidence(root, baseline_files, changed, moved, statement_ids):
    """Inventory all visible pages; parse bodies only where an original actually changed."""
    visible = {p for p in baseline_files if p.casefold().endswith(".md")} - changed
    visible.update(p for p in changed if fs._path_is_file(root / p))
    targets = {moved.get(p, p) for p in changed & baseline_files.keys()}
    statements = {
        p: _statements(fs._extended_path(root / p).read_text(encoding="utf-8"))
        for p in targets & visible
    }
    membership = {p: set(values) for p, values in statements.items()}
    removed = {}
    for key, text in statement_ids.items():
        original = key[4:].rsplit(":", 1)[0]
        if original in changed and text not in membership.get(moved.get(original, original), ()):
            removed[key] = text
    return visible, statements, removed


def _trusted_intro(page, previous):
    text = fs._extended_path(page).read_text(encoding="utf-8")
    return not _description_has_authored_body(text) or previous == _body(text)


def _structure_documents(root, target, remaining):
    selected = []
    for page in fs._walk_tree_paths(target):
        if (fs._path_is_file(page) and page.suffix.casefold() == ".md"
                and len(page.relative_to(target).parts) <= 2):
            relative = page.relative_to(root).as_posix()
            text = fs._extended_path(page).read_text(encoding="utf-8")
            selected.append({"path": relative, "long": is_long(relative, text)})
            if len(selected) > remaining:
                return []
    return selected


async def run_batch(*, home: Path, config, pipeline, directory: dict, documents: list[dict],
                    structure: bool, history: list | None = None, round_id: str | None = None, model_factory=None,
                    model_retry_factory=None, collection: dict | None = None) -> dict:
    """One writer, one repair, no clean redo, no partial selection within a batch."""
    identity = hashlib.sha256(b"knowledge-maintenance").hexdigest() + "-" + uuid.uuid4().hex
    parent = home / "workspace" / "sandboxes" / "knowledge-maintenance" / identity
    sandbox, lease = parent / "sandbox", None

    def acquire_sandbox():
        # Retain ownership even when cancellation arrives while the thread is creating it.
        nonlocal sandbox, lease
        sandbox, lease = create_run_sandbox(home, identity, sandbox)

    def cleanup_sandbox():
        if lease is not None:
            try:
                shutil.rmtree(fs._extended_path(parent), ignore_errors=True)
            finally:
                release_sandbox(lease)
    baseline = parent / "baseline" / "context"
    source = home / "workspace" / "source-meta"
    live = home / "workspace" / "context"
    result = {"id": identity, "round_id": round_id, "status": "failed", "directory": directory["path"],
              "selected": [d["path"] for d in documents], "reviewed": [], "changed": []}
    try:
        await fs._cancel_safe_to_thread(acquire_sandbox)
        # Snapshot optimistically outside foreground locks. A changing input
        # discards this optional batch before any model work is requested.
        initial = await fs._cancel_safe_to_thread(fs._snapshot_managed_files, live)
        initial_source = await fs._cancel_safe_to_thread(fs._snapshot_managed_files, source)
        baseline_levels = await fs._cancel_safe_to_thread(context_levels.read_levels, home)
        await fs._cancel_safe_to_thread(fs._copy_tree, live, baseline)
        await fs._cancel_safe_to_thread(fs._copy_tree, baseline, sandbox / "context")
        await fs._cancel_safe_to_thread(fs._copy_tree, source, sandbox / "materialized-source")
        if (initial != await fs._cancel_safe_to_thread(fs._snapshot_managed_files, baseline)
                or initial != await fs._cancel_safe_to_thread(fs._snapshot_managed_files, live)
                or initial_source != await fs._cancel_safe_to_thread(fs._snapshot_managed_files, sandbox / "materialized-source")
                or baseline_levels != await fs._cancel_safe_to_thread(context_levels.read_levels, home)):
            result.update(status="conflict", reason="snapshot_changed")
            return result
        def make_directories():
            fs._extended_path(sandbox / "inputs").mkdir()
            fs._extended_path(sandbox / "tmp").mkdir()
        await fs._cancel_safe_to_thread(make_directories)
        dependencies, baseline_sources = await fs._cancel_safe_to_thread(_index_private_baseline, baseline)
        dependencies.files.update(d["path"] for d in documents)
        dependencies.directories.add(directory["path"])
        if structure:
            dependencies.trees.add(directory["path"])
        immutable = initial_source  # Already matched the private source copy above.
        moved = {}
        if pipeline is not None:
            plan, apply = pipeline._agent_recluster_hooks(sandbox, moved)
        else:
            async def plan(scopes, group_names=None):
                return await fs._agent_recluster_plan(
                    sandbox / "context", scopes, embed_texts=None,
                    max_pages_per_directory=config.max_pages_per_directory,
                    max_subdirectories_per_directory=config.max_subdirectories_per_directory,
                    group_names=group_names,
                )
            async def apply(mapping, scopes):
                return await fs._agent_recluster_apply(sandbox / "context", mapping, scopes,
                                                      source_root=source, relocations=moved)
        def description_bodies():
            return {p.relative_to(sandbox / "context").as_posix(): _body(fs._extended_path(p).read_text(encoding="utf-8"))
                    for p in fs._walk_tree_paths(sandbox / "context")
                    if fs._path_is_file(p) and p.name.casefold() == "description.md"}
        trusted_descriptions = await fs._cancel_safe_to_thread(description_bodies)
        edited_descriptions = set()
        selected_paths = {d["path"] for d in documents}
        apply_tools = apply
        async def apply(mapping, scopes):
            permitted = selected_paths | {moved.get(p, p) for p in selected_paths}
            current = await fs._cancel_safe_to_thread(description_bodies)
            untrusted = {path for path, body in current.items()
                         if path not in trusted_descriptions and _description_has_authored_body(body)}
            if any(path not in permitted and body != trusted_descriptions.get(path)
                   for path, body in current.items() if path in trusted_descriptions):
                raise ValueError("semantic description edit outside the selected review batch")
            for path, body in current.items():
                if path in trusted_descriptions and body != trusted_descriptions[path]:
                    edited_descriptions.add(next((p for p in selected_paths if moved.get(p, p) == path), path))
            result = await apply_tools(mapping, scopes)
            updated = await fs._cancel_safe_to_thread(description_bodies)
            trusted_descriptions.clear()
            trusted_descriptions.update({path: body for path, body in updated.items() if path not in untrusted})
            return result
        proposal = await plan([directory["path"]]) if structure else None
        changes = {}
        issues = []
        final = {}
        prompt = (
            "Perform independent PCS MAINTENANCE on published knowledge, never collection. "
            "Read COMPLETE selected documents before approving them. Existing source files under "
            "materialized-source are read-only. Historical messages are background evidence only, "
            "their old paths/tools/unpublished drafts are obsolete. Work only on this batch. "
            "Approved unchanged content counts as complete review; browsing/moving does not. "
            "A structure-only batch permits moves and link/navigation repair, not semantic rewriting of ordinary pages. "
            "Preserve all independent facts, permissions, numbers, dates, versions, negations, exceptions, "
            "sources and conflicts. Use recluster_context before regrouping. Every overloaded directory "
            "must attempt a semantically valid reduction, never mechanically combine unrelated topics. "
            "For each long document split by meaning, keeping an entry at its ORIGINAL path. "
            "Placement priority is matching existing child, same directory, new semantic child. "
            "Estimate both page and child counts before splitting; if full use clustering in THIS batch. "
            f"Ordinary pages split only above {PAGE_CHARS} characters. Description authored intro above "
            f"{DESCRIPTION_CHARS} characters should shrink to {DESCRIPTION_TARGET}, preserving complete navigation. "
            "Never use mechanical fixed-size fragments. If inseparable content cannot safely split, keep a "
            "complete independent page and explain a version-specific length exception. Capacity deferral "
            "and model failure are NOT inseparable-content exceptions. Return a final JSON object only "
            "{completed:true, reviewed:[original paths completely reviewed], skipped:[paths], skip_reasons:{path:reason}, "
            "witnesses:[{id:old-statement-id,path:final page,quote:exact visible evidence,reason:...}], "
            "exceptions:[{path:...,reason:...}], levels:{final path:agent|rules|balanced|unknown}, derived:{new path:reviewed original path}}. "
            "For split descendants mark agent only when FINAL content is fully covered by your review, "
            "otherwise inherit the original level explicitly. All related edits must be complete together.\n"
        )
        records = {"scope": directory["path"], "structure": structure, "documents": documents,
                   "published_collection": collection,
                   "clustering": proposal, "original_levels": baseline_levels}
        statement_ids, prompt_records, known_input = await fs._cancel_safe_to_thread(
            _prepare_briefing, baseline, initial, sandbox / "inputs", records)
        prompt += prompt_records

        async with AsyncExitStack() as stack:
            reviewer = None

            async def validate(output: str, _sandbox: Path):
                nonlocal final, reviewer, issues
                try:
                    final = _json(output)
                    if final.get("completed") is not True:
                        return ["maintenance Agent has not completed this batch"]
                    reviewed = final.get("reviewed", [])
                    if not isinstance(reviewed, list) or len(set(reviewed)) != len(reviewed):
                        return ["reviewed must be a unique path list"]
                    selected = {d["path"] for d in documents}
                    if not set(reviewed) <= selected:
                        return ["reviewed contains a document outside the selected batch"]
                    skipped = final.get("skipped", [])
                    if (not isinstance(skipped, list) or any(not isinstance(p, str) for p in skipped)
                            or set(skipped) & set(reviewed) or set(skipped) | set(reviewed) != selected):
                        return ["every selected original must be either completely reviewed or explicitly skipped"]
                    explanations = final.get("skip_reasons", {})
                    if not isinstance(explanations, dict) or any(not isinstance(explanations.get(p), str) or not explanations[p].strip() for p in skipped):
                        return ["each skipped document requires a reason"]
                    result.update(work_completed=True, reviewed=reviewed, skipped=skipped)
                    def check_inputs():
                        fs._validate_unchanged_tree(
                            sandbox / "materialized-source", immutable, name="maintenance sources")
                        fs._validate_unchanged_tree(sandbox / "inputs", known_input, name="maintenance inputs")
                    await fs._cancel_safe_to_thread(check_inputs)
                    try:
                        changed = await fs._cancel_safe_to_thread(
                            _validation, sandbox, baseline, home, config, dict(moved), {directory["path"]},
                            initial, baseline_sources)
                    except BaseError as exc:
                        return [str(exc)]
                    root = sandbox / "context"
                    visible, candidate_statements, removed = await fs._cancel_safe_to_thread(
                        _candidate_evidence, root, initial, changed, dict(moved), statement_ids)
                    # Only this validation attempt owns the following derived data. A repair may change any page.
                    bodies = {}
                    def body_for(path):
                        if path not in bodies:
                            bodies[path] = _body(fs._extended_path(root / path).read_text(encoding="utf-8"))
                        return bodies[path]

                    def has_quote(path, quote):
                        return fs._path_is_file(root / path) and quote in body_for(path)

                    witnesses = final.get("witnesses", [])
                    mapped = {item.get("id"): item for item in witnesses if isinstance(item, dict)}
                    missing = set(removed) - mapped.keys()
                    if missing:
                        return ["Explain every removed original statement with its final visible witness. "
                                + json.dumps({key: removed[key] for key in sorted(missing)}, ensure_ascii=False)]
                    doubts = []
                    for key, text in removed.items():
                        item = mapped[key]
                        target = item.get("path", "")
                        quote = item.get("quote", "")
                        if target not in visible or not isinstance(quote, str) or not quote.strip():
                            return ["maintenance statement witness is missing its final evidence"]
                        if not item.get("reason") or not await fs._cancel_safe_to_thread(has_quote, target, quote):
                            return ["maintenance statement witness is not in final visible content"]
                        dependencies.files.add(moved and next((p for p, new in moved.items() if new == target), target) or target)
                        doubts.append({"id": key, "original": text, "final": item})
                    exceptions = final.get("exceptions", [])
                    for exception in exceptions:
                        if not isinstance(exception, dict) or not exception.get("reason"):
                            return ["length exception requires an inseparable-content reason"]
                        target = exception.get("path")
                        if target not in selected or target not in reviewed:
                            return ["only a completely reviewed selected document can receive a length exception"]
                    exception_paths = {e["path"] for e in exceptions}
                    changed_originals = changed & initial.keys()

                    def check_originals():
                        for doc in documents:
                            target = moved.get(doc["path"], doc["path"])
                            page = root / target
                            if (doc["long"] and doc["path"] in reviewed and fs._path_is_file(page)
                                    and is_long(target, fs._extended_path(page).read_text(encoding="utf-8"))
                                    and doc["path"] not in exception_paths):
                                return "long selected page still exceeds its limit without a safe length exception"
                        old_cache, new_cache = {}, {}
                        for path in changed_originals:
                            old = fs._agent_page_source_ids(baseline, path, final_context_root=live, source_root=source,
                                                            alias_targets=None, cache=old_cache)
                            new = fs._agent_page_source_ids(root, moved.get(path, path), final_context_root=live,
                                                            source_root=source, alias_targets=None, cache=new_cache)
                            if old is None or new is None or not old <= new:
                                return "maintenance must preserve original source attribution for " + path
                        return None

                    original_error = await fs._cancel_safe_to_thread(check_originals)
                    if original_error:
                        return [original_error]
                    if doubts or issues:
                        diff = await fs._cancel_safe_to_thread(context_diff, baseline, root, changed_paths=changed)
                        changes.clear()
                        changes.update(diff)
                        if reviewer is None:
                            reviewer = await stack.enter_async_context(readonly_knowledge_review(
                                sandbox=sandbox, baseline=baseline.parent, changes=changes,
                                model_client=config.model_client, model_request=config.model_request,
                                model_factory=model_factory, model_retry_factory=model_retry_factory,
                                observer=partial(observe_review, dependencies)))
                        query = ("Review ALL semantic concerns against complete original and final visible knowledge. "
                                 "Read associated pages and conditions. JSON {checks:[{id,passed,reason,path,quote,score}]}. "
                                 "quote must be exact final visible text, reason must justify preserved meaning. "
                                 + (_SCORE_RULES if issues else "First review uses passed true/false for each concern.")
                                 + "\n" + json.dumps({"concerns": doubts, "previous": issues}, ensure_ascii=False))
                        assessment = _json(await reviewer(query))
                        checks = assessment.get("checks", [])
                        expected = {d["id"] for d in doubts} | {i["id"] for i in issues}
                        if len(checks) != len(expected) or {c.get("id") for c in checks} != expected:
                            return ["independent semantic review is incomplete"]
                        failed = []
                        for check in checks:
                            quote = check.get("quote")
                            target = check.get("path")
                            if not isinstance(target, str) or target not in visible:
                                return ["independent semantic review evidence must be a final knowledge page"]
                            valid = (isinstance(quote, str) and quote.strip() and check.get("reason")
                                     and await fs._cancel_safe_to_thread(has_quote, target, quote))
                            passed = (type(check.get("score")) is int and 5 < check["score"] <= 10) if issues else check.get("passed") is True
                            if not valid or not passed:
                                failed.append(check)
                        issues = failed
                        if issues:
                            return ["Independent semantic review requires this batch to be corrected together. "
                                    + json.dumps(issues, ensure_ascii=False)]
                    approved_levels = final.get("levels", {})
                    derived = final.get("derived", {})
                    if not isinstance(approved_levels, dict) or not isinstance(derived, dict):
                        return ["levels and derived must be path maps"]
                    for path in changed - initial.keys() - set(moved.values()):
                        if path not in visible:
                            continue
                        if PurePosixPath(path).name.casefold() == "description.md":
                            if await fs._cancel_safe_to_thread(
                                    _trusted_intro, root / path, trusted_descriptions.get(path)):
                                continue
                        if approved_levels.get(path) not in context_levels.LEVELS - {"unknown"} or derived.get(path) not in reviewed:
                            return ["each new detail must declare its reviewed original and an explicit processing level"]
                    for path, level in approved_levels.items():
                        if level not in context_levels.LEVELS or path not in visible:
                            return ["invalid maintenance level entry"]
                        original = derived.get(path, next((old for old, new in moved.items() if new == path), path))
                        if level == "agent" and original not in reviewed:
                            return ["only completely reviewed selected originals or their declared descendants can be upgraded"]
                        if path != original and path not in moved.values() and original not in reviewed:
                            return ["a descendant must identify its completely reviewed selected original"]
                    permitted = set(reviewed)
                    if not edited_descriptions <= permitted:
                        return ["semantic description edit outside the selected review batch"]
                    final_reviewed = permitted | {moved.get(p, p) for p in permitted}
                    def check_scope_and_sources():
                        if any(path not in final_reviewed and body != trusted_descriptions.get(path)
                               for path, body in description_bodies().items() if path in trusted_descriptions):
                            return "semantic description edit outside the selected review batch", set()
                        for path in changed_originals - permitted:
                            if PurePosixPath(path).name.casefold() == "description.md":
                                continue
                            before = _statements(fs._extended_path(baseline / path).read_text(encoding="utf-8"))
                            if before != candidate_statements.get(moved.get(path, path)):
                                return "semantic edit outside the selected review batch", set()
                        sources = set()
                        for tree, paths in (
                                (baseline, changed | set(reviewed)),
                                (root, changed | {moved.get(p, p) for p in reviewed})):
                            cache = {}
                            for path in paths:
                                if fs._path_is_file(tree / path):
                                    found = fs._agent_page_source_ids(
                                        tree, path, final_context_root=live, source_root=source,
                                        alias_targets=None, cache=cache)
                                    sources.update(s + ".md" for s in found or ())
                        return None, sources

                    scope_error, observed_sources = await fs._cancel_safe_to_thread(check_scope_and_sources)
                    if scope_error:
                        return [scope_error]
                    dependencies.sources.update(observed_sources)
                    result.update(reviewed=reviewed, changed=sorted(changed))
                    return []
                except (ValueError, KeyError, TypeError) as exc:
                    return [f"invalid maintenance result ({type(exc).__name__})"]

            if history:
                from .agent_support import validate_personal_context_messages
                try:
                    validate_personal_context_messages(history)
                except BaseError:
                    history = None
                    result["context_rebuilt"] = True
            messages = list(history or []) + [UserMessage(content=prompt)]
            async def validate_and_record(output, path):
                errors = await validate(output, path)
                if errors:
                    result.update(reason="validation_failed", issues=errors)
                else:
                    result.pop("reason", None)
                    result.pop("issues", None)
                return errors
            await run_personal_context_agent(
                model_client=config.model_client, model_request=config.model_request,
                model_factory=model_factory, model_retry_factory=model_retry_factory,
                sandbox_path=sandbox, messages=messages, validate_result=validate_and_record,
                max_pages_per_directory=config.max_pages_per_directory,
                max_subdirectories_per_directory=config.max_subdirectories_per_directory,
                recluster_plan=plan, recluster_apply=apply, relocations=moved,
                allow_clean_redo=False, tool_observer=partial(observe, dependencies),
            )
        result["status"] = "completed"
        result["moved"] = dict(moved)
        result["skip_reasons"] = final.get("skip_reasons", {})
        changed = set(result["changed"])
        reviewed = set(result["reviewed"])
        merged = fs._extended_path(parent / "merged")

        def prepare():
            current_levels = context_levels.read_levels(home)
            current_sources = fs._snapshot_managed_files(source)
            if conflicts(dependencies, live, changed, reviewed, moved) or any(
                baseline_levels.get(p) != current_levels.get(p) for p in reviewed | dependencies.files
            ) or any(current_sources.get(p) != immutable.get(p) for p in dependencies.sources):
                return None
            version = fs._snapshot_managed_files(live)
            fs._copy_tree(live, merged)
            if fs._snapshot_managed_files(merged) != version:
                return None
            for path in changed:
                target = merged / path
                candidate = sandbox / "context" / path
                if fs._path_is_file(candidate):
                    if candidate.name.casefold() == "description.md" and _bytes(baseline, path) == _bytes(sandbox / "context", path):
                        continue
                    fs._atomic_write(target, fs._extended_path(candidate).read_bytes())
                else:
                    fs._extended_path(target).unlink(missing_ok=True)
            fs._remove_empty_directories(merged)
            fs._render_context_navigation(merged, affected_directories={Path(p).parent for p in changed}, prune_empty=False)
            fs._validate_candidate(merged, final_context_root=live, source_root=source,
                                   changed_paths=changed, capacity_baseline_root=live, relocations=moved,
                                   max_pages_per_directory=config.max_pages_per_directory,
                                   max_subdirectories_per_directory=config.max_subdirectories_per_directory)
            fs._validate_reference_graph(merged, final_context_root=live, source_root=source,
                                        repairable=False, changed_paths=changed, baseline_root=live)
            target = directory["path"]
            result["capacity"] = {
                kind: {"before": count(live / target), "after": count(merged / target), "limit": limit}
                for kind, count, limit in (
                    ("pages", fs._directory_ordinary_markdown_count, config.max_pages_per_directory),
                    ("subdirectories", fs._directory_direct_subdirectory_count, config.max_subdirectories_per_directory))
            }
            values = context_levels.publication_levels(
                home, merged, relocations=moved, sandbox_values={},
                sandbox_fingerprints=context_levels.fingerprints(sandbox / "context"))
            for path, level in final.get("levels", {}).items():
                if path in values and path in changed:
                    values[path] = level
            for path in reviewed:
                target = moved.get(path, path)
                if target in values:
                    values[target] = "agent"
            # Every new detail has an explicit inherited or reviewed level.
            for path in changed:
                if path not in values or path in current_levels or path in moved.values():
                    continue
                if path not in final.get("levels", {}) and path not in reviewed:
                    original = final.get("derived", {}).get(path)
                    values[path] = baseline_levels.get(original, "unknown")
            return version, current_levels, current_sources, values

        prepared = await fs._cancel_safe_to_thread(prepare)
        if prepared is None:
            result.update(status="conflict", reason="published_dependencies_changed")
            return result
        version, level_version, source_version, values = prepared
        # Only the prepared, cancellation-safe disk commit owns foreground locks.
        try:
            async with context_arrange_lock(home, timeout=0) as safe:
                if not safe:
                    result.update(status="conflict", reason="collection_has_priority")
                    return result
                async with context_update_lock(home, timeout=0):
                    def publish():
                        with maintenance_commit_lease(home):
                            current_sources = fs._snapshot_managed_files(source)
                            if (fs._snapshot_managed_files(live) != version
                                    or context_levels.read_levels(home) != level_version
                                    or any(current_sources.get(p) != source_version.get(p) for p in dependencies.sources)):
                                result.update(status="conflict", reason="published_dependencies_changed")
                                return
                            with state_lock(home):
                                state = read_state(home)
                                for item in final.get("exceptions", []):
                                    path = moved.get(item["path"], item["path"])
                                    state.setdefault("exceptions", {})[length_version(path, fs._extended_path(merged / path).read_text(encoding="utf-8"))] = item["reason"]
                                state["last_committed_batch"] = identity
                                old_by_new = {new: old for old, new in moved.items()}
                                result["upgraded"] = [p for p, level in values.items()
                                    if level == "agent" and level_version.get(old_by_new.get(p, p)) != "agent"]
                                state["last_committed_result"] = {**result, "saved": True}
                                actual_changed = fs._changed_context_paths(merged, version)
                                commit_publication(home, changed_paths=actual_changed, levels=values,
                                                   publish=lambda: publish_with_usage(home, merged, moved),
                                                   maintenance_state=json.dumps(state, ensure_ascii=False).encode("utf-8"))
                            result["saved"] = True
                    await fs._cancel_safe_to_thread(publish)
        except Timeout:
            result.update(status="conflict", reason="collection_has_priority")
        return result
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        details = (exc.details or {}) if isinstance(exc, BaseError) else {}
        from openjiuwen.core.common.logging import logger
        logger.warning("PersonalContext optional maintenance batch failed (%s): %s", type(exc).__name__, exc)
        result.update(status="failed", reason=result.get("reason", type(exc).__name__),
                      validation_failed=bool(details.get("repair_exhausted")),
                      stop_round=not bool(details.get("repair_exhausted")))
        return result
    finally:
        # Owned tree only. No recovery writes touch the published library.
        await fs._cancel_safe_to_thread(cleanup_sandbox)


async def probe(config, model_factory=None, model_retry_factory=None) -> None:
    build = Model if model_factory is None else model_factory
    model = build(model_client_config=config.model_client, model_config=config.model_request)
    with model_usage_phase("maintenance"):
        response = await invoke_model(model, [UserMessage(content="Reply OK for PCS maintenance availability check.")], model_retry_factory)
    if not _result_text(response).strip():
        raise ValueError("empty maintenance model probe")


async def run_round(*, home: Path, config, pipeline, request: dict, should_stop: Callable[[], bool],
                    report: dict, progress: Callable[[dict], None], model_factory=None, model_retry_factory=None) -> dict:
    local = request["kind"] == "local"
    directory_limit = LOCAL_DIRECTORIES if local else config.maintenance_max_directories
    document_limit = LOCAL_DOCUMENTS if local else config.maintenance_max_documents
    used_directories, reviewed, attempted = set(), set(), set()
    attempted_directories, attempted_documents = set(), set()
    batches = []
    usage = {}
    stopped = False
    async def notify():
        value = progress(report)
        if inspect.isawaitable(value):
            await value
    with run_usage_scope(usage, "maintenance"):
        while True:
            if should_stop():
                stopped = True
                break
            candidates = await fs._cancel_safe_to_thread(scan, home, config, scope=request.get("scope"), local=local)
            batch = None
            for directory in candidates:
                path = directory["path"]
                if path not in attempted_directories and len(attempted_directories) >= directory_limit:
                    continue
                structure_key = (path, "structure")
                blocked = set(request.get("blocked_paths", []))
                has_blocked = any(PurePosixPath(p).is_relative_to(PurePosixPath(path)) for p in blocked)
                if any(directory["pressure"]) and structure_key not in attempted and not has_blocked:
                    # A related semantic group must fit as a whole. A larger
                    # structure can still move intact without reviewing bodies.
                    root = home / "workspace/context"
                    selected = await fs._cancel_safe_to_thread(
                        _structure_documents, root, root / path, document_limit - len(attempted_documents))
                    batch = directory, selected, True
                    attempted.add(structure_key)
                    break
                docs = [d for d in directory["documents"] if (path, d["path"]) not in attempted
                        and d["path"] not in reviewed and d["path"] not in blocked]
                remaining = document_limit - len(attempted_documents)
                if docs and remaining > 0:
                    # Long semantic operations are related units. Ordinary
                    # independent reviews are at most five in this directory.
                    selected = docs[:1] if docs[0]["long"] else [d for d in docs if not d["long"]][:min(INDEPENDENT_BATCH, remaining)]
                    batch = directory, selected, False
                    attempted.update((path, d["path"]) for d in selected)
                    break
            if batch is None:
                break
            directory, documents, structure = batch
            # Charge dispatch independently of completed-work counters.
            attempted_directories.add(directory["path"])
            attempted_documents.update(doc["path"] for doc in documents)
            report["current_directory"] = directory["path"]
            await notify()
            try:
                item = await run_batch(home=home, config=config, pipeline=pipeline, directory=directory,
                                       documents=documents, structure=structure, history=request.get("history"), round_id=request.get("id"),
                                       collection=request.get("collection"),
                                       model_factory=model_factory, model_retry_factory=model_retry_factory)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                item = {"status": "failed", "directory": directory["path"], "reason": type(exc).__name__, "reviewed": []}
                batches.append(item)
                # A failed invocation has already exhausted the existing retry
                # policy. Never request the next batch to probe it again.
                if isinstance(exc, BaseError) and not (exc.details or {}).get("repair_exhausted"):
                    report["reason"] = "model_request_failed"
                    break
            else:
                batches.append(item)
                if item.get("work_completed") or item["status"] == "completed":
                    used_directories.add(directory["path"])
                    reviewed.update(item.get("reviewed", []))
            report.update(directory_count=len(used_directories), document_count=len(reviewed), batches=batches)
            await notify()
            if item.get("stop_round"):
                report["reason"] = "model_request_failed"
                break
    remaining = await fs._cancel_safe_to_thread(scan, home, config, scope=request.get("scope"), local=local)
    # Preserve unrelated global pending records during a local round.
    global_pending = await fs._cancel_safe_to_thread(scan, home, config)
    await fs._cancel_safe_to_thread(record_pending, home, global_pending, batches, request.get("id", uuid.uuid4().hex))
    report["remaining_directories"] = len(remaining)
    report["remaining_documents"] = sum(len(d["documents"]) for d in remaining)
    saved = sum(bool(b.get("saved")) or b["status"] == "completed" for b in batches)
    failures = any(b["status"] == "failed" for b in batches)
    has_conflicts = bool(remaining) and any(b["status"] == "conflict" for b in batches)
    report.update(status=("stopped" if stopped else "partial" if saved and (failures or has_conflicts) else
                          "failed" if failures else "not_saved" if has_conflicts and not saved else "completed"),
                  directory_count=len(used_directories), document_count=len(reviewed), batches=batches,
                  ended_at=now().isoformat(), token_usage=summarize_run_usage(usage)[0])
    return report
