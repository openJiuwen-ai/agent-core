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
    "invalid_reference": "PCS_ORGANIZATION_INVALID_REFERENCE",
    "invalid_source_reference": "PCS_ORGANIZATION_INVALID_SOURCE_REFERENCE",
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

# Bounded failure summaries. They carry stage, Context-relative path, cause,
# counts and impact only: never page bodies, absolute paths or credentials.
# They travel as a separate structured field so the stable message token that
# hosts match exactly keeps its own meaning.
_DIAGNOSTIC_FIELDS = ("stage", "reason", "path", "baseline", "candidate", "limit", "impact")
_DIAGNOSTIC_TOKEN = re.compile(r"[a-z0-9_]{1,32}")
_DIAGNOSTIC_COUNT = re.compile(r"[0-9]{1,6}")
_DIAGNOSTIC_PATH = re.compile(r"[^\x00-\x1f\x7f\"'<>|]{1,120}")


def _sanitized_diagnostic(detail: Mapping[str, object]) -> dict[str, str]:
    result: dict[str, str] = {}
    for field in _DIAGNOSTIC_FIELDS:
        value = detail.get(field)
        if field == "path":
            text = value.replace("\\", "/").strip() if isinstance(value, str) else ""
            if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
                continue
            if ".." not in text.split("/") and _DIAGNOSTIC_PATH.fullmatch(text) is not None:
                result[field] = text
            continue
        if field in {"baseline", "candidate", "limit"}:
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and 0 <= value <= 999999:
                result[field] = str(value)
            elif isinstance(value, str) and _DIAGNOSTIC_COUNT.fullmatch(value) is not None:
                # Already-projected details are sanitized again when they reach a message.
                result[field] = value
            continue
        token = value.strip().casefold() if isinstance(value, str) else ""
        if _DIAGNOSTIC_TOKEN.fullmatch(token) is not None:
            result[field] = token
    return result


def organization_diagnostic_detail(
    *,
    stage: str,
    reason: str,
    impact: str,
    path: str = "",
    counts: Mapping[str, int] | None = None,
) -> dict[str, str]:
    """Describe one failure by stage, relative path, cause, counts and impact."""
    return _sanitized_diagnostic({
        "stage": stage, "reason": reason, "path": path, "impact": impact,
        **{str(key): value for key, value in (counts or {}).items()},
    })


def _diagnostic_detail(detail: object) -> dict[str, str]:
    return _sanitized_diagnostic(detail) if isinstance(detail, Mapping) else {}


def diagnostic_detail_is_safe(value: object) -> bool:
    """Return whether one projected diagnostic already satisfies the status contract.

    Status and history re-check whatever crosses the boundary: a detail is
    accepted only when sanitizing it again changes nothing, so an unknown
    field, a non-string value, an absolute or escaping path and any text
    outside the bounded token and count shapes are rejected there instead of
    being silently dropped.
    """

    if not isinstance(value, Mapping) or not value:
        return False
    return _sanitized_diagnostic(value) == dict(value)


def quality_error(
    reason: str,
    message: str,
    *,
    paths: Sequence[str] = (),
    exhausted: bool = False,
    diagnostic: Mapping[str, str] | None = None,
) -> BaseError:
    """Tag a failure where an existing content validator actually detected it."""
    if reason not in QUALITY_REASONS:
        raise ValueError("unknown PCS organization quality reason")
    details: dict[str, object] = {
        "quality_reason": reason, "quality_paths": list(paths), "repair_exhausted": exhausted,
    }
    if diagnostic:
        details["organization_diagnostic"] = _sanitized_diagnostic(diagnostic)
    return build_error(
        StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR,
        error_msg=message,
        details=details,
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
        diagnostic=details.get("organization_diagnostic") if isinstance(details, Mapping) else None,
    )


_REFERENCE_FAILURES = frozenset({"invalid_reference", "invalid_source_reference"})


def reference_validation_error(message: str, *, logical_id: str | None = None) -> BaseError:
    """Tag a real reference failure without sharing content or sandbox paths."""

    details = {"organization_reason": "invalid_reference"}
    if logical_id is not None:
        details = {
            "organization_reason": "invalid_source_reference",
            "reference_source_logical_id": logical_id,
        }
    return build_error(StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR, error_msg=message, details=details)


def reference_failure_info(error: BaseError) -> tuple[str, str | None] | None:
    """Return a stable run reason and, when proven, the private source identity."""

    details = error.details
    if not isinstance(details, Mapping):
        return None
    reason = details.get("organization_reason")
    if not isinstance(reason, str) or reason not in _REFERENCE_FAILURES:
        return None
    logical_id = details.get("reference_source_logical_id")
    return f"[{error.code}] {_MESSAGES['invalid_reference']}", logical_id if isinstance(logical_id, str) else None


def organization_diagnostic(error: BaseException, *, item_ref: str, failed_at: str) -> dict[str, Any]:
    """Project a failure without exposing arbitrary exception text."""
    details = getattr(error, "details", None)
    reason = (
        str(details.get("quality_reason", details.get("organization_reason", "")))
        if isinstance(details, Mapping) else ""
    )
    chain: BaseException | None = error
    seen: set[int] = set()
    while (
        reason not in QUALITY_REASONS and reason not in _REFERENCE_FAILURES
        and reason != "unassigned" and chain is not None and id(chain) not in seen
    ):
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
    projected: dict[str, Any] = {
        "item_ref": item_ref[:256] or "PCS", "code": code, "message": _MESSAGES[reason], "failed_at": failed_at,
    }
    # The message stays one exact token: hosts localize by full match. Bounded
    # details travel beside it as an optional field the current host keeps.
    detail = _diagnostic_detail(details.get("organization_diagnostic") if isinstance(details, Mapping) else None)
    if detail:
        projected["detail"] = detail
    return projected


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
