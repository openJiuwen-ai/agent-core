# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""权限系统数据模型与 ``permissions`` 配置结构（TypedDict）。

运行时代码仍以 ``dict[str, Any]`` 承载 YAML/JSON 中的 ``permissions``；TypedDict 仅用于静态检查与文档。

典型挂载：:attr:`openjiuwen.harness.schema.config.DeepAgentConfig.permissions`、
:func:`openjiuwen.harness.security.factory.build_permission_interrupt_rail` 的 ``permissions``、
引擎 ``PermissionEngine.config`` 等。工具级策略由 ``tool_policy.evaluate_tiered_policy`` 评估。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, NotRequired, TypedDict


class PermissionLevel(str, Enum):
    """权限级别.

    - ALLOW: 直接执行，无需确认
    - ASK:   弹出确认框，用户决定
    - DENY:  拒绝执行，返回错误
    - UNDETERMINED: 未命中专门规则，交给宿主决策（可选）
    """
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True)
class PermissionMatch:
    """A rule actually matched during evaluation, or a resource default.

    ``source`` is a policy source id, never inferred from a display message.
    Defaults have no source and ``is_default=True``. The trace is descriptive;
    only PermissionResult.permission authorizes an operation.
    """

    category: str
    target: str
    permission: PermissionLevel
    rule_id: str
    source: str | None = None
    operation: str | None = None
    is_default: bool = False


@dataclass
class PermissionResult:
    permission: PermissionLevel
    matched_rule: str | None = None
    reason: str | None = None
    external_paths: list[str] | None = None
    matches: tuple[PermissionMatch, ...] = ()
    targets: tuple[PermissionMatch, ...] = ()
    # Host-only context used by approval/resume flows; never populated from tool arguments.
    metadata: dict[str, Any] | None = None

    @property
    def is_allowed(self) -> bool:
        return self.permission == PermissionLevel.ALLOW

    @property
    def is_denied(self) -> bool:
        return self.permission == PermissionLevel.DENY

    @property
    def needs_approval(self) -> bool:
        return self.permission == PermissionLevel.ASK

    @property
    def is_undetermined(self) -> bool:
        return self.permission == PermissionLevel.UNDETERMINED


@dataclass(frozen=True)
class PermissionConfirmResponse:
    """工具权限 ASK 场景下用户对「允许一次 / 会话内记住 / 永久记住 / 拒绝」的确认结果。

    - ``approved and auto_confirm and persist_allow is True``：永久记住，走 ``persist_allow_rule``。
    - ``approved and auto_confirm and persist_allow is False``：会话内记住，走 ``persist_session_allow_rule``。
    - ``approved and auto_confirm and persist_allow is None``：旧宿主未传该字段，按永久记住。
    - ``approved and not auto_confirm``：仅本次放行。
    - ``not approved``：拒绝。
    """

    approved: bool
    feedback: str = ""
    auto_confirm: bool = False
    persist_allow: bool | None = None
    # None lets the permission rail select the applicable default scope.
    authorization_mode: str | None = None
    authorization_scope: str | None = None

    def wants_permanent_persist(self) -> bool:
        if not self.approved or not self.auto_confirm:
            return False
        if self.persist_allow is None:
            return True
        return bool(self.persist_allow)

    def wants_session_persist(self) -> bool:
        return bool(self.approved and self.auto_confirm and self.persist_allow is False)


class ApprovalOverrideEntry(TypedDict, total=False):
    """``permissions.approval_overrides`` 中单条用户/CLI 覆盖。

    ``match_type`` 表示 ``pattern`` 作用在哪种输入上（如 ``path`` 对路径参数、``command`` 对命令
    文本）；``pattern`` 则是该维度上的具体表达式（``re:…`` 正则或路径/通配写法），二者分工不同。

    引擎匹配与合并仅依赖上述字段；历史 YAML 中若存在其它键（如旧版 ``source``），会被忽略。
    """

    id: str
    tools: list[str]
    match_type: str
    pattern: str
    action: str


class FileGuardPathEntry(TypedDict, total=False):
    """``permissions.file_guard.paths[]`` 单条路径策略。"""

    path: str
    read: str
    write: str
    exec: str
    match: NotRequired[str]  # ``prefix``（缺省）| ``glob``


class FileGuardDefaults(TypedDict, total=False):
    """未命中 ``paths`` 时的默认动作（建议 ask，避免静默放行）。"""

    read: str
    write: str
    exec: str


class FileGuardSection(TypedDict, total=False):
    """路径防护配置（Pipeline B），可独立于工具权限开关。"""

    enabled: bool
    defaults: NotRequired[FileGuardDefaults]
    paths: NotRequired[list[FileGuardPathEntry]]


class NetGuardSection(TypedDict, total=False):
    """抓取网络防护配置（Pipeline C）。仅 ``allow`` / ``deny``，无 ASK。"""

    enabled: bool
    defaults: NotRequired[str]  # ``allow`` | ``deny``
    urls: NotRequired[dict[str, str]]  # host 通配 / URL 前缀 / URL glob
    enforce_host_exit: NotRequired[bool]  # 宿主 HTTP 出口（P3）是否同时强制；缺省 true
    max_request_mb: NotRequired[int]  # P3 单请求正文上限；缺省 1024 MiB
    timeout_seconds: NotRequired[int]  # P3 单请求总超时上限；缺省 3600 秒


class ShellGuardSection(TypedDict, total=False):
    """Direct shell command guard; package command rules default to enabled."""

    builtin_rules_enabled: bool
    unknown_structure: bool
    interpreter_sink: bool
    cross_tool_restrictions: bool  # Host opt-in: command DENY/ASK covers every shell entry; ALLOW stays scoped.


class SoftDeleteSection(TypedDict, total=False):
    """软删除与批量删除审批。``enabled`` 为真时删除进回收站/归档，并按数量审批。"""

    enabled: bool
    archive_dir: NotRequired[str]
    batch_delete_threshold: NotRequired[int]  # 一次 shell 删除达到该文件数则 ASK；缺省 100，0 关闭计数


class PermissionsSection(TypedDict, total=False):
    """与 agent YAML 中 ``permissions:`` 段落常见字段对齐的结构说明。

    常见键包括 ``tools``、``defaults``、``rules``、``approval_overrides``、
    ``file_guard``、``external_directory``（deprecated）等。

    - 工具级策略由 :func:`openjiuwen.harness.security.permission_engine.toolguard.tool_policy.evaluate_tiered_policy` 评估。
    - 路径防护由 :mod:`openjiuwen.harness.security.file_guard` 评估（可独立关闭）。
    - 宿主可在运行时副本上放 ``immutable_control_enabled``。这不是用户配置项，
      缺省跟随 ``enabled``；为 false 时只跳过控制面写保护。``file_guard.enabled``
      不控制这项保护。

    ``schema``（可选）：建议写 ``tiered_policy`` 等，便于人类阅读或与旧文档对齐；
    引擎**不**根据该字段切换实现路径。例如::

        permissions:
          enabled: true
          package_builtin_rules: true  # host-only; default true
          schema: tiered_policy
          tools:
            read_file: ask
          file_guard:
            enabled: true
            defaults: {read: ask, write: ask, exec: ask}
            paths:
              - path: "/data/public"
                read: allow
                write: ask
                exec: deny
          # deprecated：加载期投影进 file_guard（Legacy）
          external_directory:
            "*": ask

    其它键（例如产品层在 ``permissions`` 下自用的配置）可继续出现在 YAML 中；本 TypedDict
    不枚举 harness 之外的扩展字段。
    """

    enabled: bool
    package_builtin_rules: NotRequired[bool]
    defer_unmatched: NotRequired[bool]  # Host resolves rules not covered by an explicit policy.
    strict_tool_command_merge: NotRequired[bool]  # Host-only opt-in; requires defer_unmatched=True.
    schema: NotRequired[str]
    defaults: NotRequired[dict[str, Any]]
    tools: NotRequired[dict[str, Any]]
    categories: NotRequired[dict[str, list[str]]]
    rules: NotRequired[list[dict[str, Any]]]
    approval_overrides: NotRequired[list[ApprovalOverrideEntry]]
    file_guard: NotRequired[FileGuardSection]
    net_guard: NotRequired[NetGuardSection]
    shell_guard: NotRequired[ShellGuardSection]
    soft_delete: NotRequired[SoftDeleteSection]
    external_directory: NotRequired[dict[str, str]]  # deprecated → file_guard


__all__ = [
    "ApprovalOverrideEntry",
    "SoftDeleteSection",
    "FileGuardDefaults",
    "FileGuardPathEntry",
    "FileGuardSection",
    "NetGuardSection",
    "PermissionConfirmResponse",
    "PermissionLevel",
    "PermissionResult",
    "PermissionsSection",
    "ShellGuardSection",
]
