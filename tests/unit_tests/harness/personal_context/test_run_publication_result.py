from __future__ import annotations

import json
from pathlib import Path

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import PersonalContext
from openjiuwen.harness.personal_context import context_pipeline as pipeline
from openjiuwen.harness.personal_context import personal_context as runtime
from openjiuwen.harness.personal_context._organization import quality_error
from openjiuwen.harness.personal_context.models import RawChangeItem
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata


def _write(root: Path, path: str, text: str) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def test_publication_counts_include_directory_nodes_and_ignore_non_markdown(tmp_path):
    before = pipeline._snapshot_context_nodes(tmp_path)
    _write(tmp_path, "description.md", "# Root\n")
    _write(tmp_path, "topic/description.md", "# Topic\n")
    _write(tmp_path, "topic/document.md", "# Document\nBody")
    _write(tmp_path, "index.json", "{}")
    assert pipeline._count_published_nodes(before, pipeline._snapshot_context_nodes(tmp_path)) == {
        "created_node_count": 3, "updated_node_count": 0, "no_new_content": False,
    }


def test_publication_counts_do_not_call_a_move_new_content(tmp_path):
    _write(tmp_path, "one.md", "# Document\nBody")
    before = pipeline._snapshot_context_nodes(tmp_path)
    (tmp_path / "one.md").rename(tmp_path / "renamed.md")
    result = pipeline._count_published_nodes(before, pipeline._snapshot_context_nodes(tmp_path))
    assert result["created_node_count"] == result["updated_node_count"] == 0
    assert result["no_new_content"] is True


def test_reclustered_page_with_rebased_links_is_updated_not_new(tmp_path):
    root = tmp_path / "context"
    source = upsert_source_metadata(
        tmp_path / "source-meta",
        RawChangeItem(logical_id="one", revision_id="1", operation="upsert", title="Page",
                      content="Body.", original_ref="https://example.test/one"),
        provider="local_files", service_id="notes", observed_at="2026-09-27T00:00:00Z",
    )
    markdown = f"# Page\n\n[来源](../../source-meta/{source}.md)\n\nBody.\n"
    _write(root, "old/page.md", markdown)
    before = pipeline._snapshot_context_nodes(root)
    rewritten = pipeline._rewrite_context_markdown_links(
        markdown, context_root=root, source_root=tmp_path / "source-meta",
        old_page_relative="old/page.md", new_page_relative="new/deep/renamed.md",
        mapping={"old/page.md": "new/deep/renamed.md"},
    )
    assert "../../../source-meta/" in rewritten
    _write(root, "new/deep/renamed.md", rewritten)
    (root / "old/page.md").unlink()
    result = pipeline._count_published_nodes(before, pipeline._snapshot_context_nodes(root))
    assert result["created_node_count"] == 0
    assert result["updated_node_count"] == 1


def test_publication_counts_separate_updated_and_removed_nodes(tmp_path):
    _write(tmp_path, "one.md", "# Document\nBefore")
    before = pipeline._snapshot_context_nodes(tmp_path)
    _write(tmp_path, "one.md", "# Document\nAfter")
    result = pipeline._count_published_nodes(before, pipeline._snapshot_context_nodes(tmp_path))
    assert result == {"created_node_count": 0, "updated_node_count": 1, "no_new_content": False}
    (tmp_path / "one.md").unlink()
    assert pipeline._count_published_nodes(before, {})["no_new_content"] is False


@pytest.mark.parametrize(("old_target", "new_target"), [
    ("../A/description.md", "../B/description.md"),
    ("../../source-meta/src_A.md?ref=a/b#c/d", "../../source-meta/src_B.md?ref=a/b#c/d"),
])
def test_different_link_identity_is_not_mistaken_for_a_move(tmp_path, old_target, new_target):
    _write(tmp_path, "old/page.md", f"# Page\n[Link]({old_target})")
    before = pipeline._snapshot_context_nodes(tmp_path)
    (tmp_path / "old/page.md").unlink()
    _write(tmp_path, "new/page.md", f"# Page\n[Link]({new_target})")
    result = pipeline._count_published_nodes(before, pipeline._snapshot_context_nodes(tmp_path))
    assert result == {"created_node_count": 1, "updated_node_count": 0, "no_new_content": False}


def test_rebased_reference_keeps_query_and_fragment_with_slashes(tmp_path):
    _write(tmp_path, "old/page.md", '# Page\n[Link](<../A/description.md?ref=a/b#c/d> "Title")')
    before = pipeline._snapshot_context_nodes(tmp_path)
    (tmp_path / "old/page.md").unlink()
    _write(tmp_path, "new/deep/page.md", '# Page\n[Link](<../../A/description.md?ref=a/b#c/d> "Title")')
    result = pipeline._count_published_nodes(before, pipeline._snapshot_context_nodes(tmp_path))
    assert result == {"created_node_count": 0, "updated_node_count": 1, "no_new_content": False}


def test_unchanged_link_text_with_new_destination_is_not_a_negative_update(tmp_path):
    _write(tmp_path, "old/page.md", "# Page\n[Link](description.md)")
    before = pipeline._snapshot_context_nodes(tmp_path)
    (tmp_path / "old/page.md").unlink()
    _write(tmp_path, "new/page.md", "# Page\n[Link](description.md)")
    result = pipeline._count_published_nodes(before, pipeline._snapshot_context_nodes(tmp_path))
    assert result == {"created_node_count": 1, "updated_node_count": 0, "no_new_content": False}


def test_tracked_moves_compose_and_include_directory_references(tmp_path):
    _write(tmp_path, "old/description.md", "# Old topic")
    _write(tmp_path, "old/one.md", "# Same page\n[Topic](description.md)")
    _write(tmp_path, "old/two.md", "# Same page\n[Topic](description.md)")
    before = pipeline._snapshot_context_nodes(tmp_path)
    relocations = {}
    pipeline._record_context_relocations(relocations, {
        "old/one.md": "middle/one.md", "old/two.md": "middle/two.md",
        "old/description.md": "middle/description.md",
    })
    pipeline._record_context_relocations(relocations, {
        "middle/one.md": "new/one.md", "middle/two.md": "new/two.md",
        "middle/description.md": "new/description.md",
    })
    (tmp_path / "old").rename(tmp_path / "new")
    _write(tmp_path, "new/description.md", "# New topic")
    assert relocations["old/description.md"] == "new/description.md"
    result = pipeline._count_published_nodes(
        before, pipeline._snapshot_context_nodes(tmp_path), relocations=relocations,
    )
    assert result == {"created_node_count": 0, "updated_node_count": 1, "no_new_content": False}


def test_tracked_move_can_reuse_another_moved_pages_original_path():
    before = {"a.md": ("A", "A"), "b.md": ("B", "B")}
    after = {"c.md": ("A", "A"), "a.md": ("B", "B")}
    result = pipeline._count_published_nodes(before, after, relocations={"a.md": "c.md", "b.md": "a.md"})
    assert result == {"created_node_count": 0, "updated_node_count": 0, "no_new_content": True}


def test_tracked_move_record_survives_later_reuse_of_its_source_path():
    relocations = {}
    pipeline._record_context_relocations(relocations, {"a/页.md": "b/页.md"})
    pipeline._record_context_relocations(relocations, {"b/页.md": "c/页.md"})
    assert relocations == {"a/页.md": "c/页.md"}
    pipeline._record_context_relocations(relocations, {"a/页.md": "d/页.md"})
    assert relocations == {"a/页.md": "c/页.md"}


def test_agent_relocation_is_revoked_once_rollback_restores_or_removes_the_move(tmp_path):
    root = tmp_path / "context"
    _write(root, "甲/description.md", "# 甲\n")
    _write(root, "甲/页.md", "# 页\n\n原始正文。\n")
    _write(root, "乙/description.md", "# 乙\n")
    context_baseline = pipeline._snapshot_managed_files(root)
    (root / "甲" / "页.md").replace(root / "乙" / "页.md")
    relocations = {"甲/页.md": "乙/页.md"}

    pipeline._prune_agent_relocations(relocations, root=root, context_baseline=context_baseline)
    assert relocations == {"甲/页.md": "乙/页.md"}

    _write(root, "甲/页.md", "# 页\n\n原始正文。\n")
    pipeline._prune_agent_relocations(relocations, root=root, context_baseline=context_baseline)
    assert relocations == {}

    (root / "乙" / "页.md").unlink()
    relocations = {"甲/页.md": "乙/页.md"}
    pipeline._prune_agent_relocations(relocations, root=root, context_baseline=context_baseline)
    assert relocations == {}


def test_agent_relocation_survives_a_different_page_reusing_the_original_path(tmp_path):
    root = tmp_path / "context"
    _write(root, "甲/description.md", "# 甲\n")
    _write(root, "甲/页.md", "# 页\n\n原始正文。\n")
    _write(root, "乙/description.md", "# 乙\n")
    context_baseline = pipeline._snapshot_managed_files(root)
    (root / "甲" / "页.md").replace(root / "乙" / "页.md")
    _write(root, "甲/页.md", "# 页\n\n复用旧址的新页。\n")
    relocations = {"甲/页.md": "乙/页.md"}

    pipeline._prune_agent_relocations(relocations, root=root, context_baseline=context_baseline)
    assert relocations == {"甲/页.md": "乙/页.md"}


def _partial_selection_roots(tmp_path):
    live = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    sources = {
        logical_id: upsert_source_metadata(
            source_root,
            RawChangeItem(
                logical_id=logical_id, revision_id="1", operation="upsert", title=logical_id,
                content=f"Body {logical_id}.", original_ref=f"https://example.test/{logical_id}",
            ),
            provider="local_files", service_id="notes", observed_at="2026-09-27T00:00:00Z",
        )
        for logical_id in ("one", "two")
    }
    _write(live, "description.md", "# Context\n\n- [目录](目录/description.md)\n")
    _write(live, "目录/description.md", "# 目录\n\n- [页一](页一.md)\n- [页二](页二.md)\n")
    _write(live, "目录/页一.md", f"# 页一\n\n正文一。\n\n[来源](../../source-meta/{sources['one']}.md)\n")
    _write(live, "目录/页二.md", f"# 页二\n\n正文二。\n\n[来源](../../source-meta/{sources['two']}.md)\n")
    return live, source_root, sources


def test_partial_selection_revokes_relocations_when_no_group_can_be_assigned(tmp_path):
    live, source_root, sources = _partial_selection_roots(tmp_path)
    sandbox = tmp_path / "sandbox"
    root = sandbox / "context"
    for relative, markdown in (
        ("description.md", "# Context\n\n- [目录](目录/description.md)\n"),
        ("目录/description.md", "# 目录\n\n- [页一](页一.md)\n- [页二](页二.md)\n"),
        ("目录/页一.md", f"# 页一\n\n修订正文一。\n\n[来源](../../source-meta/{sources['one']}.md)\n"),
        ("目录/页二.md", f"# 页二\n\n修订正文二。\n\n[来源](../../source-meta/{sources['two']}.md)\n"),
    ):
        _write(root, relative, markdown)
    processed = {"documents": [{"logical_id": "one"}, {"logical_id": "two"}]}
    failure = quality_error(
        "directory_navigation", "candidate directory navigation is incomplete",
        paths=["其他目录/页三.md"], exhausted=True,
    )

    def validate(_text: str, _sandbox: Path) -> list[str]:
        processed["_agent_validation_error"] = failure
        return ["candidate directory navigation is incomplete"]

    relocations = {"目录/页一.md": "目录/页一-移动.md"}
    assert pipeline._select_agent_partial(
        processed, sandbox=sandbox, baseline_root=live,
        context_baseline=pipeline._snapshot_managed_files(live), source_root=source_root,
        final_context_root=live, source_ids=sources, alias_targets={},
        validate=validate, failure=failure, relocations=relocations,
    ) is False
    assert relocations == {}
    assert set(processed["_organization_errors"]) == {"one", "two"}


def test_partial_selection_revokes_relocations_when_the_rollback_cannot_be_validated(tmp_path):
    live, source_root, sources = _partial_selection_roots(tmp_path)
    sandbox = tmp_path / "sandbox"
    root = sandbox / "context"
    _write(root, "description.md", "# Context\n\n- [目录](目录/description.md)\n")
    _write(root, "目录/description.md", "# 目录\n\n- [页一](页一.md)\n- [页二](页二.md)\n- [页二移动](页二-移动.md)\n")
    _write(root, "目录/页一.md", f"# 页一\n\n修订正文一。\n\n[来源](../../source-meta/{sources['one']}.md)\n")
    _write(root, "目录/页二.md", f"# 页二\n\n复用旧址的新页。\n\n[来源](../../source-meta/{sources['two']}.md)\n")
    _write(root, "目录/页二-移动.md", f"# 页二\n\n移动后的正文二。\n\n[来源](../../source-meta/{sources['two']}.md)\n")
    processed = {"documents": [{"logical_id": "one"}, {"logical_id": "two"}]}
    rejected = quality_error(
        "directory_navigation", "candidate directory navigation is incomplete",
        paths=["目录/页一.md"], exhausted=True,
    )
    calls = {"count": 0}

    def validate(_text: str, _sandbox: Path) -> list[str]:
        calls["count"] += 1
        if calls["count"] == 1:
            processed["_agent_validation_error"] = rejected
            return ["candidate directory navigation is incomplete"]
        raise pipeline._publish_error("candidate could not be validated")

    relocations = {"目录/页二.md": "目录/页二-移动.md"}
    with pytest.raises(BaseError, match="could not be validated"):
        pipeline._select_agent_partial(
            processed, sandbox=sandbox, baseline_root=live,
            context_baseline=pipeline._snapshot_managed_files(live), source_root=source_root,
            final_context_root=live, source_ids=sources, alias_targets={},
            validate=validate, failure=rejected, relocations=relocations,
        )
    assert relocations == {}


@pytest.mark.asyncio
async def test_history_accepts_optional_result_and_keeps_legacy_unknown(tmp_path):
    core = PersonalContext(home=tmp_path)
    record = {
        **runtime._fetch_run_status("notes", run_state="succeeded"),
        "run_id": "a" * 32, "started_at": "2026-09-27T01:00:00Z", "finished_at": "2026-09-27T01:00:01Z",
    }
    current = {**record, "run_id": "b" * 32,
               "created_node_count": 3, "updated_node_count": 1, "no_new_content": False}
    core._write_run_history("notes", [current, record])
    loaded = core._read_run_history("notes")
    assert loaded[0] == current
    assert "created_node_count" not in loaded[1]
    path = core._run_history_path("notes")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["runs"][0]["created_node_count"] = -1
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(Exception, match="history is invalid"):
        core._read_run_history("notes")
