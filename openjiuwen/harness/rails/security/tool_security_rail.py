# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""PermissionInterruptRail - tool permission guardrail using ConfirmInterruptRail.

P2-2 dev-stable 接法：判定经 ``agent_shield`` 的 ``PermissionManager``（唯一的
allow/ask/deny 决定者）。护栏持有发布 key，构造 / ``update_config`` 时把配置发布到
``get_permission_manager().update_config(cfg, key)``，``before_tool_call`` 经
``permission_checks.check_tool_permission(tool, args, key)`` 判定，``uninit`` 时
释放登记（``default`` key 为全体未指定 key 的 Agent 共享，保留发布配置不清理；
其余 key 移除）。

develop 独有能力保留：
- 会话内记住（``persist_session_allow_rule``）与 ``persist_allow=None`` 的旧宿主
  「永久记住」语义（模型契约见 ``openjiuwen.harness.security.models``）；
- shell 路径作用域：证据仍由宿主经 ``shell_path_call`` 绑定
  （``openjiuwen.harness.security.shell_path_context``，模型已换 agent_shield），
  用于 auto-confirm key 回避、blocks_remember 与「仅放行本次」提示；
- ASK 展示沿用 ask_presentation；interrupt metadata 供宿主 UI。
"""
from __future__ import annotations

import inspect
import json
import weakref
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional, cast

from agent_shield.tool_permission import get_permission_manager
from agent_shield.tool_permission.toolguard.shell_ast import parse_shell_for_permission

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.interrupt.response import InterruptKind, InterruptRequest
from openjiuwen.core.single_agent.interrupt.state import INTERRUPT_AUTO_CONFIRM_KEY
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
from openjiuwen.harness.security.permission_checks import (
    check_tool_permission,
    fail_closed_permission_callback,
)
from openjiuwen.harness.security.permission_key import DEFAULT_KEY
from openjiuwen.harness.security.shell_path_context import current_shell_path_analysis

if TYPE_CHECKING:
    from openjiuwen.core.events.builtins.event_types.tool_check import ToolCheckOutput


_MISSING = object()
_PERMISSION_WARNINGS_PREFIX = "_permission_warnings:"

TOOL_NAME_ALIASES = {
    "free_search": "mcp_free_search",
    "paid_search": "mcp_paid_search",
    "fetch_webpage": "mcp_fetch_webpage",
    "web_fetch_webpage": "mcp_fetch_webpage",
    "exec_command": "mcp_exec_command",
}


def _compute_auto_confirm_key(
    tool_call: Optional[ToolCall],
    static_config: dict[str, Any] | None = None,
) -> str:
    """Module-level implementation of the auto-confirm key computation.

    Lives outside the rail so the shared entry point below does not reach
    into ``PermissionInterruptRail`` protected members.
    """
    if tool_call is None:
        return ""

    from agent_shield.tool_permission.fileguard.tool_categories import (
        is_shell_tool,
        shell_tools_from_config,
    )

    tool_name = tool_call.name or ""
    normalized_name = TOOL_NAME_ALIASES.get(tool_name, tool_name)
    tool_args = PermissionInterruptRail.parse_tool_args(tool_call)

    if current_shell_path_analysis(normalized_name, tool_args) is not None:
        # The old command-only key cannot identify the analyzed cwd.
        return ""

    if is_shell_tool(normalized_name, shell_tools_from_config(static_config or {})):
        cmd = tool_args.get("command", tool_args.get("cmd", ""))
        return PermissionInterruptRail.build_shell_auto_confirm_key(normalized_name, str(cmd or ""))

    return tool_name


def _with_package_builtin_data(config: dict[str, Any]) -> dict[str, Any]:
    """Attach core's package builtin data to the config published to shield.

    core 持有内置权限数据（``harness/resources/builtin_rules.yaml``），判定在
    agent_shield：这里只把数据按 shield 的 config 契约附到发布副本上，不做任何
    allow / ask / deny 计算。宿主快照（``_static_config``）保持原样，避免内置
    数据回流到宿主的落盘与控制面。

    - ``rules``：包内命令规则以 ``layer="builtin"`` 置于用户规则之前；
    - ``builtin.sensitive_paths``：包内敏感路径底线，shield 端替换其内嵌兜底；
    - ``builtin.net_urls``：包内 URL 底线，shield 端替换其内嵌兜底，用户
      ``net_guard.urls`` 仍按原语义叠加（同名键可覆盖 action）。

    ``package_builtin_rules`` 关闭时不附加，shield 侧同样不再回退包内数据。
    """
    from openjiuwen.harness.security.builtin_rules import (
        inline_package_command_rules,
        load_package_net_urls,
        load_package_sensitive_paths,
        package_builtin_rules_enabled,
    )

    if not package_builtin_rules_enabled(config):
        return config

    published = dict(config)
    published["rules"] = inline_package_command_rules(
        {
            "rules": config.get("rules"),
            "package_builtin_rules": config.get("package_builtin_rules"),
        }
    ).get("rules") or []

    builtin = dict(published.get("builtin")) if isinstance(published.get("builtin"), dict) else {}
    host_paths = builtin.get("sensitive_paths")
    paths = load_package_sensitive_paths()
    if isinstance(host_paths, list):
        # 宿主自带的 builtin 路径是 shield 的 override 面，保留其独有项；同路径以包内底线
        # 为准，避免宿主把包内 deny 放宽成 ask。
        package_keys = {str(entry.get("path") or "").replace("\\", "/") for entry in paths}
        host_only: list[dict[str, Any]] = []
        for item in host_paths:
            if not isinstance(item, dict):
                continue
            if str(item.get("path") or "").replace("\\", "/") in package_keys:
                # 同路径以包内底线为准，宿主项不进入发布副本。
                continue
            host_only.append(item)
        paths = [*host_only, *paths]
    builtin["sensitive_paths"] = paths
    # URL 底线走 builtin.net_urls 显式通道：shield 端用上游数据替换内嵌兜底，
    # 用户的 net_guard.urls 保持原样、由 shield 按原语义叠加，宿主 deny 语义不变。
    builtin["net_urls"] = load_package_net_urls()
    published["builtin"] = builtin
    return published


def compute_auto_confirm_key(tool_call: Optional[ToolCall]) -> str:
    """Module-level auto-confirm key computation, shared by the rail and the
    tool-interrupt handlers.

    Key semantics: bare tool name; shell-like tools use ``tool:leaf`` when the
    AST split is ``ok`` with exactly one leaf, else ``""`` (not rememberable).
    Shell tools resolved from ``categories.shell`` follow the same rule.
    """
    return _compute_auto_confirm_key(tool_call)


class PermissionInterruptRail(ConfirmInterruptRail):
    """Permission interrupt rail.

    - ALLOW: continue
    - DENY: reject
    - ASK: interrupt with ConfirmPayload schema

    对**任意**工具名执行 ``before_tool_call`` 权限判定（不再按工具名子集短路跳过）。
    可选 ``tool_names`` 仅传给基类作 :meth:`get_tools` 展示；不参与是否拦截。

    Auto-confirm is stored in session state (INTERRUPT_AUTO_CONFIRM_KEY).
    Supports fine-grained auto-confirm keys for bash commands (e.g., bash_dir, bash_rm).

    Lifecycle is Agent-scoped on this rail instance: construct (or
    :meth:`update_config`) publishes to the permission manager.  The first
    :meth:`init` records the owning Agent (parent runs before inherited
    subagents); :meth:`uninit` releases only when that owner drops the rail.
    """

    priority: int = 90
    interrupt_kind: str = InterruptKind.PERMISSION
    inherit_to_subagents = True

    def __init__(
        self,
        config: Optional[PermissionsSection | dict[str, Any]] = None,
        engine: Any = None,
        tool_names: Optional[Iterable[str]] = None,
        llm: Any = None,
        model_name: str | None = None,
        host: ToolPermissionHost | None = None,
        permission_key: str | None = None,
    ) -> None:
        """Create the rail and register ``config`` under ``permission_key``.

        ``engine`` / ``llm`` / ``model_name`` are accepted for call-site
        compatibility and ignored: the deciding engine lives behind
        ``get_permission_manager()`` and is addressed by ``permission_key``.
        """
        super().__init__(tool_names=tool_names)
        if permission_key is not None and (not isinstance(permission_key, str) or not permission_key.strip()):
            raise ValueError("permission_key must be a non-empty string")
        if engine is not None:
            # 过渡期，P4 删除：develop 调用点（jiuwenclaw）仍可能注入引擎实例；
            # 判定已改走 manager，注入值不消费。
            logger.warning(
                "[PermissionEngine] permission.rail.engine_ignored "
                "reason=manager_decision path=agent_shield"
            )
        self._host = host or ToolPermissionHost()
        self._key = permission_key if permission_key is not None else DEFAULT_KEY
        self._registration_released = False
        self._owner_ref: weakref.ref[Any] | None = None
        # Local mirror of the last published policy (incl. ``runtime``); hosts
        # fingerprint / suspend paths still read ``_static_config``.
        self._static_config: dict[str, Any] = {}
        if config is not None:
            self.update_config(config)
        logger.info(
            "[PermissionEngine] permission.rail.init intercept=all_tools optional_tool_tags=%s "
            "tools_keys=%s key=%s registered=%s",
            sorted(self._tool_names),
            list((self._static_config.get("tools") or {}).keys()),
            self._key,
            config is not None,
        )

    async def evaluate_global_policy_directly(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> tuple[PermissionLevel | None, str | None]:
        """Evaluate this rail's published global policy without starting an approval."""
        fresh = self._read_permissions_snapshot(session_id)
        if fresh is not None:
            self.update_config(fresh)
        return await get_permission_manager().evaluate_global_policy_directly(
            self._normalize_tool_name(tool_name), tool_args, key=self._key,
        )

    def _read_permissions_snapshot(self, session_id: str | None) -> dict[str, Any] | None:
        hook = self._host.get_permissions_snapshot
        if hook is None:
            return None
        snapshot = self._invoke_permissions_hook(hook, session_id=session_id)
        if not isinstance(snapshot, dict):
            raise TypeError("get_permissions_snapshot must return a dictionary")
        return snapshot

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
        # ``builtin.*`` is core-internal publish data (attached by
        # ``_with_package_builtin_data`` below). An inbound dict carrying it is
        # either a leaked published copy or misuse; stripping it here keeps
        # ``_static_config`` host-clean so persistence can never write builtin
        # data back, while the floors are still attached to the manager copy.
        merged.pop("builtin", None)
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
        # dropping host_guard / always_on_components silently removes guard
        # floors; a dropped ``enabled`` splits the gate: the published copy
        # defaults it to True inside the engine while the rail-side attribute
        # defaults to False, silently turning the outbound checks off.
        # Preserve from publish.
        for keep_key in (
            "enabled",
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
        # Direct construction skips the factory, whose setdefault used to be the
        # only place filling this default. A fresh publish without
        # ``shell_allowlist`` re-enables the shield's built-in default-30 list
        # with DENY outside it. Fill the develop-era default (``None`` =
        # component off) on this single publish path so factory and direct
        # construction stay equivalent; idempotent after the preserve loop.
        merged.setdefault("shell_allowlist", None)
        # 发布副本附带 core 的包内内置数据供 shield 计算；宿主快照保持原样。
        get_permission_manager().update_config(_with_package_builtin_data(merged), self._key)
        self._static_config = deepcopy(merged)
        self._registration_released = False
        if tool_names is not None:
            self._tool_names = {str(x).strip() for x in tool_names if str(x).strip()}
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
        from pathlib import Path as _Path

        normalized: list[str] = []
        if trusted_dirs:
            for d in trusted_dirs:
                if not d:
                    continue
                try:
                    normalized.append(
                        str(_Path(str(d)).expanduser().resolve(strict=False))
                    )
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
            from pathlib import Path as _Path

            runtime["workspace_root"] = str(_Path(workspace))
        cfg["runtime"] = runtime
        self.update_config(cfg)

    def set_skill_read_roots(self, skill_roots: Optional[Iterable[Any]]) -> None:
        """Per-key hot update of skill folders via ``runtime.skill_read_roots``.

        Hosts (e.g. JiuWenSwarm) call this with a provider's current listing so
        file_guard skips only the ``file_guard.defaults`` ask for reads that
        resolve under these folders. ``None``/empty clears the list.
        """
        normalized: list[str] = []
        if skill_roots:
            for root in skill_roots:
                if not root:
                    continue
                try:
                    normalized.append(
                        str(Path(str(root)).expanduser().resolve(strict=False))
                    )
                except (OSError, RuntimeError, ValueError):
                    continue
        cfg = self._config_for_runtime_patch()
        runtime = dict(cfg.get("runtime") or {})
        runtime["skill_read_roots"] = normalized
        cfg["runtime"] = runtime
        self.update_config(cfg)
        logger.info(
            "[PermissionEngine] permission.rail.skill_read_roots_updated count=%d key=%s",
            len(normalized),
            self._key,
        )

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
        manager = get_permission_manager()
        if self._key == DEFAULT_KEY:
            # ``default`` cannot be removed and is shared by every Agent that
            # did not pass a key: blanking it here would flip the still-running
            # Agents to "not enabled" (= ALLOW). Leave the shared config in
            # place; the process-wide default outlives individual rails.
            logger.info(
                "[PermissionEngine] permission.rail.released key=%s mode=keep_default",
                self._key,
            )
            return
        removed = manager.remove_config(self._key)
        logger.info(
            "[PermissionEngine] permission.rail.released key=%s removed=%s",
            self._key,
            removed,
        )

    def _native_access_binding(self, normalized_name: str, tool_args: dict):
        """Bind host-collected shell path evidence around one manager decision.

        Evidence is bound by the host through the ``shell_path_call`` scope
        (``openjiuwen.harness.security.shell_path_context``). When it matches
        the current invocation, file_guard judges those native accesses
        instead of statically extracting paths from the command text; without
        matching evidence the manager keeps static extraction.
        """
        from contextlib import nullcontext

        analysis = current_shell_path_analysis(normalized_name, tool_args)
        if analysis is None or not analysis.accesses:
            return nullcontext()
        from agent_shield.tool_permission.fileguard.native_context import bind_native_accesses

        return bind_native_accesses(
            [(entry.path, entry.action) for entry in analysis.accesses]
        )

    async def _check_tool_permission(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        ctx: AgentCallbackContext,
    ) -> PermissionResult:
        """Decide via the manager using only the selected published key."""
        with self._native_access_binding(self._normalize_tool_name(tool_name), tool_args):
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
        """Host outbound HTTP gate; decision always goes through the manager."""
        return self.enabled and bool(self._static_config.get("net_guard", {}).get("enabled", False))

    def _normalize_tool_name(self, tool_name: str) -> str:
        """Normalize tool name using aliases.

        Maps tool names from openjiuwen.harness.tools to mcp_* names used in config.
        """
        return TOOL_NAME_ALIASES.get(tool_name, tool_name)

    def _get_auto_confirm_key(self, tool_call: ToolCall) -> str:
        """Generate a conservative session auto-confirm key for the tool call."""
        return self._get_auto_confirm_key_static(tool_call, static_config=self._static_config)

    @classmethod
    def _get_auto_confirm_key_static(
        cls,
        tool_call: Optional[ToolCall],
        static_config: dict[str, Any] | None = None,
    ) -> str:
        """Backward-compatible classmethod hook over the module-level helper."""
        return _compute_auto_confirm_key(tool_call, static_config)

    def remember_unavailable_for_call(self, tool_call: Optional[ToolCall]) -> bool:
        """Whether no remember option (session or permanent) is available.

        A shell call only becomes single-use when it can neither persist a
        durable command override nor obtain a session auto-confirm key.
        Single-leaf commands with expansions or heredoc are not persistable
        but still keep their valid session auto-confirm key, so remember
        options remain available and hosts must not hide them.
        """
        if tool_call is None:
            return False

        from agent_shield.tool_permission.fileguard.tool_categories import (
            is_shell_tool,
            shell_tools_from_config,
        )
        from openjiuwen.harness.security.approval_rules import (
            shell_structure_is_persistable,
        )

        normalized_name = self._normalize_tool_name(tool_call.name or "")
        if not is_shell_tool(normalized_name, shell_tools_from_config(self._static_config)):
            return False
        tool_args = self.parse_tool_args(tool_call)
        command = tool_args.get("command", tool_args.get("cmd", ""))
        text = str(command or "").strip()
        if not text:
            return False
        if shell_structure_is_persistable(text):
            return False
        return not self._get_auto_confirm_key(tool_call)

    @staticmethod
    def build_shell_auto_confirm_key(tool_name: str, command: str) -> str:
        """Session auto-confirm key for shell tools: single leaf only.

        Uses the shield AST split; remember only when the split is ``ok`` and
        there is exactly one non-empty leaf.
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
        wants_remember = approved and auto_confirm
        has_session_key = session is not None and bool(auto_confirm_key)
        if not (wants_remember and has_session_key):
            return False
        if permanent and persisted:
            return False
        return True

    def _complete_approval(
        self,
        ctx: AgentCallbackContext,
        payload: PermissionConfirmResponse,
        auto_confirm_key: str,
        *,
        persisted: bool,
    ) -> str:
        """Store any eligible session key and report the effective approval."""
        permanent = payload.wants_permanent_persist()
        stored = self._should_store_auto_confirm(
            approved=payload.approved,
            auto_confirm=payload.auto_confirm,
            session=ctx.session,
            auto_confirm_key=auto_confirm_key,
            persisted=persisted,
            permanent=permanent,
        )
        if stored:
            self._store_auto_confirm(ctx, auto_confirm_key)
        if permanent and persisted:
            return "allow_always_persist"
        if persisted or stored:
            return "allow_always_session"
        return "allow_once"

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

    def _registered_config(self) -> dict[str, Any]:
        """Deep copy of the host-side policy published under this rail's key.

        ``_static_config`` mirrors the published host policy; the package builtin
        data is attached only to the copy handed to the manager. Reading it back
        from the manager would leak builtin rules / paths / URLs into host
        persistence (``_persist_merged_allow``) and the control plane.
        """
        if self._static_config:
            return deepcopy(self._static_config)
        return deepcopy(dict(get_permission_manager().get_config(self._key)))

    def _collect_persist_accesses(
        self,
        ask_accesses: list[tuple[str, str]] | None,
    ) -> list[tuple[str, str]]:
        """Path ASK details from the deciding manager result (no second checker)."""
        return [tuple(item) for item in (ask_accesses or ())]

    def _runtime_trusted_dirs(self) -> list[Any]:
        """Per-request trusted_dirs mirror (published via ``runtime.trusted_dirs``)."""
        runtime = self._static_config.get("runtime")
        if isinstance(runtime, dict):
            return list(runtime.get("trusted_dirs") or [])
        return []

    def _collect_file_guard_persist_accesses(
        self,
        normalized_name: str,
        tool_args: dict,
        permissions_cfg: dict[str, Any] | PermissionsSection,
    ) -> list[tuple[str, str]]:
        """Path ASK details for persist-time file_guard merges.

        The deciding manager result carries ``ask_accesses`` only on the native
        projection channel; the standard-extraction path re-derives them here
        with the shield checker (same semantics as develop's persist collection).

        The checker is built from a collection-only copy that carries the
        package builtin floors (``_with_package_builtin_data`` + shield's
        ``FileGuardComponent``, i.e. the same composition as the deciding
        path) — ``_static_config`` alone has no floors, so a builtin-path ASK
        would collect no accesses and "always allow" would fall back to a
        broad tool-level allow. The copy never reaches host persistence and
        the floors still win over any persisted allow (they cannot be
        widened), so this does not weaken the gate.
        """
        from agent_shield.tool_permission.fileguard.component import FileGuardComponent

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
        try:
            collection_cfg = deepcopy(dict(permissions_cfg))
            runtime = dict(collection_cfg.get("runtime") or {})
            runtime["workspace_root"] = str(workspace)
            runtime["trusted_dirs"] = [str(item) for item in self._runtime_trusted_dirs()]
            collection_cfg["runtime"] = runtime
            component = FileGuardComponent()
            component.configure(_with_package_builtin_data(collection_cfg))
            if not component.active():
                return []
            return [tuple(item) for item in component.collect_ask_accesses(normalized_name, tool_args)]
        except Exception:
            logger.warning(
                "[PermissionEngine] permission.persist.external.check_failed",
                exc_info=True,
            )
            return []

    def _merge_persist_accesses(
        self,
        checker_accesses: list[tuple[str, str]],
        result_accesses: list[tuple[str, str]] | None,
    ) -> list[tuple[str, str]]:
        merged: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in [*checker_accesses, *(result_accesses or [])]:
            entry = (str(item[0]), str(item[1]))
            if entry not in seen:
                seen.add(entry)
                merged.append(entry)
        return merged

    def _persist_allow_always(
        self,
        normalized_name: str,
        tool_args: dict,
        ask_accesses: list[tuple[str, str]] | None = None,
        *,
        session_id: str | None = None,
    ) -> bool:
        """永久允许：merge 后走 ``persist_allow_rule``（无 Host 则写 YAML）。"""
        return self._persist_merged_allow(
            normalized_name,
            tool_args,
            ask_accesses=ask_accesses,
            persist_hook=self._host.persist_allow_rule,
            write_yaml_fallback=True,
            session_id=session_id,
        )

    def _persist_session_allow(
        self,
        normalized_name: str,
        tool_args: dict,
        ask_accesses: list[tuple[str, str]] | None = None,
        *,
        session_id: str | None = None,
    ) -> bool:
        """会话内记住：merge 后走 ``persist_session_allow_rule``（无钩子则只更新内存）。"""
        return self._persist_merged_allow(
            normalized_name,
            tool_args,
            ask_accesses=ask_accesses,
            persist_hook=self._host.persist_session_allow_rule,
            write_yaml_fallback=False,
            session_id=session_id,
        )

    def _persist_merged_allow(
        self,
        normalized_name: str,
        tool_args: dict,
        *,
        ask_accesses: list[tuple[str, str]] | None = None,
        persist_hook: Any,
        write_yaml_fallback: bool,
        session_id: str | None = None,
    ) -> bool:
        """工具级记住与 file_guard 路径白名单：先合并快照，再写盘并发布。

        引擎删除前的二次 tiered 预检（仅当前判定为 ASK 才落规则）随引擎退场：
        agent_shield 的判定入口全部为 async，本同步路径无法原地复用。persist
        仅在 :meth:`resolve_interrupt` 的 ASK 恢复分支被触发，DENY 命令没有
        「记住」入口，判定层单层保障覆盖同一风险（F_20261204_1005 续篇登记）。
        """
        from openjiuwen.harness.security.patterns import merge_file_guard_access_allows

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
            base_cfg = cast(PermissionsSection, self._registered_config())

        cfg, ok_tool = merge_permission_allow_rule_into_permissions(
            base_cfg, normalized_name, tool_args
        )
        accesses = self._merge_persist_accesses(
            self._collect_file_guard_persist_accesses(normalized_name, tool_args, cfg),
            ask_accesses,
        )
        analysis = current_shell_path_analysis(normalized_name, tool_args)
        if analysis is not None and analysis.blocks_remember(set(accesses)):
            return False
        ok_ext = False
        if accesses:
            cfg, ok_ext = merge_file_guard_access_allows(cfg, accesses)
        if not ok_tool and not ok_ext:
            return False

        prev_cfg = self._registered_config()
        self.update_config(cfg)

        if persist_hook is not None:
            try:
                persisted = bool(
                    self._invoke_permissions_hook(
                        persist_hook,
                        cast(dict[str, Any], cfg),
                        session_id=session_id,
                    )
                )
            except Exception:
                logger.warning(
                    "[PermissionEngine] permission.persist.host_failed",
                    exc_info=True,
                )
                persisted = False
            if not persisted:
                self.update_config(prev_cfg)
            return persisted

        if not write_yaml_fallback:
            return True

        if not write_permissions_section_to_agent_config_yaml(
            self._host.permission_yaml_path,
            cfg,
        ):
            self.update_config(prev_cfg)
            return False
        return True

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
        session_id = self._resolve_session_id(ctx)
        answer_carried = self.is_carried_answer(ctx.extra, self._resolve_tool_call_id(tool_call))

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
                        engine=None,
                        answer_carried=answer_carried,
                    ),
                )
            except Exception:
                logger.warning(
                    "[PermissionEngine] permission.scene_hook.failed",
                    exc_info=True,
                )
                # The scene hook is an optional decoration surface: one failure
                # must not abort the tool call (baseline behaviour).
                scene_out = None
            if scene_out is not None:
                if scene_out[0] == "approve":
                    return self.approve()
                if scene_out[0] == "reject":
                    msg = scene_out[1] if len(scene_out) > 1 else "[PERMISSION_DENIED]"
                    return self.reject(tool_result=msg)

        if user_input is None:
            result = await self._first_permission_check(
                tool_name, normalized_name, tool_args, session_id
            )

            if result.permission == PermissionLevel.ALLOW:
                logger.info(
                    "[PermissionEngine] permission.rail.result tool=%s decision=allow matched_rule=%s key=%s",
                    tool_name,
                    result.matched_rule,
                    self._key,
                )
                return self.approve()

            if result.permission == PermissionLevel.DENY:
                logger.warning(
                    "[PermissionEngine] permission.rail.result tool=%s decision=deny matched_rule=%s key=%s",
                    tool_name,
                    result.matched_rule,
                    self._key,
                )
                return self.reject(tool_result=f"[PERMISSION_DENIED] {result.reason or 'Operation not allowed'}")

            logger.info(
                "[PermissionEngine] permission.rail.result tool=%s decision=%s matched_rule=%s key=%s",
                tool_name,
                result.permission.value,
                result.matched_rule,
                self._key,
            )

            # UNDETERMINED means this layer could not reach a conclusion — it
            # is neither a grant nor a question, so a session-scoped
            # "always allow" for the tool name must not approve it.
            if (
                result.permission != PermissionLevel.UNDETERMINED
                and self._is_auto_confirmed(auto_confirm_config, auto_confirm_key)
            ):
                logger.info(
                    "[PermissionEngine] permission.auto_confirm.hit tool=%s key=%s",
                    tool_name,
                    auto_confirm_key,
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
                    if confirm_payload.wants_permanent_persist():
                        persisted = self._persist_allow_always(
                            normalized_name, tool_args,
                            ask_accesses=self._collect_persist_accesses(result.ask_accesses),
                            session_id=session_id,
                        )
                    elif confirm_payload.wants_session_persist():
                        persisted = self._persist_session_allow(
                            normalized_name, tool_args,
                            ask_accesses=self._collect_persist_accesses(result.ask_accesses),
                            session_id=session_id,
                        )
                    logger.info(
                        "[PermissionEngine] permission.persist.result tool=%s "
                        "confirm_path=hosted persisted=%s persist_allow=%s",
                        tool_name,
                        persisted,
                        confirm_payload.persist_allow,
                    )
                    if confirm_payload.approved:
                        decision = self._complete_approval(
                            ctx, confirm_payload, auto_confirm_key, persisted=persisted,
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
            message = self._build_message(tool_call, result)
            return self.interrupt(InterruptRequest(
                message=message,
                payload_schema=ConfirmPayload.to_schema(),
                auto_confirm_key=auto_confirm_key,
                metadata=self._build_interrupt_metadata(tool_call, result),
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
                auto_confirm_key=auto_confirm_key,
                metadata=self._build_interrupt_metadata(tool_call, invalid),
            ))

        rechecked: PermissionResult | None = None
        if payload.approved:
            # A deny rule added while the call waited for this approval wins.
            current = await self._first_permission_check(tool_name, normalized_name, tool_args, session_id)
            rechecked = current
            if current.permission == PermissionLevel.DENY:
                logger.warning(
                    "[PermissionEngine] permission.rail.result tool=%s decision=deny_after_approval matched_rule=%s",
                    tool_name,
                    current.matched_rule,
                )
                return self.reject(tool_result=f"[PERMISSION_DENIED] {current.reason or 'Operation not allowed'}")
            if answer_carried:
                # Approved in an earlier resume round of this still-paused call;
                # its rules and auto-confirm were stored then.
                logger.info(
                    "[PermissionEngine] permission.user.decision tool=%s confirm_path=carried decision=allow",
                    tool_name,
                )
                return self.approve()

        persisted = False
        if payload.wants_permanent_persist():
            persisted = self._persist_allow_always(
                normalized_name, tool_args,
                ask_accesses=self._collect_persist_accesses(
                    rechecked.ask_accesses if rechecked is not None else None
                ),
                session_id=session_id,
            )
            logger.info(
                "[PermissionEngine] permission.persist.result tool=%s confirm_path=%s persisted=%s persist_allow=%s",
                tool_name,
                self._confirm_path_label(),
                persisted,
                payload.persist_allow,
            )
        elif payload.wants_session_persist():
            persisted = self._persist_session_allow(
                normalized_name, tool_args,
                ask_accesses=self._collect_persist_accesses(
                    rechecked.ask_accesses if rechecked is not None else None
                ),
                session_id=session_id,
            )
            logger.info(
                "[PermissionEngine] permission.session_persist.result tool=%s "
                "confirm_path=%s persisted=%s auto_confirm_key=%s",
                tool_name,
                self._confirm_path_label(),
                persisted,
                auto_confirm_key,
            )

        if payload.approved:
            decision = self._complete_approval(ctx, payload, auto_confirm_key, persisted=persisted)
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

    async def _first_permission_check(
        self,
        tool_name: str,
        normalized_name: str,
        tool_args: dict,
        session_id: str | None,
    ) -> PermissionResult:
        """Refresh the published config from the host snapshot, then decide via the manager."""
        logger.info(
            "[PermissionEngine] permission.rail.first_check tool=%s normalized=%s",
            tool_name, normalized_name
        )
        checks_active = self._host.tool_permission_checks_active
        if checks_active is not None and not checks_active():
            # Host-declared bypass (e.g. entry-level switch): equivalent allow.
            return PermissionResult(
                PermissionLevel.ALLOW,
                None,
                "permission_checks_inactive",
            )
        # 与磁盘上的 permissions 对齐：若仅写盘未先/未后刷新内存，此处用旧 _static_config
        # 会抹掉 approval_overrides 等；应提供 get_permissions_snapshot 或在落盘后已 update_config。
        fresh: dict | None = None
        if self._host.get_permissions_snapshot is not None:
            try:
                fresh = self._read_permissions_snapshot(session_id)
            except Exception:
                logger.debug(
                    "[PermissionEngine] permission.rail.snapshot_failed",
                    exc_info=True,
                )
        if isinstance(fresh, dict):
            self.update_config(fresh)
        try:
            with self._native_access_binding(normalized_name, tool_args):
                return await check_tool_permission(
                    normalized_name, tool_args, self._key
                )
        except Exception:
            logger.error(
                "[PermissionEngine] permission.rail.check_failed tool=%s normalized=%s key=%s",
                tool_name,
                normalized_name,
                self._key,
            )
            raise

    async def execute_tool_check(
        self,
        ctx: AgentCallbackContext,
    ) -> tuple[PermissionResult, "ToolCheckOutput"]:
        """Execute the side-effect-free first check for an event CORE handler."""
        from openjiuwen.core.events.builtins.event_types.tool_check import ToolCheckOutput

        tool_call = ctx.inputs.tool_call
        tool_name = ctx.inputs.tool_name
        result = await self._first_permission_check(
            tool_name,
            self._normalize_tool_name(tool_name),
            self.parse_tool_args(tool_call),
            self._resolve_session_id(ctx),
        )
        return result, ToolCheckOutput(
            decision=PermissionLevel(result.permission).value,
            reason=result.reason,
        )

    @staticmethod
    def apply_tool_check_output(
        result: PermissionResult | None,
        output: "ToolCheckOutput",
    ) -> PermissionResult:
        """Apply public fields locally while preserving the host's private result fields."""
        permission = PermissionLevel(output.decision)
        if result is not None and result.permission == permission and result.reason == output.reason:
            return result
        return PermissionResult(
            permission=permission,
            matched_rule=None if result is None else result.matched_rule,
            reason=output.reason,
            external_paths=None if result is None else result.external_paths,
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
                feedback=user_input.feedback,
                auto_confirm=user_input.auto_confirm,
                persist_allow=user_input.persist_allow,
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
    ) -> Any:
        """Call a host callback, forwarding session_id when the hook accepts it."""
        if session_id and PermissionInterruptRail._hook_accepts_keyword(
            hook, "session_id"
        ):
            return hook(*args, session_id=session_id)
        return hook(*args)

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

    def _build_message(
        self,
        tool_call: Optional[ToolCall],
        result: PermissionResult,
    ) -> str:
        from openjiuwen.harness.security.ask_presentation import (
            build_permission_ask_presentation,
            render_ask_presentation_message,
        )

        tool_name = tool_call.name if tool_call else ""
        tool_args = self.parse_tool_args(tool_call)
        presentation = build_permission_ask_presentation(
            tool_name, tool_args, result, permission_config=self._static_config,
        )
        hint = self._build_always_allow_hint(
            tool_call,
            ask_accesses=self._collect_file_guard_persist_accesses(
                self._normalize_tool_name(tool_call.name or ""), tool_args, self._static_config,
            ),
        )
        return render_ask_presentation_message(presentation, always_allow_hint=hint)

    def _build_interrupt_metadata(
        self,
        tool_call: Optional[ToolCall],
        result: PermissionResult,
    ) -> dict:
        from openjiuwen.harness.security.ask_presentation import build_permission_ask_presentation

        tool_name = tool_call.name if tool_call else ""
        tool_args = self.parse_tool_args(tool_call)
        presentation = build_permission_ask_presentation(
            tool_name, tool_args, result, permission_config=self._static_config,
        )
        return {
            "ask_category": presentation.category,
            "ask_title": presentation.title,
            "ask_summary": presentation.summary,
            "matched_rule": result.matched_rule or "",
            **(
                {"remember_unavailable": True}
                if self.remember_unavailable_for_call(tool_call)
                else {}
            ),
        }

    def _build_always_allow_hint(
        self,
        tool_call: Optional[ToolCall],
        ask_accesses: list[tuple[str, str]] | None = None,
    ) -> str:
        if tool_call is None:
            return ""

        from agent_shield.tool_permission.fileguard.tool_categories import (
            is_shell_tool,
            shell_tools_from_config,
        )

        tool_name = tool_call.name or ""
        normalized_name = self._normalize_tool_name(tool_name)
        tool_args = self.parse_tool_args(tool_call)
        auto_confirm_key = self._get_auto_confirm_key(tool_call)

        if is_shell_tool(normalized_name, shell_tools_from_config(self._static_config)):
            if auto_confirm_key:
                return (
                    f'\n\n> 选择「会话内记住」可在本会话内自动放行 ``{auto_confirm_key}`` 类调用；'
                    f'选择「永久记住」可将此规则写回磁盘，所有会话均自动放行。'
                )

            analysis = current_shell_path_analysis(normalized_name, tool_args)
            if analysis is not None and analysis.blocks_remember(set(ask_accesses or ())):
                return '\n\n> 当前 Shell 路径证据不支持记住规则，确认后仅放行本次。'
            return ""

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

        if auto_confirm_key:
            path_desc = f"在 ``{path_hint}`` 下" if path_hint else ""
            return (
                f'\n\n> 选择「会话内记住」可在本会话内自动放行 ``{tool_name}`` 类工具{path_desc}的调用；'
                f'选择「永久记住」可将此规则写回磁盘，所有会话均自动放行。'
            )
        return ""


__all__ = [
    "PermissionInterruptRail",
]
