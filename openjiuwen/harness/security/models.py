# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""权限系统数据模型与 ``permissions`` 配置结构（TypedDict）。

运行时代码仍以 ``dict[str, Any]`` 承载 YAML/JSON 中的 ``permissions``；TypedDict 仅用于静态检查与文档。

典型挂载：:attr:`openjiuwen.harness.schema.config.DeepAgentConfig.permissions`、
:func:`openjiuwen.harness.security.factory.build_permission_interrupt_rail` 的 ``permissions`` 等。
实际判定由 agent-security 的 ``PermissionManager`` 负责。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict

try:
    from agent_shield.tool_permission import PermissionLevel, PermissionResult
except ModuleNotFoundError:  # pragma: no cover — 受限子进程降级，原因见下（保留）
    # 仍需保留：personal_context capacity worker 在 Windows 用 base_prefix 解释器
    # 启动（openjiuwen/harness/personal_context/context_capacity.py 的 spawn），
    # 该解释器不加载 venv site-packages，agent_shield 不可导入。2026-12-04 以
    # base_prefix python + 仅 repo 根 sys.path 复现验证，uv sync 后该场景依旧成立；
    # 占位仅保证本模块可导入，worker 真实 import 链不触达本模块。
    PermissionLevel = None  # type: ignore[assignment,misc]
    PermissionResult = None  # type: ignore[assignment,misc]

# 判定结果类型由 agent_shield 定义；这里转出，保持原有导入路径可用。


@dataclass(frozen=True)
class PermissionConfirmResponse:
    """工具权限 ASK 场景下用户对「允许一次 / 会话内记住 / 永久记住 / 拒绝」的确认结果。

    - ``approved and auto_confirm and persist_allow is True``：永久记住，走 ``persist_allow_rule``
      （合并 ``permissions``、更新内存并写盘）。
    - ``approved and auto_confirm and persist_allow is False``：会话内记住，走
      ``persist_session_allow_rule``（无钩子则仅更新内存），并写入 session state 的
      ``__interrupt_auto_confirm__``。
    - ``approved and auto_confirm and persist_allow is None``：旧宿主未传该字段，按永久记住。
    - ``approved and not auto_confirm``：仅本次放行。
    - ``not approved``：拒绝。

    ``authorization_mode`` / ``authorization_scope`` 供运行时沙箱（agent-shield DLL Guard）
    生成授权凭据；为 ``None`` 时由权限引擎按 subject 选择默认 scope。工具级权限路径不使用
    这两个字段，保持向后兼容。
    """

    approved: bool
    feedback: str = ""
    auto_confirm: bool = False
    persist_allow: bool | None = None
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
    """``permissions.approval_overrides`` 中单条用户/CLI 覆盖。"""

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
    urls: NotRequired[dict[str, str]]


class ShellGuardSection(TypedDict, total=False):
    """复合命令额外检查。值为布尔：开则抬 ASK。"""

    unknown_structure: bool
    interpreter_sink: bool


class SoftDeleteSection(TypedDict, total=False):
    """Windows 软删除与批量删除审批。只有布尔 ``enabled: true`` 才开启。"""

    enabled: bool
    archive_dir: NotRequired[str]
    batch_delete_threshold: NotRequired[int]


class PermissionsSection(TypedDict, total=False):
    """与 agent YAML 中 ``permissions:`` 段落常见字段对齐的结构说明。

    工具级策略与路径防护均由 agent-security 的 ``PermissionManager`` 评估。
    ``schema`` 仅用于说明配置，不用于切换实现路径。
    """

    enabled: bool
    schema: NotRequired[str]
    defaults: NotRequired[dict[str, Any]]
    tools: NotRequired[dict[str, Any]]
    rules: NotRequired[list[dict[str, Any]]]
    approval_overrides: NotRequired[list[ApprovalOverrideEntry]]
    file_guard: NotRequired[FileGuardSection]
    net_guard: NotRequired[NetGuardSection]
    shell_guard: NotRequired[ShellGuardSection]
    soft_delete: NotRequired[SoftDeleteSection]
    external_directory: NotRequired[dict[str, str]]  # deprecated → file_guard


__all__ = [
    "ApprovalOverrideEntry",
    "FileGuardDefaults",
    "FileGuardPathEntry",
    "FileGuardSection",
    "NetGuardSection",
    "ShellGuardSection",
    "SoftDeleteSection",
    "PermissionConfirmResponse",
    "PermissionLevel",
    "PermissionResult",
    "PermissionsSection",
]
