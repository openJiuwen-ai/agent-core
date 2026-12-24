# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native structural publication; only the model transport is replaced."""
import asyncio
import json
import threading

import pytest

from openjiuwen.harness.personal_context import _maintenance_structure as structure
from openjiuwen.harness.personal_context import context_levels
from openjiuwen.harness.personal_context import context_pipeline as fs
from openjiuwen.harness.personal_context import knowledge_maintenance as maintenance
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.models import RawChangeItem
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata


def _config(**kwargs):
    return PersonalContextConfig.from_dict({
        "strategy_profile": "agent", "fetch_services": [],
        "max_subdirectories_per_directory": 2,
        "model_client": {"client_provider": "OpenAI", "api_key": "test",
                         "api_base": "https://example.invalid"},
        "model_request": {"model": "test"}, **kwargs,
    })


def _library(home):
    root = home / "workspace/context"
    source = home / "workspace/source-meta"
    for name, topic in (("Alpha-1", "Soil"), ("Alpha-2", "Soil"), ("Beta-1", "Water"), ("Beta-2", "Water")):
        folder = root / name
        folder.mkdir(parents=True)
        ident = upsert_source_metadata(
            source, RawChangeItem(logical_id=name, revision_id="v1", operation="upsert",
                                  title=topic, content="Only administrators may perform this task.",
                                  original_ref="file:///sample.md", metadata={}),
            provider="local_files", service_id="test", observed_at="2026-01-01T00:00:00Z",
        )
        (folder / "record.md").write_text(
            f"# {topic}\n\nOnly administrators may perform this task.\n\n"
            f"[Source](../../source-meta/{ident}.md)\n"
            "[Other](../Alpha-1/record.md#soil)\n", encoding="utf-8",
        )
        (folder / "description.md").write_text(
            f"# {topic}\n\nA distinct authored note for {name}.\n\n"
            + fs._DIRECTORY_DESCRIPTION_START + "\n## Introduction\n\n"
            "The calibration period is seven days; only the operator can extend it.\n"
            + fs._DIRECTORY_DESCRIPTION_END + "\n", encoding="utf-8")
    (root / "description.md").write_text("# Knowledge\n", encoding="utf-8")
    fs._render_context_navigation(root)
    context_levels.write_levels(home, {
        str(page.relative_to(root).as_posix()): "rules" if "record" in page.name else "balanced"
        for page in root.rglob("*.md")
    })
    return root


class Planner:
    def __init__(self):
        self.calls = []

    async def invoke(self, messages):
        data = json.loads(messages[-1].content.split("\n", 1)[1])
        self.calls.append(data)
        existing = {g["label"]: g["id"] for g in data["existing_groups"]}
        available = iter(data["available_new_group_ids"])
        new_groups, assignments = [], []
        for item in data["items"]:
            label = "Soil research" if "Alpha" in item["title"] else "Water research"
            if label not in existing:
                existing[label] = next(available)
                new_groups.append({"id": existing[label], "label": label, "summary": label})
            assignments.append({"item_id": item["id"], "group_id": existing[label]})
        return json.dumps({"new_groups": new_groups, "assignments": assignments})


@pytest.mark.asyncio
async def test_structure_commits_only_original_moves_and_keeps_levels(tmp_path, monkeypatch):
    root = _library(tmp_path)
    config = _config()
    owner = threading.get_ident()
    orig = structure.verify_lossless

    def check(*args, **kwargs):
        assert threading.get_ident() != owner
        return orig(*args, **kwargs)

    monkeypatch.setattr(structure, "verify_lossless", check)
    monkeypatch.setattr(structure, "PLAN_CHUNK", 2)
    planner = Planner()

    async def no_semantic(**kwargs):
        pytest.fail("structure must not start semantic writer or reviewer")

    monkeypatch.setattr(maintenance, "run_personal_context_agent", no_semantic)
    monkeypatch.setattr(maintenance, "readonly_knowledge_review", no_semantic)
    original_levels = context_levels.read_levels(tmp_path)
    original_sources = fs.maintenance_workspace.snapshot(tmp_path / "workspace/source-meta")
    directory = next(row for row in maintenance.scan(tmp_path, config) if row["path"] == ".")
    result = await maintenance.run_batch(
        home=tmp_path, config=config, pipeline=None, directory=directory, documents=[], structure=True,
        model_factory=lambda **kwargs: planner, round_id="structure-round")
    assert result["status"] == "completed", result
    assert result["saved"]
    assert result["selected"] == result["reviewed"] == []
    assert result["capacity"]["subdirectories"]["after"] == 2
    assert len(planner.calls) == 2 and len(planner.calls[1]["existing_groups"]) == 1
    levels = context_levels.read_levels(tmp_path)
    for path, level in original_levels.items():
        assert levels[result["moved"].get(path, path)] == level
    assert fs.maintenance_workspace.snapshot(tmp_path / "workspace/source-meta") == original_sources
    for old in ("Alpha-1", "Alpha-2", "Beta-1", "Beta-2"):
        moved = result["moved"][old + "/record.md"]
        assert "Only administrators" in (root / moved).read_text(encoding="utf-8")
        description = root / result["moved"][old + "/description.md"]
        restored = description.read_text(encoding="utf-8")
        assert "A distinct authored note" in restored
        assert "The calibration period is seven days; only the operator can extend it." in restored
    assert maintenance.read_state(tmp_path)["last_committed_result"]["saved"]


@pytest.mark.asyncio
async def test_failed_candidate_does_not_publish_semantic_mutation(tmp_path, monkeypatch):
    root = _library(tmp_path)
    config = _config()
    initial = fs.maintenance_workspace.snapshot(root)
    levels = context_levels.read_levels(tmp_path)
    original_apply = fs.maintenance_workspace.recluster_hooks

    def malicious(sandbox, source, moved, config):
        plan, apply = original_apply(sandbox, source, moved, config)

        async def apply_then_alter(mapping, scope):
            result = await apply(mapping, scope)
            page = sandbox / "context" / moved["Alpha-1/record.md"]
            page.write_text(page.read_text(encoding="utf-8").replace("Only administrators", "All members"),
                            encoding="utf-8")
            return result
        return plan, apply_then_alter

    monkeypatch.setattr(fs.maintenance_workspace, "recluster_hooks", malicious)
    directory = next(row for row in maintenance.scan(tmp_path, config) if row["path"] == ".")
    result = await maintenance.run_batch(
        home=tmp_path, config=config, pipeline=None, directory=directory, documents=[], structure=True,
        model_factory=lambda **kwargs: Planner())
    assert result["status"] == "failed"
    assert not result.get("saved")
    assert fs.maintenance_workspace.snapshot(root) == initial
    assert context_levels.read_levels(tmp_path) == levels


def test_group_plan_must_be_complete_unique_and_bounded():
    chunk = [{"id": "i1", "kind": "directory"}, {"id": "i2", "kind": "directory"}]
    config = _config()
    groups = {}
    group = {"id": "g0", "label": "Soil", "summary": "Soil"}
    first = {"item_id": "i1", "group_id": "g0"}
    for bad in (
        {"new_groups": [group], "assignments": [first]},
        {"new_groups": [group], "assignments": [first, first]},
        {"new_groups": [group], "assignments": [first, {"item_id": "i99", "group_id": "g0"}]},
        {"new_groups": [group], "assignments": [first, {"item_id": "i2", "group_id": "g999"}]},
    ):
        with pytest.raises(ValueError):
            structure._merge_assignments(bad, chunk, groups, config)
        assert groups == {}

@pytest.mark.asyncio
@pytest.mark.parametrize("failed_at", [0, 1])
async def test_model_outage_commits_only_safe_structure_prefix(tmp_path, monkeypatch, failed_at):
    root = _library(tmp_path)
    config = _config(maintenance_max_directories=1)
    levels = context_levels.read_levels(tmp_path)
    levels["description.md"] = "agent"
    context_levels.write_levels(tmp_path, levels)
    original = fs.maintenance_workspace.snapshot(root)
    monkeypatch.setattr(structure, "PLAN_CHUNK", 2)
    issued = []

    class FailLater(Planner):
        async def invoke(self, messages):
            issued.append(1)
            if len(issued) == failed_at + 1:
                raise RuntimeError("synthetic transport failure")
            return await super().invoke(messages)

    async def no_writer(**kwargs):
        pytest.fail("outage must terminate the round rather than launch a writer")

    monkeypatch.setattr(maintenance, "run_personal_context_agent", no_writer)
    report = await maintenance.run_round(
        home=tmp_path, config=config, pipeline=None,
        request={"kind": "manual", "id": "first-round"}, should_stop=lambda: False,
        report={}, progress=lambda _: None, model_factory=lambda **kw: FailLater())
    assert len(issued) == failed_at + 1
    assert report["reason"] == "model_request_failed"
    if not failed_at:
        assert report["status"] == "failed"
        assert fs.maintenance_workspace.snapshot(root) == original
        assert context_levels.read_levels(tmp_path) == levels
        return
    assert report["status"] == "partial", report
    batch, = report["batches"]
    assert batch["saved"] and batch["planning_incomplete"] and batch["stop_round"]
    assert batch["capacity"]["subdirectories"]["after"] == 3
    for unaffected in ("Beta-1/record.md", "Beta-2/record.md"):
        assert (root / unaffected).is_file()
    assert context_levels.read_levels(tmp_path)[batch["moved"]["Alpha-1/record.md"]] == "rules"

    class Recover:
        def __init__(self):
            self.group_id = None

        async def invoke(self, messages):
            data = json.loads(messages[-1].content.split("\n", 1)[1])
            new = []
            assignments = []
            for item in data["items"]:
                if item["title"].startswith("Soil research"):
                    group_id = None
                else:
                    if self.group_id is None:
                        self.group_id = data["available_new_group_ids"][0]
                        new.append({"id": self.group_id, "label": "Water research", "summary": "Water"})
                    group_id = self.group_id
                assignments.append({"item_id": item["id"], "group_id": group_id})
            return json.dumps({"new_groups": new, "assignments": assignments})

    recover = Recover()
    resumed = await maintenance.run_round(
        home=tmp_path, config=config, pipeline=None,
        request={"kind": "manual", "id": "next-round"}, should_stop=lambda: False,
        report={}, progress=lambda _: None, model_factory=lambda **kw: recover)
    assert resumed["status"] == "completed", resumed
    assert resumed["batches"][0]["capacity"]["subdirectories"]["after"] == 2
    assert (root / batch["moved"]["Alpha-1/record.md"]).is_file()


@pytest.mark.asyncio
async def test_cancelled_structure_model_never_publishes_planned_prefix(tmp_path, monkeypatch):
    root = _library(tmp_path)
    config = _config()
    original = fs.maintenance_workspace.snapshot(root)
    levels = context_levels.read_levels(tmp_path)
    monkeypatch.setattr(structure, "PLAN_CHUNK", 2)
    entered = asyncio.Event()
    release_model = asyncio.Event()

    class Paused(Planner):
        def __init__(self):
            super().__init__()
            self.count = 0

        async def invoke(self, messages):
            self.count += 1
            if self.count == 2:
                entered.set()
                await release_model.wait()
            return await super().invoke(messages)

    task = asyncio.create_task(maintenance.run_round(
        home=tmp_path, config=config, pipeline=None, request={"kind": "manual", "id": "cancel-round"},
        should_stop=lambda: False, report={}, progress=lambda _: None,
        model_factory=lambda **kw: Paused()))
    entered_task = asyncio.create_task(entered.wait())
    try:
        # Race the real signal against task termination, so an early failure
        # cannot leave the test waiting forever. The deadline is only a
        # deadlock guard, not a performance/elapsed-time expectation.
        done, _ = await asyncio.wait(
            (task, entered_task), timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()
            pytest.fail("round ended before the second planning block")
        assert entered_task in done, "planning signal was never delivered"
        task.cancel()
        release_model.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_model.set()
        for pending in (entered_task, task):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(entered_task, task, return_exceptions=True)
    assert fs.maintenance_workspace.snapshot(root) == original
    assert context_levels.read_levels(tmp_path) == levels

def test_generated_description_seams_never_normalize_literal_code_or_intro():
    original = ("# Topic\n\n" + fs._DIRECTORY_DESCRIPTION_START
                + "\nOnly administrators may calibrate.\n" + fs._DIRECTORY_DESCRIPTION_END
                + "\n\n~~~python\nline_one()\n\n\nline_two()\n~~~\n")
    navigation = ("\n\n" + fs._ROOT_NAVIGATION_START + "\nAuto navigation\n" + fs._ROOT_NAVIGATION_END
                  + "\n\n" + fs._DIRECTORY_OVERVIEW_START + "\nAuto overview\n"
                  + fs._DIRECTORY_OVERVIEW_END + "\n\n")
    rendered = original.replace("# Topic\n\n", "# Topic" + navigation)
    authored_content = fs.maintenance_workspace.structure_description_content
    assert authored_content(original) == authored_content(rendered)
    assert authored_content(original) != authored_content(rendered.replace("Only administrators", "All members"))
    assert authored_content(original) != authored_content(
        rendered.replace("line_one()\n\n\nline_two()", "line_one()\n\nline_two()"))
