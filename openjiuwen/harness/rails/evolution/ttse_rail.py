# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TTSERail: Two-Track Self-Evolution as a native jiuwen rail.

Subclasses :class:`EvolutionRail` so FACT/TIP dual-track induction and
injection run on the shared trajectory-collection machinery without coupling
to the skill-body track:

  * **Track 1 (FACT)** - declarative environment facts.
  * **Track 2 (meta-TIP)** - capability selection (which skill/tool to use and
    when) plus procedures for tasks that used no skill.

Injection happens in ``before_model_call``. The frozen TTSE algorithm lives
in :mod:`openjiuwen.agent_evolving.ttse`; this rail is the I/O layer
(trajectory source, capability enumeration, persistence, prompt section).

Evolve (success detect + induction) uses an **invoke-local** clean window:
each ``before_invoke`` resets this rail's scope window so prior session
rounds are not fed into detect/induce. Message projection also uses
``invoke_local=True`` so the first LLM span does not re-import earlier
rounds from its full request prompt. Other evolution rails keep their own
windows.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import OrderedDict
from copy import copy, deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, List, Mapping, Optional, Sequence, Tuple

from openjiuwen.agent_evolving.trajectory.messages import (
    DEFAULT_EVOLUTION_MESSAGE_FIELDS,
    MessageField,
    trajectory_to_messages,
)
from openjiuwen.agent_evolving.trajectory.model import Trajectory
from openjiuwen.core.common.background_tasks import BackgroundTask
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.memory.lite.embeddings import EmbeddingProvider
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.single_agent.interrupt.state import INTERRUPTION_KEY
from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, RunKind
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentKind
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution.evolution_rail import (
    EvolutionRail,
    PreparedEvolutionInput,
)

from openjiuwen.agent_evolving.ttse.capabilities import (
    list_capability_names,
    parse_capability_names_from_text,
    render_capabilities,
)
from openjiuwen.agent_evolving.ttse.catalog import project_catalog, render_catalog_markdown
from openjiuwen.agent_evolving.ttse.classify import classify_rules
from openjiuwen.agent_evolving.prompts.sections.ttse import (
    TTSE_REVIEW_FOLLOWUP_TAG,
    TTSE_REVIEW_PROTOCOL_CN,
    TTSE_REVIEW_PROTOCOL_EN,
    ttse_review_followup_prompt,
)
from openjiuwen.agent_evolving.tools.ttse_commit import create_ttse_commit_tool
from openjiuwen.agent_evolving.ttse.config import TTSEConfig, normalize_ttse_trigger_mode
from openjiuwen.agent_evolving.ttse.consult import TTSE_CONSULT_TOOL_NAME, create_ttse_consult_tools
from openjiuwen.agent_evolving.ttse.dream import (
    bump_dream_session_count,
    load_dream_state,
    run_dream_pass,
)
from openjiuwen.agent_evolving.ttse.induction import (
    blame,
    induce,
    induce_batch,
    match_duplicate_rule,
    synthesize,
)
from openjiuwen.agent_evolving.ttse.induce_context import build_induce_evidence
from openjiuwen.agent_evolving.ttse.render import (
    DISK_CATALOG_GUIDANCE_CN,
    DISK_CATALOG_GUIDANCE_EN,
    rules_numbered,
)
from openjiuwen.agent_evolving.ttse.stores import _norm, shared_store
from openjiuwen.agent_evolving.ttse.success import (
    SignalBasedSuccessDetector,
    SuccessDetector,
    SuccessOutcome,
)
from openjiuwen.agent_evolving.ttse.trajectory_adapter import count_tool_calls, extract_final_reply

_TTSE_CATALOG_SECTION = "ttse_catalog"
_TTSE_CATALOG_PRIORITY = 200
_TTSE_PROMPT_PRIORITY = 43
_TTSE_REVIEW_PROMPT_PRIORITY = 44
_CONSULT_RULE_LINE = re.compile(r"^\d+\.\s+(.+)$")
_CONSULT_TRUNCATED = "… [truncated]"


def _consulted_rules(messages: Sequence[Any], flat: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Bank rules whose text appeared in this task's ``ttse_consult`` results.

    Consult numbers are local to each response, so identity is normalized rule
    text. Truncated lines are dropped and cannot match a bank record.
    """
    seen: set[tuple[str, str]] = set()
    for raw in messages or []:
        msg = raw if isinstance(raw, dict) else {
            "role": getattr(raw, "role", ""),
            "name": getattr(raw, "name", None),
            "content": getattr(raw, "content", ""),
        }
        if (msg.get("role") or "") != "tool" or (msg.get("name") or "") != TTSE_CONSULT_TOOL_NAME:
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            content = "" if content is None else str(content)
        section = ""
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or _CONSULT_TRUNCATED in stripped:
                continue
            if stripped == "# FACT":
                section = "fact"
                continue
            if stripped == "# TIP":
                section = "tip"
                continue
            if not section:
                continue
            match = _CONSULT_RULE_LINE.match(stripped)
            if match is None:
                continue
            seen.add((section, _norm(match.group(1))))
    if not seen:
        return []
    return [(text, rtype) for text, rtype in flat if (rtype, _norm(text)) in seen]


@dataclass(frozen=True)
class _TTSEPreparedEvolutionInput(PreparedEvolutionInput):
    """Detached TTSE evolution input with rail-local induction state."""

    ttse_capabilities: str = ""
    ttse_task_query: str = ""
    ttse_invoke_tool_calls: int = 0


class TTSERail(EvolutionRail):
    """``EvolutionRail`` + FACT/TIP dual-track induction and injection.

    Detect/induce consume only the current invoke's trajectory (this rail
    resets its clean window in ``_on_before_invoke``). With
    ``trigger_mode="review"`` (the default) induction is not run from
    ``after_invoke``; every ``review_interval`` ordinary task iterations the
    rail inserts a self-check, and ``commit_ttse_induction`` writes the bank
    directly. ``trigger_mode="invoke"`` keeps every-invoke induction.
    Catalog injection and Auto-dream are independent of that window.
    """

    def __init__(
        self,
        *,
        llm: Model,
        model: str,
        ttse_config: Optional[TTSEConfig] = None,
        embedding: Optional[EmbeddingProvider] = None,
        success_detector: Optional[SuccessDetector] = None,
        review_trigger: Optional[bool] = None,
        review_interval: int = 5,
        **kwargs: Any,
    ) -> None:
        if review_interval < 1:
            raise ValueError("review_interval must be >= 1")
        self._ttse_llm = llm
        self._ttse_model = model
        # Shallow-copy so resolving embedding does not mutate the caller's config.
        self._ttse_config = TTSEConfig() if ttse_config is None else copy(ttse_config)
        self._trigger_mode = normalize_ttse_trigger_mode(getattr(self._ttse_config, "trigger_mode", "review"))
        self._ttse_config.trigger_mode = self._trigger_mode
        self._review_trigger = self._trigger_mode == "review" if review_trigger is None else bool(review_trigger)
        self._review_interval = review_interval
        self._review_non_followup_count = 0
        self._skip_review_count_this_invoke = False
        self._last_real_task_query = ""
        self._max_tracked_sessions = 256
        self._pending_commit_sessions: OrderedDict[str, bool] = OrderedDict()
        self._invoke_is_followup_by_session: OrderedDict[str, bool] = OrderedDict()
        self._last_completed_turn_by_session: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._commit_tools: list = []
        resolved = embedding if embedding is not None else self._ttse_config.embedding
        self._ttse_config.embedding = resolved
        self._ttse_store = shared_store(self._ttse_config, embedding=resolved)
        # Pluggable success detector gates the blame/synthesize pass.
        self._success_detector = success_detector or SignalBasedSuccessDetector(
            llm=llm,
            model=model,
            config=self._ttse_config,
        )
        # Serializes the whole bank-mutating reflection (blame/retire/synth/induce)
        # and Auto-dream so concurrent background jobs don't interleave.
        # Lock lives on the shared store so two sessions cannot wipe each other.
        self._evolution_lock = self._ttse_store.evolution_lock
        # Batch induce buffer: when batch_size > 1, per-task observations collect
        # here and induce as ONE call every batch_size tasks (cost amortization).
        # All access is inside _evolution_lock, so it stays race-free.
        self._batch_buffer: list[dict] = []
        # Last capability list seen during induction; reused by flush() which
        # has no ctx/agent to introspect.
        self._last_capabilities: Optional[str] = None
        self._agent: Any = None
        self._consult_tools: list = []
        self._attachment_manager: Any = None
        # Auto-dream: count non-follow-up task iterations between silent runs.
        self._dream_non_followup_count: int = 0
        self._dream_task: Optional[asyncio.Task] = None
        self._closing = False
        self._catalog_sessions: set[str] = set()
        self._close_waiters: set[asyncio.Task] = set()
        super().__init__(**kwargs)

    def init(self, agent) -> None:
        super().init(agent)
        self._agent = agent
        self._attachment_manager = getattr(agent, "prompt_attachment_manager", None)
        self._sync_consult_tool(agent)
        self._sync_commit_tool(agent)
        builder = getattr(agent, "system_prompt_builder", None)
        self._apply_catalog_guidance(builder)
        self._apply_review_protocol(builder)

    def uninit(self, agent) -> None:
        self.begin_close()
        task = self._dream_task
        self._dream_task = None
        if task is not None and not task.done():
            task.cancel()
        self._drop_consult_tool(agent)
        self._consult_tools = []
        self._drop_commit_tool(agent)
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section(SectionName.TTSE_FACTS_TIPS)
            builder.remove_section(SectionName.TTSE_REVIEW_PROTOCOL)
        self._agent = None
        self._attachment_manager = None
        self._pending_commit_sessions.clear()
        self._invoke_is_followup_by_session.clear()
        self._last_completed_turn_by_session.clear()
        super().uninit(agent)

    @property
    def closing(self) -> bool:
        """Whether this instance has stopped admitting evolution work."""
        return self._closing

    def begin_close(self) -> None:
        """Stop new induction and dream scheduling without discarding in-flight work."""
        self._closing = True

    async def clear_catalog(self, session_id: str | None = None) -> None:
        """Remove only this rail's dynamic catalog attachments."""
        manager = self._attachment_manager
        sessions = {session_id} if session_id else set(self._catalog_sessions)
        if manager is not None:
            for sid in sessions:
                await manager.clear_section(session_id=sid, section=_TTSE_CATALOG_SECTION)
        self._catalog_sessions.difference_update(sessions)

    async def aclose(self, *, timeout: float = 10.0, grace_timeout: float = 5.0) -> None:
        """Drain induction and dream before unregistration.

        Timeout leaves this rail closing, retaining handles for a later retry.
        The host must keep its dependencies alive and must not replace its writer
        until this method succeeds. Cancellation-resistant work is never treated
        as stopped merely because the host's waiting budget expired.
        """
        if timeout < 0 or grace_timeout < 0:
            raise ValueError("TTSE close timeouts must be non-negative")
        self.begin_close()

        async def wait_handle(handle) -> None:
            try:
                await handle.wait()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("[TTSERail] background outcome during close: %s", exc)

        # Repeated close attempts reuse their monitors instead of abandoning them.
        if not self._close_waiters:
            self._close_waiters.update(
                asyncio.create_task(wait_handle(handle))
                for handle in self._bg_tasks if not handle.done()
            )
            self._close_waiters.add(asyncio.create_task(self._ttse_store.flush_inject_metadata()))
        dream = self._dream_task
        tasks = set(self._close_waiters)
        if dream is not None:
            tasks.add(dream)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
        else:
            pending = set()
        # Store saves use worker threads. Cancelling their asyncio awaiter does
        # not stop a thread's write, so retain the actual work until it exits.
        # The second budget is a grace period, not permission to lose a writer.
        tasks.update(self._close_waiters)
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=grace_timeout if pending else 0)
            for task in done:
                if not task.cancelled():
                    task.exception()
        if pending or any(not handle.done() for handle in self._bg_tasks):
            raise TimeoutError("TTSE closing_timeout: background work has not stopped")
        self._close_waiters.clear()
        self._bg_tasks.clear()
        self._dream_task = None
        self._pending_commit_sessions.clear()
        self._invoke_is_followup_by_session.clear()
        self._last_completed_turn_by_session.clear()
        await self.clear_catalog()

    def update_llm(self, llm: Model, model: str) -> None:
        """Hot-update induction and success-detection LLM clients."""
        self._ttse_llm = llm
        self._ttse_model = model
        detector = self._success_detector
        update = getattr(detector, "update_llm", None)
        if callable(update):
            update(llm, model)

    def apply_runtime_config(
        self,
        *,
        store_path: str,
        evolve_enabled: bool,
        inject_enabled: bool,
    ) -> None:
        """Update live store path and evolve/inject flags without remounting."""
        cfg = self._ttse_config
        old_path = str(getattr(cfg, "store_path", "") or "")
        cfg.store_path = store_path
        cfg.evolve_enabled = evolve_enabled
        cfg.inject_enabled = inject_enabled
        if old_path != store_path:
            self._ttse_store.reload()
        self.sync_inject_mode()
        agent = self._agent
        builder = getattr(agent, "system_prompt_builder", None) if agent is not None else None
        if agent is not None:
            self._sync_commit_tool(agent)
        self._apply_catalog_guidance(builder)
        self._apply_review_protocol(builder)

    def sync_inject_mode(self) -> None:
        """Register or drop ``ttse_consult`` after a live ``inject_enabled`` change."""
        if self._agent is not None:
            self._sync_consult_tool(self._agent)

    def _sync_consult_tool(self, agent) -> None:
        want = bool(self._ttse_config.inject_enabled)
        have = bool(self._consult_tools)
        if want and not have:
            tools = create_ttse_consult_tools(
                self._ttse_store,
                max_chars=int(getattr(self._ttse_config, "consult_max_chars", 8000) or 8000),
                max_rules=int(getattr(self._ttse_config, "consult_max_rules", 40) or 40),
                default_top_k=int(getattr(self._ttse_config, "consult_top_k", 8) or 8),
                rrf_k=int(getattr(self._ttse_config, "consult_rrf_k", 60) or 60),
            )
            self._register_runtime_tools(agent, tools)
            self._consult_tools = tools
            logger.info("[TTSERail] registered %s", TTSE_CONSULT_TOOL_NAME)
        elif have and not want:
            self._drop_consult_tool(agent)

    def _drop_consult_tool(self, agent) -> None:
        if not self._consult_tools:
            return
        self._unregister_runtime_tools(agent, self._consult_tools)
        self._consult_tools = []
        logger.info("[TTSERail] unregistered %s", TTSE_CONSULT_TOOL_NAME)

    def _sync_commit_tool(self, agent) -> None:
        """Register the commit tool only while review-mode induction is active."""
        want = (
            self._trigger_mode == "review"
            and self._review_trigger
            and bool(self._ttse_config.evolve_enabled)
        )
        have = bool(self._commit_tools)
        if want and not have:
            tool = create_ttse_commit_tool(self)
            self._register_runtime_tools(agent, [tool])
            self._commit_tools = [tool]
            logger.info("[TTSERail] registered commit_ttse_induction")
        elif have and not want:
            self._drop_commit_tool(agent)

    def _drop_commit_tool(self, agent) -> None:
        if not self._commit_tools:
            return
        self._unregister_runtime_tools(agent, self._commit_tools)
        self._commit_tools = []
        logger.info("[TTSERail] unregistered commit_ttse_induction")

    # ------------------------------------------------------------------
    # Evolution: FACT/meta-TIP induction
    # ------------------------------------------------------------------

    def _set_bounded(self, store: OrderedDict[str, Any], key: str, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > self._max_tracked_sessions:
            store.popitem(last=False)

    def _resolve_session_key(
        self,
        ctx: Optional[AgentCallbackContext] = None,
        capture: Any = None,
    ) -> str:
        if capture is not None and getattr(capture, "session_id", None):
            return str(capture.session_id)
        sid = self._catalog_session_id(ctx) if ctx is not None else None
        if sid:
            return str(sid)
        inputs = getattr(ctx, "inputs", None) if ctx is not None else None
        cid = getattr(inputs, "conversation_id", None)
        if cid:
            return str(cid)
        return "__default__"

    @staticmethod
    def _is_interrupted_turn(ctx: Optional[AgentCallbackContext]) -> bool:
        if ctx is None:
            return False
        inputs = getattr(ctx, "inputs", None)
        result = getattr(inputs, "result", None)
        if isinstance(result, Mapping) and str(result.get("result_type") or "").lower() == "interrupt":
            return True
        session = getattr(ctx, "session", None)
        get_state = getattr(session, "get_state", None)
        if callable(get_state):
            try:
                if get_state(INTERRUPTION_KEY) is not None:
                    return True
            except Exception:
                logger.debug("[TTSERail] failed to inspect session interruption state", exc_info=True)
        return False

    @classmethod
    def _is_followup_ctx(cls, ctx: Optional[AgentCallbackContext], raw_query: Any = None) -> bool:
        if isinstance(raw_query, str) and cls._is_review_followup_text(raw_query):
            return True
        if ctx is None:
            return False
        inputs = getattr(ctx, "inputs", None)
        if bool(getattr(inputs, "is_follow_up", False)):
            return True
        extra = getattr(ctx, "extra", None) or {}
        return bool(extra.get("is_follow_up", False))

    @classmethod
    def _messages_end_with_followup(cls, messages: Sequence[Any]) -> bool:
        for msg in reversed(messages or ()):
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role != "user":
                continue
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            return cls._is_review_followup_text(str(content or ""))
        return False

    async def _dispatch_prepared_evolution(
        self,
        prepared: _TTSEPreparedEvolutionInput,
        *,
        task_name: str = "ttse-commit",
    ) -> None:
        if self._async_evolution:
            task = asyncio.create_task(self._safe_run_evolution(prepared), name=task_name)
            self._bg_tasks.add(BackgroundTask.from_asyncio_task(task, group="evolution"))
            self._bg_tasks = {item for item in self._bg_tasks if not item.done()}
        else:
            await self._safe_run_evolution(prepared)

    async def _on_before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Drop prior-round spans so detect/induce see only this invoke."""
        capture = self._current_capture()
        session_key = self._resolve_session_key(ctx, capture=capture)
        raw_query = getattr(getattr(ctx, "inputs", None), "query", None)
        is_interrupt_resume = isinstance(raw_query, InteractiveInput) or (
            isinstance(raw_query, str) and self._is_interactive_input_repr(raw_query)
        )
        is_followup = self._is_followup_ctx(ctx, raw_query)
        if not is_interrupt_resume:
            self._skip_review_count_this_invoke = False
            self._pending_commit_sessions.pop(session_key, None)
            self._set_bounded(self._invoke_is_followup_by_session, session_key, is_followup)
        query = self._extract_query(ctx)
        if query and not self._is_system_injected_user_text(query):
            self._last_real_task_query = query
        if capture is not None:
            capture.background = self._is_background_run(ctx)
        if not is_interrupt_resume:
            self._reset_current_scope()

    @staticmethod
    def _trajectory_to_messages(
        trajectory: Optional[Trajectory],
        *,
        fields: Collection[MessageField] = DEFAULT_EVOLUTION_MESSAGE_FIELDS,
    ) -> List[dict]:
        """Project clean-window spans without re-importing prior-round prompts."""
        if trajectory is None:
            return []
        return trajectory_to_messages(trajectory, fields=fields, invoke_local=True)

    def _allow_evolution_trigger(self, trigger_point, ctx: AgentCallbackContext) -> bool:
        """Allow passive ``after_invoke`` induction only in ``invoke`` mode.

        ``review`` mode writes the bank from the task-loop self-check instead.
        Heartbeat and cron runs never grow the bank.
        """
        del trigger_point
        if self._closing or not self._ttse_config.evolve_enabled:
            return False
        if self._trigger_mode != "invoke":
            return False
        if ctx is not None and self._is_background_run(ctx):
            return False
        return True

    @staticmethod
    def _is_background_run(ctx: AgentCallbackContext) -> bool:
        inputs = getattr(ctx, "inputs", None)
        for method_name in ("is_heartbeat", "is_cron"):
            method = getattr(inputs, method_name, None)
            if callable(method) and method():
                return True

        run_kind = getattr(inputs, "run_kind", None)
        if run_kind is None:
            run_kind = getattr(ctx, "extra", {}).get("run_kind") if ctx is not None else None
        if run_kind in (RunKind.HEARTBEAT, RunKind.CRON):
            return True
        if isinstance(run_kind, str) and run_kind in {RunKind.HEARTBEAT.value, RunKind.CRON.value}:
            return True

        conversation_id = getattr(inputs, "conversation_id", None)
        if not isinstance(conversation_id, str):
            return False
        cid = conversation_id.strip()
        return cid in {"heartbeat", "cron"} or cid.startswith(("heartbeat_", "cron_", "heartbeat:", "cron:"))

    async def _prepare_evolution_input(
        self,
        trajectory: Trajectory,
        ctx: AgentCallbackContext,
    ) -> Optional[_TTSEPreparedEvolutionInput]:
        """Capture invoke-local messages and TTSE fields while ctx is alive.

        ``trajectory`` / messages are from this invoke's clean window only
        (see ``_on_before_invoke``); message projection uses ``invoke_local``
        so the first LLM span does not re-import earlier session rounds from
        its full request prompt.
        """
        if not self._ttse_config.evolve_enabled:
            return None

        prepared = await super()._prepare_evolution_input(trajectory, ctx)
        if prepared is None:
            return None

        messages = list(prepared.messages)
        capabilities = ""
        agent = getattr(ctx, "agent", None) or self._agent
        try:
            capabilities = await render_capabilities(agent)
        except Exception as exc:  # noqa: BLE001 - never block prepare
            logger.warning("[TTSERail] capability enumeration failed: %s", exc)

        task_query = (
            self._extract_query(ctx)
            or self._real_user_task_query(messages)
            or self._last_real_task_query
        )
        return _TTSEPreparedEvolutionInput(
            trajectory=prepared.trajectory,
            messages=tuple(deepcopy(messages)),
            skill_name="ttse",
            ttse_capabilities=capabilities,
            ttse_task_query=task_query,
            ttse_invoke_tool_calls=count_tool_calls(messages),
        )

    @staticmethod
    def _snapshot_from_prepared(prepared: _TTSEPreparedEvolutionInput) -> dict[str, Any]:
        """Build the dict shape expected by success detectors / induction."""
        return {
            "messages": [deepcopy(message) for message in prepared.messages],
            "ttse_capabilities": prepared.ttse_capabilities,
            "ttse_task_query": prepared.ttse_task_query,
            "ttse_invoke_tool_calls": prepared.ttse_invoke_tool_calls,
        }

    async def run_evolution(self, prepared: _TTSEPreparedEvolutionInput) -> None:
        """Run TTSE induction from one detached, immutable input."""
        if not self._ttse_config.evolve_enabled:
            logger.debug("[TTSERail] run_evolution skipped: evolve_enabled=False")
            return
        if not isinstance(prepared, PreparedEvolutionInput):
            raise TypeError("prepared must be a PreparedEvolutionInput")
        if prepared.trajectory is None:
            logger.debug("[TTSERail] run_evolution skipped: trajectory is None")
            return
        logger.info("[TTSERail] run_evolution started")
        try:
            snapshot = (
                self._snapshot_from_prepared(prepared)
                if isinstance(prepared, _TTSEPreparedEvolutionInput)
                else {
                    "messages": [deepcopy(message) for message in prepared.messages],
                }
            )
            await self._run_ttse_induction(
                prepared.trajectory,
                ctx=None,
                snapshot=snapshot,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSERail] induction failed: %s", exc)

    async def induce_from_external_snapshot(self, snapshot: Optional[dict]) -> None:
        """Induce from a caller-built snapshot, skipping the review cadence.

        Diagnosis and a future attribution module enter here. The snapshot
        keeps the keys ``_prepare_evolution_input`` already writes.
        """
        if self._closing or not self._ttse_config.evolve_enabled:
            return
        payload = dict(snapshot or {})
        await self._run_ttse_induction(payload.get("trajectory"), ctx=None, snapshot=payload)

    def _capture_for_commit(self, ctx: Optional[AgentCallbackContext] = None):
        """Return the invoke capture the commit tool should freeze.

        ``BEFORE_INVOKE`` stores the capture on the round task. The task-loop
        scheduler runs the model and this tool on another task, so the
        contextvar is empty there. The capture itself stays on the rail and
        can be found from the tool callback's session.
        """
        capture = self._current_capture()
        if capture is not None:
            return capture
        if ctx is not None:
            resolved = self._resolve_capture(ctx=ctx)
            if resolved is not None:
                return resolved
        with self._subscription_lock:
            captures = list(self._active_captures.values())
        if len(captures) == 1:
            return captures[0]
        if len(captures) > 1:
            logger.warning(
                "[TTSERail] commit skipped: %s active trajectory captures and no matching session",
                len(captures),
            )
        return None

    async def _render_commit_capabilities(self, ctx: Optional[AgentCallbackContext] = None) -> str:
        agent = self._agent or (getattr(ctx, "agent", None) if ctx is not None else None)
        if agent is None:
            return ""
        try:
            return await render_capabilities(agent)
        except Exception as exc:  # noqa: BLE001 - never block the commit
            logger.warning("[TTSERail] capability enumeration failed: %s", exc)
            return ""

    async def _dispatch_cached_turn_commit(
        self,
        cached: dict[str, Any],
        ctx: Optional[AgentCallbackContext] = None,
    ) -> dict:
        capabilities = await self._render_commit_capabilities(ctx)
        prepared = _TTSEPreparedEvolutionInput(
            trajectory=cached["trajectory"],
            messages=tuple(deepcopy(cached["messages"])),
            skill_name="ttse",
            ttse_capabilities=capabilities,
            ttse_task_query=str(cached.get("ttse_task_query") or self._last_real_task_query),
            ttse_invoke_tool_calls=int(cached.get("ttse_invoke_tool_calls") or 0),
        )
        self._skip_review_count_this_invoke = True
        await self._dispatch_prepared_evolution(prepared, task_name="ttse-commit")
        return {"success": True, "status": "started"}

    async def commit_current_invoke(self, ctx: Optional[AgentCallbackContext] = None) -> dict:
        """Freeze the active invoke (or defer until after_invoke) and write FACT/TIP."""
        if self._closing or not self._ttse_config.evolve_enabled:
            return {"success": False, "status": "skipped"}
        capture = self._capture_for_commit(ctx)
        if capture is None:
            logger.warning("[TTSERail] commit skipped: invoke capture is not visible to the tool")
            return {"success": False, "status": "skipped"}
        if getattr(capture, "background", False):
            logger.info("[TTSERail] commit skipped: background run")
            return {"success": False, "status": "skipped"}

        session_key = self._resolve_session_key(ctx, capture=capture)
        is_followup = self._invoke_is_followup_by_session.get(session_key, False)
        if is_followup and session_key in self._last_completed_turn_by_session:
            cached = self._last_completed_turn_by_session.pop(session_key)
            logger.info(
                "[TTSERail] follow-up commit using cached completed turn session_id=%s",
                session_key,
            )
            return await self._dispatch_cached_turn_commit(cached, ctx=ctx)

        trajectory = self.get_trajectory(
            session_id=capture.session_id,
            member_id=capture.member_id,
            team_id=capture.team_id,
        )
        if trajectory is None:
            logger.warning("[TTSERail] commit skipped: trajectory window is empty")
            return {"success": False, "status": "skipped"}
        messages = self._trajectory_to_messages(trajectory)
        if not is_followup and self._messages_end_with_followup(messages):
            is_followup = True
            if session_key in self._last_completed_turn_by_session:
                cached = self._last_completed_turn_by_session.pop(session_key)
                logger.info(
                    "[TTSERail] follow-up commit using cached completed turn session_id=%s",
                    session_key,
                )
                return await self._dispatch_cached_turn_commit(cached, ctx=ctx)

        tool_calls = count_tool_calls(messages)
        has_final_reply = bool(extract_final_reply(messages))
        if not is_followup and not has_final_reply and tool_calls > 0:
            self._set_bounded(self._pending_commit_sessions, session_key, True)
            self._skip_review_count_this_invoke = True
            logger.info(
                "[TTSERail] deferred commit until after_invoke session_id=%s tool_calls=%s",
                session_key,
                tool_calls,
            )
            return {"success": True, "status": "scheduled"}

        capabilities = await self._render_commit_capabilities(ctx)
        query = self._real_user_task_query(messages) or self._last_real_task_query
        prepared = _TTSEPreparedEvolutionInput(
            trajectory=trajectory,
            messages=tuple(deepcopy(messages)),
            skill_name="ttse",
            ttse_capabilities=capabilities,
            ttse_task_query=query,
            ttse_invoke_tool_calls=tool_calls,
        )
        self._skip_review_count_this_invoke = True
        await self._dispatch_prepared_evolution(prepared, task_name="ttse-commit")
        return {"success": True, "status": "started"}

    async def _run_ttse_induction(
        self,
        trajectory,
        ctx: Optional[AgentCallbackContext] = None,
        *,
        snapshot: Optional[dict] = None,
    ) -> None:
        snapshot = snapshot or {}
        messages = snapshot.get("messages")
        if messages is None:
            messages = self._trajectory_to_messages(trajectory)

        capabilities = snapshot.get("ttse_capabilities")
        if capabilities is None:
            capabilities = await render_capabilities(getattr(ctx, "agent", None))
        # Cache so flush() (which has no ctx) can reuse the real capability list.
        self._last_capabilities = capabilities

        task_query = snapshot.get("ttse_task_query") or self._extract_query(ctx)
        if not task_query:
            task_query = self._last_user_text(messages)

        evidence = build_induce_evidence(
            messages,
            task_query=task_query or "",
            dim_scores=snapshot.get("ttse_dim_scores") if isinstance(snapshot.get("ttse_dim_scores"), dict) else None,
            overall=snapshot.get("ttse_score"),
            traj_char_budget=self._ttse_config.traj_char_budget,
            language="en",
        )
        if evidence.is_empty:
            logger.debug("[TTSERail] induction skipped: empty conversation/tool evidence")
            return
        logger.info(
            "[TTSERail] starting induction query=%s batch_size=%s has_capabilities=%s",
            (task_query or "")[:80],
            self._ttse_config.batch_size,
            bool(capabilities),
        )

        # Whole-section lock: the reflection reads the bank (dedup inputs in
        # ``induce``/``induce_batch``, snapshots in ``_blame_and_retire``) and
        # then mutates it (retire/add). In async-evolution mode a fresh
        # background reflection is spawned per invoke, so two could interleave
        # and clobber each other's dedup view or retire. Serialize the whole
        # read-modify-write so one reflection's bank view is stable end to end.
        # Detect runs outside the lock: Judge LLM must not hold the bank lock.
        result = await self._success_detector.detect(trajectory, messages, ctx=ctx, snapshot=snapshot)
        outcome = result.outcome
        logger.info(
            "[TTSERail] success detect outcome=%s reason=%s score=%s",
            outcome,
            result.reason,
            result.score,
        )

        if outcome == "skip":
            logger.info("[TTSERail] induction skipped: detect outcome=skip (%s)", result.reason)
            return

        evidence_text = evidence.evidence_text
        async with self._evolution_lock:
            self._ttse_store.reload_if_disk_newer()
            if self._ttse_config.batch_size <= 1:
                # Per-task mode (reference ``learn``): induce on EVERY task.
                # success -> tactics; fail -> blame/retire/synthesize -> induce.
                # partial induces without blame.
                if outcome == "fail":
                    await self._blame_and_resolve(
                        task_query, evidence_text, capabilities, messages
                    )
                logger.info(
                    "[TTSERail] induce() start outcome=%s query=%s",
                    outcome,
                    (task_query or "")[:80],
                )
                facts, tips = await induce(
                    llm=self._ttse_llm,
                    model=self._ttse_model,
                    policy=self._ttse_config.induce_llm_policy,
                    task_prompt=task_query,
                    conversation_snippet=evidence.conversation_snippet,
                    tool_call_chain=evidence.tool_call_chain,
                    capabilities=capabilities,
                    existing_facts=self._ttse_store.facts_texts(),
                    existing_tips=self._ttse_store.tips_texts(),
                    outcome=outcome,
                    grader_note=evidence.grader_note,
                )
                logger.info(
                    "[TTSERail] induce() done outcome=%s facts=%s tips=%s",
                    outcome,
                    len(facts),
                    len(tips),
                )
                added = await self._add_rules(facts, tips)
                if added:
                    logger.info(
                        "[TTSERail] induced %s new rule(s) (outcome=%s); bank stats=%s",
                        added,
                        outcome,
                        self._ttse_store.stats(),
                    )
                await self._maybe_project_catalog()
                return

            # Batch mode (reference ``learn_batch``): buffer this task. blame/retire
            # still run per failed task (concentrated here); synthesize + induce
            # run ONCE per batch -> N tasks amortize to a single induce LLM call.
            buffered_evidence = evidence_text
            if self._ttse_config.batch_traj_budget and self._ttse_config.batch_traj_budget > 0:
                buffered_evidence = buffered_evidence[: self._ttse_config.batch_traj_budget]
            self._batch_buffer.append(
                {
                    "task_id": snapshot.get("task_id") or "",
                    "task_prompt": task_query,
                    "conversation_snippet": evidence.conversation_snippet,
                    "tool_call_chain": evidence.tool_call_chain,
                    "grader_note": evidence.grader_note,
                    "outcome": outcome,
                    # Keep a bounded evidence blob for per-task blame only.
                    "_evidence_text": buffered_evidence,
                }
            )
            if outcome == "fail":
                await self._blame_and_retire(task_query, buffered_evidence, messages)
            if len(self._batch_buffer) >= self._ttse_config.batch_size:
                await self._flush_batch(capabilities)

    async def _blame_and_retire(
        self,
        task_query: str,
        evidence_text: str,
        messages: Sequence[Any],
    ) -> None:
        """Fail path step 1: blame -> retire (no synthesize).

        Shared by the per-task and batch paths so blame/retire can run per
        failed task while synthesize is deferred to once-per-batch.
        Candidates are the bank rules this task actually retrieved via
        ``ttse_consult``, not the whole bank.
        """
        flat = self._ttse_store.snapshot_flat()
        if not flat:
            logger.info("[TTSERail] blame skipped: bank is empty")
            return
        flat = _consulted_rules(messages, flat)
        if not flat:
            logger.info("[TTSERail] blame skipped: this task consulted no bank rules")
            return
        logger.info("[TTSERail] blaming %s consulted rule(s)", len(flat))
        numbered = rules_numbered(flat)
        idx, reason = await blame(
            llm=self._ttse_llm,
            model=self._ttse_model,
            policy=self._ttse_config.induce_llm_policy,
            task_prompt=task_query,
            traj_text=evidence_text,
            rules_numbered=numbered,
            n_rules=len(flat),
        )
        if idx is not None and 1 <= idx <= len(flat):
            text, rtype = flat[idx - 1]
            removed = await self._ttse_store.retire(text, rtype, reason, task_id="")
            if removed:
                logger.info(
                    "[TTSERail] retired %s #%d (%s): %s",
                    rtype,
                    idx,
                    reason[:60],
                    text[:60],
                )
            await self._maybe_project_catalog()

    async def _synthesize_resolving(self, capabilities: str) -> None:
        """Fail path step 2: propose one resolving TIP from retired rules.

        Only rules already removed by blame are visible. Below 2 retired rules
        there is nothing to contradict.
        """
        retired = [
            (str(record.get("text") or ""), str(record.get("rtype") or ""))
            for record in self._ttse_store.retired
            if record.get("text") and record.get("rtype") in ("fact", "tip")
        ]
        if len(retired) < 2:
            return
        new_tip = await synthesize(
            llm=self._ttse_llm,
            model=self._ttse_model,
            policy=self._ttse_config.induce_llm_policy,
            rules_numbered=rules_numbered(retired),
            capabilities=capabilities,
        )
        if new_tip and not await self._llm_same_rule(new_tip, "tip") and await self._ttse_store.add_tip(new_tip):
            logger.info("[TTSERail] synthesized resolving TIP: %s", new_tip[:80])
            await self._classify_added_rules([(new_tip, "tip")])

    async def _blame_and_resolve(
        self,
        task_query: str,
        evidence_text: str,
        capabilities: str,
        messages: Sequence[Any],
    ) -> None:
        """Per-task fail path: blame -> retire -> synthesize (before induce)."""
        logger.info("[TTSERail] starting blame and resolve query=%s", (task_query or "")[:80])
        await self._blame_and_retire(task_query, evidence_text, messages)
        await self._synthesize_resolving(capabilities)

    async def _llm_same_rule(self, text: str, rtype: str) -> bool:
        """Bump count when the model says this wording is an existing rule.

        Exact normalized equality still merges inside ``add_fact`` / ``add_tip``
        and does not call the model. Empty bank skips the call.
        """
        records = self._ttse_store.facts_records() if rtype == "fact" else self._ttse_store.tips_records()
        if not records:
            return False
        target = _norm(text)
        if any(_norm(record.get("text", "")) == target for record in records):
            return False
        shown = records[:40]
        try:
            index = await match_duplicate_rule(
                llm=self._ttse_llm,
                model=self._ttse_model,
                policy=self._ttse_config.induce_llm_policy,
                kind=rtype,
                existing=[str(record.get("text") or "") for record in shown],
                new_text=text,
            )
        except Exception as exc:  # noqa: BLE001 - fall through to ordinary add
            logger.warning("[TTSERail] dedup judge failed: %s", exc)
            return False
        if index is None:
            return False
        kept = str(shown[index].get("text") or "")
        count = await self._ttse_store.bump_count(rtype, kept)
        if not count:
            return False
        logger.info(
            "[TTSERail] merged %s via dedup judge count=%s kept=%s new=%s",
            rtype,
            count,
            kept[:80],
            text[:80],
        )
        return True

    async def _add_rules(self, facts: List[str], tips: List[str]) -> int:
        added_items: list[tuple[str, str]] = []
        added = 0
        for fact in facts:
            if await self._llm_same_rule(fact, "fact"):
                continue
            if await self._ttse_store.add_fact(fact):
                added += 1
                added_items.append((fact, "fact"))
        for tip in tips:
            if await self._llm_same_rule(tip, "tip"):
                continue
            if await self._ttse_store.add_tip(tip):
                added += 1
                added_items.append((tip, "tip"))
        if added_items:
            await self._classify_added_rules(added_items)
        return added

    async def _classify_added_rules(self, items: list[tuple[str, str]]) -> None:
        """Assignment pass after bank write. Does not change induce."""
        try:
            assignments = await classify_rules(
                llm=self._ttse_llm,
                model=self._ttse_model,
                policy=self._ttse_config.induce_llm_policy,
                items=items,
            )
            patched = await self._ttse_store.set_categories(assignments)
            logger.info("[TTSERail] wrote category on %s new rule(s)", patched)
        except Exception as exc:  # noqa: BLE001 - never roll back bank writes
            logger.warning("[TTSERail] category assignment skipped: %s", exc)

    def _record_needs_category(self, text: str, rtype: str) -> bool:
        """True when the bank rule still lacks an explicit category field."""
        store = self._ttse_store.facts if rtype == "fact" else self._ttse_store.tips
        for record in store:
            if record.get("text") == text:
                return "category" not in record
        return True

    async def _maybe_project_catalog(self) -> None:
        try:
            await asyncio.to_thread(project_catalog, self._ttse_store)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSERail] catalog projection skipped: %s", exc)

    async def _flush_batch(self, capabilities: str) -> None:
        """Batch flush: synthesize once + ONE induce_batch over buffered tasks."""
        if not self._batch_buffer:
            return
        await self._synthesize_resolving(capabilities)
        group = list(self._batch_buffer)
        logger.info(
            "[TTSERail] induce_batch() start tasks=%s",
            len(group),
        )
        facts, tips = await induce_batch(
            llm=self._ttse_llm,
            model=self._ttse_model,
            policy=self._ttse_config.induce_llm_policy,
            group=group,
            capabilities=capabilities,
            existing_facts=self._ttse_store.facts_texts(),
            existing_tips=self._ttse_store.tips_texts(),
        )
        logger.info(
            "[TTSERail] induce_batch() done tasks=%s facts=%s tips=%s",
            len(group),
            len(facts),
            len(tips),
        )
        added = await self._add_rules(facts, tips)
        # Drop only after induce + bank write succeed; otherwise retry flush.
        self._batch_buffer.clear()
        if added:
            logger.info(
                "[TTSERail] batch-induced %s new rule(s) over %s task(s); bank stats=%s",
                added,
                len(group),
                self._ttse_store.stats(),
            )
        await self._maybe_project_catalog()

    async def flush(self) -> None:
        """Force-induce any buffered (partial) batch.

        With ``batch_size > 1`` a reflection only induces when the buffer fills.
        Call this at a task-group boundary (or shutdown) so a trailing partial
        batch is not lost. No-op in per-task mode or when the buffer is empty.
        Acquires the evolution lock so it cannot interleave with a reflection.
        """
        if not self._batch_buffer:
            return
        async with self._evolution_lock:
            self._ttse_store.reload_if_disk_newer()
            if not self._batch_buffer:
                return
            await self._flush_batch(self._last_capabilities or await render_capabilities(None))

    # ------------------------------------------------------------------
    # Auto-dream (silent bank hygiene)
    # ------------------------------------------------------------------

    async def _on_after_task_iteration(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None,
    ) -> None:
        """Count the review cadence, then the independent dream cadence."""
        del trajectory  # Scheduling is iteration-count based, not traj-based.
        self._maybe_enqueue_review_followup(ctx)
        if self._closing or not self._ttse_config.dream_enabled:
            return
        if self._dream_iteration_blocked(ctx):
            return
        interval = max(1, int(self._ttse_config.dream_interval))
        count, reached = bump_dream_session_count(
            self._ttse_config.resolved_dream_state_path(),
            interval,
        )
        self._dream_non_followup_count = count
        logger.info(
            "[TTSERail] dream session count=%s/%s session_id=%s",
            count,
            interval,
            self._catalog_session_id(ctx),
        )
        if not reached:
            return
        logger.info("[TTSERail] dream interval reached; scheduling offline dream")
        self._schedule_dream(ctx)

    def _dream_iteration_blocked(self, ctx: AgentCallbackContext) -> bool:
        if self._is_background_run(ctx):
            return True
        inputs = getattr(ctx, "inputs", None)
        if bool(getattr(inputs, "is_follow_up", False)):
            return True
        extra = getattr(ctx, "extra", None) or {}
        return bool(extra.get("is_follow_up", False))

    def _schedule_dream(self, ctx: Optional[AgentCallbackContext] = None) -> None:
        """Fire-and-forget dream; skip if a prior dream task is still running."""
        if self._closing:
            return
        if self._dream_task is not None and not self._dream_task.done():
            logger.info("[TTSERail] dream schedule skipped: prior dream still running")
            return
        capabilities = self._last_capabilities
        agent = getattr(ctx, "agent", None) if ctx is not None else None

        async def _runner() -> None:
            try:
                caps = capabilities
                if not caps:
                    try:
                        caps = await render_capabilities(agent)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[TTSERail] dream capability render failed: %s", exc)
                        caps = ""
                await self.run_dream(capabilities=caps)
            except asyncio.CancelledError:
                logger.info("[TTSERail] dream task cancelled")
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[TTSERail] dream task failed: %s", exc)

        self._dream_task = asyncio.create_task(_runner())
        logger.info("[TTSERail] offline dream task scheduled")

    async def run_dream(self, *, capabilities: Optional[str] = None) -> None:
        """Run Auto-dream under the evolution lock (prune → merge → purge)."""
        try:
            caps = capabilities if capabilities is not None else (self._last_capabilities or "")
            names = parse_capability_names_from_text(caps) if caps else set()
            if not names:
                logger.warning("[TTSERail] dream capabilities empty; falling back to list_capability_names(None)")
                try:
                    names = await list_capability_names(None)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[TTSERail] dream capability name fallback failed: %s", exc)
                    names = set()

            logger.info(
                "[TTSERail] offline dream begin model=%s caps=%s bank=%s",
                self._ttse_model,
                len(names),
                self._ttse_store.stats(),
            )
            async with self._evolution_lock:
                state = load_dream_state(self._ttse_config.resolved_dream_state_path())
                self._ttse_store.reload_if_disk_newer()
                result, _ = await run_dream_pass(
                    self._ttse_store,
                    self._ttse_config,
                    llm=self._ttse_llm,
                    model=self._ttse_model,
                    capabilities=caps or "",
                    capability_names=names,
                    state=state,
                )
                if not result.skipped:
                    self._dream_non_followup_count = 0
                    # Dream MERGE/REWRITE inherits the cluster category; only
                    # reclassify bank rules that still lack a closed-set id.
                    need_classify = [
                        (text, rtype) for text, rtype in result.added_items if self._record_needs_category(text, rtype)
                    ]
                    if need_classify:
                        await self._classify_added_rules(need_classify)
                    await self._maybe_project_catalog()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSERail] dream failed: %s", exc)

    # ------------------------------------------------------------------
    # Injection (before_model_call)
    # ------------------------------------------------------------------

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        if self._closing:
            return
        await super().before_model_call(ctx)
        builder = getattr(getattr(ctx, "inputs", None), "system_prompt_builder", None)
        if builder is None:
            builder = getattr(getattr(ctx, "agent", None), "system_prompt_builder", None)
        self._apply_catalog_guidance(builder)
        self._apply_review_protocol(builder)
        if not self._ttse_config.inject_enabled:
            return
        await self._attach_disk_catalog(ctx)

    def _catalog_guidance_section(self) -> PromptSection:
        return PromptSection(
            name=SectionName.TTSE_FACTS_TIPS,
            content={
                "cn": DISK_CATALOG_GUIDANCE_CN,
                "en": DISK_CATALOG_GUIDANCE_EN,
            },
            priority=_TTSE_PROMPT_PRIORITY,
        )

    def _apply_catalog_guidance(self, builder: Any) -> None:
        if builder is None:
            return
        if not self._ttse_config.inject_enabled:
            builder.remove_section(SectionName.TTSE_FACTS_TIPS)
            return
        builder.add_section(self._catalog_guidance_section())

    def _review_protocol_section(self) -> PromptSection:
        return PromptSection(
            name=SectionName.TTSE_REVIEW_PROTOCOL,
            content={
                "cn": TTSE_REVIEW_PROTOCOL_CN,
                "en": TTSE_REVIEW_PROTOCOL_EN,
            },
            priority=_TTSE_REVIEW_PROMPT_PRIORITY,
        )

    def _apply_review_protocol(self, builder: Any) -> None:
        if builder is None:
            return
        active = (
            self._trigger_mode == "review"
            and self._review_trigger
            and bool(self._ttse_config.evolve_enabled)
            and not self._closing
        )
        if active:
            builder.add_section(self._review_protocol_section())
        else:
            builder.remove_section(SectionName.TTSE_REVIEW_PROTOCOL)

    def _maybe_enqueue_review_followup(self, ctx: AgentCallbackContext) -> None:
        """Count ordinary task iterations and insert one TTSE self-check."""
        if self._closing or not self._review_trigger or not self._ttse_config.evolve_enabled:
            return
        if self._trigger_mode != "review":
            return
        if self._skip_review_count_this_invoke or self._dream_iteration_blocked(ctx):
            return
        self._review_non_followup_count += 1
        if self._review_non_followup_count < self._review_interval:
            return
        self._review_non_followup_count = 0
        self._enqueue_review_followup(ctx)

    def _enqueue_review_followup(self, ctx: AgentCallbackContext) -> bool:
        agent = getattr(ctx, "agent", None)
        controller = getattr(agent, "_loop_controller", None)
        if controller is None:
            logger.warning("[TTSERail] review follow-up dropped: no TaskLoopController available")
            return False
        language = self._followup_language(ctx)
        controller.enqueue_follow_up(ttse_review_followup_prompt(language))
        logger.info("[TTSERail] enqueued TTSE review follow-up")
        return True

    @staticmethod
    def _followup_language(ctx: AgentCallbackContext) -> str:
        builder = getattr(getattr(ctx, "inputs", None), "system_prompt_builder", None)
        if builder is None:
            builder = getattr(getattr(ctx, "agent", None), "system_prompt_builder", None)
        language = str(getattr(builder, "language", "") or "")
        return "en" if language.lower().startswith("en") else "cn"

    async def _attach_disk_catalog(self, ctx: AgentCallbackContext) -> None:
        """Trail the category listing as a HISTORY prompt-attachment (not SYSTEM)."""
        agent = getattr(ctx, "agent", None) or self._agent
        manager = getattr(agent, "prompt_attachment_manager", None) or self._attachment_manager
        if manager is None:
            logger.warning("[TTSERail] skip catalog attachment: no prompt_attachment_manager")
            return
        session_id = self._catalog_session_id(ctx)
        if not session_id:
            logger.warning("[TTSERail] skip catalog attachment: no session_id")
            return
        counts = self._ttse_store.catalog_counts() if hasattr(self._ttse_store, "catalog_counts") else {}
        content = render_catalog_markdown(counts)
        try:
            await manager.add_section(
                session_id=session_id,
                section=_TTSE_CATALOG_SECTION,
                content=content,
                kind=PromptAttachmentKind.TEXT,
                source="ttse_rail",
                priority=_TTSE_CATALOG_PRIORITY,
                content_kind="text/markdown",
            )
        except ValueError as exc:
            logger.warning("[TTSERail] skip catalog attachment: %s", exc)
            return
        self._catalog_sessions.add(session_id)
        live = {k: int(v) for k, v in (counts or {}).items() if int(v or 0) > 0}
        logger.info("[TTSERail] trailed catalog attachment session_id=%s counts=%s", session_id, live)

    @staticmethod
    def _catalog_session_id(ctx: AgentCallbackContext) -> str | None:
        """Same session key the PromptAttachmentManager window mutator will collect."""
        session = getattr(ctx, "session", None)
        if session is not None:
            getter = getattr(session, "get_session_id", None)
            if callable(getter):
                sid = getter()
                if sid:
                    return str(sid)
            sid = getattr(session, "session_id", None)
            if callable(sid):
                sid = sid()
            if sid:
                return str(sid)
        context = getattr(ctx, "context", None)
        if context is not None:
            sid = getattr(context, "session_id", None)
            if callable(sid):
                sid = sid()
            if sid:
                return str(sid)
        return None

    # ------------------------------------------------------------------
    # Query extraction helpers
    # ------------------------------------------------------------------

    def _extract_query(self, ctx: Optional[AgentCallbackContext]) -> str:
        if ctx is None:
            return ""
        inputs = getattr(ctx, "inputs", None)
        query = getattr(inputs, "query", None)
        if isinstance(query, InteractiveInput):
            return ""
        if isinstance(query, str) and query.strip() and not self._is_system_injected_user_text(query):
            return query
        retrieval_query = getattr(inputs, "retrieval_query", None)
        if isinstance(retrieval_query, str) and retrieval_query.strip():
            if not self._is_system_injected_user_text(retrieval_query):
                return retrieval_query
        return self._last_user_text(getattr(inputs, "messages", None))

    @staticmethod
    def _is_review_followup_text(text: str) -> bool:
        """True when ``text`` is the runtime-inserted TTSE self-check, not a user task."""
        return TTSE_REVIEW_FOLLOWUP_TAG in str(text or "")

    @staticmethod
    def _is_interactive_input_repr(text: str) -> bool:
        stripped = str(text or "").strip()
        return (
            stripped.startswith("user_inputs=")
            and ("raw_inputs=" in stripped or "interrupt_answers=" in stripped)
        )

    @classmethod
    def _is_system_injected_user_text(cls, text: str) -> bool:
        stripped = str(text or "").strip()
        if not stripped:
            return True
        if cls._is_review_followup_text(stripped) or cls._is_interactive_input_repr(stripped):
            return True
        lowered = stripped.lower()
        return lowered.startswith(("<system-reminder>", "<context-attachment>", "<ttse_catalog>"))

    @classmethod
    def _real_user_task_query(cls, messages) -> str:
        """Latest user text that is not the internal review follow-up or system wrapper."""
        return cls._last_user_text(messages)

    @classmethod
    def _last_user_text(cls, messages) -> str:
        if not messages:
            return ""
        for msg in reversed(messages):
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
            if role != "user":
                continue
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            text = str(content or "")
            if text and not cls._is_system_injected_user_text(text):
                return text
        return ""

    # ------------------------------------------------------------------
    # Opt-in trajectory snapshot for bench post-score induction.
    # Off by default; does not run unless trajectory_export_enabled is True.
    # ------------------------------------------------------------------

    async def _on_after_invoke(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None,
    ) -> None:
        """Cache completed main-turn snapshots, flush deferred commits, and optionally export bench traj.

        ``evolve_enabled=False`` still finalizes the trajectory in the base
        rail. Export is a separate, default-off switch so bench can collect
        messages without growing the bank during the scored run.
        """
        await super()._on_after_invoke(ctx, trajectory)
        if not self._is_interrupted_turn(ctx):
            await self._finalize_after_invoke_commit(ctx, trajectory)
        if not getattr(self._ttse_config, "trajectory_export_enabled", False):
            return
        await self._export_trajectory_for_bench(ctx, trajectory)

    async def _finalize_after_invoke_commit(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None,
    ) -> None:
        capture = self._resolve_capture(ctx=ctx)
        session_key = self._resolve_session_key(ctx, capture=capture)
        raw_query = getattr(getattr(ctx, "inputs", None), "query", None)
        is_followup = self._invoke_is_followup_by_session.pop(session_key, False)
        if not is_followup and self._is_followup_ctx(ctx, raw_query):
            is_followup = True
        pending_commit = self._pending_commit_sessions.pop(session_key, False)
        is_bg = self._is_background_run(ctx) or bool(getattr(capture, "background", False))
        if is_bg or trajectory is None:
            return

        if not is_followup and self._trigger_mode == "review":
            messages = self._trajectory_to_messages(trajectory)
            if messages:
                task_query = (
                    self._extract_query(ctx)
                    or self._real_user_task_query(messages)
                    or self._last_real_task_query
                )
                self._set_bounded(
                    self._last_completed_turn_by_session,
                    session_key,
                    {
                        "trajectory": trajectory,
                        "messages": tuple(deepcopy(messages)),
                        "ttse_task_query": task_query,
                        "ttse_invoke_tool_calls": count_tool_calls(messages),
                    },
                )

        if not pending_commit or self._trigger_mode != "review":
            return
        if self._closing or not self._ttse_config.evolve_enabled:
            return
        prepared = await self._prepare_evolution_input(trajectory, ctx)
        if prepared is None:
            return
        logger.info(
            "[TTSERail] dispatching deferred commit after_invoke session_id=%s reply_len=%s tool_calls=%s",
            session_key,
            len(extract_final_reply(prepared.messages)),
            prepared.ttse_invoke_tool_calls,
        )
        await self._dispatch_prepared_evolution(prepared, task_name="ttse-deferred-commit")

    async def _export_trajectory_for_bench(
        self,
        ctx: AgentCallbackContext,
        trajectory: Trajectory | None = None,
    ) -> None:
        export_path = str(getattr(self._ttse_config, "trajectory_export_path", "") or "").strip()
        if not export_path:
            export_path = (os.environ.get("TTSE_TRAJECTORY_EXPORT_PATH") or "").strip()
        if not export_path:
            logger.debug("[TTSERail] traj export skipped: no path configured")
            return
        path = Path(export_path).expanduser()
        if not path.is_absolute():
            logger.warning("[TTSERail] traj export path must be absolute; skipping: %s", export_path)
            return
        try:
            messages = self._trajectory_to_messages(trajectory) if trajectory is not None else []
            if not messages:
                inputs = getattr(ctx, "inputs", None)
                raw = getattr(inputs, "messages", None) if inputs is not None else None
                messages = self._normalize_messages(raw)
            if not messages:
                logger.debug("[TTSERail] traj export skipped: no messages")
                return
            try:
                capabilities = await render_capabilities(getattr(ctx, "agent", None))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[TTSERail] traj export capabilities failed: %s", exc)
                capabilities = ""
            payload = {
                "messages": messages,
                "ttse_task_query": self._extract_query(ctx),
                "ttse_capabilities": capabilities,
                "evolve_enabled": bool(self._ttse_config.evolve_enabled),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            logger.info("[TTSERail] exported trajectory snapshot to %s (%s msgs)", path, len(messages))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TTSERail] traj export failed: %s", exc)

    @staticmethod
    def _normalize_messages(raw: Any) -> list[dict]:
        if not raw:
            return []
        out: list[dict] = []
        for msg in raw:
            if isinstance(msg, dict):
                role = msg.get("role")
                content = msg.get("content")
            else:
                role = getattr(msg, "role", None)
                content = getattr(msg, "content", None)
            if role is None:
                continue
            if not isinstance(content, str):
                content = str(content) if content is not None else ""
            out.append({"role": str(role), "content": content})
        return out


__all__ = ["TTSERail"]
