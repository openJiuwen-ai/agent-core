# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generate and modify both return the same execution result."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.schema import PptBrief
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter import (
    EditPlan,
    agent_executor,
    create_ppt_skill_agent,
    edit,
    generate,
    modify,
    resolve_artifact,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import ExecutionRequest, SkillOutcome


def _brief() -> PptBrief:
    return PptBrief.model_validate({"input_kind": "topic", "topic": "新品发布", "status": "confirmed"})


def _plan() -> EditPlan:
    return EditPlan.model_validate(
        {
            "plan_id": "plan-v3",
            "optimization_scope": "local",
            "edits": [
                {
                    "edit_id": "EDIT-001",
                    "target": {"slide": 5},
                    "instruction": "重新设计架构图",
                    "acceptance_criteria": ["层次清晰"],
                }
            ],
            "preserve": ["全局配色"],
        }
    )


def _write_pptx(path: Path, slides: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("[Content_Types].xml", "<Types></Types>")
        for number in range(1, slides + 1):
            package.writestr(f"ppt/slides/slide{number}.xml", "<p:sld/>")


def _writer(slides: int, **outcome):
    async def _run(call: ExecutionRequest) -> SkillOutcome:
        _write_pptx(Path(call.output_pptx), slides)
        return SkillOutcome(**outcome)

    return _run


@pytest.mark.asyncio
async def test_modify_returns_the_unified_result(tmp_path: Path) -> None:
    source = tmp_path / "source.pptx"
    _write_pptx(source, 7)
    before = source.read_bytes()

    result = await modify(
        _plan(),
        base_pptx=source,
        executor=_writer(7, summary="已完成第 5 页架构图重构", tokens=8000),
        workspace=tmp_path / "work",
        request_id="req-modify-003",
    )

    payload = result.model_dump()
    assert payload["usage"]["tokens"] == 8000
    assert payload["usage"]["runtime_seconds"] >= 0
    payload["usage"]["runtime_seconds"] = 0
    assert payload == {
        "request_id": "req-modify-003",
        "status": "success",
        "artifact": {
            "artifact_id": "ppt-v3",
            "version": "V3",
            "file_uri": "artifact://ppt-v3",
            "format": "pptx",
        },
        "execution": {
            "summary": "已完成第 5 页架构图重构",
            "modified_slides": [5],
            "preserved_slides": [1, 2, 3, 4, 6, 7],
            "warnings": [],
        },
        "usage": {"tokens": 8000, "runtime_seconds": 0},
    }
    assert resolve_artifact(tmp_path / "work", "artifact://ppt-v3").is_file()
    assert source.read_bytes() == before


@pytest.mark.asyncio
async def test_edit_from_brief_keeps_named_pages(tmp_path: Path) -> None:
    source = tmp_path / "deck.pptx"
    _write_pptx(source, 4)
    seen: list[str] = []

    async def _executor(call: ExecutionRequest) -> SkillOutcome:
        seen.append(call.instruction)
        _write_pptx(Path(call.output_pptx), 4)
        return SkillOutcome(summary="已改第 3 页")

    brief = PptBrief.model_validate(
        {
            "input_kind": "edit",
            "source_pptx": str(source),
            "hard_requirements": ["把第 3 页标题改成红色"],
            "status": "confirmed",
        }
    )
    result = await edit(
        brief,
        executor=_executor,
        workspace=tmp_path / "work",
        request_id="req-modify-brief",
    )

    assert result.status == "success"
    assert result.execution.modified_slides == [3]
    assert result.execution.preserved_slides == [1, 2, 4]
    assert "把第 3 页标题改成红色" in seen[0]
    assert (tmp_path / "work" / "input" / "deck.pptx").is_file()
    assert source.read_bytes() == (tmp_path / "work" / "input" / "deck.pptx").read_bytes()


@pytest.mark.asyncio
async def test_generate_uses_the_same_result_shape(tmp_path: Path) -> None:
    seen: list[str] = []

    async def _executor(call: ExecutionRequest) -> SkillOutcome:
        seen.append(call.instruction)
        _write_pptx(Path(call.output_pptx), 3)
        return SkillOutcome(tokens=100)

    result = await generate(
        _brief(),
        executor=_executor,
        workspace=tmp_path / "work",
        request_id="req-generate-001",
    )

    assert result.status == "success"
    assert result.artifact is not None
    assert result.artifact.artifact_id == "ppt-v0"
    assert result.artifact.version == "V0"
    assert result.execution.modified_slides == [1, 2, 3]
    assert result.execution.preserved_slides == []
    assert result.execution.summary == "已生成初稿，共 3 页"
    assert "新品发布" in seen[0]
    assert "产物文件：" in seen[0]


@pytest.mark.asyncio
async def test_missing_pptx_is_a_failed_result(tmp_path: Path) -> None:
    async def _executor(call: ExecutionRequest) -> SkillOutcome:
        return SkillOutcome(summary="没有写出文件")

    result = await modify(
        _plan(),
        base_pptx=_prepare_source(tmp_path),
        executor=_executor,
        workspace=tmp_path / "work",
        request_id="req-modify-003",
    )

    assert result.status == "failed"
    assert result.artifact is None
    assert result.execution.summary == "技能没有返回有效的 pptx"


@pytest.mark.asyncio
async def test_an_older_artifact_is_not_reused_as_this_run(tmp_path: Path) -> None:
    work = tmp_path / "work"
    _write_pptx(work / "artifacts" / "ppt-v0.pptx", 4)

    async def _executor(call: ExecutionRequest) -> SkillOutcome:
        return SkillOutcome(summary="没有写出新文件")

    result = await modify(
        _plan(),
        base_pptx=_prepare_source(tmp_path),
        executor=_executor,
        workspace=work,
        request_id="req-modify-stale",
    )

    assert result.status == "failed"
    assert result.artifact is None
    assert not (work / "artifacts" / "ppt-v3.pptx").exists()


@pytest.mark.asyncio
async def test_missing_base_does_not_call_the_skill(tmp_path: Path) -> None:
    called = False

    async def _executor(call: ExecutionRequest) -> SkillOutcome:
        nonlocal called
        called = True
        return SkillOutcome()

    result = await modify(
        _plan(),
        base_pptx=tmp_path / "missing.pptx",
        executor=_executor,
        workspace=tmp_path / "work",
        request_id="req-modify-003",
    )

    assert called is False
    assert result.status == "failed"
    assert "原件不存在" in result.execution.summary


@pytest.mark.asyncio
async def test_a_failed_attempt_is_retried(tmp_path: Path) -> None:
    calls = 0

    async def _executor(call: ExecutionRequest) -> SkillOutcome:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("技能超时")
        _write_pptx(Path(call.output_pptx), 7)
        return SkillOutcome(summary="已完成第 5 页修改", tokens=10)

    result = await modify(
        _plan(),
        base_pptx=_prepare_source(tmp_path),
        executor=_executor,
        workspace=tmp_path / "work",
        request_id="req-modify-003",
    )

    assert calls == 2
    assert result.status == "success"
    assert result.execution.modified_slides == [5]


@pytest.mark.asyncio
async def test_timeout_keeps_a_written_pptx(tmp_path: Path) -> None:
    calls = 0

    async def _executor(call: ExecutionRequest) -> SkillOutcome:
        nonlocal calls
        calls += 1
        _write_pptx(Path(call.output_pptx), 7)
        raise TimeoutError()

    result = await generate(
        _brief(),
        executor=_executor,
        workspace=tmp_path / "work",
        request_id="req-generate-001",
    )

    assert calls == 1
    assert result.status == "success"
    assert result.artifact is not None
    assert result.artifact.artifact_id == "ppt-v0"
    assert result.execution.modified_slides == [1, 2, 3, 4, 5, 6, 7]
    assert result.execution.warnings == ["执行中断（TimeoutError），已采用已写出的 pptx"]


@pytest.mark.asyncio
async def test_slide_outside_the_deck_is_a_warning(tmp_path: Path) -> None:
    result = await modify(
        _plan(),
        base_pptx=_prepare_source(tmp_path),
        executor=_writer(3, summary="只写出了 3 页"),
        workspace=tmp_path / "work",
        request_id="req-modify-003",
    )

    assert result.status == "success"
    assert result.execution.modified_slides == []
    assert result.execution.preserved_slides == [1, 2, 3]
    assert result.execution.warnings == ["第 5 页不在产物中"]


def test_create_ppt_skill_agent_builds_a_deep_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def _create(model, **kwargs):
        captured["model"] = model
        captured["kwargs"] = kwargs
        return "deep-agent"

    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.agent.create_deep_agent",
        _create,
    )
    model = object()

    agent = create_ppt_skill_agent(workspace=tmp_path, model=model)

    assert agent == "deep-agent"
    assert captured["model"] is model
    kwargs = captured["kwargs"]
    assert kwargs["enable_task_loop"] is False
    assert kwargs["restrict_to_work_dir"] is False
    assert kwargs["max_iterations"] == 100
    assert kwargs["card"].name == "ppt_skill"
    assert kwargs["add_general_purpose_agent"] is True
    assert "不要追问" in kwargs["system_prompt"]
    assert "turbo" not in kwargs["system_prompt"]
    assert "relay-claw" not in kwargs["system_prompt"]
    rail_names = [type(rail).__name__ for rail in kwargs["rails"]]
    assert rail_names == ["SysOperationRail", "SkillUseRail"]
    skill_rail = kwargs["rails"][1]
    assert skill_rail.enabled_skills == {"pptx-craft"}
    assert "pptx-craft-turbo" not in skill_rail.enabled_skills
    from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.instructions import _host_skill_dir

    assert Path(skill_rail.skills_dir) == _host_skill_dir().parent


@pytest.mark.asyncio
async def test_agent_executor_invokes_the_deep_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "artifacts" / "ppt-v0.pptx"

    class _Agent:
        async def invoke(self, inputs):
            assert "产物文件" in inputs["query"]
            _write_pptx(output, 1)
            return {"output": "已写好", "usage": {"total_tokens": 12}}

    def _create(**kwargs):
        assert Path(kwargs["workspace"]) == tmp_path
        assert kwargs["model"] == "model"
        return _Agent()

    monkeypatch.setattr(
        "openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.agent.create_ppt_skill_agent",
        _create,
    )
    call = ExecutionRequest(
        operation="generate",
        instruction=f"产物文件：{output}\n按技能生成。",
        workspace=str(tmp_path),
        output_pptx=str(output),
    )

    outcome = await agent_executor("model")(call)

    assert outcome.summary == "已写好"
    assert outcome.tokens == 12
    assert Path(outcome.pptx_path) == output


@pytest.mark.asyncio
async def test_script_keeps_artifact_ids_and_does_not_reuse_them(tmp_path: Path) -> None:
    source = _prepare_source(tmp_path)
    work = tmp_path / "work"
    first = await modify(
        _plan(),
        base_pptx=source,
        executor=_writer(7, summary="第一次"),
        workspace=work,
        request_id="req-modify-003",
    )
    second = await modify(
        _plan(),
        base_pptx=source,
        executor=_writer(7, summary="第二次"),
        workspace=work,
        request_id="req-modify-004",
    )

    assert first.artifact is not None and second.artifact is not None
    assert first.artifact.artifact_id == "ppt-v3"
    assert second.artifact.artifact_id == "ppt-v4"
    assert second.artifact.file_uri == "artifact://ppt-v4"
    assert any("ppt-v3 已登记" in item for item in second.execution.warnings)
    index = (work / "artifact_index.json").read_text(encoding="utf-8")
    assert "req-modify-003" in index
    assert "req-modify-004" in index


def _prepare_source(root: Path) -> Path:
    source = root / "source.pptx"
    _write_pptx(source, 7)
    return source
