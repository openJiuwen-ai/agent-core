"""
Test log function
"""

import importlib
import logging
import os
import sys
import tempfile
import threading
from contextlib import contextmanager
from io import StringIO
from typing import (
    Any,
    Dict,
)
from unittest import mock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.common.logging import (
    get_session_id,
    LoggerProtocol,
    LogManager,
    set_session_id,
)
from openjiuwen.core.common.logging.default import DefaultLogger

_PROPAGATION_LOGGERS = ("common", "interface", "prompt_builder", "performance", "runner", "audit_late")


def thread_function(session_id, log_list, stdout_capture):
    """Thread function, used for testing thread isolation"""
    logger = LogManager.get_logger("common")

    if not logger._logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        logger._logger.addHandler(handler)
    else:
        for handler in logger._logger.handlers:
            if isinstance(handler, logging.StreamHandler) and handler.stream == sys.stdout:
                break
        else:
            handler = logging.StreamHandler(sys.stdout)
            logger._logger.addHandler(handler)

    logger.set_level(logging.INFO)

    set_session_id(session_id)
    logger.info(f"Thread started with session id {session_id}")

    for handler in logger._logger.handlers:
        handler.flush()

    log_list.append((session_id, get_session_id()))


def write_yaml_config(config_file_path: str, config_content: Dict[str, Any]) -> None:
    """Write YAML logging config for tests."""
    import yaml

    with open(config_file_path, "w", encoding="utf-8") as f:
        yaml.dump(config_content, f)


@contextmanager
def patched_logging_config(config_file_path: str):
    """Patch module-level logging config objects for tests."""
    log_config_module = importlib.import_module("openjiuwen.core.common.logging.log_config")

    original_log_config = log_config_module.log_config
    test_log_config = log_config_module.LogConfig(config_file_path)

    LogManager.reset()
    log_config_module.log_config = test_log_config

    try:
        yield test_log_config, None
    finally:
        LogManager.reset()
        log_config_module.log_config = original_log_config


@pytest.fixture
def temp_config_dir():
    """Create a temporary configuration directory"""
    temp_dir = tempfile.TemporaryDirectory()
    yield temp_dir
    temp_dir.cleanup()


@pytest.fixture
def test_config_file(temp_config_dir):
    """Create the YAML configuration file for the test"""
    config_file_path = os.path.join(temp_config_dir.name, "test_config.yaml")

    test_config = {
        "logging": {
            "level": "INFO",
            "structured_output_format": "json",
            "backup_count": 5,
            "max_bytes": 1024 * 1024,
            "format": "%(asctime)s | %(log_type)s | %(trace_id)s | %(levelname)s | %(message)s",
            "log_file": "common.log",
            "output": ["console", "file"],
            "interface_log_file": "interface.log",
            "prompt_builder_interface_log_file": "prompt_builder.log",
            "performance_log_file": "performance.log",
            "interface_output": ["console", "file"],
            "performance_output": ["console", "file"],
            "loggers": {
                "agent": {
                    "level": "DEBUG",
                }
            },
            "log_path": temp_config_dir.name,
        }
    }

    write_yaml_config(config_file_path, test_config)
    return config_file_path


@pytest.fixture
def mock_log_config(test_config_file):
    """Mock log configuration"""
    with patched_logging_config(test_config_file) as (test_log_config, _):
        yield test_log_config


@pytest.fixture(scope="function")
def stdout_capture():
    """Capture the stdout output"""
    original_stdout = sys.stdout
    capture = StringIO()
    sys.stdout = capture
    yield capture
    sys.stdout = original_stdout


@pytest.fixture(scope="function")
def stderr_capture():
    """Capture the stderr output"""
    original_stderr = sys.stderr
    capture = StringIO()
    sys.stderr = capture
    yield capture
    sys.stderr = original_stderr


@pytest.fixture(scope="function")
def initialized_logger(mock_log_config, stdout_capture):
    """Initialize the log manager and set up the test environment"""
    LogManager.reset()
    LogManager.initialize()

    from openjiuwen.core.common.logging.default.default_impl import ContextFilter

    for log in LogManager.get_all_loggers().values():
        for handler in log.logger().handlers[:]:
            if isinstance(handler, logging.StreamHandler):
                handler.stream = sys.stdout
            elif hasattr(handler, "stream"):
                try:
                    handler.close()
                except Exception:
                    pass
                log._logger.removeHandler(handler)

        has_stream_handler = any(isinstance(h, logging.StreamHandler) for h in log.logger().handlers)
        if not has_stream_handler:
            handler = logging.StreamHandler(sys.stdout)
            handler.add_filter(ContextFilter(log.log_type))
            formatter = log._get_formatter()
            handler.setFormatter(formatter)
            handler.set_level(logging.DEBUG)
            log.logger().addHandler(handler)

        log.logger().setLevel(logging.DEBUG)

    set_session_id()  # reset any session_id leaked by a previous test
    yield

    set_session_id()
    try:
        for logger in LogManager.get_all_loggers().values():
            if hasattr(logger, "_logger"):
                for handler in logger._logger.handlers[:]:
                    try:
                        handler.close()
                    except Exception:
                        pass
                    logger._logger.removeHandler(handler)
        LogManager.reset()
    except Exception:
        pass


class TestThreadSafety:
    """Test thread safety"""

    def test_thread_trace_id_isolation(self, initialized_logger, stdout_capture):
        """Test the isolation of trace_id between threads"""
        log_list = []
        threads = [
            threading.Thread(target=thread_function, args=("10001", log_list, stdout_capture)),
            threading.Thread(target=thread_function, args=("10002", log_list, stdout_capture)),
            threading.Thread(target=thread_function, args=("10003", log_list, stdout_capture)),
        ]

        stdout_capture.truncate(0)
        stdout_capture.seek(0)

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        for session_id, recorded_id in log_list:
            assert session_id == recorded_id, f"Thread session_id mismatch: expected {session_id}, actual {recorded_id}"

        assert get_session_id() == "default_trace_id"

        output = stdout_capture.getvalue()
        assert "10001" in output
        assert "10002" in output
        assert "10003" in output


class TestLogManager:
    """Test the log manager"""

    def test_custom_logger_registration_and_usage(self, initialized_logger, capsys):
        """Test the registration and usage of the custom logger"""

        class CustomLogger:
            def __init__(self):
                self.messages = []
                self._config = {}

            def info(self, msg, *args, **kwargs):
                formatted_msg = f"CUSTOM LOGGER INFO: {msg}"
                print(formatted_msg)
                self.messages.append(formatted_msg)

            def debug(self, msg, *args, **kwargs):
                pass

            def warning(self, msg, *args, **kwargs):
                pass

            def error(self, msg, *args, **kwargs):
                pass

            def critical(self, msg, *args, **kwargs):
                pass

            def exception(self, msg, *args, **kwargs):
                pass

            def log(self, level, msg, *args, **kwargs):
                pass

            def set_level(self, level):
                pass

            def add_handler(self, handler):
                pass

            def remove_handler(self, handler):
                pass

            def add_filter(self, filter):
                pass

            def remove_filter(self, filter):
                pass

            def get_config(self) -> Dict[str, Any]:
                return self._config.copy()

            def reconfigure(self, config: Dict[str, Any]):
                self._config = config

        custom_logger_instance = CustomLogger()

        LogManager.register_logger("custom", custom_logger_instance)

        retrieved_logger = LogManager.get_logger("custom")
        assert retrieved_logger is custom_logger_instance
        retrieved_logger.info("Test custom logger")

        assert "CUSTOM LOGGER INFO: Test custom logger" in custom_logger_instance.messages
        captured = capsys.readouterr()
        assert "CUSTOM LOGGER INFO: Test custom logger" in captured.out

    def test_default_logger_creation(self, initialized_logger, capsys):
        """Test the dynamic creation of the default logger"""
        new_logger = LogManager.get_logger("new_type_test")

        assert isinstance(new_logger, DefaultLogger)

        new_logger.warning("Test new logger type")

        for handler in new_logger._logger.handlers:
            handler.flush()

        captured = capsys.readouterr()
        output = captured.out
        assert "Test new logger type" in output
        assert "new_type_test" in output
        assert "WARNING" in output

    def test_get_all_loggers(self, initialized_logger):
        """Test to obtain all loggers"""
        all_loggers = LogManager.get_all_loggers()
        expected_types = {"common", "interface", "prompt_builder", "performance"}
        assert expected_types.issubset(set(all_loggers.keys()))

        for log_instance in all_loggers.values():
            assert isinstance(log_instance, LoggerProtocol)

    def test_register_logger_type_check(self, initialized_logger):
        """Test the type checking when registering the logger"""

        class InvalidLogger:
            pass

        invalid_logger = InvalidLogger()

        with pytest.raises(TypeError, match="Logger must implement LoggerProtocol"):
            LogManager.register_logger("invalid", invalid_logger)

    def test_get_logger_creates_on_demand(self, initialized_logger):
        """Test the creation of a logger as needed"""
        new_type_logger = LogManager.get_logger("on_demand_test")

        assert isinstance(new_type_logger, DefaultLogger)
        assert new_type_logger.log_type == "on_demand_test"

        same_logger = LogManager.get_logger("on_demand_test")
        assert same_logger is new_type_logger

    def test_get_logger_uses_dynamic_logger_override(self, temp_config_dir):
        """Dynamic loggers should pick up matching per-logger level overrides."""
        config_file_path = os.path.join(temp_config_dir.name, "dynamic_logger_config.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console", "file"],
                "log_path": temp_config_dir.name,
                "loggers": {
                    "foo": {
                        "level": "DEBUG",
                    }
                },
            }
        }

        write_yaml_config(config_file_path, config_content)

        with patched_logging_config(config_file_path):
            logger = LogManager.get_logger("foo")

            assert logger.get_config()["level"] == logging.DEBUG
            assert logger.get_config()["output"] == ["console", "file"]
            assert logger.get_config()["log_file"] == os.path.join(temp_config_dir.name, "foo.log")


class TestLogConfig:
    """Test log configuration loading."""

    def test_structured_output_format_defaults_to_json(self, temp_config_dir):
        """Structured event output defaults to JSON when not configured."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "test_config.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "log_path": temp_config_dir.name,
                "log_file": "common.log",
                "output": ["console"],
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)

        assert test_log_config.get_common_config()["structured_output_format"] == "json"

    def test_structured_output_format_can_be_loaded_from_yaml(self, temp_config_dir):
        """Structured event output format can be loaded from YAML."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "test_config.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "structured_output_format": "text",
                "log_path": temp_config_dir.name,
                "log_file": "common.log",
                "output": ["console"],
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)

        assert test_log_config.get_common_config()["structured_output_format"] == "text"

    def test_normalize_logging_config_normalizes_per_logger_levels(self):
        """normalize_logging_config should normalize both root and per-logger levels."""
        from openjiuwen.core.common.logging.log_levels import normalize_logging_config

        raw_config = {
            "level": "INFO",
            "loggers": {
                "agent": {"level": "DEBUG"},
                "invalid_logger": {"level": "NOT_A_LEVEL"},
            },
        }
        result = normalize_logging_config(raw_config)

        assert result["level"] == logging.INFO
        assert result["loggers"]["agent"]["level"] == logging.DEBUG
        assert result["loggers"]["invalid_logger"]["level"] == logging.WARNING

    def test_per_logger_level_override_is_loaded_from_yaml(self, temp_config_dir):
        """Per-logger level overrides should beat the global level."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "per_logger_override.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console", "file"],
                "log_path": temp_config_dir.name,
                "loggers": {
                    "agent": {"level": "DEBUG"},
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)

        assert test_log_config.get_common_config()["level"] == logging.INFO
        assert test_log_config.get_custom_config("agent")["level"] == logging.DEBUG
        assert test_log_config.get_custom_config("other")["level"] == logging.INFO

    def test_partial_logger_override_inherits_global_settings(self, temp_config_dir):
        """A partial logger override should inherit unspecified global settings."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "partial_logger_override.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console"],
                "format": "%(levelname)s | %(message)s",
                "log_path": temp_config_dir.name,
                "loggers": {
                    "agent": {"level": "DEBUG"},
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)
        common_config = test_log_config.get_common_config()
        agent_config = test_log_config.get_custom_config("agent")

        assert agent_config["level"] == logging.DEBUG
        assert agent_config["output"] == common_config["output"]
        assert agent_config["format"] == common_config["format"]
        assert agent_config["log_file"] == os.path.join(temp_config_dir.name, "agent.log")

    def test_builtin_logger_level_override_is_scoped_to_target_logger(self, temp_config_dir):
        """Per-logger level overrides should only affect the targeted built-in logger."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "builtin_logger_override.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console", "file"],
                "log_path": temp_config_dir.name,
                "log_file": "common.log",
                "interface_log_file": "interface.log",
                "interface_output": ["console", "file"],
                "loggers": {
                    "interface": {
                        "level": "DEBUG",
                    }
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)
        common_config = test_log_config.get_common_config()
        interface_config = test_log_config.get_interface_config()

        assert common_config["level"] == logging.INFO
        assert interface_config["level"] == logging.DEBUG

    def test_default_backend_rejects_unsupported_logger_overrides(self, temp_config_dir):
        """Default backend should reject per-logger keys other than level, log_file and output."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "dynamic_logger_override.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console", "file"],
                "structured_output_format": "json",
                "log_path": temp_config_dir.name,
                "loggers": {
                    "foo": {
                        "level": "DEBUG",
                        "format": "%(message)s",
                    }
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        with pytest.raises(BaseError):
            LogConfig(config_file_path)

    def test_logger_file_and_output_override_shared_settings(self, temp_config_dir):
        """A logger's own log_file and output take precedence over the shared ones."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        own_dir = os.path.join(temp_config_dir.name, "own")
        config_file_path = os.path.join(temp_config_dir.name, "logger_file_override.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console", "file"],
                "log_path": temp_config_dir.name,
                "loggers": {
                    "foo": {
                        "level": "DEBUG",
                        "log_file": os.path.join(own_dir, "named.log"),
                        "output": ["file"],
                    }
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)

        foo_config = test_log_config.get_custom_config("foo")
        assert foo_config["level"] == logging.DEBUG
        assert foo_config["output"] == ["file"]
        assert os.path.normpath(foo_config["log_file"]) == os.path.normpath(os.path.join(own_dir, "named.log"))

        common_config = test_log_config.get_common_config()
        assert common_config["output"] == ["console", "file"]
        assert os.path.normpath(common_config["log_file"]) == os.path.normpath(
            os.path.join(temp_config_dir.name, "run", "jiuwen.log")
        )

    def test_logger_relative_log_file_is_joined_to_shared_log_path(self, temp_config_dir):
        """A relative per-logger log_file is resolved against the shared log_path."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "logger_relative_file.yaml")
        write_yaml_config(
            config_file_path,
            {
                "logging": {
                    "level": "INFO",
                    "log_path": temp_config_dir.name,
                    "loggers": {"foo": {"log_file": "team/nested.log"}},
                }
            },
        )

        foo_config = LogConfig(config_file_path).get_custom_config("foo")

        assert os.path.normpath(foo_config["log_file"]) == os.path.normpath(
            os.path.join(temp_config_dir.name, "team", "nested.log")
        )

    def test_logger_file_and_output_written_as_null_use_shared_settings(self, temp_config_dir):
        """A logger's log_file or output left empty counts as not written.

        It then falls back to the shared setting instead of failing when the logger is built.
        """
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "logger_null_file.yaml")
        write_yaml_config(
            config_file_path,
            {
                "logging": {
                    "level": "INFO",
                    "log_path": temp_config_dir.name,
                    "output": ["console", "file"],
                    "loggers": {"foo": {"log_file": None, "output": None}},
                }
            },
        )

        foo_config = LogConfig(config_file_path).get_custom_config("foo")

        assert foo_config["output"] == ["console", "file"]
        assert os.path.normpath(foo_config["log_file"]) == os.path.normpath(
            os.path.join(temp_config_dir.name, "foo.log")
        )

    @pytest.mark.parametrize(
        "logger_config",
        [
            {"log_file": 3},
            {"output": "console"},
            {"output": [None]},
        ],
    )
    def test_default_backend_rejects_invalid_logger_file_and_output(self, temp_config_dir, logger_config):
        """A logger's log_file must be a path string and its output a list of strings."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "invalid_logger_file.yaml")
        write_yaml_config(
            config_file_path,
            {
                "logging": {
                    "level": "INFO",
                    "log_path": temp_config_dir.name,
                    "loggers": {"foo": logger_config},
                }
            },
        )

        with pytest.raises(BaseError):
            LogConfig(config_file_path)

    def test_lock_path_is_passed_to_every_logger(self, temp_config_dir):
        """A configured lock_path directory is shared by all loggers of the configuration."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        lock_dir = os.path.join(temp_config_dir.name, "run")
        config_file_path = os.path.join(temp_config_dir.name, "lock_path.yaml")
        write_yaml_config(
            config_file_path,
            {
                "logging": {
                    "level": "INFO",
                    "log_path": temp_config_dir.name,
                    "lock_path": lock_dir,
                }
            },
        )

        test_log_config = LogConfig(config_file_path)

        assert test_log_config.get_common_config()["lock_path"] == lock_dir
        assert test_log_config.get_custom_config("llm")["lock_path"] == lock_dir
        assert LogConfig(os.path.join(temp_config_dir.name, "missing.yaml")).get_common_config()["lock_path"] is None

    def test_default_backend_rejects_loguru_specific_root_keys(self, temp_config_dir):
        """Default backend should reject loguru-only root keys."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "default_mixed_schema.yaml")
        config_content = {
            "logging": {
                "backend": "default",
                "level": "INFO",
                "output": ["console"],
                "log_path": temp_config_dir.name,
                "sinks": {
                    "console": {
                        "target": "stdout",
                    }
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        with pytest.raises(BaseError):
            LogConfig(config_file_path)

    def test_backend_defaults_to_default_when_missing(self, temp_config_dir):
        """Missing backend should default to the stdlib backend."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "implicit_default_backend.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console"],
                "log_path": temp_config_dir.name,
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)

        assert test_log_config.get_backend() == "default"
        assert test_log_config.get_common_config()["backend"] == "default"

    def test_default_provider_builds_dynamic_logger_config(self, temp_config_dir):
        """Default backend provider should materialize dynamic logger config directly."""
        from openjiuwen.core.common.logging.default.config_provider import (
            build_default_logger_config,
            load_default_backend_config,
        )

        normalized_config = load_default_backend_config(
            {
                "level": "INFO",
                "output": ["console"],
                "log_path": temp_config_dir.name,
                "loggers": {
                    "agent": {
                        "level": "DEBUG",
                    }
                },
            }
        )

        agent_config = build_default_logger_config(normalized_config, "agent")

        assert agent_config["backend"] == "default"
        assert agent_config["level"] == logging.DEBUG
        assert agent_config["output"] == ["console"]
        assert agent_config["log_file"] == os.path.join(temp_config_dir.name, "agent.log")

    @pytest.mark.parametrize("log_type", _PROPAGATION_LOGGERS)
    @pytest.mark.parametrize("propagate", [False, True])
    def test_default_provider_passes_through_propagate(self, tmp_path, log_type, propagate):
        from openjiuwen.core.common.logging.default.config_provider import build_default_logger_config

        config = {
            "log_path": str(tmp_path),
            "level": "INFO",
            "propagate": propagate,
            "loggers": {log_type: {"level": "DEBUG"}},
        }
        derived = build_default_logger_config(config, log_type)

        assert derived["propagate"] is propagate
        assert derived["level"] == logging.DEBUG

    @pytest.mark.parametrize("options", [{}, {"propagate": None}, {"propagate": 0}, {"propagate": "false"}])
    def test_default_provider_omits_missing_or_non_bool_propagate(self, tmp_path, options):
        from openjiuwen.core.common.logging.default.config_provider import build_default_logger_config

        for log_type in _PROPAGATION_LOGGERS:
            derived = build_default_logger_config({"log_path": str(tmp_path), **options}, log_type)
            assert "propagate" not in derived

    def test_invalid_per_logger_level_falls_back_to_warning(self, temp_config_dir):
        """Invalid per-logger levels should fall back to WARNING."""
        from openjiuwen.core.common.logging.log_config import LogConfig

        config_file_path = os.path.join(temp_config_dir.name, "invalid_logger_level.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "log_path": temp_config_dir.name,
                "loggers": {
                    "agent": {"level": "NOT_A_LEVEL"},
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        test_log_config = LogConfig(config_file_path)

        assert test_log_config.get_custom_config("agent")["level"] == logging.WARNING

    def test_console_stream_end_to_end_via_log_config(self, temp_config_dir, monkeypatch):
        """LogConfig should validate, forward, and apply console_stream and stderr output end-to-end."""
        from openjiuwen.core.common.exception.codes import StatusCode
        from openjiuwen.core.common.logging.log_config import LogConfig

        monkeypatch.delenv("OPENJIUWEN_LOG_STREAM", raising=False)

        # 1. load_from_dict with explicit console_stream="stderr"
        dict_log_config = LogConfig()
        dict_log_config.load_from_dict(
            {
                "level": "INFO",
                "output": ["console"],
                "console_stream": "stderr",
                "log_path": temp_config_dir.name,
            }
        )
        common_cfg = dict_log_config.get_common_config()
        assert common_cfg["console_stream"] == "stderr"
        logger_stderr = DefaultLogger("test_e2e_cfg_stderr", common_cfg)
        stream_handlers = [h for h in logger_stderr._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr

        # 2. YAML file with console_stream="stderr"
        config_file_path = os.path.join(temp_config_dir.name, "console_stream_stderr.yaml")
        write_yaml_config(
            config_file_path,
            {
                "logging": {
                    "level": "INFO",
                    "output": ["console"],
                    "console_stream": "STDERR",
                    "log_path": temp_config_dir.name,
                }
            },
        )
        yaml_log_config = LogConfig(config_file_path)
        yaml_common_cfg = yaml_log_config.get_common_config()
        assert yaml_common_cfg["console_stream"] == "stderr"
        logger_yaml = DefaultLogger("test_e2e_yaml_stderr", yaml_common_cfg)
        stream_handlers = [h for h in logger_yaml._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr

        # 3. output=["console", "stderr"] prefers sys.stderr when console_stream is unset
        mixed_output_config = LogConfig()
        mixed_output_config.load_from_dict(
            {
                "level": "INFO",
                "output": ["console", "stderr"],
                "log_path": temp_config_dir.name,
            }
        )
        mixed_cfg = mixed_output_config.get_common_config()
        assert mixed_cfg["console_stream"] is None
        logger_mixed = DefaultLogger("test_e2e_mixed_output", mixed_cfg)
        stream_handlers = [h for h in logger_mixed._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr

        # 4. Explicit console_stream="stdout" still takes precedence over output=["console", "stderr"]
        precedence_config = LogConfig()
        precedence_config.load_from_dict(
            {
                "level": "INFO",
                "output": ["console", "stderr"],
                "console_stream": "stdout",
                "log_path": temp_config_dir.name,
            }
        )
        logger_precedence = DefaultLogger("test_e2e_stream_precedence", precedence_config.get_common_config())
        stream_handlers = [h for h in logger_precedence._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stdout

        # 5. Default LogConfig (console_stream=None) still honors OPENJIUWEN_LOG_STREAM=stderr
        monkeypatch.setenv("OPENJIUWEN_LOG_STREAM", "stderr")
        env_fallback_config = LogConfig()
        env_fallback_config.load_from_dict(
            {
                "level": "INFO",
                "output": ["console"],
                "log_path": temp_config_dir.name,
            }
        )
        logger_env = DefaultLogger("test_e2e_env_stderr", env_fallback_config.get_common_config())
        stream_handlers = [h for h in logger_env._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr

        # 6. Invalid console_stream value is rejected with COMMON_LOG_CONFIG_INVALID
        for invalid_value in ("invalid", "", 123):
            invalid_config = LogConfig()
            with pytest.raises(BaseError) as exc_info:
                invalid_config.load_from_dict(
                    {
                        "level": "INFO",
                        "output": ["console"],
                        "console_stream": invalid_value,
                        "log_path": temp_config_dir.name,
                    }
                )
            assert exc_info.value.code == StatusCode.COMMON_LOG_CONFIG_INVALID.code


class TestPerLoggerBehavior:
    def test_configure_log_config_reconfigures_propagate(self, tmp_path, capsys, monkeypatch):
        from openjiuwen.core.common.logging.log_config import configure_log_config, get_log_config_snapshot

        snapshot = {
            "backend": "default",
            "level": "INFO",
            "output": ["console"],
            "interface_output": ["console"],
            "performance_output": ["console"],
            "log_path": str(tmp_path),
        }
        previous_snapshot = get_log_config_snapshot()
        previous_settings = {}
        for name in _PROPAGATION_LOGGERS:
            logger = logging.getLogger(name)
            previous_settings[logger] = (logger.propagate, logger.level)
            # Keep reconfiguration from closing handlers installed before this test.
            monkeypatch.setattr(logger, "handlers", [])

        root_messages = []

        class RootHandler(logging.Handler):
            def emit(self, record):
                if record.name in _PROPAGATION_LOGGERS:
                    root_messages.append(record.getMessage())

        root = logging.getLogger()
        handler = RootHandler()
        root.addHandler(handler)
        try:
            for config, expected in (
                ({**snapshot, "propagate": False}, False),
                (snapshot, True),
                ({**snapshot, "propagate": True}, True),
            ):
                configure_log_config(config)
                assert {"runner", "audit_late"}.isdisjoint(LogManager.get_all_loggers())
                root_messages.clear()
                markers = []
                for name in _PROPAGATION_LOGGERS:
                    managed = LogManager.get_logger(name)
                    assert managed.logger().propagate is expected
                    marker = f"propagate-{name}"
                    markers.append(marker)
                    managed.info(marker)

                output = capsys.readouterr().out
                for marker in markers:
                    assert output.count(marker) == 1
                assert root_messages == (markers if expected else [])
        finally:
            root.removeHandler(handler)
            handler.close()
            configure_log_config(previous_snapshot)
            for logger, (propagate, level) in previous_settings.items():
                logger.propagate = propagate
                logger.setLevel(level)

    def test_agent_debug_override_does_not_enable_common_debug(self, temp_config_dir, capsys):
        """Agent DEBUG override should not change the global/common logger level."""
        config_file_path = os.path.join(temp_config_dir.name, "per_logger_behavior.yaml")
        config_content = {
            "logging": {
                "level": "INFO",
                "output": ["console"],
                "structured_output_format": "text",
                "log_path": temp_config_dir.name,
                "log_file": "common.log",
                "interface_log_file": "interface.log",
                "prompt_builder_interface_log_file": "prompt_builder.log",
                "performance_log_file": "performance.log",
                "interface_output": ["console"],
                "performance_output": ["console"],
                "loggers": {
                    "agent": {"level": "DEBUG"},
                },
            }
        }
        write_yaml_config(config_file_path, config_content)

        with patched_logging_config(config_file_path):
            common_logger = LogManager.get_logger("common")
            agent_logger = LogManager.get_logger("agent")

            common_logger.debug("common debug should stay hidden")
            common_logger.info("common info should be visible")
            agent_logger.debug("agent debug should be visible")

            for logger in (common_logger, agent_logger):
                for handler in logger._logger.handlers:
                    handler.flush()

        output = capsys.readouterr().out
        assert "common debug should stay hidden" not in output
        assert "common info should be visible" in output
        assert "agent debug should be visible" in output


class TestLogLevel:
    def test_log_level_filtering(self, initialized_logger, capsys):
        """Test the log-level filtering function"""
        test_logger_instance = LogManager.get_logger("level_test")

        test_logger_instance.set_level(logging.DEBUG)

        test_logger_instance.debug("Debug message")
        test_logger_instance.info("Info message")
        test_logger_instance.warning("Warning message")
        test_logger_instance.error("Error message")

        for handler in test_logger_instance._logger.handlers:
            handler.flush()

        captured = capsys.readouterr()
        output = captured.out

        assert "Debug message" in output
        assert "Info message" in output
        assert "Warning message" in output
        assert "Error message" in output

        test_logger_instance.set_level(logging.ERROR)

        test_logger_instance.debug("Should not appear debug")
        test_logger_instance.info("Should not appear info")
        test_logger_instance.warning("Should not appear warning")
        test_logger_instance.error("Should appear error")

        for handler in test_logger_instance._logger.handlers:
            handler.flush()

        captured = capsys.readouterr()
        output = captured.out

        assert "Should not appear debug" not in output
        assert "Should not appear info" not in output
        assert "Should not appear warning" not in output
        assert "Should appear error" in output


class TestLogFileOutput:
    """Test log file output"""

    def test_interface_log_file_output(self, initialized_logger, stdout_capture, temp_config_dir):
        """Output the test interface log file"""
        interface_logger = LogManager.get_logger("interface")

        set_session_id("FILE-TEST-123")

        test_message = "This is a test message for file output"
        interface_logger.info(test_message)

        for handler in interface_logger._logger.handlers:
            handler.flush()

        actual_log_file = interface_logger.config.get("log_file", "")

        if not os.path.exists(actual_log_file):
            stdout_output = stdout_capture.getvalue()
            assert test_message in stdout_output, "Console output should contain test message"
            assert "FILE-TEST-123" in stdout_output, "Console output should contain trace_id"
            return

        with open(actual_log_file, "r", encoding="utf-8") as f:
            content = f.read()

        if content.strip():
            assert test_message in content, "Log file should contain test message"
            assert "FILE-TEST-123" in content, "Log file should contain trace_id"
        else:
            stdout_output = stdout_capture.getvalue()
            assert test_message in stdout_output, "Console output should contain test message"
            assert "FILE-TEST-123" in stdout_output, "Console output should contain trace_id"
            return

        stdout_output = stdout_capture.getvalue()
        assert test_message in stdout_output, "Console output should contain test message"


class TestDefaultLogger:
    """Test the default logger function"""

    def test_message_sanitization(self, initialized_logger, capsys):
        """Test the message cleaning function (to prevent log injection)"""
        logger = LogManager.get_logger("common")
        logger.set_level(logging.INFO)

        test_message = "Test message\nwith newline\r\nand carriage return\r"
        logger.info(test_message)

        for handler in logger._logger.handlers:
            handler.flush()

        captured = capsys.readouterr()
        output = captured.out

        lines = output.split("\n")
        for line in lines:
            if "Test message" in line:
                assert "\r" not in line
                assert "with newline" in line
                assert "and carriage return" in line

    def test_logger_config_access(self, initialized_logger):
        """Test log configuration access"""
        logger = LogManager.get_logger("common")

        config = logger.get_config()
        assert isinstance(config, dict)
        assert "log_file" in config
        assert "output" in config
        assert "level" in config

    def test_logger_reconfigure(self, initialized_logger, stdout_capture):
        """Reconfigure the test log"""
        logger = LogManager.get_logger("common")

        original_config = logger.get_config()
        new_config = original_config.copy()
        new_config["level"] = logging.DEBUG

        logger.reconfigure(new_config)

        updated_config = logger.get_config()
        assert updated_config["level"] == logging.DEBUG

    def test_all_log_levels(self, initialized_logger, stdout_capture):
        """Test all log levels"""
        logger = LogManager.get_logger("common")
        logger.set_level(logging.DEBUG)

        stdout_capture.truncate(0)
        stdout_capture.seek(0)

        logger.debug("Debug level message")
        logger.info("Info level message")
        logger.warning("Warning level message")
        logger.error("Error level message")
        logger.critical("Critical level message")

        for handler in logger._logger.handlers:
            handler.flush()

        output = stdout_capture.getvalue()
        assert "Debug level message" in output
        assert "Info level message" in output
        assert "Warning level message" in output
        assert "Error level message" in output
        assert "Critical level message" in output

    def test_exception_logging(self, initialized_logger, stdout_capture):
        """Test abnormal log recording"""
        logger = LogManager.get_logger("common")
        logger.set_level(logging.ERROR)

        stdout_capture.truncate(0)
        stdout_capture.seek(0)

        try:
            raise ValueError("Test exception")
        except ValueError:
            logger.exception("Exception occurred")

        for handler in logger._logger.handlers:
            handler.flush()

        output = stdout_capture.getvalue()
        assert "Exception occurred" in output
        assert "Test exception" in output or "ValueError" in output

    def test_error_with_exc_info_prints_traceback(self, initialized_logger, stdout_capture):
        """``logger.error(msg, exc_info=True)`` must print the in-flight traceback.

        Stdlib logging treats ``exc_info=True`` as a contract: the logger
        captures ``sys.exc_info()`` and appends the traceback. The custom
        ``_emit`` must forward ``exc_info`` to the underlying stdlib logger
        instead of dropping it, otherwise every
        ``logger.error(..., exc_info=True)`` call silently loses its stack.
        """
        logger = LogManager.get_logger("common")
        logger.set_level(logging.ERROR)

        stdout_capture.truncate(0)
        stdout_capture.seek(0)

        try:
            raise ValueError("boom-for-exc-info-test")
        except ValueError:
            logger.error("crash captured", exc_info=True)

        for handler in logger._logger.handlers:
            handler.flush()

        output = stdout_capture.getvalue()
        assert "crash captured" in output
        assert "Traceback" in output
        assert "ValueError: boom-for-exc-info-test" in output

    def test_error_without_exc_info_omits_traceback(self, initialized_logger, stdout_capture):
        """A plain ``logger.error(msg)`` (no exc_info) must not fabricate a traceback."""
        logger = LogManager.get_logger("common")
        logger.set_level(logging.ERROR)

        stdout_capture.truncate(0)
        stdout_capture.seek(0)

        logger.error("plain error without exc info")

        for handler in logger._logger.handlers:
            handler.flush()

        output = stdout_capture.getvalue()
        assert "plain error without exc info" in output
        assert "Traceback" not in output


class TestLogManagerReset:
    """Test the log manager reset function"""

    def test_reset_clears_loggers(self, initialized_logger):
        """Test reset clears all loggers"""
        LogManager.get_logger("common")
        LogManager.get_logger("interface")

        assert len(LogManager.get_all_loggers()) > 0

        LogManager.reset()

        logger3 = LogManager.get_logger("common")
        assert isinstance(logger3, DefaultLogger)


class TestLogDirectoryCreation:
    """Test log directory creation function"""

    @staticmethod
    def test_create_nested_log_directory(temp_config_dir):
        """Test the creation of multi-level nested log directories (such as logs/run)"""
        nested_log_path = os.path.join(temp_config_dir.name, "logs", "run")
        nested_log_file = os.path.join(nested_log_path, "test.log")

        if os.path.exists(nested_log_path):
            import shutil

            shutil.rmtree(os.path.join(temp_config_dir.name, "logs"))

        config = {
            "log_file": nested_log_file,
            "output": ["file"],
            "level": logging.INFO,
            "backup_count": 5,
            "max_bytes": 1024 * 1024,
            "format": "%(asctime)s | %(levelname)s | %(message)s",
        }

        logger = DefaultLogger("test_nested", config)

        assert os.path.exists(nested_log_path), f"Directory {nested_log_path} should be created"
        assert os.path.isdir(nested_log_path), f"{nested_log_path} should be a directory"

        logger.info("Test nested directory log")

        # Access protected member for testing purposes
        for handler in logger._logger.handlers:  # pylint: disable=protected-access
            handler.flush()
            handler.close()

        assert os.path.exists(nested_log_file), f"Log file {nested_log_file} should be created"

        with open(nested_log_file, "r", encoding="utf-8") as f:
            content = f.read()
            assert "Test nested directory log" in content

    @staticmethod
    def test_create_log_directory_with_relative_path(temp_config_dir):
        """The test uses relative paths to create a log directory"""
        original_cwd = os.getcwd()
        try:
            os.chdir(temp_config_dir.name)

            relative_log_file = os.path.join("logs", "run", "relative_test.log")

            if os.path.exists("logs"):
                import shutil

                shutil.rmtree("logs")

            config = {
                "log_file": relative_log_file,
                "output": ["file"],
                "level": logging.INFO,
                "backup_count": 5,
                "max_bytes": 1024 * 1024,
                "format": "%(asctime)s | %(levelname)s | %(message)s",
            }

            logger = DefaultLogger("test_relative", config)

            abs_log_file = os.path.abspath(relative_log_file)
            abs_log_dir = os.path.dirname(abs_log_file)
            assert os.path.exists(abs_log_dir), f"Directory {abs_log_dir} should be created"

            logger.info("Test relative path log")

            # Access protected member for testing purposes
            for handler in logger._logger.handlers:  # pylint: disable=protected-access
                handler.flush()
                handler.close()

            assert os.path.exists(abs_log_file), f"Log file {abs_log_file} should be created"

        finally:
            os.chdir(original_cwd)

    @staticmethod
    def test_create_log_directory_failure_raises_exception(temp_config_dir):
        """An exception was thrown when the test failed to create the log directory"""
        from openjiuwen.core.common.exception.codes import StatusCode

        if sys.platform == "win32":
            invalid_log_file = "Z:\\invalid\\drive\\test.log"
        else:
            invalid_log_file = "/proc/invalid_path/test.log"

        config = {
            "log_file": invalid_log_file,
            "output": ["file"],
            "level": logging.INFO,
            "backup_count": 5,
            "max_bytes": 1024 * 1024,
            "format": "%(asctime)s | %(levelname)s | %(message)s",
        }

        with mock.patch("os.makedirs") as mock_makedirs:
            mock_makedirs.side_effect = OSError("Permission denied")

            with pytest.raises(BaseError) as exc_info:
                DefaultLogger('test_failure', config)

            assert exc_info.value.code == StatusCode.COMMON_LOG_PATH_INIT_FAILED.code
            assert "common log_path initialization failed" in exc_info.value.message

    @staticmethod
    def test_create_existing_directory_no_error(temp_config_dir):
        """No error will be reported when the test directory already exists"""
        existing_log_path = os.path.join(temp_config_dir.name, "logs", "existing")
        os.makedirs(existing_log_path, exist_ok=True)

        existing_log_file = os.path.join(existing_log_path, "test.log")

        config = {
            "log_file": existing_log_file,
            "output": ["file"],
            "level": logging.INFO,
            "backup_count": 5,
            "max_bytes": 1024 * 1024,
            "format": "%(asctime)s | %(levelname)s | %(message)s",
        }

        logger = DefaultLogger("test_existing", config)

        assert os.path.exists(existing_log_path)

        logger.info("Test existing directory")

        # Access protected member for testing purposes
        for handler in logger._logger.handlers:  # pylint: disable=protected-access
            handler.flush()
            handler.close()

        assert os.path.exists(existing_log_file)

    @staticmethod
    def test_log_path_validation(temp_config_dir):
        """Verify the legitimacy of the test log path"""
        from openjiuwen.core.common.exception.codes import StatusCode

        if sys.platform == "win32":
            sensitive_path = "C:\\Windows\\System32\\test.log"
        else:
            sensitive_path = "/etc/passwd"

        config = {
            "log_file": sensitive_path,
            "output": ["file"],
            "level": logging.INFO,
            "backup_count": 5,
            "max_bytes": 1024 * 1024,
            "format": "%(asctime)s | %(levelname)s | %(message)s",
        }

        with pytest.raises(BaseError) as exc_info:
            DefaultLogger('test_sensitive', config)

        assert exc_info.value.code == StatusCode.COMMON_LOG_PATH_INVALID.code
        assert "common log_path is invalid" in exc_info.value.message.lower()

    @staticmethod
    def test_lock_path_validation(temp_config_dir):
        """The directory of the rotation lock files is checked like the log file."""
        from openjiuwen.core.common.exception.codes import StatusCode

        if sys.platform == "win32":
            sensitive_path = "C:\\Windows\\System32"
        else:
            sensitive_path = "/etc/ssh"

        config = {
            "log_file": os.path.join(temp_config_dir.name, "app.log"),
            "output": ["file"],
            "level": logging.INFO,
            "lock_path": sensitive_path,
        }

        with pytest.raises(BaseError) as exc_info:
            DefaultLogger("test_sensitive_lock_path", config)

        assert exc_info.value.code == StatusCode.COMMON_LOG_PATH_INVALID.code
        assert not os.path.exists(os.path.join(sensitive_path, "app.log.lock"))

    @staticmethod
    def test_console_stream_supports_stderr_for_stdio_ipc(monkeypatch):
        """Console logging defaults to stdout and supports stderr via config, output, or env var."""
        monkeypatch.delenv("OPENJIUWEN_LOG_STREAM", raising=False)
        base_cfg = {"output": ["console"], "level": logging.INFO, "log_file": "common.log"}

        default_logger = DefaultLogger("test_stream_default", base_cfg)
        stream_handlers = [h for h in default_logger._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stdout

        stderr_cfg_logger = DefaultLogger("test_stream_cfg_stderr", {**base_cfg, "console_stream": "stderr"})
        stream_handlers = [h for h in stderr_cfg_logger._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr

        stderr_out_logger = DefaultLogger("test_stream_out_stderr", {**base_cfg, "output": ["stderr"]})
        stream_handlers = [h for h in stderr_out_logger._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr

        mixed_out_logger = DefaultLogger("test_stream_out_mixed", {**base_cfg, "output": ["console", "stderr"]})
        stream_handlers = [h for h in mixed_out_logger._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr

        explicit_stdout_logger = DefaultLogger(
            "test_stream_explicit_stdout",
            {**base_cfg, "output": ["console", "stderr"], "console_stream": "stdout"},
        )
        stream_handlers = [h for h in explicit_stdout_logger._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stdout

        monkeypatch.setenv("OPENJIUWEN_LOG_STREAM", "stderr")
        env_logger = DefaultLogger("test_stream_env_stderr", base_cfg)
        stream_handlers = [h for h in env_logger._logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) == 1 and stream_handlers[0].stream is sys.stderr
