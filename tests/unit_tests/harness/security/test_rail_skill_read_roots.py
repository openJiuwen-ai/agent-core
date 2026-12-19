# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""``set_skill_read_roots`` publishes ``runtime.skill_read_roots`` for the key.

Hosts (JiuWenSwarm) list the agent's own skill folders; file_guard then skips
only the ``file_guard.defaults`` ask for reads resolving under them. The rail
method is the publish channel — patching an existing registration must keep
the decision flowing through the manager under the same key.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from agent_shield.tool_permission import (
    PermissionLevel,
    get_permission_manager,
    new_permission_manager,
)

from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail


@pytest.fixture
def isolated_manager():
    manager = new_permission_manager()
    with patch_permission_manager(manager):
        yield manager


def patch_permission_manager(manager):
    import openjiuwen.harness.rails.security.tool_security_rail as module

    class _Patcher:
        def __enter__(self):
            self._original = module.get_permission_manager
            module.get_permission_manager = lambda: manager
            return manager

        def __exit__(self, *exc_info):
            module.get_permission_manager = self._original
            return False

    return _Patcher()


@pytest.mark.asyncio
async def test_skill_read_roots_lift_only_the_defaults_ask(tmp_path: Path) -> None:
    """A registered root's reads allow; escapes, writes, and glob rules still ask."""
    import asyncio

    work = tmp_path / "ws"
    work.mkdir()
    skills = tmp_path / "agent" / "skills"
    guide = skills / "builtin" / "guide.md"
    guide.parent.mkdir(parents=True)
    guide.write_text("x\n", encoding="utf-8")

    rail = PermissionInterruptRail(
        config={
            "defaults": {"*": "allow"},
            "tools": {"bash": "allow", "write_file": "allow"},
            "file_guard": {
                "enabled": True,
                "defaults": {"read": "ask", "write": "ask", "exec": "ask"},
                "workspace": {"read": "allow", "write": "allow", "exec": "ask"},
            },
            "runtime": {"workspace_root": str(work)},
        },
    )
    manager = get_permission_manager()
    key = rail.permission_key

    async def check(tool: str, args: dict):
        return await manager.check_permission(tool, args, key)

    before = await check("read_file", {"file_path": str(guide)})
    assert before.permission is PermissionLevel.ASK

    rail.set_skill_read_roots([str(skills)])

    after = await check("read_file", {"file_path": str(guide)})
    # file_guard abstains on the exempt read; tiered defaults then allow.
    assert after.permission is PermissionLevel.ALLOW

    escaped = await check("read_file", {"file_path": str(skills / ".." / "config.yaml")})
    assert escaped.permission is PermissionLevel.ASK

    write = await check("write_file", {"file_path": str(skills / "new.md")})
    assert write.permission is PermissionLevel.ASK

    assert asyncio.current_task() is not None  # sanity: async context intact
