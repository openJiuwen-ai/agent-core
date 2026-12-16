from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, cast

import pytest

import openjiuwen.harness.personal_context.context_pipeline as context_pipeline
from openjiuwen.core.common.exception.errors import BaseError, ExecutionError
from openjiuwen.harness.personal_context._organization import (
    organization_diagnostic,
    organization_diagnostic_detail,
)
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.context_pipeline import (
    ContextPipelineService,
    _bounded_validation_errors,
    _load_agent_json,
    _prepare_agent_candidate,
    _profile_fallback_allowed,
    _validate_agent_candidate,
    _validate_agent_pages,
)
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error


def _config(
    profile: str,
    *,
    max_pages_per_directory: int = 20,
    max_subdirectories_per_directory: int = 20,
) -> PersonalContextConfig:
    model = {"client_provider": "OpenAI", "api_key": "secret", "api_base": "https://example.test"}
    request = {"model": "test"}
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": profile,
            "model_client": model if profile != "rules" else None,
            "model_request": request if profile != "rules" else None,
            "max_pages_per_directory": max_pages_per_directory,
            "max_subdirectories_per_directory": max_subdirectories_per_directory,
            "fetch_services": [],
        }
    )


def _batch(
    *,
    content: str = "First paragraph.",
    raw_snapshot: str | bytes | None = None,
    materialized_source_path: str | None = None,
    materialized_revision: str | None = None,
    metadata: dict[str, object] | None = None,
    original_ref: str = "file:///notes/one",
) -> FetchBatch:
    return FetchBatch(
        batch_id="batch-1",
        items=[
            RawChangeItem(
                logical_id="notes/one",
                revision_id="rev-1",
                operation="upsert",
                title="One",
                content=content,
                original_ref=original_ref,
                metadata=metadata or {},
                raw_snapshot=raw_snapshot,
            )
        ],
        materialized_source_path=materialized_source_path,
        materialized_revision=materialized_revision,
    )


def _top_level_headings(markdown: str) -> list[str]:
    headings: list[str] = []
    in_fence = False
    for line in markdown.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and line.startswith("# "):
            headings.append(line)
    return headings


def _processing_batch(item_count: int) -> FetchBatch:
    items = [
        RawChangeItem(
            logical_id=f"notes/{index}",
            revision_id=f"rev-{index}",
            operation="upsert",
            title=f"Note {index}",
            content=f"Source content {index}.",
            original_ref=f"file:///notes/{index}",
            metadata={"index": index},
        )
        for index in range(item_count)
    ]
    return FetchBatch(batch_id="batch-processing", items=items)


def _exhausted_agent_result(sandbox_path: Path, validate_result: Any) -> None:
    """Simulate the runner boundary after its correction budget is exhausted.

    The real runner's same-session repair and clean redo are tested separately.
    These pipeline routing fixtures still require an actual quality validator.
    """
    errors = validate_result("done", sandbox_path)
    assert errors
    raise build_error(
        StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR,
        error_msg=errors[0], details={"repair_exhausted": True},
    )


def _write_atomic_source(
    source_root: Path,
    *,
    locator: str = "file:///sources/one.md",
    title: str = "Source One",
    provider: str = "local_files",
    observed_at: str = "2026-08-12T00:00:00Z",
) -> str:
    return upsert_source_metadata(
        source_root,
        RawChangeItem(
            logical_id=locator,
            revision_id="rev-1",
            operation="upsert",
            title=title,
            content="source body",
            original_ref=locator,
            metadata={},
        ),
        provider=provider,
        service_id="local",
        observed_at=observed_at,
    )


def _source_link(
    *,
    page_relative: str,
    final_context_root: Path,
    source_root: Path,
    source_id: str,
    label: str | None = None,
) -> str:
    target = os.path.relpath(
        source_root / f"{source_id}.md",
        start=(final_context_root / page_relative).parent,
    ).replace("\\", "/")
    return f"[{label or source_id}]({target})"


@pytest.mark.asyncio
async def test_filesystem_rules_normalizes_legacy_root_page_before_increment(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(source_root, title="旧根页来源")
    context_root.mkdir(parents=True)
    (context_root / "description.md").write_text(
        "# Context\n\n- [旧根页](旧根页.md)\n",
        encoding="utf-8",
    )
    (context_root / "旧根页.md").write_text(
        f"# 主动上下文迁移\n\n旧内容。\n\n[来源](../source-meta/{source_id}.md)\n",
        encoding="utf-8",
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed={"documents": [], "blocks": [], "deleted_ids": []},
        sandbox=sandbox,
        batch=_processing_batch(0),
        run_time=datetime(2026, 9, 2, tzinfo=timezone.utc),
    )

    assert result == "rules"
    assert not (sandbox / "context" / "旧根页.md").exists()
    moved = next(
        path
        for path in (sandbox / "context").rglob("*.md")
        if path.name != "description.md" and "旧内容。" in path.read_text(encoding="utf-8")
    )
    assert moved.parent != sandbox / "context"
    assert "../../source-meta/" in moved.read_text(encoding="utf-8")


def test_modern_context_normalization_skips_legacy_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    page = context_root / "topics" / "page.md"
    page.parent.mkdir(parents=True)
    source_root.mkdir(parents=True)
    page.write_text("# Page\n\nModern content.\n", encoding="utf-8")
    (page.parent / "description.md").write_text("# Topics\n\n- [Page](page.md)\n", encoding="utf-8")
    (context_root / "description.md").write_text(
        "# Context\n\n- [Topics](topics/description.md)\n",
        encoding="utf-8",
    )
    before = {path.relative_to(context_root): path.read_bytes() for path in context_root.rglob("*.md")}

    def unexpected_rewrite(*_args: object, **_kwargs: object) -> set[str]:
        raise AssertionError("modern nested Context must not run legacy layout rewrite")

    monkeypatch.setattr(context_pipeline, "_apply_context_layout_normalization", unexpected_rewrite)

    baseline, baseline_paths = context_pipeline._normalize_context_candidate(
        context_root,
        source_root=source_root,
        run_time=datetime(2026, 9, 14, tzinfo=timezone.utc),
        max_pages_per_directory=20,
        max_subdirectories_per_directory=20,
    )

    assert baseline_paths == {relative: relative for relative in baseline}
    assert {path.relative_to(context_root): path.read_bytes() for path in context_root.rglob("*.md")} == before


@pytest.mark.asyncio
async def test_retaining_agent_run_uses_rules_and_preserves_existing_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("agent"),
        input_queue=asyncio.Queue(),
    )
    context_root = tmp_path / "workspace" / "context"
    existing = context_root / "topics" / "existing.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("# Existing\n\nRetained content.\n", encoding="utf-8")
    (existing.parent / "description.md").write_text(
        "# Topics\n\n- [Existing](existing.md)\n",
        encoding="utf-8",
    )
    (context_root / "description.md").write_text(
        "# Context\n\n- [Topics](topics/description.md)\n",
        encoding="utf-8",
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    async def unexpected_agent(**_kwargs: object) -> str:
        raise AssertionError("retention must not invoke the Agent profile")

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", unexpected_agent)

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed={"documents": [], "blocks": [], "deleted_ids": []},
        sandbox=sandbox,
        batch=_processing_batch(0),
        retaining=True,
    )

    assert result == "rules"
    assert (sandbox / "context" / "topics" / "existing.md").read_text(encoding="utf-8") == (
        "# Existing\n\nRetained content.\n"
    )


@pytest.mark.asyncio
async def test_agent_fallback_does_not_migrate_invalid_legacy_root_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(source_root, title="迁移来源")
    context_root.mkdir(parents=True)
    (context_root / "description.md").write_text("# Context\n\n- [旧根页](旧根页.md)\n", encoding="utf-8")
    (context_root / "旧根页.md").write_text(
        f"# 迁移主题\n\n旧内容。\n\n[来源](../source-meta/{source_id}.md)\n",
        encoding="utf-8",
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    original_plan = context_pipeline._plan_context_layout_normalization
    planned_from_clean_copy: list[bool] = []

    def plan_spy(candidate_root: Path, **kwargs: object) -> dict[str, str]:
        planned_from_clean_copy.append((candidate_root / "旧根页.md").is_file())
        return original_plan(candidate_root, **kwargs)  # type: ignore[arg-type]

    async def failed_agent(**kwargs: object) -> str:
        del kwargs
        raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg="agent failed")

    async def failed_balanced(**kwargs: object) -> tuple[set[str], int]:
        del kwargs
        raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg="balanced failed")

    monkeypatch.setattr(context_pipeline, "_plan_context_layout_normalization", plan_spy)
    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", failed_agent)
    monkeypatch.setattr(service, "_filesystem_balanced_model_attempt", failed_balanced)

    with pytest.raises(ExecutionError, match="agent failed"):
        await service._filesystem_with_fallback(
            run_id="run-progress",
            processed={"documents": [], "blocks": [], "deleted_ids": []},
            sandbox=sandbox,
            batch=_processing_batch(0),
            run_time=datetime(2026, 9, 2, tzinfo=timezone.utc),
        )

    assert planned_from_clean_copy == [True]
    assert (context_root / "旧根页.md").is_file()
    assert not any(path.is_dir() for path in context_root.iterdir())


class _FakeDirectModel:
    instances: list["_FakeDirectModel"] = []
    outputs: list[object] = []

    def __init__(self, *, model_client_config: object, model_config: object) -> None:
        self.model_client_config = model_client_config
        self.model_config = model_config
        self.calls: list[tuple[list[object], dict[str, object]]] = []
        self.__class__.instances.append(self)

    async def invoke(self, messages: list[object], **kwargs: object) -> object:
        self.calls.append((list(messages), dict(kwargs)))
        if not self.__class__.outputs:
            raise AssertionError("fake direct model output queue is empty")
        output = self.__class__.outputs.pop(0)
        if isinstance(output, BaseException):
            raise output
        return output


def _page_model_calls() -> list[tuple[list[object], dict[str, object]]]:
    """Count page batches separately from the final-tree directory requests."""
    return [
        call
        for instance in _FakeDirectModel.instances
        for call in instance.calls
        if "items" in json.loads(str(getattr(call[0][0], "content", "")).rsplit("\n", 1)[1])
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["rules", "balanced", "agent"])
async def test_processing_is_deterministic_for_every_total_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config(profile), input_queue=asyncio.Queue())
    batch = _processing_batch(2)

    class UnexpectedProcessingModel:
        def __init__(self, **kwargs: object) -> None:
            del kwargs
            raise AssertionError("Processing must not construct a Model")

    async def unexpected_processing_agent(**kwargs: object) -> str:
        del kwargs
        raise AssertionError("Processing must not call DeepAgent")

    monkeypatch.setattr(context_pipeline, "Model", UnexpectedProcessingModel)
    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", unexpected_processing_agent)

    result = await service._process_deterministic(batch)

    assert result["actual_profile"] == "deterministic"
    documents = result["documents"]
    assert isinstance(documents, list)
    assert [document["logical_id"] for document in documents] == ["notes/0", "notes/1"]
    assert [document["revision_id"] for document in documents] == ["rev-0", "rev-1"]
    assert [document["title"] for document in documents] == ["Note 0", "Note 1"]
    assert [document["markdown"] for document in documents] == ["Source content 0.\n", "Source content 1.\n"]
    assert all(document["actual_profile"] == "deterministic" for document in documents)
    assert result["deleted_ids"] == []
    blocks = result["blocks"]
    assert isinstance(blocks, list)
    assert [block["logical_id"] for block in blocks] == ["notes/0", "notes/1"]
    assert [block["text"] for block in blocks] == ["Source content 0.", "Source content 1."]


def test_changed_context_paths_uses_markdown_file_diff(tmp_path: Path) -> None:
    context = tmp_path / "context"
    page = context / "topics" / "page.md"
    removed = context / "topics" / "removed.md"
    description = context / "description.md"
    page.parent.mkdir(parents=True)
    page.write_text("# Page\n\nOld.\n", encoding="utf-8")
    removed.write_text("# Removed\n", encoding="utf-8")
    description.write_text("# Context\n", encoding="utf-8")
    baseline = context_pipeline._snapshot_managed_files(context)

    page.write_text("# Page\n\nUpdated.\n", encoding="utf-8")
    removed.unlink()
    description.write_text("# Context\n\nUpdated.\n", encoding="utf-8")
    (context / "topics" / "new.md").write_text("# New\n", encoding="utf-8")
    (context / "ignored.txt").write_text("not Markdown", encoding="utf-8")

    assert context_pipeline._changed_context_paths(context, baseline) == {
        "description.md",
        "topics/new.md",
        "topics/page.md",
        "topics/removed.md",
    }


def test_agent_sandbox_rejects_removed_manifest_contract(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    (sandbox / "context").mkdir(parents=True)
    (sandbox / "personal_context_provenance_manifest.json").write_text("{}", encoding="utf-8")

    with pytest.raises(Exception) as raised:
        context_pipeline._validate_agent_sandbox_layout(
            sandbox,
            materialized_baseline=None,
            inputs_baseline=None,
        )
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("主动上下文", "主动上下文"),
        ("OpenAI Agents SDK 开发指南", "OpenAI Agents SDK"),
        ("RAG/LLM：检索实践", "RAG-LLM-检索实践"),
        ("ＯｐｅｎＡＩ　开发", "OpenAI 开发"),
        ("OpenAI", "OpenAI"),
    ],
)
def test_balanced_topic_name_preserves_safe_unicode(title: str, expected: str) -> None:
    assert context_pipeline._safe_balanced_topic_name(title) == expected


def test_balanced_topic_name_uses_chinese_fallback_and_respects_limits() -> None:
    illegal = '<>:"/\\|?*'
    fallback = context_pipeline._safe_balanced_topic_name(illegal)

    assert fallback == f"主题-{context_pipeline._digest(illegal)[:12]}"
    assert context_pipeline._portable_context_segment_is_safe(fallback)

    reserved = context_pipeline._safe_balanced_topic_name("CON")
    assert reserved == f"主题-{context_pipeline._digest('CON')[:12]}"
    assert context_pipeline._portable_context_segment_is_safe(reserved)

    long_title = "中" * 100
    shortened = context_pipeline._safe_balanced_topic_name(long_title)
    assert len(shortened) == 20
    assert context_pipeline._portable_context_segment_is_safe(shortened)

    byte_heavy = "中" * 79 + "😀"
    byte_shortened = context_pipeline._safe_balanced_topic_name(byte_heavy)
    assert len(byte_shortened) <= 20
    assert len(byte_shortened.encode("utf-8")) <= 240
    assert context_pipeline._portable_context_segment_is_safe(byte_shortened)


def test_semantic_collision_uses_stable_suffix_instead_of_reusing_different_h1(tmp_path: Path) -> None:
    context_root = tmp_path / "context"
    occupied = context_root / "统一主题"
    occupied.mkdir(parents=True)
    (occupied / "description.md").write_text("# 完全不同的旅行主题\n", encoding="utf-8")

    first = context_pipeline._semantic_directory_candidate(
        context_root,
        title="统一主题",
        seed="1234567890abcdef",
    )
    first.mkdir()
    (first / "description.md").write_text("# 统一主题\n", encoding="utf-8")
    second = context_pipeline._semantic_directory_candidate(
        context_root,
        title="统一主题",
        seed="1234567890abcdef",
    )

    assert first == second
    assert first != occupied
    assert first.name.endswith("-12345678")


def test_semantic_collision_reuses_only_matching_h1_across_casefold_and_nfc_equivalent_siblings(
    tmp_path: Path,
) -> None:
    context_root = tmp_path / "context"
    casefold_sibling = context_root / "OPENAI"
    casefold_sibling.mkdir(parents=True)
    (casefold_sibling / "description.md").write_text("# OpenAI\n", encoding="utf-8")
    nfd_sibling = context_root / "Cafe\u0301"
    nfd_sibling.mkdir()
    (nfd_sibling / "description.md").write_text("# Café\n", encoding="utf-8")

    assert (
        context_pipeline._semantic_directory_candidate(
            context_root,
            title="openai",
            seed="aaaaaaaaaaaaaaaa",
        )
        == casefold_sibling
    )
    assert (
        context_pipeline._semantic_directory_candidate(
            context_root,
            title="Café",
            seed="bbbbbbbbbbbbbbbb",
        )
        == nfd_sibling
    )


def test_semantic_collision_uses_suffix_when_equivalent_sibling_has_no_h1(tmp_path: Path) -> None:
    context_root = tmp_path / "context"
    missing_identity = context_root / "OPENAI"
    missing_identity.mkdir(parents=True)

    candidate = context_pipeline._semantic_directory_candidate(
        context_root,
        title="openai",
        seed="cccccccccccccccc",
    )

    assert candidate != missing_identity
    assert candidate.name.endswith("-cccccccc")


def test_semantic_name_prefers_natural_boundary_and_removes_source_extension() -> None:
    name = context_pipeline._safe_semantic_name("EvoSkill Automated Skill Discovery for Multi-Agent Systems.pdf")

    assert name == "EvoSkill Automated"
    assert len(name) <= context_pipeline._MAX_SEMANTIC_NAME_CHARS
    assert not name.casefold().endswith(".pdf")


def test_semantic_name_uses_conventional_commit_subject_without_broken_wrapper() -> None:
    name = context_pipeline._safe_semantic_name("fix(capabilities): prevent tool retries after invalid output.pdf")

    assert name == "prevent tool retries"
    assert "fix(" not in name
    assert len(name) <= 20


def test_semantic_name_keeps_complete_camel_case_token_before_ellipsis() -> None:
    name = context_pipeline._safe_semantic_name("MessageSummaryOffload")

    assert name == "MessageSummary…"
    assert "MessageSummaryOffloa" not in name
    assert len(name) <= 20


def test_semantic_page_stem_reserves_digest_inside_twenty_characters() -> None:
    stem = context_pipeline._semantic_page_stem("超长中文资料标题" * 4, suffix="a31f2c78")

    assert stem.endswith("-a31f2c78")
    assert len(stem) <= 20
    assert context_pipeline._semantic_context_segment_is_safe(f"{stem}.md", markdown_file=True)


def test_semantic_name_hard_truncates_only_without_a_useful_boundary() -> None:
    assert context_pipeline._safe_semantic_name("中" * 21) == ("中" * 19) + "…"
    assert context_pipeline._safe_semantic_name("能力治理（实验版本尚未结束") == "能力治理"


@pytest.mark.parametrize(
    "title",
    [
        "Claude Code CLI 模式与 Terminal 闭环工作流",
        "大模型行业 2026：路线之争、价格战与模应一体",
    ],
)
def test_semantic_name_does_not_leave_a_truncated_chinese_connector(title: str) -> None:
    name = context_pipeline._safe_semantic_name(title)

    assert len(name) <= 20
    assert not name.endswith(("以及", "与", "和", "或", "及", "的"))


def test_semantic_name_suffix_reserves_the_complete_twenty_character_budget() -> None:
    stem = context_pipeline._semantic_page_stem("MessageSummaryOffload", suffix="a31f2c")

    assert stem.endswith("-a31f2c")
    assert len(stem) <= 20
    assert "Offloa" not in stem


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("item_count", "expected_calls", "expected_profile"),
    [
        (0, 0, "rules"),
        (1, 1, "balanced"),
        (5, 1, "balanced"),
        (6, 2, "balanced"),
        (10, 2, "balanced"),
        (20, 4, "balanced"),
    ],
)
async def test_balanced_groups_at_most_five_upserts_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    item_count: int,
    expected_calls: int,
    expected_profile: str,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    documents = [
        {
            "logical_id": f"notes/{index}",
            "revision_id": f"rev-{index}",
            "title": f"Note {index}",
            "markdown": f"Source content {index}.\n",
        }
        for index in range(item_count)
    ]
    outputs: list[str] = []
    for start in range(0, item_count, 5):
        outputs.append(
            json.dumps(
                {
                    "items": [
                        {
                            "item_index": index,
                            "summary": f"模型摘要 {index}。",
                            "page_title": f"笔记 {index}",
                            "keywords": [str(f"笔记 {index}")[:40]],
                        }
                        for index in range(start, min(start + 5, item_count))
                    ]
                }
            )
        )
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = outputs
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    result = await service._filesystem_with_fallback(
        processed={"documents": documents, "blocks": [], "deleted_ids": []},
        sandbox=sandbox,
        batch=_processing_batch(item_count),
        service_id="local",
        run_id="run-progress",
    )

    calls = _page_model_calls()
    assert result == expected_profile
    assert len(calls) == expected_calls
    for messages, kwargs in calls:
        assert kwargs == {}
        assert len(messages) == 1
        content = str(getattr(messages[0], "content", ""))
        assert "complete body" not in content
        assert '"pages"' not in content
        payload = json.loads(content.split("\n", 1)[1])
        assert 1 <= len(payload["items"]) <= 5
        assert all(
            set(item) == {"item_index", "title", "headings", "preview", "provider", "source_type", "service"}
            for item in payload["items"]
        )
        assert "item_index, summary, keywords, page_title" in content
        assert "Simplified Chinese" in content
        assert "Retain accurate English names" in content
        assert "Never return directories, paths" in content
    if item_count:
        managed_pages = context_pipeline._managed_pages_by_source(sandbox / "context")
        assert len(managed_pages) == item_count
        source_text = "\n".join(path.read_text(encoding="utf-8") for path in managed_pages.values())
        for index in range(item_count):
            assert f"模型摘要 {index}。" in source_text
            assert f"# 笔记 {index}" in source_text
        assert sorted(path.name for path in (sandbox / "context").iterdir() if path.is_file()) == ["description.md"]
        assert not (sandbox / "context" / "sources").exists()
        assert not (sandbox / "context" / "topics").exists()


@pytest.mark.asyncio
async def test_balanced_uses_shared_configured_capacity_in_prompt_and_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("balanced", max_pages_per_directory=2, max_subdirectories_per_directory=3),
        input_queue=asyncio.Queue(),
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    documents = [
        {
            "logical_id": f"notes/{index}",
            "revision_id": f"rev-{index}",
            "title": f"检索笔记 {index}",
            "markdown": "BM25 检索排序与索引。\n",
        }
        for index in range(3)
    ]
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": index,
                        "summary": f"模型摘要 {index}。",
                        "page_title": f"检索页面 {index}",
                        "keywords": [str(f"检索页面 {index}")[:40]],
                    }
                    for index in range(3)
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    result = await service._filesystem_with_fallback(
        processed={"documents": documents, "blocks": [], "deleted_ids": []},
        sandbox=sandbox,
        batch=_processing_batch(3),
        service_id="local",
        run_id="run-progress",
    )

    assert result == "balanced"
    calls = _page_model_calls()
    assert len(calls) == 1
    payload = json.loads(str(getattr(calls[0][0][0], "content", "")).split("\n", 1)[1])
    assert all("candidates" not in item for item in payload["items"])
    directory_payloads = [
        json.loads(str(getattr(messages[0], "content", "")).split("\n", 1)[1])
        for instance in _FakeDirectModel.instances
        for messages, _kwargs in instance.calls
        if "directory_id" in json.loads(str(getattr(messages[0], "content", "")).split("\n", 1)[1])
    ]
    assert directory_payloads
    assert all(len(payload["files"]) <= 2 and len(payload["subdirectories"]) <= 3 for payload in directory_payloads)
    context_pipeline._validate_context_capacities(
        sandbox / "context",
        max_pages_per_directory=2,
        max_subdirectories_per_directory=3,
    )


@pytest.mark.asyncio
async def test_balanced_enriches_pages_without_rewriting_existing_directory_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context_root = tmp_path / "workspace" / "context"
    existing = context_root / "openjiuwen"
    existing.mkdir(parents=True)
    root_body = "根语义正文保持不变。"
    existing_body = "OpenJiuWen 目录正文保持不变。"
    (context_root / "description.md").write_text(
        f"# Agent 门户\n\n- [OpenJiuWen](openjiuwen/description.md)\n\n{root_body}\n",
        encoding="utf-8",
    )
    existing_description = existing / "description.md"
    existing_description.write_text(f"# OpenJiuWen\n\n{existing_body}\n", encoding="utf-8")
    documents = [
        {
            "logical_id": "notes/openjiuwen",
            "revision_id": "rev-0",
            "title": "OpenJiuWen Rail 接入",
            "markdown": "Rail integration details.\n",
        },
        {
            "logical_id": "notes/proactive",
            "revision_id": "rev-1",
            "title": "主动上下文设计",
            "markdown": "PersonalContext design.\n",
        },
    ]
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "OpenJiuWen Rail 的有界摘要。",
                        "page_title": "OpenJiuWen Rail 接入说明",
                        "keywords": [str("OpenJiuWen Rail 接入说明")[:40]],
                    },
                    {
                        "item_index": 1,
                        "summary": "主动上下文的有界摘要。",
                        "page_title": "主动上下文设计说明",
                        "keywords": [str("主动上下文设计说明")[:40]],
                    },
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        processed={"documents": documents, "blocks": [], "deleted_ids": []},
        sandbox=sandbox,
        batch=_processing_batch(2),
        service_id="local",
        run_id="run-progress",
    )

    candidate = sandbox / "context"
    assert result == "balanced"
    assert root_body in (candidate / "description.md").read_text(encoding="utf-8")
    existing_text = (candidate / "openjiuwen" / "description.md").read_text(encoding="utf-8")
    assert existing_body in existing_text
    pages = context_pipeline._managed_pages_by_source(candidate)
    assert len(pages) == 2
    texts = {page.name: page.read_text(encoding="utf-8") for page in pages.values()}
    assert "OpenJiuWen Rail 的有界摘要。" in texts["OpenJiuWen Rail 接入说明.md"]
    assert "主动上下文的有界摘要。" in texts["主动上下文设计说明.md"]
    assert not (candidate / "sources").exists()
    assert not (candidate / "topics").exists()


@pytest.mark.asyncio
async def test_balanced_long_display_titles_keep_full_h1_with_one_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_page_title = "这是模型生成的完整页面显示标题而且明显超过二十个字符"
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "有界中文摘要。",
                        "page_title": long_page_title,
                        "keywords": [str(long_page_title)[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        processed={
            "documents": [
                {
                    "logical_id": "notes/long-title",
                    "revision_id": "rev-1",
                    "title": "来源标题",
                    "markdown": "确定性正文。\n",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
        },
        sandbox=sandbox,
        batch=_processing_batch(1),
        service_id="local",
        run_id="run-progress",
    )

    candidate = sandbox / "context"
    assert result == "balanced"
    assert len(_FakeDirectModel.instances) == 1
    assert len(_page_model_calls()) == 1
    page = next(path for path in candidate.rglob("*.md") if path.name != "description.md")
    assert len(page.stem) <= 20
    assert all(len(part) <= 20 for part in page.relative_to(candidate).parts[:-1])
    assert page.read_text(encoding="utf-8").startswith(f"# {long_page_title}\n")


@pytest.mark.asyncio
async def test_balanced_preexisting_managed_source_updates_title_and_summary_without_moving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logical_id = "notes/existing"
    source_id = f"src_{context_pipeline._digest(logical_id)}"
    context_root = tmp_path / "workspace" / "context"
    assert _write_atomic_source(context_root.parent / "source-meta", locator=logical_id) == source_id
    existing_directory = context_root / "既有主题"
    existing_directory.mkdir(parents=True)
    existing_page = existing_directory / "稳定路径.md"
    existing_page.write_text(
        f"# 旧标题\n\n<!-- personal-context-managed-source: {source_id} -->\n\n## 摘要\n\n旧摘要。\n",
        encoding="utf-8",
    )
    (existing_directory / "description.md").write_text("# 既有主题\n\n- [旧标题](稳定路径.md)\n", encoding="utf-8")
    (context_root / "description.md").write_text(
        "# Context\n\n- [既有主题](既有主题/description.md)\n",
        encoding="utf-8",
    )
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "更新后的中文摘要。",
                        "page_title": "更新后的中文标题",
                        "keywords": [str("更新后的中文标题")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        processed={
            "documents": [
                {
                    "logical_id": logical_id,
                    "revision_id": "rev-2",
                    "title": "来源的新标题",
                    "markdown": "更新后的确定性正文。\n",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
        },
        sandbox=sandbox,
        batch=_processing_batch(1),
        service_id="local",
        run_id="run-progress",
    )

    assert result == "balanced"
    candidate_page = context_pipeline._managed_pages_by_source(sandbox / "context")[source_id]
    assert candidate_page.relative_to(sandbox / "context").as_posix() == "既有主题/稳定路径.md"
    candidate_text = candidate_page.read_text(encoding="utf-8")
    assert candidate_text.startswith("# 更新后的中文标题\n")
    assert "更新后的中文摘要。" in candidate_text
    assert not (sandbox / "context" / "不应创建的新主题").exists()


@pytest.mark.asyncio
async def test_balanced_partial_items_do_not_fallback_and_later_groups_continue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    documents = [
        {
            "logical_id": f"notes/{index}",
            "revision_id": f"rev-{index}",
            "title": f"Note {index}",
            "markdown": f"Deterministic content {index}.\n",
        }
        for index in range(7)
    ]
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "唯一被采用的摘要。",
                        "page_title": "采用的页面标题",
                        "keywords": [str("采用的页面标题")[:40]],
                    },
                    {
                        "item_index": 1,
                        "summary": "[非法链接](https://example.test)",
                        "page_title": "不采用的页面标题",
                        "keywords": [str("不采用的页面标题")[:40]],
                    },
                ]
            },
            ensure_ascii=False,
        ),
        "not-json",
        RuntimeError("model unavailable"),
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    processed = {"documents": documents, "blocks": [], "deleted_ids": []}
    result = await service._filesystem_with_fallback(
        processed=processed,
        sandbox=sandbox,
        batch=_processing_batch(7),
        service_id="local",
        run_id="run-progress",
    )

    assert result == "balanced"
    assert len(_page_model_calls()) == 3
    pages = {
        path.read_text(encoding="utf-8")
        for path in context_pipeline._managed_pages_by_source(sandbox / "context").values()
    }
    assert len(pages) == 1
    assert len(processed["_organization_errors"]) == 6
    assert any("唯一被采用的摘要。" in page for page in pages)
    assert not any("Deterministic content 1." in page or "非法链接" in page for page in pages)
    assert all("model unavailable" not in page for page in pages)


@pytest.mark.asyncio
async def test_balanced_zero_accepted_items_returns_publishable_rules_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Deterministic fallback.\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = ["not-json", "not-json"]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    result = await service._filesystem_with_fallback(
        processed=processed,
        sandbox=sandbox,
        batch=_processing_batch(1),
        service_id="local",
        run_id="run-progress",
    )

    assert result == "rules"
    assert processed["_filesystem_candidate_prepared"] is True
    assert processed["_balanced_accepted_count"] == 0
    source_page = next(iter(context_pipeline._managed_pages_by_source(sandbox / "context").values()))
    assert "Deterministic fallback." in source_page.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_agent_publication_keeps_unmapped_aggregate_page_without_manifest(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    topic = context / "topics"
    topic.mkdir(parents=True)
    (context / "description.md").write_text("# Context\n\n- [Summary](topics/summary.md)\n", encoding="utf-8")
    (topic / "summary.md").write_text("# Summary\n\nCombined knowledge without direct mapping.\n", encoding="utf-8")

    await service._publish_processed(
        service_id="local",
        run_id="run-unmapped",
        batch=_batch(),
        processed={
            "documents": [
                {
                    "logical_id": "notes/one",
                    "revision_id": "rev-1",
                    "title": "One",
                    "markdown": "Processed text.\n",
                    "original_ref": "file:///notes/one",
                    "metadata": {},
                    "raw_snapshot": None,
                    "actual_profile": "agent",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": set(),
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=sandbox,
    )

    published = tmp_path / "workspace" / "context" / "topics" / "summary.md"
    assert published.read_text(encoding="utf-8") == "# Summary\n\nCombined knowledge without direct mapping.\n"
    assert not (tmp_path / "workspace" / "personal_context_provenance_manifest.json").exists()


@pytest.mark.asyncio
async def test_agent_publication_does_not_prepend_source_title_to_agent_page_h1(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    topic = context / "topics"
    topic.mkdir(parents=True)
    (context / "description.md").write_text(
        "# Context\n\n- [Summary](topics/summary.md)\n",
        encoding="utf-8",
    )
    (topic / "summary.md").write_text(
        "# Consolidated summary\n\nAgent-authored knowledge.\n",
        encoding="utf-8",
    )

    await service._publish_processed(
        service_id="local",
        run_id="run-single-h1",
        batch=_batch(),
        processed={
            "documents": [
                {
                    "logical_id": "notes/one",
                    "revision_id": "rev-1",
                    "title": "Raw source title",
                    "markdown": "Processed text.\n",
                    "original_ref": "file:///notes/one",
                    "metadata": {},
                    "raw_snapshot": None,
                    "actual_profile": "agent",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/summary.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=sandbox,
    )

    published = tmp_path / "workspace" / "context" / "topics" / "summary.md"
    assert _top_level_headings(published.read_text(encoding="utf-8")) == ["# Consolidated summary"]


@pytest.mark.asyncio
async def test_filesystem_agent_noop_for_non_empty_run_is_repairable_and_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    context = tmp_path / "workspace" / "context"
    (context / "topics").mkdir(parents=True)
    (context / "description.md").write_text(
        "# Context\n\n- [Existing](topics/existing.md)\n",
        encoding="utf-8",
    )
    (context / "topics" / "existing.md").write_text(
        "# Existing\n\nExisting knowledge.\n",
        encoding="utf-8",
    )
    context_pipeline._render_context_navigation(context)
    context_pipeline._validate_candidate(context)
    validation_errors: list[str] = []

    async def noop_agent(*, sandbox_path: Path, validate_result: Any, **kwargs: object) -> str:
        del kwargs
        errors = validate_result("done", sandbox_path)
        validation_errors.extend(errors)
        if errors:
            raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg=errors[0], details={"repair_exhausted": True})
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", noop_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "Balanced filesystem summary.",
                        "page_title": "Balanced filesystem page",
                        "keywords": [str("Balanced filesystem page")[:40]],
                    }
                ],
            }
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed={
            "documents": [
                {
                    "logical_id": "notes/one",
                    "revision_id": "rev-1",
                    "title": "One",
                    "markdown": "Processed text.\n",
                    "original_ref": "file:///notes/one",
                    "metadata": {},
                    "raw_snapshot": None,
                    "actual_profile": "balanced",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "balanced",
        },
        sandbox=sandbox,
        batch=_batch(),
    )

    assert result == "balanced"
    assert len(validation_errors) == 1
    assert validation_errors[0].endswith("agent did not add or update any Context knowledge page")
    source_page = next(iter(context_pipeline._managed_pages_by_source(sandbox / "context").values()))
    assert "Balanced filesystem summary." in source_page.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_context_write_failure_keeps_old_page_and_root_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    first_sandbox = tmp_path / "sandbox-first"
    old_candidate = first_sandbox / "context" / "topics" / "old.md"
    old_candidate.parent.mkdir(parents=True)
    old_candidate.write_text("# Old\n\nOld body.\n", encoding="utf-8")
    (first_sandbox / "context" / "description.md").write_text(
        "# Context\n\n- [Old](topics/old.md)\n",
        encoding="utf-8",
    )
    first_document = {
        "logical_id": "notes/one",
        "revision_id": "rev-1",
        "title": "One",
        "markdown": "Old processed body.\n",
        "original_ref": "file:///notes/one",
        "metadata": {},
        "raw_snapshot": None,
        "actual_profile": "agent",
    }
    await service._publish_processed(
        service_id="local",
        run_id="run-1",
        batch=_batch(),
        processed={
            "documents": [first_document],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/old.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=first_sandbox,
    )

    context_root = tmp_path / "workspace" / "context"
    old_page = context_root / "topics" / "old.md"
    old_page_bytes = old_page.read_bytes()
    old_description_bytes = (context_root / "description.md").read_bytes()
    second_sandbox = tmp_path / "sandbox-second"
    _prepare_agent_candidate(context_root, second_sandbox)
    new_candidate = second_sandbox / "context" / "topics" / "new.md"
    new_candidate.write_text("# New\n\nNew body.\n", encoding="utf-8")
    (second_sandbox / "context" / "description.md").write_text(
        "# Context\n\n- [New](topics/new.md)\n",
        encoding="utf-8",
    )
    original_atomic_write = context_pipeline._atomic_write

    def fail_new_context_page(path: Path, data: bytes) -> None:
        if path == context_root / "topics" / "new.md":
            raise OSError("injected candidate page write failure")
        original_atomic_write(path, data)

    monkeypatch.setattr(context_pipeline, "_atomic_write", fail_new_context_page)
    with pytest.raises(OSError):
        await service._publish_processed(
            service_id="local",
            run_id="run-2",
            batch=_batch(),
            processed={
                "documents": [dict(first_document, revision_id="rev-2", markdown="New processed body.\n")],
                "blocks": [],
                "deleted_ids": [],
                "actual_profile": "agent",
                "_agent_changed_context_paths": {"topics/new.md"},
                "_agent_candidate_prepared": True,
                "_filesystem_candidate_profile": "agent",
            },
            sandbox=second_sandbox,
        )

    assert old_page.read_bytes() == old_page_bytes
    assert (context_root / "description.md").read_bytes() == old_description_bytes


@pytest.mark.asyncio
async def test_context_write_failure_keeps_old_nested_description_and_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    first_sandbox = tmp_path / "sandbox-first"
    old_candidate = first_sandbox / "context" / "topics" / "old.md"
    old_candidate.parent.mkdir(parents=True)
    old_candidate.write_text("# Old\n\nOld body.\n", encoding="utf-8")
    (old_candidate.parent / "description.md").write_text(
        "# Topics\n\n- [Old](old.md)\n",
        encoding="utf-8",
    )
    (first_sandbox / "context" / "description.md").write_text(
        "# Context\n\n- [Topics](topics/description.md)\n",
        encoding="utf-8",
    )
    first_document = {
        "logical_id": "notes/one",
        "revision_id": "rev-1",
        "title": "One",
        "markdown": "Old processed body.\n",
        "original_ref": "file:///notes/one",
        "metadata": {},
        "raw_snapshot": None,
        "actual_profile": "agent",
    }
    await service._publish_processed(
        service_id="local",
        run_id="run-1",
        batch=_batch(),
        processed={
            "documents": [first_document],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/old.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=first_sandbox,
    )

    context_root = tmp_path / "workspace" / "context"
    old_page = context_root / "topics" / "old.md"
    nested_description = context_root / "topics" / "description.md"
    old_page_bytes = old_page.read_bytes()
    old_nested_description_bytes = nested_description.read_bytes()
    old_root_description_bytes = (context_root / "description.md").read_bytes()
    second_sandbox = tmp_path / "sandbox-second"
    _prepare_agent_candidate(context_root, second_sandbox)
    new_candidate = second_sandbox / "context" / "topics" / "new.md"
    new_candidate.write_text("# New\n\nNew body.\n", encoding="utf-8")
    (new_candidate.parent / "description.md").write_text(
        "# Topics\n\n- [New](new.md)\n",
        encoding="utf-8",
    )
    original_atomic_write = context_pipeline._atomic_write

    def fail_new_context_page(path: Path, data: bytes) -> None:
        if path == context_root / "topics" / "new.md":
            raise OSError("injected candidate page write failure")
        original_atomic_write(path, data)

    monkeypatch.setattr(context_pipeline, "_atomic_write", fail_new_context_page)
    with pytest.raises(OSError):
        await service._publish_processed(
            service_id="local",
            run_id="run-2",
            batch=_batch(),
            processed={
                "documents": [dict(first_document, revision_id="rev-2", markdown="New processed body.\n")],
                "blocks": [],
                "deleted_ids": [],
                "actual_profile": "agent",
                "_agent_changed_context_paths": {"topics/new.md"},
                "_agent_candidate_prepared": True,
                "_filesystem_candidate_profile": "agent",
            },
            sandbox=second_sandbox,
        )

    assert old_page.read_bytes() == old_page_bytes
    assert nested_description.read_bytes() == old_nested_description_bytes
    assert (context_root / "description.md").read_bytes() == old_root_description_bytes


def test_agent_removed_materialized_source_is_non_fallback(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    with pytest.raises(Exception) as raised:
        context_pipeline._validate_agent_sandbox_layout(
            sandbox,
            materialized_baseline={"README.md": (1, "digest")},
        )
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR


def test_agent_core_operation_history_is_allowed_in_sandbox(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    history = sandbox / ".agent_history"
    history.mkdir()
    (history / "file_ops.json").write_text("{}", encoding="utf-8")

    context_pipeline._validate_agent_sandbox_layout(
        sandbox,
        materialized_baseline=None,
        inputs_baseline=None,
    )


def test_agent_inputs_preserve_full_source_and_redact_metadata(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    full_content = "start-" + ("x" * 9_000) + "-end"

    baseline = context_pipeline._prepare_agent_inputs(
        _batch(
            content=full_content,
            raw_snapshot=b"complete raw snapshot",
            original_ref="https://user:pass@example.test/private?token=secret",
            metadata={"access_token": "secret", "kind": "note"},
        ),
        sandbox=sandbox,
    )

    record = next((sandbox / "inputs" / "records").iterdir())
    assert record.joinpath("content.md").read_text(encoding="utf-8") == full_content
    assert record.joinpath("raw-snapshot.bin").read_bytes() == b"complete raw snapshot"
    metadata = record.joinpath("metadata.json").read_text(encoding="utf-8")
    assert "secret" not in metadata
    assert "user:pass" not in metadata
    assert '"kind": "note"' in metadata
    assert baseline == context_pipeline._snapshot_managed_files(sandbox / "inputs")
    assert all(path.stat().st_mode & 0o222 == 0 for path in (sandbox / "inputs").rglob("*") if path.is_file())


def test_agent_inputs_are_immutable_but_tmp_is_writable(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    baseline = context_pipeline._prepare_agent_inputs(_batch(), sandbox=sandbox)
    content = next((sandbox / "inputs" / "records").glob("*/content.md"))
    content.chmod(content.stat().st_mode | 0o200)
    content.write_text("tampered", encoding="utf-8")

    with pytest.raises(Exception) as raised:
        context_pipeline._validate_agent_sandbox_layout(
            sandbox,
            materialized_baseline=None,
            inputs_baseline=baseline,
        )

    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR
    scratch = sandbox / "tmp" / "notes.md"
    scratch.write_text("scratch", encoding="utf-8")
    assert scratch.read_text(encoding="utf-8") == "scratch"


@pytest.mark.parametrize(
    "key",
    [
        "auth",
        "Authorization",
        "api_key",
        "api-key",
        "apiKey",
        "access_token",
        "access-token",
        "accessToken",
        "refresh_token",
        "refresh-token",
        "refreshToken",
        "token",
        "password",
        "passwd",
        "secret",
        "client_secret",
        "clientSecret",
        "credential",
        "credentials",
        "private_key",
        "privateKey",
        "cookie",
    ],
)
def test_agent_metadata_removes_explicit_sensitive_key_variants(key: str) -> None:
    assert context_pipeline._agent_metadata({key: "sensitive"}) == {}


@pytest.mark.parametrize("key", ["keyboard_layout", "monkey", "turnkey", "keynote"])
def test_agent_metadata_preserves_normal_keys_containing_key(key: str) -> None:
    assert context_pipeline._agent_metadata({key: "ordinary"}) == {key: "ordinary"}


@pytest.mark.parametrize(
    ("document_lengths", "expected"),
    [
        ([1] * 10, False),
        ([1] * 11, True),
        ([30_000, 30_000], False),
        ([30_000, 30_001], True),
        ([40_000], False),
        ([40_001], True),
    ],
)
def test_large_run_thresholds_are_strict(document_lengths: list[int], expected: bool) -> None:
    processed = {
        "documents": [
            {"logical_id": f"notes/{index}", "markdown": "x" * length} for index, length in enumerate(document_lengths)
        ]
    }

    assert context_pipeline._is_large_run(processed) is expected


def test_run_finish_rewrites_preview_and_writes_complete_briefing_without_truncating_artifacts(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "source"
    source_root.mkdir()
    config = PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": "local",
                    "provider": "local_files",
                    "enabled": True,
                    "interval_seconds": 60,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(source_root)},
                    "credentials": {},
                }
            ],
        }
    )
    queue: asyncio.Queue[object] = asyncio.Queue()
    service = ContextPipelineService(home=tmp_path / "home", config=config, input_queue=queue)
    sandbox = tmp_path / "home" / "workspace" / "sandboxes" / "local" / "run-1"
    sandbox.mkdir(parents=True)
    full_content = "source-start-" + ("x" * 15_000) + "-source-end"
    full_processed = "processed-start-" + ("y" * 15_000) + "-processed-end"
    batch = _batch(
        content=full_content,
        raw_snapshot="raw-start-" + ("z" * 15_000) + "-raw-end",
        original_ref="https://user:pass@example.test/private?token=secret",
    )
    record_paths = service._write_batch_records(sandbox, batch)
    service._write_processed_batch(
        sandbox,
        batch,
        {
            "documents": [
                {
                    "logical_id": "notes/one",
                    "revision_id": "rev-1",
                    "title": "One",
                    "markdown": full_processed,
                    "original_ref": "https://user:pass@example.test/private?token=secret",
                    "metadata": {},
                    "actual_profile": "rules",
                }
            ],
            "blocks": [
                {
                    "block_id": "block-1",
                    "logical_id": "notes/one",
                    "order": 0,
                    "text": full_processed,
                }
            ],
            "deleted_ids": [],
            "actual_profile": "rules",
        },
        record_paths,
        {"notes/one": "[[ref:0]]"},
    )
    source_id = _write_atomic_source(
        service._source_meta_root,
        locator=str(batch.items[0].original_ref),
        title="One",
        observed_at="2026-08-12T00:00:00Z",
    )

    processed = service._prepare_run_finish_io(
        sandbox,
        {
            "sandbox": sandbox,
            "batch_ids": ["batch-1"],
            "provider": "local_files",
            "source_alias_by_id": {source_id: "[[ref:0]]"},
            "source_id_by_logical_id": {"notes/one": source_id},
        },
    )

    record_root = next((sandbox / "inputs" / "records" / "batch-1").iterdir())
    processed_root = next((sandbox / "inputs" / "processed" / "batch-1").iterdir())
    assert record_root.joinpath("content.md").read_text(encoding="utf-8") == full_content
    assert record_root.joinpath("context.md").read_text(encoding="utf-8") == full_content[:12_000]
    assert processed_root.joinpath("context-document.md").read_text(encoding="utf-8") == (
        "[[ref:0]]\n\n" + full_processed
    )
    assert full_processed in processed_root.joinpath("blocks.jsonl").read_text(encoding="utf-8")
    assert processed["_large_run"] is False
    prompt_documents = context_pipeline._agent_documents_payload(processed, large_run=False)
    assert len(prompt_documents) == 1
    assert len(str(prompt_documents[0]["summary"])) == 1_200
    assert "markdown" not in prompt_documents[0] and "blocks" not in prompt_documents[0]

    briefing = json.loads((sandbox / "inputs" / "briefing.json").read_text(encoding="utf-8"))
    assert briefing["source_count"] == 1
    source = briefing["sources"][0]
    assert source["logical_id"] == "notes/one"
    assert source["revision_id"] == "rev-1"
    assert source["provider"] == "local_files"
    assert source["title"] == "One"
    assert source["original_ref"] == "https://example.test/private"
    assert source["source_ref"] == "[[ref:0]]"
    assert len(source["summary"]) == 450
    assert set(source["artifacts"]) == {
        "blocks",
        "processed_document",
        "processed_record",
        "source_content",
        "source_metadata",
        "source_preview",
        "source_raw",
    }
    for relative_path in source["artifacts"].values():
        assert isinstance(relative_path, str)
        assert sandbox.joinpath(relative_path).is_file()


@pytest.mark.asyncio
async def test_deterministic_briefing_extracts_outline_first_paragraph_and_counts(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path / "home", config=_config("rules"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "home" / "workspace" / "sandboxes" / "local" / "run-briefing"
    sandbox.mkdir(parents=True)
    content = (
        "---\n"
        "kind: note\n"
        "---\n"
        "# 主标题\n\n"
        "第一个有效正文段落包含关键事实。\n"
        "同一段的下一行。\n\n"
        "## 细节\n\n"
        "第二个段落。\n"
    )
    batch = _batch(content=content, raw_snapshot="raw text")
    record_paths = service._write_batch_records(sandbox, batch)
    processed = await service._process_deterministic(batch)
    service._write_processed_batch(
        sandbox,
        batch,
        processed,
        record_paths,
        {"notes/one": "[[ref:0]]"},
    )
    source_id = _write_atomic_source(
        service._source_meta_root,
        locator=str(batch.items[0].original_ref),
        title="One",
        observed_at="2026-08-12T00:00:00Z",
    )

    service._prepare_run_finish_io(
        sandbox,
        {
            "sandbox": sandbox,
            "batch_ids": ["batch-1"],
            "provider": "local_files",
            "source_alias_by_id": {source_id: "[[ref:0]]"},
            "source_id_by_logical_id": {"notes/one": source_id},
        },
    )

    briefing = json.loads((sandbox / "inputs" / "briefing.json").read_text(encoding="utf-8"))
    source = briefing["sources"][0]
    assert source["headings"] == [
        {"level": 1, "text": "主标题"},
        {"level": 2, "text": "细节"},
    ]
    assert source["summary"] == "第一个有效正文段落包含关键事实。 同一段的下一行。"
    assert len(source["summary"]) <= 450
    assert source["content_chars"] == len(context_pipeline._normalize_markdown(content))
    assert source["raw_snapshot_type"] == "text"
    briefing_markdown = (sandbox / "inputs" / "briefing.md").read_text(encoding="utf-8")
    assert "- content_chars:" in briefing_markdown
    assert "- raw_snapshot_type: `text`" in briefing_markdown
    assert "- outline: `H1 主标题 | H2 细节`" in briefing_markdown


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["agent", "balanced"])
async def test_filesystem_production_prompt_bounds_deleted_ids_documents_and_titles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    queue: asyncio.Queue[object] = asyncio.Queue()
    service = ContextPipelineService(home=tmp_path, config=_config(profile), input_queue=queue)
    sandbox = tmp_path / "workspace" / "sandboxes" / "local" / "run-bounded-prompt"
    deleted_ids = [f"deleted/private-credential-{index:04d}-" + ("d" * 200) for index in range(200)]
    documents = [
        {
            "logical_id": f"notes/{index}",
            "revision_id": f"rev-{index}",
            "title": f"Title {index} " + ("t" * 2_000),
            "markdown": "m" * 1_000,
            "original_ref": f"https://example.test/{index}",
            "metadata": {},
            "actual_profile": "balanced",
        }
        for index in range(13)
    ]
    processed: dict[str, object] = {
        "documents": documents,
        "blocks": [
            {"block_id": f"block-{index}", "logical_id": f"notes/{index}", "order": 0, "text": "b" * 1_000}
            for index in range(13)
        ],
        "deleted_ids": deleted_ids,
        "actual_profile": "balanced",
        "_large_run": True,
    }
    deleted_root = sandbox / "inputs" / "deleted"
    deleted_root.mkdir(parents=True)
    deleted_path = deleted_root / "batch-1.json"
    deleted_path.write_text(json.dumps(deleted_ids, ensure_ascii=False), encoding="utf-8")
    (sandbox / "inputs" / "briefing.md").write_text("bounded briefing", encoding="utf-8")
    prompts: list[str] = []

    async def agent_capture(*, messages: list[object], **kwargs: object) -> str:
        del kwargs
        prompts.append(str(getattr(messages[0], "content", "")))
        raise build_error(StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, error_msg="stop after prompt capture")

    class FailingModel:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

        async def invoke(self, messages: list[object]) -> object:
            prompts.append(str(getattr(messages[0], "content", "")))
            raise build_error(StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, error_msg="stop after prompt capture")

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent_capture)
    monkeypatch.setattr(context_pipeline, "Model", FailingModel)

    if profile == "agent":
        with pytest.raises(Exception) as raised:
            await service._filesystem_with_fallback(
                run_id="run-progress",
                processed=processed,
                sandbox=sandbox,
                batch=FetchBatch(batch_id="finish-run", items=[]),
            )
        assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID
    else:
        assert (
            await service._filesystem_with_fallback(
                run_id="run-progress",
                processed=processed,
                sandbox=sandbox,
                batch=FetchBatch(batch_id="finish-run", items=[]),
            )
            == "rules"
        )

    if profile == "balanced":
        assert len(processed["_organization_errors"]) == len(documents)
        assert not processed["documents"]

    if profile == "agent":
        assert len(prompts) == 1
        prompt = prompts[0]
    else:
        page_prompts = [prompt for prompt in prompts if "items" in json.loads(prompt.split("\n", 1)[1])]
        assert len(page_prompts) == 3
        prompt = page_prompts[0]
    payload = json.loads(prompt.split("\n", 1)[1])
    if profile == "agent":
        prompt_documents = payload["document_previews"]
        assert payload["deleted_count"] == len(deleted_ids)
        assert "deleted_ids" not in payload
        assert payload["deleted_input_root"] == "inputs/deleted"
        assert "This is a large run: use the complete briefing first" in prompt
        assert "Do not eagerly read every source_preview or source_content" in prompt
        assert "Write a concise complete page in one write_file call" in prompt
        assert "Never draft multiple complete pages in one model response" not in prompt
        assert "At most one complete page may be submitted per model response" not in prompt
        assert "Continue with later tool calls until every planned topic page" in prompt
        assert "Every upsert source with distinct, non-duplicative key facts" in prompt
        assert "no more than 4000 characters" in prompt
        assert "Update only pages and directory descriptions affected by this run" in prompt
        assert "Update each affected description.md once" in prompt
        assert "delete temporary files directly" not in prompt
        assert "shell" not in prompt.casefold()
        assert "relative to the Markdown file that contains the link" in prompt
        assert "../B/description.md" in prompt
        assert "../../B/description.md escapes Context" in prompt
        assert "Do not leave links to planned pages that you did not create" in prompt
        assert "perform one lightweight check of the internal Context links" in prompt
        assert "exactly one top-level # heading outside fenced code blocks" in prompt
        assert "Use only read_file, write_file, edit_file, glob, list_files, grep, and move_path" in prompt
        assert "Only description.md and directories may exist directly under context/" in prompt
        assert "Before choosing or creating a page path, use list_files" in prompt
        assert "Organize knowledge by topic across providers" in prompt
        assert "待整理" not in prompt
        assert "fallback_route" not in prompt
        assert "If a directory has 16 to 19 ordinary Markdown pages" in prompt
        assert "If it has 20 or more ordinary Markdown pages" in prompt
        assert "manually update every affected relative link and description.md navigation" in prompt
        assert "personal-context-managed-source" in prompt
        assert len(prompt_documents) == 12
        assert all(len(str(document["title"])) <= 512 for document in prompt_documents)
        assert all("markdown" not in document and "blocks" not in document for document in prompt_documents)
    else:
        assert set(payload) == {"items"}
        prompt_documents = payload["items"]
        assert len(prompt_documents) == 5
        assert all(
            set(document) == {"item_index", "title", "headings", "preview", "provider", "source_type", "service"}
            for document in prompt_documents
        )
        assert all(len(str(document["title"])) <= 512 for document in prompt_documents)
        assert all(len(str(document["preview"])) <= 2800 for document in prompt_documents)
        assert "deleted_count" not in payload
        assert "deleted_ids" not in payload
        assert "deleted_input_root" not in payload
    assert deleted_ids[0] not in prompt and deleted_ids[-1] not in prompt
    assert len(prompt) < 30_000
    assert json.loads(deleted_path.read_text(encoding="utf-8")) == deleted_ids


@pytest.mark.asyncio
async def test_filesystem_agent_prompt_asks_for_a_reduction_of_legacy_over_limit_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue: asyncio.Queue[object] = asyncio.Queue()
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=queue)
    legacy = tmp_path / "workspace" / "context" / "历史目录"
    legacy.mkdir(parents=True)
    for index in range(21):
        (legacy / f"页{index:02d}.md").write_text(f"# 页{index:02d}\n\n正文 {index}\n", encoding="utf-8")
    sandbox = tmp_path / "workspace" / "sandboxes" / "local" / "run-over-limit-prompt"
    (sandbox / "inputs").mkdir(parents=True)
    (sandbox / "inputs" / "briefing.md").write_text("bounded briefing", encoding="utf-8")
    prompts: list[str] = []

    async def agent_capture(*, messages: list[object], **kwargs: object) -> str:
        del kwargs
        prompts.append(str(getattr(messages[0], "content", "")))
        raise build_error(StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, error_msg="stop after prompt capture")

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent_capture)

    with pytest.raises(Exception) as raised:
        await service._filesystem_with_fallback(
            run_id="run-over-limit",
            processed={"documents": [], "blocks": [], "deleted_ids": [], "actual_profile": "agent"},
            sandbox=sandbox,
            batch=FetchBatch(batch_id="finish-run", items=[]),
        )

    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID
    assert len(prompts) == 1
    prompt = prompts[0]
    assert "历史目录 (pages 21/20, subdirectories 0/20)" in prompt
    assert "attempt to reduce its count by regrouping related pages" in prompt
    assert "Never delete, empty or truncate a page to lower a count" in prompt
    assert "leave the directory unchanged" in prompt


@pytest.mark.asyncio
async def test_filesystem_agent_prompt_lists_an_over_limit_directory_this_run_touches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue: asyncio.Queue[object] = asyncio.Queue()
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=queue)
    context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    source_id = _write_atomic_source(source_root, locator="notes/last", title="末项")
    for index in range(12):
        legacy = context_root / f"历史目录{index:02d}"
        legacy.mkdir(parents=True)
        for page in range(21):
            body = f"# 页{page:02d}\n\n正文 {page}\n"
            if index == 11 and page == 0:
                body = f"<!-- personal-context-managed-source: {source_id} -->\n{body}"
            (legacy / f"页{page:02d}.md").write_text(body, encoding="utf-8")
    sandbox = tmp_path / "workspace" / "sandboxes" / "local" / "run-over-limit-touched"
    (sandbox / "inputs").mkdir(parents=True)
    (sandbox / "inputs" / "briefing.md").write_text("bounded briefing", encoding="utf-8")
    prompts: list[str] = []

    async def agent_capture(*, messages: list[object], **kwargs: object) -> str:
        del kwargs
        prompts.append(str(getattr(messages[0], "content", "")))
        raise build_error(StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, error_msg="stop after prompt capture")

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent_capture)

    with pytest.raises(Exception) as raised:
        await service._filesystem_with_fallback(
            run_id="run-over-limit-touched",
            processed={
                "documents": [
                    {"logical_id": "notes/last", "revision_id": "rev-1", "title": "末项", "markdown": "正文\n"},
                ],
                "blocks": [],
                "deleted_ids": [],
                "actual_profile": "agent",
            },
            sandbox=sandbox,
            batch=FetchBatch(batch_id="finish-run", items=[]),
            source_ids_by_logical_id={"notes/last": source_id},
        )

    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID
    assert len(prompts) == 1
    prompt = prompts[0]
    assert "历史目录11 (pages 21/20, subdirectories 0/20)" in prompt
    assert "2 more over-limit directories are not listed here" in prompt
    assert prompt.index("历史目录11") < prompt.index("历史目录00")


def test_large_run_preview_and_initial_prompt_are_bounded_while_disk_documents_stay_complete(
    tmp_path: Path,
) -> None:
    queue: asyncio.Queue[object] = asyncio.Queue()
    service = ContextPipelineService(home=tmp_path / "home", config=_config("rules"), input_queue=queue)
    sandbox = tmp_path / "home" / "workspace" / "sandboxes" / "local" / "run-1"
    sandbox.mkdir(parents=True)
    items = [
        RawChangeItem(
            logical_id=f"notes/{index}",
            revision_id=f"rev-{index}",
            operation="upsert",
            title=f"Title {index}",
            content=(f"source-{index}-" + ("x" * 4_500)),
            original_ref=f"https://example.test/{index}",
            metadata={},
        )
        for index in range(11)
    ]
    batch = FetchBatch(batch_id="batch-1", items=items)
    record_paths = service._write_batch_records(sandbox, batch)
    documents = [
        {
            "logical_id": item.logical_id,
            "revision_id": item.revision_id,
            "title": item.title,
            "markdown": f"processed-{index}-" + ("y" * 4_500),
            "original_ref": item.original_ref,
            "metadata": {},
            "actual_profile": "rules",
        }
        for index, item in enumerate(items)
    ]
    service._write_processed_batch(
        sandbox,
        batch,
        {"documents": documents, "blocks": [], "deleted_ids": [], "actual_profile": "rules"},
        record_paths,
        {item.logical_id: f"[[ref:{index}]]" for index, item in enumerate(items)},
    )
    source_ids = {
        item.logical_id: _write_atomic_source(
            service._source_meta_root,
            locator=str(item.original_ref),
            title=str(item.title),
            observed_at="2026-08-12T00:00:00Z",
        )
        for item in items
    }

    processed = service._prepare_run_finish_io(
        sandbox,
        {
            "sandbox": sandbox,
            "batch_ids": ["batch-1"],
            "provider": "local",
            "source_alias_by_id": {source_ids[item.logical_id]: f"[[ref:{index}]]" for index, item in enumerate(items)},
            "source_id_by_logical_id": source_ids,
        },
    )
    prompt_documents = context_pipeline._agent_documents_payload(processed, large_run=True)

    assert processed["_large_run"] is True
    assert len(prompt_documents) == 11
    assert all(len(str(document["summary"])) <= 600 for document in prompt_documents)
    assert all("markdown" not in document and "blocks" not in document for document in prompt_documents)
    briefing = json.loads((sandbox / "inputs" / "briefing.json").read_text(encoding="utf-8"))
    assert briefing["source_count"] == 11
    assert {source["logical_id"] for source in briefing["sources"]} == {f"notes/{index}" for index in range(11)}
    for record_root in (sandbox / "inputs" / "records" / "batch-1").iterdir():
        assert len(record_root.joinpath("context.md").read_text(encoding="utf-8")) == 2_800
        assert len(record_root.joinpath("content.md").read_text(encoding="utf-8")) > 4_500
    for processed_root in (sandbox / "inputs" / "processed" / "batch-1").iterdir():
        assert len(processed_root.joinpath("context-document.md").read_text(encoding="utf-8")) > 4_500


def test_bounded_initial_prompt_lists_at_most_twelve_documents() -> None:
    processed = {
        "documents": [
            {
                "logical_id": f"notes/{index}",
                "revision_id": f"rev-{index}",
                "title": f"Title {index}",
                "markdown": "x" * 1_000,
            }
            for index in range(13)
        ]
    }

    prompt_documents = context_pipeline._agent_documents_payload(processed, large_run=True)

    assert len(prompt_documents) == 12
    assert all(len(str(document["summary"])) == 600 for document in prompt_documents)


@pytest.mark.parametrize(
    ("segment", "expected"),
    [
        ("知识管理", True),
        ("OpenAI Agents SDK", True),
        ("研究.v2", True),
        ("中" * 80, True),
        ("", False),
        (".", False),
        ("..", False),
        ("e\u0301", False),
        ("\ud800", False),
        ("主题\u200b页", False),
        ("主题\x01页", False),
        ("name.", False),
        ("name ", False),
        ("CON", False),
        ("con.txt", False),
        ("LPT9.md", False),
        ("a/b", False),
        ("a\\b", False),
        ("a:name", False),
        ("中" * 81, False),
        ("中" * 79 + "😀", False),
    ],
)
def test_portable_context_segment_contract(segment: str, expected: bool) -> None:
    assert context_pipeline._portable_context_segment_is_safe(segment) is expected


def _write_named_candidate(context: Path, *, directory: str, page_name: str) -> str:
    page = context / directory / page_name
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("# 长期记忆\n\n候选正文。\n", encoding="utf-8")
    (page.parent / "description.md").write_text(
        f"# 知识管理\n\n- [长期记忆]({page_name})\n",
        encoding="utf-8",
    )
    (context / "description.md").write_text(
        f"# Context\n\n- [知识管理]({directory}/description.md)\n",
        encoding="utf-8",
    )
    return f"{directory}/{page_name}"


def test_agent_candidate_rejects_new_non_nfc_path_as_repairable(tmp_path: Path) -> None:
    context = tmp_path / "context"
    relative = _write_named_candidate(
        context,
        directory="e\u0301",
        page_name="长期记忆.md",
    )

    with pytest.raises(BaseError) as raised:
        _validate_agent_candidate(
            context,
            baseline={},
            changed_paths={relative, "description.md", "e\u0301/description.md"},
            require_single_h1=True,
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR
    assert "portable" in str(raised.value)


def test_description_navigation_error_identifies_safe_relative_source_and_target(tmp_path: Path) -> None:
    root = tmp_path / "context"
    topic = root / "Agent框架工程"
    topic.mkdir(parents=True)
    (root / "description.md").write_text("# Context\n", encoding="utf-8")
    description = topic / "description.md"
    description.write_text("# Agent框架工程\n\n[错误同级](../../Agent技能工程/description.md)\n", encoding="utf-8")

    with pytest.raises(Exception) as captured:
        context_pipeline._validate_description_navigation(root, repairable=True)

    message = str(captured.value)
    assert "Agent框架工程/description.md -> ../../Agent技能工程/description.md" in message
    assert str(tmp_path) not in message


def test_agent_new_semantic_path_over_twenty_chars_is_repairable() -> None:
    relative = f"{'新' * 21}/{'页' * 21}.md"

    with pytest.raises(BaseError, match="at most 20 Unicode characters") as raised:
        context_pipeline._validate_new_context_path_segments(
            {relative},
            baseline_paths=set(),
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


def test_agent_existing_long_semantic_path_is_not_rejected_as_new() -> None:
    relative = f"{'旧' * 40}/{'页' * 40}.md"

    context_pipeline._validate_new_context_path_segments(
        {relative},
        baseline_paths={relative},
    )


def test_agent_candidate_keeps_legacy_path_and_accepts_safe_chinese_and_english_names(
    tmp_path: Path,
) -> None:
    context = tmp_path / "context"
    legacy_directory = "e\u0301"
    legacy_page = _write_named_candidate(
        context,
        directory=legacy_directory,
        page_name="legacy.md",
    )
    baseline = context_pipeline._snapshot_managed_files(context)

    legacy_root = context / legacy_directory
    (legacy_root / "legacy.md").write_text("# Legacy\n\n更新后的旧页面。\n", encoding="utf-8")
    (legacy_root / "长期记忆.md").write_text("# 长期记忆\n\n中文新页面。\n", encoding="utf-8")
    (legacy_root / "OpenAI.md").write_text("# OpenAI\n\n安全英文专有名词页面。\n", encoding="utf-8")
    (legacy_root / "description.md").write_text(
        "# 知识管理\n\n- [Legacy](legacy.md)\n- [长期记忆](长期记忆.md)\n- [OpenAI](OpenAI.md)\n",
        encoding="utf-8",
    )

    _validate_agent_candidate(
        context,
        baseline=baseline,
        changed_paths={
            legacy_page,
            f"{legacy_directory}/description.md",
            f"{legacy_directory}/长期记忆.md",
            f"{legacy_directory}/OpenAI.md",
        },
        require_single_h1=True,
    )


def test_agent_root_layout_rejects_ordinary_markdown_as_repairable(tmp_path: Path) -> None:
    context = tmp_path / "context"
    context.mkdir()
    (context / "description.md").write_text(
        "# Context\n\n- [Root page](Root page.md)\n",
        encoding="utf-8",
    )
    (context / "Root page.md").write_text("# Root page\n\nContent.\n", encoding="utf-8")

    with pytest.raises(BaseError) as raised:
        _validate_agent_candidate(
            context,
            baseline={},
            changed_paths={"description.md", "Root page.md"},
            require_description=True,
            require_single_h1=True,
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR
    assert "root" in str(raised.value).casefold()


def test_agent_description_coverage_rejects_unlisted_page_as_repairable(tmp_path: Path) -> None:
    context = tmp_path / "context"
    topic = context / "主动上下文"
    topic.mkdir(parents=True)
    (context / "description.md").write_text(
        "# Context\n\n- [主动上下文](主动上下文/description.md)\n",
        encoding="utf-8",
    )
    (topic / "description.md").write_text("# 主动上下文\n", encoding="utf-8")
    (topic / "目录治理.md").write_text("# 目录治理\n\n正文。\n", encoding="utf-8")

    with pytest.raises(BaseError) as raised:
        _validate_agent_candidate(
            context,
            baseline={},
            changed_paths={
                "description.md",
                "主动上下文/description.md",
                "主动上下文/目录治理.md",
            },
            require_description=True,
            require_single_h1=True,
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR
    assert "coverage" in str(raised.value).casefold()


def _managed_agent_candidate_fixture(
    tmp_path: Path,
) -> tuple[Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], str, str]:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(source_root, locator="file:///sources/managed-one.md")
    second_source_id = _write_atomic_source(source_root, locator="file:///sources/managed-two.md")
    managed_link = _source_link(
        page_relative="旧主题/来源页.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
        label="原子来源",
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [旧主题](旧主题/description.md)\n",
            "旧主题/description.md": "# 旧主题\n\n- [来源页](来源页.md)\n- [关联页](关联页.md)\n",
            "旧主题/来源页.md": (
                f"# 来源页\n\n<!-- personal-context-managed-source: {source_id} -->\n\n{managed_link}\n"
            ),
            "旧主题/关联页.md": "# 关联页\n\n[来源页](来源页.md)\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_managed_pages = {
        managed_id: path.relative_to(final_context_root).as_posix()
        for managed_id, path in context_pipeline._managed_pages_by_source(final_context_root).items()
    }
    sandbox = tmp_path / "sandbox"
    _prepare_agent_candidate(final_context_root, sandbox)
    return (
        sandbox / "context",
        final_context_root,
        source_root,
        baseline,
        baseline_managed_pages,
        source_id,
        second_source_id,
    )


def test_agent_managed_source_marker_can_move_with_page_and_updated_links(tmp_path: Path) -> None:
    (
        candidate,
        final_context_root,
        source_root,
        baseline,
        baseline_managed_pages,
        source_id,
        _second_source_id,
    ) = _managed_agent_candidate_fixture(tmp_path)
    old_page = candidate / "旧主题" / "来源页.md"
    new_directory = candidate / "新主题"
    new_directory.mkdir()
    new_page = new_directory / "来源页.md"
    old_page.replace(new_page)
    source_link = _source_link(
        page_relative="新主题/来源页.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    new_page.write_text(
        "# 来源页\n\n"
        f"<!-- personal-context-managed-source: {source_id} -->\n\n"
        f"{source_link}\n\n"
        "[关联页](../旧主题/关联页.md)\n",
        encoding="utf-8",
    )
    (candidate / "旧主题" / "关联页.md").write_text(
        "# 关联页\n\n[来源页](../新主题/来源页.md)\n",
        encoding="utf-8",
    )
    (candidate / "旧主题" / "description.md").write_text(
        "# 旧主题\n\n- [关联页](关联页.md)\n",
        encoding="utf-8",
    )
    (new_directory / "description.md").write_text(
        "# 新主题\n\n- [来源页](来源页.md)\n",
        encoding="utf-8",
    )
    (candidate / "description.md").write_text(
        "# Context\n\n- [旧主题](旧主题/description.md)\n- [新主题](新主题/description.md)\n",
        encoding="utf-8",
    )

    _validate_agent_candidate(
        candidate,
        baseline=baseline,
        changed_paths=context_pipeline._changed_context_paths(candidate, baseline),
        baseline_root=final_context_root,
        final_context_root=final_context_root,
        source_root=source_root,
        baseline_managed_pages_by_source=baseline_managed_pages,
        require_description=True,
        require_single_h1=True,
    )
    context_pipeline._validate_reference_graph(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        alias_targets={},
        repairable=True,
    )
    inputs = candidate.parent / "inputs"
    inputs.mkdir()
    assert (
        context_pipeline._validate_filesystem_agent_result(
            "done",
            candidate.parent,
            {},
            context_baseline=baseline,
            materialized_baseline=None,
            inputs_baseline={},
            baseline_root=final_context_root,
            baseline_path_by_candidate=None,
            final_context_root=final_context_root,
            source_root=source_root,
            alias_targets={},
            deleted_source_ids=set(),
            baseline_managed_pages_by_source=baseline_managed_pages,
        )
        == []
    )


def test_agent_candidate_tracks_unmanaged_aggregate_move_by_stable_page_identity(tmp_path: Path) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/retrieval.md",
        title="BM25 检索实践",
    )
    source_link = _source_link(
        page_relative="主题甲/检索综合.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
        label="检索来源",
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": "# 主题甲\n\n- [检索综合](检索综合.md)\n- [保留页](保留页.md)\n",
            "主题甲/检索综合.md": f"# 检索综合\n\nBM25 与向量召回的综合说明。\n\n{source_link}\n",
            "主题甲/保留页.md": f"# 保留页\n\n主题甲的稳定内容。\n\n{source_link}\n",
            "主题乙/description.md": "# 主题乙\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    sandbox = tmp_path / "sandbox-aggregate-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    moved = candidate / "主题乙" / "检索综合.md"
    (candidate / "主题甲" / "检索综合.md").replace(moved)
    moved.write_text(
        "# 检索综合\n\nBM25 与向量召回的综合说明。\n\n"
        + _source_link(
            page_relative="主题乙/检索综合.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="检索来源",
        )
        + "\n",
        encoding="utf-8",
    )
    (candidate / "主题甲" / "description.md").write_text(
        "# 主题甲\n\n- [保留页](保留页.md)\n",
        encoding="utf-8",
    )
    (candidate / "主题乙" / "description.md").write_text(
        "# 主题乙\n\n- [检索综合](检索综合.md)\n",
        encoding="utf-8",
    )
    (sandbox / "inputs").mkdir()

    assert (
        context_pipeline._validate_filesystem_agent_result(
            "done",
            sandbox,
            {},
            context_baseline=baseline,
            materialized_baseline=None,
            inputs_baseline={},
            baseline_root=final_context_root,
            baseline_path_by_candidate=None,
            final_context_root=final_context_root,
            source_root=source_root,
            alias_targets={},
            deleted_source_ids=set(),
            baseline_managed_pages_by_source={},
            baseline_partition_path_by_identity=baseline_paths_by_identity,
        )
        == []
    )

    pending_page = candidate / "待整理" / "本地来源" / "2026年08月" / "检索综合.md"
    pending_page.parent.mkdir(parents=True)
    moved.replace(pending_page)
    with pytest.raises(BaseError, match="normal_page_in_fallback"):
        context_pipeline._validate_context_partition_integrity(
            candidate,
            source_root=source_root,
            baseline_root=final_context_root,
            baseline_path_by_identity=baseline_paths_by_identity,
            alias_targets={},
            repairable=True,
        )


def test_agent_candidate_allows_complete_normal_directory_move_but_partition_gate_rejects_pending(
    tmp_path: Path,
) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/directory-move.md",
        title="目录移动来源",
    )

    def source_link(page_relative: str) -> str:
        return _source_link(
            page_relative=page_relative,
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="原子来源",
        )

    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [旧父级](旧父级/description.md)\n- [新父级](新父级/description.md)\n",
            "旧父级/description.md": "# 旧父级\n\n- [稳定页](稳定页.md)\n- [检索主题](检索主题/description.md)\n",
            "旧父级/稳定页.md": f"# 稳定页\n\n旧父级保留内容。\n\n{source_link('旧父级/稳定页.md')}\n",
            "旧父级/检索主题/description.md": "# 检索主题\n\n- [来源页](来源页.md)\n",
            "旧父级/检索主题/来源页.md": (
                "# BM25 检索来源\n\n"
                f"<!-- personal-context-managed-source: {source_id} -->\n\n"
                f"{source_link('旧父级/检索主题/来源页.md')}\n"
            ),
            "新父级/description.md": "# 新父级\n\n- [稳定页](稳定页.md)\n",
            "新父级/稳定页.md": f"# 稳定页\n\n新父级保留内容。\n\n{source_link('新父级/稳定页.md')}\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_managed_pages = {
        managed_id: page.relative_to(final_context_root).as_posix()
        for managed_id, page in context_pipeline._managed_pages_by_source(final_context_root).items()
    }
    sandbox = tmp_path / "sandbox-directory-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    moved_directory = candidate / "新父级" / "检索主题"
    (candidate / "旧父级" / "检索主题").replace(moved_directory)
    moved_page = moved_directory / "来源页.md"
    moved_page.write_text(
        "# BM25 检索来源\n\n"
        f"<!-- personal-context-managed-source: {source_id} -->\n\n"
        f"{source_link('新父级/检索主题/来源页.md')}\n",
        encoding="utf-8",
    )
    (candidate / "旧父级" / "description.md").write_text(
        "# 旧父级\n\n- [稳定页](稳定页.md)\n",
        encoding="utf-8",
    )
    (candidate / "新父级" / "description.md").write_text(
        "# 新父级\n\n- [稳定页](稳定页.md)\n- [检索主题](检索主题/description.md)\n",
        encoding="utf-8",
    )
    (sandbox / "inputs").mkdir()

    assert (
        context_pipeline._validate_filesystem_agent_result(
            "done",
            sandbox,
            {},
            context_baseline=baseline,
            materialized_baseline=None,
            inputs_baseline={},
            baseline_root=final_context_root,
            baseline_path_by_candidate=None,
            final_context_root=final_context_root,
            source_root=source_root,
            alias_targets={},
            deleted_source_ids=set(),
            baseline_managed_pages_by_source=baseline_managed_pages,
            baseline_partition_path_by_identity=baseline_paths_by_identity,
        )
        == []
    )

    pending_directory = candidate / "待整理" / "本地来源" / "2026年08月" / "检索主题"
    pending_directory.parent.mkdir(parents=True)
    moved_directory.replace(pending_directory)
    with pytest.raises(BaseError, match="normal_page_in_fallback"):
        context_pipeline._validate_context_partition_integrity(
            candidate,
            source_root=source_root,
            baseline_root=final_context_root,
            baseline_path_by_identity=baseline_paths_by_identity,
            alias_targets={},
            repairable=True,
        )


def _recorded_move_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, dict[str, tuple[int, str]], dict[str, str]]:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": "# 主题甲\n\n- [移动页](移动页.md)\n",
            "主题甲/移动页.md": "# 移动页\n\n原始正文。\n",
            "主题乙/description.md": "# 主题乙\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    sandbox = tmp_path / "sandbox-recorded-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    return sandbox / "context", final_context_root, source_root, baseline, baseline_paths_by_identity


def _validate_recorded_move(
    candidate: Path,
    final_context_root: Path,
    source_root: Path,
    baseline: dict[str, tuple[int, str]],
    baseline_paths_by_identity: dict[str, str],
    relocations: dict[str, str] | None,
    *,
    deleted_source_ids: set[str] | None = None,
) -> None:
    _validate_agent_candidate(
        candidate,
        baseline=baseline,
        changed_paths=context_pipeline._changed_context_paths(candidate, baseline),
        baseline_root=final_context_root,
        final_context_root=final_context_root,
        source_root=source_root,
        deleted_source_ids=deleted_source_ids,
        baseline_managed_pages_by_source={},
        baseline_path_by_identity=baseline_paths_by_identity,
        require_description=True,
        require_single_h1=True,
        relocations=relocations,
    )


def test_agent_recorded_move_authorizes_rewritten_page_without_stable_identity(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, baseline_paths_by_identity = _recorded_move_candidate(tmp_path)
    moved = candidate / "主题乙" / "移动页.md"
    (candidate / "主题甲" / "移动页.md").replace(moved)
    moved.write_text("# 移动页\n\n改写后的正文。\n", encoding="utf-8")
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text("# 主题乙\n\n- [移动页](移动页.md)\n", encoding="utf-8")

    with pytest.raises(BaseError, match="not exclusively linked to deleted sources"):
        _validate_recorded_move(
            candidate, final_context_root, source_root, baseline, baseline_paths_by_identity, None,
        )
    _validate_recorded_move(
        candidate, final_context_root, source_root, baseline, baseline_paths_by_identity,
        {"主题甲/移动页.md": "主题乙/移动页.md"},
    )


def test_agent_forged_move_record_does_not_authorize_deleted_page(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, baseline_paths_by_identity = _recorded_move_candidate(tmp_path)
    (candidate / "主题甲" / "移动页.md").unlink()
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n", encoding="utf-8")

    with pytest.raises(BaseError, match="not exclusively linked to deleted sources"):
        _validate_recorded_move(
            candidate, final_context_root, source_root, baseline, baseline_paths_by_identity,
            {"主题甲/移动页.md": "主题乙/移动页.md"},
        )


def test_agent_conflicting_move_records_authorize_neither_page(tmp_path: Path) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": "# 主题甲\n\n- [页一](页一.md)\n- [页二](页二.md)\n",
            "主题甲/页一.md": "# 页一\n\n原始正文一。\n",
            "主题甲/页二.md": "# 页二\n\n原始正文二。\n",
            "主题乙/description.md": "# 主题乙\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    sandbox = tmp_path / "sandbox-conflicting-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "主题甲" / "页一.md").unlink()
    (candidate / "主题甲" / "页二.md").unlink()
    (candidate / "主题乙" / "合并页.md").write_text("# 合并页\n\n合并后的正文。\n", encoding="utf-8")
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text("# 主题乙\n\n- [合并页](合并页.md)\n", encoding="utf-8")

    with pytest.raises(BaseError, match="not exclusively linked to deleted sources"):
        _validate_recorded_move(
            candidate, final_context_root, source_root, baseline, baseline_paths_by_identity,
            {"主题甲/页一.md": "主题乙/合并页.md", "主题甲/页二.md": "主题乙/合并页.md"},
        )


def _sourced_move_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], str, str]:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/one.md", title="来源一")
    second = _write_atomic_source(source_root, locator="file:///sources/two.md", title="来源二")
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": "# 主题甲\n\n- [移动页](移动页.md)\n",
            "主题甲/移动页.md": (
                "# 移动页\n\n原始正文。\n\n"
                + _source_link(
                    page_relative="主题甲/移动页.md",
                    final_context_root=final_context_root,
                    source_root=source_root,
                    source_id=first,
                    label="来源一",
                )
                + "\n"
            ),
            "主题乙/description.md": "# 主题乙\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    sandbox = tmp_path / "sandbox-sourced-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "主题甲" / "移动页.md").replace(candidate / "主题乙" / "移动页.md")
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text(
        "# 主题乙\n\n- [移动页](移动页.md)\n", encoding="utf-8",
    )
    return candidate, final_context_root, source_root, baseline, baseline_paths_by_identity, first, second


def _moved_page_text(final_context_root: Path, source_root: Path, source_ids: list[str]) -> str:
    links = "".join(
        _source_link(
            page_relative="主题乙/移动页.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label=f"来源{index}",
        )
        + "\n"
        for index, source_id in enumerate(source_ids, start=1)
    )
    return f"# 移动页\n\n改写后的正文。\n\n{links}"


def test_agent_recorded_move_rejects_rewritten_page_that_drops_its_original_source(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, identities, _first, second = _sourced_move_candidate(
        tmp_path
    )
    (candidate / "主题乙" / "移动页.md").write_text(
        _moved_page_text(final_context_root, source_root, [second]), encoding="utf-8",
    )

    with pytest.raises(BaseError, match="lost the sources") as raised:
        _validate_recorded_move(
            candidate, final_context_root, source_root, baseline, identities,
            {"主题甲/移动页.md": "主题乙/移动页.md"},
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("move_sources_lost", "主题甲/移动页.md")


def test_agent_recorded_move_accepts_rewritten_page_that_keeps_and_adds_sources(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, identities, first, second = _sourced_move_candidate(
        tmp_path
    )
    (candidate / "主题乙" / "移动页.md").write_text(
        _moved_page_text(final_context_root, source_root, [first, second]), encoding="utf-8",
    )

    _validate_recorded_move(
        candidate, final_context_root, source_root, baseline, identities,
        {"主题甲/移动页.md": "主题乙/移动页.md"},
    )


def test_agent_recorded_move_accepts_an_original_source_that_was_deleted(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, identities, first, second = _sourced_move_candidate(
        tmp_path
    )
    (candidate / "主题乙" / "移动页.md").write_text(
        _moved_page_text(final_context_root, source_root, [second]), encoding="utf-8",
    )

    _validate_recorded_move(
        candidate, final_context_root, source_root, baseline, identities,
        {"主题甲/移动页.md": "主题乙/移动页.md"},
        deleted_source_ids={first},
    )


def _merged_description_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], str, str, dict[str, str]]:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/alpha.md", title="甲来源")
    second = _write_atomic_source(source_root, locator="file:///sources/beta.md", title="乙来源")
    alpha_link = _source_link(
        page_relative="主题甲/description.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=first,
        label="甲来源",
    )
    beta_link = _source_link(
        page_relative="主题乙/description.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=second,
        label="乙来源",
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": f"# 主题甲\n\n甲目录说明正文。\n\n- [页一](页一.md)\n\n{alpha_link}\n",
            "主题甲/页一.md": f"# 页一\n\n甲页原始正文。\n\n{alpha_link}\n",
            "主题乙/description.md": f"# 主题乙\n\n乙目录说明正文。\n\n- [页二](页二.md)\n\n{beta_link}\n",
            "主题乙/页二.md": f"# 页二\n\n乙页原始正文。\n\n{beta_link}\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    sandbox = tmp_path / "sandbox-merged-description"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "主题丙").mkdir()
    (candidate / "主题丙" / "页一.md").write_text(f"# 页一\n\n甲页修订正文。\n\n{alpha_link}\n", encoding="utf-8")
    (candidate / "主题丙" / "页二.md").write_text(f"# 页二\n\n乙页修订正文。\n\n{beta_link}\n", encoding="utf-8")
    for relative in ("主题甲/description.md", "主题甲/页一.md", "主题乙/description.md", "主题乙/页二.md"):
        (candidate / relative).unlink()
    (candidate / "主题甲").rmdir()
    (candidate / "主题乙").rmdir()
    (candidate / "description.md").write_text(
        "# Context\n\n- [主题丙](主题丙/description.md)\n", encoding="utf-8",
    )
    relocations = {
        "主题甲/页一.md": "主题丙/页一.md",
        "主题乙/页二.md": "主题丙/页二.md",
        "主题甲/description.md": "主题丙/description.md",
        "主题乙/description.md": "主题丙/description.md",
    }
    return (
        candidate, final_context_root, source_root, baseline, baseline_paths_by_identity,
        alpha_link, beta_link, relocations,
    )


def test_agent_merged_description_must_keep_every_original_description(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, identities, alpha_link, beta_link, relocations = (
        _merged_description_candidate(tmp_path)
    )
    (candidate / "主题丙" / "description.md").write_text(
        f"# 主题丙\n\n甲目录说明正文。\n\n- [页一](页一.md)\n\n{alpha_link}\n"
        f"\n乙目录说明正文。\n\n- [页二](页二.md)\n\n{beta_link}\n",
        encoding="utf-8",
    )

    _validate_recorded_move(candidate, final_context_root, source_root, baseline, identities, relocations)


def test_agent_merged_description_that_drops_one_original_is_rejected(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, identities, alpha_link, _beta_link, relocations = (
        _merged_description_candidate(tmp_path)
    )
    (candidate / "主题丙" / "description.md").write_text(
        f"# 主题丙\n\n甲目录说明正文。\n\n- [页一](页一.md)\n\n{alpha_link}\n",
        encoding="utf-8",
    )

    with pytest.raises(BaseError, match="removed a description.md") as raised:
        _validate_recorded_move(candidate, final_context_root, source_root, baseline, identities, relocations)
    diagnostic = raised.value.details["organization_diagnostic"]
    assert diagnostic["reason"] == "description_missing"


def test_agent_move_records_conflicting_only_by_letter_case_authorize_neither_page(tmp_path: Path) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": "# 主题甲\n\n- [页一](页一.md)\n- [页二](页二.md)\n",
            "主题甲/页一.md": "# 页一\n\n原始正文一。\n",
            "主题甲/页二.md": "# 页二\n\n原始正文二。\n",
            "主题乙/description.md": "# 主题乙\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    sandbox = tmp_path / "sandbox-casefold-conflict"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "主题甲" / "页一.md").unlink()
    (candidate / "主题甲" / "页二.md").unlink()
    (candidate / "主题乙" / "页一.MD").write_text("# 页一\n\n合并后的正文二。\n", encoding="utf-8")
    (candidate / "主题乙" / "页一.md").write_text("# 页一\n\n合并后的正文一。\n", encoding="utf-8")
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text("# 主题乙\n\n- [页一](页一.md)\n", encoding="utf-8")
    relocations = {"主题甲/页一.md": "主题乙/页一.md", "主题甲/页二.md": "主题乙/页一.MD"}

    proven, unusable = context_pipeline._agent_move_evidence(candidate, relocations)
    assert proven == {}
    assert unusable == relocations
    with pytest.raises(BaseError, match="not exclusively linked to deleted sources"):
        _validate_recorded_move(
            candidate, final_context_root, source_root, baseline, baseline_paths_by_identity, relocations,
        )


def _snapshot_baseline_root(tmp_path: Path, final_context_root: Path, name: str) -> Path:
    """Copy Context into the real run baseline location, outside every sandbox."""

    snapshot_root = tmp_path / "state" / f"context-baseline-{name}"
    context_pipeline._copy_tree(final_context_root, snapshot_root)
    return snapshot_root


def _validate_snapshot_move(
    candidate: Path,
    final_context_root: Path,
    source_root: Path,
    baseline: dict[str, tuple[int, str]],
    baseline_paths_by_identity: dict[str, str],
    relocations: dict[str, str] | None,
    baseline_root: Path,
    *,
    deleted_source_ids: set[str] | None = None,
) -> None:
    _validate_agent_candidate(
        candidate,
        baseline=baseline,
        changed_paths=context_pipeline._changed_context_paths(candidate, baseline),
        baseline_root=baseline_root,
        final_context_root=final_context_root,
        source_root=source_root,
        deleted_source_ids=deleted_source_ids,
        baseline_managed_pages_by_source={},
        baseline_path_by_identity=baseline_paths_by_identity,
        require_description=True,
        require_single_h1=True,
        relocations=relocations,
    )


def _snapshot_sourced_move_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], str, str]:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/one.md", title="来源一")
    second = _write_atomic_source(source_root, locator="file:///sources/two.md", title="来源二")
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": "# 主题甲\n\n- [移动页](移动页.md)\n- [伙伴页](伙伴页.md)\n",
            "主题甲/移动页.md": (
                "# 移动页\n\n原始正文。\n\n"
                + _source_link(
                    page_relative="主题甲/移动页.md",
                    final_context_root=final_context_root,
                    source_root=source_root,
                    source_id=first,
                    label="来源一",
                )
                + "\n\n- [伙伴页](伙伴页.md)\n"
            ),
            "主题甲/伙伴页.md": (
                "# 伙伴页\n\n伙伴正文。\n\n"
                + _source_link(
                    page_relative="主题甲/伙伴页.md",
                    final_context_root=final_context_root,
                    source_root=source_root,
                    source_id=second,
                    label="来源二",
                )
                + "\n"
            ),
            "主题乙/description.md": "# 主题乙\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_root = _snapshot_baseline_root(tmp_path, final_context_root, "snapshot-move")
    sandbox = tmp_path / "sandbox-snapshot-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "主题甲" / "移动页.md").replace(candidate / "主题乙" / "移动页.md")
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n\n- [伙伴页](伙伴页.md)\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text("# 主题乙\n\n- [移动页](移动页.md)\n", encoding="utf-8")
    return (
        candidate, final_context_root, source_root, baseline_root, baseline, baseline_paths_by_identity, first, second,
    )


def test_agent_move_reads_original_sources_through_the_trusted_state_snapshot(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, first, _second,
    ) = _snapshot_sourced_move_candidate(tmp_path)
    moved_link = _source_link(
        page_relative="主题乙/移动页.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=first,
        label="来源一",
    )
    (candidate / "主题乙" / "移动页.md").write_text(
        f"# 移动页\n\n改写后的正文。\n\n{moved_link}\n\n- [伙伴页](../主题甲/伙伴页.md)\n",
        encoding="utf-8",
    )

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities,
        {"主题甲/移动页.md": "主题乙/移动页.md"}, baseline_root,
    )


def test_agent_move_from_the_trusted_state_snapshot_rejects_a_lost_source(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, _first, _second,
    ) = _snapshot_sourced_move_candidate(tmp_path)
    (candidate / "主题乙" / "移动页.md").write_text(
        "# 移动页\n\n改写后的正文。\n\n- [伙伴页](../主题甲/伙伴页.md)\n", encoding="utf-8",
    )

    with pytest.raises(BaseError, match="lost the sources") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities,
            {"主题甲/移动页.md": "主题乙/移动页.md"}, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("move_sources_lost", "主题甲/移动页.md")


def _reused_original_path_page(
    final_context_root: Path, source_root: Path, source_id: str,
) -> str:
    return (
        "# 新页\n\n新页正文。\n\n"
        + _source_link(
            page_relative="主题甲/移动页.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="来源二",
        )
        + "\n"
    )


def test_agent_recorded_move_is_verified_when_a_new_page_reuses_the_original_path(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, identities, _first, second = _sourced_move_candidate(tmp_path)
    (candidate / "主题乙" / "移动页.md").write_text(
        _moved_page_text(final_context_root, source_root, [second]), encoding="utf-8",
    )
    (candidate / "主题甲" / "移动页.md").write_text(
        _reused_original_path_page(final_context_root, source_root, second), encoding="utf-8",
    )
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n\n- [移动页](移动页.md)\n", encoding="utf-8")

    with pytest.raises(BaseError, match="lost the sources") as raised:
        _validate_recorded_move(
            candidate, final_context_root, source_root, baseline, identities,
            {"主题甲/移动页.md": "主题乙/移动页.md"},
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("move_sources_lost", "主题甲/移动页.md")


def test_agent_recorded_move_accepts_a_new_page_reusing_the_original_path(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, baseline, identities, first, second = _sourced_move_candidate(tmp_path)
    (candidate / "主题乙" / "移动页.md").write_text(
        _moved_page_text(final_context_root, source_root, [first, second]), encoding="utf-8",
    )
    (candidate / "主题甲" / "移动页.md").write_text(
        _reused_original_path_page(final_context_root, source_root, second), encoding="utf-8",
    )
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n\n- [移动页](移动页.md)\n", encoding="utf-8")

    _validate_recorded_move(
        candidate, final_context_root, source_root, baseline, identities,
        {"主题甲/移动页.md": "主题乙/移动页.md"},
    )


def _single_description_move_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], str]:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/one.md", title="来源一")
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": (
                "# 主题甲\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n\n"
                + _source_link(
                    page_relative="主题甲/description.md",
                    final_context_root=final_context_root,
                    source_root=source_root,
                    source_id=first,
                    label="来源一",
                )
                + "\n"
            ),
            "主题甲/页一.md": "# 页一\n\n甲页原始正文。\n",
            "主题乙/description.md": "# 主题乙\n\n乙目录说明正文。\n\n- [子目录](子目录/description.md)\n",
            "主题乙/子目录/description.md": "# 子目录\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_root = _snapshot_baseline_root(tmp_path, final_context_root, "single-description-move")
    sandbox = tmp_path / "sandbox-single-description-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "description.md").write_text("# Context\n\n- [主题乙](主题乙/description.md)\n", encoding="utf-8")
    for relative in ("主题甲/description.md", "主题甲/页一.md"):
        (candidate / relative).unlink()
    (candidate / "主题甲").rmdir()
    return candidate, final_context_root, source_root, baseline_root, baseline, baseline_paths_by_identity, first


def test_agent_single_description_move_must_keep_the_original_body(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, first,
    ) = _single_description_move_candidate(tmp_path)
    (candidate / "主题乙" / "页一.md").write_text("# 页一\n\n甲页修订正文。\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text(
        "# 主题乙\n\n乙目录说明正文。\n\n- [子目录](子目录/description.md)\n\n- [页一](页一.md)\n\n"
        + _source_link(
            page_relative="主题乙/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=first,
            label="来源一",
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(BaseError, match="lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities,
            {"主题甲/description.md": "主题乙/description.md", "主题甲/页一.md": "主题乙/页一.md"},
            baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", "主题甲/description.md")


def test_agent_single_description_move_accepts_a_rewritten_page_link(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, first,
    ) = _single_description_move_candidate(tmp_path)
    (candidate / "主题乙" / "子目录" / "页一.md").write_text("# 页一\n\n甲页修订正文。\n", encoding="utf-8")
    (candidate / "主题乙" / "子目录" / "description.md").write_text("# 子目录\n\n- [页一](页一.md)\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text(
        "# 主题乙\n\n乙目录说明正文。\n\n甲目录独有说明正文。\n\n- [页一](子目录/页一.md)\n\n"
        + _source_link(
            page_relative="主题乙/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=first,
            label="来源一",
        )
        + "\n\n- [子目录](子目录/description.md)\n",
        encoding="utf-8",
    )

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities,
        {"主题甲/description.md": "主题乙/description.md", "主题甲/页一.md": "主题乙/子目录/页一.md"},
        baseline_root,
    )


def test_agent_single_description_move_accepts_a_rebased_source_link(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, first,
    ) = _single_description_move_candidate(tmp_path)
    (candidate / "主题乙" / "子目录" / "页一.md").write_text("# 页一\n\n甲页修订正文。\n", encoding="utf-8")
    (candidate / "主题乙" / "子目录" / "description.md").write_text(
        "# 子目录\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n\n"
        + _source_link(
            page_relative="主题乙/子目录/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=first,
            label="来源一",
        )
        + "\n",
        encoding="utf-8",
    )

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities,
        {"主题甲/description.md": "主题乙/子目录/description.md", "主题甲/页一.md": "主题乙/子目录/页一.md"},
        baseline_root,
    )


def _code_example_description_body(
    *,
    page_relative: str,
    final_context_root: Path,
    source_root: Path,
    source_id: str,
) -> str:
    """One description body that keeps code examples next to real Context links."""

    return (
        "<!--\n`-->`\n\n"
        "子目录独有说明正文。\n\n"
        "- [页一](页一.md?ref=甲#原始章节)\n\n"
        "```md\n- [围栏示例](../示例页.md)\n```\n\n"
        "~~~md\n- [波浪围栏示例](../示例页.md)\n~~~\n\n"
        "```python\nif ok:\n    run()\n```\n\n"
        "    if ok:\n\n        run()\n\n"
        "行内示例 `- [行内示例](../示例页.md)` 必须逐字保留。\n\n"
        "- [甲示例页](../示例页.md#跨目录章节)\n\n"
        "primary: [甲示例页](../示例页.md)\n\n"
        "- [带提示](页一.md \"甲独有提示\")\n\n"
        "- ![图示](页一.md \"图独有提示\")\n\n"
        + _source_link(
            page_relative=page_relative,
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="来源一",
        )
        + "\n"
    )


def _code_example_description_move_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], dict[str, str], str]:
    """Move one description whose code examples resolve to other pages after the move."""

    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/one.md", title="来源一")
    baseline_body = _code_example_description_body(
        page_relative="主题甲/子目录/description.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=first,
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": "# 主题甲\n\n- [示例页](示例页.md)\n- [子目录](子目录/description.md)\n",
            "主题甲/示例页.md": "# 示例页\n\n甲示例页正文。\n",
            "主题甲/子目录/description.md": f"# 子目录\n\n{baseline_body}",
            "主题甲/子目录/页一.md": "# 页一\n\n页一原始正文。\n",
            "主题乙/description.md": "# 主题乙\n\n- [示例页](示例页.md)\n",
            "主题乙/示例页.md": "# 示例页\n\n乙示例页正文。\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_root = _snapshot_baseline_root(tmp_path, final_context_root, "code-example-description-move")
    sandbox = tmp_path / "sandbox-code-example-description-move"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "主题甲" / "description.md").write_text("# 主题甲\n\n- [示例页](示例页.md)\n", encoding="utf-8")
    (candidate / "主题乙" / "description.md").write_text(
        "# 主题乙\n\n- [示例页](示例页.md)\n- [子目录](子目录/description.md)\n", encoding="utf-8",
    )
    (candidate / "主题乙" / "子目录").mkdir()
    (candidate / "主题乙" / "子目录" / "页一.md").write_text("# 页一\n\n页一修订正文。\n", encoding="utf-8")
    (candidate / "主题甲" / "子目录" / "description.md").unlink()
    (candidate / "主题甲" / "子目录" / "页一.md").unlink()
    (candidate / "主题甲" / "子目录").rmdir()
    relocations = {
        "主题甲/子目录/description.md": "主题乙/子目录/description.md",
        "主题甲/子目录/页一.md": "主题乙/子目录/页一.md",
    }
    return (
        candidate, final_context_root, source_root, baseline_root, baseline, baseline_paths_by_identity,
        relocations, baseline_body,
    )


def _rewritten_moved_description(
    baseline_body: str,
    *,
    final_context_root: Path,
    source_root: Path,
    relocations: Mapping[str, str],
) -> str:
    """Render one moved description exactly as the real link rewriter leaves it."""

    return context_pipeline._rewrite_context_markdown_links(
        baseline_body,
        context_root=final_context_root,
        source_root=source_root,
        old_page_relative="主题甲/子目录/description.md",
        new_page_relative="主题乙/子目录/description.md",
        mapping=relocations,
    )


def test_agent_description_move_keeps_code_examples_verbatim(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations, baseline_body,
    ) = _code_example_description_move_candidate(tmp_path)
    rewritten = _rewritten_moved_description(
        baseline_body, final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert "- [围栏示例](../示例页.md)" in rewritten
    assert "- [波浪围栏示例](../示例页.md)" in rewritten
    assert "`- [行内示例](../示例页.md)`" in rewritten
    assert "    if ok:\n\n        run()" in rewritten
    assert "- [页一](页一.md?ref=甲#原始章节)" in rewritten
    assert "- [甲示例页](../../主题甲/示例页.md#跨目录章节)" in rewritten
    (candidate / "主题乙" / "子目录" / "description.md").write_text(f"# 子目录\n\n{rewritten}", encoding="utf-8")

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
    )


def test_agent_description_move_accepts_text_added_around_the_original_body(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations, baseline_body,
    ) = _code_example_description_move_candidate(tmp_path)
    rewritten = _rewritten_moved_description(
        baseline_body, final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    (candidate / "主题乙" / "子目录" / "description.md").write_text(
        f"# 子目录\n\n新增前言。\n\n{rewritten}\n新增后记。\n", encoding="utf-8",
    )

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
    )


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("子目录独有说明正文。", "```md\n子目录独有说明正文。\n```"),
        (
            "行内示例 `- [行内示例](../示例页.md)` 必须逐字保留。",
            "```md\n行内示例 `- [行内示例](../示例页.md)` 必须逐字保留。\n```",
        ),
    ],
    ids=["unique-text-only-inside-a-code-example", "inline-code-line-only-inside-a-code-example"],
)
def test_agent_description_move_rejects_unique_text_that_only_survives_inside_a_code_example(
    tmp_path: Path, original: str, replacement: str,
) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations, baseline_body,
    ) = _code_example_description_move_candidate(tmp_path)
    rewritten = _rewritten_moved_description(
        baseline_body, final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert original in rewritten
    (candidate / "主题乙" / "子目录" / "description.md").write_text(
        f"# 子目录\n\n{rewritten.replace(original, replacement, 1)}", encoding="utf-8",
    )

    with pytest.raises(BaseError, match="lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", "主题甲/子目录/description.md")


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("- [页一](页一.md?ref=甲#原始章节)", "- [页一](页一.md?ref=甲#其他章节)"),
        ("- [页一](页一.md?ref=甲#原始章节)", "- [页一](页一.md?ref=乙#原始章节)"),
        ("- [甲示例页](../../主题甲/示例页.md#跨目录章节)", "- [甲示例页](context:主题甲/示例页.md#跨目录章节)"),
        ("- [页一](页一.md?ref=甲#原始章节)", "- [页一](../示例页.md?ref=甲#原始章节)"),
    ],
    ids=["changed-fragment", "changed-query", "pseudo-uri", "retargeted-page"],
)
def test_agent_description_move_rejects_a_changed_real_link(
    tmp_path: Path, original: str, replacement: str,
) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations, baseline_body,
    ) = _code_example_description_move_candidate(tmp_path)
    rewritten = _rewritten_moved_description(
        baseline_body, final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert original in rewritten
    candidate_body = rewritten.replace(original, replacement, 1)
    assert candidate_body != rewritten
    (candidate / "主题乙" / "子目录" / "description.md").write_text(
        f"# 子目录\n\n{candidate_body}", encoding="utf-8",
    )

    with pytest.raises(BaseError, match="lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", "主题甲/子目录/description.md")


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("- [带提示](页一.md \"甲独有提示\")", "- [带提示](页一.md)"),
        ("- [带提示](页一.md \"甲独有提示\")", "- [带提示](页一.md \"其他提示\")"),
        ("- ![图示](页一.md \"图独有提示\")", "- ![图示](页一.md)"),
        ("- ![图示](页一.md \"图独有提示\")", "- ![图示](页一.md \"其他提示\")"),
        ("- ![图示](页一.md \"图独有提示\")", "- [图示](页一.md \"图独有提示\")"),
    ],
    ids=["dropped-title", "changed-title", "dropped-image-title", "changed-image-title", "image-turned-into-link"],
)
def test_agent_description_move_rejects_a_link_title_that_is_not_preserved(
    tmp_path: Path, original: str, replacement: str,
) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations, baseline_body,
    ) = _code_example_description_move_candidate(tmp_path)
    rewritten = _rewritten_moved_description(
        baseline_body, final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert original in rewritten
    candidate_body = rewritten.replace(original, replacement, 1)
    assert candidate_body != rewritten
    (candidate / "主题乙" / "子目录" / "description.md").write_text(
        f"# 子目录\n\n{candidate_body}", encoding="utf-8",
    )

    with pytest.raises(BaseError, match="lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", "主题甲/子目录/description.md")


def _merged_code_example_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], dict[str, str], str, str]:
    """Merge two descriptions whose bodies keep code examples next to real links."""

    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/alpha.md", title="甲来源")
    second = _write_atomic_source(source_root, locator="file:///sources/beta.md", title="乙来源")
    alpha_body = (
        "<!--\n`-->`\n\n"
        "甲目录独有说明正文。\n\n"
        "- [页一](页一.md#甲章节)\n\n"
        "```md\n- [围栏示例](../description.md)\n```\n\n"
        "```python\nif ok:\n    run()\n```\n\n"
        "    if ok:\n\n        run()\n\n"
        + _source_link(
            page_relative="主题甲/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=first,
            label="甲来源",
        )
        + "\n"
    )
    beta_body = (
        "乙目录独有说明正文。\n\n"
        "- [页二](页二.md#乙章节)\n\n"
        "行内示例 `- [行内示例](../description.md)` 逐字保留。\n\n"
        "primary: [页二](页二.md)\n\n"
        + _source_link(
            page_relative="主题乙/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=second,
            label="乙来源",
        )
        + "\n"
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": (
                "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n"
                "- [主题丙](主题丙/description.md)\n"
            ),
            "主题甲/description.md": f"# 主题甲\n\n{alpha_body}",
            "主题甲/页一.md": "# 页一\n\n甲页原始正文。\n",
            "主题乙/description.md": f"# 主题乙\n\n{beta_body}",
            "主题乙/页二.md": "# 页二\n\n乙页原始正文。\n",
            "主题丙/description.md": "# 主题丙\n\n丙目录说明正文。\n\n- [示例页](示例页.md)\n",
            "主题丙/示例页.md": "# 示例页\n\n丙示例页正文。\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_root = _snapshot_baseline_root(tmp_path, final_context_root, "merged-code-example")
    sandbox = tmp_path / "sandbox-merged-code-example"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "description.md").write_text("# Context\n\n- [主题丙](主题丙/description.md)\n", encoding="utf-8")
    (candidate / "主题丙" / "页一.md").write_text("# 页一\n\n甲页修订正文。\n", encoding="utf-8")
    (candidate / "主题丙" / "页二.md").write_text("# 页二\n\n乙页修订正文。\n", encoding="utf-8")
    for relative in ("主题甲/description.md", "主题甲/页一.md", "主题乙/description.md", "主题乙/页二.md"):
        (candidate / relative).unlink()
    (candidate / "主题甲").rmdir()
    (candidate / "主题乙").rmdir()
    relocations = {
        "主题甲/页一.md": "主题丙/页一.md",
        "主题乙/页二.md": "主题丙/页二.md",
        "主题甲/description.md": "主题丙/description.md",
        "主题乙/description.md": "主题丙/description.md",
    }
    return (
        candidate, final_context_root, source_root, baseline_root, baseline, baseline_paths_by_identity,
        relocations, alpha_body, beta_body,
    )


def _merged_code_example_description(
    alpha_body: str,
    beta_body: str,
    *,
    final_context_root: Path,
    source_root: Path,
    relocations: Mapping[str, str],
) -> str:
    """Render the merged description exactly as the real link rewriter leaves it."""

    return (
        "# 主题丙\n\n丙目录说明正文。\n\n- [示例页](示例页.md)\n\n"
        + context_pipeline._rewrite_context_markdown_links(
            alpha_body,
            context_root=final_context_root,
            source_root=source_root,
            old_page_relative="主题甲/description.md",
            new_page_relative="主题丙/description.md",
            mapping=relocations,
        )
        + "\n"
        + context_pipeline._rewrite_context_markdown_links(
            beta_body,
            context_root=final_context_root,
            source_root=source_root,
            old_page_relative="主题乙/description.md",
            new_page_relative="主题丙/description.md",
            mapping=relocations,
        )
    )


def test_agent_merged_description_keeps_code_examples_of_every_original(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _merged_code_example_candidate(tmp_path)
    merged = _merged_code_example_description(
        alpha_body, beta_body,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert "- [围栏示例](../description.md)" in merged
    assert "`- [行内示例](../description.md)`" in merged
    (candidate / "主题丙" / "description.md").write_text(merged, encoding="utf-8")

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
    )


def test_agent_merged_description_rejects_a_changed_real_link(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _merged_code_example_candidate(tmp_path)
    merged = _merged_code_example_description(
        alpha_body, beta_body,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    original = "- [页一](页一.md#甲章节)"
    assert original in merged
    (candidate / "主题丙" / "description.md").write_text(
        merged.replace(original, "- [页一](页一.md#其他章节)", 1), encoding="utf-8",
    )

    with pytest.raises(BaseError, match="removed a description.md") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert diagnostic["reason"] == "description_missing"


def _self_link_alpha_body(
    *,
    final_context_root: Path,
    source_root: Path,
    source_id: str,
    extra: str = "",
) -> str:
    """One description body whose links include two that become self-links in the target."""

    return (
        "甲目录独有说明正文。\n\n"
        "- [页一](页一.md)\n"
        "- [页二](../主题乙/页二.md)\n"
        "- [主题乙](../主题乙/description.md)\n"
        "- [](../主题乙/description.md)\n"
        "- [带提示](页一.md \"甲独有提示\")\n"
        "- ![图示](页一.md \"图独有提示\")\n"
        "- ![自链图示](../主题乙/description.md)\n"
        "- [外部规范](https://example.test/spec)\n\n"
        "```md\n- [围栏示例](页一.md)\n```\n\n"
        + extra
        + _source_link(
            page_relative="主题甲/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="甲来源",
        )
        + "\n"
    )


def _self_link_beta_body(
    *,
    final_context_root: Path,
    source_root: Path,
    source_id: str,
) -> str:
    return (
        "乙目录独有说明正文。\n\n"
        "- [页二](页二.md)\n\n"
        + _source_link(
            page_relative="主题乙/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="乙来源",
        )
        + "\n"
    )


def _self_link_page_body(
    *,
    page_relative: str,
    title: str,
    body: str,
    final_context_root: Path,
    source_root: Path,
    source_id: str,
) -> str:
    return (
        f"# {title}\n\n{body}\n\n"
        + _source_link(
            page_relative=page_relative,
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label=f"{title}来源",
        )
        + "\n"
    )


def _self_link_description_candidate(
    tmp_path: Path,
    *,
    merged: bool,
    alpha_extra: str = "",
) -> tuple[Path, Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], dict[str, str], str, str]:
    """Move one description whose links fold into its target, alone or into a shared description."""

    name = "merged" if merged else "single"
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/alpha.md", title="甲来源")
    second = _write_atomic_source(source_root, locator="file:///sources/beta.md", title="乙来源")
    third = _write_atomic_source(source_root, locator="file:///sources/gamma.md", title="丙来源")
    alpha_body = _self_link_alpha_body(
        final_context_root=final_context_root, source_root=source_root, source_id=first, extra=alpha_extra,
    )
    beta_body = _self_link_beta_body(
        final_context_root=final_context_root, source_root=source_root, source_id=second,
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": (
                "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n"
                "- [主题丙](主题丙/description.md)\n"
            ),
            "主题甲/description.md": f"# 主题甲\n\n{alpha_body}",
            "主题甲/页一.md": _self_link_page_body(
                page_relative="主题甲/页一.md", title="页一", body="甲页原始正文。",
                final_context_root=final_context_root, source_root=source_root, source_id=first,
            ),
            "主题乙/description.md": f"# 主题乙\n\n{beta_body}",
            "主题乙/页二.md": _self_link_page_body(
                page_relative="主题乙/页二.md", title="页二", body="乙页原始正文。",
                final_context_root=final_context_root, source_root=source_root, source_id=second,
            ),
            "主题丙/description.md": "# 主题丙\n\n丙目录说明正文。\n\n- [示例页](示例页.md)\n",
            "主题丙/示例页.md": _self_link_page_body(
                page_relative="主题丙/示例页.md", title="示例页", body="丙示例页正文。",
                final_context_root=final_context_root, source_root=source_root, source_id=third,
            ),
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_root = _snapshot_baseline_root(tmp_path, final_context_root, f"self-link-{name}")
    sandbox = tmp_path / f"sandbox-self-link-{name}"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    if merged:
        (candidate / "description.md").write_text(
            "# Context\n\n- [主题丙](主题丙/description.md)\n", encoding="utf-8",
        )
        (candidate / "主题丙" / "页一.md").write_text(
            _self_link_page_body(
                page_relative="主题丙/页一.md", title="页一", body="甲页修订正文。",
                final_context_root=final_context_root, source_root=source_root, source_id=first,
            ),
            encoding="utf-8",
        )
        (candidate / "主题丙" / "页二.md").write_text(
            _self_link_page_body(
                page_relative="主题丙/页二.md", title="页二", body="乙页修订正文。",
                final_context_root=final_context_root, source_root=source_root, source_id=second,
            ),
            encoding="utf-8",
        )
        for relative in ("主题甲/description.md", "主题甲/页一.md", "主题乙/description.md", "主题乙/页二.md"):
            (candidate / relative).unlink()
        (candidate / "主题甲").rmdir()
        (candidate / "主题乙").rmdir()
        relocations = {
            "主题甲/页一.md": "主题丙/页一.md",
            "主题乙/页二.md": "主题丙/页二.md",
            "主题甲/description.md": "主题丙/description.md",
            "主题乙/description.md": "主题丙/description.md",
        }
    else:
        (candidate / "description.md").write_text(
            "# Context\n\n- [主题乙](主题乙/description.md)\n- [主题丙](主题丙/description.md)\n", encoding="utf-8",
        )
        (candidate / "主题乙" / "页一.md").write_text(
            _self_link_page_body(
                page_relative="主题乙/页一.md", title="页一", body="甲页修订正文。",
                final_context_root=final_context_root, source_root=source_root, source_id=first,
            ),
            encoding="utf-8",
        )
        for relative in ("主题甲/description.md", "主题甲/页一.md"):
            (candidate / relative).unlink()
        (candidate / "主题甲").rmdir()
        relocations = {
            "主题甲/页一.md": "主题乙/页一.md",
            "主题甲/description.md": "主题乙/description.md",
        }
    return (
        candidate, final_context_root, source_root, baseline_root, baseline, baseline_paths_by_identity,
        relocations, alpha_body, beta_body,
    )


def _self_link_target_body(
    alpha_body: str,
    beta_body: str,
    *,
    merged: bool,
    final_context_root: Path,
    source_root: Path,
    relocations: Mapping[str, str],
) -> str:
    """Render the target description exactly as the real link rewriter leaves it."""

    new_page_relative = "主题丙/description.md" if merged else "主题乙/description.md"
    head = "# 主题丙\n\n丙目录说明正文。\n\n- [示例页](示例页.md)\n\n" if merged else "# 主题乙\n\n"
    return (
        head
        + context_pipeline._rewrite_context_markdown_links(
            alpha_body,
            context_root=final_context_root,
            source_root=source_root,
            old_page_relative="主题甲/description.md",
            new_page_relative=new_page_relative,
            mapping=relocations,
        )
        + "\n"
        + context_pipeline._rewrite_context_markdown_links(
            beta_body,
            context_root=final_context_root,
            source_root=source_root,
            old_page_relative="主题乙/description.md",
            new_page_relative=new_page_relative,
            mapping=relocations,
        )
    )


def _self_link_target_relative(*, merged: bool) -> str:
    return "主题丙/description.md" if merged else "主题乙/description.md"


def _assert_merged_sources_survive(
    candidate: Path, baseline_root: Path, final_context_root: Path, source_root: Path,
) -> None:
    """Keep a merged rejection on the body proof instead of a source that went missing."""

    for original in ("主题甲/description.md", "主题乙/description.md"):
        assert context_pipeline._agent_move_keeps_sources(
            baseline_root=baseline_root, context_root=candidate,
            final_context_root=final_context_root, source_root=source_root,
            original_relative=original, target="主题丙/description.md",
        )


@pytest.mark.parametrize("merged", [False, True], ids=["into-existing-description", "into-shared-description"])
def test_agent_description_move_accepts_the_rewritten_self_link_fold(tmp_path: Path, merged: bool) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _self_link_description_candidate(tmp_path, merged=merged)
    body = _self_link_target_body(
        alpha_body, beta_body, merged=merged,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert "- [主题乙](../主题乙/description.md)" not in body
    assert "- 主题乙\n- 主题乙\n" in body
    assert "- ![自链图示](description.md)" in body
    (candidate / _self_link_target_relative(merged=merged)).write_text(body, encoding="utf-8")

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
    )
    context_pipeline._validate_reference_graph(
        candidate, final_context_root=final_context_root, source_root=source_root,
        alias_targets={}, repairable=False,
    )


def test_agent_description_move_cannot_keep_a_self_link_in_its_target(tmp_path: Path) -> None:
    """The reference graph forbids the self-link the rewriter folds away."""

    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _self_link_description_candidate(tmp_path, merged=True)
    body = _self_link_target_body(
        alpha_body, beta_body, merged=True,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    page = candidate / "主题丙" / "description.md"
    page.write_text(body, encoding="utf-8")
    context_pipeline._validate_reference_graph(
        candidate, final_context_root=final_context_root, source_root=source_root,
        alias_targets={}, repairable=False,
    )
    page.write_text(
        body.replace("- 主题乙\n- 主题乙", "- [主题乙](description.md)\n- 主题乙", 1), encoding="utf-8",
    )

    with pytest.raises(BaseError, match="contains a self-reference"):
        context_pipeline._validate_reference_graph(
            candidate, final_context_root=final_context_root, source_root=source_root,
            alias_targets={}, repairable=False,
        )


@pytest.mark.parametrize("merged", [False, True], ids=["into-existing-description", "into-shared-description"])
@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("- [页二](页二.md)", "- "),
        ("- [外部规范](https://example.test/spec)", "- 外部规范"),
        ("- [带提示](页一.md \"甲独有提示\")", "- [带提示](页一.md)"),
        ("- [带提示](页一.md \"甲独有提示\")", "- [带提示](页一.md \"其他提示\")"),
        ("- ![图示](页一.md \"图独有提示\")", "- ![图示](页一.md)"),
        ("- ![自链图示](description.md)", "- 自链图示"),
        ("- 主题乙\n- 主题乙", "- 主题丙\n- 主题乙"),
        ("- [围栏示例](页一.md)", "- 围栏示例"),
    ],
    ids=[
        "dropped-page-link", "dropped-external-link", "dropped-title", "changed-title",
        "dropped-image-title", "dropped-image-link", "changed-folded-label", "changed-code-example",
    ],
)
def test_agent_description_move_rejects_a_body_that_drops_unique_link_semantics(
    tmp_path: Path, merged: bool, original: str, replacement: str,
) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _self_link_description_candidate(tmp_path, merged=merged)
    body = _self_link_target_body(
        alpha_body, beta_body, merged=merged,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert original in body
    candidate_body = body.replace(original, replacement, 1)
    assert candidate_body != body
    (candidate / _self_link_target_relative(merged=merged)).write_text(candidate_body, encoding="utf-8")
    if merged:
        _assert_merged_sources_survive(candidate, baseline_root, final_context_root, source_root)

    with pytest.raises(BaseError, match="removed a description.md" if merged else "lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    if merged:
        assert diagnostic["reason"] == "description_missing"
    else:
        assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", "主题甲/description.md")


@pytest.mark.parametrize("merged", [False, True], ids=["into-existing-description", "into-shared-description"])
@pytest.mark.parametrize(
    ("alpha_extra", "folded"),
    [
        ("- [主题乙章节](../主题乙/description.md#乙章节)\n\n", "- 主题乙章节\n"),
        ("- [主题乙提示](../主题乙/description.md \"乙独有提示\")\n\n", "- 主题乙提示\n"),
    ],
    ids=["folded-fragment", "folded-title"],
)
def test_agent_description_move_rejects_a_self_link_fold_that_drops_a_suffix_or_title(
    tmp_path: Path, merged: bool, alpha_extra: str, folded: str,
) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _self_link_description_candidate(tmp_path, merged=merged, alpha_extra=alpha_extra)
    body = _self_link_target_body(
        alpha_body, beta_body, merged=merged,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert alpha_extra not in body
    assert folded in body
    (candidate / _self_link_target_relative(merged=merged)).write_text(body, encoding="utf-8")
    if merged:
        _assert_merged_sources_survive(candidate, baseline_root, final_context_root, source_root)

    with pytest.raises(BaseError, match="removed a description.md" if merged else "lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    if merged:
        assert diagnostic["reason"] == "description_missing"
    else:
        assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", "主题甲/description.md")


def test_agent_merged_description_rejects_members_whose_targets_differ_only_by_case(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _self_link_description_candidate(tmp_path, merged=True)
    body = _self_link_target_body(
        alpha_body, beta_body, merged=True,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    (candidate / "主题丙" / "description.md").write_text(body, encoding="utf-8")
    conflicting = {**relocations, "主题乙/description.md": "主题丙/DESCRIPTION.md"}

    with pytest.raises(BaseError, match="removed a description.md") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, conflicting, baseline_root,
        )
    assert raised.value.details["organization_diagnostic"]["reason"] == "description_missing"


def _existing_target_description_body(
    *,
    page_relative: str,
    final_context_root: Path,
    source_root: Path,
    source_id: str,
) -> str:
    """The description that already lives at the path one merge lands on."""

    return (
        "<!--\n`-->`\n\n"
        "乙目录独有说明正文。\n\n"
        "- [页二](页二.md?ref=乙#乙章节)\n\n"
        '- [带提示](页二.md "乙独有提示")\n\n'
        '- ![图示](页二.md "乙图独有提示")\n\n'
        "- [外部规范](https://example.test/beta)\n\n"
        "```md\n- [围栏示例](页二.md)\n```\n\n"
        "```python\nif ok:\n    run()\n```\n\n"
        "    if ok:\n\n        run()\n\n"
        "primary: [页二](页二.md)\n\n"
        + _source_link(
            page_relative=page_relative,
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="乙独有来源",
        )
        + "\n"
    )


def _merged_into_existing_alpha_body(
    *,
    final_context_root: Path,
    source_root: Path,
    source_id: str,
) -> str:
    return (
        "甲目录独有说明正文。\n\n"
        "- [页一](页一.md#甲章节)\n\n"
        + _source_link(
            page_relative="主题甲/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
            label="甲来源",
        )
        + "\n"
    )


def _existing_target_merge_candidate(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], dict[str, str], str, str]:
    """Merge one description into the description that already owns the target path."""

    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/alpha.md", title="甲来源")
    second = _write_atomic_source(source_root, locator="file:///sources/beta.md", title="乙页来源")
    third = _write_atomic_source(source_root, locator="file:///sources/gamma.md", title="乙独有来源")
    alpha_body = _merged_into_existing_alpha_body(
        final_context_root=final_context_root, source_root=source_root, source_id=first,
    )
    beta_body = _existing_target_description_body(
        page_relative="主题乙/description.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=third,
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": f"# 主题甲\n\n{alpha_body}",
            "主题甲/页一.md": (
                "# 页一\n\n甲页原始正文。\n\n"
                + _source_link(
                    page_relative="主题甲/页一.md",
                    final_context_root=final_context_root,
                    source_root=source_root,
                    source_id=first,
                    label="甲页来源",
                )
                + "\n"
            ),
            "主题乙/description.md": f"# 主题乙\n\n{beta_body}",
            "主题乙/页二.md": (
                "# 页二\n\n乙页原始正文。\n\n"
                + _source_link(
                    page_relative="主题乙/页二.md",
                    final_context_root=final_context_root,
                    source_root=source_root,
                    source_id=second,
                    label="乙页来源",
                )
                + "\n"
            ),
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_root = _snapshot_baseline_root(tmp_path, final_context_root, "existing-target-merge")
    sandbox = tmp_path / "sandbox-existing-target-merge"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "description.md").write_text("# Context\n\n- [主题乙](主题乙/description.md)\n", encoding="utf-8")
    (candidate / "主题乙" / "页一.md").write_text(
        "# 页一\n\n甲页修订正文。\n\n"
        + _source_link(
            page_relative="主题乙/页一.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=first,
            label="甲页来源",
        )
        + "\n",
        encoding="utf-8",
    )
    for relative in ("主题甲/description.md", "主题甲/页一.md"):
        (candidate / relative).unlink()
    (candidate / "主题甲").rmdir()
    relocations = {
        "主题甲/description.md": "主题乙/description.md",
        "主题甲/页一.md": "主题乙/页一.md",
    }
    return (
        candidate, final_context_root, source_root, baseline_root, baseline, baseline_paths_by_identity,
        relocations, alpha_body, beta_body,
    )


def _existing_target_merged_description(
    alpha_body: str,
    beta_body: str,
    *,
    final_context_root: Path,
    source_root: Path,
    relocations: Mapping[str, str],
) -> str:
    """Render the existing target description exactly as the real link rewriter leaves it."""

    return (
        f"# 主题乙\n\n{beta_body}\n"
        + context_pipeline._rewrite_context_markdown_links(
            alpha_body,
            context_root=final_context_root,
            source_root=source_root,
            old_page_relative="主题甲/description.md",
            new_page_relative="主题乙/description.md",
            mapping=relocations,
        )
    )


def test_agent_description_merge_into_existing_target_keeps_both_originals(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _existing_target_merge_candidate(tmp_path)
    (candidate / "主题乙" / "description.md").write_text(
        _existing_target_merged_description(
            alpha_body, beta_body,
            final_context_root=final_context_root, source_root=source_root, relocations=relocations,
        ),
        encoding="utf-8",
    )

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
    )


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("乙目录独有说明正文。", "乙目录说明正文。"),
        ("乙目录独有说明正文。", "```md\n乙目录独有说明正文。\n```"),
        ('- [带提示](页二.md "乙独有提示")', "- [带提示](页二.md)"),
        ('- [带提示](页二.md "乙独有提示")', '- [带提示](页二.md "其他提示")'),
        ("- [页二](页二.md?ref=乙#乙章节)", "- [页二](页二.md?ref=乙#其他章节)"),
        ("- [页二](页二.md?ref=乙#乙章节)", "- [页二](页二.md?ref=甲#乙章节)"),
        ('- ![图示](页二.md "乙图独有提示")', '- ![图示](页二.md "其他提示")'),
        ("- [外部规范](https://example.test/beta)", "- 外部规范"),
        ("- [围栏示例](页二.md)", "- 围栏示例"),
    ],
    ids=[
        "changed-unique-text", "unique-text-only-inside-a-code-example", "dropped-title", "changed-title",
        "changed-fragment", "changed-query", "changed-image-title", "dropped-external-link", "changed-code-example",
    ],
)
def test_agent_description_merge_into_existing_target_rejects_a_lost_target_body(
    tmp_path: Path, original: str, replacement: str,
) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _existing_target_merge_candidate(tmp_path)
    merged = _existing_target_merged_description(
        alpha_body, beta_body,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    assert original in merged
    candidate_body = merged.replace(original, replacement, 1)
    assert candidate_body != merged
    (candidate / "主题乙" / "description.md").write_text(candidate_body, encoding="utf-8")

    with pytest.raises(BaseError, match="lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", "主题乙/description.md")


def test_agent_description_merge_into_existing_target_rejects_a_lost_target_source(tmp_path: Path) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _existing_target_merge_candidate(tmp_path)
    merged = _existing_target_merged_description(
        alpha_body, beta_body,
        final_context_root=final_context_root, source_root=source_root, relocations=relocations,
    )
    source_line = next(line for line in merged.splitlines() if "乙独有来源" in line)
    assert source_line.startswith("[乙独有来源](")
    (candidate / "主题乙" / "description.md").write_text(
        merged.replace(f"{source_line}\n", "", 1), encoding="utf-8",
    )

    with pytest.raises(BaseError, match="lost the sources of its original page") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("move_sources_lost", "主题乙/description.md")


def _description_block_boundary_candidate(
    tmp_path: Path, family: str,
) -> tuple[Path, Path, Path, Path, dict[str, tuple[int, str]], dict[str, str], dict[str, str], str, str]:
    """Return one target description rendered by the real rewriter for each merge shape."""

    if family == "single":
        (
            candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
            baseline_body,
        ) = _code_example_description_move_candidate(tmp_path)
        body = _rewritten_moved_description(
            baseline_body, final_context_root=final_context_root, source_root=source_root, relocations=relocations,
        )
        return (
            candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
            "主题乙/子目录/description.md", f"# 子目录\n\n{body}",
        )
    if family == "existing-target":
        (
            candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
            alpha_body, beta_body,
        ) = _existing_target_merge_candidate(tmp_path)
        return (
            candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
            "主题乙/description.md",
            _existing_target_merged_description(
                alpha_body, beta_body,
                final_context_root=final_context_root, source_root=source_root, relocations=relocations,
            ),
        )
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        alpha_body, beta_body,
    ) = _merged_code_example_candidate(tmp_path)
    return (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        "主题丙/description.md",
        _merged_code_example_description(
            alpha_body, beta_body,
            final_context_root=final_context_root, source_root=source_root, relocations=relocations,
        ),
    )


_DESCRIPTION_BLOCK_BOUNDARY_FAMILIES = {
    "single": {
        "text": "子目录独有说明正文。",
        "field": "primary: [甲示例页](../../主题甲/示例页.md)",
        "other": "[页一](页一.md)",
    },
    "existing-target": {
        "text": "乙目录独有说明正文。",
        "field": "primary: [页二](页二.md)",
        "other": "[页一](页一.md)",
    },
    "shared-target": {
        "text": "甲目录独有说明正文。",
        "field": "primary: [页二](页二.md)",
        "other": "[页一](页一.md)",
    },
}


def _description_block_boundary_replacement(family: str, case: str) -> tuple[str, str]:
    """Return one snippet of the rendered body and the candidate text that replaces it."""

    originals = _DESCRIPTION_BLOCK_BOUNDARY_FAMILIES[family]
    if case == "split-code-example":
        return (
            "```python\nif ok:\n    run()\n```",
            "```python\nif ok:\n    pass\n```\n\n```python\n    run()\n```",
        )
    if case == "field-link-moved-to-another-field":
        field = originals["field"]
        return (field, f"primary: {originals['other']}\nhistory: {field.removeprefix('primary: ')}")
    if case == "field-link-split-by-an-inserted-link":
        field = originals["field"]
        return (field, f"primary: {originals['other']} {field.removeprefix('primary: ')}")
    if case == "text-only-inside-an-external-link":
        return (originals["text"], f"[{originals['text']}](https://example.test/spec)")
    if case == "split-indented-code":
        return (
            "    if ok:\n\n        run()",
            "    if ok:\n        pass\n\n    # unrelated\n        run()",
        )
    if case == "indented-code-without-its-blank-line":
        return ("    if ok:\n\n        run()", "    if ok:\n        run()")
    if case == "text-hidden-in-a-comment":
        return (originals["text"], f"<!-- {originals['text']} -->")
    if case == "field-hidden-in-a-comment":
        return (originals["field"], f"<!--\n{originals['field']}\n-->")
    if case == "text-hidden-in-a-comment-after-a-backticked-comment-end":
        return (originals["text"], f"<!--\n{originals['text']}\n`-->`")
    return (originals["text"], f"背景：{originals['text']}补充说明。")


@pytest.mark.parametrize("family", ["single", "existing-target", "shared-target"])
@pytest.mark.parametrize(
    "case",
    [
        "split-code-example",
        "split-indented-code",
        "indented-code-without-its-blank-line",
        "field-link-moved-to-another-field",
        "field-link-split-by-an-inserted-link",
        "text-only-inside-an-external-link",
        "text-hidden-in-a-comment",
        "field-hidden-in-a-comment",
        "text-hidden-in-a-comment-after-a-backticked-comment-end",
    ],
)
def test_agent_description_rejects_a_block_that_only_survives_in_pieces(
    tmp_path: Path, family: str, case: str,
) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        target_relative, body,
    ) = _description_block_boundary_candidate(tmp_path, family)
    original, replacement = _description_block_boundary_replacement(family, case)
    assert body.count(original) == 1
    (candidate / target_relative).write_text(body.replace(original, replacement, 1), encoding="utf-8")

    if family == "shared-target":
        with pytest.raises(BaseError, match="removed a description.md") as raised:
            _validate_snapshot_move(
                candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
            )
        assert raised.value.details["organization_diagnostic"]["reason"] == "description_missing"
        return
    expected_path = "主题甲/子目录/description.md" if family == "single" else "主题乙/description.md"
    with pytest.raises(BaseError, match="lost the body of its original description") as raised:
        _validate_snapshot_move(
            candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
        )
    diagnostic = raised.value.details["organization_diagnostic"]
    assert (diagnostic["reason"], diagnostic["path"]) == ("description_body_lost", expected_path)


@pytest.mark.parametrize("family", ["single", "existing-target", "shared-target"])
def test_agent_description_accepts_text_added_around_an_original_line(tmp_path: Path, family: str) -> None:
    (
        candidate, final_context_root, source_root, baseline_root, baseline, identities, relocations,
        target_relative, body,
    ) = _description_block_boundary_candidate(tmp_path, family)
    original, replacement = _description_block_boundary_replacement(family, "text-with-added-context")
    assert body.count(original) == 1
    (candidate / target_relative).write_text(body.replace(original, replacement, 1), encoding="utf-8")

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, identities, relocations, baseline_root,
    )


def _description_proof_items(tmp_path: Path, body: str) -> list[tuple[str, ...]] | None:
    context_root = tmp_path / "proof-context"
    source_root = tmp_path / "proof-source-meta"
    context_root.mkdir(exist_ok=True)
    source_root.mkdir(exist_ok=True)
    return context_pipeline._description_body_items(
        body,
        page_relative="主题甲/description.md",
        context_root=context_root,
        final_context_root=context_root,
        source_root=source_root,
    )


@pytest.mark.parametrize(
    ("original", "candidate", "kept"),
    [
        ("    if ok:\n\n        run()\n", "    if ok:\n\n        run()\n", True),
        ("    if ok:\n\n        run()\n", "    if ok:\n        pass\n\n    # unrelated\n        run()\n", False),
        ("    if ok:\n\n        run()\n", "    if ok:\n        run()\n", False),
        ("    if ok:\n\n        run()\n", "    if ok:\n\n        pass()\n", False),
        ("\tif ok:\n\n\t\trun()\n", "\tif ok:\n\n\t\trun()\n", True),
        ("- 条目\n\n    [A](https://example.test/a)\n", "- 条目\n\n    [A](https://example.test/a)\n", True),
        ("```md\n<!-- 注释字面量 -->\n```\n", "```md\n<!-- 注释字面量 -->\n```\n", True),
        ("```md\n<!-- 注释字面量 -->\n```\n", "```md\n```\n", False),
        ("```md\nUnique body.\n```\n", "<!-- Unique body. -->\n", False),
        ("<!-- 甲独有备注 -->\n", "<!-- 甲独有备注 -->\n", True),
        ("<!-- 甲独有备注 -->\n", "\n", False),
        ("Unique body.\n", "<!-- Unique body. -->\n", False),
        (
            "Unique body.\n\nprimary: [A](https://example.test/a)\n",
            "<!--\nUnique body.\n\nprimary: [A](https://example.test/a)\n-->\n",
            False,
        ),
        (
            "<!--\n`-->`\nUnique body.\n\nprimary: [A](https://example.test/a)\n",
            "<!--\n`-->`\nUnique body.\n\nprimary: [A](https://example.test/a)\n",
            True,
        ),
        (
            "<!--\n`-->`\nUnique body.\n\nprimary: [A](https://example.test/a)\n",
            "<!--\n`-->`\n<!--\nUnique body.\n\nprimary: [A](https://example.test/a)\n-->\n",
            False,
        ),
        (
            "<!--\n```\n-->\nVisible paragraph.\n",
            "<!--\n```\n-->\nVisible paragraph.\n",
            True,
        ),
        (
            "<!--\n```\n-->\nVisible paragraph.\n",
            "<!--\n```\n-->\n<!-- Visible paragraph. -->\n",
            False,
        ),
        ("<!-- note --> visible tail\n", "<!-- note --> visible tail\n", True),
        ("<!-- note --> visible tail\n", "<!-- note -->\n", False),
        (
            "primary: [A](https://example.test/a) `code` <!-- hidden -->\n",
            "primary: [A](https://example.test/a) `code` <!-- hidden -->\n",
            True,
        ),
        (
            "primary: [A](https://example.test/a) `code` <!-- hidden -->\n",
            "primary: [A](https://example.test/a) `other` <!-- hidden -->\n",
            False,
        ),
    ],
    ids=[
        "indented-code-kept",
        "indented-code-split-into-two-blocks",
        "indented-code-loses-its-blank-line",
        "indented-code-changed",
        "tab-indented-code-kept",
        "list-continuation-stays-prose",
        "code-literal-comment-kept",
        "code-literal-comment-removed",
        "code-example-replaced-by-a-comment",
        "original-comment-kept",
        "original-comment-removed",
        "visible-text-hidden-in-an-inline-comment",
        "visible-text-and-link-hidden-in-a-block-comment",
        "backticked-comment-end-kept",
        "visible-body-hidden-after-a-backticked-comment-end",
        "fence-marker-inside-a-comment-kept",
        "visible-paragraph-hidden-after-a-comment-fence-marker",
        "visible-text-after-a-comment-kept",
        "visible-text-after-a-comment-removed",
        "mixed-typed-items-kept",
        "mixed-typed-items-changed",
    ],
)
def test_description_proof_separates_code_blocks_from_hidden_comments(
    tmp_path: Path, original: str, candidate: str, kept: bool,
) -> None:
    before = _description_proof_items(tmp_path, original)
    after = _description_proof_items(tmp_path, candidate)

    assert context_pipeline._description_items_contain(after, before) is kept


def test_description_proof_does_not_rescan_a_long_shared_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = context_pipeline._description_item_kept

    def counting(candidate: tuple[str, ...], item: tuple[str, ...]) -> bool:
        nonlocal calls
        calls += 1
        return original(candidate, item)

    monkeypatch.setattr(context_pipeline, "_description_item_kept", counting)
    for lines in (100, 200, 400):
        before = _description_proof_items(tmp_path, "a\n" * lines + "b\n")
        after = _description_proof_items(tmp_path, "a\n" * (2 * lines))
        calls = 0

        assert context_pipeline._description_items_contain(after, before) is False
        assert calls <= 4


def test_description_proof_does_not_rescan_repeated_structure_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = context_pipeline._description_item_kept

    def counting(candidate: tuple[str, ...], item: tuple[str, ...]) -> bool:
        nonlocal calls
        calls += 1
        return original(candidate, item)

    monkeypatch.setattr(context_pipeline, "_description_item_kept", counting)
    for lines in (100, 200, 400):
        before = _description_proof_items(
            tmp_path, "[A](https://example.test/a)\n" * lines + "[B](https://example.test/b)\n",
        )
        after = _description_proof_items(tmp_path, "[A](https://example.test/a)\n" * (2 * lines))
        calls = 0

        assert context_pipeline._description_items_contain(after, before) is False
        assert calls <= 4


def test_description_proof_does_not_compare_every_distinct_structure_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = context_pipeline._description_item_kept

    def counting(candidate: tuple[str, ...], item: tuple[str, ...]) -> bool:
        nonlocal calls
        calls += 1
        return original(candidate, item)

    monkeypatch.setattr(context_pipeline, "_description_item_kept", counting)
    for lines in (100, 200, 400):
        before = _description_proof_items(
            tmp_path, "".join(f"[A{index}](https://example.test/a{index})\n" for index in range(lines)),
        )
        after = _description_proof_items(
            tmp_path, "".join(f"[B{index}](https://example.test/b{index})\n" for index in range(2 * lines)),
        )
        calls = 0

        assert context_pipeline._description_items_contain(after, before) is False
        assert calls <= lines + 1


class _CountedRanges:
    def __init__(self, items: list[tuple[int, int, str]]) -> None:
        self._items = list(items)
        self.accesses = 0

    def __iter__(self):
        for item in self._items:
            self.accesses += 1
            yield item

    def __len__(self) -> int:
        return len(self._items)

    def __getitem__(self, index: int) -> tuple[int, int, str]:
        self.accesses += 1
        return self._items[index]


def test_description_proof_reads_each_comment_range_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_ranges = context_pipeline._markdown_protected_ranges
    parses = 0
    parsed: list[_CountedRanges] = []
    scanned: list[int] = []

    def counting_ranges(markdown: str) -> _CountedRanges:
        nonlocal parses
        parses += 1
        counted = _CountedRanges(original_ranges(markdown))
        parsed.append(counted)
        return counted

    for name in ("_description_offset_hidden", "_description_comment_parts"):
        helper = getattr(context_pipeline, name, None)
        if helper is None:
            continue

        def counting_helper(*args, _helper=helper):
            counted = _CountedRanges(args[-1])
            result = _helper(*args[:-1], counted)
            scanned.append(counted.accesses)
            return result

        monkeypatch.setattr(context_pipeline, name, counting_helper)

    monkeypatch.setattr(context_pipeline, "_markdown_protected_ranges", counting_ranges)
    for comments in (100, 200, 400):
        hidden = "<!-- c -->" * comments
        visible = "\n\n可见正文。"
        parsed.clear()
        scanned.clear()
        parses = 0
        items = _description_proof_items(tmp_path, hidden + visible)

        assert items == [("text:hidden", hidden), ("text", visible)]
        assert parses == 1
        assert sum(counted.accesses for counted in parsed) + sum(scanned) <= 2 * comments + 2


def test_description_proof_joins_a_long_run_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    joined: list[int] = []
    original = context_pipeline._description_join_parts

    def counting(parts: list[str]) -> str:
        joined.append(sum(len(part) for part in parts))
        return original(parts)

    monkeypatch.setattr(context_pipeline, "_description_join_parts", counting)
    for comments in (100, 200, 400):
        hidden = "<!-- c -->" * comments
        visible = "\n\n可见正文。"
        joined.clear()
        items = _description_proof_items(tmp_path, hidden + visible)

        assert items == [("text:hidden", hidden), ("text", visible)]
        assert joined == [len(hidden), len(visible)]


@pytest.mark.parametrize(
    ("block", "wanted", "start", "expected"),
    [
        (["A", "B", "A", "B"], ["A", "B"], 0, 0),
        (["A", "A", "B"], ["A", "B"], 0, 1),
        (["A", "B", "A", "B"], ["A", "B"], 2, 2),
        (["A", "B"], ["A", "B"], 1, None),
        (["A", "A", "A"], ["A"], 2, 2),
        (["A", "B", "A", "B", "C"], ["A", "B", "C"], 0, 2),
        (["A", "B", "C"], ["C", "A"], 0, None),
        ([], ["A"], 0, None),
        (["A"], ["A", "B"], 0, None),
    ],
    ids=[
        "first-window",
        "overlapping-fallback",
        "non-zero-start",
        "start-past-the-only-window",
        "repeated-single-item",
        "mixed-prefix-then-suffix",
        "reordered-items",
        "empty-block",
        "wanted-longer-than-block",
    ],
)
def test_description_block_window_matches_plain_tokens(
    block: list[str], wanted: list[str], start: int, expected: int | None,
) -> None:
    items = [(token,) for token in block]
    wanted_items = [(token,) for token in wanted]

    assert context_pipeline._description_block_window(items, wanted_items, start) == expected


_WINDOW_TEXT = ("text", "乙目录独有说明正文。")
_WINDOW_LINK = ("link", "甲", "context", "甲.md", "", "")
_WINDOW_INLINE = ("inline", "`code`")
_WINDOW_CODE = ("code", "```\nrun()\n```")
_WINDOW_RAW = ("raw", "[A](https://example.test/a)")


@pytest.mark.parametrize(
    ("block", "wanted", "expected"),
    [
        ([_WINDOW_TEXT], [_WINDOW_TEXT], 0),
        ([("text", "背景：乙目录独有说明正文。补充说明。")], [_WINDOW_TEXT], 0),
        ([("text:hidden", "乙目录独有说明正文。")], [_WINDOW_TEXT], None),
        ([_WINDOW_TEXT], [("text:hidden", "乙目录独有说明正文。")], None),
        ([_WINDOW_LINK, _WINDOW_TEXT], [_WINDOW_LINK, _WINDOW_TEXT], 0),
        ([_WINDOW_LINK, _WINDOW_INLINE, _WINDOW_TEXT], [_WINDOW_LINK, _WINDOW_TEXT], None),
        ([_WINDOW_LINK, _WINDOW_INLINE, _WINDOW_TEXT], [_WINDOW_INLINE, _WINDOW_TEXT], 1),
        ([_WINDOW_CODE, _WINDOW_TEXT], [_WINDOW_CODE], 0),
        ([_WINDOW_RAW, _WINDOW_TEXT], [_WINDOW_RAW], 0),
        ([("text", "甲"), ("text", "乙"), ("text", "丙")], [("text", "甲"), ("text", "丙")], None),
    ],
    ids=[
        "identical-text",
        "text-with-added-context",
        "hidden-candidate-never-proves-visible-text",
        "visible-candidate-never-proves-hidden-text",
        "link-and-text",
        "structure-item-cannot-be-skipped",
        "window-starts-after-the-structure-item",
        "code-item",
        "raw-item",
        "text-substring-does-not-cross-a-token",
    ],
)
def test_description_block_window_keeps_typed_predicates(
    block: list[tuple[str, ...]], wanted: list[tuple[str, ...]], expected: int | None,
) -> None:
    assert context_pipeline._description_block_window(block, wanted, 0) == expected


def test_agent_description_chain_does_not_require_the_vacated_target_body(tmp_path: Path) -> None:
    """A description that moved on is proven at its final identity, not at its vacated path."""

    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    first = _write_atomic_source(source_root, locator="file:///sources/alpha.md", title="甲来源")
    second = _write_atomic_source(source_root, locator="file:///sources/beta.md", title="乙来源")
    alpha_body = (
        "甲目录独有说明正文。\n\n"
        + _source_link(
            page_relative="主题甲/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=first,
            label="甲来源",
        )
        + "\n"
    )
    beta_body = (
        "乙目录独有说明正文。\n\n"
        + _source_link(
            page_relative="主题乙/description.md",
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=second,
            label="乙来源",
        )
        + "\n"
    )
    _write_context_pages(
        final_context_root,
        {
            "description.md": "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
            "主题甲/description.md": f"# 主题甲\n\n{alpha_body}",
            "主题乙/description.md": f"# 主题乙\n\n{beta_body}",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    baseline_paths_by_identity = context_pipeline._context_page_paths_by_identity(final_context_root)
    baseline_root = _snapshot_baseline_root(tmp_path, final_context_root, "description-chain")
    sandbox = tmp_path / "sandbox-description-chain"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    relocations = {
        "主题甲/description.md": "主题乙/description.md",
        "主题乙/description.md": "主题丙/description.md",
    }
    (candidate / "description.md").write_text(
        "# Context\n\n- [主题乙](主题乙/description.md)\n- [主题丙](主题丙/description.md)\n", encoding="utf-8",
    )
    (candidate / "主题甲" / "description.md").unlink()
    (candidate / "主题甲").rmdir()
    (candidate / "主题乙" / "description.md").write_text(
        "# 主题乙\n\n"
        + context_pipeline._rewrite_context_markdown_links(
            alpha_body,
            context_root=final_context_root,
            source_root=source_root,
            old_page_relative="主题甲/description.md",
            new_page_relative="主题乙/description.md",
            mapping=relocations,
        ),
        encoding="utf-8",
    )
    (candidate / "主题丙").mkdir()
    (candidate / "主题丙" / "description.md").write_text(
        "# 主题丙\n\n"
        + context_pipeline._rewrite_context_markdown_links(
            beta_body,
            context_root=final_context_root,
            source_root=source_root,
            old_page_relative="主题乙/description.md",
            new_page_relative="主题丙/description.md",
            mapping=relocations,
        ),
        encoding="utf-8",
    )

    _validate_snapshot_move(
        candidate, final_context_root, source_root, baseline, baseline_paths_by_identity, relocations, baseline_root,
    )


def test_baseline_directory_sources_scans_each_directory_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline_root = tmp_path / "baseline"
    context_root = tmp_path / "candidate"
    directories = [f"目录{index:02d}" for index in range(12)]
    pages: dict[str, str] = {"description.md": "# Context\n"}
    for directory in directories:
        pages[f"{directory}/description.md"] = f"# {directory}\n"
        pages[f"{directory}/页一.md"] = f"# 页一\n\n{directory}\n"
        pages[f"{directory}/页二.md"] = f"# 页二\n\n{directory}\n"
    _write_context_pages(baseline_root, pages)
    _write_context_pages(context_root, pages)
    calls: list[str] = []
    original = context_pipeline._parent_relative

    def counting(value: str) -> str:
        calls.append(value)
        return original(value)

    monkeypatch.setattr(context_pipeline, "_parent_relative", counting)
    sources = context_pipeline._baseline_directory_sources(context_root, baseline_root)

    assert sources == {"": "", **{directory: directory for directory in directories}}
    assert len(calls) <= 2 * len(pages) + 2 * (len(directories) + 1)


def test_agent_candidate_keeps_legacy_over_capacity_directory_and_rejects_growth(tmp_path: Path) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_root.mkdir(parents=True)
    pages = {f"历史目录/第{index + 1}页.md": f"# 第{index + 1}页\n\n正文。\n" for index in range(21)}
    links = "\n".join(f"- [第{index + 1}页](第{index + 1}页.md)" for index in range(21))
    pages["description.md"] = "# Context\n\n- [历史目录](历史目录/description.md)\n"
    pages["历史目录/description.md"] = f"# 历史目录\n\n{links}\n"
    _write_context_pages(final_context_root, pages)
    baseline = context_pipeline._snapshot_managed_files(final_context_root)
    sandbox = tmp_path / "sandbox-legacy-capacity"
    _prepare_agent_candidate(final_context_root, sandbox)
    candidate = sandbox / "context"
    (candidate / "历史目录" / "第1页.md").write_text("# 第1页\n\n修订后的正文。\n", encoding="utf-8")

    def validate() -> None:
        _validate_agent_candidate(
            candidate,
            baseline=baseline,
            changed_paths=context_pipeline._changed_context_paths(candidate, baseline),
            baseline_root=final_context_root,
            final_context_root=final_context_root,
            source_root=source_root,
            baseline_managed_pages_by_source={},
            max_pages_per_directory=20,
            max_subdirectories_per_directory=20,
            require_description=True,
            require_single_h1=True,
        )

    validate()
    (candidate / "历史目录" / "第22页.md").write_text("# 第22页\n\n新增正文。\n", encoding="utf-8")
    (candidate / "历史目录" / "description.md").write_text(
        f"# 历史目录\n\n{links}\n- [第22页](第22页.md)\n", encoding="utf-8",
    )
    with pytest.raises(BaseError, match="page capacity") as raised:
        validate()
    diagnostic = raised.value.details["organization_diagnostic"]
    assert diagnostic["stage"] == "candidate_validation"
    assert diagnostic["reason"] == "capacity_worsened"
    assert diagnostic["path"] == "历史目录/description.md"
    assert (diagnostic["baseline"], diagnostic["candidate"], diagnostic["limit"]) == ("21", "22", "20")
    assert diagnostic["impact"] == "candidate_rejected"


def test_capacity_failure_diagnostic_identifies_stage_reason_path_and_impact(tmp_path: Path) -> None:
    baseline_root = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    for root in (baseline_root, candidate):
        _write_context_pages(root, {"description.md": "# Context\n\n- [历史目录](历史目录/description.md)\n"})
        directory = root / "历史目录"
        directory.mkdir()
        (directory / "description.md").write_text("# 历史目录\n\n机密正文 token=abcdef123456\n", encoding="utf-8")
    for index in range(21):
        (baseline_root / "历史目录" / f"第{index + 1}页.md").write_text(f"# 第{index + 1}页\n", encoding="utf-8")
        (candidate / "历史目录" / f"第{index + 1}页.md").write_text(f"# 第{index + 1}页\n", encoding="utf-8")
    (candidate / "历史目录" / "第22页.md").write_text("# 第22页\n", encoding="utf-8")

    with pytest.raises(BaseError, match="page capacity") as raised:
        context_pipeline._validate_context_capacities(
            candidate,
            max_pages_per_directory=20,
            max_subdirectories_per_directory=20,
            baseline_root=baseline_root,
        )
    projected = organization_diagnostic(raised.value, item_ref="PCS", failed_at="run-1")
    # The message stays one exact token: the host localizes by full match.
    assert projected["message"] == "PCS_ORGANIZATION_PUBLICATION_FAILED"
    assert projected["detail"] == {
        "stage": "publication",
        "reason": "capacity_worsened",
        "path": "历史目录/description.md",
        "baseline": "21",
        "candidate": "22",
        "limit": "20",
        "impact": "publication_blocked",
    }
    rendered = repr(projected)
    assert str(tmp_path) not in rendered
    assert "机密正文" not in rendered
    assert "abcdef123456" not in rendered


def test_organization_diagnostic_detail_drops_absolute_and_escaping_paths(tmp_path: Path) -> None:
    for unsafe_path in (str(tmp_path / "历史目录" / "页面.md"), "../历史目录/页面.md", "C:/历史目录/页面.md"):
        assert organization_diagnostic_detail(
            stage="candidate_validation", reason="page_missing", path=unsafe_path, impact="run_failed",
        ) == {"stage": "candidate_validation", "reason": "page_missing", "impact": "run_failed"}


@pytest.mark.parametrize("mode", ["delete", "duplicate", "change", "forge", "malformed"])
def test_agent_managed_source_marker_rejects_identity_changes(tmp_path: Path, mode: str) -> None:
    (
        candidate,
        final_context_root,
        source_root,
        baseline,
        baseline_managed_pages,
        source_id,
        second_source_id,
    ) = _managed_agent_candidate_fixture(tmp_path)
    managed_page = candidate / "旧主题" / "来源页.md"
    original = managed_page.read_text(encoding="utf-8")
    marker = f"<!-- personal-context-managed-source: {source_id} -->"

    if mode == "delete":
        managed_page.write_text(original.replace(marker + "\n\n", ""), encoding="utf-8")
    elif mode == "change":
        managed_page.write_text(original.replace(source_id, second_source_id), encoding="utf-8")
    elif mode == "malformed":
        managed_page.write_text(
            original.replace(marker, "<!-- personal-context-managed-source: forged -->"),
            encoding="utf-8",
        )
    else:
        new_page = candidate / "旧主题" / ("复制页.md" if mode == "duplicate" else "伪造页.md")
        forged_id = source_id if mode == "duplicate" else second_source_id
        new_page.write_text(
            f"# 新页面\n\n<!-- personal-context-managed-source: {forged_id} -->\n",
            encoding="utf-8",
        )
        description = candidate / "旧主题" / "description.md"
        description.write_text(
            description.read_text(encoding="utf-8") + f"- [新页面]({new_page.name})\n",
            encoding="utf-8",
        )

    with pytest.raises(BaseError) as raised:
        _validate_agent_candidate(
            candidate,
            baseline=baseline,
            changed_paths=context_pipeline._changed_context_paths(candidate, baseline),
            baseline_root=final_context_root,
            final_context_root=final_context_root,
            source_root=source_root,
            baseline_managed_pages_by_source=baseline_managed_pages,
            require_description=True,
            require_single_h1=True,
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR
    assert "managed source" in str(raised.value).casefold()


def _write_partition_page(
    context_root: Path,
    source_root: Path,
    *,
    relative: str,
    source_id: str | None,
    title: str,
    body: str,
) -> Path:
    page = context_root / relative
    page.parent.mkdir(parents=True, exist_ok=True)
    source_link = ""
    if source_id is not None:
        source_link = "\n\n" + _source_link(
            page_relative=relative,
            final_context_root=context_root,
            source_root=source_root,
            source_id=source_id,
        )
    page.write_text(f"# {title}\n\n{body}{source_link}\n", encoding="utf-8")
    return page


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("VLAct：表征中心的 VLA 持续预训练", "VLAct:表征中心的 VLA 持续预训练"),
        ("RFC：传输规范", "RFC:传输规范"),
    ],
)
def test_human_semantic_title_with_colon_is_not_treated_as_uri(value: str, expected: str) -> None:
    assert context_pipeline._page_label_candidate(value) == (expected, "readable")
    assert context_pipeline._source_title_label({"title": value, "locator": "file:///source.md"}) == value


@pytest.mark.parametrize(
    "value",
    [
        "https://example.com/topic",
        "mailto:user@example.com",
        "tel:+8613800000000",
        "urn:isbn:9780000000000",
        r"C:\Users\mega\topic.md",
        r"\\server\share\topic.md",
    ],
)
def test_human_semantic_title_rejects_real_uri_and_absolute_path(value: str) -> None:
    assert context_pipeline._page_label_candidate(value)[0] is None
    assert context_pipeline._source_title_label({"title": value, "locator": "file:///source.md"}) == ""


@pytest.mark.parametrize("value", [r"C:\Users\mega\topic.md", "C:/Users/mega/topic.md", "/home/user/topic.md"])
def test_human_semantic_title_rejects_cross_platform_absolute_paths(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from pathlib import PurePosixPath

    monkeypatch.setattr(context_pipeline, "Path", PurePosixPath)
    assert context_pipeline._page_label_candidate(value)[0] is None
    assert context_pipeline._source_title_label({"title": value, "locator": "file:///source.md"}) == ""


def test_candidate_source_reference_uses_final_context_projection(tmp_path: Path) -> None:
    final_context = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/vlact.md",
        title="VLAct：表征中心的 VLA 持续预训练",
    )
    relative = "视觉语言模型/VLAct.md"
    source_link = _source_link(
        page_relative=relative,
        final_context_root=final_context,
        source_root=source_root,
        source_id=source_id,
    )
    final_page = final_context / relative
    final_page.parent.mkdir(parents=True)
    final_page.write_text(f"# VLAct：表征中心的 VLA 持续预训练\n\n{source_link}\n", encoding="utf-8")

    candidate_context = tmp_path / "workspace" / "sandboxes" / "service" / "run" / "context"
    candidate_page = candidate_context / relative
    candidate_page.parent.mkdir(parents=True)
    candidate_page.write_text(final_page.read_text(encoding="utf-8"), encoding="utf-8")

    expected = {source_id}
    assert (
        context_pipeline._source_ids_reachable_from_page(
            final_context,
            source_root=source_root,
            page_relative=relative,
        )
        == expected
    )
    assert (
        context_pipeline._source_ids_reachable_from_page(
            candidate_context,
            final_context_root=final_context,
            source_root=source_root,
            page_relative=relative,
        )
        == expected
    )
    assert {
        str(item["source_id"])
        for item in context_pipeline._page_source_metadata(
            candidate_page,
            context_root=candidate_context,
            final_context_root=final_context,
            source_root=source_root,
            alias_targets=None,
        )
    } == expected


def test_agent_authored_pending_directory_is_validated_as_an_ordinary_directory(tmp_path: Path) -> None:
    final_context = tmp_path / "workspace" / "context"
    final_context.mkdir(parents=True)
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/search.md",
        title="BM25 检索实践",
    )
    sandbox = tmp_path / "workspace" / "sandboxes" / "service" / "run"
    candidate = sandbox / "context"
    pending = candidate / "待整理"
    pending.mkdir(parents=True)
    relative = "待整理/检索实践.md"
    source_link = _source_link(
        page_relative=relative,
        final_context_root=final_context,
        source_root=source_root,
        source_id=source_id,
    )
    (candidate / "description.md").write_text(
        "# 个人上下文\n\n- [待整理](待整理/description.md)\n",
        encoding="utf-8",
    )
    (pending / "description.md").write_text(
        "# 待整理\n\n- [检索实践](检索实践.md)\n",
        encoding="utf-8",
    )
    (pending / "检索实践.md").write_text(
        f"# BM25 检索实践\n\n语义清晰但由 Agent 自主选择目录。\n\n{source_link}\n",
        encoding="utf-8",
    )
    inputs = sandbox / "inputs"
    inputs.mkdir()

    assert (
        context_pipeline._validate_filesystem_agent_result(
            "done",
            sandbox,
            {},
            context_baseline={},
            materialized_baseline=None,
            inputs_baseline={},
            baseline_root=final_context,
            baseline_path_by_candidate=None,
            final_context_root=final_context,
            source_root=source_root,
            alias_targets={},
            deleted_source_ids=set(),
            baseline_managed_pages_by_source={},
            baseline_partition_path_by_identity={},
        )
        == []
    )


def test_second_agent_service_accepts_formal_source_links_from_existing_context(tmp_path: Path) -> None:
    final_context = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    existing_relative = "视觉语言模型/VLAct.md"
    source_ids = [
        _write_atomic_source(
            source_root,
            locator=f"file:///sources/vlact-{index}.md",
            title=f"VLAct 来源 {index}",
        )
        for index in range(4)
    ]
    existing_links = "\n".join(
        _source_link(
            page_relative=existing_relative,
            final_context_root=final_context,
            source_root=source_root,
            source_id=source_id,
        )
        for source_id in source_ids
    )
    _write_context_pages(
        final_context,
        {
            "description.md": "# 个人上下文\n\n- [视觉语言模型](视觉语言模型/description.md)\n",
            "视觉语言模型/description.md": "# 视觉语言模型\n\n- [VLAct](VLAct.md)\n",
            existing_relative: f"# VLAct：表征中心的 VLA 持续预训练\n\n{existing_links}\n",
        },
    )
    baseline = context_pipeline._snapshot_managed_files(final_context)
    baseline_paths = context_pipeline._context_page_paths_by_identity(final_context)

    sandbox = tmp_path / "workspace" / "sandboxes" / "second-service" / "second-run"
    _prepare_agent_candidate(final_context, sandbox)
    candidate = sandbox / "context"
    incoming_source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/vision-action.md",
        title="视觉动作模型实践",
    )
    incoming_relative = "视觉语言模型/视觉动作模型.md"
    incoming_link = _source_link(
        page_relative=incoming_relative,
        final_context_root=final_context,
        source_root=source_root,
        source_id=incoming_source_id,
    )
    (candidate / incoming_relative).write_text(
        f"# 视觉动作模型实践\n\n第二个服务新增的知识。\n\n{incoming_link}\n",
        encoding="utf-8",
    )
    (candidate / "视觉语言模型" / "description.md").write_text(
        "# 视觉语言模型\n\n- [VLAct](VLAct.md)\n- [视觉动作模型](视觉动作模型.md)\n",
        encoding="utf-8",
    )
    inputs = sandbox / "inputs"
    inputs.mkdir()

    assert (
        context_pipeline._validate_filesystem_agent_result(
            "done",
            sandbox,
            {
                "documents": [
                    {
                        "logical_id": "file:///sources/vision-action.md",
                        "revision_id": "rev-1",
                        "title": "视觉动作模型实践",
                        "markdown": "第二个服务新增的知识。",
                    }
                ]
            },
            context_baseline=baseline,
            materialized_baseline=None,
            inputs_baseline={},
            baseline_root=final_context,
            baseline_path_by_candidate=None,
            final_context_root=final_context,
            source_root=source_root,
            alias_targets={},
            deleted_source_ids=set(),
            baseline_managed_pages_by_source={},
            baseline_partition_path_by_identity=baseline_paths,
        )
        == []
    )
    assert context_pipeline._source_ids_reachable_from_page(
        candidate,
        final_context_root=final_context,
        source_root=source_root,
        page_relative=existing_relative,
    ) == set(source_ids)


def test_rules_balanced_partition_rejects_new_readable_page_in_pending_with_sanitized_error(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    locator = "https://user:TOP_SECRET@example.test/private?token=HIDDEN"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="BM25 检索实践",
        provider="feishu",
        observed_at="2026-08-12T00:00:00Z",
    )
    relative = "待整理/飞书/2026年08月/检索实践.md"
    _write_partition_page(
        context_root,
        source_root,
        relative=relative,
        source_id=source_id,
        title="BM25 检索实践",
        body="TOP_SECRET 正文不应出现在错误中。",
    )

    with pytest.raises(BaseError) as raised:
        context_pipeline._validate_context_partition_integrity(
            context_root,
            source_root=source_root,
            baseline_root=None,
            alias_targets=None,
            repairable=True,
        )

    rendered = str(raised.value)
    assert relative in rendered
    assert "normal_page_in_fallback" in rendered
    assert "TOP_SECRET" not in rendered
    assert "HIDDEN" not in rendered
    assert locator not in rendered


def test_rules_balanced_partition_rejects_normal_baseline_page_moved_into_pending(tmp_path: Path) -> None:
    baseline_root = tmp_path / "formal" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    _write_partition_page(
        baseline_root,
        source_root,
        relative="正常主题/稳定页面.md",
        source_id=None,
        title="稳定语义页面",
        body="稳定内容。",
    )
    context_root = tmp_path / "candidate" / "context"
    _write_partition_page(
        context_root,
        source_root,
        relative="待整理/未归属/2026年08月/稳定页面.md",
        source_id=None,
        title="稳定语义页面",
        body="稳定内容。",
    )

    with pytest.raises(BaseError, match="normal_page_in_fallback"):
        context_pipeline._validate_context_partition_integrity(
            context_root,
            source_root=source_root,
            baseline_root=baseline_root,
            alias_targets=None,
            repairable=True,
        )


def test_rules_balanced_partition_rejects_empty_pending_tree(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    pending = context_root / "待整理"
    pending.mkdir(parents=True)
    (pending / "description.md").write_text("# 待整理\n", encoding="utf-8")

    with pytest.raises(BaseError, match="empty_fallback_tree"):
        context_pipeline._validate_context_partition_integrity(
            context_root,
            source_root=tmp_path / "workspace" / "source-meta",
            baseline_root=None,
            alias_targets=None,
            repairable=True,
        )


def test_rules_balanced_partition_rejects_empty_nested_pending_navigation(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/2026.md",
        title="2026",
        provider="feishu",
        observed_at="2026-08-12T00:00:00Z",
    )
    _write_partition_page(
        context_root,
        source_root,
        relative="待整理/飞书/2026年08月/2026.md",
        source_id=source_id,
        title="2026",
        body="123 2026-08-12",
    )
    fake_navigation = context_root / "待整理" / "飞书" / "2026年08月" / "待整理导航"
    fake_navigation.mkdir(parents=True)
    (fake_navigation / "description.md").write_text("# 待整理导航\n", encoding="utf-8")

    with pytest.raises(BaseError, match="empty_fallback_navigation"):
        context_pipeline._validate_context_partition_integrity(
            context_root,
            source_root=source_root,
            baseline_root=None,
            alias_targets=None,
            repairable=True,
        )


def test_rules_balanced_partition_rejects_pending_marker_hidden_in_normal_forest(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    disguised_pending = context_root / "正常主题" / "待整理"
    disguised_pending.mkdir(parents=True)
    (disguised_pending / "description.md").write_text("# 待整理\n", encoding="utf-8")

    with pytest.raises(BaseError, match=r"正常主题/待整理 \[fallback_root_misplaced\]"):
        context_pipeline._validate_context_partition_integrity(
            context_root,
            source_root=tmp_path / "workspace" / "source-meta",
            baseline_root=None,
            alias_targets=None,
            repairable=True,
        )


@pytest.mark.parametrize(
    ("relative", "with_source", "expected_error"),
    [
        ("待整理/飞书/2026年08月/2026.md", False, "fallback_source_metadata_missing"),
        ("待整理/本地文件/2026年09月/2026.md", True, "fallback_route_mismatch"),
    ],
)
def test_rules_balanced_partition_requires_page_provenance_and_exact_pending_route(
    tmp_path: Path,
    relative: str,
    with_source: bool,
    expected_error: str,
) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/2026.md",
        title="2026",
        provider="feishu",
        observed_at="2026-08-12T00:00:00Z",
    )
    _write_partition_page(
        context_root,
        source_root,
        relative=relative,
        source_id=source_id if with_source else None,
        title="2026",
        body="123 2026-08-12",
    )

    with pytest.raises(BaseError, match=expected_error):
        context_pipeline._validate_context_partition_integrity(
            context_root,
            source_root=source_root,
            baseline_root=None,
            alias_targets=None,
            repairable=True,
        )


def test_rules_balanced_partition_accepts_only_genuine_page_provenance_pending_route(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/2026.md",
        title="2026",
        provider="feishu",
        observed_at="2026-08-12T00:00:00Z",
    )
    _write_partition_page(
        context_root,
        source_root,
        relative="待整理/飞书/2026年08月/2026.md",
        source_id=source_id,
        title="2026",
        body="123 2026-08-12",
    )

    context_pipeline._validate_context_partition_integrity(
        context_root,
        source_root=source_root,
        baseline_root=None,
        alias_targets=None,
        repairable=True,
    )


def test_page_partition_ignores_fenced_headings_and_code_text_as_semantic_evidence(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/2026.md",
        title="Page Content",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    page = _write_partition_page(
        context_root,
        source_root,
        relative="待整理/GitHub/2026年06月/Page Content.md",
        source_id=source_id,
        title="Page Content",
        body="```markdown\n# BM25 检索高级实践\n向量检索与稀疏排序优化。\n```\n\n123 2026",
    )

    partition, label, reason = context_pipeline._context_page_partition(
        page,
        context_root=context_root,
        source_root=source_root,
        baseline_relative=None,
        allow_existing_fallback_promotion=False,
    )

    assert partition == "fallback"
    assert label is None
    assert reason == "generic_or_numeric_only"


def test_prospective_rules_partition_ignores_generated_empty_preview_placeholder(tmp_path: Path) -> None:
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/Page Content.md",
        title="Page Content",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )

    partition, label, reason = context_pipeline._prospective_rules_page_partition(
        {
            "logical_id": "file:///sources/Page Content.md",
            "revision_id": "rev-empty",
            "title": "Page Content",
            "markdown": "",
        },
        source_root=source_root,
        source_id=source_id,
    )

    assert partition == "fallback"
    assert label is None
    assert reason == "generic_or_numeric_only"


def test_page_partition_ignores_related_managed_block_as_semantic_evidence(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/2026.md",
        title="Page Content",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    page = _write_partition_page(
        context_root,
        source_root,
        relative="待整理/GitHub/2026年06月/Page Content.md",
        source_id=source_id,
        title="Page Content",
        body=(
            "123 2026\n\n"
            f"{context_pipeline._RELATED_START}\n"
            "## 相关文档\n\n- [BM25 检索高级实践](../../检索/BM25.md)\n"
            f"{context_pipeline._RELATED_END}"
        ),
    )

    partition, label, reason = context_pipeline._context_page_partition(
        page,
        context_root=context_root,
        source_root=source_root,
        baseline_relative=None,
        allow_existing_fallback_promotion=False,
    )

    assert partition == "fallback"
    assert label is None
    assert reason == "generic_or_numeric_only"


def test_page_partition_ignores_inline_code_as_semantic_evidence(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/2026.md",
        title="Page Content",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    page = _write_partition_page(
        context_root,
        source_root,
        relative="待整理/GitHub/2026年06月/Page Content.md",
        source_id=source_id,
        title="Page Content",
        body="`BM25 检索高级实践与向量召回优化`\n\n123 2026",
    )

    partition, label, reason = context_pipeline._context_page_partition(
        page,
        context_root=context_root,
        source_root=source_root,
        baseline_relative=None,
        allow_existing_fallback_promotion=False,
    )

    assert partition == "fallback"
    assert label is None
    assert reason == "generic_or_numeric_only"


@pytest.mark.parametrize(
    ("locator", "expected_label"),
    [
        ("file:///private/source/BM25检索实践.md", "BM25检索实践"),
        (
            "https://user:TOP_SECRET@example.test/private/BM25%E6%A3%80%E7%B4%A2%E5%AE%9E%E8%B7%B5.md?token=HIDDEN",
            "BM25检索实践",
        ),
    ],
    ids=["file", "percent-encoded-http"],
)
def test_page_partition_uses_only_safe_source_locator_basename_when_title_defaults_to_locator(
    tmp_path: Path,
    locator: str,
    expected_label: str,
) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    page = _write_partition_page(
        context_root,
        source_root,
        relative="正常主题/Page Content.md",
        source_id=source_id,
        title="Page Content",
        body="123 2026",
    )

    partition, label, reason = context_pipeline._context_page_partition(
        page,
        context_root=context_root,
        source_root=source_root,
        baseline_relative=None,
        allow_existing_fallback_promotion=False,
    )

    assert partition == "normal"
    assert label == expected_label
    assert reason is None


def test_page_partition_rejects_generic_source_locator_basename_when_title_defaults_to_locator(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///private/source/2026.md",
        title="",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    page = _write_partition_page(
        context_root,
        source_root,
        relative="待整理/GitHub/2026年06月/Page Content.md",
        source_id=source_id,
        title="Page Content",
        body="123 2026",
    )

    partition, label, reason = context_pipeline._context_page_partition(
        page,
        context_root=context_root,
        source_root=source_root,
        baseline_relative=None,
        allow_existing_fallback_promotion=False,
    )

    assert partition == "fallback"
    assert label is None
    assert reason == "generic_or_numeric_only"


def test_rules_balanced_partition_keeps_legacy_baseline_pending_route_as_authoritative(tmp_path: Path) -> None:
    baseline_root = tmp_path / "formal" / "context"
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/legacy-low-confidence.md",
        title="2025",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    legacy_relative = "待整理/历史Git平台/2026年06月/2025.md"
    for root in (baseline_root, context_root):
        _write_partition_page(
            root,
            source_root,
            relative=legacy_relative,
            source_id=source_id,
            title="2025",
            body="123 2025-06-12",
        )

    context_pipeline._validate_context_partition_integrity(
        context_root,
        source_root=source_root,
        baseline_root=baseline_root,
        baseline_path_by_identity=context_pipeline._context_page_paths_by_identity(baseline_root),
        alias_targets=None,
        repairable=True,
    )


@pytest.mark.asyncio
async def test_agent_fallback_uses_available_navigation_when_source_month_leaf_is_full(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    old_locator = "file:///sources/2025.md"
    old_source_id = _write_atomic_source(
        source_root,
        locator=old_locator,
        title="2025",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    old_relative = "待整理/GitHub/2026年06月/2025.md"
    _write_partition_page(
        context_root,
        source_root,
        relative=old_relative,
        source_id=old_source_id,
        title="2025",
        body="123 2025-06-12",
    )
    new_locator = "file:///sources/2026.md"
    new_source_id = _write_atomic_source(
        source_root,
        locator=new_locator,
        title="2026",
        provider="github",
        observed_at="2026-06-03T00:00:00Z",
    )

    await context_pipeline._apply_rules_increment(
        context_root,
        source_root=source_root,
        provider="feishu",
        processed={
            "documents": [
                {
                    "logical_id": new_locator,
                    "revision_id": "rev-new",
                    "title": "2026",
                    "markdown": "123 2026-07-03\n",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
        },
        source_ids_by_logical_id={new_locator: new_source_id},
        deleted_source_ids=set(),
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        max_pages_per_directory=1,
        max_subdirectories_per_directory=2,
        preserve_existing_paths=True,
    )

    assert (context_root / old_relative).is_file()
    new_page = context_pipeline._managed_pages_by_source(context_root)[new_source_id]
    new_relative = new_page.relative_to(context_root).as_posix()
    assert new_relative.startswith("待整理/GitHub/2026年06月/")
    assert new_page.parent != (context_root / "待整理" / "GitHub" / "2026年06月")
    assert "飞书" not in new_relative
    assert "2026年09月" not in new_relative
    context_pipeline._validate_context_capacities(
        context_root,
        max_pages_per_directory=1,
        max_subdirectories_per_directory=2,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("with_embedding", [False, True], ids=["sparse", "hybrid"])
async def test_agent_fallback_routes_new_readable_page_away_from_full_normal_leaf(
    tmp_path: Path,
    with_embedding: bool,
) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    full_topic = context_root / "BM25检索高级实践"
    full_topic.mkdir(parents=True)
    existing_page = full_topic / "既有检索实践.md"
    existing_page.write_text(
        "# BM25 检索高级实践\n\nBM25 稀疏检索、相关性排序与召回优化。\n",
        encoding="utf-8",
    )
    context_pipeline._render_context_navigation(context_root)
    baseline_relative = existing_page.relative_to(context_root).as_posix()
    locator = "file:///sources/bm25-advanced.md"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="BM25 检索高级实践",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    embedding_calls = 0

    async def embed_texts(texts: list[str]) -> list[list[float]]:
        nonlocal embedding_calls
        embedding_calls += 1
        return [[1.0, 0.0] for _ in texts]

    await context_pipeline._apply_rules_increment(
        context_root,
        source_root=source_root,
        provider="feishu",
        processed={
            "documents": [
                {
                    "logical_id": locator,
                    "revision_id": "rev-new",
                    "title": "BM25 检索高级实践",
                    "markdown": "BM25 稀疏检索、相关性排序与召回优化。\n",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
        },
        source_ids_by_logical_id={locator: source_id},
        deleted_source_ids=set(),
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        max_pages_per_directory=1,
        max_subdirectories_per_directory=1,
        embed_texts=embed_texts if with_embedding else None,
        preserve_existing_paths=True,
    )

    assert (context_root / baseline_relative).is_file()
    new_page = context_pipeline._managed_pages_by_source(context_root)[source_id]
    assert new_page.parent != full_topic
    assert new_page.is_relative_to(full_topic)
    assert new_page.parent.parent == full_topic
    assert "检索" in new_page.parent.name or "BM25" in new_page.parent.name
    assert new_page.parent.name.endswith("导航")
    assert embedding_calls > 0 if with_embedding else embedding_calls == 0
    context_pipeline._validate_context_capacities(
        context_root,
        max_pages_per_directory=1,
        max_subdirectories_per_directory=1,
    )


@pytest.mark.asyncio
async def test_hybrid_capacity_route_uses_dense_only_full_leaf_match_in_one_embedding_call(tmp_path: Path) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    full_topic = context_root / "历史向量召回记录"
    full_topic.mkdir(parents=True)
    (full_topic / "既有记录.md").write_text(
        "# 历史向量召回记录\n\n面团发酵、烤箱温度与历史评估记录。\n",
        encoding="utf-8",
    )
    context_pipeline._render_context_navigation(context_root)
    locator = "file:///sources/vector-ranking.md"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="近邻排序实验",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    document: Mapping[str, object] = {
        "logical_id": locator,
        "revision_id": "rev-new",
        "title": "近邻排序实验",
        "markdown": "近似最近邻、索引构建与查询延迟测量。\n",
    }
    title, headings, preview = context_pipeline._document_semantic_parts(document)
    sparse_query = context_pipeline._semantic_fields(title, headings, preview)
    sparse_ranked = context_pipeline._rank_semantic_candidates(
        sparse_query,
        [context_pipeline._directory_semantic_fields(full_topic)],
    )
    assert sparse_ranked[0][1] < context_pipeline._SEMANTIC_ACCEPT_FLOOR
    assert context_pipeline._accepted_semantic_directory(sparse_query, [full_topic]) is None
    embedding_calls = 0

    async def embed_texts(texts: list[str]) -> list[list[float]]:
        nonlocal embedding_calls
        embedding_calls += 1
        assert len(texts) == 2
        return [[1.0, 0.0], [1.0, 0.0]]

    target = await context_pipeline._select_rules_directory_hybrid(
        context_root,
        provider="feishu",
        document=document,
        source_id=source_id,
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        embed_texts=embed_texts,
        max_pages=1,
        max_subdirectories=1,
        source_root=source_root,
        provider_neutral_fallback=True,
    )

    assert embedding_calls == 1
    assert target.parent == full_topic
    assert target.name.endswith("导航")


@pytest.mark.asyncio
@pytest.mark.parametrize("with_embedding", [False, True], ids=["sparse", "hybrid"])
@pytest.mark.parametrize("title_kind", ["generic", "locator"])
async def test_provider_neutral_rules_uses_partition_label_for_directory_page_and_heading(
    tmp_path: Path,
    with_embedding: bool,
    title_kind: str,
) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    misleading_topic = context_root / "Page Content"
    misleading_topic.mkdir(parents=True)
    (misleading_topic / "旧页面.md").write_text("# Page Content\n\n123 2026\n", encoding="utf-8")
    fenced_topic = context_root / "烘焙温度控制"
    fenced_topic.mkdir(parents=True)
    (fenced_topic / "旧页面.md").write_text("# 烘焙温度控制\n\n烤箱与面团。\n", encoding="utf-8")
    existing_locator = "file:///sources/existing.md"
    existing_source_id = _write_atomic_source(
        source_root,
        locator=existing_locator,
        title="既有稳定主题",
        provider="github",
        observed_at="2026-06-01T00:00:00Z",
    )
    existing_relative = "既有稳定主题/固定路径.md"
    existing_page = context_root / existing_relative
    existing_page.parent.mkdir(parents=True)
    existing_page.write_text(
        f"# 既有稳定主题\n\n<!-- personal-context-managed-source: {existing_source_id} -->\n",
        encoding="utf-8",
    )
    context_pipeline._render_context_navigation(context_root)

    locator = "file:///sources/2026.md"
    semantic_label = "BM25 检索与向量召回排序工程深度实践指南"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title=semantic_label,
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    document_title = locator if title_kind == "locator" else "Page Content"
    document: Mapping[str, object] = {
        "logical_id": locator,
        "revision_id": "rev-new",
        "title": document_title,
        "markdown": "```markdown\n# 烘焙温度控制\n代码中的伪语义。\n```\n\n123 2026\n",
    }
    partition, label, reason = context_pipeline._prospective_rules_page_partition(
        document,
        source_root=source_root,
        source_id=source_id,
    )
    assert (partition, label, reason) == ("normal", semantic_label, None)
    embedding_calls = 0

    async def embed_texts(texts: list[str]) -> list[list[float]]:
        nonlocal embedding_calls
        embedding_calls += 1
        if embedding_calls == 1:
            assert texts[0] == semantic_label
            return [[1.0, 0.0], *([[-1.0, 0.0]] * (len(texts) - 1))]
        return [[1.0, 0.0] for _ in texts]

    await context_pipeline._apply_rules_increment(
        context_root,
        source_root=source_root,
        provider="feishu",
        processed={"documents": [document], "blocks": [], "deleted_ids": []},
        source_ids_by_logical_id={locator: source_id},
        deleted_source_ids=set(),
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        max_pages_per_directory=5,
        max_subdirectories_per_directory=8,
        embed_texts=embed_texts if with_embedding else None,
        preserve_existing_paths=True,
    )

    assert existing_page.is_file()
    assert context_pipeline._managed_pages_by_source(context_root)[existing_source_id] == existing_page
    new_page = context_pipeline._managed_pages_by_source(context_root)[source_id]
    assert new_page.parent.name == context_pipeline._safe_semantic_name(semantic_label)
    assert new_page.name == f"{context_pipeline._semantic_page_stem(semantic_label)}.md"
    assert new_page.read_text(encoding="utf-8").splitlines()[0] == f"# {semantic_label}"
    assert new_page.parent not in {misleading_topic, fenced_topic}
    assert embedding_calls > 0 if with_embedding else embedding_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("with_embedding", [False, True], ids=["sparse", "hybrid"])
async def test_provider_neutral_rules_keeps_sanitized_h2_and_preview_for_directory_matching(
    tmp_path: Path,
    with_embedding: bool,
) -> None:
    context_root = tmp_path / "candidate" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    database_topic = context_root / "PostgreSQL索引"
    database_topic.mkdir(parents=True)
    (database_topic / "既有索引.md").write_text(
        "# PostgreSQL 索引策略\n\nBTree 查询优化、执行计划与数据库索引维护。\n",
        encoding="utf-8",
    )
    context_pipeline._render_context_navigation(context_root)
    locator = "file:///sources/2026.md"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="工程周报",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    document: Mapping[str, object] = {
        "logical_id": locator,
        "revision_id": "rev-new",
        "title": "Page Content",
        "markdown": (
            "```markdown\n# 家庭烘焙伪主题\n烤箱与面团。\n```\n\n"
            "## PostgreSQL 索引策略\n\nBTree 查询优化、执行计划与数据库索引维护。\n\n"
            f"{context_pipeline._RELATED_START}\n## 相关文档\n"
            "- [家庭烘焙](../家庭烘焙.md)\n"
            f"{context_pipeline._RELATED_END}\n"
        ),
    }
    assert context_pipeline._prospective_rules_page_partition(
        document,
        source_root=source_root,
        source_id=source_id,
    ) == ("normal", "工程周报", None)
    label_only = context_pipeline._semantic_fields("工程周报", (), "")
    expected_query = context_pipeline._semantic_fields(
        "工程周报",
        ("PostgreSQL 索引策略",),
        "BTree 查询优化、执行计划与数据库索引维护。",
    )
    assert context_pipeline._accepted_semantic_directory(label_only, [database_topic]) is None
    assert context_pipeline._accepted_semantic_directory(expected_query, [database_topic]) == database_topic
    embedding_calls = 0

    async def embed_texts(texts: list[str]) -> list[list[float]]:
        nonlocal embedding_calls
        embedding_calls += 1
        assert "工程周报" in texts[0]
        assert "PostgreSQL 索引策略" in texts[0]
        assert "BTree 查询优化" in texts[0]
        assert "Page Content" not in texts[0]
        assert "家庭烘焙" not in texts[0]
        return [[1.0, 0.0] for _ in texts]

    if with_embedding:
        target = await context_pipeline._select_rules_directory_hybrid(
            context_root,
            provider="feishu",
            document=document,
            source_id=source_id,
            run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
            embed_texts=embed_texts,
            source_root=source_root,
            provider_neutral_fallback=True,
        )
    else:
        target = context_pipeline._select_rules_directory(
            context_root,
            provider="feishu",
            document=document,
            source_id=source_id,
            run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
            source_root=source_root,
            provider_neutral_fallback=True,
        )

    assert target == database_topic
    assert embedding_calls == (1 if with_embedding else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_target", "new_topic_title"),
    [
        ("directory_1", None),
        ("new_topic", "BM25检索实践"),
        ("new_topic", "家庭烘焙技巧"),
    ],
    ids=["existing-full-leaf", "new-topic-existing-full-leaf", "new-topic-overflow-root"],
)
async def test_agent_to_balanced_cannot_move_new_readable_page_back_into_full_leaf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_target: str,
    new_topic_title: str | None,
) -> None:
    config = _config("agent", max_pages_per_directory=1, max_subdirectories_per_directory=2)
    service = ContextPipelineService(
        home=tmp_path,
        config=config,
        input_queue=asyncio.Queue(),
    )
    formal_context = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    full_topic = formal_context / "BM25检索实践"
    full_topic.mkdir(parents=True)
    existing_page = full_topic / "既有检索.md"
    existing_page.write_text("# BM25 检索实践\n\n稀疏召回与相关性排序。\n", encoding="utf-8")
    other_topic = formal_context / "数据库索引"
    other_topic.mkdir(parents=True)
    (other_topic / "既有索引.md").write_text("# 数据库索引\n\nBTree 与查询计划。\n", encoding="utf-8")
    context_pipeline._render_context_navigation(formal_context)
    baseline_root_directories = {path.name for path in formal_context.iterdir() if path.is_dir()}
    locator = "file:///sources/bm25-capacity.md"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="BM25 检索实践",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )

    async def failed_agent(**kwargs: object) -> str:
        _exhausted_agent_result(kwargs["sandbox_path"], kwargs["validate_result"])

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", failed_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "BM25 检索实践摘要。",
                        "page_title": "BM25 检索实践",
                        "keywords": [str("BM25 检索实践")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    processed: dict[str, object] = {
        "documents": [
            {
                "logical_id": locator,
                "revision_id": "rev-new",
                "title": "BM25 检索实践",
                "markdown": "BM25 稀疏召回、相关性排序与检索优化。\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }
    sandbox = tmp_path / "sandbox-agent-balanced-capacity"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        provider="feishu",
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        source_ids_by_logical_id={locator: source_id},
    )

    assert result == "balanced"
    candidate = sandbox / "context"
    assert (candidate / existing_page.relative_to(formal_context)).is_file()
    new_page = context_pipeline._managed_pages_by_source(candidate)[source_id]
    assert new_page.parent != candidate / full_topic.relative_to(formal_context)
    assert new_page.is_relative_to(candidate / full_topic.relative_to(formal_context))
    assert {path.name for path in candidate.iterdir() if path.is_dir()} == baseline_root_directories
    assert all(
        context_pipeline._directory_ordinary_markdown_count(directory) > 0
        or context_pipeline._directory_direct_subdirectory_count(directory) > 0
        for directory in context_pipeline._context_directories(candidate)[1:]
    )
    context_pipeline._validate_context_capacities(
        candidate,
        max_pages_per_directory=1,
        max_subdirectories_per_directory=2,
    )
    assert len(_FakeDirectModel.instances) == 1


@pytest.mark.asyncio
async def test_agent_to_balanced_keeps_legal_rules_route_instead_of_leaving_empty_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("agent", max_pages_per_directory=2, max_subdirectories_per_directory=4),
        input_queue=asyncio.Queue(),
    )
    formal_context = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    existing_target = formal_context / "BM25历史资料"
    existing_target.mkdir(parents=True)
    existing_page = existing_target / "既有会议.md"
    existing_page.write_text("# BM25 团队会议\n\n历史决策与会议记录。\n", encoding="utf-8")
    context_pipeline._render_context_navigation(formal_context)
    locator = "file:///sources/sorting-notes.md"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="排序算法笔记",
        provider="github",
        observed_at="2026-06-12T00:00:00Z",
    )
    document: Mapping[str, object] = {
        "logical_id": locator,
        "revision_id": "rev-new",
        "title": "排序算法笔记",
        "markdown": "快速排序、归并排序与堆排序的实现。\n",
    }
    title, headings, preview = context_pipeline._document_semantic_parts(document)
    ranked = context_pipeline._rank_semantic_candidates(
        context_pipeline._semantic_fields(title, headings, preview),
        [context_pipeline._directory_semantic_fields(existing_target)],
    )
    assert ranked[0][1] < context_pipeline._SEMANTIC_ACCEPT_FLOOR

    async def failed_agent(**kwargs: object) -> str:
        _exhausted_agent_result(kwargs["sandbox_path"], kwargs["validate_result"])

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", failed_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "排序算法笔记的有界摘要。",
                        "page_title": "排序算法笔记",
                        "keywords": [str("排序算法笔记")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    sandbox = tmp_path / "sandbox-agent-balanced-legal-route"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed={"documents": [document], "blocks": [], "deleted_ids": []},
        sandbox=sandbox,
        batch=_batch(),
        provider="feishu",
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        source_ids_by_logical_id={locator: source_id},
    )

    assert result == "balanced"
    candidate = sandbox / "context"
    assert (candidate / existing_page.relative_to(formal_context)).is_file()
    incoming_page = context_pipeline._managed_pages_by_source(candidate)[source_id]
    rules_directory = candidate / context_pipeline._safe_semantic_name("排序算法笔记")
    assert incoming_page.parent == rules_directory
    assert incoming_page.parent != candidate / existing_target.relative_to(formal_context)
    assert all(
        context_pipeline._directory_ordinary_markdown_count(directory) > 0
        or context_pipeline._directory_direct_subdirectory_count(directory) > 0
        for directory in context_pipeline._context_directories(candidate)[1:]
    )
    assert len(_FakeDirectModel.instances) == 1


@pytest.mark.asyncio
async def test_agent_authored_pending_path_does_not_trigger_profile_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    validation_errors: list[str] = []
    secret_sentinels = (
        "TOKEN_SENTINEL_8f20",
        "https://user:password@example.test/private?token=hidden",
        "D:\\private\\source\\secret.md",
    )

    async def misplaced_agent(*, sandbox_path: Path, validate_result: Any, **kwargs: object) -> str:
        del kwargs
        page = sandbox_path / "context" / "待整理" / "飞书" / "2026年08月" / "检索实践.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(
            "# BM25 检索实践\n\n这是清晰可读的新主题。\n\n" + "\n".join(secret_sentinels) + "\n",
            encoding="utf-8",
        )
        context_pipeline._render_context_navigation(sandbox_path / "context")
        errors = validate_result("done", sandbox_path)
        validation_errors.extend(errors)
        if errors:
            raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg=errors[0])
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", misplaced_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "回退摘要。",
                        "page_title": "检索实践",
                        "keywords": [str("检索实践")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed={
            "documents": [
                {
                    "logical_id": "notes/search",
                    "revision_id": "rev-1",
                    "title": "BM25 检索实践",
                    "markdown": "清晰的检索实践内容。\n",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
        },
        sandbox=sandbox,
        batch=_batch(),
    )

    assert result == "agent"
    assert validation_errors == []
    assert (sandbox / "context" / "待整理" / "飞书" / "2026年08月" / "检索实践.md").is_file()


def test_agent_twenty_first_page_is_a_hard_validation_failure(tmp_path: Path) -> None:
    context = tmp_path / "context"
    topic = context / "容量治理"
    topic.mkdir(parents=True)
    links: list[str] = []
    changed_paths = {"description.md", "容量治理/description.md"}
    for index in range(21):
        name = f"页面-{index:02d}.md"
        (topic / name).write_text(f"# 页面 {index}\n\n正文。\n", encoding="utf-8")
        links.append(f"- [页面 {index}]({name})")
        changed_paths.add(f"容量治理/{name}")
    (topic / "description.md").write_text("# 容量治理\n\n" + "\n".join(links) + "\n", encoding="utf-8")
    (context / "description.md").write_text(
        "# Context\n\n- [容量治理](容量治理/description.md)\n",
        encoding="utf-8",
    )

    with pytest.raises(BaseError, match="page capacity"):
        _validate_agent_candidate(
            context,
            baseline={},
            changed_paths=changed_paths,
            baseline_managed_pages_by_source={},
            max_pages_per_directory=20,
            max_subdirectories_per_directory=20,
            require_description=True,
            require_single_h1=True,
        )


def test_agent_fallback_capacity_exemption_does_not_bypass_root_safety(tmp_path: Path) -> None:
    context = tmp_path / "context"
    context.mkdir()
    (context / "越界页面.md").write_text("# 越界页面\n\n正文。\n", encoding="utf-8")
    (context / "description.md").write_text(
        "# Context\n\n- [越界页面](越界页面.md)\n",
        encoding="utf-8",
    )

    with pytest.raises(BaseError, match="root may only contain"):
        _validate_agent_candidate(
            context,
            baseline={},
            changed_paths={"description.md", "越界页面.md"},
            baseline_managed_pages_by_source={},
            capacity_exempt=True,
        )


def test_agent_nested_description_must_be_utf8(tmp_path: Path) -> None:
    context = tmp_path / "context"
    context.mkdir()
    (context / "description.md").write_text("root", encoding="utf-8")
    nested = context / "topics" / "description.md"
    nested.parent.mkdir()
    nested.write_bytes(b"\xff\xfe")
    with pytest.raises(Exception) as raised:
        _validate_agent_candidate(context, baseline={}, changed_paths=set(), require_description=True)
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


def test_agent_page_allows_credential_shaped_domain_text(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    page = sandbox / "context" / "topics" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text(
        "A configuration model may declare `api_key: str`; this is a type annotation, not a credential value.",
        encoding="utf-8",
    )
    _validate_agent_pages(sandbox / "context", ["topics/page.md"])


@pytest.mark.parametrize(
    "body",
    [
        "Page body without a title.\n",
        "# First title\n\nContent.\n\n# Second title\n",
    ],
    ids=["missing-h1", "multiple-h1"],
)
def test_agent_changed_page_requires_exactly_one_top_level_heading(tmp_path: Path, body: str) -> None:
    context = tmp_path / "context"
    page = context / "topics" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text(body, encoding="utf-8")

    with pytest.raises(Exception) as raised:
        _validate_agent_candidate(
            context,
            baseline={},
            changed_paths={"topics/page.md"},
            require_description=False,
            require_single_h1=True,
        )

    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR
    assert "exactly one top-level heading" in str(raised.value)


def test_agent_page_heading_check_ignores_fenced_hash_lines(tmp_path: Path) -> None:
    context = tmp_path / "context"
    page = context / "topics" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text(
        "# Page title\n\n```python\n# example comment\n```not-a-closing-fence\n# still code\n```\n",
        encoding="utf-8",
    )

    _validate_agent_candidate(
        context,
        baseline={},
        changed_paths={"topics/page.md"},
        require_description=False,
        require_single_h1=True,
    )


def test_agent_candidate_does_not_recheck_unchanged_historical_page_headings(tmp_path: Path) -> None:
    context = tmp_path / "context"
    page = context / "topics" / "legacy.md"
    page.parent.mkdir(parents=True)
    (context / "description.md").write_text(
        "# Context\n\n- [Topics](topics/description.md)\n",
        encoding="utf-8",
    )
    (page.parent / "description.md").write_text(
        "# Topics\n\n- [Legacy](legacy.md)\n",
        encoding="utf-8",
    )
    page.write_text("# Legacy title\n\n# Historical second title\n", encoding="utf-8")
    baseline = context_pipeline._snapshot_managed_files(context)

    _validate_agent_candidate(
        context,
        baseline=baseline,
        changed_paths=set(),
        require_single_h1=True,
    )


@pytest.mark.parametrize("payload", [b"\xff", "x" * 2_000_001], ids=["invalid-utf8", "oversized"])
def test_agent_page_artifact_errors_are_repairable(tmp_path: Path, payload: bytes | str) -> None:
    context = tmp_path / "context"
    context.mkdir()
    page = context / "topics" / "page.md"
    page.parent.mkdir()
    if isinstance(payload, bytes):
        page.write_bytes(payload)
    else:
        page.write_text(payload, encoding="utf-8")
    with pytest.raises(Exception) as raised:
        _validate_agent_pages(context, ["topics/page.md"])
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


@pytest.mark.parametrize(
    ("limit_name", "limit", "relative"),
    [
        ("_MAX_AGENT_CONTEXT_FILES", 0, "page.md"),
        ("_MAX_AGENT_CONTEXT_PATH_CHARS", 3, "long-page.md"),
        ("_MAX_AGENT_CONTEXT_FILE_BYTES", 3, "page.md"),
    ],
)
def test_agent_candidate_artifact_limits_are_repairable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    limit: int,
    relative: str,
) -> None:
    context = tmp_path / "context"
    context.mkdir()
    monkeypatch.setattr(context_pipeline, limit_name, limit)
    (context / relative).write_text("page", encoding="utf-8")
    with pytest.raises(Exception) as raised:
        _validate_agent_candidate(
            context,
            baseline={},
            changed_paths={relative},
            require_description=False,
        )
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


def test_agent_can_delete_page_linked_only_to_current_deleted_source(tmp_path: Path) -> None:
    baseline_root = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(source_root)
    source_link = _source_link(
        page_relative="page.md",
        final_context_root=baseline_root,
        source_root=source_root,
        source_id=source_id,
    )
    _write_context_pages(
        baseline_root,
        {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": f"# Page\n\n{source_link}\n",
        },
    )
    _prepare_agent_candidate(baseline_root, candidate)
    (candidate / "context" / "page.md").unlink()

    _validate_agent_candidate(
        candidate / "context",
        baseline=context_pipeline._snapshot_managed_files(baseline_root),
        changed_paths=set(),
        baseline_root=baseline_root,
        source_root=source_root,
        deleted_source_ids={source_id},
    )


@pytest.mark.parametrize("mode", ["surviving_source", "no_source"])
def test_agent_cannot_delete_page_not_exclusively_linked_to_current_deleted_sources(
    tmp_path: Path,
    mode: str,
) -> None:
    baseline_root = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    source_root = tmp_path / "workspace" / "source-meta"
    deleted_id = _write_atomic_source(source_root)
    links = [
        _source_link(
            page_relative="page.md",
            final_context_root=baseline_root,
            source_root=source_root,
            source_id=deleted_id,
        )
    ]
    if mode == "surviving_source":
        surviving_id = _write_atomic_source(source_root, locator="https://example.test/surviving")
        links.append(
            _source_link(
                page_relative="page.md",
                final_context_root=baseline_root,
                source_root=source_root,
                source_id=surviving_id,
            )
        )
    else:
        links = ["[External](https://example.test/only)"]
    _write_context_pages(
        baseline_root,
        {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": "# Page\n\n" + " and ".join(links) + "\n",
        },
    )
    _prepare_agent_candidate(baseline_root, candidate)
    (candidate / "context" / "page.md").unlink()

    with pytest.raises(BaseError) as raised:
        _validate_agent_candidate(
            candidate / "context",
            baseline=context_pipeline._snapshot_managed_files(baseline_root),
            changed_paths=set(),
            baseline_root=baseline_root,
            source_root=source_root,
            deleted_source_ids={deleted_id},
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


def test_agent_description_rejects_frontmatter(tmp_path: Path) -> None:
    context = tmp_path / "context"
    context.mkdir()
    (context / "description.md").write_text("root", encoding="utf-8")
    nested = context / "topics" / "description.md"
    nested.parent.mkdir()
    nested.write_text("---\npc_sentinel: true\n---\nmanaged", encoding="utf-8")
    with pytest.raises(Exception) as raised:
        _validate_agent_candidate(context, baseline={}, changed_paths=set(), require_description=True)
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


def test_candidate_allows_missing_relative_source_link(tmp_path: Path) -> None:
    """Provider Markdown may contain a relative link not materialized in Context."""

    context = tmp_path / "context"
    context.mkdir()
    page = context / "topics" / "page.md"
    page.parent.mkdir()
    page.write_text("See [the related note](missing.md).\n", encoding="utf-8")

    context_pipeline._validate_description_navigation(context)


def test_candidate_allows_relative_source_link_outside_context(tmp_path: Path) -> None:
    """Provider Markdown may link to a source file outside the managed Context."""

    context = tmp_path / "context"
    context.mkdir()
    page = context / "sources" / "feishu" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text("See [the source](../../../../workdir/source.py).\n", encoding="utf-8")

    context_pipeline._validate_description_navigation(context)


def test_agent_candidate_allows_unresolved_links_outside_sandbox(tmp_path: Path) -> None:
    context = tmp_path / "sandbox" / "context"
    page = context / "sources" / "feishu" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text("See [the original](../../../../external/source.md).\n", encoding="utf-8")

    _validate_agent_candidate(
        context,
        baseline={},
        changed_paths={"sources/feishu/page.md"},
        require_description=False,
    )


def test_candidate_allows_drive_relative_source_link(tmp_path: Path) -> None:
    """A provider code snippet may contain a drive-relative Markdown target."""

    context = tmp_path / "context"
    context.mkdir()
    page = context / "topics" / "page.md"
    page.parent.mkdir()
    page.write_text(r"See [the code](D:workdir\agent-core\module.py).\n", encoding="utf-8")

    context_pipeline._validate_description_navigation(context)


def test_candidate_allows_absolute_link_in_ordinary_page(tmp_path: Path) -> None:
    context = tmp_path / "context"
    page = context / "topics" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text("See [the source](C:/outside/source.md).\n", encoding="utf-8")

    context_pipeline._validate_description_navigation(context)


@pytest.mark.parametrize("target", ["missing.md", "../../outside.md"])
def test_description_navigation_must_resolve_inside_context(tmp_path: Path, target: str) -> None:
    context = tmp_path / "context"
    context.mkdir()
    (context / "description.md").write_text(f"See [topic]({target}).\n", encoding="utf-8")

    with pytest.raises(Exception) as raised:
        context_pipeline._validate_description_navigation(context)

    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR


def test_description_navigation_accepts_verified_source_metadata_links(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    root_link = _source_link(
        page_relative="description.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    nested_link = _source_link(
        page_relative="topics/description.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    _write_context_pages(
        candidate,
        {
            "description.md": f"# Context\n\n- [Evidence]({root_link.split('](', 1)[1][:-1]})\n",
            "topics/description.md": f"# Topics\n\n- [Evidence]({nested_link.split('](', 1)[1][:-1]})\n",
        },
    )

    context_pipeline._validate_description_navigation(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
    )


def test_agent_candidate_accepts_verified_source_metadata_in_descriptions(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    root_link = _source_link(
        page_relative="description.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    _write_context_pages(candidate, {"description.md": f"# Context\n\n{root_link}\n"})

    _validate_agent_candidate(
        candidate,
        baseline=context_pipeline._snapshot_managed_files(candidate),
        changed_paths=set(),
        baseline_root=final_context_root,
        final_context_root=final_context_root,
        source_root=source_root,
    )


@pytest.mark.parametrize("target", ["../source-meta/src_missing.md", "../other/metadata.md"])
def test_description_navigation_rejects_unverified_source_metadata_links(
    tmp_path: Path,
    target: str,
) -> None:
    candidate, final_context_root, source_root, _ = _reference_graph_roots(tmp_path)
    _write_context_pages(candidate, {"description.md": f"# Context\n\n- [Evidence]({target})\n"})

    with pytest.raises(Exception) as raised:
        context_pipeline._validate_description_navigation(
            candidate,
            final_context_root=final_context_root,
            source_root=source_root,
        )

    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR


def test_agent_json_parser_accepts_fenced_and_double_encoded_json() -> None:
    expected = {"pages": {"topics/page.md": "# Page"}}
    assert (
        _load_agent_json(
            '```json\n{"pages": {"topics/page.md": "# Page"}}\n```',
            error_message="invalid",
        )
        == expected
    )
    assert _load_agent_json(json.dumps(json.dumps(expected)), error_message="invalid") == expected


def test_balanced_validation_details_redact_unix_unc_and_url_secrets() -> None:
    error = build_error(
        StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR,
        error_msg=(
            "token=secret url=https://user:pass@example.test/path?access_token=hidden&x=1 "
            "unix=/tmp/private.txt unc=\\\\server\\share\\private.txt"
        ),
    )

    details = _bounded_validation_errors(error)
    rendered = " ".join(details)
    assert "secret" not in rendered
    assert "user:pass" not in rendered
    assert "hidden" not in rendered
    assert "/tmp/private.txt" not in rendered
    assert "\\\\server\\share\\private.txt" not in rendered


@pytest.mark.asyncio
async def test_direct_agent_prompt_and_inputs_do_not_expose_prescribed_fallback_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    batch = _batch(
        content="BODY_SENTINEL should remain source content only.",
        original_ref="https://user:TOP_SECRET@example.test/private/route-note.md?token=HIDDEN",
    )
    source_id = upsert_source_metadata(
        tmp_path / "workspace" / "source-meta",
        batch.items[0],
        provider="github",
        service_id="github-service",
        observed_at="2026-06-12T00:00:00Z",
    )
    captured: dict[str, object] = {}

    async def failed_agent(*, messages: list[object], sandbox_path: Path, **kwargs: object) -> str:
        del kwargs
        content = str(getattr(messages[0], "content", ""))
        captured["payload"] = json.loads(content.rsplit("\n", maxsplit=1)[-1])
        captured["briefing"] = (sandbox_path / "inputs" / "briefing.md").read_text(encoding="utf-8")
        metadata_path = next((sandbox_path / "inputs" / "records").rglob("metadata.json"))
        captured["metadata"] = json.loads(metadata_path.read_text(encoding="utf-8"))
        raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg="invalid output")

    async def failed_balanced(**kwargs: object) -> tuple[set[str], int]:
        del kwargs
        raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg="invalid output")

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", failed_agent)
    monkeypatch.setattr(service, "_filesystem_balanced_model_attempt", failed_balanced)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed: dict[str, object] = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "BM25 检索实践",
                "markdown": "BM25 检索与排序。",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    with pytest.raises(ExecutionError, match="invalid output"):
        await service._filesystem_with_fallback(
            run_id="run-progress",
            processed=processed,
            sandbox=sandbox,
            batch=batch,
            provider="feishu",
            run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
            source_ids_by_logical_id={"notes/one": source_id},
        )

    payload = cast(dict[str, object], captured["payload"])
    previews = cast(list[dict[str, object]], payload["document_previews"])
    assert "fallback_route" not in previews[0]
    metadata = cast(dict[str, object], captured["metadata"])
    assert "fallback_route" not in metadata
    assert "fallback_route" not in str(captured["briefing"])
    route_projection = json.dumps({"payload": previews[0], "metadata": metadata}, ensure_ascii=False)
    for forbidden in ("TOP_SECRET", "HIDDEN", "BODY_SENTINEL", "飞书", "2026年09月"):
        assert forbidden not in route_projection


@pytest.mark.asyncio
async def test_filesystem_agent_undeclared_root_is_a_non_fallback_security_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
            }
        ],
        "deleted_ids": [],
    }

    async def unsafe_filesystem_agent(*, sandbox_path: Path, validate_result: Any, **kwargs: object) -> str:
        del kwargs
        (sandbox_path / "context" / "description.md").parent.mkdir(parents=True, exist_ok=True)
        (sandbox_path / "context" / "description.md").write_text("# Context\n", encoding="utf-8")
        (sandbox_path / "context" / "page.md").write_text("# Page\n\n[[ref:0]]\n", encoding="utf-8")
        (sandbox_path / "undeclared-output").mkdir()
        validate_result("done", sandbox_path)
        return "done"

    monkeypatch.setattr(
        "openjiuwen.harness.personal_context.context_pipeline.run_personal_context_agent", unsafe_filesystem_agent
    )
    with pytest.raises(Exception) as raised:
        await service._filesystem_with_fallback(
            run_id="run-progress",
            processed=processed,
            sandbox=sandbox,
            batch=_batch(),
        )
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR


@pytest.mark.asyncio
async def test_filesystem_agent_content_validation_can_fallback_to_balanced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    source_id = _write_atomic_source(tmp_path / "workspace" / "source-meta")
    existing_context = tmp_path / "workspace" / "context"
    existing_topic = existing_context / "既有主题"
    existing_topic.mkdir(parents=True)
    (existing_context / "description.md").write_text(
        "# Context\n\n- [既有主题](既有主题/description.md)\n", encoding="utf-8"
    )
    (existing_topic / "description.md").write_text("# 既有主题\n\n- [既有页面](既有页面.md)\n", encoding="utf-8")
    existing_page = existing_topic / "既有页面.md"
    existing_page.write_text("# 既有页面\n\n既有内容。[[ref:0]]\n", encoding="utf-8")
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text. [[ref:0]]\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    async def failed_agent(*, sandbox_path: Path, validate_result: Any, **kwargs: object) -> str:
        del kwargs
        page = sandbox_path / "context" / "topics" / "agent.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("This invalid page has no heading.\n[[ref:0]]\n", encoding="utf-8")
        (sandbox_path / "context" / "description.md").write_text("description", encoding="utf-8")
        errors = validate_result("done", sandbox_path)
        if errors:
            raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg=errors[0], details={"repair_exhausted": True})
        return "done"

    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline.run_personal_context_agent", failed_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "Balanced filesystem summary.",
                        "page_title": "Balanced filesystem page",
                        "keywords": [str("Balanced filesystem page")[:40]],
                    }
                ],
            }
        )
    ]
    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline.Model", _FakeDirectModel)
    balanced_options: dict[str, object] = {}
    original_balanced_attempt = service._filesystem_balanced_model_attempt

    async def capture_balanced_attempt(**kwargs: object) -> tuple[set[str], int]:
        balanced_options.update(kwargs)
        return await original_balanced_attempt(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(service, "_filesystem_balanced_model_attempt", capture_balanced_attempt)

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        source_ids_by_logical_id={"notes/one": source_id},
        alias_targets={"[[ref:0]]": source_id},
        provider="feishu",
        run_time=datetime(2026, 9, 4, tzinfo=timezone.utc),
    )

    assert result == "balanced"
    assert len(_FakeDirectModel.instances) == 1
    assert balanced_options["preserve_existing_paths"] is True
    assert balanced_options["provider"] == "feishu"
    assert balanced_options["run_time"] == datetime(2026, 9, 4, tzinfo=timezone.utc)
    assert processed["_filesystem_capacity_exempt"] is True
    assert (sandbox / "context" / "既有主题" / "既有页面.md").is_file()


@pytest.mark.asyncio
async def test_agent_originated_fallback_preserves_over_capacity_existing_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("agent", max_pages_per_directory=1, max_subdirectories_per_directory=2),
        input_queue=asyncio.Queue(),
    )
    formal_context = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    legacy_source_id = _write_atomic_source(source_root, locator="file:///sources/legacy.md")
    incoming_source_id = _write_atomic_source(
        source_root,
        locator="notes/fallback",
        title="降级输入",
        provider="local_files",
        observed_at="2026-09-05T00:00:00Z",
    )
    existing_topic = formal_context / "原路径"
    legacy_directory = formal_context / "既有来源" / "本地资料"
    existing_topic.mkdir(parents=True)
    legacy_directory.mkdir(parents=True)
    legacy_filename = "旧来源页.md"
    for name in ("页面一.md", "页面二.md"):
        (existing_topic / name).write_text(f"# {name[:-3]}\n\n既有内容。\n", encoding="utf-8")
    legacy_page = legacy_directory / legacy_filename
    legacy_page.write_text(
        context_pipeline._rules_source_page(
            {
                "logical_id": "file:///sources/legacy.md",
                "title": "旧来源页",
                "markdown": "旧正文。",
            },
            source_id=legacy_source_id,
            summary_override="旧摘要。",
        ),
        encoding="utf-8",
    )
    context_pipeline._render_context_navigation(formal_context)
    context_pipeline._validate_candidate(
        formal_context,
        final_context_root=formal_context,
        source_root=source_root,
        max_pages_per_directory=1,
        max_subdirectories_per_directory=2,
        capacity_exempt=True,
    )

    async def failed_agent(*, sandbox_path: Path, **kwargs: object) -> str:
        _exhausted_agent_result(sandbox_path, kwargs["validate_result"])

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", failed_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "降级摘要。",
                        "page_title": "降级页面",
                        "keywords": [str("降级页面")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed: dict[str, object] = {
        "documents": [
            {
                "logical_id": "notes/fallback",
                "revision_id": "rev-1",
                "title": "降级输入",
                "markdown": "降级输入内容。\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        source_ids_by_logical_id={"notes/fallback": incoming_source_id},
    )

    assert result == "balanced"
    assert (sandbox / "context" / "原路径" / "页面一.md").is_file()
    assert (sandbox / "context" / "原路径" / "页面二.md").is_file()
    assert (sandbox / "context" / "既有来源" / "本地资料" / legacy_filename).is_file()
    assert processed["_filesystem_preserve_existing_paths"] is True
    assert processed["_filesystem_capacity_exempt"] is True
    assert not (sandbox / "context" / "rogue.md").exists()


def _recluster_sandbox(tmp_path: Path) -> tuple[ContextPipelineService, Path, Path]:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    (tmp_path / "workspace" / "source-meta").mkdir(parents=True)
    sandbox = tmp_path / "sandbox"
    context_root = sandbox / "context"
    topic = context_root / "旧主题"
    topic.mkdir(parents=True)
    (context_root / "description.md").write_text("# Context\n", encoding="utf-8")
    (topic / "description.md").write_text("# 旧主题\n", encoding="utf-8")
    (topic / "页面一.md").write_text("# 页面一\n\n[页面二](页面二.md)\n", encoding="utf-8")
    (topic / "页面二.md").write_text("# 页面二\n\n正文。\n", encoding="utf-8")
    (topic / "页面三.md").write_text("# 页面三\n\n保留内容。\n", encoding="utf-8")
    context_pipeline._render_context_navigation(context_root)
    return service, sandbox, context_root


@pytest.mark.asyncio
async def test_agent_recluster_plan_proposes_capacity_fix_without_touching_tree(tmp_path: Path) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("agent", max_pages_per_directory=2, max_subdirectories_per_directory=2),
        input_queue=asyncio.Queue(),
    )
    (tmp_path / "workspace" / "source-meta").mkdir(parents=True)
    sandbox = tmp_path / "sandbox"
    context_root = sandbox / "context"
    crowded = context_root / "拥挤主题"
    crowded.mkdir(parents=True)
    (context_root / "description.md").write_text("# Context\n", encoding="utf-8")
    (crowded / "description.md").write_text("# 拥挤主题\n", encoding="utf-8")
    for index in range(1, 4):
        (crowded / f"页面{index}.md").write_text(f"# 页面{index}\n\n关于主题 {index} 的既有内容。\n", encoding="utf-8")
    single = context_root / "单页主题"
    single.mkdir()
    (single / "description.md").write_text("# 单页主题\n", encoding="utf-8")
    (single / "一页.md").write_text("# 一页\n\n单页内容。\n", encoding="utf-8")
    context_pipeline._render_context_navigation(context_root)
    before = {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")}

    plan, _apply = service._agent_recluster_hooks(sandbox)
    planned = await plan(["拥挤主题"])
    mapping = planned["mapping"]

    # The crowded directory holds 3 pages over the configured 2-page capacity,
    # so the planner must propose moving at least one page; planning itself is
    # read-only and the agent reviews the JSON before anything is applied.
    assert mapping
    assert all(key.startswith("拥挤主题/") and key.endswith(".md") for key in mapping)
    assert all(value.endswith(".md") and "/" in value.strip("/") for value in mapping.values())
    assert {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")} == before
    assert (await plan(["单页主题"]))["mapping"] == {}


@pytest.mark.asyncio
async def test_agent_recluster_apply_moves_pages_rewrites_links_and_preserves_unmapped(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    _plan, apply = service._agent_recluster_hooks(sandbox)

    changed = await apply(
        {"旧主题/页面一.md": "新主题/页面一.md", "旧主题/页面二.md": "新主题/子组/页面二.md"},
        ["旧主题"],
    )

    assert changed
    assert (context_root / "新主题" / "页面一.md").is_file()
    assert (context_root / "新主题" / "子组" / "页面二.md").is_file()
    rewritten = (context_root / "新主题" / "页面一.md").read_text(encoding="utf-8")
    assert "[页面二](子组/页面二.md)" in rewritten
    # Pages absent from the mapping stay put: partial, agent-edited mappings are legal.
    assert (context_root / "旧主题" / "页面三.md").is_file()
    assert "新主题" in (context_root / "description.md").read_text(encoding="utf-8")
    context_pipeline._validate_description_navigation(
        context_root,
        final_context_root=context_root,
        source_root=tmp_path / "workspace" / "source-meta",
    )

    await apply({"旧主题/页面三.md": "新主题/页面三.md"}, ["旧主题"])

    assert not (context_root / "旧主题").exists()
    assert "旧主题" not in (context_root / "description.md").read_text(encoding="utf-8")
    context_pipeline._validate_description_navigation(
        context_root,
        final_context_root=context_root,
        source_root=tmp_path / "workspace" / "source-meta",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mapping", "match"),
    [
        ({}, "empty"),
        ({"旧主题/description.md": "新主题/description.md"}, "description.md"),
        ({"旧主题/页面一.md": "新主题/页面一.txt"}, ".md extension"),
        ({"旧主题/页面一.md": "页面一.md"}, "directly under context"),
        ({"单页主题/一页.md": "新主题/一页.md"}, "outside the selected scope"),
        (
            {"旧主题/页面一.md": "新主题/同名.md", "旧主题/页面二.md": "新主题/同名.md"},
            "duplicated",
        ),
    ],
)
async def test_agent_recluster_apply_preflight_rejects_unsafe_mappings(
    tmp_path: Path,
    mapping: dict[str, str],
    match: str,
) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    single = context_root / "单页主题"
    single.mkdir()
    (single / "一页.md").write_text("# 一页\n", encoding="utf-8")
    before = {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")}
    _plan, apply = service._agent_recluster_hooks(sandbox)

    with pytest.raises(BaseError, match=match):
        await apply(mapping, ["旧主题"])

    assert {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")} == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope_paths", "match"),
    [
        (["不存在"], "not a directory"),
        ([".."], "unsafe"),
        (["旧主题/页面一.md"], "not a directory"),
    ],
)
async def test_agent_recluster_scope_must_stay_inside_context(
    tmp_path: Path,
    scope_paths: list[str],
    match: str,
) -> None:
    service, sandbox, _context_root = _recluster_sandbox(tmp_path)
    plan, apply = service._agent_recluster_hooks(sandbox)

    with pytest.raises(BaseError, match=match):
        await plan(scope_paths)
    with pytest.raises(BaseError, match=match):
        await apply({"旧主题/页面一.md": "新主题/页面一.md"}, scope_paths)


@pytest.mark.asyncio
async def test_agent_recluster_scope_rejects_empty_directory(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    (context_root / "空目录").mkdir()
    plan, apply = service._agent_recluster_hooks(sandbox)

    with pytest.raises(BaseError, match="empty directory"):
        await plan(["空目录"])
    with pytest.raises(BaseError, match="empty directory"):
        await apply({"旧主题/页面一.md": "新主题/页面一.md"}, ["空目录"])


def _recluster_directory_sandbox(tmp_path: Path) -> tuple[ContextPipelineService, Path, Path]:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    (tmp_path / "workspace" / "source-meta").mkdir(parents=True)
    sandbox = tmp_path / "sandbox"
    context_root = sandbox / "context"
    context_root.mkdir(parents=True)
    (context_root / "description.md").write_text("# Context\n", encoding="utf-8")
    coffee_body = "咖啡研磨水温粉水比萃取注水闷蒸风味滤杯手冲壶豆子烘焙酸度甜感醇度干净度余韵浓度杯测产地。"
    for name, heading, body in (
        ("咖啡手冲", "咖啡冲煮", coffee_body),
        ("咖啡拉花", "咖啡冲煮", coffee_body),
        ("爬虫笔记", "爬虫采集", "请求解析代理入库调度反爬中间件管道去重增量。"),
    ):
        directory = context_root / name
        directory.mkdir()
        (directory / "description.md").write_text(f"# {heading}\n\n{body}\n", encoding="utf-8")
        (directory / "第一页.md").write_text(f"# {heading}第一页\n\n{body}\n", encoding="utf-8")
        (directory / "第二页.md").write_text(f"# {heading}第二页\n\n{body}\n", encoding="utf-8")
    context_pipeline._render_context_navigation(context_root)
    return service, sandbox, context_root


@pytest.mark.asyncio
async def test_agent_recluster_plan_groups_directories_without_embedder(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_directory_sandbox(tmp_path)
    before = {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")}
    plan, _apply = service._agent_recluster_hooks(sandbox)

    mapping = (await plan(["."]))["mapping"]

    # The two coffee directories cluster into one new group as whole-directory
    # entries; the unrelated crawler directory shares no cluster and stays put.
    assert set(mapping) == {"咖啡手冲", "咖啡拉花"}
    groups = {PurePosixPath(value).parent.as_posix() for value in mapping.values()}
    assert len(groups) == 1
    group = groups.pop()
    assert len(PurePosixPath(group).parts) == 1
    assert mapping["咖啡手冲"] == f"{group}/咖啡手冲"
    assert mapping["咖啡拉花"] == f"{group}/咖啡拉花"
    assert {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")} == before


@pytest.mark.asyncio
async def test_agent_recluster_plan_with_embedder_anchors_groups_under_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, sandbox, context_root = _recluster_directory_sandbox(tmp_path)
    scope = context_root / "父目录"
    scope.mkdir()
    for name in ("咖啡手冲", "咖啡拉花", "爬虫笔记"):
        (context_root / name).rename(scope / name)
    context_pipeline._render_context_navigation(context_root)
    service._embedding = cast(Any, object())

    async def fake_embed(texts: object) -> list[list[float]]:
        return [[-1.0, 0.0] if "爬虫" in str(text) else [1.0, 0.0] for text in cast(list[str], texts)]

    monkeypatch.setattr(service, "_embed_semantic_texts", fake_embed)
    plan, _apply = service._agent_recluster_hooks(sandbox)

    mapping = (await plan(["父目录"]))["mapping"]

    assert set(mapping) == {"父目录/咖啡手冲", "父目录/咖啡拉花"}
    groups = {PurePosixPath(value).parent.as_posix() for value in mapping.values()}
    assert len(groups) == 1
    group = groups.pop()
    assert PurePosixPath(group).parent.as_posix() == "父目录"
    assert mapping["父目录/咖啡手冲"] == f"{group}/咖啡手冲"
    assert mapping["父目录/咖啡拉花"] == f"{group}/咖啡拉花"


@pytest.mark.asyncio
async def test_agent_recluster_plan_with_group_names_files_items_into_named_groups(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_directory_sandbox(tmp_path)
    before = {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")}
    plan, _apply = service._agent_recluster_hooks(sandbox)

    planned = await plan(["."], ["咖啡", "爬虫"])

    mapping = planned["mapping"]
    # Each item files into the semantically matching named group; every group
    # becomes one new directory under the scope root.
    assert mapping["咖啡手冲"] == "咖啡/咖啡手冲"
    assert mapping["咖啡拉花"] == "咖啡/咖啡拉花"
    assert mapping["爬虫笔记"] == "爬虫/爬虫笔记"
    assert planned["unassigned"] == []
    assert planned["over_capacity"] == []
    assert {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")} == before


@pytest.mark.asyncio
async def test_agent_recluster_plan_with_group_names_pins_matching_directory(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_directory_sandbox(tmp_path)
    plan, _apply = service._agent_recluster_hooks(sandbox)

    planned = await plan(["."], ["咖啡手冲", "新口味"])

    mapping = planned["mapping"]
    # 咖啡手冲 names an in-scope directory: it stays put and its coffee peer
    # is filed into it.  爬虫笔记 matches neither group and is reported as
    # unassigned instead of being forced into a group.
    assert "咖啡手冲" not in mapping
    assert mapping["咖啡拉花"] == "咖啡手冲/咖啡拉花"
    assert planned["unassigned"] == ["爬虫笔记"]
    assert planned["over_capacity"] == []


@pytest.mark.asyncio
async def test_agent_recluster_plan_with_group_names_reports_projected_over_capacity(tmp_path: Path) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("agent", max_pages_per_directory=2, max_subdirectories_per_directory=2),
        input_queue=asyncio.Queue(),
    )
    (tmp_path / "workspace" / "source-meta").mkdir(parents=True)
    sandbox = tmp_path / "sandbox"
    context_root = sandbox / "context"
    context_root.mkdir(parents=True)
    (context_root / "description.md").write_text("# Context\n", encoding="utf-8")
    for index in range(1, 4):
        (context_root / f"咖啡页面{index}.md").write_text(
            f"# 咖啡页面{index}\n\n咖啡研磨水温粉水比萃取注水闷蒸风味滤杯手冲。\n",
            encoding="utf-8",
        )
    context_pipeline._render_context_navigation(context_root)
    plan, _apply = service._agent_recluster_hooks(sandbox)

    planned = await plan(["."], ["咖啡"])

    mapping = planned["mapping"]
    assert set(mapping) == {f"咖啡页面{index}.md" for index in range(1, 4)}
    assert all(value.startswith("咖啡/") for value in mapping.values())
    assert planned["unassigned"] == []
    over_capacity = planned["over_capacity"]
    assert len(over_capacity) == 1
    assert "3 ordinary pages" in over_capacity[0]


@pytest.mark.asyncio
async def test_agent_recluster_apply_moves_whole_directory_preserving_descriptions(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    topic = context_root / "旧主题"
    nested = topic / "子组"
    nested.mkdir()
    (nested / "深页.md").write_text("# 深页\n\n[页面一](../页面一.md)\n", encoding="utf-8")
    (nested / "description.md").write_text("# 子组\n\n子组简介。\n", encoding="utf-8")
    (topic / "description.md").write_text("# 旧主题\n\n手工简介。\n", encoding="utf-8")
    shell = context_root / "纯嵌套"
    (shell / "内层").mkdir(parents=True)
    (shell / "description.md").write_text("# 纯嵌套\n\n嵌套简介。\n", encoding="utf-8")
    (shell / "内层" / "深页.md").write_text("# 深页\n\n内容。\n", encoding="utf-8")
    context_pipeline._render_context_navigation(context_root)
    _plan, apply = service._agent_recluster_hooks(sandbox)

    changed = await apply({"旧主题": "新组/旧主题", "纯嵌套": "新组/纯嵌套"}, ["."])

    assert changed
    assert (context_root / "新组" / "旧主题" / "页面一.md").is_file()
    assert (context_root / "新组" / "旧主题" / "子组" / "深页.md").is_file()
    assert (context_root / "新组" / "纯嵌套" / "内层" / "深页.md").is_file()
    assert not (context_root / "旧主题").exists()
    # 纯嵌套 never held a direct page: its description-only husk is cleaned too.
    assert not (context_root / "纯嵌套").exists()
    topic_description = (context_root / "新组" / "旧主题" / "description.md").read_text(encoding="utf-8")
    assert "手工简介。" in topic_description
    nested_description = (context_root / "新组" / "旧主题" / "子组" / "description.md").read_text(encoding="utf-8")
    assert "子组简介。" in nested_description
    shell_description = (context_root / "新组" / "纯嵌套" / "内层" / "description.md").read_text(encoding="utf-8")
    assert "嵌套简介。" in shell_description
    page = (context_root / "新组" / "旧主题" / "页面一.md").read_text(encoding="utf-8")
    assert "[页面二](页面二.md)" in page
    deep_page = (context_root / "新组" / "旧主题" / "子组" / "深页.md").read_text(encoding="utf-8")
    assert "[页面一](../页面一.md)" in deep_page
    assert "新组" in (context_root / "description.md").read_text(encoding="utf-8")
    context_pipeline._validate_description_navigation(
        context_root,
        final_context_root=context_root,
        source_root=tmp_path / "workspace" / "source-meta",
    )


@pytest.mark.asyncio
async def test_agent_recluster_apply_moves_directory_into_existing_directory(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    single = context_root / "单页主题"
    single.mkdir()
    (single / "一页.md").write_text("# 一页\n", encoding="utf-8")
    context_pipeline._render_context_navigation(context_root)
    _plan, apply = service._agent_recluster_hooks(sandbox)

    await apply({"旧主题": "单页主题/旧主题"}, ["."])

    assert (context_root / "单页主题" / "旧主题" / "页面一.md").is_file()
    assert (context_root / "单页主题" / "一页.md").is_file()
    assert not (context_root / "旧主题").exists()
    context_pipeline._validate_description_navigation(
        context_root,
        final_context_root=context_root,
        source_root=tmp_path / "workspace" / "source-meta",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mapping", "scope_paths", "match"),
    [
        ({"旧主题": "新组"}, ["."], "Context directories cannot be placed directly under context/"),
        ({"旧主题": "旧主题/子/旧主题"}, ["."], "into itself"),
        ({"不存在的目录": "新组/不存在的目录"}, ["."], "source directory is invalid"),
        ({"单页主题": "新组/单页主题"}, ["旧主题"], "outside the selected scope"),
        ({"旧主题": "组/旧主题", "旧主题/子组": "组/旧主题/子组"}, ["."], "directory entries cannot be nested"),
        ({"旧主题": "组/旧主题", "单页主题": "组/旧主题/单页主题"}, ["."], "directory targets cannot be nested"),
        ({"旧主题": "单页主题/旧主题", "单页主题": "组/单页主题"}, ["."], "into a directory being moved"),
        (
            {"旧主题": "组/旧主题", "旧主题/页面一.md": "组/页面一.md"},
            ["."],
            "page entries cannot be inside a moved directory",
        ),
        (
            {"旧主题": "组/旧主题", "单页主题/一页.md": "旧主题/一页.md"},
            ["."],
            "page targets cannot be inside a moved directory",
        ),
        ({"旧主题": "组/同名", "单页主题": "组/同名"}, ["."], "directory targets are duplicated"),
        ({"空壳目录": "组/空壳目录"}, ["."], "has no pages to move"),
        ({"旧主题": "待整理/旧主题"}, ["."], "into a reserved directory"),
        ({"旧主题/页面一.md": "组/页面一"}, ["."], ".md extension"),
    ],
)
async def test_agent_recluster_apply_preflight_rejects_unsafe_directory_mappings(
    tmp_path: Path,
    mapping: dict[str, str],
    scope_paths: list[str],
    match: str,
) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    single = context_root / "单页主题"
    single.mkdir()
    (single / "一页.md").write_text("# 一页\n", encoding="utf-8")
    nested = context_root / "旧主题" / "子组"
    nested.mkdir()
    (nested / "深页.md").write_text("# 深页\n", encoding="utf-8")
    shell = context_root / "空壳目录"
    shell.mkdir()
    (shell / "description.md").write_text("# 空壳目录\n", encoding="utf-8")
    before = {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")}
    _plan, apply = service._agent_recluster_hooks(sandbox)

    with pytest.raises(BaseError, match=match):
        await apply(mapping, scope_paths)

    assert {path.relative_to(context_root).as_posix() for path in context_root.rglob("*")} == before


@pytest.mark.asyncio
async def test_agent_recluster_apply_preflight_rejects_directory_with_non_markdown_file(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    (context_root / "旧主题" / "图片.png").write_bytes(b"png")
    _plan, apply = service._agent_recluster_hooks(sandbox)

    with pytest.raises(BaseError, match="may only contain Markdown files"):
        await apply({"旧主题": "组/旧主题"}, ["."])


@pytest.mark.asyncio
async def test_agent_recluster_apply_preflight_rejects_reserved_source_directory(tmp_path: Path) -> None:
    service, sandbox, context_root = _recluster_sandbox(tmp_path)
    pending = context_root / "待整理"
    pending.mkdir()
    (pending / "杂页.md").write_text("# 杂页\n", encoding="utf-8")
    _plan, apply = service._agent_recluster_hooks(sandbox)

    with pytest.raises(BaseError, match="cannot move a reserved directory"):
        await apply({"待整理": "组/待整理"}, ["."])


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_profile", ["balanced", "rules"])
async def test_agent_fallback_preserves_every_baseline_path_and_uses_page_metadata_pending_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fallback_profile: str,
) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("agent", max_pages_per_directory=2, max_subdirectories_per_directory=2),
        input_queue=asyncio.Queue(),
    )
    formal_context = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    crowded = formal_context / "稳定原路径"
    crowded.mkdir(parents=True)
    for name in ("既有一.md", "既有二.md"):
        (crowded / name).write_text(f"# {name[:-3]}\n\n既有语义内容。\n", encoding="utf-8")
    legacy_source_id = _write_atomic_source(
        source_root,
        locator="file:///sources/legacy-low.md",
        title="2025",
        provider="local_files",
        observed_at="2026-06-12T00:00:00Z",
    )
    existing_pending_relative = "待整理/本地文件/2026年06月/2025.md"
    _write_partition_page(
        formal_context,
        source_root,
        relative=existing_pending_relative,
        source_id=legacy_source_id,
        title="2025",
        body="123 2025-06-12",
    )
    context_pipeline._render_context_navigation(formal_context)
    context_pipeline._validate_candidate(
        formal_context,
        final_context_root=formal_context,
        source_root=source_root,
        max_pages_per_directory=1,
        max_subdirectories_per_directory=2,
        capacity_exempt=True,
    )
    baseline_entries = {
        path.relative_to(formal_context).as_posix(): path.is_dir()
        for path in [formal_context, *formal_context.rglob("*")]
    }
    partition_validation_calls: list[tuple[Path, Mapping[str, object]]] = []
    validate_partition = context_pipeline._validate_context_partition_integrity

    def track_partition_validation(context_root: Path, **kwargs: object) -> None:
        partition_validation_calls.append((context_root, kwargs))
        validate_partition(context_root, **kwargs)

    monkeypatch.setattr(context_pipeline, "_validate_context_partition_integrity", track_partition_validation)

    async def failed_agent(*, sandbox_path: Path, **kwargs: object) -> str:
        _exhausted_agent_result(sandbox_path, kwargs["validate_result"])

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", failed_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "低置信来源的有界摘要。",
                        "page_title": "模型生成可读标题",
                        "keywords": [str("模型生成可读标题")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    if fallback_profile == "rules":
        _FakeDirectModel.outputs = ["not-json", "not-json"]
    incoming_locator = "file:///sources/2026.md"
    incoming_source_id = _write_atomic_source(
        source_root,
        locator=incoming_locator,
        title="Page Content",
        provider="github",
        observed_at="2026-06-03T00:00:00Z",
    )
    processed: dict[str, object] = {
        "documents": [
            {
                "logical_id": incoming_locator,
                "revision_id": "rev-new",
                "title": "Page Content",
                "markdown": "123 2026\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        provider="feishu",
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        source_ids_by_logical_id={incoming_locator: incoming_source_id},
    )

    # No legal model result was applied to this deterministic low-confidence page.
    assert result == "rules"
    candidate = sandbox / "context"
    for relative, is_directory in baseline_entries.items():
        path = candidate / relative
        assert path.is_dir() if is_directory else path.is_file()
    assert (candidate / existing_pending_relative).is_file()
    incoming_page = context_pipeline._managed_pages_by_source(candidate)[incoming_source_id]
    incoming_relative = incoming_page.relative_to(candidate).as_posix()
    assert incoming_relative.startswith("待整理/GitHub/2026年06月/")
    assert "飞书" not in incoming_relative
    assert "2026年09月" not in incoming_relative
    assert not (candidate / "Agent失败残留.md").exists()
    assert processed["_filesystem_capacity_exempt"] is True
    assert len(_FakeDirectModel.instances) == 1
    assert len(partition_validation_calls) == 1
    validated_root, validation_kwargs = partition_validation_calls[0]
    assert validated_root == candidate
    assert validation_kwargs["repairable"] is True
    assert validation_kwargs["baseline_path_by_identity"]


@pytest.mark.asyncio
async def test_direct_balanced_cannot_launder_new_deterministic_fallback_with_model_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("balanced"),
        input_queue=asyncio.Queue(),
    )
    source_root = tmp_path / "workspace" / "source-meta"
    locator = "file:///sources/2026.md"
    source_id = _write_atomic_source(
        source_root,
        locator=locator,
        title="Page Content",
        provider="github",
        observed_at="2026-06-03T00:00:00Z",
    )
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "模型生成的检索摘要。",
                        "page_title": "BM25 检索实践",
                        "keywords": [str("BM25 检索实践")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)
    processed: dict[str, object] = {
        "documents": [
            {
                "logical_id": locator,
                "revision_id": "rev-new",
                "title": "Page Content",
                "markdown": "123 2026\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }
    assert (
        context_pipeline._prospective_rules_page_partition(
            cast(Mapping[str, object], cast(list[object], processed["documents"])[0]),
            source_root=source_root,
            source_id=source_id,
        )[0]
        == "fallback"
    )
    sandbox = tmp_path / "sandbox-direct-balanced-low"
    sandbox.mkdir()

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        provider="feishu",
        run_time=datetime(2026, 9, 20, tzinfo=timezone.utc),
        source_ids_by_logical_id={locator: source_id},
    )

    assert result == "rules"
    incoming_page = context_pipeline._managed_pages_by_source(sandbox / "context")[source_id]
    incoming_relative = incoming_page.relative_to(sandbox / "context").as_posix()
    assert incoming_relative.startswith("待整理/GitHub/2026年06月/")
    assert "BM25" not in incoming_page.read_text(encoding="utf-8")
    assert len(_FakeDirectModel.instances) == 1


@pytest.mark.asyncio
async def test_direct_balanced_fallback_to_rules_reclusters_over_capacity_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("balanced", max_pages_per_directory=2, max_subdirectories_per_directory=2),
        input_queue=asyncio.Queue(),
    )
    formal_context = tmp_path / "workspace" / "context"
    crowded_topic = formal_context / "拥挤主题"
    crowded_topic.mkdir(parents=True)
    (formal_context / "description.md").write_text(
        "# Context\n\n- [拥挤主题](拥挤主题/description.md)\n", encoding="utf-8"
    )
    (crowded_topic / "description.md").write_text(
        "# 拥挤主题\n\n- [页面1](页面1.md)\n- [页面2](页面2.md)\n- [页面3](页面3.md)\n",
        encoding="utf-8",
    )
    for index in range(1, 4):
        (crowded_topic / f"页面{index}.md").write_text(
            f"# 页面{index}\n\n关于主题 {index} 的既有内容。\n", encoding="utf-8"
        )
    context_pipeline._render_context_navigation(formal_context)

    class FailingModel:
        def __init__(self, **kwargs: object) -> None:
            del kwargs

        async def invoke(self, messages: list[object], **kwargs: object) -> object:
            del messages, kwargs
            return "not-json"

    monkeypatch.setattr(context_pipeline, "Model", FailingModel)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed: dict[str, object] = {
        "documents": [
            {
                "logical_id": "notes/new",
                "revision_id": "rev-new",
                "title": "新增主题页面",
                "markdown": "新增主题内容。\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
    )

    assert result == "rules"
    assert processed["_filesystem_capacity_exempt"] is False
    candidate_context = sandbox / "context"
    for directory in [candidate_context, *[path for path in candidate_context.rglob("*") if path.is_dir()]]:
        ordinary_pages = [path for path in directory.glob("*.md") if path.name != "description.md" and path.is_file()]
        child_directories = [path for path in directory.iterdir() if path.is_dir()]
        assert len(ordinary_pages) <= 2
        assert len(child_directories) <= 2


@pytest.mark.asyncio
async def test_filesystem_agent_root_layout_failure_does_not_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    async def invalid_root_agent(*, sandbox_path: Path, validate_result: Any, **kwargs: object) -> str:
        del kwargs
        root_page = sandbox_path / "context" / "Agent 根层残留.md"
        root_page.parent.mkdir(parents=True, exist_ok=True)
        root_page.write_text("# Agent 根层残留\n\n[[ref:0]]\n", encoding="utf-8")
        (sandbox_path / "context" / "description.md").write_text(
            "# Context\n\n- [Agent 根层残留](<Agent 根层残留.md>)\n",
            encoding="utf-8",
        )
        errors = validate_result("done", sandbox_path)
        if errors:
            raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg=errors[0])
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", invalid_root_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "Balanced 重新整理后的摘要。",
                        "page_title": "Balanced 重新整理",
                        "keywords": [str("Balanced 重新整理")[:40]],
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    with pytest.raises(ExecutionError, match="root may only contain"):
        await service._filesystem_with_fallback(
            run_id="run-progress",
            processed=processed,
            sandbox=sandbox,
            batch=_batch(),
        )

    assert len(_page_model_calls()) == 0
    assert not list((tmp_path / "workspace" / "context").rglob("*.md"))


@pytest.mark.asyncio
async def test_filesystem_rules_fallback_discards_failed_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger=context_pipeline.__name__)
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    source_id = _write_atomic_source(tmp_path / "workspace" / "source-meta")
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    async def failed_agent(*, sandbox_path: Path, **kwargs: object) -> str:
        rogue = sandbox_path / "context" / "invalid" / "rogue.md"
        rogue.parent.mkdir(parents=True, exist_ok=True)
        rogue.write_text(
            "failed Agent candidate\n[[ref:0]]\n",
            encoding="utf-8",
        )
        _exhausted_agent_result(sandbox_path, kwargs["validate_result"])

    async def failed_balanced(**kwargs: object) -> tuple[set[str], int]:
        del kwargs
        rogue = sandbox / "context" / "balanced-rogue.md"
        rogue.parent.mkdir(parents=True, exist_ok=True)
        rogue.write_text("failed balanced candidate", encoding="utf-8")
        from openjiuwen.harness.personal_context._organization import quality_error
        raise quality_error("balanced_response", "two complete malformed responses", exhausted=True)

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", failed_agent)
    monkeypatch.setattr(service, "_filesystem_balanced_model_attempt", failed_balanced)

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        source_ids_by_logical_id={"notes/one": source_id},
        alias_targets={"[[ref:0]]": source_id},
    )

    assert result == "rules"
    assert sorted(entry.name for entry in sandbox.iterdir()) == ["context", "inputs"]
    assert not (sandbox / "context" / "invalid" / "rogue.md").exists()
    assert not (sandbox / "context" / "balanced-rogue.md").exists()
    source_page = next(iter(context_pipeline._managed_pages_by_source(sandbox / "context").values()))
    assert source_page.is_file()
    assert processed["_filesystem_candidate_prepared"] is True
    assert "capacity_exempt_due_to_agent_fallback=true actual_profile=rules" in caplog.text


@pytest.mark.asyncio
async def test_filesystem_agent_missing_markdown_link_does_not_force_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    async def failed_agent(*, sandbox_path: Path, validate_result: Any, **kwargs: object) -> str:
        del kwargs
        page = sandbox_path / "context" / "topics" / "agent.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("# Agent page\n\nSee [missing](missing.md). [[ref:0]]\n", encoding="utf-8")
        (page.parent / "description.md").write_text(
            "# Topics\n\n[Agent](agent.md)\n",
            encoding="utf-8",
        )
        (sandbox_path / "context" / "description.md").write_text(
            "# Context\n\n[Topics](topics/description.md)\n",
            encoding="utf-8",
        )
        errors = validate_result("done", sandbox_path)
        if errors:
            raise build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg=errors[0])
        return "done"

    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline.run_personal_context_agent", failed_agent)
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "pages": {"topics/balanced.md": "# Balanced\n\nBalanced filesystem page. [[ref:0]]"},
            }
        )
    ]
    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline.Model", _FakeDirectModel)

    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
    )

    assert result == "agent"
    assert _FakeDirectModel.instances == []


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_response", ["invalid_json", "empty_complete"])
async def test_balanced_invalid_output_repairs_once_at_same_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_response: str,
) -> None:
    from openjiuwen.core.foundation.llm import AssistantMessage

    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        AssistantMessage(content="", finish_reason="stop") if initial_response == "empty_complete" else "bad-1",
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "Corrected summary.",
                        "page_title": "Corrected page title",
                        "keywords": [str("Corrected page title")[:40]],
                    }
                ],
            }
        ),
    ]
    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline.Model", _FakeDirectModel)
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "balanced",
    }
    result = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
    )
    assert result == "balanced"
    calls = _page_model_calls()
    assert len(calls) == 2
    assert len(calls[0][0]) == 1
    assert json.loads(calls[1][0][0].content.rsplit("\n", 1)[1])["items"][0]["item_index"] == 0


@pytest.mark.asyncio
async def test_balanced_delete_only_skips_page_model_and_does_not_restore_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    source_id = _write_atomic_source(source_root)
    await context_pipeline._apply_rules_increment(
        context_root,
        provider="local",
        processed={
            "documents": [
                {
                    "logical_id": "notes/one",
                    "revision_id": "rev-1",
                    "title": "One",
                    "markdown": "Old processed body. [[ref:0]]\n",
                }
            ],
            "deleted_ids": [],
        },
        source_ids_by_logical_id={"notes/one": source_id},
        deleted_source_ids=set(),
        run_time=datetime(2026, 9, 2, tzinfo=timezone.utc),
        fallback_references=("[[ref:0]]",),
    )
    page_relative = (
        context_pipeline._managed_pages_by_source(context_root)[source_id].relative_to(context_root).as_posix()
    )

    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = []
    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline.Model", _FakeDirectModel)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed = {
        "documents": [],
        "blocks": [],
        "deleted_ids": ["notes/one"],
        "actual_profile": "balanced",
    }
    aliases = {"[[ref:0]]": source_id}

    assert (
        await service._filesystem_with_fallback(
            processed=processed,
            sandbox=sandbox,
            batch=_batch(),
            alias_targets=aliases,
            deleted_source_ids={source_id},
            service_id="local",
            run_id="run-progress",
        )
        == "rules"
    )
    await service._publish_processed(
        service_id="local",
        run_id="run-delete",
        batch=_batch(),
        processed=processed,
        sandbox=sandbox,
        alias_targets=aliases,
    )

    assert not (context_root / page_relative).exists()
    assert page_relative not in (context_root / "description.md").read_text(encoding="utf-8")
    assert _page_model_calls() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["io", "interrupted", "missing_response"])
async def test_balanced_request_failure_does_not_publish_rules_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from openjiuwen.core.foundation.llm import AssistantMessage

    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [{
        "io": OSError("disk failure"),
        "interrupted": AssistantMessage(content='{"items": [', finish_reason="length"),
        "missing_response": None,
    }[failure]]
    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline.Model", _FakeDirectModel)
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "balanced",
    }
    with pytest.raises(BaseError) as raised:
        await service._filesystem_with_fallback(
            run_id="run-progress", processed=processed, sandbox=sandbox, batch=_batch(),
        )
    assert _profile_fallback_allowed(raised.value) is False
    if failure == "io":
        assert "filesystem candidate could not be prepared" in str(raised.value)
    else:
        expected = "was not completed" if failure == "interrupted" else "has no textual result"
        assert expected in str(raised.value)
    assert len(_page_model_calls()) == 1
    assert not context_pipeline._managed_pages_by_source(sandbox / "context")
    assert not processed.get("_filesystem_candidate_prepared")


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_stage", ["page", "directory"])
@pytest.mark.parametrize("failures", [1, 4])
async def test_balanced_host_retry_recovers_or_reports_request_failure(
    tmp_path: Path, failed_stage: str, failures: int,
) -> None:
    from openjiuwen.harness.rails.model_anomaly_detection_rail import ModelAnomalyDetectionRail

    attempts: dict[str, int] = {}

    class TransientModel:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def invoke(self, messages: list[object]) -> str:
            payload = json.loads(str(getattr(messages[0], "content")).rsplit("\n", 1)[1])
            stage = "page" if "items" in payload else "directory"
            key = json.dumps(payload, sort_keys=True)
            attempts[key] = attempts.get(key, 0) + 1
            if stage == failed_stage and attempts[key] <= failures:
                raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="request timed out")
            if stage == "page":
                items = [
                    {"item_index": item["item_index"], "summary": "整理后的材料内容。",
                     "keywords": ["知识整理"], "page_title": "材料记录"}
                    for item in payload["items"]
                ]
            else:
                items = [
                    {"directory_id": item["directory_id"], "directory_title": "材料",
                     "directory_description": "本目录收录材料记录。"}
                    for item in payload.get("directories", [payload])
                ]
            return json.dumps({"items": items}, ensure_ascii=False)

    service = ContextPipelineService(
        home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue(),
        model_factory=TransientModel,
    )
    # Assign the injected policy separately so the pre-fix pipeline can also run
    # this regression and demonstrate the missing retry/terminal-error wiring.
    service._model_retry_factory = lambda: ModelAnomalyDetectionRail(transient_base_delay_seconds=0)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    processed = {
        "documents": [{"logical_id": "notes/one", "revision_id": "rev-1",
                       "title": "One", "markdown": "Processed text.\n"}],
        "blocks": [], "deleted_ids": [], "actual_profile": "balanced",
    }
    call = service._filesystem_with_fallback(
        run_id="run-retry", processed=processed, sandbox=sandbox, batch=_batch(),
    )
    if failures == 4 and failed_stage == "page":
        with pytest.raises(BaseError, match="request timed out") as raised:
            await call
        assert _profile_fallback_allowed(raised.value) is False
        assert max(attempts.values()) == 4
        assert "_filesystem_candidate_profile" not in processed
    else:
        assert await call == "balanced"
        assert max(attempts.values()) == (4 if failures == 4 else 2)
        if failures == 4:
            assert processed["_organization_auxiliary_errors"]
            assert len(processed["documents"]) == 1


@pytest.mark.asyncio
async def test_filesystem_candidate_prepare_disk_error_is_non_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("balanced"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    def fail_prepare(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise OSError("permission denied")

    monkeypatch.setattr("openjiuwen.harness.personal_context.context_pipeline._prepare_agent_candidate", fail_prepare)
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "balanced",
    }
    with pytest.raises(Exception) as raised:
        await service._filesystem_with_fallback(
            run_id="run-progress",
            processed=processed,
            sandbox=sandbox,
            batch=_batch(),
        )
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR


@pytest.mark.asyncio
async def test_agent_publication_updates_aggregate_page_without_dropping_older_source(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())

    def item(logical_id: str, revision_id: str, title: str) -> RawChangeItem:
        return RawChangeItem(
            logical_id=logical_id,
            revision_id=revision_id,
            operation="upsert",
            title=title,
            content=f"{title} content.",
            original_ref=f"file:///{logical_id}",
            metadata={},
        )

    first_batch = FetchBatch(
        batch_id="batch-aggregate-1",
        items=[item("notes/one", "rev-1", "One"), item("notes/two", "rev-1", "Two")],
    )
    first_sandbox = tmp_path / "sandbox-aggregate-first"
    first_topic = first_sandbox / "context" / "topics"
    first_topic.mkdir(parents=True)
    (first_sandbox / "context" / "description.md").write_text(
        "# Portal\n\n- [Topics](topics/description.md)\n", encoding="utf-8"
    )
    (first_topic / "description.md").write_text("# Topics\n\n- [Combined](combined.md)\n", encoding="utf-8")
    (first_topic / "combined.md").write_text("# Combined\n\nInitial Agent synthesis.\n", encoding="utf-8")
    first_documents = [
        {
            "logical_id": logical_id,
            "revision_id": "rev-1",
            "title": title,
            "markdown": f"{title} processed.\n",
            "original_ref": f"file:///{logical_id}",
            "metadata": {},
            "raw_snapshot": None,
            "actual_profile": "agent",
        }
        for logical_id, title in (("notes/one", "One"), ("notes/two", "Two"))
    ]
    await service._publish_processed(
        service_id="local",
        run_id="run-aggregate-1",
        batch=first_batch,
        processed={
            "documents": first_documents,
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/combined.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=first_sandbox,
    )

    second_batch = FetchBatch(
        batch_id="batch-aggregate-2",
        items=[item("notes/one", "rev-2", "One updated")],
    )
    second_sandbox = tmp_path / "sandbox-aggregate-second"
    _prepare_agent_candidate(tmp_path / "workspace" / "context", second_sandbox)
    (second_sandbox / "context" / "topics" / "combined.md").write_text(
        "# Combined\n\nAgent merged the updated source with the existing topic.\n",
        encoding="utf-8",
    )
    await service._publish_processed(
        service_id="local",
        run_id="run-aggregate-2",
        batch=second_batch,
        processed={
            "documents": [
                {
                    "logical_id": "notes/one",
                    "revision_id": "rev-2",
                    "title": "One updated",
                    "markdown": "Updated processed text.\n",
                    "original_ref": "file:///notes/one",
                    "metadata": {},
                    "raw_snapshot": None,
                    "actual_profile": "agent",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/combined.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=second_sandbox,
    )

    page = tmp_path / "workspace" / "context" / "topics" / "combined.md"
    text = page.read_text(encoding="utf-8")
    assert "Agent merged the updated source with the existing topic." in text
    assert "personal_context_logical_ids:" not in text


@pytest.mark.asyncio
async def test_filesystem_agent_can_update_an_existing_page_without_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())

    old_batch = FetchBatch(
        batch_id="batch-old",
        items=[
            RawChangeItem(
                logical_id="notes/old",
                revision_id="rev-old",
                operation="upsert",
                title="Old",
                content="Old source.",
                original_ref="file:///notes/old",
                metadata={},
            )
        ],
    )
    first_sandbox = tmp_path / "sandbox-first"
    topic = first_sandbox / "context" / "topics"
    topic.mkdir(parents=True)
    (first_sandbox / "context" / "description.md").write_text(
        "# Context\n\n- [Combined](topics/combined.md)\n",
        encoding="utf-8",
    )
    (topic / "combined.md").write_text("# Combined\n\nOld knowledge.\n", encoding="utf-8")
    await service._publish_processed(
        service_id="local",
        run_id="run-old",
        batch=old_batch,
        processed={
            "documents": [
                {
                    "logical_id": "notes/old",
                    "revision_id": "rev-old",
                    "title": "Old",
                    "markdown": "Old processed knowledge.\n",
                    "original_ref": "file:///notes/old",
                    "metadata": {},
                    "raw_snapshot": None,
                    "actual_profile": "agent",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/combined.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=first_sandbox,
    )

    new_batch = FetchBatch(
        batch_id="batch-new",
        items=[
            RawChangeItem(
                logical_id="notes/new",
                revision_id="rev-new",
                operation="upsert",
                title="New",
                content="New source.",
                original_ref="file:///notes/new",
                metadata={},
            )
        ],
    )
    processed = {
        "documents": [
            {
                "logical_id": "notes/new",
                "revision_id": "rev-new",
                "title": "New",
                "markdown": "New processed knowledge.\n",
                "original_ref": "file:///notes/new",
                "metadata": {},
                "raw_snapshot": None,
                "actual_profile": "balanced",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "balanced",
    }
    inherited_pages: list[str] = []

    async def agent_spy(*, sandbox_path: Path, validate_result: Any, **kwargs: object) -> str:
        del kwargs
        page = sandbox_path / "context" / "topics" / "combined.md"
        inherited_pages.append(page.read_text(encoding="utf-8"))
        page.write_text(
            "# Combined\n\nOld knowledge plus new knowledge. [[ref:0]]\n",
            encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent_spy)
    second_sandbox = tmp_path / "sandbox-second"
    second_sandbox.mkdir()

    assert (
        await service._filesystem_with_fallback(
            run_id="run-progress",
            processed=processed,
            sandbox=second_sandbox,
            batch=new_batch,
        )
        == "agent"
    )
    assert inherited_pages and not inherited_pages[0].lstrip().startswith("---")
    assert "## Source / Evidence" not in inherited_pages[0]

    await service._publish_processed(
        service_id="local",
        run_id="run-new",
        batch=new_batch,
        processed=processed,
        sandbox=second_sandbox,
    )
    published = tmp_path / "workspace" / "context" / "topics" / "combined.md"
    text = published.read_text(encoding="utf-8")
    assert not text.lstrip().startswith("---")
    assert "Old knowledge plus new knowledge. [[ref:0]]" in text
    assert "personal_context_logical_ids:" not in text
    assert "## Source / Evidence" not in text


@pytest.mark.asyncio
async def test_delete_event_does_not_infer_edits_to_an_ordinary_aggregate(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    first_sandbox = tmp_path / "sandbox-aggregate"
    topic = first_sandbox / "context" / "topics"
    topic.mkdir(parents=True)
    (first_sandbox / "context" / "description.md").write_text(
        "# Context\n\n- [Combined](topics/combined.md)\n",
        encoding="utf-8",
    )
    (topic / "combined.md").write_text("# Combined\n\nTwo sources.\n", encoding="utf-8")
    documents = [
        {
            "logical_id": logical_id,
            "revision_id": "rev-1",
            "title": title,
            "markdown": f"{title} source.\n",
            "original_ref": f"file:///{logical_id}",
            "metadata": {},
            "raw_snapshot": None,
            "actual_profile": "agent",
        }
        for logical_id, title in (("notes/one", "One"), ("notes/two", "Two"))
    ]
    await service._publish_processed(
        service_id="local",
        run_id="run-aggregate",
        batch=_batch(),
        processed={
            "documents": documents,
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/combined.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=first_sandbox,
    )

    second_sandbox = tmp_path / "sandbox-delete"
    _prepare_agent_candidate(tmp_path / "workspace" / "context", second_sandbox)
    (second_sandbox / "context" / "topics" / "combined.md").write_text(
        "# Combined\n\nAgent edited the ordinary aggregate body.\n",
        encoding="utf-8",
    )
    await service._publish_processed(
        service_id="local",
        run_id="run-delete",
        batch=_batch(),
        processed={
            "documents": [],
            "blocks": [],
            "deleted_ids": ["notes/one"],
            "actual_profile": "agent",
            "_agent_changed_context_paths": set(),
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=second_sandbox,
    )

    aggregate = tmp_path / "workspace" / "context" / "topics" / "combined.md"
    aggregate_text = aggregate.read_text(encoding="utf-8")
    assert not aggregate_text.lstrip().startswith("---")
    assert "Agent edited the ordinary aggregate body." in aggregate_text
    assert (tmp_path / "workspace" / "context" / "description.md").is_file()


@pytest.mark.asyncio
async def test_publish_rejects_stale_description_after_page_deletion(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    first_sandbox = tmp_path / "sandbox-single"
    page = first_sandbox / "context" / "topics" / "single.md"
    page.parent.mkdir(parents=True)
    (first_sandbox / "context" / "description.md").write_text(
        "# Context\n\n- [Topics](topics/description.md)\n- [Single](topics/single.md) and "
        "[Keep](topics/keep.md) remain available.\n",
        encoding="utf-8",
    )
    (page.parent / "description.md").write_text(
        "# Topics\n\n- [Single](single.md)\n",
        encoding="utf-8",
    )
    page.write_text("# Single\n\nOnly source.\n", encoding="utf-8")
    (page.parent / "keep.md").write_text("# Keep\n\nUnrelated page.\n", encoding="utf-8")
    await service._publish_processed(
        service_id="local",
        run_id="run-single",
        batch=_batch(),
        processed={
            "documents": [
                {
                    "logical_id": "notes/one",
                    "revision_id": "rev-1",
                    "title": "One",
                    "markdown": "Only source.\n",
                    "original_ref": "file:///notes/one",
                    "metadata": {},
                    "raw_snapshot": None,
                    "actual_profile": "agent",
                }
            ],
            "blocks": [],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"topics/single.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=first_sandbox,
    )

    second_sandbox = tmp_path / "sandbox-delete-single"
    _prepare_agent_candidate(tmp_path / "workspace" / "context", second_sandbox)
    (second_sandbox / "context" / "topics" / "single.md").unlink()
    with pytest.raises(Exception) as raised:
        await service._publish_processed(
            service_id="local",
            run_id="run-delete-single",
            batch=_batch(),
            processed={
                "documents": [],
                "blocks": [],
                "deleted_ids": ["notes/one"],
                "actual_profile": "agent",
                "_agent_changed_context_paths": set(),
                "_agent_candidate_prepared": True,
                "_filesystem_candidate_profile": "agent",
            },
            sandbox=second_sandbox,
        )
    assert getattr(raised.value, "status", None) == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR


@pytest.mark.asyncio
async def test_agent_publication_keeps_multiple_changed_pages(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("rules"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    topic = context / "skillforge"
    topic.mkdir(parents=True)
    (context / "description.md").write_text(
        "# Portal\n\n- [SkillForge](skillforge/description.md)\n",
        encoding="utf-8",
    )
    (topic / "description.md").write_text(
        "# SkillForge\n\n- [Overview](overview.md)\n- [Details](details.md)\n",
        encoding="utf-8",
    )
    (topic / "overview.md").write_text("# Overview\n\nAgent overview.\n", encoding="utf-8")
    (topic / "details.md").write_text("# Details\n\nAgent details.\n", encoding="utf-8")
    document = {
        "logical_id": "notes/one",
        "revision_id": "rev-1",
        "title": "One",
        "markdown": "Processing text.\n",
        "original_ref": "file:///notes/one",
        "metadata": {},
        "raw_snapshot": None,
        "actual_profile": "agent",
    }
    await service._publish_processed(
        service_id="local",
        run_id="run-1",
        batch=_batch(),
        processed={
            "documents": [document],
            "blocks": [{"block_id": "one", "logical_id": "notes/one", "order": 0, "text": "Processing text."}],
            "deleted_ids": [],
            "actual_profile": "agent",
            "_agent_changed_context_paths": {"skillforge/overview.md", "skillforge/details.md"},
            "_agent_candidate_prepared": True,
            "_filesystem_candidate_profile": "agent",
        },
        sandbox=sandbox,
    )

    published = tmp_path / "workspace" / "context" / "skillforge"
    assert "Agent overview." in (published / "overview.md").read_text(encoding="utf-8")
    assert "Agent details." in (published / "details.md").read_text(encoding="utf-8")
    assert not (published / "overview.md").read_text(encoding="utf-8").lstrip().startswith("---")
    assert not (published / "details.md").read_text(encoding="utf-8").lstrip().startswith("---")


def test_filesystem_reset_preserves_run_inputs_and_materialized_source(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    input_file = sandbox / "inputs" / "records" / "batch-1" / "source.md"
    materialized_file = sandbox / "materialized-source" / "README.md"
    context_file = sandbox / "context" / "old.md"
    temporary_file = sandbox / "tmp" / "attempt.txt"
    unexpected_root = sandbox / "unexpected.json"
    for path, content in (
        (input_file, "run input"),
        (materialized_file, "candidate source"),
        (context_file, "candidate output"),
        (temporary_file, "scratch"),
        (unexpected_root, "{}"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    input_bytes = input_file.read_bytes()
    materialized_bytes = materialized_file.read_bytes()

    context_pipeline._reset_filesystem_sandbox(sandbox)

    assert input_file.read_bytes() == input_bytes
    assert materialized_file.read_bytes() == materialized_bytes
    assert not context_file.exists()
    assert not temporary_file.exists()
    assert not unexpected_root.exists()


@pytest.mark.asyncio
async def test_materialized_source_is_copied_once_and_not_exposed_to_balanced_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "workspace" / "sandboxes" / "local" / "run-1"
    sandbox.mkdir(parents=True)
    candidate = tmp_path / "workspace" / "materialized-sources" / "github" / "service" / "candidate"
    candidate.mkdir(parents=True)
    (candidate / "README.md").write_text("candidate source", encoding="utf-8")
    processed = {
        "documents": [
            {
                "logical_id": "notes/one",
                "revision_id": "rev-1",
                "title": "One",
                "markdown": "Processed text.\n",
                "original_ref": "file:///notes/one",
                "metadata": {},
                "raw_snapshot": None,
                "actual_profile": "agent",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "agent",
    }
    batch = _batch(materialized_source_path=str(candidate), materialized_revision="rev-1")
    real_materialize = context_pipeline._materialize_candidate_source
    copy_calls = 0
    observed_contents: list[bytes] = []

    def materialize_once(source_value: str | None, *, sandbox: Path, home: Path) -> str | None:
        nonlocal copy_calls
        copy_calls += 1
        return real_materialize(source_value, sandbox=sandbox, home=home)

    async def fail_agent_with_two_validations(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        validate_result = kwargs["validate_result"]
        assert callable(validate_result)
        for _ in range(2):
            observed_contents.append((sandbox_path / "materialized-source" / "README.md").read_bytes())
            validate_result("invalid", sandbox_path)
        _exhausted_agent_result(sandbox_path, validate_result)

    original_balanced = service._filesystem_balanced_model_attempt
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = [
        json.dumps(
            {
                "items": [
                    {
                        "item_index": 0,
                        "summary": "Processed source summary.",
                        "page_title": "Processed source",
                        "keywords": ["source processing"],
                    }
                ]
            }
        )
    ]
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    async def balanced_success(**kwargs: object) -> tuple[set[str], int]:
        assert "batch" not in kwargs
        assert "materialized_baseline" not in kwargs
        assert "materialized_path" not in kwargs
        assert "payload" not in kwargs
        assert kwargs["deleted_source_ids"] == set()
        return await original_balanced(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(context_pipeline, "_materialize_candidate_source", materialize_once)
    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", fail_agent_with_two_validations)
    monkeypatch.setattr(service, "_filesystem_balanced_model_attempt", balanced_success)

    profile = await service._filesystem_with_fallback(
        run_id="run-progress",
        processed=processed,
        sandbox=sandbox,
        batch=batch,
    )

    assert profile == "balanced"
    assert copy_calls == 1
    assert observed_contents == [b"candidate source"] * 2
    assert (sandbox / "materialized-source" / "README.md").read_bytes() == b"candidate source"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        StatusCode.DEEPAGENT_RUNTIME_ERROR,
        StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR,
        StatusCode.DEEPAGENT_CONTEXT_PARAM_ERROR,
        StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
        StatusCode.AGENT_TOOL_NOT_FOUND,
    ],
)
async def test_filesystem_non_model_agent_statuses_do_not_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: StatusCode
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    balanced_calls = 0

    async def fail_agent(**kwargs: object) -> str:
        del kwargs
        raise build_error(status, error_msg="agent runtime failure")

    async def fail_balanced(**kwargs: object) -> dict[str, list[str]]:
        nonlocal balanced_calls
        del kwargs
        balanced_calls += 1
        raise AssertionError("non-model agent errors must not enter balanced fallback")

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", fail_agent)
    monkeypatch.setattr(service, "_filesystem_balanced_model_attempt", fail_balanced)

    with pytest.raises(Exception) as raised:
        await service._filesystem_with_fallback(
            run_id="run-progress",
            processed={
                "documents": [],
                "blocks": [],
                "deleted_ids": [],
            },
            sandbox=sandbox,
            batch=_batch(),
        )

    assert getattr(raised.value, "status", None) is status
    assert balanced_calls == 0


def test_plain_value_error_cannot_authorize_filesystem_fallback() -> None:
    assert not _profile_fallback_allowed(ValueError("filesystem model output is invalid"))


def test_short_references_resolve_at_each_context_depth(tmp_path: Path) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    candidate = tmp_path / "sandbox" / "context"
    source_id = _write_atomic_source(source_root)
    pages = {
        "root.md": "# Root\n\n[[ref:0]] and [existing](level/page.md).\n",
        "level/page.md": "# Level one\n\n[[ref:0]]\n",
        "level/deep/page.md": "# Level two\n\n[[ref:0]]\n",
    }
    for relative, markdown in pages.items():
        page = candidate / relative
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(markdown, encoding="utf-8")

    context_pipeline._resolve_short_references(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        alias_targets={"[[ref:0]]": source_id},
    )

    assert f"[来源1](../source-meta/{source_id}.md)" in (candidate / "root.md").read_text(encoding="utf-8")
    assert f"[来源1](../../source-meta/{source_id}.md)" in (candidate / "level/page.md").read_text(encoding="utf-8")
    assert f"[来源1](../../../source-meta/{source_id}.md)" in (candidate / "level/deep/page.md").read_text(
        encoding="utf-8"
    )
    root_text = (candidate / "root.md").read_text(encoding="utf-8")
    assert "[existing](level/page.md)" in root_text
    assert "[[ref:" not in root_text
    assert "[[" not in root_text
    assert "## Source" not in root_text
    assert not root_text.startswith("---")


def test_short_references_resolve_multiple_and_repeated_tokens(tmp_path: Path) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    candidate = tmp_path / "sandbox" / "context"
    first_id = _write_atomic_source(source_root)
    second_id = _write_atomic_source(source_root, locator="https://example.test/pr/2", title="Source Two")
    page = candidate / "topics" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text("# Page\n\n[[ref:0]] then [[ref:1]] and [[ref:0]].\n", encoding="utf-8")

    context_pipeline._resolve_short_references(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        alias_targets={"[[ref:0]]": first_id, "[[ref:1]]": second_id},
    )

    text = page.read_text(encoding="utf-8")
    assert text.count(f"[来源1](../../source-meta/{first_id}.md)") == 2
    assert text.count(f"[来源2](../../source-meta/{second_id}.md)") == 1
    assert first_id not in text.replace(f"../../source-meta/{first_id}.md", "")
    assert second_id not in text.replace(f"../../source-meta/{second_id}.md", "")
    assert "[[ref:" not in text


def test_short_reference_numbers_restart_for_each_page(tmp_path: Path) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    candidate = tmp_path / "sandbox" / "context"
    first_id = _write_atomic_source(source_root)
    second_id = _write_atomic_source(source_root, locator="https://example.test/pr/2", title="Source Two")
    _write_context_pages(
        candidate,
        {
            "first.md": "# First\n\n[[ref:0]] then [[ref:1]].\n",
            "second.md": "# Second\n\n[[ref:1]].\n",
        },
    )

    context_pipeline._resolve_short_references(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        alias_targets={"[[ref:0]]": first_id, "[[ref:1]]": second_id},
    )

    assert "[来源1]" in (candidate / "first.md").read_text(encoding="utf-8")
    assert "[来源2]" in (candidate / "first.md").read_text(encoding="utf-8")
    second_text = (candidate / "second.md").read_text(encoding="utf-8")
    assert "[来源1]" in second_text
    assert "[来源2]" not in second_text


@pytest.mark.parametrize(
    ("markdown", "mapping_kind"),
    [
        ("# Page\n\n[[ref:9]]\n", "known"),
        ("# Page\n\n[[ref:01]]\n", "known"),
        ("# Page\n\n[[ref:x]]\n", "known"),
        ("# Page\n\n[[ref:0]]\n", "missing"),
    ],
)
def test_short_reference_resolution_rejects_unknown_residual_or_missing_source(
    tmp_path: Path,
    markdown: str,
    mapping_kind: str,
) -> None:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    candidate = tmp_path / "sandbox" / "context"
    source_id = _write_atomic_source(source_root)
    page = candidate / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text(markdown, encoding="utf-8")
    target = source_id if mapping_kind == "known" else "src_0123456789abcdef0123456789abcdef"

    with pytest.raises(BaseError) as raised:
        context_pipeline._resolve_short_references(
            candidate,
            final_context_root=final_context_root,
            source_root=source_root,
            alias_targets={"[[ref:0]]": target},
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR
    assert page.read_text(encoding="utf-8") == markdown


def _reference_graph_roots(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    final_context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    candidate = tmp_path / "sandbox" / "context"
    source_id = _write_atomic_source(source_root)
    return candidate, final_context_root, source_root, source_id


def _write_context_pages(context_root: Path, pages: dict[str, str]) -> None:
    for relative, markdown in pages.items():
        page = context_root / relative
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(markdown, encoding="utf-8")


def test_reference_graph_accepts_direct_and_transitive_atomic_sources(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    source_link = _source_link(
        page_relative="b.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    _write_context_pages(
        candidate,
        {
            "description.md": "# Context\n\n- [A](a.md)\n- [B](b.md)\n",
            "a.md": "# A\n\nSee [B](b.md).\n",
            "b.md": f"# B\n\nReferenced object: {source_link}.\n",
        },
    )

    context_pipeline._validate_reference_graph(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        repairable=False,
    )


def test_reference_graph_accepts_nested_descriptions_and_virtual_alias(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    _write_context_pages(
        candidate,
        {
            "description.md": "# Context\n\n- [Topics](topics/description.md)\n",
            "topics/description.md": "# Topics\n\n- [Page](page.md)\n",
            "topics/page.md": "# Page\n\nThis page mentions [[ref:0]].\n",
        },
    )

    context_pipeline._validate_reference_graph(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        alias_targets={"[[ref:0]]": source_id},
        repairable=True,
    )


def test_reference_graph_groups_pages_by_directory_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    pages = {
        "description.md": "# Context\n\n"
        + "".join(f"- [Topic {index}](topic-{index}/description.md)\n" for index in range(20))
    }
    for index in range(20):
        relative = f"topic-{index}/page.md"
        source_link = _source_link(
            page_relative=relative,
            final_context_root=final_context_root,
            source_root=source_root,
            source_id=source_id,
        )
        pages[f"topic-{index}/description.md"] = f"# Topic {index}\n\n- [Page](page.md)\n"
        pages[relative] = f"# Page {index}\n\nReferenced object: {source_link}.\n"
    _write_context_pages(candidate, pages)

    real_pure_posix_path = context_pipeline.PurePosixPath
    constructor_calls = 0

    def count_pure_posix_path(*parts: object) -> PurePosixPath:
        nonlocal constructor_calls
        constructor_calls += 1
        return real_pure_posix_path(*parts)

    monkeypatch.setattr(context_pipeline, "PurePosixPath", count_pure_posix_path)

    context_pipeline._validate_reference_graph(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        repairable=False,
    )

    assert constructor_calls < 300


def test_reference_graph_ignores_unlinked_source_and_parses_fragment_and_title(tmp_path: Path) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    _write_atomic_source(source_root, locator="https://example.test/unlinked", title="Unlinked")
    source_link = _source_link(
        page_relative="b.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    _write_context_pages(
        candidate,
        {
            "description.md": '# Context\n\n- [A](a.md "entry")\n- [B](b.md#details)\n',
            "a.md": '# A\n\nSee [B](b.md#details "section").\n',
            "b.md": f"# B\n\n{source_link}\n\n## Details\n",
        },
    )

    context_pipeline._validate_reference_graph(
        candidate,
        final_context_root=final_context_root,
        source_root=source_root,
        repairable=False,
    )


@pytest.mark.parametrize("case", ["external", "missing", "self", "rootless", "orphan", "navigation", "escape"])
def test_reference_graph_rejects_invalid_or_unrooted_context(
    tmp_path: Path,
    case: str,
) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    direct_source = _source_link(
        page_relative="page.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    pages: dict[str, str]
    if case == "external":
        pages = {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": "# Page\n\n[External](https://example.test/article)\n",
        }
    elif case == "missing":
        pages = {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": "# Page\n\n[Missing](missing.md)\n",
        }
    elif case == "self":
        pages = {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": f"# Page\n\n[Self](page.md) and {direct_source}\n",
        }
    elif case == "rootless":
        pages = {
            "description.md": "# Context\n\n- [A](a.md)\n- [B](b.md)\n",
            "a.md": "# A\n\n[B](b.md)\n",
            "b.md": "# B\n\n[A](a.md)\n",
        }
    elif case in {"orphan", "navigation"}:
        pages = {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": f"# Page\n\n{direct_source}\n",
            "orphan.md": "# Orphan\n\n[Page](page.md)\n",
        }
    else:
        outside = tmp_path / "outside.md"
        outside.write_text("# Outside\n", encoding="utf-8")
        pages = {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": f"# Page\n\n{direct_source} and [Outside](../../outside.md)\n",
        }
    _write_context_pages(candidate, pages)

    with pytest.raises(BaseError) as raised:
        context_pipeline._validate_reference_graph(
            candidate,
            final_context_root=final_context_root,
            source_root=source_root,
            repairable=True,
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


@pytest.mark.parametrize("literal", ["`[[ref:01]]`", "```text\n[[ref:01]]\n```"])
def test_reference_graph_rejects_malformed_short_reference_inside_code(
    tmp_path: Path,
    literal: str,
) -> None:
    candidate, final_context_root, source_root, source_id = _reference_graph_roots(tmp_path)
    direct_source = _source_link(
        page_relative="page.md",
        final_context_root=final_context_root,
        source_root=source_root,
        source_id=source_id,
    )
    _write_context_pages(
        candidate,
        {
            "description.md": "# Context\n\n- [Page](page.md)\n",
            "page.md": f"# Page\n\n{direct_source}\n\n{literal}\n",
        },
    )

    with pytest.raises(BaseError) as raised:
        context_pipeline._validate_reference_graph(
            candidate,
            final_context_root=final_context_root,
            source_root=source_root,
            repairable=True,
        )

    assert raised.value.status == StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR


@pytest.mark.asyncio
async def test_balanced_reports_group_level_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, str, str, int]] = []
    service = ContextPipelineService(
        home=tmp_path,
        config=_config("balanced"),
        input_queue=asyncio.Queue(),
        progress_callback=lambda service_id, run_id, phase, percent: events.append(
            (service_id, run_id, phase, percent)
        ),
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    documents = [
        {
            "logical_id": f"notes/{index}",
            "revision_id": f"rev-{index}",
            "title": f"Note {index}",
            "markdown": f"Source content {index}.\n",
        }
        for index in range(10)
    ]
    outputs: list[str] = []
    for start in range(0, 10, 5):
        outputs.append(
            json.dumps(
                {
                    "items": [
                        {
                            "item_index": index,
                            "summary": f"模型摘要 {index}。",
                            "page_title": f"笔记 {index}",
                            "keywords": [str(f"笔记 {index}")[:40]],
                        }
                        for index in range(start, min(start + 5, 10))
                    ]
                }
            )
        )
    _FakeDirectModel.instances.clear()
    _FakeDirectModel.outputs = outputs
    monkeypatch.setattr(context_pipeline, "Model", _FakeDirectModel)

    result = await service._filesystem_with_fallback(
        processed={"documents": documents, "blocks": [], "deleted_ids": []},
        sandbox=sandbox,
        batch=_processing_batch(10),
        service_id="local",
        run_id="run-progress",
    )

    assert result == "balanced"
    organizing = [percent for _, _, phase, percent in events if phase == "organizing"]
    assert organizing[:2] == [25, 30]
    assert organizing[-2:] == [85, 88]
    assert organizing == sorted(organizing)
    # Two five-document page groups complete inside stage one (30-70).
    assert [percent for percent in organizing if 30 < percent <= 70] == [50, 70]




def _move_group_baseline(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Return a published Context whose one directory the Agent will move."""

    context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    kept_source = _write_atomic_source(source_root, locator="notes/kept", title="Kept")
    lost_source = _write_atomic_source(source_root, locator="notes/lost", title="Lost")
    topic = context_root / "主题甲"
    topic.mkdir(parents=True)
    (context_root / "description.md").write_text(
        "# Context\n\n- [主题甲](主题甲/description.md)\n", encoding="utf-8",
    )
    (topic / "description.md").write_text(
        "# 主题甲\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n", encoding="utf-8",
    )
    (topic / "页一.md").write_text("# 页一\n\n甲页既有正文。\n", encoding="utf-8")
    return context_root, source_root, kept_source, lost_source


def _move_group_documents() -> list[dict[str, object]]:
    return [
        {
            "logical_id": "notes/kept",
            "revision_id": "rev-1",
            "title": "Kept",
            "markdown": "独立采集成果。[[ref:0]]\n",
            "original_ref": "file:///notes/kept",
            "metadata": {},
            "raw_snapshot": None,
            "actual_profile": "agent",
        },
        {
            "logical_id": "notes/lost",
            "revision_id": "rev-2",
            "title": "Lost",
            "markdown": "失败组采集成果。[[ref:1]]\n",
            "original_ref": "file:///notes/lost",
            "metadata": {},
            "raw_snapshot": None,
            "actual_profile": "agent",
        },
    ]


def _move_group_aliases(kept_source: str, lost_source: str) -> dict[str, str]:
    return {"[[ref:0]]": kept_source, "[[ref:1]]": lost_source}


@pytest.mark.asyncio
async def test_agent_losing_a_moved_description_keeps_independent_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    _context_root, _source_root, kept_source, lost_source = _move_group_baseline(tmp_path)
    sandbox = tmp_path / "workspace" / "sandboxes" / "local" / "run-move-group"
    sandbox.mkdir(parents=True)
    processed: dict[str, object] = {
        "documents": _move_group_documents(),
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "agent",
    }

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        (root / "主题乙").mkdir(parents=True, exist_ok=True)
        (root / "主题乙" / "description.md").write_text(
            "# 主题乙\n\n- [新页](新页.md)\n", encoding="utf-8",
        )
        (root / "主题乙" / "新页.md").write_text(
            "# 新页\n\n独立采集成果。[[ref:0]]\n", encoding="utf-8",
        )
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n失败组采集成果。[[ref:1]]\n", encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent)

    profile = await service._filesystem_with_fallback(
        run_id="run-move-group",
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        source_ids_by_logical_id={"notes/kept": kept_source, "notes/lost": lost_source},
        alias_targets=_move_group_aliases(kept_source, lost_source),
    )

    root = sandbox / "context"
    assert profile == "agent"
    # The rejected move group is back at its trusted start state.
    assert (root / "主题甲" / "description.md").read_text(encoding="utf-8").startswith("# 主题甲")
    assert "甲目录独有说明正文。" in (root / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert (root / "主题甲" / "页一.md").is_file()
    assert not (root / "主题甲" / "丢失页.md").exists()
    assert not (root / "主题丙").exists()
    # The independent result of the same run survives.
    assert "独立采集成果。" in (root / "主题乙" / "新页.md").read_text(encoding="utf-8")
    assert processed["_context_relocations"] == {}
    assert [str(document["logical_id"]) for document in processed["documents"]] == ["notes/kept"]
    assert "notes/lost" in cast(dict[str, object], processed["_organization_errors"])
    changed = cast(set[str], processed["_agent_changed_context_paths"])
    assert "主题乙/新页.md" in changed
    assert not any(path.startswith("主题丙") for path in changed)

    await service._publish_processed(
        service_id="local",
        run_id="run-move-group",
        batch=_batch(),
        processed=processed,
        sandbox=sandbox,
        alias_targets=_move_group_aliases(kept_source, lost_source),
        source_ids_by_logical_id={"notes/kept": kept_source, "notes/lost": lost_source},
    )

    published = tmp_path / "workspace" / "context"
    assert "甲目录独有说明正文。" in (published / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert not (published / "主题丙").exists()
    assert "独立采集成果。" in (published / "主题乙" / "新页.md").read_text(encoding="utf-8")


def _move_group_markdown(locator: str, index: int) -> str:
    return f"{locator} 采集成果。[[ref:{index}]]\n"


def _move_group_documents_for(locators: tuple[str, ...]) -> list[dict[str, object]]:
    return [
        {
            "logical_id": locator,
            "revision_id": f"rev-{index + 1}",
            "title": locator,
            "markdown": _move_group_markdown(locator, index),
            "original_ref": f"file:///{locator}",
            "metadata": {},
            "raw_snapshot": None,
            "actual_profile": "agent",
        }
        for index, locator in enumerate(locators)
    ]


def _move_group_context(tmp_path: Path) -> None:
    context_root = tmp_path / "workspace" / "context"
    topic = context_root / "主题甲"
    topic.mkdir(parents=True)
    (context_root / "description.md").write_text(
        "# Context\n\n- [主题甲](主题甲/description.md)\n", encoding="utf-8",
    )
    (topic / "description.md").write_text(
        "# 主题甲\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n", encoding="utf-8",
    )
    (topic / "页一.md").write_text("# 页一\n\n甲页既有正文。\n", encoding="utf-8")


def _existing_target_context(tmp_path: Path) -> None:
    context_root = tmp_path / "workspace" / "context"
    for name, body, page, page_body in (
        ("主题甲", "甲目录独有说明正文。", "页一", "甲页既有正文。"),
        ("主题乙", "乙目录独有说明正文。", "页二", "乙页既有正文。"),
    ):
        topic = context_root / name
        topic.mkdir(parents=True)
        (topic / "description.md").write_text(
            f"# {name}\n\n{body}\n\n- [{page}]({page}.md)\n", encoding="utf-8",
        )
        (topic / f"{page}.md").write_text(f"# {page}\n\n{page_body}\n", encoding="utf-8")
    (context_root / "description.md").write_text(
        "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n",
        encoding="utf-8",
    )


def _write_independent_topic(
    root: Path, *, name: str = "主题乙", page: str = "新页", locator: str = "notes/kept", index: int = 0,
) -> None:
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "description.md").write_text(
        f"# {name}\n\n- [{page}]({page}.md)\n", encoding="utf-8",
    )
    (root / name / f"{page}.md").write_text(
        f"# {page}\n\n" + _move_group_markdown(locator, index), encoding="utf-8",
    )


async def _run_move_group_round(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent: Any,
    locators: tuple[str, ...] = ("notes/kept", "notes/lost"),
    context: Any = _move_group_context,
    run_id: str = "run-move-group",
) -> tuple[ContextPipelineService, dict[str, object], Path, dict[str, str]]:
    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    context(tmp_path)
    source_root = tmp_path / "workspace" / "source-meta"
    source_ids = {
        locator: _write_atomic_source(source_root, locator=locator, title=locator)
        for locator in locators
    }
    sandbox = tmp_path / "workspace" / "sandboxes" / "local" / run_id
    sandbox.mkdir(parents=True)
    processed: dict[str, object] = {
        "documents": _move_group_documents_for(locators),
        "blocks": [],
        "deleted_ids": [],
        "actual_profile": "agent",
    }
    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent)
    await service._filesystem_with_fallback(
        run_id=run_id,
        processed=processed,
        sandbox=sandbox,
        batch=_batch(),
        source_ids_by_logical_id=source_ids,
        alias_targets={f"[[ref:{index}]]": source_ids[locator] for index, locator in enumerate(locators)},
    )
    return service, processed, sandbox, source_ids


@pytest.mark.asyncio
async def test_agent_cross_group_reference_widens_the_rolled_back_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        _write_independent_topic(root, name="主题丁", page="跨组页", locator="notes/cross", index=2)
        (root / "主题丁" / "跨组页.md").write_text(
            "# 跨组页\n\n" + _move_group_markdown("notes/cross", 2) + "\n[页一](../主题丙/页一.md)\n",
            encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    _service, processed, sandbox, _source_ids = await _run_move_group_round(
        tmp_path, monkeypatch, agent=agent,
        locators=("notes/kept", "notes/lost", "notes/cross"),
    )

    root = sandbox / "context"
    assert "甲目录独有说明正文。" in (root / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert (root / "主题甲" / "页一.md").is_file()
    assert not (root / "主题丙").exists()
    # The page that referenced the withdrawn group leaves with it.
    assert not (root / "主题丁").exists()
    assert (root / "主题乙" / "新页.md").is_file()
    assert [str(document["logical_id"]) for document in processed["documents"]] == ["notes/kept"]
    failures = cast(dict[str, object], processed["_organization_errors"])
    assert {"notes/lost", "notes/cross"} <= set(failures)


@pytest.mark.asyncio
async def test_agent_existing_target_merge_rollback_keeps_independent_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root, name="主题丁")
        moved = _move_context_path(
            sandbox_path,
            {"source_path": "主题甲/页一.md", "destination_path": "主题乙/页一.md"},
            relocations,
        )
        assert moved.success, moved.error
        (root / "主题乙" / "description.md").write_text(
            "# 主题乙\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n\n"
            "乙目录说明正文。\n\n- [页二](页二.md)\n",
            encoding="utf-8",
        )
        (root / "主题甲" / "description.md").unlink()
        (root / "主题甲").rmdir()
        context_pipeline._record_context_relocations(
            relocations, {"主题甲/description.md": "主题乙/description.md"},
        )
        (root / "description.md").write_text(
            "# Context\n\n- [主题乙](主题乙/description.md)\n- [主题丁](主题丁/description.md)\n",
            encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    _service, processed, sandbox, _source_ids = await _run_move_group_round(
        tmp_path, monkeypatch, agent=agent, context=_existing_target_context,
    )

    root = sandbox / "context"
    # The existing target keeps its own original description again.
    assert "乙目录独有说明正文。" in (root / "主题乙" / "description.md").read_text(encoding="utf-8")
    assert "甲目录独有说明正文。" in (root / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert (root / "主题甲" / "页一.md").is_file()
    assert not (root / "主题乙" / "页一.md").exists()
    assert (root / "主题丁" / "新页.md").is_file()
    assert [str(document["logical_id"]) for document in processed["documents"]] == ["notes/kept"]
    assert "notes/lost" in cast(dict[str, object], processed["_organization_errors"])


@pytest.mark.asyncio
async def test_agent_shared_target_merge_rollback_keeps_independent_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root, name="主题丁")
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题乙" / "description.md").unlink()
        context_pipeline._record_context_relocations(
            relocations, {"主题乙/description.md": "主题丙/description.md"},
        )
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n\n"
            "乙目录说明正文。\n\n- [页二](../主题乙/页二.md)\n",
            encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    _service, processed, sandbox, _source_ids = await _run_move_group_round(
        tmp_path, monkeypatch, agent=agent, context=_existing_target_context,
    )

    root = sandbox / "context"
    assert not (root / "主题丙").exists()
    assert "甲目录独有说明正文。" in (root / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert "乙目录独有说明正文。" in (root / "主题乙" / "description.md").read_text(encoding="utf-8")
    assert (root / "主题甲" / "页一.md").is_file()
    assert (root / "主题乙" / "页二.md").is_file()
    assert (root / "主题丁" / "新页.md").is_file()
    root_description = (root / "description.md").read_text(encoding="utf-8")
    assert "主题甲/description.md" in root_description
    assert "主题乙/description.md" in root_description
    assert "主题丁/description.md" in root_description
    assert [str(document["logical_id"]) for document in processed["documents"]] == ["notes/kept"]
    assert "notes/lost" in cast(dict[str, object], processed["_organization_errors"])


@pytest.mark.asyncio
async def test_agent_page_reusing_an_old_address_rejects_the_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        # An independent result now lives at the old address of a withdrawn page.
        (root / "主题甲").mkdir(parents=True, exist_ok=True)
        (root / "主题甲" / "页一.md").write_text(
            "# 页一\n\n" + _move_group_markdown("notes/kept", 0), encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    with pytest.raises(BaseError):
        await _run_move_group_round(tmp_path, monkeypatch, agent=agent)

    assert not (tmp_path / "workspace" / "context" / "主题乙").exists()


@pytest.mark.asyncio
async def test_agent_unattributable_integrity_error_rejects_the_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题甲" / "description.md").unlink()
        assert validate_result("done", sandbox_path) == []
        return "done"

    with pytest.raises(BaseError, match="agent removed a description.md"):
        await _run_move_group_round(tmp_path, monkeypatch, agent=agent)

    assert not (tmp_path / "workspace" / "context" / "主题乙").exists()


@pytest.mark.asyncio
async def test_agent_sandbox_layout_violation_rejects_the_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        # A write outside the allowed sandbox areas is never a rollback candidate.
        (sandbox_path / "inputs").mkdir(parents=True, exist_ok=True)
        (sandbox_path / "inputs" / "偷写.md").write_text("# 偷写\n", encoding="utf-8")
        assert validate_result("done", sandbox_path) == []
        return "done"

    with pytest.raises(BaseError):
        await _run_move_group_round(tmp_path, monkeypatch, agent=agent)

    assert not (tmp_path / "workspace" / "context" / "主题乙").exists()


@pytest.mark.asyncio
async def test_agent_cancelled_round_publishes_no_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root, page="第一轮页")
        (root / "主题乙" / "第一轮页.md").write_text(
            "# 第一轮页\n\n# 第二标题\n\n" + _move_group_markdown("notes/kept", 0), encoding="utf-8",
        )
        assert validate_result("done", sandbox_path)
        (root / "主题乙" / "半成品.md").write_text(
            "# 半成品\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _run_move_group_round(tmp_path, monkeypatch, agent=agent)

    assert not (tmp_path / "workspace" / "context" / "主题乙").exists()


@pytest.mark.asyncio
async def test_agent_rollback_uses_the_round_that_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root, page="第一轮页")
        (root / "主题乙" / "第一轮页.md").write_text(
            "# 第一轮页\n\n# 第二标题\n\n" + _move_group_markdown("notes/kept", 0), encoding="utf-8",
        )
        assert validate_result("done", sandbox_path)
        # The next complete round replaces the first one completely.
        (root / "主题乙" / "第一轮页.md").unlink()
        _write_independent_topic(root, page="第二轮页")
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    _service, processed, sandbox, _source_ids = await _run_move_group_round(
        tmp_path, monkeypatch, agent=agent,
    )

    root = sandbox / "context"
    assert (root / "主题乙" / "第二轮页.md").is_file()
    assert not (root / "主题乙" / "第一轮页.md").exists()
    assert not (root / "主题丙").exists()
    assert "甲目录独有说明正文。" in (root / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert [str(document["logical_id"]) for document in processed["documents"]] == ["notes/kept"]
    assert "notes/lost" in cast(dict[str, object], processed["_organization_errors"])


@pytest.mark.asyncio
async def test_agent_hand_written_navigation_to_a_withdrawn_target_rejects_the_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root, name="主题丁")
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题乙" / "description.md").unlink()
        context_pipeline._record_context_relocations(
            relocations, {"主题乙/description.md": "主题丙/description.md"},
        )
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n\n"
            "乙目录说明正文。\n\n- [页二](../主题乙/页二.md)\n",
            encoding="utf-8",
        )
        (root / "description.md").write_text(
            "# Context\n\n- [主题丙](主题丙/description.md)\n- [主题乙](主题乙/description.md)\n"
            "- [主题丁](主题丁/description.md)\n",
            encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    outcomes: list[str] = []
    original = context_pipeline._rollback_agent_move_groups

    def recording(*args: Any, **kwargs: Any) -> str:
        outcome = original(*args, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(context_pipeline, "_rollback_agent_move_groups", recording)
    with pytest.raises(BaseError):
        await _run_move_group_round(tmp_path, monkeypatch, agent=agent, context=_existing_target_context)

    # Managed navigation is rebuilt, a hand-written link to the withdrawn target is not.
    assert outcomes == ["rejected"]
    assert not (tmp_path / "workspace" / "context" / "主题丁").exists()


@pytest.mark.asyncio
async def test_agent_rollback_run_commits_only_the_kept_source_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.context_levels import read_levels
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    _move_group_context(tmp_path)
    batch = FetchBatch(
        batch_id="batch-1",
        items=[
            RawChangeItem(
                logical_id=locator,
                revision_id=f"rev-{index + 1}",
                operation="upsert",
                title=locator,
                content=f"{locator} 采集成果。",
                original_ref=f"file:///{locator}",
            )
            for index, locator in enumerate(("notes/kept", "notes/lost"))
        ],
    )

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent)
    cursors: list[set[str]] = []

    def cursor_builder(completed: set[str]) -> tuple[str, bytes]:
        cursors.append(set(completed))
        return "state/cursors/notes.json", json.dumps({"completed": sorted(completed)}).encode("utf-8")

    await service._process_batch_event("local", "run-move-group", batch)
    outcome = await service._finish_run_event(
        "local", "run-move-group", publication_plan={"cursor_builder": cursor_builder},
    )

    assert outcome is not None
    assert outcome["completed_ids"] == {"notes/kept"}
    assert "notes/lost" in cast(dict[str, object], outcome["errors"])
    # The failed source never reaches the cursor, so the next run can fetch it again.
    assert cursors == [{"notes/kept"}]
    committed_cursor = json.loads((tmp_path / "state" / "cursors" / "notes.json").read_text(encoding="utf-8"))
    assert committed_cursor == {"completed": ["notes/kept"]}
    published = tmp_path / "workspace" / "context"
    assert "甲目录独有说明正文。" in (published / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert not (published / "主题丙").exists()
    assert (published / "主题乙" / "新页.md").is_file()
    levels = read_levels(service._home)
    assert levels.get("主题乙/新页.md") == "agent"
    assert not any(relative.startswith("主题丙") for relative in levels)
    assert levels.get("主题甲/页一.md", "unknown") == "unknown"

    # The next run refetches only what the committed cursor left out, so the
    # kept page stays single and the rolled back group is not revived.
    kept_page = published / "主题乙" / "新页.md"
    kept_markdown = kept_page.read_text(encoding="utf-8")
    refetched = FetchBatch(
        batch_id="batch-2",
        items=[
            RawChangeItem(
                logical_id=locator,
                revision_id=f"rev-{index + 1}",
                operation="upsert",
                title=locator,
                content=f"{locator} 采集成果。",
                original_ref=f"file:///{locator}",
            )
            for index, locator in enumerate(
                locator for locator in ("notes/kept", "notes/lost") if locator not in committed_cursor["completed"]
            )
        ],
    )

    async def refetch_agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        (root / "主题乙" / "补采页.md").write_text(
            "# 补采页\n\n" + _move_group_markdown("notes/lost", 0), encoding="utf-8",
        )
        (root / "主题乙" / "description.md").write_text(
            "# 主题乙\n\n- [新页](新页.md)\n- [补采页](补采页.md)\n", encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", refetch_agent)
    await service._process_batch_event("local", "run-refetch", refetched)
    refetch_outcome = await service._finish_run_event(
        "local", "run-refetch", publication_plan={"cursor_builder": cursor_builder},
    )

    assert refetch_outcome is not None
    assert refetch_outcome["completed_ids"] == {"notes/lost"}
    assert cursors == [{"notes/kept"}, {"notes/lost"}]
    assert kept_page.read_text(encoding="utf-8") == kept_markdown
    assert "notes/lost 采集成果。" in (published / "主题乙" / "补采页.md").read_text(encoding="utf-8")
    assert "甲目录独有说明正文。" in (published / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert not (published / "主题丙").exists()
    assert not (published / "主题甲" / "丢失页.md").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live_change", "description_source", "expected"),
    [
        ("edit", True, "published"),
        ("delete", True, "published"),
        ("delete", False, "rejected"),
    ],
)
async def test_agent_rollback_keeps_concurrent_live_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_change: str, description_source: bool, expected: str,
) -> None:
    from openjiuwen.harness.personal_context.context_levels import read_levels
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    history_source = _write_atomic_source(
        tmp_path / "workspace" / "source-meta", locator="file:///history/page-one", title="历史来源",
    )
    context_root = tmp_path / "workspace" / "context"
    topic = context_root / "主题甲"
    topic.mkdir(parents=True)
    (context_root / "description.md").write_text(
        "# Context\n\n- [主题甲](主题甲/description.md)\n", encoding="utf-8",
    )
    description_markdown = "# 主题甲\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n"
    if description_source:
        description_markdown += f"\n[历史来源](../../source-meta/{history_source}.md)\n"
    (topic / "description.md").write_text(description_markdown, encoding="utf-8")
    (topic / "页一.md").write_text(
        f"# 页一\n\n甲页既有正文。\n\n[历史来源](../../source-meta/{history_source}.md)\n", encoding="utf-8",
    )
    batch = FetchBatch(
        batch_id="batch-1",
        items=[
            RawChangeItem(
                logical_id=locator,
                revision_id=f"rev-{index + 1}",
                operation="upsert",
                title=locator,
                content=f"{locator} 采集成果。",
                original_ref=f"file:///{locator}",
            )
            for index, locator in enumerate(("notes/kept", "notes/lost"))
        ],
    )

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent)
    original_rollback = context_pipeline._rollback_agent_move_groups
    outcomes: list[str] = []

    def rollback_then_concurrent_publication(*args: object, **kwargs: object) -> str:
        outcome = original_rollback(*args, **kwargs)
        outcomes.append(outcome)
        # Another run publishes the same page while this round is still validating.
        live_page = context_root / "主题甲" / "页一.md"
        if live_change == "delete":
            live_page.unlink()
        else:
            live_page.write_text(
                f"# 页一\n\n并发新版本正文。\n\n[历史来源](../../source-meta/{history_source}.md)\n",
                encoding="utf-8",
            )
        return outcome

    monkeypatch.setattr(context_pipeline, "_rollback_agent_move_groups", rollback_then_concurrent_publication)
    cursors: list[set[str]] = []

    def cursor_builder(completed: set[str]) -> tuple[str, bytes]:
        cursors.append(set(completed))
        return "state/cursors/notes.json", json.dumps({"completed": sorted(completed)}).encode("utf-8")

    await service._process_batch_event("local", "run-move-group", batch)
    if expected == "rejected":
        # The concurrent retirement leaves the restored description without any
        # route to an atomic source. Only the publish merge sees that, so the
        # whole round is rejected and the pre-built cursor stays uncommitted.
        with pytest.raises(ExecutionError, match="reference chain without an atomic source"):
            await service._finish_run_event(
                "local", "run-move-group", publication_plan={"cursor_builder": cursor_builder},
            )
        assert outcomes == ["clean"]
        assert cursors == [{"notes/kept"}]
        assert not (tmp_path / "state" / "cursors" / "notes.json").exists()
        assert not (context_root / "主题甲" / "页一.md").exists()
        assert not (context_root / "主题丙").exists()
        assert not (context_root / "主题乙").exists()
        assert not any(relative.startswith(("主题乙", "主题丙")) for relative in read_levels(service._home))
        return

    outcome = await service._finish_run_event(
        "local", "run-move-group", publication_plan={"cursor_builder": cursor_builder},
    )

    assert outcomes == ["clean"]
    assert outcome is not None
    assert outcome["completed_ids"] == {"notes/kept"}
    assert "notes/lost" in cast(dict[str, object], outcome["errors"])
    assert cursors == [{"notes/kept"}]
    committed_cursor = json.loads((tmp_path / "state" / "cursors" / "notes.json").read_text(encoding="utf-8"))
    assert committed_cursor == {"completed": ["notes/kept"]}
    description_text = (context_root / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert "甲目录独有说明正文。" in description_text
    assert not (context_root / "主题丙").exists()
    assert (context_root / "主题乙" / "新页.md").is_file()
    levels = read_levels(service._home)
    assert levels.get("主题乙/新页.md") == "agent"
    assert not any(relative.startswith("主题丙") for relative in levels)
    if live_change == "delete":
        assert not (context_root / "主题甲" / "页一.md").exists()
        assert "](页一.md)" not in description_text
    else:
        assert "并发新版本正文。" in (context_root / "主题甲" / "页一.md").read_text(encoding="utf-8")


def _rework10_nine_group_context(tmp_path: Path) -> None:
    context_root = tmp_path / "workspace" / "context"
    context_root.mkdir(parents=True)
    links: list[str] = []
    for index in range(9):
        name = f"主题甲{index}"
        topic = context_root / name
        topic.mkdir()
        (topic / "description.md").write_text(
            f"# {name}\n\n{name}独有说明正文。\n\n- [页](页.md)\n", encoding="utf-8",
        )
        (topic / "页.md").write_text(f"# 页{index}\n\n{name}页既有正文。\n", encoding="utf-8")
        links.append(f"- [{name}]({name}/description.md)")
    (context_root / "description.md").write_text("# Context\n\n" + "\n".join(links) + "\n", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("touch_archive", [False, True])
async def test_agent_rollback_does_not_credit_a_source_through_an_untouched_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, touch_archive: bool,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    source_root = tmp_path / "workspace" / "source-meta"
    context_root = tmp_path / "workspace" / "context"
    lost_source = _write_atomic_source(source_root, locator="file:///notes/lost", title="notes/lost")
    _move_group_context(tmp_path)
    archive = context_root / "主题归档"
    archive.mkdir()
    (archive / "description.md").write_text("# 主题归档\n\n- [旧页](旧页.md)\n", encoding="utf-8")
    (archive / "旧页.md").write_text(
        "# 旧页\n\n旧页既有正文。\n\n"
        + _source_link(
            page_relative="主题归档/旧页.md",
            final_context_root=context_root,
            source_root=source_root,
            source_id=lost_source,
            label="旧来源",
        )
        + "\n",
        encoding="utf-8",
    )
    (context_root / "description.md").write_text(
        "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题归档](主题归档/description.md)\n",
        encoding="utf-8",
    )
    batch = FetchBatch(
        batch_id="batch-1",
        items=[
            RawChangeItem(
                logical_id=locator,
                revision_id=f"rev-{index + 1}",
                operation="upsert",
                title=locator,
                content=f"{locator} 采集成果。",
                original_ref=f"file:///{locator}",
            )
            for index, locator in enumerate(("notes/kept", "notes/lost"))
        ],
    )

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        (root / "主题乙").mkdir(parents=True, exist_ok=True)
        (root / "主题乙" / "description.md").write_text("# 主题乙\n\n- [新页](新页.md)\n", encoding="utf-8")
        (root / "主题乙" / "新页.md").write_text(
            "# 新页\n\n" + _move_group_markdown("notes/kept", 0) + "\n[旧页](../主题归档/旧页.md)\n",
            encoding="utf-8",
        )
        if touch_archive:
            old_page = root / "主题归档" / "旧页.md"
            old_page.write_bytes(old_page.read_bytes() + b"\n")
        (root / "主题甲" / "丢失页.md").write_text(
            "# 丢失页\n\n" + _move_group_markdown("notes/lost", 1), encoding="utf-8",
        )
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [页一](页一.md)\n", encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent)
    cursors: list[set[str]] = []

    def cursor_builder(completed: set[str]) -> tuple[str, bytes]:
        cursors.append(set(completed))
        return "state/cursors/notes.json", json.dumps({"completed": sorted(completed)}).encode("utf-8")

    await service._process_batch_event("local", "run-move-group", batch)
    outcome = await service._finish_run_event(
        "local", "run-move-group", publication_plan={"cursor_builder": cursor_builder},
    )

    assert outcome is not None, outcome
    assert outcome["completed_ids"] == {"notes/kept"}, outcome
    assert "notes/lost" in cast(dict[str, object], outcome["errors"]), outcome["errors"]
    assert cursors == [{"notes/kept"}]
    committed_cursor = json.loads((tmp_path / "state" / "cursors" / "notes.json").read_text(encoding="utf-8"))
    assert committed_cursor == {"completed": ["notes/kept"]}
    published = tmp_path / "workspace" / "context"
    assert (published / "主题归档" / "旧页.md").is_file()
    assert "甲目录独有说明正文。" in (published / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert not (published / "主题丙").exists()
    assert (published / "主题乙" / "新页.md").is_file()
    assert not (published / "主题甲" / "丢失页.md").exists()
    from openjiuwen.harness.personal_context.context_levels import read_levels

    assert read_levels(service._home).get("主题乙/新页.md") == "agent"
    assert not any(path.startswith("主题丙") for path in read_levels(service._home))
    kept_bytes = (published / "主题乙" / "新页.md").read_bytes()
    archive_bytes = (published / "主题归档" / "旧页.md").read_bytes()
    assert "旧页既有正文。" in archive_bytes.decode("utf-8")
    retry = FetchBatch(
        batch_id="batch-2",
        items=[item for item in batch.items if item.logical_id not in committed_cursor["completed"]],
    )
    assert [item.logical_id for item in retry.items] == ["notes/lost"]

    async def retry_agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        root = sandbox_path / "context"
        (root / "主题乙" / "补采页.md").write_text(
            "# 补采页\n\n" + _move_group_markdown("notes/lost", 0), encoding="utf-8",
        )
        (root / "主题乙" / "description.md").write_text(
            "# 主题乙\n\n- [新页](新页.md)\n- [补采页](补采页.md)\n", encoding="utf-8",
        )
        assert cast(Any, kwargs["validate_result"])("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", retry_agent)
    await service._process_batch_event("local", "run-refetch", retry)
    retry_outcome = await service._finish_run_event(
        "local", "run-refetch", publication_plan={"cursor_builder": cursor_builder},
    )
    assert retry_outcome is not None
    assert retry_outcome["completed_ids"] == {"notes/lost"}
    assert cursors == [{"notes/kept"}, {"notes/lost"}]
    assert (published / "主题乙" / "新页.md").read_bytes() == kept_bytes
    assert (published / "主题归档" / "旧页.md").read_bytes() == archive_bytes
    assert "notes/lost 采集成果。" in (published / "主题乙" / "补采页.md").read_text(encoding="utf-8")
    assert not (published / "主题丙").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("context_reference", [False, True, "indirect"])
async def test_agent_rollback_does_not_complete_a_deletion_it_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context_reference: bool | str,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    service = ContextPipelineService(home=tmp_path, config=_config("agent"), input_queue=asyncio.Queue())
    context_root = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    kept_source = _write_atomic_source(source_root, locator="notes/kept", title="notes/kept")
    deleted_one = _write_atomic_source(source_root, locator="notes/deleted-one", title="notes/deleted-one")
    topic = context_root / "主题甲"
    topic.mkdir(parents=True)
    (topic / "description.md").write_text(
        "# 主题甲\n\n甲目录独有说明正文。\n\n- [删除页一](删除页一.md)\n", encoding="utf-8",
    )
    (topic / "删除页一.md").write_text(
        "# 删除页一\n\n删除页一既有正文。\n\n"
        + _source_link(
            page_relative="主题甲/删除页一.md",
            final_context_root=context_root,
            source_root=source_root,
            source_id=deleted_one,
            label="已删来源一",
        )
        + "\n",
        encoding="utf-8",
    )
    if context_reference:
        (topic / "删除页一.md").write_text(
            "# 删除页一\n\n删除页一既有正文。\n\n[来源材料](托管页.md)\n", encoding="utf-8",
        )
    held_source = _write_atomic_source(source_root, locator="notes/held", title="notes/held")
    held_link = _source_link(
        page_relative="主题甲/删除页一.md", final_context_root=context_root,
        source_root=source_root, source_id=held_source, label="保留来源",
    )
    aggregate = topic / "删除页一.md"
    aggregate.write_text(aggregate.read_text(encoding="utf-8") + "\n" + held_link + "\n", encoding="utf-8")
    deleted_two = _write_atomic_source(source_root, locator="notes/deleted-two", title="notes/deleted-two")
    independent_topic = context_root / "主题乙"
    independent_topic.mkdir()
    (independent_topic / "description.md").write_text("# 主题乙\n", encoding="utf-8")
    if context_reference == "indirect":
        (topic / "删除页一.md").write_text(
            "# 删除页一\n\n删除页一既有正文。\n\n[间接材料](../主题乙/中转页.md)\n\n" + held_link + "\n",
            encoding="utf-8",
        )
        (independent_topic / "中转页.md").write_text(
            "# 中转页\n\n" + _source_link(
                page_relative="主题乙/中转页.md", final_context_root=context_root,
                source_root=source_root, source_id=deleted_one, label="间接来源",
            ) + "\n\n" + held_link + "\n", encoding="utf-8",
        )
    independent_page = independent_topic / "独立删除页.md"
    independent_page.write_text(
        f"# 独立删除页\n\n<!-- personal-context-managed-source: {deleted_two} -->\n\n"
        + _source_link(
            page_relative="主题乙/独立删除页.md", final_context_root=context_root,
            source_root=source_root, source_id=deleted_two, label="来源二",
        ) + "\n", encoding="utf-8",
    )
    managed_page = topic / "托管页.md"
    managed_page.write_text(
        f"# 托管页\n\n<!-- personal-context-managed-source: {deleted_one} -->\n\n"
        + _source_link(
            page_relative="主题甲/托管页.md", final_context_root=context_root,
            source_root=source_root, source_id=deleted_one, label="来源",
        ) + "\n", encoding="utf-8",
    )
    (topic / "description.md").write_text(
        "# 主题甲\n\n甲目录独有说明正文。\n\n- [删除页一](删除页一.md)\n", encoding="utf-8",
    )
    (context_root / "description.md").write_text(
        "# Context\n\n- [主题甲](主题甲/description.md)\n", encoding="utf-8",
    )

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲", "destination_path": "主题丙"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "description.md").write_text(
            "# 主题丙\n\n- [删除页一](删除页一.md)\n", encoding="utf-8",
        )
        (root / "主题丙" / "删除页一.md").write_text(
            "# 删除页一\n\n改写后的正文。\n\n" + held_link + "\n", encoding="utf-8",
        )
        assert validate_result("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", agent)
    batch = FetchBatch(
        batch_id="batch-1", items=[RawChangeItem(
            logical_id="notes/kept", revision_id="rev-kept", operation="upsert",
            title="notes/kept", content="notes/kept 采集成果。", original_ref="notes/kept",
        )],
    )
    prepare_finish = service._prepare_run_finish_io
    deletions = ["notes/deleted-one", "notes/deleted-two"]

    def prepare_with_deletions(sandbox: Path, state: dict[str, object]) -> dict[str, object]:
        for batch_id in cast(list[str], state["batch_ids"]):
            (sandbox / "inputs" / "records" / batch_id).mkdir(parents=True, exist_ok=True)
        processed = prepare_finish(sandbox, state)
        processed["deleted_ids"] = list(deletions)
        return processed

    monkeypatch.setattr(service, "_prepare_run_finish_io", prepare_with_deletions)
    cursors: list[set[str]] = []

    def cursor_builder(completed: set[str]) -> tuple[str, bytes]:
        cursors.append(set(completed))
        return "state/cursors/notes.json", json.dumps({"completed": sorted(completed)}).encode("utf-8")

    await service._process_batch_event("local", "run-move-group", batch)
    source_ids = cast(dict[str, str], service._run_states[("local", "run-move-group")]["source_id_by_logical_id"])
    source_ids.update({"notes/deleted-one": deleted_one, "notes/deleted-two": deleted_two})
    aliases = cast(dict[str, str], service._run_states[("local", "run-move-group")]["source_alias_by_id"])
    aliases.update({deleted_one: "[[ref:1]]", deleted_two: "[[ref:2]]"})
    outcome = await service._finish_run_event(
        "local", "run-move-group", publication_plan={"cursor_builder": cursor_builder},
    )
    assert outcome is not None
    assert outcome["completed_ids"] == {"notes/kept", "notes/deleted-two"}, {
        key: (str(error), getattr(error, "details", None))
        for key, error in cast(dict[str, BaseException], outcome["errors"]).items()
    }
    assert set(cast(dict[str, object], outcome["errors"])) == {"notes/deleted-one"}
    committed = json.loads((tmp_path / "state/cursors/notes.json").read_text(encoding="utf-8"))
    assert set(committed["completed"]) == {"notes/kept", "notes/deleted-two"}
    published = tmp_path / "workspace" / "context"
    assert (published / "主题甲" / "删除页一.md").is_file()
    assert deleted_one in (published / "主题甲" / "托管页.md").read_text(encoding="utf-8")
    assert "托管页.md" in (published / "主题甲" / "description.md").read_text(encoding="utf-8")
    assert not (published / "主题乙" / "独立删除页.md").exists()
    assert not (published / "主题丙").exists()
    kept_bytes = (published / "主题乙" / "新页.md").read_bytes()
    from openjiuwen.harness.personal_context.context_levels import read_levels

    assert read_levels(service._home).get("主题乙/新页.md") == "agent"
    assert not any(path.startswith("主题丙") for path in read_levels(service._home))
    deletions[:] = [logical_id for logical_id in deletions if logical_id not in committed["completed"]]
    assert deletions == ["notes/deleted-one"]

    async def retry_agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        root = sandbox_path / "context"
        (root / "description.md").write_text(
            "# Context\n\n- [主题甲](主题甲/description.md)\n- [主题乙](主题乙/description.md)\n", encoding="utf-8",
        )
        if context_reference == "indirect":
            (root / "主题乙" / "中转页.md").write_text(
                "# 中转页\n\n保留的中转材料。\n\n" + held_link + "\n", encoding="utf-8",
            )
        (root / "主题甲" / "删除页一.md").write_text(
            "# 删除页一\n\n保留的独立知识。\n\n" + held_link + "\n", encoding="utf-8",
        )
        (root / "主题甲" / "description.md").write_text(
            "# 主题甲\n\n甲目录独有说明正文。\n\n- [删除页一](删除页一.md)\n", encoding="utf-8",
        )
        assert cast(Any, kwargs["validate_result"])("done", sandbox_path) == []
        return "done"

    monkeypatch.setattr(context_pipeline, "run_personal_context_agent", retry_agent)
    await service._process_batch_event("local", "run-refetch", FetchBatch(batch_id="retry", items=[]))
    retry_sources = cast(dict[str, str], service._run_states[("local", "run-refetch")]["source_id_by_logical_id"])
    retry_sources["notes/deleted-one"] = deleted_one
    retry_aliases = cast(dict[str, str], service._run_states[("local", "run-refetch")]["source_alias_by_id"])
    retry_aliases[deleted_one] = "[[ref:0]]"
    retried = await service._finish_run_event(
        "local", "run-refetch", publication_plan={"cursor_builder": cursor_builder},
    )
    assert retried is not None
    assert retried["completed_ids"] == {"notes/deleted-one"}, retried
    assert cursors == [{"notes/kept", "notes/deleted-two"}, {"notes/deleted-one"}]
    assert not (published / "主题甲" / "托管页.md").exists()
    assert not (published / "主题乙" / "独立删除页.md").exists()
    assert (published / "主题乙" / "新页.md").read_bytes() == kept_bytes


@pytest.mark.asyncio
async def test_agent_deleted_move_target_rolls_back_its_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题丙").mkdir(parents=True, exist_ok=True)
        moved = _move_context_path(
            sandbox_path, {"source_path": "主题甲/页一.md", "destination_path": "主题丙/页一.md"}, relocations,
        )
        assert moved.success, moved.error
        (root / "主题丙" / "页一.md").unlink()
        assert validate_result("done", sandbox_path) == []
        return "done"

    _service, processed, sandbox, _source_ids = await _run_move_group_round(
        tmp_path, monkeypatch, agent=agent, locators=("notes/kept",),
    )

    root = sandbox / "context"
    assert (root / "主题甲" / "页一.md").is_file()
    assert "甲页既有正文。" in (root / "主题甲" / "页一.md").read_text(encoding="utf-8")
    assert not (root / "主题丙").exists()
    assert (root / "主题乙" / "新页.md").is_file()
    assert [str(document["logical_id"]) for document in processed["documents"]] == ["notes/kept"]


@pytest.mark.asyncio
async def test_agent_page_deleted_without_a_move_record_rejects_the_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        (root / "主题甲" / "页一.md").unlink()
        assert validate_result("done", sandbox_path) == []
        return "done"

    with pytest.raises(BaseError, match="not exclusively linked to deleted sources"):
        await _run_move_group_round(tmp_path, monkeypatch, agent=agent, locators=("notes/kept",))

    assert not (tmp_path / "workspace" / "context" / "主题乙").exists()


@pytest.mark.asyncio
async def test_agent_rolls_back_every_independent_failed_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openjiuwen.harness.personal_context.file_tools import _move_context_path

    async def agent(**kwargs: object) -> str:
        sandbox_path = Path(str(kwargs["sandbox_path"]))
        relocations = cast(dict[str, str], kwargs["relocations"])
        validate_result = cast(Any, kwargs["validate_result"])
        root = sandbox_path / "context"
        _write_independent_topic(root)
        for index in range(9):
            moved = _move_context_path(
                sandbox_path,
                {"source_path": f"主题甲{index}", "destination_path": f"主题丙{index}"},
                relocations,
            )
            assert moved.success, moved.error
            (root / f"主题丙{index}" / "description.md").write_text(
                f"# 主题丙{index}\n\n- [页](页.md)\n", encoding="utf-8",
            )
        assert validate_result("done", sandbox_path) == []
        return "done"

    outcomes: list[str] = []
    original = context_pipeline._rollback_agent_move_groups

    def recording(*args: Any, **kwargs: Any) -> str:
        outcome = original(*args, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(context_pipeline, "_rollback_agent_move_groups", recording)
    _service, processed, sandbox, _source_ids = await _run_move_group_round(
        tmp_path, monkeypatch, agent=agent, locators=("notes/kept",), context=_rework10_nine_group_context,
    )

    root = sandbox / "context"
    assert outcomes == ["clean"]
    for index in range(9):
        description = (root / f"主题甲{index}" / "description.md").read_text(encoding="utf-8")
        assert f"主题甲{index}独有说明正文。" in description
        assert (root / f"主题甲{index}" / "页.md").is_file()
        assert not (root / f"主题丙{index}").exists()
    assert (root / "主题乙" / "新页.md").is_file()
    assert [str(document["logical_id"]) for document in processed["documents"]] == ["notes/kept"]


def test_agent_rollback_without_new_group_progress_rejects(tmp_path: Path) -> None:
    start_root = tmp_path / "start"
    (start_root / "主题甲").mkdir(parents=True)
    (start_root / "主题甲" / "description.md").write_text(
        "# 主题甲\n\n甲目录独有说明正文。\n\n- [页一](页一.md)\n", encoding="utf-8",
    )
    (start_root / "主题甲" / "页一.md").write_text("# 页一\n\n甲页既有正文。\n", encoding="utf-8")
    sandbox = tmp_path / "sandbox"
    root = sandbox / "context"
    context_pipeline._copy_tree(start_root, root)
    (root / "主题乙").mkdir()
    (root / "主题乙" / "新页.md").write_text("# 新页\n\n独立采集成果。\n", encoding="utf-8")
    baseline = context_pipeline._snapshot_managed_files(start_root)
    processed: dict[str, object] = {"documents": [{"logical_id": "notes/kept"}], "deleted_ids": []}
    relocations = {"主题甲/页一.md": "主题丙/页一.md"}
    failure = context_pipeline._attributable_integrity_error(
        "agent move lost the body of its original description",
        reason="description_body_lost",
        original="主题甲/description.md",
        target="主题丙/description.md",
    )
    validated: list[int] = []

    def validate(_text: str, _sandbox: Path) -> list[str]:
        validated.append(1)
        return []

    outcome = context_pipeline._rollback_agent_move_groups(
        processed,
        sandbox=sandbox,
        start_root=start_root,
        context_baseline=baseline,
        source_root=tmp_path / "source-meta",
        final_context_root=root,
        source_ids={"notes/kept": "src_" + "1" * 32},
        deleted_source_ids=set(),
        alias_targets={},
        validate=validate,
        failure=failure,
        relocations=relocations,
        baseline_original_by_candidate={},
        attribution=context_pipeline._agent_move_attribution(failure),
        candidate_root=None,
    )

    # No trusted mapping joins the attributed group, so repeating it cannot
    # make progress and the whole round stays rejected.
    assert outcome == "rejected"
    assert validated == []
    assert (root / "主题甲" / "页一.md").is_file()


class _CountedTagPattern:
    def __init__(self, pattern: Any) -> None:
        self._pattern = pattern

    def match(self, string: str, pos: int = 0, endpos: int | None = None) -> Any:
        self.scanned.append((len(string) if endpos is None else endpos) - pos)
        return self._pattern.match(string, pos, endpos)


def test_html_block_comment_ranges_scans_each_comment_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import markdown_it.rules_inline.html_inline as html_inline_module

    if hasattr(context_pipeline, "_html_comment_tag_pattern"):
        counted = _CountedTagPattern(context_pipeline._html_comment_tag_pattern())
        monkeypatch.setattr(context_pipeline, "_html_comment_tag_pattern", lambda: counted)
    else:
        counted = _CountedTagPattern(html_inline_module.HTML_TAG_RE)
        monkeypatch.setattr(html_inline_module, "HTML_TAG_RE", counted)
    counted.scanned = []
    for comments in (100, 200, 400):
        markdown = "<!-- c -->" * comments + "\n\nVisible."
        counted.scanned.clear()
        ranges = context_pipeline._html_block_comment_ranges(markdown, 0, len(markdown))

        assert len(ranges) == comments
        assert sum(counted.scanned) <= 10 * comments + 16


@pytest.mark.parametrize(
    ("markdown", "begin", "finish"),
    [
        ("<!-- c --><!-- c --><!-- c -->", 0, 30),
        ("<!--\n`-->`\nVisible.\n", 0, 21),
        ("<!--\n```\n-->\nVisible.\n", 0, 24),
        ("<!-- unclosed\nVisible.\n", 0, 24),
        ("<!-- a --><!-- b -->\n", 0, 19),
        ("<!-- note --> visible tail\n", 0, 28),
        ("<!--->\n<!-- ok -->\n", 0, 18),
        ("<!---->\n", 0, 8),
        ("<!-- a -- b -->\n", 0, 16),
        ("text <!-- a --> more <!-- b --> tail\n", 0, 36),
        ("<!-- a -->\n<!-- b -->\n", 0, 12),
        ("<!-- a -->\n<!-- b -->\n", 11, 21),
    ],
)
def test_html_block_comment_ranges_matches_the_reference_scan(markdown: str, begin: int, finish: int) -> None:
    from markdown_it.rules_inline.html_inline import HTML_TAG_RE

    def reference() -> list[tuple[int, int, str]]:
        ranges: list[tuple[int, int, str]] = []
        cursor = begin
        while True:
            index = markdown.find("<!--", cursor, finish)
            if index < 0:
                return ranges
            match = HTML_TAG_RE.match(markdown[index:finish])
            if match is None:
                ranges.append((index, finish, "comment"))
                return ranges
            ranges.append((index, index + match.end(), "comment"))
            cursor = index + match.end()

    assert context_pipeline._html_block_comment_ranges(markdown, begin, finish) == reference()
