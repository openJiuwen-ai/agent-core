# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded model planning; only the existing recluster primitive may edit the tree."""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from openjiuwen.core.foundation.llm import Model, UserMessage

from ._model_retry import invoke_model
from ._run_token_usage import model_usage_phase
from .agent_support import _result_text, cancel_safe_to_thread
from .context_pipeline import maintenance_workspace as workspace
from .path_safety import extended_path

# A bounded round can reduce even a pathological legacy root in stages. Do not
# send the whole subtree or create a private library copy for each model call.
PLAN_CHUNK = 20
MAX_PLAN_ITEMS = 120


def inventory(root: Path, scope: str):
    items = workspace.structure_inventory(root, scope, limit=MAX_PLAN_ITEMS)
    return [(f"i{index}", relative, {"id": f"i{index}", "kind": kind, "title": title[:80],
                                    "headings": [h[:60] for h in headings[:3]],
                                    "summary": preview[:160]})
            for index, (relative, kind, title, headings, preview) in enumerate(items[:MAX_PLAN_ITEMS])]


def _response(text: str):
    if text.startswith("```") and "\n" in text:
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(text)


def _merge_assignments(value, chunk, groups, config):
    """Require exact current-item coverage and retain stable group identities."""
    if not isinstance(value, dict) or not isinstance(value.get("new_groups"), list):
        raise ValueError("structure plan requires new_groups")
    assignments = value.get("assignments")
    if not isinstance(assignments, list):
        raise ValueError("structure plan requires assignments")
    ids = {entry["id"]: entry["kind"] for entry in chunk}
    proposed = {key: {**group, "members": dict(group["members"])} for key, group in groups.items()}
    allowed_new = set([
        f"g{index}" for index in range(MAX_PLAN_ITEMS) if f"g{index}" not in groups
    ][:len(chunk)])
    seen_labels = {group["label"].casefold() for group in groups.values()}
    new_ids = set()
    for group in value["new_groups"]:
        if not isinstance(group, dict):
            raise ValueError("invalid structure group")
        key, name, summary = group.get("id"), group.get("label"), group.get("summary")
        if not isinstance(key, str) or key not in allowed_new or key in new_ids:
            raise ValueError("invalid or ambiguous structure group")
        if not isinstance(name, str) or not 0 < len(name) <= 80:
            raise ValueError("invalid or ambiguous structure group")
        if not workspace.structure_label_is_readable(name) or name.casefold() in seen_labels:
            raise ValueError("invalid or ambiguous structure group")
        if not isinstance(summary, str) or not 0 < len(summary) <= 160:
            raise ValueError("invalid or ambiguous structure group")
        new_ids.add(key)
        seen_labels.add(name.casefold())
        proposed[key] = {"label": name, "summary": summary, "members": {}}
    seen = set()
    for assignment in assignments:
        if not isinstance(assignment, dict) or "group_id" not in assignment:
            raise ValueError("invalid structure assignment")
        item, group_id = assignment.get("item_id"), assignment["group_id"]
        if not isinstance(item, str) or item not in ids or item in seen:
            raise ValueError("duplicate or unknown structure item")
        if group_id is not None:
            if not isinstance(group_id, str) or group_id not in proposed:
                raise ValueError("unknown structure group")
            proposed[group_id]["members"][item] = ids[item]
        seen.add(item)
    if seen != ids.keys() or any(not proposed[key]["members"] for key in new_ids):
        raise ValueError("incomplete structure plan")
    for group in proposed.values():
        members = group["members"].values()
        if (sum(kind == "directory" for kind in members) > config.max_subdirectories_per_directory
                or sum(kind == "page" for kind in members) > config.max_pages_per_directory):
            raise ValueError("structure group exceeds directory capacity")
    groups.update(proposed)


def _mapping(root, scope, records, groups):
    target = root / scope
    used = {p.name.casefold() for p in extended_path(target).iterdir()}
    originals = {ident: relative for ident, relative, _ in records}
    mapping = {}
    for group in groups.values():
        label, members = group["label"], group["members"]
        # Leaving a singleton untouched avoids churn and arbitrary unrelated
        # supertopics. The next round can still consider it.
        if len(members) < 2 and next(iter(members.values())) == "directory":
            continue
        name = workspace.reserve_structure_group(label, list(members), used)
        prefix = PurePosixPath(scope) / name
        for member in members:
            relative = originals[member]
            mapping[relative] = (prefix / PurePosixPath(relative).name).as_posix()
    return mapping


async def plan(root, directory, config, model_factory, model_retry_factory):
    """Serial work on bounded item summaries with stable groups across chunks."""
    records = await cancel_safe_to_thread(inventory, root, directory["path"])
    if not records:
        return {}, None
    build = Model if model_factory is None else model_factory
    model = build(model_client_config=config.model_client, model_config=config.model_request)
    groups = {}
    with model_usage_phase("maintenance"):
        for offset in range(0, len(records), PLAN_CHUNK):
            chunk = [record[2] for record in records[offset:offset + PLAN_CHUNK]]
            previous = [
                {"id": key, "label": group["label"], "summary": group["summary"],
                 "directory_slots": config.max_subdirectories_per_directory
                 - sum(kind == "directory" for kind in group["members"].values()),
                 "page_slots": config.max_pages_per_directory
                 - sum(kind == "page" for kind in group["members"].values())}
                for key, group in groups.items()
            ]
            payload = {
                "items": chunk, "existing_groups": previous,
                "available_new_group_ids": [
                    f"g{index}" for index in range(MAX_PLAN_ITEMS) if f"g{index}" not in groups
                ][:len(chunk)],
                "new_group_directory_limit": config.max_subdirectories_per_directory,
                "new_group_page_limit": config.max_pages_per_directory,
            }
            prompt = (
                "Plan STRUCTURE ONLY for a PersonalContext library. Cluster items by specific actual meaning; "
                "preserve complete existing directories/pages. IDs have no semantic meaning. Reuse matching "
                "existing group IDs within remaining capacity, or define a new group with an available ID. "
                "Do not combine unrelated concepts to meet a count. Assign every current item exactly once "
                "to a group or null when there is no coherent grouping. Use short, specific labels in the "
                "library's language. Do not rewrite knowledge. Return JSON only: "
                '{"new_groups":[{"id":"g0","label":"topic","summary":"scope"}],'
                '"assignments":[{"item_id":"i0","group_id":"g0"}]}. '
                "Do not repeat definitions of existing groups or assign prior item IDs.\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            )
            try:
                response = await invoke_model(model, [UserMessage(content=prompt)], model_retry_factory)
            except Exception as exc:
                # No automatic retry or further API request. Return only the
                # already validated prefix, still subject to the full native
                # capacity/content/transaction validator. Cancellation is not
                # caught and never causes an extra publish.
                mapping = await cancel_safe_to_thread(_mapping, root, directory["path"], records, groups)
                if not mapping:
                    raise
                return mapping, exc
            _merge_assignments(_response(_result_text(response)), chunk, groups, config)
    return await cancel_safe_to_thread(_mapping, root, directory["path"], records, groups), None


def pressure(root, scope, config):
    target = root / scope
    return (max(0, workspace.pages(target) - config.max_pages_per_directory),
            max(0, workspace.directories(target) - config.max_subdirectories_per_directory))


def _read(root, relative):
    return extended_path(root / relative).read_bytes().decode("utf-8")


def preserve_descriptions(baseline, candidate, *, source, moved):
    """Carry existing descriptions as complete pages when moving intact subtrees."""
    before = workspace.snapshot(baseline)
    targets = {old: moved.get(old, old) for old in before}
    if len(set(targets.values())) != len(targets):
        raise ValueError("structure plan merges original descriptions")
    for old, target in targets.items():
        if old == target or PurePosixPath(old).name.casefold() != "description.md":
            continue
        expected = workspace.rewrite_markdown_links(
            _read(baseline, old), context_root=baseline, source_root=source,
            old_page_relative=old, new_page_relative=target, mapping=moved,
        )
        workspace.write(candidate / target, expected.encode("utf-8"))


def verify_lossless(baseline, candidate, *, source, moved: Mapping[str, str]):
    """Check every old page's unique destination and all non-navigation bytes.

    Exact expected link relocation uses the existing reference rewriter. Only
    generated navigation and generated reading guidance may change. A model never
    supplies text for this path, and no independent semantic review is needed.
    """
    before, after = workspace.snapshot(baseline), workspace.snapshot(candidate)
    targets = {old: moved.get(old, old) for old in before}
    if len(set(targets.values())) != len(targets) or not set(targets.values()) <= after.keys():
        raise ValueError("structure plan loses or merges original knowledge pages")
    for old, target in targets.items():
        raw = _read(baseline, old)
        expected = workspace.rewrite_markdown_links(
            raw, context_root=baseline, source_root=source, old_page_relative=old,
            new_page_relative=target, mapping=moved,
        )
        actual = _read(candidate, target)
        if PurePosixPath(old).name.casefold() == "description.md":
            expected_authored = workspace.structure_description_content(expected)
            equal = expected_authored == workspace.structure_description_content(actual)
        else:
            equal = expected == actual
        if not equal:
            raise ValueError("structure plan changed original authored knowledge: " + old)
    for path in after.keys() - set(targets.values()):
        if (PurePosixPath(path).name.casefold() != "description.md"
                or not workspace.program_only_navigation(_read(candidate, path))):
            raise ValueError("structure plan introduced unreviewed authored knowledge")
