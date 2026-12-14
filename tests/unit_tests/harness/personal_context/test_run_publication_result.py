from __future__ import annotations

import json
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context import PersonalContext
from openjiuwen.harness.personal_context import context_pipeline as pipeline
from openjiuwen.harness.personal_context import personal_context as runtime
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
