# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import openjiuwen
import openjiuwen.core.session.checkpointer.inmemory  # noqa: F401


def test_importing_inmemory_checkpointer_does_not_pull_pymilvus():
    repo_root = Path(openjiuwen.__file__).resolve().parents[1]
    code = (
        "import sys\n"
        "import openjiuwen.core.session.checkpointer.inmemory\n"
        "assert 'pymilvus' not in sys.modules, "
        "'pymilvus imported eagerly by inmemory checkpointer'\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
