# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""宿主注入：权限快照、宿主侧确认、持久化与工作区路径。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from openjiuwen.harness.security.models import PermissionConfirmResponse, PermissionResult


@dataclass(frozen=True)
class PermissionSceneHookInput:
    """传给 :data:`PermissionSceneHook` 的单一入参（避免一长串位置参数）。

    ``permission_key`` 是本 rail 发布配置的 manager key；``engine`` / ``answer_carried``
    为 develop 过渡期字段：``engine`` 在旧 develop 引擎形态下由宿主场景（如 owner_scopes）
    消费，P4 引擎删除后恒为 ``None``（保留签名兼容，见字段处注释）；``answer_carried``
    表示本次调用曾在更早的恢复轮次中获批。
    """

    ctx: Any
    tool_call: Any
    user_input: Any
    normalized_tool_name: str
    tool_args: dict[str, Any]
    permission_key: str = ""
    # P4 后引擎目录已删除：字段恒为空（jiuwenclaw policy_eval.py:211 仍显式传
    # engine=None，删字段会使其 TypeError）。保留签名兼容，manager 形态下无消费方。
    engine: Any = None
    answer_carried: bool | None = None


PermissionSceneHook = Callable[
    [PermissionSceneHookInput],
    Awaitable[tuple[str, ...] | None],
]
"""宿主场景：在通用 tiered 判定前介入（如数字分身 / owner_scopes）。
返回 ``None`` 表示继续走引擎 tiered 判定；
返回 ``("approve",)`` 直接放行；``("reject", msg)`` 拒绝并附带 ``tool_result``。
"""


@dataclass(frozen=True)
class PermissionConfirmationRequest:
    """传给 :data:`RequestPermissionConfirmationHook` 的单一入参。"""

    ctx: Any
    tool_call: Any
    result: PermissionResult
    auto_confirm_key: str


PermissionConfirmationResult = PermissionConfirmResponse | Literal["interrupt"] | None

RequestPermissionConfirmationHook = Callable[
    [PermissionConfirmationRequest],
    Awaitable[PermissionConfirmationResult],
]
"""对 ``PermissionLevel.ASK`` 征求用户确认。

返回
  - :class:`~openjiuwen.harness.security.models.PermissionConfirmResponse`：
    与内置中断恢复相同语义；``approved`` + ``auto_confirm`` 表示「记住」并持久化策略，仅 ``approved`` 为本次放行；
  - 字面量 ``"interrupt"``：不使用宿主确认，回退到内置 ``ConfirmInterrupt`` 流程；
  - ``None``：宿主确认失败，工具调用将被拒绝。
"""


@dataclass
class ToolPermissionHost:
    """由 Agent 服务或 CLI 在构造 DeepAgent / PermissionInterruptRail 时注入。"""

    get_permissions_snapshot: Callable[..., dict[str, Any]] | None = None
    """返回与 ``config['permissions']`` 同结构的 dict，用于热同步磁盘配置。

    可接受可选关键字 ``session_id``（护栏按回调签名反射转发）。
    """

    persist_allow_rule: Callable[..., bool] | None = None
    """自定义「总是允许」持久化；入参为护栏已合并好的整份 ``permissions`` dict（含
    ``external_directory`` 等）。

    **谁落盘谁更新（1B）**：回调落盘成功后必须再调
    ``rail.update_config(cfg)`` 同步权限管理器，然后返回 ``True``；失败返回
    ``False`` 且不得更新管理器。护栏在宿主回调路径上**不会**替你登记。

    未设置本回调时由护栏用
    :func:`openjiuwen.harness.security.patterns.write_permissions_section_to_agent_config_yaml`
    写盘，写成功后护栏自己 ``update_config``（护栏即落盘方）。
    """

    persist_session_allow_rule: Callable[..., bool] | None = None
    """自定义「会话内记住」持久化；入参同 ``persist_allow_rule``，可选 ``session_id``。
    未设置时会话内记住只更新内存并写入 session state 的 auto-confirm。"""

    resolve_workspace_dir: Callable[[], Path] | None = None
    """外部路径校验用的 workspace 根目录。"""

    permission_yaml_path: Path | None = None
    """Agent 配置文件路径；权限段写盘时优先使用（文件可尚不存在，父目录须存在）。

    未设置时，内置 ``write_permissions_section_to_agent_config_yaml`` 无法解析 YAML 路径。
    """

    tool_permission_checks_active: Callable[[], bool] | None = None
    """若返回假则跳过工具权限校验（等价放行）；未设置则始终执行校验。

    产品层可注入（例如按入口/会话类型决定是否走权限引擎）。
    """

    request_permission_confirmation: RequestPermissionConfirmationHook | None = None
    """见 :data:`RequestPermissionConfirmationHook`；未设置时 ASK 一律走内置中断确认。"""

    permission_scene_hook: PermissionSceneHook | None = None
    """宿主场景钩子（如数字分身）；见 :data:`PermissionSceneHook`。"""


__all__ = [
    "PermissionConfirmationRequest",
    "PermissionConfirmationResult",
    "PermissionSceneHook",
    "PermissionSceneHookInput",
    "RequestPermissionConfirmationHook",
    "ToolPermissionHost",
]
