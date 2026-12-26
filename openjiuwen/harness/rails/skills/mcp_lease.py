# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MCP server lease management for skill-gated tool disclosure.

Extracted from ``SkillUseRail`` so the resource-layer concerns — connection
lifecycle, cross-rail lease counting, identity comparison, schema caching
and the tool pool — live next to the state they manage, while the rail keeps
only the lifecycle hooks and the prompt/visibility orchestration.

The lease model
===============

A ``server_id`` created by one rail is routinely *reused* by another rail
that configures the same server (identity match → reuse). Without counting
the reusers, the creator's ``uninit`` would remove the shared registration
out from under them. The registry tracks, per server_id, the weak set of
rails currently holding a lease — a rail joins at ensure (create OR reuse),
and drops at uninit/release; weak references mean a rail that dies without
uninit still leaves the count. Removal happens only when the last lease
drops, and only for registrations a rail created (external ``config.mcps``
registrations are never removed). A per-server asyncio lock serializes
ensure/release so concurrent rails cannot both observe "not registered" and
double-claim the creation.
"""

from __future__ import annotations

import asyncio
import weakref
from typing import Any, Dict, List, Sequence, Set

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig

# ---------------------------------------------------------------------------
# Module-level lease registry (process-wide, cross-rail)
# ---------------------------------------------------------------------------

_MCP_SERVER_LEASES: "weakref.WeakKeyDictionary[Any, Set[str]] | None" = None  # type: ignore[assignment]
_MCP_SERVER_LOCKS: Dict[str, asyncio.Lock] = {}

# server_ids whose resource-layer registration was created BY A RAIL (via
# ``McpServerLeaseManager.ensure``), as opposed to pre-existing registrations
# owned by ``config.mcps`` or other agents. Only rail-created registrations
# are ever removed by the lease-aware release path: a reuser of an external
# registration drops its lease but never removes what it did not create.
# Discarded on removal; entries for servers dropped by the process-wide
# release() linger boundedly.
_MCP_RAIL_CREATED: Set[str] = set()


def _mcp_server_lock(server_id: str) -> asyncio.Lock:
    """The serialization lock for one server_id's lease operations."""
    lock = _MCP_SERVER_LOCKS.get(server_id)
    if lock is None:
        lock = asyncio.Lock()
        _MCP_SERVER_LOCKS[server_id] = lock
    return lock


def _acquire_mcp_server_lease(owner: Any, server_id: str) -> bool:
    """Add *owner* to the server's lease holders; True when it is the first.

    The WeakKeyDictionary is keyed by owner with the set of leased server_ids
    as the value, so one owner holds leases on all its servers in one entry.
    """
    global _MCP_SERVER_LEASES
    if _MCP_SERVER_LEASES is None:
        _MCP_SERVER_LEASES = weakref.WeakKeyDictionary()
    leased = _MCP_SERVER_LEASES.get(owner)
    if leased is None:
        leased = set()
        _MCP_SERVER_LEASES[owner] = leased
    is_new = server_id not in leased
    leased.add(server_id)
    return is_new


def _release_mcp_server_lease(owner: Any, server_id: str) -> bool:
    """Drop *owner*'s lease on the server; True when no holder remains."""
    if _MCP_SERVER_LEASES is None:
        # Registry never used (legacy path): conservatively report the last
        # holder so the caller's release still removes the registration.
        return True
    leased = _MCP_SERVER_LEASES.get(owner)
    if leased is not None:
        leased.discard(server_id)
        if not leased:
            try:
                del _MCP_SERVER_LEASES[owner]
            except KeyError:
                pass
    # True when no OTHER owner still holds a lease on this server_id.
    for other_ids in _MCP_SERVER_LEASES.values():
        if server_id in other_ids:
            return False
    return True


# ---------------------------------------------------------------------------
# Lease manager
# ---------------------------------------------------------------------------


class McpServerLeaseManager:
    """Resource-layer collaborator for one rail's owned MCP servers.

    Owns the connection lifecycle (ensure / release), the identity
    comparison, the schema cache and the tool pool. The rail keeps the
    ability/visibility layers and calls into this manager from its lifecycle
    hooks.
    """

    def __init__(self, mcp_servers: Sequence[McpServerConfig], owner: Any):
        """Initialize the lease manager.

        Args:
            mcp_servers: The servers this manager (and its rail) governs.
            owner: The rail instance used as the lease-holder identity —
                weakly referenced by the module registry, so the lease count
                self-corrects when a rail dies without uninit.
        """
        self.mcp_servers: List[McpServerConfig] = list(mcp_servers)
        self._owner = owner
        # server_id -> underlying (unprefixed) tool names, filled after the
        # resource-layer registration refreshes the schemas.
        self.underlying_names: Dict[str, Set[str]] = {}
        # server_id -> underlying name -> {"description", "parameters"}.
        # Feeds the schema appendix the skill activation returns to the model.
        self.tool_schemas: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # server_ids whose resource-layer registration this manager created.
        self.created: Set[str] = set()
        # server_ids this manager holds a lease on — created OR reused. The
        # release path runs over these; the lease check keeps shared
        # registrations alive while other rails still lease them.
        self.leased: Set[str] = set()
        self._registration_done: bool = False
        # A release scheduled by uninit that has not run yet.
        self._release_task: "asyncio.Task[None] | None" = None
        self._scheduled_release_ids: Set[str] = set()

    # ------------------------------------------------------------------
    # Ensure (connection + schemas + lease)
    # ------------------------------------------------------------------

    async def ensure(self, ctx: Any) -> bool:
        """Register the servers once, on first invoke.

        The resource layer (connection + schemas) is registered without
        ``config.mcps``, so the server's tools are callable but never enter
        the model context up front: visibility is granted per session by the
        rail's relay after the listing skill is activated.

        Returns:
            Whether the underlying allowlist inputs (schema cache) changed —
            the caller uses this to know the model-facing tool set may have
            widened and MCP cards must be materialized.
        """
        if self._registration_done or not self.mcp_servers:
            return False
        from openjiuwen.core.runner import Runner

        agent_card_id = getattr(getattr(ctx, "agent", None), "card", None)
        agent_card_id = getattr(agent_card_id, "id", None)

        registration_failed = False
        listing_failed = False
        # Whether any owned server's underlying tool names actually changed
        # this call — the precise "the model-facing tool set may have widened
        # (or shrunk)" signal the caller materializes on. ``listing_failed``
        # is monotonic within one call (False -> True only) so a later
        # server's first success can never reset an earlier server's failure.
        changed = False
        for mcp_config in self.mcp_servers:
            # Serialize per-server lease operations so two managers
            # concurrently running ensure cannot both observe "not
            # registered" and both claim the creation (the loser would then
            # double-release).
            async with _mcp_server_lock(mcp_config.server_id):
                existing = Runner.resource_mgr.get_mcp_server_config(mcp_config.server_id)
                if existing is not None:
                    # Connection identity only, mirroring
                    # ``_register_pending_mcps``: a rebuilt agent reusing a
                    # ``server_id`` with a changed config must fail loud
                    # instead of silently operating the stale registration
                    # (``allowed_tools`` is an agent-level policy and never
                    # part of the connection identity).
                    if existing.model_dump(exclude={"allowed_tools"}) != mcp_config.model_dump(
                        exclude={"allowed_tools"}
                    ):
                        raise RuntimeError(
                            f"[McpLease] MCP server '{mcp_config.server_id}' is already "
                            "registered with a different config; the stale registration "
                            "would be silently reused. Use a different server_id, or "
                            "release the existing registration first "
                            "(release_skill_mcp_servers() / Runner.resource_mgr.release())."
                        )
                    # Identity match on an existing registration: this manager
                    # is a REUSER. Take a lease so the creator's release
                    # cannot remove the shared registration out from under
                    # this one.
                    _acquire_mcp_server_lease(self._owner, mcp_config.server_id)
                    self.leased.add(mcp_config.server_id)
                if existing is None:
                    try:
                        if agent_card_id:
                            result = await Runner.resource_mgr.add_mcp_server(
                                mcp_config, tag=agent_card_id
                            )
                        else:
                            result = await Runner.resource_mgr.add_mcp_server(mcp_config)
                        if result.is_err():
                            # Warn and skip, like the tool-listing failures
                            # below: one unreachable server must not abort the
                            # whole invoke. ``_registration_done`` stays unset
                            # so the next invoke retries the registration once.
                            logger.warning(
                                "[McpLease] failed to register MCP server '%s': %s",
                                mcp_config.server_id,
                                result.msg(),
                            )
                            registration_failed = True
                            self.underlying_names[mcp_config.server_id] = set()
                            continue
                        # Record the server_ids this manager itself brought
                        # up — and take the lease (creator = first holder).
                        self.created.add(mcp_config.server_id)
                        _acquire_mcp_server_lease(self._owner, mcp_config.server_id)
                        self.leased.add(mcp_config.server_id)
                        _MCP_RAIL_CREATED.add(mcp_config.server_id)
                    except Exception as exc:
                        logger.warning(
                            "[McpLease] failed to register MCP server '%s': %s",
                            mcp_config.server_id,
                            exc,
                        )
                        registration_failed = True
                        self.underlying_names[mcp_config.server_id] = set()
                        continue
            # Snapshot the prior underlying set before the fetch: the except
            # branch needs it to decide whether a previously healthy server
            # has shrunk to nothing, and the fetch itself can raise before
            # ``previous`` would have been assigned inside the try.
            previous = self.underlying_names.get(mcp_config.server_id)
            try:
                tool_infos = (
                    await Runner.resource_mgr.get_mcp_tool_infos(server_id=mcp_config.server_id)
                    or []
                )
                new_names = {
                    str(getattr(info, "name", "") or "")
                    for info in tool_infos
                } - {""}
                self.underlying_names[mcp_config.server_id] = new_names
                # Cache the schemas for the activation appendix: the model
                # reads them with the SKILL.md body instead of the static
                # tools array.
                self.tool_schemas[mcp_config.server_id] = {
                    str(getattr(info, "name", "") or ""): {
                        "description": str(getattr(info, "description", "") or ""),
                        "parameters": getattr(info, "parameters", None) or {},
                    }
                    for info in tool_infos
                    if str(getattr(info, "name", "") or "")
                }
                if previous != new_names:
                    changed = True
            except Exception as exc:
                logger.warning(
                    "[McpLease] failed to list tools of MCP server '%s': %s",
                    mcp_config.server_id,
                    exc,
                )
                # Fail closed for this invoke (empty underlying names keep the
                # allowlist and the disclosure matching empty), but leave
                # ``_registration_done`` unset so the next invoke retries
                # the listing — the server is registered and connected by
                # now, so a transient schema fetch must not disable its
                # tools for the manager's whole lifetime.
                self.underlying_names[mcp_config.server_id] = set()
                # A previously healthy server whose listing now fails has
                # shrunk to nothing — the allowlist must re-sync (and the
                # cards drop) so the model cannot keep calling stale tools.
                if previous:
                    changed = True
                listing_failed = True

        if not registration_failed and not listing_failed:
            self._registration_done = True
        # Only signal a widen/shrink when something actually moved: a steady
        # retry that still fails (or still lists the same names) must not
        # force a per-model-call materialize.
        return changed

    # ------------------------------------------------------------------
    # Release (lease-aware)
    # ------------------------------------------------------------------

    async def release(self) -> None:
        """Release the resource-layer MCP registrations this manager leased.

        Only ``server_id`` values this manager itself brought up or leased are
        considered; the per-server lease check keeps shared registrations
        alive while other rails still lease them — the LAST holder to leave
        performs the removal, and external (config.mcps) registrations are
        never removed.
        """
        pending_ids = self._cancel_pending_release()
        server_ids = sorted(self.leased | self.created | pending_ids)
        self.leased.clear()
        self.created.clear()
        if not server_ids:
            return
        await self.release_server_ids(server_ids)

    def _cancel_pending_release(self) -> Set[str]:
        """Cancel a not-yet-run uninit-scheduled release; return its ids.

        The manager re-initializing before the scheduled release runs means
        its servers stay alive, so the pending task is cancelled and the ids
        remain this manager's own.
        """
        task = self._release_task
        self._release_task = None
        pending_ids = set(self._scheduled_release_ids)
        self._scheduled_release_ids = set()
        if task is not None and not task.done():
            task.cancel()
            return pending_ids
        # The task already ran (or was never scheduled): the ids were
        # released; nothing to fold back.
        return set()

    async def release_server_ids(self, server_ids: Sequence[str]) -> None:
        """Remove the given resource-layer MCP registrations by exact id.

        Lease-aware: a server is only removed once no other rail still holds
        a lease on it (the reuser managers took leases at ensure).
        Serialized under the per-server lock so a concurrent ensure cannot
        claim the freed registration in the window between the lease drop
        and the removal.
        """
        if not server_ids:
            return
        from openjiuwen.core.runner import Runner

        for server_id in server_ids:
            async with _mcp_server_lock(server_id):
                if not _release_mcp_server_lease(self._owner, server_id):
                    logger.debug(
                        "[McpLease] MCP server '%s' still leased by another rail; "
                        "deferring the resource-layer removal to the last holder",
                        server_id,
                    )
                    continue
                if server_id not in _MCP_RAIL_CREATED:
                    # External (config.mcps / another agent) registration the
                    # manager merely reused: the lease is dropped, but what
                    # this manager did not create, it must not remove.
                    logger.debug(
                        "[McpLease] MCP server '%s' was not created by a rail "
                        "(external registration); lease dropped, removal skipped",
                        server_id,
                    )
                    continue
                _MCP_RAIL_CREATED.discard(server_id)
                try:
                    result = await Runner.resource_mgr.remove_mcp_server(
                        server_id, skip_if_tag_not_exists=True, ignore_exception=True
                    )
                    results = result if isinstance(result, list) else [result]
                    for item in results:
                        if callable(getattr(item, "is_err", None)) and item.is_err():
                            logger.warning(
                                "[McpLease] failed to release MCP server '%s': %s",
                                server_id,
                                item.msg(),
                            )
                except Exception as exc:
                    logger.warning(
                        "[McpLease] failed to release MCP server '%s': %s",
                        server_id,
                        exc,
                    )

    def schedule_background_release(self) -> None:
        """Schedule the lease-aware release as a background task.

        ``remove_mcp_server`` is async while the rail's ``uninit`` hook is
        synchronous, so uninit calls this; without a running loop the host's
        explicit ``release()`` (or the process-wide
        ``Runner.resource_mgr.release()``) is the fallback. The ids are
        snapshotted *here*, at schedule time: if the rail is re-initialized
        before the task runs, ``reclaim_pending_release`` cancels it and
        re-claims the ids, so a late task can never tear down freshly
        re-registered resources.
        """
        if not self.leased:
            return

        def _log_release_failure(task: "asyncio.Task[None]") -> None:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.warning(
                    "[McpLease] background release of rail-owned MCP servers failed: %s",
                    exc,
                )

        try:
            loop = asyncio.get_running_loop()
            self._scheduled_release_ids = set(self.leased)
            self.leased.clear()
            self.created.clear()
            release_task = loop.create_task(
                self.release_server_ids(sorted(self._scheduled_release_ids))
            )
            self._release_task = release_task
            release_task.add_done_callback(_log_release_failure)
        except RuntimeError:
            # No running loop: keep the ids in ``leased`` — a later
            # explicit ``release()`` picks them up.
            logger.debug(
                "[McpLease] no running loop at uninit; resource-layer MCP "
                "release deferred to release()/release()"
            )

    def reclaim_pending_release(self) -> Set[str]:
        """Reclaim ids from a cancelled pending release (re-init path).

        The rail re-initializing before the scheduled release ran means its
        servers stay alive: the pending task is cancelled and the ids are
        returned (and re-recorded by the caller) so a later uninit still
        releases them.
        """
        return self._cancel_pending_release()

    # ------------------------------------------------------------------
    # Tool pool
    # ------------------------------------------------------------------

    async def get_tools(self, session: Any = None) -> List[Any]:
        """Return the tool instances of this manager's servers.

        The counterpart of the ``mcp_tools`` pool the deepagents demo
        fetches with an independent ``MultiServerCPClient``: a resolver can
        filter this pool by name. Tools in the pool carry the underlying
        (unprefixed) ``card.name`` — compare it directly against the
        include_tools list entries; the ``mcp_<server_name>_<tool>`` prefix
        exists only in the model-facing names the ability manager lists.
        """
        if not self.mcp_servers:
            return []
        from openjiuwen.core.runner import Runner

        tools: List[Any] = []
        for mcp_config in self.mcp_servers:
            try:
                found = await Runner.resource_mgr.get_mcp_tool(
                    None, mcp_config.server_id, session=session
                )
            except Exception as exc:
                logger.warning(
                    "[McpLease] failed to fetch tools of MCP server '%s': %s",
                    mcp_config.server_id,
                    exc,
                )
                continue
            if isinstance(found, list):
                tools.extend(t for t in found if t is not None)
            elif found is not None:
                tools.append(found)
        return tools

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def registration_done(self) -> bool:
        """Whether the ensure step has fully succeeded at least once."""
        return self._registration_done

    def mark_registration_stale(self) -> None:
        """Invalidate the completed registration (uninit teardown).

        The next ensure re-registers the resource layer and re-reads the
        tool schemas for the (possibly changed) server set. The underlying
        tool names drop so the allowlist / disclosure matching restart from
        a clean view instead of judging against the torn-down servers.
        """
        self._registration_done = False
        self.underlying_names.clear()

    def reset_for_reinit(self) -> Set[str]:
        """Reset the runtime state for a re-init; return reclaimed ids.

        A later re-init re-registers the resource layer and re-reads the
        tool schemas for the (possibly changed) server set.
        """
        reclaimed = self.reclaim_pending_release()
        if reclaimed:
            self.created |= reclaimed
            self.leased |= reclaimed
        self._registration_done = False
        self.underlying_names.clear()
        return reclaimed


__all__ = [
    "McpServerLeaseManager",
    "_MCP_RAIL_CREATED",
    "_MCP_SERVER_LEASES",
    "_MCP_SERVER_LOCKS",
    "_acquire_mcp_server_lease",
    "_mcp_server_lock",
    "_release_mcp_server_lease",
]
