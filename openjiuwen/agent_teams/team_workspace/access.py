# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Native paths for accessing the team workspace from a local tool."""

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from openjiuwen.core.common.logging import team_logger


def _alias_root() -> Path | None:
    if os.name == "nt":
        # Inherit the ACL of an existing temp directory in the user profile.
        home = Path.home().resolve()
        parent = Path(tempfile.gettempdir()).resolve()
        if not parent.is_relative_to(home):
            local_app_data = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
            parent = (local_app_data / "Temp").resolve()
        if parent == home or not parent.is_relative_to(home) or not parent.is_dir():
            return None
        return parent / "ojt"
    if os.name == "posix":
        parent = Path(tempfile.gettempdir()).resolve()
        info = parent.stat()
        uid = os.getuid()
        if info.st_uid not in (0, uid) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            return None
        return parent / f"ojt-{uid}"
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
        if root is None:
            team_logger.warning("Team workspace short path unavailable: no trusted temporary directory")
            return str(original)
        if not target.is_dir():
            team_logger.debug("Team workspace short path unavailable: workspace directory does not exist")
            return str(original)
        link = _alias_for(root, target)
        if len(str(link)) >= len(str(original)) or not re.fullmatch(r"[A-Za-z0-9_.:/\\-]+", str(link)):
            team_logger.debug("Team workspace short path unavailable: alias is not shorter or shell-safe")
            return str(original)
        if os.name == "nt":
            root.mkdir(exist_ok=True)
        else:
            root.mkdir(mode=0o700, exist_ok=True)
        if not _private_root(root):
            team_logger.warning("Team workspace short path unavailable: unsafe alias directory")
            return str(original)
        if not os.path.lexists(link):
            try:
                if os.name == "nt":
                    try:
                        from _winapi import CreateJunction  # pylint: disable=import-error,import-outside-toplevel
                    except ImportError as exc:
                        raise OSError("Windows junction creation is unavailable") from exc

                    CreateJunction(str(target), str(link))
                else:
                    link.symlink_to(target, target_is_directory=True)
            except FileExistsError:
                pass
        if _link_matches(link, target):
            return str(link)
        team_logger.warning("Team workspace short path unavailable: alias slot already occupied")
    except (OSError, RuntimeError) as exc:
        team_logger.warning(
            "Team workspace short path unavailable: %s (errno=%s, winerror=%s)",
            type(exc).__name__,
            getattr(exc, "errno", None),
            getattr(exc, "winerror", None),
        )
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
