# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from openjiuwen.core.retrieval.lazy_load import (
    _LAZY_ATTRIBUTES,
    _LAZY_DASHSCOPE,
    _LAZY_IMPORT_CACHE,
    _LAZY_OPENAI,
    lazy_load,
)


def test_dashscope_embedding_has_dedicated_lazy_branch():
    assert "DashscopeEmbedding" not in _LAZY_OPENAI
    assert _LAZY_DASHSCOPE == ["DashscopeEmbedding"]
    assert "DashscopeEmbedding" in _LAZY_ATTRIBUTES

    cls = lazy_load("DashscopeEmbedding")
    assert cls is not None
    assert getattr(cls, "__name__", "") == "DashscopeEmbedding"
    assert _LAZY_IMPORT_CACHE["DashscopeEmbedding"] is cls


def test_loading_openai_embedding_does_not_import_dashscope_embedding():
    import openjiuwen

    repo_root = Path(openjiuwen.__file__).resolve().parents[1]
    code = (
        "import sys\n"
        "from openjiuwen.core.retrieval.lazy_load import lazy_load\n"
        "assert lazy_load('OpenAIEmbedding') is not None\n"
        "assert 'openjiuwen.core.retrieval.embedding.dashscope_embedding' not in sys.modules, "
        "'dashscope_embedding imported while loading OpenAIEmbedding'\n"
        "assert lazy_load('DashscopeEmbedding') is not None\n"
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
