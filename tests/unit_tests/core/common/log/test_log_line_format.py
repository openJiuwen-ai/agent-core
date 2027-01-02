# Copyright (c) Huawei Technologies Co., Ltd. 2026-2027. All rights reserved.
"""Line format of the default backend's file and console output.

Every line has five columns separated by `` | ``:
``time with milliseconds | level | logger | correlation keys | message``.
"""

import logging
import os
import re

import pytest

from openjiuwen.core.common.logging import LogManager, get_session_id, set_session_id
from openjiuwen.core.common.logging.default.config_provider import (
    build_default_logger_config,
    load_default_backend_config,
)
from openjiuwen.core.common.logging.log_config import configure_log_config, get_log_config_snapshot

_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) \| (INFO) \| (\w+) \| ([^|]*?) \| (.*)$")


@pytest.fixture(autouse=True)
def leave_global_logging_as_it_was():
    """Start every test with no session bound, and put the logging back afterwards.

    Tests that ran earlier in the same process may have bound a session, and later
    ones rely on the logging configuration they find.
    """
    previous_config = get_log_config_snapshot()
    previous_trace = get_session_id()
    set_session_id()
    yield
    set_session_id(previous_trace)
    configure_log_config(previous_config)
    LogManager.reset()


@pytest.fixture
def llm_log(tmp_path):
    """Configure one file-backed logger and return the path of its log file."""
    log_file = str(tmp_path / "llm.log")
    configure_log_config(
        {
            "backend": "default",
            "level": "INFO",
            "log_path": f"{tmp_path}{os.sep}",
            "output": ["console"],
            "interface_output": [],
            "performance_output": [],
            "loggers": {"llm": {"level": "INFO", "log_file": log_file, "output": ["file"]}},
        }
    )
    logger = LogManager.get_logger("llm")
    yield logger, log_file
    set_session_id()
    LogManager.reset()


def _lines(log_file: str) -> list[str]:
    with open(log_file, "r", encoding="utf-8") as f:
        return [line.rstrip("\r\n") for line in f if line.strip()]


def test_line_has_time_with_milliseconds_level_logger_and_message(llm_log):
    logger, log_file = llm_log
    logger.info("hello %s", "world")

    columns = _LINE.match(_lines(log_file)[-1])

    assert columns is not None, "the line does not follow the five-column format"
    assert columns.group(4) == "", "the correlation column is empty when no session is bound"
    assert columns.group(5) == "hello world"


def test_correlation_column_names_the_bound_session(llm_log):
    logger, log_file = llm_log
    set_session_id("web_1a20")
    logger.info("llm_call_start")

    line = _lines(log_file)[-1]

    assert _LINE.match(line).group(4) == "session_id=web_1a20"


def test_default_trace_id_placeholder_is_not_written(llm_log):
    logger, log_file = llm_log
    logger.info("startup line")

    assert "default_trace_id" not in _lines(log_file)[-1]


def test_pipes_inside_the_message_do_not_break_the_columns(llm_log):
    logger, log_file = llm_log
    logger.info('got {"query": "a | b"} | done')

    columns = _lines(log_file)[-1].split(" | ", 4)

    assert len(columns) == 5
    assert columns[2] == "llm"
    assert columns[3] == ""
    assert columns[4] == 'got {"query": "a | b"} | done'


def test_unbound_trace_and_custom_trace_do_not_leak_between_tests(llm_log):
    logger, log_file = llm_log
    set_session_id("session-a")
    logger.info("first")
    set_session_id()
    logger.info("second")

    first, second = _lines(log_file)[-2:]

    assert _LINE.match(first).group(4) == "session_id=session-a"
    assert _LINE.match(second).group(4) == ""


def test_user_defined_format_still_receives_trace_and_log_type(tmp_path):
    """A configured format keeps working with the record fields it names."""
    log_file = str(tmp_path / "common.log")
    configure_log_config(
        {
            "backend": "default",
            "level": "INFO",
            "log_path": f"{tmp_path}{os.sep}",
            "output": ["file"],
            "interface_output": [],
            "performance_output": [],
            "log_file": log_file,
            "format": "%(log_type)s/%(levelname)s/%(trace_id)s %(message)s",
        }
    )
    logger = LogManager.get_logger("common")
    try:
        set_session_id("trace-1")
        logger.warning("custom line")

        with open(log_file, "r", encoding="utf-8") as f:
            assert f.read().strip() == "common/WARNING/trace-1 custom line"
    finally:
        set_session_id()
        LogManager.reset()


def test_default_config_carries_the_unified_format():
    config = build_default_logger_config(
        load_default_backend_config({"level": "INFO", "output": ["console"]}), "team"
    )

    assert config["format"] == "%(asctime)s.%(msecs)03d | %(levelname)s | %(log_type)s | %(correlation)s | %(message)s"


def test_console_output_uses_the_same_line_format(tmp_path, capsys):
    configure_log_config(
        {
            "backend": "default",
            "level": "INFO",
            "output": ["console"],
            "interface_output": [],
            "performance_output": [],
        }
    )
    try:
        LogManager.get_logger("tool").info("console line")

        line = [item for item in capsys.readouterr().out.splitlines() if "console line" in item][-1]
        assert _LINE.sub(r"\2 | \3 | \4 | \5", line) == "INFO | tool |  | console line"
    finally:
        LogManager.reset()


def test_logger_level_is_shared_with_its_file_handler(tmp_path):
    """The level of a category is applied by the logger that owns the handler."""
    log_file = str(tmp_path / "team.log")
    configure_log_config(
        {
            "backend": "default",
            "level": "INFO",
            "log_path": f"{tmp_path}{os.sep}",
            "output": ["console"],
            "interface_output": [],
            "performance_output": [],
            "loggers": {"team": {"level": "WARNING", "log_file": log_file, "output": ["file"]}},
        }
    )
    logger = LogManager.get_logger("team")
    try:
        logger.info("below the level")
        logger.warning("at the level")

        with open(log_file, "r", encoding="utf-8") as f:
            content = f.read()
        assert "below the level" not in content
        assert "at the level" in content
        assert logger.logger().getEffectiveLevel() == logging.WARNING
    finally:
        LogManager.reset()
