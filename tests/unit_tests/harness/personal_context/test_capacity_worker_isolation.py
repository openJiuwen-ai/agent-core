# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional capacity IPC and terminal cleanup cannot obstruct normal work."""

import pytest

from openjiuwen.harness.personal_context import PersonalContext
from openjiuwen.harness.personal_context import context_capacity as capacity


def test_auxiliary_shutdown_failure_still_closes_query_pool(tmp_path, monkeypatch):
    core = PersonalContext(home=tmp_path)

    def fail(_home):
        raise OSError("auxiliary cleanup failed")

    monkeypatch.setattr(capacity, "_cancel_capacity_worker", fail)
    try:
        core.shutdown()
        with pytest.raises(RuntimeError, match="shutdown"):
            core._query_executor.submit(lambda: None)
    finally:
        core._query_executor.shutdown(wait=False, cancel_futures=True)
