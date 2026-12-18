# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Safe local I/O for PCS candidate and published workspaces."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ntpath
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, TypeVar

from openjiuwen.core.common.exception.errors import BaseError

from .path_safety import is_reparse_point
from .status_codes import StatusCode, build_error

_T = TypeVar("_T")


def _managed_path_error(message: str) -> BaseError:
    return build_error(StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR, error_msg=message)


async def cancel_safe_to_thread(
    function: Callable[..., _T],
    /,
    *args: object,
    **kwargs: object,
) -> _T:
    """Wait for thread I/O to settle before propagating caller cancellation."""

    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
        except BaseException:
            if cancellation is None:
                raise
    if cancellation is not None:
        with contextlib.suppress(BaseException):
            task.result()
        raise cancellation
    return task.result()


def workspace_digest(value: str) -> str:
    # Keep managed Windows paths comfortably below MAX_PATH while retaining
    # enough entropy for the bounded, local first-version store.
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def extended_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    absolute = str(path.absolute())
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path(ntpath.join("\\\\?\\UNC", absolute[2:]))
    drive, tail = ntpath.splitdrive(absolute)
    namespace_root = f"\\\\?\\{drive}\\"
    return Path(ntpath.join(namespace_root, tail.lstrip("\\/")))


def path_exists(path: Path) -> bool:
    return extended_path(path).exists()


def path_is_file(path: Path) -> bool:
    return extended_path(path).is_file()


def path_is_dir(path: Path) -> bool:
    return extended_path(path).is_dir()


def is_managed_tree_link(path: Path) -> bool:
    """Use the same filesystem form as managed-tree reads and writes."""
    target = extended_path(path)
    return target.is_symlink() or is_reparse_point(target)


def walk_tree_paths(root: Path) -> Iterable[Path]:
    """Yield descendants deterministically without dropping Windows long paths."""

    if not path_exists(root):
        return
    extended_root = extended_path(root)
    for current, directories, files in os.walk(extended_root, followlinks=False):
        directories.sort(key=lambda value: (value.casefold(), value))
        files.sort(key=lambda value: (value.casefold(), value))
        relative_parent = Path(current).relative_to(extended_root)
        parent = root.joinpath(*relative_parent.parts)
        for name in directories:
            yield parent / name
        for name in files:
            yield parent / name


def replace_path(source: Path, target: Path) -> None:
    target_parent = extended_path(target.parent)
    target_parent.mkdir(parents=True, exist_ok=True)
    os.replace(extended_path(source), extended_path(target))


def atomic_write(path: Path, data: bytes) -> None:
    target = extended_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".tmp-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()


def assert_plain_tree(root: Path) -> None:
    assert_plain_path(root)
    if is_managed_tree_link(root):
        raise _managed_path_error("managed directory must not contain symlinks")
    if not path_exists(root):
        return
    for current, directories, files in os.walk(extended_path(root), followlinks=False):
        current_path = Path(current)
        for name in [*directories, *files]:
            if is_managed_tree_link(current_path / name):
                raise _managed_path_error("managed directory must not contain symlinks")


def assert_plain_path(path: Path) -> None:
    """Reject symlinks in an existing managed path or any of its parents."""
    current = path
    while True:
        if is_managed_tree_link(current):
            raise _managed_path_error("managed path must not traverse symlinks")
        parent = current.parent
        if parent == current:
            return
        current = parent


def copy_tree(source: Path, target: Path) -> None:
    if not path_exists(source):
        extended_path(target).mkdir(parents=True, exist_ok=True)
        return
    assert_plain_tree(source)
    shutil.copytree(
        extended_path(source),
        extended_path(target),
        dirs_exist_ok=True,
        symlinks=False,
    )


def remove_tree_entry(path: Path) -> None:
    if is_managed_tree_link(path) or path_is_file(path):
        os.unlink(extended_path(path))
    elif path_is_dir(path):
        remove_tree(path)


def _retry_readonly_removal(
    function: Any,
    path: str,
    exc_info: tuple[type[BaseException], BaseException, Any],
) -> None:
    error = exc_info[1]
    if not isinstance(error, PermissionError):
        raise error
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode):
            raise error
        os.chmod(path, stat.S_IWRITE)
        function(path)
    except OSError:
        raise error from None


def remove_tree(path: Path) -> None:
    try:
        shutil.rmtree(path, onerror=_retry_readonly_removal)
    except OSError as exc:
        if (
            not isinstance(exc, FileNotFoundError)
            and getattr(exc, "winerror", None) not in (3, 145, 206)
        ):
            raise
        if not path_exists(path) and not is_managed_tree_link(path):
            return
        shutil.rmtree(extended_path(path), onerror=_retry_readonly_removal)


def is_program_description(relative: str | Path) -> bool:
    # Every directory-level description is program metadata rather than a
    # document page.  Filesystem Agent is allowed to curate these files, but
    # they must never participate in the provenance/page contract.
    return Path(relative).name.casefold() == "description.md"


def ordinary_page_count(directory: Path) -> int:
    target = extended_path(directory)
    if not target.exists():
        return 0
    if target.is_symlink() or not target.is_dir():
        raise _managed_path_error("Context directory capacity target is invalid")
    try:
        ordinary_page_counts = []
        for matched_entry in target.iterdir():
            if matched_entry.suffix.casefold() != ".md":
                continue
            if matched_entry.name.casefold() == "description.md":
                continue
            if not (path_is_file(directory / matched_entry.name)):
                continue
            if is_managed_tree_link(directory / matched_entry.name):
                continue
            ordinary_page_counts.append(1)
        return sum(ordinary_page_counts)
    except OSError as exc:
        raise _managed_path_error("Context directory capacity could not be inspected") from exc


def direct_subdirectory_count(directory: Path) -> int:
    target = extended_path(directory)
    if not target.exists():
        return 0
    if is_managed_tree_link(directory) or not path_is_dir(directory):
        raise _managed_path_error("Context directory capacity target is invalid")
    try:
        return sum(1 for child in target.iterdir() if path_is_dir(child) and not is_managed_tree_link(child))
    except OSError as exc:
        raise _managed_path_error("Context directory capacity could not be inspected") from exc


def ordinary_pages(context_root: Path) -> list[Path]:
    assert_plain_tree(context_root)
    ordinary_pages = []
    for matched_page in walk_tree_paths(context_root):
        if matched_page.suffix.casefold() != ".md":
            continue
        if matched_page.name.casefold() == "description.md":
            continue
        if not (path_is_file(matched_page)):
            continue
        if is_managed_tree_link(matched_page):
            continue
        ordinary_pages.append(matched_page)
    return sorted(
        ordinary_pages,
        key=lambda path: path.relative_to(context_root).as_posix(),
    )


def snapshot(root: Path) -> dict[str, tuple[int, str]]:
    """Record managed files before an Agent attempt so silent edits are rejected."""

    if not path_exists(root):
        return {}
    assert_plain_tree(root)
    result: dict[str, tuple[int, str]] = {}
    for path in walk_tree_paths(root):
        if not path_is_file(path) or is_managed_tree_link(path):
            continue
        try:
            data_hash = hash_file(path)
            size = extended_path(path).stat().st_size
        except OSError as exc:
            raise _managed_path_error("managed file could not be inspected") from exc
        result[path.relative_to(root).as_posix()] = (size, data_hash)
    return result


def changed_markdown_paths(
    context_root: Path,
    baseline: Mapping[str, tuple[int, str]],
) -> set[str]:
    """Return created, removed, or materially changed Context Markdown paths."""

    current = snapshot(context_root)
    changed = {
        relative
        for relative, fingerprint in current.items()
        if relative.casefold().endswith(".md") and baseline.get(relative) != fingerprint
    }
    changed.update(
        relative for relative in baseline if relative.casefold().endswith(".md") and relative not in current
    )
    return changed


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with extended_path(path).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise _managed_path_error("managed file could not be read") from exc
    return digest.hexdigest()


def record_relocations(relocations: dict[str, str] | None, mapping: Mapping[str, str]) -> None:
    """Compose successful candidate moves back to their original paths."""
    if relocations is None:
        return
    previous_targets = set(relocations.values())
    for original, current in list(relocations.items()):
        relocations[original] = mapping.get(current, current)
    for old, new in mapping.items():
        if old in previous_targets:
            continue
        if relocations.get(old, old) != old:
            # The source path already tracks another page's move. A page that
            # now occupies it is a different page and must not erase that record.
            continue
        relocations[old] = new
