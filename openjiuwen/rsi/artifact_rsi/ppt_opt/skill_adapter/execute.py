# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run one generate or modify skill call and return the unified result."""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
import time
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import BudgetExceeded, current_budget
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import export_deck, page_files, pages_directory
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.index import AssignedArtifact, assign_artifact, commit_run
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.instructions import (
    build_edit_instruction,
    build_generate_instruction,
    build_modify_instruction,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import (
    ArtifactRecord,
    EditPlan,
    ExecutionReport,
    ExecutionRequest,
    SkillOutcome,
    SkillResult,
    UsageReport,
)

SkillExecutor = Callable[[ExecutionRequest], Awaitable[SkillOutcome]]

_ATTEMPTS = 2
_SLIDE_RE = re.compile(r"(?:^|/)ppt/slides/slide(\d+)\.xml$")
_NAMED_PAGE_RE = re.compile(r"第\s*(\d+)\s*页")
_ARTIFACT_URI = "artifact://"


async def generate(
    brief: PptBrief,
    *,
    workspace: str | Path,
    request_id: str,
    model: Any = None,
    executor: SkillExecutor | None = None,
    artifact_id: str | None = None,
    version: str | None = None,
    timeout_seconds: float = 600,
) -> SkillResult:
    """Run the generate skill and return one normalized result."""
    if brief.input_kind == "edit":
        root = _workspace(workspace)
        commit_run(root, request_id=request_id, operation="generate", status="failed")
        return _failed(request_id, "编辑不走生成", 0)
    root = _workspace(workspace)
    runner = _runner(model, executor, html_only=True)
    if runner is None:
        commit_run(root, request_id=request_id, operation="generate", status="failed")
        return _failed(request_id, "没有可执行的模型", 0)
    assigned = assign_artifact(
        root,
        operation="generate",
        artifact_id=artifact_id,
        version=version,
    )
    output = _artifact_file(root, assigned.artifact_id)
    if executor is None:
        if brief.input_kind == "template":
            commit_run(root, request_id=request_id, operation="generate", status="failed")
            return _failed(request_id, "HTML 转换暂不支持复用 PPTX 模板或母版", 0)
        return await _run_html(
            output, root, runner, assigned, request_id,
            build_generate_instruction(brief), timeout_seconds,
        )
    instruction = "\n".join(
        [
            f"产物文件：{output}",
            "完成后只保留这一份 pptx 作为产物。",
            build_generate_instruction(brief, html_only=False),
        ]
    )
    call = ExecutionRequest(
        operation="generate",
        instruction=instruction,
        workspace=str(root),
        output_pptx=str(output),
    )
    return await _run(
        call,
        runner,
        request_id=request_id,
        assigned=assigned,
        timeout_seconds=timeout_seconds,
        planned_slides=None,
        plan_id="",
    )


async def edit(
    brief: PptBrief,
    *,
    workspace: str | Path,
    request_id: str,
    model: Any = None,
    executor: SkillExecutor | None = None,
    base_pptx: str | Path | None = None,
    artifact_id: str | None = None,
    version: str | None = None,
    timeout_seconds: float = 600,
) -> SkillResult:
    """Run the edit skill from a confirmed brief and return one result."""
    root = _workspace(workspace)
    if brief.input_kind != "edit":
        commit_run(root, request_id=request_id, operation="edit", status="failed")
        return _failed(request_id, "这份 Brief 不走编辑", 0)
    source = Path(base_pptx or brief.source_pptx)
    if not source.is_file():
        commit_run(root, request_id=request_id, operation="edit", status="failed")
        return _failed(request_id, f"原件不存在：{source}", 0)
    runner = _runner(model, executor)
    if runner is None:
        commit_run(root, request_id=request_id, operation="edit", status="failed")
        return _failed(request_id, "没有可执行的模型", 0)
    assigned = assign_artifact(
        root,
        operation="edit",
        artifact_id=artifact_id,
        version=version,
    )
    stored = root / "input" / source.name
    stored.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, stored)
    output = _artifact_file(root, assigned.artifact_id)
    named_pages = _named_pages(brief.hard_requirements)
    call = ExecutionRequest(
        operation="edit",
        instruction=build_edit_instruction(brief, base_pptx=stored, output_pptx=output),
        workspace=str(root),
        output_pptx=str(output),
        base_pptx=str(stored),
    )
    result = await _run(
        call,
        runner,
        request_id=request_id,
        assigned=assigned,
        timeout_seconds=timeout_seconds,
        planned_slides=named_pages or None,
        plan_id="",
    )
    if not named_pages and result.status == "success":
        result.execution.warnings.append("Brief 没有点名页码，产物中的页都记入本次编辑")
    return result


async def modify(
    plan: EditPlan,
    *,
    base_pptx: str | Path,
    workspace: str | Path,
    request_id: str,
    model: Any = None,
    executor: SkillExecutor | None = None,
    artifact_id: str | None = None,
    version: str | None = None,
    timeout_seconds: float = 600,
) -> SkillResult:
    """Run the modify skill on a copy of the base deck and return one result."""
    root = _workspace(workspace)
    source = Path(base_pptx)
    if not source.is_file():
        commit_run(root, request_id=request_id, operation="modify", status="failed", plan_id=plan.plan_id)
        return _failed(request_id, f"原件不存在：{source}", 0)
    runner = _runner(model, executor, html_only=True)
    if runner is None:
        commit_run(root, request_id=request_id, operation="modify", status="failed", plan_id=plan.plan_id)
        return _failed(request_id, "没有可执行的模型", 0)
    assigned = assign_artifact(
        root,
        operation="modify",
        plan_id=plan.plan_id,
        artifact_id=artifact_id,
        version=version,
    )
    output = _artifact_file(root, assigned.artifact_id)
    if executor is None:
        return await _run_html(
            output, root, runner, assigned, request_id,
            build_modify_instruction(plan), timeout_seconds, source, plan,
        )
    stored = root / "input" / source.name
    stored.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, stored)
    call = ExecutionRequest(
        operation="modify",
        instruction=build_modify_instruction(plan, base_pptx=stored, output_pptx=output, html_only=False),
        workspace=str(root),
        output_pptx=str(output),
        base_pptx=str(stored),
    )
    return await _run(
        call,
        runner,
        request_id=request_id,
        assigned=assigned,
        timeout_seconds=timeout_seconds,
        planned_slides=[item.target.slide for item in plan.edits],
        plan_id=plan.plan_id,
    )


def _runner(model: Any, executor: SkillExecutor | None, *, html_only: bool = False) -> SkillExecutor | None:
    if executor is not None:
        return executor
    if model is None:
        return None
    return agent_executor(model, html_only=html_only) if html_only else agent_executor(model)


def resolve_artifact(workspace: str | Path, file_uri: str) -> Path:
    """Map ``artifact://ppt-v3`` back to the file the adapter stored."""
    if not file_uri.startswith(_ARTIFACT_URI):
        raise ValueError("file_uri must start with artifact://")
    return _artifact_file(Path(workspace), file_uri[len(_ARTIFACT_URI) :])


def agent_executor(model: Any, *, html_only: bool = False) -> SkillExecutor:
    """Run each request on a ppt skill deep agent."""

    async def _run(call: ExecutionRequest) -> SkillOutcome:
        from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.agent import create_ppt_skill_agent

        runtime = {} if html_only else await _ppt_runtime(call.workspace)
        release = runtime.get("release")
        try:
            agent = create_ppt_skill_agent(
                workspace=call.workspace,
                model=model,
                tools=runtime.get("tools"),
                mcps=runtime.get("mcps"),
                vision_model_config=runtime.get("vision_model_config"),
                html_only=html_only,
            )
            result = await agent.invoke({"query": call.instruction, "conversation_id": "ppt-skill"})
        finally:
            if release is not None:
                await _release_runtime(release)
        found = None if html_only else _locate_pptx(call)
        return SkillOutcome(
            pptx_path=str(found) if found is not None else "",
            summary=_reply_text(result),
            tokens=_tokens(result),
        )

    return _run


async def _run_html(
    output: Path,
    workspace: Path,
    executor: SkillExecutor,
    assigned: AssignedArtifact,
    request_id: str,
    instruction: str,
    timeout_seconds: float,
    base: Path | None = None,
    plan: EditPlan | None = None,
) -> SkillResult:
    started = time.monotonic()
    operation = "modify" if plan else "generate"
    plan_id = plan.plan_id if plan else ""
    planned = sorted({item.target.slide for item in plan.edits}) if plan else None
    destination = pages_directory(output)
    output.parent.mkdir(parents=True, exist_ok=True)

    async def produce(scratch: Path, converted: Path) -> tuple[SkillOutcome, int]:
        pages = scratch / "pages"
        protected: dict[Path, bytes] = {}
        targets_before: dict[int, bytes] = {}
        if base is None:
            pages.mkdir()
        else:
            original = pages_directory(base)
            expected = set(range(1, len(_slide_numbers(base)) + 1))
            if set(page_files(original)) != expected or not set(planned or []) <= expected:
                raise ValueError("基准 PPTX 缺少对应的 HTML 页面，或修改页码超出范围")
            shutil.copytree(original, pages)
            targets = {number: pages / f"page-{number}.pptx.html" for number in planned or []}
            targets_before = {number: path.read_bytes() for number, path in targets.items()}
            target_paths = set(targets.values())
            protected = {
                path: path.read_bytes() for path in pages.rglob("*") if path.is_file() and path not in target_paths
            }
        call = ExecutionRequest(
            operation=operation,
            instruction=f"HTML 页面目录：{pages}\n{instruction}",
            workspace=str(scratch),
            output_pptx=str(scratch / "not-an-agent-output.pptx"),
        )
        outcome = await executor(call)
        if outcome.pptx_path or any(path.suffix.lower() == ".pptx" for path in scratch.rglob("*")):
            raise ValueError("Agent 只能提交 HTML 和静态资源，不能直接生成 PPTX")
        if base is not None:
            current = page_files(pages)
            if set(current) != expected:
                raise ValueError("修改不得新增、移除或重排 HTML 页面")
            if any(not path.is_file() or path.read_bytes() != data for path, data in protected.items()):
                raise ValueError("修改了未指定的 HTML 页面或原有资源；新资源必须另存")
            unchanged = [str(number) for number, before in targets_before.items() if current[number].read_bytes() == before]
            if unchanged:
                raise ValueError(f"目标页 HTML 未写回有效文件改动：第 {'、'.join(unchanged)} 页")
        count = await export_deck(
            pages, converted, baseline=pages_directory(base) if base is not None else None, compare_pages=planned or (),
        )
        if _slide_numbers(converted) != list(range(1, count + 1)):
            raise ValueError("转换生成的 PPTX 页数与 HTML 不匹配")
        return outcome, count

    try:
        if output.exists() or destination.parent.exists():
            raise ValueError("目标产物或 HTML 版本目录已存在")
        with tempfile.TemporaryDirectory(prefix="ppt-html-", dir=output.parent) as temporary:
            temp = Path(temporary)
            scratch = temp / "agent"
            scratch.mkdir()
            converted = temp / "converted.pptx"
            outcome, count = await asyncio.wait_for(produce(scratch, converted), timeout_seconds)
            if output.exists():
                raise ValueError("目标产物在导出前已存在")
            destination.parent.mkdir(exist_ok=False)
            (scratch / "pages").rename(destination)
            converted.replace(output)
    except BudgetExceeded:
        raise
    except Exception as exc:
        commit_run(workspace, request_id=request_id, operation=operation, status="failed", plan_id=plan_id)
        reason = str(exc).strip() or type(exc).__name__
        return _failed(request_id, f"HTML 生成或转换失败：{reason}", int(time.monotonic() - started))
    modified, preserved, warnings = _slide_sets(list(range(1, count + 1)), planned)
    commit_run(
        workspace, request_id=request_id, operation=operation, status="success", plan_id=plan_id,
        artifact_id=assigned.artifact_id, version=assigned.version, file_uri=assigned.file_uri,
    )
    return SkillResult(
        request_id=request_id,
        status="success",
        artifact=ArtifactRecord(artifact_id=assigned.artifact_id, version=assigned.version, file_uri=assigned.file_uri),
        execution=ExecutionReport(
            summary=outcome.summary or _default_summary(operation, modified, count),
            modified_slides=modified, preserved_slides=preserved,
            warnings=[*outcome.warnings, *warnings, *([assigned.note] if assigned.note else [])],
        ),
        usage=UsageReport(tokens=outcome.tokens, runtime_seconds=int(time.monotonic() - started)),
    )


async def _ppt_runtime(workspace: str | None = None) -> dict[str, Any]:
    """Load search, vision, and the live pptx editor for one run."""
    empty: dict[str, Any] = {
        "tools": None,
        "mcps": None,
        "vision_model_config": None,
        "release": None,
    }
    try:
        from jiuwenswarm.server.rsi.ppt_runtime import load_ppt_skill_runtime
    except Exception:
        return empty
    try:
        return await load_ppt_skill_runtime(workspace)
    except Exception:
        return empty


async def _release_runtime(release: Any) -> None:
    try:
        result = release()
        if asyncio.iscoroutine(result):
            await result
    except Exception:
        return


async def _run(
    call: ExecutionRequest,
    executor: SkillExecutor,
    *,
    request_id: str,
    assigned,
    timeout_seconds: float,
    planned_slides: list[int] | None,
    plan_id: str,
) -> SkillResult:
    root = Path(call.workspace)
    prior = _existing_pptx(root)
    started = time.monotonic()
    outcome, error = await _attempt(call, executor, timeout_seconds, prior)
    elapsed = int(time.monotonic() - started)
    if outcome is None:
        _discard_invalid(Path(call.output_pptx))
        commit_run(root, request_id=request_id, operation=call.operation, status="failed", plan_id=plan_id)
        return _failed(request_id, error or "执行失败", elapsed)
    produced = _locate_pptx(call, outcome.pptx_path, prior)
    if produced is None:
        _discard_invalid(Path(call.output_pptx))
        commit_run(root, request_id=request_id, operation=call.operation, status="failed", plan_id=plan_id)
        return _failed(request_id, "技能没有返回有效的 pptx", elapsed, outcome.warnings)
    output = Path(call.output_pptx)
    output.parent.mkdir(parents=True, exist_ok=True)
    if produced.resolve() != output.resolve():
        shutil.copyfile(produced, output)
    slides = _slide_numbers(output)
    modified, preserved, warnings = _slide_sets(slides, planned_slides)
    if assigned.note:
        warnings.append(assigned.note)
    warnings = [*outcome.warnings, *warnings]
    summary = outcome.summary.strip() or _default_summary(call.operation, modified, len(slides))
    commit_run(
        root,
        request_id=request_id,
        operation=call.operation,
        status="success",
        plan_id=plan_id,
        artifact_id=assigned.artifact_id,
        version=assigned.version,
        file_uri=assigned.file_uri,
    )
    return SkillResult(
        request_id=request_id,
        status="success",
        artifact=ArtifactRecord(
            artifact_id=assigned.artifact_id,
            version=assigned.version,
            file_uri=assigned.file_uri,
        ),
        execution=ExecutionReport(
            summary=summary,
            modified_slides=modified,
            preserved_slides=preserved,
            warnings=warnings,
        ),
        usage=UsageReport(tokens=outcome.tokens, runtime_seconds=elapsed),
    )


async def _attempt(
    call: ExecutionRequest,
    executor: SkillExecutor,
    timeout_seconds: float,
    prior: set[Path],
) -> tuple[SkillOutcome | None, str]:
    error = "执行失败"
    for _ in range(_ATTEMPTS):
        budget = current_budget()
        if budget:
            budget.check()
        try:
            outcome = await asyncio.wait_for(executor(call), timeout_seconds)
        except BudgetExceeded:
            raise
        except Exception as exc:
            error = str(exc).strip() or exc.__class__.__name__
            found = _locate_pptx(call, prior=prior)
            if found is not None:
                return _kept_after_error(found, error), ""
            continue
        if _locate_pptx(call, outcome.pptx_path, prior) is not None:
            return outcome, ""
        error = "技能没有返回有效的 pptx"
    return None, error


def _kept_after_error(path: Path, error: str) -> SkillOutcome:
    return SkillOutcome(
        pptx_path=str(path),
        warnings=[f"执行中断（{error}），已采用已写出的 pptx"],
    )


def _discard_invalid(path: Path) -> None:
    if path.is_file() and not _is_pptx(path):
        path.unlink()


def _failed(request_id: str, summary: str, runtime: int, warnings: list[str] | None = None) -> SkillResult:
    return SkillResult(
        request_id=request_id,
        status="failed",
        execution=ExecutionReport(summary=summary, warnings=warnings or []),
        usage=UsageReport(runtime_seconds=runtime),
    )


def _named_pages(items: list[str]) -> list[int]:
    pages: list[int] = []
    for item in items:
        for match in _NAMED_PAGE_RE.finditer(item):
            number = int(match.group(1))
            if number >= 1 and number not in pages:
                pages.append(number)
    return pages


def _slide_sets(
    slides: list[int],
    planned: list[int] | None,
) -> tuple[list[int], list[int], list[str]]:
    present = set(slides)
    chosen = planned if planned is not None else slides
    warnings: list[str] = []
    modified: list[int] = []
    for slide in chosen:
        if slide in present:
            if slide not in modified:
                modified.append(slide)
            continue
        warnings.append(f"第 {slide} 页不在产物中")
    preserved = [slide for slide in slides if slide not in set(modified)]
    return modified, preserved, warnings


def _default_summary(operation: str, modified: list[int], total: int) -> str:
    if operation == "generate":
        return f"已生成初稿，共 {total} 页"
    if operation == "edit":
        if not modified:
            return "已完成编辑"
        pages = "、".join(f"第 {slide} 页" for slide in modified)
        return f"已完成{pages}编辑"
    if not modified:
        return "已完成修改"
    pages = "、".join(f"第 {slide} 页" for slide in modified)
    return f"已完成{pages}修改"


def _existing_pptx(root: Path) -> set[Path]:
    if not root.is_dir():
        return set()
    return {path.resolve() for path in root.rglob("*.pptx") if path.is_file()}


def _locate_pptx(call: ExecutionRequest, declared: str = "", prior: set[Path] | None = None) -> Path | None:
    ignore = {Path(call.base_pptx).resolve()} if call.base_pptx else set()
    output = Path(call.output_pptx).resolve()
    ignore.update(path for path in (prior or set()) if path != output)
    candidates: list[Path] = []
    if declared.strip():
        candidates.append(Path(declared))
    candidates.append(Path(call.output_pptx))
    root = Path(call.workspace)
    if root.is_dir():
        found = [path for path in root.rglob("*.pptx") if path.is_file()]
        found.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        candidates.extend(found)
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or resolved in ignore:
            continue
        seen.add(resolved)
        if _is_pptx(path):
            return path
    return None


def _is_pptx(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        return bool(_slide_numbers(path))
    except (OSError, zipfile.BadZipFile, ValueError):
        return False


def _slide_numbers(path: Path) -> list[int]:
    with zipfile.ZipFile(path) as package:
        names = [name.replace("\\", "/") for name in package.namelist()]
        if "[Content_Types].xml" not in names:
            raise ValueError("pptx is missing content types")
        numbers = [int(match.group(1)) for name in names if (match := _SLIDE_RE.search(name))]
    if not numbers:
        raise ValueError("pptx has no slides")
    return sorted(set(numbers))


def _artifact_file(workspace: Path, artifact_id: str) -> Path:
    return workspace / "artifacts" / f"{_safe_id(artifact_id)}.pptx"


def _safe_id(artifact_id: str) -> str:
    text = artifact_id.strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text:
        raise ValueError("artifact_id must be a single name")
    return text


def _workspace(workspace: str | Path) -> Path:
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _reply_text(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result or "").strip()
    output = result.get("output", result.get("content", ""))
    if isinstance(output, dict):
        output = output.get("output", output.get("content", ""))
    text = output if isinstance(output, str) else str(output or "")
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line[:200]


def _tokens(result: Any) -> int:
    if not isinstance(result, dict):
        return 0
    for key in ("usage", "usage_metadata"):
        total = _usage_total(result.get(key))
        if total:
            return total
    return 0


def _usage_total(usage: Any) -> int:
    if usage is None:
        return 0
    if isinstance(usage, dict):
        if usage.get("total_tokens") is not None:
            return int(usage["total_tokens"])
        return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
    total = getattr(usage, "total_tokens", None)
    if total is not None:
        return int(total)
    return int(getattr(usage, "input_tokens", 0) or 0) + int(getattr(usage, "output_tokens", 0) or 0)


__all__ = ["SkillExecutor", "agent_executor", "edit", "generate", "modify", "resolve_artifact"]
