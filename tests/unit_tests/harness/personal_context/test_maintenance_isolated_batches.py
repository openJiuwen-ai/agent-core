from __future__ import annotations

import json
import shutil

import pytest
from filelock import Timeout

from openjiuwen.harness.personal_context import context_levels
from openjiuwen.harness.personal_context import context_pipeline as fs
from openjiuwen.harness.personal_context import context_usage as usage
from openjiuwen.harness.personal_context import knowledge_maintenance as maintenance
from openjiuwen.harness.personal_context._publication import commit_publication
from openjiuwen.harness.personal_context.agent_support import _agent_error
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.context_guidance import DESCRIPTION_CHARS, PAGE_CHARS
from openjiuwen.harness.personal_context.context_usage import (
    context_arrange_lock,
    context_update_lock,
    maintenance_commit_lease,
)
from openjiuwen.harness.personal_context.models import RawChangeItem
from openjiuwen.harness.personal_context.path_safety import extended_path
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata


def _config(**changes):
    return PersonalContextConfig.from_dict({
        "strategy_profile": "agent", "fetch_services": [],
        "model_client": {"client_provider": "OpenAI", "api_key": "test", "api_base": "https://example.invalid"},
        "model_request": {"model": "test"}, **changes,
    })


def _write(root, path, text):
    page = root / path
    extended_path(page.parent).mkdir(parents=True, exist_ok=True)
    extended_path(page).write_text(text, encoding="utf-8", newline="\n")
    return page


def _ordinary(size):
    return "# Guide\n\n" + "x" * (size - len("# Guide\n\n"))


def _description(size):
    # Generated navigation is not authored content, and must not trigger length governance.
    return (_ordinary(size) + "\n" + fs._DIRECTORY_OVERVIEW_START + "\n" + "[nav](child.md)\n" * 500
            + fs._DIRECTORY_OVERVIEW_END)


def _doc(path, *, low=False, long=True):
    return {"path": path, "low": low, "long": long}


@pytest.mark.parametrize("size,expected", [(PAGE_CHARS - 1, False), (PAGE_CHARS, False), (PAGE_CHARS + 1, True)])
def test_ordinary_length_boundary(size, expected):
    assert maintenance.is_long("guide.md", _ordinary(size)) is expected


@pytest.mark.parametrize("size,expected", [(DESCRIPTION_CHARS - 1, False),
                                             (DESCRIPTION_CHARS, False), (DESCRIPTION_CHARS + 1, True)])
def test_description_boundary_excludes_navigation(size, expected):
    # The newline separating authored text from generated block is counted as authored whitespace.
    text = _description(size - 1)
    assert len(maintenance._body(text)) == size
    assert len(text) > DESCRIPTION_CHARS
    assert maintenance.is_long("group/description.md", text) is expected


def test_path_local_version_exceptions_and_local_discovery(tmp_path):
    root = tmp_path / "workspace/context"
    text = _ordinary(PAGE_CHARS + 1)
    _write(root, "group/one.md", text)
    _write(root, "group/two.md", text)
    _write(root, "group/three.md", text)
    _write(root, "group/description.md", "# short\n")
    context_levels.write_levels(tmp_path, {"group/one.md": "agent", "group/two.md": "agent",
                                           "group/three.md": "rules", "group/description.md": "agent"})
    version = maintenance.length_version("group/one.md", text)
    maintenance.update_state(tmp_path, lambda state: state.update(exceptions={
        version: "legacy without path", "group/one.md": {"version": version, "reason": "inseparable"},
    }))
    result = maintenance.scan(tmp_path, _config())
    docs = {doc["path"]: doc for row in result for doc in row["documents"]}
    assert set(docs) == {"group/two.md", "group/three.md"}
    assert docs["group/three.md"]["low"] and docs["group/three.md"]["long"]
    local = maintenance.scan(tmp_path, _config(), local=True, scope=["group"])
    assert [(d["path"], d["low"], d["long"]) for d in local[0]["documents"]] == [
        ("group/three.md", True, False)]
    _write(root, "group/one.md", text + "x")
    changed = {doc["path"] for row in maintenance.scan(tmp_path, _config()) for doc in row["documents"]}
    assert changed == {"group/one.md", "group/two.md", "group/three.md"}


def test_length_exception_migration_does_not_follow_changed_content(tmp_path):
    live, merged = tmp_path / "live", tmp_path / "merged"
    text = _ordinary(PAGE_CHARS + 1)
    for path in ("one.md", "two.md"):
        _write(live, path, text)
    _write(merged, "new/one.md", text)
    _write(merged, "new/two.md", text + "x")
    state = {"exceptions": {path: {"version": maintenance.length_version(path, text), "reason": path}
                            for path in ("one.md", "two.md")}}
    maintenance._save_length_exceptions(state, live, merged,
                                        {"one.md": "new/one.md", "two.md": "new/two.md"}, [])
    assert set(state["exceptions"]) == {"new/one.md"}
    assert maintenance._has_length_exception(state, "new/one.md", text)
    assert not maintenance._has_length_exception(state, "new/two.md", text + "x")


def _split_plan(root, *, entry_body=None, detail_body=None, nested=False):
    original = "group/original.md"
    detail = "group/new/detail.md" if nested else "group/detail.md"
    link = "new/detail.md" if nested else "detail.md"
    _write(root, original, entry_body or f"# Entry\n\n[detail]({link})\n")
    _write(root, detail, detail_body or "# Details\n\nThe permission condition remains.\n")
    return original, detail


@pytest.mark.parametrize("failure", ["none", "missing_entry", "moved_entry", "long_detail", "hidden_link", "unlinked"])
def test_length_plan_requires_retained_entry_and_reachable_bounded_details(tmp_path, failure):
    root = tmp_path / "context"
    original, detail = _split_plan(root, nested=True)
    changed, moved = {original, detail}, {}
    if failure == "missing_entry":
        (root / original).unlink()
    elif failure == "moved_entry":
        moved[original] = "group/new/entry.md"
    elif failure == "long_detail":
        _write(root, detail, _ordinary(PAGE_CHARS + 1))
    elif failure == "hidden_link":
        _write(root, original, "# Entry\n\n<!-- [detail](new/detail.md) -->\n")
    elif failure == "unlinked":
        _write(root, original, "# Entry\n\nNo link here.\n")
    error = maintenance._validate_length_plan(
        root, [_doc(original, low=True)], {original}, [], changed, {original}, moved, {detail: original})
    assert (error is None) is (failure == "none")


@pytest.mark.parametrize("case", [
    "valid", "model_failure", "capacity", "no_review", "not_long", "duplicate", "shortened",
])
def test_exception_requires_final_long_version_and_machine_class(tmp_path, case):
    root = tmp_path / "context"
    path = "original.md"
    text = _ordinary(PAGE_CHARS if case == "shortened" else PAGE_CHARS + 1)
    _write(root, path, text)
    exception = {"path": path, "reason_code": "inseparable_content", "reason": "One inseparable contract"}
    if case in {"model_failure", "capacity"}:
        exception.update(reason_code=case, reason=case)
    accepted = [exception, exception] if case == "duplicate" else [exception]
    result = maintenance._validate_length_plan(root, [_doc(path, long=case != "not_long")],
        set() if case == "no_review" else {path}, accepted, {path}, {path}, {}, {})
    assert (result is None) is (case == "valid")
    if case == "valid":
        state = {"exceptions": {}}
        maintenance._save_length_exceptions(state, root, root, {}, accepted)
        assert maintenance._has_length_exception(state, path, text)
        assert not maintenance._has_length_exception(state, path, text + "x")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "periodic", "local"])
async def test_structure_commits_and_rescans_real_moved_pages_without_double_review(tmp_path, monkeypatch, kind):

    root = tmp_path / "workspace/context"
    source = tmp_path / "workspace/source-meta"
    source_id = upsert_source_metadata(source, RawChangeItem(
        logical_id="artifact-a", revision_id="v1", operation="upsert", title="Guide evidence",
        content="Only administrators may import.", original_ref="file:///synthetic.md", metadata={},
    ), provider="local_files", service_id="synthetic", observed_at="2026-01-01T00:00:00Z")
    source_link = f"[source](../../source-meta/{source_id}.md)\n"
    long_path, moved_path, low_path = "group/long.md", "group/new/long.md", "group/low.md"
    long_body = "# Contract\n\nOnly administrators may import.\n\n" + "x" * PAGE_CHARS + "\n" + source_link
    _write(root, long_path, long_body)
    _write(root, low_path, "# Another page\nLow-level knowledge.\n" + source_link)
    _write(root, "group/finished.md", "# Unrelated reviewed knowledge\n" + source_link)
    _write(root, "group/description.md", "# Group\n")
    _write(root, "description.md", "# Library\n")
    fs._render_context_navigation(root)
    context_levels.write_levels(tmp_path, {long_path: "rules", low_path: "balanced", "group/finished.md": "agent"})
    usage.record_read(tmp_path, long_path, allowed=lambda: True, session_id="visit-before-move")
    original_usage = usage._load_usage(tmp_path)["pages"][long_path]
    source_before = {p.name: p.read_bytes() for p in source.glob("*.md")}
    calls = []

    async def batch(**kwargs):
        docs = kwargs["documents"]
        directory = kwargs["directory"]["path"]
        if kwargs["structure"]:
            # Strictly separate structural units from semantic/document budget.
            assert docs == []
            calls.append(("structure", directory, []))
            candidate = tmp_path / "structural-candidate"
            shutil.copytree(root, candidate)
            before = maintenance.workspace.snapshot(root)
            (candidate / long_path).unlink()
            _write(candidate, moved_path, long_body.replace("../../source-meta/", "../../../source-meta/"))
            _write(candidate, "group/new/description.md", "# Subtopic\n")
            fs._render_context_navigation(candidate)
            relocations = {long_path: moved_path}
            changed = maintenance.workspace.changes(candidate, before)
            levels = context_levels.read_levels(tmp_path)
            levels[moved_path] = levels.pop(long_path)
            async with context_arrange_lock(tmp_path, timeout=0) as safe:
                assert safe
                async with context_update_lock(tmp_path, timeout=0):
                    with maintenance_commit_lease(tmp_path):
                        commit_publication(tmp_path, changed_paths=changed, levels=levels,
                            publish=lambda: usage.publish_with_usage(tmp_path, candidate, relocations))
            return {"kind": "structure", "status": "completed", "saved": True, "reviewed": [],
                    "moved": relocations, "directory": directory}
        paths = [d["path"] for d in docs]
        long = any(doc["long"] for doc in docs)
        calls.append(("long" if long else "upgrade", directory, paths))
        if long:
            assert paths == [moved_path] and docs[0]["low"]
            # Independent semantic refusal must never undo committed structure or level.
            return {"kind": "long", "status": "failed", "validation_failed": True,
                    "directory": directory, "reviewed": []}
        levels = context_levels.read_levels(tmp_path)
        levels.update({p: "agent" for p in paths})
        async with context_update_lock(tmp_path, timeout=0):
            with maintenance_commit_lease(tmp_path):
                commit_publication(tmp_path, changed_paths=set(), levels=levels, publish=lambda: None)
        return {"kind": "upgrade", "status": "completed", "saved": True, "directory": directory,
                "reviewed": paths}

    monkeypatch.setattr(maintenance, "run_batch", batch)
    request = {"id": "isolated-round", "kind": kind}
    if kind == "local":
        request["scope"] = ["group"]
        request["collection"] = {"source_ids": [source_id]}
    report = await maintenance.run_round(home=tmp_path, config=_config(max_pages_per_directory=2,
        maintenance_max_documents=10), pipeline=None, request=request, should_stop=lambda: False,
        report={}, progress=lambda _: None)
    assert calls[0] == ("structure", "group", [])
    assert sorted(p for _, _, paths in calls[1:] for p in paths) == sorted([moved_path, low_path])
    assert not (root / long_path).exists()
    expected = long_body.replace("../../source-meta/", "../../../source-meta/")
    assert (root / moved_path).read_text(encoding="utf-8") == expected
    assert {p.name: p.read_bytes() for p in source.glob("*.md")} == source_before
    levels = context_levels.read_levels(tmp_path)
    assert long_path not in levels and levels[low_path] == "agent"
    assert levels[moved_path] == ("agent" if kind == "local" else "rules")
    assert report["document_count"] == (2 if kind == "local" else 1)
    assert report["status"] == ("completed" if kind == "local" else "partial")
    actual_usage = usage._load_usage(tmp_path)["pages"]
    assert actual_usage[moved_path]["present"] and not actual_usage[long_path]["present"]
    for key in ("created_at", "last_read_at", "visits"):
        assert actual_usage[moved_path][key] == original_usage[key]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "levels", "maintenance_state", "usage_lock"])
async def test_usage_is_saved_only_after_complete_maintenance_transaction(tmp_path, monkeypatch, failure):

    home = tmp_path / "home"
    root = home / "workspace/context"
    text = "# Guide\n\nOnly admins may import.\n"
    _write(root, "one.md", text)
    _write(root, "description.md", "# Knowledge\n")
    fs._render_context_navigation(root)
    context_levels.write_levels(home, {"one.md": "rules"})
    maintenance.update_state(home, lambda state: state.update(marker="before"))
    usage.record_read(home, "one.md", allowed=lambda: True, session_id="visit-before-move")
    before = usage._load_usage(home)
    before_body = (root / "one.md").read_bytes()
    before_state = (home / "state/knowledge_maintenance.json").read_bytes()
    before_ledger = (home / "state/context_usage.json").read_bytes()
    candidate = tmp_path / "candidate"
    _write(candidate, "two.md", text)
    _write(candidate, "description.md", "# Knowledge\n")
    fs._render_context_navigation(candidate)
    changed = {"one.md", "two.md", "description.md"}
    ledger_path = home / "state/context_usage.json"
    state_path = home / "state/knowledge_maintenance.json"
    if failure == "levels":
        def fail_levels(*_args, **_kwargs):
            raise OSError("injected level write failure")
        monkeypatch.setattr(context_levels, "write_levels", fail_levels)
    elif failure == "maintenance_state":
        atomic = fs._atomic_write
        failed_once = False
        def fail_state(path, data):
            nonlocal failed_once
            if path == state_path and not failed_once:
                failed_once = True
                raise OSError("injected maintenance state failure")
            atomic(path, data)
        monkeypatch.setattr(fs, "_atomic_write", fail_state)
    elif failure == "usage_lock":
        def fail_lock(_home):
            raise Timeout(str(ledger_path))
        monkeypatch.setattr(usage, "usage_lock", fail_lock)

    def run():
        usage.publish_with_usage(home, candidate, {"one.md": "two.md"}, transaction=lambda publish:
            commit_publication(home, changed_paths=changed, levels={"two.md": "rules"}, publish=publish,
                               maintenance_state=b'{"version":1,"marker":"after"}'))

    async with context_arrange_lock(home, timeout=0) as safe:
        assert safe
        async with context_update_lock(home, timeout=0):
            with maintenance_commit_lease(home):
                if failure in {"levels", "maintenance_state"}:
                    with pytest.raises(OSError, match="injected"):
                        run()
                else:
                    run()
    if failure in {"levels", "maintenance_state"}:
        assert (root / "one.md").read_bytes() == before_body and not (root / "two.md").exists()
        assert context_levels.read_levels(home) == {"one.md": "rules"}
        assert state_path.read_bytes() == before_state
        assert ledger_path.read_bytes() == before_ledger
    else:
        assert not (root / "one.md").exists() and (root / "two.md").read_bytes() == before_body
        assert context_levels.read_levels(home) == {"two.md": "rules"}
        assert maintenance.read_state(home)["marker"] == "after"
        if failure == "none":
            after = usage._load_usage(home)["pages"]
            assert after["two.md"]["present"] and not after["one.md"]["present"]
            for key in ("created_at", "last_read_at", "visits"):
                assert after["two.md"][key] == before["pages"]["one.md"][key]
        else:
            assert ledger_path.read_bytes() == before_ledger


@pytest.mark.asyncio
async def test_real_batch_rejects_new_detail_using_an_unrelated_source(tmp_path, monkeypatch):

    root = tmp_path / "workspace/context"
    sources = tmp_path / "workspace/source-meta"
    ids = []
    for n in range(2):
        ids.append(upsert_source_metadata(sources, RawChangeItem(
            logical_id=f"artifact-{n}", revision_id="v1", operation="upsert", title=f"Evidence {n}",
            content=f"Independent source {n}.", original_ref=f"file:///synthetic-{n}.md", metadata={},
        ), provider="local_files", service_id="synthetic", observed_at="2026-01-01T00:00:00Z"))
    original, detail = "group/one.md", "group/detail.md"
    text = f"# Guide\n\nOnly managers may import.\n\n[source](../../source-meta/{ids[0]}.md)\n"
    _write(root, original, text)
    _write(root, "group/description.md", "# Group\n")
    _write(root, "description.md", "# Library\n")
    fs._render_context_navigation(root)
    context_levels.write_levels(tmp_path, {original: "rules"})
    before = maintenance.workspace.snapshot(root)
    before_sources = maintenance.workspace.snapshot(sources)
    validation = []

    async def writer(**kwargs):
        candidate = kwargs["sandbox_path"] / "context"
        _write(candidate, original, text + "\n[New details](detail.md)\n")
        _write(candidate, detail, f"# Additional knowledge\n\nNot from the selected page.\n\n"
                                   f"[source](../../source-meta/{ids[1]}.md)\n")
        result = {"completed": True, "reviewed": [original], "skipped": [], "witnesses": [],
                  "exceptions": [], "levels": {detail: "rules"}, "derived": {detail: original}}
        validation.extend(await kwargs["validate_result"](json.dumps(result), kwargs["sandbox_path"]))
        assert any("declared original source attribution" in message for message in validation)
        raise _agent_error("unrelated source rejected", repair_exhausted=True, fallback_allowed=False)

    monkeypatch.setattr(maintenance, "run_personal_context_agent", writer)
    config = _config()
    [directory] = maintenance.scan(tmp_path, config)
    # All validators and transactions are real Core; only model output is a deterministic fixture.
    result = await maintenance.run_batch(home=tmp_path, config=config, pipeline=None,
        directory=directory, documents=directory["documents"], structure=False,
        model_factory=lambda **_kwargs: pytest.fail("source-invalid detail must not reach a model"))
    assert validation and not result.get("saved") and result["status"] == "failed"
    assert maintenance.workspace.snapshot(root) == before
    assert maintenance.workspace.snapshot(sources) == before_sources
    assert context_levels.read_levels(tmp_path) == {original: "rules"}
