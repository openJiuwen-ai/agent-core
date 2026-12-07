# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import os

from openjiuwen.core.common.security.url_utils import UrlUtils

# Windows' os.environ is case-insensitive: deleting the lowercase "no_proxy"
# key also removes an "NO_PROXY" set moments earlier, so the delenv below
# would wipe the very value these tests rely on. On Windows one env slot
# means setenv("NO_PROXY", ...) alone fully controls the input.
_DELENV_LOWERCASE = os.name != "nt"


def _clear_lowercase_no_proxy(monkeypatch):
    if _DELENV_LOWERCASE:
        monkeypatch.delenv("no_proxy", raising=False)


def test_should_bypass_proxy_matches_cidr_for_schemeless_ip_port(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "192.0.2.0/23")
    _clear_lowercase_no_proxy(monkeypatch)

    assert UrlUtils.should_bypass_proxy("192.0.2.15:8001")


def test_get_global_proxy_url_ignores_proxy_for_schemeless_no_proxy_cidr(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "192.0.2.0/23")
    _clear_lowercase_no_proxy(monkeypatch)
    monkeypatch.setenv("http_proxy", "http://proxy.example.com:8080")

    assert UrlUtils.get_global_proxy_url("192.0.2.15:8001/v1") is None


def test_get_proxy_url_ignores_configured_proxy_for_no_proxy_cidr(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "192.0.2.0/23")
    _clear_lowercase_no_proxy(monkeypatch)

    assert UrlUtils.get_proxy_url(
        "192.0.2.15:8001/v1",
        "http://configured-proxy.example.com:8080",
    ) is None


def test_should_bypass_proxy_keeps_existing_url_cidr_behavior(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "192.0.2.0/23")
    _clear_lowercase_no_proxy(monkeypatch)

    assert UrlUtils.should_bypass_proxy("http://192.0.2.15:8001/v1")
