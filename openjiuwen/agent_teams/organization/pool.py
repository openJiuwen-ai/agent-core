# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Process-local registry for organization managers."""

from __future__ import annotations

from collections.abc import Callable

from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.organization.db import PostgresOrgDbContext
from openjiuwen.agent_teams.organization.manager import TeamOrganizationManager
from openjiuwen.agent_teams.organization.notifications import resolve_process_org_messager
from openjiuwen.agent_teams.tools.database import TeamDatabase

_MANAGERS: dict[tuple[str, str, str | None], TeamOrganizationManager] = {}
_DB_CONTEXT_RESOLVER: Callable[[str], PostgresOrgDbContext | None] | None = None


def set_process_org_db_context_resolver(resolver: Callable[[str], PostgresOrgDbContext | None] | None) -> None:
    """Install the host's session-specific selection of a shared organization store."""
    global _DB_CONTEXT_RESOLVER
    _DB_CONTEXT_RESOLVER = resolver


def resolve_process_org_db_context(session_id: str | None) -> PostgresOrgDbContext | None:
    if session_id and _DB_CONTEXT_RESOLVER is not None:
        return _DB_CONTEXT_RESOLVER(session_id)
    return None


def _db_registry_key(db: TeamDatabase, context: PostgresOrgDbContext | None = None) -> str:
    if context is not None:
        return f"shared-org::{context.name}"
    config = db.config
    return f"{config.db_type}::{config.connection_string}"


def get_process_org_manager(
    *,
    organization_id: str,
    db: TeamDatabase,
    messager: Messager | None = None,
    session_id: str | None = None,
) -> TeamOrganizationManager:
    """Reuse a manager by DB key, organization and session, attaching a missing transport."""

    context = resolve_process_org_db_context(session_id)
    key = (_db_registry_key(db, context), organization_id, session_id)
    manager = _MANAGERS.get(key)
    organization_messager = resolve_process_org_messager(session_id)
    messager = organization_messager if organization_messager is not None else messager
    if manager is None:
        manager = TeamOrganizationManager(
            organization_id=organization_id,
            db=db,
            messager=messager,
            session_id=session_id,
            db_context=context,
        )
        _MANAGERS[key] = manager
    elif context is not None and manager.db_context is not context:
        raise ValueError(f"organization database name is already bound to a different context: {context.name}")
    elif manager.messager is None and messager is not None:
        # A read-only caller may have populated the registry before activation.
        manager.set_messager(messager)
    if organization_messager is not None and manager.messager is not organization_messager:
        manager.set_messager(organization_messager)
    return manager


def clear_process_org_managers() -> None:
    _MANAGERS.clear()


def remove_process_org_manager(
    *,
    organization_id: str,
    db: TeamDatabase,
    session_id: str | None = None,
) -> None:
    """Forget one dissolved organization manager from the process registry."""

    context = resolve_process_org_db_context(session_id)
    _MANAGERS.pop((_db_registry_key(db, context), organization_id, session_id), None)


def remove_process_org_managers_for_db(db: TeamDatabase) -> None:
    """Forget all organization managers bound to ``db``'s stable registry key."""

    db_key = _db_registry_key(db)
    for key in list(_MANAGERS):
        if key[0] == db_key:
            _MANAGERS.pop(key, None)


def remove_process_org_managers_for_context(context: PostgresOrgDbContext) -> None:
    for key, manager in list(_MANAGERS.items()):
        if manager.db_context is context:
            _MANAGERS.pop(key, None)


__all__ = [
    "clear_process_org_managers",
    "get_process_org_manager",
    "remove_process_org_manager",
    "remove_process_org_managers_for_db",
    "set_process_org_db_context_resolver",
]
