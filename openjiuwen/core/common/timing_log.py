# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Opt-in UTC event timestamps for latency analysis."""

import os
from datetime import datetime, timezone
from enum import Enum
from urllib.parse import quote

from openjiuwen.core.common.logging import LazyLogger, LogManager

logger = LazyLogger(lambda: LogManager.get_logger("openjiuwen.timing"))


def emit_timing(event: str, *, request_id: str | None = None, ctx=None, **fields: object) -> None:
    """Log only the identifiers and measurements supplied at the call site."""
    try:
        if os.getenv("PERF_TIMING_LOGS_ENABLED", "").strip().lower() not in ("true", "1", "yes"):
            return
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        # Before invoke hooks run, a pooled task may still carry an earlier request ID.
        if ctx is not None:
            run = getattr(ctx.inputs, "run_context", None) or getattr(ctx, "extra", {}).get("run_context")
            request_id = getattr(run, "extra", {}).get("request_id") or request_id
            if event.startswith(("model_round_", "before_model_call_", "llm_", "tool_execute_", "memory_")):
                fields["turn"] = getattr(ctx.inputs, "react_iteration", None)
        if not request_id:
            try:
                from openjiuwen.extensions.observability.span_context import get_current_request_id

                request_id = get_current_request_id()
            except ImportError:
                pass
        values = {"event": event, "request_id": request_id or "-", "timestamp": timestamp, **fields}
        message = " ".join(
            f"{key}={quote(str(value.value if isinstance(value, Enum) else value), safe=':./+-')}"
            for key, value in values.items() if value is not None and value != ""
        )
        logger.info("[TIMING-V2] %s", message)
    except Exception:
        # Observability must never interrupt the operation being measured.
        pass
