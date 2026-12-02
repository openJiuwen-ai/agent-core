# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Native paths for accessing the team workspace from a local tool."""

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path


def _alias_root() -> Path | None:
    if os.name == "nt":
        # Use the current user's private temp tree and its inherited ACL.
        parent = Path(tempfile.gettempdir()).resolve()
        if not parent.is_relative_to(Path.home().resolve()):
            return None
        return parent / "ojt"
    if os.name == "posix":
        return Path("/tmp") / f"ojt-{os.getuid()}"
    return None


def _private_root(root: Path) -> bool:
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        return False
    if os.name == "nt":
        return info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT == 0
    return info.st_uid == os.getuid() and info.st_mode & 0o077 == 0


def _link_matches(link: Path, target: Path) -> bool:
    info = link.lstat()
    is_link = stat.S_ISLNK(info.st_mode) or (
        os.name == "nt" and info.st_reparse_tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    )
    return is_link and link.resolve() == target


def _alias_for(root: Path, target: Path) -> Path:
    key = hashlib.sha256(os.fsencode(os.path.normcase(target))).hexdigest()[:16]
    return root / key


def team_workspace_access_path(workspace_path: str) -> str:
    """Return a stable, short OS path to an existing local team workspace.

    The workspace stays at its original location. If the current user cannot
    create a private link or verify its target, return the real absolute path.
    """
    original = Path(os.path.abspath(os.path.expanduser(workspace_path)))
    try:
        target = original.resolve()
        root = _alias_root()
        if root is None or not target.is_dir():
            return str(original)
        link = _alias_for(root, target)
        if len(str(link)) >= len(str(original)) or not re.fullmatch(r"[A-Za-z0-9_.:/\\-]+", str(link)):
            return str(original)
        root.mkdir(mode=0o700, exist_ok=True)
        if not _private_root(root):
            return str(original)
        if not os.path.lexists(link):
            try:
                if os.name == "nt":
                    import _winapi  # pylint: disable=import-error,import-outside-toplevel

                    _winapi.CreateJunction(str(target), str(link))
                else:
                    link.symlink_to(target, target_is_directory=True)
            except FileExistsError:
                pass
        if _link_matches(link, target):
            return str(link)
    except (ImportError, OSError, RuntimeError):
        pass
    return str(original)


def remove_team_workspace_alias(workspace_path: str | Path) -> None:
    """Remove the verified link itself before the workspace is deleted."""
    try:
        root = _alias_root()
        if root is None or not _private_root(root):
            return
        target = Path(workspace_path).expanduser().resolve()
        link = _alias_for(root, target)
        if _link_matches(link, target):
            if link.is_symlink():
                link.unlink()
            else:
                link.rmdir()
    except (OSError, RuntimeError):
        pass
