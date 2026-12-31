# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""ReActAgent Implementation
ReAct (Reasoning + Acting) paradigm Agent implementation

Created on: 2025-11-25
Author: huenrui1@huawei.com
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import time
import uuid
from contextlib import ExitStack, aclosing, nullcontext
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterable, List, Literal, Optional, Tuple, Union, cast

from pydantic import BaseModel, Field

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, ModelError, build_error, raise_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.single_agent.request_model import prepare_request_agent

try:
    from openjiuwen.harness.tools.browser_move.playwright_runtime.browser_logging import (
        browser_agent_log_info,
    )
except Exception:  # pragma: no cover - browser runtime is optional here
    browser_agent_log_info = None
from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.context_engine import (
    ContextEngine,
    ContextEngineConfig,
    ContextWindow,
    ModelContext,
)
from openjiuwen.core.context_engine.usage import (
    CacheAggregationKey,
    ContextCategory,
    ContextUsageAnalyzer,
    SessionKVCacheAggregator,
    request_usage_from_metadata,
)
from openjiuwen.core.events.builtins.event_types.prompt_compose import (
    PROMPT_COMPOSE,
    PromptComposeInput,
    PromptComposeOutput,
    PromptSectionSpec,
)
from openjiuwen.core.foundation.llm import (
    OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER,
    OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
    OPENJIUWEN_MESSAGE_ORIGIN_METADATA,
    OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA,
    OPENJIUWEN_MESSAGE_SOURCE_KIND_TOOL_RESULT_IMAGES,
    AssistantMessage,
    Model,
    SystemMessage,
    ToolMessage,
    UsageMetadata,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients import uses_responses_api
from openjiuwen.core.foundation.llm.schema.config import (
    LLMApiMode,
    ModelClientConfig,
    ModelRequestConfig,
)
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils.message_attachments import (
    add_tool_attachments,
    observation_dump,
    tool_attachment_rules,
)
from openjiuwen.core.foundation.llm.utils.stream_closing import closing_quietly
from openjiuwen.core.foundation.prompt import PromptTemplate
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.foundation.tool.base import tool_result_image_items
from openjiuwen.core.kv_cache.kv_cache_config import KVCacheAffinityConfig
from openjiuwen.core.kv_cache.kv_cache_metadata import (
    KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV,
    resolve_session_lineage,
)
from openjiuwen.core.session import with_session
from openjiuwen.core.session.agent import Session, create_agent_session
from openjiuwen.core.session.checkpointer.step_storage import StepResume
from openjiuwen.core.session.interaction.base import AgentInterrupt
from openjiuwen.core.session.stream import OutputSchema
from openjiuwen.core.session.stream.base import StreamMode, stream_mode_for_chunk
from openjiuwen.core.single_agent.agents import _model_stream
from openjiuwen.core.single_agent.background_notices import BackgroundNoticeArbiter
from openjiuwen.core.single_agent.base import BaseAgent
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.single_agent.interrupt.handler import ResumeContext, ToolInterruptHandler
from openjiuwen.core.single_agent.interrupt.state import (
    DEFERRED_TOOL_IMAGES_KEY,
    INTERRUPTION_KEY,
    RESUME_START_ITERATION_KEY,
    TOOL_CALLS_STILL_PAUSED_KEY,
    BaseInterruptionState,
    ToolInterruptionState,
)
from openjiuwen.core.single_agent.kv_cache import kv_cache_react_model_call_hook
from openjiuwen.core.single_agent.prompts.builder import (
    PromptSection,
    SystemPromptBuilder,
)
from openjiuwen.core.single_agent.rail.base import (
    MODEL_VISIBLE_OUTPUT_EMITTED_KEY,
    AgentCallbackContext,
    AgentCallbackEvent,
    AgentTerminationReason,
    InvokeInputs,
    ModelCallInputs,
    SteeringDrainInputs,
    UserMessageInputs,
    _NonRetryableRailError,
    bind_usage_attribution,
    bind_usage_invocation_id,
    claim_terminal_frame,
    current_termination_reason,
    current_usage_attribution,
    current_usage_delegation,
    current_usage_invocation_id,
    rail,
    reason_for_result,
    record_termination_reason,
    reset_usage_attribution,
    reset_usage_invocation_id,
    terminal_frame_reason,
    termination_reason_of,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.single_agent.tool_call_events import react_tool_call_scope
from openjiuwen.core.sys_operation.managed_shell import wait_for_cleanup


def _is_model_error(err: BaseError) -> bool:
    """Whether a framework error belongs to the model error family.

    Production model errors are built from ``StatusCode.MODEL_*`` (whose name
    carries the ``MODEL_`` prefix) and map to the generic ``FrameworkError``
    class; an explicitly constructed ``ModelError`` counts as well.
    """
    if isinstance(err, ModelError):
        return True
    status = getattr(err, "status", None)
    return str(getattr(status, "name", "")).startswith("MODEL_")


_IDENTITY_SECTION = "identity"
_SKILLS_SECTION = "legacy_skills"
_IDENTITY_SECTION_PRIORITY = 10
_SKILLS_SECTION_PRIORITY = 90
_PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY = "_openjiuwen_prompt_attachment_commit_callbacks"
_PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY = "_openjiuwen_prompt_attachment_rebuild_callbacks"
_IMAGE_INPUT_SCAN_MAX_DEPTH = 8
# UserMessage metadata: content indexes of tool images the model sees only until
# it answers (multimodal item ``"keep_in_context": False``).
_IMAGE_PARTS_SHOWN_ONCE_METADATA = "_openjiuwen_image_parts_shown_once"
_IMAGE_SHOWN_ONCE_NOTE = "This image was shown once and is no longer attached."
# Key under which a tool image item (a copy) carries the id of the call that made it,
# also while it waits for the paused calls of its turn.
_TOOL_CALL_ID_ITEM_KEY = "_openjiuwen_tool_call_id"
# Above this, the per-stage breakdown of invoke preparation is reported at INFO
# so a slow start shows up without having to enable debug logging. Preparation
# loads interruption state and builds the prompt, which is normal work worth a
# few hundred milliseconds; the bar sits above that so an INFO line means a
# genuine stall. Kept in step with ``SLOW_RAIL_CHAIN_SECONDS``.
SLOW_INVOKE_PREP_SECONDS = 1.0
EMPTY_RESPONSE_MSG = "模型未返回有效内容（空响应），请重试或检查上下文。"
EMPTY_RESPONSE_MAX_RETRIES = 1
_EMPTY_RESPONSE_NOTICE = (
    "[EMPTY_RESPONSE] The previous turn had no content and no tool_calls. "
    "Reply with user-visible content or a tool call."
)
_IMAGE_INPUT_UNSUPPORTED_ERROR_CODES = (
    "invalid_image_input",
    "image_input_unsupported",
    "unsupported_content_type",
    "unsupported_image",
    "unsupported_image_input",
    "unsupported_message_content_type",
)
_IMAGE_INPUT_UNSUPPORTED_ERROR_PATTERNS = (
    "no endpoints found that support image input",
    "does not accept images",
    "does not support image",
    "doesn't accept images",
    "doesn't support image",
    "do not support image",
    "image input is not supported",
    "image input not supported",
    "image_url is not supported",
    "images are not supported",
    "multimodal input is not supported",
    "not support image input",
    "unsupported image",
    "vision is not supported",
)


_SESSION_HEADER_MAX_LENGTH = 256


def _responses_session_kwargs(llm: Any, session: Any, context_session_id: Any) -> dict[str, str]:
    """``session_id`` for a model call in Responses mode, so the provider can reuse its prompt cache.

    The id is the session's cache identity: the session's own id, or a team member's own id
    (all members of a team share one session). Without a session it is the context's session id.
    The client sends it as the ``session_id`` header only to OpenAI's own hosts and the ChatGPT
    login. Chat clients get nothing, because there a ``session_id`` turns on KV-cache affinity
    hints. The id is stripped, and a blank id is left out. An id that can't go out as it is
    (non-ASCII or control characters, or more than 256 characters) goes as a short hash of it,
    so the same id always gives the same header.
    """
    config = getattr(llm, "model_client_config", None)
    if not isinstance(config, ModelClientConfig) or not uses_responses_api(config):
        return {}
    session_id = resolve_session_lineage(session)[0] or context_session_id
    if not isinstance(session_id, str) or not session_id.strip():
        return {}
    session_id = session_id.strip()
    if not (session_id.isascii() and session_id.isprintable() and len(session_id) <= _SESSION_HEADER_MAX_LENGTH):
        session_id = "sha256-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return {"session_id": session_id}


def _summarize_tool_call(tc: Any) -> str:
    """Format a single tool call for logging."""
    if isinstance(tc, dict):
        fn = tc.get("function", {})
        return f"{fn.get('name', '?')}({str(fn.get('arguments', ''))[:100]})"
    fn = getattr(tc, "function", tc)
    name = getattr(fn, "name", getattr(tc, "name", "?"))
    args = str(getattr(fn, "arguments", getattr(tc, "arguments", "")))[:100]
    return f"{name}({args})"


def log_llm_request(
    log: Any,
    messages: Optional[List[Any]],
    tools: Optional[List[Any]],
) -> None:
    """Log LLM request messages and tools."""
    msgs = messages or []
    tool_count = len(tools) if tools else 0
    log.info(f"[LLM] >>> request: msg_count={len(msgs)}, tool_count={tool_count}")
    if UserConfig.is_sensitive():
        return
    for idx, msg in enumerate(msgs):
        if isinstance(msg, dict):
            role = msg.get("role", "")
            content = str(msg.get("content", ""))
            tool_calls = msg.get("tool_calls")
            tool_call_id = msg.get("tool_call_id", "")
        else:
            role = getattr(msg, "role", "")
            content = str(getattr(msg, "content", ""))
            tool_calls = getattr(msg, "tool_calls", None)
            tool_call_id = getattr(msg, "tool_call_id", "")
        parts: List[str] = [f"[LLM]   msg[{idx}] role={role}"]
        if content:
            parts.append(f"content={content[:300]}")
        if tool_calls:
            tc_summary = [_summarize_tool_call(tc) for tc in tool_calls]
            parts.append(f"tool_calls=[{', '.join(tc_summary)}]")
        if tool_call_id:
            parts.append(f"tool_call_id={tool_call_id}")
        log.info(", ".join(parts))


def _write_llm_request_debug_record(
    context: ModelContext | None,
    config: ContextEngineConfig | None,
    *,
    messages: Optional[List[Any]],
    tools: Optional[List[Any]],
    model: str | None,
    provider: str | None,
    request_id: str | None,
    sequence: int | None,
    context_window: Any,
    usage_report: Any = None,
) -> None:
    """Write the final outbound context without affecting model execution."""
    if context is None or config is None or not bool(getattr(config, "enable_context_debug", False)):
        return

    try:
        from openjiuwen.core.context_engine.processor.forked.support.context_debug import (
            write_llm_request_record,
        )

        context_max = None
        context_window_tokens = getattr(context, "context_window_tokens", None)
        if callable(context_window_tokens):
            try:
                context_max = context_window_tokens()
            except Exception:
                context_max = None

        log_path = write_llm_request_record(
            context,
            enabled=True,
            dump_dir=getattr(config, "context_debug_dir", None),
            model=model,
            provider=provider,
            request_id=request_id,
            sequence=sequence,
            messages=messages,
            tools=tools,
            context_window_tokens=context_max,
            system_message_count=len(getattr(context_window, "system_messages", None) or []),
            context_message_count=len(getattr(context_window, "context_messages", None) or []),
            statistic=getattr(context_window, "statistic", None),
            usage_report=usage_report,
        )
        if log_path:
            logger.debug("[ContextDebug] final LLM request written to %s", log_path)
    except Exception:  # pragma: no cover - debug tracing must never break an LLM call
        logger.warning("Failed to write final LLM request context debug record", exc_info=True)


def log_llm_response(log: Any, ai_message: Any) -> None:
    """Log LLM response content and tool calls."""
    usage = getattr(ai_message, "usage_metadata", None)
    usage_str = ""
    if usage:
        usage_str = (
            f", tokens={{input={getattr(usage, 'input_tokens', '?')}, output={getattr(usage, 'output_tokens', '?')}}}"
        )
    if UserConfig.is_sensitive():
        tc_count = len(ai_message.tool_calls) if ai_message.tool_calls else 0
        log.info(
            f"[LLM] <<< response: content_len={len(ai_message.content or '')}, tool_call_count={tc_count}{usage_str}"
        )
    else:
        log.info(f"[LLM] <<< response: content={ai_message.content or ''}{usage_str}")
        if ai_message.tool_calls:
            for tc in ai_message.tool_calls:
                log.info(f"[LLM]   tool_call: {tc.name}({tc.arguments})")


class ReActAgentConfig(BaseModel):
    """ReActAgent Configuration Class

    Attributes:
        max_iterations: Maximum number of ReAct loop iterations
    """

    mem_scope_id: str = Field(default="", description="Memory scope ID")
    model_name: str = Field(default="", description="Model name")
    model_provider: str = Field(default="openai", description="Model provider")
    api_key: str = Field(default="", description="API key")
    api_base: str = Field(default="", description="API base URL")
    custom_headers: Optional[dict[str, Any]] = Field(default=None, description="Additional headers for LLM requests")
    prompt_template_name: str = Field(default="", description="Prompt template name")
    prompt_template: List[Dict] = Field(default_factory=list, description="Prompt template list")

    max_iterations: int = Field(default=5, description="Maximum iterations")
    max_iterations_hard_limit: int | None = Field(default=None, gt=0, description="Host-owned per-invocation ceiling")
    on_max_iterations: Literal["error", "final_answer", "return_observations"] = Field(
        default="error",
        description="Action on iteration exhaustion; final_answer makes one additional tool-free model call",
    )

    llm_return_token_ids: bool = Field(
        default=False, description="Whether to request token IDs from LLM (for RL trajectory collection)"
    )
    llm_logprobs: bool = Field(
        default=False,
        description="Whether to request logprobs from LLM (requires provider support)",
    )
    llm_top_logprobs: int = Field(
        default=1,
        ge=0,
        le=20,
        description="Number of top logprobs per token when llm_logprobs is True (OpenAI: 0–20)",
    )

    # LLM configuration objects (for Model initialization)
    model_client_config: Optional[ModelClientConfig] = Field(default=None, description="Model client configuration")
    model_config_obj: Optional[ModelRequestConfig] = Field(default=None, description="Model request configuration")

    sys_operation_id: Optional[str] = None

    context_engine_config: ContextEngineConfig = Field(
        default=ContextEngineConfig(max_context_message_num=None, default_window_round_num=None),
        description="Context engine configuration",
    )
    kv_cache_affinity_config: KVCacheAffinityConfig = Field(
        default_factory=KVCacheAffinityConfig,
        description="KV cache release and affinity configuration",
    )

    context_processors: List[Tuple[str, BaseModel]] = Field(
        default=None, description="Context processors configuration"
    )

    workspace: Optional[Any] = Field(default=None, description="Workspace instance for filesystem operations")

    parallel_tool_calls: bool = Field(
        default=True,
        description="Whether to execute tool calls in parallel (as opposed to in sequence)",
    )

    retain_tool_facts_on_abort: bool = Field(
        default=False,
        description=(
            "When a turn is cancelled or fails mid-batch, keep the tool calls already issued and the "
            "results already obtained instead of dropping incomplete tool call groups. Calls still without "
            "a result are left for the caller to resolve."
        ),
    )

    stream_model_events: bool = Field(
        default=False,
        description=(
            "Pass typed model stream updates (ModelStreamEvent) on to stream callers as llm_stream_event "
            "frames. Only OpenAI Responses API models give them; other models stream as before."
        ),
    )
    interrupt_stream_on_steer: bool = Field(
        default=False,
        description=(
            "Stop a streaming model answer as soon as a user instruction (steer) arrives, so the turn "
            "takes it at once instead of after the answer. Instructions a rail leaves in the queue for later "
            "model calls don't stop it."
        ),
    )

    def configure_model(self, model_name: str) -> "ReActAgentConfig":
        """Configure model name

        Args:
            model_name: Model name

        Returns:
            self (supports chaining)
        """
        self.model_name = model_name
        return self

    def configure_model_provider(self, provider: str, api_key: str, api_base: str) -> "ReActAgentConfig":
        """Configure model provider details

        Args:
            provider: Model provider name (e.g., "openai")
            api_key: API key
            api_base: API base URL

        Returns:
            self (supports chaining)
        """
        self.model_provider = provider
        self.api_key = api_key
        self.api_base = api_base
        return self

    def configure_prompt(self, prompt_name: str) -> "ReActAgentConfig":
        """Configure prompt template name

        Args:
            prompt_name: Prompt template name

        Returns:
            self (supports chaining)
        """
        self.prompt_template_name = prompt_name
        return self

    def configure_prompt_template(self, prompt_template: List[Dict]) -> "ReActAgentConfig":
        """Configure prompt template directly

        Args:
            prompt_template: Prompt template list, format like
                [{"role": "system", "content": "..."}]

        Returns:
            self (supports chaining)
        """
        self.prompt_template = prompt_template
        return self

    def configure_context_engine(
        self,
        max_context_message_num: Optional[int] = None,
        default_window_round_num: Optional[int] = None,
        enable_reload: bool = False,
    ) -> "ReActAgentConfig":
        """
        Configure the context-engine parameters that control how conversation history
        is truncated and offloaded.

        Parameters
        ----------
        max_context_message_num : int, optional, default 200
            Hard upper bound on the total number of messages kept in the context
            window.  `None` means no hard limit.
        default_window_round_num : int, optional, default 10
            Number of **most-recent conversation rounds** to retain (a round =
            user message → final assistant reply without tool calls).  When set,
            it takes precedence over `default_window_message_num`.  Must be > 0
            if given.
        enable_reload : bool, default False
            Whether the agent is allowed to **automatically reload** messages that
            were previously off-loaded (via hints such as `[[OFFLOAD:...]]`).
            Enable this if you want the model to retrieve long content on demand;
            disable it to keep hints as plain text.
        """
        self.context_engine_config = ContextEngineConfig(
            max_context_message_num=max_context_message_num,
            default_window_round_num=default_window_round_num,
            enable_reload=enable_reload,
        )
        return self

    def configure_kv_cache_affinity(
        self,
        *,
        enable_kv_cache_affinity: bool = False,
    ) -> "ReActAgentConfig":
        """Configure the unified Ascend KV-cache affinity protocol."""
        self.kv_cache_affinity_config = KVCacheAffinityConfig(
            enable_kv_cache_affinity=enable_kv_cache_affinity,
        )
        return self

    def configure_mem_scope(self, mem_scope_id: str) -> "ReActAgentConfig":
        """Configure memory scope ID

        Args:
            mem_scope_id: Memory scope ID

        Returns:
            self (supports chaining)
        """
        self.mem_scope_id = mem_scope_id
        return self

    def configure_max_iterations(self, max_iterations: int) -> "ReActAgentConfig":
        """Configure maximum iterations

        Args:
            max_iterations: Maximum number of ReAct loop iterations

        Returns:
            self (supports chaining)
        """
        self.max_iterations = max_iterations
        return self

    def configure_model_client(
        self,
        provider: str,
        api_key: str,
        api_base: str,
        model_name: str,
        verify_ssl: bool = True,
        *,
        ssl_cert: str | None = None,
        api_mode: Optional[Union[LLMApiMode, str]] = None,
    ) -> "ReActAgentConfig":
        """Configure model client for LLM initialization

        This method creates ModelClientConfig and ModelRequestConfig
        for the Model class initialization.

        Args:
            provider: Model provider name (e.g., "OpenAI", "SiliconFlow")
            api_key: API key
            api_base: API base URL
            model_name: Model name
            verify_ssl: Whether to verify SSL (default True)
            ssl_cert: Optional CA bundle path for verified HTTPS connections.
            api_mode: The API the model is called through: "chat_completions",
                "responses" or "anthropic_messages". Unset means Chat Completions.

        Returns:
            self (supports chaining)
        """
        self.model_provider = provider
        self.api_key = api_key
        self.api_base = api_base
        self.model_name = model_name

        self.model_client_config = ModelClientConfig(
            client_provider=provider,
            api_key=api_key,
            api_base=api_base,
            verify_ssl=verify_ssl,
            ssl_cert=ssl_cert,
            custom_headers=self.custom_headers,
            api_mode=api_mode,
        )
        if self.model_config_obj is None:
            self.model_config_obj = ModelRequestConfig(model_name=model_name)
        else:
            self.model_config_obj.model_name = model_name
        return self

    def configure_custom_headers(
        self,
        custom_headers: Optional[dict[str, Any]] = None,
    ) -> "ReActAgentConfig":
        """Configure additional headers sent with each model request.

        Args:
            custom_headers: Additional headers sent with each model request

        Returns:
            self (supports chaining)
        """
        self.custom_headers = custom_headers
        if self.model_client_config is not None:
            self.model_client_config.custom_headers = custom_headers
        return self

    def configure_context_processors(self, processors: List[Tuple[str, BaseModel]]) -> "ReActAgentConfig":
        self.context_processors = processors
        return self

    def configure_parallel_tool_calls(self, parallel_tool_calls: bool) -> "ReActAgentConfig":
        self.parallel_tool_calls = parallel_tool_calls
        return self


@dataclass
class WorkflowInterruptEntry:
    """Per-workflow interruption record."""

    tool_call: Any
    component_ids: List[str]
    workflow_execution_state: Any
    collected_input: Any = None  # None means not yet collected


class InterruptionState(BaseInterruptionState):
    """Workflow interruption state for resume support.

    interrupted_workflows: per-workflow entries keyed by workflow_id
    pending_workflow_id: workflow_id currently waiting for user feedback
    pending_component_id: component_id currently waiting for user feedback
    original_query: the original user query from the first invoke (before any resume)
    """

    interrupted_workflows: Dict[str, WorkflowInterruptEntry]
    pending_workflow_id: str
    pending_component_id: str


# Check of one final model request: None lets the call go ahead; a result dict ends the round
# without calling the model (see ReActAgent.set_final_request_check).
FinalRequestCheck = Callable[[AgentCallbackContext], Awaitable[Optional[Dict[str, Any]]]]


@dataclass(frozen=True)
class _AbortPersistResult:
    """Outcome of persisting the cleaned context after an abort.

    ``steps_closed`` tells ``invoke`` that the abort path already closed this
    run's step track, so its ``finally`` must not close it a second time after
    ``commit`` has cleared the records.
    """

    persisted: bool
    steps_closed: bool = False


class _PromptAttachmentRecoveryError(_NonRetryableRailError):
    """The final request could not recover its required attachment snapshot."""


class ReActAgent(BaseAgent):
    """ReAct paradigm Agent implementation
    ReAct loop: Reasoning -> Acting -> Observation -> Repeat

    Input format (compatible with legacy):
        {"query": "user question", "conversation_id": "session_123"}

    Output format (compatible with legacy):
        invoke: {"output": "response content", "result_type": "answer|error"}
        stream: yields OutputSchema objects

    Note:
        This agent currently does not support Runner.run_agent().
        Use agent.invoke() directly with a session parameter.
    """

    def __init__(
        self,
        card: AgentCard,
    ):
        """Initialize ReActAgent

        Args:
            card: Agent card (required)
        """
        self._config = self._create_default_config()
        # Get sys_operation if configured
        sys_operation = None
        if self._config.sys_operation_id:
            from openjiuwen.core.runner import Runner

            sys_operation = Runner.resource_mgr.get_sys_operation(self._config.sys_operation_id)
        self.context_engine = ContextEngine(
            self._config.context_engine_config,
            workspace=self._config.workspace,
            sys_operation=sys_operation,
        )
        self._llm = None
        self.prompt_builder: SystemPromptBuilder = SystemPromptBuilder()
        self.system_prompt_builder: SystemPromptBuilder = self.prompt_builder
        self._usage_build_context: Any = None
        self._usage_agent_id: str | None = None
        super().__init__(card)
        self._hitl_handler = ToolInterruptHandler(self)
        self._request_model_lease = None
        self._ability_manager.set_context_engine(self.context_engine)
        self._kv_cache_model_call_hook = kv_cache_react_model_call_hook.KVCacheModelCallHook()
        self._context_usage_aggregator = SessionKVCacheAggregator()
        self._context_usage_sequences: dict[str, int] = {}
        # The ability manager contains every registered tool, while the final
        # model window may expose a filtered subset after Swarm/Core rails run.
        # Manual context snapshots reuse the last finalized model tool list so
        # their tool-token estimate matches the immediately preceding request.
        self._last_model_tools: list[ToolInfo] | None = None
        # Per-session results of the running tool batch, kept until they are written to the context
        # (retain_tool_facts_on_abort only).
        self._tool_fact_journals: Dict[str, Dict[str, ToolMessage]] = {}
        self.background_notices: BackgroundNoticeArbiter | None = None
        # Optional per-instance check of each final model request; off unless installed.
        self._final_request_check: Optional[FinalRequestCheck] = None

    def set_final_request_check(self, check: Optional["FinalRequestCheck"]) -> None:
        """Install the check of each final model request on this instance, or remove it with None.

        The check runs inside every model call attempt, after the final system prompt, window
        messages and tool definitions are built and before the provider is called. It returns None
        to let the call go ahead, or a result dict that ends this round without calling the model,
        the way a force-finish result does. It is not an exception, so no rail retry and no model
        exception recovery follow it; cancellation still propagates.
        """
        self._final_request_check = check

    def set_runtime_context(
        self,
        *,
        usage_build_context: Any = None,
        usage_agent_id: str | None = None,
    ) -> None:
        """Set host-owned usage attribution for nested harness execution."""
        self._usage_build_context = usage_build_context
        self._usage_agent_id = usage_agent_id

    async def _final_request_finish(self, ctx: AgentCallbackContext) -> Optional[Dict[str, Any]]:
        """The installed check's result for this final request; None when none is installed or it allows the call."""
        check = self._final_request_check
        return None if check is None else await check(ctx)

    def _create_default_config(self) -> ReActAgentConfig:
        """Create default configuration"""
        return ReActAgentConfig()

    @staticmethod
    def _resolve_context_engine_model_name(config: ReActAgentConfig) -> str:
        candidates = (
            getattr(config, "model_name", None),
            getattr(getattr(config, "model_config_obj", None), "model_name", None),
            getattr(getattr(config, "model_client_config", None), "model_name", None),
        )
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return ""

    @staticmethod
    def _resolve_context_engine_model_provider(config: ReActAgentConfig) -> str:
        """Resolve provider from the direct config or its model client."""
        configured = str(getattr(config, "model_provider", None) or "").strip()
        client_provider = getattr(getattr(config, "model_client_config", None), "client_provider", None)
        client_provider = getattr(client_provider, "value", client_provider)
        client_provider = str(client_provider or "").strip()
        # ``openai`` is the historical ReActAgent default. Prefer the actual
        # client provider when the caller did not override that default.
        if client_provider and (not configured or configured.lower() == "openai"):
            return client_provider
        return configured

    @classmethod
    def _with_context_engine_model_name(cls, config: ReActAgentConfig) -> ReActAgentConfig:
        context_config = config.context_engine_config
        configured_model_name = getattr(context_config, "model_name", None)
        if isinstance(configured_model_name, str) and configured_model_name.strip():
            return config
        context_updates = {}

        if not getattr(context_config, "model_name", None):
            model_name = cls._resolve_context_engine_model_name(config)
            if model_name:
                context_updates["model_name"] = model_name

        if not getattr(context_config, "model_provider", None):
            model_provider = cls._resolve_context_engine_model_provider(config)
            if model_provider:
                context_updates["model_provider"] = model_provider

        if not context_updates:
            return config

        return config.model_copy(update={"context_engine_config": context_config.model_copy(update=context_updates)})

    @classmethod
    def _with_context_engine_model_window(cls, config: ReActAgentConfig) -> ReActAgentConfig:
        """Attach the selected model's window without overriding a global value."""
        model_config = getattr(config, "model_config_obj", None)
        model_context_window = getattr(model_config, "context_window", None)
        context_config = config.context_engine_config
        if not (isinstance(model_context_window, int) and model_context_window > 0):
            # No model metadata is available. Preserve an explicit context
            # engine override instead of clearing it during configure().
            return config

        if getattr(context_config, "model_context_window_tokens_override", None) == model_context_window:
            return config

        return config.model_copy(
            update={
                "context_engine_config": context_config.model_copy(
                    update={
                        "model_context_window_tokens_override": model_context_window,
                    }
                )
            }
        )

    def configure(self, config: ReActAgentConfig) -> "BaseAgent":
        """Set configuration

        Args:
            config: ReActAgentConfig configuration object

        Returns:
            self (supports chaining)

        Note:
            After config update, context_engine and memory_scope
            will be updated accordingly
        """
        config = self._with_context_engine_model_name(config)
        config = self._with_context_engine_model_window(config)
        old_config = self._config
        self._config = config
        self._last_model_tools = None
        kv_config_changed = old_config.kv_cache_affinity_config != config.kv_cache_affinity_config

        # Reset LLM if model config changed
        if (
            old_config.model_provider != config.model_provider
            or old_config.api_key != config.api_key
            or old_config.api_base != config.api_base
        ):
            self._llm = None
            self._kv_cache_model_call_hook.reset_warnings()
        elif kv_config_changed:
            self._kv_cache_model_call_hook.reset_warnings()

        # Get sys_operation from Runner.resource_mgr if sys_operation_id is configured
        sys_operation = None
        if config.sys_operation_id:
            from openjiuwen.core.runner import Runner

            sys_operation = Runner.resource_mgr.get_sys_operation(config.sys_operation_id)

        # Update context_engine if context settings or runtime dependencies changed.
        context_engine_runtime_changed = (
            old_config.context_engine_config != config.context_engine_config
            or old_config.workspace != config.workspace
            or old_config.sys_operation_id != config.sys_operation_id
        )
        if context_engine_runtime_changed:
            self.context_engine = ContextEngine(
                config.context_engine_config,
                workspace=config.workspace,
                sys_operation=sys_operation,
            )
            self._ability_manager.set_context_engine(self.context_engine)
        # Reset sys operation id if changed
        if old_config.sys_operation_id != config.sys_operation_id:
            self.lazy_init_skill()

        # Always rebuild prompt_builder from prompt_template so it reflects the
        # new config. DeepAgent will replace this with the shared builder after
        # calling configure().
        system_content = "\n\n".join(
            msg["content"] for msg in config.prompt_template if msg.get("role") == "system" and msg.get("content")
        )
        self.prompt_builder = SystemPromptBuilder()
        self.system_prompt_builder = self.prompt_builder
        self.add_prompt_builder_section(
            _IDENTITY_SECTION,
            system_content,
            priority=_IDENTITY_SECTION_PRIORITY,
        )

        return self

    def update_model_context(
        self,
        *,
        model_name: Optional[str] = None,
        context_window_tokens: Optional[int] = None,
        model: Optional[Model] = None,
        model_config: Any = None,
        model_client_config: Any = None,
    ) -> None:
        """Refresh selected-model metadata and cached compressor bindings."""
        if model is None:
            candidate = self._llm
            candidate_name = getattr(getattr(candidate, "model_config", None), "model_name", None)
            if not model_name or not candidate_name or str(candidate_name) == str(model_name):
                model = candidate
        if model is not None:
            model_config = model_config or getattr(model, "model_config", None)
            model_client_config = model_client_config or getattr(model, "model_client_config", None)

        model_provider = getattr(model_client_config, "client_provider", None)
        model_provider = getattr(model_provider, "value", model_provider)
        context_updates = {
            "model_name": model_name or None,
            "model_context_window_tokens_override": (
                context_window_tokens if isinstance(context_window_tokens, int) and context_window_tokens > 0 else None
            ),
        }
        if model_provider:
            context_updates["model_provider"] = str(model_provider)
        self._config.context_engine_config = self._config.context_engine_config.model_copy(update=context_updates)
        self.context_engine.update_model_context(
            model_name=model_name,
            context_window_tokens=context_window_tokens,
            model=model,
            model_config=model_config,
            model_client_config=model_client_config,
        )

    def activate_request_model(self):
        """Enter the request binding on this view without exposing its lease."""
        if self._request_model_lease is None:
            raise PermissionError("Missing request model binding")
        return self._request_model_lease.activate()

    def create_request_view(self, lease):
        # Share tools/rails but never write model fields or context caches on the owner.
        from copy import copy

        view = copy(self)
        # BaseAgent installs instance wrappers bound to the original agent. The
        # public entry has already run them. Dispatch the inner call on the view.
        view.__dict__.pop("invoke", None)
        view.__dict__.pop("stream", None)
        view._hitl_handler = ToolInterruptHandler(view)
        view._config = self._config.model_copy()
        affinity = lease.binding.kv_cache_affinity_config
        if affinity is not None:
            view._config.kv_cache_affinity_config = affinity
        if affinity is not None and self._config.context_processors:
            view._config.context_processors = [
                (name, config.model_copy(update={"enable_kv_cache_affinity": affinity.enable_kv_cache_affinity}))
                if hasattr(config, "enable_kv_cache_affinity") else (name, config)
                for name, config in self._config.context_processors
            ]
        view.context_engine = self.context_engine.for_request(view._config.context_engine_config)
        if not getattr(lease.binding.model.model_config, "model_name", None):
            raise ValueError("Missing request model name")
        view.set_llm(lease.binding.model)
        if lease.binding.context_window:
            view.update_model_context(model_name=view._config.model_name, model=lease.binding.model,
                                      context_window_tokens=lease.binding.context_window)
        view._request_model_lease = lease
        return view

    def set_llm(self, llm: Model) -> None:
        """Set LLM model instance directly.

        Args:
            llm: Pre-built Model instance to use.
        """
        self._llm = llm
        self._last_model_tools = None
        model_config = getattr(llm, "model_config", None)
        model_client_config = getattr(llm, "model_client_config", None)
        model_name = getattr(model_config, "model_name", None)
        if not isinstance(model_name, str) or not model_name.strip():
            return

        # ``set_llm`` is also used by model-selection rails, which switch the
        # provider object without going through DeepAgent's configuration
        # reload path. Keep the agent metadata and cached context processors
        # synchronized at that boundary.
        self._config.model_name = model_name
        if model_client_config is not None:
            self._config.model_client_config = model_client_config
            provider = getattr(model_client_config, "client_provider", None)
            provider = getattr(provider, "value", provider)
            if provider:
                self._config.model_provider = str(provider)
        if model_config is not None:
            self._config.model_config_obj = model_config
        context_window_tokens = getattr(model_config, "context_window", None)
        self.update_model_context(
            model_name=model_name,
            context_window_tokens=(
                context_window_tokens if isinstance(context_window_tokens, int) and context_window_tokens > 0 else None
            ),
            model=llm,
            model_config=model_config,
            model_client_config=model_client_config,
        )

    def get_llm(self) -> Model:
        """Return the current model, initializing it lazily when needed.

        Raises:
            ValueError: If model_client_config is not configured.
        """
        return self._get_llm()

    def _get_llm(self) -> Model:
        """Get LLM instance (lazy initialization)

        Returns:
            Model instance

        Raises:
            ValueError: If model_client_config is not configured
        """
        if self._llm is None:
            if self._config.model_client_config is None:
                raise ValueError("model_client_config is required. Use configure_model_client() to set it.")
            self._llm = Model(
                model_client_config=self._config.model_client_config, model_config=self._config.model_config_obj
            )
        return self._llm

    def add_prompt_builder_section(
        self,
        name: str,
        content: Optional[str],
        *,
        priority: int,
        category: str | None = None,
        carrier: str = "system_message",
    ) -> None:
        """Add/update one text section, or remove it when content is empty."""
        text = (content or "").strip()
        if not text:
            self.prompt_builder.remove_section(name)
            return

        self.prompt_builder.add_section(
            PromptSection(
                name=name,
                content={"cn": text, "en": text},
                priority=priority,
                category=category,
                carrier=carrier,
            )
        )

    def _build_rendered_system_prompt(
        self,
        inputs: Any,
        extra_render_fields: Optional[Dict[str, str]] = None,
    ) -> str:
        """Render system prompt_template messages and join them into one string."""
        system_messages = [
            SystemMessage(role=msg["role"], content=msg["content"])
            for msg in self._config.prompt_template
            if msg.get("role") == "system" and isinstance(msg.get("content"), str)
        ]
        self._render_system_messages(
            system_messages,
            inputs,
            extra_render_fields=extra_render_fields,
        )
        return "\n\n".join(msg.content for msg in system_messages if isinstance(msg.content, str) and msg.content)

    async def _update_skill_prompt_builder_section(
        self,
        rendered_system_prompt: str,
    ) -> None:
        """Update skills section on prompt_builder in the invoke-stage flow."""
        if self._skill_util is None:
            return

        # Skills are injected whenever any skill is registered; an empty
        # rendered system prompt must not silently drop the skills section.
        if not self._skill_util.has_skill():
            self.prompt_builder.remove_section(_SKILLS_SECTION)
            return

        await self._warn_missing_skill_read_file_tool()
        self.add_prompt_builder_section(
            _SKILLS_SECTION,
            self._skill_util.get_skill_prompt(),
            priority=_SKILLS_SECTION_PRIORITY,
            category=ContextCategory.SKILLS.value,
        )

    async def _admit_user_message(
        self,
        ctx: AgentCallbackContext,
        context: ModelContext,
        parts: List[str],
        *,
        source: str,
        prefix: str = "",
    ) -> None:
        """Join one batch of consumed inputs into the conversation, rails first.

        Every input the agent consumes -- a new round's query, the follow-ups
        that queued up while it was busy, a batch of steering messages, a
        resumed workflow interrupt -- lands here. ON_USER_MESSAGE fires on the
        list, *before* it is joined, so a rail still sees the individual inputs
        and can drop a whole one that a later entry supersedes. This is the one
        moment a rail can treat them as *inputs*: joined and written, they are
        ordinary history, subject to compaction, and can no longer be located by
        position.

        Args:
            ctx: Callback context; ``inputs`` carries the part list for rails.
            context: Model context the joined message is written into.
            parts: The queued inputs, oldest first. Handed to rails as a mutable
                list and consumed afterwards, so rails may reorder, drop or
                prepend entries.
            source: Which input path this came from (see UserMessageInputs).
            prefix: Literal text put in front of the joined body (the steering
                marker). It is not a part, so a rail prepending at index 0
                lands after it rather than displacing it.
        """
        previous_inputs = ctx.inputs
        ctx.inputs = UserMessageInputs(parts=parts, source=source)
        try:
            await ctx.fire(AgentCallbackEvent.ON_USER_MESSAGE)
        finally:
            ctx.inputs = previous_inputs
        if not parts:
            return
        attachment_manager = getattr(self, "prompt_attachment_manager", None)
        if getattr(attachment_manager, "group_after_user_message", False) is not True:
            await self._sync_prompt_attachments(ctx, context)
        body = "\n".join(parts)
        await context.add_messages(
            UserMessage(
                content=f"{prefix}{body}",
                metadata={
                    OPENJIUWEN_MESSAGE_ORIGIN_METADATA: OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER,
                    OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: source,
                },
            )
        )

    async def _drain_steering_batch(self, ctx: AgentCallbackContext) -> List[str]:
        """Take the share of the steering backlog this model call absorbs.

        Everything queued used to go into one message. That is right when a
        couple of instructions piled up, and wrong when a member comes back to
        a stack of them: they arrive fused into a single turn the model has to
        act on all at once. So the size of the batch is a policy question, and
        BEFORE_STEERING_DRAIN asks the rails before the queue is touched --
        deciding afterwards would mean taking everything and pushing the
        surplus back behind whatever arrived in the meantime.

        What the rails hold back stays queued, in order. Nothing else is needed
        to deliver it: the loop already keeps iterating while steering is
        pending, so the next model call picks up where this one stopped.

        Args:
            ctx: Callback context; carries the bound queue and the rails.

        Returns:
            The messages to admit now, oldest first; empty when nothing is
            queued, which also means no event was fired.
        """
        queue = ctx.steering_queue
        if queue is None or not ctx.has_pending_steering():
            return []
        previous_inputs = ctx.inputs
        ctx.inputs = SteeringDrainInputs(pending=ctx.steering_pending_count())
        try:
            await ctx.fire(AgentCallbackEvent.BEFORE_STEERING_DRAIN)
            limit = ctx.inputs.limit
        finally:
            ctx.inputs = previous_inputs
        return ctx.drain_steering(limit)

    def _extract_user_parts(self, ctx: AgentCallbackContext, user_input: Any) -> List[str]:
        """Normalize a round's query into the input list ON_USER_MESSAGE sees.

        A round may be driven by several inputs that queued up together; the
        caller hands those over unjoined so rails still see the seams. The
        query itself is the same content already joined, and is the single
        input in every other case.
        """
        parts = ctx.extra.get("_input_parts")
        if parts:
            return [str(part) for part in parts]
        return [self._extract_user_text(user_input)]

    def _build_preview_messages(self, context: ModelContext) -> List[Any]:
        """Build a lightweight preview of the current model input messages."""
        preview_messages = copy.deepcopy(context.get_messages())
        preview_system_prompt = self.prompt_builder.build()
        if preview_system_prompt:
            preview_messages.insert(0, SystemMessage(content=preview_system_prompt))
        return preview_messages

    async def _execute_model_step(
        self,
        ctx: AgentCallbackContext,
        context: ModelContext,
        tools: Optional[List[ToolInfo]],
    ) -> AssistantMessage:
        """Fire before_model_call rails then invoke the LLM.

        get_context_window is deferred to _railed_model_call so that
        ContextProcessor sees the final system message after all
        BEFORE_MODEL_CALL rails have updated self.prompt_builder.

        Args:
            ctx: Shared AgentCallbackContext for this invoke
            context: Current ModelContext
            tools: Tool definitions

        Returns:
            AssistantMessage from LLM
        """
        ctx.inputs = ModelCallInputs(
            messages=self._build_preview_messages(context),
            tools=list(tools) if tools else None,
            model_context=context,
            react_iteration=int(ctx.extra.get("_react_iteration", 0) or 0),
        )

        finalizing = bool(ctx.extra.get("_finalizing_max_iterations"))
        rail_attempt_cap = {"_rail_max_attempts": 1} if finalizing else {}
        # A new model call: its streamed attempts are counted from 0 again.
        ctx.extra.pop(_model_stream.ATTEMPT_KEY, None)
        try:
            ai_message = await self._railed_model_call(ctx, **rail_attempt_cap)
        except _PromptAttachmentRecoveryError:
            raise
        except Exception as exc:
            if ctx.extra.get("_model_exception_recovery_attempted"):
                raise

            try:
                recovered = await self._recover_from_model_exception(
                    ctx,
                    context=context,
                    exception=exc,
                )
            except Exception as recovery_exc:
                logger.warning(
                    "Model exception recovery hook failed; preserving the original model exception: %s",
                    recovery_exc,
                    exc_info=True,
                )
                raise exc from recovery_exc

            if not recovered:
                raise

            # The recovery hook is allowed to mutate the context. Rebuild the
            # preview before running BEFORE_MODEL_CALL rails for the retry.
            ctx.extra["_model_exception_recovery_attempted"] = True
            ctx.inputs = ModelCallInputs(
                messages=self._build_preview_messages(context),
                tools=list(tools) if tools else None,
                model_context=context,
                react_iteration=int(ctx.extra.get("_react_iteration", 0) or 0),
            )
            ai_message = await self._railed_model_call(ctx, **rail_attempt_cap)
        finally:
            ctx.extra.pop(_PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY, None)

        if not isinstance(ai_message, AssistantMessage):
            return ai_message

        log_llm_response(logger, ai_message)

        return ai_message

    @staticmethod
    def _next_turn_step(ctx: AgentCallbackContext) -> tuple[str, int] | None:
        turn_state = ctx.extra.get("_turn_state")
        if turn_state is None:
            return None
        turn_id = getattr(turn_state, "turn_id", None)
        if not isinstance(turn_id, str) or not turn_id:
            return None
        step_index = getattr(turn_state, "step_index", None)
        if not isinstance(step_index, int) or isinstance(step_index, bool):
            return None
        if step_index < 0:
            return None
        turn_state.step_index = step_index + 1
        return turn_id, step_index

    async def _call_model(
        self,
        ctx: AgentCallbackContext,
        context: ModelContext,
        tools: Optional[List[ToolInfo]],
    ) -> object:
        """Run one model step directly or through the active turn event bus."""
        from openjiuwen.core.events import Event
        from openjiuwen.core.events.builtins.event_types.turn import (
            TURN_STEP,
            TurnStepInput,
            TurnStepTriggerContext,
            apply_turn_step_output,
            build_turn_step_message,
            turn_step_core_executed,
            validate_turn_step_identity,
        )
        from openjiuwen.core.runner import Runner

        step = self._next_turn_step(ctx)
        bus = Runner.get_extension_bus()
        if step is None or bus is None:
            return await self._execute_model_step(ctx, context, tools)

        turn_id, index = step
        step_input = TurnStepInput(
            turn_id=turn_id,
            index=index,
            model=str(self._config.model_name or ""),
            agent_id=getattr(self.card, "id", None),
        )

        async def execute_step(final_input: TurnStepInput) -> object:
            if final_input != step_input:
                raise_error(
                    StatusCode.EVENTS_PAYLOAD_INVALID,
                    reason="turn.step input cannot be modified",
                )
            return await self._execute_model_step(ctx, context, tools)

        trigger_context = TurnStepTriggerContext(execute_step=execute_step)
        output = await bus.trigger(
            Event(TURN_STEP, step_input),
            ctx.session,
            trigger_context=trigger_context,
        )
        step_output = validate_turn_step_identity(output, turn_id, index)

        if not turn_step_core_executed(trigger_context):
            message = build_turn_step_message(
                step_output,
                turn_id=turn_id,
                index=index,
            )
            ctx.inputs.response = message
            return message

        original = trigger_context.original_result
        if not isinstance(original, AssistantMessage):
            return original

        message = apply_turn_step_output(
            original,
            step_output,
            turn_id=turn_id,
            index=index,
        )
        ctx.inputs.response = message
        return message

    async def _recover_from_model_exception(
        self,
        ctx: AgentCallbackContext,
        *,
        context: ModelContext,
        exception: Exception,
    ) -> bool:
        """Extension point for context-aware recovery before one model retry.

        ContextEngine recognizes provider context-window errors, actively
        compresses the context when a configured processor can change it, and
        returns ``True`` to retry the same ReAct model step. Returning
        ``False`` leaves the original exception untouched.
        """
        # Inspect the instance without triggering dynamic ``__getattr__`` hooks
        # on mocks/proxies. This still honors a method explicitly installed on
        # the instance as well as the normal ContextEngine class method.
        recover_descriptor = inspect.getattr_static(
            self.context_engine,
            "recover_from_model_exception",
            None,
        )
        if recover_descriptor is None:
            return False

        recover = getattr(self.context_engine, "recover_from_model_exception", None)
        if not callable(recover):
            return False

        return bool(
            await recover(
                context_id=context.context_id(),
                session=ctx.session,
                context=context,
                exception=exception,
                streaming=bool(ctx.extra.get("_streaming")),
                stream_chunks_emitted=int(ctx.extra.get("_stream_chunks_emitted", 0) or 0),
            )
        )

    def _build_context_window_kwargs(
        self,
        ctx: AgentCallbackContext,
        final_system: List[SystemMessage],
    ) -> dict:
        """Build the final ContextWindow inputs after model-call rails run.

        Prompt attachments are persisted as marked ``UserMessage`` entries in
        conversation order: the first snapshot is synchronized before the
        first user message, and later changes are synchronized immediately
        before the model call.  The active model provider may replace those
        marked entries in place with ``SystemMessage`` through a call-level
        mutator; ordinary user messages remain in ``context_messages``.
        """
        return {
            "system_messages": final_system,
            "tools": ctx.inputs.tools if ctx.inputs.tools else None,
        }

    async def _sync_prompt_attachments(
        self,
        ctx: AgentCallbackContext,
        context: ModelContext,
        *,
        force_snapshot: bool = False,
    ) -> None:
        """Append changed prompt attachments to conversation history."""
        manager = getattr(self, "prompt_attachment_manager", None)
        sync_to_context = getattr(manager, "sync_to_context", None)
        if not callable(sync_to_context):
            return
        session = ctx.session
        session_id = session.get_session_id() if session is not None else context.session_id()
        agent_id = session.get_agent_id() if isinstance(session, Session) else None
        if force_snapshot or await self._needs_prompt_attachment_recovery(ctx, context):
            await self._rebuild_prompt_attachments(ctx)
            try:
                await sync_to_context(context, session_id, agent_id=agent_id or None, force_snapshot=True)
            except Exception as exc:  # noqa: BLE001 - propagate a request preparation failure
                raise _PromptAttachmentRecoveryError(f"failed to write prompt attachment snapshot: {exc}") from exc
        else:
            try:
                await sync_to_context(context, session_id, agent_id=agent_id or None)
            except Exception as exc:  # noqa: BLE001 - preserve legacy best-effort updates
                logger.warning(
                    "[ReActAgent] prompt attachment history sync failed: %s",
                    exc,
                    exc_info=True,
                )
                return

        callbacks = ctx.extra.pop(_PROMPT_ATTACHMENT_COMMIT_CALLBACKS_KEY, [])
        if not isinstance(callbacks, list):
            return
        for callback in callbacks:
            if not callable(callback):
                continue
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - callback failures must not block the model
                logger.warning(
                    "[ReActAgent] prompt attachment delivery callback failed: %s",
                    exc,
                    exc_info=True,
                )

    @staticmethod
    async def _rebuild_prompt_attachments(ctx: AgentCallbackContext) -> None:
        callbacks = ctx.extra.get(_PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY, {})
        if not isinstance(callbacks, dict):
            cause = TypeError(f"expected a dict, got {type(callbacks).__name__}")
            raise _PromptAttachmentRecoveryError(
                f"invalid prompt attachment rebuild callback registry: {cause}"
            ) from cause
        for section, rebuild in tuple(callbacks.items()):
            try:
                if not callable(rebuild):
                    raise TypeError("callback is not callable")
                result = rebuild()
                if not inspect.isawaitable(result):
                    raise TypeError("callback must return an awaitable")
                if await result is False:
                    raise RuntimeError("provider did not rebuild the section")
            except Exception as exc:  # noqa: BLE001 - identify the failed section
                raise _PromptAttachmentRecoveryError(
                    f"prompt attachment rebuild callback for {section!r} failed: {exc}"
                ) from exc

    async def _needs_prompt_attachment_recovery(
        self, ctx: AgentCallbackContext, context: ModelContext, *, window: ContextWindow | None = None,
    ) -> bool:
        manager = getattr(self, "prompt_attachment_manager", None)
        if getattr(manager, "group_after_user_message", False) is not True:
            return False
        session_id = ctx.session.get_session_id() if ctx.session is not None else context.session_id()
        try:
            return await manager.needs_compaction_recovery(context, session_id, window=window)
        except Exception as exc:  # noqa: BLE001 - a failed check cannot authorize a request
            raise _PromptAttachmentRecoveryError(f"failed to check prompt attachment snapshot: {exc}") from exc

    async def _build_model_context_window(
        self,
        ctx: AgentCallbackContext,
        *,
        model_client_config: Any = None,
        compose: bool = True,
        commit_attachments: bool = True,
        force_attachment_snapshot: bool = False,
    ) -> tuple[ContextWindow, tuple[tuple[ContextCategory, str, str], ...]]:
        """Build the final context window used by a model request.

        Out-of-band usage keeps the same window projection but skips attachment
        commits and processors that can rewrite context.
        """
        # Enforce the finalization boundary after BEFORE_MODEL_CALL rails, which
        # can otherwise reintroduce tools even when _call_model receives None.
        if ctx.extra.get("_finalizing_max_iterations"):
            ctx.inputs.tools = None
        compose_output = await self._compose_prompt_sections(ctx) if compose else None
        if compose_output is None:
            ctx.extra.pop("_prompt_compose_sections", None)
            final_prompt = self.prompt_builder.build()
            usage_prompt_sections = tuple(self._context_usage_prompt_sections())
        else:
            ctx.extra["_prompt_compose_sections"] = compose_output.sections
            final_prompt = self.prompt_builder.render_sections(section.text for section in compose_output.sections)
            usage_prompt_sections = tuple(self._context_usage_prompt_sections(compose_output.sections))
        final_system = [SystemMessage(content=final_prompt)]
        if commit_attachments:
            if force_attachment_snapshot:
                await self._sync_prompt_attachments(ctx, ctx.context, force_snapshot=True)
            else:
                await self._sync_prompt_attachments(ctx, ctx.context)

        context_window_kwargs = self._build_context_window_kwargs(
            ctx,
            final_system,
        )
        if not commit_attachments or force_attachment_snapshot:
            # Attachment recovery must keep the compaction ID used by the snapshot.
            context_window_kwargs["run_processors"] = False
        attachment_manager = getattr(self, "prompt_attachment_manager", None)
        build_window_mutator = getattr(attachment_manager, "build_model_window_mutator", None)
        if callable(build_window_mutator):
            attachment_session_id = (
                ctx.session.get_session_id() if ctx.session is not None else ctx.context.session_id()
            )
            if model_client_config is None:
                model_client_config = getattr(self._llm, "model_client_config", None)
            if model_client_config is None:
                model_client_config = getattr(self._config, "model_client_config", None)
            compaction_options = (
                {"track_compaction": True}
                if getattr(attachment_manager, "group_after_user_message", False) is True else {}
            )
            context_window_kwargs["window_mutators"] = [
                build_window_mutator(
                    session_id=attachment_session_id,
                    model_client_config=model_client_config,
                    **compaction_options,
                )
            ]
        context_window_kwargs.setdefault("window_mutators", []).append(self._hide_answered_images_shown_once)

        context_window = await ctx.context.get_context_window(**context_window_kwargs)
        # Keep callback inputs aligned with the exact window sent to the
        # provider.  Rails and the usage report both consume these values.
        ctx.inputs.messages = context_window.get_messages()
        ctx.inputs.tools = context_window.get_tools()
        if ctx.extra.get("_finalizing_max_iterations"):
            ctx.inputs.tools = None
        return context_window, usage_prompt_sections

    async def _compose_prompt_sections(self, ctx: AgentCallbackContext) -> PromptComposeOutput | None:
        """Trigger prompt composition at the final post-rail render boundary."""
        from openjiuwen.core.events import Event, SessionContext
        from openjiuwen.core.runner import Runner

        bus = Runner.get_extension_bus()
        session = ctx.session
        if bus is None or not isinstance(session, Session):
            return None

        from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime

        session_context = SessionContext(
            session.get_session_id(),
            agent_id=session.get_agent_id() or None,
        )
        bound_agent = get_agent_runtime().get(session_context.session_id, agent_id=session_context.agent_id)
        if bound_agent is None or not callable(getattr(bound_agent, "compose_prompt_sections", None)):
            # Standalone ReActAgent callers can publish the Bus for unrelated
            # events without having a DeepAgent composition owner.
            return None
        if getattr(bound_agent, "react_agent", None) is not self:
            # The resolved composition owner must be this very agent: an
            # explicit id can still alias another member (duplicate card ids),
            # while a session-only lookup can select another owner.
            return None

        prompt_mode = getattr(self.prompt_builder, "mode", None)
        compose_input = PromptComposeInput(
            model=str(self._config.model_name or ""),
            prompt_model=None,
            surfaces=(),
            tools=tuple(
                str(getattr(tool, "name", ""))
                for tool in (getattr(ctx.inputs, "tools", None) or ())
                if str(getattr(tool, "name", ""))
            ),
            output_style=None,
            traits=(),
            detail={
                "language": str(getattr(self.prompt_builder, "language", "")),
                "prompt_mode": getattr(prompt_mode, "value", prompt_mode),
            },
        )
        output = await bus.trigger(
            Event(PROMPT_COMPOSE, compose_input),
            session_context,
        )
        if not isinstance(output, PromptComposeOutput):
            raise_error(StatusCode.EVENTS_PAYLOAD_INVALID, reason="prompt.compose returned an invalid output")
        return output

    @staticmethod
    async def _hide_answered_images_shown_once(_context: ModelContext, window: ContextWindow) -> ContextWindow:
        """Leave out tool images marked ``keep_in_context: False`` once the model has answered after them.

        Only the window changes. The stored message keeps the image, so a call
        that fails, pauses or resumes before that answer still shows it.
        """
        messages = window.context_messages
        last_answer = max(
            (index for index, message in enumerate(messages) if isinstance(message, AssistantMessage)),
            default=-1,
        )
        window.context_messages = [
            ReActAgent._without_images_shown_once(message) if index < last_answer else message
            for index, message in enumerate(messages)
        ]
        return window

    @staticmethod
    def _without_images_shown_once(message: Any) -> Any:
        if not isinstance(message, UserMessage) or not isinstance(message.content, list):
            return message
        shown_once = message.metadata.get(_IMAGE_PARTS_SHOWN_ONCE_METADATA)
        if not shown_once:
            return message
        content = [
            {"type": "text", "text": _IMAGE_SHOWN_ONCE_NOTE} if index in shown_once else part
            for index, part in enumerate(message.content)
        ]
        return message.model_copy(update={"content": content})

    def _context_usage_prompt_sections(
        self,
        composed_sections: Iterable[PromptSectionSpec] | None = None,
    ) -> list[tuple[ContextCategory, str, str]]:
        """Return builder sections using the four-category product taxonomy."""
        sections: list[tuple[ContextCategory, str, str]] = []
        if composed_sections is None:
            get_effective_sections = getattr(self.prompt_builder, "get_effective_sections", None)
            prompt_sections = (
                get_effective_sections()
                if callable(get_effective_sections)
                else self.prompt_builder.get_all_sections().values()
            )
        else:
            prompt_sections = composed_sections
        for section in prompt_sections:
            name = getattr(section, "id", getattr(section, "name", ""))
            content = getattr(section, "text", None)
            if content is None and hasattr(section, "render"):
                content = section.render(self.prompt_builder.language)
            if not isinstance(content, str):
                continue
            if not content.strip():
                continue
            raw_category = getattr(section, "category", None)
            raw_category = getattr(raw_category, "value", raw_category)
            try:
                category = ContextCategory(raw_category) if raw_category else ContextCategory.SYSTEM_PROMPT
            except ValueError:
                category = ContextCategory.SKILLS if "skill" in str(name).lower() else ContextCategory.SYSTEM_PROMPT
            sections.append((category, content, str(getattr(section, "carrier", "system_message"))))
        return sections

    @staticmethod
    def _call_usage_identifier(target: Any, *method_names: str) -> str | None:
        """Read an optional identifier from a session/context duck type."""
        if target is None:
            return None
        for method_name in method_names:
            getter = getattr(target, method_name, None)
            if not callable(getter):
                continue
            try:
                value = getter()
            except Exception:  # telemetry must not affect model execution
                continue
            if value is not None:
                identifier = str(value).strip()
                if identifier:
                    return identifier
        return None

    @classmethod
    def _usage_session_id(cls, ctx: AgentCallbackContext) -> str:
        """Resolve a session id across supported session/context implementations."""
        session_id = cls._call_usage_identifier(ctx.session, "get_session_id", "session_id")
        if session_id:
            return session_id
        context_id = cls._call_usage_identifier(ctx.context, "session_id")
        return context_id or "default"

    @classmethod
    def _usage_context_id(cls, context: Any, fallback: str) -> str:
        """Resolve a context id with a session-id fallback for lightweight contexts."""
        return cls._call_usage_identifier(context, "context_id", "session_id") or fallback

    def _context_usage_attribution(
        self,
        ctx: AgentCallbackContext,
        session: Session,
    ) -> dict[str, Any]:
        """Resolve owner and invocation metadata for one model-call report.

        The resolver is deliberately capability-based.  Core ``Session``
        exposes cache identity and team sessions add source metadata, while a
        plain standalone session still produces a complete single-agent
        attribution without importing team or subagent packages.
        """
        usage_metadata_getter = getattr(session, "get_context_usage_metadata", None)
        session_usage_metadata = (
            usage_metadata_getter()
            if callable(usage_metadata_getter)
            else dict(getattr(session, "_context_usage_metadata", {}) or {})
        )
        values = {
            **dict(session_usage_metadata or {}),
            **dict(getattr(ctx, "context_usage_attribution", {}) or {}),
        }
        source_metadata_getter = getattr(session, "get_source_metadata", None)
        source_metadata = (
            source_metadata_getter()
            if callable(source_metadata_getter)
            else dict(getattr(session, "_source_metadata", {}) or {})
        )
        build_context = getattr(self, "_usage_build_context", None)
        agent_id = (
            values.get("agent_id")
            or getattr(self, "_usage_agent_id", None)
            or getattr(self.card, "id", None)
            or getattr(self.card, "name", None)
        )
        team_id = (
            values.get("team_id")
            or source_metadata.get("source_team_id")
            or getattr(session, "get_team_id", lambda: None)()
        )
        member_name = values.get("member_name") or source_metadata.get("source_member_name")
        if not member_name and build_context is not None:
            member_name = getattr(build_context, "member_name", None)
        if not member_name:
            member_name = getattr(self, "member_name", None)

        execution_session_id = self._usage_session_id(ctx)
        parent_session_id_getter = getattr(session, "get_parent_session_id", None)
        parent_session_id = values.get("parent_session_id") or (
            parent_session_id_getter() if callable(parent_session_id_getter) else None
        )
        if not parent_session_id:
            get_env = getattr(session, "get_env", None)
            if callable(get_env):
                parent_session_id = get_env(KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV)
        product_session_id = values.get("product_session_id") or parent_session_id or execution_session_id

        cache_identity = values.get("cache_identity")
        parent_cache_identity = values.get("parent_cache_identity")
        identity_getter = getattr(session, "get_cache_identity", None)
        if callable(identity_getter):
            try:
                identity = identity_getter()
                cache_identity = cache_identity or getattr(identity, "cache_id", None)
                parent_cache_identity = parent_cache_identity or getattr(identity, "parent_cache_id", None)
            except Exception:  # pragma: no cover - defensive for third-party sessions
                logger.debug("Failed to resolve session cache identity for usage telemetry", exc_info=True)

        context_id = self._usage_context_id(ctx.context, execution_session_id)
        context_owner_id = values.get("context_owner_id")
        if not context_owner_id:
            owner_parts = [team_id, member_name or agent_id or "agent", execution_session_id, context_id]
            context_owner_id = "|".join(str(part) for part in owner_parts if part)

        agent_path = list(values.get("agent_path") or [])
        if not agent_path:
            agent_path = [str(member_name or agent_id or "agent")]
        return {
            **values,
            "product_session_id": str(product_session_id),
            "execution_session_id": execution_session_id,
            "context_owner_id": context_owner_id,
            "agent_id": agent_id,
            "team_id": team_id,
            "member_name": member_name,
            "agent_path": agent_path,
            "depth": int(values.get("depth") or max(len(agent_path) - 1, 0)),
            "cache_identity": cache_identity or execution_session_id,
            "parent_cache_identity": parent_cache_identity or product_session_id,
            "cache_mode": values.get("cache_mode") or "provider",
            "cache_scope": values.get("cache_scope") or "session",
        }

    def _begin_context_usage_request(self, ctx: AgentCallbackContext) -> tuple[str, int]:
        """Create the identity for one actual provider request.

        The usage event is emitted after the provider returns, but request IDs
        must be allocated before the call so debug records, retries, and the
        post-call event all refer to the same request.  Calling this once at
        the start of ``_railed_model_call`` also makes a recovery retry a new
        request instead of reusing the failed attempt's sequence.
        """
        session = ctx.session
        if session is None:
            return "", 0
        request_id = uuid.uuid4().hex
        session_id = self._usage_session_id(ctx)
        sequence = self._context_usage_sequences.get(session_id, 0)
        self._context_usage_sequences[session_id] = sequence + 1
        ctx.context_usage_request_id = request_id
        ctx.context_usage_sequence = sequence
        if isinstance(ctx.inputs, ModelCallInputs):
            ctx.inputs.context_usage_request_id = request_id
            ctx.inputs.context_usage_sequence = sequence
        return request_id, sequence

    async def _emit_context_usage(
        self,
        ctx: AgentCallbackContext,
        context_window,
        *,
        phase: str,
        usage_metadata=None,
        emit_stream: bool = True,
        record_session_usage: bool = True,
    ) -> dict[str, Any] | None:
        """Send a context usage snapshot without affecting model execution."""
        session = ctx.session
        if emit_stream and (session is None or not hasattr(session, "write_stream")):
            return

        context_config = self._config.context_engine_config
        model_name = str(getattr(context_config, "model_name", None) or self._config.model_name or "")
        model_provider = str(
            getattr(context_config, "model_provider", None)
            or self._resolve_context_engine_model_provider(self._config)
            or ""
        )

        if phase == "pre_call":
            # Kept for callers that used the old helper directly.  The
            # built-in model-call path no longer emits this phase.
            request_id, sequence = self._begin_context_usage_request(ctx)
        elif ctx.context_usage_request_id:
            request_id = ctx.context_usage_request_id
            sequence = int(ctx.context_usage_sequence or 0)
        else:
            # Compatibility for integrations calling the post helper without
            # the new explicit begin step.
            request_id, sequence = self._begin_context_usage_request(ctx)

        attribution = self._context_usage_attribution(ctx, session)
        ctx.context_usage_attribution.clear()
        ctx.context_usage_attribution.update(attribution)
        if isinstance(ctx.inputs, ModelCallInputs):
            ctx.inputs.context_usage_request_id = request_id
            ctx.inputs.context_usage_sequence = sequence
            ctx.inputs.context_usage_attribution = dict(attribution)

        report = ctx.context_usage_report
        if report is None and isinstance(ctx.inputs, ModelCallInputs):
            report = ctx.inputs.context_usage_report
        if report is None:
            build_report = getattr(ctx.context, "build_context_usage_report", None)
            if callable(build_report):
                try:
                    report = build_report(
                        context_window,
                        system_prompt_sections=tuple(
                            self._context_usage_prompt_sections(ctx.extra.get("_prompt_compose_sections"))
                        ),
                        model=model_name,
                        provider=model_provider or None,
                        deployment=str(self._config.api_base or "") or None,
                        attribution=attribution,
                    )
                    ctx.context_usage_report = report
                    if isinstance(ctx.inputs, ModelCallInputs):
                        ctx.inputs.context_usage_report = report
                except Exception:
                    logger.debug("Failed to build request-local context usage report", exc_info=True)

        request_usage = request_usage_from_metadata(usage_metadata)
        session_id = self._usage_session_id(ctx)
        scope_key = CacheAggregationKey(
            session_id=session_id,
            provider=model_provider,
            model=model_name,
            deployment=str(self._config.api_base or ""),
            product_session_id=attribution.get("product_session_id"),
            execution_session_id=attribution.get("execution_session_id"),
            cache_identity=attribution.get("cache_identity"),
            parent_cache_identity=attribution.get("parent_cache_identity"),
            team_id=attribution.get("team_id"),
            agent_id=attribution.get("agent_id"),
            member_name=attribution.get("member_name"),
            cache_mode=attribution.get("cache_mode") or "provider",
            cache_scope=attribution.get("cache_scope") or "session",
        )
        if phase == "post_call" and record_session_usage:
            session_usage = self._context_usage_aggregator.record(
                request_id=request_id,
                scope_key=scope_key,
                usage=request_usage,
            )
        else:
            # A pre-call event also carries the aggregate from completed calls
            # in this scope, so the value means "session to date" at every
            # emission point rather than only on post-call events.  An
            # out-of-band compact event likewise observes the aggregate but
            # must not add a synthetic model call.
            session_usage = self._context_usage_aggregator.snapshot(scope_key)

        try:
            token_counter = ctx.context.token_counter()
            if token_counter is None:
                from openjiuwen.core.context_engine.token.string_length_counter import (
                    StringLengthCounter,
                )

                token_counter = StringLengthCounter(
                    model=model_name,
                    fallback_reason="counter_unavailable",
                )
            analyzer = ContextUsageAnalyzer(
                token_counter,
                model=model_name,
                context_window_limit=ctx.context.context_window_tokens(),
            )
            kv_cache = {
                "request": (
                    request_usage.model_dump(mode="json")
                    if phase == "post_call"
                    else {
                        "status": "not_reported",
                        "source": (
                            "manual_context_operation" if phase == "post_compact" else "awaiting_provider_response"
                        ),
                    }
                ),
                "session": session_usage.model_dump(mode="json") if session_usage is not None else {},
                "measurement_cache": getattr(report, "measurement_cache", {}) if report is not None else {},
                "context_changes": getattr(report, "context_changes", {}) if report is not None else {},
                "management": {},
                "diagnostics": {"status": "not_collected"},
            }
            event_session_id = attribution.get("product_session_id") or session_id
            if report is not None:
                snapshot = analyzer.analyze_from_report(
                    report,
                    request_id=request_id,
                    session_id=event_session_id,
                    phase=phase,
                    provider=model_provider or None,
                    agent_id=attribution.get("agent_id") or getattr(self.card, "id", None),
                    sequence=sequence,
                    provider_input_tokens=request_usage.input_tokens if phase == "post_call" else None,
                    kv_cache=kv_cache,
                    deployment=str(self._config.api_base or "") or None,
                    attribution=attribution,
                )
            else:
                snapshot = analyzer.analyze(
                    context_window,
                    request_id=request_id,
                    session_id=event_session_id,
                    phase=phase,
                    provider=model_provider or None,
                    agent_id=attribution.get("agent_id") or getattr(self.card, "id", None),
                    sequence=sequence,
                    provider_input_tokens=request_usage.input_tokens if phase == "post_call" else None,
                    system_prompt_sections=tuple(
                        self._context_usage_prompt_sections(ctx.extra.get("_prompt_compose_sections"))
                    ),
                    kv_cache=kv_cache,
                    deployment=str(self._config.api_base or "") or None,
                    attribution=attribution,
                )
            snapshot_payload = snapshot.model_dump(mode="json")
            if emit_stream:
                await session.write_stream(
                    OutputSchema(
                        type="context.usage",
                        index=sequence,
                        payload=snapshot_payload,
                    )
                )
                # Swarm's compatibility rail can emit a legacy snapshot for older
                # core versions.  Mark the callback context after the complete
                # core event is actually accepted by the session writer so that
                # the compatibility rail never adds a second event.
                ctx.extra["_context_usage_event_emitted"] = True
            return snapshot_payload
        except Exception as exc:  # telemetry must never fail an LLM call
            logger.warning("Failed to emit context usage snapshot: %s", exc)
            return None

    async def build_context_usage_snapshot(
        self,
        context: ModelContext,
        *,
        session: Session | None = None,
        tools: Optional[List[ToolInfo]] = None,
        request_id: str | None = None,
        phase: str = "post_compact",
        attribution: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Build a local usage snapshot for an out-of-band context operation.

        Manual context operations, such as a standalone ``/compact`` command,
        run outside the normal model-call callback chain and therefore have no
        provider ``usage_metadata``.  The returned ``post_compact`` event is
        based on local measurement/estimation and is not an authoritative
        provider token count.  They use the native prompt builder without
        triggering prompt composition events, because those handlers may have
        side effects and there is no provider request to compose.  The caller
        decides how to transport and persist the snapshot.
        """
        if context is None:
            return None

        if session is None:
            get_session_ref = getattr(context, "get_session_ref", None)
            if callable(get_session_ref):
                session = get_session_ref()

        if tools is None:
            if self._last_model_tools is not None:
                tools = list(self._last_model_tools)
            else:
                try:
                    tools = list(await self.ability_manager.list_tool_info() or [])
                except Exception:  # usage telemetry must not block the caller
                    logger.debug("Failed to collect tools for context usage snapshot", exc_info=True)
                    tools = []

        ctx = AgentCallbackContext(
            agent=self,
            inputs=ModelCallInputs(
                messages=[],
                tools=list(tools or []),
                model_context=context,
            ),
            session=session,
            context=context,
        )
        if isinstance(attribution, dict):
            ctx.context_usage_attribution.update(attribution)

        attachment_manager = getattr(self, "prompt_attachment_manager", None)
        context_window, usage_prompt_sections = await self._build_model_context_window(
            ctx,
            model_client_config=getattr(self._llm, "model_client_config", None),
            compose=False,
            commit_attachments=getattr(attachment_manager, "group_after_user_message", False) is not True,
        )

        if isinstance(request_id, str) and request_id.strip():
            # Allocate the monotonic sequence through the normal request path,
            # then replace only the identifier with the command's request id.
            self._begin_context_usage_request(ctx)
            ctx.context_usage_request_id = request_id.strip()
            ctx.inputs.context_usage_request_id = request_id.strip()

        usage_attribution = self._context_usage_attribution(ctx, session)
        ctx.context_usage_attribution.clear()
        ctx.context_usage_attribution.update(usage_attribution)
        build_report = getattr(context, "build_context_usage_report", None)
        if callable(build_report):
            try:
                context_config = self._config.context_engine_config
                model_name = str(getattr(context_config, "model_name", None) or self._config.model_name or "")
                model_provider = str(
                    getattr(context_config, "model_provider", None)
                    or self._resolve_context_engine_model_provider(self._config)
                    or ""
                )
                ctx.context_usage_report = build_report(
                    context_window,
                    system_prompt_sections=usage_prompt_sections,
                    model=model_name,
                    provider=model_provider or None,
                    deployment=str(self._config.api_base or "") or None,
                    attribution=usage_attribution,
                )
                ctx.inputs.context_usage_report = ctx.context_usage_report
                ctx.inputs.context_usage_attribution = dict(usage_attribution)
            except NotImplementedError:
                logger.debug("ModelContext does not provide a context usage report")
            except Exception:
                logger.warning(
                    "Failed to build manual context usage report; using compatibility analyzer path",
                    exc_info=True,
                )

        return await self._emit_context_usage(
            ctx,
            context_window,
            phase=phase,
            emit_stream=False,
            record_session_usage=False,
        )

    @rail(
        before=AgentCallbackEvent.BEFORE_MODEL_CALL,
        after=AgentCallbackEvent.AFTER_MODEL_CALL,
        on_exception=AgentCallbackEvent.ON_MODEL_EXCEPTION,
    )
    async def _railed_model_call(self, ctx: AgentCallbackContext) -> Union[AssistantMessage, Dict[str, Any]]:
        """Execute LLM call with @rail before/after/on_exception hooks.

        All BEFORE_MODEL_CALL rails have run at this point and may have
        added/removed sections on self.prompt_builder. build() is called
        once here so ContextProcessor receives the accurate final token
        budget.

        ctx.inputs.messages and ctx.inputs.tools are updated after
        get_context_window so after_model_call hooks can inspect what was
        actually sent to the LLM.

        Uses llm.stream() when ctx.extra["_streaming"] is True,
        falls back to llm.invoke() otherwise.

        An installed final request check (set_final_request_check) sees the
        final messages and tools; a result dict from it is returned instead
        of calling the model.
        """
        # Only the attempt that returns a stopped answer may end the turn as stopped.
        ctx.extra.pop(_model_stream.STOP_REASON_KEY, None)
        # --- Finalize system message and context window (post-rails) ---
        llm = self._get_llm()
        kv_runtime = self._kv_cache_model_call_hook.resolve_runtime(
            llm,
            self._config.kv_cache_affinity_config,
        )
        rebuild_attachments = False
        try:
            for rebuild_attempt in range(2):
                try:
                    context_window, usage_prompt_sections = await self._build_model_context_window(
                        ctx,
                        model_client_config=getattr(llm, "model_client_config", None),
                        force_attachment_snapshot=rebuild_attachments,
                    )
                except _PromptAttachmentRecoveryError:
                    if rebuild_attempt:
                        raise
                    rebuild_attachments = True
                    continue

                self._last_model_tools = list(ctx.inputs.tools or [])
                rebuild_attachments = await self._needs_prompt_attachment_recovery(
                    ctx, ctx.context, window=context_window,
                )
                if not rebuild_attachments:
                    # The final check may finish the round or request one fresh build.
                    ctx.extra["_final_request_context_window"] = context_window
                    try:
                        finish = await self._final_request_finish(ctx)
                    finally:
                        ctx.extra.pop("_final_request_context_window", None)
                    rebuild = ctx.consume_context_rebuild_request()
                    if finish is not None:
                        if rebuild:
                            raise RuntimeError("final request check cannot finish and rebuild the same model call")
                        return finish
                    rebuild_attachments = await self._needs_prompt_attachment_recovery(
                        ctx, ctx.context, window=context_window,
                    )
                    if not rebuild and not rebuild_attachments:
                        break
                if rebuild_attempt:
                    if rebuild_attachments:
                        raise _PromptAttachmentRecoveryError(
                            "compacted context is missing its prompt attachment snapshot"
                        )
                    raise RuntimeError("final request check requested more than one context rebuild")
        finally:
            ctx.extra.pop(_PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY, None)

        # Freeze the final-window report before the provider call.  The same
        # request-local object is used by post_call; post_call must not ask the
        # shared SessionModelContext for its latest window after a concurrent
        # request has advanced it.
        usage_attribution = self._context_usage_attribution(ctx, ctx.session)
        ctx.context_usage_attribution.clear()
        ctx.context_usage_attribution.update(usage_attribution)
        self._begin_context_usage_request(ctx)
        usage_context_config = self._config.context_engine_config
        usage_model_name = str(getattr(usage_context_config, "model_name", None) or self._config.model_name or "")
        usage_model_provider = str(
            getattr(usage_context_config, "model_provider", None)
            or self._resolve_context_engine_model_provider(self._config)
            or ""
        )
        build_report = getattr(ctx.context, "build_context_usage_report", None)
        if callable(build_report):
            try:
                ctx.context_usage_report = build_report(
                    context_window,
                    system_prompt_sections=usage_prompt_sections,
                    model=usage_model_name,
                    provider=usage_model_provider or None,
                    deployment=str(self._config.api_base or "") or None,
                    attribution=usage_attribution,
                )
                ctx.inputs.context_usage_report = ctx.context_usage_report
                ctx.inputs.context_usage_attribution = dict(usage_attribution)
            except NotImplementedError:
                # Preserve compatibility with external ModelContext
                # implementations that have not adopted the report API yet.
                logger.debug("ModelContext does not provide a context usage report")
            except Exception:
                logger.warning("Failed to build context usage report; using compatibility analyzer path", exc_info=True)

        _write_llm_request_debug_record(
            ctx.context,
            self._config.context_engine_config,
            messages=ctx.inputs.messages,
            tools=ctx.inputs.tools,
            model=self._config.model_name,
            provider=usage_model_provider,
            request_id=ctx.context_usage_request_id,
            sequence=ctx.context_usage_sequence,
            context_window=context_window,
            usage_report=ctx.context_usage_report,
        )
        log_llm_request(logger, ctx.inputs.messages, ctx.inputs.tools)
        # --- End context window finalization ---

        session = ctx.session
        session_id, parent_session_id = self._kv_cache_model_call_hook.resolve_lineage(
            kv_runtime,
            session,
            ctx.context.session_id(),
        )
        turn_num = (
            self._kv_cache_model_call_hook.resolve_turn_num(ctx.extra, session)
            if kv_runtime.enable_affinity and kv_runtime.supports_affinity
            else None
        )
        image_input_present = self._messages_contain_image_input(ctx.inputs.messages)

        await self._kv_cache_model_call_hook.handle_context_window_change(
            runtime=kv_runtime,
            llm=llm,
            context=ctx.context,
            context_window=context_window,
            session_id=session_id,
            parent_session_id=parent_session_id,
            model_name=self._config.model_name,
            turn_num=turn_num,
        )
        extra_kwargs = self._kv_cache_model_call_hook.build_invoke_kwargs(
            runtime=kv_runtime,
            llm=llm,
            session=session,
            session_id=session_id,
            parent_session_id=parent_session_id,
            turn_num=turn_num,
        )
        extra_kwargs.update(_responses_session_kwargs(llm, session, ctx.context.session_id()))

        if self._config.llm_return_token_ids:
            extra_kwargs["return_token_ids"] = True

        if self._config.llm_logprobs:
            extra_kwargs["logprobs"] = True
            extra_kwargs["top_logprobs"] = self._config.llm_top_logprobs

        lease = getattr(self, "_request_model_lease", None)
        if lease is not None:
            lease.check()
        if not ctx.extra.get("_streaming"):
            try:
                ai_message = await llm.invoke(
                    model=self._config.model_name,
                    messages=ctx.inputs.messages,
                    tools=cast(ModelCallInputs, ctx.inputs).tools or None,
                    **extra_kwargs,
                )
            except Exception as exc:
                if image_input_present and self._is_image_input_unsupported_error(exc):
                    ai_message = self._build_image_input_unsupported_message()
                    ctx.extra["_last_image_unsupported"] = True
                    ctx.inputs.response = ai_message
                    return ai_message
                raise
            ctx.inputs.response = ai_message
            await self._report_model_response(ctx, context_window, ai_message)
            return ai_message

        # Streaming path: accumulate chunks via __add__, write to session in real-time
        # This call's attempt, counted across the rails' retries and context recovery.
        attempt = ctx.extra.get(_model_stream.ATTEMPT_KEY, -1) + 1
        ctx.extra[_model_stream.ATTEMPT_KEY] = attempt
        # A previous attempt of this call showed part of an answer: tell every caller to drop it.
        restart_reason = ctx.extra.pop(_model_stream.RESTART_REASON_KEY, None)
        if restart_reason is not None:
            await session.write_stream(_model_stream.stream_restart_frame(restart_reason, attempt))
        # A stop asked for while no answer streamed has nothing to stop.
        ctx.consume_model_stream_stop()
        # Steers the drain before this model call left waiting are for later calls; every attempt
        # compares with that count, so a steer that came after the drain stops the answer.
        steers_left = ctx.extra.get(_model_stream.STEERS_LEFT_KEY, 0)
        update_trail = _model_stream.StreamUpdateTrail() if self._config.stream_model_events else None
        if update_trail is not None:
            extra_kwargs["stream_events"] = True
        shown = False
        stop_reason = None
        accumulated_chunk = None
        chunk_index = 0
        call_start_time = time.monotonic()
        call_first_token_time = None
        call_last_token_time = None
        call_chunk_count = 0
        ctx.extra["_stream_chunks_emitted"] = 0
        ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = False
        try:
            chunks = llm.stream(
                model=self._config.model_name,
                messages=ctx.inputs.messages,
                tools=cast(ModelCallInputs, ctx.inputs).tools or None,
                **extra_kwargs,
            )
            # Close the model stream as soon as this loop stops (an inspector or
            # session write fails, or the task is cancelled), so its connection
            # is not left open until garbage collection.
            async with closing_quietly(chunks) as stream:
                async for chunk in stream:
                    # Typed updates alone are no model output: passed on, never counted or timed.
                    if _model_stream.carries_only_stream_events(chunk):
                        next_index = await self._write_stream_updates(session, update_trail, chunk, chunk_index)
                        shown = shown or next_index > chunk_index
                        chunk_index = next_index
                        if self._should_stop_stream(ctx, steers_left):
                            stop_reason = ctx.consume_model_stream_stop()
                            break
                        continue
                    if accumulated_chunk is None:
                        accumulated_chunk = chunk
                    else:
                        accumulated_chunk = accumulated_chunk + chunk

                    if call_first_token_time is None:
                        call_first_token_time = time.monotonic()
                    call_last_token_time = time.monotonic()
                    call_chunk_count += 1
                    ctx.extra["_stream_chunks_emitted"] = call_chunk_count

                    inspectors = ctx.extra.get("_stream_chunk_inspectors") or []
                    if isinstance(inspectors, dict):
                        inspectors = inspectors.values()
                    for inspector in list(inspectors):
                        if not callable(inspector):
                            continue
                        inspect_result = inspector(ctx, chunk)
                        if asyncio.iscoroutine(inspect_result):
                            await inspect_result

                    if update_trail is not None and _model_stream.stream_events_of(chunk):
                        chunk_index = await self._write_stream_updates(session, update_trail, chunk, chunk_index)
                        shown = True
                    if chunk.reasoning_content or chunk.content:
                        shown = True
                    if chunk.reasoning_content:
                        ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = True
                        await session.write_stream(
                            OutputSchema(
                                type="llm_reasoning",
                                index=chunk_index,
                                payload={"content": chunk.reasoning_content, "result_type": "answer"},
                            )
                        )
                        chunk_index += 1
                    if chunk.content:
                        ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = True
                        await session.write_stream(
                            OutputSchema(
                                type="llm_output",
                                index=chunk_index,
                                payload={"content": chunk.content, "result_type": "answer"},
                            )
                        )
                        chunk_index += 1
                    if chunk.tool_calls:
                        tool_call_deltas = [
                            tc.model_dump() for tc in chunk.tool_calls if tc.name or tc.arguments
                        ]
                        if tool_call_deltas:
                            # Tool-call deltas are keyed by id and safe to retry; do not set
                            # MODEL_VISIBLE_OUTPUT_EMITTED_KEY so transient retries still run.
                            await session.write_stream(
                                OutputSchema(
                                    type="llm_output",
                                    index=chunk_index,
                                    payload={
                                        "tool_calls": tool_call_deltas,
                                        "result_type": "answer",
                                    },
                                )
                            )
                            chunk_index += 1
                            shown = True
                    if self._should_stop_stream(ctx, steers_left):
                        stop_reason = ctx.consume_model_stream_stop()
                        break
        except Exception as exc:
            failure_reason = _model_stream.stream_failure_reason(exc)
            await self._close_stream_updates(session, update_trail, failure_reason, str(exc), chunk_index)
            usage = getattr(accumulated_chunk, "usage_metadata", None)
            if self._has_reported_input_tokens(usage):
                await self._emit_context_usage(ctx, context_window, phase="post_call", usage_metadata=usage)
            if image_input_present and self._is_image_input_unsupported_error(exc):
                ai_message = self._build_image_input_unsupported_message()
                ctx.inputs.response = ai_message
                ctx.extra["_last_image_unsupported"] = True
                await session.write_stream(
                    OutputSchema(
                        type="llm_output",
                        index=chunk_index,
                        payload={"content": ai_message.content, "result_type": "answer"},
                    )
                )
                return ai_message
            if shown:
                ctx.extra[_model_stream.RESTART_REASON_KEY] = failure_reason
            raise

        if accumulated_chunk is None:
            ai_message = AssistantMessage(content="", tool_calls=[])
        else:
            ai_message = AssistantMessage(
                content=accumulated_chunk.content or "",
                metadata=accumulated_chunk.metadata,
                tool_calls=accumulated_chunk.tool_calls or [],
                usage_metadata=accumulated_chunk.usage_metadata,
                reasoning_content=accumulated_chunk.reasoning_content,
                finish_reason=accumulated_chunk.finish_reason,
                prompt_token_ids=accumulated_chunk.prompt_token_ids,
                completion_token_ids=accumulated_chunk.completion_token_ids,
                logprobs=accumulated_chunk.logprobs,
                response_id=accumulated_chunk.response_id,
                response_model=accumulated_chunk.response_model,
                provider_metadata=accumulated_chunk.provider_metadata,
                provider_content=accumulated_chunk.provider_content,
            )
        try:
            if stop_reason is not None:
                await self._close_stream_updates(
                    session, update_trail, _model_stream.STREAM_STOPPED_REASON, stop_reason, chunk_index
                )
                return await self._stopped_stream_message(ctx, context_window, ai_message, stop_reason)
            ctx.inputs.response = ai_message
            await self._report_model_response(ctx, context_window, ai_message)
        except Exception as exc:
            # A retry also replaces output shown before a stop or response check failed.
            if shown:
                ctx.extra[_model_stream.RESTART_REASON_KEY] = _model_stream.stream_failure_reason(exc)
            raise
        if ai_message.usage_metadata:
            perf_metrics = {}
            call_latency = (time.monotonic() - call_start_time) * 1000
            perf_metrics["total_latency_ms"] = round(call_latency, 2)
            if call_first_token_time is not None:
                perf_metrics["ttft_ms"] = round((call_first_token_time - call_start_time) * 1000, 2)
            output_tokens = ai_message.usage_metadata.output_tokens
            if call_first_token_time is not None and call_last_token_time is not None and output_tokens > 1:
                perf_metrics["tpot_ms"] = round(
                    (call_last_token_time - call_first_token_time) / (output_tokens - 1) * 1000, 2
                )

            # Backfill latency onto usage_metadata so tracer consumers
            # (OtelRail after_model_call -> on_llm_end) can stamp TTFT /
            # inter-token latency on the LLM span (#1833); perf_metrics alone
            # only reaches the UI stream channel below.
            #
            # **写语义明确的字段，不再复用 `first_token_time`**：该字段在既有契约里是
            # 「首 token 时刻」（与 `request_start_time` 同族的时间戳字符串），而这里要说
            # 的是「等了多久」。此前把 `ttft_ms/1000` 写进去，OTel 侧当秒数解析（自洽），
            # 任何按字段名理解的下游（studio 侧、其他 provider 回填）会把 `0.35` 当成
            # 绝对时间戳。`ttft_seconds` 承载相对延迟（GenAI semconv 的
            # `gen_ai.response.time_to_first_chunk` 单位是秒），`first_token_time` 保持原义。
            if "ttft_ms" in perf_metrics:
                ai_message.usage_metadata.ttft_seconds = round(
                    perf_metrics["ttft_ms"] / 1000, 6
                )
            # 总时延一并回填（单位秒，与 ttft_seconds 对齐）：只回填 TTFT 会让 span 出现
            # 「TTFT 有、total latency 为 0」的半缺失状态。
            ai_message.usage_metadata.total_latency = round(call_latency / 1000, 6)
            if "tpot_ms" in perf_metrics:
                ai_message.usage_metadata.inter_token_latency_ms = perf_metrics["tpot_ms"]

            await session.write_stream(
                OutputSchema(
                    type="llm_usage",
                    index=0,
                    payload={
                        "usage_metadata": ai_message.usage_metadata.model_dump(),
                        "result_type": "answer",
                        **perf_metrics,
                    },
                )
            )
        return ai_message

    def _should_stop_stream(self, ctx: AgentCallbackContext, steers_left: int) -> bool:
        """Whether the streaming answer stops here: a rail asked, or a steer came during the model call.

        ``steers_left`` is how many steers the steering drain before this model call left waiting;
        those don't stop it.
        """
        if self._config.interrupt_stream_on_steer and ctx.steering_pending_count() > steers_left:
            ctx.request_model_stream_stop(_model_stream.STEERING_STOP_REASON)
        return ctx.has_model_stream_stop_request

    @staticmethod
    async def _write_stream_updates(
        session: Session,
        update_trail: Optional[_model_stream.StreamUpdateTrail],
        chunk: Any,
        chunk_index: int,
    ) -> int:
        """Pass a chunk's typed updates on as ``llm_stream_event`` frames; returns the next frame index."""
        if update_trail is None:
            return chunk_index
        for event in _model_stream.stream_events_of(chunk):
            update_trail.note(event)
            await session.write_stream(_model_stream.stream_event_frame(event, chunk_index))
            chunk_index += 1
        return chunk_index

    @staticmethod
    async def _close_stream_updates(
        session: Session,
        update_trail: Optional[_model_stream.StreamUpdateTrail],
        reason: str,
        message: str,
        chunk_index: int,
    ) -> None:
        """End updates the provider left open (a timeout, a stop, another error) with ``stream_interrupted``."""
        event = update_trail.closing_event(reason, message) if update_trail is not None else None
        if event is None:
            return
        try:
            await session.write_stream(_model_stream.stream_event_frame(event, chunk_index))
        except Exception:
            logger.warning("Could not pass on the closing stream update", exc_info=True)

    async def _stopped_stream_message(
        self,
        ctx: AgentCallbackContext,
        context_window: Any,
        ai_message: AssistantMessage,
        stop_reason: str,
    ) -> AssistantMessage:
        """The answer of a stream stopped partway: its text so far, none of its tool calls."""
        message = ai_message.model_copy(update={"tool_calls": []})
        ctx.inputs.response = message
        ctx.extra[_model_stream.STOP_REASON_KEY] = stop_reason
        await self._emit_context_usage(ctx, context_window, phase="post_call", usage_metadata=message.usage_metadata)
        logger.info(
            "[ReActAgent] model stream stopped partway: reason=%s text_chars=%s dropped_tool_calls=%s",
            stop_reason,
            len(message.content) if isinstance(message.content, str) else 0,
            len(ai_message.tool_calls or []),
        )
        return message

    async def _keep_stopped_answer(
        self,
        ctx: AgentCallbackContext,
        context: ModelContext,
        session: Session,
        invoke_inputs: InvokeInputs,
        ai_message: AssistantMessage,
    ) -> bool:
        """Store a stopped answer's text; True when a waiting instruction continues the turn."""
        text = ai_message.content if isinstance(ai_message.content, str) else ""
        if text.strip():
            await context.add_messages(
                AssistantMessage(
                    content=text,
                    metadata=ai_message.metadata,
                    reasoning_content=ai_message.reasoning_content,
                    response_id=ai_message.response_id,
                    response_model=ai_message.response_model,
                )
            )
        if ctx.has_pending_steering():
            return True
        await self.context_engine.save_contexts(session)
        invoke_inputs.result = {"output": text, "result_type": "answer"}
        ctx.finish(AgentTerminationReason.STREAM_STOPPED)
        return False

    def _has_configured_output_limit(self) -> bool:
        """Return whether this agent explicitly limits a single model response."""
        model_config = getattr(self._config, "model_config_obj", None)
        if isinstance(model_config, dict):
            return model_config.get("max_tokens") is not None
        return getattr(model_config, "max_tokens", None) is not None

    @staticmethod
    def _has_reported_input_tokens(usage: UsageMetadata | None) -> bool:
        # Adapters normalize missing input counts to zero. Only positive counts are unambiguous.
        return usage is not None and usage.input_tokens > 0

    async def _report_model_response(
        self, ctx: AgentCallbackContext, context_window: ContextWindow, message: AssistantMessage,
    ) -> None:
        usage = getattr(message, "usage_metadata", None)
        try:
            self._raise_for_model_response_error(message, configured_output_limit=self._has_configured_output_limit())
        except BaseError:
            if self._has_reported_input_tokens(usage):
                await self._emit_context_usage(ctx, context_window, phase="post_call", usage_metadata=usage)
            raise
        await self._emit_context_usage(ctx, context_window, phase="post_call", usage_metadata=usage)

    @staticmethod
    def _raise_for_model_response_error(
        message: AssistantMessage,
        *,
        configured_output_limit: bool = False,
    ) -> None:
        """Turn provider error responses into rail-visible exceptions."""
        finish_reason = str(getattr(message, "finish_reason", "") or "").strip().lower()
        usage = getattr(message, "usage_metadata", None)
        code = int(getattr(usage, "code", 0) or 0)
        content = getattr(message, "content", "")
        no_answer = not getattr(message, "tool_calls", None) and not (
            isinstance(content, str) and content.strip()
        )
        if finish_reason in {"length", "max_tokens"} and (configured_output_limit or no_answer):
            # A response that has no answer is always incomplete. When the
            # caller explicitly sets max_tokens, a partial answer or tool call
            # is incomplete as well and must be surfaced to the session.
            output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
            raise_error(
                StatusCode.MODEL_CALL_FAILED,
                error_msg=(
                    f"model hit its output limit (finish_reason={finish_reason}, output_tokens={output_tokens}) "
                    "before completing the response"
                ),
                details={"finish_reason": finish_reason, "output_tokens": output_tokens},
            )
        if finish_reason not in {"error", "failed"} and code == 0:
            return
        error_message = str(getattr(usage, "err_msg", "") or getattr(message, "content", "") or "")
        provider_detail = (
            f"provider response error: code={code}, "
            f"finish_reason={finish_reason or 'unknown'}, "
            f"message={error_message[:500] or 'provider returned no error detail'}"
        )
        raise_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=provider_detail,
            details={
                "provider_code": code,
                "finish_reason": finish_reason or "unknown",
                "provider_message": error_message[:500],
            },
        )

    @staticmethod
    def _messages_contain_image_input(messages: Optional[List[Any]]) -> bool:
        if not messages:
            return False

        for message in messages:
            content = getattr(message, "content", None)
            if isinstance(message, dict):
                content = message.get("content")
            if ReActAgent._json_like_contains_image_input(content):
                return True
        return False

    @staticmethod
    def _json_like_contains_image_input(
        value: Any,
        depth: int = 0,
    ) -> bool:
        if depth > _IMAGE_INPUT_SCAN_MAX_DEPTH:
            return False

        if isinstance(value, dict):
            value_type = value.get("type")
            if value_type in ("image", "image_url"):
                return True
            if "image_url" in value or "image" in value:
                return True
            for child in value.values():
                if ReActAgent._json_like_contains_image_input(child, depth + 1):
                    return True
            return False

        if isinstance(value, (list, tuple)):
            for child in value:
                if ReActAgent._json_like_contains_image_input(child, depth + 1):
                    return True
            return False

        return False

    @staticmethod
    def _iter_exception_error_values(value: Any, depth: int = 0) -> Iterable[str]:
        if depth > _IMAGE_INPUT_SCAN_MAX_DEPTH or value is None:
            return

        if isinstance(value, str):
            yield value
            return

        if isinstance(value, (int, float)):
            yield str(value)
            return

        if isinstance(value, dict):
            for child in value.values():
                yield from ReActAgent._iter_exception_error_values(child, depth + 1)
            return

        if isinstance(value, (list, tuple)):
            for child in value:
                yield from ReActAgent._iter_exception_error_values(child, depth + 1)
            return

    @staticmethod
    def _extract_exception_error_values(exc: Exception) -> List[str]:
        values = [str(exc)]

        for attr in ("code", "status_code", "message", "body"):
            attr_value = getattr(exc, attr, None)
            values.extend(ReActAgent._iter_exception_error_values(attr_value))

        response = getattr(exc, "response", None)
        if response is not None:
            values.extend(ReActAgent._iter_exception_error_values(getattr(response, "status_code", None)))
            json_fn = getattr(response, "json", None)
            if callable(json_fn):
                try:
                    values.extend(ReActAgent._iter_exception_error_values(json_fn()))
                except (TypeError, ValueError):
                    pass
            text = getattr(response, "text", None)
            values.extend(ReActAgent._iter_exception_error_values(text))

        return values

    @staticmethod
    def _is_image_input_unsupported_error(exc: Exception) -> bool:
        values = ReActAgent._extract_exception_error_values(exc)
        lowered_values = [value.lower() for value in values if value]
        for value in lowered_values:
            normalized = value.replace("-", "_").replace(" ", "_")
            for code in _IMAGE_INPUT_UNSUPPORTED_ERROR_CODES:
                if normalized == code or normalized.endswith(f"_{code}"):
                    return True

        text = "\n".join(lowered_values)
        for pattern in _IMAGE_INPUT_UNSUPPORTED_ERROR_PATTERNS:
            if pattern in text:
                return True

        return False

    @staticmethod
    def _build_image_input_unsupported_message() -> AssistantMessage:
        return AssistantMessage(
            content=(
                "[Vision Input Unsupported] The current model or endpoint does not support image input.\n"
                "当前主模型或模型服务端点不支持图片输入。\n\n"
                "Suggested alternatives / 建议替代方案：\n"
                "1. If reading a PDF, use `read_file` in text mode or use `pypdf`/`pdfplumber` "
                "to extract text and form fields directly, without rendering pages to images.\n"
                "   如果读取的是 PDF，请使用文本模式读取，或用 `pypdf` 提取文本和表单字段。\n"
                "2. If reading an image (JPG/PNG), describe what information you need and ask the "
                "user for a text transcription, or use an available OCR tool if one is configured.\n"
                "   如果读取的是图片，请描述所需信息并请用户提供文字转录。\n"
                "3. If the task absolutely requires vision, configure a `vision_model_config` "
                "with a vision-capable endpoint.\n"
                "   如果任务必须依赖视觉，请配置支持视觉输入的模型。"
            ),
            tool_calls=[],
        )

    @staticmethod
    def _render_system_messages(
        system_messages: List,
        inputs: Any,
        *,
        extra_render_fields: Optional[Dict[str, str]] = None,
    ) -> None:
        """Render inputs fields into system message placeholders in-place."""
        from openjiuwen.core.session import InteractiveInput

        render_fields: Dict[str, str] = {}
        if isinstance(inputs, dict):
            render_fields.update({k: v for k, v in inputs.items() if isinstance(v, str)})
        elif not isinstance(inputs, InteractiveInput):
            render_fields["query"] = str(inputs)
        if extra_render_fields:
            render_fields.update({key: value for key, value in extra_render_fields.items() if isinstance(value, str)})
        if not render_fields:
            return
        for msg in system_messages:
            if not isinstance(msg.content, str):
                continue
            try:
                msg.content = PromptTemplate(content=msg.content).format(render_fields).content
            except BaseError as e:
                logger.warning("Failed to render system message placeholder: %s", e)

    @staticmethod
    def _is_browser_tool_name(tool_name: str) -> bool:
        lowered_name = str(tool_name or "").lower()
        return (
            lowered_name.startswith("browser_")
            or "browser_" in lowered_name
            or lowered_name.startswith("mcp_playwright")
        )

    @staticmethod
    def _summarize_tool_args_for_log(tool_name: str, tool_args: Any) -> Any:
        """Redact high-risk tool arguments while keeping generic logs useful."""
        name = str(tool_name or "")
        lowered_name = name.lower()

        def parse_args(value: Any) -> Any:
            if isinstance(value, (dict, list)):
                return value
            if not isinstance(value, str):
                return value
            text = value.strip()
            if not text:
                return value
            try:
                return json.loads(text)
            except (TypeError, ValueError):
                return value

        def redact_text(value: Any) -> Dict[str, Any]:
            text = "" if value is None else str(value)
            return {"redacted": True, "kind": type(value).__name__, "length": len(text)}

        parsed = parse_args(tool_args)

        if lowered_name == "task_tool" and isinstance(parsed, dict):
            task_description = parsed.get("task_description")
            task_text = "" if task_description is None else str(task_description)
            summary: Dict[str, Any] = {
                "kind": "task_tool",
                "keys": sorted(str(key) for key in parsed.keys()),
            }
            if "subagent_type" in parsed:
                summary["subagent_type"] = str(parsed.get("subagent_type") or "")[:120]
            if task_text:
                task_hash = hashlib.sha256(task_text.encode("utf-8", errors="ignore")).hexdigest()[:12]
                summary["task_description"] = {
                    "redacted": True,
                    "length": len(task_text),
                    "sha256_12": task_hash,
                }
            return summary

        is_browser_tool = ReActAgent._is_browser_tool_name(lowered_name)
        if not is_browser_tool:
            return tool_args

        if not isinstance(parsed, dict):
            return {"kind": type(parsed).__name__, "repr_length": len(str(parsed)), "redacted": True}

        if lowered_name == "browser_batch_interact":
            steps = parsed.get("steps") if isinstance(parsed.get("steps"), list) else []
            op_counts: Dict[str, int] = {}
            preview = []
            value_keys = {
                "value",
                "text",
                "choose_text",
                "option_text",
                "option_label",
                "option_value",
                "label_value",
                "option_name",
                "values",
            }
            target_keys = {
                "selector",
                "label",
                "placeholder",
                "role",
                "name",
                "testid",
                "option_selector",
                "option_role",
                "year_selector",
                "month_selector",
                "day_selector",
            }
            for index, step in enumerate(steps[:10]):
                if not isinstance(step, dict):
                    preview.append({"index": index, "kind": type(step).__name__})
                    continue
                op = str(step.get("op") or "<missing>")
                op_counts[op] = op_counts.get(op, 0) + 1
                keys = {str(key) for key in step.keys()}
                preview.append(
                    {
                        "index": index,
                        "op": op[:80],
                        "target_keys": sorted(keys & target_keys),
                        "value_keys_redacted": sorted(keys & value_keys),
                    }
                )
            for step in steps[10:]:
                if isinstance(step, dict):
                    op = str(step.get("op") or "<missing>")
                    op_counts[op] = op_counts.get(op, 0) + 1
            return {
                "kind": "browser_batch_interact",
                "step_count": len(steps),
                "op_counts": dict(sorted(op_counts.items())),
                "steps_preview": preview,
                "truncated": len(steps) > len(preview),
                "continue_on_error": bool(parsed.get("continue_on_error", False)),
                "timeout_ms": parsed.get("timeout_ms"),
                "global_timeout_ms": parsed.get("global_timeout_ms"),
            }

        if "run_code" in lowered_name or "evaluate" in lowered_name:
            code = parsed.get("code") or parsed.get("script") or parsed.get("expression") or parsed.get("function")
            return {
                "kind": "code_execution",
                "keys": sorted(str(key) for key in parsed.keys()),
                "code_length": len(str(code or "")),
                "code_redacted": True,
            }

        summary: Dict[str, Any] = {"kind": "dict", "keys": sorted(str(key) for key in parsed.keys())}
        safe_values: Dict[str, Any] = {}
        redacted_values: Dict[str, Any] = {}
        text_keys = {
            "value",
            "text",
            "query",
            "name",
            "email",
            "phone",
            "mobile",
            "password",
            "address",
            "code",
            "script",
            "js",
        }
        for key, value in parsed.items():
            key_str = str(key)
            key_lower = key_str.lower()
            if key_lower in text_keys or any(token in key_lower for token in ("password", "token", "secret")):
                redacted_values[key_str] = redact_text(value)
            elif key_lower in {
                "selector",
                "role",
                "label",
                "placeholder",
                "checked",
                "timeout",
                "timeout_ms",
                "max_items",
            }:
                safe_values[key_str] = value if isinstance(value, (bool, int, float)) else str(value)[:120]
        if safe_values:
            summary["safe_values"] = safe_values
        if redacted_values:
            summary["redacted_values"] = redacted_values
        return summary

    @react_tool_call_scope
    async def _execute_tool_call(
        self,
        ctx: AgentCallbackContext,
        tool_calls: List,
        session: Optional[Session],
        context: ModelContext,
    ) -> list:
        """Execute tool calls in parallel and commit tool messages into context.

        Returns:
            List of (tool_result, tool_message) tuples from ability_manager
        """
        if not tool_calls:
            return []

        for tool_call in tool_calls:
            log_args = self._summarize_tool_args_for_log(tool_call.name, tool_call.arguments)
            tool_name = str(tool_call.name or "")
            is_browser_tool = self._is_browser_tool_name(tool_name)
            if is_browser_tool and browser_agent_log_info is not None:
                browser_agent_log_info("Executing tool: %s with args: %s", tool_name, log_args)
            else:
                logger.info("Executing tool: %s with args: %s", tool_name, log_args)

        journal_key, retention = self._open_tool_fact_journal(session)
        results = await self.ability_manager.execute(
            ctx=ctx,
            tool_call=tool_calls,
            session=session,
            parallel_tool_calls=self._config.parallel_tool_calls,
            **retention,
        )

        tool_names = {call.id: call.name for call in tool_calls}
        # A tool's attachments keep their data only where the model's provider sends them; elsewhere it reads
        # their text or a note.
        model_client_config = getattr(self._llm, "model_client_config", None) or self._config.model_client_config
        rules = tool_attachment_rules(model_client_config)
        keep = rules if rules is not None else False
        for tool_result, tool_message in results:
            if tool_message is not None:
                # A result's files, audio and video: text or a note in the tool message (see message_attachments).
                add_tool_attachments(tool_message, tool_result, keep=keep)
                await context.add_messages(tool_message)
                if cast(ReActAgentConfig, self._config).on_max_iterations != "error":
                    observation = observation_dump(tool_message)
                    observation["name"] = observation.get("name") or tool_names.get(tool_message.tool_call_id)
                    ctx.extra.setdefault("_iteration_observations", []).append(observation)

        notices = self.background_notices
        turn = ctx.extra.get("_background_turn")
        if notices is not None and turn is not None:
            await notices.settle_receipts(turn, context)
        await self._add_tool_result_images(ctx, results, context, journal_key=journal_key)
        return results

    async def _add_tool_result_images(
        self,
        ctx: AgentCallbackContext,
        results: list,
        context: ModelContext,
        *,
        journal_key: Optional[str] = None,
    ) -> None:
        """Give the model the images of tool results in one user message after the tool messages.

        While a call of this assistant turn is still paused, hold them back: a
        user message must not come between the tool messages of one turn.
        """
        image_items = ctx.extra.pop(DEFERRED_TOOL_IMAGES_KEY, None) or []
        for tool_result, tool_message in results:
            call_id = getattr(tool_message, "tool_call_id", None)
            image_items.extend(
                {**item, _TOOL_CALL_ID_ITEM_KEY: call_id} if call_id else item
                for item in self._iter_multimodal_image_items(tool_result)
            )
        # The handler writes the literal boolean True; compare strictly so a
        # context that is not a real AgentCallbackContext (extra is not a
        # dict) cannot read as paused and leak the journal past the batch.
        turn_paused = ctx.extra.get(TOOL_CALLS_STILL_PAUSED_KEY) is True or any(
            isinstance(tool_result, ToolInterruptException) or self._hitl_handler.is_sub_agent_interrupt(tool_result)
            for tool_result, _ in results
        )
        if turn_paused:
            if image_items:
                ctx.extra[DEFERRED_TOOL_IMAGES_KEY] = image_items
            # 仍在暂停期：批量结果尚未全部落上下文，abort 仍需 journal 兜底，不 pop。
            return
        multimodal_message = self._build_multimodal_message_from_items(image_items)
        if multimodal_message is not None:
            await context.add_messages(multimodal_message)

        # Only now are the batch's results in the context; until then an abort uses the journal.
        if journal_key is not None:
            self._tool_fact_journals.pop(journal_key, None)
        return

    @staticmethod
    def _build_multimodal_tool_result_messages(tool_result: Any) -> List[UserMessage]:
        message = ReActAgent._build_multimodal_tool_results_message([tool_result])
        return [message] if message is not None else []

    @staticmethod
    def _build_multimodal_tool_results_message(tool_results: Any) -> Optional[UserMessage]:
        return ReActAgent._build_multimodal_message_from_items(
            item for tool_result in tool_results for item in ReActAgent._iter_multimodal_image_items(tool_result)
        )

    @staticmethod
    def _build_multimodal_message_from_items(image_items: Any) -> Optional[UserMessage]:
        content: List[dict[str, Any]] = []
        loaded_paths: List[str] = []
        shown_once: set[int] = set()
        call_ids: dict[int, str] = {}

        for item in image_items:
            source = str(item.get("source") or "tool")
            source_path = str(item.get("source_path") or "unknown image")
            data_url = item["data_url"]
            loaded_paths.append(source_path)
            content.append(
                {
                    "type": "text",
                    "text": f"Image loaded from {source}: {source_path}",
                }
            )
            image_part = {
                "type": "image_url",
                "image_url": {
                    "url": data_url,
                },
            }
            if item.get("keep_in_context") is False:
                shown_once.add(id(image_part))
            if item.get(_TOOL_CALL_ID_ITEM_KEY):
                call_ids[id(image_part)] = str(item[_TOOL_CALL_ID_ITEM_KEY])
            content.append(image_part)

        if not content:
            return None

        if len(loaded_paths) > 1:
            summary_lines = [
                "Images loaded by tool results:",
                *[f"{index}. {path}" for index, path in enumerate(loaded_paths, start=1)],
            ]
            content.insert(0, {"type": "text", "text": "\n".join(summary_lines)})

        # Mark the message as framework-made, so nothing reads its caption as a user request.
        metadata: dict[str, Any] = {
            OPENJIUWEN_MESSAGE_ORIGIN_METADATA: OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
            OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: OPENJIUWEN_MESSAGE_SOURCE_KIND_TOOL_RESULT_IMAGES,
        }
        if shown_once:
            metadata[_IMAGE_PARTS_SHOWN_ONCE_METADATA] = [
                index for index, part in enumerate(content) if id(part) in shown_once
            ]
        if call_ids:
            # The request builder uses it to show each image with its call (see responses_tool_images).
            metadata[OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA] = {
                str(index): call_ids[id(part)] for index, part in enumerate(content) if id(part) in call_ids
            }
        return UserMessage(content=content, metadata=metadata)

    @staticmethod
    def _iter_multimodal_image_items(tool_result: Any) -> List[dict[str, Any]]:
        return tool_result_image_items(tool_result)

    def _is_interrupted(self, tool_result: Any) -> bool:
        """Detect whether a tool result signals workflow interruption."""
        from openjiuwen.core.workflow import WorkflowExecutionState, WorkflowOutput

        if isinstance(tool_result, WorkflowOutput):
            return tool_result.state == WorkflowExecutionState.INPUT_REQUIRED
        if isinstance(tool_result, list):
            return any(hasattr(item, "type") and item.type == "__interaction__" for item in tool_result)
        return False

    def _extract_component_ids(self, tool_result: Any) -> List[str]:
        """Extract component IDs from an interrupted workflow result, sorted for stability."""
        from openjiuwen.core.workflow import WorkflowOutput

        if isinstance(tool_result, WorkflowOutput) and isinstance(tool_result.result, list):
            ids = []
            for item in tool_result.result:
                if not hasattr(item, "type") or item.type != "__interaction__":
                    continue
                if hasattr(item, "payload") and hasattr(item.payload, "id"):
                    ids.append(item.payload.id)
            return sorted(ids)
        if isinstance(tool_result, list):
            ids = []
            for item in tool_result:
                if not hasattr(item, "type") or item.type != "__interaction__":
                    continue
                if hasattr(item, "payload") and isinstance(item.payload, dict):
                    ids.append(item.payload.get("component_id", ""))
            return sorted(ids)
        return []

    def _extract_workflow_id(self, tool_call: Any) -> str:
        """Resolve workflow_id from tool_call.name via ability_manager."""
        for ability in self._ability_manager.list():
            if ability.name == tool_call.name:
                return ability.id
        return tool_call.name  # fallback

    def _after_execute_tool_call(
        self,
        results: list,
        tool_calls: list,
        ai_message: AssistantMessage,
        iteration: int,
        original_query: str = "",
    ) -> Optional[InterruptionState]:
        """Check tool results for workflow interruption and build InterruptionState if found.

        Collects ALL interrupted workflows into interrupted_workflows dict.
        Sets pending_workflow_id/pending_component_id to the first interrupted one.

        Returns:
            InterruptionState if any workflow result is interrupted, else None
        """
        interrupted: Dict[str, WorkflowInterruptEntry] = {}
        first_workflow_id = None
        first_component_id = None

        for i, (tool_result, _) in enumerate(results):
            if self._is_interrupted(tool_result):
                workflow_id = self._extract_workflow_id(tool_calls[i])
                component_ids = self._extract_component_ids(tool_result)
                interrupted[workflow_id] = WorkflowInterruptEntry(
                    tool_call=tool_calls[i],
                    component_ids=component_ids,
                    workflow_execution_state=tool_result,
                )
                if first_workflow_id is None:
                    first_workflow_id = workflow_id
                    first_component_id = component_ids[0] if component_ids else ""

        if not interrupted:
            return None

        return InterruptionState(
            ai_message=ai_message,
            iteration=iteration,
            interrupted_workflows=interrupted,
            pending_workflow_id=first_workflow_id,
            pending_component_id=first_component_id,
            original_query=original_query,
        )

    def _after_execute_tool_call_for_hitl(
        self,
        results: list,
        tool_calls: list,
        ai_message: AssistantMessage,
        iteration: int,
        original_query: str = "",
    ) -> tuple[Optional["ToolInterruptionState"], list]:
        return self._hitl_handler.build_interrupt_state(
            results, tool_calls, ai_message, iteration, original_query=original_query
        )

    def _save_interruption_state(self, state: InterruptionState, session) -> None:
        if session:
            session.update_state({INTERRUPTION_KEY: state})

    def _load_interruption_state(self, session) -> Optional[InterruptionState]:
        if session:
            return session.get_state(INTERRUPTION_KEY)
        return None

    def _clear_interruption_state(self, session) -> None:
        if session:
            session.update_state({INTERRUPTION_KEY: None})

    def _build_interrupt_result(self, state: InterruptionState) -> Dict[str, Any]:
        """Build the interrupt result dict returned to the caller."""
        pending_entry = state.interrupted_workflows[state.pending_workflow_id]
        record_termination_reason(AgentTerminationReason.TOOL_INTERRUPT)
        return {
            "result_type": "interrupt",
            "workflow_execution_state": pending_entry.workflow_execution_state,
            "component_ids": [state.pending_component_id],
            "termination_reason": AgentTerminationReason.TOOL_INTERRUPT.value,
        }

    async def _commit_interrupt(
        self,
        interrupt: Union[InterruptionState, "ToolInterruptionState"],
        context: ModelContext,
        session: Optional[Session],
        invoke_inputs: InvokeInputs,
        sub_agent_outputs: list = None,
    ) -> Dict[str, Any]:
        """Persist interruption state and return the interrupt result dict.

        Writes a single placeholder ToolMessage for the pending workflow's tool_call.
        """
        if isinstance(interrupt, ToolInterruptionState):
            return await self._hitl_handler.commit_interrupt(
                interrupt, context, session, invoke_inputs, sub_agent_outputs
            )

        pending_entry = interrupt.interrupted_workflows[interrupt.pending_workflow_id]
        await context.add_messages(
            ToolMessage(
                tool_call_id=pending_entry.tool_call.id,
                content="[INTERRUPTED - Waiting for user input]",
            )
        )
        await self.context_engine.save_contexts(session)
        self._save_interruption_state(interrupt, session)
        result = self._build_interrupt_result(interrupt)
        invoke_inputs.result = result
        return result

    async def _handle_resume(
        self,
        interruption_state: Union[InterruptionState, "ToolInterruptionState"],
        user_input: Any,
        ctx: AgentCallbackContext,
        context: ModelContext,
        session: Optional[Session],
        *,
        invoke_inputs: InvokeInputs,
    ) -> Optional[Dict[str, Any]]:
        """Process one resume step.

        Collects user feedback for the pending workflow/component.
        Triggers concurrent resume only when ALL interrupted workflows have feedback.

        Returns interrupt result dict if still waiting, or None to continue ReAct loop.
        """
        if isinstance(interruption_state, ToolInterruptionState):
            resume_ctx = ResumeContext(
                state=interruption_state,
                user_input=user_input,
                ctx=ctx,
                context=context,
                session=session,
                invoke_inputs=invoke_inputs,
                execute_tool_call=self._execute_tool_call,
            )
            return await self._hitl_handler.handle_resume(resume_ctx)

        resume_iteration = interruption_state.iteration
        logger.info(f"Resuming ReAct from iteration {resume_iteration + 1}")

        # Step 1: record feedback for the current pending workflow
        pending_wf_id = interruption_state.pending_workflow_id
        pending_comp_id = interruption_state.pending_component_id
        pending_entry = interruption_state.interrupted_workflows[pending_wf_id]

        interactive_input = self._build_interactive_input(user_input, [pending_comp_id])
        pending_entry.collected_input = interactive_input

        # Step 2: check if all interrupted workflows have collected feedback
        all_collected = all(
            entry.collected_input is not None for entry in interruption_state.interrupted_workflows.values()
        )

        if not all_collected:
            # Find next workflow without feedback and commit interrupt for it
            for wf_id, entry in interruption_state.interrupted_workflows.items():
                if entry.collected_input is None:
                    next_comp_id = entry.component_ids[0] if entry.component_ids else ""
                    interruption_state.pending_workflow_id = wf_id
                    interruption_state.pending_component_id = next_comp_id
                    return await self._commit_interrupt(interruption_state, context, session, invoke_inputs)

        # Step 3: all feedbacks collected — write ai_message and concurrently resume all workflows
        resume_ai_message = copy.deepcopy(interruption_state.ai_message)
        await context.add_messages(resume_ai_message)

        all_tool_calls = []
        for entry in interruption_state.interrupted_workflows.values():
            tc_copy = copy.deepcopy(entry.tool_call)
            tc_copy.arguments = entry.collected_input
            all_tool_calls.append(tc_copy)

        results = await self._execute_tool_call(ctx, all_tool_calls, session, context)
        workflow_interrupt = self._after_execute_tool_call(
            results,
            all_tool_calls,
            resume_ai_message,
            resume_iteration,
            original_query=interruption_state.original_query,
        )
        if workflow_interrupt:
            return await self._commit_interrupt(workflow_interrupt, context, session, invoke_inputs)

        # All workflows completed — continue ReAct loop from next iteration
        ctx.extra[RESUME_START_ITERATION_KEY] = resume_iteration + 1
        return None

    def _extract_user_text(self, user_input: Any) -> str:
        """Extract plain text from user_input (supports InteractiveInput or str)."""
        from openjiuwen.core.session import InteractiveInput

        if isinstance(user_input, InteractiveInput):
            if user_input.user_inputs:
                return str(next(iter(user_input.user_inputs.values())))
            if user_input.raw_inputs is not None:
                return str(user_input.raw_inputs)
            return ""
        return str(user_input)

    def _build_interactive_input(self, user_query: Any, component_ids: List[str]) -> Any:
        """Build an InteractiveInput from user feedback and component IDs."""
        from openjiuwen.core.session import InteractiveInput

        if isinstance(user_query, InteractiveInput):
            provided_ids = set(user_query.user_inputs.keys())
            fallback = next(iter(user_query.user_inputs.values()), "") if provided_ids else ""
            for comp_id in component_ids:
                if comp_id not in provided_ids:
                    user_query.update(comp_id, fallback)
            return user_query
        if component_ids:
            interactive_input = InteractiveInput()
            for comp_id in component_ids:
                interactive_input.update(comp_id, str(user_query))
            return interactive_input
        return InteractiveInput(raw_inputs=str(user_query))

    async def _warn_missing_skill_read_file_tool(self) -> None:
        """
        Log a warning when skill prompt is enabled but the required read_file tool
        is missing from ability_manager.
        """
        tool_infos = await self.ability_manager.list_tool_info()

        has_read_file = False
        existing_tool_names: List[str] = []

        for t in tool_infos or []:
            name = getattr(t, "name", None)
            if isinstance(name, str) and name:
                existing_tool_names.append(name)
                if name == "read_file":
                    has_read_file = True

        if has_read_file:
            return

        err = build_error(
            StatusCode.AGENT_TOOL_NOT_FOUND,
            error_msg=(
                "skill prompt requires tool 'read_file' but it is not found in ability_manager. "
                f"existing_tools={sorted(set(existing_tool_names))}"
            ),
        )
        logger.warning(str(err))

    async def _init_context(self, session: Optional[Session]) -> ModelContext:
        if self._config.context_processors:
            context = await self.context_engine.create_context(
                session=session,
                processors=self._config.context_processors,
            )
        else:
            context = await self.context_engine.create_context(session=session)
        return context

    async def invoke(
        self,
        inputs: Any,
        session: Optional[Session] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Execute ReAct process

        Args:
            inputs: User input, supports the following formats:
                - dict: {"query": "...", "conversation_id": "..."}
                - str: Used directly as query
            session: Session object (required for tool execution)
            **kwargs: Internal flags. _streaming=True selects
                the llm.stream() path inside _railed_model_call.

        Returns:
            Dict with output and result_type
        """
        view = await prepare_request_agent(self, inputs)
        if view is not self:
            with view.activate_request_model():
                return await view.invoke(inputs, session, **kwargs)
        if not isinstance(inputs, (dict, str)):
            raise ValueError("Input must be dict with 'query' or str")

        if isinstance(inputs, dict):
            query = inputs.get("query", "")
            conversation_id = inputs.get("conversation_id")
        else:
            query = inputs
            conversation_id = None

        # Auto-create session when not provided
        need_cleanup = False
        if session is None:
            session_id = conversation_id or "default_session"
            parent_session_id = (
                (inputs.get("parent_session_id") if isinstance(inputs, dict) else None)
                or getattr(self, "_usage_parent_session_id", None)
                or current_usage_delegation().get("parent_session_id")
            )
            session_kwargs: dict[str, Any] = {}
            if parent_session_id:
                session_kwargs["envs"] = {
                    KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV: parent_session_id,
                }
            session = create_agent_session(session_id=session_id, card=self.card, **session_kwargs)
            await session.pre_run(inputs=inputs if isinstance(inputs, dict) else None)
            need_cleanup = True
        return await self._inner_invoke(
            session=session,
            inputs=inputs,
            query=query,
            conversation_id=conversation_id,
            need_cleanup=need_cleanup,
            **kwargs,
        )

    @with_session()
    async def _inner_invoke(self, session, inputs, query, need_cleanup, conversation_id, **kwargs):
        # Capture the host ceiling before candidate rails can mutate runtime config.
        hard_iteration_limit = cast(ReActAgentConfig, self._config).max_iterations_hard_limit
        supplied_ceiling = inputs.get("_host_max_iterations") if isinstance(inputs, dict) else None
        if type(supplied_ceiling) is int and supplied_ceiling > 0:
            if hard_iteration_limit is None:
                hard_iteration_limit = supplied_ceiling
            else:
                hard_iteration_limit = min(hard_iteration_limit, supplied_ceiling)
        parent_usage_attribution = current_usage_attribution()
        delegation_attribution = current_usage_delegation()
        raw_invocation_id = inputs.get("invocation_id") if isinstance(inputs, dict) else None
        raw_turn_number = inputs.get("_turn_number") if isinstance(inputs, dict) else None
        turn_number = (
            raw_turn_number
            if isinstance(raw_turn_number, int) and not isinstance(raw_turn_number, bool) and raw_turn_number > 0
            else None
        )
        invocation_id = str(raw_invocation_id or uuid.uuid4().hex)
        parent_session_id = (
            (inputs.get("parent_session_id") if isinstance(inputs, dict) else None)
            or getattr(self, "_usage_parent_session_id", None)
            or delegation_attribution.get("parent_session_id")
        )
        parent_invocation_id = (
            (inputs.get("parent_invocation_id") if isinstance(inputs, dict) else None)
            or getattr(self, "_usage_parent_invocation_id", None)
            or delegation_attribution.get("parent_invocation_id")
            or current_usage_invocation_id()
        )
        delegation_id = (
            (inputs.get("delegation_id") if isinstance(inputs, dict) else None)
            or getattr(self, "_usage_delegation_id", None)
            or delegation_attribution.get("delegation_id")
        )
        raw_agent_path = (
            (inputs.get("agent_path") if isinstance(inputs, dict) else None)
            or getattr(self, "_usage_agent_path", None)
            or delegation_attribution.get("agent_path")
        )
        if isinstance(raw_agent_path, (list, tuple)):
            agent_path = list(raw_agent_path)
        elif parent_usage_attribution.get("agent_path"):
            agent_path = list(parent_usage_attribution["agent_path"])
            agent_path.append(str(getattr(self.card, "id", None) or getattr(self.card, "name", None) or "agent"))
        else:
            agent_path = [str(getattr(self.card, "id", None) or getattr(self.card, "name", None) or "agent")]

        if isinstance(inputs, dict) and "depth" in inputs:
            depth = int(inputs.get("depth") or 0)
        elif getattr(self, "_usage_depth", None) is not None:
            depth = int(getattr(self, "_usage_depth", 0) or 0)
        elif "depth" in delegation_attribution:
            depth = int(delegation_attribution.get("depth") or 0)
        elif parent_usage_attribution.get("agent_path"):
            depth = int(parent_usage_attribution.get("depth") or 0) + 1
        else:
            depth = 0
        invoke_inputs = InvokeInputs(
            query=query,
            conversation_id=conversation_id,
            parent_session_id=parent_session_id,
            invocation_id=invocation_id,
            parent_invocation_id=parent_invocation_id,
            delegation_id=delegation_id,
            agent_path=agent_path,
            depth=depth,
            turn_number=turn_number,
        )
        ctx = AgentCallbackContext(agent=self, inputs=invoke_inputs, session=session)
        abort_persisted = False
        invocation_accepted = False
        steps_started = False
        steps_closed = False
        agent_interrupted = False
        stream_lifecycle_owner = bool(kwargs.get("_stream_lifecycle_owner"))
        commit_on_abort = self._session_supports_agent_lifecycle(session)
        invocation_token = bind_usage_invocation_id(invocation_id)
        context_usage_attribution = {}
        for key in (
            "product_session_id",
            "parent_cache_identity",
            "cache_mode",
            "cache_scope",
        ):
            if key in delegation_attribution:
                context_usage_attribution[key] = delegation_attribution[key]
        context_usage_attribution.update(
            {
                "parent_session_id": parent_session_id,
                "invocation_id": invocation_id,
                "parent_invocation_id": parent_invocation_id,
                "delegation_id": delegation_id,
                "agent_path": agent_path,
                "depth": depth,
            }
        )
        ctx.context_usage_attribution = context_usage_attribution
        attribution_token = bind_usage_attribution(ctx.context_usage_attribution)
        ctx.extra["_streaming"] = kwargs.get("_streaming", False)
        notices = self.background_notices
        background_turn = None
        if notices is not None and session is not None and session.get_session_id() == notices.session_id:
            background_turn = notices.turn
            if background_turn is not None:
                ctx.extra["_background_turn"] = background_turn
                ctx.extra["origin_turn_id"] = background_turn.turn_id
                ctx.extra["_allow_background_launch"] = background_turn.allow_background
        if isinstance(inputs, dict):
            turn_state = inputs.get("_turn_state")
            if turn_state is not None:
                ctx.extra["_turn_state"] = turn_state
            if invoke_inputs.turn_number is not None:
                ctx.extra["_turn_number"] = invoke_inputs.turn_number
            ctx.extra["user_id"] = inputs.get("user_id", "")
            ctx.extra["run_kind"] = inputs.get("run_kind", "")
            ctx.extra["run_context"] = inputs.get("run_context", "")
            _sq = inputs.get("_steering_queue")
            if _sq is not None:
                ctx.bind_steering_queue(_sq)
            # Harness-driven continuation (NativeHarness.resume): continue the
            # loop over the existing context, without a new user turn.
            if inputs.get("_resume_continuation"):
                ctx.extra["_resume_continuation"] = True
            # Several inputs queued up together and drive this one round. The
            # query is already their joined text; these are the same content
            # unjoined, so ON_USER_MESSAGE rails still see the seams.
            if inputs.get("_input_parts"):
                ctx.extra["_input_parts"] = list(inputs["_input_parts"])

        from openjiuwen.extensions.observability.span_context import standalone_trajectory_execution

        trajectory_scope = ExitStack()
        try:
            trajectory_scope.enter_context(standalone_trajectory_execution(session.get_session_id()))
            async with ctx.lifecycle(AgentCallbackEvent.BEFORE_INVOKE, AgentCallbackEvent.AFTER_INVOKE):
                user_input = ctx.inputs.query
                # A continuation round carries no new query: it picks the
                # preserved context of a paused round back up in place.
                system_turn = background_turn is not None and background_turn.system
                resume_continuation = system_turn or bool(ctx.extra.get("_resume_continuation"))
                if not user_input and not resume_continuation:
                    raise ValueError("Input must contain 'query'")
                invocation_accepted = True

                # Invoke preparation runs between BEFORE_INVOKE and the first
                # ReAct iteration with no events of its own; stage timings turn
                # that window into something a slow-start report can name.
                prep_started_at = time.monotonic()

                hitl_state = self._hitl_handler.load(session)
                interruption_state = hitl_state or self._load_interruption_state(session)
                if interruption_state is not None:
                    if hitl_state is not None:
                        self._hitl_handler.clear(session)
                    else:
                        self._clear_interruption_state(session)
                    # Restore original query so MemoryRail.after_invoke writes the right UserMessage
                    ctx.extra["_original_query"] = interruption_state.original_query
                # Step increments are consumed once per run, right after the
                # HITL state is known and before the loop picks its first round.
                step_checkpoint = (
                    self._iteration_checkpoint_enabled()
                    and self._session_has_step_sink(session)
                )
                step_resume = self._begin_agent_steps(session) if step_checkpoint else None
                steps_started = step_checkpoint
                if not step_checkpoint:
                    await self._settle_stale_agent_steps(session)

                state_loaded_at = time.monotonic()

                context = await self._init_context(session)
                ctx.context = context
                if cast(ReActAgentConfig, self._config).on_max_iterations != "error" and (
                    interruption_state or resume_continuation
                ):
                    ctx.extra["_iteration_observations"] = self._iteration_observations_from_context(context)
                context_ready_at = time.monotonic()

                rendered_system_prompt = self._build_rendered_system_prompt(
                    inputs,
                    extra_render_fields=ctx.extra.get("memory_variables"),
                )
                self.add_prompt_builder_section(
                    _IDENTITY_SECTION,
                    rendered_system_prompt,
                    priority=_IDENTITY_SECTION_PRIORITY,
                )
                system_prompt_ready_at = time.monotonic()

                await self._update_skill_prompt_builder_section(rendered_system_prompt)
                skills_ready_at = time.monotonic()

                tools = await self.ability_manager.list_tool_info()
                tools_revision = self.ability_manager.registry_revision
                tools_ready_at = time.monotonic()

                prep_elapsed = tools_ready_at - prep_started_at
                if prep_elapsed >= SLOW_INVOKE_PREP_SECONDS:
                    logger.info(
                        "[InvokePrep] slow invoke preparation, total_ms=%.1f "
                        "(interruption_state=%.1f context=%.1f system_prompt=%.1f "
                        "skills=%.1f tools=%.1f)",
                        prep_elapsed * 1000,
                        (state_loaded_at - prep_started_at) * 1000,
                        (context_ready_at - state_loaded_at) * 1000,
                        (system_prompt_ready_at - context_ready_at) * 1000,
                        (skills_ready_at - system_prompt_ready_at) * 1000,
                        (tools_ready_at - skills_ready_at) * 1000,
                    )

                start_iteration = 0
                if interruption_state is not None:
                    # A resume finishes the step the interrupt paused before the
                    # loop below opens the next one, so its tool work belongs to
                    # that step's number. The loop has not run yet in this
                    # invocation, so nothing else has stamped the iteration and
                    # the replayed tools would otherwise report iteration 0.
                    ctx.extra["_react_iteration"] = interruption_state.iteration + 1
                    is_tool_interruption = isinstance(interruption_state, ToolInterruptionState)

                    if is_tool_interruption:
                        # Tool Interrupt: not write UserMessage, recovery input is passed to Rail via ctx.extra
                        await self._handle_resume(
                            interruption_state, user_input, ctx, context, session, invoke_inputs=invoke_inputs
                        )
                        start_iteration = ctx.extra.pop(RESUME_START_ITERATION_KEY, 0)
                    else:
                        # Workflow Interrupt
                        await self._admit_user_message(
                            ctx,
                            context,
                            [self._extract_user_text(user_input)],
                            source="resume",
                        )
                        resume_result = await self._handle_resume(
                            interruption_state, user_input, ctx, context, session, invoke_inputs=invoke_inputs
                        )
                        if resume_result is not None:
                            pass  # invoke_inputs.result already set by _handle_resume/_commit_interrupt
                        else:
                            start_iteration = ctx.extra.pop(RESUME_START_ITERATION_KEY, 0)
                elif step_resume is not None:
                    # Crash resume: the replayed context already holds the
                    # original question, so only a different query is added.
                    start_iteration = step_resume.iteration + 1
                    if not resume_continuation and self._step_query(ctx, user_input) != step_resume.query:
                        await self._admit_user_message(
                            ctx,
                            context,
                            self._extract_user_parts(ctx, user_input),
                            source="query",
                        )
                elif not resume_continuation:
                    await self._admit_user_message(
                        ctx,
                        context,
                        self._extract_user_parts(ctx, user_input),
                        source="query",
                    )

                if invoke_inputs.result is None:
                    iteration_limit = self._config.max_iterations
                    if hard_iteration_limit is not None:
                        iteration_limit = min(iteration_limit, hard_iteration_limit)
                    ctx.extra["_iteration_limit"] = iteration_limit
                    empty_response_retries = 0
                    for iteration in range(start_iteration, iteration_limit):
                        logger.info(f"ReAct iteration {iteration + 1}")
                        ctx.extra["_react_iteration"] = iteration + 1

                        # Honor force_finish requests set at iteration boundary
                        # (e.g. by rails on AFTER_REACT_ITERATION). This lets a
                        # graceful abort take effect at the top of the next
                        # iteration, after the previous one fully completes.
                        boundary_finish = ctx.consume_force_finish()
                        if boundary_finish:
                            await self.context_engine.save_contexts(session)
                            invoke_inputs.result = boundary_finish.result
                            break

                        # Inject the steering messages the rails let through
                        # before the next model call.
                        steering = await self._drain_steering_batch(ctx)
                        # Steers still waiting were held back by a rail: they don't stop this call's answer.
                        ctx.extra[_model_stream.STEERS_LEFT_KEY] = ctx.steering_pending_count()
                        if steering:
                            await self._admit_user_message(
                                ctx,
                                context,
                                steering,
                                source="steering",
                                prefix="[STEERING] ",
                            )

                        if self.ability_manager.registry_revision != tools_revision:
                            tools = await self.ability_manager.list_tool_info()
                            tools_revision = self.ability_manager.registry_revision

                        if background_turn is not None:
                            written = await notices.inject(context, background_turn)
                            if system_turn and iteration == start_iteration and not written:
                                invoke_inputs.result = {"output": "", "result_type": "answer"}
                                break

                        try:
                            ai_message = await self._call_model(
                                ctx,
                                context,
                                tools,
                            )
                        except BaseError as err:
                            # The model error family ends the
                            # run as model_error; any other framework error is a plain
                            # error and keeps the frame-less stream it has always had. The
                            # exception still propagates unchanged.
                            ctx.finish(
                                AgentTerminationReason.MODEL_ERROR
                                if _is_model_error(err)
                                else AgentTerminationReason.ERROR
                            )
                            raise

                        finish = ctx.consume_force_finish()
                        if finish:
                            await self.context_engine.save_contexts(session)
                            invoke_inputs.result = finish.result
                            break

                        if not isinstance(ai_message, AssistantMessage):
                            invoke_inputs.result = ai_message if isinstance(ai_message, dict) else {}
                            # Java parity: the non-AssistantMessage branch maps by
                            # result_type with MODEL_ERROR as its fallback
                            # (agent-core-java ReActAgent#terminationReasonForResult call site).
                            record_termination_reason(
                                reason_for_result(invoke_inputs.result, AgentTerminationReason.MODEL_ERROR)
                            )
                            break

                        # An answer stopped partway keeps its text; the turn takes a waiting
                        # instruction, or ends with it.
                        if ctx.extra.pop(_model_stream.STOP_REASON_KEY, None) is not None:
                            if await self._keep_stopped_answer(ctx, context, session, invoke_inputs, ai_message):
                                continue
                            break

                        await context.add_messages(
                            AssistantMessage(
                                content=ai_message.content,
                                metadata=ai_message.metadata,
                                tool_calls=ai_message.tool_calls,
                                reasoning_content=ai_message.reasoning_content,
                                usage_metadata=ai_message.usage_metadata,
                                finish_reason=ai_message.finish_reason,
                                response_id=ai_message.response_id,
                                response_model=ai_message.response_model,
                                provider_metadata=ai_message.provider_metadata,
                                provider_content=ai_message.provider_content,
                            )
                        )

                        if not ai_message.tool_calls:
                            force_model_continue = ctx.consume_model_continue_request()
                            # If steering arrived while the
                            # model was generating, continue
                            # the loop so the next iteration
                            # drains and injects it.
                            if force_model_continue or ctx.has_pending_steering():
                                continue
                            # If the only failure was an unsupported image
                            # input, continue the loop so the model sees the
                            # error message in context and can try a fallback.
                            if ctx.extra.get("_last_image_unsupported"):
                                ctx.extra["_last_image_unsupported"] = False
                                await self.context_engine.save_contexts(session)
                                continue
                            if isinstance(ai_message.content, str) and not ai_message.content.strip():
                                if (
                                    empty_response_retries < EMPTY_RESPONSE_MAX_RETRIES
                                    and iteration + 1 < iteration_limit
                                ):
                                    empty_response_retries += 1
                                    await context.add_messages(
                                        UserMessage(
                                            content=_EMPTY_RESPONSE_NOTICE,
                                            metadata={OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: "empty_response"},
                                        )
                                    )
                                    logger.info(
                                        "[ReActAgent] empty no-tool turn; retry=%s/%s session_id=%s "
                                        "iteration=%s reasoning_present=%s",
                                        empty_response_retries,
                                        EMPTY_RESPONSE_MAX_RETRIES,
                                        session.get_session_id(),
                                        iteration + 1,
                                        bool(ai_message.reasoning_content),
                                    )
                                    continue
                                await self.context_engine.save_contexts(session)
                                if step_checkpoint:
                                    await self._save_agent_step(
                                        session, iteration,
                                        self._step_query(ctx, user_input), final=True,
                                    )
                                invoke_inputs.result = {
                                    "output": EMPTY_RESPONSE_MSG,
                                    "result_type": "error",
                                    "finish_reason": ai_message.finish_reason or "null",
                                    "reasoning_present": bool(ai_message.reasoning_content),
                                }
                                # No usable final answer from the model.
                                ctx.finish(AgentTerminationReason.MODEL_ERROR)
                                break
                            if background_turn is not None and notices.continue_or_seal(
                                background_turn, budget_available=iteration + 1 < iteration_limit,
                            ):
                                continue
                            await self.context_engine.save_contexts(session)
                            result = {"output": ai_message.content, "result_type": "answer"}
                            # The final answer is a completed step too.
                            if step_checkpoint:
                                await self._save_agent_step(
                                    session, iteration,
                                    self._step_query(ctx, user_input), final=True,
                                )
                            invoke_inputs.result = result
                            ctx.finish(AgentTerminationReason.TEXT_TERMINATION)
                            break

                        results = await self._execute_tool_call(ctx, ai_message.tool_calls, session, context)

                        finish = ctx.consume_force_finish()
                        if finish:
                            # The turn ends here; images held for its paused calls go with it.
                            ctx.extra.pop(DEFERRED_TOOL_IMAGES_KEY, None)
                            await self.context_engine.save_contexts(session)
                            invoke_inputs.result = finish.result
                            break

                        hitl_interrupt, sub_agent_outputs = self._after_execute_tool_call_for_hitl(
                            results,
                            ai_message.tool_calls,
                            ai_message,
                            iteration,
                            original_query=ctx.extra.get("_original_query", ""),
                        )
                        if hitl_interrupt:
                            # Images of the calls that finished wait for the paused ones.
                            hitl_interrupt.deferred_tool_images = ctx.extra.pop(DEFERRED_TOOL_IMAGES_KEY, None) or []
                            await self._commit_interrupt(
                                hitl_interrupt, context, session, invoke_inputs, sub_agent_outputs
                            )
                            break

                        workflow_interrupt = self._after_execute_tool_call(
                            results,
                            ai_message.tool_calls,
                            ai_message,
                            iteration,
                            original_query=ctx.extra.get("_original_query", ""),
                        )
                        if workflow_interrupt:
                            await self._commit_interrupt(workflow_interrupt, context, session, invoke_inputs)
                            break

                        # Iteration fully succeeded (LLM + all tools + ToolMessages
                        # all written). Fire AFTER_REACT_ITERATION so rails (e.g.
                        # SnapshotRail) can capture a safe-state snapshot.
                        await ctx.fire(AgentCallbackEvent.AFTER_REACT_ITERATION)
                        if step_checkpoint:
                            # Persist the increment after rails had their say, so
                            # a todo snapshot they wrote belongs to this record.
                            await self.context_engine.save_contexts(session)
                            await self._save_agent_step(
                                session, iteration, self._step_query(ctx, user_input)
                            )
                    else:
                        # The loop exhausted its iteration budget. Honor a
                        # force_finish requested by the final iteration's
                        # AFTER_REACT_ITERATION hook (e.g. graceful abort),
                        # which has no next iteration-top to consume it.
                        boundary_finish = ctx.consume_force_finish()
                        await self.context_engine.save_contexts(session)
                        if boundary_finish is not None:
                            invoke_inputs.result = boundary_finish.result
                        else:
                            invoke_inputs.result = await self._finish_max_iterations(ctx, context, session)
                            if cast(ReActAgentConfig, self._config).on_max_iterations == "final_answer":
                                await self.context_engine.save_contexts(session)

            # after_invoke rails have fired; return result (possibly adapted by rails via ctx.extra)
            final_result = ctx.extra.get("invoke_result", invoke_inputs.result)
            if isinstance(final_result, dict):
                # The invoke result carries the same reason as the
                # terminal frame (a dict a rail injected may lack the key).
                reason = ctx.termination_reason or reason_for_result(final_result, AgentTerminationReason.ERROR)
                final_result = {**final_result, "termination_reason": str(reason)}
            return final_result
        except asyncio.CancelledError:
            # 外部取消（非工具级 CancelledError）。工具级 CancelledError
            # 在 AbilityManager.execute 中会被转成 ToolMessage，不会传播到这里。
            if stream_lifecycle_owner or not invocation_accepted:
                raise
            abort_result = await self._handle_context_abort(
                session,
                marker="[Request cancelled by user]",
                commit_session=commit_on_abort,
                close_steps=steps_started,
            )
            abort_persisted = abort_result.persisted
            steps_closed = abort_result.steps_closed
            raise  # Re-raise to propagate cancellation signal
        except Exception as exc:
            agent_interrupted = isinstance(exc, AgentInterrupt)
            # A model/rail/context failure may happen after the current turn has
            # already been appended to the in-memory context. Preserve the same
            # safe prefix used for cancellation instead of falling back to the
            # last persisted snapshot on the next invocation.
            if stream_lifecycle_owner or not invocation_accepted:
                raise
            abort_result = await self._handle_context_abort(
                session,
                marker="[Request interrupted by an unexpected error]",
                commit_session=commit_on_abort,
                close_steps=steps_started,
                interrupted=agent_interrupted,
            )
            abort_persisted = abort_result.persisted
            steps_closed = abort_result.steps_closed
            raise  # Preserve the original ReAct failure for the caller
        finally:
            try:
                if background_turn is not None:
                    notices.end_turn(background_turn)
                    try:
                        await wait_for_cleanup(
                            notices.settle_receipts(background_turn, ctx.context, discard_missing=True),
                        )
                    except Exception:
                        logger.exception("Unable to reconcile background launch receipts")
                # Close this run's step records before any commit, so
                # post_agent_execute sees an idle or interrupted agent. An invoke
                # rejected before the loop began keeps its resume point. The abort
                # path may have closed them already, before its own commit.
                if steps_started and not steps_closed:
                    step_result = invoke_inputs.result
                    await self._end_agent_steps(
                        session,
                        interrupted=agent_interrupted
                        or (
                            isinstance(step_result, dict)
                            and step_result.get("result_type") == "interrupt"
                        ),
                    )
                if need_cleanup and not stream_lifecycle_owner:
                    if invocation_accepted and not abort_persisted:
                        await self.context_engine.save_contexts(session)
                    await session.close_stream()
                    if invocation_accepted and not abort_persisted:
                        await session.commit()
            finally:
                # The invoke scope (reset, classification, exception
                # publication and restore) is owned by AgentCallbackContext.lifecycle.
                try:
                    reset_usage_attribution(attribution_token)
                    reset_usage_invocation_id(invocation_token)
                finally:
                    trajectory_scope.close()

    @staticmethod
    def _iteration_observations_from_context(context: ModelContext) -> list[dict[str, Any]]:
        """Recover persisted evidence from the current user turn, including HITL resumes."""
        observations: list[dict[str, Any]] = []
        tool_names: dict[str, str] = {}
        for message in context.get_messages():
            if isinstance(message, UserMessage):
                metadata = message.metadata or {}
                source = metadata.get(OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA)
                if source in (None, "query"):
                    observations.clear()
                    tool_names.clear()
            elif isinstance(message, AssistantMessage):
                tool_names.update({call.id: call.name for call in message.tool_calls or []})
            elif isinstance(message, ToolMessage):
                observation = observation_dump(message)
                observation["name"] = observation.get("name") or tool_names.get(message.tool_call_id)
                observations.append(observation)
        return observations

    async def _finish_max_iterations(
        self, ctx: AgentCallbackContext, context: ModelContext, session: Session
    ) -> dict[str, Any]:
        """Return an explicitly incomplete result, optionally with a final answer.

        This is outside the tool loop: even a provider that ignores the tool-free
        request cannot execute another tool. Cancellation still propagates through
        invoke's normal abort/persistence path.

        The exhaustion reason is recorded only on the returns that
        actually deliver this result. The finalization call can end the run by
        itself — a rail's forceFinish (its consumption records ``force_finish``
        or ``cancelled``) or a cancellation (the AFTER_INVOKE fallback records
        ``cancelled``) — and an entry-time record would win over both.
        """
        result = {
            "output": "Max iterations reached without completion",
            "result_type": "error",
            "termination_reason": AgentTerminationReason.MAX_ITERATIONS.value,
            "iterations_used": int(ctx.extra.get("_react_iteration", 0)),
            "truncated_by_max_iterations": True,
            "max_iterations": ctx.extra.get("_iteration_limit", self._config.max_iterations),
            "finalization_attempted": False,
            "finalization_succeeded": False,
        }
        strategy = cast(ReActAgentConfig, self._config).on_max_iterations
        logger.warning(
            "ReAct iteration limit reached: iterations_used=%s limit=%s strategy=%s",
            result["iterations_used"],
            result["max_iterations"],
            strategy,
        )
        if strategy == "error":
            ctx.finish(AgentTerminationReason.MAX_ITERATIONS)
            return result

        observations = list(ctx.extra.get("_iteration_observations", []))
        seen = {item.get("tool_call_id") for item in observations}
        # Workflow/HITL replay can append ToolMessages outside _execute_tool_call.
        for observation in self._iteration_observations_from_context(context):
            if observation.get("tool_call_id") not in seen:
                observations.append(observation)
                seen.add(observation.get("tool_call_id"))
        result["observations"] = observations
        if strategy == "return_observations":
            # Do not label partial tool evidence as a successful answer.
            ctx.finish(AgentTerminationReason.MAX_ITERATIONS)
            return result

        await context.add_messages(
            UserMessage(
                content=(
                    "The tool iteration limit has been reached. Do not call any more tools. "
                    "Give a best-effort final answer using the evidence already collected. "
                    "Clearly state any missing information or unfinished work."
                ),
                metadata={OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: "iteration_limit"},
            )
        )
        ctx.extra["_finalizing_max_iterations"] = True
        result["finalization_attempted"] = True
        try:
            answer = await self._call_model(ctx, context, None)
            finish = ctx.consume_force_finish()
            if finish is not None:
                return finish.result
            if isinstance(answer, dict):
                # The run still ended by exhausting its iterations; a rail that
                # force-finished already recorded its own reason first.
                ctx.finish(AgentTerminationReason.MAX_ITERATIONS)
                return answer
            if ctx.consume_model_continue_request() or ctx.has_pending_steering():
                result["finalization_error"] = "Finalization requires further model work or pending user input"
            elif not isinstance(answer, AssistantMessage) or answer.tool_calls:
                result["finalization_error"] = "Finalization did not produce a tool-free answer"
            elif not answer.content or (isinstance(answer.content, str) and not answer.content.strip()):
                result["finalization_error"] = "Finalization did not produce a tool-free answer"
            else:
                finish_reason = str(answer.finish_reason or "").strip().lower()
                if finish_reason in {"length", "max_tokens", "content_filter", "error", "failed"}:
                    result["finalization_error"] = f"Finalization did not complete: {finish_reason}"
                else:
                    await context.add_messages(answer)
                    result.update(output=answer.content, result_type="answer", finalization_succeeded=True)
        except Exception as exc:
            logger.warning("ReAct iteration-limit finalization failed: %s", exc)
            result["finalization_error"] = str(exc)
        finally:
            ctx.extra.pop("_finalizing_max_iterations", None)
        ctx.finish(AgentTerminationReason.MAX_ITERATIONS)
        return result

    async def write_invoke_result_to_stream(
        self,
        result: Dict[str, Any],
        session: Session,
    ) -> None:
        """Public wrapper — delegates to the internal implementation.

        Each run's terminal frame is written at most once: writing the same
        result object a second time is dropped (the next run has its own
        result). The delivered ``termination_reason`` value set is an additive
        wire contract; consumers must ignore unknown values.
        """
        await self._write_invoke_result_to_stream(result, session)

    async def _write_invoke_result_to_stream(
        self,
        result: Dict[str, Any],
        session: Session,
    ) -> None:
        """Write the final invoke result to the session stream.

        For interrupt results, only emit the single OutputSchema whose payload.id
        matches the pending_component_id, so callers see exactly one interaction chunk.
        """
        result_type = result.get("result_type", "")
        if result_type == "interrupt":
            if "interrupt_ids" in result:
                await self._hitl_handler.write_interrupt_to_stream(result, session)
            else:
                workflow_state = result.get("workflow_execution_state")
                component_ids = result.get("component_ids", [])
                pending_id = component_ids[0] if component_ids else None
                schemas = (
                    workflow_state.result
                    if workflow_state is not None and isinstance(getattr(workflow_state, "result", None), list)
                    else []
                )
                for schema in schemas:
                    if pending_id is None:
                        await session.write_stream(schema)
                        continue
                    if hasattr(schema, "payload") and hasattr(schema.payload, "id") and schema.payload.id == pending_id:
                        await session.write_stream(schema)
        else:
            if not claim_terminal_frame(result):
                # At most one answer-class terminal frame per run.
                logger.debug("terminal frame already written; dropping duplicate result_type=%s", result_type)
                return
            # The frame always describes the run the payload belongs to: the
            # reason invoke wrote into the payload wins, then a record still in
            # scope, then the payload's own result_type mapping.
            declared = result.get("termination_reason")
            reason: Union[AgentTerminationReason, str] = (
                declared if declared else current_termination_reason() or terminal_frame_reason(result)
            )
            await session.write_stream(
                OutputSchema(
                    type="answer",
                    index=0,
                    payload={
                        **result,
                        "output": result.get("output", ""),
                        "result_type": result_type,
                        "termination_reason": str(reason),
                    },
                )
            )

    async def _write_best_effort_frame(
        self,
        result: Dict[str, Any],
        session: Session,
        note: str,
    ) -> None:
        """Write a terminal frame that is a courtesy, not a promise.

        A consumer that stopped reading must not change how the run ended: the
        caller's error is what propagates, so a failed delivery is logged, not
        raised. Cancellation is not swallowed here — it propagates as usual.
        ``note`` labels the frame in the warning line when delivery fails.
        """
        try:
            await self._write_invoke_result_to_stream(result, session)
        except Exception:  # noqa: BLE001 - the caller's cause must win
            logger.warning("%s frame not delivered", note, exc_info=True)

    async def stream(
        self,
        inputs: Any,
        session: Optional[Session] = None,
        stream_modes: Optional[List[StreamMode]] = None,
        *,
        _background_task_lifecycle=None,
    ) -> AsyncIterator[Any]:
        """Stream execute ReAct process

        Args:
            inputs: User input
            session: Session object (if None, auto create)
            stream_modes: Native writer channels to yield. None yields all frames, [] yields none.

        Yields:
            Session writer envelopes for the selected channels.
        """
        view = await prepare_request_agent(self, inputs)
        if view is not self:
            async with aclosing(view.stream(
                inputs, session, stream_modes, _background_task_lifecycle=_background_task_lifecycle,
            )) as frames:
                async for frame in frames:
                    yield frame
            return
        # Auto-create session when not provided
        need_cleanup = False
        if session is None:
            if isinstance(inputs, dict):
                conversation_id = inputs.get("conversation_id")
            else:
                conversation_id = None
            session_id = conversation_id or "default_session"
            parent_session_id = inputs.get("parent_session_id") if isinstance(inputs, dict) else None
            session_kwargs: dict[str, Any] = {}
            if parent_session_id:
                session_kwargs["envs"] = {
                    KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV: parent_session_id,
                }
            session = create_agent_session(session_id=session_id, card=self.card, **session_kwargs)
            need_cleanup = True

        # Only manage agent-session stream lifecycle, not workflow sessions.
        self.is_agent_session = self._session_supports_agent_lifecycle(session)
        # self.is_agent_session = isinstance(session, AgentSession)
        if self.is_agent_session:
            await session.pre_run(inputs=inputs if isinstance(inputs, dict) else None)

        async with aclosing(
            self._inner_stream(
                session=session,
                inputs=inputs,
                need_cleanup=need_cleanup,
                _background_task_lifecycle=_background_task_lifecycle,
            )
        ) as chunks:
            async for chunk in chunks:
                if stream_modes is None or stream_mode_for_chunk(chunk) in stream_modes:
                    yield chunk

    @with_session()
    async def _inner_stream(self, session, inputs, need_cleanup, _background_task_lifecycle=None):
        abort_persisted = False

        async def stream_process():
            nonlocal abort_persisted
            result_received = False
            try:
                lease = getattr(self, "_request_model_lease", None)
                # Bind in the producer task, never across a yield to the stream consumer.
                with lease.activate() if lease is not None else nullcontext():
                    final_result = await self.invoke(
                        inputs,
                        session,
                        _streaming=True,
                        _stream_lifecycle_owner=True,
                    )
                result_received = True
                if isinstance(final_result, list):
                    for schema in final_result:
                        await session.write_stream(schema)
                else:
                    await self._write_invoke_result_to_stream(final_result, session)
            except asyncio.CancelledError as cancelled:
                if _background_task_lifecycle is not None:
                    _background_task_lifecycle.begin_finalization(asyncio.current_task())
                # Best-effort cancelled frame (the consumer may
                # already be gone; delivery is not a hard promise). The reason
                # was recorded by the AFTER_INVOKE fallback inside invoke.
                cancelled_reason = termination_reason_of(cancelled) or AgentTerminationReason.CANCELLED
                # A cancellation that lands while this run's own result is
                # being written must not add a second terminal frame — the run ended
                # by delivering a result, the frame already describes it.
                if not result_received:
                    await self._write_best_effort_frame(
                        {
                            "output": "Cancelled by user",
                            "result_type": "cancelled",
                            "termination_reason": str(cancelled_reason),
                        },
                        session,
                        "cancelled",
                    )
                abort_result = await self._handle_context_abort(
                    session,
                    marker="[Request cancelled by user]",
                    commit_session=self.is_agent_session,
                )
                abort_persisted = abort_result.persisted
                raise
            except BaseError as err:
                # Only a model-class framework error gets a terminal frame; other
                # BaseError keep the frame-less stream they had before. The frame
                # is written before the abort marker, matching the cancel branch.
                if termination_reason_of(err) is AgentTerminationReason.MODEL_ERROR:
                    await self._write_best_effort_frame(
                        {
                            "output": str(err),
                            "result_type": "error",
                            "termination_reason": AgentTerminationReason.MODEL_ERROR.value,
                        },
                        session,
                        "model-error",
                    )
                abort_result = await self._handle_context_abort(
                    session,
                    marker="[Request interrupted by an unexpected error]",
                    commit_session=self.is_agent_session,
                )
                abort_persisted = abort_result.persisted
                raise
            except Exception as e:
                logger.error("ReActAgent stream error: %s", e, exc_info=True)
                if _background_task_lifecycle is not None:
                    _background_task_lifecycle.begin_finalization(asyncio.current_task())
                abort_result = await self._handle_context_abort(
                    session,
                    marker="[Request interrupted by an unexpected error]",
                    commit_session=self.is_agent_session,
                )
                abort_persisted = abort_result.persisted
                error_result = {"output": str(e), "result_type": "error"}
                await self._write_invoke_result_to_stream(error_result, session)
            finally:
                if _background_task_lifecycle is not None:
                    _background_task_lifecycle.begin_finalization(asyncio.current_task())
                if need_cleanup and not abort_persisted:
                    await self.context_engine.save_contexts(session)
                if self.is_agent_session:
                    await session.close_stream()
                    if not abort_persisted:
                        await session.commit()

        if self.is_agent_session:
            # Agent sessions use stream_iterator for consuming output
            task = asyncio.create_task(stream_process())

            if _background_task_lifecycle is not None:
                async with _background_task_lifecycle.scope(task):
                    async for result in session.stream_iterator():
                        yield result
                    # Consumer cancellation must not propagate directly into
                    # a producer already committing its native Session.
                    await asyncio.shield(task)
                return

            try:
                async for result in session.stream_iterator():
                    yield result
                await task
            finally:
                # The consumer owns the producer, including early aclose/cancellation.
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        else:
            # Workflow sessions: just run stream_process, output goes to session.write_stream()
            # The workflow graph consumes from session.write_stream() via StreamWriterManager
            await stream_process()

    async def clear_session(self, session_id: str = "default_session"):
        """Release session resources and clear context cache."""
        from openjiuwen.core.runner import Runner

        await Runner.release(session_id=session_id)
        await self.context_engine.clear_context(session_id=session_id)
        # A session ID is the aggregation scope.  Clearing the in-memory
        # context does not end that logical session, so its usage totals and
        # sequence remain cumulative when the ID is reused.

    async def clear_context_messages(
        self,
        session_id: str = "default_session_id",
        context_id: str = "default_context_id",
    ) -> bool:
        """Clear messages in context without removing the context instance.

        Clears messages from the specified context while keeping the context
        instance in the pool, allowing subsequent requests to reuse the same context.

        Args:
            session_id: Session identifier
            context_id: Context identifier (defaults to "default_context_id")

        Returns:
            True if context exists and messages were cleared
            False if context does not exist

        Note:
            Triggers ContextEvents.CONTEXT_CLEARED event
        """
        context = self.context_engine.get_context(
            context_id=context_id,
            session_id=session_id,
        )
        if context is None:
            return False

        await context.clear_messages(with_history=False)
        return True

    @staticmethod
    def _session_supports_agent_lifecycle(session: Session) -> bool:
        """Return whether ReAct owns the agent-session persistence lifecycle."""
        return session is not None and all(
            callable(getattr(session, method_name, None)) for method_name in ("pre_run", "close_stream", "commit")
        )

    @staticmethod
    def _session_has_step_sink(session) -> bool:
        """Whether the session really implements the step API.

        Duck-typed doubles (MagicMock sessions used by older tests) expose the
        attribute without being a bound method; they do not participate, so the
        loop keeps its pre-feature save pattern for them.
        """
        save = getattr(session, "save_agent_step", None)
        return inspect.ismethod(save) or inspect.isfunction(save)

    def _iteration_checkpoint_enabled(self) -> bool:
        """Whether this run persists a step after each completed iteration."""
        config = getattr(self._config, "context_engine_config", None)
        return bool(getattr(config, "enable_iteration_checkpoint", True))

    @staticmethod
    def _begin_agent_steps(session) -> "StepResume | None":
        """Take the step resume point, if this session keeps step records."""
        begin = getattr(session, "begin_agent_steps", None)
        if not callable(begin):
            return None
        try:
            resume = begin()
        except Exception:  # noqa: BLE001 - a broken checkpointer must not break the turn
            logger.debug("[ReActAgent] begin_agent_steps failed", exc_info=True)
            return None
        return resume if isinstance(resume, StepResume) else None

    async def _save_agent_step(
        self,
        session,
        iteration: int,
        query: str,
        *,
        final: bool = False,
    ) -> None:
        """Append this iteration's increment without failing the run."""
        save = getattr(session, "save_agent_step", None)
        if not callable(save):
            return
        try:
            result = save(iteration, query, final=final)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.warning(
                "[ReActAgent] failed to persist agent step session_id=%s iteration=%s final=%s",
                session.get_session_id() if hasattr(session, "get_session_id") else "",
                iteration,
                final,
                exc_info=True,
            )

    async def _end_agent_steps(self, session, *, interrupted: bool) -> bool:
        """Close step records without masking the exception that got us here.

        Returns True when the session accepted the close, so the abort path can
        tell ``invoke``'s ``finally`` not to repeat it after a commit clears
        the records.
        """
        end = getattr(session, "end_agent_steps", None)
        if not callable(end):
            return False
        try:
            result = end(interrupted)
            if inspect.isawaitable(result):
                await asyncio.shield(result)
        except (Exception, asyncio.CancelledError):
            logger.warning(
                "[ReActAgent] failed to close agent steps session_id=%s interrupted=%s",
                session.get_session_id() if hasattr(session, "get_session_id") else "",
                interrupted,
                exc_info=True,
            )
            return False
        return True

    async def _settle_stale_agent_steps(self, session) -> None:
        """Drop a replayed resume point when this run writes no step records.

        A host that turned ``enable_iteration_checkpoint`` off never begins a
        new track. Without settling the replayed ``resume_pending`` track, every
        ``post_agent_execute`` would skip the blob and the session would never
        persist again.
        """
        if not self._session_has_step_sink(session):
            return
        peek = getattr(session, "peek_agent_step_resume", None)
        settle = getattr(session, "settle_agent_steps", None)
        if not callable(peek) or not callable(settle):
            return
        try:
            if peek() is None:
                return
            result = settle()
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: BLE001 - a broken checkpointer must not break the turn
            logger.warning(
                "[ReActAgent] failed to settle leftover agent steps session_id=%s",
                session.get_session_id() if hasattr(session, "get_session_id") else "",
                exc_info=True,
            )

    @staticmethod
    def _step_query(ctx, user_input) -> str:
        """Query the step records belong to."""
        original = ctx.extra.get("_original_query")
        if original:
            return original
        return user_input if isinstance(user_input, str) else repr(user_input)


    async def _handle_context_abort(
        self,
        session: Session,
        *,
        marker: str,
        commit_session: Optional[bool] = None,
        close_steps: bool = False,
        interrupted: bool = False,
    ) -> _AbortPersistResult:
        """Clean and persist the current turn after cancellation or failure.

        The context is cleaned before persistence so a subsequent invocation
        can continue from the current turn rather than restoring the previous
        checkpoint. The original exception/cancellation is still propagated by
        the caller.

        ``interrupted`` lets a HITL abort close its step track as an interrupt
        instead of writing a ``final`` record, so a crash before the blob is
        written still resumes the pending confirmation.
        """
        try:
            await asyncio.shield(self._cleanup_context_after_abort(session, marker=marker))
        except asyncio.CancelledError:
            logger.info(
                "Context cleanup was shielded but the caller was cancelled again for session %s",
                session.get_session_id(),
            )
        except Exception:
            logger.warning(
                "Failed to cleanup context after ReAct abort for session %s",
                session.get_session_id(),
                exc_info=True,
            )

        return await self._persist_context_after_abort(
            session,
            commit_session=commit_session,
            close_steps=close_steps,
            interrupted=interrupted,
        )

    async def _cleanup_context_after_abort(
        self,
        session: Session,
        *,
        marker: str,
    ) -> None:
        """Keep the aborted turn's user query; drop incomplete tool debris.

        Unlike ``clear_context_messages``, this preserves the current-turn
        ``UserMessage`` (and any fully completed tool pairs) so the next turn
        in the same session still sees what the user asked before the abort.
        """
        session_id = session.get_session_id()
        journal = self._tool_fact_journals.pop(session_id, None)
        context = self.context_engine.get_context(session_id=session_id)
        if context is None:
            return

        current = context.get_messages(with_history=False)
        if not current:
            return

        if self._config is not None and self._config.retain_tool_facts_on_abort:
            kept = self._retain_cancelled_turn_messages(current, journal or {}, marker=marker)
        else:
            kept = self._sanitize_cancelled_turn_messages(current, marker=marker)
        context.set_messages(kept, with_history=False)

    async def _persist_context_after_abort(
        self,
        session: Session,
        *,
        commit_session: Optional[bool] = None,
        close_steps: bool = False,
        interrupted: bool = False,
    ) -> _AbortPersistResult:
        """Persist cleaned context and commit only agent-owned sessions.

        An externally supplied agent session is still committed on abort: the
        Runner commits it on the normal path, but does not reach ``post_run``
        when the agent raises. Workflow/custom sessions remain caller-owned and
        are never committed here.
        """
        try:
            await asyncio.shield(self.context_engine.save_contexts(session))
        except asyncio.CancelledError:
            logger.info(
                "Context save was shielded but the caller was cancelled again for session %s",
                session.get_session_id(),
            )
            return _AbortPersistResult(False)
        except Exception:
            logger.warning(
                "Failed to save context after ReAct abort for session %s",
                session.get_session_id(),
                exc_info=True,
            )
            return _AbortPersistResult(False)

        if commit_session is None:
            commit_session = self._session_supports_agent_lifecycle(session)
        if not commit_session:
            return _AbortPersistResult(True)

        commit = getattr(session, "commit", None)
        if not callable(commit):
            return _AbortPersistResult(True)

        steps_closed = False
        if close_steps:
            # post_agent_execute writes the full state only once the agent is
            # idle or interrupted, so close the track before committing the
            # cleaned prefix.
            steps_closed = await self._end_agent_steps(session, interrupted=interrupted)

        try:
            commit_result = commit()
            if inspect.isawaitable(commit_result):
                await asyncio.shield(commit_result)
        except asyncio.CancelledError:
            logger.info(
                "Session commit was shielded but the caller was cancelled again for session %s",
                session.get_session_id(),
            )
            return _AbortPersistResult(False, steps_closed)
        except Exception:
            logger.warning(
                "Failed to commit session after ReAct abort for session %s",
                session.get_session_id(),
                exc_info=True,
            )
            return _AbortPersistResult(False, steps_closed)

        return _AbortPersistResult(True, steps_closed)

    async def _save_contexts_on_cancel(self, session: Session) -> None:
        """Compatibility wrapper for cancellation-specific callers."""
        try:
            await self._persist_context_after_abort(session)
        except asyncio.CancelledError:
            # Preserve the historical contract of this compatibility helper:
            # repeated cancellation must not make its task fail.
            logger.info(
                "Cancellation-specific context persistence was cancelled for session %s",
                session.get_session_id(),
            )

    def _open_tool_fact_journal(self, session: Optional[Session]) -> Tuple[Optional[str], Dict[str, Any]]:
        """Start the batch's journal when retaining tool facts; returns its key and extra execute arguments."""
        config = self._config
        if config is None or not config.retain_tool_facts_on_abort or session is None:
            return None, {}
        journal_key = session.get_session_id()
        journal: Dict[str, ToolMessage] = {}
        self._tool_fact_journals[journal_key] = journal

        def on_tool_result(tool_call: ToolCall, message: Optional[ToolMessage]) -> None:
            # Every reported message may enter the context; None means the call has no result yet.
            if message is None:
                journal.pop(tool_call.id, None)
            else:
                journal[tool_call.id] = message

        # Passed only when retaining, so callers that wrap or replace execute keep their call shape.
        return journal_key, {"on_tool_result": on_tool_result}

    @staticmethod
    def _retain_cancelled_turn_messages(
        messages: List[Any],
        journal: Dict[str, ToolMessage],
        marker: str = "[Request cancelled by user]",
    ) -> List[Any]:
        """Keep an aborted turn's real tool facts (retain_tool_facts_on_abort).

        Each tool call group is kept: results already in the context stay, results the
        batch obtained but did not write yet are added from ``journal`` in call order, and
        calls still without a result are left for the caller to resolve. Orphan tool
        results are dropped and the turn ends with the abort marker, as in
        ``_sanitize_cancelled_turn_messages``.
        """
        kept: List[Any] = []
        i = 0
        n = len(messages)
        while i < n:
            msg = messages[i]
            if isinstance(msg, AssistantMessage) and msg.tool_calls:
                kept.append(msg)
                call_ids = [getattr(tc, "id", None) for tc in msg.tool_calls if getattr(tc, "id", None)]
                answered = set()
                j = i + 1
                while j < n and isinstance(messages[j], ToolMessage):
                    # Results of other calls are orphans here and are dropped.
                    if messages[j].tool_call_id in call_ids and messages[j].tool_call_id not in answered:
                        kept.append(messages[j])
                        answered.add(messages[j].tool_call_id)
                    j += 1
                for tc_id in call_ids:
                    if tc_id not in answered and tc_id in journal:
                        kept.append(journal[tc_id])
                        answered.add(tc_id)
                i = j
                continue

            if isinstance(msg, ToolMessage):
                # Orphan tool result without a matching assistant tool_calls.
                i += 1
                continue

            kept.append(msg)
            i += 1

        if kept:
            last = kept[-1]
            already_marked = (
                isinstance(last, AssistantMessage)
                and not last.tool_calls
                and last.content == marker
            )
            if not already_marked:
                kept.append(AssistantMessage(content=marker))
        return kept

    @staticmethod
    def _sanitize_cancelled_turn_messages(
        messages: List[Any],
        marker: str = "[Request cancelled by user]",
    ) -> List[Any]:
        """Return a LLM-safe prefix of an aborted turn's messages.

        Keeps user text and completed assistant/tool pairs. Drops incomplete
        tool_call blocks. Appends the supplied abort marker unless it already
        ends the retained turn.
        """
        kept: List[Any] = []
        i = 0
        n = len(messages)
        while i < n:
            msg = messages[i]
            if isinstance(msg, AssistantMessage) and msg.tool_calls:
                tool_ids = [getattr(tc, "id", None) for tc in msg.tool_calls if getattr(tc, "id", None)]
                needed = set(tool_ids)
                found: Dict[str, ToolMessage] = {}
                j = i + 1
                while j < n and isinstance(messages[j], ToolMessage):
                    tool_msg = messages[j]
                    found[tool_msg.tool_call_id] = tool_msg
                    j += 1
                if needed and needed <= set(found.keys()):
                    kept.append(msg)
                    for tool_id in tool_ids:
                        kept.append(found[tool_id])
                    i = j
                else:
                    # Incomplete tool block: drop assistant + partial tools.
                    i = j
                continue

            if isinstance(msg, ToolMessage):
                # Orphan tool result without a matching assistant tool_calls.
                i += 1
                continue

            kept.append(msg)
            i += 1

        if kept:
            last = kept[-1]
            already_marked = (
                isinstance(last, AssistantMessage)
                and not last.tool_calls
                and last.content == marker
            )
            if not already_marked:
                kept.append(AssistantMessage(content=marker))
        return kept


__all__ = [
    "ReActAgent",
    "ReActAgentConfig",
]
