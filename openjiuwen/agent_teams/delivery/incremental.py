"""Explicit repository overlays. The source tree is never a publish target."""
from pathlib import Path
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager

from .freezer import _normalize_relative, _sha256_file

_EXCLUDED = {".git", ".hg", ".svn", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ssh"}


def checked_path(root, name):
    if not isinstance(name, str) or name == "." or _normalize_relative(name) != name:
        raise ValueError(f"Invalid repository path: {name!r}")
    path = root / name
    if path.resolve() != path or path.is_symlink():
        raise ValueError(f"Repository symlinks not supported: {name!r}")
    return path


def baseline(project, source, deleted, declared):
    project = Path(project).resolve(strict=True)
    repo = checked_path(project, source)
    if not repo.is_dir() or _EXCLUDED.intersection(Path(source).parts):
        raise ValueError("inherit_from must select an existing project subdirectory")
    hashes = {}

    def fail(error):
        raise error

    for base, dirs, files in os.walk(repo, onerror=fail):
        dirs[:] = [name for name in dirs if name not in _EXCLUDED]
        for name in dirs + files:
            path = Path(base) / name
            if path.is_symlink():
                raise ValueError(f"Unsupported repository symlink: {path.relative_to(repo)}")
        for name in files:
            path = Path(base) / name
            rel = path.relative_to(repo).as_posix()
            if name == ".env" or name.startswith(".env.") or name.endswith((".pem", ".key", ".pyc")):
                continue
            checked_path(repo, rel)
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError(f"Non-regular baseline file: {rel}")
            hashes[rel] = _sha256_file(path)
    for name in deleted:
        checked_path(repo, name)
        if name not in hashes or name in declared:
            raise ValueError(f"Deletion must identify a baseline-only file: {name}")
    return str(repo), hashes


@contextmanager
def merged_tree(reg):
    """Build a fresh copy per round. Only approved deltas can replace originals."""
    source = Path(reg.baseline_root)
    author = Path(reg.output_root).resolve(strict=True)
    declared = set(reg.required_paths + reg.extra_publish_paths)
    with tempfile.TemporaryDirectory(prefix="delivery-merge-") as tmp:
        merged = Path(tmp)
        for name, digest in reg.baseline_hashes.items():
            original = checked_path(source, name)
            if not original.is_file() or _sha256_file(original) != digest:
                raise ValueError(f"Baseline changed after registration: {name}")
            if name in reg.deleted_paths:
                continue
            target = merged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
            if _sha256_file(target) != digest:
                raise ValueError(f"Baseline changed during merge: {name}")
        unexpected = []
        for path in author.rglob("*"):
            name = path.relative_to(author).as_posix()
            if path.is_symlink():
                raise ValueError(f"Unsupported staging symlink: {name}")
            if path.is_dir():
                continue
            if not path.is_file():
                raise ValueError(f"Invalid staged file: {name}")
            if name not in declared:
                if name in reg.deleted_paths or reg.baseline_hashes.get(name) != _sha256_file(path):
                    unexpected.append(name)
                continue
            target = checked_path(merged, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        if unexpected:
            raise ValueError(f"未声明或已标记删除，未送审：{sorted(unexpected)}。移出暂存区或请 Leader 确认清单。")
        missing = sorted(name for name in reg.required_paths if not (author / name).is_file())
        if missing:
            raise ValueError(f"Missing declared edits in staging: {missing}")
        yield merged


def freeze_overlay(reg, **kwargs):
    from .freezer import freeze_candidate
    with merged_tree(reg) as root:
        kwargs["output_root"] = root
        kwargs["extra_publish_paths"] = sorted(
            (set(reg.extra_publish_paths) | set(reg.baseline_hashes)) - set(reg.deleted_paths)
        )
        return freeze_candidate(**kwargs)
