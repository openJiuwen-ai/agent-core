from datetime import UTC, datetime
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context.config import PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.context_levels import write_levels
from openjiuwen.harness.personal_context.context_source_cleanup import cleanup_deleted_local_service
from openjiuwen.harness.personal_context.context_usage import publish_with_usage, read_with_usage
from openjiuwen.harness.personal_context.models import RawChangeItem
from openjiuwen.harness.personal_context.source_metadata import upsert_source_metadata


def _service(service_id: str, root: Path) -> PersonalContextFetchServiceConfig:
    return PersonalContextFetchServiceConfig.model_validate(
        {
            "service_id": service_id,
            "provider": "local_files",
            "enabled": False,
            "interval_seconds": 60,
            "time_range": {"mode": "all"},
            "source": {"root_dir": str(root)},
            "credentials": {},
        }
    )


def _source(home: Path, service_id: str, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Original\n", encoding="utf-8")
    return upsert_source_metadata(
        home / "workspace" / "source-meta",
        RawChangeItem(
            logical_id=path.name,
            revision_id="first",
            operation="upsert",
            content="# Original\n",
            title=path.name,
            original_ref=str(path),
        ),
        provider="local_files",
        service_id=service_id,
        observed_at=datetime.now(UTC).isoformat(),
    )


@pytest.mark.asyncio
async def test_cleanup_preserves_shared_and_user_edited_pages(tmp_path: Path) -> None:
    home = tmp_path / "home"
    alpha = _service("alpha", tmp_path / "alpha")
    beta = _service("beta", tmp_path / "beta")
    alpha_id = _source(home, "alpha", tmp_path / "alpha" / "alpha.md")
    beta_id = _source(home, "beta", tmp_path / "beta" / "beta.md")
    candidate = tmp_path / "candidate"
    (candidate / "Topic").mkdir(parents=True)
    (candidate / "description.md").write_text("# PersonalContext\n", encoding="utf-8")
    (candidate / "Topic" / "description.md").write_text("# Topic\n", encoding="utf-8")
    alpha_link = f"[Alpha](../../source-meta/{alpha_id}.md)"
    beta_link = f"[Beta](../../source-meta/{beta_id}.md)"
    pages = {"alpha": alpha_link, "beta": beta_link, "shared": f"{alpha_link} and {beta_link}", "edited": alpha_link}
    for name, citations in pages.items():
        (candidate / "Topic" / f"{name}.md").write_text(f"# {name}\n\n{citations}\n", encoding="utf-8")
    publish_with_usage(home, candidate, {})
    write_levels(home, {f"Topic/{name}.md": "agent" for name in pages})
    published = home / "workspace" / "context" / "Topic"
    edited = published / "edited.md"
    edited.write_text(edited.read_text() + "\nManual notes.\n", encoding="utf-8")
    read_with_usage(home, "Topic/edited.md", allowed=lambda: True)

    await cleanup_deleted_local_service(home, alpha, [beta])
    assert not (published / "alpha.md").exists()
    assert (published / "beta.md").is_file()
    shared = (published / "shared.md").read_text()
    assert alpha_id not in shared
    assert beta_id in shared
    assert "Manual notes." in edited.read_text()

    await cleanup_deleted_local_service(home, beta, [])
    assert not (published / "shared.md").exists()
    assert not (published / "beta.md").exists()
    assert "Manual notes." in edited.read_text()
    assert (tmp_path / "alpha" / "alpha.md").is_file()
    assert (tmp_path / "beta" / "beta.md").is_file()


@pytest.mark.asyncio
async def test_deleting_overlapping_service_keeps_page_until_last_source_is_removed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = tmp_path / "source"
    nested = root / "nested"
    alpha = _service("alpha", root)
    beta = _service("beta", nested)
    source_id = _source(home, "alpha", nested / "notes.md")
    candidate = tmp_path / "candidate"
    (candidate / "Topic").mkdir(parents=True)
    (candidate / "description.md").write_text("# PersonalContext\n", encoding="utf-8")
    (candidate / "Topic" / "description.md").write_text("# Topic\n", encoding="utf-8")
    relative = "Topic/notes.md"
    (candidate / relative).write_text(
        f"# Notes\n\n[Source](../../source-meta/{source_id}.md)\n",
        encoding="utf-8",
    )
    publish_with_usage(home, candidate, {})
    write_levels(home, {relative: "agent"})
    page = home / "workspace" / "context" / relative

    await cleanup_deleted_local_service(home, alpha, [beta])
    assert page.is_file()
    await cleanup_deleted_local_service(home, beta, [])
    assert not page.exists()
