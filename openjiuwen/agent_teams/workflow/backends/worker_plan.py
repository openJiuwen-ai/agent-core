# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Run-local worker resolution. Never store deployed configs in the journal."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from openjiuwen.agent_teams.experts.catalog import ExpertRef
from openjiuwen.agent_teams.workflow.engine.errors import BackendError


@dataclass(frozen=True)
class PreparedCall:
    identity: dict
    expert: Any = None
    entry: Any = None
    model_plan: Any = None


def expert_ref(value: str, group: str | None) -> ExpertRef:
    parts = value.split("/") if isinstance(value, str) else []
    if len(parts) not in (1, 2):
        raise BackendError(
            "agent_template requires a bare expert name, */expert, or group/expert",
            retryable=False,
        )
    independent = len(parts) == 2 and parts[0] == "*"
    names = parts[1:] if independent else parts
    if any(
        not part or part in {".", ".."} or part.strip() != part
        or any(char in part for char in "\\:*?@\0") or not part.isprintable()
        for part in names
    ):
        raise BackendError(
            "agent_template requires a bare expert name, */expert, or group/expert; "
            "@ prefixes, paths, and wildcards are not allowed",
            retryable=False,
        )
    target = None if independent else parts[0] if len(parts) == 2 else group
    if parts[-1] == "leader":
        raise BackendError("The Team Leader is not a worker", retryable=False)
    return ExpertRef(name=parts[-1], group=target)


def template_identity(ref: ExpertRef, bound: str | None, expert: Any, opts: dict, model_plan: Any) -> dict:
    cli = expert.external_cli
    snapshot = getattr(expert.spec, "agent_template_spec", None)
    if cli is not None:
        snapshot = cli.model_dump(mode="json", include={
            "cli_agent", "skills", "skill_conflict", "system_prompt_mode",
            "codex_bypass_approvals_and_sandbox", "codex_turn_idle_timeout_s",
            "codex_turn_idle_retries", "claude_turn_idle_timeout_s", "claude_max_buffer_size",
        })
    revision = json.dumps([expert.version, expert.persona, snapshot], sort_keys=True, default=str)
    primary = model_plan.primary if model_plan else None
    return {
        "version": 2, "ref": ref.to_dict(), "bound": bound, "source": expert.source,
        "origin": "agent_group" if ref.group else "standalone",
        "expert_name": ref.name, "expert_group": ref.group,
        "revision": hashlib.sha256(revision.encode()).hexdigest(),
        "display_name": expert.display_name, "cli": cli.cli_agent if cli else None,
        "model": primary.model if primary else opts.get("model"),
        "supply": "builtin" if opts.get("builtin_model") else "pool" if opts.get("model") else "default",
        "effort": primary.effort if primary else None,
    }
