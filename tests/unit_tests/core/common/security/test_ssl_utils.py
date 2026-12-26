# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""SslUtils.create_strict_ssl_context 的回归用例。

覆盖 GitCode issue #2894：``os.O_NOFOLLOW`` / ``os.O_CLOEXEC`` 是 POSIX
专有属性，Windows 上不存在；``_secure_load_cert`` 曾因无条件引用它们而
抛 ``AttributeError``。修复后缺失的标志位降级为 0，两个平台行为一致。
"""

import os
import ssl

import pytest

from openjiuwen.core.common.security.ssl_utils import SslUtils

# 自签名测试 CA（有效期 2024-01-01 ~ 2035-01-01），仅供 load_verify_locations 解析
_TEST_CA_PEM = """-----BEGIN CERTIFICATE-----
MIICsDCCAZigAwIBAgIUGPvZQXTwGjzAsgWVu5ExYKDdhQswDQYJKoZIhvcNAQEL
BQAwEjEQMA4GA1UEAwwHdGVzdC1jYTAeFw0yNDAxMDEwMDAwMDBaFw0zNTAxMDEw
MDAwMDBaMBIxEDAOBgNVBAMMB3Rlc3QtY2EwggEiMA0GCSqGSIb3DQEBAQUAA4IB
DwAwggEKAoIBAQC0pyLyrHDQooKgXBTozsJnifVKBXfWYDtbUDtqqWuH0xDShFKd
rqsdF/9gehEsxabw/7MVgT+DW3Wiz7jMD4r+qk3The6fi1waSlh47rsHTOfYcK/6
qgcKQWPEC8wyS3LKVAA30d3UaoVEiP9qYwYdHZ/r34pZ6hVigPy2yWuiykYSj3ti
9TlEMiI8Xv0OVIjHoE9vZmkMNK9M6Y8wKIF05z/kdR91wxvbHPQx+6H4oDTDkQH/
hx9TnZf85HWUY5BMjgFBOKIIYtHZnoUSuUpA2XsQehYgE0fo+AyDnOlcNWbJVafB
US/Y7ksLrJbMGCJ46WzXmLm/jN+ZwjoLYua/AgMBAAEwDQYJKoZIhvcNAQELBQAD
ggEBAAUQd+21EkHx5CJ4T/7kD+v1VxhkVjO3UgPpoVS+Ome5CxbpjivJ3lkidXyj
fwQx2aroTFzdRDecVXHkqmk2n7OWZbaixz1Ro10UVbfmZlcZMGLv+/hpwtZUzssG
+2cTXlGGMoC9sgpDZHMUU5UxKtPLo+JlVZo/01cyx3JM5+sI6/QwK7cwwfQW0fT9
u+QdPfoB9oEKpJUE2rQiLa0ayedIVL9UwPQ5ocs6+h9zRxNmDk1p502Z8wXGs728
TQDEYUPCr+32zbOl9H1+bu7f8j73CtfFPBIqFeTLW5nrFIoXLFjOfzzYbrUKPlA+
skFunEeW9zfvy1rcPGMAAnEf1rM=
-----END CERTIFICATE-----"""


def _write_cert(tmp_path):
    cert = tmp_path / "ca.pem"
    cert.write_text(_TEST_CA_PEM, encoding="ascii")
    return str(cert)


@pytest.mark.level0
def test_create_strict_ssl_context_loads_cert(tmp_path, monkeypatch):
    """基础路径：SAFE_CERT_DIR 内的合法证书应成功构建 SSLContext。"""
    monkeypatch.setenv("SAFE_CERT_DIR", str(tmp_path))
    ctx = SslUtils.create_strict_ssl_context(_write_cert(tmp_path))
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2


@pytest.mark.level0
def test_secure_load_cert_without_posix_flags(tmp_path, monkeypatch):
    """回归 #2894：摘掉 POSIX 专有标志位（模拟 Windows）后不得抛 AttributeError。"""
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.delattr(os, "O_CLOEXEC", raising=False)
    monkeypatch.setenv("SAFE_CERT_DIR", str(tmp_path))
    ctx = SslUtils.create_strict_ssl_context(_write_cert(tmp_path))
    assert isinstance(ctx, ssl.SSLContext)


@pytest.mark.level0
def test_secure_load_cert_empty_read_no_double_close(tmp_path, monkeypatch):
    """Regression #4357: empty read after fdopen must not close fd twice."""
    from openjiuwen.core.common.exception.errors import FrameworkError

    cert_path = _write_cert(tmp_path)
    monkeypatch.setenv("SAFE_CERT_DIR", str(tmp_path))
    real_fdopen = os.fdopen

    class EmptyReader:
        def __init__(self, fd):
            self._file = real_fdopen(fd, "rb")

        def __enter__(self):
            return self

        def read(self):
            return b""

        def __exit__(self, *exc):
            self._file.close()
            return False

    monkeypatch.setattr(os, "fdopen", lambda fd, mode: EmptyReader(fd))

    with pytest.raises(FrameworkError) as exc_info:
        SslUtils._secure_load_cert(ssl.SSLContext(), cert_path)

    assert "failed to read certificate file" in str(exc_info.value)


@pytest.mark.level0
def test_create_strict_ssl_context_missing_cert_file(tmp_path, monkeypatch):
    """Regression #4356: an explicitly configured missing cert must fail."""
    from openjiuwen.core.common.exception.errors import FrameworkError

    monkeypatch.setenv("SAFE_CERT_DIR", str(tmp_path))
    missing_cert = str(tmp_path / "nonexistent.pem")

    with pytest.raises(FrameworkError) as exc_info:
        SslUtils.create_strict_ssl_context(missing_cert)

    assert "certificate file does not exist" in str(exc_info.value)
