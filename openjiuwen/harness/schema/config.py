# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DeepAgent configuration dataclasses."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Union

from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.tool import McpServerConfig, Tool, ToolCard
from openjiuwen.core.foundation.tool.timeout import ToolCallTimeouts, SubagentTimeouts
from openjiuwen.core.kv_cache.kv_cache_config import KVCacheAffinityConfig
from openjiuwen.core.single_agent.rail.base import AgentRail
from openjiuwen.core.single_agent.schema.agent_card import (
    AgentCard,
)
from openjiuwen.core.sys_operation import SysOperation
from openjiuwen.harness.schema.agent_mode import AgentMode
from openjiuwen.harness.security.models import PermissionsSection
from openjiuwen.harness.workspace.workspace import (
    Workspace,
)

if TYPE_CHECKING:
    from openjiuwen.core.single_agent.prompts.builder import PromptSection
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.moa import MoAConfig

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENROUTER_VISION_MODEL = "google/gemini-2.5-pro"
DEFAULT_OPENAI_VISION_MODEL = "gpt-4.1-mini"

DEFAULT_OPENAI_AUDIO_TRANSCRIPTION_MODEL = "gpt-4o-transcribe"
DEFAULT_OPENAI_AUDIO_QA_MODEL = "gpt-4o-audio-preview"
DEFAULT_ACR_BASE_URL = (
    "https://identify-ap-southeast-1.acrcloud.com/v1/identify"
)
DEFAULT_AUDIO_HTTP_TIMEOUT = 20
DEFAULT_MAX_AUDIO_BYTES = 25 * 1024 * 1024


def _parse_int_from_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


@dataclass
class VisionModelConfig:
    """Shared runtime configuration for all DeepAgent vision tools."""

    api_key: str = ""
    base_url: str = DEFAULT_OPENAI_BASE_URL
    model: str = DEFAULT_OPENAI_VISION_MODEL
    max_retries: int = 3
    verify_ssl: bool = True

    @classmethod
    def from_env(cls) -> "VisionModelConfig":
        """Build a vision config from environment variables."""
        api_key = (
            os.getenv("VISION_API_KEY")
            or os.getenv("OPENROUTER_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or ""
        )
        base_url = (
            os.getenv("VISION_BASE_URL")
            or os.getenv("VISION_API_BASE")
            or os.getenv("OPENROUTER_BASE_URL")
            or os.getenv("OPENAI_BASE_URL")
            or DEFAULT_OPENAI_BASE_URL
        )
        model = os.getenv("VISION_MODEL") or os.getenv("VISION_MODEL_NAME")

        if not model:
            if "openrouter.ai" in base_url:
                model = DEFAULT_OPENROUTER_VISION_MODEL
            else:
                model = DEFAULT_OPENAI_VISION_MODEL

        return cls(
            api_key=api_key,
            base_url=base_url,
            model=model,
            max_retries=_parse_int_from_env("VISION_MAX_RETRIES", 3),
            verify_ssl=os.getenv("VISION_SSL_VERIFY", "true").strip().lower() not in ("0", "false", "no"),
        )


def is_vision_model_config_complete(
    config: Optional[VisionModelConfig],
) -> bool:
    """Return whether a vision model config can be used for model calls."""
    if config is None:
        return False
    return bool(
        str(config.api_key or "").strip()
        and str(config.base_url or "").strip()
        and str(config.model or "").strip()
    )


@dataclass
class AudioModelConfig:
    """Shared runtime configuration for all DeepAgent audio tools."""

    api_key: str = ""
    base_url: str = DEFAULT_OPENAI_BASE_URL
    transcription_model: str = DEFAULT_OPENAI_AUDIO_TRANSCRIPTION_MODEL
    question_answering_model: str = DEFAULT_OPENAI_AUDIO_QA_MODEL
    max_retries: int = 3
    http_timeout: int = DEFAULT_AUDIO_HTTP_TIMEOUT
    max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES
    acr_access_key: str = ""
    acr_access_secret: str = ""
    acr_base_url: str = DEFAULT_ACR_BASE_URL

    @classmethod
    def from_env(cls) -> "AudioModelConfig":
        """Build an audio config from environment variables."""
        return cls(
            api_key=(
                os.getenv("AUDIO_API_KEY")
                or os.getenv("OPENAI_API_KEY")
                or ""
            ),
            base_url=(
                os.getenv("AUDIO_BASE_URL")
                or os.getenv("AUDIO_API_BASE")
                or os.getenv("OPENAI_BASE_URL")
                or DEFAULT_OPENAI_BASE_URL
            ),
            transcription_model=(
                os.getenv("AUDIO_TRANSCRIPTION_MODEL")
                or os.getenv("AUDIO_MODEL_NAME")
                or DEFAULT_OPENAI_AUDIO_TRANSCRIPTION_MODEL
            ),
            question_answering_model=(
                os.getenv("AUDIO_QUESTION_ANSWERING_MODEL")
                or os.getenv("AUDIO_MODEL_NAME")
                or DEFAULT_OPENAI_AUDIO_QA_MODEL
            ),
            max_retries=_parse_int_from_env("AUDIO_MAX_RETRIES", 3),
            http_timeout=_parse_int_from_env(
                "AUDIO_HTTP_TIMEOUT",
                DEFAULT_AUDIO_HTTP_TIMEOUT,
            ),
            max_audio_bytes=_parse_int_from_env(
                "AUDIO_MAX_AUDIO_BYTES",
                DEFAULT_MAX_AUDIO_BYTES,
            ),
            acr_access_key=os.getenv("ACR_ACCESS_KEY", ""),
            acr_access_secret=os.getenv("ACR_ACCESS_SECRET", ""),
            acr_base_url=os.getenv("ACR_BASE_URL", DEFAULT_ACR_BASE_URL),
        )


@dataclass
class TaskLoopNoProgressGuardConfig:
    """Guard repeated empty/near-empty no-tool answers in task-loop mode."""

    enabled: bool = True
    max_consecutive_empty_answers: int = 3
    min_answer_chars: int = 20


def resolve_inner_react_max_iterations(max_iterations: Optional[int]) -> int:
    """Map DeepAgentConfig.max_iterations onto the inner ReAct loop cap.

    ``None`` (unconfigured) keeps the inner loop unbounded. An explicit
    integer is used as-is, including when the outer task loop is enabled.
    """
    if max_iterations is None:
        return sys.maxsize
    return int(max_iterations)


@dataclass
class DeepAgentConfig:
    """Runtime configuration for DeepAgent.

    Attributes:
        model: Pre-constructed Model instance for LLM
            calls.
        card: Agent identity card. Its id is a *persistence* identity: it is the
            entity segment of every checkpointer key, so it must stay stable
            across restarts for a session's state to be recoverable.
        tool_registration_mode: Registration path for concrete startup tools.
            ``legacy`` keeps direct AbilityManager registration; ``event``
            routes the supported startup tools through ``tool.register``.
        subagent_registration_mode: Registration path for startup sub-agent
            configurations. ``legacy`` keeps direct static binding; ``event``
            queues selected configurations for ``agent.register``.
        tool_owner_id: Owner id used to qualify this agent's stateful tool
            registrations in the process-global resource manager. Defaults to
            ``card.id``. Set it when several agents legitimately share one card
            identity (e.g. one adapter per session) so their tool instances do
            not overwrite each other under the same id — the checkpointer key
            keeps using ``card.id`` and is unaffected.
        system_prompt: System prompt injected into the
            ReAct agent's prompt template.
        system_prompt_sections: Flat base sections registered directly when
            provided, taking precedence over the system_prompt string.
        context_engine_config: Reserved for P1 context
            engineering configuration. If set, applied
            as the inner ReAct agent's ``ContextEngineConfig``
            when the embedded agent is created.
        kv_cache_affinity_config: KV cache affinity configuration
            applied as the inner ReAct agent's
            ``KVCacheAffinityConfig`` when the embedded agent is created.
        enable_task_loop: Whether to enable the outer
            task loop (P1).
        enable_async_subagent: Enable async subagent mode (default False).
            When True, SubagentRail registers session tools for async subagent spawning;
            when False, it registers synchronous task tools.
        enable_subagent_runtime: Enable persistent subagent runtime tools
            (subagent_spawn/wait/list). Takes precedence over enable_async_subagent.
        add_general_purpose_agent: Add general-purpose agent.
            When True, a general-purpose agent is added as sub-agents.
        max_iterations: Maximum inner ReAct iterations per
            single invoke. ``None`` means unbounded. An explicit
            value is applied even when the outer task loop is enabled.
        on_max_iterations: Exhaustion policy; error by default, or one tool-free
            final_answer, or return_observations.
        max_iterations_hard_limit: Optional positive host ceiling for single-round
            execution; cannot be combined with the outer task loop.
        invocation_log_dir: Optional directory for bounded per-invocation logs.
        subagents: Sub-agent specifications or Sub-agent instance.
        tools: Tool cards mounted on the agent.
        mcps: MCP server configs mounted on the agent.
        workspace: Workspace root for this agent's own artifacts (memory,
            skills view, produced files). NOT the shell working directory —
            see ``cwd``.
        cwd: Working directory shell commands run in and relative paths
            resolve against. Defaults to the workspace root, which keeps the
            single-agent case unchanged. Team members point it at the project
            directory (or their isolated worktree) while keeping their own
            workspace for artifacts.
        project_root: Project identity anchor (repo root). Defaults to
            ``cwd``. Used for access-boundary checks, not for path
            resolution.
        skills: Skill definitions (P1).
        backend: Backend protocol instance (P2).
        sys_operation: System operation.
        completion_timeout: Max seconds to wait for a
            single task-loop iteration to complete.
            Used by the outer loop's wait_completion().
            None means no limit.
        enable_plan_mode: Whether to enable plan mode.
        permissions: Tool permission policy dict (enabled, tools, rules, …); when
            enabled, DeepAgent mounts PermissionInterruptRail automatically.
            常见键结构见 :class:`openjiuwen.harness.security.models.PermissionsSection`。
        permission_host: Optional ToolPermissionHost callbacks (YAML path,
            workspace, hot-reload snapshot, hosted confirmation).
        parallel_tool_calls: Whether or not tool calls are executed in parallel
            (True for parallel, False for sequential)
        stream_model_events: Pass typed model stream updates on to stream callers
            as ``llm_stream_event`` frames (OpenAI Responses API models only).
            Off by default; copied to the inner ReAct agent.
        interrupt_stream_on_steer: Stop a streaming model answer as soon as a
            user instruction (steer) arrives. Off by default; copied to the
            inner ReAct agent.
    """

    model: Optional[Model] = None
    card: Optional[AgentCard] = None
    tool_owner_id: Optional[str] = None
    tool_registration_mode: Literal["legacy", "event"] = "legacy"
    system_prompt: Optional[str] = None
    context_engine_config: Optional[Any] = None
    kv_cache_affinity_config: Optional[KVCacheAffinityConfig] = None
    enable_task_loop: bool = False
    # Optional runtime lifecycle seam. None preserves the native/personal
    # streaming path; Persistent construction supplies a per-binding owner.
    stream_task_lifecycle: Any = None
    enable_async_subagent: bool = False
    enable_subagent_runtime: bool = False
    add_general_purpose_agent: bool = False
    max_iterations: Optional[int] = None
    subagents: Optional[List[SubAgentConfig | "DeepAgent"]] = None
    tools: Optional[List[ToolCard]] = None
    mcps: Optional[List[McpServerConfig]] = None
    workspace: Optional[Workspace] = None
    cwd: Optional[str] = None
    project_root: Optional[str] = None
    skills: Optional[Union[str, List[str]]] = None
    enable_skill_discovery: bool = False
    backend: Optional[Any] = None
    sys_operation: Optional[SysOperation] = None
    auto_create_workspace: bool = True
    completion_timeout: Optional[float] = 600.0
    max_background_system_turns: int = 8
    language: Optional[str] = None
    prompt_mode: Optional[str] = None
    vision_model_config: Optional[VisionModelConfig] = None
    audio_model_config: Optional[AudioModelConfig] = None
    enable_read_image_multimodal: Optional[bool] = None
    rails: Optional[List[AgentRail]] = None
    enable_plan_mode: bool = False
    model_selection: Optional[Dict[Model, str]] = None

    # Progressive tool exposure config
    progressive_tool_enabled: bool = False
    # Default result count for tool_search; the model may override it with limit.
    # The effective value is clamped to 1..20.
    tool_search_limit: int = 5

    # Plan mode config
    default_mode: AgentMode = AgentMode.NORMAL

    # Tool permission guardrail (tiered_policy / interrupt confirm)
    permissions: PermissionsSection | None = None
    permission_host: Any = None

    # Whether or not the inner ReactAgent executes tool calls in parallel.
    parallel_tool_calls: bool = True

    # Auto-mount ToolCallResilienceRail: bounded retry of retryable tool-call
    # failures (transport/timeout markers) via the @rail retry loop. Non-
    # idempotent tools (write/shell/spawn) are never retried. Turn off for
    # deployments that supply their own retry rail or want raw exceptions.
    enable_tool_resilience_rail: bool = True

    # Filesystem sandbox: when True, file ops are restricted to workspace/project root.
    # Subagents inherit the stricter of their own spec and this value.
    restrict_to_work_dir: bool = True
    moa: MoAConfig | None = None

    # Task-loop no-progress guard: stop repeated short answer rounds.
    task_loop_no_progress_guard: TaskLoopNoProgressGuardConfig = field(
        default_factory=lambda: TaskLoopNoProgressGuardConfig()
    )

    # Skill budget: gently truncate skill prompts by dropping whole low-ranked skills.
    skill_budget_max_skills: Optional[int] = None
    skill_budget_max_total_chars: Optional[int] = None

    on_max_iterations: Literal["error", "final_answer", "return_observations"] = "error"
    max_iterations_hard_limit: int | None = None
    invocation_log_dir: str | None = None
    # Keep these additions after the existing fields so legacy positional
    # construction retains its original argument order.
    subagent_registration_mode: Literal["legacy", "event"] = "legacy"
    event_subagent_configs: Optional[List["SubAgentConfig"]] = None
    system_prompt_sections: tuple[PromptSection, ...] | None = None
    tool_call_timeouts: ToolCallTimeouts | dict = field(default_factory=ToolCallTimeouts)
    subagent_timeouts: dict[str, SubagentTimeouts] = field(default_factory=dict)
    rail_registration_mode: Literal["legacy", "event"] = "legacy"
    rail_registration_meta: Optional[dict[str, str]] = None
    stream_model_events: bool = False
    interrupt_stream_on_steer: bool = False

    def __post_init__(self) -> None:
        self.tool_call_timeouts = ToolCallTimeouts.model_validate(self.tool_call_timeouts)
        self.subagent_timeouts = {
            name: SubagentTimeouts.model_validate(value)
            for name, value in self.subagent_timeouts.items()
        }
        if self.tool_registration_mode not in ("legacy", "event"):
            raise ValueError("tool_registration_mode must be legacy or event")
        if self.subagent_registration_mode not in ("legacy", "event"):
            raise ValueError("subagent_registration_mode must be legacy or event")
        if self.rail_registration_mode not in ("legacy", "event"):
            raise ValueError("rail_registration_mode must be legacy or event")
        if self.on_max_iterations not in ("error", "final_answer", "return_observations"):
            raise ValueError("on_max_iterations must be error, final_answer, or return_observations")
        ceiling = self.max_iterations_hard_limit
        if ceiling is not None:
            if self.enable_task_loop:
                raise ValueError("max_iterations_hard_limit requires single-round mode (enable_task_loop=False)")
            if type(ceiling) is not int or ceiling < 1:
                raise ValueError("max_iterations_hard_limit must be a positive integer")
            if (
                self.max_iterations is None
                or type(self.max_iterations) is not int
                or not 1 <= self.max_iterations <= ceiling
            ):
                raise ValueError("max_iterations must be positive and within max_iterations_hard_limit")


@dataclass
class SubAgentConfig:
    """Configuration for a DeepAgent sub-agent."""

    agent_card: AgentCard
    system_prompt: str
    tools: List[Tool | ToolCard] = field(default_factory=list)
    mcps: List[McpServerConfig] = field(default_factory=list)
    model: Optional[Model] = None
    rails: Optional[List[AgentRail]] = None
    skills: Optional[List[str]] = None
    backend: Optional[Any] = None
    workspace: Optional[Workspace] = None
    sys_operation: Optional[SysOperation] = None
    language: Optional[str] = None
    prompt_mode: Optional[str] = None
    # None inherits the parent DeepAgent setting.  Set explicitly when the
    # subagent uses a model with different native image capabilities.
    enable_read_image_multimodal: Optional[bool] = None
    enable_task_loop: bool = False
    max_iterations: Optional[int] = None
    factory_name: Optional[str] = None
    factory_kwargs: dict[str, Any] = field(default_factory=dict)
    enable_plan_mode: bool = False
    parallel_tool_calls: bool = True
    restrict_to_work_dir: bool = True
    display_name: Optional[str] = None
    role: Optional[str] = None
    invocation_log_dir: str | None = None
    # Where this sub-agent comes from: ``preset`` or ``package:<package id>``.
    origin: Optional[str] = None
    # Only direct spec builds have complete capability declarations. Providers
    # resolve their own inputs and must be compared using the effective config.
    declared_capabilities: tuple | None = field(default=None, init=False, repr=False, compare=False)
