# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""宿主注入：权限快照、宿主侧确认、持久化与工作区路径。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from openjiuwen.harness.security.permission_engine.models import PermissionConfirmResponse, PermissionResult
from openjiuwen.harness.security.permission_engine.toolguard.workspace_delete import LocalDeleteExecution


@dataclass(frozen=True)
class PermissionSceneHookInput:
    """传给 :data:`PermissionSceneHook` 的单一入参（避免一长串位置参数）。"""

    ctx: Any
    tool_call: Any
    user_input: Any
    normalized_tool_name: str
    tool_args: dict[str, Any]
    engine: Any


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
  - :class:`~openjiuwen.harness.security.permission_engine.models.PermissionConfirmResponse`：
    与内置中断恢复相同语义；``approved`` + ``auto_confirm`` 表示「记住」并持久化策略，仅 ``approved`` 为本次放行；
  - 字面量 ``\"interrupt\"``：不使用宿主确认，回退到内置 ``ConfirmInterrupt`` 流程；
  - ``None``：宿主确认失败，工具调用将被拒绝。
"""


@dataclass(frozen=True)
class PermissionEvaluationRequest:
    """Effective local decision before execution/confirmation; also used for observation."""

    ctx: Any
    tool_call: Any
    result: PermissionResult
    # Isolated policy view fixed for this evaluation, never the rail's shared live engine.
    engine: Any = None


PermissionEvaluatedHook = Callable[
    [PermissionEvaluationRequest], Awaitable[PermissionResult | None],
]
"""Observe every initial local decision. Only UNDETERMINED may be replaced.

No result, an invalid result or a failure resolving UNDETERMINED falls back to
ASK. Explicit local decisions are never overridden by the observer.
"""


@dataclass
class ToolPermissionHost:
    """由 Agent 服务或 CLI 在构造 DeepAgent / PermissionInterruptRail 时注入。"""

    get_permissions_snapshot: Callable[..., dict[str, Any]] | None = None
    """返回与 ``config['permissions']`` 同结构的 dict，用于热同步磁盘配置。

    护栏在 ``first_check`` / persist 时调用。若回调接受 ``session_id``，
    会传入 ``ctx.session`` 解析出的 id，便于叠会话 overlay；不接受则保持无参调用。
    """

    persist_allow_rule: Callable[..., bool] | None = None
    """自定义「永久允许」写盘；入参为护栏已合并好的整份 ``permissions`` dict。

    调用顺序：护栏先 merge，再 ``update_config(merged)``，最后调用本回调；
    返回 ``False`` 时护栏会回滚内存配置。未设置本回调时则使用
    ``persist_rule_merge.write_permissions_section_to_agent_config_yaml``
    写入 ``permission_yaml_path``。产品层应写入 User 文件，不要整段覆盖 Global ``tools``。
    若回调接受 ``approval_grants`` 关键字，另传本次授权记录批次，便于仅持久化
    增量，避免把快照中已有的会话授权提升为永久授权。旧的单参数回调保持兼容；
    仅接受旧 ``approval_grant`` 关键字的回调会收到批次中的工具授权记录。
    """

    persist_session_allow_rule: Callable[..., bool] | None = None
    """自定义「会话内记住」写盘；入参同 ``persist_allow_rule``。

    产品层应写入该 ``session_id`` 的 Session 文件。护栏会在回调接受
    ``session_id`` 关键字时传入 ``ctx.session`` 解析出的 id——中断恢复
    时 ContextVar 可能为空，不能只靠请求上下文。未设置时护栏按会话更新内存
    覆盖层，不写 YAML（无 Host demo 可依赖进程内的会话级授权）。
    """

    resolve_workspace_dir: Callable[[], Path | None] | None = None
    """外部路径校验用的 workspace 根目录。"""

    resolve_immutable_control_roots: Callable[[], list[Path]] | None = None
    """宿主控制面只读根目录。

    该列表不属于用户 ``permissions`` 规则，会话授权不得覆盖其写入拒绝。
    持久化的 ``permissions.enabled`` 为 false 时这项写保护不生效。宿主若必须
    把引擎 ``enabled`` 保持为 true，应在运行时副本上带同样取值的
    ``immutable_control_enabled``。这不是另一个用户开关。
    ``file_guard.enabled`` 不控制它。
    """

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

    on_permission_evaluated: PermissionEvaluatedHook | None = None
    """Optional policy resolution/observation hook; cloud protocols belong to the host."""

    permissions_snapshot_required: bool | Callable[[], bool] = False
    """Reject a tool check if its required live snapshot is unavailable.

    Default False preserves legacy static fallback. Managed hosts may opt in
    to prevent a failed refresh from silently retaining an older policy view.
    """

    resolve_shell_execution: Callable[
        [Any, Any, dict[str, Any]], LocalDeleteExecution | None | Awaitable[LocalDeleteExecution | None]
    ] | None = None
    """Optional host verification of the actual registered executor and cwd.

    Receives callback context, raw ToolCall and decoded args. A configured hook
    replaces native inference: None/failure keeps ordinary policy, without
    falling back to a less-specific executor. Model fields are not proof.
    """

    resolve_shell_type: Callable[[Any, Any, dict[str, Any]], str | None | Awaitable[str | None]] | None = None
    """Resolve a host wrapper's fixed shell from the registered tool instance.

    The rail binds the returned dialect into both permission and execution args.
    Called only for shell tools; synchronous and asynchronous callbacks are
    supported. None falls through to the registered native executor. If neither
    can verify a dialect, active checks reject the call; disabled checks retain
    the original arguments. Errors or invalid dialects reject without fallback.
    """
    resolve_shell_cwd: Callable[[Any, Any, dict[str, Any]], str | None | Awaitable[str | None]] | None = None
    """Best-effort execution cwd for deletion counting, never a permission proof.

    Receives callback context, raw ToolCall and decoded args. The rail uses the
    returned directory only to expand relative delete targets when counting;
    it grants no path access. Relative values are resolved against the current
    session cwd, matching the local executor. Returning None for an unknown
    executor keeps the registered native shell tool's own cwd inference.
    """


__all__ = [
    "PermissionEvaluatedHook",
    "PermissionEvaluationRequest",
    "PermissionConfirmationRequest",
    "PermissionConfirmationResult",
    "PermissionSceneHook",
    "PermissionSceneHookInput",
    "RequestPermissionConfirmationHook",
    "ToolPermissionHost",
]
