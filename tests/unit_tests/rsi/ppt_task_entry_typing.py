"""Static regression checks; run mypy on this file (no model calls or file I/O)."""

from pathlib import Path
from typing import assert_type

from openjiuwen.rsi.artifact_rsi.ppt_opt import confirm_brief, revise_brief, run_rounds
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import FlowResult
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import task_entry


@task_entry
def sync_entry(value: int, *, workspace: Path) -> int:
    return value


@task_entry
async def async_entry(value: str, *, workspace: Path) -> str:
    return value


def check_sync_types(workspace: Path) -> None:
    assert_type(sync_entry(1, workspace=workspace), int)
    assert_type(confirm_brief(workspace, 1), dict)
    assert_type(revise_brief(workspace, 1, "feedback"), dict)


async def check_async_types(workspace: Path) -> None:
    assert_type(await async_entry("test", workspace=workspace), str)
    assert_type(await run_rounds("test", workspace=workspace, rounds=2), FlowResult)
