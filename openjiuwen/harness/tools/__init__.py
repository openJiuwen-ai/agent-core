# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Harness tools package.

Keep the public names importable from this package, but resolve each tool
module only when the name is first used: importing this package (for example
through a permission or prompt helper) must not prepare every tool or its
optional dependencies. ``__all__`` is unchanged and every name still resolves
to the same object from the same module.
"""
from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "AudioMetadataTool",
    "AudioQuestionAnsweringTool",
    "AudioTranscriptionTool",
    "BashTool",
    "PowerShellTool",
    "CodeTool",
    "CompressionRecallTool",
    "CronToolContext",
    "ReadFileTool",
    "WriteFileTool",
    "EditFileTool",
    "GlobTool",
    "GrepTool",
    "create_cron_tools",
    "ToolSearchTool",
    "ToolCallTool",
    "ImageOCRTool",
    "ListDirTool",
    "ListSkillTool",
    "ReadFileTool",
    "SkillTool",
    "TodoCreateTool",
    "TodoListTool",
    "TodoModifyTool",
    "TodoGetTool",
    "TodoTool",
    "ToolOutput",
    "VisualQuestionAnsweringTool",
    "VideoUnderstandingTool",
    "WebFetchWebpageTool",
    "WebFreeSearchTool",
    "WebPaidSearchTool",
    "create_web_tools",
    "is_free_search_enabled",
    "is_paid_search_enabled",
    "WriteFileTool",
    "LspTool",
    "LspToolMetadataProvider",
    "create_audio_tools",
    "create_todos_tool",
    "create_vision_tools",
    "EnterPlanModeTool",
    "ExitPlanModeTool",
    "SwitchModeTool",
    "generate_word_slug",
    "get_or_create_plan_slug",
    "resolve_plan_file_path",
    "SESSION_SPAWN_TASK_TYPE",
    "SessionTaskRow",
    "SessionToolkit",
    "SessionsListTool",
    "SessionsSpawnTool",
    "SessionsCancelTool",
    "build_session_tools",
    "TaskTool",
    "create_task_tool",
    "AskUserTool",
    "EnterWorktreeTool",
    "ExitWorktreeTool",
    "WorktreeConfig",
    "WorktreeManager",
]

# name -> (module, exported symbol). The modules are the same ones the package
# imported eagerly before; only the import time changes.
_EXPORTS: dict[str, tuple[str, str]] = {
    "LspToolMetadataProvider": ("openjiuwen.harness.prompts.tools.lsp_tool", "LspToolMetadataProvider"),
    "EnterPlanModeTool": ("openjiuwen.harness.tools.agent_mode_tools", "EnterPlanModeTool"),
    "ExitPlanModeTool": ("openjiuwen.harness.tools.agent_mode_tools", "ExitPlanModeTool"),
    "SwitchModeTool": ("openjiuwen.harness.tools.agent_mode_tools", "SwitchModeTool"),
    "generate_word_slug": ("openjiuwen.harness.tools.agent_mode_tools", "generate_word_slug"),
    "get_or_create_plan_slug": ("openjiuwen.harness.tools.agent_mode_tools", "get_or_create_plan_slug"),
    "resolve_plan_file_path": ("openjiuwen.harness.tools.agent_mode_tools", "resolve_plan_file_path"),
    "AskUserTool": ("openjiuwen.harness.tools.ask_user", "AskUserTool"),
    "ToolOutput": ("openjiuwen.harness.tools.base_tool", "ToolOutput"),
    "CodeTool": ("openjiuwen.harness.tools.code", "CodeTool"),
    "CompressionRecallTool": ("openjiuwen.harness.tools.compression_recall", "CompressionRecallTool"),
    "CronToolContext": ("openjiuwen.harness.tools.cron", "CronToolContext"),
    "create_cron_tools": ("openjiuwen.harness.tools.cron", "create_cron_tools"),
    "EditFileTool": ("openjiuwen.harness.tools.filesystem", "EditFileTool"),
    "GlobTool": ("openjiuwen.harness.tools.filesystem", "GlobTool"),
    "GrepTool": ("openjiuwen.harness.tools.filesystem", "GrepTool"),
    "ListDirTool": ("openjiuwen.harness.tools.filesystem", "ListDirTool"),
    "ReadFileTool": ("openjiuwen.harness.tools.filesystem", "ReadFileTool"),
    "WriteFileTool": ("openjiuwen.harness.tools.filesystem", "WriteFileTool"),
    "LspTool": ("openjiuwen.harness.tools.lsp_tool", "LspTool"),
    "AudioMetadataTool": ("openjiuwen.harness.tools.multimodal", "AudioMetadataTool"),
    "AudioQuestionAnsweringTool": ("openjiuwen.harness.tools.multimodal", "AudioQuestionAnsweringTool"),
    "AudioTranscriptionTool": ("openjiuwen.harness.tools.multimodal", "AudioTranscriptionTool"),
    "ImageOCRTool": ("openjiuwen.harness.tools.multimodal", "ImageOCRTool"),
    "VideoUnderstandingTool": ("openjiuwen.harness.tools.multimodal", "VideoUnderstandingTool"),
    "VisualQuestionAnsweringTool": ("openjiuwen.harness.tools.multimodal", "VisualQuestionAnsweringTool"),
    "create_audio_tools": ("openjiuwen.harness.tools.multimodal", "create_audio_tools"),
    "create_vision_tools": ("openjiuwen.harness.tools.multimodal", "create_vision_tools"),
    "BashTool": ("openjiuwen.harness.tools.shell", "BashTool"),
    "PowerShellTool": ("openjiuwen.harness.tools.shell", "PowerShellTool"),
    "ListSkillTool": ("openjiuwen.harness.tools.skills", "ListSkillTool"),
    "SkillTool": ("openjiuwen.harness.tools.skills", "SkillTool"),
    "SESSION_SPAWN_TASK_TYPE": ("openjiuwen.harness.tools.subagent", "SESSION_SPAWN_TASK_TYPE"),
    "SessionsCancelTool": ("openjiuwen.harness.tools.subagent", "SessionsCancelTool"),
    "SessionsListTool": ("openjiuwen.harness.tools.subagent", "SessionsListTool"),
    "SessionsSpawnTool": ("openjiuwen.harness.tools.subagent", "SessionsSpawnTool"),
    "SessionTaskRow": ("openjiuwen.harness.tools.subagent", "SessionTaskRow"),
    "SessionToolkit": ("openjiuwen.harness.tools.subagent", "SessionToolkit"),
    "TaskTool": ("openjiuwen.harness.tools.subagent", "TaskTool"),
    "build_session_tools": ("openjiuwen.harness.tools.subagent", "build_session_tools"),
    "create_task_tool": ("openjiuwen.harness.tools.subagent", "create_task_tool"),
    "TodoCreateTool": ("openjiuwen.harness.tools.todo", "TodoCreateTool"),
    "TodoGetTool": ("openjiuwen.harness.tools.todo", "TodoGetTool"),
    "TodoListTool": ("openjiuwen.harness.tools.todo", "TodoListTool"),
    "TodoModifyTool": ("openjiuwen.harness.tools.todo", "TodoModifyTool"),
    "TodoTool": ("openjiuwen.harness.tools.todo", "TodoTool"),
    "create_todos_tool": ("openjiuwen.harness.tools.todo", "create_todos_tool"),
    "ToolCallTool": ("openjiuwen.harness.tools.tool_discovery", "ToolCallTool"),
    "ToolSearchTool": ("openjiuwen.harness.tools.tool_discovery", "ToolSearchTool"),
    "WebFetchWebpageTool": ("openjiuwen.harness.tools.web", "WebFetchWebpageTool"),
    "WebFreeSearchTool": ("openjiuwen.harness.tools.web", "WebFreeSearchTool"),
    "WebPaidSearchTool": ("openjiuwen.harness.tools.web", "WebPaidSearchTool"),
    "create_web_tools": ("openjiuwen.harness.tools.web", "create_web_tools"),
    "is_free_search_enabled": ("openjiuwen.harness.tools.web", "is_free_search_enabled"),
    "is_paid_search_enabled": ("openjiuwen.harness.tools.web", "is_paid_search_enabled"),
    "EnterWorktreeTool": ("openjiuwen.harness.tools.worktree", "EnterWorktreeTool"),
    "ExitWorktreeTool": ("openjiuwen.harness.tools.worktree", "ExitWorktreeTool"),
    "WorktreeConfig": ("openjiuwen.harness.tools.worktree", "WorktreeConfig"),
    "WorktreeManager": ("openjiuwen.harness.tools.worktree", "WorktreeManager"),
}

_LAZY_SUBMODULES = {
    "multimodal": "openjiuwen.harness.tools.multimodal",
    "web": "openjiuwen.harness.tools.web",
}


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        module_name, symbol = _EXPORTS[name]
        value = getattr(import_module(module_name), symbol)
        globals()[name] = value
        return value
    if name in _LAZY_SUBMODULES:
        module = import_module(_LAZY_SUBMODULES[name])
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
