"""Deterministic coverage of collection's optional local governance."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context.context_pipeline import ContextPipelineService
from tests.unit_tests.harness.personal_context.test_context_pipeline_profiles import (
    _batch,
    _config,
    _source_link,
    _write_atomic_source,
    _write_context_pages,
)


def _new_text(locator: str) -> str:
    return f"{locator} 采集成果。[[ref:0]]\n"


@pytest.mark.asyncio
async def test_collection_limits_local_regroup_and_commits_only_current_history_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context import context_levels, file_tools
    from openjiuwen.harness.personal_context.collection_governance import first_subdirectory_overflow_limit

    assert [first_subdirectory_overflow_limit(size) for size in (3, 6, 12, 18, 20, 50)] == [4, 8, 15, 22, 24, 60]
    live = tmp_path / "workspace" / "context"
    baseline = tmp_path / "initial_context"

    def context(home: Path) -> None:
        # Synthetic old pages all reach atomic sources; no remote fixture.
        source = home / "workspace" / "source-meta"
        source.mkdir(parents=True, exist_ok=True)
        sid = _write_atomic_source(source, locator="notes/history", title="History")
        paths = ["甲/旧页%d.md" % num for num in range(12)] + [
            "甲/子一/条目.md", "甲/子二/条目.md", "甲/子三/条目.md", "外部/原页.md",
            "乙/旧笔记.md", "丙/旧文档.md",
        ]
        _write_context_pages(live, {
            path: f"# {PurePosixPath(path).stem}\n\n原有说明与例子。\n\n"
            + _source_link(
                page_relative=path, final_context_root=live, source_root=source, source_id=sid, label="来源",
            )
            + "\n" for path in paths
        })
        context_pipeline._render_context_navigation(
            live, affected_directories={live}, rebuild_roots=[live], prune_empty=False,
        )
        context_levels.write_levels(home, {
            path: "rules" for path in paths if path.startswith("甲/旧")
        } | {"外部/原页.md": "balanced", "乙/旧笔记.md": "rules", "丙/旧文档.md": "rules"})
        context_pipeline._copy_tree(live, baseline)

    async def empty_group_plan(*_args: Any, **_kw: Any) -> Mapping[str, object]:
        return {"mapping": {}, "unassigned": [], "over_capacity": []}

    monkeypatch.setattr(context_pipeline, "_agent_recluster_plan", empty_group_plan)

    async def agent(**kw: Any) -> str:
        root = kw["sandbox_path"] / "context"
        (root / "甲" / "新页.md").write_text(
            "# 新页\n\n" + _new_text("notes/kept"), encoding="utf-8",
        )
        for parent in ("乙", "丙"):
            (root / parent / "新内容.md").write_text(
                "# 新内容\n\n" + _new_text("notes/kept"), encoding="utf-8",
            )
        (root / "甲" / "新子").mkdir()
        (root / "甲" / "新子" / "另页.md").write_text(
            "# 另页\n\n" + _new_text("notes/kept"), encoding="utf-8",
        )
        context_pipeline._render_context_navigation(
            root, affected_directories={root}, rebuild_roots=[root], prune_empty=False,
        )
        # A false no-room claim or a plan for a different scope buys nothing.
        errors = kw["validate_result"]("done", kw["sandbox_path"])
        assert errors and "capacity" in str(errors)
        with pytest.raises(ValueError, match="actual topic paths"):
            await kw["recluster_plan"](["外部"])
        with pytest.raises(ValueError, match="same directory"):
            await kw["recluster_apply"]({"甲/旧页0.md": "外部/错位.md"}, ["甲"])
        with pytest.raises(ValueError, match="within|descendant"):
            await kw["recluster_apply"]({"甲/子一/条目.md": "甲/子一/更名.md"}, ["甲"])
        await kw["recluster_plan"](["甲"])
        assert kw["validate_result"]("done", kw["sandbox_path"]) == []
        await kw["recluster_apply"]({"乙/旧笔记.md": "乙/归组/旧笔记.md"}, ["乙"])

        tool = file_tools._make_review_context_tool(kw["review_context"])
        assert not (await tool.invoke({"action": "approve", "path": "甲/旧页0.md"})).success
        assert not (await tool.invoke({"action": "read", "path": "外部/原页.md"})).success
        assert (await tool.invoke({"action": "read", "path": "甲/旧页0.md"})).success
        outside_budget = await tool.invoke({"action": "read", "path": "丙/旧文档.md"})
        assert not outside_budget.success and "directory budget" in str(outside_budget.error)
        for number in range(1, 10):
            assert (await tool.invoke({"action": "read", "path": f"甲/旧页{number}.md"})).success
        assert not (await tool.invoke({"action": "read", "path": "甲/旧页10.md"})).success
        assert (await tool.invoke({"action": "approve", "path": "甲/旧页0.md"})).success
        assert (await tool.invoke({
            "action": "revise", "path": "甲/旧页1.md",
            # A bad optional proposal must not lose an old source or stall new pages.
            "replacement": "# 旧页1\n\n删除了来源。",
        })).success
        assert (await tool.invoke({"action": "approve", "path": "甲/旧页2.md"})).success
        return "done"

    context(tmp_path)
    source_root = tmp_path / "workspace" / "source-meta"
    locator = "notes/kept"
    ids = {locator: _write_atomic_source(source_root, locator=locator, title=locator)}
    sandbox = tmp_path / "workspace" / "sandboxes" / "local" / "run-move-group"
    sandbox.mkdir(parents=True)
    processed: dict[str, object] = {
        "documents": [{
            "logical_id": locator,
            "revision_id": "rev-1",
            "title": locator,
            "markdown": _new_text(locator),
            "original_ref": f"file:///{locator}",
            "metadata": {},
            "raw_snapshot": None,
            "actual_profile": "agent",
        }],
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "agent",
    }
    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent)
    service = ContextPipelineService(
        home=tmp_path, config=_config("agent", max_subdirectories_per_directory=3),
        input_queue=asyncio.Queue(),
    )
    await service._filesystem_with_fallback(
        run_id="run-move-group", processed=processed, sandbox=sandbox, batch=_batch(),
        source_ids_by_logical_id=ids, alias_targets={"[[ref:0]]": ids[locator]},
    )
    existing = live / "甲" / "旧页2.md"
    existing.write_text(
        existing.read_text(encoding="utf-8").replace("原有说明", "并发版本"), encoding="utf-8",
    )
    await service._publish_processed(
        service_id="local", run_id="run-move-group", batch=_batch(), processed=processed,
        sandbox=sandbox, alias_targets={"[[ref:0]]": ids["notes/kept"]}, source_ids_by_logical_id=ids,
        baseline_root=baseline,
    )
    published_levels = context_levels.read_levels(tmp_path)
    assert (live / "甲/新子/另页.md").is_file()
    assert "原有说明" in (live / "甲/旧页1.md").read_text(encoding="utf-8")
    assert published_levels["甲/旧页0.md"] == "agent"  # explicit review without changes
    assert published_levels["甲/旧页1.md"] == published_levels["甲/旧页2.md"] == "rules"
    assert published_levels["甲/旧页3.md"] == "rules"  # merely read
    assert "并发版本" in existing.read_text(encoding="utf-8")
    assert published_levels["乙/归组/旧笔记.md"] == "rules"  # a move is not a review
    assert (live / "乙/新内容.md").is_file()
    assert published_levels["外部/原页.md"] == "balanced"
    assert published_levels["甲/子一/条目.md"] == "agent"  # one-time legacy compatibility
    # The same approval and local evidence cannot authorize repeated growth.
    next_candidate = tmp_path / "next_context"
    context_pipeline._copy_tree(live, next_candidate)
    _write_context_pages(next_candidate, {"甲/又一子/新页.md": "# 新页\n\n后续轮次。\n"})
    with pytest.raises(BaseError, match="subdirectory capacity"):
        context_pipeline._validate_context_capacities(
            next_candidate, baseline_root=live, max_subdirectories_per_directory=3,
            organization=processed["_collection_organization"],
        )
