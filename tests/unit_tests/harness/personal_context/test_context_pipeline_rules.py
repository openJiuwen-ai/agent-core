from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
import pytest

import openjiuwen.harness.personal_context.context_pipeline as context_pipeline
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.context_pipeline import ContextPipelineService
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from openjiuwen.harness.personal_context.source_metadata import source_id_for_locator, upsert_source_metadata


@pytest.mark.asyncio
async def test_retain_related_documents_preserves_valid_managed_block(tmp_path: Path) -> None:
    context_root = tmp_path / "context"
    context_root.mkdir()
    one = context_root / "one.md"
    two = context_root / "two.md"
    examples = (
        "```markdown\n<!-- personal-context-related:start --> ... <!-- end -->\n```\n"
        "~~~\n<!-- personal-context-related:end -->\n~~~\n"
        "`<!-- personal-context-related:start -->`\n\n"
        "    <!-- personal-context-related:end -->\n\n"
    )
    prefix = (
        "# One\n\n"
        f"<!-- personal-context-managed-source: src_{1:032x} -->\n\n"
        "User-authored body.\n\n"
        + examples
    )
    original = (
        prefix
        + "<!-- personal-context-related:start -->\n"
        "## 相关文档\n\n"
        "- [Two](two.md)\n"
        "```md\n<!-- personal-context:navigation:start -->\n```\n"
        "<!-- personal-context-related:end -->\n"
        + examples
    )
    one.write_text(original, encoding="utf-8")
    two.write_text(
        f"# Two\n\n<!-- personal-context-managed-source: src_{2:032x} -->\n",
        encoding="utf-8",
    )

    changed = await context_pipeline._retain_valid_related_documents(context_root)

    assert changed == set()
    assert one.read_text(encoding="utf-8") == original
    assert context_pipeline._replace_managed_block(
        original,
        start=context_pipeline._RELATED_START,
        end=context_pipeline._RELATED_END,
        body="Replacement",
        default_heading="One",
    ) == (
        prefix
        + "<!-- personal-context-related:start -->\nReplacement\n<!-- personal-context-related:end -->\n"
        + examples
    )
    crlf = (
        "<!-- quote ` -->\r\n"
        "# One\r\n\r\n"
        "<!-- personal-context:navigation:start -->\r\n"
        "old body\r\n"
        "<!-- personal-context:navigation:end -->\r\n"
        "<!-- quote ` -->\r\n"
    )
    assert context_pipeline._replace_managed_block(
        crlf,
        start=context_pipeline._ROOT_NAVIGATION_START,
        end=context_pipeline._ROOT_NAVIGATION_END,
        body="New\nBody",
        default_heading="One",
    ) == (
        "<!-- quote ` -->\r\n"
        "# One\r\n\r\n"
        "<!-- personal-context:navigation:start -->\r\n"
        "New\r\nBody\r\n"
        "<!-- personal-context:navigation:end -->\r\n"
        "<!-- quote ` -->\r\n"
    )


def test_managed_block_bounds_ignores_code_examples_and_rejects_real_markers() -> None:
    start = context_pipeline._RELATED_START
    end = context_pipeline._RELATED_END
    examples = (
        f"```markdown\n{start}\n{end}\n```\n"
        f"~~~\n{start}\n~~~\n"
        f"`{start}`\n\n"
        f"    {end}\n\n"
    )
    block = f"{start}\n- [Two](two.md)\n{end}"
    valid = f"# Page\n\n{examples}{block}\n{examples}"

    begin, finish = context_pipeline._managed_block_bounds(valid, start=start, end=end)

    assert valid[begin:finish] == block
    inline = f"# Page\n\n{start} kept {end}\n"
    inline_begin, inline_finish = context_pipeline._managed_block_bounds(inline, start=start, end=end)
    assert inline[inline_begin:inline_finish] == f"{start} kept {end}"
    wrapped = f"<!-- personal-context documentation {start} -->\n<!-- note {end} -->\n"
    assert context_pipeline._managed_block_bounds(wrapped, start=start, end=end) is None
    around = f"<!-- quote ` {start} -->\n{block}\n<!-- quote ` {end} -->\n"
    around_begin, around_finish = context_pipeline._managed_block_bounds(around, start=start, end=end)
    assert around[around_begin:around_finish] == block
    assert context_pipeline._managed_block_bounds(examples, start=start, end=end) is None
    for malformed in (
        start,
        end,
        f"{start}\n{start}\n{end}",
        f"{start}\n{context_pipeline._ROOT_NAVIGATION_START}\n{end}",
        f"\\`{start}`",
    ):
        with pytest.raises(BaseError, match="managed Markdown block markers"):
            context_pipeline._managed_block_bounds(malformed, start=start, end=end)


def test_managed_pages_by_source_ignores_marker_examples_in_code(tmp_path: Path) -> None:
    context_root = tmp_path / "context"
    context_root.mkdir()
    source_id = f"src_{1:032x}"
    example_id = f"src_{2:032x}"
    page = context_root / "one.md"
    page.write_text(
        "<!-- quote ` -->\r\n"
        f"<!-- personal-context-managed-source: {source_id} -->\r\n\r\n"
        f"```markdown\n<!-- personal-context-managed-source: {example_id} -->\n```\n\r\n"
        f"`<!-- personal-context-managed-source: {example_id} -->`\n"
        "inline `code`\r\n",
        encoding="utf-8",
    )

    assert context_pipeline._managed_pages_by_source(context_root) == {source_id: page}


@pytest.mark.asyncio
async def test_cleanup_run_state_defers_sandbox_removal_after_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config(), input_queue=asyncio.Queue())
    key = ("gitcode-service", "run-id")
    lease = object()
    released: list[object] = []

    def failing_delete(_key: tuple[str, str]) -> None:
        raise context_pipeline._publish_error("run sandbox could not be removed")

    monkeypatch.setattr(context_pipeline, "release_sandbox", released.append)
    monkeypatch.setattr(service, "_delete_run_sandbox", failing_delete)
    service._run_states[key] = {"status": "published", "sandbox_lease": lease}

    await service._cleanup_run_state(key)

    assert released == [lease]
    assert service._run_states == {}


@pytest.mark.asyncio
async def test_cleanup_run_state_still_raises_before_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config(), input_queue=asyncio.Queue())
    key = ("gitcode-service", "run-id")
    lease = object()
    released: list[object] = []

    def failing_delete(_key: tuple[str, str]) -> None:
        raise context_pipeline._publish_error("run sandbox could not be removed")

    monkeypatch.setattr(context_pipeline, "release_sandbox", released.append)
    monkeypatch.setattr(service, "_delete_run_sandbox", failing_delete)
    service._run_states[key] = {"status": "finishing", "sandbox_lease": lease}

    with pytest.raises(BaseError, match="run sandbox could not be removed"):
        await service._cleanup_run_state(key)

    assert released == []
    assert service._run_states[key]["sandbox_lease"] is lease


@pytest.mark.asyncio
async def test_cleanup_run_state_never_swallows_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config(), input_queue=asyncio.Queue())
    key = ("gitcode-service", "run-id")

    def cancelled_delete(_key: tuple[str, str]) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(service, "_delete_run_sandbox", cancelled_delete)
    service._run_states[key] = {"status": "published"}

    with pytest.raises(asyncio.CancelledError):
        await service._cleanup_run_state(key)

    assert key in service._run_states


@pytest.mark.asyncio
async def test_retain_related_documents_prunes_only_stale_managed_block(tmp_path: Path) -> None:
    context_root = tmp_path / "context"
    context_root.mkdir()
    one = context_root / "one.md"
    one.write_text(
        "# One\n\n"
        f"<!-- personal-context-managed-source: src_{1:032x} -->\n\n"
        "Keep [user-authored missing link](missing-user.md).\n\n"
        "<!-- personal-context-related:start -->\n"
        "## 相关文档\n\n"
        "- [Deleted](deleted.md)\n"
        "<!-- personal-context-related:end -->\n",
        encoding="utf-8",
    )

    changed = await context_pipeline._retain_valid_related_documents(context_root)

    retained = one.read_text(encoding="utf-8")
    assert changed == {"one.md"}
    assert "[user-authored missing link](missing-user.md)" in retained
    assert "personal-context-related" not in retained
    assert "[Deleted](deleted.md)" not in retained


@pytest.mark.asyncio
async def test_semantic_finalization_refreshes_related_documents_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context_root = tmp_path / "context"
    context_root.mkdir()
    (context_root / "description.md").write_text("# Context\n", encoding="utf-8")
    refreshed = False

    async def refresh(_context_root: Path, *, embed_texts: object) -> set[str]:
        nonlocal refreshed
        refreshed = True
        assert embed_texts is None
        return set()

    monkeypatch.setattr(context_pipeline, "_refresh_related_documents_hybrid", refresh)

    await context_pipeline._finalize_semantic_context_hybrid(context_root, embed_texts=None)

    assert refreshed


def test_page_source_distribution_propagates_cooperative_cancellation(tmp_path: Path) -> None:
    context_root = tmp_path / "context"
    source_root = tmp_path / "source-meta"
    context_root.mkdir()
    source_root.mkdir()
    page = context_root / "one.md"
    page.write_text("[Two](two.md)\n", encoding="utf-8")
    (context_root / "two.md").write_text("# Two\n", encoding="utf-8")
    checks = 0

    def cancel_requested() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 2

    with pytest.raises(asyncio.CancelledError):
        context_pipeline._page_source_distribution(
            page,
            context_root=context_root,
            source_root=source_root,
            cancel_requested=cancel_requested,
        )


@pytest.mark.asyncio
async def test_rules_increment_reuses_existing_page_source_distribution_across_documents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context_root = tmp_path / "context"
    source_root = tmp_path / "source-meta"
    topic = context_root / "Python"
    topic.mkdir(parents=True)
    (context_root / "description.md").write_text("# Context\n", encoding="utf-8")
    (topic / "description.md").write_text("# Python\n", encoding="utf-8")

    existing_item = RawChangeItem(
        **_item(
            "existing/python",
            original_ref="https://example.test/existing/python",
            title="Python async runtime",
            content="Python async runtime event loop and task cancellation.",
        )
    )
    existing_source_id = upsert_source_metadata(
        source_root,
        existing_item,
        provider="local_files",
        service_id="existing",
        observed_at="2026-09-14T00:00:00+00:00",
    )
    existing_page = topic / "existing.md"
    existing_page.write_text(
        context_pipeline._rules_source_page(
            {
                "logical_id": existing_item.logical_id,
                "title": existing_item.title,
                "markdown": existing_item.content,
            },
            source_id=existing_source_id,
        ),
        encoding="utf-8",
    )

    documents: list[dict[str, object]] = []
    source_ids: dict[str, str] = {}
    for index in range(2):
        item = RawChangeItem(
            **_item(
                f"new/python-{index}",
                original_ref=f"https://example.test/new/python-{index}",
                title=f"Python async task {index}",
                content="Python async runtime event loop and task cancellation.",
            )
        )
        source_ids[item.logical_id] = upsert_source_metadata(
            source_root,
            item,
            provider="local_files",
            service_id="new",
            observed_at="2026-09-14T00:00:00+00:00",
        )
        documents.append(
            {
                "logical_id": item.logical_id,
                "title": item.title,
                "markdown": item.content,
            }
        )

    real_distribution = context_pipeline._page_source_distribution
    existing_reads = 0

    def count_existing_page(*args: object, **kwargs: object) -> dict[tuple[str, str], float]:
        nonlocal existing_reads
        if args and args[0] == existing_page:
            existing_reads += 1
        return real_distribution(*args, **kwargs)  # type: ignore[arg-type]

    async def no_recluster(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    async def no_finalize(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(context_pipeline, "_page_source_distribution", count_existing_page)
    monkeypatch.setattr(context_pipeline, "_recluster_context_candidate", no_recluster)
    monkeypatch.setattr(context_pipeline, "_finalize_semantic_context_hybrid", no_finalize)

    await context_pipeline._apply_rules_increment(
        context_root,
        source_root=source_root,
        provider="local_files",
        processed={"documents": documents},
        source_ids_by_logical_id=source_ids,
        deleted_source_ids=set(),
        run_time=datetime.now(timezone.utc),
    )

    assert existing_reads == 1


@pytest.mark.asyncio
async def test_rules_increment_enumerates_placement_directories_once_per_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context_root = tmp_path / "context"
    source_root = tmp_path / "source-meta"
    topic = context_root / "Python"
    topic.mkdir(parents=True)
    (context_root / "description.md").write_text("# Context\n", encoding="utf-8")
    (topic / "description.md").write_text("# Python\n", encoding="utf-8")
    (topic / "existing.md").write_text("# Python async runtime\n", encoding="utf-8")

    documents: list[dict[str, object]] = []
    source_ids: dict[str, str] = {}
    for index in range(2):
        item = RawChangeItem(
            **_item(
                f"new/directory-cache-{index}",
                original_ref=f"https://example.test/new/directory-cache-{index}",
                title=f"Python async task {index}",
                content="Python async runtime event loop and task cancellation.",
            )
        )
        source_ids[item.logical_id] = upsert_source_metadata(
            source_root,
            item,
            provider="local_files",
            service_id="new",
            observed_at="2026-09-14T00:00:00+00:00",
        )
        documents.append(
            {
                "logical_id": item.logical_id,
                "title": item.title,
                "markdown": item.content,
            }
        )

    real_directories = context_pipeline._semantic_context_directories
    enumeration_count = 0

    def count_directories(root: Path) -> list[Path]:
        nonlocal enumeration_count
        enumeration_count += 1
        return real_directories(root)

    async def no_recluster(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    async def no_finalize(*_args: object, **_kwargs: object) -> set[str]:
        return set()

    monkeypatch.setattr(context_pipeline, "_semantic_context_directories", count_directories)
    monkeypatch.setattr(context_pipeline, "_recluster_context_candidate", no_recluster)
    monkeypatch.setattr(context_pipeline, "_finalize_semantic_context_hybrid", no_finalize)

    await context_pipeline._apply_rules_increment(
        context_root,
        source_root=source_root,
        provider="local_files",
        processed={"documents": documents},
        source_ids_by_logical_id=source_ids,
        deleted_source_ids=set(),
        run_time=datetime.now(timezone.utc),
        preserve_existing_paths=True,
        refresh_related_documents=False,
        use_source_prior=False,
    )

    assert enumeration_count == 1


def test_copy_and_publish_tree_skips_identical_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = tmp_path / "candidate"
    target = tmp_path / "target"
    candidate.mkdir()
    target.mkdir()
    (candidate / "one.md").write_text("# One\n", encoding="utf-8")
    (target / "one.md").write_text("# One\n", encoding="utf-8")
    writes: list[Path] = []
    real_atomic_write = context_pipeline._atomic_write

    def record_write(path: Path, data: bytes) -> None:
        writes.append(path)
        real_atomic_write(path, data)

    monkeypatch.setattr(context_pipeline, "_atomic_write", record_write)

    obsolete = context_pipeline._copy_and_publish_tree(candidate, target)

    assert obsolete == set()
    assert writes == []


def test_changed_source_ids_capture_prewrite_version_and_accumulate(tmp_path: Path) -> None:
    item = RawChangeItem(
        logical_id="one",
        revision_id="r1",
        operation="upsert",
        title="检索",
        content="检索正文",
        original_ref="https://example.test/one",
    )
    state: dict[str, object] = {"source_alias_by_id": {}, "source_id_by_logical_id": {}, "changed_source_ids": set()}

    def register(value: RawChangeItem) -> None:
        context_pipeline._register_batch_source_refs(
            tmp_path,
            FetchBatch(batch_id="batch", items=[value]),
            provider="github",
            service_id="github-main",
            state=state,
        )

    source_id = source_id_for_locator(item.original_ref)
    register(item)
    assert state["changed_source_ids"] == {source_id}
    state["changed_source_ids"] = set()
    register(item)
    assert state["changed_source_ids"] == set()
    changed = item.model_copy(update={"content": "新的检索内容"})
    register(changed)
    register(changed)
    assert state["changed_source_ids"] == {source_id}
    state["changed_source_ids"] = set()
    register(changed.model_copy(update={"revision_id": "r2"}))
    assert state["changed_source_ids"] == {source_id}


@pytest.mark.skipif(os.name != "nt", reason="Windows long-path atomic write regression")
def test_atomic_write_supports_managed_windows_paths_over_max_path(tmp_path: Path) -> None:
    target = tmp_path.joinpath(*(f"segment-{index}-" + "x" * 60 for index in range(4))) / "page.md"
    assert len(str(target)) > 260

    context_pipeline._atomic_write(target, b"published")

    extended_target = Path("\\\\?\\" + str(target.absolute()))
    assert extended_target.read_bytes() == b"published"


@pytest.mark.skipif(os.name != "nt", reason="Windows long-path candidate regression")
def test_candidate_navigation_and_reference_graph_support_windows_long_paths(tmp_path: Path) -> None:
    context_root = tmp_path / "context"
    source_root = tmp_path / "source-meta"
    long_directory = context_root / ("中文长目录" * 16)
    page = long_directory / (("长页面" * 60) + "回归.md")
    item = RawChangeItem(
        logical_id="local/long-path",
        revision_id="rev-1",
        operation="upsert",
        title="完整长标题",
        content="长路径回归正文。",
        original_ref="https://example.test/long-path",
        metadata={"kind": "document"},
    )
    source_id = upsert_source_metadata(
        source_root,
        item,
        provider="local_files",
        service_id="long-path-test",
        observed_at="2026-09-03T00:00:00+00:00",
    )
    assert len(str(page)) > 260

    context_pipeline._atomic_write(
        context_root / "description.md",
        f"# Context\n\n- [长目录](<{long_directory.name}/description.md>)\n".encode("utf-8"),
    )
    context_pipeline._atomic_write(
        long_directory / "description.md",
        f"# 长目录\n\n- [长页面](<{page.name}>)\n".encode("utf-8"),
    )
    context_pipeline._atomic_write(
        page,
        f"# 完整长标题\n\n[来源](../../source-meta/{source_id}.md)\n".encode("utf-8"),
    )

    context_pipeline._validate_candidate(
        context_root,
        final_context_root=context_root,
        source_root=source_root,
    )
    context_pipeline._validate_reference_graph(
        context_root,
        final_context_root=context_root,
        source_root=source_root,
        repairable=False,
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows long-path sandbox cleanup regression")
def test_delete_run_sandbox_supports_nested_windows_paths_over_max_path(tmp_path: Path) -> None:
    service = ContextPipelineService(home=tmp_path, config=_config(), input_queue=asyncio.Queue())
    target = service._run_sandbox_path("gitcode-service", "run-id")
    long_file = target / "context" / ("nested-" + "x" * 70) / "sources" / "gitcode-service" / ("a" * 32 + ".md")
    assert len(str(long_file)) > 260
    extended_file = Path("\\\\?\\" + str(long_file.absolute()))
    extended_file.parent.mkdir(parents=True)
    extended_file.write_bytes(b"published")

    service._delete_run_sandbox(("gitcode-service", "run-id"))

    assert not target.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows directory-not-empty cleanup regression")
def test_remove_tree_retries_windows_directory_not_empty_with_extended_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "sandbox"
    target.mkdir()
    (target / "page.md").write_bytes(b"published")
    real_rmtree = context_pipeline.shutil.rmtree
    attempts: list[Path] = []

    def directory_not_empty_once(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
        attempts.append(Path(path))
        if len(attempts) == 1:
            error = OSError(41, "directory is not empty")
            error.winerror = 145
            raise error
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(context_pipeline.shutil, "rmtree", directory_not_empty_once)

    context_pipeline._remove_tree(target)

    assert len(attempts) == 2
    assert str(attempts[1]).startswith("\\\\?\\")
    assert not target.exists()


def _config() -> PersonalContextConfig:
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": True,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [],
        }
    )


def _item(
    logical_id: str = "notes/one",
    *,
    revision_id: str = "rev-1",
    content: str = "First paragraph.\n\nSecond paragraph.",
    original_ref: str | None = None,
    title: str = "One",
) -> dict[str, object]:
    return {
        "logical_id": logical_id,
        "revision_id": revision_id,
        "operation": "upsert",
        "title": title,
        "content": content,
        "original_ref": original_ref or f"file:///{logical_id}",
        "metadata": {"kind": "note"},
        "raw_snapshot": "raw source",
    }


# Upper bound for one queued event to complete. It only turns a hang into a
# failure; finishing a run does real CPU work (briefing and publication), so a
# tight bound fails on a loaded CI machine although nothing is stuck.




@pytest.mark.asyncio
async def test_workspace_symlink_is_rejected_before_publication(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, workspace, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    queue: asyncio.Queue[object] = asyncio.Queue(maxsize=8)
    service = ContextPipelineService(home=tmp_path, config=_config(), input_queue=queue)
    with pytest.raises(BaseError):
        await service.start()
    assert not service.is_running()
    assert not (outside / "context").exists()
    assert not (outside / "source-proofs").exists()


@pytest.mark.asyncio
async def test_start_rejects_uncontrolled_stale_sandbox_entry(tmp_path: Path) -> None:
    unexpected = tmp_path / "workspace" / "sandboxes" / "not a service"
    unexpected.mkdir(parents=True)
    marker = unexpected / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    queue: asyncio.Queue[object] = asyncio.Queue(maxsize=8)
    service = ContextPipelineService(home=tmp_path, config=_config(), input_queue=queue)

    with pytest.raises(BaseError):
        await service.start()

    assert marker.is_file()
    assert not service.is_running()


