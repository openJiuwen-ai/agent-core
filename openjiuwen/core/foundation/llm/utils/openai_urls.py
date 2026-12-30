# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Address rules for OpenAI-style APIs, shared by Chat Completions and Responses mode."""

from __future__ import annotations

from typing import Optional
from urllib.parse import urlparse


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


# GLM's Responses API has a base of its own, not under the Chat Completions base ``/api/paas/v4``.
_GLM_RESPONSES_BASE_BY_HOST = {
    "open.bigmodel.cn": "https://open.bigmodel.cn/api/v1",
    "api.z.ai": "https://api.z.ai/api/v1",
}


def glm_responses_base_for(api_base: Optional[str]) -> Optional[str]:
    """GLM's Responses base, when ``api_base`` is one of GLM's Chat Completions bases; otherwise None.

    Zhipu's and Z.ai's Chat bases (``https://open.bigmodel.cn/api/paas/v4``,
    ``https://api.z.ai/api/paas/v4`` and the coding plan's ``/api/coding/paas/v4``) don't
    serve the Responses API, which lives at ``/api/v1`` on the same host.
    """
    parsed = urlparse(normalize_openai_base_url(api_base))
    responses_base = _GLM_RESPONSES_BASE_BY_HOST.get(parsed.hostname or "")
    if responses_base and "/paas/" in f"{parsed.path}/":
        return responses_base
    return None


def is_openai_api_host(api_base: Optional[str]) -> bool:
    """Whether ``api_base`` points at OpenAI's own API.

    That is ``api.openai.com`` or one of its regional hosts, such as ``eu.api.openai.com``.
    A look-alike such as ``api.openai.com.example`` does not count.
    """
    host = urlparse(str(api_base or "").strip()).hostname
    return bool(host) and (host == "api.openai.com" or host.endswith(".api.openai.com"))
