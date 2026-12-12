# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic budgets, navigation preservation and effective-read policy."""

from datetime import date
import shutil

import pytest
from filelock import FileLock

from openjiuwen.harness.personal_context import context_guidance as guidance
from openjiuwen.harness.personal_context import context_pipeline as pipeline
from openjiuwen.harness.personal_context import context_usage as usage


def _library(home, count=1):
    root = home / "workspace/context"
    root.mkdir(parents=True)
    for index in range(count):
        topic = root / f"主题{index}"
        topic.mkdir()
        (topic / "description.md").write_text(f"# 主题{index}\n", encoding="utf-8")
        (topic / "资料.md").write_text(f"# 资料{index}\n\n资料{index}适用条件与使用方法。\n", encoding="utf-8")
    (root / "description.md").write_text("# 知识空间\n", encoding="utf-8")
    pipeline._render_context_navigation(root)
    return root


def _refresh(home, root, **kwargs):
    return guidance.refresh_guidance(root, home=home, source_root=home / "workspace/source-meta",
                                     max_subdirectories=200, **kwargs)


def _front(root):
    return (root / "description.md").read_text(encoding="utf-8").split(pipeline._ROOT_NAVIGATION_START)[0].rstrip()


@pytest.mark.parametrize("summary", [None, "模型提供的当前语义摘要。"])
@pytest.mark.parametrize(("locator", "source_uri"), [
    ("file:///notes/one", "file:///notes/one"),
    ("/notes/手册 #1.md", "file:///notes/%E6%89%8B%E5%86%8C%20%231.md"),
    ("C:/notes/手册 #1.md", "file:///C:/notes/%E6%89%8B%E5%86%8C%20%231.md"),
])
def test_generated_source_budget_keeps_original_entry_and_tail_change_evidence(tmp_path, summary, locator, source_uri):
    from openjiuwen.harness.personal_context.models import RawChangeItem
    from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata

    document = {"title": "资料", "markdown": "固定摘要。\n\nx", "original_ref": "https://example.test/manual?token=secret"}
    short = pipeline._rules_source_page(document, source_id="src_" + "a" * 32, summary_override=summary)
    document["markdown"] += "x" * (guidance.PAGE_CHARS - len(short))
    exact = pipeline._rules_source_page(document, source_id="src_" + "a" * 32, summary_override=summary)
    assert len(exact) == guidance.PAGE_CHARS
    assert "已截断" not in exact
    document["markdown"] += "y"
    bounded = pipeline._rules_source_page(document, source_id="src_" + "a" * 32, summary_override=summary)
    assert len(bounded) <= guidance.PAGE_CHARS
    assert "本页内容已截断" in bounded and "## 摘要" in bounded
    assert "https://example.test/manual" in bounded and "secret" not in bounded
    document["markdown"] += "tail changed outside the excerpt"
    changed = pipeline._rules_source_page(document, source_id="src_" + "a" * 32, summary_override=summary)
    assert bounded != changed
    assert bounded.split("## 正文", 1)[1] == changed.split("## 正文", 1)[1]
    source_root = tmp_path / "workspace/source-meta"
    source = upsert_source_metadata(
        source_root, RawChangeItem(logical_id="manual", revision_id="1", operation="upsert", title="手册",
                                   content="原始全文", original_ref=locator),
        provider="local_files", service_id="local", observed_at="2026-12-10T00:00:00Z",
    )
    document["original_ref"] = "<local source path withheld; use the supplied content>"
    generated = pipeline._rules_source_page(document, source_id=source, source_root=source_root,
                                             summary_override=summary)
    assert source_uri in generated
    assert "withheld" not in generated
    page = tmp_path / "workspace/context/主题/手册.md"
    page.parent.mkdir(parents=True)
    footer = (f"\n{pipeline._SOURCE_LINKS_START}\n" + "来源说明。\n" * 20 +
              f"[原始来源](../../source-meta/{source}.md)\n{pipeline._SOURCE_LINKS_END}\n")
    page.write_text(generated + footer, encoding="utf-8")
    guidance.bound_generated_pages(page.parent.parent, {"主题/手册.md"}, {source: document}, source_root=source_root)
    published = page.read_text(encoding="utf-8")
    assert len(published) <= guidance.PAGE_CHARS
    assert footer.strip() in published and source_uri in published
    pipeline._render_context_navigation(page.parent.parent)
    pipeline._validate_reference_graph(
        page.parent.parent, final_context_root=page.parent.parent, source_root=source_root, repairable=False,
    )


def test_long_legacy_root_migrates_without_losing_last_navigation_or_unique_knowledge(tmp_path):
    root = _library(tmp_path, 135)
    original = (root / "description.md").read_text(encoding="utf-8")
    unique = "## 测试进展\n\n" + "唯一事实与版本条件。\n" * 1500 + "\n[原有资料](主题134/资料.md)\n"
    (root / "description.md").write_text(original + "\n" + unique, encoding="utf-8")
    _refresh(tmp_path, root)
    text = (root / "description.md").read_text(encoding="utf-8")
    assert len(_front(root)) <= guidance.DESCRIPTION_TARGET
    assert all(section in text[:1000] for section in ("知识范围", "阅读路线", "重要信息", "常用资料", "最近更新"))
    assert "主题134/description.md" in text.split(pipeline._ROOT_NAVIGATION_START)[1]
    [details] = list(root.rglob("说明详情.md"))
    detail_text = details.read_text(encoding="utf-8")
    assert "唯一事实与版本条件。\n" * 1500 in detail_text
    assert "../主题134/资料.md" in detail_text
    pipeline._validate_candidate(root, final_context_root=root, source_root=tmp_path / "workspace/source-meta",
                                 max_pages_per_directory=200, max_subdirectories_per_directory=200)
    snapshot = {page.relative_to(root): page.read_bytes() for page in root.rglob("*.md")}
    _refresh(tmp_path, root, unchanged=True)
    assert {page.relative_to(root): page.read_bytes() for page in root.rglob("*.md")} == snapshot


@pytest.mark.parametrize("size", [4096, 4097])
def test_root_explanation_threshold_excludes_complete_navigation(tmp_path, size):
    root = _library(tmp_path)
    _refresh(tmp_path, root)
    text = (root / "description.md").read_text(encoding="utf-8")
    before, links = text.split(pipeline._ROOT_NAVIGATION_START, 1)
    front = before.rstrip() + "\n\n"
    front += "x" * (size - len(front))
    (root / "description.md").write_text(front + "\n\n" + pipeline._ROOT_NAVIGATION_START + links, encoding="utf-8")
    _refresh(tmp_path, root, unchanged=True)
    if size == 4096:
        assert len(_front(root)) == 4096
        assert not list(root.rglob("说明详情.md"))
    else:
        assert len(_front(root)) <= 2048
        assert len(list(root.rglob("说明详情.md"))) == 1


@pytest.mark.parametrize("failure_target", ["root", "levels"])
def test_guidance_failure_and_busy_publication_preserve_existing_files(tmp_path, monkeypatch, failure_target):
    root = _library(tmp_path)
    (root / "description.md").write_text((root / "description.md").read_text(encoding="utf-8") + "\n" + "旧知识" * 3000,
                                         encoding="utf-8")
    before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*.md")}
    original_write = pipeline._atomic_write
    failed = False

    def reject_root(path, data):
        nonlocal failed
        target = root / "description.md" if failure_target == "root" else usage._state_path(tmp_path, "context_levels.json")
        if path == target and not failed:
            failed = True
            raise OSError("controlled auxiliary write failure")
        original_write(path, data)

    monkeypatch.setattr(pipeline, "_atomic_write", reject_root)
    assert guidance.try_refresh_guidance(root, home=tmp_path, source_root=tmp_path / "workspace/source-meta",
                                         published=True) == set()
    assert failed
    assert not usage._state_path(tmp_path, "context_levels.json").exists()
    assert not (tmp_path / "state/context-publication").exists()
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*.md")} == before
    monkeypatch.setattr(pipeline, "_atomic_write", original_write)
    with FileLock(usage._state_path(tmp_path, "context_update.lock"), timeout=0).acquire(timeout=0):
        assert guidance.try_refresh_guidance(root, home=tmp_path, source_root=tmp_path / "workspace/source-meta",
                                             unchanged=True, published=True) == set()
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*.md")} == before
    journal = tmp_path / "state/context-publication"
    journal.mkdir()
    assert _refresh(tmp_path, root, unchanged=True, published=True) == set()
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*.md")} == before
    journal.rmdir()
    cancelled = False

    def cancel_after_dependency(path, data):
        nonlocal cancelled
        original_write(path, data)
        cancelled = True

    monkeypatch.setattr(pipeline, "_atomic_write", cancel_after_dependency)
    assert guidance.try_refresh_guidance(root, home=tmp_path, source_root=tmp_path / "workspace/source-meta",
                                         published=True, cancelled=lambda: cancelled) == set()
    assert cancelled
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*.md")} == before


def test_read_frequency_deduplicates_session_and_business_date_and_prunes_old_data():
    record = {}
    for _ in range(5):
        usage._record_visit(record, "session-a", date(2026, 12, 9))
    usage._record_visit(record, "session-b", date(2026, 12, 9))
    usage._record_visit(record, "session-a", date(2026, 12, 10))
    record["visits"]["2026-11-10"] = ["expired"]
    record["visits"]["2026-11-11"] = ["retained", "retained"]
    assert guidance._visit_count(record, date(2026, 12, 10)) == 4
    usage._record_visit(record, "session-a", date(2026, 12, 10))
    assert guidance._visit_count(record, date(2026, 12, 10)) == 4
    assert "2026-11-10" not in record["visits"]


def test_root_migration_keeps_original_readable_near_reader_safety_limit(tmp_path):
    from openjiuwen.harness.personal_context.context_graph import read_context_graph_page

    root = _library(tmp_path)
    description = root / "description.md"
    text = (f"# 手写知识空间\n\n{pipeline._ROOT_NAVIGATION_START}\n## 目录导航\n\n"
            f"- [主题0](主题0/description.md)\n{pipeline._ROOT_NAVIGATION_END}\n")
    original = text.encode("utf-8") + b"x" * (2 * 1024 * 1024 - len(text.encode("utf-8")))
    description.write_bytes(original)
    assert read_context_graph_page(tmp_path, "page:description.md")["markdown"].encode("utf-8") == original
    assert guidance.try_refresh_guidance(root, home=tmp_path, source_root=tmp_path / "workspace/source-meta") == set()
    assert read_context_graph_page(tmp_path, "page:description.md")["markdown"].encode("utf-8") == original
    assert not list(root.rglob("说明详情.md"))


def test_guidance_reuses_current_evidence_and_groups_source_updates(tmp_path):
    from openjiuwen.harness.personal_context.models import RawChangeItem
    from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata

    root = _library(tmp_path, 3)
    source = upsert_source_metadata(
        tmp_path / "workspace/source-meta",
        RawChangeItem(logical_id="manual", revision_id="1", operation="upsert", title="摄影手册",
                      content="摄影原文", original_ref="https://example.test/manual"),
        provider="web", service_id="web", observed_at="2026-12-10T00:00:00Z",
    )
    for index in (0, 1):
        page = root / f"主题{index}/资料.md"
        page.write_text(page.read_text(encoding="utf-8") + pipeline._managed_source_comment(source), encoding="utf-8")
    _refresh(tmp_path, root)
    description = root / "description.md"
    original = description.read_text(encoding="utf-8")
    changed_route = "- [如何确定曝光](主题1/资料.md) 结合当前手册核对。"
    retained_route = "- [如何安排构图](主题2/资料.md) 按已有方法选择。"
    original = original.replace("## 阅读路线\n\n", f"## 阅读路线\n\n{changed_route}\n{retained_route}\n", 1)
    description.write_text(original, encoding="utf-8")
    baseline = tmp_path / "baseline"
    shutil.copytree(root, baseline)
    (root / "主题0/资料.md").write_text("# 手册已变\n\n新的曝光条件。\n" + pipeline._managed_source_comment(source),
                                            encoding="utf-8")
    _refresh(tmp_path, root, baseline_root=baseline, changed_paths={"主题0/资料.md"})
    text = description.read_text(encoding="utf-8")
    assert changed_route not in text
    assert retained_route in text
    recent = text.split("## 最近更新", 1)[1].split(guidance._END, 1)[0]
    assert recent.count("摄影手册") == 1
    assert "主题0/资料.md" in recent or "主题1/资料.md" in recent
    legacy = "- [适用型号](主题1/资料.md) 所有型号均可直接使用。"
    description.write_text(text + "\n## 重要信息\n\n" + legacy + "\n", encoding="utf-8")
    version_baseline = tmp_path / "version-baseline"
    shutil.copytree(root, version_baseline)
    upsert_source_metadata(
        tmp_path / "workspace/source-meta",
        RawChangeItem(logical_id="manual", revision_id="2", operation="upsert", title="新版摄影手册",
                      content="新版仅适用 A 型号", original_ref="https://example.test/manual"),
        provider="web", service_id="web", observed_at="2026-12-10T01:00:00Z",
    )
    _refresh(tmp_path, root, baseline_root=version_baseline, changed_paths={"description.md"},
             changed_source_ids={source})
    current = description.read_text(encoding="utf-8")
    assert legacy not in current
    assert "来源已更新，需核对原文。" in current
    [history] = list(root.rglob("说明详情.md"))
    assert "所有型号均可直接使用。" in history.read_text(encoding="utf-8")
    assert "不再作为当前结论" in history.read_text(encoding="utf-8")


@pytest.mark.parametrize("published, recorded, candidate_level", [
    (True, "agent", None), (True, None, None),
    (False, "balanced", None), (False, None, None), (False, "rules", "agent"),
])
def test_migration_registers_inherited_detail_and_rules_directory_levels(tmp_path, published, recorded, candidate_level):
    from openjiuwen.harness.personal_context import context_levels

    root = _library(tmp_path)
    description = root / "description.md"
    description.write_text(description.read_text(encoding="utf-8") + "旧根独有内容。\n" * 1000, encoding="utf-8")
    old_levels = {"主题0/资料.md": "balanced"}
    if recorded is not None:
        old_levels["description.md"] = recorded
    context_levels.write_levels(tmp_path, old_levels)
    sandbox = {"description.md": candidate_level} if candidate_level else {}
    _refresh(tmp_path, root, published=published, sandbox_levels=sandbox)
    [detail] = root.rglob("说明详情.md")
    relative = detail.relative_to(root).as_posix()
    expected = candidate_level or recorded or "unknown"
    if published:
        levels = context_levels.read_levels(tmp_path)
        assert levels["主题0/资料.md"] == "balanced"
    else:
        assert context_levels.read_levels(tmp_path) == old_levels
        levels = context_levels.publication_levels(
            tmp_path, root, relocations={}, sandbox_values=sandbox,
            sandbox_fingerprints=context_levels.fingerprints(root),
        )
    assert levels[relative] == expected
    assert levels[(detail.parent / "description.md").relative_to(root).as_posix()] == "rules"


@pytest.mark.asyncio
@pytest.mark.parametrize("long_after_merge", [False, True])
async def test_publication_migration_levels_follow_selected_root(tmp_path, long_after_merge):
    import asyncio
    from openjiuwen.harness.personal_context import context_levels
    from openjiuwen.harness.personal_context.config import PersonalContextConfig
    from openjiuwen.harness.personal_context.models import FetchBatch

    root = _library(tmp_path)
    unique = "根中独有的事实。\n" * 1000
    if not long_after_merge:
        with (root / "description.md").open("a", encoding="utf-8") as stream:
            stream.write(unique)
    baseline = tmp_path / "baseline"
    shutil.copytree(root, baseline)
    sandbox = tmp_path / "sandbox"
    shutil.copytree(root, sandbox / "context")
    # A different publisher changes the live root and its recorded level.
    (root / "description.md").write_text("# 并发根\n\n" + unique, encoding="utf-8")
    pipeline._render_context_navigation(root)
    context_levels.write_levels(tmp_path, {"description.md": "rules", "主题0/资料.md": "balanced"})
    config = PersonalContextConfig.from_dict({"collection_enabled": True, "strategy_profile": "rules", "fetch_services": []})
    service = pipeline.ContextPipelineService(home=tmp_path, config=config, input_queue=asyncio.Queue())
    processed = {"_filesystem_candidate_prepared": True, "_filesystem_candidate_profile": "rules",
                 "_retaining": True, "_baseline_root_level": "agent", "_sandbox_levels": {},
                 "_publication_cursor": ("state/cursors/test.json", b'{"done":true}')}
    await service._publish_processed(
        service_id="test", run_id="test", batch=FetchBatch(batch_id="empty", items=()),
        processed=processed, sandbox=sandbox, baseline_root=baseline,
    )
    [detail] = root.rglob("说明详情.md")
    assert unique in detail.read_text(encoding="utf-8")
    levels = context_levels.read_levels(tmp_path)
    assert levels[detail.relative_to(root).as_posix()] == ("rules" if long_after_merge else "agent")
    assert levels[(detail.parent / "description.md").relative_to(root).as_posix()] == "rules"
    assert levels["主题0/资料.md"] == "balanced"
    assert (tmp_path / "state/cursors/test.json").read_bytes() == b'{"done":true}'
