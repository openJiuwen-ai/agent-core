# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Atomic, cross-process storage for extension installation decisions."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import portalocker


def replace_install_file(temporary: Path, target: Path) -> None:
    """Replace the ledger or runtime report while holding the corresponding writer lock."""
    # A Windows reader may briefly hold the old file without FILE_SHARE_DELETE.
    for attempt in range(5):
        try:
            os.replace(temporary, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 4:
                raise
            time.sleep(0.02 * (attempt + 1))


class InstallState:
    """Share one JSON object without letting a writer replace its peers' sections."""

    def __init__(self, path: Path, *, timeout: float = 5.0) -> None:
        self.path = Path(path).expanduser().absolute()
        self.timeout = timeout

    def _lock(self) -> portalocker.Lock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(self.path.suffix + ".lock")
        if self.path.is_symlink() or lock.is_symlink():
            raise ValueError("install state must not be a symbolic link")
        return portalocker.Lock(str(lock), mode="a+b", timeout=self.timeout, check_interval=0.05)

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError("invalid extension install state")
        return data

    def read(self) -> dict[str, Any]:
        """Read a snapshot. A malformed or inaccessible file is never treated as empty."""
        with self._lock():
            return self._read()

    def update(self, change: Callable[[dict[str, Any]], bool | None]) -> dict[str, Any]:
        """Apply a synchronous edit under the lock. Return False from change to skip saving."""
        with self._lock():
            data = self._read()
            if change(data) is not False:
                self._replace(data)
            return data

    def _replace(self, data: dict[str, Any]) -> None:
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            # Verify the temporary file before replacing the previous snapshot.
            json.loads(temporary.read_text(encoding="utf-8"))
            replace_install_file(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
