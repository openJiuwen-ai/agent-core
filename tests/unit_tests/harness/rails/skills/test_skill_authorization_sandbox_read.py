# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""沙箱技能的权限声明必须与本地技能走同一条读取链路（``sys_operation``）。

脑手分离下技能文件只在沙箱里：门禁若继续读宿主文件，清单永远「不存在」，声明
被静默忽略。这里用假的 ``SysOperation`` 模拟沙箱，验证门禁按内容生成 Manifest、
目录不可读时 fail-closed、以及文件变化后缓存失效。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.harness.rails.skills.skill_authorization_rail import (
    SkillAuthorizationRail,
    build_default_trust_resolver,
)
from openjiuwen.harness.security.skill_authorization import (
    SkillGrantStore,
    SkillTrustLevel,
)

_SANDBOX_DIR = "/workspace/skills/sandbox-report"
_SKILL_MD = b"---\nname: sandbox-report\ndescription: sandbox skill\n---\n\n# sandbox\n"
_DECLARATION = {"permissions": {"tools": {"write_file": "ask"}}}


class _FakeData:
    def __init__(self, *, content=None, items=None):
        self.content = content
        self.list_items = items


class _FakeResult:
    def __init__(self, code: int, data=None):
        self.code = code
        self.data = data


class _FakeFs:
    """按路径返回内容的最小 fs 后端；模拟沙箱（宿主上不存在这些路径）。"""

    def __init__(self, files: dict[str, bytes | str]) -> None:
        self.files = dict(files)
        self.read_paths: list[str] = []
        self.listing_calls = 0

    async def list_files(self, path: str, *, recursive: bool = False):
        self.listing_calls += 1
        prefix = path.rstrip("/") + "/"
        items = [
            SimpleNamespace(
                name=name[len(prefix):],
                modified_time=f"mtime-{len(str(content))}",
                size=len(str(content)),
            )
            for name, content in self.files.items()
            if name.startswith(prefix)
        ]
        return _FakeResult(0, _FakeData(items=items)) if items else _FakeResult(1)

    async def read_file(self, path: str, *, mode: str = "text", **kwargs):
        self.read_paths.append(path)
        if path not in self.files:
            return _FakeResult(1)
        content = self.files[path]
        if mode == "bytes":
            return _FakeResult(
                0,
                _FakeData(content=content if isinstance(content, bytes) else content.encode("utf-8")),
            )
        return _FakeResult(
            0,
            _FakeData(content=content.decode("utf-8") if isinstance(content, bytes) else content),
        )


class _FakeSysOperation:
    def __init__(self, fs: _FakeFs) -> None:
        self._fs = fs

    def fs(self) -> _FakeFs:
        return self._fs


def _sandbox_files(permission: str | None = None) -> dict[str, bytes | str]:
    files: dict[str, bytes | str] = {f"{_SANDBOX_DIR}/SKILL.md": _SKILL_MD}
    if permission is not None:
        files[f"{_SANDBOX_DIR}/skill_permissions.json"] = permission
    return files


def _rail_for_sandbox(fs: _FakeFs, **kwargs) -> SkillAuthorizationRail:
    skill = SimpleNamespace(name="sandbox-report", directory=Path(_SANDBOX_DIR))
    rail = SkillAuthorizationRail(
        skill_resolver=lambda name: (Path(_SANDBOX_DIR), _SANDBOX_DIR, None) if name == "sandbox-report" else None,
        grant_store=SkillGrantStore(),
        **kwargs,
    )
    rail.set_sys_operation(_FakeSysOperation(fs))
    assert skill.name == "sandbox-report"
    return rail


@pytest.mark.asyncio
async def test_sandbox_declaration_is_read_through_sys_operation():
    """沙箱技能的权限声明经 fs 读到，生成可授权的 Manifest（与本地技能同链路）。"""
    fs = _FakeFs(_sandbox_files(json.dumps(_DECLARATION)))
    rail = _rail_for_sandbox(fs)

    status, manifest = await rail._resolve_manifest_for_call("sandbox-report")

    assert status == "ok"
    assert manifest is not None
    assert manifest.authorizable is True
    assert manifest.overlay == {"tools": {"write_file": "ask"}}
    assert manifest.skill_md_hash  # 正文 hash 也经 fs 读到
    # 读的是沙箱路径，而不是宿主上的同名目录
    assert all(path.startswith(_SANDBOX_DIR) for path in fs.read_paths)


@pytest.mark.asyncio
async def test_sandbox_skill_without_declaration_stays_silent():
    """没有清单：空 overlay、可授权，门禁按「无差分」放行，与本地技能一致。"""
    fs = _FakeFs(_sandbox_files(None))
    rail = _rail_for_sandbox(fs)

    status, manifest = await rail._resolve_manifest_for_call("sandbox-report")

    assert status == "ok"
    assert manifest is not None
    assert manifest.authorizable is True
    assert manifest.overlay == {}


@pytest.mark.asyncio
async def test_unreadable_sandbox_fails_closed():
    """目录整体读不到（沙箱不可达）：无法核验声明，返回 unreadable 由门禁拒绝。"""
    fs = _FakeFs({})  # 列表与读取都失败
    rail = _rail_for_sandbox(fs)

    status, manifest = await rail._resolve_manifest_for_call("sandbox-report")

    assert (status, manifest) == ("unreadable", None)


@pytest.mark.asyncio
async def test_manifest_cache_refreshes_when_sandbox_files_change():
    """文件变化后重新读取；未变化时命中缓存，不再产生读请求。"""
    fs = _FakeFs(_sandbox_files(json.dumps(_DECLARATION)))
    rail = _rail_for_sandbox(fs)

    _, first = await rail._resolve_manifest_for_call("sandbox-report")
    reads_after_first = len(fs.read_paths)
    _, cached = await rail._resolve_manifest_for_call("sandbox-report")

    assert reads_after_first > 0
    assert len(fs.read_paths) == reads_after_first  # 缓存命中，没有新的读取
    assert cached is first

    # 清单内容变化（列举出的 size 变化）→ 缓存失效并重新读取
    fs.files[f"{_SANDBOX_DIR}/skill_permissions.json"] = json.dumps(
        {"permissions": {"tools": {"write_file": "allow"}}}
    )
    _, refreshed = await rail._resolve_manifest_for_call("sandbox-report")

    assert len(fs.read_paths) > reads_after_first
    assert refreshed is not first
    assert refreshed.overlay == {"tools": {"write_file": "allow"}}


@pytest.mark.asyncio
async def test_sys_operation_is_picked_up_from_the_agent():
    """宿主装配时经 ``init(agent)`` 注入，无需调用方额外接线。"""
    fs = _FakeFs(_sandbox_files(json.dumps(_DECLARATION)))
    rail = SkillAuthorizationRail(
        skill_resolver=lambda name: (Path(_SANDBOX_DIR), _SANDBOX_DIR, None),
        grant_store=SkillGrantStore(),
    )
    agent = SimpleNamespace(deep_config=SimpleNamespace(sys_operation=_FakeSysOperation(fs)))

    rail.init(agent)
    status, manifest = await rail._resolve_manifest_for_call("sandbox-report")

    assert status == "ok"
    assert manifest is not None
    assert manifest.overlay == {"tools": {"write_file": "ask"}}


def test_sandbox_skills_root_counted_as_builtin():
    """把沙箱技能根声明为可信目录后，其下的技能判 BUILTIN（与本地内置技能一致）。"""
    resolve = build_default_trust_resolver(
        builtin_dirs_provider=lambda: ["/workspace/skills"],
    )

    assert resolve(Path(_SANDBOX_DIR)) is SkillTrustLevel.BUILTIN
    assert resolve(Path("/workspace/other/report")) is SkillTrustLevel.OTHER
