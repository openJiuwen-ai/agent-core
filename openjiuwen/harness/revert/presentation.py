# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Descriptions of revert actions shared by confirmations and results."""
from __future__ import annotations

import json
import re

from openjiuwen.harness.revert.models import ActionKind, LaterChange, RevertAction
from openjiuwen.harness.revert.reasons import reason_text

MODEL_GIVEN = "given by the model"
FROM_LISTS = "built from the package lists"
RUNS_IN = f"{MODEL_GIVEN}; runs in "
"""Detail of a model-given reverse command, followed by the directory it runs in."""
CWD_UNKNOWN = f"{MODEL_GIVEN}; the directory it ran in was not recorded"
WHOLE_ENVIRONMENT = "the whole environment, as before the call"
"""Start of the detail of an environment that goes back whole, to its lockfile or revision."""


def detail_text(action: RevertAction, cn: bool) -> str:
    """``action.detail`` as a person reads it: where a command came from and runs, which packages go back.

    In Chinese, e.g. ``模型给出；在 /work/inventory 执行`` or ``foo 1.1 → 1.0，卸载 bar 2.0``. Commands, paths,
    names and versions stay as they are; so do a revert tool's arguments and a permission change.
    """
    detail = action.detail
    if not cn or not detail:
        return detail
    if action.kind == ActionKind.COMMAND:
        if detail.startswith(RUNS_IN):
            return f"模型给出；在 {detail[len(RUNS_IN):]} 执行"
        return {CWD_UNKNOWN: "模型给出；原执行目录没有记录，不会执行", FROM_LISTS: "按包清单生成"}.get(detail, detail)
    if action.kind == ActionKind.RESTORE_ENV:  # planning.package_detail, e.g. foo 1.1 → 1.0, uninstall bar 2.0
        whole = detail.startswith(WHOLE_ENVIRONMENT)
        rest = detail[len(WHOLE_ENVIRONMENT):].removeprefix(": ") if whole else detail
        parts = [re.sub(r"^uninstall ", "卸载 ", re.sub(r"^reinstall ", "重新安装 ", part))
                 for part in rest.split(", ") if part]
        return "：".join(filter(None, ["整个环境回到调用前" if whole else "", "，".join(parts)]))
    return detail


def action_text(action: RevertAction, cn: bool, *, done: bool = True) -> str:
    """One action as the model is told it: what was done, or with ``done=False`` what was to be done."""
    verbs = {
        ActionKind.STOP: ("已停止进程", "停止进程", "stopped process", "stop process"),
        ActionKind.COMMAND: ("已执行", "执行", "ran", "run"),
        ActionKind.REMOVE_ENV: ("已删除环境", "删除环境", "deleted environment", "delete environment"),
        ActionKind.RESTORE_ENV: ("已恢复依赖", "恢复依赖", "restored packages of", "restore packages of"),
        ActionKind.WRITE: ("已写回", "写回", "wrote back", "write back"),
        ActionKind.DELETE: ("已删除", "删除", "deleted", "delete"),
        ActionKind.EXTERNAL: ("已写回", "写回", "put back", "put back"),
    }
    if action.kind == ActionKind.MODE:  # e.g. 已恢复 work/archive/ 权限：0700 → 0755
        if cn:
            return f"{'已恢复' if done else '恢复'} {action.target}/ 权限：{action.detail}"
        return f"{'restored' if done else 'restore'} the permissions of {action.target}/: {action.detail}"
    if done and action.requires_verification and action.kind == ActionKind.COMMAND:
        return f"人工已核实命令效果：{action.target}" if cn else f"manually verified the effect of {action.target}"
    labels = verbs.get(action.kind)
    if labels is None:
        raise KeyError(action.kind)
    verb = labels[(0 if done else 1) if cn else (2 if done else 3)]
    text = f"{verb} {action.target}"
    if action.kind == ActionKind.COMMAND and action.detail and not action.detail.startswith((MODEL_GIVEN, FROM_LISTS)):
        text += f" {action.detail}"  # A revert tool's arguments, e.g. cron_delete_job {"job_id": "…"}.
    if action.kind == ActionKind.RESTORE_ENV and action.detail:  # Which packages went back, e.g. foo 1.1 → 1.0.
        return f"{text}（{detail_text(action, cn)}）" if cn else f"{text} ({action.detail})"
    if action.kind == ActionKind.WRITE and done:
        return f"{text}（回到 #{action.op_id} 之前的内容）" if cn else f"{text} (as before #{action.op_id})"
    if action.kind == ActionKind.COMMAND and done and action.message:  # What confirmed it, e.g. status = deleted.
        return f"{text}（{action.message}）" if cn else f"{text} ({action.message})"
    return text


_LATER = {
    LaterChange.CHANGED: ("改过", "changed"),
    LaterChange.ADDED: ("新加", "added"),
    LaterChange.REMOVED: ("删过", "removed"),
}


def later_text(changes: dict[str, LaterChange], cn: bool) -> str:
    """Someone's later changes, sorted, such as ``out/notes.md（新加）、out/report.md（改过）``."""
    if cn:
        return "、".join(f"{key}（{_LATER[kind][0]}）" for key, kind in sorted(changes.items()))
    return ", ".join(f"{key} ({_LATER[kind][1]})" for key, kind in sorted(changes.items()))


def unchecked_text(actions: list[RevertAction], cn: bool) -> str:
    """Outside paths not recorded after the call, with why, such as ``/data/out（条目数超过 10000）``."""
    marked = sorted((a for a in actions if a.unchecked), key=lambda a: a.target)
    if cn:
        return "、".join(f"{a.target}（{reason_text(a.unchecked, cn)}）" for a in marked)
    return ", ".join(f"{a.target} ({a.unchecked})" for a in marked)


def plan_action(action: RevertAction, cn: bool) -> str:
    """Name the effect being approved, including the actual target of a cron deletion."""
    if action.kind == ActionKind.COMMAND:
        if action.target in ("cron", "cron_delete_job") and action.detail.startswith("{"):
            args = json.loads(action.detail)  # _actions serializes the reverse tool's arguments.
            job_id = args.get("job_id") if action.target == "cron_delete_job" else (
                args.get("jobId") if args.get("action") == "remove" else None)
            if job_id:
                return f"删除定时任务 {job_id}" if cn else f"Delete scheduled job {job_id}"
        if action.detail.startswith(RUNS_IN):
            cwd = action.detail[len(RUNS_IN):]
            return f"在 {cwd} 执行 {action.target}" if cn else f"Run in {cwd}: {action.target}"
        if action.detail == CWD_UNKNOWN:
            return (f"原工作目录未知，无法执行 {action.target}" if cn
                    else f"Cannot run {action.target}: original directory unknown")
    if action.kind == ActionKind.RESTORE_ENV and cn and action.detail:
        return f"恢复 {action.target} 的依赖（{detail_text(action, cn)}）"
    return action_text(action, cn, done=False)
