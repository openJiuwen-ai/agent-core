# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lock ordering and resource cleanup in SafeRotatingFileHandler.close()."""

import logging
import logging.config
import multiprocessing
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import pytest

from openjiuwen.core.common.logging.default import DefaultLogger, SafeRotatingFileHandler


def _run_in_subprocess(target, *args):
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    process.join(timeout=20)
    if process.is_alive():
        process.kill()
        process.join()
        pytest.fail(f"{target.__name__} timed out, possible logging deadlock")
    assert process.exitcode == 0


def _check_direct_close(path):
    handler = SafeRotatingFileHandler(path)
    owned = []
    # Spying on Handler.close works across CPython 3.11-3.13+ (3.13 uses `with _lock:` instead of `_acquireLock`).
    original = logging.Handler.close

    def spy(self):
        owned.append(handler.lock._is_owned())
        return original(self)

    with patch.object(logging.Handler, "close", spy):
        handler.close()
    assert owned == [False], owned


def test_direct_close_releases_handler_before_module_lock(tmp_path):
    _run_in_subprocess(_check_direct_close, str(tmp_path / "direct.log"))


def _check_reconfiguration(path, output):
    logger = DefaultLogger("close-race", {"log_file": path, "output": output})
    barrier = threading.Barrier(2, timeout=5)
    shutdown = logging.shutdown

    def synchronized_shutdown(handlers):
        assert logging._lock._is_owned()
        barrier.wait()
        shutdown(handlers)

    def setup():
        handler, = (h for h in logger._logger.handlers if isinstance(h, SafeRotatingFileHandler))
        flush = handler.flush
        module_lock_owned = []

        def synchronized_flush():
            assert handler.lock._is_owned()
            module_lock_owned.append(logging._lock._is_owned())
            if not module_lock_owned[-1]:
                # Start dictConfig only after setup holds the file handler lock.
                barrier.wait()
                # Keep it held until dictConfig owns the module lock.
                barrier.wait()
            flush()

        with patch.object(handler, "flush", synchronized_flush):
            logger._setup_logger()
        assert module_lock_owned == [False, True], module_lock_owned

    with ThreadPoolExecutor(max_workers=1) as worker, patch.object(logging, "shutdown", synchronized_shutdown):
        for _ in range(20):
            future = worker.submit(setup)
            barrier.wait()
            logging.config.dictConfig({"version": 1, "disable_existing_loggers": False})
            future.result()
    logger.close()


@pytest.mark.parametrize("output", [["file"], ["console", "file"]])
def test_dict_config_and_logger_setup_complete_twenty_rounds(tmp_path, output):
    _run_in_subprocess(_check_reconfiguration, str(tmp_path / "race.log"), output)


@pytest.fixture
def handler(tmp_path):
    handler = SafeRotatingFileHandler(str(tmp_path / "app.log"), encoding="utf-8")
    handler.name = str(tmp_path)
    try:
        handler.handle(logging.makeLogRecord({"msg": "before"}))
        assert logging._handlers[handler.name] is handler
        yield handler
    finally:
        handler.close()


def _assert_closed(handler, lock_stream, stream):
    assert lock_stream.closed
    assert stream.closed
    assert handler._write_lock_stream is None
    assert handler._write_lock_pid is None
    assert handler.stream is None
    assert handler._closed
    assert handler.name not in logging._handlers
    assert not handler.lock._is_owned()


def test_close_releases_both_streams_and_allows_reopening(handler, tmp_path):
    lock_stream, stream = handler._write_lock_stream, handler.stream
    handler.close()
    _assert_closed(handler, lock_stream, stream)

    handler.close()
    handler.handle(logging.makeLogRecord({"msg": "after"}))
    assert handler._write_lock_pid == os.getpid()
    assert not handler._write_lock_stream.closed
    assert (tmp_path / "app.log").read_text(encoding="utf-8").splitlines() == ["before", "after"]


def test_close_unregisters_delayed_handler_without_opening_file(tmp_path):
    path = tmp_path / "delayed.log"
    handler = SafeRotatingFileHandler(str(path), delay=True)
    handler.name = str(path)
    assert logging._handlers[handler.name] is handler
    handler.close()
    assert handler._closed
    assert handler.name not in logging._handlers
    assert not path.exists()


@pytest.mark.parametrize("attribute", ["_write_lock_stream", "stream"])
def test_close_error_still_cleans_up_both_streams_and_unregisters_handler(handler, attribute):
    lock_stream, stream = handler._write_lock_stream, handler.stream
    target = getattr(handler, attribute)
    close = target.close

    def failing_close():
        close()
        raise OSError("close failed")

    with patch.object(target, "close", failing_close), pytest.raises(OSError, match="close failed"):
        handler.close()
    _assert_closed(handler, lock_stream, stream)


def test_flush_error_still_closes_both_streams_and_unregisters_handler(handler):
    lock_stream, stream = handler._write_lock_stream, handler.stream
    handler.stream = Mock(wraps=stream)
    handler.stream.flush.side_effect = OSError("flush failed")
    with pytest.raises(OSError, match="flush failed"):
        handler.close()
    _assert_closed(handler, lock_stream, stream)
