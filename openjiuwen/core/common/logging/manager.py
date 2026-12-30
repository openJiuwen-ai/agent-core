# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""
Log Manager

This implementation is optimized for async environments (e.g., asyncio), with thread lock mechanism removed.
In single-threaded async environments, due to GIL and single-threaded execution characteristics,
no additional thread synchronization mechanism is needed.

Note: If used in multi-threaded environments, additional synchronization mechanisms may be required.
"""

import logging
from collections.abc import Callable, Mapping
from os import PathLike
from typing import (
    Any,
    Dict,
    Optional,
    Type,
)

from openjiuwen.core.common.logging.protocol import LoggerProtocol


class LogManager:
    """
    Log Manager Class

    Provides logger creation, registration, and retrieval functionality.
    Optimized for async environments, no thread locks used.
    """

    _loggers: Dict[str, LoggerProtocol] = {}
    _initialized = False
    _default_logger_class: Optional[Type[LoggerProtocol]] = None
    _selected_backend: Optional[str] = None
    _default_logger_class_explicit = False

    @classmethod
    def set_default_logger_class(cls, logger_class: Type[LoggerProtocol]) -> None:
        """Set default logger class.

        The class set here is remembered until :meth:`reset` is called, so that a later backend
        switch does not replace it. Classes merely derived from a backend are re-derived on every
        resolution instead, so a failed initialization cannot leave a stale class behind.
        """
        cls._default_logger_class = logger_class
        cls._default_logger_class_explicit = True

    @classmethod
    def initialize(cls, backend: Optional[str] = None) -> None:
        """
        Initialize log manager

        Note: In async environments, this is typically called only once at application startup.
        If called multiple times, already initialized parts will be skipped (idempotent operation).
        """
        if cls._initialized:
            return

        cls._selected_backend = backend.strip().lower() if isinstance(backend, str) and backend.strip() else None
        log_config = cls._get_log_config()
        resolved_backend = cls._resolve_backend()

        default_logger_class = cls._get_default_logger_class(resolved_backend)

        if log_config:
            all_configs: Dict[str, Dict[str, Any]] = log_config.get_all_configs(  # type: ignore[attr-defined]
                backend=resolved_backend
            )
            # Build into a local mapping first: if one of the loggers fails to construct (for example
            # a file sink cannot be opened), the instances created so far must not be published, so
            # that a later initialize() — possibly with another backend — rebuilds every logger
            # instead of silently keeping instances of the previous backend and config.
            pending: Dict[str, LoggerProtocol] = {}
            try:
                for log_type, config in all_configs.items():  # type: ignore[misc]
                    if log_type not in cls._loggers:
                        pending[log_type] = default_logger_class(log_type, config)  # type: ignore[call-arg]
            except Exception:
                for created_logger in pending.values():
                    close_created = getattr(created_logger, "close", None)
                    if callable(close_created):
                        close_created()
                raise
            cls._loggers.update(pending)
        else:
            raise RuntimeError(
                "LogConfig not available. Please ensure extensions.common. configs.log_config is properly configured."
            )

        cls._initialized = True

    @staticmethod
    def create_file_handler(
        path: str | PathLike[str],
        *,
        level: int = logging.NOTSET,
        max_bytes: int = 20 * 1024 * 1024,
        backup_count: int = 20,
        lock_path: str | PathLike[str] | None = None,
        log_lock_dir: str | PathLike[str] | None = None,
        lock_on_log_file: bool = False,
        formatter: logging.Formatter | None = None,
        owner_only: bool = False,
    ) -> logging.FileHandler:
        """Build a Core file sink for a standard-library logger.

        The caller attaches and closes the handler. The handler follows the
        source logger's lifetime across Core category configuration changes.
        Writers sharing a log can use the same ``log_lock_dir`` to coordinate
        appends and rotation through one lock file. Use ``lock_on_log_file``
        on all writers to coordinate directly on the active file.
        """
        from openjiuwen.core.common.logging.default.default_impl import SafeRotatingFileHandler

        handler = SafeRotatingFileHandler(
            filename=path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            errors="backslashreplace",
            lock_path=lock_path,
            log_lock_dir=log_lock_dir,
            lock_on_log_file=lock_on_log_file,
            owner_only=owner_only,
        )
        handler.setLevel(level)
        handler.setFormatter(formatter)
        return handler

    @classmethod
    def attach_file_handler(
        cls,
        logger: logging.Logger,
        path: str | PathLike[str],
        *,
        level: int,
        max_bytes: int,
        backup_count: int,
        lock_path: str | PathLike[str] | None = None,
        log_lock_dir: str | PathLike[str] | None = None,
        lock_on_log_file: bool = False,
        privacy_filter: logging.Filter | None = None,
        owner_only: bool = False,
    ) -> logging.FileHandler:
        """Replace the Core file sink, lowering the logger threshold if needed."""
        formatter = logging.Formatter(
            "%(asctime)s.%(msecs)03d | %(levelname)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        handler = cls.create_file_handler(
            path,
            level=level,
            max_bytes=max_bytes,
            backup_count=backup_count,
            lock_path=lock_path,
            log_lock_dir=log_lock_dir,
            lock_on_log_file=lock_on_log_file,
            formatter=formatter,
            owner_only=owner_only,
        )
        if privacy_filter is not None:
            handler.addFilter(privacy_filter)
        name = f"{logger.name}.file"
        for previous in logger.handlers[:]:
            if previous.get_name() == name:
                logger.removeHandler(previous)
                previous.close()
        handler.set_name(name)
        logger.addHandler(handler)
        if handler.level != logging.NOTSET and handler.level < logger.getEffectiveLevel():
            logger.setLevel(handler.level)
        return handler

    @staticmethod
    def resolve_file_rotation(
        settings: Mapping[str, Any],
        service: str | None = None,
        *,
        warn: Callable[[str], None] | None = None,
    ) -> dict[str, int]:
        """Resolve each service's rotation setting over the application defaults."""
        from openjiuwen.core.common.logging.default.constant import DEFAULT_INNER_LOG_CONFIG

        result = {key: DEFAULT_INNER_LOG_CONFIG[key] for key in ("max_bytes", "backup_count")}
        scoped = settings.get(service) if service is not None else None
        sections = [(settings, "logging")]
        if isinstance(scoped, Mapping):
            sections.append((scoped, f"logging.{service}"))
        for section, prefix in sections:
            for key, fallback in result.items():
                value = section.get(key)
                if value is None:
                    continue
                minimum = 1 if key == "max_bytes" else 0
                if type(value) is not int or value < minimum:
                    if warn:
                        warn(f"invalid {prefix}.{key}; using {fallback}")
                else:
                    result[key] = value
        return result

    @classmethod
    def register_logger(cls, log_type: str, logger: LoggerProtocol) -> None:
        """
        Register custom logger

        Args:
            log_type: Log type identifier
            logger: Logger instance, must implement LoggerProtocol

        Raises:
            TypeError: If logger does not implement LoggerProtocol
        """
        # Runtime type check to ensure logger implements required protocol methods
        if not hasattr(logger, "info") or not hasattr(logger, "debug"):
            raise TypeError(f"Logger must implement LoggerProtocol, got {type(logger)}")

        cls._loggers[log_type] = logger

    @classmethod
    def get_logger(cls, log_type: str) -> LoggerProtocol:
        """
        Get logger, create default logger if not exists

        Args:
            log_type: Log type identifier

        Returns:
            Logger instance

        Raises:
            RuntimeError: If config is unavailable and logger does not exist
        """
        if not cls._initialized:
            cls.initialize()

        if log_type not in cls._loggers:
            log_config = cls._get_log_config()
            resolved_backend = cls._resolve_backend()
            default_logger_class = cls._get_default_logger_class(resolved_backend)

            if log_config:
                config = log_config.get_custom_config(  # type: ignore[attr-defined]
                    log_type, backend=resolved_backend
                )
            else:
                raise RuntimeError(f"LogConfig not available. Cannot create logger for '{log_type}'.")

            cls._loggers[log_type] = default_logger_class(log_type, config)  # type: ignore[call-arg]

        return cls._loggers[log_type]

    @classmethod
    def get_all_loggers(cls) -> Dict[str, LoggerProtocol]:
        """
        Get all registered loggers

        Returns:
            Copy dictionary of all loggers
        """
        if not cls._initialized:
            cls.initialize()
        return cls._loggers.copy()

    @classmethod
    def reset(cls) -> None:
        """
        Reset log manager

        Clear all loggers and initialization state.
        Mainly used for testing scenarios.
        """
        for logger in cls._loggers.values():
            close_logger = getattr(logger, "close", None)
            if callable(close_logger):
                close_logger()
        cls._loggers = {}
        cls._initialized = False
        cls._default_logger_class = None
        cls._default_logger_class_explicit = False
        cls._selected_backend = None
        try:
            from openjiuwen.core.common.logging import reset_lazy_loggers
        except ImportError:
            return
        reset_lazy_loggers()

        try:
            from openjiuwen.core.common.logging.events import reset_common_logger_cache
        except ImportError:
            return
        reset_common_logger_cache()

    @classmethod
    def _get_default_logger_class(cls, backend: Optional[str] = None) -> Type[LoggerProtocol]:
        resolved_backend = backend or cls._resolve_backend()

        if resolved_backend and not cls._default_logger_class_explicit:
            # Derived from the backend, so re-derive on every call: a class cached before a failed
            # initialize() must not outlive that failure and pair with a config of another backend.
            cls._default_logger_class = cls._get_logger_class_for_backend(resolved_backend)
        elif resolved_backend and cls._is_builtin_logger_class(cls._default_logger_class):
            # An explicitly set builtin class pins the backend it belongs to; pairing it with the
            # config of another backend would silently lose sinks (e.g. DefaultLogger + loguru).
            backend_logger_class = cls._get_logger_class_for_backend(resolved_backend)
            if cls._default_logger_class is not backend_logger_class:
                raise RuntimeError(
                    f"Logger class set by set_default_logger_class() is incompatible with backend "
                    f"'{resolved_backend}': expected {backend_logger_class.__name__}, "
                    f"got {cls._default_logger_class.__name__}."  # type: ignore[union-attr]
                )

        if cls._default_logger_class is None:
            try:
                from openjiuwen.core.common.logging.default.default_impl import DefaultLogger

                cls._default_logger_class = DefaultLogger
            except ImportError as e:
                raise RuntimeError("No default logger class set and cannot import DefaultLogger from extensions") from e
        return cls._default_logger_class

    @classmethod
    def _resolve_backend(cls) -> Optional[str]:
        """
        Resolve the effective logging backend from a single source.

        Explicitly selected backend (initialize(backend=...)) wins; otherwise fall back to the
        backend declared in the logging config. Logger class resolution and logger config
        building must both use this value, so that a logger never ends up with a class from one
        backend and a config from another.
        """
        return cls._selected_backend or cls._get_configured_backend()

    @classmethod
    def _get_configured_backend(cls) -> Optional[str]:
        log_config = cls._get_log_config()
        if log_config is None or not hasattr(log_config, "get_backend"):
            return None
        return log_config.get_backend()  # type: ignore[no-any-return]

    @classmethod
    def _is_builtin_logger_class(cls, logger_class: Optional[Type[LoggerProtocol]]) -> bool:
        """Tell whether ``logger_class`` is one of the builtin backend implementations."""
        if logger_class is None:
            return False
        for backend_name in ("default", "loguru"):
            try:
                if cls._get_logger_class_for_backend(backend_name) is logger_class:
                    return True
            except RuntimeError:
                continue
        return False

    @classmethod
    def _get_logger_class_for_backend(cls, backend: str) -> Type[LoggerProtocol]:
        backend_name = backend.strip().lower()

        if backend_name == "default":
            from openjiuwen.core.common.logging.default.default_impl import DefaultLogger

            return DefaultLogger

        if backend_name == "loguru":
            try:
                from openjiuwen.core.common.logging.loguru.loguru_impl import LoguruLogger
            except ImportError as e:
                raise RuntimeError("Loguru backend requested but loguru is not available.") from e

            return LoguruLogger

        raise RuntimeError(f"Unsupported logging backend: {backend}")

    @classmethod
    def _get_log_config(cls) -> Optional[object]:
        try:
            from openjiuwen.core.common.logging.log_config import log_config

            return log_config
        except ImportError:
            return None
