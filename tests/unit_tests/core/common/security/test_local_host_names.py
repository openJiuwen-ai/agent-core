# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""_local_host_names 本机标识集与 LAN IP/FQDN/[::1] 折叠回归用例。"""

import os
import socket
import sys

import pytest

from openjiuwen.core.common.security.path_checker import (
    PathChecker,
    _fold_local_admin_share,
    _local_host_names,
)

BS = "\\"
IS_WINDOWS = sys.platform.startswith("win")


@pytest.fixture
def checker(monkeypatch):
    """复用 path_checker 主测试文件的固定清单思路，这里只做折叠层验证。"""
    from openjiuwen.core.common.security.user_config import UserConfig

    monkeypatch.setattr(
        UserConfig,
        "get_sensitive_paths",
        classmethod(lambda cls: ["C:\\Windows\\System32\\"]),
    )
    return PathChecker()


def test_bootstrap_names_always_present():
    names = _local_host_names()
    assert {"localhost", "127.0.0.1", "::1", "[::1]"} <= names


def test_hostname_forms_present():
    names = _local_host_names()
    hostname = (socket.gethostname() or "").lower()
    if hostname:
        assert hostname in names
    # platform.node 与 getfqdn 至少其一已并入
    node = (platform_node() or "").lower()
    if node:
        assert node in names


def platform_node():
    import platform

    return platform.node()


def test_local_addresses_present():
    """本机任意一个真实 LAN IP 必须在集合里（getaddrinfo 或 egress 探测其一）。"""
    names = _local_host_names()
    addr_set = {n for n in names if n and not n.startswith("[") and n[0].isdigit()}
    # 至少有 127.0.0.1；若能取到 egress IP，它也必须在集合里
    assert "127.0.0.1" in addr_set
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("223.5.5.5", 80))
            egress = sock.getsockname()[0].lower()
        finally:
            sock.close()
    except OSError:
        pytest.skip("no routable interface")
    assert egress in names


def test_lan_ip_unc_folds_to_drive(checker):
    """\\<本机LAN IP>\C$\... 打开的就是本机 C 盘，必须折叠并判敏感。"""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("223.5.5.5", 80))
            egress = sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        pytest.skip("no routable interface")
    folded = _fold_local_admin_share("\\\\" + egress + BS + "C$" + BS + "Windows")
    assert folded == os.path.join("C:" + os.sep, "Windows")
    assert checker.is_sensitive_path("\\\\" + egress + BS + "C$" + BS + r"Windows\System32\drivers\etc\hosts")


@pytest.mark.skipif(not IS_WINDOWS, reason="IPv6 字面量 SMB 形式")
def test_bracketed_ipv6_loopback_folds(checker):
    """\\[::1]\C$\... SMB 接受方括号 IPv6 字面量，必须折叠并判敏感。"""
    assert _fold_local_admin_share("\\\\[::1]" + BS + "C$" + BS + "Windows") == os.path.join("C:" + os.sep, "Windows")
    assert checker.is_sensitive_path("\\\\[::1]" + BS + "C$" + BS + r"Windows\System32\drivers\etc\hosts")


def test_hostname_unc_folds_all_case_forms(checker):
    hostname = socket.gethostname()
    if not hostname:
        pytest.skip("no hostname")
    expected = os.path.join("C:" + os.sep, "Windows")
    for form in (hostname, hostname.lower(), hostname.upper()):
        assert _fold_local_admin_share("\\\\" + form + BS + "C$" + BS + "Windows") == expected


def test_remote_ip_not_folded():
    """不可达的假 IP 不是本机，折叠必须原样返回。"""
    remote = "\\\\10.99.99.99" + BS + "C$" + BS + "Windows"
    assert _fold_local_admin_share(remote) == remote


def test_remote_admin_share_not_folded(checker):
    assert not checker.is_sensitive_path("\\\\remote-host\\ADMIN$" + BS + r"System32")


def test_ipv6_bracket_host_variants(checker):
    """方括号主机名在 fold 前被剥括号归一：[LOCALHOST] 也命中。"""
    assert _fold_local_admin_share("\\\\[::1]" + BS + "ADMIN$" + BS + "System32") == os.path.join(
        os.environ.get("SystemRoot", "C:\\Windows"), "System32"
    )
    assert _fold_local_admin_share("\\\\[::1]" + BS + "admin" + BS + "x") == "\\\\[::1]" + BS + "admin" + BS + "x"
