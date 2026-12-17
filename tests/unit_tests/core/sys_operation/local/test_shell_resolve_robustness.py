# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shell backend must share the filesystem backend's path-resolution policy.

``_resolve_cwd`` and ``_check_shell_sandbox`` used to call ``Path.resolve()``
directly, which on Windows can raise ``WinError 998`` (ERROR_NOACCESS) or
block when a filter driver is present.  Both now go through the shared helper
in ``_path_safety``, which degrades instead of raising while keeping the
containment check on the resolved view whenever resolution succeeds.
"""

import os
import pathlib
import tempfile

import pytest

from openjiuwen.core.sys_operation.local import _path_safety
from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation


@pytest.fixture
def work_dir():
    path = pathlib.Path(tempfile.mkdtemp())
    yield path
    import shutil

    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def realpath_error(monkeypatch):
    def _boom(self, strict=False):
        raise OSError(998, 'The memory location accessed is invalid')

    monkeypatch.setattr(pathlib.Path, 'resolve', _boom)


def _make_shell(sandbox_root=None):
    op = ShellOperation.__new__(ShellOperation)
    if sandbox_root is None:
        op._run_config = type('Cfg', (), {'restrict_to_sandbox': False})()
    else:
        op._run_config = type(
            'Cfg', (), {'restrict_to_sandbox': True, 'sandbox_root': [str(sandbox_root)]}
        )()
    return op


class TestResolveCwd:
    def test_returns_absolute_cwd(self, work_dir):
        op = _make_shell()
        resolved = op._resolve_cwd(str(work_dir))
        assert pathlib.Path(resolved).is_absolute()

    def test_does_not_raise_when_realpath_fails(self, realpath_error, work_dir):
        """A cwd that cannot be natively resolved is still a usable cwd."""
        op = _make_shell()
        resolved = op._resolve_cwd(str(work_dir))
        assert pathlib.Path(resolved).is_absolute()

    def test_relative_cwd_anchored_at_context_cwd(self, realpath_error):
        op = _make_shell()
        resolved = op._resolve_cwd('relative-dir')
        assert pathlib.Path(resolved).is_absolute()
        assert str(resolved).endswith('relative-dir')


class TestShellSandboxCheck:
    def test_allowed_path_passes(self, work_dir):
        op = _make_shell(work_dir)
        # Quote the path: the unquoted Windows extractor truncates at spaces,
        # so a %TEMP% under a user name like "John Doe" would parse as
        # C:\Users\John and be judged outside the sandbox.
        assert op._check_shell_sandbox(f'cat "{work_dir / "a.txt"}"', str(work_dir)) is None

    def test_outside_workdir_rejected(self, work_dir):
        allowed = work_dir / 'allowed'
        allowed.mkdir()
        op = _make_shell(allowed)
        message = op._check_shell_sandbox('echo hi', str(work_dir))
        assert message is not None and 'outside sandbox' in message

    def test_outside_path_in_command_rejected(self, work_dir):
        allowed = work_dir / 'allowed'
        allowed.mkdir()
        outside = work_dir / 'outside.txt'
        outside.write_text('x', encoding='utf-8')
        op = _make_shell(allowed)
        message = op._check_shell_sandbox(f'cat {outside}', str(allowed))
        assert message is not None and 'outside sandbox' in message

    def test_outside_still_rejected_when_realpath_fails(self, realpath_error, work_dir):
        """Degraded resolution must not weaken containment."""
        allowed = work_dir / 'allowed'
        allowed.mkdir()
        outside = work_dir / 'outside.txt'
        outside.write_text('x', encoding='utf-8')
        op = _make_shell(allowed)
        message = op._check_shell_sandbox(f'cat {outside}', str(allowed))
        assert message is not None and 'outside sandbox' in message


class TestSharedHelperContract:
    """Contract: ``roots`` are the resolved sandbox roots.

    Production derives them with ``safe_resolve`` before calling the helper;
    the tests do the same because on macOS the temp dir is a symlink and an
    unresolved root would not match a resolved candidate.
    """

    @staticmethod
    def _roots(work_dir):
        return [_path_safety.safe_resolve(work_dir)]

    def test_resolved_view_is_authoritative(self, work_dir):
        inside = work_dir / 'a.txt'
        assert _path_safety.is_within_resolved(inside, self._roots(work_dir)) is True
        outside = work_dir / '..' / 'elsewhere.txt'
        assert _path_safety.is_within_resolved(outside, self._roots(work_dir)) is False

    def test_lexical_fallback_when_resolution_fails(self, realpath_error, work_dir):
        inside = work_dir / 'a.txt'
        assert _path_safety.is_within_resolved(inside, self._roots(work_dir)) is True
        outside = work_dir / '..' / 'elsewhere2.txt'
        assert _path_safety.is_within_resolved(outside, self._roots(work_dir)) is False

    def test_lexical_path_never_touches_filesystem(self, work_dir):
        got = _path_safety.lexical_path(work_dir / 'x' / '..' / 'y.txt')
        assert got == work_dir / 'y.txt'
