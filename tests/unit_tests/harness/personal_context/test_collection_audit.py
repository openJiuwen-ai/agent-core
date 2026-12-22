from __future__ import annotations

import json
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context._collection_audit import (
    context_diff, inspection_tools, read_checklist, review_collection,
)
from openjiuwen.harness.personal_context.context_pipeline import _completed_document_ids


def _trees(tmp_path: Path) -> tuple[Path, Path]:
    before, after = tmp_path / "before", tmp_path / "after"
    for root in (before, after):
        (root / "context").mkdir(parents=True)
        (root / "context" / "note.md").write_text("# Note\nAdmins only.\n", encoding="utf-8")
    return before, after


def _reply(*items: tuple[str, str]) -> str:
    return json.dumps({"checklist": [{"id": key, "verdict": verdict, "reason": "Read context/note.md and source."}
                                     for key, verdict in items]})


@pytest.mark.asyncio
async def test_review_rechecks_disappeared_diff_after_repair_and_counts_only_final_source_decisions(tmp_path: Path):
    before, after = _trees(tmp_path)
    (after / "context" / "note.md").write_text("# Note\nEveryone.\n", encoding="utf-8")
    responses = iter([
        _reply(("input:0", "missing"), ("input:1", "pass"), ("diff:note.md", "damaged")),
        _reply(("input:0", "pass"), ("input:1", "pass"),
               ("previous:input:0", "pass"), ("previous:diff:note.md", "pass")),
    ])
    queries, repairs = [], []
    async def review(query, changes):
        queries.append((query, dict(changes)))
        return next(responses)
    async def repair(query):
        repairs.append(query)
        (after / "context" / "note.md").write_bytes((before / "context" / "note.md").read_bytes())
    outcome = {}
    await review_collection(sandbox=after, baseline=before,
                            sources=[{"logical_id": "a"}, {"logical_id": "b"}],
                            invoke_review=review, repair=repair, outcome=outcome)
    assert len(repairs) == 1
    assert '"logical_id": "a"' in repairs[0]
    assert queries[1][1] == {}
    assert "previous:diff:note.md" in queries[1][0]
    assert outcome["completed"] and not outcome["failed_ids"] and not outcome["damaged"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["request", "incomplete"])
async def test_unfinished_review_retains_known_omission_without_completing_its_version(tmp_path: Path, failure):
    before, after = _trees(tmp_path)
    calls, repairs = [], []
    async def review(query, changes):
        calls.append(query)
        if len(calls) == 1:
            return _reply(("input:0", "missing"), ("input:1", "pass"))
        if failure == "request":
            raise RuntimeError("controlled model failure")
        return '{"checklist":[]}'
    async def repair(query):
        repairs.append(query)
    outcome = {}
    await review_collection(sandbox=after, baseline=before,
                            sources=[{"logical_id": "a"}, {"logical_id": "b"}],
                            invoke_review=review, repair=repair, outcome=outcome)
    assert len(repairs) == 1
    assert outcome["failed_ids"] == {"a"} and not outcome["damaged"]
    assert not outcome["completed"]
    assert _completed_document_ids({"documents": [{"logical_id": "a"}, {"logical_id": "b"}],
                                    "_collection_audit": outcome}) == {"b"}


@pytest.mark.asyncio
async def test_two_content_repairs_then_unresolved_damage_discards_whole_batch(tmp_path: Path):
    before, after = _trees(tmp_path)
    (after / "context" / "note.md").write_text("# Note\nEveryone.\n", encoding="utf-8")
    repairs = []
    async def review(query, changes):
        items = [("input:0", "pass"), ("diff:note.md", "damaged")]
        if repairs:
            items.append(("previous:diff:note.md", "damaged"))
        return _reply(*items)
    async def repair(query):
        repairs.append(query)
    outcome = {}
    await review_collection(sandbox=after, baseline=before, sources=[{"logical_id": "a"}],
                            invoke_review=review, repair=repair, outcome=outcome)
    assert len(repairs) == 2
    assert outcome["damaged"]


@pytest.mark.asyncio
async def test_complete_inputs_are_required_even_when_candidate_has_no_diff_and_fills_are_bounded(tmp_path: Path):
    before, after = _trees(tmp_path)
    calls = []
    async def review(query, changes):
        calls.append(query)
        assert not changes
        if len(calls) < 3:
            return _reply(("input:0", "pass"))
        return _reply(("input:1", "pass"))
    async def repair(query):
        pytest.fail("fill does not consume content repairs")
    outcome = {}
    await review_collection(sandbox=after, baseline=before,
                            sources=[{"logical_id": "a"}, {"logical_id": "b"}],
                            invoke_review=review, repair=repair, outcome=outcome)
    assert len(calls) == 3 and outcome["completed"]
    assert not outcome["failed_ids"]
    assert read_checklist(_reply(("input:0", "pass"), ("input:0", "missing")), {"input:0"}) == {}


@pytest.mark.asyncio
async def test_inspector_reads_whole_sandbox_and_baseline_but_cannot_write_or_escape(tmp_path: Path):
    before, after = _trees(tmp_path)
    (after / "inputs").mkdir()
    (after / "inputs" / "full.md").write_text("all source content", encoding="utf-8")
    (after / "context" / "note.md").write_text("# Note\nChanged.\n", encoding="utf-8")
    tools = inspection_tools(after, before, context_diff(before / "context", after / "context"))
    assert [tool.card.name for tool in tools] == ["inspect_files"]
    tool = tools[0]
    assert "all source content" in str(await tool.invoke({"action": "read", "path": "inputs/full.md"}))
    assert "Admins only" in str(await tool.invoke({"action": "read", "tree": "baseline", "path": "context/note.md"}))
    for arguments in [{"action": "write", "path": "context/note.md"},
                      {"action": "read", "path": "../outside.md"},
                      {"action": "read", "path": "C:/outside.md"}]:
        with pytest.raises(ValueError):
            await tool.invoke(arguments)
    assert (after / "context" / "note.md").read_text(encoding="utf-8") == "# Note\nChanged.\n"

@pytest.mark.asyncio
async def test_review_diff_runs_off_loop_and_allows_callbacks(tmp_path, monkeypatch):
    import asyncio
    import threading
    from openjiuwen.harness.personal_context import _collection_audit as audit

    before, after = _trees(tmp_path)
    loop = asyncio.get_running_loop()
    callback = asyncio.Event()
    release = threading.Event()
    main_thread = threading.get_ident()
    original = audit.context_diff

    def diff(*args):
        assert threading.get_ident() != main_thread
        loop.call_soon_threadsafe(callback.set)
        release.wait()
        return original(*args)

    async def review(query, changes):
        return _reply(("input:0", "pass"))

    async def repair(query):
        pytest.fail("unchanged knowledge must not require repair")

    monkeypatch.setattr(audit, "context_diff", diff)
    task = asyncio.create_task(audit.review_collection(
        sandbox=after, baseline=before, sources=[{"logical_id": "a"}],
        invoke_review=review, repair=repair, outcome={},
    ))
    try:
        await callback.wait()
        assert not task.done()
    finally:
        release.set()
        await task

def test_validated_delta_matches_full_diff_without_reading_unchanged_files(tmp_path, monkeypatch):
    old, new = tmp_path / "before", tmp_path / "after"
    old.mkdir()
    new.mkdir()
    for root, values in ((old, {"keep.md": "keep", "edit.md": "old", "drop.md": "gone"}),
                         (new, {"keep.md": "keep", "edit.md": "new", "add.md": "more", "empty.md": ""})):
        for name, value in values.items():
            (root / name).write_text(value, encoding="utf-8")
    full = context_diff(old, new)
    assert set(full) == {"diff:edit.md", "diff:add.md", "diff:drop.md"}
    read = type(old).read_bytes

    def read_changed(path):
        assert path.name != "keep.md", "unchanged data must not be read for a validated delta"
        return read(path)

    monkeypatch.setattr(type(old), "read_bytes", read_changed)
    assert context_diff(old, new, changed_paths={"edit.md", "add.md", "drop.md", "empty.md"}) == full
