from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, cast

import pytest

import openjiuwen.harness.personal_context.file_tools as file_tools_module
from openjiuwen.core.sys_operation.cwd import get_cwd, set_cwd
from openjiuwen.harness.personal_context import agent_support, context_pipeline


def test_personal_context_file_tools_are_exactly_the_seven_bounded_tools(
    tmp_path: Path,
) -> None:
    tools = agent_support._make_personal_context_file_tools(
        cast(Any, object()),
        tmp_path,
    )

    assert [tool.card.name for tool in tools] == [
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "list_files",
        "grep",
        "move_path",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
async def test_personal_context_create_tools_reject_overlong_new_semantic_name_before_write(
    tmp_path: Path,
    tool_name: str,
) -> None:
    sandbox = tmp_path / "sandbox"
    topic = sandbox / "context" / "主题"
    topic.mkdir(parents=True)
    operation = agent_support._make_sys_operation(sandbox)
    tool = next(
        tool
        for tool in agent_support._make_personal_context_file_tools(operation, sandbox)
        if tool.card.name == tool_name
    )
    relative = "context/主题/这是一个超过二十个Unicode字符的新文件名称用于回归.md"
    inputs = (
        {"file_path": relative, "content": "# 内容\n"}
        if tool_name == "write_file"
        else {"file_path": relative, "old_string": "", "new_string": "# 内容\n"}
    )

    result = await tool.invoke(inputs)

    assert result.success is False
    assert "20 Unicode" in str(result.error)
    assert not any(topic.glob("*.md"))
    assert str(tmp_path) not in str(result.error)


def test_agent_baseline_snapshot_restores_long_read_only_tree_with_safe_name(
    tmp_path: Path,
) -> None:
    sandbox = tmp_path / "workspace" / "sandboxes" / "service" / "0123456789abcdef0123456789abcdef"
    source = sandbox / "materialized-source"
    for index in range(4):
        source /= f"segment-{index}-" + ("x" * 52)
    source /= "payload.md"
    context_pipeline._atomic_write(source, b"long-path-source")
    assert len(str(source.absolute())) > 260
    extended_source = context_pipeline._extended_path(source)
    extended_source.chmod(extended_source.stat().st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)

    baseline = agent_support._snapshot_sandbox(sandbox)
    try:
        assert re.fullmatch(r"agent-baseline-[A-Za-z0-9_-]+", baseline.name)
        baseline_source = baseline / source.relative_to(sandbox)
        assert context_pipeline._extended_path(baseline_source).read_bytes() == b"long-path-source"
        (sandbox / "dirty.txt").write_text("dirty", encoding="utf-8")

        agent_support._restore_sandbox(sandbox, baseline)

        assert not (sandbox / "dirty.txt").exists()
        assert context_pipeline._extended_path(source).read_bytes() == b"long-path-source"
    finally:
        agent_support._make_tree_writable(baseline)
        agent_support._remove_tree(baseline)


def test_agent_baseline_snapshot_failure_removes_partial_long_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = tmp_path / "workspace" / "sandboxes" / "service" / "run"
    sandbox.mkdir(parents=True)

    def fail_after_partial_copy(_source: Path, target: Path) -> None:
        partial = target / "materialized-source"
        for index in range(4):
            partial /= f"segment-{index}-" + ("x" * 52)
        partial /= "payload.md"
        context_pipeline._atomic_write(partial, b"partial")
        extended = context_pipeline._extended_path(partial)
        extended.chmod(extended.stat().st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
        raise OSError("copy failed")

    monkeypatch.setattr(agent_support, "_copy_tree_contents", fail_after_partial_copy)

    with pytest.raises(OSError, match="copy failed"):
        agent_support._snapshot_sandbox(sandbox)

    assert not list(sandbox.parent.glob("agent-baseline-*"))


@pytest.mark.asyncio
async def test_personal_context_grep_accepts_bounded_regex_and_rejects_escape(
    tmp_path: Path,
) -> None:
    original_cwd = get_cwd()
    sandbox = tmp_path / "sandbox (safe) [1]"
    sandbox.mkdir()
    (sandbox / "notes.md").write_text("Alpha(42)[ok]\n", encoding="utf-8")
    tools = agent_support._make_personal_context_file_tools(
        cast(Any, object()),
        sandbox,
    )
    tool = next(tool for tool in tools if tool.card.name == "grep")
    set_cwd(str(sandbox))
    try:
        result = await tool.invoke({"pattern": r"Alpha\([0-9]+\)\[ok\]", "path": str(sandbox)})
        assert result.success is True

        outside = tmp_path / "outside.md"
        outside.write_text("Alpha(42)[ok]\n", encoding="utf-8")
        escaped = await tool.invoke({"pattern": "Alpha", "path": str(outside)})
        assert escaped.success is False
        assert "outside" in str(escaped.error).casefold() or "sandbox" in str(escaped.error).casefold()
    finally:
        set_cwd(original_cwd)


@pytest.mark.asyncio
async def test_personal_context_grep_bounds_results_without_shell(
    tmp_path: Path,
) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    (sandbox / "many.md").write_text(
        "\n".join(f"match-{index}" for index in range(20)),
        encoding="utf-8",
    )
    tools = agent_support._make_personal_context_file_tools(
        cast(Any, object()),
        sandbox,
    )
    tool = next(tool for tool in tools if tool.card.name == "grep")

    result = await tool.invoke(
        {
            "pattern": "match-",
            "path": ".",
            "head_limit": 3,
            "offset": 2,
        }
    )

    assert result.success is True
    assert result.data["count"] == 3
    assert result.data["appliedOffset"] == 2
    assert result.data["appliedLimit"] == 3


def _move_tool(sandbox: Path) -> Any:
    tools = agent_support._make_personal_context_file_tools(
        cast(Any, object()),
        sandbox,
    )
    return next(tool for tool in tools if tool.card.name == "move_path")


def _tree_snapshot(root: Path) -> dict[str, tuple[str, bytes]]:
    snapshot: dict[str, tuple[str, bytes]] = {}
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in sorted(directories):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                snapshot[relative] = ("link", os.readlink(path).encode())
            else:
                snapshot[relative] = ("directory", b"")
        for name in sorted(files):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                snapshot[relative] = ("link", os.readlink(path).encode())
            else:
                snapshot[relative] = ("file", path.read_bytes())
    return snapshot


@pytest.mark.asyncio
async def test_move_path_renames_and_moves_markdown_file_without_rewriting_content(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    first = sandbox / "context" / "主题一"
    second = sandbox / "context" / "主题二"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    (first / "旧名称.md").write_text("# 页面\n\n[链接](../主题二/目标.md)\n", encoding="utf-8")
    (second / "目标.md").write_text("# 目标\n", encoding="utf-8")
    tool = _move_tool(sandbox)

    renamed = await tool.invoke({"source_path": "主题一/旧名称.md", "destination_path": "主题一/新名称.md"})
    moved = await tool.invoke({"source_path": "主题一/新名称.md", "destination_path": "主题二/新名称.md"})

    assert renamed.success is True
    assert moved.success is True
    assert not (first / "旧名称.md").exists()
    assert not (first / "新名称.md").exists()
    assert (second / "新名称.md").read_text(encoding="utf-8") == "# 页面\n\n[链接](../主题二/目标.md)\n"


@pytest.mark.asyncio
async def test_move_path_rejects_overlong_new_semantic_name_before_move(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    topic = sandbox / "context" / "主题"
    topic.mkdir(parents=True)
    source = topic / "旧名称.md"
    source.write_text("# 页面\n", encoding="utf-8")

    result = await _move_tool(sandbox).invoke(
        {
            "source_path": "主题/旧名称.md",
            "destination_path": "主题/这是一个超过二十个Unicode字符的新文件名称用于回归.md",
        }
    )

    assert result.success is False
    assert "20 Unicode" in str(result.error)
    assert source.is_file()


@pytest.mark.asyncio
async def test_move_path_moves_complete_markdown_directory(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    source = sandbox / "context" / "旧主题"
    nested = source / "子主题"
    nested.mkdir(parents=True)
    (source / "description.md").write_text("# 旧主题\n", encoding="utf-8")
    (nested / "页面.md").write_text("# 页面\n", encoding="utf-8")
    tool = _move_tool(sandbox)

    result = await tool.invoke({"source_path": "旧主题", "destination_path": "新主题"})

    assert result.success is True
    assert not source.exists()
    assert (sandbox / "context" / "新主题" / "description.md").read_text(encoding="utf-8") == "# 旧主题\n"
    assert (sandbox / "context" / "新主题" / "子主题" / "页面.md").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-path regression")
@pytest.mark.asyncio
async def test_move_path_renames_deep_existing_windows_page(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    context.mkdir(parents=True)
    long_parts = tuple(f"移动层{index}-" + ("x" * 60) for index in range(4))
    source = context.joinpath(*long_parts, "旧页面.md")
    destination = context.joinpath(*long_parts, "新页面.md")
    context_pipeline._atomic_write(source, "# 页面\n\n长路径正文。\n".encode())
    assert len(str(source.parent)) > 260
    tool = _move_tool(sandbox)

    result = await tool.invoke(
        {
            "source_path": source.relative_to(context).as_posix(),
            "destination_path": destination.relative_to(context).as_posix(),
        }
    )

    assert result.success is True
    assert context_pipeline._path_is_file(destination)
    assert not context_pipeline._path_exists(source)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_path", "destination_path"),
    [
        ("主题/页面.md", "已有/页面.md"),
        ("主题/页面.md", "不存在/页面.md"),
        ("description.md", "根说明.md"),
        ("主题/页面.md", "description.md"),
        ("C:/outside.md", "主题/新页面.md"),
        ("../outside.md", "主题/新页面.md"),
        ("主题\\页面.md", "主题/新页面.md"),
        ("主题/页面.md", "主题/页面.txt"),
        ("主题/附件.txt", "主题/附件二.txt"),
    ],
)
async def test_move_path_rejects_unsafe_or_non_markdown_file_moves_without_changes(
    tmp_path: Path,
    source_path: str,
    destination_path: str,
) -> None:
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    topic = context / "主题"
    existing = context / "已有"
    topic.mkdir(parents=True)
    existing.mkdir()
    (context / "description.md").write_text("# Context\n", encoding="utf-8")
    (topic / "页面.md").write_text("# 页面\n", encoding="utf-8")
    (topic / "附件.txt").write_text("不可移动\n", encoding="utf-8")
    (existing / "页面.md").write_text("# 已有页面\n", encoding="utf-8")
    before = _tree_snapshot(sandbox)

    result = await _move_tool(sandbox).invoke({"source_path": source_path, "destination_path": destination_path})

    assert result.success is False
    assert _tree_snapshot(sandbox) == before


@pytest.mark.asyncio
async def test_move_path_rejects_directory_into_own_subtree_and_non_markdown_tree(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    clean = context / "纯文档目录"
    dirty = context / "混合目录"
    clean.mkdir(parents=True)
    dirty.mkdir()
    (clean / "description.md").write_text("# 纯文档目录\n", encoding="utf-8")
    (dirty / "description.md").write_text("# 混合目录\n", encoding="utf-8")
    (dirty / "配置.json").write_text("{}\n", encoding="utf-8")
    tool = _move_tool(sandbox)

    before = _tree_snapshot(sandbox)
    subtree = await tool.invoke({"source_path": "纯文档目录", "destination_path": "纯文档目录/子目录"})
    dirty_tree = await tool.invoke({"source_path": "混合目录", "destination_path": "新混合目录"})

    assert subtree.success is False
    assert dirty_tree.success is False
    assert _tree_snapshot(sandbox) == before


@pytest.mark.asyncio
async def test_move_path_rejects_symlink_before_changes(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    linked_tree = context / "链接目录"
    linked_tree.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")
    link = linked_tree / "链接.md"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc.__class__.__name__}")
    tool = _move_tool(sandbox)

    before = _tree_snapshot(sandbox)
    result = await tool.invoke({"source_path": "链接目录", "destination_path": "新链接目录"})

    assert result.success is False
    assert _tree_snapshot(sandbox) == before


@pytest.mark.asyncio
async def test_move_path_rejects_reported_reparse_before_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = tmp_path / "sandbox"
    reparse_tree = sandbox / "context" / "重解析目录"
    reparse_tree.mkdir(parents=True)
    reported_reparse = reparse_tree / "页面.md"
    reported_reparse.write_text("# 页面\n", encoding="utf-8")
    tool = _move_tool(sandbox)
    monkeypatch.setattr(file_tools_module, "is_reparse_point", lambda path: path == reported_reparse)

    before = _tree_snapshot(sandbox)
    result = await tool.invoke({"source_path": "重解析目录", "destination_path": "新重解析目录"})

    assert result.success is False
    assert _tree_snapshot(sandbox) == before


@pytest.mark.asyncio
async def test_move_path_allows_moves_into_directories_at_capacity(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    source = context / "来源"
    full_pages = context / "页面已满"
    full_children = context / "子目录已满"
    source.mkdir(parents=True)
    full_pages.mkdir()
    full_children.mkdir()
    (source / "页面.md").write_text("# 来源\n", encoding="utf-8")
    (full_pages / "description.md").write_text("# 页面已满\n", encoding="utf-8")
    (full_pages / "已有.md").write_text("# 已有\n", encoding="utf-8")
    (full_children / "description.md").write_text("# 子目录已满\n", encoding="utf-8")
    (full_children / "已有子目录").mkdir()
    (context / "description.md").write_text("# Context\n", encoding="utf-8")

    tool = _move_tool(sandbox)
    page_result = await tool.invoke({"source_path": "来源/页面.md", "destination_path": "页面已满/新页面.md"})
    directory_result = await tool.invoke({"source_path": "来源", "destination_path": "子目录已满/新来源"})

    # Capacity is enforced by post-turn validation and repair-message injection,
    # never by refusing tool calls; regrouping an over-limit tree requires moves
    # into directories that are already at the suggested capacity.
    assert page_result.success is True
    assert directory_result.success is True
    assert not (source / "页面.md").exists()
    assert (full_pages / "新页面.md").is_file()
    assert (full_children / "新来源").is_dir()
