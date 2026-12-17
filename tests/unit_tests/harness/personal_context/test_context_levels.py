from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from openjiuwen.harness.personal_context import _publication, context_levels


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_levels_follow_moves_and_ignore_navigation_but_detect_real_edits(tmp_path: Path) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    _write(before, "甲/正文.md", "# 正文\n\n[乙](../乙/正文.md)\n")
    _write(before, "乙/正文.md", "# 对照\n\n保持原样。\n")
    _write(before, "description.md", "# 知识库\n\n简介。\n<!-- personal-context:navigation:start -->\n旧导航\n<!-- personal-context:navigation:end -->")
    shutil.copytree(before, after)
    (after / "丙").mkdir()
    (after / "甲/正文.md").replace(after / "丙/正文.md")
    _write(after, "description.md", "# 知识库\n\n简介。\n<!-- personal-context:navigation:start -->\n新导航\n<!-- personal-context:navigation:end -->")
    mapping = {"甲/正文.md": "丙/正文.md"}
    assert context_levels.sandbox_levels(before, after, level="agent", relocations=mapping) == {}
    context_levels.write_levels(tmp_path, {"甲/正文.md": "rules", "乙/正文.md": "balanced"})
    values = context_levels.publication_levels(
        tmp_path, after, relocations=mapping, sandbox_values={},
        sandbox_fingerprints=context_levels.fingerprints(after),
    )
    assert values == {"丙/正文.md": "rules", "乙/正文.md": "balanced", "description.md": "unknown"}
    _write(after, "丙/正文.md", "# 正文\n\n[乙](../乙/不同.md)\n")
    assert context_levels.sandbox_levels(before, after, level="agent", relocations=mapping) == {"丙/正文.md": "agent"}
    _write(after, "description.md", "# 知识库\n\n新的简介。\n")
    assert context_levels.sandbox_levels(before, after, level="balanced", relocations=mapping)["description.md"] == "balanced"


def test_publication_does_not_apply_candidate_level_to_concurrent_winner(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate"
    _write(candidate, "主题/正文.md", "# 标题\n沙箱内容\n")
    fingerprints = context_levels.fingerprints(candidate)
    context_levels.write_levels(tmp_path, {"主题/正文.md": "balanced"})
    _write(candidate, "主题/正文.md", "# 标题\n并发正式内容\n")
    assert context_levels.publication_levels(
        tmp_path, candidate, relocations={}, sandbox_values={"主题/正文.md": "agent"},
        sandbox_fingerprints=fingerprints,
    ) == {"主题/正文.md": "balanced"}
    # An approval of the pre-concurrency version cannot upgrade the winner.
    assert context_levels.publication_levels(
        tmp_path, candidate, relocations={}, sandbox_values={},
        sandbox_fingerprints=context_levels.fingerprints(candidate), reviewed_versions=fingerprints,
        legacy_paths={"主题/正文.md"},
    ) == {"主题/正文.md": "balanced"}


def test_agent_move_only_attributes_descriptions_that_actually_changed(tmp_path: Path) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    _write(before, "甲/正文.md", "# 正文\n\n保持原样。\n")
    _write(before, "甲/description.md", "# 甲\n\n原简介。\n")
    _write(before, "乙/description.md", "# 乙\n\n原简介。\n")
    shutil.copytree(before, after)
    (after / "甲/正文.md").replace(after / "乙/正文.md")
    mapping = {"甲/正文.md": "乙/正文.md"}
    assert context_levels.sandbox_levels(before, after, level="agent", relocations=mapping) == {}
    _write(after, "乙/description.md", "# 乙\n\n新的目录说明。\n")
    assert context_levels.sandbox_levels(before, after, level="agent", relocations=mapping) == {
        "乙/description.md": "agent",
    }


def test_publication_recovery_does_not_read_optional_retirement_records(tmp_path: Path, monkeypatch) -> None:
    from openjiuwen.harness.personal_context import context_retirement

    def blocked_retirement(*_args):
        raise AssertionError("optional retirement must not enter the publication path")

    monkeypatch.setattr(context_retirement, "recover_retired_levels", blocked_retirement)
    _publication.recover_publication(tmp_path)


@pytest.mark.parametrize("concurrent_metadata", [False, True])
def test_interrupted_publication_restores_body_levels_and_cursor_without_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrent_metadata: bool,
) -> None:
    _write(tmp_path, "workspace/context/主题/正文.md", "旧正文")
    _write(tmp_path, "state/cursors/source.json", "旧进度")
    source_id = "src_" + "1" * 32
    _write(tmp_path, f"workspace/source-meta/{source_id}.md", "new-source-version")
    context_levels.write_levels(tmp_path, {"主题/正文.md": "rules"})
    recover = _publication.recover_publication
    monkeypatch.setattr(_publication, "recover_publication", lambda _home, **_kwargs: None)

    def fail_levels(*_args):
        raise OSError("interrupted before level table replacement")

    def publish():
        _write(tmp_path, "workspace/context/主题/正文.md", "新正文")
        _write(tmp_path, "workspace/context/主题/新页.md", "新页面")

    # The same interruption fixture also exercises rollback after the legacy
    # marker was written, but before the cursor commits.
    from openjiuwen.harness.personal_context import context_pipeline

    atomic = context_pipeline._atomic_write

    def fail_cursor(path: Path, data: bytes) -> None:
        if path == tmp_path / "state/cursors/source.json" and data == b"new-cursor":
            raise OSError("interrupted after writing the legacy marker")
        atomic(path, data)

    with monkeypatch.context() as patch:
        if concurrent_metadata:
            patch.setattr(context_pipeline, "_atomic_write", fail_cursor)
        else:
            patch.setattr(context_levels, "write_levels", fail_levels)
        with pytest.raises(OSError):
            _publication.commit_publication(
                tmp_path, changed_paths={"主题/正文.md", "主题/新页.md"},
                levels={"主题/正文.md": "agent", "主题/新页.md": "agent"}, publish=publish,
                cursor=("state/cursors/source.json", b"new-cursor"),
                source_metadata={source_id: (b"old-source-version", b"new-source-version")},
                retry_cursor=("state/cursors/source.json", b"old-progress-with-pending-version"),
                finish_legacy_levels=True,
            )
    assert (tmp_path / "workspace/context/主题/正文.md").read_text(encoding="utf-8") == "新正文"
    if concurrent_metadata:
        assert (tmp_path / context_levels.LEGACY_LEVELS_MARKER).is_file()
        _write(tmp_path, f"workspace/source-meta/{source_id}.md", "other-service-version")
    recover(tmp_path)
    assert not (tmp_path / context_levels.LEGACY_LEVELS_MARKER).exists()
    recover(tmp_path)
    assert (tmp_path / "workspace/context/主题/正文.md").read_text(encoding="utf-8") == "旧正文"
    assert not (tmp_path / "workspace/context/主题/新页.md").exists()
    assert context_levels.read_levels(tmp_path) == {"主题/正文.md": "rules"}
    assert (tmp_path / "state/cursors/source.json").read_bytes() == b"old-progress-with-pending-version"
    assert (tmp_path / f"workspace/source-meta/{source_id}.md").read_bytes() == (
        b"other-service-version" if concurrent_metadata else b"old-source-version"
    )


def test_successful_publication_commits_body_levels_and_cursor(tmp_path: Path) -> None:
    _publication.commit_publication(
        tmp_path, changed_paths={"主题/正文.md", "description.md"},
        levels={"主题/正文.md": "balanced", "description.md": "rules"},
        publish=lambda: (
            _write(tmp_path, "workspace/context/主题/正文.md", "新正文"),
            _write(tmp_path, "workspace/context/description.md", "目录说明"),
        ), cursor=("state/cursors/source.json", b"{}"),
    )
    assert context_levels.read_levels(tmp_path) == {"主题/正文.md": "balanced", "description.md": "rules"}
    assert json.loads((tmp_path / "state/cursors/source.json").read_bytes()) == {}
    assert not (tmp_path / "state/context-publication").exists()
