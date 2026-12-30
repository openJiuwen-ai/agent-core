# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Provider-agnostic normalization of model call failures into canonical error codes.

Provider clients expose raw failure facts (HTTP status, provider error type/code,
message text). Downstream hosts consume a single canonical ``details.code`` instead
of parsing provider-specific wording. Keep this mapping provider-agnostic: new
clients either expose the same fact attributes or raise ``BaseError`` with an
explicit ``details.code``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error

# Canonical codes shared with downstream hosts. Existing codes keep their meaning.
MODEL_AUTH_FAILED = "model_auth_failed"
MODEL_RELOGIN_REQUIRED = "model_relogin_required"
MODEL_PERMISSION_DENIED = "model_permission_denied"
MODEL_CONTENT_BLOCKED = "model_content_blocked"
MODEL_RATE_LIMITED = "model_rate_limited"
MODEL_DAILY_QUOTA_EXHAUSTED = "model_daily_quota_exhausted"
MODEL_BALANCE_INSUFFICIENT = "model_balance_insufficient"
MODEL_USAGE_QUOTA_EXHAUSTED = "model_usage_quota_exhausted"
MODEL_CONTEXT_LENGTH = "model_context_length"
REQUEST_TOO_LARGE = "request_too_large"
MODEL_NOT_FOUND = "model_not_found"
MODEL_BAD_REQUEST = "model_bad_request"
MODEL_UPSTREAM_UNAVAILABLE = "model_upstream_unavailable"
MODEL_CALL_FAILED = "model_call_failed"
IMAGE_URL_UNSAFE = "image_url_unsafe"

CANONICAL_MODEL_ERROR_CODES = frozenset({
    MODEL_AUTH_FAILED,
    MODEL_RELOGIN_REQUIRED,
    MODEL_PERMISSION_DENIED,
    MODEL_CONTENT_BLOCKED,
    MODEL_RATE_LIMITED,
    MODEL_DAILY_QUOTA_EXHAUSTED,
    MODEL_BALANCE_INSUFFICIENT,
    MODEL_USAGE_QUOTA_EXHAUSTED,
    MODEL_CONTEXT_LENGTH,
    REQUEST_TOO_LARGE,
    MODEL_NOT_FOUND,
    MODEL_BAD_REQUEST,
    MODEL_UPSTREAM_UNAVAILABLE,
    MODEL_CALL_FAILED,
    IMAGE_URL_UNSAFE,
})

# Explicit guardrail codes that may appear on non-MODEL_CALL_FAILED exceptions while
# still describing a model-call loop failure.
_GUARDRAIL_MODEL_EXPLICIT_CODES = frozenset({"context_loop_guard_aborted"})

_MAX_CHAIN_DEPTH = 16
_HTTP_STATUS_MIN = 100
_HTTP_STATUS_MAX = 599
_PLACEHOLDER_CODES = frozenset({"", "null", "none", "internal_error"})
_TIMEOUT_STAGES = frozenset({"first_chunk", "idle_chunk", "request"})

_PROVIDER_PREFIXED_CODE_PATTERN = re.compile(r"\b(?:ModelArts|APIG)\.[0-9]+\b", re.IGNORECASE)
_QUOTED_CODE_PATTERNS = (
    re.compile(r"""['"]code['"]\s*:\s*['"]([^'"]+)['"]"""),
    re.compile(r"""['"]error_code['"]\s*:\s*['"]([^'"]+)['"]"""),
)
_ERROR_CODE_STATUS_PATTERN = re.compile(r"error\s+code:\s*(\d{3})\b", re.IGNORECASE)

_PROVIDER_ERROR_CLASS_NAMES = frozenset({
    "apiconnectionerror",
    "apiconnectiontimeouterror",
    "apierror",
    "apistatuserror",
    "apitimeouterror",
    "authenticationerror",
    "badrequesterror",
    "connecterror",
    "conflicterror",
    "httpstatuserror",
    "internalservererror",
    "notfounderror",
    "openaiaccountautherror",
    "openaiaccountresponseserror",
    "overloadederror",
    "permissiondeniederror",
    "ratelimiterror",
    "remoteprotocolerror",
    "unprocessableentityerror",
})

_IMAGE_URL_UNSAFE_MARKERS = ("image_url", "unsafe")

_CONTENT_MODERATION_PATTERNS = (
    re.compile(r"may contain sensitive information", re.IGNORECASE),
    re.compile(r"content[\s_-]*(?:filter|policy|moderation|management policy)", re.IGNORECASE),
    re.compile(r"(?:sensitive|unsafe|inappropriate)\s+(?:content|input|output|text|image)", re.IGNORECASE),
    re.compile(r"内容(?:审核|安全)|敏感词|违规内容"),
)
_DAILY_QUOTA_PATTERNS = (
    re.compile(r"daily[\s_-]*(?:usage[\s_-]*)?quota", re.IGNORECASE),
    re.compile(r"今日[^\n]{0,20}免费[^\n]{0,20}额度"),
    re.compile(r"免费模型[^\n]{0,20}额度[^\n]{0,20}(?:用完|用尽|耗尽|不足)"),
    re.compile(r"日额度"),
)
_BALANCE_PATTERNS = (
    re.compile(r"insufficient[\s_-]*(?:quota|balance|credit)", re.IGNORECASE),
    re.compile(r"exceeded your current quota", re.IGNORECASE),
    re.compile(r"billing[\s_-]*(?:hard|soft)?[\s_-]*limit", re.IGNORECASE),
    re.compile(r"token quota is not enough|token remain quota\s*:", re.IGNORECASE),
    re.compile(r"error[\s_-]*code:\s*402\b", re.IGNORECASE),
    re.compile(r"余额不足|配额不足|额度不足|账单额度不足|欠费"),
)
_USAGE_QUOTA_PATTERNS = (
    re.compile(r"exceeded[^.\n]{0,60}usage[\s_-]*quota", re.IGNORECASE),
    re.compile(
        r"usage[\s_-]*quota[^.\n]{0,40}\b(?:exceeded|exhausted|depleted|used\s*up)\b",
        re.IGNORECASE,
    ),
    re.compile(r"usage[\s_-]*quota[^.\n]{0,80}\breset\b", re.IGNORECASE),
    re.compile(r"\b(?:weekly|monthly|plan)\s+quota\b", re.IGNORECASE),
    re.compile(r"upgrade your plan[^.\n]{0,40}quota", re.IGNORECASE),
    re.compile(r"token[\s_-]*plan[\s_-]*quota[^.\n]{0,80}\b(?:exhausted|depleted|used\s*up)\b", re.IGNORECASE),
    re.compile(
        r"quota[^.\n]{0,40}\b(?:has|have|is)\s+(?:been\s+)?(?:exhausted|depleted|used\s*up)\b",
        re.IGNORECASE,
    ),
    re.compile(r"upgrade\s+to\s+a\s+higher-tier\s+plan", re.IGNORECASE),
    re.compile(r"(?:用量|使用)额度已?(?:用尽|耗尽|用完)"),
)
_RATE_LIMIT_PATTERNS = (
    re.compile(r"rate[\s_-]*limit(?:ed|ing)?", re.IGNORECASE),
    re.compile(r"too many requests|toomanyrequests", re.IGNORECASE),
    re.compile(r"throttl", re.IGNORECASE),
    re.compile(r"限流|请求过于频繁|请求较多"),
)
_CONTEXT_LENGTH_PATTERNS = (
    re.compile(r"context[\s_-]*(?:length|window|size)", re.IGNORECASE),
    re.compile(r"maximum context length|context_length_exceeded|exceed_context_size_error", re.IGNORECASE),
    re.compile(r"prompt (?:is )?too long|prompt length", re.IGNORECASE),
    re.compile(r"input\s+token\s+limit", re.IGNORECASE),
    re.compile(r"too many tokens", re.IGNORECASE),
    re.compile(r"上下文(?:长度)?超限|超出.*(?:上下文|token).*限制"),
)
_REQUEST_TOO_LARGE_PATTERNS = (
    re.compile(r"request[\s_-]*too[\s_-]*large", re.IGNORECASE),
    re.compile(r"request entity too large|payload too large", re.IGNORECASE),
    re.compile(r"exceeded the maximum size", re.IGNORECASE),
    re.compile(r"error code:\s*413\b", re.IGNORECASE),
)
_MODEL_NOT_FOUND_PATTERNS = (
    re.compile(r"model not found|model does not exist", re.IGNORECASE),
    re.compile(r"\bmodel\b[^\n]{0,80}(?:does not exist|not found|not enabled)", re.IGNORECASE),
    re.compile(r"the model specified by the model parameter in the request does not exist", re.IGNORECASE),
    re.compile(r"\binvalid model\b|not available with api url", re.IGNORECASE),
    re.compile(r"模型不存在|模型未开通"),
)
_AUTH_PATTERNS = (
    re.compile(r"authentication[\s_-]*(?:error|failed)|unauthorized", re.IGNORECASE),
    re.compile(r"invalid[\s_-]*api[\s_-]*key|incorrect api key", re.IGNORECASE),
    re.compile(r"token_not_found_in_db|invalid_api_key", re.IGNORECASE),
    re.compile(r"鉴权失败|未授权|密钥无效|token无效"),
)
_PERMISSION_PATTERNS = (
    re.compile(r"permission[\s_-]*(?:denied|error)", re.IGNORECASE),
    re.compile(r"forbidden|access denied", re.IGNORECASE),
    re.compile(r"权限不足|无权访问|拒绝访问"),
)
_OVERLOADED_PATTERNS = (
    re.compile(r"overloaded|upstream overload", re.IGNORECASE),
    re.compile(r"service unavailable|temporarily unavailable", re.IGNORECASE),
    re.compile(r"server error|internal server error", re.IGNORECASE),
    re.compile(r"服务繁忙|服务不可用|模型繁忙|系统繁忙|过载"),
)
_BAD_REQUEST_PATTERNS = (
    re.compile(r"invalid_request_error|invalid request", re.IGNORECASE),
    re.compile(r"bad request|badrequesterror", re.IGNORECASE),
    re.compile(r"error code:\s*400\b", re.IGNORECASE),
)

_MODEL_HTTP_STATUS_CODES = frozenset({"401", "402", "403", "404", "413", "429"})
_MODEL_NOT_FOUND_PROVIDER_CODES = frozenset({
    "model_not_found",
    "model_not_enabled",
    "modelarts.81004",
    "modelarts.81009",
    "modelarts.81016",
})
_MODEL_AUTH_PROVIDER_CODES = frozenset({"authentication_error", "invalid_api_key", "invalid_api_key_error", "401"})
_MODEL_PERMISSION_PROVIDER_CODES = frozenset({"permission_denied", "permission_error", "forbidden"})
_MODEL_BAD_REQUEST_PROVIDER_CODES = frozenset({"invalid_request_error", "invalid_request", "bad_request"})
_MODEL_OVERLOADED_PROVIDER_CODES = frozenset({"overloaded_error", "api_error", "server_error", "service_unavailable"})


@dataclass
class ModelErrorFacts:
    """Provider facts collected from an exception and its cause chain."""

    status_code: Optional[int] = None
    provider_codes: list[str] = field(default_factory=list)
    provider_types: list[str] = field(default_factory=list)
    class_names: list[str] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    relogin_required: bool = False
    explicit_code: Optional[str] = None
    provider_failure: bool = False


def _add_unique(target: list[str], value: Any) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped not in target:
            target.append(stripped)


def _safe_str(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return ""


def _coerce_status(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if _HTTP_STATUS_MIN <= value <= _HTTP_STATUS_MAX else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            number = int(text)
            return number if _HTTP_STATUS_MIN <= number <= _HTTP_STATUS_MAX else None
    return None


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: Any = exc
    while current is not None and id(current) not in seen and len(chain) < _MAX_CHAIN_DEPTH:
        if not isinstance(current, BaseException):
            break
        seen.add(id(current))
        chain.append(current)
        next_exc = getattr(current, "__cause__", None)
        if next_exc is None:
            next_exc = getattr(current, "__context__", None)
        if next_exc is None:
            next_exc = getattr(current, "cause", None)
        current = next_exc if next_exc is not current else None
    return chain


def _collect_body(body: Any, facts: ModelErrorFacts, depth: int = 0) -> None:
    if body is None or depth > 3:
        return
    if isinstance(body, str):
        stripped = body.strip()
        if stripped and stripped[0] in "{[":
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                return
            _collect_body(parsed, facts, depth + 1)
        return
    if isinstance(body, Mapping):
        for key in ("error", "errors", "detail", "response"):
            nested = body.get(key)
            if isinstance(nested, (Mapping, list, tuple, str)):
                _collect_body(nested, facts, depth + 1)
        for key, bucket in (
            ("code", facts.provider_codes),
            ("error_code", facts.provider_codes),
            ("type", facts.provider_types),
            ("error_type", facts.provider_types),
        ):
            value = body.get(key)
            if isinstance(value, str):
                _add_unique(bucket, value)
        for key in ("message", "msg", "error_msg", "error_message"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                facts.texts.append(value)
        return
    if isinstance(body, (list, tuple)):
        for item in body:
            _collect_body(item, facts, depth + 1)


def _has_provider_facts(obj: BaseException) -> bool:
    if _coerce_status(getattr(obj, "status_code", None)) is not None:
        return True
    response = getattr(obj, "response", None)
    if response is not None and (
        _coerce_status(getattr(response, "status_code", None)) is not None
        or _coerce_status(getattr(response, "status", None)) is not None
    ):
        return True
    if getattr(obj, "body", None) is not None:
        return True
    for attr in ("code", "error_code", "type", "error_type"):
        value = getattr(obj, attr, None)
        if isinstance(value, str) and value.strip():
            return True
    return False


def _is_model_call_base_error(obj: BaseException) -> bool:
    if not isinstance(obj, BaseError):
        return False
    status_enum = getattr(obj, "status", None)
    return getattr(status_enum, "name", "") == StatusCode.MODEL_CALL_FAILED.name


def _collect_object_facts(obj: BaseException, facts: ModelErrorFacts) -> None:
    class_name = type(obj).__name__
    _add_unique(facts.class_names, class_name)
    if class_name.lower() in _PROVIDER_ERROR_CLASS_NAMES or _has_provider_facts(obj):
        facts.provider_failure = True
    if getattr(obj, "relogin_required", False) is True:
        facts.relogin_required = True

    status = _coerce_status(getattr(obj, "status_code", None))
    if status is None:
        status = _coerce_status(getattr(obj, "status", None))
    if status is None:
        response = getattr(obj, "response", None)
        if response is not None:
            status = _coerce_status(getattr(response, "status_code", None))
            if status is None:
                status = _coerce_status(getattr(response, "status", None))
    if status is not None and facts.status_code is None:
        facts.status_code = status

    for attr in ("code", "error_code", "type", "error_type"):
        value = getattr(obj, attr, None)
        if isinstance(value, str):
            if attr in ("code", "error_code"):
                _add_unique(facts.provider_codes, value)
            else:
                _add_unique(facts.provider_types, value)

    _collect_body(getattr(obj, "body", None), facts)

    text = _safe_str(obj)
    if text:
        facts.texts.append(text)
    for attr in ("message", "detail", "error_message"):
        value = getattr(obj, attr, None)
        if isinstance(value, str) and value.strip():
            facts.texts.append(value)

    if _is_model_call_base_error(obj):
        facts.provider_failure = True


def _explicit_details_code(details: Mapping) -> Optional[str]:
    for key in ("code", "error_code"):
        value = details.get(key)
        if isinstance(value, str) and value.strip().lower() not in _PLACEHOLDER_CODES:
            return value.strip()
    return None


def _parse_text_facts(facts: ModelErrorFacts) -> None:
    for text in facts.texts:
        for match in _PROVIDER_PREFIXED_CODE_PATTERN.findall(text):
            _add_unique(facts.provider_codes, match)
        for pattern in _QUOTED_CODE_PATTERNS:
            for match in pattern.findall(text):
                _add_unique(facts.provider_codes, match)
        if facts.status_code is None:
            match = _ERROR_CODE_STATUS_PATTERN.search(text)
            if match:
                facts.status_code = _coerce_status(match.group(1))
    if facts.status_code is None:
        for code in facts.provider_codes:
            if code in _MODEL_HTTP_STATUS_CODES:
                facts.status_code = _coerce_status(code)
                break


def _extract_facts(chain: list[BaseException]) -> ModelErrorFacts:
    facts = ModelErrorFacts()
    has_model_boundary = any(_is_model_call_base_error(obj) for obj in chain)
    for obj in chain:
        _collect_object_facts(obj, facts)
        # Keep collecting provider facts, but only model boundaries can supply
        # a code in a model chain. The first explicit or derived code wins.
        if has_model_boundary and (facts.explicit_code or not _is_model_call_base_error(obj)):
            continue
        details = getattr(obj, "details", None)
        if not isinstance(details, Mapping):
            continue
        code = _explicit_details_code(details)
        if code:
            facts.explicit_code = code
        elif not facts.explicit_code:
            stage = details.get("stage")
            if isinstance(stage, str) and stage in _TIMEOUT_STAGES:
                facts.explicit_code = f"llm_{stage}_timeout"
    _parse_text_facts(facts)
    return facts


def extract_model_error_facts(exc: BaseException) -> ModelErrorFacts:
    """Traverse an exception and its cause chain and collect provider failure facts."""
    if not isinstance(exc, BaseException):
        return ModelErrorFacts()
    return _extract_facts(_iter_exception_chain(exc))


def _matches_any(text: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(pattern.search(text) for pattern in patterns)


def classify_model_error_facts(facts: ModelErrorFacts) -> str:
    """Map extracted provider facts to one canonical model error code."""
    text = "\n".join(facts.texts).lower()
    codes = {code.strip().lower() for code in facts.provider_codes if code and code.strip()}
    types = {value.strip().lower() for value in facts.provider_types if value and value.strip()}
    class_names = {name.lower() for name in facts.class_names if name}
    status = facts.status_code

    if facts.relogin_required:
        return MODEL_RELOGIN_REQUIRED
    if all(marker in text for marker in _IMAGE_URL_UNSAFE_MARKERS):
        return IMAGE_URL_UNSAFE
    if "modelarts.81011" in codes or (
        status in (None, 400, 403) and _matches_any(text, _CONTENT_MODERATION_PATTERNS)
    ):
        return MODEL_CONTENT_BLOCKED
    if "apig.0308" in codes or _matches_any(text, _DAILY_QUOTA_PATTERNS):
        return MODEL_DAILY_QUOTA_EXHAUSTED
    balance_fact = (
        status == 402
        or "insufficient_quota" in codes
        or "insufficient_quota" in types
    )
    if balance_fact or _matches_any(text, _BALANCE_PATTERNS):
        return MODEL_BALANCE_INSUFFICIENT
    if _matches_any(text, _USAGE_QUOTA_PATTERNS):
        return MODEL_USAGE_QUOTA_EXHAUSTED
    rate_limit_fact = (
        "modelarts.81101" in codes
        or status == 429
        or "rate_limit_error" in types
        or "rate_limit_exceeded" in types
    )
    if rate_limit_fact or _matches_any(text, _RATE_LIMIT_PATTERNS):
        return MODEL_RATE_LIMITED
    if "modelarts.81001" in codes or _matches_any(text, _CONTEXT_LENGTH_PATTERNS):
        return MODEL_CONTEXT_LENGTH
    too_large_fact = (
        status == 413
        or "requesttoolargeerror" in class_names
        or "modelarts.81113" in codes
    )
    if too_large_fact or _matches_any(text, _REQUEST_TOO_LARGE_PATTERNS):
        return REQUEST_TOO_LARGE
    not_found_fact = status == 404 or bool(codes & _MODEL_NOT_FOUND_PROVIDER_CODES)
    if not_found_fact or _matches_any(text, _MODEL_NOT_FOUND_PATTERNS):
        return MODEL_NOT_FOUND
    auth_fact = (
        status == 401
        or "authentication_error" in types
        or "invalid_api_key" in types
        or bool(codes & _MODEL_AUTH_PROVIDER_CODES)
    )
    if auth_fact or _matches_any(text, _AUTH_PATTERNS):
        return MODEL_AUTH_FAILED
    permission_fact = (
        status == 403
        or "permission_error" in types
        or "forbidden" in types
        or bool(codes & _MODEL_PERMISSION_PROVIDER_CODES)
    )
    if permission_fact or _matches_any(text, _PERMISSION_PATTERNS):
        return MODEL_PERMISSION_DENIED
    if status is not None and status >= 500:
        return MODEL_UPSTREAM_UNAVAILABLE
    overloaded_fact = (
        "modelarts.81102" in codes
        or "overloadederror" in class_names
        or bool(codes & _MODEL_OVERLOADED_PROVIDER_CODES)
        or bool(types & _MODEL_OVERLOADED_PROVIDER_CODES)
    )
    if overloaded_fact or _matches_any(text, _OVERLOADED_PATTERNS):
        return MODEL_UPSTREAM_UNAVAILABLE
    if status is not None and 400 <= status < 500:
        return MODEL_BAD_REQUEST
    bad_request_fact = (
        bool(codes & _MODEL_BAD_REQUEST_PROVIDER_CODES)
        or bool(types & _MODEL_BAD_REQUEST_PROVIDER_CODES)
    )
    if bad_request_fact or _matches_any(text, _BAD_REQUEST_PATTERNS):
        return MODEL_BAD_REQUEST
    return MODEL_CALL_FAILED


def resolve_model_error_code(exc: BaseException) -> str:
    """Return the explicit ``details.code`` or the canonical code derived from facts."""
    facts = extract_model_error_facts(exc)
    if facts.explicit_code:
        return facts.explicit_code
    return classify_model_error_facts(facts)


def model_error_code_from_exception(exc: Optional[BaseException]) -> Optional[str]:
    """Return a canonical code only when the exception represents a model call failure.

    Generic agent failures (tool, storage, validation) return ``None`` so callers keep
    their existing fallback classification instead of labeling them as model errors.
    A raw HTTP client exception raised by a tool or memory provider is not a model
    failure unless the exception chain contains a model-call ``BaseError`` produced at
    the model boundary or carries a trusted model-call explicit code.
    """
    if not isinstance(exc, Exception):
        return None
    chain = _iter_exception_chain(exc)
    facts = _extract_facts(chain)
    model_origin = any(_is_model_call_base_error(obj) for obj in chain)
    if facts.explicit_code:
        if model_origin or facts.explicit_code in _GUARDRAIL_MODEL_EXPLICIT_CODES:
            return facts.explicit_code
        return None
    if not model_origin:
        return None
    return classify_model_error_facts(facts)


def annotate_model_error(exc: BaseException) -> BaseException:
    """Attach the canonical ``details.code`` to a model call exception.

    An explicit ``details.code`` (timeout stage, repeated output, guardrail codes) is
    never overwritten. Only provider failures are annotated or wrapped; local config,
    parsing and caller errors are returned unchanged so callers keep their original
    exception type.
    """
    if not isinstance(exc, Exception):
        return exc
    facts = extract_model_error_facts(exc)
    if facts.explicit_code or not facts.provider_failure:
        return exc
    code = classify_model_error_facts(facts)
    if not isinstance(exc, BaseError):
        return build_error(
            StatusCode.MODEL_CALL_FAILED,
            error_msg=_safe_str(exc) or type(exc).__name__,
            details={"code": code},
            cause=exc,
        )
    details = getattr(exc, "details", None)
    if isinstance(details, Mapping):
        updated = dict(details)
        updated["code"] = code
    elif details is None:
        updated = {"code": code}
    else:
        updated = {"code": code, "detail": details}
    exc.details = updated
    return exc
