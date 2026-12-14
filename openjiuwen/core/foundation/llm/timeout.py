# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Timeout metadata shared by model calls, task failures and retry policies."""

from typing import Any


FIRST_CHUNK = "first_chunk"
IDLE_CHUNK = "idle_chunk"
REQUEST = "request"
STREAM_TIMEOUT_STAGES = (FIRST_CHUNK, IDLE_CHUNK)
TIMEOUT_STAGES = (*STREAM_TIMEOUT_STAGES, REQUEST)


def get_timeout_details(exc: BaseException) -> dict[str, Any] | None:
    """Only propagate model timeout details on task failure frames."""
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and details.get("stage") in TIMEOUT_STAGES:
        return details
    return None


def first_chunk_deadline_reached(details: Any) -> bool:
    """Leave the existing retry policy in place unless a full first-frame wait is confirmed."""
    if not isinstance(details, dict) or details.get("stage") != FIRST_CHUNK or details.get("chunk_count") != 0:
        return False
    elapsed = details.get("elapsed_seconds")
    timeout = details.get("timeout_seconds")
    if not isinstance(elapsed, (int, float)) or not isinstance(timeout, (int, float)):
        return False
    return elapsed >= timeout
