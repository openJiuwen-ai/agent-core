#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Process helpers shared by the spawned agent process tree tests."""

import contextlib
import os
import signal
import sys
from pathlib import Path
from typing import Optional


def process_is_running(pid: int) -> bool:
    """Return whether *pid* is a live process; on Linux a process awaiting reaping does not count."""
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return False
        return stat.rsplit(")", 1)[1].split()[0] not in {"Z", "X"}
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill_if_running(pid: Optional[int]) -> None:
    """Safety net so that a failing assertion never leaks a process."""
    if pid is not None and process_is_running(pid):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
