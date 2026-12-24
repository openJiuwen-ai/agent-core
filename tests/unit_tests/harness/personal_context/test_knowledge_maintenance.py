from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context import context_levels, context_pipeline as fs
from openjiuwen.harness.personal_context import knowledge_maintenance as maintenance
from openjiuwen.harness.personal_context.agent_support import _agent_error
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.models import RawChangeItem
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata


def _config(**changes):
    return PersonalContextConfig.from_dict({
        "strategy_profile": "agent", "fetch_services": [],
        "model_client": {"client_provider": "OpenAI", "api_key": "test", "api_base": "https://example.invalid"},
        "model_request": {"model": "test"}, **changes,
    })


def _library(home: Path, count: int = 1):
    root = home / "workspace" / "context"
    (root / "研发").mkdir(parents=True)
    source = upsert_source_metadata(
        home / "workspace" / "source-meta", RawChangeItem(
            logical_id="original", revision_id="v1", operation="upsert", title="来源",
            content="仅管理员可批量导入。", original_ref="file:///sample.md", metadata={},
        ), provider="local_files", service_id="sample", observed_at="2026-01-01T00:00:00Z",
    )
    for index in range(count):
        (root / f"研发/资料{index}.md").write_text(
            f"# 资料{index}\n\n仅管理员可批量导入。\n\n[来源](../../source-meta/{source}.md)\n", encoding="utf-8")
    (root / "description.md").write_text("# 知识库\n", encoding="utf-8")
    fs._render_context_navigation(root)
    context_levels.write_levels(home, {f"研发/资料{index}.md": "rules" for index in range(count)})
    return root


def _pipeline(home, config):
    return fs.ContextPipelineService(home=home, config=config, input_queue=asyncio.Queue())


@pytest.mark.asyncio
async def test_same_version_conflict_discards_whole_batch_without_overwriting_collection(tmp_path, monkeypatch):
    root = _library(tmp_path, 2)
    async def writer(**kwargs):
        output = json.dumps({"completed": True, "reviewed": ["研发/资料0.md", "研发/资料1.md"], "witnesses": []})
        assert await kwargs["validate_result"](output, kwargs["sandbox_path"]) == []
        (root / "研发/资料0.md").write_text("# 采集新版本\n仅管理员可批量导入。", encoding="utf-8")
        return output
    monkeypatch.setattr(maintenance, "run_personal_context_agent", writer)
    config = _config()
    directory = maintenance.scan(tmp_path, config)[0]
    owner = threading.get_ident()
    loop = asyncio.get_running_loop()
    callback_ran = threading.Event()
    statements = maintenance._statements

    def checked_statements(text):
        assert threading.get_ident() != owner
        # The worker-thread assertion proves offloading. The callback is
        # queued before the worker completion, so no blocking wait is needed.
        loop.call_soon_threadsafe(callback_ran.set)
        return statements(text)

    monkeypatch.setattr(maintenance, "_statements", checked_statements)
    result = await maintenance.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                         directory=directory, documents=directory["documents"], structure=False)
    assert callback_ran.is_set()
    assert result["status"] == "conflict" and not result.get("saved")
    assert context_levels.read_levels(tmp_path)["研发/资料1.md"] == "rules"
    assert (root / "研发/资料0.md").read_text(encoding="utf-8").startswith("# 采集新版本")


@pytest.mark.asyncio
async def test_unfinished_agent_never_counts_review_or_upgrades(tmp_path, monkeypatch):
    _library(tmp_path)
    async def writer(**kwargs):
        errors = await kwargs["validate_result"]('{"completed":false,"reviewed":["研发/资料0.md"]}', kwargs["sandbox_path"])
        assert errors
        raise _agent_error("not finished", repair_exhausted=True, fallback_allowed=False)
    monkeypatch.setattr(maintenance, "run_personal_context_agent", writer)
    config = _config()
    report = await maintenance.run_round(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                        request={"kind": "manual"}, should_stop=lambda: False, report={}, progress=lambda _: None)
    assert report["status"] == "failed"
    assert report["document_count"] == 0 and report["directory_count"] == 0
    assert context_levels.read_levels(tmp_path)["研发/资料0.md"] == "rules"


def test_dependencies_keep_unrelated_changes_but_detect_read_and_membership_changes(tmp_path):
    before, live = tmp_path / "before", tmp_path / "live"
    for root in (before, live):
        (root / "研发").mkdir(parents=True)
        (root / "研发/资料.md").write_text("原版", encoding="utf-8")
        (root / "无关.md").write_text("原版", encoding="utf-8")
    dependencies = maintenance.read_dependencies(before)
    maintenance.observe(dependencies, "read_file", {"file_path": "context/研发/资料.md"})
    (live / "无关.md").write_text("新稿", encoding="utf-8")
    assert not maintenance.conflicts(dependencies, live, set(), set(), {})
    maintenance.observe(dependencies, "list_files", {"path": "context/研发"})
    (live / "研发/新增.md").write_text("新增", encoding="utf-8")
    assert maintenance.conflicts(dependencies, live, set(), set(), {})


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_completed_failed_batches_spend_budget_without_upgrading(tmp_path, monkeypatch, completed):
    _library(tmp_path, 12)
    calls = []
    async def batch(**kwargs):
        docs = [d["path"] for d in kwargs["documents"]]
        calls.append(docs)
        if not completed:
            return {"status": "failed", "reviewed": [], "validation_failed": True}
        return {"status": "failed", "directory": "研发", "reviewed": docs,
                "work_completed": True, "validation_failed": True}
    monkeypatch.setattr(maintenance, "run_batch", batch)
    result = await maintenance.run_round(home=tmp_path, config=_config(), pipeline=None,
        request={"id": "local-round", "kind": "local", "scope": ["研发"]},
        should_stop=lambda: False, report={}, progress=lambda _: None)
    assert [len(c) for c in calls] == [5, 5]
    assert result["status"] == "failed" and result["document_count"] == (10 if completed else 0)
    assert result["directory_count"] == int(completed)
    assert set(context_levels.read_levels(tmp_path).values()) == {"rules"}


def test_failed_maintenance_state_write_rolls_back_content_levels_and_state(tmp_path, monkeypatch):
    from openjiuwen.harness.personal_context._publication import commit_publication
    root = _library(tmp_path)
    page = root / "研发/资料0.md"
    original = page.read_bytes()
    maintenance.update_state(tmp_path, lambda state: state.update(marker="before"))
    original_state = (tmp_path / "state/knowledge_maintenance.json").read_bytes()
    atomic = fs._atomic_write
    failed = False
    def write(path, data):
        nonlocal failed
        if path == tmp_path / "state/knowledge_maintenance.json" and not failed:
            failed = True
            raise OSError("synthetic disk write failure")
        atomic(path, data)
    monkeypatch.setattr(fs, "_atomic_write", write)
    with pytest.raises(OSError):
        commit_publication(tmp_path, changed_paths={"研发/资料0.md"}, levels={"研发/资料0.md": "agent"},
            publish=lambda: atomic(page, b"candidate"), maintenance_state=b'{"version":1}')
    assert page.read_bytes() == original
    assert context_levels.read_levels(tmp_path)["研发/资料0.md"] == "rules"
    assert (tmp_path / "state/knowledge_maintenance.json").read_bytes() == original_state


def test_local_scope_does_not_include_unrelated_ancestor_documents(tmp_path):
    root = _library(tmp_path)
    (root / "无关旧页.md").write_text("# 无关旧页\n另一主题。", encoding="utf-8")
    levels = context_levels.read_levels(tmp_path)
    levels["无关旧页.md"] = "rules"
    context_levels.write_levels(tmp_path, levels)
    source_id = next((tmp_path / "workspace/source-meta").glob("src_*.md")).stem
    scope, blocked = maintenance.local_scope(tmp_path, {"source_ids": [source_id]})
    assert scope == ["研发"] and not blocked
    assert [directory["path"] for directory in maintenance.scan(tmp_path, _config(), scope=scope, local=True)] == ["研发"]

@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["acquire", "validate", "publish"])
async def test_cancellation_waits_for_owned_batch_io_before_releasing_sandbox(tmp_path, monkeypatch, stage):
    root = _library(tmp_path)
    path = "研发/资料0.md"
    config = _config()
    directory = maintenance.scan(tmp_path, config)[0]
    gate, finished = threading.Event(), threading.Event()
    owner = threading.get_ident()
    loop = asyncio.get_running_loop()
    boundary = {"acquire": "create_run_sandbox", "validate": "_validation", "publish": "commit_publication"}[stage]
    original = getattr(maintenance, boundary)
    release = maintenance.release_sandbox
    released = []

    def cancel():
        try:
            task.cancel()
        finally:
            gate.set()

    def block_then_finish(*args, **kwargs):
        assert threading.get_ident() != owner
        loop.call_soon_threadsafe(cancel)
        assert gate.wait(timeout=10), "cancellation handshake not delivered"
        value = original(*args, **kwargs)
        finished.set()
        return value

    def checked_release(lease):
        assert finished.is_set()
        released.append(lease)
        release(lease)

    async def writer(**kwargs):
        output = json.dumps({"completed": True, "reviewed": [path]})
        assert await kwargs["validate_result"](output, kwargs["sandbox_path"]) == []

    monkeypatch.setattr(maintenance, boundary, block_then_finish)
    monkeypatch.setattr(maintenance, "release_sandbox", checked_release)
    monkeypatch.setattr(maintenance, "run_personal_context_agent", writer)
    task = asyncio.create_task(maintenance.run_batch(
        home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config), directory=directory,
        documents=directory["documents"], structure=False, round_id="cancelled-round"))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(released) == 1
    assert not list((tmp_path / "workspace/sandboxes/knowledge-maintenance").glob("*"))
    assert "仅管理员可批量导入。" in (root / path).read_text(encoding="utf-8")
    receipt = maintenance.read_state(tmp_path).get("last_committed_result")
    if stage == "publish":
        assert receipt["round_id"] == "cancelled-round" and receipt["saved"]
        assert context_levels.read_levels(tmp_path)[path] == "agent"
    else:
        assert receipt is None and context_levels.read_levels(tmp_path)[path] == "rules"


@pytest.mark.asyncio
async def test_repair_reviews_current_candidate_and_rejects_stale_evidence(tmp_path, monkeypatch):
    root = _library(tmp_path)
    path = "研发/资料0.md"
    config = _config()
    directory = maintenance.scan(tmp_path, config)[0]
    original = (root / path).read_text(encoding="utf-8")
    fact = "仅管理员可批量导入。"
    first, second = "批量导入只对管理员开放。", "批量导入的权限仅授予管理员。"
    checks, diff_scopes = [], []
    baseline_scans = []
    index = fs._managed_pages_by_source
    build_diff = maintenance.context_diff

    def checked_diff(before, after, *, changed_paths):
        diff_scopes.append(set(changed_paths))
        return build_diff(before, after, changed_paths=changed_paths)

    monkeypatch.setattr(maintenance, "context_diff", checked_diff)

    def count_baseline(tree, *args, **kwargs):
        if tree.name == "context" and tree.parent.name == "baseline":
            baseline_scans.append(tree)
        return index(tree, *args, **kwargs)

    monkeypatch.setattr(fs, "_managed_pages_by_source", count_baseline)

    @asynccontextmanager
    async def reviewer(**_):
        async def check(query):
            idx = len(checks)
            checks.append(idx)
            group, = json.loads(query.rsplit("\n", 1)[1])["concerns"]
            assert fact in group["original_markdown"]
            assert (first if idx == 0 else second) in group["final_markdown"][path]
            return json.dumps({"checks": [{"id": group["id"], "passed": idx > 0, "score": 8,
                                          "reason": "condition checked", "path": path,
                                          "quote": first if idx < 2 else second,
                                          "facts_preserved": True, "conditions_preserved": idx > 0,
                                          "sources_preserved": True, "no_new_contradictions": True}]})
        yield check

    async def writer(**kwargs):
        sandbox = kwargs["sandbox_path"]
        page = fs._extended_path(sandbox / "context" / path)
        response = {"completed": True, "reviewed": [path]}

        async def validate():
            return await kwargs["validate_result"](json.dumps(response), sandbox)

        page.write_text(original.replace(fact, first), encoding="utf-8")
        assert "Independent semantic review" in (await validate())[0]
        page.write_text(original.replace(fact, second), encoding="utf-8")
        assert "not visible in this original" in (await validate())[0]
        assert await validate() == []

    monkeypatch.setattr(maintenance, "readonly_knowledge_review", reviewer)
    monkeypatch.setattr(maintenance, "run_personal_context_agent", writer)
    result = await maintenance.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
                                         directory=directory, documents=directory["documents"], structure=False)
    assert checks == [0, 1, 2] and len(baseline_scans) == 1
    # Navigation is regenerated when the ordinary page changes.
    assert len(diff_scopes) == 3
    assert all(path in scope and scope <= {path, "description.md", "研发/description.md"} for scope in diff_scopes)
    assert result["status"] == "completed" and result["saved"]
    assert second in (root / path).read_text(encoding="utf-8")

@pytest.mark.asyncio
async def test_semantic_writer_receives_only_selected_processing_levels(tmp_path, monkeypatch):
    _library(tmp_path, 2)
    config = _config()
    directory = maintenance.scan(tmp_path, config)[0]
    document = directory["documents"][0]
    selected = document["path"]

    async def writer(**kwargs):
        prompt, raw_records = kwargs["messages"][-1].content.rsplit("\n", 1)
        records = json.loads(raw_records)
        assert records["original_levels"] == {selected: "rules"}
        assert records["selected_read_paths"] == [f"context/{selected}"]
        assert set(records["selected_source_paths"]) == {selected}
        sources = records["selected_source_paths"][selected]
        assert len(sources) == 1 and sources[0].startswith("materialized-source/")
        assert fs._extended_path(kwargs["sandbox_path"] / sources[0]).is_file()
        assert "Do not list or grep the whole library" in prompt
        assert "For each long document split by meaning" not in prompt
        assert kwargs["recluster_plan"] is None and kwargs["recluster_apply"] is None
        output = json.dumps({"completed": True, "reviewed": [selected]})
        assert await kwargs["validate_result"](output, kwargs["sandbox_path"]) == []
        return output

    monkeypatch.setattr(maintenance, "run_personal_context_agent", writer)
    result = await maintenance.run_batch(home=tmp_path, config=config, pipeline=_pipeline(tmp_path, config),
        directory=directory, documents=[document], structure=False)
    assert result["saved"] and result["reviewed"] == [selected]
    levels = context_levels.read_levels(tmp_path)
    assert levels[selected] == "agent" and list(levels.values()).count("rules") == 1
