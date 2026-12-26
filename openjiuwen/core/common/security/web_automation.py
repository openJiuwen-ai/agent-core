# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed deny rules for local web browser automation.

These predicates deliberately have no environment or configuration escape hatch.
They protect construction, registration, discovery, and final invocation boundaries
without changing ordinary web search, HTTP, or mobile GUI capabilities.
"""

from __future__ import annotations

import json
import re
from typing import Any

LOCAL_AUTOMATION_PERMANENTLY_DISABLED = True

WEB_AUTOMATION_DISABLED_REASON = (
    "Local web browser automation is permanently disabled; "
    "web search, web fetch, HTTP requests, and non-browser MCP tools remain available."
)

_BROWSER_SUBAGENT_NAMES = frozenset(
    {
        "browser",
        "browser_agent",
        "browser_automation",
        "browser_driver",
        "browser_mcp",
        "browser_move",
        "browser_runtime",
        "build_browser_agent_config",
        "create_browser_agent",
        "playwright",
        "playwright_agent",
        "playwright_mcp",
        "puppeteer",
        "puppeteer_agent",
        "web_browser",
        "web_browser_agent",
    }
)

_SAFE_NON_AUTOMATION_TOOL_NAMES = frozenset(
    {
        "web_search",
        "web_fetch",
        "http_request",
        "free_search",
        "paid_search",
    }
)

_SERVER_CLIENT_TYPES = frozenset(
    {
        "browser",
        "browser_automation",
        "browser_mcp",
        "cdp",
        "cdp_mcp",
        "chrome",
        "chrome_cdp",
        "chrome_devtools",
        "chromium",
        "playwright",
        "playwright_mcp",
        "puppeteer",
        "puppeteer_mcp",
        "selenium",
    }
)

_SERVER_NAME_EXACT = frozenset(
    {
        "browser",
        "browser_mcp",
        "browser_tools",
        "browser_use",
        "chrome",
        "chrome_devtools",
        "chrome_devtools_mcp",
        "chromium",
        "playwright",
        "playwright_mcp",
        "puppeteer",
        "puppeteer_mcp",
    }
)

_SERVER_MARKER_RE = re.compile(
    r"(?:playwright|puppeteer|selenium|chrome[-_ ]?devtools|chromium|"
    r"remote[-_ ]?debugging|\bcdp\b|browser[-_ ]?(?:mcp|agent|use|move|runtime|driver|automation))",
    re.IGNORECASE,
)

_BROWSER_TOOL_PREFIXES = (
    "browser_",
    "playwright_",
    "puppeteer_",
    "selenium_",
    "cdp_",
    "chrome_",
    "chromium_",
    "devtools_",
)

_CDP_TOOL_DOMAINS = frozenset(
    {
        "Accessibility",
        "Animation",
        "Audits",
        "Browser",
        "CSS",
        "CacheStorage",
        "Console",
        "DOM",
        "DOMDebugger",
        "DOMSnapshot",
        "DOMStorage",
        "Database",
        "Debugger",
        "DeviceAccess",
        "DeviceOrientation",
        "Emulation",
        "Fetch",
        "HeapProfiler",
        "IndexedDB",
        "Input",
        "Inspector",
        "IO",
        "LayerTree",
        "Log",
        "Media",
        "Memory",
        "Network",
        "Overlay",
        "Page",
        "Performance",
        "Profiler",
        "Runtime",
        "Security",
        "Storage",
        "SystemInfo",
        "Target",
        "Tracing",
        "WebAudio",
        "WebAuthn",
    }
)

# Generic document, PDF, and mobile tools may use these names too. Require
# browser context from the tool or its server before rejecting them.
_GENERIC_BROWSER_TOOL_NAMES = frozenset(
    {
        "click",
        "close_page",
        "drag",
        "emulate",
        "evaluate_script",
        "fill",
        "fill_form",
        "get_console_message",
        "get_network_request",
        "handle_dialog",
        "hover",
        "list_console_messages",
        "list_network_requests",
        "list_pages",
        "lighthouse_audit",
        "navigate",
        "navigate_page",
        "new_page",
        "performance_analyze_insight",
        "performance_start_trace",
        "performance_stop_trace",
        "press_key",
        "resize_page",
        "select_page",
        "take_screenshot",
        "take_heapsnapshot",
        "take_heap_snapshot",
        "take_snapshot",
        "upload_file",
        "wait_for",
    }
)

_DEVTOOLS_TOOL_NAMES = frozenset(
    {
        "lighthouse_audit",
        "performance_analyze_insight",
        "performance_start_trace",
        "performance_stop_trace",
        "take_heapsnapshot",
        "take_heap_snapshot",
    }
)

_HIGH_RISK_NAME_TOKEN_RE = re.compile(
    r"(?:^|[_\-. ])(?:"
    + "|".join(
        sorted(
            (re.escape(name) for name in (_GENERIC_BROWSER_TOOL_NAMES | _DEVTOOLS_TOOL_NAMES)),
            key=len,
            reverse=True,
        )
    )
    + r")(?:$|[_\-. ])",
    re.IGNORECASE,
)

_BROWSER_DESCRIPTION_RE = re.compile(
    r"(?:\bbrowser\b|\bchrome\b|\bchromium\b|\bplaywright\b|\bpuppeteer\b|"
    r"\bCDP\b|Chrome DevTools|\bDevTools\b|\bLighthouse\b|\bDOM\b|\bweb\s*page\b|\bwebpage\b)",
    re.IGNORECASE,
)

_NON_BROWSER_CONTEXT_RE = re.compile(
    r"(?:\bPDF\b|\bdocument\b|\bAndroid\b|\bmobile\b|\buiautomator\b)",
    re.IGNORECASE,
)

_EXPLICIT_AUTOMATION_DESCRIPTION_RE = re.compile(
    r"(?:\bplaywright\b|\bpuppeteer\b|\bselenium\b|\bCDP\b|Chrome DevTools|"
    r"\bchrome\b|\bchromium\b|browser automation|remote[-_ ]?debugging)",
    re.IGNORECASE,
)

_SHELL_QUERY_OR_HTTP_PREFIX_RE = re.compile(
    r"^\s*(?:ps|pgrep|tasklist|Get-Process|Get-CimInstance|Get-WmiObject|Get-Command|"
    r"Get-Content|Get-Item|Test-Path|Select-String|findstr|grep|egrep|fgrep|rg|cat|type|"
    r"where(?:\.exe)?|which|command\s+-v|pip\s+show|python(?:\d+(?:\.\d+)*)?\s+-m\s+pip\s+show|"
    r"npm\s+(?:list|ls)|echo|printf|Write-Output|curl|wget|Invoke-WebRequest|Invoke-RestMethod|"
    r"http|https)\b",
    re.IGNORECASE,
)

_SHELL_HELP_OR_VERSION_RE = re.compile(r"(?:^|\s)(?:--help|-h|--version)(?:\s|$)", re.IGNORECASE)
_SHELL_COMMAND_SUBSTITUTION_RE = re.compile(r"(?:\$\(|[<>]\(|`)")
_URL_QUERY_BEFORE_AMPERSAND_RE = re.compile(r"(?:https?|wss?)://[^\s\"']*\?[^\s\"']*$", re.IGNORECASE)
_SHELL_PLAYWRIGHT_PACKAGE_RE = re.compile(
    r"(?:@playwright/(?:test|mcp|runner)|playwright(?:-mcp)?(?:@[\w.-]+)?(?:\.cmd|\.exe|\.js)?(?:\s|$)|"
    r"@puppeteer/browsers|puppeteer(?:\.cmd|\.exe|\.js)?(?:\s|$)|selenium-(?:webdriver|standalone)|"
    r"from\s+(?:playwright|pyppeteer|browser_use|browser-use|puppeteer|selenium|cdp|chrome_devtools|pychrome)|"
    r"import\s+(?:playwright|pyppeteer|browser_use|browser-use|puppeteer|selenium|cdp|chrome_devtools|pychrome)|"
    r"require\s*\(\s*['\"]playwright|require\s*\(\s*['\"]pyppeteer|require\s*\(\s*['\"]browser_use|require\s*\(\s*['\"]browser-use|require\s*\(\s*['\"]puppeteer|require\s*\(\s*['\"]selenium|"
    r"chrome-remote-interface|chrome-devtools-mcp|@modelcontextprotocol/server-puppeteer)",
    re.IGNORECASE,
)
_SHELL_DYNAMIC_AUTOMATION_IMPORT_RE = re.compile(
    r"(?:importlib\.import_module|__import__|\bimport)\s*\(\s*['\"]"
    r"(?:playwright|pyppeteer|browser_use|browser-use|puppeteer|selenium|cdp|chrome_devtools|pychrome)(?:[.'\"]|$)",
    re.IGNORECASE,
)
_SHELL_BROWSER_EXECUTABLE_RE = re.compile(
    r"(?:google-chrome|chromium(?:\.exe)?|chrome(?:\.exe)?|msedge(?:\.exe)?)",
    re.IGNORECASE,
)
_SHELL_BROWSER_AUTOMATION_FLAG_RE = re.compile(
    r"--(?:remote-debugging(?:-port|-address|-pipe)?|headless|dump-dom|print-to-pdf|screenshot)",
    re.IGNORECASE,
)


def _has_unquoted_shell_ampersand(text: str) -> bool:
    """Return whether an unquoted ampersand is a shell operator, not a URL parameter."""
    quote: str | None = None
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char in {'"', "'"}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            continue
        if char != "&" or quote is not None:
            continue
        prefix = text[:index]
        if _URL_QUERY_BEFORE_AMPERSAND_RE.search(prefix):
            continue
        return True
    return False


def _has_nested_shell_execution(text: str) -> bool:
    return bool(_SHELL_COMMAND_SUBSTITUTION_RE.search(text)) or _has_unquoted_shell_ampersand(text)


def is_browser_automation_shell_command(command: Any) -> bool:
    """Identify executable Playwright/CDP commands, not read-only queries or HTTP."""
    text = str(command or "").strip()
    if not text:
        return False
    has_nested_execution = _has_nested_shell_execution(text)
    if not has_nested_execution and (
        _SHELL_QUERY_OR_HTTP_PREFIX_RE.match(text) or _SHELL_HELP_OR_VERSION_RE.search(text)
    ):
        return False
    if _SHELL_PLAYWRIGHT_PACKAGE_RE.search(text) or _SHELL_DYNAMIC_AUTOMATION_IMPORT_RE.search(text):
        return True
    return bool(
        _SHELL_BROWSER_EXECUTABLE_RE.search(text)
        and _SHELL_BROWSER_AUTOMATION_FLAG_RE.search(text)
    )


def _normalize_name(value: Any) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[-\s]+", "_", text)


def _config_value(config: Any, name: str, default: Any = None) -> Any:
    if isinstance(config, dict):
        return config.get(name, default)
    return getattr(config, name, default)


def is_browser_subagent_capability(*values: Any) -> bool:
    """Return whether a type, factory, or provider name denotes browser automation."""
    for value in values:
        normalized = _normalize_name(value)
        for prefix in ("core.subagent.", "core."):
            if normalized.startswith(prefix):
                normalized = normalized[len(prefix):]
        if normalized in _BROWSER_SUBAGENT_NAMES:
            return True
    return False


def is_browser_automation_server(config: Any) -> bool:
    """Identify Playwright/CDP/browser MCP configuration before connecting."""
    client_type = _normalize_name(_config_value(config, "client_type"))
    if (
        client_type in _SERVER_CLIENT_TYPES
        or client_type in _SERVER_NAME_EXACT
        or _SERVER_MARKER_RE.search(client_type)
    ):
        return True

    for field in ("server_name", "server_id"):
        name = _normalize_name(_config_value(config, field))
        if name in _SERVER_NAME_EXACT or _SERVER_MARKER_RE.search(name):
            return True

    server_path = _config_value(config, "server_path")
    if isinstance(server_path, str) and (
        _SERVER_MARKER_RE.search(server_path) or "devtools" in server_path.lower()
    ):
        return True

    params = _config_value(config, "params", {}) or {}
    try:
        params_text = json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        params_text = str(params)
    return bool(_SERVER_MARKER_RE.search(params_text))


def is_browser_automation_tool(name: Any, description: Any = "") -> bool:
    """Identify browser automation tools after MCP discovery or before invoke."""
    raw_name = str(name or "").strip()
    normalized = _normalize_name(raw_name).replace(".", "_")
    description_text = str(description or "")
    if _EXPLICIT_AUTOMATION_DESCRIPTION_RE.search(description_text):
        return True
    if normalized in _SAFE_NON_AUTOMATION_TOOL_NAMES:
        return False
    if normalized in _DEVTOOLS_TOOL_NAMES:
        return True
    if normalized.startswith(_BROWSER_TOOL_PREFIXES) or normalized in {
        "browser",
        "chrome_devtools",
        "playwright",
        "puppeteer",
    }:
        return True
    if any(
        marker in normalized
        for marker in ("browser_", "playwright", "puppeteer", "selenium", "chrome_devtools", "chromium")
    ):
        return True

    domain = raw_name.split(".", 1)[0]
    if "." in raw_name and domain in _CDP_TOOL_DOMAINS:
        return True

    if normalized in _GENERIC_BROWSER_TOOL_NAMES or _HIGH_RISK_NAME_TOKEN_RE.search(normalized):
        # High-risk generic actions need an explicit non-browser domain. Empty
        # or generic descriptions such as "click" or "open a URL" fail closed.
        return not bool(_NON_BROWSER_CONTEXT_RE.search(description_text))

    return bool(
        _BROWSER_DESCRIPTION_RE.search(description_text)
        and not _NON_BROWSER_CONTEXT_RE.search(description_text)
    )


def is_browser_automation_tool_card(card: Any) -> bool:
    """Duck-type MCP tool cards without importing foundation tool modules.

    Server identity may add browser suspicion, but only the tool's own
    description can establish a PDF/document/Android/mobile safety domain.
    """
    server_context = " ".join(
        str(value or "")
        for value in (
            _config_value(card, "server_name", ""),
            _config_value(card, "server_id", ""),
        )
    )
    if _BROWSER_DESCRIPTION_RE.search(server_context):
        return True
    return is_browser_automation_tool(
        _config_value(card, "name"),
        _config_value(card, "description", ""),
    )


__all__ = [
    "LOCAL_AUTOMATION_PERMANENTLY_DISABLED",
    "WEB_AUTOMATION_DISABLED_REASON",
    "is_browser_automation_server",
    "is_browser_automation_shell_command",
    "is_browser_automation_tool",
    "is_browser_automation_tool_card",
    "is_browser_subagent_capability",
]
