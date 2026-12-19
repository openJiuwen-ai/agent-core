# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit content failures and bounded diagnostics for PCS organization."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error


QUALITY_REASONS = frozenset({
    "no_body_change", "empty_body", "body_heading", "directory_description",
    "directory_navigation", "directory_capacity", "missing_page_target", "balanced_response",
})

# These tokens cross the existing error-message boundary. They never contain
# provider responses, input text, local paths, configuration or credentials.
_MESSAGES = {
    "no_body_change": "PCS_ORGANIZATION_NO_BODY_CHANGE",
    "empty_body": "PCS_ORGANIZATION_EMPTY_BODY",
    "body_heading": "PCS_ORGANIZATION_BODY_HEADING",
    "directory_description": "PCS_ORGANIZATION_DIRECTORY_DESCRIPTION",
    "directory_navigation": "PCS_ORGANIZATION_DIRECTORY_NAVIGATION",
    "directory_capacity": "PCS_ORGANIZATION_DIRECTORY_CAPACITY",
    "missing_page_target": "PCS_ORGANIZATION_MISSING_PAGE_TARGET",
    "balanced_response": "PCS_ORGANIZATION_BALANCED_RESPONSE",
    "timeout": "PCS_ORGANIZATION_TIMEOUT",
    "request": "PCS_ORGANIZATION_REQUEST_FAILED",
    "unassigned": "PCS_ORGANIZATION_UNASSIGNED_RESULT",
    "failed": "PCS_ORGANIZATION_FAILED",
    "config": "PCS_ORGANIZATION_CONFIG_INVALID",
    "authorization": "PCS_ORGANIZATION_AUTHORIZATION_FAILED",
    "rate_limit": "PCS_ORGANIZATION_RATE_LIMITED",
    "io": "PCS_ORGANIZATION_IO_FAILED",
    "publication": "PCS_ORGANIZATION_PUBLICATION_FAILED",
}


def quality_error(reason: str, message: str, *, paths: Sequence[str] = (), exhausted: bool = False) -> BaseError:
    """Tag a failure where an existing content validator actually detected it."""
    if reason not in QUALITY_REASONS:
        raise ValueError("unknown PCS organization quality reason")
    return build_error(
        StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR,
        error_msg=message,
        details={"quality_reason": reason, "quality_paths": list(paths), "repair_exhausted": exhausted},
    )


def is_quality_error(error: BaseException, *, exhausted: bool = False) -> bool:
    details = getattr(error, "details", None)
    return (
        isinstance(details, Mapping)
        and details.get("quality_reason") in QUALITY_REASONS
        and (not exhausted or details.get("repair_exhausted") is True)
        and details.get("fallback_allowed") is not False
    )


def exhausted_quality(error: BaseException) -> BaseError:
    """Keep the last validator's evidence after the same-level repairs ended."""
    details = getattr(error, "details", {})
    return quality_error(
        str(details["quality_reason"]), str(getattr(error, "message", "content validation failed")),
        paths=details.get("quality_paths", ()), exhausted=True,
    )


def organization_diagnostic(error: BaseException, *, item_ref: str, failed_at: str) -> dict[str, Any]:
    """Project a failure without exposing arbitrary exception text."""
    details = getattr(error, "details", None)
    reason = (
        str(details.get("quality_reason", details.get("organization_reason", "")))
        if isinstance(details, Mapping) else ""
    )
    chain: BaseException | None = error
    seen: set[int] = set()
    while reason not in QUALITY_REASONS and reason != "unassigned" and chain is not None and id(chain) not in seen:
        seen.add(id(chain))
        if (isinstance(chain, TimeoutError) or "timeout" in type(chain).__name__.casefold()
                or re.search(r"\b(?:timed?\s*out|timeout)\b", str(chain), re.IGNORECASE)):
            reason = "timeout"
            break
        if getattr(chain, "status", None) == StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT:
            reason = "timeout"
            break
        status = getattr(chain, "status", None)
        if status in {
            StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, StatusCode.MODEL_PROVIDER_INVALID,
            StatusCode.MODEL_SERVICE_CONFIG_ERROR, StatusCode.MODEL_CONFIG_ERROR,
            StatusCode.MODEL_CLIENT_CONFIG_INVALID,
        }:
            reason = "config"
        elif getattr(chain, "status_code", None) in {401, 403}:
            reason = "authorization"
        elif getattr(chain, "status_code", None) == 429:
            reason = "rate_limit"
        elif isinstance(chain, OSError) or status == StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR:
            reason = "io"
        elif status == StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR and not reason:
            reason = "publication"
        cause = getattr(chain, "cause", None) or getattr(chain, "__cause__", None)
        chain = cause if isinstance(cause, BaseException) else None
    if reason not in _MESSAGES:
        reason = "request" if isinstance(details, Mapping) and details.get("fallback_allowed") is False else "failed"
    code = getattr(error, "code", None)
    if not isinstance(code, int):
        code = build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg="organization failed").code
    return {"item_ref": item_ref[:256] or "PCS", "code": code, "message": _MESSAGES[reason], "failed_at": failed_at}


async def request_balanced_items(
    message: Any,
    items: Sequence[Mapping[str, object]],
    *,
    key: str,
    collection: str,
    invoke: Callable,
    parse: Callable,
) -> tuple[dict, dict]:
    """Retain valid entries and ask once for only missing or invalid entries.

    A completed malformed response is content evidence. An invocation error
    replaces the last content failure for the pending entries, never for the
    already accepted entries. Cancellation remains cancellation.
    """
    from openjiuwen.core.foundation.llm import UserMessage

    pending = {item[key]: item for item in items}
    accepted: dict = {}
    prompt = str(message.content).rsplit("\n", 1)[0]
    for attempt in range(2):
        try:
            result = await invoke(message)
            values = parse(result, set(pending))
        except Exception as error:
            return accepted, {item_id: error for item_id in pending}
        for item_id, value in values.items():
            if item_id in pending:
                accepted[item_id] = value
                del pending[item_id]
        if not pending:
            return accepted, {}
        if attempt == 0:
            message = UserMessage(content=(
                prompt + "\nThe previous complete response omitted or invalidated these entries. "
                "Correct only the following entries, using the same required fields and identifiers.\n"
                + json.dumps({collection: list(pending.values())}, ensure_ascii=False, sort_keys=True)
            ))
    error = quality_error("balanced_response", "balanced entries remained invalid after correction", exhausted=True)
    return accepted, {item_id: error for item_id in pending}
