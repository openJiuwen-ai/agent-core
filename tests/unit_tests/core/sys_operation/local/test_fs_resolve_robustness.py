# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Robustness of path resolution and sandbox containment.

Two invariants are pinned here:

1. ``_resolve_path`` must not depend on native symlink resolution
   (``ntpath.realpath`` on Windows) to return a usable path.  That call can
   raise ``WinError 998`` (ERROR_NOACCESS) or block when a filter driver is
   in the stack, and it sits on the hot path of every ``read_file`` /
   ``list_files`` call.
2. Sandbox containment must survive that degradation.  Resolution is the sole
   basis for the containment check when it succeeds; the lexical view is
   consulted only when resolution failed.  The two views are never OR-ed
   together, because accepting either one lets a symlink that lives inside
   the sandbox reach a target outside it.

Note on fixtures: these tests must not request ``tmp_path`` (or anything that
resolves paths) while ``Path.resolve`` is patched.  pytest resolves its own
base temp directory during fixture setup, so patching first would break the
fixture rather than the code under test.
"""

import os
import pathlib
import tempfile

import pytest

from openjiuwen.core.sys_operation.local.fs_operation import FsOperation


@pytest.fixture
def work_dir():
    """Plain temporary directory, created without ``Path.resolve``."""
    path = pathlib.Path(tempfile.mkdtemp())
    yield path
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def _make_op(sandbox_root=None):
    """Build an FsOperation without running the heavy constructor."""
    op = FsOperation.__new__(FsOperation)
    if sandbox_root is None:
        op._run_config = type('Cfg', (), {'restrict_to_sandbox': False})()
    else:
        op._run_config = type(
            'Cfg', (), {'restrict_to_sandbox': True, 'sandbox_root': [str(sandbox_root)]}
        )()
    return op


@pytest.fixture
def realpath_error(monkeypatch):
    """Make ``Path.resolve`` raise the Windows ERROR_NOACCESS error."""

    def _boom(self, strict=False):
        raise OSError(998, 'The memory location accessed is invalid')

    monkeypatch.setattr(pathlib.Path, 'resolve', _boom)


@pytest.fixture
def realpath_raises_runtime(monkeypatch):
    """Make ``Path.resolve`` raise a non-OSError, as a defensive check."""

    def _boom(self, strict=False):
        raise RuntimeError('resolve unavailable')

    monkeypatch.setattr(pathlib.Path, 'resolve', _boom)


class TestSafeResolve:
    def test_returns_absolute_path_when_realpath_fails(self, realpath_error, work_dir):
        result = FsOperation._safe_resolve(work_dir / 'some' / 'file.txt')
        assert pathlib.Path(result).is_absolute()

    def test_returns_absolute_path_on_non_oserror(self, realpath_raises_runtime, work_dir):
        result = FsOperation._safe_resolve(work_dir / 'other.txt')
        assert pathlib.Path(result).is_absolute()

    def test_normal_path_still_resolves(self, work_dir):
        assert FsOperation._safe_resolve(work_dir) == work_dir.resolve()


class TestResolvePathRobustness:
    def test_resolve_path_does_not_require_realpath(self, realpath_error, work_dir):
        """No sandbox: the hot path returns a path even with broken realpath."""
        op = _make_op()
        resolved = op._resolve_path(str(work_dir / 'todo' / 'x.json'))
        assert pathlib.Path(resolved).is_absolute()
        assert str(resolved).endswith(os.path.join('todo', 'x.json'))

    def test_inside_sandbox_allowed_when_realpath_fails(self, realpath_error, work_dir):
        """Degraded resolution must not reject a legitimately contained path."""
        op = _make_op(work_dir)
        resolved = op._resolve_path(str(work_dir / 'inside.txt'))
        assert pathlib.Path(resolved).is_absolute()

    def test_outside_sandbox_rejected(self, work_dir):
        """Baseline containment check on the normal (resolving) path."""
        from openjiuwen.core.common.exception.errors import BaseError

        allowed = work_dir / 'allowed'
        allowed.mkdir()
        outside = work_dir / 'outside.txt'
        outside.write_text('secret', encoding='utf-8')
        op = _make_op(allowed)
        with pytest.raises(BaseError):
            op._resolve_path(str(outside))

    def test_outside_sandbox_rejected_when_realpath_fails(self, realpath_error, work_dir):
        """The degraded (lexical) view must still reject an escaping path.

        This is the security half of the degradation: without resolution the
        check loses precision, but it must not lose the ability to refuse a
        target that is plainly outside the root.
        """
        from openjiuwen.core.common.exception.errors import BaseError

        allowed = work_dir / 'allowed'
        allowed.mkdir()
        outside = work_dir / 'outside.txt'
        outside.write_text('secret', encoding='utf-8')
        op = _make_op(allowed)
        with pytest.raises(BaseError):
            op._resolve_path(str(outside))


class TestSandboxSymlinkContainment:
    """A link inside the sandbox must not launder access to an outside target."""

    @staticmethod
    def _symlink_or_skip(link: pathlib.Path, target: pathlib.Path):
        try:
            os.symlink(target, link, target_is_directory=target.is_dir())
        except (OSError, NotImplementedError, AttributeError) as exc:
            pytest.skip(f'symlinks unavailable in this environment: {exc}')

    def test_link_to_directory_outside_is_rejected(self, work_dir):
        from openjiuwen.core.common.exception.errors import BaseError

        allowed = work_dir / 'allowed'
        outside = work_dir / 'outside'
        allowed.mkdir()
        outside.mkdir()
        (outside / 'secret.txt').write_text('secret', encoding='utf-8')
        self._symlink_or_skip(allowed / 'link', outside)

        op = _make_op(allowed)
        with pytest.raises(BaseError):
            op._resolve_path(str(allowed / 'link' / 'secret.txt'))

    def test_link_to_file_outside_is_rejected(self, work_dir):
        from openjiuwen.core.common.exception.errors import BaseError

        allowed = work_dir / 'allowed'
        allowed.mkdir()
        secret = work_dir / 'secret.txt'
        secret.write_text('secret', encoding='utf-8')
        self._symlink_or_skip(allowed / 'link.txt', secret)

        op = _make_op(allowed)
        with pytest.raises(BaseError):
            op._resolve_path(str(allowed / 'link.txt'))

    def test_link_inside_sandbox_is_allowed(self, work_dir):
        allowed = work_dir / 'allowed'
        allowed.mkdir()
        target = allowed / 'real.txt'
        target.write_text('ok', encoding='utf-8')
        self._symlink_or_skip(allowed / 'link.txt', target)

        op = _make_op(allowed)
        resolved = op._resolve_path(str(allowed / 'link.txt'))
        assert pathlib.Path(resolved).is_absolute()


class TestIsWithinResolved:
    """The containment helper decides from one view; roots must be resolved.

    Production derives the roots with ``FsOperation._safe_resolve`` before
    calling the helper, so the tests do the same: on macOS the temp dir is
    ``/var/folders/...`` while a resolved candidate is
    ``/private/var/folders/...``, and comparing a resolved candidate against
    an unresolved root would fail there.
    """

    def _roots(self, work_dir):
        return [FsOperation._safe_resolve(work_dir)]

    def test_inside_root(self, work_dir):
        assert (
            FsOperation._is_within_resolved(work_dir / 'a.txt', self._roots(work_dir))
            is True
        )

    def test_outside_root(self, work_dir):
        outside = work_dir / '..' / f'{work_dir.name}-outside.txt'
        assert (
            FsOperation._is_within_resolved(outside, self._roots(work_dir)) is False
        )

    def test_unresolvable_inside_root(self, realpath_error, work_dir):
        assert (
            FsOperation._is_within_resolved(work_dir / 'a.txt', self._roots(work_dir))
            is True
        )

    def test_unresolvable_outside_root(self, realpath_error, work_dir):
        outside = work_dir / '..' / f'{work_dir.name}-outside2.txt'
        assert (
            FsOperation._is_within_resolved(outside, self._roots(work_dir)) is False
        )

    def test_degraded_branch_logs_a_warning(self, realpath_error, work_dir, caplog):
        """A degraded containment check must be observable, not silent."""
        import logging

        with caplog.at_level(logging.WARNING):
            FsOperation._is_within_resolved(work_dir / 'a.txt', self._roots(work_dir))
        assert any('degraded' in rec.getMessage() for rec in caplog.records)

    def test_symlinked_root_still_allows_children_when_resolution_fails(
        self, realpath_error, work_dir
    ):
        """A symlinked root must not reject its own child under degradation.

        macOS ``/var`` -> ``/private/var`` and a Windows workspace junction are
        the same shape: the root resolves to a different path, and when the
        candidate cannot be resolved the lexical root form must be consulted.
        """
        real = work_dir / 'real'
        real.mkdir()
        root_link = work_dir / 'root_link'
        try:
            os.symlink(real, root_link, target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            import subprocess

            created = subprocess.run(
                ['cmd', '/c', 'mklink', '/J', str(root_link), str(real)],
                capture_output=True,
                text=True,
            )
            if created.returncode != 0:
                pytest.skip('links unavailable')
        resolved_roots = [FsOperation._safe_resolve(root_link)]
        allowed = FsOperation._is_within_resolved(
            root_link / 'a.txt', resolved_roots, lexical_roots=[root_link]
        )
        assert allowed is True
        rejected = FsOperation._is_within_resolved(
            work_dir / 'outside.txt', resolved_roots, lexical_roots=[root_link]
        )
        assert rejected is False


class TestListIsLexical:
    """Listings must not resolve symlinks on the hot path.

    ``list_files`` / ``list_directories`` sit on the path of every tool call;
    a native ``realpath`` there is what can block or raise ``WinError 998`` on
    Windows.  Children therefore inherit the queried (lexical) directory.
    Cycle folding is the caller's job -- the skill walker canonicalizes a
    directory's identity itself (see ``skill_tool._listing_identity``).
    """

    @staticmethod
    def _spec(path):
        return type(
            'Spec',
            (),
            {
                'path': str(path),
                'recursive': False,
                'max_depth': 1,
                'include_files': True,
                'include_dirs': True,
                'file_types': None,
                'sort_by': 'name',
                'sort_descending': False,
            },
        )()

    def test_children_share_the_queried_parent(self, work_dir):
        target = work_dir / 'a' / 'b'
        target.mkdir(parents=True)
        (target / 'x.txt').write_text('x', encoding='utf-8')
        (target / 'y').mkdir()

        op = _make_op()
        items = op._list_items_internal_sync(self._spec(target))
        parents = {str(pathlib.Path(item.path).parent) for item in items}
        assert parents == {str(target)}

    def test_listing_survives_broken_realpath(self, realpath_error, work_dir):
        target = work_dir / 'c'
        target.mkdir()
        (target / 'z.txt').write_text('z', encoding='utf-8')

        op = _make_op()
        items = op._list_items_internal_sync(self._spec(target))
        assert len(items) >= 1

    def test_walker_folds_link_cycle_onto_ancestor_identity(self, work_dir):
        """Cycle folding now lives in the walker, not in the listing."""
        from openjiuwen.harness.tools.skills.skill_tool import _listing_identity

        target = work_dir / 'cyclic'
        target.mkdir()
        (target / 'SKILL.md').write_text('# body', encoding='utf-8')
        loop_dir = target / 'loop'
        loop_dir.mkdir()
        back = loop_dir / 'back'
        try:
            os.symlink(target, back, target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError) as exc:
            # Windows without developer mode / root: try a junction, which is
            # resolved the same way for identity purposes.
            import subprocess

            created = subprocess.run(
                ['cmd', '/c', 'mklink', '/J', str(back), str(target)],
                capture_output=True,
                text=True,
            )
            if created.returncode != 0:
                pytest.skip(f'links unavailable: {exc}')

        op = _make_op()

        def _identity(items, directory):
            dirs = [(item.name, item.path) for item in items if item.is_directory]
            files = [(item.name, item.path) for item in items if not item.is_directory]
            return _listing_identity(str(directory), (dirs, files))

        id_root = _identity(op._list_items_internal_sync(self._spec(target)), target)
        id_link = _identity(op._list_items_internal_sync(self._spec(back)), back)
        assert id_link == id_root
