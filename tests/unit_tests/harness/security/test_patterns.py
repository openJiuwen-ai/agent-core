# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Permission pattern matching regression tests."""

from __future__ import annotations

from openjiuwen.harness.security.patterns import match_wildcard


def test_match_wildcard_rejects_trailing_newline() -> None:
    assert match_wildcard("git status", "git status") is True
    assert match_wildcard("git status\n", "git status") is False

    assert match_wildcard("git status", "git status *") is True
    assert match_wildcard("git status -sb", "git status *") is True
    assert match_wildcard("git status\n", "git status *") is False
    assert match_wildcard("git status -sb\n", "git status *") is False


def test_match_wildcard_still_rejects_command_injection() -> None:
    assert match_wildcard("git status; rm -rf /", "git status *") is False
    assert match_wildcard("git status\nrm -rf /", "git status *") is False
    assert match_wildcard("dir foo; rm -rf /", "dir *") is False
    assert match_wildcard("dir foo && rm", "dir *") is False
    assert match_wildcard("dir foo | bash", "dir *") is False


def test_match_wildcard_allows_filename_globs() -> None:
    assert match_wildcard("dir /b *.docx", "dir *") is True
    assert match_wildcard("dir /b*.docx", "dir *") is True
    assert match_wildcard("ls *.txt", "ls *") is True


def test_match_wildcard_allows_non_ascii_and_punctuation() -> None:
    """Issue #4814: glob must match non-ASCII (Chinese) and harmless punctuation."""
    assert match_wildcard("echo 权限测试", "echo *") is True
    assert match_wildcard("echo hello,everyone", "echo *") is True
    assert match_wildcard("echo 你好，世界", "echo *") is True


def test_match_wildcard_rejects_chinese_command_injection() -> None:
    """Issue #4814: widening char class must not break injection rejection."""
    assert match_wildcard("echo 你好; rm -rf /", "echo *") is False
    assert match_wildcard("echo 你好\nrm -rf /", "echo *") is False
    assert match_wildcard("echo 你好 && rm /", "echo *") is False


def test_match_wildcard_rejects_null_byte() -> None:
    """Issue #4814: null byte must also be blocked (C-string truncation defense)."""
    assert match_wildcard("echo \x00 rm -rf /", "echo *") is False
    assert match_wildcard("echo 你好\x00rm", "echo *") is False


def test_match_wildcard_delegates_to_agent_shield_semantics() -> None:
    """实现委托给 agent_shield ``path_matchers``（公开导出），此处锁定委托语义.

    与 tiered 命令编译器同序：内层 ``*`` 也展开为字符类，只有尾部 ``" *"`` 变
    为可选尾（bare prefix 也命中）；反斜杠先归一化为正斜杠再匹配。
    """
    # 内层 ``*`` + 尾部 ``" *"``：两个星号都要生效。
    assert match_wildcard("dir/a.log x", "dir/*.log *") is True
    assert match_wildcard("python a.py -c x", "python * -c *") is True
    # bare prefix 只对尾部 ``" *"`` 生效，中间的 ``" *"`` 不跳空。
    assert match_wildcard("python -c x", "python * -c *") is False
    # 命中后仍拒绝命令拼接。
    assert match_wildcard("dir/a.log x; rm y", "dir/*.log *") is False
    # 转义：正则元字符按字面匹配，反斜杠路径分隔符归一化。
    assert match_wildcard("a.b x", "a.b *") is True
    assert match_wildcard("axb x", "a.b *") is False
    assert match_wildcard("a\\b.txt x", "a\\*.txt *") is True
    # 空输入不命中。
    assert match_wildcard("", "ls *") is False
    assert match_wildcard("ls", "") is False
