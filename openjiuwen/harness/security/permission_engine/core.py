# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""权限引擎 - 核心权限控制模块.

职责:
  1. 加载 / 热更新 permissions 配置
  2. 评估工具调用权限 (allow / ask / deny)

审批流程由 rail 处理，引擎本身只负责权限判定。

判定管线::

    result_A = evaluate_tiered_policy(...)          # 工具权限（始终）
    result_B = FileGuardChecker.evaluate(...)       # 路径防护（file_guard.enabled）
    result_C = NetGuardChecker.evaluate(...)        # 网络防护（net_guard.enabled）
    return strictest(result_A, result_B, result_C)

旧宿主（未 compose）传入的 raw YAML 在 ingest 时补包内命令规则 / 敏感路径 / net_urls；
判定函数本身不 load YAML。
"""
from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, cast

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.security.permission_engine.delguard.deletion_guard import (
    DeletionGuard,
    build_deletion_guard,
)
from openjiuwen.harness.security.permission_engine.fileguard.file_guard import (
    FileGuardAction,
    FileGuardChecker,
    build_file_guard_checker,
)
from openjiuwen.harness.security.permission_engine.fileguard.git_control_plane import (
    GIT_CONTROL_PLANE_RULE,
    GitControlPlaneGuard,
)
from openjiuwen.harness.security.permission_engine.fileguard.immutable_control_plane import (
    ImmutableControlPlaneGuard,
)
from openjiuwen.harness.security.permission_engine.fileguard.sensitive_paths import (
    merge_package_sensitive_paths,
)
from openjiuwen.harness.security.permission_engine.host import ToolPermissionHost
from openjiuwen.harness.security.permission_engine.match_trace import record_match, traced_permission
from openjiuwen.harness.security.permission_engine.models import (
    PermissionLevel,
    PermissionMatch,
    PermissionResult,
    PermissionsSection,
)
from openjiuwen.harness.security.permission_engine.netguard.net_guard import (
    NetGuardChecker,
    build_net_guard_checker,
)
from openjiuwen.harness.security.permission_engine.netguard.net_urls import (
    _has_package_net_urls,
    merge_package_net_urls,
)
from openjiuwen.harness.security.permission_engine.policy_sources import (
    SOURCE_BUILTIN,
    SOURCE_USER,
    SOURCE_USER_GROUP,
    validate_source_order,
)
from openjiuwen.harness.security.permission_engine.toolguard.builtin_rules import (
    inline_package_command_rules,
    package_builtin_rules_enabled,
    shell_builtin_rules_enabled,
)
from openjiuwen.harness.security.permission_engine.toolguard.tool_policy import (
    evaluate_tiered_policy,
    matched_rule_uses_approval_override,
    maybe_escalate_shell_operators,
    strict_tool_command_merge_enabled,
    strictest as tiered_policy_strictest,
)

from openjiuwen.harness.security.permission_engine.toolguard.workspace_delete import (
    LocalDeleteExecution,
    scoped_delete_policy,
    validate_delete_metadata,
    workspace_delete_targets,
)

if TYPE_CHECKING:
    from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail

logger = logging.getLogger(__name__)
COMPOSITION_SCHEMA_VERSION = 1
# The legacy marker stays at 1 for older hosts that compare it for equality.
SUPPORTED_COMPOSITION_SCHEMA_VERSIONS = (1, 2)


def _has_builtin_layer(items: Any) -> bool:
    if not isinstance(items, list):
        return False
    return any(isinstance(item, dict) and item.get("layer") == SOURCE_BUILTIN for item in items)


# Old swarm product YAML often has severity without action. Map like
# permission_mode=normal: LOW/MEDIUM→allow, HIGH/CRITICAL→ask.
_LEGACY_SEVERITY_TO_ACTION = {
    "LOW": "allow",
    "MEDIUM": "allow",
    "HIGH": "ask",
    "CRITICAL": "ask",
}


def _fill_legacy_host_rule_actions(cfg: dict[str, Any]) -> dict[str, Any]:
    rules = cfg.get("rules")
    if not isinstance(rules, list):
        return cfg
    filled: list[Any] = []
    for rule in rules:
        if not isinstance(rule, dict):
            filled.append(rule)
            continue
        item = dict(rule)
        action = item.get("action")
        if isinstance(action, str) and action.strip():
            filled.append(item)
            continue
        sev = str(item.get("severity") or "").strip().upper()
        mapped = _LEGACY_SEVERITY_TO_ACTION.get(sev)
        if mapped:
            item["action"] = mapped
        filled.append(item)
    cfg["rules"] = filled
    return cfg


def _unlayered_restriction_ids(rules: Any) -> list[Any]:
    """Return ASK/DENY rule ids that a composed snapshot left without a source layer."""
    if not isinstance(rules, list):
        return []
    missing = []
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("layer") is not None:
            continue
        action = str(rule.get("action") or "").strip().lower()
        if action in {"ask", "deny"}:
            missing.append(rule.get("id"))
    return missing


def prepare_permissions_for_engine(
    config: PermissionsSection | dict[str, Any] | None,
) -> dict[str, Any]:
    """Fill package policy when the host still passes raw Global YAML.

    New swarm compose already inlines ``layer: builtin`` rules/paths; skip those.
    Host may set ``package_builtin_rules: false`` to skip the package floor.
    ``evaluate_tiered_policy`` does not load YAML — only this ingest path does.
    """
    cfg: dict[str, Any] = cast(dict[str, Any], config or {})
    if not isinstance(cfg, dict):
        cfg = {}

    composition = cfg.get("composition")
    if composition is not None:
        if (
            not isinstance(composition, dict)
            or type(composition.get("schema_version")) is not int  # pylint: disable=unidiomatic-typecheck
            or composition["schema_version"] not in SUPPORTED_COMPOSITION_SCHEMA_VERSIONS
        ):
            raise ValueError("unsupported permissions.composition schema_version")
        version = composition["schema_version"]
        order = validate_source_order(composition.get("source_order"), schema_version=version)
        if "workspace_layer" in composition and (
            version != 2 or composition["workspace_layer"] not in (SOURCE_USER, SOURCE_USER_GROUP)
        ):
            raise ValueError("invalid permissions.composition workspace_layer")
        validate_delete_metadata(cfg)
        # The composed snapshot already contains selected package rules.
        prepared = _fill_legacy_host_rule_actions(deepcopy(cfg))
        from openjiuwen.core.common.logging import logger as diagnostic_logger

        unlayered = _unlayered_restriction_ids(prepared.get("rules"))
        if unlayered:
            diagnostic_logger.warning(
                "[PermissionEngine] permission.composition.unlayered_restrictions "
                "rule_ids=%s source_order=%s; composed rules require their source layer",
                unlayered, order,
            )
        if SOURCE_USER not in order:
            prepared["approval_overrides"] = []
        return prepared

    if not shell_builtin_rules_enabled(cfg):
        cfg = inline_package_command_rules(cfg)

    if not package_builtin_rules_enabled(cfg):
        logger.info("[PermissionEngine] permission.builtin_rules.skip_package_builtin_rules")
        return _fill_legacy_host_rule_actions(cfg)

    if not _has_builtin_layer(cfg.get("rules")):
        logger.info("[PermissionEngine] permission.builtin_rules.legacy_host.inline_command_rules")
        cfg = inline_package_command_rules(cfg)

    fg = cfg.get("file_guard")
    if isinstance(fg, dict) and fg.get("enabled") and not _has_builtin_layer(fg.get("paths")):
        logger.info("[PermissionEngine] permission.builtin_rules.legacy_host.merge_sensitive_paths")
        cfg = merge_package_sensitive_paths(cfg)

    ng = cfg.get("net_guard")
    if isinstance(ng, dict) and ng.get("enabled") and not _has_package_net_urls(ng.get("urls")):
        logger.info("[PermissionEngine] permission.builtin_rules.legacy_host.merge_net_urls")
        cfg = merge_package_net_urls(cfg)
    cfg = _fill_legacy_host_rule_actions(cfg)
    return cfg


class PermissionEngine:
    """权限引擎 - 负责加载配置、评估权限."""

    def __init__(
        self,
        config: PermissionsSection | dict[str, Any] | None = None,
        llm: Any = None,
        model_name: str | None = None,
        workspace_root: Path | None = None,
        trusted_dirs: list[Path] | None = None,
        immutable_control_roots: list[Path] | None = None,
        soft_delete_enabled: Any = None,
    ):
        # 运行时为可变 dict；TypedDict 仅作入参形状说明
        self.config: dict[str, Any] = prepare_permissions_for_engine(config)
        self._enabled = self.config.get("enabled", True)
        self._permission_checks_active: Callable[[], bool] | None = None
        self._llm = llm
        self._model_name = model_name
        self._workspace_root = workspace_root
        self._trusted_dirs = trusted_dirs or []
        self._immutable_control_roots = immutable_control_roots or []
        self._soft_delete_enabled_provider: Any = soft_delete_enabled
        self._immutable_control_guard = ImmutableControlPlaneGuard(
            self._immutable_control_roots,
            workspace_root=self._workspace_root,
            permission_config=self.config,
        )
        # Host-independent floor: neither enabled/full-access nor a YAML flag
        # can unload it. Construction errors abort the protected engine.
        self._git_control_plane_guard = GitControlPlaneGuard(
            self.config,
            workspace_root=self._workspace_root,
        )
        self._file_guard: FileGuardChecker | None = build_file_guard_checker(
            self.config,
            workspace_root=self._workspace_root,
            trusted_dirs=self._trusted_dirs,
        )
        self._net_guard: NetGuardChecker | None = build_net_guard_checker(self.config)
        self._deletion_guard: DeletionGuard | None = build_deletion_guard(
            self.config,
            soft_delete_enabled=soft_delete_enabled,
            workspace_root=str(workspace_root) if workspace_root is not None else None,
        )

    def _immutable_control_active(self) -> bool:
        """Control-plane writes follow the master switch, not ``file_guard``.

        An explicit boolean ``immutable_control_enabled`` wins so a host can
        keep ordinary checks on while this guard is off. A missing flag
        follows ``permissions.enabled``.
        """
        flag = self.config.get("immutable_control_enabled")
        if isinstance(flag, bool):
            return flag
        return bool(self._enabled)

    # ---------- 配置 ----------

    def _rebuild_file_guard(self) -> None:
        self._immutable_control_guard = ImmutableControlPlaneGuard(
            self._immutable_control_roots,
            workspace_root=self._workspace_root,
            permission_config=self.config,
        )
        self._git_control_plane_guard = GitControlPlaneGuard(
            self.config,
            workspace_root=self._workspace_root,
        )
        self._file_guard = build_file_guard_checker(
            self.config,
            workspace_root=self._workspace_root,
            trusted_dirs=self._trusted_dirs,
        )
        self._net_guard = build_net_guard_checker(self.config)
        self._deletion_guard = build_deletion_guard(
            self.config,
            soft_delete_enabled=self._soft_delete_enabled_provider,
            workspace_root=str(self._workspace_root) if self._workspace_root is not None else None,
        )

    def update_config(
        self,
        config: PermissionsSection | dict[str, Any],
        *,
        soft_delete_enabled: Any = None,
    ) -> None:
        """热更新配置。``soft_delete_enabled`` 为布尔或可调用对象时替换批量删除开关。"""
        self.config = prepare_permissions_for_engine(config)
        self._enabled = self.config.get("enabled", True)
        if soft_delete_enabled is not None:
            self._soft_delete_enabled_provider = soft_delete_enabled
        self._rebuild_file_guard()

    def evaluation_snapshot(self) -> PermissionEngine:
        """Return an isolated policy view for a call that may await host hooks."""
        engine = PermissionEngine(
            config=deepcopy(self.config),
            llm=self._llm,
            model_name=self._model_name,
            workspace_root=self._workspace_root,
            trusted_dirs=list(self._trusted_dirs),
            immutable_control_roots=list(self._immutable_control_roots),
            soft_delete_enabled=self._soft_delete_enabled_provider,
        )
        engine.set_permission_checks_active(self._permission_checks_active)
        return engine

    def update_trusted_dirs(self, trusted_dirs: list[Path]) -> None:
        """更新受信任目录列表."""
        self._trusted_dirs = trusted_dirs
        self._rebuild_file_guard()

    def update_workspace_root(self, workspace_root: Path | None) -> None:
        """Bind a runtime root, or clear an unavailable root and its old grants."""
        root = Path(workspace_root).resolve() if workspace_root is not None else None
        if root != self._workspace_root:
            self._workspace_root = root
            self._rebuild_file_guard()

    @property
    def trusted_dirs(self) -> list[Path]:
        """获取受信任目录列表."""
        return self._trusted_dirs

    @property
    def workspace_root(self) -> Path | None:
        """Return the workspace bound to this policy snapshot."""
        return self._workspace_root

    def update_llm(self, llm: Any, model_name: str | None) -> None:
        """保留接口供 PermissionInterruptRail 等热更新模型（当前不用于权限路径）。"""
        self._llm = llm
        self._model_name = model_name

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_permission_checks_active(self, fn: Callable[[], bool] | None) -> None:
        """由宿主 / :class:`PermissionInterruptRail` 注入：当前上下文是否应执行工具权限校验。"""
        self._permission_checks_active = fn

    def permission_checks_active(self) -> bool:
        """Return whether the host enables ordinary tool checks in this context."""
        return self._permission_checks_active is None or bool(self._permission_checks_active())

    @property
    def permission_checks_enabled(self) -> bool:
        """Whether ordinary resource checks are active in the current host context."""
        return bool(self._enabled and self.permission_checks_active())

    def check_tool_permission_directly(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
    ) -> tuple[PermissionLevel | None, str | None]:
        """直接检查工具权限，不受 enabled 开关与宿主「是否校验」短路影响.

        用于 owner_scopes 等需要获取原始权限级别的场景。

        Returns:
            (permission_level, matched_rule) - 权限级别可能为 None（无匹配规则）.
        """
        return self.evaluate_global_policy_directly(tool_name, tool_args)

    def _workspace_delete_targets(
        self, tool_args: dict[str, Any], execution: LocalDeleteExecution | None,
    ) -> tuple[Path, ...] | None:
        composition = self.config.get("composition") or {}
        if (
            execution is None or composition.get("schema_version") != 2
            or "workspace_delete_defaults" not in composition
        ):
            return None
        return workspace_delete_targets(
            tool_args.get("command", ""), dialect=execution.dialect,
            cwd=execution.cwd, workspace_root=self._workspace_root,
        )

    def _workspace_delete_input(
        self, tool_name: str, tool_args: dict[str, Any], execution: LocalDeleteExecution | None,
    ) -> tuple[dict[str, Any], bool, tuple[Path, ...] | None]:
        """Keep derived command input separate from the shared native snapshot."""
        targets = self._workspace_delete_targets(tool_args, execution)
        if targets and self._file_guard is not None and self._file_guard.allows_workspace_delete(targets):
            candidate = scoped_delete_policy(self.config, tool_name)
            if candidate is not None:
                return candidate, True, targets
        return self.config, False, targets

    def evaluate_global_policy_directly(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        *,
        include_external_directory: bool = True,
        workspace_delete_execution: LocalDeleteExecution | None = None,
    ) -> tuple[PermissionLevel | None, str | None]:
        """直接评估全局权限，不受 enabled 与宿主「是否校验」短路影响。

        ``include_external_directory`` 保留旧参数名；实际控制是否合并路径防护
        （FileGuard / Legacy ExternalDirectory 投影）。
        """
        if not isinstance(tool_args, dict):
            logger.warning(
                "[PermissionEngine] direct tool_args is not a dict (type=%s), using {}",
                type(tool_args).__name__,
            )
            tool_args = {}

        matched_rule: str | None = None
        policy_config, scoped_delete, targets = self._workspace_delete_input(
            tool_name, tool_args, workspace_delete_execution,
        )
        permission, matched_rule = evaluate_tiered_policy(
            policy_config, tool_name, tool_args, workspace_delete_fallback=scoped_delete,
        )
        if matched_rule == "tiered_policy:fallback(no_config)":
            permission = None
            matched_rule = None
        elif not matched_rule_uses_approval_override(matched_rule):
            permission = maybe_escalate_shell_operators(tool_name, tool_args, permission)

        if include_external_directory and self._file_guard is not None:
            exact_paths = {"literal_delete_targets": targets} if targets else {}
            path_result = self._file_guard.evaluate(tool_name, tool_args, **exact_paths)
            if path_result is not None:
                path_rule = path_result.matched_rule or "file_guard"
                if permission is None:
                    permission = path_result.permission
                    matched_rule = path_rule
                else:
                    permission = tiered_policy_strictest(permission, path_result.permission)
                    matched_rule = f"{matched_rule}|{path_rule}"

        if self._net_guard is not None:
            net_result = self._net_guard.evaluate(tool_name, tool_args)
            if net_result is not None:
                net_rule = net_result.matched_rule or "net_guard"
                if permission is None:
                    permission = net_result.permission
                    matched_rule = net_rule
                else:
                    permission = tiered_policy_strictest(permission, net_result.permission)
                    matched_rule = f"{matched_rule}|{net_rule}"

        return permission, matched_rule

    # ---------- 权限检查 ----------

    def resolve_tool_targets(self, tool_name: str, arguments: dict[str, Any]) -> tuple[PermissionMatch, ...]:
        """Return targets from :meth:`inspect_tool_resources`, without authorizing a tool."""
        return self.inspect_tool_resources(tool_name, arguments).targets

    def inspect_tool_resources(self, tool_name: str, arguments: dict[str, Any]) -> PermissionResult:
        """Resolve structured API resources using this effective policy snapshot.

        Shell targets are intentionally absent. This is descriptive: callers
        must still enforce the complete check_permission result for the tool.
        """
        from openjiuwen.core.sys_operation.cwd import get_cwd
        from openjiuwen.harness.security.permission_engine.fileguard.path_extract import extract_accesses_native
        from openjiuwen.harness.security.permission_engine.netguard.net_guard import extract_fetch_url
        from openjiuwen.harness.security.permission_engine.toolguard.tool_categories import (
            is_shell_tool, shell_tools_from_config,
        )

        if is_shell_tool(tool_name, shell_tools_from_config(self.config)):
            return PermissionResult(PermissionLevel.UNDETERMINED)
        targets, matches = [], []
        for path, action, _source in extract_accesses_native(
                tool_name, arguments, self._workspace_root or Path(get_cwd()), self.config):
            verdict = self.check_file_accesses([(path, "write" if action == "delete" else action)])
            targets.append(PermissionMatch("file", str(path), verdict.permission, "", operation=action))
            matches.extend(verdict.matches)
        # Only designated URL parameters are used; never scan arbitrary text.
        url = extract_fetch_url(arguments)
        if url:
            verdict = self.check_network_access(url)
            targets.append(PermissionMatch("domain", url, verdict.permission, ""))
            matches.extend(verdict.matches)
        return PermissionResult(PermissionLevel.UNDETERMINED, targets=tuple(dict.fromkeys(targets)),
                                matches=tuple(dict.fromkeys(matches)))

    @traced_permission
    def check_file_accesses(self, accesses: list[tuple[Path, FileGuardAction]]) -> PermissionResult:
        """Check concrete runtime resources without creating a tool-level approval.

        Git's floor is independent of every ordinary permission switch. Delete
        remains a distinct authorization action; legacy FileGuard retains its
        existing write-axis projection.
        """
        for _path, action in accesses:
            if action not in {"read", "write", "exec", "delete"}:
                raise ValueError(f"Unsupported runtime file action: {action}")
        try:
            git_result = self._git_control_plane_guard.evaluate_accesses(accesses)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return PermissionResult(
                permission=PermissionLevel.DENY,
                matched_rule=GIT_CONTROL_PLANE_RULE,
                reason=f"Git 控制面资源无法安全判定，已失败关闭：{type(exc).__name__}",
            )
        protected = (
            self._immutable_control_guard.evaluate_accesses(accesses)
            if self._enabled and self._immutable_control_active()
            else None
        )
        ordinary_accesses = [(path, "write" if action == "delete" else action) for path, action in accesses]
        file_result = None
        if self.permission_checks_enabled and self._file_guard is not None:
            file_result = self._file_guard.evaluate_accesses(ordinary_accesses)
        if git_result is not None and git_result.is_denied:
            return git_result
        if protected is not None and protected.is_denied:
            return protected
        if file_result is not None and file_result.is_denied:
            return file_result
        # A single Git result wins over another ASK/ALLOW so the legacy rule id
        # activates once-only handling without producing a second approval.
        if git_result is not None:
            return git_result
        if protected is not None:
            return protected
        return file_result or PermissionResult(permission=PermissionLevel.ALLOW)

    def _evaluate_git_control_plane(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        file_accesses: list[tuple[Path, FileGuardAction]] | None = None,
        workspace: Path | None = None,
    ) -> tuple[PermissionResult | None, list[tuple[Path, FileGuardAction]], bool]:
        """Evaluate static, command-identity and host-attested resources together."""
        immutable_args = tool_args if isinstance(tool_args, dict) else {}
        observed_accesses = list(file_accesses or [])
        bound_workspace = workspace or self._workspace_root
        from openjiuwen.harness.security.permission_engine.approve.operation_grants import operation_subject

        subject = operation_subject(tool_name, immutable_args, self.config, bound_workspace)
        identity = subject.get("command_identity") or {}
        identity_accesses = [
            (Path(path), action) for path, action in identity.get("accesses", [])
        ]
        observed_accesses.extend(identity_accesses)
        git_result = self._git_control_plane_guard.evaluate(
            tool_name,
            immutable_args,
            bound_workspace,
        )
        if observed_accesses:
            git_result = self._merge_git_results(
                git_result,
                self._git_control_plane_guard.evaluate_accesses(
                    observed_accesses,
                    workspace=bound_workspace,
                ),
            )
        return git_result, observed_accesses, bool(identity_accesses)

    def has_git_control_plane_access(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        workspace: Path | None = None,
        file_accesses: list[tuple[Path, FileGuardAction]] | None = None,
    ) -> bool:
        """Tell callers whether the Git floor applies without exposing the guard."""
        result, _observed, _has_identity = self._evaluate_git_control_plane(
            tool_name,
            tool_args,
            file_accesses,
            workspace,
        )
        return result is not None

    @traced_permission
    def check_network_access(self, resource: str) -> PermissionResult:
        """Evaluate a concrete URL, DNS name or endpoint with the existing NetGuard."""
        result = self._net_guard.check_url(resource) if self.permission_checks_enabled and self._net_guard else None
        return result or PermissionResult(permission=PermissionLevel.ALLOW)

    @traced_permission
    async def check_permission(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        *,
        workspace_delete_execution: LocalDeleteExecution | None = None,
        file_accesses: list[tuple[Path, FileGuardAction]] | None = None,
        delete_count_cwd: str | None = None,
    ) -> PermissionResult:
        """Return a complete policy decision, including denial on analysis limits.

        Trusted hosts may supplement inferred paths with authenticated runtime
        resources. These are host arguments, never model-controlled tool fields.
        """
        try:
            return await self._check_permission(
                tool_name, tool_args,
                workspace_delete_execution=workspace_delete_execution,
                file_accesses=file_accesses, delete_count_cwd=delete_count_cwd,
            )
        except BaseError as exc:
            if not isinstance(exc.details, dict) or exc.details.get("rule_id") != "file_guard:analysis_limit":
                raise
            return PermissionResult(
                permission=PermissionLevel.DENY, matched_rule="file_guard:analysis_limit", reason=str(exc),
            )

    @staticmethod
    def _merge_git_results(
        current: PermissionResult | None,
        observed: PermissionResult | None,
    ) -> PermissionResult | None:
        if current is None:
            return observed
        if observed is None:
            return current
        # The guard currently returns ASK only. Preserve both static and native
        # resource sets if a future category adds a stricter result.
        if observed.is_denied:
            return observed
        if current.is_denied:
            return current
        return PermissionResult(
            permission=PermissionLevel.ASK,
            matched_rule=GIT_CONTROL_PLANE_RULE,
            reason=observed.reason or current.reason,
            external_paths=list(dict.fromkeys([
                *(current.external_paths or []),
                *(observed.external_paths or []),
            ])),
        )

    async def _check_permission(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        *,
        workspace_delete_execution: LocalDeleteExecution | None = None,
        file_accesses: list[tuple[Path, FileGuardAction]] | None = None,
        delete_count_cwd: str | None = None,
    ) -> PermissionResult:
        """检查工具调用权限.

        Returns:
            PermissionResult 包含权限级别和匹配规则.
        """
        logger.info(
            "[PermissionEngine] permission.check.start tool=%s enabled=%s",
            tool_name,
            self._enabled,
        )

        immutable_args = tool_args if isinstance(tool_args, dict) else {}
        try:
            git_result, observed_accesses, has_identity_accesses = self._evaluate_git_control_plane(
                tool_name,
                immutable_args,
                file_accesses,
                self._workspace_root,
            )
            if has_identity_accesses:
                file_accesses = observed_accesses
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return PermissionResult(
                permission=PermissionLevel.DENY,
                matched_rule=GIT_CONTROL_PLANE_RULE,
                reason=f"Git 控制面工具参数或实际资源无法安全判定，已失败关闭：{type(exc).__name__}",
            )

        if not self._enabled:
            logger.info("[PermissionEngine] permission.check.skip reason=system_disabled decision=allow")
            return git_result or PermissionResult(
                permission=PermissionLevel.ALLOW,
                reason="Permission system is disabled",
            )

        immutable_result = None
        if self._immutable_control_active():
            immutable_result = self._immutable_control_guard.evaluate(tool_name, immutable_args)
            if observed_accesses:
                observed = self._immutable_control_guard.evaluate_accesses(observed_accesses)
                if observed is not None:
                    if immutable_result is None:
                        immutable_result = observed
                    else:
                        strongest = tiered_policy_strictest(immutable_result.permission, observed.permission)
                        selected = observed if observed.permission == strongest else immutable_result
                        immutable_result = PermissionResult(
                            permission=strongest,
                            matched_rule=selected.matched_rule,
                            reason=selected.reason,
                            external_paths=list(dict.fromkeys([
                                *(immutable_result.external_paths or []),
                                *(observed.external_paths or []),
                            ])),
                        )
            if immutable_result is not None:
                logger.warning(
                    "[PermissionEngine] permission.immutable_control_plane.denied "
                    "tool=%s paths=%s",
                    tool_name,
                    immutable_result.external_paths or [],
                )
                if immutable_result.is_denied:
                    return immutable_result
                # ASK continues through global/file/net/delete guards so every
                # ordinary DENY remains authoritative. Remembered grants are
                # reapplied below before the one-time control-plane decision.
        else:
            logger.info(
                "[PermissionEngine] permission.immutable_control_plane.skip "
                "reason=master_switch_off tool=%s",
                tool_name,
            )

        if not self.permission_checks_active():
            logger.info(
                "[PermissionEngine] permission.check.skip reason=permission_checks_inactive decision=allow",
            )
            return git_result or immutable_result or PermissionResult(
                permission=PermissionLevel.ALLOW,
                reason="Tool permission checks are inactive for this context",
            )

        if not isinstance(tool_args, dict):
            logger.warning(
                "[PermissionEngine] tool_args is not a dict (type=%s), using {}",
                type(tool_args).__name__,
            )
            tool_args = {}

        # 1. Pipeline A：工具级 + 参数规则 + 默认
        external_paths: list[str] | None = None
        permission, matched_rule = self.evaluate_global_policy_directly(
            tool_name,
            tool_args,
            include_external_directory=False,
            workspace_delete_execution=workspace_delete_execution,
        )
        if permission is None:
            permission = PermissionLevel.ASK
            matched_rule = "default"
        logger.info(
            "[PermissionEngine] permission.policy.result tool=%s permission=%s matched_rule=%s",
            tool_name,
            permission.value, matched_rule,
        )

        # 2. Pipeline B：file_guard（可独立关闭；含 ExternalDirectory Legacy 投影）
        if self._file_guard is not None:
            exact_paths = {}
            if workspace_delete_execution is not None:
                targets = self._workspace_delete_targets(tool_args, workspace_delete_execution)
                if targets:
                    exact_paths["literal_delete_targets"] = targets
            path_result = self._file_guard.evaluate(tool_name, tool_args, **exact_paths)
            if file_accesses is not None:
                observed = self._file_guard.evaluate_accesses([
                    (path, "write" if action == "delete" else action) for path, action in file_accesses
                ])
                if observed is not None and (
                    path_result is None
                    or tiered_policy_strictest(path_result.permission, observed.permission) != path_result.permission
                ):
                    path_result = observed
            if path_result is not None:
                path_rule = path_result.matched_rule or "file_guard"
                logger.info(
                    "[PermissionEngine] permission.file_guard.result tool=%s checked=true permission=%s "
                    "matched_rule=%s external_paths=%s merged_with=%s",
                    tool_name,
                    path_result.permission.value,
                    path_rule,
                    path_result.external_paths,
                    permission.value,
                )
                permission = tiered_policy_strictest(permission, path_result.permission)
                matched_rule = f"{matched_rule}|{path_rule}"
                external_paths = path_result.external_paths
            else:
                logger.info(
                    "[PermissionEngine] permission.file_guard.result tool=%s checked=true permission=none "
                    "matched_rule=none external_paths=[]",
                    tool_name,
                )
        else:
            logger.info(
                "[PermissionEngine] permission.file_guard.result tool=%s checked=false reason=disabled",
                tool_name,
            )

        # 3. Pipeline C：net_guard（可独立关闭；仅 fetch 工具）
        if self._net_guard is not None:
            net_result = self._net_guard.evaluate(tool_name, tool_args)
            if net_result is not None:
                net_rule = net_result.matched_rule or "net_guard"
                logger.info(
                    "[PermissionEngine] permission.net_guard.result tool=%s checked=true permission=%s "
                    "matched_rule=%s merged_with=%s",
                    tool_name,
                    net_result.permission.value,
                    net_rule,
                    permission.value,
                )
                permission = tiered_policy_strictest(permission, net_result.permission)
                matched_rule = f"{matched_rule}|{net_rule}"
            else:
                logger.info(
                    "[PermissionEngine] permission.net_guard.result tool=%s checked=true permission=none "
                    "matched_rule=none",
                    tool_name,
                )
        else:
            logger.info(
                "[PermissionEngine] permission.net_guard.result tool=%s checked=false reason=disabled",
                tool_name,
            )

        # 4. Pipeline D：删除数量防护（软删除开启 + 删除数量达阈值 → ASK）
        del_reason: str | None = None
        del_result = None
        if self._deletion_guard is not None:
            delete_args = tool_args
            # 删除计数必须按实际执行目录展开相对路径；严格的工作区删除
            # 证明优先，否则只使用宿主提供的计数目录，不据此授权。
            count_cwd = (
                str(workspace_delete_execution.cwd)
                if workspace_delete_execution is not None else delete_count_cwd
            )
            if count_cwd:
                delete_args = {**tool_args, "workdir": count_cwd}
            del_result = self._deletion_guard.evaluate(tool_name, delete_args)
            if del_result is not None:
                del_rule = del_result.matched_rule or "del_guard"
                if isinstance(del_result.reason, str) and del_result.reason.strip():
                    del_reason = del_result.reason.strip()
                logger.info(
                    "[PermissionEngine] permission.del_guard.result tool=%s checked=true permission=%s "
                    "matched_rule=%s external_paths=%s merged_with=%s",
                    tool_name,
                    del_result.permission.value,
                    del_rule,
                    del_result.external_paths,
                    permission.value,
                )
                permission = tiered_policy_strictest(permission, del_result.permission)
                matched_rule = f"{matched_rule}|{del_rule}"
                if del_result.external_paths:
                    external_paths = del_result.external_paths

        if permission == PermissionLevel.ASK or (
            permission == PermissionLevel.UNDETERMINED and strict_tool_command_merge_enabled(self.config)
        ):
            from openjiuwen.harness.security.permission_engine.approve.operation_grants import has_operation_grant

            if has_operation_grant(self.config, tool_name, tool_args, self._workspace_root,
                                   allow_semantic=del_result is None):
                permission = PermissionLevel.ALLOW
                matched_rule = "operation_grant"
                record_match("tool", tool_name, permission, matched_rule, SOURCE_USER)
            elif del_result is None:
                from openjiuwen.harness.security.permission_engine.approve.operation_grants import (
                    has_shared_file_operation,
                )

                if has_shared_file_operation(self.config, tool_name, tool_args, self._workspace_root):
                    permission = PermissionLevel.ALLOW
                    matched_rule = "file_resource_grant"
                    record_match("tool", tool_name, permission, matched_rule, SOURCE_USER)

        # Control-plane ASK is one-time consent, independent of remembered grants.
        if immutable_result is not None and permission != PermissionLevel.DENY:
            permission = immutable_result.permission
            matched_rule = immutable_result.matched_rule
            external_paths = immutable_result.external_paths or external_paths

        # Local Git ASK is authoritative over every ALLOW/grant/profile but never
        # lowers another guard's DENY. The same legacy rule id triggers exact-once.
        if git_result is not None and permission != PermissionLevel.DENY:
            permission = PermissionLevel.ASK
            matched_rule = GIT_CONTROL_PLANE_RULE
            external_paths = list(dict.fromkeys([
                *(external_paths or []),
                *(git_result.external_paths or []),
            ]))

        reason = (
            git_result.reason
            if git_result is not None and permission == PermissionLevel.ASK
            else immutable_result.reason
            if immutable_result is not None and permission == PermissionLevel.ASK
            else self._get_reason(permission, tool_name, matched_rule)
        )
        # 批量删除的 N/T 文案只在最终仍需确认时展示；更严格的 DENY 保留拒绝原因。
        if permission == PermissionLevel.ASK and del_reason and "del_guard" in (matched_rule or ""):
            reason = del_reason
        result = PermissionResult(
            permission=permission,
            matched_rule=matched_rule,
            reason=reason,
            external_paths=external_paths,
        )

        logger.info(
            "[PermissionEngine] permission.check.final tool=%s permission=%s matched_rule=%s "
            "external_paths=%s",
            tool_name,
            permission.value,
            matched_rule,
            external_paths or [],
        )
        return result

    # ---------- 辅助 ----------

    @staticmethod
    def _get_reason(
        permission: PermissionLevel, tool_name: str, matched_rule: str
    ) -> str:
        if permission == PermissionLevel.ALLOW:
            return f"Allowed by rule: {matched_rule}"
        if permission == PermissionLevel.DENY:
            return f"Denied by rule: {matched_rule}"
        return f"Approval required for {tool_name} (rule: {matched_rule})"


def build_permission_interrupt_rail(
    *,
    permissions: PermissionsSection,
    llm: Any = None,
    model_name: str | None = None,
    engine: PermissionEngine | None = None,
    host: ToolPermissionHost | None = None,
    workspace_root: Path | None = None,
) -> "PermissionInterruptRail | None":
    """创建权限护栏；显式关闭普通权限时仍保留 Git 控制面保护。"""
    from openjiuwen.harness.rails.security import PermissionInterruptRail

    if not isinstance(permissions, dict) or "enabled" not in permissions:
        return None

    h = host or ToolPermissionHost()
    if h.resolve_workspace_dir is None and workspace_root is not None:
        root = workspace_root.resolve()

        def _root() -> Path:
            return root

        h = replace(h, resolve_workspace_dir=_root)

    return PermissionInterruptRail(
        config=deepcopy(permissions),
        engine=engine,
        tool_names=None,
        llm=llm,
        model_name=model_name,
        host=h,
    )


__all__ = [
    "COMPOSITION_SCHEMA_VERSION",
    "PermissionEngine",
    "build_permission_interrupt_rail",
]
