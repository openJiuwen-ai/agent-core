# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Session identity header attached to outbound model requests."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from openjiuwen.core.foundation.llm.headers_helper import merge_headers_case_insensitive

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm.schema.config import SessionHeaderConfig

_SESSION_ID_MAX_LENGTH = 256


def header_safe_session_id(session_id: Any) -> str | None:
    """Return a session id that can be sent as a header value.

    Args:
        session_id: The raw id.

    Returns:
        The stripped id, a stable short hash of it when it holds non-ASCII or
        control characters or is too long, or None when there is no id.
    """
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    session_id = session_id.strip()
    if session_id.isascii() and session_id.isprintable() and len(session_id) <= _SESSION_ID_MAX_LENGTH:
        return session_id
    return "sha256-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]


def _current_session_id() -> str | None:
    # Imported on use: the session package imports foundation.llm.
    from openjiuwen.core.kv_cache.kv_cache_metadata import resolve_session_lineage
    from openjiuwen.core.session import get_current_session

    return resolve_session_lineage(get_current_session())[0]


def with_session_header(
    headers: Mapping[str, Any],
    config: SessionHeaderConfig | None,
    *,
    session_id: Any = None,
) -> dict[str, Any]:
    """Return a copy of config-level headers carrying the request's session id.

    The id is resolved per request because one model object may serve several
    agents. A real session id replaces a configured header of the same name;
    ``config.fallback`` only fills a missing one.

    Args:
        headers: Config-level headers; never modified.
        config: Header settings, or None when the header is turned off.
        session_id: Identity the caller passed for this request. It wins over
            the session of the running agent.

    Returns:
        The headers to send, before request-level headers are merged.
    """
    result = dict(headers)
    if config is None:
        return result
    value = header_safe_session_id(session_id) or header_safe_session_id(_current_session_id())
    if value is None:
        value = header_safe_session_id(config.fallback)
        if value is None or config.name.lower() in {key.lower() for key in result}:
            return result
    return merge_headers_case_insensitive(result, {config.name: config.prefix + value})
