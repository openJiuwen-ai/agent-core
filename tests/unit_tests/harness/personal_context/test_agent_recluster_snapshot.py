from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import openjiuwen.harness.personal_context.file_tools as file_tools_module
from openjiuwen.core.foundation.llm import ToolCall, ToolMessage
from openjiuwen.core.single_agent.rail.base import ToolCallInputs
from openjiuwen.harness.personal_context import agent_support, context_pipeline
from openjiuwen.harness.tools.base_tool import ToolOutput


def _recluster_tool(sandbox: Path, plan: Any, apply: Any) -> Any:
    tools = agent_support._make_personal_context_file_tools(
        cast(Any, object()),
        sandbox,
        recluster_plan=plan,
        recluster_apply=apply,
    )
    return next(tool for tool in tools if tool.card.name == "recluster_context")


@pytest.mark.asyncio
async def test_recluster_context_tool_is_only_listed_with_both_pipeline_hooks(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    async def plan(scope_paths: list[str]) -> dict[str, str]:
        return {}

    async def apply(mapping: dict[str, str], scope_paths: list[str]) -> set[str]:
        return set()

    without_hooks = agent_support._make_personal_context_file_tools(cast(Any, object()), sandbox)
    assert "recluster_context" not in [tool.card.name for tool in without_hooks]
    partial = agent_support._make_personal_context_file_tools(
        cast(Any, object()),
        sandbox,
        recluster_plan=plan,
    )
    assert "recluster_context" not in [tool.card.name for tool in partial]
    with_hooks = agent_support._make_personal_context_file_tools(
        cast(Any, object()),
        sandbox,
        recluster_plan=plan,
        recluster_apply=apply,
    )
    assert [tool.card.name for tool in with_hooks] == [
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "list_files",
        "grep",
        "move_path",
        "recluster_context",
    ]


@pytest.mark.asyncio
async def test_recluster_context_plan_returns_editable_mapping_and_default_scope(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    seen_scopes: list[list[str]] = []

    async def plan(scope_paths: list[str], group_names: list[str] | None = None) -> dict[str, object]:
        assert group_names is None
        seen_scopes.append(list(scope_paths))
        return {
            "mapping": {"旧主题": "新组/旧主题", "零散/页面.md": "新组/页面.md"},
            "unassigned": [],
            "over_capacity": [],
        }

    async def apply(mapping: dict[str, str], scope_paths: list[str]) -> set[str]:
        raise AssertionError("apply must not run during the planning phase")

    tool = _recluster_tool(sandbox, plan, apply)

    planned = await tool.invoke({})
    assert planned.success is True
    assert planned.data["phase"] == "planned"
    assert planned.data["entry_count"] == 2
    assert planned.data["mapping"] == {"旧主题": "新组/旧主题", "零散/页面.md": "新组/页面.md"}
    assert planned.data["unassigned"] == []
    assert planned.data["over_capacity_groups"] == []
    assert seen_scopes == [["."]]

    scoped = await tool.invoke({"scope_paths": ["旧主题", "  "]})
    assert scoped.success is True
    assert seen_scopes[-1] == ["旧主题"]


@pytest.mark.asyncio
async def test_recluster_context_plan_forwards_group_names_and_surfaces_advisories(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    seen: list[tuple[list[str], list[str] | None]] = []

    async def plan(scope_paths: list[str], group_names: list[str] | None = None) -> dict[str, object]:
        seen.append((list(scope_paths), None if group_names is None else list(group_names)))
        return {
            "mapping": {"爬虫笔记": "技术/爬虫笔记"},
            "unassigned": ["零散/页面.md"],
            "over_capacity": ["技术 projects 21 ordinary pages (limit 20 pages / 20 subdirectories)"],
        }

    async def apply(mapping: dict[str, str], scope_paths: list[str]) -> set[str]:
        raise AssertionError("apply must not run during the planning phase")

    tool = _recluster_tool(sandbox, plan, apply)

    planned = await tool.invoke({"scope_paths": ["."], "group_names": [" 技术 ", "生活"]})

    assert planned.success is True
    assert planned.data["phase"] == "planned"
    assert planned.data["mapping"] == {"爬虫笔记": "技术/爬虫笔记"}
    assert planned.data["unassigned"] == ["零散/页面.md"]
    assert planned.data["over_capacity_groups"] == [
        "技术 projects 21 ordinary pages (limit 20 pages / 20 subdirectories)"
    ]
    assert "unassigned" in str(planned.data["guidance"])
    assert "over_capacity_groups" in str(planned.data["guidance"])
    assert seen == [(["."], ["技术", "生活"])]


@pytest.mark.asyncio
async def test_recluster_context_plan_reports_empty_scope_result(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    async def plan(scope_paths: list[str], group_names: list[str] | None = None) -> dict[str, object]:
        return {"mapping": {}, "unassigned": [], "over_capacity": []}

    async def apply(mapping: dict[str, str], scope_paths: list[str]) -> set[str]:
        return set()

    result = await _recluster_tool(sandbox, plan, apply).invoke({"scope_paths": ["主题"]})

    assert result.success is True
    assert result.data["phase"] == "planned"
    assert result.data["entry_count"] == 0
    assert result.data["mapping"] == {}
    assert "无需调整" in str(result.data["guidance"])


@pytest.mark.asyncio
async def test_recluster_context_apply_forwards_edited_mapping_and_scope(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    seen: list[tuple[dict[str, str], list[str]]] = []

    async def plan(scope_paths: list[str]) -> dict[str, str]:
        raise AssertionError("plan must not run when mapping is supplied")

    async def apply(mapping: dict[str, str], scope_paths: list[str]) -> set[str]:
        seen.append((dict(mapping), list(scope_paths)))
        return {"新主题/页面.md", "新主题/description.md"}

    tool = _recluster_tool(sandbox, plan, apply)
    mapping = {"旧主题": "新组/旧主题", "零散/页面.md": "新组/页面.md"}

    applied = await tool.invoke({"mapping": mapping, "scope_paths": ["旧主题"]})

    assert applied.success is True
    assert applied.data == {"phase": "applied", "changed_count": 2}
    assert seen == [(mapping, ["旧主题"])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inputs",
    [
        {"scope_paths": ["旧主题"] * 21},
        {"scope_paths": ["旧主题", 1]},
        {"scope_paths": ["  ", ""]},
        {"group_names": ["组"] * 21},
        {"group_names": ["组", 1]},
        {"group_names": []},
        {"group_names": ["  "]},
        {"mapping": {}},
        {"mapping": {f"{index}.md": f"{index}.md" for index in range(2001)}},
        {"mapping": {"a.md": "b.md", 1: "c.md"}},
        {"mapping": {"a.md": 2}},
    ],
)
async def test_recluster_context_rejects_invalid_inputs_before_hooks(
    tmp_path: Path,
    inputs: dict[str, object],
) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    calls: list[str] = []

    async def plan(scope_paths: list[str], group_names: list[str] | None = None) -> dict[str, object]:
        calls.append("plan")
        return {"mapping": {}, "unassigned": [], "over_capacity": []}

    async def apply(mapping: dict[str, str], scope_paths: list[str]) -> set[str]:
        calls.append("apply")
        return set()

    result = await _recluster_tool(sandbox, plan, apply).invoke(inputs)

    assert result.success is False
    assert result.error
    assert calls == []


@pytest.mark.asyncio
async def test_recluster_context_converts_hook_failures_into_tool_errors(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    async def failing_plan(scope_paths: list[str], group_names: list[str] | None = None) -> dict[str, object]:
        raise RuntimeError("plan " + "x" * 400)

    async def failing_apply(mapping: dict[str, str], scope_paths: list[str]) -> set[str]:
        raise RuntimeError("apply failed")

    tool = _recluster_tool(sandbox, failing_plan, failing_apply)

    planned = await tool.invoke({})
    assert planned.success is False
    assert str(planned.error).startswith("plan ")
    assert len(str(planned.error)) <= 300

    applied = await tool.invoke({"mapping": {"a/页面.md": "b/页面.md"}})
    assert applied.success is False
    assert "apply failed" in str(applied.error)


@pytest.mark.parametrize(
    ("ordinary_count", "guidance"),
    [
        (0, ""),
        (15, ""),
        (16, "该目录接近建议上限，优先考虑其他目录或拆分子目录。"),
        (19, "该目录接近建议上限，优先考虑其他目录或拆分子目录。"),
        (20, "该目录已达到建议上限，不要继续放入普通页面；请选择其他目录或建立子目录。"),
        (21, "该目录已达到建议上限，不要继续放入普通页面；请选择其他目录或建立子目录。"),
    ],
)
def test_directory_snapshot_reports_context_child_thresholds(
    tmp_path: Path,
    ordinary_count: int,
    guidance: str,
) -> None:
    sandbox = tmp_path / "sandbox"
    directory = sandbox / "context" / "主动上下文"
    directory.mkdir(parents=True)
    (directory / "description.md").write_text("# 主动上下文\n", encoding="utf-8")
    for index in range(ordinary_count):
        (directory / f"页面-{index:02d}.md").write_text("# 页面\n", encoding="utf-8")
    (directory / "子目录一").mkdir()
    (directory / "子目录二").mkdir()

    snapshot = file_tools_module._directory_snapshot(sandbox, directory)

    assert snapshot == {
        "relative_directory": "context/主动上下文",
        "direct_directory_count": 2,
        "direct_file_count": ordinary_count + 1,
        "ordinary_markdown_count": ordinary_count,
        "max_pages_per_directory": 20,
        "remaining_page_capacity": max(0, 20 - ordinary_count),
        "page_capacity_state": "full" if ordinary_count >= 20 else "near_limit" if ordinary_count >= 16 else "normal",
        "max_subdirectories_per_directory": 20,
        "remaining_subdirectory_capacity": 18,
        "subdirectory_capacity_state": "normal",
        "guidance": guidance,
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-path regression")
def test_directory_snapshot_reports_deep_existing_windows_directory(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    context.mkdir(parents=True)
    long_parts = tuple(f"快照层{index}-" + ("x" * 60) for index in range(4))
    directory = context.joinpath(*long_parts)
    page = directory / "页面.md"
    child_description = directory / "子目录" / "description.md"
    context_pipeline._atomic_write(page, "# 页面\n".encode())
    context_pipeline._atomic_write(child_description, "# 子目录\n".encode())
    assert len(str(directory)) > 260

    snapshot = file_tools_module._directory_snapshot(
        sandbox,
        directory,
        max_pages_per_directory=3,
        max_subdirectories_per_directory=4,
    )

    assert snapshot["relative_directory"] == directory.relative_to(sandbox).as_posix()
    assert snapshot["ordinary_markdown_count"] == 1
    assert snapshot["direct_directory_count"] == 1
    assert snapshot["remaining_page_capacity"] == 2
    assert snapshot["remaining_subdirectory_capacity"] == 3


def test_directory_snapshot_distinguishes_context_root_and_non_context_directory(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    inputs = sandbox / "inputs"
    context.mkdir(parents=True)
    inputs.mkdir()
    (context / "description.md").write_text("# Context\n", encoding="utf-8")
    (context / "根层页面.md").write_text("# 不应存在\n", encoding="utf-8")
    (context / "主题").mkdir()
    for index in range(21):
        (inputs / f"输入-{index:02d}.md").write_text("# 输入\n", encoding="utf-8")

    root_snapshot = file_tools_module._directory_snapshot(sandbox, context)
    outside_snapshot = file_tools_module._directory_snapshot(sandbox, inputs)

    assert root_snapshot == {
        "relative_directory": "context",
        "direct_directory_count": 1,
        "direct_file_count": 2,
        "ordinary_markdown_count": 1,
        "max_pages_per_directory": 20,
        "remaining_page_capacity": 19,
        "page_capacity_state": "normal",
        "max_subdirectories_per_directory": 20,
        "remaining_subdirectory_capacity": 19,
        "subdirectory_capacity_state": "normal",
        "guidance": "这里只能保留 description.md 和目录。",
    }
    assert outside_snapshot["relative_directory"] == "inputs"
    assert outside_snapshot["ordinary_markdown_count"] == 21
    assert outside_snapshot["guidance"] == ""


def test_directory_snapshot_failure_is_safe_and_does_not_expose_absolute_path(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox-secret"
    sandbox.mkdir()

    snapshot = file_tools_module._directory_snapshot(sandbox, sandbox / "context" / "不存在")

    assert snapshot == {
        "relative_directory": "context/不存在",
        "stats_unavailable": True,
        "guidance": "目录统计暂不可用；请先使用 list_files 确认目录内容。",
    }
    assert str(sandbox) not in json.dumps(snapshot, ensure_ascii=False)


def _directory_callback_inputs(
    *,
    tool_name: str,
    tool_args: dict[str, object] | str,
    call_id: str = "call-directory-snapshot",
    success: bool = True,
) -> tuple[ToolCallInputs, ToolOutput, ToolMessage]:
    encoded_args = tool_args if isinstance(tool_args, str) else json.dumps(tool_args, ensure_ascii=False)
    tool_call = ToolCall(id=call_id, type="function", name=tool_name, arguments=encoded_args)
    result = ToolOutput(success=success, data={"original": True}, error=None if success else "failed")
    message = ToolMessage(content="original tool result", tool_call_id=call_id)
    return (
        ToolCallInputs(
            tool_call=tool_call,
            tool_name=tool_name,
            tool_args=tool_args,
            tool_result=result,
            tool_msg=message,
        ),
        result,
        message,
    )


def _directory_callback_state() -> dict[str, object]:
    return {"seen_directories": set(), "snapshot_lock": asyncio.Lock()}


@pytest.mark.asyncio
async def test_after_tool_callback_ignores_failed_or_unsupported_tool_results(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    state = _directory_callback_state()

    for tool_name, success in (("list_files", False), ("grep", True)):
        inputs, result, message = _directory_callback_inputs(
            tool_name=tool_name,
            tool_args={"path": "."},
            call_id=f"call-{tool_name}",
            success=success,
        )
        await agent_support._after_tool_call_directory_snapshot(
            cast(Any, SimpleNamespace(inputs=inputs)), state=state, sandbox=sandbox
        )
        assert result.data == {"original": True}
        assert message.content == "original tool result"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("authorization: Bearer TOP_SECRET", "authorization: [REDACTED]"),
        ('"authorization":"Bearer TOP_SECRET"', '"authorization":"[REDACTED]"'),
        ("Bearer TOP_SECRET", "Bearer [REDACTED]"),
        ("https://example.invalid/?access_token=TOP_SECRET", "https://example.invalid/"),
        ("https://example.invalid/path?foo=bar&x=1#frag", "https://example.invalid/path"),
        ("file://server/share/file.txt?token=TOP_SECRET#frag", "file://server/share/file.txt"),
        ("https://user:TOP_SECRET@example.invalid/path", "https://[REDACTED]@example.invalid/path"),
        (r"C:\Users\alice\foo.txt", "[PATH_REDACTED]"),
        ("/home/alice/foo.txt", "[PATH_REDACTED]"),
        ("/secret", "[PATH_REDACTED]"),
        ("/tmp", "[PATH_REDACTED]"),
        (r"\\server\share\foo.txt", "[PATH_REDACTED]"),
    ],
)
def test_validation_errors_redact_credentials_and_authorization(value: str, expected: str) -> None:
    result = agent_support._validation_errors([value])
    assert result and "TOP_SECRET" not in result[0]
    assert expected in result[0]
