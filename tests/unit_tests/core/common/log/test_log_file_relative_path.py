# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Relative log_path must not duplicate the log_file path segment.

Regression guard for build_default_logger_config: _resolve_log_file used to be
called twice, so a relative log_path (default "./logs/") produced
"./logs/./logs/run/jiuwen.log". Absolute log_path never duplicated the segment:
the second call hit os.path.abspath() on an already-absolute path. Existing
tests used absolute temp dirs, so they never exercised the relative branch.
"""

import os

import pytest

from openjiuwen.core.common.logging.default.config_provider import (
    build_default_logger_config,
    load_default_backend_config,
)

DEFAULT_LOG_FILES = {
    "common": "run/jiuwen.log",
    "interface": "interface/jiuwen_interface.log",
    "prompt_builder": "interface/jiuwen_prompt_builder_interface.log",
    "performance": "performance/jiuwen_performance.log",
}


def _build(log_path, log_type="common", **extra):
    config = {"level": "INFO", "output": ["console"], "log_path": log_path}
    config.update(extra)
    return build_default_logger_config(
        load_default_backend_config(config), log_type
    )["log_file"]


def _normalized(path):
    return os.path.normpath(path).replace("\\", "/")


@pytest.mark.parametrize("log_type,relative_file", sorted(DEFAULT_LOG_FILES.items()))
def test_relative_log_path_not_duplicated(tmp_path, monkeypatch, log_type, relative_file):
    monkeypatch.chdir(tmp_path)
    actual = _build("./logs/", log_type)
    expected = os.path.join("./logs/", relative_file)

    assert os.path.normpath(actual) == os.path.normpath(expected)
    assert "logs/logs" not in _normalized(actual)


def test_relative_log_path_without_trailing_separator(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    actual = _build("./logs", "common")
    expected = os.path.join("./logs", "run/jiuwen.log")

    assert os.path.normpath(actual) == os.path.normpath(expected)
    assert "logs/logs" not in _normalized(actual)


def test_absolute_log_path_unchanged(tmp_path):
    """Absolute log_path keeps the same target; separators may stay mixed."""
    log_dir = str(tmp_path) + os.sep
    actual = _build(log_dir, "common")

    # The removed second resolve() used to run abspath() and normalize mixed
    # separators. Compare normalized paths, not raw strings.
    assert os.path.normpath(actual) == os.path.normpath(
        os.path.join(log_dir, "run/jiuwen.log")
    )


def test_absolute_log_file_override_unchanged(tmp_path):
    target = tmp_path / "custom" / "app.log"
    actual = _build("./logs/", "common", log_file=str(target))

    assert actual == str(target)


def test_user_prefixed_log_file_joined_once(tmp_path, monkeypatch):
    """A log_file that already contains "logs/" is user intent, not a duplicate."""
    monkeypatch.chdir(tmp_path)
    actual = _build("./logs/", "common", log_file="logs/run/custom.log")
    expected = os.path.join("./logs/", "logs/run/custom.log")

    assert os.path.normpath(actual) == os.path.normpath(expected)
    assert "logs/logs/logs" not in _normalized(actual)
