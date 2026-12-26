# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import os

import pytest

from openjiuwen.core.common.security.windows_dpapi import (
    DPAPIContextMismatchError,
    DPAPIProtectionError,
    DPAPIUnavailableError,
    protect_data,
    unprotect_data,
)


@pytest.mark.skipif(os.name != "nt", reason="real Windows DPAPI test")
def test_windows_dpapi_round_trip_context_and_optional_entropy():
    plaintext = b"checkpoint plaintext\x00with binary"
    protected = protect_data(
        plaintext,
        context="openjiuwen tests",
        optional_entropy=b"record context",
    )

    assert protected != plaintext
    assert plaintext not in protected
    assert unprotect_data(
        protected,
        context="openjiuwen tests",
        optional_entropy=b"record context",
    ) == plaintext

    with pytest.raises(DPAPIContextMismatchError):
        unprotect_data(protected, context="different", optional_entropy=b"record context")
    with pytest.raises(DPAPIProtectionError):
        unprotect_data(protected, context="openjiuwen tests", optional_entropy=b"different")


@pytest.mark.skipif(os.name != "nt", reason="real Windows DPAPI test")
def test_windows_dpapi_supports_empty_bytes_and_rejects_tampering():
    for context in (None, ""):
        protected = protect_data(b"", context=context)
        assert unprotect_data(protected, context=context) == b""

    protected_without_description = protect_data(b"no description")
    assert unprotect_data(protected_without_description) == b"no description"
    with pytest.raises(DPAPIContextMismatchError):
        unprotect_data(protect_data(b"described", context="required"))

    tampered = bytearray(protect_data(b"authenticated", context="tamper"))
    tampered[-1] ^= 1
    with pytest.raises(DPAPIProtectionError):
        unprotect_data(bytes(tampered), context="tamper")


def test_dpapi_explicitly_fails_when_not_on_windows(monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    with pytest.raises(DPAPIUnavailableError):
        protect_data(b"plaintext")


def test_dpapi_validates_argument_types_without_calling_windows():
    with pytest.raises(TypeError):
        protect_data("plaintext")
    with pytest.raises(TypeError):
        protect_data(b"plaintext", optional_entropy="entropy")
    with pytest.raises(TypeError):
        unprotect_data(b"ciphertext", context=1)
