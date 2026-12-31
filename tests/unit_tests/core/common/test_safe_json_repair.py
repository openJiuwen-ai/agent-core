# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the json_repair safety guard (OSS-05 / GHSA-xf7x-x43h-rpqh)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.common import safe_json_repair
from openjiuwen.core.common.safe_json_repair import (
    DEFAULT_MAX_CHARS,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_CHARS_ENV,
    TIMEOUT_ENV,
    safe_repair_json,
    safe_repair_loads,
)


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MAX_CHARS_ENV, raising=False)
    monkeypatch.delenv(TIMEOUT_ENV, raising=False)


def test_importing_guard_does_not_import_json_repair_eagerly() -> None:
    repo_root = Path(safe_json_repair.__file__).resolve().parents[3]
    code = (
        "import sys\n"
        "import openjiuwen.core.common.safe_json_repair as guard\n"
        "assert 'json_repair' not in sys.modules, 'json_repair imported eagerly'\n"
        "assert guard.safe_repair_loads('{\"a\": 1,}') == {'a': 1}\n"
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


def test_safe_repair_loads_keeps_normal_repair_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)

    assert safe_repair_loads('{"a": 1}') == {"a": 1}
    assert safe_repair_loads('{"a": 1,}') == {"a": 1}
    assert safe_repair_loads('{"a": "unterminated}') == {"a": "unterminated"}


def test_safe_repair_json_keeps_normal_repair_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)

    repaired_text = safe_repair_json('{"a": 1,}', return_objects=False)
    assert isinstance(repaired_text, str)
    assert json.loads(repaired_text) == {"a": 1}

    repaired_obj = safe_repair_json('{"a": 1,}', return_objects=True)
    assert repaired_obj == {"a": 1}


def test_oversized_input_skips_json_repair_and_returns_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_env(monkeypatch)
    payload = "{" + ("x" * (DEFAULT_MAX_CHARS + 10))

    with patch("json_repair.loads") as mocked_loads:
        started = time.perf_counter()
        result = safe_repair_loads(payload)
        elapsed = time.perf_counter() - started

    mocked_loads.assert_not_called()
    assert result is None
    assert elapsed < 0.5, f"oversized input took {elapsed:.3f}s; expected cheap reject"
    assert any("exceeds max_chars" in record.getMessage() for record in caplog.records)


def test_oversized_repair_json_returns_failure_sentinels(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    payload = "{" + ("x" * 128)

    with patch("json_repair.repair_json") as mocked_repair:
        assert safe_repair_json(payload, return_objects=True, max_chars=64) is None
        assert safe_repair_json(payload, return_objects=False, max_chars=64) == ""

    mocked_repair.assert_not_called()


def test_boundary_input_at_limit_is_repaired(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    at_limit = '{"a":1,}'
    assert len(at_limit) == 8

    assert safe_repair_loads(at_limit, max_chars=8) == {"a": 1}
    assert safe_repair_loads(at_limit, max_chars=7) is None


def test_timeout_returns_failure_quickly(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_env(monkeypatch)

    def _slow(_content):
        time.sleep(0.6)
        return {"late": True}

    fake_module = SimpleNamespace(loads=_slow, repair_json=lambda *a, **k: _slow(None))
    monkeypatch.setattr(safe_json_repair, "_get_json_repair", lambda: fake_module)

    started = time.perf_counter()
    result = safe_repair_loads("{}", timeout=0.05)
    elapsed = time.perf_counter() - started

    assert result is None
    assert elapsed < 0.4, f"timeout path took {elapsed:.3f}s; expected fail-fast"
    assert any("timeout" in record.getMessage() for record in caplog.records)


def test_repair_exception_is_swallowed_and_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_env(monkeypatch)

    def _boom(_content):
        raise ValueError("bad input")

    fake_module = SimpleNamespace(loads=_boom, repair_json=lambda *a, **k: _boom(None))
    monkeypatch.setattr(safe_json_repair, "_get_json_repair", lambda: fake_module)

    with caplog.at_level(logging.WARNING):
        assert safe_repair_loads("{}") is None
        assert safe_repair_json("{}", return_objects=True) is None
        assert safe_repair_json("{}", return_objects=False) == ""

    assert any("failed: ValueError" in record.getMessage() for record in caplog.records)


def test_non_string_input_returns_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_env(monkeypatch)
    mocked = MagicMock()
    monkeypatch.setattr(safe_json_repair, "_get_json_repair", lambda: mocked)

    assert safe_repair_loads(None) is None
    assert safe_repair_json(123, return_objects=False) == ""
    assert safe_repair_json(123, return_objects=True) is None

    mocked.loads.assert_not_called()
    mocked.repair_json.assert_not_called()
    assert any("unsupported input type" in record.getMessage() for record in caplog.records)


def test_env_overrides_limit_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAX_CHARS_ENV, "64")
    monkeypatch.setenv(TIMEOUT_ENV, "0.5")

    assert safe_json_repair._resolve_max_chars(None) == 64
    assert safe_json_repair._resolve_timeout(None) == 0.5
    assert safe_repair_loads("{" + ("x" * 128)) is None

    # 非正值 / 非法值回退默认，不允许关闭保护
    monkeypatch.setenv(MAX_CHARS_ENV, "0")
    monkeypatch.setenv(TIMEOUT_ENV, "not-a-number")
    assert safe_json_repair._resolve_max_chars(None) == DEFAULT_MAX_CHARS
    assert safe_json_repair._resolve_timeout(None) == DEFAULT_TIMEOUT_SECONDS
    assert safe_json_repair._resolve_max_chars(-1) == DEFAULT_MAX_CHARS
    assert safe_json_repair._resolve_timeout(-1) == DEFAULT_TIMEOUT_SECONDS


def test_env_non_finite_values_fallback_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw in ("inf", "+inf", "-inf", "Infinity", "nan", "NaN"):
        monkeypatch.setenv(TIMEOUT_ENV, raw)
        assert safe_json_repair._resolve_timeout(None) == DEFAULT_TIMEOUT_SECONDS
        monkeypatch.setenv(MAX_CHARS_ENV, raw)
        assert safe_json_repair._resolve_max_chars(None) == DEFAULT_MAX_CHARS

    # 显式传入的非有限 timeout 同样回退默认，避免 join(inf) 抛 OverflowError
    assert safe_json_repair._resolve_timeout(float("inf")) == DEFAULT_TIMEOUT_SECONDS
    assert safe_json_repair._resolve_timeout(float("nan")) == DEFAULT_TIMEOUT_SECONDS


def test_env_huge_integer_values_do_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    huge = "9" * 400
    monkeypatch.setenv(MAX_CHARS_ENV, huge)

    # 超大整数不得因 math.isfinite(int) 转 float 溢出而抛 OverflowError
    assert safe_json_repair._resolve_max_chars(None) == int(huge)
    assert safe_repair_loads('{"a":1,}') == {"a": 1}


def test_default_limit_boundary_allows_exactly_max_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    assert DEFAULT_MAX_CHARS == 65_536

    payload_at_limit = '{"a":1,}' + (" " * (DEFAULT_MAX_CHARS - 8))
    assert len(payload_at_limit) == DEFAULT_MAX_CHARS
    assert safe_repair_loads(payload_at_limit) == {"a": 1}

    with patch("json_repair.loads") as mocked_loads:
        assert safe_repair_loads(payload_at_limit + " ") is None
    mocked_loads.assert_not_called()


def test_concurrency_gate_rejects_when_saturated(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_env(monkeypatch)
    gate = threading.BoundedSemaphore(1)
    monkeypatch.setattr(safe_json_repair, "_repair_slots", gate)
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _blocking(_content):
        calls.append(1)
        entered.set()
        release.wait(timeout=5)
        return {"ok": True}

    fake_module = SimpleNamespace(loads=_blocking, repair_json=lambda *a, **k: _blocking(None))
    monkeypatch.setattr(safe_json_repair, "_get_json_repair", lambda: fake_module)

    try:
        # 第一次调用超时返回，但后台线程仍持有唯一槽位
        assert safe_repair_loads("{}", timeout=0.05) is None
        assert entered.wait(timeout=1.0), "worker thread did not start"

        with caplog.at_level(logging.WARNING):
            started = time.perf_counter()
            result = safe_repair_loads("{}", timeout=1.0)
            elapsed = time.perf_counter() - started

        assert result is None
        assert elapsed < 0.2, f"saturated gate took {elapsed:.3f}s; expected fail-fast"
        assert len(calls) == 1, "saturated gate must not start another worker"
        assert any("concurrent repair limit" in record.getMessage() for record in caplog.records)
    finally:
        release.set()

    deadline = time.perf_counter() + 2.0
    while not gate.acquire(blocking=False):
        assert time.perf_counter() < deadline, "slot not released after worker finished"
        time.sleep(0.01)
    gate.release()


def test_slot_released_when_thread_start_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_env(monkeypatch)
    gate = threading.BoundedSemaphore(1)
    monkeypatch.setattr(safe_json_repair, "_repair_slots", gate)

    class _FailingThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self) -> None:
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr(safe_json_repair.threading, "Thread", _FailingThread)
    fake_module = SimpleNamespace(loads=lambda _c: {"a": 1}, repair_json=lambda *a, **k: "")
    monkeypatch.setattr(safe_json_repair, "_get_json_repair", lambda: fake_module)

    with caplog.at_level(logging.WARNING):
        assert safe_repair_loads("{}") is None

    assert any("failed: RuntimeError" in record.getMessage() for record in caplog.records)
    assert gate.acquire(blocking=False), "slot leaked after thread start failure"
    gate.release()


def test_query_rewriter_parse_llm_json_still_repairs(monkeypatch: pytest.MonkeyPatch) -> None:
    from openjiuwen.core.retrieval.query_rewriter.query_rewriter import _parse_llm_json

    _clear_env(monkeypatch)
    assert _parse_llm_json('{"standalone_query": "x",}') == {"standalone_query": "x"}

    monkeypatch.setenv(MAX_CHARS_ENV, "8")
    with patch("json_repair.repair_json") as mocked_repair:
        assert _parse_llm_json('{"standalone_query": "x",}') is None
    mocked_repair.assert_not_called()


def test_fingerprint_extractor_parse_json_object_still_repairs(monkeypatch: pytest.MonkeyPatch) -> None:
    from openjiuwen.symphony.shared.fingerprint.extractor import _parse_json_object

    _clear_env(monkeypatch)
    assert _parse_json_object('{"description": "d",}') == {"description": "d"}

    monkeypatch.setenv(MAX_CHARS_ENV, "8")
    with patch("json_repair.loads") as mocked_loads:
        assert _parse_json_object('{"description": "d",}') is None
    mocked_loads.assert_not_called()
