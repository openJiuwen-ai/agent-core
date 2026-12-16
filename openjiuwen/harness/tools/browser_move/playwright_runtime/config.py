# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime configuration helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from openjiuwen.core.foundation.tool import McpServerConfig

from .browser_capabilities import (
    CORE_BROWSER_CAPABILITY_NAME,
    DEFAULT_BROWSER_CAPABILITIES,
    POLICY_ONLY_BROWSER_CAPABILITY_NAMES,
)
from ..utils.env import (
    DEFAULT_BROWSER_TIMEOUT_S,
    DEFAULT_GUARDRAIL_MAX_FAILURES,
    DEFAULT_GUARDRAIL_MAX_STEPS,
    DEFAULT_GUARDRAIL_RETRY_ONCE,
    DEFAULT_MODEL_NAME,  # noqa: F401  (re-exported for main.py / mcp_server / tests)
    DEFAULT_PLAYWRIGHT_MCP_ARGS,
    DEFAULT_PLAYWRIGHT_MCP_COMMAND,
    MISSING_API_KEY_MESSAGE,  # noqa: F401  (re-exported for main.py / mcp_server)
    first_non_empty_env,
    is_truthy_env,
    load_repo_dotenv,  # noqa: F401  (re-exported for main.py / mcp_server)
    parse_command_args,
    resolve_bool_env,
    resolve_browser_timeout_s,
    resolve_int_env,
    resolve_model_name,
    resolve_model_settings,
)


_playwright_mcp_capability_names: list[str] = []
for capability_spec in DEFAULT_BROWSER_CAPABILITIES:
    if capability_spec.name == CORE_BROWSER_CAPABILITY_NAME:
        continue
    if capability_spec.name in POLICY_ONLY_BROWSER_CAPABILITY_NAMES:
        continue
    _playwright_mcp_capability_names.append(capability_spec.name)
PLAYWRIGHT_MCP_CAPABILITY_NAMES = tuple(_playwright_mcp_capability_names)

# Internal MCP config param selecting the per-client retry policy (never passed
# to child processes or written to os.environ).
BROWSER_MCP_RETRY_POLICY_PARAM = "_browser_retry_policy"

_EXTERNAL_CONFLICTING_ENV_KEYS = frozenset(
    {
        "BROWSER_DRIVER",
        "PLAYWRIGHT_MCP_EXTENSION",
        "PLAYWRIGHT_MCP_EXTENSION_TOKEN",
        "PLAYWRIGHT_MCP_CDP_ENDPOINT",
        "PLAYWRIGHT_CDP_URL",
        "PLAYWRIGHT_MCP_CDP_HEADERS",
        "PLAYWRIGHT_CDP_HEADERS",
        "PLAYWRIGHT_MCP_CDP_TIMEOUT",
        "PLAYWRIGHT_CDP_TIMEOUT_MS",
        "PLAYWRIGHT_MCP_DEVICE",
        "PLAYWRIGHT_MCP_STORAGE_STATE",
        "PLAYWRIGHT_MCP_SECRETS",
        "PLAYWRIGHT_MCP_BROWSER",
        "PLAYWRIGHT_MCP_USER_DATA_DIR",
        "PLAYWRIGHT_MCP_CONFIG",
        "PLAYWRIGHT_MCP_HEADLESS",
        "PLAYWRIGHT_MCP_ISOLATED",
        "PLAYWRIGHT_MCP_PROXY_SERVER",
        "PLAYWRIGHT_MCP_PROXY_BYPASS",
        "PLAYWRIGHT_MCP_EXECUTABLE_PATH",
        "PLAYWRIGHT_MCP_USER_AGENT",
    }
)
_EXTERNAL_CONFLICTING_VALUE_FLAGS = frozenset(
    {
        "--cdp-endpoint",
        "--cdp-header",
        "--cdp-timeout",
        "--config",
        "--user-data-dir",
        "--storage-state",
        "--secrets",
        "--browser",
        "--device",
        "--proxy-server",
        "--proxy-bypass",
        "--executable-path",
        "--user-agent",
    }
)
_EXTERNAL_CONFLICTING_BOOL_FLAGS = frozenset(
    {
        "--extension",
        "--headless",
        "--isolated",
    }
)


@dataclass
class BrowserRunGuardrails:
    max_steps: int = DEFAULT_GUARDRAIL_MAX_STEPS
    max_failures: int = DEFAULT_GUARDRAIL_MAX_FAILURES
    timeout_s: int = DEFAULT_BROWSER_TIMEOUT_S
    retry_once: bool = True
    resume_on_max_iterations: bool = False


@dataclass(frozen=True)
class BrowserInstanceConfig:
    """Per-instance browser identity, used to isolate one browser per agent.

    All fields default to empty/0, which reproduces the legacy process-global
    (env-driven) behavior. When ``key`` is non-empty the browser is isolated:
    the Playwright MCP ``server_id`` is suffixed with the key and the managed
    profile / port / user-data-dir are derived from it instead of shared env.
    Agents sharing the same ``key`` intentionally share one browser.
    """

    key: str = ""
    driver_mode: str = ""  # "", "managed", "remote", "extension"; "" -> env/default
    managed_port: int = 0  # 0 -> auto-allocate (keyed) or env/default (legacy)
    user_data_dir: str = ""  # "" -> derived from key under mcp_cwd/.browser-profiles
    profile_name: str = ""  # "" -> key, then env BROWSER_PROFILE_NAME
    cdp_url: str = ""  # remote mode: explicit CDP endpoint
    browser_binary: str = ""  # optional Chrome path override
    resource_provider: str = ""  # external runtime resource provider name ("" -> local driver)
    scope_namespace: str = ""  # tenant/workspace namespace prefix ("" for single-tenant)
    owner_scope: str = ""  # root ownership key (optional at prewarm, required at runtime)

    def sanitized_key(self) -> str:
        """Return the key reduced to id-safe characters (``[A-Za-z0-9_-]``)."""
        return re.sub(r"[^A-Za-z0-9_-]+", "-", (self.key or "").strip()).strip("-")


def derive_scoped_mcp_ids(slot_key: str, *, revision: int = 0) -> tuple[str, str, str]:
    """Derive deterministic, fixed-length ``(short_key, server_id, server_name)``.

    Length-prefixing ``slot_key`` avoids delimiter collisions even when the slot
    key itself contains ``#``. Both ``server_id`` and ``server_name`` are scoped
    so concurrent slots or rebuilt revisions never collide in ``ToolMgr``.
    """
    normalized_slot = str(slot_key or "").strip()
    if not normalized_slot:
        raise ValueError("slot_key must be non-empty when deriving scoped MCP IDs")
    raw = f"{len(normalized_slot)}:{normalized_slot}#{int(revision)}".encode("utf-8")
    short_key = "s" + hashlib.sha256(raw).hexdigest()[:16]
    server_id = f"playwright_official_stdio__{short_key}"
    server_name = f"playwright-official-{short_key}"
    return short_key, server_id, server_name


def _strip_conflicting_connection_args(args: Iterable[str]) -> list[str]:
    """Drop connection/profile CLI flags that conflict with external leases."""
    arg_list = list(args)
    cleaned: list[str] = []
    index = 0
    while index < len(arg_list):
        arg = str(arg_list[index])
        if arg in _EXTERNAL_CONFLICTING_VALUE_FLAGS:
            if index + 1 < len(arg_list) and not str(arg_list[index + 1]).startswith("--"):
                index += 2
            else:
                index += 1
            continue
        if any(arg.startswith(f"{flag}=") for flag in _EXTERNAL_CONFLICTING_VALUE_FLAGS):
            index += 1
            continue
        if arg in _EXTERNAL_CONFLICTING_BOOL_FLAGS or any(
            arg.startswith(f"{flag}=") for flag in _EXTERNAL_CONFLICTING_BOOL_FLAGS
        ):
            index += 1
            continue
        cleaned.append(arg)
        index += 1
    return cleaned


def sanitize_external_mcp_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of MCP ``params`` stripped of conflicting local env/args."""
    cleaned = dict(params or {})
    if "args" in cleaned and cleaned["args"] is not None:
        cleaned["args"] = _strip_conflicting_connection_args(cleaned["args"])
    raw_env = cleaned.get("env")
    if isinstance(raw_env, dict):
        filtered_env = {
            str(k): str(v)
            for k, v in raw_env.items()
            if str(k) not in _EXTERNAL_CONFLICTING_ENV_KEYS
        }
        if filtered_env:
            cleaned["env"] = filtered_env
        else:
            cleaned.pop("env", None)
    return cleaned


@dataclass(frozen=True)
class RuntimeSettings:
    provider: str
    api_key: str
    api_base: str
    model_name: str
    mcp_cfg: McpServerConfig
    guardrails: BrowserRunGuardrails
    instance: Optional[BrowserInstanceConfig] = None


def resolve_playwright_mcp_cwd() -> str:
    """Resolve MCP working directory with relocatable defaults."""
    configured = (
        (os.getenv("PLAYWRIGHT_RUNTIME_MCP_CWD") or "").strip()
        or (os.getenv("BROWSER_RUNTIME_MCP_CWD") or "").strip()
        or (os.getenv("PLAYWRIGHT_RUNTIME_WORKDIR") or "").strip()
        or (os.getenv("BROWSER_RUNTIME_WORKDIR") or "").strip()
    )
    if configured:
        return str(Path(configured).expanduser().resolve())
    return str(Path.cwd().expanduser().resolve())


def _ensure_capabilities(
    args: list[str],
    required_capabilities: Iterable[str],
) -> list[str]:
    """Return Playwright MCP args with the specified capabilities enabled."""
    normalized_args: list[str] = []
    capabilities: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--caps":
            if index + 1 < len(args) and not args[index + 1].startswith("--"):
                capabilities.extend(args[index + 1].split(","))
                index += 2
                continue
        elif arg.startswith("--caps="):
            capabilities.extend(arg.removeprefix("--caps=").split(","))
            index += 1
            continue
        normalized_args.append(arg)
        index += 1

    capabilities = list(dict.fromkeys(capability.strip() for capability in capabilities if capability.strip()))
    for capability in required_capabilities:
        if capability not in capabilities:
            capabilities.append(capability)
    normalized_args.append(f"--caps={','.join(capabilities)}")
    return normalized_args


def build_browser_guardrails() -> BrowserRunGuardrails:
    return BrowserRunGuardrails(
        max_steps=resolve_int_env(
            "BROWSER_GUARDRAIL_MAX_STEPS",
            default=DEFAULT_GUARDRAIL_MAX_STEPS,
            minimum=1,
        ),
        max_failures=resolve_int_env(
            "BROWSER_GUARDRAIL_MAX_FAILURES",
            default=DEFAULT_GUARDRAIL_MAX_FAILURES,
            minimum=0,
        ),
        timeout_s=resolve_browser_timeout_s(),
        retry_once=resolve_bool_env(
            "BROWSER_GUARDRAIL_RETRY_ONCE",
            default=DEFAULT_GUARDRAIL_RETRY_ONCE,
        ),
        resume_on_max_iterations=resolve_bool_env(
            "BROWSER_GUARDRAIL_RESUME_ON_MAX_ITERATIONS",
            default=False,
        ),
    )


def resolve_mcp_command(command: Any, cwd: Any = None) -> tuple[str, bool]:
    """Resolve an MCP launcher command against ``cwd`` when explicitly relative.

    Returns ``(resolved_command, is_path_like)``. Bare command names (such as
    ``npx``) stay unchanged with ``is_path_like=False`` for standard ``PATH``
    lookup.
    """
    cmd = str(command or "").strip() or DEFAULT_PLAYWRIGHT_MCP_COMMAND
    if os.path.isabs(cmd):
        return cmd, True
    has_sep = os.sep in cmd or (bool(os.altsep) and os.altsep in cmd)
    if not has_sep:
        return cmd, False
    cwd_str = str(cwd or "").strip()
    if cwd_str:
        return os.path.normpath(os.path.join(cwd_str, cmd)), True
    return cmd, True


def build_playwright_mcp_config(
    instance: Optional[BrowserInstanceConfig] = None,
    required_capability: Optional[list[str]] = None,
) -> McpServerConfig:
    command = (
        os.getenv("PLAYWRIGHT_MCP_COMMAND", DEFAULT_PLAYWRIGHT_MCP_COMMAND).strip() or DEFAULT_PLAYWRIGHT_MCP_COMMAND
    )
    capabilities_to_enable = (
        *PLAYWRIGHT_MCP_CAPABILITY_NAMES,
        *(required_capability or ()),
    )
    args = _ensure_capabilities(
        parse_command_args(os.getenv("PLAYWRIGHT_MCP_ARGS", DEFAULT_PLAYWRIGHT_MCP_ARGS)),
        capabilities_to_enable,
    )
    cwd = resolve_playwright_mcp_cwd()
    uses_external_provider = bool(instance is not None and (instance.resource_provider or "").strip())
    timeout_s = resolve_int_env(
        "PLAYWRIGHT_MCP_TIMEOUT_S",
        "BROWSER_TIMEOUT_S",
        default=DEFAULT_BROWSER_TIMEOUT_S,
        minimum=1,
    )

    env_map: Dict[str, str] = {}
    for key in (
        "PLAYWRIGHT_BROWSERS_PATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
    ):
        value = os.getenv(key)
        if value:
            env_map[key] = value

    extra_env_json = (os.getenv("PLAYWRIGHT_MCP_ENV_JSON") or "").strip()
    if extra_env_json:
        try:
            extra = json.loads(extra_env_json)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    env_map[str(k)] = str(v)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid PLAYWRIGHT_MCP_ENV_JSON: {exc}") from exc

    if uses_external_provider:
        args = _strip_conflicting_connection_args(args)
        env_map = {k: v for k, v in env_map.items() if k not in _EXTERNAL_CONFLICTING_ENV_KEYS}
    else:
        driver_mode = (os.getenv("BROWSER_DRIVER") or "").strip().lower()
        extension_mode = driver_mode == "extension" or is_truthy_env(os.getenv("PLAYWRIGHT_MCP_EXTENSION") or "")
        if extension_mode:
            env_map["PLAYWRIGHT_MCP_EXTENSION"] = "true"
            extension_token = first_non_empty_env("PLAYWRIGHT_MCP_EXTENSION_TOKEN")
            if extension_token:
                env_map["PLAYWRIGHT_MCP_EXTENSION_TOKEN"] = extension_token
            if "--extension" not in args:
                args.append("--extension")
        else:
            # CDP support for official Playwright MCP server. An explicit per-instance
            # cdp_url (remote mode) wins over the shared env endpoint.
            instance_cdp = instance.cdp_url.strip() if instance and instance.cdp_url else ""
            cdp_endpoint = instance_cdp or first_non_empty_env("PLAYWRIGHT_MCP_CDP_ENDPOINT", "PLAYWRIGHT_CDP_URL")
            cdp_headers = first_non_empty_env("PLAYWRIGHT_MCP_CDP_HEADERS", "PLAYWRIGHT_CDP_HEADERS")
            cdp_timeout = first_non_empty_env("PLAYWRIGHT_MCP_CDP_TIMEOUT", "PLAYWRIGHT_CDP_TIMEOUT_MS")
            browser_name = first_non_empty_env("PLAYWRIGHT_MCP_BROWSER")
            device_name = first_non_empty_env("PLAYWRIGHT_MCP_DEVICE")

            if cdp_endpoint:
                if device_name:
                    raise ValueError("PLAYWRIGHT_MCP_DEVICE is not supported with CDP endpoint mode.")
                env_map["PLAYWRIGHT_MCP_CDP_ENDPOINT"] = cdp_endpoint
                if not browser_name:
                    # CDP mode is Chromium-only.
                    env_map["PLAYWRIGHT_MCP_BROWSER"] = "chrome"
            if cdp_headers:
                env_map["PLAYWRIGHT_MCP_CDP_HEADERS"] = cdp_headers
            if cdp_timeout:
                env_map["PLAYWRIGHT_MCP_CDP_TIMEOUT"] = cdp_timeout

    params: Dict[str, Any] = {
        "command": command,
        "args": args,
        "cwd": cwd,
    }
    if timeout_s > 0:
        params["timeout_s"] = timeout_s
    if env_map:
        params["env"] = env_map

    # Isolate the MCP registration per browser identity. External providers use
    # hashed (slot_key, revision) IDs; legacy drivers keep sanitized_key suffix.
    server_id = "playwright_official_stdio"
    server_name = "playwright-official"
    if uses_external_provider and instance is not None:
        raw_slot = (instance.key or "").strip()
        if raw_slot:
            _, server_id, server_name = derive_scoped_mcp_ids(raw_slot, revision=0)
    else:
        instance_key = instance.sanitized_key() if instance else ""
        if instance_key:
            server_id = f"{server_id}__{instance_key}"
            server_name = f"{server_name}-{instance_key}"

    return McpServerConfig(
        server_id=server_id,
        server_name=server_name,
        server_path="stdio://playwright",
        client_type="stdio",
        params=params,
    )


def build_runtime_settings(instance: Optional[BrowserInstanceConfig] = None) -> RuntimeSettings:
    provider, api_key, api_base = resolve_model_settings()
    return RuntimeSettings(
        provider=provider,
        api_key=api_key,
        api_base=api_base,
        model_name=resolve_model_name(),
        mcp_cfg=build_playwright_mcp_config(instance),
        guardrails=build_browser_guardrails(),
        instance=instance,
    )
