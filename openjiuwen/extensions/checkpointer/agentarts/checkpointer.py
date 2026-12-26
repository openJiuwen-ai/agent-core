# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentArts remote session-state checkpointer (``type="agentarts-memory"``).

:class:`AgentArtsCheckpointer` extends :class:`JsonlCheckpointer`: the five
storage domains (agent / agent-team / workflow / workflow-graph / session
snapshots) plus the diff / increment / step-track / replay (``_replay``)
machinery are all reused as-is; only the "per-session append-only JSONL file"
is replaced by "remote AgentArts Session Messages" (see :mod:`engine`).

Overridden members:

- ``_new_engine``: returns :class:`AgentArtsSessionEngine`;
- ``session_exists``: read-only remote probe (creates no Session, takes no
  local lock);
- ``_release_agent`` / ``_release_session``: remote semantics (clear tombstone /
  soft-delete Session), never touching local files or migration markers;
- ``close``: additionally closes the shared HTTP client.

Security: ``AgentArtsMemoryClient`` enforces https + a non-empty api_key by
default; the serde ``pickle_b64`` leaf is forbidden for remote reads and
writes (see the ``client.py`` module docstring).
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Callable

from openjiuwen.core.common.logging import LogEventType, session_logger
from openjiuwen.core.graph.pregel.base import BarrierMessage, Message, TriggerMessage
from openjiuwen.core.graph.store.base import GraphState, PendingNode
from openjiuwen.core.session.checkpointer.checkpointer import (
    Checkpointer,
    CheckpointerFactory,
    CheckpointerProvider,
)
from openjiuwen.core.session.checkpointer.jsonl.checkpointer import (
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_MAX_OPEN_HANDLES,
    JsonlCheckpointer,
    _Entity,
    _agent_key,
    _probe_live_entities,
    _replay,
)
from openjiuwen.core.session.checkpointer.jsonl.engine import (
    DEFAULT_MAX_SEGMENT_BYTES,
    DEFAULT_MAX_SEGMENT_EVENTS,
)
from openjiuwen.core.session.checkpointer.jsonl.path_security import validate_session_id
from openjiuwen.core.session.checkpointer.base import SESSION_NAMESPACE_AGENT
from openjiuwen.extensions.checkpointer.agentarts.client import (
    DEFAULT_TIMEOUT_SECONDS,
    AgentArtsMemoryClient,
)
from openjiuwen.extensions.checkpointer.agentarts.engine import AgentArtsSessionEngine
from openjiuwen.extensions.checkpointer.agentarts import message_codec
from openjiuwen.extensions.checkpointer.agentarts.message_codec import (
    PART_LIMIT as DEFAULT_PART_LIMIT,
    decode_frame,
    remote_session_id,
)

_CONF_KEYS = frozenset(
    {
        "base_url",
        "space_id",
        "api_key",
        "timeout_seconds",
        "allow_insecure_http",
        "max_segment_bytes",
        "max_segment_events",
        "max_open_handles",
        "idle_timeout_seconds",
        "extract_enabled",
        "part_limit",
    }
)
_STORAGE_TYPE = "agentarts-memory"
_GRAPH_MESSAGES = {cls.__name__: cls for cls in (Message, TriggerMessage, BarrierMessage)}


def _encode_pending_exceptions(exceptions: list[Exception] | None) -> list[dict[str, str]] | None:
    """Sanitize ``PendingNode.exception`` into serializable entries (type + str).

    Exception objects themselves are not JSON serializable; only the type name
    and the ``str(exc)`` text are kept. ``None`` passes through (PendingNode's
    default is None).
    """
    if exceptions is None:
        return None
    return [{"type": type(exc).__name__, "message": str(exc)} for exc in exceptions]


def _decode_pending_exceptions(entries: list[dict[str, str]] | None) -> list[Exception] | None:
    """Restore exception instances (``RuntimeError`` carrying the text, prefixed with the original type name).

    Original exception objects are not carried across processes; the type name
    is preserved in the message prefix for diagnostics.
    """
    if entries is None:
        return None
    return [RuntimeError(f"{entry.get('type', 'Exception')}: {entry.get('message', '')}") for entry in entries]


def _positive_int(conf: dict, key: str, default: int) -> int:
    value = conf.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise message_codec.AgentArtsConfError(
            f"agentarts checkpointer conf[{key!r}] must be a positive int, got {value!r}"
        )
    return value


@dataclass(frozen=True)
class AgentArtsCheckpointerOptions:
    """Validated ``conf`` of the ``agentarts`` checkpointer.

    ``base_url`` / ``space_id`` / ``api_key`` are required; ``base_url`` must
    be ``https://`` (unless ``allow_insecure_http=True`` is set explicitly).
    Rotation thresholds follow the jsonl semantics: when the net increment
    (JSONL line bytes / event count) reaches the threshold, a ``snapshot``
    baseline frame is appended.
    """

    base_url: str
    space_id: str
    api_key: str = field(repr=False)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    allow_insecure_http: bool = False
    max_segment_bytes: int = DEFAULT_MAX_SEGMENT_BYTES
    max_segment_events: int = DEFAULT_MAX_SEGMENT_EVENTS
    max_open_handles: int = DEFAULT_MAX_OPEN_HANDLES
    idle_timeout_seconds: float | None = DEFAULT_IDLE_TIMEOUT_SECONDS
    extract_enabled: bool = False
    part_limit: int = DEFAULT_PART_LIMIT

    @classmethod
    def from_conf(cls, conf: dict | None) -> "AgentArtsCheckpointerOptions":
        if not isinstance(conf, dict):
            # noqa: TRY004 - documented ValueError contract
            raise message_codec.AgentArtsConfError("agentarts checkpointer conf must be a dict")
        unknown = sorted(set(conf) - _CONF_KEYS)
        if unknown:
            raise message_codec.AgentArtsConfError(f"unknown agentarts checkpointer conf keys: {unknown}")
        for key in ("base_url", "space_id", "api_key"):
            value = conf.get(key)
            if not isinstance(value, str) or not value.strip():
                raise message_codec.AgentArtsConfError(f"agentarts checkpointer conf[{key!r}] is required")
        timeout = conf.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise message_codec.AgentArtsConfError(
                f"agentarts checkpointer conf['timeout_seconds'] must be a positive number, got {timeout!r}"
            )
        insecure = conf.get("allow_insecure_http", False)
        if not isinstance(insecure, bool):
            raise message_codec.AgentArtsConfError(
                f"agentarts checkpointer conf['allow_insecure_http'] must be a bool, got {insecure!r}"
            )
        extract_enabled = conf.get("extract_enabled", False)
        if not isinstance(extract_enabled, bool):
            raise message_codec.AgentArtsConfError(
                f"agentarts checkpointer conf['extract_enabled'] must be a bool, got {extract_enabled!r}"
            )
        part_limit = message_codec.validate_part_limit(conf.get("part_limit", DEFAULT_PART_LIMIT))
        idle = conf.get("idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS)
        if idle is not None:
            if isinstance(idle, bool) or not isinstance(idle, (int, float)):
                raise message_codec.AgentArtsConfError(
                    f"agentarts checkpointer conf['idle_timeout_seconds'] must be a number or None, got {idle!r}"
                )
            idle = float(idle) if idle > 0 else None
        return cls(
            base_url=conf["base_url"].strip(),
            space_id=conf["space_id"].strip(),
            api_key=conf["api_key"].strip(),
            timeout_seconds=float(timeout),
            allow_insecure_http=insecure,
            max_segment_bytes=_positive_int(conf, "max_segment_bytes", DEFAULT_MAX_SEGMENT_BYTES),
            max_segment_events=_positive_int(conf, "max_segment_events", DEFAULT_MAX_SEGMENT_EVENTS),
            max_open_handles=_positive_int(conf, "max_open_handles", DEFAULT_MAX_OPEN_HANDLES),
            idle_timeout_seconds=idle,
            extract_enabled=extract_enabled,
            part_limit=part_limit,
        )


class AgentArtsCheckpointer(JsonlCheckpointer):
    """Checkpointer backed by the remote-only durable layer: the JSONL frame
    event log is written to AgentArts Session Messages.

    After a sandbox is destroyed, the full state recovers from ``session_id`` +
    the normal configuration (base_url / space_id / api_key): the remote stores
    the per-frame CRC-verified event log line by line, and the recovery path is
    identical to local JSONL (replay + increment).
    """

    def __init__(
        self,
        options: AgentArtsCheckpointerOptions,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        client: AgentArtsMemoryClient | None = None,
    ) -> None:
        # The parent class only reads max_open_handles / idle_timeout_seconds (_new_engine is overridden).
        super().__init__(options, monotonic=monotonic)
        self._arts_options = options
        self._client = client or AgentArtsMemoryClient(
            base_url=options.base_url,
            space_id=options.space_id,
            api_key=options.api_key,
            timeout_seconds=options.timeout_seconds,
            allow_insecure_http=options.allow_insecure_http,
        )

    @property
    def client(self) -> AgentArtsMemoryClient:
        return self._client

    # ------------------------------------------------------------------ engine

    def _new_engine(self, session_id: str) -> AgentArtsSessionEngine:
        opts = self._arts_options
        return AgentArtsSessionEngine(
            self._client,
            session_id,
            max_segment_bytes=opts.max_segment_bytes,
            max_segment_events=opts.max_segment_events,
            extract_enabled=opts.extract_enabled,
            part_limit=opts.part_limit,
        )

    async def _ensure_loaded(self, handle) -> None:
        """Remote recovery: dispatch to this engine's async ``read_and_recover``.

        The jsonl base class (since the startup-perf rework) hard-dispatches
        ``SingleSessionJsonlEngine.recover_new`` → ``_open_and_recover_sync``,
        which assumes a local file lock (``self._file_lock``) that the remote
        engine does not have. Override to keep the pre-rework polymorphic
        ``engine.read_and_recover()`` call; remote recovery is already async,
        so there is no worker round trip to save.
        """
        if handle.loaded:
            return
        try:
            # Lazy engine creation mirrors the base flow: recover before this
            # point the handle has no engine attached yet.
            engine = handle.engine if handle._engine is not None else handle.create_engine(self._new_engine)
            result = await engine.read_and_recover()
            handle.entities = _replay(result.records)
            # Apply any begin_agent_steps() calls recorded before this session was loaded.
            pending_agents = [aid for sid, aid in self._pending_active if sid == handle.session_id]
            for aid in pending_agents:
                self._pending_active.discard((handle.session_id, aid))
                entity = handle.entities.setdefault(_agent_key(aid), _Entity())
                entity.resume = None
                entity.status = "active"
            handle.loaded = True
        except BaseException:
            await self._retire(handle)
            raise

    # ------------------------------------------------------------------ session level

    async def _graph_save(self, session_id: str, ns: str, state: GraphState) -> None:
        """Encode only known graph types, without Python object deserialization.

        ``PendingNode.exception`` is a ``list[Exception]`` — exception objects
        are not JSON serializable, and pickle is not allowed either (remote
        payload validation rejects pickle leaves). Before saving they are
        sanitized into serializable entries (type + str); on read they are
        restored as ``RuntimeError`` carrying the text. Original exception
        objects never cross processes (the message text is sufficient for
        post-recovery diagnostics and display).
        """
        pending = []
        for message in state.pending_buffer:
            kind = type(message).__name__
            if _GRAPH_MESSAGES.get(kind) is not type(message):
                raise message_codec.AgentArtsFrameError(f"unsupported graph message: {kind}")
            pending.append({"kind": kind, "fields": vars(message)})
        data = {
            **vars(state),
            "pending_buffer": pending,
            "pending_node": {
                name: {
                    "node_name": node.node_name,
                    "status": node.status,
                    "exception": _encode_pending_exceptions(node.exception),
                }
                for name, node in state.pending_node.items()
            },
        }
        await super()._graph_save(session_id, ns, data)

    async def _graph_get(self, session_id: str, ns: str) -> GraphState | None:
        data = await super()._graph_get(session_id, ns)
        if data is None:
            return None
        data["pending_buffer"] = [
            _GRAPH_MESSAGES[item["kind"]](**item["fields"]) for item in data["pending_buffer"]
        ]
        data["pending_node"] = {
            key: PendingNode(
                node_name=node["node_name"],
                status=node["status"],
                exception=_decode_pending_exceptions(node.get("exception")),
            )
            for key, node in data["pending_node"].items()
        }
        return GraphState(**data)

    async def session_exists(self, session_id: str) -> bool:
        """Read-only remote probe: whether this session still holds entities that were not cleared.

        Creates no Session. Corruption, gaps, and read failures all propagate.
        """
        try:
            validate_session_id(session_id)
        except ValueError:
            return False
        handle = self._pool.get(session_id)
        if handle is not None and handle.loaded and not handle.retired:
            return handle.has_live_entity()
        remote_id = remote_session_id(session_id)
        existing = await self._client.get_session(remote_id)
        if existing is None:
            return False
        self._client.validate_owner(existing, remote_id, session_id)
        records = []
        for offset, row in enumerate(await self._client.collect_messages(remote_id)):
            record = decode_frame(row)
            if record.seq != offset:
                raise message_codec.AgentArtsFrameError("non-contiguous checkpoint sequence")
            records.append(record)
        return _probe_live_entities(records)

    async def release(self, session_id: str, agent_id: str | None = None):
        validate_session_id(session_id)
        if agent_id is not None:
            await self._release_agent(session_id, agent_id)
        else:
            await self._release_session(session_id)

    async def _release_agent(self, session_id: str, agent_id: str) -> None:
        session_logger.info(
            "Agent checkpoint cleared",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=session_id,
            agent_id=agent_id,
            metadata={"operation": "release", "storage_type": _STORAGE_TYPE},
        )
        self._pending_active.discard((session_id, agent_id))
        # When the remote Session does not exist, only local state is cleared:
        # release has no create semantics (`_session` open would call
        # `ensure_session`, which unconditionally creates the remote Session and
        # would leave an empty Session behind for a never-written session).
        if not await self._remote_session_exists(session_id):
            return
        async with self._session(session_id) as handle:
            await self._clear_entity(handle, SESSION_NAMESPACE_AGENT, agent_id)

    async def _remote_session_exists(self, session_id: str) -> bool:
        """Read-only probe of the remote Session; missing (404) returns False, other errors propagate.

        Legal core session IDs longer than 64 characters (``remote_session_id``
        raises ConfError) are not swallowed by the probe — such a session has
        never had, and may never be able to have, a remote Session, so release
        doing nothing and returning False carries the same semantics as 404.
        """
        try:
            remote_id = remote_session_id(session_id)
        except message_codec.AgentArtsConfError:
            return False
        existing = await self._client.get_session(remote_id)
        if existing is not None:
            self._client.validate_owner(existing, remote_id, session_id)
        return existing is not None

    async def _release_session(self, session_id: str) -> None:
        session_logger.info(
            "Session cleared",
            event_type=LogEventType.CHECKPOINT_CLEAR,
            session_id=session_id,
            metadata={"operation": "release_all", "storage_type": _STORAGE_TYPE},
        )
        self._pending_active = {item for item in self._pending_active if item[0] != session_id}
        while True:
            pending = self._closing.get(session_id)
            if pending is not None:
                await asyncio.shield(pending)
                continue
            handle = self._pool.get(session_id)
            if handle is None:
                break
            handle.users += 1
            try:
                async with handle.lock:
                    await self._retire(handle)
            finally:
                handle.users -= 1
        # Soft-delete the whole remote Session (messages are cleaned up by the
        # background asynchronously; reads stop seeing it immediately).
        remote_id = remote_session_id(session_id)
        existing = await self._client.get_session(remote_id)
        if existing is not None:
            self._client.validate_owner(existing, remote_id, session_id)
            await self._client.delete_session(remote_id)

    async def close(self) -> None:
        await super().close()
        await self._client.close()


# --------------------------------------------------------------------------- provider


@CheckpointerFactory.register("agentarts-memory")
class AgentArtsCheckpointerProvider(CheckpointerProvider):
    """Provider for ``CheckpointerConfig(type="agentarts-memory", conf=...)``.

    ``conf``: ``base_url`` / ``space_id`` / ``api_key`` are required
    (``base_url`` must be ``https://``); optional ``timeout_seconds`` (30.0),
    ``allow_insecure_http`` (False), ``max_segment_bytes`` (1 MiB),
    ``max_segment_events`` (1000), ``max_open_handles`` (128),
    ``idle_timeout_seconds`` (300.0).
    """

    async def create(self, conf: dict) -> Checkpointer:
        return AgentArtsCheckpointer(AgentArtsCheckpointerOptions.from_conf(conf))
