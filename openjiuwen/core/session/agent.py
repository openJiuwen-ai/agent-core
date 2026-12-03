# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
import uuid
from typing import (
    Any,
    AsyncIterator,
    TYPE_CHECKING,
    Union,
)

from openjiuwen.core.session import (
    Config,
)
from openjiuwen.core.kv_cache.kv_cache_metadata import (
    KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV,
    KV_CACHE_AFFINITY_SESSION_ID_ENV,
    KVCacheIdentity,
    team_member_cache_identity,
)
from openjiuwen.core.kv_cache.kv_cache_types import KVCacheRuntimeProtocol
from openjiuwen.core.session.checkpointer import Checkpointer, CheckpointerFactory
from openjiuwen.core.session.interaction.interaction import SimpleAgentInteraction
from openjiuwen.core.session.internal.agent import AgentSession
from openjiuwen.core.session.stream.manager import StreamWriterManager
from openjiuwen.core.session.stream import BaseStreamMode, OutputSchema
from openjiuwen.core.session.workflow import Session as WorkflowSession
from openjiuwen.core.common.logging import logger

if TYPE_CHECKING:
    from openjiuwen.core.session.checkpointer.step_storage import StepResume
    from openjiuwen.core.single_agent import AgentCard
    from openjiuwen.core.context_engine.schema.conversation import ConversationBinding


class Session:
    def __init__(self,
                 session_id: str = None,
                 envs: dict[str, Any] = None,
                 card: "AgentCard" = None,
                 *,
                 stream_writer_manager: StreamWriterManager | None = None,
                 close_stream_on_post_run: bool = True,
                 source_metadata: dict[str, Any] | None = None,
                 parent_session_id: str | None = None,
                 kv_cache_runtime: KVCacheRuntimeProtocol | None = None,
                 checkpointer: Checkpointer | None = None,
                 conversation_binding: "ConversationBinding | None" = None):
        if session_id is None:
            session_id = str(uuid.uuid4())
        self._session_id = session_id
        config = Config()
        if envs is not None:
            config.set_envs(envs)
        self._inner = AgentSession(
            session_id=session_id,
            config=config,
            checkpointer=checkpointer,
            card=card,
            stream_writer_manager=stream_writer_manager,
        )
        # Only an explicit injection changes pre_run; the default keeps the global lookup at run time.
        self._checkpointer_injected = checkpointer is not None
        self._card = card
        self._pre_run_done = False
        self._post_run_done = False
        self._interaction = None
        self._close_stream_on_post_run = close_stream_on_post_run
        self._source_metadata = source_metadata or {}
        self._parent_session_id = (
            parent_session_id.strip()
            if isinstance(parent_session_id, str) and parent_session_id.strip()
            else None
        )
        self._team_cache_scope: tuple[str, str] | None = None
        self._kv_cache_runtime: KVCacheRuntimeProtocol | None = kv_cache_runtime
        self._kvc_released = False
        if conversation_binding is not None:
            self.bind_conversation(conversation_binding)

    def bind_conversation(self, binding: "ConversationBinding", *, context_id: str = "default_context_id") -> None:
        """Bind before checkpoint recovery. Rebinding the same resource is idempotent."""
        from openjiuwen.core.common.exception.codes import StatusCode
        from openjiuwen.core.common.exception.errors import build_error

        if isinstance(context_id, str):
            context_id = context_id.replace(".", "_")
        if self._pre_run_done and context_id not in self._inner.conversation_bindings():
            raise build_error(StatusCode.CONTEXT_MESSAGE_INVALID, error_msg="bind conversation before pre_run")
        self._inner.bind_conversation(binding, context_id=context_id)

    def get_conversation_binding(self, context_id: str = "default_context_id") -> "ConversationBinding | None":
        if isinstance(context_id, str):
            context_id = context_id.replace(".", "_")
        return self._inner.conversation_bindings().get(context_id)

    def get_session_id(self) -> str:
        return self._session_id

    def checkpointer(self) -> Checkpointer:
        """Return the checkpointer this Session saves through."""
        return self._inner.checkpointer()

    def get_parent_session_id(self) -> str | None:
        """Return the optional product Session that owns this child Session."""
        return self._parent_session_id

    def bind_parent_session_id(self, parent_session_id: str) -> None:
        """Bind this child to one product Session before it starts running.

        Session lineage is immutable once set. Rebinding the same parent is
        idempotent; attempting to move a live child to another parent is an
        ownership error.
        """
        normalized = (
            parent_session_id.strip()
            if isinstance(parent_session_id, str)
            else ""
        )
        if not normalized:
            return
        if self._parent_session_id is None:
            self._parent_session_id = normalized
            return
        if self._parent_session_id != normalized:
            raise ValueError(
                "Session parent is already bound to "
                f"{self._parent_session_id!r}; cannot rebind to {normalized!r}"
            )

    def get_env(self, key: str, default: Any = None) -> Any:
        return self._inner.config().get_env(key, default)

    def get_envs(self):
        return self._inner.config().get_envs()

    def get_agent_id(self) -> str | None:
        """Return the owner identity, if this session has an agent card."""
        return self._card.id if self._card is not None else None

    def get_agent_name(self) -> str | None:
        """Return the owner name, if this session has an agent card."""
        return self._card.name if self._card is not None else None

    def get_agent_description(self) -> str | None:
        """Return the owner description, if this session has an agent card."""
        return self._card.description if self._card is not None else None

    def get_source_metadata(self) -> dict[str, Any]:
        """Return immutable-by-convention metadata describing the session owner."""
        return dict(self._source_metadata)

    def set_team_cache_scope(self, *, team_id: str, agent_id: str) -> None:
        """Bind the Team scope used to derive this member Session's cache id."""
        if not team_id or not agent_id:
            return
        self._team_cache_scope = (team_id, agent_id)

    def get_cache_identity(self) -> KVCacheIdentity:
        """Return the provider-facing identity owned by this Session.

        Team child sessions need an explicit member scope because all members
        share the product session id. Standalone child sessions, including
        Swarmflow workers, use their runtime session id as ``cache_id`` and may
        point at an explicit product-session parent.
        """
        if self._team_cache_scope is not None:
            team_id, agent_id = self._team_cache_scope
            return KVCacheIdentity(
                cache_id=team_member_cache_identity(
                    self._session_id,
                    team_id,
                    agent_id,
                ),
                parent_cache_id=self._parent_session_id or self._session_id,
            )
        source_agent_id = self._source_metadata.get("source_agent_id")
        source_team_id = self._source_metadata.get("source_team_id")
        if source_team_id and source_agent_id:
            return KVCacheIdentity(
                cache_id=team_member_cache_identity(
                    self._session_id,
                    source_team_id,
                    source_agent_id,
                ),
                parent_cache_id=self._session_id,
            )
        cache_id = self.get_env(KV_CACHE_AFFINITY_SESSION_ID_ENV)
        parent_cache_id = self.get_env(KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV)
        has_cache_id = isinstance(cache_id, str) and bool(cache_id.strip())
        has_parent_cache_id = (
            isinstance(parent_cache_id, str) and bool(parent_cache_id.strip())
        )
        if has_cache_id or has_parent_cache_id or self._parent_session_id:
            cache_id = cache_id or self._session_id
            return KVCacheIdentity(
                cache_id=cache_id,
                parent_cache_id=(
                    parent_cache_id or self._parent_session_id or cache_id
                ),
            )
        return KVCacheIdentity(
            cache_id=self._session_id,
            parent_cache_id=self._session_id,
        )

    def get_kv_cache_runtime(self) -> KVCacheRuntimeProtocol | None:
        """Return the process-local KVC runtime while this Session is live."""
        return None if self._kvc_released else self._kv_cache_runtime

    async def prepare_kvc(self) -> bool:
        """Start best-effort cache preparation for this Session."""
        runtime = self.get_kv_cache_runtime()
        if runtime is None:
            return False
        try:
            return bool(await runtime.prepare(self.get_cache_identity()))
        except Exception as exc:
            logger.warning("KVC prepare failed; continue normal flow: %s", exc)
            return False

    async def suspend_kvc(self) -> bool:
        """Start best-effort cache offload for this Session."""
        runtime = self.get_kv_cache_runtime()
        if runtime is None:
            return False
        try:
            return bool(await runtime.suspend(self.get_cache_identity()))
        except Exception as exc:
            logger.warning("KVC suspend failed; continue normal flow: %s", exc)
            return False

    async def release_kvc(self) -> bool:
        """Permanently release this Session's remote cache only."""
        if self._kvc_released:
            return False
        runtime = self._kv_cache_runtime
        self._kvc_released = True
        if runtime is None:
            return False
        try:
            return bool(await runtime.release(self.get_cache_identity()))
        except Exception as exc:
            logger.warning("KVC release failed; continue normal cleanup: %s", exc)
            return False

    def tracer(self):
        """Return the tracer bound to this session."""
        return self._inner.tracer()

    @property
    def agent_span(self):
        """Current agent root span (set by agent invoke / OtelRail)."""
        return self._inner.span()

    @agent_span.setter
    def agent_span(self, value) -> None:
        self._inner.set_span(value)

    def update_state(self, data: dict):
        return self._inner.state().update_global(data)

    def get_state(self, key: Union[str, list, dict] = None) -> Any:
        return self._inner.state().get_global(key)

    def dump_state(self) -> dict:
        return self._inner.state().dump()

    async def write_stream(self, data: Union[dict, OutputSchema]):
        stream_data = self._normalize_output_stream(self._tag_stream_payload(data))
        from openjiuwen.core.runner.callback import trigger
        await trigger(self._session_id + "write_stream", data=stream_data)
        await self._inner.stream_writer_manager().get_writer(BaseStreamMode.OUTPUT).write(
            stream_data)

    async def write_custom_stream(self, data: dict):
        stream_data = self._tag_stream_payload(data)
        from openjiuwen.core.runner.callback import trigger
        await trigger(self._session_id + "write_stream", data=stream_data)
        await self._inner.stream_writer_manager().get_writer(BaseStreamMode.CUSTOM).write(stream_data)

    def stream_iterator(self) -> AsyncIterator[Any]:
        return self._inner.stream_writer_manager(
        ).stream_output()

    def checkpoint_agent_id(self) -> str:
        """Return the agent identity used to key this session's checkpoint."""
        return self._inner.agent_id()

    async def pre_run(self, **kwargs):
        if self._pre_run_done:
            return self
        from openjiuwen.core.runner.callback import trigger
        from openjiuwen.core.runner.callback.events import SessionEvents
        await trigger(SessionEvents.AGENT_SESSION_CREATED,
                                    session_id=self.get_session_id(),
                                    card=self._card,
                                    session=self)
        inputs = kwargs.get("inputs")
        if self._checkpointer_injected:
            checkpointer = self._inner.checkpointer()
        else:
            checkpointer = CheckpointerFactory.get_checkpointer()
        await checkpointer.pre_agent_execute(self._inner, inputs)
        self._pre_run_done = True
        return self

    async def close_stream(self):
        """Close the stream emitter to send END_FRAME.

        This unblocks stream_iterator() without triggering
        full session cleanup (checkpointer). Use this when
        the caller (e.g. Runner) manages the session lifecycle.
        """
        await self._inner.stream_writer_manager().stream_emitter().close()
        from openjiuwen.core.runner.runner import Runner
        await Runner.callback_framework.unregister_event(event=self._session_id + "write_stream")

    async def post_run(self):
        if self._post_run_done:
            return self
        if self._close_stream_on_post_run:
            await self.close_stream()
        await self.commit()
        self._post_run_done = True
        return self

    async def commit(self):
        """Persist the current session state without closing the stream."""
        await self._inner.checkpointer().post_agent_execute(self._inner)

    async def commit_interrupt(self):
        """Persist an interrupt checkpoint without closing the stream."""
        await self._inner.checkpointer().interrupt_agent_execute(self._inner)

    async def save_agent_step(self, iteration: int, query: str = "", final: bool = False) -> None:
        """Append the current ReAct iteration as a durable increment."""
        await self._inner.checkpointer().save_agent_step(
            self._inner, iteration, query=query, final=final
        )

    def begin_agent_steps(self) -> "StepResume | None":
        """Take the pending step resume point, if this run resumes one."""
        return self._inner.checkpointer().begin_agent_steps(self._inner)

    def peek_agent_step_resume(self) -> "StepResume | None":
        """Read the pending step resume point without consuming it."""
        return self._inner.checkpointer().peek_agent_step_resume(self._inner)

    async def end_agent_steps(self, interrupted: bool) -> None:
        """Close this run's step records, marking how it stopped."""
        await self._inner.checkpointer().end_agent_steps(self._inner, interrupted)

    def settle_agent_steps(self) -> None:
        """Mark a replayed run idle without recording a new step."""
        self._inner.checkpointer().settle_agent_steps(self._inner)

    def create_workflow_session(self) -> WorkflowSession:
        return WorkflowSession(parent=self._inner, session_id=self.get_session_id())

    async def interact(self, value):
        if self._interaction is None:
            self._interaction = SimpleAgentInteraction(self._inner)
        await self._interaction.wait_user_inputs(value)

    def _tag_stream_payload(self, data: Union[dict, OutputSchema]):
        if not self._source_metadata:
            return data
        if isinstance(data, dict):
            return {**data, **self._source_metadata}
        if isinstance(data, OutputSchema):
            payload = data.payload
            if isinstance(payload, dict):
                payload = {**payload, **self._source_metadata}
            else:
                payload = {
                    "value": payload,
                    **self._source_metadata,
                }
            return data.model_copy(update={"payload": payload})
        return data

    @staticmethod
    def _normalize_output_stream(data: Union[dict, OutputSchema]) -> OutputSchema:
        if isinstance(data, OutputSchema):
            return data
        if {"type", "index", "payload"}.issubset(data.keys()):
            return OutputSchema.model_validate(data)
        return OutputSchema(type="message", index=0, payload=data)


def create_agent_session(session_id: str = None,
                         envs: dict[str, Any] = None,
                         card: "AgentCard" = None,
                         *,
                         stream_writer_manager: StreamWriterManager | None = None,
                         source_metadata: dict[str, Any] | None = None,
                         parent_session_id: str | None = None,
                         kv_cache_runtime: KVCacheRuntimeProtocol | None = None,
                         checkpointer: Checkpointer | None = None,
                         conversation_binding: "ConversationBinding | None" = None,
                         **kwargs) -> Session:
    close_stream_on_post_run = kwargs.get("close_stream_on_post_run", True)
    session = Session(
        session_id=session_id,
        envs=envs,
        card=card,
        stream_writer_manager=stream_writer_manager,
        close_stream_on_post_run=close_stream_on_post_run,
        source_metadata=source_metadata,
        parent_session_id=parent_session_id,
        kv_cache_runtime=kv_cache_runtime,
        checkpointer=checkpointer,
        conversation_binding=conversation_binding,
    )
    return session
