# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Lock identity and walker identity must fold directory aliases without realpath.

Both derivations moved off ``Path.resolve()`` (a native resolve-path-by-handle
call that can raise ``WinError 998`` or block on filter-driver filesystems) to
``os.stat`` based ``(st_dev, st_ino)``.  These tests pin that two names for one
directory still produce the same identity, and that a resolution failure no
longer leaks out of the walker.
"""

import os
import pathlib
import tempfile

import pytest


def _make_link(link: pathlib.Path, target: pathlib.Path) -> bool:
    """Create a directory link; returns False when the platform refuses."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError, AttributeError):
        import subprocess

        created = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link), str(target)],
            capture_output=True,
            text=True,
        )
        return created.returncode == 0


@pytest.fixture
def work_dir():
    path = pathlib.Path(tempfile.mkdtemp())
    yield path
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def test_lock_key_is_shared_by_directory_alias(work_dir):
    """real/a.txt and link/a.txt (link -> real) must share one lock database."""
    from openjiuwen.core.sys_operation.local._rw_lock_manager import ReadWriteLockManager

    real = work_dir / 'real'
    real.mkdir()
    (real / 'a.txt').write_text('x', encoding='utf-8')
    link = work_dir / 'link'
    if not _make_link(link, real):
        pytest.skip('directory links unavailable in this environment')

    real_lock = ReadWriteLockManager.get_lock_file(real / 'a.txt')
    alias_lock = ReadWriteLockManager.get_lock_file(link / 'a.txt')
    assert real_lock == alias_lock


def test_lock_key_stable_before_and_after_file_creation(work_dir):
    """The key must not switch identity when the file appears."""
    from openjiuwen.core.sys_operation.local._rw_lock_manager import ReadWriteLockManager

    target = work_dir / 'created.txt'
    before = ReadWriteLockManager.get_lock_file(target)
    target.write_text('x', encoding='utf-8')
    after = ReadWriteLockManager.get_lock_file(target)
    assert before == after


def test_lock_path_needs_no_realpath(monkeypatch, work_dir):
    """Lock identity must work while native resolution raises."""
    from openjiuwen.core.sys_operation.local._rw_lock_manager import ReadWriteLockManager

    def _boom(self, strict=False):
        raise OSError(998, 'The memory location accessed is invalid')

    monkeypatch.setattr(pathlib.Path, 'resolve', _boom)
    target = work_dir / 'a.txt'
    assert ReadWriteLockManager.get_lock_file(target) is not None


def test_identity_key_folds_directory_alias(work_dir):
    from openjiuwen.core.sys_operation.local import _path_safety

    real = work_dir / 'real'
    real.mkdir()
    (real / 'a.txt').write_text('x', encoding='utf-8')
    link = work_dir / 'link'
    if not _make_link(link, real):
        pytest.skip('directory links unavailable in this environment')

    assert _path_safety.path_identity_key(real / 'a.txt') == _path_safety.path_identity_key(
        link / 'a.txt'
    )


def test_degraded_resolution_logs_warning(monkeypatch, caplog, work_dir):
    """A failed native resolution must be recorded, not silent."""
    import logging

    from openjiuwen.core.sys_operation.local import _path_safety

    def _boom(self, strict=False):
        raise OSError(998, 'The memory location accessed is invalid')

    monkeypatch.setattr(pathlib.Path, 'resolve', _boom)
    with caplog.at_level(logging.WARNING):
        _path_safety.safe_resolve(work_dir / 'a.txt')
    assert any('degraded' in rec.getMessage() for rec in caplog.records)


def test_walker_identity_never_calls_realpath(monkeypatch, work_dir):
    """The skill walker identity must not invoke os.path.realpath at all."""
    from openjiuwen.harness.tools.skills import skill_tool as st

    def _boom(*args, **kwargs):
        raise AssertionError('os.path.realpath must not be called on the walker path')

    monkeypatch.setattr(os.path, 'realpath', _boom)
    directory = work_dir / 'cyclic'
    directory.mkdir()
    dirs = [('loop', str(directory / 'loop'))]
    files = [('SKILL.md', str(directory / 'SKILL.md'))]
    identity = st._listing_identity(str(directory), (dirs, files))
    assert identity


def test_tree_walker_folds_symlink_cycle(work_dir):
    """directory_tree must show the link back to an ancestor only once."""
    from openjiuwen.harness.tools.skills import skill_tool as st

    root = work_dir / 'cyclic'
    root.mkdir()
    (root / 'SKILL.md').write_text('# body', encoding='utf-8')
    loop_dir = root / 'loop'
    loop_dir.mkdir()
    if not _make_link(loop_dir / 'back', root):
        pytest.skip('directory links unavailable in this environment')

    class _Fs:
        async def list_directories(self, path, recursive=False):
            base = pathlib.Path(path)
            items = []
            if str(base) == str(loop_dir / 'back'):
                items = [
                    SimpleItem('loop', str(loop_dir / 'back' / 'loop')),
                ]
            elif str(base) == str(root):
                items = [SimpleItem('loop', str(loop_dir))]
            elif str(base) == str(loop_dir):
                items = [SimpleItem('back', str(loop_dir / 'back'))]
            return SimpleResult(items)

        async def list_files(self, path, recursive=False):
            base = pathlib.Path(path)
            items = []
            if str(base) == str(root) or str(base) == str(loop_dir / 'back'):
                items = [SimpleItem('SKILL.md', str(base / 'SKILL.md'))]
            return SimpleResult(items)

    out = [f'{root.name}/']
    import asyncio

    asyncio.run(
        st._append_skill_tree_lines(
            _Fs(),
            str(root),
            '',
            max_depth=4,
            dir_depth=0,
            out=out,
            max_lines=200,
            visited=set(),
            cache={},
        )
    )
    tree = '\n'.join(out)
    assert tree.count('back/') == 1, tree


class SimpleItem:
    def __init__(self, name, path):
        self.name = name
        self.path = path
        self.is_directory = False


class SimpleResult:
    def __init__(self, items):
        self.code = 0
        self.message = 'ok'
        from types import SimpleNamespace

        self.data = SimpleNamespace(list_items=items)
