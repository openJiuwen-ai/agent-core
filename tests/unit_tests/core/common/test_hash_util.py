# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import hashlib

from openjiuwen.core.common.utils.hash_util import generate_key


def test_generate_key_keeps_legacy_hash_without_tls_args():
    expected = hashlib.sha256(
        "".join(sorted(["key", "https://example.com", "openai"])).encode("utf-8")
    ).hexdigest()
    assert generate_key("key", "https://example.com", "openai") == expected


def test_generate_key_includes_verify_ssl_and_ssl_cert():
    base = generate_key("key", "https://example.com", "openai")
    default_tls = generate_key("key", "https://example.com", "openai", verify_ssl=True)
    insecure = generate_key("key", "https://example.com", "openai", verify_ssl=False)
    with_cert = generate_key(
        "key", "https://example.com", "openai", verify_ssl=True, ssl_cert="/tmp/ca.pem"
    )

    assert len({base, default_tls, insecure, with_cert}) == 4
