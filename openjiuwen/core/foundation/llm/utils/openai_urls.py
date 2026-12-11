# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Address rules for OpenAI-style APIs, shared by Chat Completions and Responses mode."""

from __future__ import annotations

from typing import Optional


def normalize_openai_base_url(api_base: Optional[str]) -> str:
    """Return an OpenAI SDK base_url without inventing a ``/v1`` suffix.

    Caller-provided ``api_base`` is passed through after trimming whitespace
    and a trailing slash. If the value is a full chat-completions URL, strip
    that path so the SDK (or affinity HTTP client) can append endpoint paths.
    """
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        return base
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")].rstrip("/")
    return base

