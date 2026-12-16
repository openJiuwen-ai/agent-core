# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""PermissionInterruptRail - tool permission guardrail using ConfirmInterruptRail.

Implements permission checks via PermissionEngine and triggers HITL interrupts
for ASK decisions using the built-in interrupt rail flow.
"""
from __future__ import annotations

import inspect
import hashlib
import json
from copy import copy, deepcopy
from dataclasses import replace
from pathlib import Path

from typing import Any, Iterable, Optional, cast
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
from openjiuwen.core.single_agent.interrupt.state import INTERRUPT_AUTO_CONFIRM_KEY, RESUME_ORIGINAL_TOOL_CALLS_KEY
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.interrupt.confirm_rail import (
    ConfirmInterruptRail,
    ConfirmPayload,
)

from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.security.pii_mask import pii_preview
from openjiuwen.harness.security.core import PermissionEngine
from openjiuwen.harness.security.permission_engine.host import (
    PermissionConfirmationRequest,
    PermissionEvaluationRequest,
    PermissionSceneHookInput,
    ToolPermissionHost,
)
from openjiuwen.harness.security.permission_engine.models import (
    PermissionConfirmResponse,
    PermissionLevel,
    PermissionResult,
)
from openjiuwen.harness.security.permission_engine.models import PermissionsSection
from openjiuwen.harness.security.patterns import (
    write_permissions_section_to_agent_config_yaml,
)
from openjiuwen.harness.security.permission_engine.approve.operation_grants import (
    build_operation_grant,
    build_operation_grants,
    merge_operation_grants,
    operation_subject,
    scope_options,
)
from openjiuwen.harness.security.permission_engine.fileguard.git_control_plane import (
    is_git_control_plane_result,
)
from openjiuwen.harness.security.permission_engine.toolguard.tool_categories import (
    is_shell_tool,
    shell_tools_from_config,
)
from openjiuwen.harness.security.permission_engine.toolguard.workspace_delete import (
    LocalDeleteExecution,
    local_delete_execution,
)
from openjiuwen.harness.security.shell_ast import parse_shell_for_permission


TOOL_NAME_ALIASES = {
    "free_search": "mcp_free_search",
    "paid_search": "mcp_paid_search",
    "fetch_webpage": "mcp_fetch_webpage",
    "web_fetch_webpage": "mcp_fetch_webpage",
    "exec_command": "mcp_exec_command",
}

# These tools execute a command directly. An empty command is an invalid tool
# invocation, rather than an operation that should wait for permission.
# ``create_terminal`` is intentionally excluded: creating a terminal may be a
# valid command-less operation for callers that populate it later.
_COMMAND_REQUIRED_TOOLS = frozenset({
    "bash",
    "powershell",
    "pwsh",
    "core.powershell",
    "mcp_exec_command",
})


def _summarize_tool_args_for_log(tool_args: Any) -> Any:
    """工具入参日志摘要：dict 逐键只留长度和类型。

    permission.rail.resolve 等 INFO 日志不得落明文 args。
    """
    if isinstance(tool_args, dict):
        return {str(k): pii_preview(v) for k, v in tool_args.items()}
    return pii_preview(tool_args)


class PermissionInterruptRail(ConfirmInterruptRail):
    """Permission interrupt rail.

    - ALLOW: continue
    - DENY: reject
    - ASK: interrupt with ConfirmPayload schema

    对**任意**工具名执行 ``before_tool_call`` 权限判定（不再按工具名子集短路跳过）。
    可选 ``tool_names`` 仅传给基类作 :meth:`get_tools` 展示；不参与是否拦截。

    Auto-confirm is stored in session state (INTERRUPT_AUTO_CONFIRM_KEY).
    Supports fine-grained auto-confirm keys for bash commands (e.g., bash_dir, bash_rm).
    """

    priority: int = 90
    _ONE_TIME_APPROVAL_RULES = frozenset({"immutable_project_execution_config"})

    def __init__(
        self,
        config: Optional[PermissionsSection | dict[str, Any]] = None,
        engine: Optional[PermissionEngine] = None,
        tool_names: Optional[Iterable[str]] = None,
        llm: Any = None,
        model_name: str | None = None,
        host: ToolPermissionHost | None = None,
        soft_delete_enabled: Any = None,
    ) -> None:
        super().__init__(tool_names=tool_names)
        self._static_config = cast(
            dict[str, Any], config if config is not None else (engine.config if engine is not None else {}),
        )
        self._host = host or ToolPermissionHost()
        self._runtime_approvals: dict[tuple[str, str], dict] = {}
        self._session_memory_grants: dict[str, list[dict]] = {}
        self._session_memory_view: tuple[str | None, list[dict]] | None = None
        if engine is not None:
            self._engine = engine
        else:
            workspace_root = None
            if self._host.resolve_workspace_dir is not None:
                try:
                    workspace_root = self._host.resolve_workspace_dir()
                except Exception:
                    logger.debug(
                        "[PermissionEngine] permission.rail.workspace_resolve_failed",
                        exc_info=True,
                    )
            trusted_dirs = []
            immutable_control_roots = []
            if self._host.resolve_immutable_control_roots is not None:
                try:
                    immutable_control_roots = self._host.resolve_immutable_control_roots()
                except Exception:
                    logger.warning(
                        "[PermissionEngine] permission.rail.immutable_roots_resolve_failed",
                        exc_info=True,
                    )
            self._engine = PermissionEngine(
                config=self._static_config,
                llm=llm,
                model_name=model_name,
                workspace_root=workspace_root,
                trusted_dirs=trusted_dirs,
                immutable_control_roots=immutable_control_roots,
                soft_delete_enabled=soft_delete_enabled,
            )
        if self._host.tool_permission_checks_active is not None:
            self._engine.set_permission_checks_active(self._host.tool_permission_checks_active)
        logger.info(
            "[PermissionEngine] permission.rail.init intercept=all_tools optional_tool_tags=%s "
            "tools_keys=%s llm_enabled=%s model_name=%s",
            sorted(self._tool_names),
            list((self._static_config.get("tools") or {}).keys()),
            self._engine._llm is not None,
            self._engine._model_name,
        )

    def _normalize_tool_name(self, tool_name: str) -> str:
        """Normalize tool name using aliases.

        Maps tool names from openjiuwen.harness.tools to mcp_* names used in config.
        """
        return TOOL_NAME_ALIASES.get(tool_name, tool_name)

    @classmethod
    def _requires_one_time_approval(cls, result: PermissionResult) -> bool:
        return result.matched_rule in cls._ONE_TIME_APPROVAL_RULES

    def _get_auto_confirm_key(self, tool_call: ToolCall) -> str:
        """Never reuse legacy whole-tool session approvals."""
        if tool_call is None:
            return ""

        tool_name = tool_call.name or ""
        tool_args = self.parse_tool_args(tool_call)

        grant = build_operation_grant(self._normalize_tool_name(tool_name), tool_args,
                                      self._engine.config, self._approval_workspace())
        return grant["id"]

    def _approval_workspace(self):
        workspace = self._host.resolve_workspace_dir() if self._host.resolve_workspace_dir else None
        return Path(workspace).resolve() if workspace is not None else None

    @staticmethod
    def _arguments_fingerprint(args: dict) -> str:
        """Bind every JSON argument value and type without retaining or logging its content."""
        canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _build_shell_auto_confirm_key(tool_name: str, command: str) -> str:
        text = (command or "").strip()
        if not text:
            return ""

        shell_ast_result = parse_shell_for_permission(text)
        if shell_ast_result.kind != "simple":
            return ""
        if shell_ast_result.flags.has_risky_structure():
            return ""
        if len(shell_ast_result.subcommands) != 1:
            return ""

        subcommand = (shell_ast_result.subcommands[0].text or "").strip()
        if not subcommand:
            return ""
        return f"{tool_name}:{subcommand}"

    @staticmethod
    def _should_store_auto_confirm(
        *,
        approved: bool,
        auto_confirm: bool,
        session: Any,
        auto_confirm_key: str,
        persisted: bool,
        permanent: bool = False,
    ) -> bool:
        """Whether to store auto-confirm in session state.

        Store when the user wants to remember (``approved`` + ``auto_confirm``)
        and a valid session key exists.

        Skip only when a **permanent** (disk) rule was actually persisted:
        those rules are reloaded from the host snapshot on the next check.
        Session-overlay persist must still store auto-confirm, because
        ``first_check`` reloads the disk snapshot and would otherwise drop
        in-memory session rules.
        """
        if not (approved and auto_confirm and session is not None and auto_confirm_key):
            return False
        if permanent and persisted:
            return False
        return True

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        tool_name = ctx.inputs.tool_name
        tool_call = ctx.inputs.tool_call
        normalized_name = self._normalize_tool_name(tool_name)
        logger.info(
            "[PermissionEngine] permission.rail.before_tool_call tool=%s normalized=%s "
            "optional_tool_tags=%s",
            tool_name,
            normalized_name,
            sorted(self._tool_names),
        )

        tool_call_id = self._resolve_tool_call_id(tool_call)
        user_input = self._get_user_input(ctx, tool_call_id)
        auto_confirm_config = None
        if ctx.session:
            auto_confirm_config = ctx.session.get_state(INTERRUPT_AUTO_CONFIRM_KEY)
            if not isinstance(auto_confirm_config, dict):
                auto_confirm_config = {}

        original_calls = ctx.extra.get(RESUME_ORIGINAL_TOOL_CALLS_KEY, {})
        permission_call = original_calls.get(tool_call_id, tool_call)
        execution_inputs = ctx.inputs
        if permission_call is not tool_call:
            # Keep the same context so host control signals still reach the
            # caller; only the permission view of the inputs is temporary.
            ctx.inputs = copy(execution_inputs)
            ctx.inputs.tool_call = permission_call
            ctx.inputs.tool_args = self.parse_tool_args(permission_call)
        try:
            decision = await self.resolve_interrupt(
                ctx=ctx,
                tool_call=permission_call,
                user_input=user_input,
                auto_confirm_config=auto_confirm_config,
            )
        finally:
            if permission_call is not tool_call:
                ctx.inputs = execution_inputs
        ctx.extra["_interrupt_decision"] = decision
        self._apply_decision(ctx, tool_call, tool_name, decision)

    def set_trusted_dirs(self, trusted_dirs: Optional[Iterable[Any]]) -> None:
        """Per-request hot update of trusted directories.

        Hosts (e.g. JiuWenSwarm adapter) call this when ``trusted_dirs`` arrives
        with each request so that the external_directory check treats these
        subtrees as internal and skips ask/deny for them.

        Accepts raw strings (resolved to absolute ``Path``); ``None``/empty
        clears the list. ``Path`` objects are passed through as-is.
        """
        from pathlib import Path as _Path

        normalized: list[_Path] = []
        if trusted_dirs:
            for d in trusted_dirs:
                if not d:
                    continue
                try:
                    normalized.append(_Path(str(d)).expanduser().resolve(strict=False))
                except (OSError, RuntimeError):
                    continue
        self._engine.update_trusted_dirs(normalized)
        logger.info(
            "[PermissionEngine] permission.rail.trusted_dirs_updated count=%d",
            len(normalized),
        )

    def update_config(
        self,
        config: PermissionsSection | dict[str, Any],
        tool_names: Optional[Iterable[str]] = None,
        soft_delete_enabled: Any = None,
    ) -> None:
        """Hot-update static permission config；可选 ``tool_names`` 仅更新基类标签集合。"""
        cfg_dict = cast(dict[str, Any], config)
        previous = self._engine.config
        try:
            self._engine.update_config(cfg_dict, soft_delete_enabled=soft_delete_enabled)
        except Exception:
            self._engine.update_config(previous)
            raise
        self._runtime_snapshot = None
        self._session_memory_view = None
        self._static_config = cfg_dict
        if (cfg_dict.get("composition") or {}).get("schema_version") == 2 and self._host.resolve_workspace_dir:
            try:
                workspace = self._host.resolve_workspace_dir()
            except Exception:
                logger.warning("[PermissionEngine] permission.rail.workspace_resolve_failed", exc_info=True)
                workspace = None
            self._engine.update_workspace_root(workspace)
        if self._host.tool_permission_checks_active is not None:
            self._engine.set_permission_checks_active(self._host.tool_permission_checks_active)
        if tool_names is not None:
            self._tool_names = {str(x).strip() for x in tool_names if str(x).strip()}
        logger.info(
            "[PermissionEngine] permission.rail.config_updated intercept=all_tools optional_tool_tags=%s",
            sorted(self._tool_names),
        )

    def _apply_session_memory_view(self, session_id: str | None) -> None:
        """Apply only this session's in-memory grants over the clean static snapshot."""
        if not self._session_memory_grants:
            return
        grants = self._session_memory_grants.get(session_id or "", [])
        view = (session_id, grants)
        if self._session_memory_view == view:
            return
        cfg = deepcopy(self._static_config)
        if grants:
            cfg["approval_overrides"] = merge_operation_grants(
                cfg.get("approval_overrides"), grants,
            )
        static_config = self._static_config
        self._session_memory_view = None
        try:
            self.update_config(cfg)
        finally:
            # Effective session overlays must never become the fallback for another session.
            self._static_config = static_config
        self._session_memory_view = deepcopy(view)

    def runtime_engine(self, session_id: str):
        """Return the same live engine used by this rail for a host runtime guard.

        Refresh through the existing session-aware snapshot hook; callers must
        not substitute model-supplied configuration or infer ALLOW from ASK.
        """
        if self._host.get_permissions_snapshot is not None:
            snapshot = self._invoke_permissions_hook(
                self._host.get_permissions_snapshot, session_id=session_id,
            )
            # Poll the live source for revocation, but only recompile/log when
            # the snapshot changes. File hooks call this for every access.
            if snapshot != getattr(self, "_runtime_snapshot", None):
                self.update_config(snapshot)
            self._apply_session_memory_view(session_id)
            self._runtime_snapshot = deepcopy(snapshot)
        else:
            self._apply_session_memory_view(session_id)
        return self._engine

    async def evaluate_runtime_permission(
        self, ctx: AgentCallbackContext, tool_call: Optional[ToolCall], result: PermissionResult,
    ) -> PermissionResult:
        """Resolve a host runtime decision against this session's isolated policy view.

        ``result`` remains the runtime's explicit local decision. The fresh snapshot
        is used only by the host while resolving that decision; it is never the
        shared live engine that another session can replace during an await.
        """
        session_id = self._resolve_session_id(ctx)
        if self._refresh_effective_permissions(session_id) is None:
            return PermissionResult(
                PermissionLevel.DENY,
                matched_rule="permission_snapshot",
                reason="Required permission snapshot is unavailable",
            )
        evaluation_engine = self._engine.evaluation_snapshot()
        return await self._apply_host_evaluation(ctx, tool_call, result, evaluation_engine)

    async def _record_runtime_approval(self, session_id, tool_call, result=None, *, confirmation=None):
        """Freeze the confirmed operation and the file operations shown on its card."""
        if not session_id or tool_call is None or not tool_call.id:
            return
        normalized_name = self._normalize_tool_name(tool_call.name)
        tool_args = deepcopy(self.parse_tool_args(tool_call))
        if result is None:
            result = await self._engine.check_permission(normalized_name, tool_args)
        workspace = self._approval_workspace()
        operations = self._build_interrupt_metadata(tool_call, result)["file_operations"]
        grants = build_operation_grants(
            normalized_name, tool_args, self._engine.config, workspace,
            mode=confirmation.authorization_mode if confirmation else "allow",
            scope=confirmation.authorization_scope if confirmation else "exact",
        )
        # Bounded transient state; an interrupted/cancelled call may never execute.
        if len(self._runtime_approvals) >= 128:
            self._runtime_approvals.pop(next(iter(self._runtime_approvals)))
        self._runtime_approvals[(session_id, tool_call.id)] = {
            "tool": normalized_name,
            "arguments_fingerprint": self._arguments_fingerprint(tool_args),
            "config": deepcopy(self._engine.config),
            "trusted": list(self._engine.trusted_dirs),
            "workspace": workspace,
            "accesses": [(item["path"], item["action"]) for item in operations],
            "operation": operation_subject(normalized_name, tool_args, self._engine.config, workspace),
            "grants": grants,
        }

    @staticmethod
    def _runtime_resources_denied(engine: PermissionEngine, operation: dict, accesses: list) -> bool:
        """Recheck concrete resources so a transfer can lift ASK but never a current DENY."""
        file_accesses = {
            (path, action) for path, action in accesses if action in {"read", "write", "exec", "delete"}
        }
        if operation.get("kind") == "file":
            file_accesses.update(operation.get("accesses") or [])
        if file_accesses and engine.check_file_accesses(
            [(Path(path), action) for path, action in sorted(file_accesses)]
        ).is_denied:
            return True
        return bool(
            operation.get("kind") == "url"
            and engine.check_network_access(operation["url"]).is_denied
        )

    def take_runtime_approval(self, session_id, tool_call_id, tool_name, inputs, *, include_operation=False):
        """Consume once at the actual invocation boundary; stale policy grants expire."""
        record = self._runtime_approvals.pop((session_id, tool_call_id), None)
        engine = self.runtime_engine(session_id)
        empty = {} if include_operation else []
        if record is None:
            return empty
        try:
            arguments_fingerprint = self._arguments_fingerprint(inputs)
            workspace = self._approval_workspace()
            if (
                record["tool"] != self._normalize_tool_name(tool_name)
                or record["arguments_fingerprint"] != arguments_fingerprint
            ):
                return empty
            if record["config"] != engine.config or record["trusted"] != list(engine.trusted_dirs):
                return empty
            if record["workspace"] != workspace:
                return empty
            current_operation = operation_subject(
                self._normalize_tool_name(tool_name), inputs, engine.config, workspace,
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            return empty
        if record["operation"] != current_operation:
            return empty
        if self._runtime_resources_denied(engine, current_operation, record["accesses"]):
            return empty
        if include_operation:
            return deepcopy({key: record[key] for key in ("accesses", "operation", "grants")})
        return record["accesses"]

    def _collect_file_guard_persist_accesses(
        self,
        normalized_name: str,
        tool_args: dict,
        permissions_cfg: dict[str, Any] | PermissionsSection,
    ) -> list[tuple[str, str]]:
        """若本次调用路径层为 ASK，返回 ``(path, action)`` 供按轴写入 file_guard。"""
        from openjiuwen.harness.security.file_guard import build_file_guard_checker

        if self._host.resolve_workspace_dir is None:
            return []
        try:
            workspace = self._host.resolve_workspace_dir()
        except Exception:
            logger.debug(
                "[PermissionEngine] permission.persist.external.workspace_resolve_failed",
                exc_info=True,
            )
            return []
        # Use the engine's per-request trusted_dirs (set via set_trusted_dirs)
        # so persist-time external-path detection matches the runtime check.
        trusted_dirs = list(self._engine.trusted_dirs)
        try:
            checker = build_file_guard_checker(
                permissions_cfg,
                workspace_root=workspace,
                trusted_dirs=trusted_dirs,
            )
            if checker is None:
                return []
            return list(checker.collect_ask_accesses(normalized_name, tool_args))
        except Exception:
            logger.warning(
                "[PermissionEngine] permission.persist.external.check_failed",
                exc_info=True,
            )
            return []

    def _persist_allow_always(
        self,
        normalized_name: str,
        tool_args: dict,
        *,
        session_id: str | None = None,
        authorization_mode: str = "allow",
        authorization_scope: str = "exact",
    ) -> bool:
        """永久允许：merge 后走 ``persist_allow_rule``（无 Host 则写 YAML）。"""
        return self._persist_merged_allow(
            normalized_name,
            tool_args,
            persist_hook=self._host.persist_allow_rule,
            write_yaml_fallback=True,
            session_id=session_id,
            authorization_mode=authorization_mode,
            authorization_scope=authorization_scope,
        )

    def _persist_session_allow(
        self,
        normalized_name: str,
        tool_args: dict,
        *,
        session_id: str | None = None,
        authorization_mode: str = "allow",
        authorization_scope: str = "exact",
    ) -> bool:
        """会话内记住：有钩子则持久化，否则仅更新该会话的内存覆盖层。"""
        if self._host.persist_session_allow_rule is None:
            return self._persist_memory_session_allow(
                normalized_name,
                tool_args,
                session_id=session_id,
                authorization_mode=authorization_mode,
                authorization_scope=authorization_scope,
            )
        return self._persist_merged_allow(
            normalized_name,
            tool_args,
            persist_hook=self._host.persist_session_allow_rule,
            write_yaml_fallback=False,
            session_id=session_id,
            authorization_mode=authorization_mode,
            authorization_scope=authorization_scope,
        )

    def _persist_memory_session_allow(
        self,
        normalized_name: str,
        tool_args: dict,
        *,
        session_id: str | None,
        authorization_mode: str,
        authorization_scope: str,
    ) -> bool:
        """Keep fallback session grants out of every other session's effective policy."""
        if not session_id or self._refresh_effective_permissions(session_id) is None:
            return False
        base_cfg = deepcopy(self._engine.config)
        check = PermissionEngine(
            config=base_cfg,
            workspace_root=self._approval_workspace(),
            trusted_dirs=list(self._engine.trusted_dirs),
        )
        if check.evaluate_global_policy_directly(normalized_name, tool_args)[0] == PermissionLevel.DENY:
            return False
        grants = build_operation_grants(
            normalized_name,
            tool_args,
            base_cfg,
            self._approval_workspace(),
            mode=authorization_mode,
            scope=authorization_scope,
        )
        if session_id not in self._session_memory_grants and len(self._session_memory_grants) >= 128:
            self._session_memory_grants.pop(next(iter(self._session_memory_grants)))
        self._session_memory_grants[session_id] = merge_operation_grants(
            self._session_memory_grants.get(session_id), grants,
        )
        self._apply_session_memory_view(session_id)
        return True

    def _persist_merged_allow(
        self,
        normalized_name: str,
        tool_args: dict,
        *,
        persist_hook: Any,
        write_yaml_fallback: bool,
        session_id: str | None = None,
        authorization_mode: str = "allow",
        authorization_scope: str = "exact",
    ) -> bool:
        """Merge one approval batch; hosts may persist just this delta."""
        base_cfg: PermissionsSection | None = None
        if self._host.get_permissions_snapshot is not None:
            try:
                snap = self._invoke_permissions_hook(
                    self._host.get_permissions_snapshot,
                    session_id=session_id,
                )
                if isinstance(snap, dict):
                    base_cfg = cast(PermissionsSection, snap)
            except Exception:
                logger.debug(
                    "[PermissionEngine] permission.persist.snapshot_failed",
                    exc_info=True,
                )
        if base_cfg is None:
            # A permanent approval must not promote this session's transient overlays.
            base_cfg = cast(PermissionsSection, deepcopy(
                self._static_config if self._session_memory_grants and write_yaml_fallback else self._engine.config
            ))

        check = PermissionEngine(config=base_cfg, workspace_root=self._approval_workspace(),
                                 trusted_dirs=list(self._engine.trusted_dirs))
        if check.evaluate_global_policy_directly(normalized_name, tool_args)[0] == PermissionLevel.DENY:
            return False
        grants = build_operation_grants(normalized_name, tool_args, base_cfg,
                                        self._approval_workspace(), mode=authorization_mode,
                                        scope=authorization_scope)
        if (
            authorization_scope == "subcommands"
            and sum(grant.get("match_type") == "shell_subcommand" for grant in grants) == 1
            and len(parse_shell_for_permission(tool_args.get("command") or "").subcommands) == 1
        ):
            # Keep combination reuse, while remembering the single complete
            # operation that the user approved across all ASK guards.
            grants.append(build_operation_grant(
                normalized_name, tool_args, base_cfg, self._approval_workspace(),
            ))
        cfg = deepcopy(base_cfg)
        cfg["approval_overrides"] = merge_operation_grants(cfg.get("approval_overrides"), grants)

        prev_cfg = deepcopy(self._engine.config)
        prev_static = deepcopy(self._static_config)
        prev_view = deepcopy(self._session_memory_view)
        self.update_config(cfg)

        def rollback():
            self.update_config(prev_cfg)
            self._static_config = prev_static
            self._session_memory_view = prev_view

        if persist_hook is not None:
            try:
                persisted = bool(self._invoke_permissions_hook(
                    persist_hook, cast(dict[str, Any], cfg),
                    session_id=session_id, approval_grants=grants,
                ))
            except Exception:
                logger.warning(
                    "[PermissionEngine] permission.persist.host_failed",
                    exc_info=True,
                )
                persisted = False
            if not persisted:
                rollback()
            elif self._host.get_permissions_snapshot is not None:
                # The host may upsert grants in a different order or publish a
                # new composition revision. Freeze the committed snapshot before
                # recording the approval that the runtime will consume.
                self.runtime_engine(session_id)
            else:
                self._apply_session_memory_view(session_id)
            return persisted

        if not write_yaml_fallback:
            return True

        if not write_permissions_section_to_agent_config_yaml(
            self._host.permission_yaml_path,
            cfg,
        ):
            rollback()
            return False
        self._apply_session_memory_view(session_id)
        return True

    def _persist_confirmation(self, payload, tool_name, tool_args, session_id):
        hook = self._persist_allow_always if payload.wants_permanent_persist() else self._persist_session_allow
        kwargs = {"session_id": session_id}
        if payload.authorization_mode != "allow" or payload.authorization_scope != "exact":
            kwargs.update(authorization_mode=payload.authorization_mode,
                          authorization_scope=payload.authorization_scope)
        return hook(tool_name, tool_args, **kwargs)

    def _permissions_snapshot_required(self) -> bool:
        required = self._host.permissions_snapshot_required
        try:
            return bool(required() if callable(required) else required)
        except Exception:
            return True

    def _refresh_effective_permissions(self, session_id: str | None) -> dict[str, Any] | None:
        """Refresh one call's policy without replacing the last valid fallback on failure."""
        if self._host.get_permissions_snapshot is None:
            self._apply_session_memory_view(session_id)
            return self._engine.config
        refreshed = False
        try:
            snapshot = self._invoke_permissions_hook(
                self._host.get_permissions_snapshot,
                session_id=session_id,
            )
            if isinstance(snapshot, dict):
                self.update_config(snapshot)
                self._apply_session_memory_view(session_id)
                refreshed = True
        except Exception:
            logger.debug("[PermissionEngine] permission.rail.snapshot_failed", exc_info=True)
        if refreshed:
            return self._engine.config
        if self._permissions_snapshot_required():
            return None
        try:
            self.update_config(self._static_config)
            self._apply_session_memory_view(session_id)
        except Exception:
            logger.warning("[PermissionEngine] permission.rail.fallback_invalid", exc_info=True)
            return None
        return self._engine.config

    @staticmethod
    def normalize_confirmation_scope(payload, subject):
        """Keep one-time approvals exact across tool and runtime resources."""
        scope = payload.authorization_scope
        if (not payload.auto_confirm and payload.authorization_mode in (None, "allow", "allow_with_scope")
                and scope in (None, "exact", "parent", "domain", "subcommands")):
            return replace(payload, authorization_mode="allow", authorization_scope="exact")
        if scope is None:
            scope = "exact" if payload.authorization_mode == "allow" else next(
                (option["value"] for option in scope_options(subject) if option["value"] != "exact"), "exact",
            )
        mode = payload.authorization_mode
        if mode is None:
            mode = "allow" if scope == "exact" else "allow_with_scope"
        return replace(payload, authorization_mode=mode, authorization_scope=scope)

    async def _validate_confirmation(
        self,
        payload,
        tool_name,
        tool_args,
        session_id,
        file_accesses=None,
    ):
        if not payload.approved:
            return payload, None, None
        try:
            if self._refresh_effective_permissions(session_id) is None:
                return payload, "[PERMISSION_DENIED] Required permission snapshot is unavailable", None
            subject = operation_subject(tool_name, tool_args, self._engine.config, self._approval_workspace())
            legacy_command_without_workdir = subject.get("kind") == "command" and not tool_args.get("workdir")
            uses_default_authorization = payload.authorization_mode is None and payload.authorization_scope is None
            if legacy_command_without_workdir and uses_default_authorization:
                # Preserve exact session approvals for legacy calls without an
                # explicit execution directory; broader reuse remains opt-in.
                payload = replace(payload, authorization_mode="allow", authorization_scope="exact")
            else:
                payload = self.normalize_confirmation_scope(payload, subject)
            build_operation_grants(tool_name, tool_args, self._engine.config,
                                   self._approval_workspace(), mode=payload.authorization_mode,
                                   scope=payload.authorization_scope)
            result = await self._engine.check_permission(
                tool_name,
                tool_args,
                file_accesses=file_accesses,
            )
            if result.is_denied:
                return payload, "[PERMISSION_DENIED] " + (
                    result.reason or "Policy changed while awaiting approval"
                ), result
            if self._requires_one_time_approval(result):
                # Server-side invariant, independent of frontend auto_confirm:
                # no parent/session/permanent grant is built or persisted.
                payload = replace(
                    payload, auto_confirm=False, persist_allow=None,
                    authorization_mode="allow", authorization_scope="exact",
                )
        except (TypeError, ValueError) as exc:
            return payload, "[PERMISSION_DENIED] " + str(exc), None
        return payload, None, result

    async def _apply_host_evaluation(
        self, ctx: AgentCallbackContext, tool_call: Optional[ToolCall], result: PermissionResult,
        engine: PermissionEngine | None = None,
    ) -> PermissionResult:
        """Keep explicit local decisions authoritative; unresolved host decisions require approval."""
        hook = self._host.on_permission_evaluated
        external = None
        if hook is not None:
            evaluation_engine = engine or self._engine.evaluation_snapshot()
            try:
                # The observer receives this call's isolated policy view, not the shared mutable engine.
                external = await hook(PermissionEvaluationRequest(ctx, tool_call, deepcopy(result), evaluation_engine))
            except Exception:
                logger.warning("[PermissionEngine] permission.evaluation_hook.failed", exc_info=True)
        if result.permission != PermissionLevel.UNDETERMINED:
            return result
        if isinstance(external, PermissionResult) and external.permission in (
            PermissionLevel.ALLOW, PermissionLevel.DENY, PermissionLevel.ASK,
        ):
            return external
        return replace(result, permission=PermissionLevel.ASK, reason="No effective external policy decision")

    async def _verified_shell_execution(
        self, ctx: AgentCallbackContext, tool_call: Optional[ToolCall], tool_args: dict[str, Any],
    ) -> LocalDeleteExecution | None:
        """Verify the registered executor using the already bound arguments."""
        hook = self._host.resolve_shell_execution
        if hook is not None:
            try:
                proof = hook(ctx, tool_call, tool_args)
                proof = await proof if inspect.isawaitable(proof) else proof
                return proof if isinstance(proof, LocalDeleteExecution) else None
            except Exception:
                logger.warning("[PermissionEngine] permission.shell_execution.unavailable", exc_info=True)
                return None
        manager = getattr(getattr(ctx, "agent", None), "ability_manager", None)
        instances = getattr(manager, "_tool_instances", None)
        name = getattr(tool_call, "name", "")
        if isinstance(instances, dict) and name in instances:
            return local_delete_execution(instances[name], tool_args)
        return None

    @staticmethod
    def _absolute_shell_count_cwd(value: Any) -> str | None:
        """Resolve a count directory exactly as the local executor resolves cwd."""
        if not value:
            return None
        try:
            from openjiuwen.core.sys_operation.cwd import get_cwd

            target = Path(value).expanduser()
            if not target.is_absolute():
                target = Path(get_cwd()).expanduser() / target
            return str(target.resolve())
        except (OSError, RuntimeError, TypeError, ValueError):
            return None

    async def _shell_count_cwd(
        self, ctx: AgentCallbackContext, tool_call: Optional[ToolCall], tool_args: dict[str, Any],
    ) -> str | None:
        """Best-effort execution cwd, used only to expand deletion counting."""
        hook = self._host.resolve_shell_cwd
        if hook is not None:
            try:
                cwd = hook(ctx, tool_call, tool_args)
                cwd = await cwd if inspect.isawaitable(cwd) else cwd
                if cwd:
                    return self._absolute_shell_count_cwd(cwd)
            except Exception:
                logger.warning("[PermissionEngine] permission.shell_cwd.unavailable", exc_info=True)
        manager = getattr(getattr(ctx, "agent", None), "ability_manager", None)
        instances = getattr(manager, "_tool_instances", None)
        tool = instances.get(getattr(tool_call, "name", "")) if isinstance(instances, dict) else None
        try:
            from openjiuwen.harness.tools.shell.bash import BashTool
        except ImportError:
            return None
        try:
            from openjiuwen.harness.tools.shell.powershell import PowerShellTool
        except ImportError:
            PowerShellTool = ()
        if not isinstance(tool, (BashTool, PowerShellTool)):
            return None
        try:
            workdir = tool.resolve_workdir(tool_args)
        except Exception:
            return None
        if workdir:
            return self._absolute_shell_count_cwd(workdir)
        try:
            from openjiuwen.core.sys_operation.cwd import get_cwd

            return self._absolute_shell_count_cwd(get_cwd())
        except Exception:
            return None

    async def _bind_shell_type(
        self, ctx: AgentCallbackContext, tool_call: Optional[ToolCall], tool_args: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Pin a verified executor's dialect before checking or resuming approval."""
        name = self._normalize_tool_name(getattr(tool_call, "name", ""))
        if not is_shell_tool(name, shell_tools_from_config(self._engine.config)):
            return tool_args
        try:
            selected = None
            if self._host.resolve_shell_type is not None:
                selected = self._host.resolve_shell_type(ctx, tool_call, tool_args)
                selected = await selected if inspect.isawaitable(selected) else selected
            if selected is None:
                from openjiuwen.harness.tools.shell.bash import BashTool

                manager = getattr(getattr(ctx, "agent", None), "ability_manager", None)
                instances = getattr(manager, "_tool_instances", None)
                tool = instances.get(getattr(tool_call, "name", "")) if isinstance(instances, dict) else None
                if isinstance(tool, BashTool):
                    selected = tool.resolve_shell_type(tool_args)
                else:
                    try:
                        from openjiuwen.harness.tools.shell.powershell import PowerShellTool
                    except ImportError:
                        PowerShellTool = ()
                    if isinstance(tool, PowerShellTool):
                        # PowerShellTool ignores a model-supplied selector.
                        selected = "powershell"
            if selected is None:
                return None
            if not isinstance(selected, str) or selected.strip().lower() not in {"cmd", "powershell", "bash", "sh"}:
                raise ValueError("registered shell resolver returned an unsupported shell type")
            selected = selected.strip().lower()
        except Exception:
            logger.warning("[PermissionEngine] permission.shell_type.unavailable tool=%s", name, exc_info=True)
            return None
        bound = {**tool_args, "shell_type": selected}
        serialized = json.dumps(bound, ensure_ascii=False)
        if tool_call is not None:
            tool_call.arguments = serialized
        inputs = getattr(ctx, "inputs", None)
        if hasattr(inputs, "tool_args"):
            inputs.tool_args = serialized
        return bound

    def _scene_approval_bypasses_git(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        engine: PermissionEngine | None = None,
        file_accesses: list | None = None,
    ) -> bool:
        """Scene/owner approval may not skip the independent Git floor."""
        try:
            checker = engine or self._engine
            # The evaluation snapshot owns its workspace. Do not resolve it again
            # after an asynchronous scene hook; runtime-only resources remain
            # subject to the later runtime check.
            return checker.has_git_control_plane_access(
                tool_name,
                tool_args,
                file_accesses=file_accesses,
            )
        except Exception:
            # A scene hook is not a reason to fail open when classification is
            # unavailable; route the call through the normal fail-closed path.
            return True

    async def resolve_interrupt(
        self,
        ctx: AgentCallbackContext,
        tool_call: Optional[ToolCall],
        user_input: Optional[Any],
        auto_confirm_config: Optional[dict] = None,
        file_accesses: list | None = None,
    ):
        invalid_reason = self._invalid_command_tool_call_reason(tool_call)
        if invalid_reason:
            logger.warning(
                "[PermissionEngine] permission.rail.invalid_tool_call "
                "tool=%s tool_call_id=%s reason=%s",
                getattr(tool_call, "name", ""),
                getattr(tool_call, "id", ""),
                invalid_reason,
            )
            if user_input is None:
                await self._apply_host_evaluation(
                    ctx, tool_call, PermissionResult(PermissionLevel.DENY, "invalid_tool_call", invalid_reason),
                )
            return self.reject(tool_result=invalid_reason)

        tool_name = tool_call.name if tool_call is not None else ""
        normalized_name = self._normalize_tool_name(tool_name)
        tool_args = self.parse_tool_args(tool_call)
        session_id = self._resolve_session_id(ctx)
        # Resolve effective rules before executor binding and host hooks.
        effective_config = self._refresh_effective_permissions(session_id)
        if effective_config is None:
            return self.reject(tool_result="[PERMISSION_DENIED] Required permission snapshot is unavailable")
        bound = await self._bind_shell_type(ctx, tool_call, tool_args)
        # An awaited host resolver may let another session update this rail.
        if self._engine.config is not effective_config:
            self.update_config(effective_config)
            effective_config = self._engine.config
        if bound is None and (not self._engine.enabled or not self._engine.permission_checks_active()):
            bound = tool_args
        if bound is None:
            reason = "[PERMISSION_DENIED] Cannot verify the registered shell dialect"
            if user_input is None:
                await self._apply_host_evaluation(
                    ctx, tool_call, PermissionResult(PermissionLevel.DENY, "shell_type_unavailable", reason),
                )
            return self.reject(tool_result=reason)
        tool_args = bound
        evaluation_engine = self._engine.evaluation_snapshot()
        auto_confirm_key = self._get_auto_confirm_key(tool_call)

        logger.info(
            "[PermissionEngine] permission.rail.resolve tool=%s normalized=%s "
            "session_id=%s tool_call_id=%s command_sha256=%s "
            "tool_args=%s auto_confirm_key=%s user_input_type=%s",
            tool_name, normalized_name, session_id, getattr(tool_call, "id", ""),
            hashlib.sha256(str(tool_args.get("command") or tool_args.get("cmd") or "").encode("utf-8")).hexdigest(),
            _summarize_tool_args_for_log(tool_args), auto_confirm_key,
            type(user_input).__name__ if user_input else None
        )

        if evaluation_engine.enabled and self._host.permission_scene_hook is not None:
            try:
                scene_out = await self._host.permission_scene_hook(
                    PermissionSceneHookInput(
                        ctx=ctx,
                        tool_call=tool_call,
                        user_input=user_input,
                        normalized_tool_name=normalized_name,
                        tool_args=tool_args,
                        engine=evaluation_engine,
                    ),
                )
            except Exception:
                logger.warning(
                    "[PermissionEngine] permission.scene_hook.failed",
                    exc_info=True,
                )
                scene_out = None
            if scene_out is not None:
                if scene_out[0] == "approve" and not self._scene_approval_bypasses_git(
                    normalized_name,
                    tool_args,
                    evaluation_engine,
                    file_accesses=file_accesses,
                ):
                    if user_input is None:
                        await self._apply_host_evaluation(
                            ctx, tool_call, PermissionResult(PermissionLevel.ALLOW, "host_scene"),
                        )
                    return self.approve()
                if scene_out[0] == "reject":
                    msg = scene_out[1] if len(scene_out) > 1 else "[PERMISSION_DENIED]"
                    if user_input is None:
                        await self._apply_host_evaluation(
                            ctx, tool_call, PermissionResult(PermissionLevel.DENY, "host_scene", msg),
                        )
                    return self.reject(tool_result=msg)

        if user_input is None:
            execution = None
            count_cwd = None
            if evaluation_engine.enabled:
                execution = await self._verified_shell_execution(ctx, tool_call, tool_args)
                if execution is None and is_shell_tool(
                    normalized_name, shell_tools_from_config(evaluation_engine.config)
                ):
                    # 复合删除拿不到严格执行证明；计数仍按真实执行目录展开。
                    count_cwd = await self._shell_count_cwd(ctx, tool_call, tool_args)
            logger.info(
                "[PermissionEngine] permission.rail.first_check tool=%s normalized=%s",
                tool_name, normalized_name
            )
            # Scene and evaluation hooks may yield while another session updates this rail.
            # This invocation keeps its own fixed policy and workspace view.
            try:
                execution_kwargs = {}
                if file_accesses is not None:
                    execution_kwargs["file_accesses"] = file_accesses
                if isinstance(execution, LocalDeleteExecution):
                    execution_kwargs["workspace_delete_execution"] = execution
                    composition = evaluation_engine.config.get("composition") or {}
                    if composition.get("schema_version") == 2 and "workspace_delete_defaults" in composition:
                        # Parallel tools share mutable CWD state. Bind the inspected
                        # directory into the actual call so a later cd cannot move it.
                        tool_args = {**tool_args, "workdir": str(execution.cwd)}
                        serialized = json.dumps(tool_args, ensure_ascii=False)
                        if tool_call is not None:
                            tool_call.arguments = serialized
                        inputs = getattr(ctx, "inputs", None)
                        if hasattr(inputs, "tool_args"):
                            inputs.tool_args = serialized
                elif count_cwd:
                    execution_kwargs["delete_count_cwd"] = count_cwd
                result = await evaluation_engine.check_permission(
                    tool_name=normalized_name,
                    tool_args=tool_args,
                    **execution_kwargs,
                )
            except Exception:
                logger.error(
                    "[PermissionEngine] permission.rail.check_failed tool=%s normalized=%s",
                    tool_name,
                    normalized_name,
                )
                raise

            policy_allows_auto_confirm = evaluation_engine.enabled and result.permission != PermissionLevel.DENY
            result_can_be_reused = policy_allows_auto_confirm and not self._requires_one_time_approval(result)
            should_auto_confirm = result_can_be_reused and self._is_auto_confirmed(
                auto_confirm_config,
                auto_confirm_key,
            )
            if should_auto_confirm:
                result = PermissionResult(PermissionLevel.ALLOW, "session_auto_confirm")
            if evaluation_engine.enabled:
                result = await self._apply_host_evaluation(ctx, tool_call, result, evaluation_engine)

            if result.permission == PermissionLevel.ALLOW:
                # A remembered user decision must reach the actual invocation,
                # just like a confirmation received during this call. Ordinary
                # policy/cloud ALLOW must not grant arbitrary child commands.
                matched = result.matched_rule or ""
                if (matched in {"operation_grant", "file_resource_grant", "session_auto_confirm"}
                        or "shell_subcommand_grant" in matched):
                    await self._record_runtime_approval(session_id, tool_call, result)
                logger.info(
                    "[PermissionEngine] permission.rail.result tool=%s decision=allow matched_rule=%s",
                    tool_name,
                    result.matched_rule,
                )
                return self.approve()

            if result.permission == PermissionLevel.DENY:
                logger.warning(
                    "[PermissionEngine] permission.rail.result tool=%s decision=deny matched_rule=%s",
                    tool_name,
                    result.matched_rule,
                )
                return self.reject(tool_result=f"[PERMISSION_DENIED] {result.reason or 'Operation not allowed'}")

            if (
                evaluation_engine.enabled
                and not self._requires_one_time_approval(result)
                and self._is_auto_confirmed(auto_confirm_config, auto_confirm_key)
            ):
                logger.info(
                    "[PermissionEngine] permission.auto_confirm.hit tool=%s key=%s",
                    tool_name,
                    auto_confirm_key,
                )
                await self._record_runtime_approval(session_id, tool_call, result)
                return self.approve()

            extra = getattr(ctx, "extra", None)
            claims = extra.get("_duplicate_tool_call_claims") if isinstance(extra, dict) else None
            if claims is not None and "del_guard:batch_delete" in (result.matched_rule or "").split("|"):
                cwd = str(execution.cwd) if isinstance(execution, LocalDeleteExecution) else count_cwd
                subject = (self, cwd, json.dumps(tool_args, sort_keys=True))
                if subject in claims:
                    return self.reject(tool_result="[DUPLICATE_TOOL_CALL] Duplicate batch deletion skipped")
                # Reserve the first call before showing its card so a denial leaves no duplicate waiting.
                claims.add(subject)

            if self._host.request_permission_confirmation is not None:
                ext_out = await self._host.request_permission_confirmation(
                    PermissionConfirmationRequest(
                        ctx=ctx,
                        tool_call=tool_call,
                        result=result,
                        auto_confirm_key=auto_confirm_key,
                    ),
                )
                if ext_out != "interrupt":
                    if ext_out is None:
                        return self.reject(
                            tool_result=(
                                f"[PERMISSION_DENIED] {result.reason or 'Operation requires approval'} "
                                "(Hosted permission request failed)"
                            ),
                        )
                    if not isinstance(ext_out, PermissionConfirmResponse):
                        logger.warning(
                            "[PermissionEngine] permission.hosted_confirm.invalid_type type=%s",
                            type(ext_out).__name__,
                        )
                        return self.reject(
                            tool_result=(
                                f"[PERMISSION_DENIED] {result.reason or 'Operation requires approval'} "
                                "(Invalid hosted permission response)"
                            ),
                        )
                    confirm_payload = ext_out
                    confirm_payload, invalid, _validated_result = await self._validate_confirmation(
                        confirm_payload,
                        normalized_name,
                        tool_args,
                        session_id,
                        file_accesses=file_accesses,
                    )
                    if invalid:
                        return self.reject(tool_result=invalid)
                    persisted = False
                    if confirm_payload.wants_permanent_persist() or confirm_payload.wants_session_persist():
                        persisted = self._persist_confirmation(confirm_payload, normalized_name, tool_args, session_id)
                    logger.info(
                        "[PermissionEngine] permission.persist.result tool=%s "
                        "confirm_path=hosted persisted=%s persist_allow=%s",
                        tool_name,
                        persisted,
                        confirm_payload.persist_allow,
                    )
                    if self._should_store_auto_confirm(
                        approved=confirm_payload.approved,
                        auto_confirm=(
                            confirm_payload.auto_confirm and confirm_payload.authorization_scope != "subcommands"
                        ),
                        session=ctx.session,
                        auto_confirm_key=auto_confirm_key,
                        persisted=persisted,
                        permanent=confirm_payload.wants_permanent_persist(),
                    ):
                        self._store_auto_confirm(ctx, auto_confirm_key)
                    if confirm_payload.approved:
                        await self._record_runtime_approval(session_id, tool_call, result, confirmation=confirm_payload)
                        decision = (
                            "allow_always_persist" if confirm_payload.wants_permanent_persist()
                            else "allow_always_session" if confirm_payload.auto_confirm
                            else "allow_once"
                        )
                        logger.info(
                            "[PermissionEngine] permission.user.decision tool=%s confirm_path=hosted "
                            "decision=%s persisted=%s",
                            tool_name,
                            decision,
                            persisted,
                        )
                        return self.approve()
                    logger.info(
                        "[PermissionEngine] permission.user.decision tool=%s confirm_path=hosted decision=deny",
                        tool_name,
                    )
                    return self.reject(
                        tool_result=(
                            confirm_payload.feedback or "[PERMISSION_REJECTED] User rejected the request."
                        ),
                    )

            logger.info(
                "[PermissionEngine] permission.interrupt.ask tool=%s matched_rule=%s",
                tool_name,
                result.matched_rule,
            )
            message = self._build_message(tool_call, result, evaluation_engine)
            return self.interrupt(InterruptRequest(
                message=message,
                payload_schema=ConfirmPayload.to_schema(),
                metadata=self._build_interrupt_metadata(tool_call, result, evaluation_engine),
                ui_options=self._one_time_ui_options(result),
            ))

        logger.info("[PermissionEngine] permission.rail.user_response tool=%s", tool_name)
        payload = self.parse_confirm_payload(user_input)
        if payload is None:
            invalid = PermissionResult(
                permission=PermissionLevel.ASK,
                matched_rule=None,
                reason="Invalid confirmation payload",
            )
            message = self._build_message(tool_call, invalid)
            return self.interrupt(InterruptRequest(
                message=message,
                payload_schema=ConfirmPayload.to_schema(),
                metadata=self._build_interrupt_metadata(tool_call, invalid),
            ))

        payload, invalid, confirmed_result = await self._validate_confirmation(
            payload,
            normalized_name,
            tool_args,
            session_id,
            file_accesses=file_accesses,
        )
        if invalid:
            return self.reject(tool_result=invalid)
        persisted = False
        if payload.wants_permanent_persist():
            persisted = self._persist_confirmation(payload, normalized_name, tool_args, session_id)
            logger.info(
                "[PermissionEngine] permission.persist.result tool=%s confirm_path=%s persisted=%s persist_allow=%s",
                tool_name,
                self._confirm_path_label(),
                persisted,
                payload.persist_allow,
            )
        elif payload.wants_session_persist():
            persisted = self._persist_confirmation(payload, normalized_name, tool_args, session_id)
            logger.info(
                "[PermissionEngine] permission.session_persist.result tool=%s "
                "confirm_path=%s persisted=%s auto_confirm_key=%s",
                tool_name,
                self._confirm_path_label(),
                persisted,
                auto_confirm_key,
            )

        if self._should_store_auto_confirm(
            approved=payload.approved,
            # Split grants must go through ShellGuard again, before FileGuard.
            auto_confirm=payload.auto_confirm and payload.authorization_scope != "subcommands",
            session=ctx.session,
            auto_confirm_key=auto_confirm_key,
            persisted=persisted,
            permanent=payload.wants_permanent_persist(),
        ):
            self._store_auto_confirm(ctx, auto_confirm_key)

        if payload.approved:
            await self._record_runtime_approval(session_id, tool_call, confirmed_result, confirmation=payload)
            decision = (
                "allow_always_persist" if payload.wants_permanent_persist()
                else "allow_always_session" if payload.auto_confirm
                else "allow_once"
            )
            logger.info(
                "[PermissionEngine] permission.user.decision tool=%s confirm_path=%s decision=%s persisted=%s",
                tool_name,
                self._confirm_path_label(),
                decision,
                persisted,
            )
            return self.approve()

        logger.info(
            "[PermissionEngine] permission.user.decision tool=%s confirm_path=%s decision=deny",
            tool_name,
            self._confirm_path_label(),
        )
        return self.reject(tool_result=payload.feedback or "[PERMISSION_REJECTED] User rejected the request.")

    @staticmethod
    def parse_tool_args(tool_call: Optional[ToolCall]) -> dict:
        if tool_call is None:
            return {}
        args = tool_call.arguments
        if isinstance(args, str):
            try:
                parsed = json.loads(args)
            except Exception:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        if isinstance(args, dict):
            return args
        return {}

    def _invalid_command_tool_call_reason(
        self,
        tool_call: Optional[ToolCall],
    ) -> str | None:
        """Return an error for command tools with missing or malformed arguments.

        Permission checks must not turn malformed command calls into ASK
        interrupts. Doing so creates an approval request that contains no
        command and cannot provide meaningful consent to the user.
        """
        if tool_call is None:
            return None

        raw_tool_name = str(getattr(tool_call, "name", "") or "").strip()
        tool_name = self._normalize_tool_name(raw_tool_name).lower()
        if tool_name not in _COMMAND_REQUIRED_TOOLS:
            return None

        raw_args = getattr(tool_call, "arguments", None)
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str):
            if not raw_args.strip():
                return f"[INVALID_TOOL_ARGUMENTS] {raw_tool_name} arguments is empty"
            try:
                args = json.loads(raw_args)
            except (TypeError, ValueError):
                return f"[INVALID_TOOL_ARGUMENTS] {raw_tool_name} arguments is invalid JSON"
            if not isinstance(args, dict):
                return f"[INVALID_TOOL_ARGUMENTS] {raw_tool_name} arguments must be an object"
        else:
            return f"[INVALID_TOOL_ARGUMENTS] {raw_tool_name} arguments has an invalid type"

        command = args.get("command") or args.get("cmd")
        if not isinstance(command, str) or not command.strip():
            return f"[INVALID_TOOL_ARGUMENTS] {raw_tool_name} requires a non-empty command"

        return None

    @staticmethod
    def parse_confirm_payload(user_input: Any) -> Optional[PermissionConfirmResponse]:
        if isinstance(user_input, PermissionConfirmResponse):
            return user_input
        if isinstance(user_input, ConfirmPayload):
            return PermissionConfirmResponse(
                approved=user_input.approved,
                feedback=user_input.feedback,
                auto_confirm=user_input.auto_confirm,
                persist_allow=user_input.persist_allow,
                authorization_mode=user_input.authorization_mode,
                authorization_scope=user_input.authorization_scope,
            )
        if isinstance(user_input, dict):
            try:
                payload = ConfirmPayload.model_validate(user_input)
            except Exception:
                return None
            return PermissionConfirmResponse(
                approved=payload.approved,
                feedback=payload.feedback,
                auto_confirm=payload.auto_confirm,
                persist_allow=payload.persist_allow,
                authorization_mode=payload.authorization_mode,
                authorization_scope=payload.authorization_scope,
            )
        if isinstance(user_input, str):
            try:
                raw_payload = json.loads(user_input)
            except Exception:
                return None
            if not isinstance(raw_payload, dict):
                return None
            return PermissionInterruptRail.parse_confirm_payload(raw_payload)
        return None

    def _confirm_path_label(self) -> str:
        return "hosted" if self._host.request_permission_confirmation is not None else "interrupt"

    @staticmethod
    def _is_auto_confirmed(auto_confirm_config: Optional[dict], tool_name: str) -> bool:
        if auto_confirm_config is None:
            return False
        return auto_confirm_config.get(tool_name, False)

    @staticmethod
    def _store_auto_confirm(ctx: AgentCallbackContext, auto_confirm_key: str) -> None:
        config = ctx.session.get_state(INTERRUPT_AUTO_CONFIRM_KEY) or {}
        if not isinstance(config, dict):
            config = {}
        config[auto_confirm_key] = True
        ctx.session.update_state({INTERRUPT_AUTO_CONFIRM_KEY: config})
        logger.info("[PermissionEngine] permission.auto_confirm.store key=%s", auto_confirm_key)

    @staticmethod
    def _read_session_attr_value(session: Any, attr_name: str) -> Any:
        attr = getattr(session, attr_name, None)
        if not callable(attr):
            return attr
        try:
            return attr()
        except Exception:
            logger.debug(
                "[PermissionEngine] permission.rail.session_attr_read_failed attr=%s",
                attr_name,
                exc_info=True,
            )
            return None

    @staticmethod
    def _hook_accepts_keyword(hook: Any, name: str) -> bool:
        try:
            params = inspect.signature(hook).parameters
        except (TypeError, ValueError):
            return False
        if name in params:
            return True
        return any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    @staticmethod
    def _invoke_permissions_hook(
        hook: Any,
        *args: Any,
        session_id: str | None = None,
        approval_grant: dict[str, Any] | None = None,
        approval_grants: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Forward optional context without changing legacy callback signatures."""
        kwargs: dict[str, Any] = {}
        if session_id and PermissionInterruptRail._hook_accepts_keyword(
            hook, "session_id"
        ):
            kwargs["session_id"] = session_id
        if approval_grants is not None:
            if PermissionInterruptRail._hook_accepts_keyword(hook, "approval_grants"):
                kwargs["approval_grants"] = approval_grants
            elif approval_grants and PermissionInterruptRail._hook_accepts_keyword(hook, "approval_grant"):
                kwargs["approval_grant"] = approval_grants[0]
        elif approval_grant is not None and PermissionInterruptRail._hook_accepts_keyword(
            hook, "approval_grant"
        ):
            kwargs["approval_grant"] = approval_grant
        return hook(*args, **kwargs)

    @staticmethod
    def _resolve_session_id(ctx: AgentCallbackContext) -> str | None:
        session = getattr(ctx, "session", None)
        if session is not None:
            for attr_name in ("get_session_id", "session_id"):
                value = PermissionInterruptRail._read_session_attr_value(
                    session, attr_name
                )
                if isinstance(value, str) and value.strip():
                    return value.strip()
        extra = getattr(ctx, "extra", None)
        if isinstance(extra, dict):
            for key in ("session_id", "conversation_id"):
                value = extra.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None

    @staticmethod
    def format_args_preview(tool_args: dict) -> str:
        try:
            return json.dumps(tool_args, ensure_ascii=False, indent=2)[:1000]
        except Exception:
            return str(tool_args)[:1000]

    @staticmethod
    def _git_presentation(presentation, result):
        if not is_git_control_plane_result(result):
            return presentation
        return replace(
            presentation,
            intent="允许本次修改 Git 自动执行配置？",
            title="Git 控制面变更需要当次精确授权",
            details=(
                "该文件可能在今后的 checkout、commit、push 等 Git 操作中自动执行命令。"
                "只允许当前列出的精确路径和动作；不会记住目录、会话或永久授权。"
            ),
            risk_level="高",
        )

    def _one_time_ui_options(self, result):
        if not self._requires_one_time_approval(result):
            return []
        return [
            {"label": "允许这一次", "value": "approve", "description": "仅允许当前精确路径和动作，不记住授权"},
            {"label": "拒绝", "value": "reject", "description": "取消本次 Git 控制面或项目执行配置变更"},
        ]

    def _build_message(
        self,
        tool_call: Optional[ToolCall],
        result: PermissionResult,
        engine: PermissionEngine | None = None,
    ) -> str:
        from openjiuwen.harness.security.permission_engine.approve.ask_presentation import (
            build_permission_ask_presentation,
            render_ask_presentation_message,
        )

        tool_name = tool_call.name if tool_call else ""
        tool_args = self.parse_tool_args(tool_call)
        policy_engine = engine or self._engine
        policy_workspace = policy_engine.workspace_root if engine is not None else self._approval_workspace()
        presentation = build_permission_ask_presentation(
            tool_name, tool_args, result, permission_config=policy_engine.config,
            workspace=policy_workspace,
        )
        presentation = self._git_presentation(presentation, result)
        hint = self._build_always_allow_hint(tool_call, result)
        return render_ask_presentation_message(presentation, always_allow_hint=hint)

    def _build_interrupt_metadata(
        self,
        tool_call: Optional[ToolCall],
        result: PermissionResult,
        engine: PermissionEngine | None = None,
    ) -> dict:
        from openjiuwen.harness.security.permission_engine.approve.ask_presentation import (
            build_permission_ask_presentation,
        )

        tool_name = tool_call.name if tool_call else ""
        tool_args = self.parse_tool_args(tool_call)
        policy_engine = engine or self._engine
        policy_workspace = policy_engine.workspace_root if engine is not None else self._approval_workspace()
        presentation = build_permission_ask_presentation(
            tool_name, tool_args, result, permission_config=policy_engine.config,
            workspace=policy_workspace,
        )
        presentation = self._git_presentation(presentation, result)
        subject = operation_subject(
            self._normalize_tool_name(tool_name),
            tool_args,
            policy_engine.config,
            policy_workspace,
        )
        scopes = scope_options(subject)
        if self._requires_one_time_approval(result):
            scopes = [scope for scope in scopes if scope.get("value") == "exact"]
        return {
            "ask_category": presentation.category,
            "ask_title": presentation.title,
            "ask_reason": result.reason or "",
            "ask_summary": presentation.summary,
            "ask_risk_level": presentation.risk_level,
            "file_operations": [
                {"path": path, "action": action, "source": source}
                for path, action, source in presentation.file_operations
            ],
            "matched_rule": result.matched_rule or "",
            # Capture the execution directory before the interrupt changes context.
            "workdir": subject.get("cwd", ""),
            "authorization_scopes": scopes,
            "can_remember": not self._requires_one_time_approval(result),
        }

    def _build_always_allow_hint(
        self, tool_call: Optional[ToolCall], result: PermissionResult | None = None,
    ) -> str:
        if tool_call is None:
            return ""
        if result is not None and self._requires_one_time_approval(result):
            return "\n\n> 仅提供“允许这一次”和“拒绝”；授权绑定当前精确路径与动作，不记住目录、会话或永久权限。"
        return ('\n\n> 本次允许仅授权当前对象和操作。选择记住后可按可用范围授权。'
                '文件可按上一级目录记住，URL 可按域名记住，Shell 命令可按子命令记住。'
                '会话内记住仅对本会话有效，永久记住写入配置。')


__all__ = [
    "PermissionInterruptRail",
]
