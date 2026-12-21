# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""User-level settings, provider-name utilities, and OpenAI-compatible connection rules.

These helpers are shared between the CLI layer and direct SDK usage.
Keeping them in ``core`` lets non-CLI code (programmatic SDK use,
tests, notebooks) read/write ``~/.openjiuwen/settings.json`` and
normalise provider names without importing from ``harness.cli``.

The connection helpers hold the rules that the OpenAI-compatible model
clients (Chat Completions and Responses) must apply identically: when no
``Authorization`` header is sent, how a connection is identified for client
caching, and how request-level headers are merged.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional

from openjiuwen.core.common.logging import llm_logger as logger
from openjiuwen.core.foundation.llm.headers_helper import merge_request_headers
from openjiuwen.core.foundation.llm.schema.config import LLMAuthMode, ModelClientConfig
from openjiuwen.core.foundation.llm.utils.openai_urls import normalize_openai_base_url
from openjiuwen.extensions.external_provider.openai_auth.openai_account_auth import OPENAI_ACCOUNT_PROVIDER

#: Default path for the user-level settings file.
SETTINGS_PATH: Path = Path.home() / ".openjiuwen" / "settings.json"

#: OpenRouter app-attribution headers. They are dropped from request-level
#: headers; the client config's ``custom_headers`` may still set them.
OPENROUTER_ATTRIBUTION_HEADER_KEYS = frozenset({
    "http-referer",
    "x-openrouter-title",
    "x-openrouter-categories",
})


class SettingsJsonError(ValueError):
    """Raised when an existing settings file cannot be safely merged."""


def normalize_provider(provider: str) -> str:
    """Return the canonical provider name for *provider*.

    Strips surrounding whitespace and maps common aliases
    (``openai-account``, ``openai_account``, etc.) to the
    registered ``ProviderType`` string.

    Args:
        provider: Raw provider string from CLI / env / settings.

    Returns:
        Canonical provider name (e.g. ``"OpenAIAccount"``).
    """
    normalized = str(provider or "").strip()
    if normalized.lower().replace("-", "").replace("_", "") == "openaiaccount":
        return OPENAI_ACCOUNT_PROVIDER
    return normalized


def is_openai_account_provider(provider: str) -> bool:
    """Return ``True`` if *provider* resolves to ``OpenAIAccount``."""
    return normalize_provider(provider) == OPENAI_ACCOUNT_PROVIDER


def should_omit_authorization(model_client_config: ModelClientConfig) -> bool:
    """Whether OpenAI-compatible requests go out without an ``Authorization`` header.

    True for ``auth_mode="none"``, and for ``auth_mode="custom_headers"`` when
    no API key is set.
    """
    auth_mode = getattr(model_client_config, "auth_mode", LLMAuthMode.ApiKey.value)
    if auth_mode in (LLMAuthMode.NoneAuth, LLMAuthMode.NoneAuth.value):
        return True
    if auth_mode in (LLMAuthMode.CustomHeaders, LLMAuthMode.CustomHeaders.value):
        return not str(getattr(model_client_config, "api_key", "") or "").strip()
    return False


def openai_connection_key(model_client_config: ModelClientConfig) -> tuple:
    """Connection identity of an OpenAI-compatible endpoint, used to bucket and reuse cached clients.

    Includes ``api_key``/``api_base`` so different tenants never share a
    client. ``api_base`` already determines the proxy, so proxy is not part
    of the key.
    """
    cfg = model_client_config
    # Omit-auth is encoded as a None api_key slot so it stays distinct from
    # a literal "EMPTY" key, without adding auth_mode/omit as extra fields.
    return (
        None if should_omit_authorization(cfg) else cfg.api_key,
        normalize_openai_base_url(cfg.api_base),
        cfg.verify_ssl,
        cfg.ssl_cert,
    )


def merge_openai_request_headers(
    base_headers: Optional[Mapping[str, Any]],
    request_headers: Optional[Mapping[str, Any]],
) -> dict[str, str]:
    """Merge request-level headers onto prebuilt config-level headers (request wins).

    OpenRouter attribution headers are dropped from the request-level headers.
    """
    filtered_request_headers = request_headers
    if request_headers:
        filtered_request_headers = {
            key: value
            for key, value in request_headers.items()
            if key.lower() not in OPENROUTER_ATTRIBUTION_HEADER_KEYS
        }
    return merge_request_headers(base_headers, filtered_request_headers)


def load_settings_json(path: Optional[Path] = None, *, strict: bool = False) -> dict[str, Any]:
    """Load settings from ``~/.openjiuwen/settings.json``.

    Args:
        path: Override for the settings file path (useful in tests).
        strict: Raise :class:`SettingsJsonError` for unreadable or invalid
            existing files instead of falling back to an empty dict.

    Returns:
        Parsed dict, or ``{}`` on missing / invalid file.
        Never raises by default, except when ``strict=True``.
    """
    p = path or SETTINGS_PATH
    try:
        return _read_settings_json(p)
    except FileNotFoundError:
        return {}
    except SettingsJsonError as exc:
        if strict:
            raise
        logger.warning("Failed to load settings from %s; falling back to empty settings: %s", p, exc)
        return {}


def save_settings_json(
    data: dict[str, Any],
    path: Optional[Path] = None,
) -> Path:
    """Save settings to ``~/.openjiuwen/settings.json``.

    Merges *data* into the existing file (new keys override).

    Args:
        data: Key-value pairs to write.
        path: Override for the settings file path.

    Returns:
        The resolved file path.
    """
    p = path or SETTINGS_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = _read_settings_json(p)
    except FileNotFoundError:
        existing = {}
    existing.update(data)
    _atomic_write_text(p, json.dumps(existing, indent=2, ensure_ascii=False) + "\n")
    return p


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically replace *path* with UTF-8 *text*."""
    temp_path: Optional[Path] = None
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as temp_file:
        temp_path = Path(temp_file.name)
        temp_file.write(text)
        temp_file.flush()
        os.fsync(temp_file.fileno())

    try:
        os.replace(temp_path, path)
    except OSError:
        temp_path.unlink(missing_ok=True)
        raise


def _read_settings_json(path: Path) -> dict[str, Any]:
    """Read an existing settings file, raising when it cannot be merged safely."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise SettingsJsonError(str(exc)) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SettingsJsonError(str(exc)) from exc
    if not isinstance(data, dict):
        raise SettingsJsonError("settings JSON root must be an object")
    return data
