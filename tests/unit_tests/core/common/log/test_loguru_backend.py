# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import importlib
import json
import logging
import os
import sys
import threading
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("loguru")

from openjiuwen.core.common.exception.errors import BaseError  # noqa: E402
from openjiuwen.core.common.logging import (  # noqa: E402
    LogManager,
    set_session_id,
)
from openjiuwen.core.common.logging.default import DefaultLogger  # noqa: E402
from openjiuwen.core.common.logging.events import (  # noqa: E402
    LogEventType,
    create_log_event,
)
from tests.unit_tests.core.common.log.test_logger import (  # noqa: E402
    close_stdout_during,
    patched_logging_config,
    write_yaml_config,
)


@pytest.fixture(autouse=True)
def reset_log_manager():
    LogManager.reset()
    set_session_id()
    yield
    LogManager.reset()
    set_session_id()


def _read_lines(log_file_path: str) -> list[str]:
    with open(log_file_path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f.readlines() if line.strip()]


def _read_last_json_record(log_file_path: str) -> dict:
    lines = _read_lines(log_file_path)
    assert lines
    return json.loads(lines[-1])


def _read_json_records(log_file_path: str) -> list[dict]:
    return [json.loads(line) for line in _read_lines(log_file_path)]


def _load_log_config(config_file_path: str):
    log_config_module = importlib.import_module("openjiuwen.core.common.logging.log_config")
    return log_config_module.LogConfig(config_file_path)


def _get_loguru_logger_class():
    loguru_module = importlib.import_module("openjiuwen.core.common.logging.loguru.loguru_impl")
    return loguru_module.LoguruLogger


def _load_loguru_provider_functions():
    provider_module = importlib.import_module("openjiuwen.core.common.logging.loguru.config_provider")
    return provider_module.build_loguru_logger_config, provider_module.load_loguru_backend_config


def _make_loguru_config(tmp_path, **overrides):
    base_config = {
        "logging": {
            "backend": "loguru",
            "defaults": {
                "level": "INFO",
                "enqueue": False,
                "catch": False,
                "backtrace": False,
                "diagnose": False,
            },
            "sinks": {
                "console": {
                    "target": "stdout",
                    "level": "INFO",
                    "serialize": False,
                    "colorize": False,
                    "enqueue": False,
                    "format": "{extra[log_type]} | {extra[trace_id]} | {message}",
                },
                "team_console": {
                    "target": "stdout",
                    "level": "DEBUG",
                    "serialize": False,
                    "colorize": False,
                    "enqueue": False,
                    "format": "{extra[log_type]} | {extra[trace_id]} | {message}",
                },
                "app_json": {
                    "target": os.path.join(tmp_path, "common.jsonl"),
                    "level": "INFO",
                    "serialize": True,
                    "enqueue": False,
                    "encoding": "utf-8",
                },
                "perf_json": {
                    "target": os.path.join(tmp_path, "performance.jsonl"),
                    "level": "INFO",
                    "serialize": True,
                    "enqueue": False,
                    "encoding": "utf-8",
                },
            },
            "routes": {
                "common": ["console", "app_json"],
                "interface": ["console", "app_json"],
                "performance": ["perf_json"],
                "team": ["team_console"],
                "*": ["console", "app_json"],
            },
            "loggers": {
                "team": {
                    "level": "DEBUG",
                }
            },
        }
    }

    for key, value in overrides.items():
        base_config["logging"][key] = value

    return base_config


def _make_default_config(tmp_path, **overrides):
    base_config = {
        "logging": {
            "backend": "default",
            "level": "INFO",
            "format": "%(log_type)s | %(trace_id)s | %(levelname)s | %(message)s",
            "log_path": str(tmp_path),
            "output": ["console"],
            "interface_output": ["console"],
            "performance_output": ["console"],
            "loggers": {},
        }
    }

    for key, value in overrides.items():
        base_config["logging"][key] = value

    return base_config


def _make_event_first_loguru_config(tmp_path, **overrides):
    config = _make_loguru_config(tmp_path, **overrides)
    config["logging"]["sinks"]["app_json"]["serialize_mode"] = "event"
    config["logging"]["sinks"]["perf_json"]["serialize_mode"] = "event"
    return config


def _console_logger(name="dynamic_console", target="stdout", **options):
    sink = {"target": target, "format": "{message}", **options}
    return closing(_get_loguru_logger_class()(name, {"sinks": [sink]}))


@pytest.mark.parametrize("target,redirect", [("stdout", redirect_stdout), ("stderr", redirect_stderr)])
@pytest.mark.parametrize("enqueue", [False, True])
def test_named_sinks_follow_redirects_and_share_registrations(target, redirect, enqueue):
    original, redirected = StringIO(), StringIO()
    with redirect(original), _console_logger(target=target, enqueue=enqueue) as first:
        with redirect(redirected), _console_logger("another_console", target, enqueue=enqueue) as second:
            assert first._shared_registrations[0][0].target == f"<{target}>"
            assert first._sink_ids == second._sink_ids
            first.warning("first")
            second.warning("second")
            first.logger().complete()
        assert redirected.getvalue() == "first\nsecond\n"
        redirected.close()
        first.warning("restored")

    assert original.getvalue() == "restored\n"


def test_explicit_stream_stays_fixed_when_it_matches_current_stdout():
    original, redirected = StringIO(), StringIO()
    with redirect_stdout(original), _console_logger() as named, _console_logger("fixed", original) as fixed:
        with redirect_stdout(redirected):
            named.warning("dynamic")
            fixed.warning("fixed")
    assert original.getvalue() == "fixed\n"
    assert redirected.getvalue() == "dynamic\n"


@pytest.mark.parametrize("closed", [False, True])
def test_unavailable_stdout_skips_only_the_current_write(tmp_path, closed):
    stream = StringIO() if closed else None
    if closed:
        stream.close()
    fallback, restored = StringIO(), StringIO()
    path = tmp_path / "healthy.log"
    sinks = [{"target": target, "format": "{message}", "catch": False} for target in ("stdout", str(path))]
    with mock.patch.multiple(sys, stdout=stream, stderr=fallback, __stdout__=fallback, __stderr__=fallback):
        with closing(_get_loguru_logger_class()("unavailable_console", {"sinks": sinks})) as logger:
            logger.warning("unavailable")
            with redirect_stdout(restored):
                logger.warning("restored")
    assert fallback.getvalue() == ""
    assert restored.getvalue() == "restored\n"
    assert path.read_text(encoding="utf-8") == "unavailable\nrestored\n"


@pytest.mark.parametrize(
    "is_tty,pycharm,expected",
    [(False, False, False), (True, False, True), (False, True, True)],
)
def test_auto_color_uses_active_stdout(monkeypatch, is_tty, pycharm, expected):
    from loguru import _colorama

    for var in ("NO_COLOR", "FORCE_COLOR", "CI", "PYCHARM_HOSTED", "TERM"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(_colorama, "should_wrap", lambda _stream: False)
    stream = StringIO()
    stream.isatty = mock.Mock(return_value=is_tty)
    if pycharm:
        monkeypatch.setattr(sys, "__stdout__", stream)
        monkeypatch.setenv("PYCHARM_HOSTED", "1")
    with redirect_stdout(stream), _console_logger(format="<red>{message}</red>") as logger:
        logger.warning("colored")
    assert "colored" in stream.getvalue()
    assert ("\x1b[" in stream.getvalue()) is expected


def test_sink_flushes_the_same_stream_even_if_write_redirects_stdout():
    stream, replacement = mock.MagicMock(), mock.MagicMock()
    stream.write.side_effect = lambda _: setattr(sys, "stdout", replacement)
    with _console_logger() as logger, redirect_stdout(stream):
        logger.warning("snapshot")
    stream.write.assert_called_once_with("snapshot\n")
    stream.flush.assert_called_once_with()
    replacement.flush.assert_not_called()


@pytest.mark.parametrize("operation", ["write", "flush"])
def test_sink_tolerates_close_during_output(operation):
    with _console_logger(catch=False) as logger, close_stdout_during(operation):
        logger.warning("closing")


@pytest.mark.parametrize("error", [ValueError("open stream"), UnicodeEncodeError("ascii", "é", 0, 1, "encoding")])
def test_sink_propagates_write_errors_when_catch_disabled(error):
    stream = StringIO()
    stream.write = mock.Mock(side_effect=error)
    with _console_logger(catch=False) as logger, redirect_stdout(stream), pytest.raises(type(error)) as exc:
        logger.warning("failed")
    assert exc.value is error


def test_sink_reports_write_errors_when_catch_enabled(capsys):
    stream = StringIO()
    stream.write = mock.Mock(side_effect=OSError("output failed"))
    with _console_logger(catch=True) as logger, redirect_stdout(stream):
        logger.warning("failed")
    assert "OSError: output failed" in capsys.readouterr().err


@pytest.mark.parametrize("colorize,expect_wrap", [(True, True), (None, True), (False, False)])
def test_windows_should_wrap_preserves_ansi_conversion_and_same_snapshot_flush(monkeypatch, colorize, expect_wrap):
    from loguru import _colorama

    for var in ("NO_COLOR", "FORCE_COLOR", "CI", "PYCHARM_HOSTED", "TERM"):
        monkeypatch.delenv(var, raising=False)
    console_stream, redirected, replacement = StringIO(), StringIO(), mock.MagicMock()
    console_stream.isatty = mock.Mock(return_value=True)
    monkeypatch.setattr(sys, "__stdout__", console_stream)
    wrapped = mock.MagicMock()
    wrapped.write.side_effect = lambda msg: (console_stream.write(f"[WIN]{msg}"), setattr(sys, "stdout", replacement))
    wrap_mock = mock.Mock(return_value=wrapped)
    should_wrap_mock = mock.Mock(side_effect=lambda s: s is console_stream)
    monkeypatch.setattr(_colorama, "should_wrap", should_wrap_mock)
    monkeypatch.setattr(_colorama, "wrap", wrap_mock)

    with redirect_stdout(console_stream), _console_logger(format="<red>{message}</red>", colorize=colorize) as logger:
        logger.warning("win-1")
        with redirect_stdout(console_stream):
            logger.warning("win-2")
        with redirect_stdout(redirected):
            logger.warning("plain")

    if expect_wrap:
        wrap_mock.assert_called_once_with(console_stream)
        should_wrap_mock.assert_any_call(console_stream)
        assert wrapped.write.call_count == 2
        assert "\x1b[" in wrapped.write.call_args_list[0].args[0]
        assert wrapped.flush.call_count == 2
        replacement.flush.assert_not_called()
        assert "[WIN]" in console_stream.getvalue()
        assert redirected.getvalue() == "\x1b[31mplain\x1b[0m\n"
    else:
        wrap_mock.assert_not_called()
        assert console_stream.getvalue() == "win-1\nwin-2\n"
        assert redirected.getvalue() == "plain\n"


def test_windows_wrap_honors_registration_colorize_decision(monkeypatch):
    from loguru import _colorama

    for var in ("NO_COLOR", "FORCE_COLOR", "CI", "PYCHARM_HOSTED", "TERM"):
        monkeypatch.delenv(var, raising=False)
    console_stream = StringIO()
    monkeypatch.setattr(sys, "__stdout__", console_stream)
    monkeypatch.setenv("PYCHARM_HOSTED", "1")
    wrapped = mock.MagicMock()
    wrap_mock = mock.Mock(return_value=wrapped)
    monkeypatch.setattr(_colorama, "should_wrap", lambda s: s is console_stream)
    monkeypatch.setattr(_colorama, "wrap", wrap_mock)

    with redirect_stdout(console_stream), _console_logger(format="<red>{message}</red>", colorize=None) as colored:
        # Changing env after registration must not bypass Windows conversion for already-colorized output.
        monkeypatch.delenv("PYCHARM_HOSTED", raising=False)
        monkeypatch.setenv("NO_COLOR", "1")
        colored.warning("still-wrapped")

    wrap_mock.assert_called_once_with(console_stream)
    assert "\x1b[" in wrapped.write.call_args.args[0]


@pytest.mark.parametrize("colorize", [None, True])
def test_windows_wrap_skips_serialized_json_sink(monkeypatch, colorize):
    from loguru import _colorama

    json_stream = StringIO()
    json_stream.isatty = mock.Mock(return_value=True)
    monkeypatch.setattr(sys, "__stdout__", json_stream)
    wrap_mock = mock.Mock()
    monkeypatch.setattr(_colorama, "should_wrap", lambda s: s is json_stream)
    monkeypatch.setattr(_colorama, "wrap", wrap_mock)

    with redirect_stdout(json_stream), _console_logger(
        name="serialized_win", format="<red>{message}</red>", serialize=True, colorize=colorize
    ) as serialized:
        serialized.warning("json-only")

    wrap_mock.assert_not_called()
    assert json.loads(json_stream.getvalue())["record"]["message"] == "json-only"


def test_windows_cross_redirect_stdout_to_stderr_targets_stderr_handle(monkeypatch):
    colorama = pytest.importorskip("colorama")
    from colorama import ansitowin32
    from loguru import _colorama

    console_out, console_err = StringIO(), StringIO()
    monkeypatch.setattr(sys, "__stdout__", console_out)
    monkeypatch.setattr(sys, "__stderr__", console_err)
    monkeypatch.setattr(ansitowin32, "winapi_test", lambda: True)
    monkeypatch.setattr(ansitowin32, "enable_vt_processing", lambda _fd: False)
    fore_calls: list[tuple[object, bool]] = []
    fake_winterm = SimpleNamespace(
        fore=lambda color=None, light=False, on_stderr=False: fore_calls.append((color, on_stderr)),
        back=lambda *_a, **_kw: None,
        style=lambda *_a, **_kw: None,
        reset_all=lambda on_stderr=False: None,
    )
    monkeypatch.setattr(ansitowin32, "winterm", fake_winterm)
    should_wrap_mock = mock.Mock(side_effect=lambda s: s in (console_out, console_err))
    wrap_mock = mock.Mock(
        side_effect=lambda s: colorama.AnsiToWin32(s, convert=True, strip=True, autoreset=False).stream
    )
    monkeypatch.setattr(_colorama, "should_wrap", should_wrap_mock)
    monkeypatch.setattr(_colorama, "wrap", wrap_mock)

    # Mirror runner/spawn/child_process.py:20 where stdout is redirected onto stderr.
    with redirect_stdout(console_err), redirect_stderr(console_err), _console_logger(
        name="win_cross_redirect", target="stdout", format="<red>{message}</red>", colorize=True
    ) as logger:
        logger.warning("cross-1")
        logger.warning("cross-2")

    assert console_err.getvalue() == "cross-1\ncross-2\n"
    assert console_out.getvalue() == ""
    assert [call.args[0] for call in should_wrap_mock.call_args_list].count(console_err) == 1
    wrap_mock.assert_called_once_with(console_err)
    assert fore_calls and all(on_stderr is True for _, on_stderr in fore_calls)


def test_windows_stderr_wrap_keeps_on_stderr_under_concurrent_redirect(monkeypatch):
    colorama = pytest.importorskip("colorama")
    from colorama import ansitowin32
    from loguru import _colorama

    console_err, redirected_err = StringIO(), StringIO()
    monkeypatch.setattr(sys, "__stderr__", console_err)
    monkeypatch.setattr(ansitowin32, "winapi_test", lambda: True)
    monkeypatch.setattr(ansitowin32, "enable_vt_processing", lambda _fd: False)
    fore_calls: list[tuple[object, bool]] = []
    fake_winterm = SimpleNamespace(
        fore=lambda color=None, light=False, on_stderr=False: fore_calls.append((color, on_stderr)),
        back=lambda *_a, **_kw: None,
        style=lambda *_a, **_kw: None,
        reset_all=lambda on_stderr=False: None,
    )
    monkeypatch.setattr(ansitowin32, "winterm", fake_winterm)

    entered, release = threading.Event(), threading.Event()

    def _paused_should_wrap(stream):
        if stream is console_err:
            entered.set()
            assert release.wait(timeout=5)
            return True
        return False

    monkeypatch.setattr(_colorama, "should_wrap", _paused_should_wrap)
    monkeypatch.setattr(
        _colorama,
        "wrap",
        lambda stream: colorama.AnsiToWin32(stream, convert=True, strip=True, autoreset=False).stream,
    )

    with redirect_stderr(console_err), _console_logger(
        name="win_stderr_race", target="stderr", format="<red>{message}</red>", colorize=True, enqueue=True
    ) as logger:
        logger.warning("err-msg")
        assert entered.wait(timeout=5)
        with redirect_stderr(redirected_err):
            release.set()
            logger.logger().complete()

    assert console_err.getvalue() == "err-msg\n"
    assert redirected_err.getvalue() == ""
    assert fore_calls and all(on_stderr is True for _, on_stderr in fore_calls)


@pytest.mark.parametrize("operation", ["write", "flush"])
def test_windows_wrapped_stream_tolerates_close_during_output(monkeypatch, operation):
    from loguru import _colorama

    stream = StringIO()
    wrapped = mock.MagicMock()

    def _fail(*_args):
        stream.close()
        raise ValueError("I/O operation on closed file.")

    getattr(wrapped, operation).side_effect = _fail
    monkeypatch.setattr(_colorama, "should_wrap", lambda s: s is stream)
    monkeypatch.setattr(_colorama, "wrap", lambda s: wrapped)

    with redirect_stdout(stream), _console_logger(format="<red>{message}</red>", colorize=True, catch=False) as logger:
        logger.warning("closing")
    getattr(wrapped, operation).assert_called_once()


@pytest.mark.parametrize("error", [ValueError("open wrapped"), UnicodeEncodeError("ascii", "é", 0, 1, "encoding")])
def test_windows_wrapped_stream_propagates_non_close_errors(monkeypatch, error):
    from loguru import _colorama

    stream = StringIO()
    wrapped = mock.MagicMock()
    wrapped.write.side_effect = error
    monkeypatch.setattr(_colorama, "should_wrap", lambda s: s is stream)
    monkeypatch.setattr(_colorama, "wrap", lambda s: wrapped)

    with (
        redirect_stdout(stream),
        _console_logger(format="<red>{message}</red>", colorize=True, catch=False) as logger,
        pytest.raises(type(error)) as exc,
    ):
        logger.warning("boom")
    assert exc.value is error


def test_initialize_can_switch_to_loguru_backend_via_argument(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_arg.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        LogManager.initialize(backend="loguru")
        logger = LogManager.get_logger("common")

        assert isinstance(logger, _get_loguru_logger_class())

        set_session_id("TRACE-ARG")
        logger.info("value=%s", 42)

        output = capsys.readouterr().out
        assert "common | TRACE-ARG | value=42" in output


def test_lazy_logger_follows_explicit_backend_instead_of_yaml_backend(tmp_path):
    """Lazily created logger must take class and config from the same backend."""
    config_file_path = os.path.join(tmp_path, "loguru_explicit_default.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        LogManager.initialize(backend="default")
        # A non-builtin log type only reaches the lazy branch, which is where class and config
        # used to be resolved from two different backends.
        logger = LogManager.get_logger("agent")

        assert isinstance(logger, DefaultLogger)
        assert not isinstance(logger, _get_loguru_logger_class())


def test_set_default_logger_class_survives_lazy_logger_creation(tmp_path):
    """Explicitly configured default logger class must not be replaced by the configured backend."""
    config_file_path = os.path.join(tmp_path, "loguru_custom_class.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    class RecordingLogger:
        def __init__(self, log_type, config):
            self.log_type = log_type
            self.config = config

    with patched_logging_config(config_file_path):
        LogManager.set_default_logger_class(RecordingLogger)
        logger = LogManager.get_logger("agent")

        assert isinstance(logger, RecordingLogger)
        assert LogManager._default_logger_class is RecordingLogger


def test_failed_backend_switch_rederives_class_on_retry(tmp_path):
    """A class derived before a failed initialize() must be re-derived by the retry."""
    config_file_path = os.path.join(tmp_path, "default_backend_loguru_retry.yaml")
    write_yaml_config(config_file_path, _make_default_config(tmp_path))

    with patched_logging_config(config_file_path):
        # The default config declares no routes, so building loguru configs fails after the class
        # had already been derived for loguru.
        with pytest.raises(BaseError):
            LogManager.initialize(backend="loguru")
        assert LogManager._initialized is False

        LogManager.initialize(backend="default")
        logger = LogManager.get_logger("common")

        assert isinstance(logger, DefaultLogger)
        assert not isinstance(logger, _get_loguru_logger_class())


def test_explicit_builtin_class_conflicts_with_other_backend(tmp_path):
    """A builtin class pinned by the caller must not be paired with another backend's config."""
    config_file_path = os.path.join(tmp_path, "loguru_explicit_class_conflict.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        LogManager.set_default_logger_class(DefaultLogger)

        with pytest.raises(RuntimeError, match="incompatible with backend 'loguru'"):
            LogManager.initialize(backend="loguru")


def test_initialize_failure_rolls_back_created_loggers(tmp_path):
    """A logger failing mid-loop must not leave earlier instances behind for a later retry."""
    config_file_path = os.path.join(tmp_path, "default_partial_failure.yaml")
    write_yaml_config(config_file_path, _make_default_config(tmp_path))

    created_types = []
    closed_types = []

    class FlakyLogger:
        def __init__(self, log_type, config):
            if log_type == "interface":
                raise OSError("file sink unavailable")
            self.log_type = log_type
            self.config = config
            created_types.append(log_type)

        def close(self):
            closed_types.append(self.log_type)

    class RecordingLogger:
        def __init__(self, log_type, config):
            self.log_type = log_type
            self.config = config

        def info(self, *args, **kwargs):
            pass

        def debug(self, *args, **kwargs):
            pass

    with patched_logging_config(config_file_path):
        LogManager.set_default_logger_class(FlakyLogger)
        with pytest.raises(OSError):
            LogManager.initialize()

        assert LogManager._initialized is False
        # 已创建的实例被回滚并释放，不会残留在 _loggers 里
        assert "common" not in LogManager._loggers
        assert "common" in created_types
        assert "common" in closed_types

        LogManager.set_default_logger_class(RecordingLogger)
        LogManager.initialize()

        for log_type in ("common", "interface", "prompt_builder", "performance"):
            assert isinstance(LogManager.get_logger(log_type), RecordingLogger)


def test_initialize_failure_keeps_preregistered_loggers(tmp_path):
    """Rollback on failure must not drop loggers registered by the caller."""
    config_file_path = os.path.join(tmp_path, "default_failure_keep_registered.yaml")
    write_yaml_config(config_file_path, _make_default_config(tmp_path))

    class FlakyLogger:
        def __init__(self, log_type, config):
            if log_type == "interface":
                raise OSError("file sink unavailable")
            self.log_type = log_type
            self.config = config

    class RegisteredLogger:
        def __init__(self):
            self.closed = False

        def info(self, *args, **kwargs):
            pass

        def debug(self, *args, **kwargs):
            pass

        def close(self):
            self.closed = True

    class PlainLogger:
        def __init__(self, log_type, config):
            self.log_type = log_type
            self.config = config

    registered = RegisteredLogger()

    with patched_logging_config(config_file_path):
        LogManager.set_default_logger_class(FlakyLogger)
        LogManager.register_logger("custom", registered)

        with pytest.raises(OSError):
            LogManager.initialize()

        assert LogManager._loggers["custom"] is registered
        assert registered.closed is False

        LogManager.set_default_logger_class(PlainLogger)
        LogManager.initialize()

        assert LogManager.get_logger("custom") is registered
        assert isinstance(LogManager.get_logger("common"), PlainLogger)


def test_yaml_backend_can_bootstrap_loguru_backend(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_yaml.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")

        assert isinstance(logger, _get_loguru_logger_class())

        set_session_id("TRACE-YAML")
        logger.info("yaml backend active")

        output = capsys.readouterr().out
        assert "common | TRACE-YAML | yaml backend active" in output


def test_builtin_default_backend_initializes_common_with_default_class():
    LogManager.reset()
    logger = LogManager.get_logger("common")

    from openjiuwen.core.common.logging.default.default_impl import DefaultLogger
    assert isinstance(logger, DefaultLogger)


def test_runtime_reconfigure_rebuilds_common_and_runner_loggers(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "default_then_loguru.yaml")
    write_yaml_config(config_file_path, _make_default_config(tmp_path))

    logging_module = importlib.import_module("openjiuwen.core.common.logging")
    events_module = importlib.import_module("openjiuwen.core.common.logging.events")
    log_config_module = importlib.import_module("openjiuwen.core.common.logging.log_config")
    default_logger_module = importlib.import_module("openjiuwen.core.common.logging.default.default_impl")

    with patched_logging_config(config_file_path):
        logging_module.logger.info("default common")

        assert isinstance(LogManager.get_logger("common"), default_logger_module.DefaultLogger)
        assert isinstance(events_module._get_common_logger(), default_logger_module.DefaultLogger)

        log_config_module.configure_log_config(_make_loguru_config(tmp_path)["logging"])

        common_logger = LogManager.get_logger("common")
        runner_logger = LogManager.get_logger("runner")

        assert isinstance(common_logger, _get_loguru_logger_class())
        assert isinstance(runner_logger, _get_loguru_logger_class())
        assert isinstance(events_module._get_common_logger(), _get_loguru_logger_class())

        set_session_id("TRACE-RECONFIGURE")
        logging_module.logger.info("common switched to loguru")
        logging_module.runner_logger.info("runner switched to loguru")

        assert isinstance(logging_module.logger._logger, _get_loguru_logger_class())
        assert isinstance(logging_module.runner_logger._logger, _get_loguru_logger_class())

        output = capsys.readouterr().out
        assert "common | TRACE-RECONFIGURE | common switched to loguru" in output
        assert "runner | TRACE-RECONFIGURE | runner switched to loguru" in output


def test_structured_event_type_uses_native_loguru_json_envelope(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_json_event_type.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        set_session_id("TRACE-JSON")

        logger.info(
            "Agent started",
            event_type=LogEventType.AGENT_START,
            module_id="agent_123",
            agent_type="react",
        )

    payload = _read_last_json_record(os.path.join(tmp_path, "common.jsonl"))
    record = payload["record"]

    assert record["message"] == "Agent started"
    assert record["extra"]["log_type"] == "common"
    assert record["extra"]["trace_id"] == "TRACE-JSON"
    assert record["extra"]["event"]["event_type"] == "agent_start"
    assert record["extra"]["event"]["module_id"] == "agent_123"
    assert record["extra"]["event"]["agent_type"] == "react"
    assert record["extra"]["event"]["message"] == "Agent started"


def test_event_object_keeps_message_and_event_separate_in_json_output(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_json_event.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    event = create_log_event(
        LogEventType.AGENT_START,
        module_id="agent_123",
        message="Original event message",
    )

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        set_session_id("TRACE-EVENT")
        logger.info("Replacement message", event=event)

    payload = _read_last_json_record(os.path.join(tmp_path, "common.jsonl"))
    record = payload["record"]

    assert record["message"] == "Replacement message"
    assert record["extra"]["event"]["message"] == "Replacement message"
    assert record["extra"]["event"]["module_id"] == "agent_123"
    assert record["extra"]["trace_id"] == "TRACE-EVENT"


def test_event_type_can_emit_event_first_json_payload(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_event_first_event_type.yaml")
    write_yaml_config(config_file_path, _make_event_first_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        set_session_id("TRACE-EVENT-FIRST")

        logger.info(
            "Agent started",
            event_type=LogEventType.AGENT_START,
            module_id="agent_123",
            agent_type="react",
        )

    payload = _read_last_json_record(os.path.join(tmp_path, "common.jsonl"))

    assert "record" not in payload
    assert "text" not in payload
    assert payload["event_type"] == "agent_start"
    assert payload["module_id"] == "agent_123"
    assert payload["module_name"] == "common"
    assert payload["module_type"] == "agent"
    assert payload["agent_type"] == "react"
    assert payload["trace_id"] == "TRACE-EVENT-FIRST"
    assert payload["message"] == "Agent started"
    assert payload["metadata"]["_log_context"]["log_type"] == "common"
    assert payload["metadata"]["_log_context"]["source"][
               "function"] == "test_event_type_can_emit_event_first_json_payload"


def test_event_object_event_first_json_preserves_metadata_and_context(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_event_first_event_object.yaml")
    write_yaml_config(config_file_path, _make_event_first_loguru_config(tmp_path))

    event = create_log_event(
        LogEventType.AGENT_START,
        module_id="agent_123",
        message="Original event message",
        metadata={"biz": "value", "_log_context": {"stale": True}},
    )

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        set_session_id("TRACE-EVENT-OBJECT")
        logger.info("Replacement message", event=event)

    payload = _read_last_json_record(os.path.join(tmp_path, "common.jsonl"))

    assert payload["message"] == "Replacement message"
    assert payload["module_id"] == "agent_123"
    assert payload["metadata"]["biz"] == "value"
    assert payload["metadata"]["_log_context"]["log_type"] == "common"
    assert "stale" not in payload["metadata"]["_log_context"]


def test_plain_log_can_emit_event_first_json_payload(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_event_first_plain.yaml")
    write_yaml_config(config_file_path, _make_event_first_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        set_session_id("TRACE-PLAIN")
        logger.info("plain log")

        output = capsys.readouterr().out
        assert "common | TRACE-PLAIN | plain log" in output

    payload = _read_last_json_record(os.path.join(tmp_path, "common.jsonl"))

    assert payload["event_type"] == "plain_log"
    assert payload["log_level"] == "INFO"
    assert payload["message"] == "plain log"
    assert payload["module_id"] == "common"
    assert payload["module_name"] == "common"
    assert payload["module_type"] == "system"
    assert payload["trace_id"] == "TRACE-PLAIN"
    assert payload["metadata"]["_log_context"]["log_type"] == "common"


def test_exception_can_emit_event_first_json_failure_payload(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_event_first_exception.yaml")
    write_yaml_config(config_file_path, _make_event_first_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        set_session_id("TRACE-EXCEPTION")

        try:
            raise RuntimeError("boom")
        except RuntimeError:
            logger.exception("plain failure")

    payload = _read_last_json_record(os.path.join(tmp_path, "common.jsonl"))

    assert payload["event_type"] == "plain_log"
    assert payload["log_level"] == "ERROR"
    assert payload["message"] == "plain failure"
    assert payload["status"] == "failure"
    assert payload["exception"] == "boom"
    assert payload["error_message"] == "boom"
    assert "RuntimeError" in payload["stacktrace"]
    assert payload["metadata"]["_log_context"]["log_type"] == "common"


def test_logger_level_override_affects_only_logger_threshold(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_logger_level.yaml")
    config = _make_loguru_config(tmp_path)
    config["logging"]["sinks"]["console"]["level"] = "DEBUG"
    config["logging"]["loggers"] = {
        "agent": {
            "level": "DEBUG",
        }
    }
    write_yaml_config(config_file_path, config)

    with patched_logging_config(config_file_path):
        common_logger = LogManager.get_logger("common")
        agent_logger = LogManager.get_logger("agent")

        set_session_id("TRACE-LEVEL")
        common_logger.info("common info visible")
        common_logger.debug("common debug hidden")
        agent_logger.debug("agent debug visible")
        agent_logger.info("agent info visible")

        output = capsys.readouterr().out
        assert "common debug hidden" not in output
        assert "common | TRACE-LEVEL | common info visible" in output
        assert "agent | TRACE-LEVEL | agent debug visible" in output
        assert "agent | TRACE-LEVEL | agent info visible" in output

    records = _read_json_records(os.path.join(tmp_path, "common.jsonl"))
    messages = [record["record"]["message"] for record in records]

    assert "common info visible" in messages
    assert "agent info visible" in messages
    assert "agent debug visible" not in messages


def test_team_logger_debug_uses_dedicated_debug_console_sink(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_team_debug.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        team_logger = importlib.import_module("openjiuwen.core.common.logging").team_logger
        set_session_id("TRACE-TEAM-DEBUG")
        team_logger.debug("team debug visible")

        output = capsys.readouterr().out
        assert "team | TRACE-TEAM-DEBUG | team debug visible" in output


def test_loguru_logger_rejects_logger_specific_sinks(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_invalid_logger_sinks.yaml")
    config = _make_loguru_config(
        tmp_path,
        loggers={
            "performance": {
                "sinks": ["perf_json"],
            }
        },
    )
    write_yaml_config(config_file_path, config)

    with pytest.raises(BaseError):
        _load_log_config(config_file_path)


def test_loguru_provider_builds_dynamic_logger_config(tmp_path):
    build_loguru_logger_config, load_loguru_backend_config = _load_loguru_provider_functions()
    config = _make_loguru_config(tmp_path)["logging"]
    config["loggers"] = {
        "agent": {
            "level": "DEBUG",
        }
    }

    normalized_config = load_loguru_backend_config(config)
    agent_config = build_loguru_logger_config(normalized_config, "agent")

    assert agent_config["backend"] == "loguru"
    assert agent_config["effective_level"] == logging.DEBUG
    assert [sink["name"] for sink in agent_config["sinks"]] == ["console", "app_json"]
    assert agent_config["sinks"][0]["target"] == "stdout"


def test_logger_set_level_only_changes_adapter_threshold(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_set_level.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        logger.set_level(logging.ERROR)
        set_session_id("TRACE-SET-LEVEL")

        logger.info("info hidden after set_level")
        logger.error("error visible after set_level")

        output = capsys.readouterr().out
        assert "info hidden after set_level" not in output
        assert "common | TRACE-SET-LEVEL | error visible after set_level" in output


def test_loguru_logger_rejects_sink_overrides(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_invalid_override.yaml")
    config = _make_loguru_config(
        tmp_path,
        loggers={
            "interface": {
                "sink_overrides": {
                    "missing_sink": {
                        "target": os.path.join(tmp_path, "missing.log"),
                    }
                }
            }
        },
    )
    write_yaml_config(config_file_path, config)

    with pytest.raises(BaseError):
        _load_log_config(config_file_path)


def test_loguru_backend_rejects_default_specific_root_keys(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_mixed_schema.yaml")
    config = _make_loguru_config(tmp_path)
    config["logging"]["output"] = ["console"]
    write_yaml_config(config_file_path, config)

    with pytest.raises(BaseError):
        _load_log_config(config_file_path)


def test_loguru_backend_rejects_invalid_serialize_mode(tmp_path):
    config_file_path = os.path.join(tmp_path, "loguru_invalid_serialize_mode.yaml")
    config = _make_loguru_config(tmp_path)
    config["logging"]["sinks"]["app_json"]["serialize_mode"] = "invalid"
    write_yaml_config(config_file_path, config)

    with pytest.raises(BaseError):
        _load_log_config(config_file_path)


@pytest.mark.parametrize("level", ["warning", "error", "critical"])
def test_exc_info_true_prints_the_in_flight_traceback(tmp_path, capsys, level):
    config_file_path = os.path.join(tmp_path, "loguru_exc_info.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        try:
            raise RuntimeError("boom-exc-info")
        except RuntimeError:
            getattr(logger, level)("failed: %s", "x", exc_info=True)

    output = capsys.readouterr().out
    assert "failed: x" in output
    assert "Traceback" in output
    assert "RuntimeError: boom-exc-info" in output


def test_exc_info_accepts_an_exception_instance_outside_except(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_exc_info_instance.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    try:
        raise ValueError("captured-earlier")
    except ValueError as exc:
        captured = exc

    with patched_logging_config(config_file_path):
        LogManager.get_logger("common").error("late report", exc_info=captured)

    output = capsys.readouterr().out
    assert "ValueError: captured-earlier" in output


def test_falsy_exc_info_prints_no_traceback(tmp_path, capsys):
    config_file_path = os.path.join(tmp_path, "loguru_exc_info_false.yaml")
    write_yaml_config(config_file_path, _make_loguru_config(tmp_path))

    with patched_logging_config(config_file_path):
        logger = LogManager.get_logger("common")
        try:
            raise RuntimeError("hidden")
        except RuntimeError:
            logger.error("quiet", exc_info=False)

    output = capsys.readouterr().out
    assert "quiet" in output
    assert "Traceback" not in output
