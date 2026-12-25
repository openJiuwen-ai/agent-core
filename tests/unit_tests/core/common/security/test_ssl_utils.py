# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""SslUtils.create_strict_ssl_context 的回归用例。

覆盖 GitCode issue #2894：``os.O_NOFOLLOW`` / ``os.O_CLOEXEC`` 是 POSIX
专有属性，Windows 上不存在；``_secure_load_cert`` 曾因无条件引用它们而
抛 ``AttributeError``。修复后缺失的标志位降级为 0，两个平台行为一致。

覆盖 AtomGit issue #2932：``_secure_load_cert`` 在 ``os.fdopen()`` 成功后
异常时曾在 except 分支二次 ``os.close(fd)``，抛 EBADF 掩盖原始错误。
"""

import errno
import os
import ssl

import pytest

from openjiuwen.core.common.exception.errors import BaseError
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


class _EmptyReadFile:
    """os.fdopen 成功后的替身：read() 返回空，退出时仍由文件对象关闭 fd。"""

    def __init__(self, real_f):
        self._real = real_f

    def read(self, *args):
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._real.close()


def _track_fd(monkeypatch):
    """记录 _secure_load_cert 打开/关闭的 fd 编号（只记录不乱关，转发真实调用）。"""
    opened, closed = [], []
    real_open, real_close = os.open, os.close

    def fake_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        opened.append(fd)
        return fd

    def fake_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "close", fake_close)
    return opened, closed


def _assert_fd_closed(opened):
    """fd 已被关闭（fstat 报 EBADF），且未泄漏。"""
    with pytest.raises(OSError) as exc_info:
        os.fstat(opened[0])
    assert exc_info.value.errno == errno.EBADF


@pytest.mark.level0
def test_secure_load_cert_post_fdopen_failure_keeps_original_error(tmp_path, monkeypatch):
    """回归 #2932：fdopen 成功后异常（读到空内容）时保留原始错误，不再二次关闭 fd。"""
    # 文件非空以通过 fstat 大小校验；fdopen 后 read 返回空，模拟截断竞争。
    cert = tmp_path / "ca.pem"
    cert.write_bytes(b"x" * 16)

    real_fdopen = os.fdopen

    def fake_fdopen(fd, *args, **kwargs):
        return _EmptyReadFile(real_fdopen(fd, *args, **kwargs))

    monkeypatch.setattr(os, "fdopen", fake_fdopen)
    opened, closed = _track_fd(monkeypatch)

    ctx = ssl.create_default_context()
    with pytest.raises(BaseError) as exc_info:
        SslUtils._secure_load_cert(ctx, str(cert))

    # 原始错误保留：外层是 build_error（BaseError）而非 EBADF 的 OSError，
    # 且原始 "file content is empty" 作为 __cause__ 可见、未被 EBADF 替换。
    assert not isinstance(exc_info.value, OSError)
    assert "failed to read certificate file" in str(exc_info.value)
    assert exc_info.value.__cause__ is not None
    assert "file content is empty" in str(exc_info.value.__cause__)
    # fd 所有权已移交文件对象：except 分支不得再 os.close。
    assert closed == []
    # with 块退出时文件对象已关闭 fd，无泄漏。
    _assert_fd_closed(opened)


@pytest.mark.level0
def test_secure_load_cert_pre_fdopen_failure_closes_fd(tmp_path, monkeypatch):
    """回归 #2932：fdopen 之前异常（空文件触发大小校验失败）时 fd 仍被关闭且仅一次。"""
    cert = tmp_path / "empty.pem"
    cert.write_bytes(b"")
    opened, closed = _track_fd(monkeypatch)

    ctx = ssl.create_default_context()
    with pytest.raises(BaseError) as exc_info:
        SslUtils._secure_load_cert(ctx, str(cert))

    assert not isinstance(exc_info.value, OSError)
    assert "failed to read certificate file" in str(exc_info.value)
    assert exc_info.value.__cause__ is not None
    assert "file size is invalid" in str(exc_info.value.__cause__)
    # fdopen 尚未接管 fd，except 分支负责关闭且只关一次。
    assert closed == opened
    _assert_fd_closed(opened)
