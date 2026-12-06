# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Pipeline C: net_guard allow/deny only; miss uses defaults (allow)."""

from __future__ import annotations

import pytest

from openjiuwen.harness.security.core import PermissionEngine
from openjiuwen.harness.security.models import PermissionLevel
from openjiuwen.harness.security.permission_engine.netguard.net_guard import (
    NetGuardChecker,
    build_net_guard_checker,
    match_net_pattern,
)


def _checker(**kwargs: object) -> NetGuardChecker:
    section = {"enabled": True, "defaults": "allow", "urls": {}, **kwargs}
    checker = build_net_guard_checker({"net_guard": section})
    assert checker is not None
    return checker


def test_missing_section_does_not_build_checker() -> None:
    assert build_net_guard_checker({"enabled": True}) is None


def test_disabled_does_not_build_checker() -> None:
    assert build_net_guard_checker({"net_guard": {"enabled": False, "urls": {"localhost": "deny"}}}) is None


def test_non_fetch_tool_is_skipped() -> None:
    checker = _checker(urls={"localhost": "deny"})
    assert checker.evaluate("mcp_free_search", {"url": "http://localhost/"}) is None
    assert checker.evaluate("bash", {"command": "curl http://localhost/"}) is None


def test_miss_with_defaults_allow_does_not_lift() -> None:
    checker = _checker(defaults="allow", urls={"localhost": "deny"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://example.com/"}) is None


def test_miss_with_defaults_deny_denies() -> None:
    checker = _checker(defaults="deny", urls={})
    result = checker.evaluate("mcp_fetch_webpage", {"url": "https://example.com/"})
    assert result is not None
    assert result.permission == PermissionLevel.DENY
    assert "net_guard" in (result.matched_rule or "")


def test_invalid_defaults_ask_treated_as_allow() -> None:
    checker = _checker(defaults="ask", urls={})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://example.com/"}) is None


def test_hostname_deny_hits_link_local() -> None:
    checker = _checker(urls={"169.254.169.254": "deny"})
    result = checker.evaluate(
        "mcp_fetch_webpage",
        {"url": "http://169.254.169.254/latest/meta-data/"},
    )
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_hostname_glob_deny() -> None:
    checker = _checker(urls={"*.internal.example": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": "https://api.internal.example/v1"})
    assert result is not None
    assert result.permission == PermissionLevel.DENY
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://example.com/"}) is None


def test_localhost_and_loopback_ignore_default_port() -> None:
    checker = _checker(urls={"localhost": "deny", "127.0.0.1": "deny"})
    for url in ("http://localhost/", "http://localhost:80/", "http://127.0.0.1:443/health"):
        result = checker.evaluate("mcp_fetch_webpage", {"url": url})
        assert result is not None, url
        assert result.permission == PermissionLevel.DENY, url


def test_url_glob_and_prefix() -> None:
    checker = _checker(
        urls={
            "https://evil.example/admin*": "deny",
            "https://blocked.example/secret": "deny",
        }
    )
    glob_hit = checker.evaluate("mcp_fetch_webpage", {"url": "https://evil.example/admin/users"})
    assert glob_hit is not None
    assert glob_hit.permission == PermissionLevel.DENY
    prefix_hit = checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/secret/token"})
    assert prefix_hit is not None
    assert prefix_hit.permission == PermissionLevel.DENY
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/secretly"}) is not None
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/public"}) is None


def test_url_allow_requires_same_authority() -> None:
    checker = _checker(defaults="deny", urls={"https://example.com": "allow"})
    for url in ("https://example.com", "https://example.com/path"):
        assert checker.evaluate("mcp_fetch_webpage", {"url": url}) is None, url
    for url in (
        "https://example.com.evil.com/x",
        "https://example.com@evil.com/x",
        "https://example.com:8443/x",
    ):
        result = checker.evaluate("mcp_fetch_webpage", {"url": url})
        assert result is not None, url
        assert result.permission == PermissionLevel.DENY, url
        assert result.matched_rule == "net_guard:defaults", url

    slash_checker = _checker(defaults="deny", urls={"https://example.com/": "allow"})
    assert slash_checker.evaluate("mcp_fetch_webpage", {"url": "https://example.com/path"}) is None
    assert not match_net_pattern("https://[", "https://[")


def test_ask_url_entry_is_skipped() -> None:
    checker = _checker(defaults="allow", urls={"localhost": "ask"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "http://localhost/"}) is None


def test_missing_url_arg_uses_defaults() -> None:
    checker = _checker(defaults="deny", urls={"localhost": "allow"})
    result = checker.evaluate("mcp_fetch_webpage", {})
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_extracts_first_non_empty_url_alias_key() -> None:
    checker = _checker(urls={"evil.example": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"href": "https://evil.example/x", "url": ""})
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_fetch_aliases_match_canonical_name() -> None:
    checker = _checker(urls={"localhost": "deny"})
    for name in ("mcp_fetch_webpage", "fetch_webpage", "web_fetch_webpage"):
        result = checker.evaluate(name, {"url": "http://localhost/"})
        assert result is not None, name
        assert result.permission == PermissionLevel.DENY, name


@pytest.mark.asyncio
async def test_engine_allow_plus_net_deny_is_deny() -> None:
    engine = PermissionEngine(
        {
            "enabled": True,
            "tools": {"mcp_fetch_webpage": "allow"},
            "defaults": {"*": "allow"},
            "net_guard": {
                "enabled": True,
                "defaults": "allow",
                "urls": {"169.254.169.254": "deny"},
            },
        }
    )
    result = await engine.check_permission(
        "mcp_fetch_webpage",
        {"url": "http://169.254.169.254/latest/meta-data/"},
    )
    assert result.permission == PermissionLevel.DENY
    assert "net_guard" in (result.matched_rule or "")


@pytest.mark.asyncio
async def test_engine_url_allow_does_not_lift_default_deny_for_other_authority() -> None:
    engine = PermissionEngine(
        {
            "enabled": True,
            "tools": {"mcp_fetch_webpage": "allow"},
            "defaults": {"*": "allow"},
            "net_guard": {
                "enabled": True,
                "defaults": "deny",
                "urls": {"https://example.com": "allow"},
            },
        }
    )
    allowed = await engine.check_permission("mcp_fetch_webpage", {"url": "https://example.com/path"})
    denied = await engine.check_permission("mcp_fetch_webpage", {"url": "https://example.com.evil.com/x"})
    assert allowed.permission == PermissionLevel.ALLOW
    assert denied.permission == PermissionLevel.DENY
    assert "net_guard:defaults" in (denied.matched_rule or "")


@pytest.mark.asyncio
async def test_engine_ask_plus_net_allow_stays_ask() -> None:
    engine = PermissionEngine(
        {
            "enabled": True,
            "tools": {"mcp_fetch_webpage": "ask"},
            "net_guard": {
                "enabled": True,
                "defaults": "allow",
                "urls": {"localhost": "deny"},
            },
        }
    )
    result = await engine.check_permission(
        "mcp_fetch_webpage",
        {"url": "https://example.com/"},
    )
    assert result.permission == PermissionLevel.ASK


@pytest.mark.asyncio
async def test_engine_alias_web_fetch_webpage_matches_canonical() -> None:
    engine = PermissionEngine(
        {
            "enabled": True,
            "tools": {"mcp_fetch_webpage": "allow"},
            "defaults": {"*": "allow"},
            "net_guard": {
                "enabled": True,
                "defaults": "allow",
                "urls": {"localhost": "deny"},
            },
        }
    )
    canonical = await engine.check_permission("mcp_fetch_webpage", {"url": "http://localhost/"})
    alias = await engine.check_permission("web_fetch_webpage", {"url": "http://localhost/"})
    assert canonical.permission == PermissionLevel.DENY
    assert alias.permission == PermissionLevel.DENY


def test_rail_alias_maps_web_fetch_webpage() -> None:
    from openjiuwen.harness.rails.security.tool_security_rail import TOOL_NAME_ALIASES

    assert TOOL_NAME_ALIASES["web_fetch_webpage"] == "mcp_fetch_webpage"
    assert TOOL_NAME_ALIASES["fetch_webpage"] == "mcp_fetch_webpage"


@pytest.mark.parametrize(
    "url",
    [
        "https://EVIL.example/admin/users",
        "https://Evil.Example/admin/users",
        "HTTPS://evil.example/admin/users",
        "HtTpS://EvIl.ExAmPlE/admin/users",
    ],
)
def test_url_glob_deny_ignores_scheme_and_host_case(url: str) -> None:
    """A host is case-insensitive, so a URL deny must not be escaped by casing it."""
    checker = _checker(urls={"https://evil.example/admin*": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": url})
    assert result is not None, url
    assert result.permission == PermissionLevel.DENY, url
    assert result.matched_rule == "net_guard:url:https://evil.example/admin*", url


@pytest.mark.parametrize(
    "url",
    [
        "https://BLOCKED.example/secret/token",
        "https://Blocked.Example/secret/token",
        "HTTPS://blocked.example/secret/token",
    ],
)
def test_url_prefix_deny_ignores_scheme_and_host_case(url: str) -> None:
    """The prefix branch has its own comparison and must fold case the same way."""
    checker = _checker(urls={"https://blocked.example/secret": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": url})
    assert result is not None, url
    assert result.permission == PermissionLevel.DENY, url


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/SECRET",
        "https://example.com/Secret",
    ],
)
def test_url_rule_keeps_path_case_sensitive(url: str) -> None:
    """Paths stay case-sensitive: folding case must be limited to scheme and host."""
    checker = _checker(urls={"https://example.com/secret": "deny"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": url}) is None, url


def test_url_allow_and_deny_agree_on_case_insensitive_hosts() -> None:
    """An allow for one casing must not become a deny for another."""
    checker = _checker(defaults="deny", urls={"https://example.com": "allow"})
    for url in ("https://example.com/path", "https://EXAMPLE.COM/path", "HTTPS://example.com/path"):
        assert checker.evaluate("mcp_fetch_webpage", {"url": url}) is None, url
    for url in ("https://example.com.evil.com/x", "https://example.com@evil.com/x"):
        result = checker.evaluate("mcp_fetch_webpage", {"url": url})
        assert result is not None and result.permission == PermissionLevel.DENY, url


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com./secret",
        "https://EXAMPLE.com./secret",
    ],
)
def test_url_rule_matches_host_with_a_trailing_root_dot(url: str) -> None:
    """``example.com.`` resolves to ``example.com``; the host rule already strips the dot."""
    checker = _checker(urls={"https://example.com/*": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": url})
    assert result is not None, url
    assert result.permission == PermissionLevel.DENY, url

    prefix = _checker(urls={"https://example.com/secret": "deny"})
    assert prefix.evaluate("mcp_fetch_webpage", {"url": "https://example.com./secret/tok"}) is not None


@pytest.mark.parametrize(
    "pattern",
    [
        "http*://EVIL.example/*",
        "http*://Evil.Example/*",
        "*://evil.example/*",
    ],
)
def test_wildcard_scheme_rule_folds_the_rule_side_too(pattern: str) -> None:
    """A rule with a wildcard scheme has no parseable scheme, so it must fold by hand.

    Folding only the URL would leave the rule's own casing intact and lose a
    deny that matched before the fold existed.
    """
    checker = _checker(urls={pattern: "deny"})
    for url in ("https://EVIL.example/admin", "https://evil.example/admin", "http://EVIL.example/admin"):
        result = checker.evaluate("mcp_fetch_webpage", {"url": url})
        assert result is not None, (pattern, url)
        assert result.permission == PermissionLevel.DENY, (pattern, url)
        assert result.matched_rule == f"net_guard:url:{pattern}", (pattern, url)


@pytest.mark.parametrize(
    "url",
    [
        # Dot segments.
        "https://blocked.example/./secret/token",
        "https://blocked.example/x/../secret/token",
        "https://blocked.example/a/b/../../secret/token",
        # Percent-encoded unreserved characters.
        "https://blocked.example/%73ecret/token",
        "https://blocked.example/secret/%74oken",
        # Repeated slashes.
        "https://blocked.example//secret/token",
        "https://blocked.example/secret//token",
    ],
)
def test_path_equivalents_cannot_escape_a_deny(url: str) -> None:
    """Equivalent spellings of a path must reach the same deny rule.

    ``/./secret``, ``/x/../secret``, ``/%73ecret`` and ``//secret`` address the
    same resource as ``/secret`` on a conforming server. Matching the raw text
    let a caller keep the deny rule and still receive the resource.
    """
    checker = _checker(urls={"https://blocked.example/secret": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": url})
    assert result is not None, url
    assert result.permission == PermissionLevel.DENY, url


@pytest.mark.parametrize(
    ("pattern", "url"),
    [
        ("http://blocked.example/secret", "http://blocked.example:80/secret/token"),
        ("https://blocked.example/secret", "https://blocked.example:443/secret/token"),
        ("https://blocked.example/secret", "HTTPS://BLOCKED.example:443/secret/token"),
    ],
)
def test_explicit_default_port_cannot_escape_a_deny(pattern: str, url: str) -> None:
    checker = _checker(urls={pattern: "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": url})
    assert result is not None, url
    assert result.permission == PermissionLevel.DENY, url


def test_normalized_deny_also_protects_glob_rules() -> None:
    checker = _checker(urls={"https://blocked.example/admin*": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/x/../admin/users"})
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_empty_query_wildcard_is_not_lost_during_canonicalization() -> None:
    """A trailing ``?`` in a rule is a one-character wildcard, not a query.

    Rebuilding the URL drops an empty query delimiter, which would turn
    ``https://good.example/admin?`` into a prefix rule and let an allow rule
    match ``/adminXYZ/secret``.
    """
    checker = _checker(defaults="deny", urls={"https://good.example/admin?": "allow"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://good.example/adminX"}) is None
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://good.example/admin/"}) is None

    for url in ("https://good.example/admin", "https://good.example/adminXYZ/secret"):
        result = checker.evaluate("mcp_fetch_webpage", {"url": url})
        assert result is not None, url
        assert result.permission == PermissionLevel.DENY, url
        assert result.matched_rule == "net_guard:defaults", url

    deny = _checker(urls={"https://blocked.example/admin?": "deny"})
    hit = deny.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/adminX"})
    assert hit is not None
    assert hit.permission == PermissionLevel.DENY
    assert deny.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/adminXYZ"}) is None


def test_repeated_slash_does_not_widen_an_allow_rule() -> None:
    """``//`` is folded for deny rules but not for allow rules.

    Not every server treats ``/admin//secret`` as ``/admin/secret``. Folding
    it into an allow rule could grant a path the server keeps distinct, so an
    allow rule must match only the spelling it names; the request then falls
    through to ``defaults: deny``.
    """
    checker = _checker(defaults="deny", urls={"https://blocked.example/admin/secret": "allow"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/admin/secret"}) is None

    result = checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/admin//secret"})
    assert result is not None
    assert result.permission == PermissionLevel.DENY
    assert result.matched_rule == "net_guard:defaults"


def test_repeated_slash_still_cannot_escape_a_deny() -> None:
    checker = _checker(urls={"https://blocked.example/admin/secret": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/admin//secret"})
    assert result is not None
    assert result.permission == PermissionLevel.DENY
    assert result.matched_rule.startswith("net_guard:url:")


def test_query_percent_encoding_cannot_escape_a_deny() -> None:
    """``%64`` is ``d``, so both spellings name the same query."""
    checker = _checker(urls={"https://blocked.example/api?op=delete": "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/api?op=%64elete"})
    assert result is not None
    assert result.permission == PermissionLevel.DENY


def test_query_does_not_decode_reserved_characters() -> None:
    """Only unreserved characters are decoded; ``%2B`` keeps its meaning."""
    checker = _checker(urls={"https://blocked.example/api?x=a+b": "deny"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/api?x=a%2Bb"}) is None


@pytest.mark.parametrize(
    ("pattern", "url"),
    [
        ("https://blocked.example/a/", "https://blocked.example/a/."),
        ("https://blocked.example/a/", "https://blocked.example/a/b/.."),
        ("https://blocked.example/a/", "https://blocked.example/a/%2e"),
        ("https://blocked.example/a/*", "https://blocked.example/a/."),
        ("https://blocked.example/a/*", "https://blocked.example/a/b/.."),
    ],
)
def test_trailing_dot_segment_keeps_the_directory_slash(pattern: str, url: str) -> None:
    """``/a/.`` and ``/a/b/..`` resolve to ``/a/``, not ``/a``.

    ``posixpath.normpath`` drops the trailing slash of a resolved directory,
    which would make these two spellings miss a rule written as ``/a/`` or
    ``/a/*`` even though the server serves ``/a/``.
    """
    checker = _checker(urls={pattern: "deny"})
    result = checker.evaluate("mcp_fetch_webpage", {"url": url})
    assert result is not None, (pattern, url)
    assert result.permission == PermissionLevel.DENY, (pattern, url)


def test_normalization_does_not_match_a_different_encoded_separator() -> None:
    """``%2F`` is not an unreserved character and must keep its meaning.

    Decoding it would turn a single path segment into two and could make a
    rule match a URL whose server sees a different path.
    """
    checker = _checker(urls={"https://blocked.example/a/secret": "deny"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/a%2Fsecret"}) is None
    checker = _checker(urls={"https://blocked.example/secret": "deny"})
    assert checker.evaluate("mcp_fetch_webpage", {"url": "https://blocked.example/%2Fsecret"}) is None
