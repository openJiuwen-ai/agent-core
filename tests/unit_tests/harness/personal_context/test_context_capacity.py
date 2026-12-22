# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Capacity and read accounting contracts against temporary published trees."""

import os
import shutil

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import context_graph, context_pipeline
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.context_capacity import maintain_capacity
from openjiuwen.harness.personal_context.context_usage import _load_usage, publish_with_usage, read_with_usage


def _page(home, relative, text, stamp=100):
    root = home / "workspace" / "context"
    root.mkdir(parents=True, exist_ok=True)
    (root / "description.md").write_text("# Root\n", encoding="utf-8")
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    for parent in path.parents:
        if parent == root:
            break
        (parent / "description.md").write_text(f"# {parent.name}\n", encoding="utf-8")
    path.write_text(text, encoding="utf-8")
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.parametrize("value", [9, 10001, 50.5, "50", True, None])
def test_capacity_rejects_invalid_config(value):
    with pytest.raises(BaseError):
        PersonalContextConfig.from_dict({"strategy_profile": "rules", "fetch_services": [], "max_context_size_mb": value})


@pytest.mark.parametrize("value", [10, 50, 10000])
def test_capacity_accepts_closed_integer_range(value):
    config = PersonalContextConfig.from_dict({
        "strategy_profile": "rules", "fetch_services": [], "max_context_size_mb": value,
    })
    assert config.max_context_size_mb == value
    assert PersonalContextConfig.from_dict({"strategy_profile": "rules", "fetch_services": []}).max_context_size_mb == 50


def test_old_mtime_read_and_navigation_semantics(tmp_path):
    _page(tmp_path, "topic/old.md", "# Old\nvalue", 100)
    _page(tmp_path, "topic/new.md", "# New\nvalue", 200)
    maintain_capacity(tmp_path, limit_bytes=100_000)
    records = _load_usage(tmp_path)["pages"]
    assert records == {}  # Legacy pages are initialized only when needed.
    context_graph.search_context_graph(tmp_path, "Old")
    context_graph.read_context_graph_page(tmp_path, "page:topic/old.md")
    read_with_usage(tmp_path, "topic/description.md", allowed=lambda: True)
    assert _load_usage(tmp_path)["pages"] == records
    assert read_with_usage(tmp_path, "topic/old.md", allowed=lambda: True)["markdown"].splitlines() == ["# Old", "value"]
    record = _load_usage(tmp_path)["pages"]["topic/old.md"]
    assert record["created_at"] == record["updated_at"] == 100
    assert record["last_read_at"] > 200


@pytest.mark.parametrize("failure", ["corrupt", "write", "fingerprint"])
def test_accounting_failure_does_not_turn_publication_into_failure(tmp_path, monkeypatch, failure):
    from openjiuwen.harness.personal_context import context_usage

    root = tmp_path / "workspace/context"
    page = _page(tmp_path, "topic/page.md", "# Old")
    read_with_usage(tmp_path, "topic/page.md", allowed=lambda: True)
    ledger = tmp_path / "state/context_usage.json"
    valid_ledger = ledger.read_bytes()
    candidate = tmp_path / "candidate"
    shutil.copytree(root, candidate)
    (candidate / "topic/page.md").write_text("# Updated", encoding="utf-8")

    def fail(*_args, **_kwargs):
        raise OSError("simulated accounting failure")

    with monkeypatch.context() as patcher:
        if failure == "corrupt":
            ledger.write_text("{", encoding="utf-8")
        else:
            patcher.setattr(context_usage, "_save_usage" if failure == "write" else "_pages", fail)
        publish_with_usage(tmp_path, candidate, {})
    assert page.read_text(encoding="utf-8") == "# Updated"
    assert not (tmp_path / "context_usage.suspended").exists()
    if failure == "corrupt":
        ledger.write_bytes(valid_ledger)
    (candidate / "topic/page.md").write_text("# Updated again", encoding="utf-8")
    publish_with_usage(tmp_path, candidate, {})
    assert page.read_text(encoding="utf-8") == "# Updated again"
    assert _load_usage(tmp_path)["pages"]["topic/page.md"]["fingerprint"] == context_usage._fingerprint(
        root, "topic/page.md", {},
    )


def test_actual_publication_failure_is_not_swallowed(tmp_path, monkeypatch):
    from openjiuwen.harness.personal_context import context_pipeline

    root = tmp_path / "workspace/context"
    _page(tmp_path, "topic/page.md", "# Old")
    candidate = tmp_path / "candidate"
    shutil.copytree(root, candidate)

    def fail(*_args, **_kwargs):
        raise OSError("actual publication failed")

    monkeypatch.setattr(context_pipeline, "_commit_context_tree", fail)
    with pytest.raises(OSError, match="actual publication failed"):
        publish_with_usage(tmp_path, candidate, {})
    assert not (tmp_path / "context_usage.suspended").exists()


def test_under_limit_checks_neither_hash_bodies_nor_acquire_usage_lock(tmp_path, monkeypatch):
    from openjiuwen.harness.personal_context import context_capacity

    page = _page(tmp_path, "topic/page.md", "# Page")

    def unexpected(*_args, **_kwargs):
        pytest.fail("under-limit maintenance must not lock or scan body contents")

    for name in ("_pages", "_load_usage", "_save_usage", "usage_lock"):
        monkeypatch.setattr(context_capacity, name, unexpected)
    result = maintain_capacity(tmp_path, limit_bytes=100_000)
    assert result["removed_count"] == 0 and page.exists()
    assert not (tmp_path / "state/context_usage.json").exists()


@pytest.mark.parametrize("path", ["../secret.md", "/secret.md", "C:/secret.md", "topic/x.md:secret", "topic\\old.md", "topic/missing.md"])
def test_failed_or_unsafe_read_does_not_create_ledger(tmp_path, path):
    _page(tmp_path, "topic/old.md", "# Old")
    with pytest.raises(BaseError):
        read_with_usage(tmp_path, path, allowed=lambda: True)
    assert not (tmp_path / "state/context_usage.json").exists()


def test_disable_during_read_does_not_renew(tmp_path, monkeypatch):
    _page(tmp_path, "topic/old.md", "# Old")
    enabled = [True]
    original = context_graph.read_context_graph_page

    def read(*args):
        result = original(*args)
        enabled[0] = False
        return result

    monkeypatch.setattr(context_graph, "read_context_graph_page", read)
    with pytest.raises(BaseError):
        read_with_usage(tmp_path, "topic/old.md", allowed=lambda: enabled[0])
    assert not (tmp_path / "state/context_usage.json").exists()


def test_publication_preserves_unchanged_and_relocated_usage(tmp_path):
    root = tmp_path / "workspace/context"
    _page(tmp_path, "old/page.md", "# Body\n[Root](../description.md)", 100)
    maintain_capacity(tmp_path, limit_bytes=100_000)
    read_with_usage(tmp_path, "old/page.md", allowed=lambda: True)
    original = _load_usage(tmp_path)["pages"]["old/page.md"]
    candidate = tmp_path / "candidate"
    shutil.copytree(root, candidate)
    publish_with_usage(tmp_path, candidate, {})
    assert _load_usage(tmp_path)["pages"]["old/page.md"] == original
    (candidate / "new/deep").mkdir(parents=True)
    (candidate / "old/page.md").unlink()
    (candidate / "new/deep/page.md").write_text("# Body\n[Root](../../description.md)", encoding="utf-8")
    publish_with_usage(tmp_path, candidate, {"old/page.md": "new/deep/page.md"})
    moved = _load_usage(tmp_path)["pages"]["new/deep/page.md"]
    assert moved["created_at"] == moved["updated_at"] == 100
    assert moved["last_read_at"] == original["last_read_at"]
    (candidate / "new/deep/page.md").write_text("# Body\nMaterially new content", encoding="utf-8")
    publish_with_usage(tmp_path, candidate, {})
    assert _load_usage(tmp_path)["pages"]["new/deep/page.md"]["updated_at"] > 100


@pytest.mark.parametrize("total_bytes", [6001, 9999, 10000])
def test_capacity_waits_for_limit_even_when_above_reclaim_target(tmp_path, total_bytes):
    body = _page(tmp_path, "page.md", "")
    navigation_bytes = (tmp_path / "workspace/context/description.md").stat().st_size
    body.write_bytes(b"x" * (total_bytes - navigation_bytes))
    result = maintain_capacity(tmp_path, limit_bytes=10_000)
    assert result["before_bytes"] == result["after_bytes"] == total_bytes
    assert result["removed_count"] == 0 and body.exists()


def test_navigation_alone_over_limit_does_not_clear_bodies(tmp_path):
    page = _page(tmp_path, "topic/page.md", "# Page")
    (tmp_path / "workspace/context/description.md").write_text("# Root\n" + "x" * 5000, encoding="utf-8")
    result = maintain_capacity(tmp_path, limit_bytes=1000)
    assert result["status"] == "over_limit"
    assert result["removed_count"] == 0 and page.exists()


@pytest.mark.asyncio
async def test_maintenance_failure_does_not_rollback_committed_cursor(tmp_path, monkeypatch):
    from openjiuwen.harness.personal_context import PersonalContext, context_capacity
    from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService

    source = tmp_path / "source"
    source.mkdir()
    home = tmp_path / "home"
    config = PersonalContextConfig.from_dict({
        "collection_enabled": True, "strategy_profile": "rules",
        "fetch_services": [{"service_id": "notes", "provider": "local_files", "enabled": False,
                            "interval_seconds": 3600, "time_range": {"mode": "all"},
                            "source": {"root_dir": str(source)}}],
    })
    attempts = []

    def warm(path):
        attempts.append(("warm", path))
        raise OSError("simulated startup failure")

    monkeypatch.setattr(context_capacity, "_warm_capacity_worker", warm)

    async def fail(*_args, **_kwargs):
        attempts.append(("maintenance", _args[0]))
        raise OSError("simulated capacity failure")
    monkeypatch.setattr(context_capacity, "run_capacity_maintenance", fail)
    core = PersonalContext(home=home)
    try:
        await core.set_configuration(config)
        await core._run_fetch_once("notes", LocalFilesFetchService(config.fetch_services[0], home=home))
        record = (await core.get_fetch_run_status("notes"))["runs"][0]
        assert record["run_state"] == "succeeded"
        assert attempts == [("warm", home), ("maintenance", home)]
        assert "capacity_maintenance" not in record
        assert "capacity_maintenance" not in (await core.snapshot()).fetch_run_progress["notes"]
        assert core._read_run_history("notes")[0]["capacity_maintenance"] == {
            "status": "failed", "reason": "OSError",
        }
        assert core._read_cursor("notes") is not None
    finally:
        core.shutdown()


