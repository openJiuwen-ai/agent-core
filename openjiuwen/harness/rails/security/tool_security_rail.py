# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""PermissionInterruptRail - tool permission guardrail using ConfirmInterruptRail.

Implements permission checks via the agent_shield permission manager and triggers HITL interrupts
for ASK decisions using the built-in interrupt rail flow.
"""
from __future__ import annotations

import hashlib
import json
import os
import weakref
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional, cast

from agent_shield.tool_permission import get_permission_manager
from agent_shield.tool_permission.toolguard.shell_ast import parse_shell_for_permission

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
from openjiuwen.core.single_agent.interrupt.state import (
    APPROVAL_OWNER,
    HOST_PERMISSION_OWNER,
    INTERRUPT_AUTO_CONFIRM_KEY,
    RESUME_BATCH_ALLOW_KEYS,
)
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.interrupt.confirm_rail import (
    ConfirmInterruptRail,
    ConfirmPayload,
)
from openjiuwen.harness.security.host import (
    PermissionConfirmationRequest,
    PermissionSceneHookInput,
    ToolPermissionHost,
)
from openjiuwen.harness.security.models import (
    PermissionConfirmResponse,
    PermissionLevel,
    PermissionResult,
    PermissionsSection,
)
from openjiuwen.harness.security.patterns import (
    merge_permission_allow_rule_into_permissions,
    write_permissions_section_to_agent_config_yaml,
)
from openjiuwen.harness.security.permission_key import DEFAULT_KEY
from openjiuwen.harness.security.permission_checks import fail_closed_permission_callback

if TYPE_CHECKING:
    from openjiuwen.core.events.builtins.event_types.tool_check import ToolCheckOutput

_MISSING = object()

_RUNTIME_PATH_KEYS = ("workspace_root", "project_root", "cwd")
_RUNTIME_PATH_LIST_KEYS = ("trusted_dirs", "immutable_control_roots")


def _resolve_path_text(raw: str) -> str:
    try:
        return str(Path(os.path.expandvars(raw)).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        return raw


def _path_targets(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Resolved targets of the paths the permission guards resolve when configured.

    The same config text can point somewhere else after a symlink / junction
    (or one of its parents) is re-pointed. The guards compile the resolved
    directory at configure time, so a moved target must trigger a republish.
    """
    raw: list[str] = []
    runtime = config.get("runtime")
    if isinstance(runtime, Mapping):
        raw.extend(runtime.get(key) for key in _RUNTIME_PATH_KEYS)
        for key in _RUNTIME_PATH_LIST_KEYS:
            items = runtime.get(key)
            if isinstance(items, (list, tuple)):
                raw.extend(items)
    file_guard = config.get("file_guard")
    rules = file_guard.get("paths") if isinstance(file_guard, Mapping) else None
    if isinstance(rules, list):
        raw.extend(rule.get("path") for rule in rules if isinstance(rule, Mapping) and rule.get("match") != "glob")
    external = config.get("external_directory")
    if isinstance(external, Mapping):
        raw.extend(key for key in external if key != "*")
    return tuple(_resolve_path_text(item.strip()) for item in raw if isinstance(item, str) and item.strip())


_PERMISSION_WARNINGS_PREFIX = "_permission_warnings:"

TOOL_NAME_ALIASES = {
    "free_search": "mcp_free_search",
    "paid_search": "mcp_paid_search",
    "fetch_webpage": "mcp_fetch_webpage",
    "exec_command": "mcp_exec_command",
}


def compute_auto_confirm_key(tool_call: Optional[ToolCall]) -> str:
    """Module-level auto-confirm key computation, shared by the rail and the
    tool-interrupt handler (batch-scoped allow keys).

    Key semantics: bare tool name; shell-like tools use ``tool:leaf`` when
    shield split is ``ok`` with exactly one leaf, else ``""`` (not
    rememberable). Identical to the rail's ``_get_auto_confirm_key``
    behavior — extracted so resume-time batch computation cannot drift from
    rail-time matching.
    """
    if tool_call is None:
        return ""

    tool_name = tool_call.name or ""
    tool_args = PermissionInterruptRail.parse_tool_args(tool_call)

    if tool_name in {"bash", "mcp_exec_command", "create_terminal"}:
        cmd = tool_args.get("command", tool_args.get("cmd", ""))
        return PermissionInterruptRail.build_shell_auto_confirm_key(tool_name, str(cmd or ""))

    return tool_name


def compute_batch_allow_key(tool_call: Optional[ToolCall]) -> str:
    """Batch-allow key for resume replay (P3-2), scoped to the exact call.

    Unlike session auto_confirm keys (bare tool name / ``tool:subcommand`` —
    the user explicitly opts in at that granularity), the batch-scoped allow
    must NOT expand a single allow_once to sibling calls whose arguments the
    user never reviewed. The key therefore fingerprints the full argument
    dict: only calls with the same tool name AND identical arguments share a
    key. Falls back to "" (no batch expansion) on any parse failure —
    fail-closed for privilege expansion.
    """
    if tool_call is None:
        return ""

    tool_name = (tool_call.name or "").strip()
    if not tool_name:
        return ""

    try:
        tool_args = PermissionInterruptRail.parse_tool_args(tool_call)
        canonical_args = json.dumps(
            tool_args, sort_keys=True, ensure_ascii=False, default=str,
        )
        args_digest = hashlib.sha256(canonical_args.encode("utf-8")).hexdigest()[:12]
    except Exception:
        return ""
    return f"{tool_name}:{args_digest}"


class PermissionInterruptRail(ConfirmInterruptRail):
    """Permission interrupt rail.

    - ALLOW: continue
    - DENY: reject
    - ASK: interrupt with ConfirmPayload schema

    对**任意**工具名执行 ``before_tool_call`` 权限判定（不再按工具名子集短路跳过）。
    可选 ``tool_names`` 仅传给基类作 :meth:`get_tools` 展示；不参与是否拦截。

    Auto-confirm is stored in session state (INTERRUPT_AUTO_CONFIRM_KEY).
    Supports fine-grained auto-confirm keys for bash commands (e.g., bash_dir, bash_rm).

    ``inherit_to_subagents`` is True so general-purpose subagents also run
    this rail (factory injects parent rails **by reference**). Product hosts
    that surface ASK over a parent session card (e.g. jiuwenswarm) must return
    :class:`~openjiuwen.harness.security.models.PermissionConfirmResponse` for
    subagent tools instead of ``"interrupt"``; nested checkpoint HITL would
    otherwise break outer ``task_tool``. Auto-confirm still lands on the
    child session that owns ``ctx``.
    """

    priority: int = 90
    inherit_to_subagents = True

    def __init__(
        self,
        config: Optional[PermissionsSection | dict[str, Any]] = None,
        tool_names: Optional[Iterable[str]] = None,
        llm: Any = None,
        model_name: str | None = None,
        host: ToolPermissionHost | None = None,
        permission_key: str | None = None,
    ) -> None:
        """Create the rail and register ``config`` under ``permission_key``.

        Lifecycle is Agent-scoped on this rail instance: construct (or
        :meth:`update_config`) publishes to the permission manager.  The first
        :meth:`init` records the owning Agent (parent runs before inherited
        subagents); :meth:`uninit` releases only when that owner drops the
        rail.  Pass ``config`` whenever the rail is first created with a real
        policy; omit it only in tests that stub the manager.
        """
        super().__init__(tool_names=tool_names)
        if permission_key is not None and (not isinstance(permission_key, str) or not permission_key.strip()):
            raise ValueError("permission_key must be a non-empty string")
        self._host = host or ToolPermissionHost()
        self._key = permission_key if permission_key is not None else DEFAULT_KEY
        self._registration_released = False
        self._owner_ref: weakref.ref[Any] | None = None
        # Local mirror of the last published policy (incl. ``runtime``); hosts and
        # Flash fingerprint / suspend paths still read ``_static_config``.
        self._static_config: dict[str, Any] = {}
        self._published_snapshot: dict[str, Any] | None = None
        # Resolved targets of the paths in the published config (see _path_targets)
        self._published_path_targets: tuple[str, ...] = ()
        if config is not None:
            self.update_config(config)
        logger.info(
            "[PermissionEngine] permission.rail.init intercept=all_tools optional_tool_tags=%s key=%s registered=%s",
            sorted(self._tool_names),
            self._key,
            config is not None,
        )

    @property
    def permission_key(self) -> str:
        """The key of the permission config this rail decides with."""
        return self._key

    @property
    def enabled(self) -> bool:
        """Whether the published policy currently enables permission checks."""
        return bool(self._static_config.get("enabled", False))

    def update_config(
        self,
        config: PermissionsSection | dict[str, Any],
        tool_names: Optional[Iterable[str]] = None,
    ) -> None:
        """Publish ``config`` under this rail's key (create or replace).

        Preserves a previously published ``runtime`` section when the incoming
        dict omits it (HITL persist / yaml snapshots often lack runtime fields).
        """
        if not isinstance(config, dict):
            raise TypeError("config must be a dict")
        merged = dict(config)
        if "runtime" not in merged:
            existing_runtime = self._static_config.get("runtime")
            if existing_runtime is None:
                try:
                    existing_runtime = get_permission_manager().get_config(self._key).get(
                        "runtime"
                    )
                except KeyError:
                    existing_runtime = None
            if existing_runtime is not None:
                merged["runtime"] = deepcopy(existing_runtime)
        # Hot patches (trusted_dirs / workspace_root) and sparse YAML snapshots
        # often omit these keys. Missing shell_allowlist re-enables default-30;
        # dropping host_guard disables HostGuard; dropping always_on_components
        # silently removes the disabled-mode guard floor (the engine then allows
        # everything while ``enabled`` is false — hosts depend on this key being
        # preserved, do NOT remove it from keep_keys). Preserve from publish.
        for keep_key in (
            "shell_allowlist",
            "host_guard",
            "package_builtin_rules",
            "always_on_components",
        ):
            if keep_key in merged:
                continue
            existing_val = self._static_config.get(keep_key, _MISSING)
            if existing_val is _MISSING:
                try:
                    existing_val = get_permission_manager().get_config(self._key).get(
                        keep_key, _MISSING
                    )
                except KeyError:
                    existing_val = _MISSING
            if existing_val is not _MISSING:
                merged[keep_key] = deepcopy(existing_val)
        new_tool_names = (
            {str(x).strip() for x in tool_names if str(x).strip()}
            if tool_names is not None
            else None
        )
        path_targets = _path_targets(merged)
        if self._publish_unchanged(merged, new_tool_names, path_targets):
            logger.debug(
                "[PermissionEngine] permission.rail.config_unchanged key=%s",
                self._key,
            )
            return
        get_permission_manager().update_config(merged, self._key)
        self._static_config = deepcopy(merged)
        self._registration_released = False
        self._published_snapshot = self._registered_snapshot()
        self._published_path_targets = path_targets
        if new_tool_names is not None:
            self._tool_names = new_tool_names
        logger.info(
            "[PermissionEngine] permission.rail.config_updated intercept=all_tools "
            "optional_tool_tags=%s key=%s",
            sorted(self._tool_names),
            self._key,
        )

    def set_trusted_dirs(self, trusted_dirs: Optional[Iterable[Any]]) -> None:
        """Per-request hot update of trusted directories via ``runtime.trusted_dirs``.

        Hosts (e.g. JiuWenSwarm adapter) call this when ``trusted_dirs`` arrives
        with each request so file_guard treats these subtrees as trusted.
        ``None``/empty clears the list.
        """
        normalized: list[str] = []
        if trusted_dirs:
            for d in trusted_dirs:
                if not d:
                    continue
                try:
                    normalized.append(str(Path(str(d)).expanduser().resolve(strict=False)))
                except (OSError, RuntimeError):
                    continue
        cfg = self._config_for_runtime_patch()
        runtime = dict(cfg.get("runtime") or {})
        runtime["trusted_dirs"] = normalized
        cfg["runtime"] = runtime
        self.update_config(cfg)
        logger.info(
            "[PermissionEngine] permission.rail.trusted_dirs_updated count=%d key=%s",
            len(normalized),
            self._key,
        )

    def set_workspace_root(self, workspace: Any | None) -> None:
        """Bind ``runtime.workspace_root`` for file_guard (Agent workspace sync)."""
        cfg = self._config_for_runtime_patch()
        runtime = dict(cfg.get("runtime") or {})
        if workspace is None:
            runtime.pop("workspace_root", None)
        else:
            runtime["workspace_root"] = str(Path(workspace))
        cfg["runtime"] = runtime
        self.update_config(cfg)

    def _registered_snapshot(self) -> dict[str, Any] | None:
        try:
            return deepcopy(dict(get_permission_manager().get_config(self._key)))
        except KeyError:
            return None

    def _publish_unchanged(
        self,
        merged: dict[str, Any],
        tool_names: Optional[set[str]],
        path_targets: tuple[str, ...],
    ) -> bool:
        if self._registration_released or self._published_snapshot is None:
            return False
        if merged != self._static_config:
            return False
        if path_targets != self._published_path_targets:
            return False
        if tool_names is not None and tool_names != self._tool_names:
            return False
        try:
            return get_permission_manager().get_config(self._key) == self._published_snapshot
        except KeyError:
            return False

    def _config_for_runtime_patch(self) -> dict[str, Any]:
        """Baseline dict for runtime-only patches (trusted_dirs / workspace_root)."""
        if self._static_config:
            return deepcopy(self._static_config)
        try:
            return self._registered_config()
        except KeyError:
            return {}

    def init(self, agent: Any) -> None:
        """Bind the owning Agent on first call; later shared inits are ignored."""
        if self._owner_ref is not None or getattr(self, "_owner_fallback", None) is not None:
            return
        if agent is None:
            return
        try:
            self._owner_ref = weakref.ref(agent)
        except TypeError:
            # Non-weakrefable owner: strong ref so identity checks still work.
            self._owner_fallback = agent
        logger.debug(
            "[PermissionEngine] permission.rail.owner_bound key=%s owner=%s",
            self._key,
            type(agent).__name__,
        )

    def uninit(self, agent: Any) -> None:
        """Release only when the owning Agent drops this rail."""
        owner = self._owner()
        if owner is not None and agent is not owner:
            logger.debug(
                "[PermissionEngine] permission.rail.uninit_ignored key=%s reason=not_owner",
                self._key,
            )
            return
        self._release_registration()

    def _owner(self) -> Any | None:
        fallback = getattr(self, "_owner_fallback", None)
        if fallback is not None:
            return fallback
        if self._owner_ref is None:
            return None
        return self._owner_ref()

    def _release_registration(self) -> None:
        if self._registration_released:
            return
        self._registration_released = True
        self._published_snapshot = None
        manager = get_permission_manager()
        if self._key == DEFAULT_KEY:
            # ``default`` cannot be removed; clear it to an empty policy instead.
            manager.update_config({}, self._key)
            logger.info(
                "[PermissionEngine] permission.rail.released key=%s mode=reset_default",
                self._key,
            )
            return
        removed = manager.remove_config(self._key)
        logger.info(
            "[PermissionEngine] permission.rail.released key=%s removed=%s",
            self._key,
            removed,
        )

    async def _check_tool_permission(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        ctx: AgentCallbackContext,
    ) -> PermissionResult:
        """Decide via the manager using only the selected published key."""
        from openjiuwen.harness.security.permission_checks import check_tool_permission

        return await check_tool_permission(tool_name, tool_args, self.permission_key_for(ctx))

    def permission_key_for(self, ctx: AgentCallbackContext) -> str:
        """Select a published key; hosts may override routing without reading configs."""
        return self._key

    def permission_baseline_key_for(self, ctx: AgentCallbackContext) -> str:
        """Default host selector when a rail has no derived session policies."""
        return self._key

    def projection_config_for(self, ctx: AgentCallbackContext) -> dict[str, Any]:
        """Return the published local mirror for host routing/projection metadata."""
        return deepcopy(self._static_config)

    def permission_persist_context(self, ctx: AgentCallbackContext):
        """Hosts may bind trusted write identity without changing decision calls."""
        from contextlib import nullcontext

        return nullcontext()

    def outbound_checks_enabled(self, ctx: AgentCallbackContext) -> bool:
        return self.enabled and bool(self._static_config.get("net_guard", {}).get("enabled", False))

    def _normalize_tool_name(self, tool_name: str) -> str:
        """Normalize tool name using aliases.

        Maps tool names from openjiuwen.harness.tools to mcp_* names used in config.
        """
        return TOOL_NAME_ALIASES.get(tool_name, tool_name)

    def _get_auto_confirm_key(self, tool_call: ToolCall) -> str:
        """Generate a conservative session auto-confirm key for the tool call."""
        return compute_auto_confirm_key(tool_call)

    @staticmethod
    def build_shell_auto_confirm_key(tool_name: str, command: str) -> str:
        """Session auto-confirm key for shell tools: single leaf only.

        Uses shield ``parse_shell_for_permission``; remember when split is
        ``ok`` and there is exactly one non-empty leaf.
        """
        text = (command or "").strip()
        if not text:
            return ""

        shell_ast_result = parse_shell_for_permission(text)
        if shell_ast_result.kind != "ok":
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
    ) -> bool:
        """Whether to store auto-confirm in session state.

        Session auto-confirm is stored when:
        - ``approved`` and ``auto_confirm`` are both True (user wants to remember)
        - A valid session and auto_confirm_key exist
        - The rule has NOT already been persisted to disk (persisted rules are
          loaded by PermissionEngine at session start, so no need for session-level
          duplication)

        ``persist_allow`` is a separate decision: when True, the allow rule is also
        written to disk (via ``_persist_allow_always``); when False, only the
        session-level auto_confirm is stored.
        """
        return bool(approved and auto_confirm and session is not None and auto_confirm_key and not persisted)

    @staticmethod
    def _warnings_key(tool_call: Optional[ToolCall]) -> str:
        """Per-call key; tool callback contexts may share ``extra`` with siblings."""
        call_id = getattr(tool_call, "id", "") or ""
        return f"{_PERMISSION_WARNINGS_PREFIX}{call_id}"

    @classmethod
    def _remember_warnings(
        cls,
        ctx: AgentCallbackContext,
        tool_call: Optional[ToolCall],
        warnings: Iterable[str] | None,
    ) -> None:
        """Keep informational warnings for ``after_tool_call``; never gate a call."""
        items = tuple(str(warning) for warning in (warnings or ()) if warning)
        extra = getattr(ctx, "extra", None)
        if items and isinstance(extra, dict):
            extra[cls._warnings_key(tool_call)] = items

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Prepend permission warnings (e.g. destructive command) to tool output."""
        try:
            extra = getattr(ctx, "extra", None)
            inputs = getattr(ctx, "inputs", None)
            if not isinstance(extra, dict) or inputs is None:
                return
            warnings = extra.pop(
                self._warnings_key(getattr(inputs, "tool_call", None)), None
            )
            text = "\n".join(str(warning) for warning in (warnings or ()) if warning)
            if not text:
                return
            message = getattr(inputs, "tool_msg", None)
            content = getattr(message, "content", None)
            if isinstance(content, str):
                message.content = f"{text}\n{content}" if content else text
            data = getattr(getattr(inputs, "tool_result", None), "data", None)
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                data["content"] = f"{text}\n{data['content']}" if data["content"] else text
        except Exception:  # noqa: BLE001 — warnings are advisory; never fail a tool call
            logger.debug(
                "[PermissionEngine] permission.warnings.apply_failed", exc_info=True
            )

    @fail_closed_permission_callback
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

        decision = await self.resolve_interrupt(
            ctx=ctx,
            tool_call=tool_call,
            user_input=user_input,
            auto_confirm_config=auto_confirm_config,
        )
        ctx.extra["_interrupt_decision"] = decision
        self._apply_decision(ctx, tool_call, tool_name, decision)
        from openjiuwen.core.common.security.outbound import OUTBOUND_PERMISSION_KEY

        # Tool callback contexts can share extra with siblings. Never leak a
        # selected key into another concurrent call or into an unguarded tool.
        ctx.extra = dict(ctx.extra)
        ctx.extra.pop(OUTBOUND_PERMISSION_KEY, None)
        if self.outbound_checks_enabled(ctx):
            ctx.extra[OUTBOUND_PERMISSION_KEY] = self.permission_key_for(ctx)

    def _registered_config(self) -> dict[str, Any]:
        """Deep copy of the config registered under this rail's key."""
        return deepcopy(dict(get_permission_manager().get_config(self._key)))

    def _persist_allow_always(
        self,
        normalized_name: str,
        tool_args: dict,
        ask_accesses: list[tuple[str, str]] | None = None,
    ) -> bool:
        """工具级「始终允许」与 file_guard 路径白名单：先合并磁盘，再写盘。"""
        from openjiuwen.harness.security.patterns import merge_file_guard_access_allows

        # Read from on-disk snapshot first (via host callback) so that
        # entries the user already deleted from config.yaml are NOT
        # restored.  Fall back to the registered config only when the snapshot
        # is unavailable.
        base_cfg: PermissionsSection | None = None
        if self._host.get_permissions_snapshot is not None:
            try:
                snap = self._host.get_permissions_snapshot()
                if isinstance(snap, dict):
                    base_cfg = cast(PermissionsSection, snap)
            except Exception:
                logger.debug(
                    "[PermissionEngine] permission.persist.snapshot_failed",
                    exc_info=True,
                )
        if base_cfg is None:
            base_cfg = cast(PermissionsSection, self._registered_config())

        cfg, ok_tool = merge_permission_allow_rule_into_permissions(
            base_cfg, normalized_name, tool_args
        )
        accesses = list(ask_accesses or ())
        ok_ext = False
        if accesses:
            cfg, ok_ext = merge_file_guard_access_allows(cfg, accesses)
        if not ok_tool and not ok_ext:
            return False

        # 1B: whoever persists also refreshes the manager.  Host callback must
        # call ``rail.update_config`` itself on success; the built-in yaml path
        # is persisted by this rail, so we publish here after a successful write.
        if self._host.persist_allow_rule is not None:
            try:
                persisted = bool(
                    self._host.persist_allow_rule(cast(dict[str, Any], cfg))
                )
            except Exception:
                logger.warning(
                    "[PermissionEngine] permission.persist.host_failed",
                    exc_info=True,
                )
                persisted = False
        else:
            persisted = bool(
                write_permissions_section_to_agent_config_yaml(
                    self._host.permission_yaml_path,
                    cfg,
                )
            )
            if persisted:
                self._publish_persisted(cast(dict[str, Any], cfg))
        return persisted

    def _publish_persisted(self, cfg: dict[str, Any]) -> None:
        """Publish persisted cfg under this rail's key (keeps ``runtime`` via update_config)."""
        merged = dict(cfg)
        runtime = self._static_config.get("runtime")
        if runtime is not None and "runtime" not in merged:
            merged["runtime"] = deepcopy(runtime)
        self.update_config(merged)

    async def resolve_interrupt(
        self,
        ctx: AgentCallbackContext,
        tool_call: Optional[ToolCall],
        user_input: Optional[Any],
        auto_confirm_config: Optional[dict] = None,
    ):
        tool_name = tool_call.name if tool_call is not None else ""
        normalized_name = self._normalize_tool_name(tool_name)
        tool_args = self.parse_tool_args(tool_call)
        auto_confirm_key = self._get_auto_confirm_key(tool_call)

        logger.info(
            "[PermissionEngine] permission.rail.resolve tool=%s normalized=%s "
            "tool_args=%s auto_confirm_key=%s user_input_type=%s",
            tool_name, normalized_name, tool_args, auto_confirm_key,
            type(user_input).__name__ if user_input else None
        )

        if self._host.permission_scene_hook is not None:
            try:
                scene_out = await self._host.permission_scene_hook(
                    PermissionSceneHookInput(
                        ctx=ctx,
                        tool_call=tool_call,
                        user_input=user_input,
                        normalized_tool_name=normalized_name,
                        tool_args=tool_args,
                        permission_key=self.permission_key_for(ctx),
                    ),
                )
            except Exception:
                logger.warning(
                    "[PermissionEngine] permission.scene_hook.failed",
                    exc_info=True,
                )
                from openjiuwen.core.runner.callback.errors import AbortError

                raise AbortError("Permission scene validation failed; tool execution stopped") from None
            if scene_out is not None:
                if scene_out[0] == "approve":
                    return self.approve()
                if scene_out[0] == "reject":
                    msg = scene_out[1] if len(scene_out) > 1 else "[PERMISSION_DENIED]"
                    return self.reject(tool_result=msg)

        if user_input is None:
            logger.info(
                "[PermissionEngine] permission.rail.first_check tool=%s normalized=%s",
                tool_name, normalized_name
            )
            checks_active = self._host.tool_permission_checks_active
            if checks_active is not None and not checks_active():
                return self.approve()
            try:
                result = await self._check_tool_permission(
                    normalized_name,
                    tool_args,
                    ctx,
                )
            except Exception:
                logger.error(
                    "[PermissionEngine] permission.rail.check_failed tool=%s normalized=%s key=%s",
                    tool_name,
                    normalized_name,
                    self._key,
                )
                raise

            self._remember_warnings(ctx, tool_call, result.warnings)

            # 无论 allow / ask / deny，先落一条对称的裁决日志（进 permissions.log）。
            decision_text = (
                "allow"
                if result.permission == PermissionLevel.ALLOW
                else "deny"
                if result.permission == PermissionLevel.DENY
                else "ask"
            )
            _result_log = (
                logger.warning if result.permission == PermissionLevel.DENY else logger.info
            )
            _result_log(
                "[PermissionEngine] permission.rail.result tool=%s decision=%s "
                "matched_rule=%s key=%s",
                tool_name,
                decision_text,
                result.matched_rule,
                self._key,
            )

            if result.permission == PermissionLevel.ALLOW:
                return self.approve()

            if result.permission == PermissionLevel.DENY:
                return self.reject(
                    tool_result=f"[PERMISSION_DENIED] {result.reason or 'Operation not allowed'}"
                )

            if self._is_auto_confirmed(auto_confirm_config, auto_confirm_key):
                logger.info(
                    "[PermissionEngine] permission.auto_confirm.hit tool=%s key=%s",
                    tool_name,
                    auto_confirm_key,
                )
                return self.approve()

            # Batch-scoped allow (P3-2 批次级授权): during resume replay of an
            # interrupted parallel batch, an identical sibling call (same tool
            # name AND same arguments) was already approved by the user
            # (allow_once) — approve this one too instead of issuing yet
            # another card. The key is an argument fingerprint, deliberately
            # NOT the session auto_confirm key: a sibling with different
            # arguments must not inherit the approval (no silent consent
            # expansion). Scoped to the replay only; a fresh batch in a later
            # iteration re-asks.
            extra = getattr(ctx, "extra", None)
            batch_allow_keys = extra.get(RESUME_BATCH_ALLOW_KEYS) if isinstance(extra, dict) else None
            if isinstance(batch_allow_keys, (set, frozenset, dict)) and batch_allow_keys:
                batch_allow_key = compute_batch_allow_key(tool_call)
                if batch_allow_key and batch_allow_key in batch_allow_keys:
                    logger.info(
                        "[PermissionEngine] permission.batch_allow.hit tool=%s key=%s",
                        tool_name,
                        batch_allow_key,
                    )
                    return self.approve()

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
                    persisted = False
                    if confirm_payload.approved and confirm_payload.auto_confirm and confirm_payload.persist_allow:
                        with self.permission_persist_context(ctx):
                            persisted = self._persist_allow_always(
                                normalized_name, tool_args, result.ask_accesses
                            )
                    logger.info(
                        "[PermissionEngine] permission.persist.result tool=%s "
                        "confirm_path=hosted persisted=%s persist_allow=%s",
                        tool_name,
                        persisted,
                        confirm_payload.persist_allow,
                    )
                    if self._should_store_auto_confirm(
                        approved=confirm_payload.approved,
                        auto_confirm=confirm_payload.auto_confirm,
                        session=ctx.session,
                        auto_confirm_key=auto_confirm_key,
                        persisted=persisted,
                    ):
                        self._store_auto_confirm(ctx, auto_confirm_key)
                    if confirm_payload.approved:
                        decision = (
                            "allow_always_persist" if confirm_payload.persist_allow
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
                    return self._reject_confirmation(confirm_payload)

            logger.info(
                "[PermissionEngine] permission.interrupt.ask tool=%s matched_rule=%s",
                tool_name,
                result.matched_rule,
            )
            message = self._build_message(tool_call, result)
            return self.interrupt(InterruptRequest(
                message=message,
                payload_schema=ConfirmPayload.to_schema(),
                metadata={APPROVAL_OWNER: HOST_PERMISSION_OWNER},
            ))

        logger.info("[PermissionEngine] permission.rail.user_response tool=%s", tool_name)
        payload = self.parse_confirm_payload(user_input)
        if payload is None:
            message = self._build_message(tool_call, PermissionResult(
                permission=PermissionLevel.ASK,
                matched_rule=None,
                reason="Invalid confirmation payload",
            ))
            return self.interrupt(InterruptRequest(
                message=message,
                payload_schema=ConfirmPayload.to_schema(),
                metadata={APPROVAL_OWNER: HOST_PERMISSION_OWNER},
            ))

        approved_result: PermissionResult | None = None
        if payload.approved:
            try:
                approved_result = await self._check_tool_permission(
                    normalized_name, tool_args, ctx
                )
            except Exception:  # noqa: BLE001 — warnings are best-effort; never block execution
                logger.warning(
                    "[PermissionEngine] permission.warnings.recheck_failed tool=%s",
                    tool_name,
                    exc_info=True,
                )
            else:
                self._remember_warnings(ctx, tool_call, approved_result.warnings)

        persisted = False
        if payload.approved and payload.auto_confirm and payload.persist_allow:
            with self.permission_persist_context(ctx):
                ask_accesses: list[tuple[str, str]] = (
                    list(approved_result.ask_accesses or ())
                    if approved_result is not None
                    else []
                )
                persisted = self._persist_allow_always(
                    normalized_name, tool_args, ask_accesses
                )
            logger.info(
                "[PermissionEngine] permission.persist.result tool=%s confirm_path=%s persisted=%s persist_allow=%s",
                tool_name,
                self._confirm_path_label(),
                persisted,
                payload.persist_allow,
            )
        elif payload.approved and payload.auto_confirm and not payload.persist_allow:
            logger.info(
                "[PermissionEngine] permission.session_only tool=%s confirm_path=%s auto_confirm_key=%s",
                tool_name,
                self._confirm_path_label(),
                auto_confirm_key,
            )

        if self._should_store_auto_confirm(
            approved=payload.approved,
            auto_confirm=payload.auto_confirm,
            session=ctx.session,
            auto_confirm_key=auto_confirm_key,
            persisted=persisted,
        ):
            self._store_auto_confirm(ctx, auto_confirm_key)

        if payload.approved:
            decision = (
                "allow_always_persist" if payload.persist_allow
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
        return self._reject_confirmation(payload)

    def _reject_confirmation(self, payload: PermissionConfirmResponse):
        """Keep the decision source separate from arbitrary display text."""
        fallback = (
            "[PERMISSION_DENIED] Permission request failed."
            if payload.system_denial else "[PERMISSION_REJECTED] User rejected the request."
        )
        decision = self.reject(tool_result=payload.feedback or fallback)
        decision.user_rejected = not payload.system_denial
        return decision

    async def execute_tool_check(
        self,
        ctx: AgentCallbackContext,
    ) -> tuple[PermissionResult, "ToolCheckOutput"]:
        """Execute the side-effect-free first check for an event CORE handler."""
        from openjiuwen.core.events.builtins.event_types.tool_check import ToolCheckOutput

        tool_call = ctx.inputs.tool_call
        tool_name = ctx.inputs.tool_name
        result = await self._check_tool_permission(
            self._normalize_tool_name(tool_name),
            self.parse_tool_args(tool_call),
            ctx,
        )
        permission = PermissionLevel(result.permission).value
        if permission not in ("allow", "ask", "deny"):
            # The public event contract has only these three decisions. An
            # undetermined host result must stay fail-closed and ask.
            permission = "ask"
        return result, ToolCheckOutput(
            decision=permission,
            reason=result.reason,
        )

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

    @staticmethod
    def parse_confirm_payload(user_input: Any) -> Optional[PermissionConfirmResponse]:
        if isinstance(user_input, PermissionConfirmResponse):
            return user_input
        if isinstance(user_input, ConfirmPayload):
            return PermissionConfirmResponse(
                approved=user_input.approved,
                system_denial=user_input.system_denial,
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
                system_denial=payload.system_denial,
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
    def _resolve_session_id(ctx: AgentCallbackContext) -> str | None:
        session = getattr(ctx, "session", None)
        if session is None:
            return None

        for attr_name in ("get_session_id", "session_id"):
            value = PermissionInterruptRail._read_session_attr_value(session, attr_name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def format_args_preview(tool_args: dict) -> str:
        try:
            return json.dumps(tool_args, ensure_ascii=False, indent=2)[:1000]
        except Exception:
            return str(tool_args)[:1000]

    def _build_message(
        self,
        tool_call: Optional[ToolCall],
        result: PermissionResult,
    ) -> str:
        tool_name = tool_call.name if tool_call else ""
        tool_args = self.parse_tool_args(tool_call)

        parts = [
            f"**工具 `{tool_name}` 需要授权才能执行**\n\n",
            "请确认是否允许该操作。\n\n",
        ]

        args_preview = self.format_args_preview(tool_args)
        if args_preview and args_preview != "{}":
            parts.append(f"参数：\n```json\n{args_preview}\n```\n")

        parts.append(f"\n匹配规则：`{result.matched_rule or 'N/A'}`")

        external_paths = getattr(result, "external_paths", None) or []
        if external_paths:
            parts.append(f"\n\n**路径：** `{', '.join(external_paths)}`")

        parts.append(self._build_always_allow_hint(tool_call))

        return "".join(parts)

    def _build_always_allow_hint(self, tool_call: Optional[ToolCall]) -> str:
        if tool_call is None:
            return ""
        
        tool_name = tool_call.name or ""
        tool_args = self.parse_tool_args(tool_call)
        auto_confirm_key = self._get_auto_confirm_key(tool_call)

        path_hint = ""
        for key in ("path", "file_path", "target_file", "file", "old_path", "new_path"):
            val = tool_args.get(key)
            if isinstance(val, str) and val.strip():
                path_hint = val.strip()
                break
        if not path_hint:
            for key, val in tool_args.items():
                if not isinstance(val, str) or not val.strip():
                    continue
                if "/" not in val and "\\" not in val:
                    continue
                path_hint = val.strip()
                break

        if tool_name in {"bash", "mcp_exec_command", "create_terminal"}:
            cmd = tool_args.get("command", tool_args.get("cmd", ""))
            shell_key = self.build_shell_auto_confirm_key(tool_name, str(cmd or ""))
            if shell_key:
                return (
                    f'\n\n> 选择「本会话内允许」可在本会话内自动放行 ``{shell_key}`` 类调用；'
                    f'选择「永久记住」可将此规则写回磁盘，所有会话均自动放行。'
                )
            if auto_confirm_key:
                return (
                    f'\n\n> 选择「本会话内允许」可在本会话内自动放行 ``{auto_confirm_key}`` 类调用。'
                )
            return ""

        if auto_confirm_key:
            path_desc = f"在 ``{path_hint}`` 下" if path_hint else ""
            return (
                f'\n\n> 选择「本会话内允许」可在本会话内自动放行 ``{tool_name}`` 类工具{path_desc}的调用；'
                f'选择「永久记住」可将此规则写回磁盘，所有会话均自动放行。'
            )
        return ""


__all__ = [
    "PermissionInterruptRail",
]
