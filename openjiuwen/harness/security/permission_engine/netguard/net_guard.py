# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Fetch-tool network policy (Pipeline C). ``allow`` / ``deny`` only; no ASK."""

from __future__ import annotations

import logging
import re
from typing import Any, Mapping
from urllib.parse import urlparse, urlsplit, urlunsplit

from openjiuwen.harness.security.permission_engine.models import PermissionLevel, PermissionResult
from openjiuwen.harness.security.permission_engine.toolguard.pattern_matchers import match_wildcard

logger = logging.getLogger(__name__)

_FETCH_TOOLS = frozenset({"mcp_fetch_webpage", "fetch_webpage", "web_fetch_webpage"})
_URL_ARG_KEYS = ("url", "uri", "href", "webpage", "page_url", "target_url")
_VALID_ACTIONS = frozenset({"allow", "deny"})
# URL glob may include query/fragment characters that command wildcards reject.
_URL_WILDCARD_CHARS = r"[-a-zA-Z0-9._/:?#&=%+~@,;\[\]']"


def _parse_action(value: Any) -> str | None:
    raw: Any = value
    if isinstance(value, dict):
        raw = value.get("action") if value.get("action") is not None else value.get("fetch")
    if not isinstance(raw, str) or not raw.strip():
        return None
    action = raw.strip().lower()
    return action if action in _VALID_ACTIONS else None


def extract_fetch_url(tool_args: Mapping[str, Any] | None) -> str | None:
    if not isinstance(tool_args, Mapping):
        return None
    for key in _URL_ARG_KEYS:
        raw = tool_args.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().replace("\\", "/")
    return None


def _hostname(url: str) -> str | None:
    text = url.strip()
    if not text:
        return None
    candidate = text if "://" in text else f"http://{text}"
    try:
        parsed = urlparse(candidate)
    except Exception:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    return host or None


def _match_url_glob(value: str, pattern: str) -> bool:
    if not value or not pattern:
        return False
    val = value.replace("\\", "/")
    pat = pattern.replace("\\", "/")
    to_escape = set(".+^${}()|[]\\")
    escaped = "".join("\\" + c if c in to_escape else c for c in pat)
    escaped = escaped.replace("?", _URL_WILDCARD_CHARS)
    escaped = escaped.replace("*", _URL_WILDCARD_CHARS + "*")
    try:
        return bool(re.fullmatch(escaped, val))
    except re.error:
        return False


def _fold_authority(authority: str) -> str:
    """Lowercase the host of an authority and drop a trailing root dot.

    ``example.com.`` and ``example.com`` resolve to the same host, which is why
    ``_hostname()`` strips the trailing dot; folding only the case here would
    leave the two spellings unequal. Userinfo keeps its case, and the port is
    left untouched.
    """
    userinfo, at, hostport = authority.rpartition("@")
    prefix = f"{userinfo}@" if at else ""
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1:
            return authority
        host_end = end + 1
        host, rest = hostport[:host_end], hostport[host_end:]
    else:
        host, colon, port = hostport.partition(":")
        rest = f"{colon}{port}"
    return f"{prefix}{host.lower().rstrip('.')}{rest}"


def _fold_scheme_and_host(url: str) -> str:
    """Lowercase the scheme and authority of a URL, as far as it carries them.

    Hosts are case-insensitive, so ``https://EXAMPLE.com/x`` and
    ``https://example.com/x`` reach the same server. Matching them verbatim
    would let the casing of a deny rule's host be escaped by writing the URL in
    another case; the host branch below already lowercases for the same reason.

    The split is done on ``://`` rather than through ``urlsplit()``. A rule such
    as ``http*://example.com/*`` has a wildcard where the scheme belongs, so
    ``urlsplit()`` reports no scheme for it and a ``urlsplit()``-based fold
    would leave the rule unfolded while folding the URL, which is exactly the
    asymmetry that loses a deny.

    Path, query and fragment keep their case. Servers treat those as
    case-sensitive, and folding them would change which URLs a rule matches.
    """
    head, separator, rest = url.partition("://")
    if not separator or not head or not rest:
        return url
    cut = len(rest)
    for marker in ("/", "?", "#"):
        index = rest.find(marker)
        if index != -1:
            cut = min(cut, index)
    authority, tail = rest[:cut], rest[cut:]
    return f"{head.lower()}://{_fold_authority(authority)}{tail}"


_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.\-]*")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _decode_unreserved(text: str) -> str:
    """Decode percent-escapes that stand for unreserved characters.

    ``/secret`` and ``/%73ecret`` address the same resource on a conforming
    server, so leaving ``%73`` encoded would let a request slip past a rule
    written with the literal ``s``. Only unreserved characters are decoded;
    anything else (notably ``%2F``) is left alone so the escape keeps its
    meaning.
    """

    def _replace(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else match.group(0)

    return re.sub(r"%([0-9A-Fa-f]{2})", _replace, text)


def _remove_dot_segments(path: str) -> str:
    """Remove ``.`` / ``..`` segments per RFC 3986 section 5.2.4.

    The algorithm preserves empty segments, so ``/a//b`` stays as written;
    whether repeated slashes are equivalent to a single one is decided by the
    caller afterwards.
    """
    output = ""
    while path:
        if path.startswith("../"):
            path = path[3:]
        elif path.startswith("./"):
            path = path[2:]
        elif path.startswith("/./"):
            path = "/" + path[3:]
        elif path == "/.":
            path = "/"
        elif path.startswith("/../"):
            path = "/" + path[4:]
            cut = output.rfind("/")
            output = output[:cut] if cut >= 0 else ""
        elif path == "/..":
            path = "/"
            cut = output.rfind("/")
            output = output[:cut] if cut >= 0 else ""
        elif path in (".", ".."):
            path = ""
        else:
            end = path.find("/", 1) if path.startswith("/") else path.find("/")
            if end == -1:
                end = len(path)
            output += path[:end]
            path = path[end:]
    return output


def _normalize_path(path: str, collapse_repeated_slashes: bool = True) -> str:
    """Normalize a URL path before comparing it with a rule.

    Dot segments and unreserved percent-escapes never change which resource a
    path names, so both sides are always normalized. Repeated slashes are a
    different case: most servers fold ``//`` into ``/``, but not all do. Deny
    matching therefore folds them (matching more spellings only tightens the
    policy), while allow matching leaves them alone so a rule cannot grant a
    path the server keeps distinct.
    """
    if not path:
        return path
    decoded = _decode_unreserved(path)
    normalized = _remove_dot_segments(decoded)
    if collapse_repeated_slashes:
        normalized = re.sub(r"/{2,}", "/", normalized)
    return normalized


def _canonicalize_url(url: str, collapse_repeated_slashes: bool = True) -> str:
    """Normalize the parts of a URL that do not change which resource it names.

    The equivalent spellings below must reach the same rule:

    * ``/./secret`` and ``/x/../secret`` (dot segments)
    * ``/%73ecret`` and ``?op=%64elete`` (percent-encoded unreserved characters)
    * ``https://host:443/...`` (explicit default port)
    * ``//secret`` only when ``collapse_repeated_slashes`` says the caller
      treats repeated slashes as equivalent

    A rule with a wildcard where the scheme belongs (``http*://...``) cannot
    be parsed, so it is returned unchanged; the caller folds its authority by
    hand. A URL that cannot be parsed is likewise returned unchanged and then
    matched verbatim, which keeps the previous fail-closed behaviour.
    """
    text = url.strip()
    if "://" not in text:
        return text
    head = text.split("://", 1)[0].lower()
    if _SCHEME_RE.fullmatch(head) is None:
        return text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower().rstrip(".")
        if not host:
            return text
        port = parts.port
    except ValueError:
        return text
    userinfo, at, _ = parts.netloc.rpartition("@")
    prefix = f"{userinfo}@" if at else ""
    host_text = f"[{host}]" if ":" in host else host
    port_text = ""
    if port is not None and port != _DEFAULT_PORTS.get(head):
        port_text = f":{port}"
    rebuilt = urlunsplit(
        (
            head,
            f"{prefix}{host_text}{port_text}",
            _normalize_path(parts.path, collapse_repeated_slashes),
            _decode_unreserved(parts.query),
            parts.fragment,
        )
    )
    # ``urlunsplit()`` cannot tell an empty query from no query, so a rule
    # ending in ``?`` loses its single-character wildcard and falls back to a
    # prefix match. Put the delimiter back when the original carried it.
    if not parts.query and "?" in text.split("#", 1)[0]:
        fragment_at = rebuilt.find("#")
        rebuilt = f"{rebuilt[:fragment_at]}?{rebuilt[fragment_at:]}" if fragment_at != -1 else f"{rebuilt}?"
    return rebuilt


def _canonicalize_rule(pattern: str, collapse_repeated_slashes: bool = True) -> str:
    """Canonicalize a URL rule when its scheme is literal.

    A rule keeps its wildcards: ``urlsplit()`` preserves them in the path and
    query, while the scheme test above rejects patterns such as
    ``http*://example.com/*`` that cannot be parsed. Path normalization is
    still useful for a rule spelled ``https://host/./secret``.
    """
    return _canonicalize_url(pattern, collapse_repeated_slashes)


def match_net_pattern(pattern: str, url: str, *, collapse_repeated_slashes: bool = True) -> bool:
    """Match a fetch URL against a net_guard rule.

    ``collapse_repeated_slashes`` controls whether ``//`` is treated as ``/``.
    Deny rules want that equivalence; allow rules do not, because the target
    server may keep the two paths distinct.
    """
    pat = str(pattern or "").strip().replace("\\", "/")
    normalized = str(url or "").strip().replace("\\", "/")
    if not pat or not normalized:
        return False
    if "://" in pat:
        pat = _canonicalize_rule(_fold_scheme_and_host(pat), collapse_repeated_slashes)
        normalized = _canonicalize_url(_fold_scheme_and_host(normalized), collapse_repeated_slashes)
        if "*" in pat or "?" in pat:
            return _match_url_glob(normalized, pat)
        if not normalized.startswith(pat):
            return False
        try:
            return urlparse(normalized).netloc == urlparse(pat).netloc
        except ValueError:
            return False
    host = _hostname(normalized)
    if not host:
        return False
    return match_wildcard(host, pat.lower())


class NetGuardChecker:
    """Network deny/allow for fetch tools. ALLOW does not lift Pipeline A."""

    def __init__(self, section: Mapping[str, Any]):
        self._enabled = bool(section.get("enabled"))
        defaults = _parse_action(section.get("defaults"))
        self._defaults = defaults or "allow"
        urls = section.get("urls")
        compiled: dict[str, str] = {}
        if isinstance(urls, Mapping):
            for pattern, value in urls.items():
                if not isinstance(pattern, str) or not pattern.strip():
                    continue
                action = _parse_action(value)
                if action is None:
                    continue
                compiled[pattern.strip()] = action
        self._urls = compiled

    @property
    def enabled(self) -> bool:
        return self._enabled

    def evaluate(
        self,
        tool_name: str,
        tool_args: Mapping[str, Any],
    ) -> PermissionResult | None:
        if not self._enabled:
            return None
        if str(tool_name or "").strip() not in _FETCH_TOOLS:
            return None
        url = extract_fetch_url(tool_args)
        hits: list[tuple[str, str]] = []
        if url:
            for pattern, action in self._urls.items():
                # Folding ``//`` tightens a deny match but widens an allow
                # match, so only deny rules treat repeated slashes as ``/``.
                if match_net_pattern(pattern, url, collapse_repeated_slashes=action == "deny"):
                    hits.append((pattern, action))
        if hits:
            if any(action == "deny" for _pattern, action in hits):
                pattern = next(p for p, action in hits if action == "deny")
                return PermissionResult(
                    permission=PermissionLevel.DENY,
                    matched_rule=f"net_guard:url:{pattern}",
                    reason=f"net_guard denied: {pattern}",
                )
            return None
        if self._defaults == "deny":
            return PermissionResult(
                permission=PermissionLevel.DENY,
                matched_rule="net_guard:defaults",
                reason="net_guard denied: defaults",
            )
        return None


def build_net_guard_checker(
    permissions: Mapping[str, Any] | None,
) -> NetGuardChecker | None:
    perms = permissions if isinstance(permissions, Mapping) else {}
    section = perms.get("net_guard")
    if not isinstance(section, Mapping) or not section.get("enabled"):
        return None
    return NetGuardChecker(section)


__all__ = [
    "NetGuardChecker",
    "build_net_guard_checker",
    "extract_fetch_url",
    "match_net_pattern",
]
