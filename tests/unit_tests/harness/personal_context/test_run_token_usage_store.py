# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Behavioral tests for the deferred run-usage disk queue (submit_usage_io)."""

import threading
import time

import pytest

from openjiuwen.harness.personal_context import _run_token_usage_store as store


@pytest.fixture(autouse=True)
def _reset_queue():
    with store._pending_lock:
        store._pending.clear()
        store._worker = None
    yield
    with store._pending_lock:
        store._pending.clear()
        store._worker = None


class _DeadThread:
    """Thread stand-in whose start() fails the way an exhausted process does."""

    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        raise RuntimeError("can't start new thread")


def _wait_until_drained(timeout: float = 5.0) -> None:
    """Poll until the drain thread has consumed every queued entry."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with store._pending_lock:
            if not store._pending:
                return
        time.sleep(0.01)
    with store._pending_lock:
        assert not store._pending, "drain thread never consumed the queue"


def test_failed_worker_start_keeps_already_queued_work(monkeypatch):
    """A failed drain-thread start must not wipe work other callers queued."""
    real_thread = threading.Thread
    monkeypatch.setattr(store.threading, "Thread", _DeadThread)

    # First submit: its thread start fails, the entry itself stays queued.
    store.submit_usage_io(lambda deadline: None, cleanup=True)
    # Second submit (another "session"): must not discard the first entry.
    store.submit_usage_io(lambda deadline: None)

    assert len(store._pending) == 2
    # The failed start must reset the worker slot too, so a later submit
    # starts a fresh drain thread instead of finding a dead one.
    assert store._worker is None

    # Thread resources recover: the next submit restarts the drain thread
    # and the retained entries (including the inf-deadline deletion) are
    # finally consumed.
    monkeypatch.setattr(store.threading, "Thread", real_thread)
    store.submit_usage_io(lambda deadline: None, cleanup=True)
    _wait_until_drained()


def test_queue_filled_while_worker_down_still_drains_after_recovery(monkeypatch):
    """A queue that filled to capacity with no worker must not wedge forever."""
    real_thread = threading.Thread
    monkeypatch.setattr(store.threading, "Thread", _DeadThread)
    for _ in range(store._MAX_PENDING + 3):
        store.submit_usage_io(lambda deadline: None, cleanup=True)

    assert len(store._pending) == store._MAX_PENDING
    assert store._worker is None

    # Thread resources recover while the queue is already at capacity: the
    # next submit must still restart the drain thread and consume the
    # retained entries instead of leaving them queued forever.
    monkeypatch.setattr(store.threading, "Thread", real_thread)
    store.submit_usage_io(lambda deadline: None, cleanup=True)
    _wait_until_drained()
