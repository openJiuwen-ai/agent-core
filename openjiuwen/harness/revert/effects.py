# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Side-effect declarations: what a tool does outside the workspace, and how to revert it.

Workspace files and dependency directories are not effects here: the scans around
each call find their changes, and revert puts them back. A declaration answers one
question per tool: does it change anything else, and if so, can that change be
reverted? ``UNTRACKED_TOOLS`` lists the tools that change nothing worth reverting at
all; their calls are neither scanned nor listed.

Tools whose effect is the same on every call are declared once in a table, keyed
by tool name. ``BUILTIN_DECLARATIONS`` covers the harness's own tools; a host adds
or overrides entries for its tools. An MCP tool missing from the table follows its
server's ``readOnlyHint``; any other tool missing from the table is irreversible.

Shell and code execution do something different on every call, so the model
declares each call through three extra arguments (``side_effect``,
``reverse_command``, ``external_paths``). An undeclared call is irreversible, and a
shell command on the outward list counts as irreversible whatever it declares.
"""

from __future__ import annotations

import json
import os
import shlex
from dataclasses import dataclass
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, model_validator

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.harness.revert.reasons import (
    CRON_REMOVED,
    CRON_RUN,
    CRON_UNKNOWN,
    CRON_UPDATED,
    CRON_WAKE,
    DECLARED_NONE,
    GIT_PUSH,
    MCP_NOT_READ_ONLY,
    NO_SIDE_EFFECT,
    OUTWARD_COMMAND,
    WRITING_REQUEST,
)


class EffectCategory(str, Enum):
    NONE = "none"
    """No effect outside the workspace: reads, file edits, plans."""
    REVERSIBLE = "reversible"
    """An effect that a declared revert tool reverses."""
    IRREVERSIBLE = "irreversible"
    """An effect that cannot be reverted, such as a sent message."""
    RETAINED = "retained"
    """Kept on purpose, never reverted, such as memory writes."""


class RevertCheck(BaseModel):
    """How to read from a revert tool's result whether the revert took effect.

    The tool returns a mapping whose ``field`` says it, for example
    ``{"status": "pending"}`` from a delete that was only submitted.
    """

    field: str
    done: list[str]
    """Values meaning the effect is gone."""
    pending: list[str] = Field(default_factory=list)
    """Values meaning the revert was only submitted and is not confirmed yet."""


class EffectDeclaration(BaseModel):
    """How one tool affects the world outside the workspace.

    For a reversible tool, ``revert_args`` maps each argument of ``revert_tool`` to a
    path in the original call: ``"result.<key>[.<key>...]"`` reads the tool result,
    ``"args.<key>[.<key>...]"`` reads the call arguments. ``revert_constants`` adds
    fixed arguments. Without ``revert_check`` the revert counts as done unless its
    tool raises, returns ``False`` or reports ``success: false``.
    """

    category: EffectCategory
    revert_tool: str | None = None
    revert_args: dict[str, str] = Field(default_factory=dict)
    revert_constants: dict[str, Any] = Field(default_factory=dict)
    revert_check: RevertCheck | None = None

    @model_validator(mode="after")
    def _check_revert(self) -> "EffectDeclaration":
        if self.category == EffectCategory.REVERSIBLE and not self.revert_tool:
            raise build_error(
                StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR, error_msg="a reversible tool needs a revert_tool",
            )
        for source in self.revert_args.values():
            if not source.startswith(("result.", "args.")):
                raise build_error(
                    StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR,
                    error_msg=f"revert argument source must start with 'result.' or 'args.': {source}",
                )
        return self


_NONE = EffectDeclaration(category=EffectCategory.NONE)
_RETAINED = EffectDeclaration(category=EffectCategory.RETAINED)
IRREVERSIBLE = EffectDeclaration(category=EffectCategory.IRREVERSIBLE)

_READS = (
    "read_file", "glob", "list_files", "grep",
    "ask_user", "fetch_webpage", "free_search", "paid_search", "tool_search", "recall_compressed_context",
    "memory_search", "memory_get", "read_memory", "coding_memory_read", "get_current_goal",
    "audio_metadata", "audio_question_answering", "audio_transcription", "image_ocr",
    "video_understanding", "visual_question_answering", "list_skill", "list_mcp_resources", "read_mcp_resource",
    "cron_get_job", "cron_list_jobs", "cron_preview_job", "subagent_list", "sessions_list",
)
_PLANS = ("todo_create", "todo_list", "todo_get", "todo_modify", "enter_plan_mode", "exit_plan_mode", "switch_mode")
_MEMORY_WRITES = ("write_memory", "edit_memory", "coding_memory_write", "coding_memory_edit")
_REVERT_TOOLS = ("list_revertible_operations", "revert_operations")

UNTRACKED_TOOLS = frozenset({*_READS, *_PLANS, *_MEMORY_WRITES, *_REVERT_TOOLS})
"""Tools whose calls are not scanned or listed: they read, plan in the session state, write memory,
which is kept on purpose and whose directories stay out of the scans, or revert, which records itself."""

DISPATCH_TOOLS = frozenset({"tool_call"})
"""Tools that only run another tool, which goes through the tool rails itself and is recorded there.

They record nothing, but stay tracked: ``prepare_agent`` then runs them one at a time, so the scans
around the tool they run do not see another call's changes."""

CRON_DELETED = RevertCheck(field="status", done=["deleted"], pending=["pending"])
"""The cron delete receipt: ``deleted`` once the host confirmed it, ``pending`` while only submitted."""

BUILTIN_DECLARATIONS: dict[str, EffectDeclaration] = {
    # Workspace files: the scans around the call find the changes.
    **{name: _NONE for name in ("write_file", "edit_file")},
    **{name: _NONE for name in (*_READS, *_PLANS)},
    **{name: _RETAINED for name in _MEMORY_WRITES},
    "cron_create_job": EffectDeclaration(
        category=EffectCategory.REVERSIBLE, revert_tool="cron_delete_job", revert_args={"job_id": "result.id"},
        revert_check=CRON_DELETED,
    ),
}
"""Built-in harness tools. Shell and code execution are declared per call, see below."""

SHELL_TOOL = "bash"
PER_CALL_TOOLS = frozenset({SHELL_TOOL, "code"})
"""Tools the model declares call by call. A reverse command always runs through the shell."""

FILE_WRITING_TOOLS = {"write_file": "file_path", "edit_file": "file_path"}
"""Built-in file tools, with the argument naming the file they write. They take absolute paths too; a
path outside the workspace is backed up like one listed in ``external_paths``."""

SIDE_EFFECT_ARG = "side_effect"
REVERSE_COMMAND_ARG = "reverse_command"
EXTERNAL_PATHS_ARG = "external_paths"

DEFAULT_OUTWARD_COMMANDS = frozenset({
    "ssh", "scp", "sftp", "kubectl", "helm", "docker", "podman", "aws", "gcloud", "az", "terraform",
    "psql", "mysql", "mongosh", "redis-cli", "crontab", "systemctl", "launchctl",
})
"""Programs whose effect is outside the machine or the workspace. ``git push`` and
writing ``curl`` / ``wget`` requests are checked separately."""

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CURL_DATA_FLAGS = frozenset({"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form",
                              "-T", "--upload-file", "--json"})
_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "(", ")", "\n"})


@dataclass(frozen=True)
class CallDeclaration:
    """The declaration that applies to one call, with why it was chosen."""

    declaration: EffectDeclaration
    detail: str = ""
    tracked: bool = True
    """False for a call that only reads, of a tool whose other calls change things: it is neither scanned nor listed."""


CRON_TOOL = "cron"
"""The unified cron tool; what one call does depends on its ``action``."""

_CRON_ACTIONS: dict[str, CallDeclaration] = {
    "status": CallDeclaration(_NONE, "it only reads the scheduler status", tracked=False),
    "list": CallDeclaration(_NONE, "it only lists jobs", tracked=False),
    "runs": CallDeclaration(_NONE, "it only reads the runs of a job", tracked=False),
    "add": CallDeclaration(EffectDeclaration(
        category=EffectCategory.REVERSIBLE, revert_tool=CRON_TOOL, revert_args={"jobId": "result.id"},
        revert_constants={"action": "remove"}, revert_check=CRON_DELETED,
    )),
    "update": CallDeclaration(IRREVERSIBLE, CRON_UPDATED),
    "remove": CallDeclaration(IRREVERSIBLE, CRON_REMOVED),
    "run": CallDeclaration(IRREVERSIBLE, CRON_RUN),
    "wake": CallDeclaration(IRREVERSIBLE, CRON_WAKE),
}
"""Each action of the unified cron tool, as the legacy ``cron_*`` tools that do the same are declared."""


def _cron_call(args: dict[str, Any]) -> CallDeclaration:
    action = str(args.get("action") or "").strip().lower()
    return _CRON_ACTIONS.get(action) or CallDeclaration(IRREVERSIBLE, CRON_UNKNOWN.format(action=repr(action)))


def simple_commands(command: str) -> list[list[str]]:
    """Each simple command of ``command`` as an argv, best effort."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()
    commands, current = [], []
    for token in tokens:
        if token in _SEPARATORS or set(token) <= set(";&|()\n"):
            if current:
                commands.append(current)
            current = []
        else:
            current.append(token)
    if current:
        commands.append(current)
    return commands


def split_program(argv: list[str]) -> tuple[str, list[str]]:
    """Skip environment assignments and ``sudo`` / ``env``; return the program and its arguments."""
    index = 0
    while index < len(argv) and ("=" in argv[index] and not argv[index].startswith("-")
                                 or argv[index] in ("sudo", "env", "command", "exec", "nohup", "time")):
        index += 1
    if index >= len(argv):
        return "", []
    return os.path.basename(argv[index]), argv[index + 1:]


def outward_reason(command: str, outward: frozenset[str] = DEFAULT_OUTWARD_COMMANDS) -> str | None:
    """Why ``command`` affects something beyond the workspace, or ``None``."""
    for argv in simple_commands(command):
        program, args = split_program(argv)
        if program in outward:
            return OUTWARD_COMMAND.format(program=program)
        if program == "git" and "push" in args:
            return GIT_PUSH
        if program in ("curl", "wget"):
            methods = {args[i + 1].upper() for i, a in enumerate(args[:-1]) if a in ("-X", "--request", "--method")}
            methods |= {a.split("=", 1)[1].upper() for a in args if a.startswith(("--request=", "--method="))}
            if methods & _WRITE_METHODS or any(a in _CURL_DATA_FLAGS or a.startswith("--data") for a in args):
                return WRITING_REQUEST.format(program=program)
    return None


class DeclarationTable:
    """Looks up the declaration of a tool, host entries first."""

    def __init__(
        self,
        overrides: dict[str, EffectDeclaration] | None = None,
        outward_commands: frozenset[str] = DEFAULT_OUTWARD_COMMANDS,
    ):
        self._overrides = dict(overrides or {})
        self._table = {**BUILTIN_DECLARATIONS, **self._overrides}
        self._outward = outward_commands

    def get(self, tool_name: str) -> EffectDeclaration:
        return self._table.get(tool_name, IRREVERSIBLE)

    def declared_per_call(self, tool_name: str) -> bool:
        """True when the model declares each call of ``tool_name``; a host entry turns that off."""
        return tool_name in PER_CALL_TOOLS and tool_name not in self._overrides

    def for_call(self, tool_name: str, args: dict[str, Any], card: Any = None) -> CallDeclaration:
        """The declaration of one call: the table, or for shell and code the call's own arguments.

        ``card`` is the tool's card when the caller has it. An MCP tool the table
        does not name is without effect when its server marks it read-only. The
        unified cron tool is declared by its ``action``, unless the host declares it.
        """
        if tool_name == CRON_TOOL and tool_name not in self._overrides:
            return _cron_call(args)
        if not self.declared_per_call(tool_name):
            if tool_name not in self._table and isinstance(card, McpToolCard):
                if (getattr(card, "annotations", None) or {}).get("readOnlyHint") is True:
                    return CallDeclaration(EffectDeclaration(category=EffectCategory.NONE),
                                           "its MCP server marks it read-only")
                return CallDeclaration(IRREVERSIBLE, MCP_NOT_READ_ONLY)
            return CallDeclaration(self.get(tool_name))
        declared = args.get(SIDE_EFFECT_ARG)
        if declared == EffectCategory.NONE.value:
            reason = outward_reason(str(args.get("command") or ""), self._outward) if tool_name == SHELL_TOOL else None
            if reason:
                return CallDeclaration(IRREVERSIBLE, DECLARED_NONE.format(reason=reason))
            return CallDeclaration(EffectDeclaration(category=EffectCategory.NONE))
        if declared == EffectCategory.REVERSIBLE.value:
            return CallDeclaration(EffectDeclaration(
                category=EffectCategory.REVERSIBLE, revert_tool=SHELL_TOOL,
                revert_args={"command": f"args.{REVERSE_COMMAND_ARG}"},
            ))
        if declared == EffectCategory.IRREVERSIBLE.value:
            return CallDeclaration(IRREVERSIBLE)
        return CallDeclaration(IRREVERSIBLE, NO_SIDE_EFFECT)


def declaration_schema(language: str) -> dict[str, dict[str, Any]]:
    """JSON-schema properties the model fills to declare a shell or code call."""
    if language == "en":
        texts = (
            "What this call leaves OUTSIDE the workspace. Take the first that fits. "
            "1) 'none': it only reads; or it only changes the workspace (its files, git commits, dependencies in "
            "its .venv or node_modules); or it only changes local files you list in external_paths. Revert "
            "restores all of these by itself: do not pick 'reversible' just because the change could be reverted. "
            "2) 'reversible': it CREATES a separate thing, locally or remotely (a container, a namespace, a cloud "
            "resource, a remote repository, a scheduled job), and reverse_command deletes it. "
            "3) 'irreversible': anything else, such as sending, pushing (git push), publishing, deploying, or "
            "changing or deleting something that already exists in a remote service, database or cloud.",
            "Required when side_effect is 'reversible', empty otherwise: one command that deletes what this call "
            "created, for example `docker rm -f db` for `docker run -d --name db postgres`, or "
            "`gh repo delete x --yes` for `gh repo create x`.",
            "Paths on this machine OUTSIDE the workspace that this call writes, appends to, copies to or deletes, "
            "for example ~/.zshrc or ~/.config/app/. They are backed up before the call and put back on revert, "
            "so a call that only changes them is 'none' and needs no reverse_command. Empty if none.",
        )
    else:
        texts = (
            "这次调用在工作区以外留下什么。按顺序判断，选第一个符合的："
            "1) none：只读；或只改工作区里的东西（文件、git 提交、工作区 .venv 或 node_modules 里的依赖）；"
            "或只改 external_paths 里列出的本机文件。这些撤销时会自动恢复，不要因为改动\"能撤销\"就选 reversible。"
            "2) reversible：在本机或远程新建了一个独立的东西（容器、命名空间、云资源、远程仓库、定时任务），"
            "并且 reverse_command 能把它删掉。"
            "3) irreversible：其余一切，例如发送、推送（git push）、发布、部署，"
            "或修改、删除远程服务、数据库、云上已有的东西。",
            "side_effect 为 reversible 时必填，其他情况留空：删除这次新建的东西的一条命令，例如 "
            "`docker run -d --name db postgres` 对应 `docker rm -f db`，"
            "`gh repo create x` 对应 `gh repo delete x --yes`。",
            "这次调用会写入、追加、复制到或删除的本机工作区以外的路径，例如 ~/.zshrc、~/.config/app/。"
            "执行前会自动备份，撤销时恢复，所以只改这些路径时 side_effect 填 none，"
            "也不用写 reverse_command。没有就留空。",
        )
    return {
        SIDE_EFFECT_ARG: {"type": "string", "enum": [c.value for c in (
            EffectCategory.NONE, EffectCategory.REVERSIBLE, EffectCategory.IRREVERSIBLE)], "description": texts[0]},
        REVERSE_COMMAND_ARG: {"type": "string", "description": texts[1]},
        EXTERNAL_PATHS_ARG: {"type": "array", "items": {"type": "string"}, "description": texts[2]},
    }


def parse_args(raw: Any) -> dict[str, Any]:
    """Tool arguments as a dict; the model sends them as a JSON string."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _lookup(value: Any, path: list[str]) -> Any:
    for key in path:
        if isinstance(value, dict):
            value = value.get(key)
        else:
            value = getattr(value, key, None)
        if value is None:
            return None
    return value


def result_data(result: Any) -> Any:
    """The payload of a tool result: ``ToolOutput.data`` or the plain value."""
    data = getattr(result, "data", None)
    return data if data is not None else result


def build_revert_args(declaration: EffectDeclaration, args: dict[str, Any], result: Any) -> dict[str, Any] | None:
    """Arguments for the revert tool, or ``None`` when a declared source is missing."""
    resolved = dict(declaration.revert_constants)
    for name, source in declaration.revert_args.items():
        root, _, rest = source.partition(".")
        value = _lookup(result_data(result) if root == "result" else args, rest.split("."))
        if value is None:
            return None
        resolved[name] = value
    return resolved


def is_failure(result: Any) -> bool:
    """A tool result that reports failure instead of raising."""
    success = result.get("success") if isinstance(result, dict) else getattr(result, "success", None)
    return success is False


def revert_outcome(tool_name: str, result: Any, check: RevertCheck | None) -> tuple[str, str]:
    """Whether a revert tool's result shows the revert took effect: ``("done" | "pending" | "failed", message)``.

    A bare ``False`` or ``success: false`` is a failure. With a check, only a value
    in ``done`` counts as done; a value in ``pending`` or no value at all means the
    revert is not confirmed, and any other value means it did not take effect.
    """
    data = result_data(result)
    if data is False or is_failure(result):
        return "failed", f"{tool_name} reported failure: {str(data)[:200]}"
    if check is None:
        return "done", ""
    value = _lookup(data, [check.field])
    note = _lookup(data, ["message"])
    told = f"{check.field} = {value}" + (f": {note}" if note else "")
    if value in check.done:
        return "done", told
    if value is None or value in check.pending:
        unconfirmed = told if value is not None else f"its reply has no {check.field}: {str(data)[:200]}"
        return "pending", f"{tool_name} did not confirm it took effect ({unconfirmed})"
    return "failed", f"{tool_name} reported {told}"
