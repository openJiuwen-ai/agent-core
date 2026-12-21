# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify real-training harness isolation without contacting any Redis or Docker."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.system_tests.agent_evolving.agent_rl.online import real_training_harness as harness


@pytest.mark.parametrize("url", ["redis://shared/0", "redis://shared/15", "rediss://shared/3"])
def test_external_redis_is_rejected_before_connecting_or_deleting(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    """Neither empty nor RL-only external databases imply this run owns the data."""
    from redis import Redis

    connect = Mock(side_effect=AssertionError("must not contact external Redis"))
    run_process = Mock(side_effect=AssertionError("must not start Docker on rejection"))
    monkeypatch.setattr(Redis, "from_url", connect)
    monkeypatch.setattr(harness.subprocess, "run", run_process)
    monkeypatch.setenv("ONLINE_RL_TRAINING_REDIS_URL", url)
    system = object.__new__(harness.RealOnlineRLTrainingSystem)
    with pytest.raises(RuntimeError, match="exclusive ownership"):
        system._start_redis()
    connect.assert_not_called()
    run_process.assert_not_called()


def test_default_redis_uses_distinct_owned_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent test instances receive different disposable resources."""
    monkeypatch.delenv("ONLINE_RL_TRAINING_REDIS_URL", raising=False)
    names = []

    def docker(command: list[str], **kwargs: object) -> SimpleNamespace:
        if command[1] == "run":
            names.append(command[command.index("--name") + 1])
            return SimpleNamespace(stdout=f"container-{len(names)}")
        assert command[1] == "port"
        return SimpleNamespace(stdout=f"127.0.0.1:{16000 + len(names)}")

    monkeypatch.setattr(harness.subprocess, "run", docker)
    first = object.__new__(harness.RealOnlineRLTrainingSystem)
    second = object.__new__(harness.RealOnlineRLTrainingSystem)
    first._start_redis()
    second._start_redis()
    assert len(set(names)) == 2
    assert first._redis_container != second._redis_container
    assert first._redis_url != second._redis_url
