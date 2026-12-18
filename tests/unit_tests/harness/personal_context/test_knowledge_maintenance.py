"""Independent PCS maintenance protects source data and uses the existing queue."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.harness.personal_context import (
    PersonalContext, context_levels, context_pipeline, knowledge_maintenance,
)
from openjiuwen.harness.personal_context.context_guidance import PAGE_CHARS
from openjiuwen.harness.personal_context.maintenance_edits import is_long
from tests.unit_tests.harness.personal_context.test_context_pipeline_profiles import (
    _config,
    _source_link,
    _write_atomic_source,
    _write_context_pages,
)


def _library(home: Path, bodies: dict[str, str]) -> Path:
    live = home / "workspace" / "context"
    source_root = home / "workspace" / "source-meta"
    source = _write_atomic_source(source_root)
    pages = {}
    for relative, text in bodies.items():
        link = _source_link(
            page_relative=relative, final_context_root=live, source_root=source_root, source_id=source,
        )
        pages[relative] = f"# 资料\n\n{text}\n\n{link}\n"
    _write_context_pages(live, pages)
    context_pipeline._render_context_navigation(live, affected_directories={live}, rebuild_roots=[live])
    return live


async def _runtime(tmp_path: Path, invoke):
    owner = PersonalContext(home=tmp_path, model_factory=lambda **_options: SimpleNamespace(invoke=invoke))
    config = _config("agent").model_copy(update={"collection_enabled": False})
    await owner.set_configuration(config)
    marker = tmp_path / context_levels.LEGACY_LEVELS_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"1\n")
    owner._set_knowledge_maintenance_access(True)
    return owner


async def _finish(owner: PersonalContext, *, auto: bool = False, directories: int = 5, documents: int = 50):
    await owner._start_knowledge_maintenance(
        automatic=auto, max_directories=directories, max_documents=documents,
    )
    await owner._knowledge_maintenance_task
    return await owner._knowledge_maintenance_status()


@pytest.mark.asyncio
async def test_maintenance_with_collection_off_preserves_text_sources_and_cursors(tmp_path) -> None:
    paragraphs = ["## 标题\n\n" + ("独有事实 " + str(i) + "。") * 160 for i in range(18)]
    regular = "普通正文与独有事实。"
    live = _library(tmp_path, {"主题/长文.md": "\n\n".join(paragraphs), "主题/少.md": regular})
    context_levels.write_levels(tmp_path, {"主题/少.md": "rules"})
    cursor = tmp_path / "state/cursors/local.json"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_bytes(b"leave source cursor unchanged")
    calls = []

    async def invoke(messages):
        calls.append(messages[-1].content)
        if calls[-1] == "Reply READY.":
            return "READY"
        plan = json.loads(calls[-1])
        assert set(plan["documents"]) == {"主题/长文.md", "主题/少.md"}
        return json.dumps({"documents": {
            "主题/长文.md": {"action": "split"}, "主题/少.md": {"action": "approve"},
        }})

    owner = await _runtime(tmp_path, invoke)
    try:
        summary = await _finish(owner)
        assert summary["status"] == "completed", summary
        assert summary["directories"] == 1 and summary["documents"] == 2
        status = await owner.snapshot()
        assert status.pipeline_running and not status.collection_enabled
        assert cursor.read_bytes() == b"leave source cursor unchanged"
        assert len(calls) == 2 and context_levels.read_levels(tmp_path)["主题/少.md"] == "agent"
        assert len((live / "主题/长文.md").read_text(encoding="utf-8")) < PAGE_CHARS
        parts = "\n".join(
            path.read_text(encoding="utf-8") for path in (live / "主题/长文-资料").glob("part-*.md")
        )
        assert all(paragraph in parts for paragraph in paragraphs)
        assert "少.md" in (live / "主题/description.md").read_text(encoding="utf-8")
        assert (await _finish(owner))["status"] == "no_work"
        assert len(calls) == 2  # Empty backlog must not call even the lightweight preflight.
        assert not is_long("edge.md", "字" * PAGE_CHARS)
        assert is_long("edge.md", "字" * (PAGE_CHARS + 1))
    finally:
        await owner.deactivate_runtime()


@pytest.mark.asyncio
async def test_bad_batch_gets_one_repair_and_does_not_block_the_other_folder(tmp_path) -> None:
    paths = {"A/旧.md": "不可丢失的原文 A。", "B/旧.md": "不可丢失的原文 B。"}
    live = _library(tmp_path, paths)
    context_levels.write_levels(tmp_path, {path: "rules" for path in paths})
    original = (live / "A/旧.md").read_bytes()
    calls = []

    async def invoke(messages):
        if messages[-1].content == "Reply READY.":
            return "READY"
        plan = json.loads(messages[-1].content)
        calls.append(plan["folder"])
        if plan["folder"] == "A":
            assert ("validation_error" in plan) is (calls.count("A") >= 2)
            return json.dumps({"documents": {"A/旧.md": {"action": "revise", "revision": "# 丢失原文"}}})
        return json.dumps({"documents": {"B/旧.md": {"action": "approve"}}})

    owner = await _runtime(tmp_path, invoke)
    try:
        result = await _finish(owner)
        assert result["status"] == "partial", result
        assert calls == ["A", "A", "B"]
        assert result["documents"] == 2 and result["directories"] == 2
        assert (live / "A/旧.md").read_bytes() == original
        levels = context_levels.read_levels(tmp_path)
        assert [levels[p] for p in paths] == ["rules", "agent"]
        assert levels["description.md"] == "unknown"  # Automatic navigation is not a review.
    finally:
        await owner.deactivate_runtime()


@pytest.mark.asyncio
async def test_stop_preserves_started_batch_without_submitting_another(tmp_path) -> None:
    paths = {"A/旧.md": "A的材料。", "B/旧.md": "B的材料。"}
    _library(tmp_path, paths)
    context_levels.write_levels(tmp_path, {path: "balanced" for path in paths})
    calls = []

    async def invoke(messages):
        if messages[-1].content == "Reply READY.":
            return "READY"
        path = next(iter(json.loads(messages[-1].content)["documents"]))
        calls.append(path)
        assert (await owner._stop_knowledge_maintenance())["status"] == "stopping"
        return json.dumps({"documents": {path: {"action": "approve"}}})

    owner = await _runtime(tmp_path, invoke)
    try:
        result = await _finish(owner)
        assert result["status"] == "stopped" and result["documents"] == 1, result
        assert calls == ["A/旧.md"]
        levels = context_levels.read_levels(tmp_path)
        assert [levels[p] for p in paths] == ["agent", "balanced"]
        assert levels["description.md"] == "unknown"  # Automatic navigation is not a review.
    finally:
        await owner.deactivate_runtime()


@pytest.mark.asyncio
async def test_maintenance_regroup_defers_a_stale_candidate_then_keeps_origins(tmp_path, monkeypatch) -> None:
    paths = {"主题/A.md": "有关 A 的知识。", "主题/B.md": "有关 B 的知识。", "主题/C.md": "独立的 C。"}
    live = _library(tmp_path, paths)
    context_levels.write_levels(tmp_path, dict.fromkeys(paths, "agent"))

    async def clusters(*_args, **_kwargs):
        return {"mapping": {"主题/A.md": "主题/相关/A.md", "主题/B.md": "主题/相关/B.md"}}

    monkeypatch.setattr(context_pipeline, "_agent_recluster_plan", clusters)
    calls = 0
    original = (live / "主题/A.md").read_text(encoding="utf-8")

    async def invoke(messages):
        nonlocal calls
        if messages[-1].content == "Reply READY.":
            return "READY"
        calls += 1
        if calls == 1:
            (live / "主题/A.md").write_text(original + "\n新版本\n", encoding="utf-8")
        return '{"use_groups":true}'

    owner = await _runtime(tmp_path, invoke)
    await owner.set_configuration(_config("agent", max_pages_per_directory=2).model_copy(
        update={"collection_enabled": False},
    ))
    try:
        first = await _finish(owner)
        assert first["status"] == "deferred" and (live / "主题/A.md").is_file(), first
        assert "新版本" in (live / "主题/A.md").read_text(encoding="utf-8")
        second = await _finish(owner, directories=1, documents=1)
        assert second["status"] == "completed" and second["directories"] == 1, second
        assert second["documents"] == 0  # Whole-page relocations are not document reviews.
        assert second["details"][0]["capacity"]["pages"] == {"before": 3, "after": 1, "limit": 2}
        assert not (live / "主题/A.md").exists()
        moved = (live / "主题/相关/A.md").read_text(encoding="utf-8")
        assert "新版本" in moved and "source-meta/" in moved
        assert context_levels.read_levels(tmp_path)["主题/相关/A.md"] == "agent"
    finally:
        await owner.deactivate_runtime()


@pytest.mark.asyncio
async def test_automatic_stop_persists_across_startup_and_worker_boundaries(tmp_path, monkeypatch) -> None:
    for scenario in ("queued", "startup_stop", "startup_cancel", "preflight_cancel", "busy"):
        home = tmp_path / scenario
        _library(home, {"Topic/page.md": "Retain this source."})
        context_levels.write_levels(home, {"Topic/page.md": "rules"})

        async def invoke(messages):
            assert scenario == "preflight_cancel" and messages[-1].content == "Reply READY."
            raise asyncio.CancelledError()

        owner = await _runtime(home, invoke)

        async def activate(**_kwargs):
            if scenario == "startup_cancel":
                raise asyncio.CancelledError()
            await owner._stop_knowledge_maintenance()

        try:
            with monkeypatch.context() as patch:
                if scenario in {"startup_stop", "startup_cancel"}:
                    patch.setattr(owner, "_activate_runtime", activate)
                await owner._start_knowledge_maintenance(
                    automatic=True, max_directories=1, max_documents=1,
                    foreground_busy=lambda: scenario == "busy",
                )
                if scenario == "queued":
                    await owner.deactivate_runtime()
                task = owner._knowledge_maintenance_task
                if scenario in {"startup_cancel", "preflight_cancel"}:
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    await task
            saved = knowledge_maintenance.read_state(home)
            report = await owner._knowledge_maintenance_status()
            if scenario == "busy":
                assert report["status"] == "waiting" and saved["result"] == {}
                assert "last_auto_stop_day" not in saved
            else:
                assert report["status"] == saved["result"]["status"] == "stopped"
                assert "last_auto_stop_day" in saved
                assert context_levels.read_levels(home)["Topic/page.md"] == "rules"
        finally:
            await owner.deactivate_runtime()


@pytest.mark.asyncio
async def test_maintenance_state_failure_controls_admission_and_reports_partial_publish(tmp_path, monkeypatch) -> None:
    for failure in ("read", "preflight", "reserve", "final"):
        home = tmp_path / failure
        target = "Topic/page.md"
        _library(home, {target: "Retain this source."})
        context_levels.write_levels(home, {target: "rules"})
        calls = []
        real_write = knowledge_maintenance.atomic_write

        def write(path, data):
            value = json.loads(data)
            rejected = {
                "read": True,
                "preflight": True,
                "reserve": "last_auto_day" in value,
                "final": value["result"].get("status") == "completed",
            }
            if rejected[failure]:
                raise PermissionError("test state destination is unavailable")
            real_write(path, data)

        async def invoke(messages):
            payload = messages[-1].content
            calls.append("ready" if payload == "Reply READY." else "review")
            if payload == "Reply READY.":
                return "READY"
            return json.dumps({"documents": {target: {"action": "approve"}}})

        owner = await _runtime(home, invoke)
        cursor = home / "state/cursors/local.json"
        cursor.parent.mkdir(parents=True, exist_ok=True)
        cursor.write_bytes(b"source cursor remains unchanged")
        state_path = home / "state/knowledge_maintenance.json"
        if failure == "read":
            state_path.write_bytes(b"unreadable state must not be overwritten")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(knowledge_maintenance, "atomic_write", write)
                report = await _finish(owner, auto=True)
            levels = context_levels.read_levels(home)
            stored = knowledge_maintenance.read_state(home)
            if failure == "read":
                assert report["reason"] == "maintenance_state_read_failed"
                assert report["status"] == "failed" and not calls
                assert state_path.read_bytes() == b"unreadable state must not be overwritten"
            elif failure == "final":
                assert report["reason"] == "maintenance_state_save_failed"
                assert report["status"] == "partial" and levels[target] == "agent"
                assert calls == ["ready", "review"] and "last_auto_day" in stored
            else:
                assert report["reason"] == "maintenance_state_save_failed"
                assert report["status"] == "failed" and levels[target] == "rules"
                assert calls == ([] if failure == "preflight" else ["ready"])
                assert "last_auto_day" not in stored
            assert cursor.read_bytes() == b"source cursor remains unchanged"
        finally:
            await owner.deactivate_runtime()


@pytest.mark.asyncio
async def test_regroup_with_revision_rebases_sources_and_other_moved_targets(tmp_path, monkeypatch) -> None:
    first, peer, remaining = "Topic/A.md", "Topic/B.md", "Topic/C.md"
    moved, moved_peer = "Topic/Group/A.md", "Topic/Group/B.md"
    live = _library(tmp_path, {
        first: "Keep A and its [peer](B.md).", peer: "Keep B.", remaining: "Keep C and its [peer](B.md).",
    })
    context_levels.write_levels(tmp_path, {first: "rules", peer: "agent", remaining: "rules"})

    async def clusters(*_args, **_kwargs):
        return {"mapping": {first: moved, peer: moved_peer}}

    calls = []

    async def invoke(messages):
        content = messages[-1].content
        if content == "Reply READY.":
            return "READY"
        plan = json.loads(content)
        calls.append(set(plan["documents"]))
        return json.dumps({"use_groups": True, "documents": {
            path: {"action": "revise", "revision": item["markdown"] + "\n## Earlier material\n"}
            for path, item in plan["documents"].items()
        }})

    monkeypatch.setattr(context_pipeline, "_agent_recluster_plan", clusters)
    owner = await _runtime(tmp_path, invoke)
    await owner.set_configuration(_config("agent", max_pages_per_directory=2).model_copy(
        update={"collection_enabled": False},
    ))
    try:
        result = await _finish(owner, directories=1)
        assert result["status"] == "completed" and calls == [{first, remaining}], result
        assert not (live / first).exists() and (live / moved_peer).exists()
        moved_body = (live / moved).read_text(encoding="utf-8")
        remaining_body = (live / remaining).read_text(encoding="utf-8")
        assert "Keep A" in moved_body and "../../../source-meta/" in moved_body
        assert "[peer](Group/B.md)" in remaining_body
        assert "## Earlier material" in moved_body and "## Earlier material" in remaining_body
        levels = context_levels.read_levels(tmp_path)
        assert levels[moved] == levels[remaining] == "agent"
    finally:
        await owner.deactivate_runtime()
