# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional capacity work must yield to normal publication and cancellation."""

import json
import os
import shutil
import pytest
from filelock import FileLock

from openjiuwen.harness.personal_context import _capacity_commit as commit_worker
from openjiuwen.harness.personal_context import context_capacity as capacity
from openjiuwen.harness.personal_context import context_pipeline as pipeline
from openjiuwen.harness.personal_context import context_retirement as retirement
from openjiuwen.harness.personal_context import context_usage as usage
from tests.unit_tests.harness.personal_context.capacity_worker_helpers import maintain_without_deadline


def _tree(home):
    root = home / "workspace/context"
    root.mkdir(parents=True)
    (root / "description.md").write_text("# Context\n[Old](old.md)\n", encoding="utf-8")
    (root / "old.md").write_text("# Old\n" + "x" * 4000, encoding="utf-8")
    (home / "state").mkdir()
    return root


def _plan(home):
    root = _tree(home)
    candidate = home / "candidate"
    shutil.copytree(root, candidate)
    (candidate / "description.md").write_text("# Context\n", encoding="utf-8")
    (candidate / "old.md").unlink()
    manifest = {
        "root": str(root), "candidate": str(candidate),
        "lock": str(home / "state/context_update.lock"),
        "baseline": {path.name: capacity._file_signature(path) for path in root.iterdir()},
        "replace": ["description.md"], "remove": ["old.md"],
    }
    plan = home / "plan.json"
    plan.write_text(json.dumps(manifest), encoding="utf-8")
    return root, plan, manifest


def test_commit_applies_only_prepared_changes_with_unicode_and_spaces(tmp_path):
    root, _plan_path, plan = _plan(tmp_path / "带空格 home")
    (root / "untouched.txt").write_text("keep", encoding="utf-8")
    result = commit_worker.commit(plan, seconds=float("inf"))
    assert result == {"status": "succeeded", "removed": ["old.md"]}
    assert not (root / "old.md").exists()
    assert (root / "description.md").read_text(encoding="utf-8") == "# Context\n"
    assert (root / "untouched.txt").read_text(encoding="utf-8") == "keep"
    with FileLock(plan["lock"], timeout=0):
        pass


def test_busy_publication_lock_skips_commit_without_waiting(tmp_path):
    root, _plan_path, plan = _plan(tmp_path)
    with FileLock(plan["lock"], timeout=0):
        result = commit_worker.commit(plan, seconds=float("inf"))
    assert result["reason"] == "publication_busy"
    assert (root / "old.md").exists()
    assert "[Old]" in (root / "description.md").read_text(encoding="utf-8")


def test_stale_candidate_cannot_replace_new_publication(tmp_path):
    root, _plan_path, plan = _plan(tmp_path)
    replacement = tmp_path / "new-candidate"
    shutil.copytree(root, replacement)
    (replacement / "old.md").write_text("# Newly published content", encoding="utf-8")
    usage.publish_with_usage(tmp_path, replacement, {})
    result = commit_worker.commit(plan, seconds=float("inf"))
    assert result["reason"] == "context_changed"
    assert result["removed"] == []
    assert (root / "old.md").read_text(encoding="utf-8") == "# Newly published content"


@pytest.mark.parametrize("relative", ["../outside.md", "C:/outside.md"])
def test_commit_rejects_escaping_relative_path(tmp_path, relative):
    root, _plan_path, plan = _plan(tmp_path)
    plan["remove"] = [relative]
    with pytest.raises(ValueError, match="path"):
        commit_worker.commit(plan, seconds=float("inf"))
    assert (root / "old.md").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows rooted paths have a distinct anchor form")
def test_commit_rejects_windows_rooted_path(tmp_path):
    with pytest.raises(ValueError, match="path"):
        commit_worker._safe_path(tmp_path, "\\outside.md")


def test_commit_rejects_symlink_candidate(tmp_path):
    root, _plan_path, plan = _plan(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "candidate-link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this machine cannot create directory symlinks")
    plan["candidate"] = str(link)
    with pytest.raises(ValueError, match="link"):
        commit_worker.commit(plan, seconds=float("inf"))
    assert (root / "old.md").exists()


def test_successful_capacity_removal_preserves_description_coverage(tmp_path):
    root = _tree(tmp_path)
    topic = root / "topic"
    topic.mkdir()
    (root / "old.md").rename(topic / "old.md")
    (root / "description.md").write_text("# Context\n[Topic](topic/description.md)\n", encoding="utf-8")
    (topic / "description.md").write_text("# Topic\n[Old](old.md)\n", encoding="utf-8")
    leases = [retirement.register_sandbox(tmp_path) for _ in range(2)]
    try:
        result = maintain_without_deadline(tmp_path, limit_bytes=1000)
        assert result["removed_count"] == 1
        pipeline._validate_description_coverage(root)
        records = [json.loads(path.read_text(encoding="utf-8"))
                   for path in (tmp_path / "state/context-retired").glob("*.json")]
        assert {record["kind"] for record in records} == {"page", "topic"}
        assert all(set(record["sandbox_ids"]) == {lease[0] for lease in leases} for record in records)
    finally:
        for lease in leases:
            retirement.release_sandbox(lease)
    retirement.cleanup_retired(tmp_path, seconds=float("inf"))
    assert not list((tmp_path / "state/context-retired").iterdir())
