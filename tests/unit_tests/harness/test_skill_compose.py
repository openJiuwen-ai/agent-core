# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Contract, safety, and SkillUseRail precedence tests for ``skill.register``."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import ValidationError
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.builtins.event_types.skill_register import (
    SKILL_REGISTER,
    SkillDirEntry,
    SkillRegisterInput,
    SkillRegisterOutput,
)
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel, PackageMetadata
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail
from openjiuwen.harness.skill_compose import compose_skill_dirs, skill_register_handler


async def _bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


def _write_skill(skills_root: Path, name: str, description: str) -> Path:
    skill_dir = skills_root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\n{description}\n",
        encoding="utf-8",
    )
    return skill_dir


def _install(
    bus: ExtensionEventBus,
    package_id: str,
    *,
    root: Path | None,
    dirs: Sequence[str],
    match_pattern: dict[str, str] | None = None,
) -> str:
    metadata = PackageMetadata(package_id=package_id, root=root)
    return bus.register_event_handler(
        SKILL_REGISTER,
        skill_register_handler(dirs),
        match_pattern or {},
        HandlerLevel.USER,
        package_metadata=metadata,
    )


@pytest.mark.asyncio
async def test_bootstrap_registers_skill_register_with_empty_core_output() -> None:
    bus = await _bus()
    event_input = SkillRegisterInput(
        existing_dirs=("/host/global", "/host/proj"),
        language="cn",
        mode="work",
        role="single",
        session_id="sess-1",
    )

    result = await bus.trigger(Event(SKILL_REGISTER, event_input))

    assert result == SkillRegisterOutput(dirs=())


@pytest.mark.asyncio
async def test_skill_register_validates_input_and_skips_invalid_user_output(caplog) -> None:
    bus = await _bus()

    with pytest.raises(ValidationError):
        await bus.trigger(Event(SKILL_REGISTER, {"existing_dirs": ("/host/global",), "language": "cn"}))

    with pytest.raises(ValidationError):
        await bus.trigger(Event(SKILL_REGISTER, SkillRegisterInput(existing_dirs=("",), language="cn")))

    async def bad_output(event, ops, event_next):
        await event_next(event)
        return ("/not/an/output",)

    bus.register_event_handler(SKILL_REGISTER, bad_output, {}, HandlerLevel.USER)
    result = await bus.trigger(
        Event(SKILL_REGISTER, SkillRegisterInput(existing_dirs=("/host/global",), language="cn")),
    )
    assert result == SkillRegisterOutput(dirs=())
    assert "handler output is invalid" in caplog.text


@pytest.mark.asyncio
async def test_skill_register_match_pattern_filters_by_mode_role_and_language() -> None:
    bus = await _bus()
    seen: list[str] = []

    async def only_code(event, ops, event_next):
        seen.append("code")
        return await event_next(event)

    async def only_zh(event, ops, event_next):
        seen.append("zh")
        return await event_next(event)

    bus.register_event_handler(SKILL_REGISTER, only_code, {"mode": "code"}, HandlerLevel.USER)
    bus.register_event_handler(SKILL_REGISTER, only_zh, {"language": "cn", "role": "single"}, HandlerLevel.USER)

    await bus.trigger(
        Event(SKILL_REGISTER, SkillRegisterInput(existing_dirs=("/host/global",), language="en", mode="work")),
    )
    assert seen == []

    await bus.trigger(
        Event(
            SKILL_REGISTER,
            SkillRegisterInput(existing_dirs=("/host/global",), language="cn", mode="code", role="single"),
        ),
    )
    assert seen == ["code", "zh"]


@pytest.mark.asyncio
async def test_skill_register_output_rejects_empty_entry_fields(caplog) -> None:
    bus = await _bus()

    async def empty_path(event, ops, event_next):
        await event_next(event)
        return SkillRegisterOutput(dirs=(SkillDirEntry(path="", package_root="/pkg", origin="package:demo"),))

    bus.register_event_handler(SKILL_REGISTER, empty_path, {}, HandlerLevel.USER)
    result = await bus.trigger(
        Event(SKILL_REGISTER, SkillRegisterInput(existing_dirs=("/host/global",), language="cn")),
    )
    assert result == SkillRegisterOutput(dirs=())
    assert "handler output is invalid" in caplog.text


@pytest.mark.asyncio
async def test_compose_skill_dirs_without_bus_returns_original_copy() -> None:
    host_global = "/host/global"
    host_proj = "/host/proj"

    result = await compose_skill_dirs([host_global, " ", host_proj], bus=None, language="cn")

    assert result == [host_global, host_proj]


@pytest.mark.asyncio
async def test_v01_prepends_multiple_package_dirs_and_preserves_host_dirs(tmp_path: Path) -> None:
    bus = await _bus()
    pkg1 = tmp_path / "pkg1"
    pkg2 = tmp_path / "pkg2"
    pkg1_skills = pkg1 / "skills"
    pkg2_skills = pkg2 / "skills"
    pkg1_skills.mkdir(parents=True)
    pkg2_skills.mkdir(parents=True)
    host_global = tmp_path / "host_global"
    host_proj = tmp_path / "host_proj"
    host_global.mkdir()
    host_proj.mkdir()

    _install(bus, "pkg1", root=pkg1, dirs=["skills"])
    _install(bus, "pkg2", root=pkg2, dirs=["skills"])

    result = await compose_skill_dirs(
        [str(host_global), str(host_proj)],
        bus=bus,
        language="cn",
        mode="work",
        role="single",
        session_id="sess-v01",
    )

    assert result == [
        str(pkg1_skills.resolve()),
        str(pkg2_skills.resolve()),
        str(host_global),
        str(host_proj),
    ]


@pytest.mark.asyncio
async def test_compose_skill_dirs_deduplicates_against_added_and_existing(tmp_path: Path) -> None:
    bus = await _bus()
    pkg = tmp_path / "pkg"
    skills = pkg / "skills"
    skills.mkdir(parents=True)

    _install(bus, "pkg1", root=pkg, dirs=["skills", "skills"])
    _install(bus, "pkg2", root=pkg, dirs=["skills"])

    composed = await compose_skill_dirs([str(skills)], bus=bus, language="cn")
    assert composed == [str(skills)]


@pytest.mark.asyncio
async def test_v02_extension_skill_overrides_same_name_host_skill(tmp_path: Path) -> None:
    bus = await _bus()
    pkg = tmp_path / "pkg"
    ext_skills = pkg / "skills"
    host_skills = tmp_path / "host"
    _write_skill(ext_skills, "demo", "extension version")
    _write_skill(host_skills, "demo", "host version")
    _write_skill(host_skills, "host-only", "host only skill")

    _install(bus, "demo-ext", root=pkg, dirs=["skills"])
    composed = await compose_skill_dirs([str(host_skills)], bus=bus, language="cn")

    rail = SkillUseRail(skills_dir=composed, include_tools=False)
    await rail.reload_skills()
    by_name = {skill.name: skill for skill in rail.skills}

    assert "demo" in by_name
    assert "extension version" in by_name["demo"].description
    assert "host-only" in by_name
    assert str(host_skills) in composed


@pytest.mark.asyncio
async def test_v03_rejects_parent_traversal_and_symlink_escape(tmp_path: Path, caplog) -> None:
    bus = await _bus()
    pkg = tmp_path / "pkg"
    outside = tmp_path / "outside"
    valid_skills = pkg / "skills"
    valid_skills.mkdir(parents=True)
    outside.mkdir(parents=True)

    link_path = pkg / "linked_outside"
    try:
        os.symlink(outside, link_path, target_is_directory=True)
    except OSError:
        link_created = False
    else:
        link_created = True

    host_dir = tmp_path / "host"
    host_dir.mkdir()

    declared = ["../outside", "skills"]
    if link_created:
        declared.append("linked_outside")
    _install(bus, "escape-pkg", root=pkg, dirs=declared)

    result = await compose_skill_dirs([str(host_dir)], bus=bus, language="cn")

    assert result == [str(valid_skills.resolve()), str(host_dir)]
    assert "escapes" in caplog.text.lower()


@pytest.mark.asyncio
async def test_v04_rejects_missing_dir_and_regular_file(tmp_path: Path, caplog) -> None:
    bus = await _bus()
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "README.md").write_text("not a dir", encoding="utf-8")
    host_dir = tmp_path / "host"
    host_dir.mkdir()

    _install(bus, "invalid-pkg", root=pkg, dirs=["missing_dir", "README.md"])

    result = await compose_skill_dirs([str(host_dir)], bus=bus, language="cn")

    assert result == [str(host_dir)]
    assert "not a directory" in caplog.text.lower() or "missing" in caplog.text.lower()


@pytest.mark.asyncio
async def test_v05_handler_exception_and_invalid_bus_output_fail_open(tmp_path: Path, caplog) -> None:
    host_dir = tmp_path / "host"
    host_dir.mkdir()

    class _RaisingBus:
        async def trigger(self, event):
            raise RuntimeError("boom")

    class _BadOutputBus:
        async def trigger(self, event):
            return ["raw-path"]

    assert await compose_skill_dirs([str(host_dir)], bus=_RaisingBus(), language="cn") == [str(host_dir)]
    assert await compose_skill_dirs([str(host_dir)], bus=_BadOutputBus(), language="cn") == [str(host_dir)]

    bus = await _bus()
    pkg = tmp_path / "pkg"
    valid_skills = pkg / "skills"
    valid_skills.mkdir(parents=True)
    _install(bus, "good-pkg", root=pkg, dirs=["skills"])

    async def crashing(event, ops, event_next):
        raise RuntimeError("user crash")

    bus.register_event_handler(SKILL_REGISTER, crashing, {}, HandlerLevel.USER)
    result = await compose_skill_dirs([str(host_dir)], bus=bus, language="cn")
    assert result == [str(valid_skills.resolve()), str(host_dir)]
    assert "boom" in caplog.text or "user crash" in caplog.text


@pytest.mark.asyncio
async def test_compose_skill_dirs_propagates_cancelled_error() -> None:
    class _CancellingBus:
        async def trigger(self, event):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await compose_skill_dirs(["/host/global"], bus=_CancellingBus(), language="cn")


@pytest.mark.asyncio
async def test_v06_blocks_handwritten_handler_outside_package_root(tmp_path: Path, caplog) -> None:
    bus = await _bus()
    pkg = tmp_path / "pkg"
    outside = tmp_path / "outside"
    pkg.mkdir()
    outside.mkdir()
    host_dir = tmp_path / "host"
    host_dir.mkdir()

    async def bypass_handler(event, ops, event_next):
        output = await event_next(event)
        return SkillRegisterOutput(
            dirs=(
                *output.dirs,
                SkillDirEntry(path=str(outside), package_root=str(pkg), origin="package:manual"),
            ),
        )

    bus.register_event_handler(SKILL_REGISTER, bypass_handler, {}, HandlerLevel.USER)

    result = await compose_skill_dirs([str(host_dir)], bus=bus, language="cn")

    assert result == [str(host_dir)]
    assert "escapes" in caplog.text.lower()


@pytest.mark.asyncio
async def test_skill_register_handler_missing_package_root_fails_open(tmp_path: Path, caplog) -> None:
    handler = skill_register_handler(["skills"])
    event = Event(SKILL_REGISTER, SkillRegisterInput(existing_dirs=("/host/global",), language="cn"))
    base = SkillRegisterOutput(dirs=())

    async def next_handler(_event):
        return base

    result = await handler(event, SimpleNamespace(package_metadata=None), next_handler)

    assert result == base
    assert "package root" in caplog.text.lower()


def test_skill_register_handler_rejects_invalid_dirs_arg() -> None:
    with pytest.raises(TypeError):
        skill_register_handler("skills")  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        skill_register_handler([""])


@pytest.mark.asyncio
async def test_skill_register_handler_blank_package_root_fails_open(caplog) -> None:
    handler = skill_register_handler(["skills"])
    event = Event(SKILL_REGISTER, SkillRegisterInput(existing_dirs=("/host/global",), language="cn"))
    base = SkillRegisterOutput(dirs=())

    async def next_handler(_event):
        return base

    result = await handler(event, SimpleNamespace(package_metadata=PackageMetadata(package_id="p", root="")), next_handler)

    assert result == base
    assert "package root" in caplog.text.lower()


@pytest.mark.asyncio
async def test_compose_skill_dirs_skips_nul_byte_and_blank_package_root(tmp_path: Path, caplog) -> None:
    bus = await _bus()
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    pkg = tmp_path / "pkg"
    valid = pkg / "skills"
    valid.mkdir(parents=True)

    async def bad_entries(event, ops, event_next):
        await event_next(event)
        return SkillRegisterOutput(
            dirs=(
                SkillDirEntry(path="skills\x00bad", package_root=str(pkg), origin="package:nul-path"),
                SkillDirEntry(path=str(valid), package_root="  ", origin="package:blank-root"),
                SkillDirEntry(path=str(valid), package_root=str(pkg), origin="package:good"),
            ),
        )

    bus.register_event_handler(SKILL_REGISTER, bad_entries, {}, HandlerLevel.USER)

    result = await compose_skill_dirs([str(host_dir)], bus=bus, language="cn")

    assert result == [str(valid.resolve()), str(host_dir)]
    assert "package:nul-path" in caplog.text.lower()
    assert "empty package root" in caplog.text.lower()


@pytest.mark.asyncio
async def test_compose_skill_dirs_catches_value_error_during_resolve(tmp_path: Path, monkeypatch, caplog) -> None:
    bus = await _bus()
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    pkg = tmp_path / "pkg"
    valid = pkg / "skills"
    valid.mkdir(parents=True)

    async def bad_entries(event, ops, event_next):
        await event_next(event)
        return SkillRegisterOutput(
            dirs=(SkillDirEntry(path=str(valid), package_root=str(pkg), origin="package:bad-val"),),
        )

    original_resolve = Path.resolve

    def _raising_resolve(self, *args, **kwargs):
        if str(self) == str(valid):
            raise ValueError("embedded null byte")
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _raising_resolve)
    bus.register_event_handler(SKILL_REGISTER, bad_entries, {}, HandlerLevel.USER)

    result = await compose_skill_dirs([str(host_dir)], bus=bus, language="cn")

    assert result == [str(host_dir)]
    assert "resolve failed" in caplog.text.lower()
