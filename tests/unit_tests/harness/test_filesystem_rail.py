# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import os

from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
from openjiuwen.core.sys_operation import (
    LocalWorkConfig,
    OperationMode,
    SysOperationCard,
)
from openjiuwen.harness.rails import _multimodal as multimodal_policy
from openjiuwen.harness.rails import sys_operation_rail as sys_operation_rail_module
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail
from openjiuwen.harness.rails.sys_operation_rail import SysOperationRail
from openjiuwen.harness.schema.config import VisionModelConfig
from openjiuwen.harness.tools import VisualQuestionAnsweringTool
from openjiuwen.harness.tools.filesystem import ReadFileTool


class _AbilityManager:
    def __init__(self) -> None:
        self.cards = {}
        self._owner_id = None

    def add(self, card):
        self.cards[card.name] = card
        return type("_AddResult", (), {"name": card.name, "added": True})()

    def get(self, name: str):
        return self.cards.get(name)

    def remove(self, name: str):
        self.cards.pop(name, None)

    def add_ability(self, card, resource):
        if card.stateless:
            Runner.resource_mgr.add_tool(resource, skip_if_exists=True)
        else:
            if self._owner_id:
                card.id = f"{card.name}_{self._owner_id}"
            Runner.resource_mgr.add_tool(resource, refresh=True)
        return self.add(card)

    def remove_ability(self, name: str):
        card = self.cards.get(name)
        self.remove(name)
        if card is not None and not card.stateless:
            Runner.resource_mgr.remove_tool(card.id)


class _Agent:
    def __init__(
        self,
        *,
        enable_read_image_multimodal: bool | None = True,
        vision_model_config=None,
        registered_cards: dict | None = None,
        model=None,
    ) -> None:
        self.ability_manager = _AbilityManager()
        self.ability_manager.cards.update(registered_cards or {})
        self.system_prompt_builder = type("_Builder", (), {"language": "en"})()
        self.deep_config = type(
            "_Config",
            (),
            {
                "enable_read_image_multimodal": enable_read_image_multimodal,
                "vision_model_config": vision_model_config,
                "model": model,
            },
        )()


def test_sys_operation_rail_adds_no_invoke_callbacks():
    """The rail is init-time only: it adds no hook of its own.

    ``get_callbacks`` collects every hook a subclass overrides -- including one
    overridden with an empty body -- so an empty ``before_invoke`` stub would
    put a no-op back into every round's callback chain. This rail's priority is
    there to order its *init* against other rails', not its callbacks.
    """
    callbacks = SysOperationRail().get_callbacks()

    assert AgentCallbackEvent.BEFORE_INVOKE not in callbacks
    assert AgentCallbackEvent.AFTER_INVOKE not in callbacks


def test_sys_operation_rail_registers_base_tools(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_base_tools",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail()
            rail.set_sys_operation(sys_operation)
            agent = _Agent()

            rail.init(agent)

            expected_cards = {
                "read_file",
                "write_file",
                "edit_file",
                "glob",
                "list_files",
                "grep",
                "bash",
            }
            assert expected_cards.issubset(set(agent.ability_manager.cards))
            if os.name == "nt":
                assert "powershell" in agent.ability_manager.cards
            else:
                assert "powershell" not in agent.ability_manager.cards
            assert "code" not in agent.ability_manager.cards
            assert "audio_transcription" not in agent.ability_manager.cards
            assert "audio_question_answering" not in agent.ability_manager.cards
            assert "audio_metadata" not in agent.ability_manager.cards
            assert "image_ocr" not in agent.ability_manager.cards
            assert "visual_question_answering" not in agent.ability_manager.cards
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_read_only(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_read_only",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail(read_only=True)
            rail.set_sys_operation(sys_operation)
            agent = _Agent()

            rail.init(agent)

            assert {"read_file", "glob", "list_files", "grep", "bash"}.issubset(
                set(agent.ability_manager.cards)
            )
            assert "write_file" not in agent.ability_manager.cards
            assert "edit_file" not in agent.ability_manager.cards
            assert "code" not in agent.ability_manager.cards
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_read_only_without_shell(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_read_only_without_shell",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail(read_only=True, allow_shell=False, with_code_tool=True)
            rail.set_sys_operation(sys_operation)
            agent = _Agent()

            rail.init(agent)

            assert set(agent.ability_manager.cards) == {"read_file", "glob", "list_files", "grep"}
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_writable_without_shell(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_writable_without_shell",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail(read_only=False, allow_shell=False)
            rail.set_sys_operation(sys_operation)
            agent = _Agent()

            rail.init(agent)

            assert set(agent.ability_manager.cards) == {
                "read_file",
                "write_file",
                "edit_file",
                "glob",
                "list_files",
                "grep",
            }
            assert "bash" not in agent.ability_manager.cards
            assert "powershell" not in agent.ability_manager.cards
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_windows_powershell_gated_by_allow_shell(tmp_path, monkeypatch):
    async def _run():
        await Runner.start()
        try:
            monkeypatch.setattr(sys_operation_rail_module.os, "name", "nt")
            card = SysOperationCard(
                id="test_sys_operation_rail_windows_powershell_gate",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail_enabled = SysOperationRail(read_only=True, allow_shell=True)
            rail_enabled.set_sys_operation(sys_operation)
            agent_enabled = _Agent()
            try:
                rail_enabled.init(agent_enabled)
                assert "bash" in agent_enabled.ability_manager.cards
                assert "powershell" in agent_enabled.ability_manager.cards
            finally:
                rail_enabled.uninit(agent_enabled)

            rail_disabled = SysOperationRail(read_only=True, allow_shell=False)
            rail_disabled.set_sys_operation(sys_operation)
            agent_disabled = _Agent()
            try:
                rail_disabled.init(agent_disabled)
                assert "bash" not in agent_disabled.ability_manager.cards
                assert "powershell" not in agent_disabled.ability_manager.cards
            finally:
                rail_disabled.uninit(agent_disabled)
        finally:
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_allow_shell_false_blocks_skill_use_rail_bash_fallback(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_skill_use_rail_no_bash",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            sys_rail = SysOperationRail(read_only=True, allow_shell=False)
            sys_rail.set_sys_operation(sys_operation)
            skill_rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=True)
            skill_rail.set_sys_operation(sys_operation)
            agent = _Agent()

            # Initialize in priority order (SysOperationRail=100, SkillUseRail=95).
            assert sys_rail.priority > skill_rail.priority
            sys_rail.init(agent)
            skill_rail.init(agent)

            assert "bash" not in agent.ability_manager.cards
            assert "powershell" not in agent.ability_manager.cards
            assert {"read_file", "glob", "list_files", "grep", "skill_tool"}.issubset(
                set(agent.ability_manager.cards)
            )
            assert getattr(agent, SysOperationRail.SHELL_DISABLED_ATTR, False) is True
        finally:
            skill_rail.uninit(agent)
            sys_rail.uninit(agent)
            assert getattr(agent, SysOperationRail.SHELL_DISABLED_ATTR, False) is False
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_with_code_tool(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_with_code_tool",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail(with_code_tool=True)
            rail.set_sys_operation(sys_operation)
            agent = _Agent()

            rail.init(agent)

            assert "code" in agent.ability_manager.cards
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_applies_read_image_multimodal_config(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_read_image_multimodal_config",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail()
            rail.set_sys_operation(sys_operation)
            agent = _Agent(enable_read_image_multimodal=False)

            rail.init(agent)

            read_tool = next(tool for tool in rail.tools if isinstance(tool, ReadFileTool))
            assert read_tool.enable_image_multimodal is False
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_keeps_native_multimodal_without_complete_vision_config(
    tmp_path,
):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_keeps_native_without_vision_config",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail()
            rail.set_sys_operation(sys_operation)
            agent = _Agent(registered_cards={"visual_question_answering": object()})

            rail.init(agent)

            read_tool = next(
                tool for tool in rail.tools if isinstance(tool, ReadFileTool)
            )
            assert read_tool.enable_image_multimodal is True
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_keeps_native_with_complete_registered_vision_tool(tmp_path):
    async def _run():
        vision_tool = None
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_prefers_complete_registered_vision_tool",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail()
            rail.set_sys_operation(sys_operation)
            vision_tool = VisualQuestionAnsweringTool(
                vision_model_config=VisionModelConfig(
                    api_key="key",
                    base_url="https://vision.example/v1",
                    model="vision-model",
                ),
                agent_id="vision-agent",
            )
            Runner.resource_mgr.add_tool(vision_tool)
            agent = _Agent(registered_cards={"visual_question_answering": vision_tool.card})

            rail.init(agent)

            read_tool = next(
                tool for tool in rail.tools if isinstance(tool, ReadFileTool)
            )
            assert read_tool.enable_image_multimodal is True
        finally:
            rail.uninit(agent)
            if vision_tool is not None:
                Runner.resource_mgr.remove_tool(vision_tool.card.id)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_keeps_native_with_complete_vision_config(tmp_path):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_prefers_complete_vision_config",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)

            rail = SysOperationRail()
            rail.set_sys_operation(sys_operation)
            agent = _Agent(
                vision_model_config=VisionModelConfig(
                    api_key="key",
                    base_url="https://vision.example/v1",
                    model="vision-model",
                ),
            )

            rail.init(agent)

            read_tool = next(
                tool for tool in rail.tools if isinstance(tool, ReadFileTool)
            )
            assert read_tool.enable_image_multimodal is True
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())


def test_sys_operation_rail_auto_policy_tracks_probe_cache(
    tmp_path,
    monkeypatch,
):
    async def _run():
        await Runner.start()
        try:
            card = SysOperationCard(
                id="test_sys_operation_rail_dynamic_image_probe",
                mode=OperationMode.LOCAL,
                work_config=LocalWorkConfig(work_dir=str(tmp_path)),
            )
            Runner.resource_mgr.add_sys_operation(card)
            sys_operation = Runner.resource_mgr.get_sys_operation(card.id)
            probe_state = {"supported": False}
            monkeypatch.setattr(
                multimodal_policy,
                "get_cached_image_support",
                lambda _model: probe_state["supported"],
            )

            rail = SysOperationRail()
            rail.set_sys_operation(sys_operation)
            agent = _Agent(
                enable_read_image_multimodal=None,
                model=object(),
            )
            rail.init(agent)

            read_tool = next(
                tool for tool in rail.tools if isinstance(tool, ReadFileTool)
            )
            assert read_tool.enable_image_multimodal is False

            probe_state["supported"] = True
            assert read_tool.enable_image_multimodal is True
        finally:
            rail.uninit(agent)
            Runner.resource_mgr.remove_sys_operation(sys_operation_id=card.id)
            await Runner.stop()

    asyncio.run(_run())
