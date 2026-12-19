# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""构建 :class:`openjiuwen.harness.rails.security.tool_security_rail.PermissionInterruptRail`。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openjiuwen.harness.security.host import ToolPermissionHost
from openjiuwen.harness.security.models import PermissionsSection

if TYPE_CHECKING:
    from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail


def build_permission_interrupt_rail(
    *,
    permissions: PermissionsSection,
    llm: Any = None,
    model_name: str | None = None,
    host: ToolPermissionHost | None = None,
    workspace_root: Path | None = None,
    permission_key: str | None = None,
) -> "PermissionInterruptRail | None":
    """若 ``permissions.enabled`` 为真则创建护栏，否则返回 ``None``。

    配置登记由护栏构造完成（可传入 ``permission_key``，默认 ``default``）。
    常规入口（DeepAgent 装配）已传入实例级 key ``default/agent:<instance_id>``，
    多实例登记互不覆盖、uninit 各自清理；直接调用本工厂且不传 key 时，
    后创建的护栏仍会整体替换 ``default`` 槽的配置。
    """
    from openjiuwen.harness.rails.security import PermissionInterruptRail

    if not isinstance(permissions, dict) or not permissions.get("enabled", False):
        return None

    h = host or ToolPermissionHost()
    if h.resolve_workspace_dir is None and workspace_root is not None:
        root = workspace_root.resolve()

        def _root() -> Path:
            return root

        h = replace(h, resolve_workspace_dir=_root)

    config = deepcopy(permissions)
    # 无 ``shell_allowlist`` 键 ≠ 关闭：security 端缺键会启用内置 ~30 条命令
    # 名单并对名单外命令给 DENY（比 ASK 更严，会盖住原询问；语义见
    # agent_shield toolguard/command_allowlist.py）。develop 发布配置通常没有
    # 这个键，这里补 ``None``（= 关闭该组件）保持旧行为；显式名单照常透传。
    # 后续热更新由 rail ``update_config`` 的 keep_key 逻辑接力保留。
    config.setdefault("shell_allowlist", None)
    root_for_config = None
    if h.resolve_workspace_dir is not None:
        try:
            root_for_config = h.resolve_workspace_dir()
        except Exception:
            root_for_config = None
    if root_for_config is not None:
        runtime = dict(config.get("runtime") or {})
        runtime.setdefault("workspace_root", str(root_for_config))
        config["runtime"] = runtime

    return PermissionInterruptRail(
        config=config,
        tool_names=None,
        llm=llm,
        model_name=model_name,
        host=h,
        permission_key=permission_key,
    )


__all__ = ["build_permission_interrupt_rail"]
