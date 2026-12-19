# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""PathChecker 敏感路径判定的回归用例。

重点覆盖 Windows 扩展长度/设备路径前缀（``\\\\?\\``、``\\\\.\\``）绕过：
归一化必须先剥离前缀再比较，且大小写不敏感；``\\\\.\\`` 设备对象
（非文件系统路径）不得误判为敏感。
"""

import os
import sys

import pytest

from openjiuwen.core.common.security.path_checker import (
    PathChecker,
    _normalize_path,
    _strip_win32_path_prefix,
    is_sensitive_path,
)
from openjiuwen.core.common.security.user_config import UserConfig

IS_WINDOWS = sys.platform.startswith("win")
BS = "\\"
WIN_SENSITIVE_ROOT = "C:\\Windows\\System32"

# 固定敏感路径清单，消除对 UserConfig 环境配置的依赖
FIXED_SENSITIVE_PATHS = [
    "/etc/passwd",
    "/etc/shadow",
    "/etc/hosts",
    "/etc/hostname",
    "/etc/ssh/",
    "/proc/",
    "/sys/",
    "/dev/",
    WIN_SENSITIVE_ROOT + BS,
    "C:\\Windows\\SysWOW64" + BS,
]


def _pin_sensitive_paths(monkeypatch):
    """固定 UserConfig 返回的敏感路径清单（_load_config 内延迟导入同一类对象）。"""
    monkeypatch.setattr(
        UserConfig,
        "get_sensitive_paths",
        classmethod(lambda cls: list(FIXED_SENSITIVE_PATHS)),
    )


@pytest.fixture
def checker(monkeypatch):
    """返回敏感路径清单固定的 PathChecker 单例（不依赖环境配置）。"""
    _pin_sensitive_paths(monkeypatch)
    return PathChecker()


def _win_child(child: str) -> str:
    return WIN_SENSITIVE_ROOT + BS + child


def test_strips_extended_length_prefix():
    assert _strip_win32_path_prefix("\\\\?\\" + "C:\\dir\\file") == "C:\\dir\\file"


def test_strips_extended_unc_prefix_to_share():
    assert _strip_win32_path_prefix("\\\\?\\UNC\\" + "server\\share") == "\\\\server\\share"


@pytest.mark.skipif(not IS_WINDOWS, reason="\\?\ 设备命名空间语义")
def test_extended_prefix_non_drive_payload_fails_closed(checker):
    # \\?\ 剥离后不是盘符/UNC 形式的载荷（Volume GUID、GLOBALROOT、PIPE）
    # 会被 realpath 拼上 cwd 丢失，不得放行——fail-closed 判敏感
    assert checker.is_sensitive_path(
        "\\\\?\\" + r"Volume{01234567-89ab-cdef-0123-456789abcdef}\Windows\System32\drivers\etc\hosts"
    )
    assert checker.is_sensitive_path(
        "\\\\?\\" + r"GLOBALROOT\Device\HarddiskVolume2\Windows\System32\drivers\etc\hosts"
    )
    assert checker.is_sensitive_path("\\\\?\\" + r"PIPE\anything")
    # normalize 阶段同样 fail-closed：抛 ValueError 而非返回相对化路径
    with pytest.raises(ValueError):
        _normalize_path("\\\\?\\" + r"Volume{01234567-89ab-cdef-0123-456789abcdef}\Windows\System32")


def test_strips_device_prefix_for_drive_and_unc():
    assert _strip_win32_path_prefix("\\\\.\\C:\\dir") == "C:\\dir"
    # 设备前缀的 UNC 载荷与 \\?\UNC\ 走同一还原逻辑
    assert _strip_win32_path_prefix("\\\\.\\UNC\\server\\share") == "\\\\server\\share"
    assert _strip_win32_path_prefix("\\\\.\\unc\\server\\share") == "\\\\server\\share"


def test_unknown_device_payload_fails_closed():
    # GLOBALROOT / PhysicalDrive0 / MailSlot 无法可靠归一化为文件系统路径，
    # 返回 None 让调用方 fail-closed，避免设备命名空间路径跳过管理共享折叠
    assert _strip_win32_path_prefix("\\\\.\\PhysicalDrive0") is None
    assert _strip_win32_path_prefix("\\\\.\\MailSlot\\x") is None
    assert _strip_win32_path_prefix("\\\\.\\GLOBALROOT\\Device\\HarddiskVolume3") is None
    with pytest.raises(ValueError):
        _normalize_path("\\\\.\\PhysicalDrive0")


def test_prefix_stripping_is_case_insensitive():
    assert _strip_win32_path_prefix("\\\\?\\" + "C:\\dir") == "C:\\dir"
    assert _strip_win32_path_prefix("\\\\?\\UNC\\" + "s\\x") == "\\\\s\\x"


def test_plain_paths_pass_through_unstripped():
    for path in ("C:\\dir", "/etc/passwd", "\\\\server\\share\\f", "relative\\x"):
        assert _strip_win32_path_prefix(path) == path


@pytest.mark.skipif(not IS_WINDOWS, reason="normcase 大小写折叠是 Windows 语义")
def test_normalize_is_case_insensitive_on_windows(checker):
    normalized = _normalize_path(WIN_SENSITIVE_ROOT + "\\Dir")
    assert normalized == "c:\\windows\\system32\\dir"


@pytest.mark.skipif(not IS_WINDOWS, reason="//?/ 正斜杠扩展前缀经 realpath 规范化是 Windows 行为")
def test_forward_slash_extended_prefix_is_sensitive(checker):
    # //?/C:/... 经 realpath 规范化为 \?\ 形式，由第二次剥前缀捕获；
    # 该链路此前无测试锁定，ntpath 行为变化时会静默失效
    assert checker.is_sensitive_path("//?/C:/Windows/System32/drivers/etc/hosts")


def test_sibling_prefix_does_not_match(checker):
    # 旧的裸 startswith 会把 C:\Windows\System32config 误判为敏感
    assert not checker.is_sensitive_path("C:\\Windows\\System32config\\x")


def test_sensitive_root_itself_matches(checker):
    if not os.path.isdir(WIN_SENSITIVE_ROOT):
        pytest.skip("Windows specific root not present")
    assert checker.is_sensitive_path(WIN_SENSITIVE_ROOT)


@pytest.mark.skipif(not IS_WINDOWS, reason="Win32 prefix semantics")
class TestWin32PrefixBypass:
    """扩展/设备前缀绕过回归（AC-03）。"""

    def test_extended_length_prefix_is_sensitive(self, checker):
        assert checker.is_sensitive_path("\\\\?\\" + _win_child("drivers\\etc\\hosts"))

    def test_extended_prefix_mixed_case_is_sensitive(self, checker):
        path = "\\\\?\\" + "c:\\windows\\SYSTEM32\\drivers\\etc\\hosts"
        assert checker.is_sensitive_path(path)

    def test_device_drive_prefix_is_sensitive(self, checker):
        assert checker.is_sensitive_path("\\\\.\\C:" + "\\Windows\\System32\\drivers\\etc\\hosts")

    def test_extended_prefix_with_dotdot_normalizes(self, checker):
        # \\?\C:\Windows\..\System32\... 解析后是 C:\System32\...，
        # 不指向敏感根，必须不误判（dotdot 正确折叠）
        path = "\\\\?\\" + "C:\\Windows\\..\\System32\\drivers\\etc\\hosts"
        assert not checker.is_sensitive_path(path)
        # 反向：从 System32 内部出发的 .. 穿越必须仍落在敏感根内
        inside = "\\\\?\\" + WIN_SENSITIVE_ROOT + "\\..\\System32\\drivers\\etc\\hosts"
        assert checker.is_sensitive_path(inside)

    def test_extended_unc_local_drive_is_sensitive(self, checker):
        # \\?\UNC\ 不适用，但 \\?\C:\ 直写形式必须覆盖
        assert checker.is_sensitive_path("\\\\?\\" + WIN_SENSITIVE_ROOT)

    def test_unknown_device_payload_is_sensitive(self, checker):
        # 无法可靠归一化的设备对象按敏感处理（fail-closed）
        assert checker.is_sensitive_path("\\\\.\\PhysicalDrive0")
        assert checker.is_sensitive_path("\\\\.\\MailSlot\\x")

    def test_device_unc_local_admin_share_is_sensitive(self, checker):
        # \\.\UNC\... 与 \\?\UNC\... 一样先还原为普通 UNC 再折叠
        if not os.path.isfile(_win_child("drivers\\etc\\hosts")):
            pytest.skip("hosts/admin share not available")
        assert checker.is_sensitive_path("\\\\.\\UNC\\localhost\\C$\\" + "Windows\\System32\\drivers\\etc\\hosts")
        assert checker.is_sensitive_path("\\\\.\\UNC\\localhost\\ADMIN$\\System32\\drivers\\etc\\hosts")

    def test_device_globalroot_is_sensitive(self, checker):
        # GLOBALROOT 是设备命名空间，不能原样放行
        assert checker.is_sensitive_path(
            "\\\\.\\GLOBALROOT\\Device\\HarddiskVolume3\\Windows\\System32\\drivers\\etc\\hosts"
        )

    def test_device_and_extended_unc_deny_identically(self, checker):
        # 不可达主机：设备形式过去依赖 realpath 兜底，realpath 保留原前缀时
        # 会被放行；现在两种前缀都在第一遍显式还原并折叠，结果必须一致
        for prefix in ("\\\\?\\UNC\\", "\\\\.\\UNC\\"):
            assert checker.is_sensitive_path(prefix + "remote-host\\C$\\Windows\\System32\\x")
            assert checker.is_sensitive_path(prefix + "remote-host\\ADMIN$\\System32\\x")

    def test_normal_path_still_sensitive(self, checker):
        if not os.path.isfile(_win_child("drivers\\etc\\hosts")):
            pytest.skip("hosts file not present")
        assert checker.is_sensitive_path(_win_child("drivers\\etc\\hosts"))
        assert checker.is_sensitive_path("c:\\windows\\system32\\drivers\\etc\\hosts")


class TestNonWindowsAndNegative:
    def test_posix_sensitive_path(self, checker):
        assert checker.is_sensitive_path("/etc/passwd")

    def test_safe_paths(self, checker):
        assert not checker.is_sensitive_path("C:\\Users\\someone\\notes.txt")
        assert not checker.is_sensitive_path("/home/user/notes.txt")
        assert not checker.is_sensitive_path("relative\\path.txt")
        assert not checker.is_sensitive_path("\\\\server\\share\\file.txt")

    def test_none_and_invalid_inputs(self, checker):
        assert not checker.is_sensitive_path(None)
        assert not checker.is_sensitive_path("")
        assert not checker.is_sensitive_path(123)

    def test_pathlib_input(self, checker):
        from pathlib import Path

        assert not checker.is_sensitive_path(Path("C:\\Users\\someone\\notes.txt"))

    def test_module_level_function(self, checker):
        assert is_sensitive_path("/etc/shadow") is True


class TestFailClosed:
    def test_unstrippable_input_fails_closed(self, checker, monkeypatch):
        # realpath 抛 ValueError（Windows 上历史保留字/非法字符）时必须判敏感
        def boom(_path):
            raise ValueError("embedded null byte")

        monkeypatch.setattr("openjiuwen.core.common.security.path_checker.os.path.realpath", boom)
        assert checker.is_sensitive_path("C:\\some\\path") is True

    def test_config_normalization_failure_keeps_original(self, monkeypatch):
        def boom(_path):
            raise OSError("unreachable")

        monkeypatch.setattr("openjiuwen.core.common.security.path_checker.os.path.realpath", boom)
        _pin_sensitive_paths(monkeypatch)
        # 纯函数级验证：_load_config 返回局部集合并整体赋值，不污染全局单例
        checker = PathChecker()
        loaded = checker._load_config()
        # realpath 失败时回退到原始配置值（normcase 后），保证集合非空
        assert os.path.normcase(WIN_SENSITIVE_ROOT + "\\") in loaded

    def test_expanduser_runtime_error_fails_closed(self, checker, monkeypatch):
        # expanduser 在 HOME 未设的 POSIX 容器里对 ~ 开头路径抛 RuntimeError，
        # 必须判敏感（fail-closed），而不是让异常穿透调用方
        def boom(_path):
            raise RuntimeError("HOME not set")

        monkeypatch.setattr("openjiuwen.core.common.security.path_checker.os.path.expanduser", boom)
        assert checker.is_sensitive_path(r"C:\Windows\System32\drivers\etc\hosts") is True

    def test_config_expanduser_runtime_error_keeps_root(self, monkeypatch):
        # 配置侧归一化抛 RuntimeError 时回退原值，构造不得崩溃
        def boom(_path):
            raise RuntimeError("HOME not set")

        monkeypatch.setattr("openjiuwen.core.common.security.path_checker.os.path.expanduser", boom)
        _pin_sensitive_paths(monkeypatch)
        loaded = PathChecker()._load_config()
        assert os.path.normcase(WIN_SENSITIVE_ROOT + "\\") in loaded

    def test_local_admin_share_folds_to_drive(self, checker):
        # \\localhost\C$\... 打开的就是本机 C:\...，必须折叠后参与匹配
        if not os.path.isfile(_win_child("drivers\\etc\\hosts")):
            pytest.skip("hosts/admin share not available")
        assert checker.is_sensitive_path("\\\\localhost\\C$\\" + "Windows\\System32\\drivers\\etc\\hosts")
        assert checker.is_sensitive_path("\\\\?\\UNC\\" + r"localhost\C$\Windows\System32\drivers\etc\hosts")

    def test_local_admin_share_folds_to_system_root(self, checker):
        # \\<host>\ADMIN$\...（Windows 实际管理共享名，带 $）固定映射 %SystemRoot%
        if not os.path.isdir(os.environ.get("SystemRoot", "C:\\Windows")):
            pytest.skip("SystemRoot not available")
        assert checker.is_sensitive_path("\\\\localhost\\ADMIN$\\" + "System32\\drivers\\etc\\hosts")
        assert checker.is_sensitive_path("\\\\?\\UNC\\" + r"localhost\ADMIN$\System32\drivers\etc\hosts")
        # 大小写变体
        assert checker.is_sensitive_path("\\\\localhost\\admin$\\" + "System32\\drivers\\etc\\hosts")

    def test_plain_admin_share_is_not_folded(self, checker):
        # 不带 $ 的普通 admin 共享不是管理共享，不得折叠到 %SystemRoot%
        # （本机不存在该共享时 realpath 归一化仍为 UNC 形式，不命中任何盘符根）
        assert not checker.is_sensitive_path("\\\\localhost\\admin\\" + "System32\\drivers\\etc\\hosts")
        from openjiuwen.core.common.security.path_checker import _fold_local_admin_share

        assert _fold_local_admin_share("\\\\localhost\\admin\\x") == "\\\\localhost\\admin\\x"

    def test_local_admin_share_fold_respects_system_root_env(self, monkeypatch):
        # 折叠目标取 SystemRoot 环境变量，非默认值时不误指 C:\Windows
        monkeypatch.setenv("SystemRoot", "D:\\WinNT")
        from openjiuwen.core.common.security.path_checker import _fold_local_admin_share

        folded = _fold_local_admin_share("\\\\localhost\\ADMIN$\\" + "System32\\x")
        assert folded == os.path.join("D:\\WinNT", "System32", "x")

    def test_remote_admin_share_folds_fail_closed(self, checker):
        # 不再区分主机是否本机：任意主机的管理共享都按对应本地根折叠。
        # 远端管理共享被判敏感只是误拦，对敏感路径 deny 检查可接受；
        # 好处是地址变化/枚举缺口不会再把 \\<本机新地址>\C$\... 放行。
        assert checker.is_sensitive_path("\\\\remote-host\\C$\\Windows\\System32\\x")
        assert checker.is_sensitive_path("\\\\remote-host\\ADMIN$\\System32\\x")

    def test_loopback_aliases_and_other_hosts_fold(self, checker):
        # 旧实现依赖本机地址枚举，127.0.0.2 / 新 DHCP 地址 / VPN 地址都可能漏掉；
        # 现在任意主机的 C$ 都折叠，不再依赖地址集合。
        for host in ("127.0.0.2", "10.99.99.99", "192.0.2.10"):
            assert checker.is_sensitive_path("\\\\" + host + "\\C$\\Windows\\System32\\drivers\\etc\\hosts"), host

    def test_remote_ordinary_share_is_not_folded(self, checker):
        # 普通共享不是盘符/系统根别名，不得折叠
        from openjiuwen.core.common.security.path_checker import _fold_local_admin_share

        remote = "\\\\remote-host\\share\\Windows\\System32"
        assert _fold_local_admin_share(remote) == remote

    def test_initializing_singleton_fails_closed(self):
        # 初始化未完成时（并发窗口）不得拿空集合放行，必须 fail-closed
        checker = PathChecker()
        original = checker._initialized
        try:
            checker._initialized = False
            assert checker.is_sensitive_path(r"C:\anything\at\all") is True
        finally:
            checker._initialized = original
