"""Embedded personal-context Core runtime.

``PersonalContext`` owns the small amount of orchestration needed by the first embedded
version: one in-memory pipeline queue, one consumer, one scheduler coroutine
per enabled provider, and an atomic JSON cursor per provider.  There is no
database, transport, or additional runtime class here. Capacity maintenance may
use a disposable file-commit worker so optional deletion has a short lifetime.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Mapping, TypeVar, cast
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import Model
from openjiuwen.core.foundation.store.base_embedding import EmbeddingConfig
from openjiuwen.harness.personal_context import _maintenance_queue as maintenance_queue
from openjiuwen.harness.personal_context._model_retry import ModelRetryFactory
from openjiuwen.harness.personal_context._organization import organization_diagnostic, reference_failure_info
from openjiuwen.harness.personal_context._run_token_usage import RunUsage, run_usage_scope, summarize_run_usage
from openjiuwen.harness.personal_context._run_token_usage_store import (
    delete_run_usage,
    read_usage_summaries,
    save_run_usage,
    submit_usage_io,
)
from openjiuwen.harness.personal_context.config import PersonalContextConfig, PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.context_graph import (
    build_context_graph,
    build_context_tree,
    read_context_graph_page,
    search_context_graph,
)
from openjiuwen.harness.personal_context.context_pipeline import ContextPipelineService, _atomic_write
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.fetch.browser_bookmarks import BrowserBookmarksFetchService
from openjiuwen.harness.personal_context.fetch.cursor_selection import (
    _failure_resource_prefix,
    pending_candidate_resources,
    record_pending_candidates,
    compact_cursor,
    record_completed_candidates,
    record_failed_candidates,
)
from openjiuwen.harness.personal_context.fetch.feishu import (
    FeishuFetchService,
    _lark_cli_auth_status,
    _lark_cli_begin_authorization,
    _lark_cli_begin_config_init,
    _lark_cli_finish_authorization,
    _lark_cli_finish_config_init,
    _safe_cli_output,
    supported_read_scopes,
)
from openjiuwen.harness.personal_context.fetch.gitcode import GitCodeFetchService
from openjiuwen.harness.personal_context.fetch.github import GitHubFetchService
from openjiuwen.harness.personal_context.fetch.local_files import (
    FILE_CONVERSION_INVALID,
    LocalFilesFetchService,
    safe_file_item_ref,
)
from openjiuwen.harness.personal_context.fetch.rss_feed import RssFeedFetchService
from openjiuwen.harness.personal_context.fetch.toutiao_reader import ToutiaoReaderFetchService
from openjiuwen.harness.personal_context.fetch.bilibili_reader import BilibiliReaderFetchService
from openjiuwen.harness.personal_context.fetch.zhihu_reader import ZhihuReaderFetchService
from openjiuwen.harness.personal_context.models import FetchBatch, PersonalContextStatus
from openjiuwen.harness.personal_context.path_safety import service_storage_segment, validate_service_id
from openjiuwen.harness.personal_context.source_metadata import read_source_detail
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

_T = TypeVar("_T")

_QUEUE_CAPACITY = 8
_PIPELINE_CANCEL_GRACE_SECONDS = 5.0
_STOP_FINALIZE_TIMEOUT_SECONDS = 60.0
_CAPACITY_MAX_SECONDS = 3.0
_CONTROL_LOCK_TIMEOUT_SECONDS = 0.5
_CURSOR_SCHEMA_VERSION = 1
_MAX_CURSOR_BYTES = 512 * 1024
_COLLECTION_VIEW_MARKER = "_current_collection_view"
_MAX_ITEM_DIAGNOSTICS = 20
_AUTHORIZATION_FAILED = "Feishu authorization failed"
_AUTHORIZATION_STATUS_UNAVAILABLE = "Feishu authorization status is unavailable"
_CONFIG_INIT_STEP = "config_init"
_DEVICE_AUTHORIZATION_STEP = "device_authorization"
_AUTHORIZATION_STEPS = {_CONFIG_INIT_STEP, _DEVICE_AUTHORIZATION_STEP}
_CONFIG_INIT_TIMEOUT_SECONDS = 30.0 * 60.0


@contextlib.asynccontextmanager
async def _control_lock(lock: asyncio.Lock):
    """Bound contention without adding a task switch to uncontended state access."""
    try:
        async with asyncio.timeout(_CONTROL_LOCK_TIMEOUT_SECONDS):
            await lock.acquire()
    except asyncio.TimeoutError as exc:
        raise _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "PersonalContext control is busy") from exc
    try:
        yield
    finally:
        lock.release()


def _consume_authorization_task(task: asyncio.Task[object]) -> None:
    with contextlib.suppress(asyncio.CancelledError, Exception):
        task.exception()


_PROVIDER_TYPES: dict[str, type[ContextFetchService]] = {
    "local_files": LocalFilesFetchService,
    "github": GitHubFetchService,
    "gitcode": GitCodeFetchService,
    "feishu": FeishuFetchService,
    "browser_bookmarks": BrowserBookmarksFetchService,
    "zhihu_reader": ZhihuReaderFetchService,
    "toutiao_reader": ToutiaoReaderFetchService,
    "bilibili": BilibiliReaderFetchService,
    "rss_feed": RssFeedFetchService,
}


def _error(status: StatusCode, message: str, *, cause: BaseException | None = None) -> BaseError:
    return build_error(status, error_msg=message, cause=cause)


def _state_error(message: str) -> BaseError:
    return _error(StatusCode.CONTEXT_PROACTIVE_STATE_INVALID, message)


def _file_error(message: str, *, cause: BaseException | None = None) -> BaseError:
    return _error(StatusCode.CONTEXT_PROACTIVE_FILE_EXECUTION_ERROR, message, cause=cause)


def _fetch_error(message: str, *, cause: BaseException | None = None) -> BaseError:
    return _error(StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR, message, cause=cause)


def _safe_service_id(value: object) -> str:
    try:
        return validate_service_id(value)
    except ValueError as exc:
        raise _state_error(str(exc)) from exc


def _redact_text(value: object, *, limit: int = 512) -> str:
    """Return a bounded error message without URL query credentials."""
    text = str(value).replace("\r", " ").replace("\n", " ")
    if "://" in text:
        # Keep the host/path while removing URL userinfo and query/fragment.
        for token in re.findall(r"https?://[^\s]+", text, flags=re.IGNORECASE):
            parsed = urlsplit(token.rstrip(".,;"))
            safe = urlunsplit((parsed.scheme, parsed.hostname or "", parsed.path, "", ""))
            text = text.replace(token, safe)
    text = re.sub(
        r"(?i)(token|api[_ -]?key|password|secret|authorization|cookie|credential)\s*[:=]\s*[^,;\s]+",
        r"\1=<redacted>",
        text,
    )
    return text[:limit]


def _describe_error(value: object) -> str:
    """Return a non-empty, redacted error description."""

    text = _redact_text(value)
    if text:
        return text
    # Message-less exceptions (for example a bare TimeoutError) would otherwise be
    # recorded as an empty last_error, leaving the failure undiagnosable.
    return f"{type(value).__name__} (no message)"


def _merge_visual_results(previous: object, current: dict[str, object]) -> dict[str, object]:
    """Accumulate bounded image diagnostics without retaining individual requests."""
    previous = previous if isinstance(previous, dict) else {}
    result: dict[str, object] = {
        field: int(previous.get(field, 0)) + int(current.get(field, 0))
        for field in ("images_total", "images_succeeded", "images_failed", "images_skipped")
    }
    if "text_succeeded_image_failed_items" in previous or "text_succeeded_image_failed_items" in current:
        result["text_succeeded_image_failed_items"] = (
            int(previous.get("text_succeeded_image_failed_items", 0))
            + int(current.get("text_succeeded_image_failed_items", 0))
        )
    old_usage = previous.get("usage", {})
    new_usage = current.get("usage", {})
    result["usage"] = {
        field: int(old_usage.get(field, 0)) + int(new_usage.get(field, 0))
        for field in ("input_tokens", "output_tokens", "unknown_calls")
    }
    return result


def _collection_run_view(record: Mapping[str, object], *, current: bool = False) -> dict[str, object]:
    """Project the collection card without changing maintenance, history, or retry state."""
    result = deepcopy(dict(record))
    result.pop("capacity_maintenance", None)
    verified = result.pop(_COLLECTION_VIEW_MARKER, False)
    if current or verified:
        return result

    # Old histories interleaved previous quarantine entries with real round failures.
    # Use the recorded round boundaries, not the position or number of historical examples.
    result.pop("vision_processing", None)
    errors = []
    failed = cast(int, result["failed_items"])
    started_at = record.get("started_at")
    finished_at = record.get("finished_at")
    if failed and isinstance(started_at, str) and isinstance(finished_at, str):
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        finish = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        for error in cast(list[dict[str, object]], result["item_errors"]):
            failed_at = cast(str, error["failed_at"])
            if start <= datetime.fromisoformat(failed_at.replace("Z", "+00:00")) <= finish:
                errors.append(error)
    result["quarantined_items"] = 0
    result["item_errors"] = errors
    result["omitted_item_errors"] = max(0, failed - len(errors))
    return result


def _fetch_run_status(
    service_id: str,
    *,
    run_state: str,
    total_items: int = 0,
    completed_items: int = 0,
    failed_items: int = 0,
    quarantined_items: int = 0,
    item_errors: tuple[dict[str, object], ...] | list[dict[str, object]] = (),
    omitted_item_errors: int = 0,
    last_error: str | None = None,
    phase: str = "processing",
    progress_percent: int | None = None,
) -> dict[str, object]:
    completed_terminal = run_state in {"succeeded", "partial_succeeded"}
    all_items_failed = (
        run_state == "failed"
        and last_error is None
        and total_items > 0
        and completed_items == 0
        and failed_items == total_items
    )
    if progress_percent is not None:
        percent = min(100, max(0, progress_percent))
    elif completed_terminal or all_items_failed:
        percent = 100
    elif phase == "organizing":
        percent = 25
    elif phase == "validating":
        percent = 90
    elif phase == "committing":
        percent = 97
    elif total_items > 0:
        percent = 5 + min(15, (completed_items + failed_items) * 15 // total_items)
    else:
        percent = 0
    result = {
        "service_id": service_id,
        "run_state": run_state,
        "progress_percent": percent,
        "total_items": total_items,
        "completed_items": completed_items,
        "failed_items": failed_items,
        "quarantined_items": quarantined_items,
        "item_errors": deepcopy(list(item_errors)),
        "omitted_item_errors": omitted_item_errors,
        "last_error": last_error,
    }
    if phase in {"queued", "reviewing", "repairing_1", "reviewing_1", "repairing_2", "reviewing_2"}:
        result["phase"] = phase
    return result


def _terminal_fetch_run_status(
    service_id: str,
    current: Mapping[str, object],
    *,
    run_state: str,
    total_items: int,
    completed_items: int,
    failed_items: int | None = None,
    quarantined_items: int | None = None,
    item_errors: tuple[dict[str, object], ...] | list[dict[str, object]] | None = None,
    omitted_item_errors: int | None = None,
    last_error: str | None = None,
) -> dict[str, object]:
    """Build a terminal snapshot without losing the last real phase progress."""

    return _fetch_run_status(
        service_id,
        run_state=run_state,
        total_items=total_items,
        completed_items=completed_items,
        failed_items=(
            cast(int, current.get("failed_items", 0)) if failed_items is None else failed_items
        ),
        quarantined_items=(
            cast(int, current.get("quarantined_items", 0))
            if quarantined_items is None
            else quarantined_items
        ),
        item_errors=(
            cast(list[dict[str, object]], current.get("item_errors", []))
            if item_errors is None
            else item_errors
        ),
        omitted_item_errors=(
            cast(int, current.get("omitted_item_errors", 0))
            if omitted_item_errors is None
            else omitted_item_errors
        ),
        last_error=last_error,
        progress_percent=cast(int, current.get("progress_percent", 0)),
    )


async def _wait_for_fetch_stop(
    task: asyncio.Task[None],
    *,
    pipeline_cancel: Awaitable[None] | None,
    service_id: str,
    run_id: str | None,
) -> None:
    """Wait within one shared budget for pipeline cancellation and run finalization."""

    deadline = asyncio.get_running_loop().time() + _STOP_FINALIZE_TIMEOUT_SECONDS
    if pipeline_cancel is not None:
        try:
            await asyncio.wait_for(
                pipeline_cancel,
                timeout=min(_PIPELINE_CANCEL_GRACE_SECONDS, _STOP_FINALIZE_TIMEOUT_SECONDS),
            )
        except asyncio.TimeoutError:
            logger.warning(
                "PersonalContext fetch run pipeline cancellation grace exceeded "
                "service_id=%s run_id=%s grace_seconds=%.3f",
                service_id,
                run_id,
                min(_PIPELINE_CANCEL_GRACE_SECONDS, _STOP_FINALIZE_TIMEOUT_SECONDS),
            )
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise asyncio.TimeoutError
    await asyncio.wait_for(asyncio.shield(task), timeout=remaining)


def _copy_run_candidates(value: object) -> tuple[dict[str, object], ...]:
    if not isinstance(value, tuple):
        raise _fetch_error("provider prepare_run must return a tuple")
    required_fields = {
        "stable_id",
        "revision_id",
        "candidate_time",
        "resource_lane",
        "locator",
    }
    candidates: list[dict[str, object]] = []
    for raw_candidate in value:
        if not isinstance(raw_candidate, Mapping):
            raise _fetch_error("provider prepared an invalid candidate")
        candidate = dict(raw_candidate)
        for field_name in required_fields:
            field_value = candidate.get(field_name)
            if not isinstance(field_value, str) or not field_value.strip():
                raise _fetch_error(f"provider candidate {field_name} must be a non-empty string")
        try:
            candidate_time = datetime.fromisoformat(str(candidate["candidate_time"]).replace("Z", "+00:00"))
        except ValueError as exc:
            raise _fetch_error("provider candidate_time must be RFC 3339", cause=exc) from exc
        if candidate_time.tzinfo is None:
            raise _fetch_error("provider candidate_time must include a timezone")
        candidates.append(candidate)
    return tuple(candidates)


def _source_fingerprint(config: PersonalContextFetchServiceConfig) -> str:
    payload = {"provider": config.provider, "source": config.source}
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise _file_error("source configuration is not JSON serializable", cause=exc) from exc
    return hashlib.sha256(encoded).hexdigest()


def _assert_no_symlink_chain(path: Path) -> None:
    current = path
    while True:
        if current.is_symlink():
            raise _file_error("cursor path must not traverse a symlink")
        parent = current.parent
        if parent == current:
            return
        current = parent


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _authorization_expiry_monotonic(expires_at: str, *, now: float) -> float:
    try:
        expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        remaining = (expires.astimezone(UTC) - datetime.now(UTC)).total_seconds()
    except (TypeError, ValueError):
        remaining = 600.0
    return now + max(1.0, remaining)


def _authorization_failure_text(prefix: str, exc: BaseException) -> str:
    """Append the underlying reason only when it comes from our own sanitized error chain.

    ``BaseError`` messages originate from ``_cli_error_message``/``_safe_cli_output``
    (already URL/secret-redacted); arbitrary exception text may embed local paths or
    tokens, so it stays hidden behind the stable prefix.
    """

    if isinstance(exc, BaseError):
        detail = _safe_cli_output(exc.message or str(exc))
        if detail:
            return f"{prefix}: {detail}"
    return prefix


def _authorization_result(
    *,
    required_scopes: tuple[str, ...],
    granted_scopes: set[str],
    task: asyncio.Task[None] | None,
    challenge: Mapping[str, object] | None,
    error: str | None,
    configured: bool | None = None,
    error_step: str | None = None,
) -> dict[str, object]:
    verification_url: str | None = None
    expires_at: str | None = None
    authorization_step: str | None = None
    if task is not None and not task.done():
        state = "authorizing"
        if challenge is not None:
            raw_url = challenge.get("verification_url")
            raw_expiry = challenge.get("expires_at")
            raw_step = challenge.get("authorization_step")
            verification_url = raw_url if isinstance(raw_url, str) else None
            expires_at = raw_expiry if isinstance(raw_expiry, str) else None
            authorization_step = raw_step if isinstance(raw_step, str) and raw_step in _AUTHORIZATION_STEPS else None
        result_error = None
    elif error is not None:
        state = "authorization_failed"
        authorization_step = error_step if error_step in _AUTHORIZATION_STEPS else None
        result_error = error
    elif set(required_scopes).issubset(granted_scopes):
        state = "authorized"
        result_error = None
    elif granted_scopes:
        state = "authorization_required"
        authorization_step = _DEVICE_AUTHORIZATION_STEP if configured else _CONFIG_INIT_STEP
        result_error = None
    else:
        state = "not_authorized"
        if configured is not None:
            authorization_step = _DEVICE_AUTHORIZATION_STEP if configured else _CONFIG_INIT_STEP
        result_error = None
    return {
        "provider": "feishu",
        "state": state,
        "authorization_step": authorization_step,
        "verification_url": verification_url,
        "expires_at": expires_at,
        "error": result_error,
    }


class PersonalContext:
    """Core aggregate for the embedded personal-context runtime."""

    FetchServiceConfig = PersonalContextFetchServiceConfig
    Config = PersonalContextConfig
    Status = PersonalContextStatus
    Error = BaseError

    @staticmethod
    def _status_for_name(name: str) -> StatusCode:
        """Return a PersonalContext-owned status for Host error translation."""

        return getattr(StatusCode, name, StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID)

    def __init__(
        self, *, home: str | Path, model_factory: Callable[..., Model] | None = None,
        model_retry_factory: ModelRetryFactory | None = None,
        audio_transcriber: Callable[..., Awaitable[dict[str, object]]] | None = None,
    ) -> None:
        """Use host model construction and optional request-error retry policy."""
        self._home = Path(home).expanduser().resolve()
        self._model_factory = model_factory
        self._model_retry_factory = model_retry_factory
        self._bilibili_audio_transcriber = None
        self._bilibili_audio_configuration_key = None
        self._audio_transcriber = audio_transcriber
        self._state = "CREATED"
        self._state_lock = asyncio.Lock()
        self._activation_task: asyncio.Task[None] | None = None
        self._authorization_lock = asyncio.Lock()
        self._authorization_start_task: asyncio.Task[dict[str, object]] | None = None
        self._authorization_task: asyncio.Task[None] | None = None
        self._authorization_challenge: dict[str, object] | None = None
        self._authorization_error: str | None = None
        self._authorization_error_step: str | None = None

        self._config: PersonalContextConfig | None = None
        self._embedding_config: EmbeddingConfig | None = None
        self._last_error: dict[str, object] | None = None

        self._pipeline_queue: asyncio.Queue[object] = asyncio.Queue(maxsize=_QUEUE_CAPACITY)
        self._publication_plans: dict[tuple[str, str], dict[str, object]] = {}
        self._pipeline_service: ContextPipelineService | None = None

        self._fetch_lock = asyncio.Lock()
        self._work_slots = asyncio.Semaphore(5)
        self._knowledge_maintenance = maintenance_queue.create_lane(
            home=self._home,
            config=lambda: self._config,
            work_slots=lambda: self._work_slots,
            fetch_busy=lambda: any(not task.done() for task in self._active_fetch_run_tasks.values()),
            pipeline=lambda: self._pipeline_service,
            model_options=self._maintenance_model_options,
        )
        self._local_maintenance_inputs: dict[tuple[str, str], dict] = {}
        self._history_write_tasks: dict[str, asyncio.Task[None]] = {}
        self._fetch_tasks: dict[str, asyncio.Task[None]] = {}
        self._fetch_stop_events: dict[str, asyncio.Event] = {}
        self._fetch_providers: dict[str, ContextFetchService] = {}
        self._manual_fetch_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_fetch_run_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_fetch_run_stop_events: dict[str, asyncio.Event] = {}
        self._fetch_running: set[str] = set()
        self._fetch_states: dict[str, str] = {}
        self._fetch_errors: dict[str, str] = {}
        self._fetch_run_progress: dict[str, dict[str, object]] = {}
        self._fetch_run_history: dict[str, list[dict[str, object]]] = {}
        self._fetch_run_identity: dict[str, dict[str, object]] = {}
        self._fetch_run_profile: dict[str, str] = {}
        self._fetch_run_results: dict[str, dict[str, object]] = {}
        self._fetch_run_usage: dict[tuple[str, str], RunUsage] = {}
        self._fetch_stop_phases: dict[str, str] = {}
        self._invalidated_fetch_runs: set[tuple[str, str]] = set()
        self._query_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pc-query")

    def _set_embedding_configuration(
        self,
        *,
        model_name: str | None,
        base_url: str | None,
        api_key: str | None,
    ) -> None:
        """Set the Host-owned in-memory embedding configuration while stopped."""

        candidate = (
            EmbeddingConfig(model_name=model_name, base_url=base_url, api_key=api_key)
            if model_name and base_url and api_key
            else None
        )
        if self._state in {"STARTING", "RUNNING", "STOPPING"}:
            if candidate == self._embedding_config:
                return
            raise _state_error("embedding configuration can only change while stopped")
        self._embedding_config = candidate

    def set_audio_transcriber(
        self, audio_transcriber: Callable[..., Awaitable[dict[str, object]]] | None
    ) -> None:
        """Install or replace the host-owned local audio transcriber for file providers."""
        self._audio_transcriber = audio_transcriber
        for provider in self._fetch_providers.values():
            if isinstance(provider, LocalFilesFetchService):
                provider.set_audio_transcriber(audio_transcriber)

    async def set_configuration(self, config: PersonalContextConfig) -> None:
        """Replace stopped configuration, or hot-update only the knowledge byte limit."""
        if not isinstance(config, PersonalContext.Config):
            raise _error(StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, "config must be PersonalContext.Config")
        async with _control_lock(self._state_lock):
            if self._config is not None and self._state in {"CONFIGURED", "RUNNING", "STOPPED"}:
                capacity_update = self._config.model_copy(update={"max_context_size_mb": config.max_context_size_mb})
                # Host model resolution generates a new client ID even when the
                # actual model settings are unchanged. Keep the live client.
                excluded = {"model_client": {"client_id"}, "vision_model_client": {"client_id"}}
                if capacity_update.model_dump(exclude=excluded) == config.model_dump(exclude=excluded):
                    self._config = capacity_update
                    if self._pipeline_service is not None:
                        self._pipeline_service.replace_configuration(capacity_update)
                    return
            if self._state in {"STARTING", "RUNNING", "STOPPING", "FAILED"}:
                raise _state_error("PersonalContext must be stopped before configuration changes")
            if self._config == config:
                if self._state == "CREATED":
                    self._state = "CONFIGURED"
                return
            previous_config = self._config
        try:
            from .knowledge_maintenance import initialize_legacy_levels
            await initialize_legacy_levels(self._home)
        except Exception as exc:
            logger.warning("PersonalContext optional legacy level initialization failed (%s)", type(exc).__name__)
        # Slow history reads and authorization cleanup do not own the state lock.
        history = {
            service.service_id: await self._run_query(self._read_run_history, service.service_id)
            for service in config.fetch_services
        }
        for service in config.fetch_services:
            await self._run_query(self._read_cursor_for_config, service)
        async with _control_lock(self._state_lock):
            if self._config is not previous_config or self._state in {"STARTING", "RUNNING", "STOPPING", "FAILED"}:
                raise _state_error("PersonalContext configuration changed while loading")
            await self._cancel_authorization(clear_error=True)
            self._fetch_run_history = history
            self._fetch_run_identity = {}
            self._config = config
            self._fetch_states = {service.service_id: "STOPPED" for service in config.fetch_services}
            self._fetch_errors = {}
            self._fetch_run_progress = {
                service.service_id: _fetch_run_status(service.service_id, run_state="idle")
                for service in config.fetch_services
            }
            self._fetch_providers = {}
            self._fetch_tasks = {}
            self._fetch_stop_events = {}
            self._manual_fetch_tasks = {}
            self._active_fetch_run_tasks = {}
            self._active_fetch_run_stop_events = {}
            self._fetch_stop_phases = {}
            self._fetch_running = set()
            self._invalidated_fetch_runs = set()
            self._last_error = None
            self._state = "CONFIGURED"
        for service_id in history:
            self._load_run_token_usage(service_id)

    async def _required_authorization_scopes(self, provider: str) -> tuple[str, ...]:
        if provider != "feishu":
            raise _state_error("provider authorization is only supported for feishu")
        config = self._config
        if config is None:
            raise _state_error("PersonalContext has not been configured")
        return supported_read_scopes()

    async def start_collection(self) -> None:
        """Enable collection and start its Pipeline and service schedulers."""

        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if not config.collection_enabled:
                self._config = config.model_copy(update={"collection_enabled": True})
        await self.activate_runtime()

    async def stop_collection(self, *, timeout_seconds: float = 30.0) -> None:
        """Disable collection and cancel every active round before stopping the Pipeline."""

        if timeout_seconds <= 0:
            raise _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "timeout_seconds must be greater than zero")
        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if config.collection_enabled:
                self._config = config.model_copy(update={"collection_enabled": False})
        await self._deactivate_runtime(
            timeout_seconds=timeout_seconds,
            cancel_authorization=False,
            cancel_fetch_runs=True,
        )

    async def start_agent_use(self) -> None:
        """Enable Agent use without starting collection work."""

        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if not config.agent_use_enabled:
                self._config = config.model_copy(update={"agent_use_enabled": True})

    async def stop_agent_use(self) -> None:
        """Disable Agent use without stopping collection work."""

        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if config.agent_use_enabled:
                self._config = config.model_copy(update={"agent_use_enabled": False})

    async def get_authorization_status(self, provider: str) -> dict[str, object]:
        """Read shared provider authorization state without starting authorization."""

        required_scopes, result = await self._authorization_status_snapshot(provider)
        if result["state"] in {"authorizing", "authorization_failed"}:
            return result
        probe_error = None
        try:
            _ready, granted_scopes, configured = await _lark_cli_auth_status(required_scopes)
        except Exception as exc:
            probe_error = _authorization_failure_text(_AUTHORIZATION_STATUS_UNAVAILABLE, exc)
            granted_scopes = set()
            configured = None
        _scopes, result = await self._authorization_status_snapshot(
            provider, granted_scopes=granted_scopes, configured=configured, probe_error=probe_error
        )
        return result

    async def _authorization_status_snapshot(
        self,
        provider: str,
        *,
        granted_scopes: set[str] | None = None,
        configured: bool | None = None,
        probe_error: str | None = None,
    ) -> tuple[tuple[str, ...], dict[str, object]]:
        """Read current authorization metadata without waiting for external CLI I/O."""

        async with _control_lock(self._state_lock):
            required_scopes = await self._required_authorization_scopes(provider)
            async with _control_lock(self._authorization_lock):
                task = self._authorization_task
                challenge = self._authorization_challenge
                authorization_error = self._authorization_error
                authorization_error_step = self._authorization_error_step
                if task is not None and task.done():
                    if authorization_error is None and not task.cancelled():
                        with contextlib.suppress(asyncio.CancelledError):
                            task_exception = task.exception()
                            if task_exception is not None:
                                authorization_error = _authorization_failure_text(_AUTHORIZATION_FAILED, task_exception)
                                if challenge is not None:
                                    raw_step = challenge.get("authorization_step")
                                    if isinstance(raw_step, str) and raw_step in _AUTHORIZATION_STEPS:
                                        authorization_error_step = raw_step
                result = _authorization_result(
                    required_scopes=required_scopes,
                    granted_scopes=granted_scopes or set(),
                    task=task,
                    challenge=challenge,
                    error=authorization_error or probe_error,
                    configured=configured,
                    error_step=authorization_error_step,
                )
                return required_scopes, result

    async def authorize_provider(
        self,
        provider: str,
        *,
        reauthorize: bool = False,
    ) -> dict[str, object]:
        """Begin or reuse user OAuth for a configured provider without exposing tokens."""

        if not isinstance(reauthorize, bool):
            raise _state_error("reauthorize must be a boolean")
        async with _control_lock(self._state_lock):
            required_scopes = await self._required_authorization_scopes(provider)
            authorization_config = self._config
        ready = asyncio.Event()
        async with _control_lock(self._authorization_lock):
            if self._config is not authorization_config:
                raise _state_error("PersonalContext configuration changed before authorization")
            starter = self._authorization_start_task
            if starter is None or starter.done():
                starter = asyncio.create_task(
                    self._begin_authorization(required_scopes, reauthorize=reauthorize, ready=ready),
                    name="personal-context-authorization-start",
                )
                self._authorization_start_task = starter
        try:
            return await asyncio.shield(starter)
        finally:
            ready.set()
            if starter.done() and self._authorization_start_task is starter:
                self._authorization_start_task = None

    async def _begin_authorization(
        self, required_scopes: tuple[str, ...], *, reauthorize: bool, ready: asyncio.Event,
    ) -> dict[str, object]:
        """Run CLI handshakes without holding any runtime control lock."""
        current = asyncio.current_task()

        def ensure_current() -> None:
            if self._authorization_start_task is not current:
                raise asyncio.CancelledError

        ensure_current()
        now = asyncio.get_running_loop().time()
        task = self._authorization_task
        challenge = self._authorization_challenge
        if task is not None and not task.done():
            return _authorization_result(
                required_scopes=required_scopes,
                granted_scopes=set(),
                task=task,
                challenge=challenge,
                error=self._authorization_error,
                error_step=self._authorization_error_step,
            )
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.exception()
            self._authorization_task = None
            self._authorization_challenge = None
            task = None
            challenge = None
        try:
            _ready, granted_scopes, configured = await _lark_cli_auth_status(required_scopes)
            ensure_current()
        except Exception as exc:
            ensure_current()
            self._authorization_error = _authorization_failure_text(_AUTHORIZATION_STATUS_UNAVAILABLE, exc)
            self._authorization_error_step = None
            return _authorization_result(
                required_scopes=required_scopes,
                granted_scopes=set(),
                task=None,
                challenge=None,
                error=self._authorization_error,
                error_step=self._authorization_error_step,
            )
        if not configured:
            # First use on this machine: lark-cli has no app configuration yet.
            # Spawn `config init --new` and hand its verification URL to the
            # frontend through the same challenge channel as the device flow;
            # after the user finishes, the state falls back to not_authorized
            # and the next click runs the regular device-flow login.
            try:
                init_process, init_url = await _lark_cli_begin_config_init()
                try:
                    ensure_current()
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):
                        init_process.kill()
                    raise
            except Exception as exc:
                ensure_current()
                self._authorization_error = _authorization_failure_text(_AUTHORIZATION_FAILED, exc)
                self._authorization_error_step = _CONFIG_INIT_STEP
                return _authorization_result(
                    required_scopes=required_scopes,
                    granted_scopes=set(),
                    task=None,
                    challenge=None,
                    error=self._authorization_error,
                    error_step=self._authorization_error_step,
                )
            init_expires_at = (
                (datetime.now(UTC) + timedelta(seconds=_CONFIG_INIT_TIMEOUT_SECONDS))
                .isoformat()
                .replace("+00:00", "Z")
            )
            init_task = asyncio.create_task(
                self._finish_config_init(init_process, timeout_seconds=_CONFIG_INIT_TIMEOUT_SECONDS, ready=ready),
                name="personal-context-feishu-config-init",
            )
            self._authorization_task = init_task
            self._authorization_challenge = {
                "authorization_step": _CONFIG_INIT_STEP,
                "verification_url": init_url,
                "expires_at": init_expires_at,
                "expires_monotonic": now + _CONFIG_INIT_TIMEOUT_SECONDS,
            }
            self._authorization_error = None
            self._authorization_error_step = None
            return _authorization_result(
                required_scopes=required_scopes,
                granted_scopes=set(),
                task=init_task,
                challenge=self._authorization_challenge,
                error=None,
            )
        if not reauthorize and set(required_scopes).issubset(granted_scopes):
            self._authorization_error = None
            self._authorization_error_step = None
            return _authorization_result(
                required_scopes=required_scopes,
                granted_scopes=granted_scopes,
                task=None,
                challenge=None,
                error=None,
                configured=True,
            )
        try:
            device_code, verification_url, expires_at = await _lark_cli_begin_authorization(required_scopes)
            ensure_current()
        except Exception as exc:
            ensure_current()
            self._authorization_error = _authorization_failure_text(_AUTHORIZATION_FAILED, exc)
            self._authorization_error_step = _DEVICE_AUTHORIZATION_STEP
            return _authorization_result(
                required_scopes=required_scopes,
                granted_scopes=granted_scopes,
                task=None,
                challenge=None,
                error=self._authorization_error,
                configured=True,
                error_step=self._authorization_error_step,
            )
        expires_monotonic = _authorization_expiry_monotonic(expires_at, now=now)
        timeout_seconds = max(1.0, min(30.0 * 60.0, expires_monotonic - now))
        task = asyncio.create_task(
            self._finish_authorization(device_code, timeout_seconds=timeout_seconds, ready=ready),
            name="personal-context-feishu-authorization",
        )
        self._authorization_task = task
        self._authorization_challenge = {
            "authorization_step": _DEVICE_AUTHORIZATION_STEP,
            "verification_url": verification_url,
            "expires_at": expires_at,
            "expires_monotonic": expires_monotonic,
        }
        self._authorization_error = None
        self._authorization_error_step = None
        return _authorization_result(
            required_scopes=required_scopes,
            granted_scopes=granted_scopes,
            task=task,
            challenge=self._authorization_challenge,
            error=None,
        )

    async def _finish_authorization(
        self, device_code: str, *, timeout_seconds: float, ready: asyncio.Event | None = None,
    ) -> None:
        current_task = asyncio.current_task()
        update_error = False
        authorization_error: str | None = None
        try:
            if ready is not None:
                await ready.wait()
            await _lark_cli_finish_authorization(device_code, timeout_seconds=timeout_seconds)
        except Exception as exc:
            update_error = True
            authorization_error = _authorization_failure_text(_AUTHORIZATION_FAILED, exc)
        else:
            update_error = True
        finally:
            async with _control_lock(self._authorization_lock):
                if self._authorization_task is current_task:
                    self._authorization_task = None
                    self._authorization_challenge = None
                    if update_error:
                        self._authorization_error = authorization_error
                        self._authorization_error_step = (
                            _DEVICE_AUTHORIZATION_STEP if authorization_error is not None else None
                        )

    async def _finish_config_init(
        self, process: asyncio.subprocess.Process, *, timeout_seconds: float, ready: asyncio.Event | None = None,
    ) -> None:
        """Settle the one-time lark-cli ``config init`` handshake like an authorization round."""

        current_task = asyncio.current_task()
        update_error = False
        authorization_error: str | None = None
        try:
            if ready is not None:
                await ready.wait()
            await _lark_cli_finish_config_init(process, timeout_seconds=timeout_seconds)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                process.kill()
            raise
        except Exception as exc:
            update_error = True
            authorization_error = _authorization_failure_text(_AUTHORIZATION_FAILED, exc)
        else:
            update_error = True
        finally:
            async with _control_lock(self._authorization_lock):
                if self._authorization_task is current_task:
                    self._authorization_task = None
                    self._authorization_challenge = None
                    if update_error:
                        self._authorization_error = authorization_error
                        self._authorization_error_step = _CONFIG_INIT_STEP if authorization_error is not None else None

    async def _run_query(self, function: Callable[..., _T], /, *args: object, **kwargs: object) -> _T:
        """Run one small read in the dedicated query pool, away from pipeline I/O."""
        loop = asyncio.get_running_loop()
        call = functools.partial(function, *args, **kwargs)
        return await loop.run_in_executor(self._query_executor, call)

    def shutdown(self) -> None:
        """Shut down the dedicated query pool when this instance is discarded."""
        from openjiuwen.harness.personal_context.context_capacity import _cancel_capacity_worker

        try:
            _cancel_capacity_worker(self._home)
        except Exception as exc:
            logger.warning("PersonalContext capacity shutdown failed (%s)", type(exc).__name__)
        finally:
            self._query_executor.shutdown(wait=False, cancel_futures=True)

    async def get_graph(self, *, root_id: str | None = None, depth: int = 3) -> dict[str, object]:
        """Read one breadth-first slice of the last published Context graph."""

        return await self._run_query(build_context_graph, self._home, root_id=root_id, depth=depth)

    async def get_tree(self, *, root_id: str | None = None, depth: int = 3) -> dict[str, object]:
        """Read one breadth-first slice of the last published Context file tree."""

        return await self._run_query(build_context_tree, self._home, root_id=root_id, depth=depth)

    async def search_graph(self, query: str) -> dict[str, object]:
        """Search the last published Context pages without starting the runtime."""

        if not isinstance(query, str) or not query.strip():
            raise _state_error("query must be a non-empty string")
        return await self._run_query(search_context_graph, self._home, query.strip())

    async def get_graph_page(self, node_id: str) -> dict[str, object]:
        """Read one published Context page without starting the runtime."""

        return await self._run_query(read_context_graph_page, self._home, node_id)

    async def get_source(self, source_id: str) -> dict[str, object]:
        """Read one structured atomic-source detail without exposing internals."""

        source_root = self._home / "workspace" / "source-meta"
        return await self._run_query(read_source_detail, source_root, source_id)

    async def activate_runtime(self) -> None:
        """Start the one Pipeline and all enabled provider scheduler tasks."""
        async with _control_lock(self._state_lock):
            if self._config is None:
                raise _state_error("PersonalContext has not been configured")
            if not self._config.collection_enabled:
                # Host normally does not call activate_runtime for a disabled
                # configuration.  Treat an accidental call as a safe no-op.
                return
            if self._state == "RUNNING":
                return
            if self._state == "STARTING" and self._activation_task is not None:
                task = self._activation_task
            elif self._state in {"CONFIGURED", "STOPPED", "FAILED"}:
                self._state = "STARTING"
                task = asyncio.create_task(self._activate_runtime_impl(), name="personal-context-activation")
                self._activation_task = task
            else:
                raise _state_error(f"cannot activate PersonalContext from {self._state}")
        try:
            await asyncio.shield(task)
        finally:
            async with _control_lock(self._state_lock):
                if self._activation_task is task and task.done():
                    self._activation_task = None

    async def _activate_runtime_impl(self) -> None:
        config = self._config
        if config is None:
            raise _state_error("PersonalContext has not been configured")
        pipeline: ContextPipelineService | None = None

        def report_pipeline_phase(service_id: str, run_id: str, phase: str, progress_percent: int) -> None:
            identity = self._fetch_run_identity.get(service_id)
            progress = self._fetch_run_progress.get(service_id)
            is_current_run = identity is not None and identity.get("run_id") == run_id
            is_running = progress is not None and progress.get("run_state") == "running"
            if not is_current_run or not is_running:
                return
            # Progress is monotonic within one run: profile fallback replays
            # lower organizing milestones and must not move the bar backwards.
            clamped_percent = max(progress_percent, cast(int, progress["progress_percent"]))
            self._fetch_run_progress[service_id] = _fetch_run_status(
                service_id,
                run_state="running",
                total_items=cast(int, progress["total_items"]),
                completed_items=cast(int, progress["completed_items"]),
                failed_items=cast(int, progress.get("failed_items", 0)),
                quarantined_items=cast(int, progress.get("quarantined_items", 0)),
                item_errors=cast(list[dict[str, object]], progress.get("item_errors", [])),
                omitted_item_errors=cast(int, progress.get("omitted_item_errors", 0)),
                phase=phase,
                progress_percent=clamped_percent,
            )

        def report_pipeline_profile(service_id: str, run_id: str, profile: str) -> None:
            identity = self._fetch_run_identity.get(service_id)
            if identity is None or identity.get("run_id") != run_id:
                return
            self._fetch_run_profile[service_id] = profile

        def report_pipeline_result(service_id: str, run_id: str, result: dict[str, object]) -> None:
            identity = self._fetch_run_identity.get(service_id)
            if identity is not None and identity.get("run_id") == run_id:
                ordinary = dict(result)
                continuation = ordinary.pop("_local_maintenance", None)
                if isinstance(continuation, dict):
                    self._local_maintenance_inputs[(service_id, run_id)] = continuation
                self._fetch_run_results.setdefault(service_id, {}).update(ordinary)

        try:
            # A stopped runtime never reuses its old queue.  The previous
            # pipeline has already drained or failed every item before the
            # lifecycle reaches STOPPED, so the fresh queue is the only queue
            # visible to the new consumer.
            self._pipeline_queue = asyncio.Queue(maxsize=_QUEUE_CAPACITY)
            pipeline = ContextPipelineService(
                home=self._home,
                config=config,
                input_queue=self._pipeline_queue,
                model_factory=self._model_factory,
                model_retry_factory=self._model_retry_factory,
                embedding_config=self._embedding_config,
                progress_callback=report_pipeline_phase,
                profile_callback=report_pipeline_profile,
                result_callback=report_pipeline_result,
                run_usage=self._fetch_run_usage,
            )
            await pipeline.start()
            self._pipeline_service = pipeline
            if config.collection_enabled:
                for service in config.fetch_services:
                    if service.enabled:
                        await self.start_fetch_service(service.service_id)
            async with _control_lock(self._state_lock):
                if self._state != "STARTING":
                    raise _state_error("PersonalContext activation was superseded")
                self._state = "RUNNING"
        except asyncio.CancelledError:
            await self._cancel_runtime_after_activation_failure(pipeline)
            async with _control_lock(self._state_lock):
                self._state = "FAILED"
            raise
        except BaseError as exc:
            await self._cancel_runtime_after_activation_failure(pipeline)
            self._set_last_error(exc, operation="activate_runtime")
            async with _control_lock(self._state_lock):
                self._state = "FAILED"
            raise
        except Exception as exc:
            wrapped = _state_error("PersonalContext runtime activation failed")
            wrapped.__cause__ = exc
            await self._cancel_runtime_after_activation_failure(pipeline)
            self._set_last_error(wrapped, operation="activate_runtime")
            async with _control_lock(self._state_lock):
                self._state = "FAILED"
            raise wrapped from exc

    async def _cancel_runtime_after_activation_failure(self, pipeline: ContextPipelineService | None) -> None:
        async with _control_lock(self._fetch_lock):
            tasks = list(self._fetch_tasks.values())
            for event in self._fetch_stop_events.values():
                event.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
        await asyncio.sleep(0)
        async with _control_lock(self._fetch_lock):
            for service_id, task in list(self._fetch_tasks.items()):
                if task.done():
                    self._fetch_tasks.pop(service_id, None)
                    self._fetch_stop_events.pop(service_id, None)
                    self._fetch_providers.pop(service_id, None)
                    self._fetch_states[service_id] = "STOPPED"
                else:
                    self._fetch_states[service_id] = "FAILED"
        if pipeline is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pipeline.stop(timeout_seconds=1.0)
            pipeline_running = True
            with contextlib.suppress(Exception):
                pipeline_running = pipeline.is_running()
            if not pipeline_running:
                self._pipeline_service = None

    async def start_fetch_service(self, service_id: str) -> None:
        """Start one enabled provider scheduler without fetching immediately."""
        safe_id = _safe_service_id(service_id)
        async with _control_lock(self._fetch_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if not config.collection_enabled:
                self._fetch_states[safe_id] = "STOPPED"
                raise _state_error("PersonalContext fetching is disabled")
            if self._state not in {"STARTING", "RUNNING"}:
                raise _state_error("PersonalContext runtime is not active")
            service = next((item for item in config.fetch_services if item.service_id == safe_id), None)
            if service is None:
                raise _state_error("unknown fetch service")
            if not service.enabled:
                self._fetch_states[safe_id] = "STOPPED"
                raise _state_error("fetch service is disabled")
            existing = self._fetch_tasks.get(safe_id)
            if existing is not None and not existing.done():
                return
            self._fetch_states[safe_id] = "STARTING"
            try:
                provider = self._create_fetch_provider(service)
            except BaseError as exc:
                self._fetch_states[safe_id] = "FAILED"
                self._fetch_errors[safe_id] = _redact_text(exc)
                return
            except Exception as exc:
                self._fetch_states[safe_id] = "FAILED"
                self._fetch_errors[safe_id] = _redact_text(exc)
                return
            stop_event = asyncio.Event()
            task = asyncio.create_task(
                self._run_fetch_service(safe_id, stop_event), name=f"personal-context-fetch-{safe_id}"
            )
            self._fetch_providers[safe_id] = provider
            self._fetch_stop_events[safe_id] = stop_event
            self._fetch_tasks[safe_id] = task
            self._fetch_states[safe_id] = "RUNNING"

    async def set_fetch_service_enabled(self, service_id: str, enabled: bool) -> None:
        """Change only future scheduling; an active round is allowed to finish."""

        if not isinstance(enabled, bool):
            raise _state_error("enabled must be a boolean")
        safe_id = _safe_service_id(service_id)
        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            services = list(config.fetch_services)
            index = next((index for index, item in enumerate(services) if item.service_id == safe_id), None)
            if index is None:
                raise _state_error("unknown fetch service")
            services[index] = services[index].model_copy(update={"enabled": enabled})
            self._config = config.model_copy(update={"fetch_services": tuple(services)})
            collection_running = config.collection_enabled and self._state == "RUNNING"
        if enabled:
            if collection_running:
                await self.start_fetch_service(safe_id)
            return
        async with _control_lock(self._fetch_lock):
            event = self._fetch_stop_events.get(safe_id)
            if event is not None:
                event.set()
            elif safe_id not in self._fetch_running:
                self._fetch_states[safe_id] = "STOPPED"

    async def _append_fetch_service_config(
        self,
        service: PersonalContextFetchServiceConfig,
    ) -> None:
        """Append one validated service without restarting unrelated runtime work."""

        if not isinstance(service, PersonalContextFetchServiceConfig):
            raise _state_error("service must be PersonalContextFetchServiceConfig")
        safe_id = _safe_service_id(service.service_id)
        history = await self._run_query(self._read_run_history, safe_id)
        await self._run_query(self._read_cursor_for_config, service)
        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if any(item.service_id == safe_id for item in config.fetch_services):
                raise _state_error("fetch service already exists")
            updated = config.model_copy(
                update={"fetch_services": (*config.fetch_services, service)},
            )
            self._config = updated
            self._fetch_states[safe_id] = "STOPPED"
            self._fetch_errors.pop(safe_id, None)
            self._fetch_run_progress[safe_id] = _fetch_run_status(safe_id, run_state="idle")
            self._fetch_run_history[safe_id] = history
            pipeline = self._pipeline_service
            if pipeline is not None:
                pipeline.replace_configuration(updated)
            should_start = updated.collection_enabled and self._state == "RUNNING" and service.enabled
        self._load_run_token_usage(safe_id)
        if should_start:
            await self.start_fetch_service(safe_id)

    async def _replace_fetch_service_credentials(
        self,
        replacements: tuple[PersonalContextFetchServiceConfig, ...],
    ) -> None:
        """Replace service credentials and provider instances without restarting work."""

        if not isinstance(replacements, tuple) or any(
            not isinstance(item, PersonalContextFetchServiceConfig) for item in replacements
        ):
            raise _state_error("replacements must be fetch service configurations")
        replacement_by_id = {item.service_id: item for item in replacements}
        if len(replacement_by_id) != len(replacements):
            raise _state_error("replacement service IDs must be unique")

        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            current_by_id = {item.service_id: item for item in config.fetch_services}
            for service_id, replacement in replacement_by_id.items():
                current = current_by_id.get(service_id)
                if current is None:
                    raise _state_error("unknown fetch service")
                if current.model_copy(update={"credentials": replacement.credentials}) != replacement:
                    raise _state_error("only fetch service credentials may be replaced")
            replacement_providers = {
                service_id: self._create_fetch_provider(replacement)
                for service_id, replacement in replacement_by_id.items()
            }
            updated = config.model_copy(
                update={
                    "fetch_services": tuple(
                        replacement_by_id.get(item.service_id, item) for item in config.fetch_services
                    )
                }
            )
            async with _control_lock(self._fetch_lock):
                pipeline = self._pipeline_service
                if pipeline is not None:
                    pipeline.replace_configuration(updated)
                self._config = updated
                for service_id, provider in replacement_providers.items():
                    if service_id in self._fetch_providers:
                        self._fetch_providers[service_id] = provider

    async def _remove_fetch_service_config(self, service_id: str) -> None:
        """Roll back a newly appended service without restarting the runtime."""

        safe_id = _safe_service_id(service_id)
        if safe_id in self._fetch_tasks or safe_id in self._manual_fetch_tasks:
            await self.stop_fetch_service(safe_id)
        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            services = tuple(item for item in config.fetch_services if item.service_id != safe_id)
            if len(services) == len(config.fetch_services):
                return
            updated = config.model_copy(update={"fetch_services": services})
            self._config = updated
            self._fetch_states.pop(safe_id, None)
            self._fetch_errors.pop(safe_id, None)
            self._fetch_run_progress.pop(safe_id, None)
            self._fetch_run_history.pop(safe_id, None)
            self._fetch_run_identity.pop(safe_id, None)
            pipeline = self._pipeline_service
            if pipeline is not None:
                pipeline.replace_configuration(updated)

    async def _update_fetch_service_config(
        self,
        service: PersonalContextFetchServiceConfig,
    ) -> None:
        """Update one service's schedule fields without touching unrelated services."""

        if not isinstance(service, PersonalContextFetchServiceConfig):
            raise _state_error("service must be PersonalContextFetchServiceConfig")
        safe_id = _safe_service_id(service.service_id)
        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            services = list(config.fetch_services)
            index = next(
                (index for index, item in enumerate(services) if item.service_id == safe_id),
                None,
            )
            if index is None:
                raise _state_error("unknown fetch service")
            current = services[index]
            if (
                current.model_copy(
                    update={
                        "interval_seconds": service.interval_seconds,
                        "max_items_per_run": service.max_items_per_run,
                        "source": service.source,
                        "time_range": service.time_range,
                    }
                )
                != service
            ):
                raise _state_error("only fetch service schedule fields may be updated")
            source_changed = current.source != service.source
            interval_changed = current.interval_seconds != service.interval_seconds
            # Provider snapshots time_range and max_items_per_run at creation; either
            # change must rebuild the provider or the new values stay dormant until
            # the next process restart.
            schedule_changed = (
                current.time_range != service.time_range
                or current.max_items_per_run != service.max_items_per_run
            )
            services[index] = service
            updated = config.model_copy(update={"fetch_services": tuple(services)})
            async with _control_lock(self._fetch_lock):
                # Build inside the lock so a transcriber update arriving while
                # waiting for the lock is not overwritten by the stale capture.
                new_provider = (
                    self._create_fetch_provider(service) if (source_changed or schedule_changed) else None
                )
                pipeline = self._pipeline_service
                if pipeline is not None:
                    pipeline.replace_configuration(updated)
                self._config = updated
                if new_provider is not None and safe_id in self._fetch_providers:
                    self._fetch_providers[safe_id] = new_provider
            should_restart = (
                interval_changed
                and self._state == "RUNNING"
                and service.enabled
                and safe_id in self._fetch_tasks
                and safe_id not in self._fetch_running
            )
        if should_restart:
            await self.stop_fetch_service(safe_id)
            await self.start_fetch_service(safe_id)

    async def run_fetch(
        self,
        *,
        service_id: str | None = None,
    ) -> dict[str, object]:
        """Start managed manual fetch rounds and return after acceptance."""
        async with _control_lock(self._state_lock):
            config = self._config
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if not config.collection_enabled:
                raise _state_error("PersonalContext is disabled")
        if self._state != "RUNNING":
            await self.activate_runtime()
        async with _control_lock(self._state_lock):
            config = self._config
            pipeline = self._pipeline_service
            if config is None:
                raise _state_error("PersonalContext has not been configured")
            if not config.collection_enabled:
                raise _state_error("PersonalContext is disabled")
            if self._state != "RUNNING":
                raise _state_error("PersonalContext runtime is not running")
            try:
                pipeline_running = pipeline is not None and pipeline.is_running()
            except Exception:
                pipeline_running = False
            if not pipeline_running:
                raise _state_error("PersonalContext pipeline is not running")

            async with _control_lock(self._fetch_lock):
                services = {item.service_id: item for item in config.fetch_services}
                if service_id is None:
                    target_ids = sorted(item.service_id for item in config.fetch_services if item.enabled)
                    if not target_ids:
                        raise _state_error("PersonalContext has no enabled fetch service")
                else:
                    safe_id = _safe_service_id(service_id)
                    if safe_id not in services:
                        raise _state_error("unknown fetch service")
                    target_ids = [safe_id]

                busy = sorted(
                    target_id
                    for target_id in target_ids
                    if target_id in self._fetch_running or self._fetch_states.get(target_id) == "STOPPING"
                )
                if busy:
                    raise _state_error(f"fetch service is already running: {', '.join(busy)}")

                providers = {
                    target_id: self._fetch_providers.get(target_id) or self._create_fetch_provider(services[target_id])
                    for target_id in target_ids
                }
                created: dict[str, asyncio.Task[None]] = {}
                created_runs: dict[str, asyncio.Task[None]] = {}
                previous_states = {target_id: self._fetch_states.get(target_id, "STOPPED") for target_id in target_ids}
                try:
                    self._fetch_running.update(target_ids)
                    for target_id in target_ids:
                        run_task = self._start_fetch_run_task(target_id, providers[target_id], trigger="manual")
                        task = asyncio.create_task(
                            self._run_manual_fetch_once(target_id, run_task),
                            name=f"personal-context-fetch-manual-{target_id}",
                        )
                        self._manual_fetch_tasks[target_id] = task
                        self._fetch_states[target_id] = "RUNNING"
                        created[target_id] = task
                        created_runs[target_id] = run_task
                except BaseException:
                    for task in created.values():
                        task.cancel()
                    for task in created_runs.values():
                        task.cancel()
                    for target_id in target_ids:
                        self._manual_fetch_tasks.pop(target_id, None)
                        if self._active_fetch_run_tasks.get(target_id) is created_runs.get(target_id):
                            self._active_fetch_run_tasks.pop(target_id, None)
                            self._active_fetch_run_stop_events.pop(target_id, None)
                        self._fetch_running.discard(target_id)
                        self._fetch_run_identity.pop(target_id, None)
                        self._fetch_states[target_id] = previous_states[target_id]
                    raise

        return {
            "state": "accepted",
            "service_ids": target_ids,
            "runs": [{"service_id": item, "run_id": self._fetch_run_identity[item]["run_id"]} for item in target_ids],
        }

    async def stop_fetch_run(self, service_id: str) -> None:
        """Stop only the active round for one service and retain completed batches."""

        safe_id = _safe_service_id(service_id)
        first_stop_request = False
        run_id: str | None = None
        async with _control_lock(self._fetch_lock):
            if self._config is None or safe_id not in {item.service_id for item in self._config.fetch_services}:
                raise _state_error("unknown fetch service")
            task = self._active_fetch_run_tasks.get(safe_id)
            if task is None or task.done():
                if task is not None and self._active_fetch_run_tasks.get(safe_id) is task:
                    self._active_fetch_run_tasks.pop(safe_id, None)
                    self._active_fetch_run_stop_events.pop(safe_id, None)
                return
            stop_event = self._active_fetch_run_stop_events[safe_id]
            progress = self._fetch_run_progress.get(safe_id, {})
            if progress.get("run_state") in {"succeeded", "partial_succeeded", "failed", "cancelled"}:
                return
            self._fetch_run_progress[safe_id] = _fetch_run_status(
                safe_id,
                run_state="stopping",
                total_items=cast(int, progress.get("total_items", 0)),
                completed_items=cast(int, progress.get("completed_items", 0)),
                failed_items=cast(int, progress.get("failed_items", 0)),
                quarantined_items=cast(int, progress.get("quarantined_items", 0)),
                item_errors=cast(list[dict[str, object]], progress.get("item_errors", [])),
                omitted_item_errors=cast(int, progress.get("omitted_item_errors", 0)),
                progress_percent=cast(int, progress.get("progress_percent", 0)),
            )
            self._fetch_states[safe_id] = "STOPPING"
            if not stop_event.is_set():
                first_stop_request = True
                self._fetch_stop_phases[safe_id] = "cancel_requested"
                stop_event.set()
                task.cancel()
            identity = self._fetch_run_identity.get(safe_id)
            if identity is not None and isinstance(identity.get("run_id"), str):
                run_id = cast(str, identity["run_id"])

        task_error: BaseException | None = None
        timeout_error: BaseError | None = None
        stop_started = asyncio.get_running_loop().time()
        try:
            await _wait_for_fetch_stop(
                task,
                pipeline_cancel=(
                    self._cancel_pipeline_run(safe_id, run_id) if first_stop_request and run_id is not None else None
                ),
                service_id=safe_id,
                run_id=run_id,
            )
        except asyncio.TimeoutError:
            stop_phase = self._fetch_stop_phases.get(safe_id, "unknown")
            timeout_error = _error(
                StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT,
                f"fetch run stop finalization timed out (stage={stop_phase})",
            )
            logger.warning(
                "PersonalContext fetch run stop timed out service_id=%s run_id=%s stage=%s elapsed_seconds=%.3f",
                safe_id,
                run_id,
                stop_phase,
                asyncio.get_running_loop().time() - stop_started,
            )
            if run_id is not None:
                self._invalidated_fetch_runs.add((safe_id, run_id))
                if self._pipeline_service is not None:
                    self._pipeline_service.invalidate_run(safe_id, run_id)
            async with _control_lock(self._fetch_lock):
                progress = self._fetch_run_progress.get(safe_id, {})
                self._fetch_run_progress[safe_id] = _fetch_run_status(
                    safe_id,
                    run_state="failed",
                    total_items=cast(int, progress.get("total_items", 0)),
                    completed_items=cast(int, progress.get("completed_items", 0)),
                    failed_items=cast(int, progress.get("failed_items", 0)),
                    quarantined_items=cast(int, progress.get("quarantined_items", 0)),
                    item_errors=cast(list[dict[str, object]], progress.get("item_errors", [])),
                    omitted_item_errors=cast(int, progress.get("omitted_item_errors", 0)),
                    last_error=_redact_text(timeout_error),
                    progress_percent=cast(int, progress.get("progress_percent", 0)),
                )
                if "created_node_count" in progress:
                    self._fetch_run_progress[safe_id].update(
                        created_node_count=progress["created_node_count"],
                        updated_node_count=progress["updated_node_count"],
                        no_new_content=False,
                    )
                self._fetch_states[safe_id] = "FAILED"
                self._fetch_errors[safe_id] = _redact_text(timeout_error)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        except BaseException as exc:
            task_error = exc
            async with _control_lock(self._fetch_lock):
                self._fetch_states[safe_id] = "FAILED"
                self._fetch_errors[safe_id] = _redact_text(exc)
        finally:
            task_settled = task.done()
            if task_settled:
                await self._retain_fetch_run(safe_id)
            async with _control_lock(self._fetch_lock):
                if task_settled and self._active_fetch_run_tasks.get(safe_id) is task:
                    self._active_fetch_run_tasks.pop(safe_id, None)
                    self._active_fetch_run_stop_events.pop(safe_id, None)
                    self._fetch_stop_phases.pop(safe_id, None)
                progress = self._fetch_run_progress.get(safe_id, {})
                if task_settled and task_error is None and progress.get("run_state") == "stopping":
                    self._fetch_run_progress[safe_id] = _fetch_run_status(
                        safe_id,
                        run_state="cancelled",
                        total_items=cast(int, progress.get("total_items", 0)),
                        completed_items=cast(int, progress.get("completed_items", 0)),
                        failed_items=cast(int, progress.get("failed_items", 0)),
                        quarantined_items=cast(int, progress.get("quarantined_items", 0)),
                        item_errors=cast(list[dict[str, object]], progress.get("item_errors", [])),
                        omitted_item_errors=cast(int, progress.get("omitted_item_errors", 0)),
                        progress_percent=cast(int, progress.get("progress_percent", 0)),
                    )
                if self._fetch_states.get(safe_id) == "STOPPING":
                    scheduler = self._fetch_tasks.get(safe_id)
                    self._fetch_states[safe_id] = (
                        "RUNNING" if scheduler is not None and not scheduler.done() else "STOPPED"
                    )
        if task_error is not None:
            raise task_error
        if timeout_error is not None:
            raise timeout_error

    async def stop_fetch_service(self, service_id: str, *, timeout_seconds: float = 30.0) -> None:
        """Stop one provider, aborting its active run if the deadline expires."""
        if timeout_seconds <= 0:
            raise _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "timeout_seconds must be greater than zero")
        safe_id = _safe_service_id(service_id)
        async with _control_lock(self._fetch_lock):
            if self._config is None or safe_id not in {item.service_id for item in self._config.fetch_services}:
                raise _state_error("unknown fetch service")
            scheduled = self._fetch_tasks.get(safe_id)
            manual = self._manual_fetch_tasks.get(safe_id)
            if scheduled is not None and scheduled.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    scheduled.exception()
                if self._fetch_tasks.get(safe_id) is scheduled:
                    self._fetch_tasks.pop(safe_id, None)
                    self._fetch_stop_events.pop(safe_id, None)
                    self._fetch_providers.pop(safe_id, None)
                scheduled = None
            if manual is not None and manual.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    manual.exception()
                if self._manual_fetch_tasks.get(safe_id) is manual:
                    self._manual_fetch_tasks.pop(safe_id, None)
                manual = None
            tasks = list(dict.fromkeys(task for task in (scheduled, manual) if task is not None))
            event = self._fetch_stop_events.get(safe_id)
            if not tasks:
                self._fetch_running.discard(safe_id)
                self._fetch_states[safe_id] = "STOPPED"
                return
            self._fetch_states[safe_id] = "STOPPING"
            if event is not None:
                event.set()
        timed_out = False
        task_error: BaseException | None = None
        try:
            _done, pending = await asyncio.wait(tasks, timeout=timeout_seconds)
            if pending:
                timed_out = True
                for task in pending:
                    task.cancel()
                await asyncio.sleep(0)
            for task in tasks:
                if not task.done():
                    continue
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    task_error = task_error or exc
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.sleep(0)
                raise
        finally:
            async with _control_lock(self._fetch_lock):
                if scheduled is not None and scheduled.done() and self._fetch_tasks.get(safe_id) is scheduled:
                    self._fetch_tasks.pop(safe_id, None)
                    self._fetch_stop_events.pop(safe_id, None)
                    self._fetch_providers.pop(safe_id, None)
                if manual is not None and manual.done() and self._manual_fetch_tasks.get(safe_id) is manual:
                    self._manual_fetch_tasks.pop(safe_id, None)
                current_tasks: list[asyncio.Task[None]] = []
                for task in (
                    self._fetch_tasks.get(safe_id),
                    self._manual_fetch_tasks.get(safe_id),
                ):
                    if task is not None and not task.done():
                        current_tasks.append(task)
                if current_tasks:
                    self._fetch_states[safe_id] = "FAILED"
                else:
                    self._fetch_running.discard(safe_id)
                    self._fetch_states[safe_id] = "STOPPED"
        if timed_out:
            raise _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "fetch service stop timed out")
        if task_error is not None:
            raise task_error

    def knowledge_maintenance_for_host(self) -> SimpleNamespace:
        """Offer the optional Host controls without adding public maintenance commands.

        A Host feature-detects this factory on its installed Core. The bound
        operations use this instance's configuration, work slots, and queue.
        """
        return SimpleNamespace(
            set_access=self._set_knowledge_maintenance_access,
            automatic_due=self._automatic_knowledge_maintenance_due,
            start=self._start_knowledge_maintenance,
            stop=self._stop_knowledge_maintenance,
            status=self._knowledge_maintenance_status,
        )

    def _maintenance_model_options(self) -> dict:
        """Read current providers at the same points as collection; do not snapshot a stale factory."""
        return {"model_factory": self._model_factory, "model_retry_factory": self._model_retry_factory}

    def _set_knowledge_maintenance_access(self, enabled: bool, *, automatic=None, foreground_busy=None) -> None:
        lane = self._knowledge_maintenance
        lane.enabled = enabled
        lane.automatic = automatic or (lambda: bool(self._config and self._config.maintenance_enabled))
        if foreground_busy is not None:
            lane.foreground_busy = foreground_busy
        task = asyncio.create_task(maintenance_queue.options_changed(lane), name="personal-context-maintenance-options")
        task.add_done_callback(_consume_authorization_task)

    async def _automatic_knowledge_maintenance_due(self) -> bool:
        lane = self._knowledge_maintenance
        if await maintenance_queue.due(lane):
            return True

        def idle():
            return (lane.enabled and lane.automatic() and not lane.foreground_busy()
                    and lane.current is None and not lane.queue
                    and not any(not task.done() for task in self._active_fetch_run_tasks.values()))

        # Older pipelines have no local publication index. Never gate maintenance on it.
        warm = getattr(self._pipeline_service, "_warm_publication_index", None)
        if callable(warm) and idle():
            await warm(idle)
        return False

    async def _knowledge_maintenance_status(self) -> dict:
        await maintenance_queue.load(self._knowledge_maintenance)
        maintenance_queue.kick(self._knowledge_maintenance)
        return maintenance_queue.snapshot(self._knowledge_maintenance)

    async def _start_knowledge_maintenance(self, *, max_directories: int = 5, max_documents: int = 50,
                                           automatic: bool = False, foreground_busy=None,
                                           automation_enabled=None) -> dict:
        config = self._config
        if config is None:
            raise _state_error("PersonalContext has not been configured")
        # Validate workload through the same typed contract without restarting
        # collection or changing its selected strategy/model.
        updated = config.model_dump()
        updated.update(maintenance_max_directories=max_directories, maintenance_max_documents=max_documents)
        self._config = PersonalContext.Config.model_validate(updated)
        lane = self._knowledge_maintenance
        if foreground_busy is not None:
            lane.foreground_busy = foreground_busy
        if automation_enabled is not None:
            lane.automatic = automation_enabled
        await maintenance_queue.request(lane, "periodic" if automatic else "manual")
        return maintenance_queue.snapshot(lane)

    async def _stop_knowledge_maintenance(self) -> dict:
        maintenance_queue.stop(self._knowledge_maintenance)
        return maintenance_queue.snapshot(self._knowledge_maintenance)

    async def snapshot(self) -> PersonalContextStatus:
        """Return a bounded, credential-free runtime snapshot."""
        async with _control_lock(self._state_lock):
            config = self._config
            state = self._state
            last_error = dict(self._last_error) if self._last_error is not None else None
        pipeline = self._pipeline_service
        try:
            pipeline_running = pipeline.is_running() if pipeline is not None else False
        except Exception:
            pipeline_running = False
        status_state = state
        if state == "RUNNING" and not pipeline_running:
            status_state = "FAILED"
            if last_error is None:
                last_error = {
                    "code": StatusCode.CONTEXT_PROACTIVE_STATE_INVALID.code,
                    "status": StatusCode.CONTEXT_PROACTIVE_STATE_INVALID.name,
                    "message": "PersonalContext pipeline stopped unexpectedly",
                    "operation": "snapshot",
                }
        context_root = self._home / "workspace" / "context"
        description = context_root / "description.md"
        context_ready = False
        try:
            context_ready = description.is_file() and bool(description.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            context_ready = False
        return PersonalContext.Status(
            configured=config is not None,
            collection_enabled=bool(config.collection_enabled) if config is not None else False,
            agent_use_enabled=bool(config.agent_use_enabled) if config is not None else False,
            state=status_state,
            pipeline_running=pipeline_running,
            pipeline_queue_size=self._pipeline_queue.qsize(),
            fetch_service_states=dict(self._fetch_states),
            fetch_service_errors=dict(self._fetch_errors),
            fetch_run_progress={
                service_id: _collection_run_view(progress, current=True)
                for service_id, progress in self._fetch_run_progress.items()
            },
            context_root=str(context_root),
            context_ready=context_ready,
            last_error=last_error,
        )

    async def deactivate_runtime(self, *, timeout_seconds: float = 30.0) -> None:
        """Stop the complete Core runtime, including a pending authorization task."""

        await maintenance_queue.close(self._knowledge_maintenance)
        await self._deactivate_runtime(
            timeout_seconds=timeout_seconds,
            cancel_authorization=True,
        )

    async def _deactivate_runtime(
        self,
        *,
        timeout_seconds: float = 30.0,
        cancel_authorization: bool = True,
        cancel_fetch_runs: bool = False,
    ) -> None:
        """Stop all provider tasks and the single pipeline under one deadline."""
        if timeout_seconds <= 0:
            raise _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "timeout_seconds must be greater than zero")
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        from openjiuwen.harness.personal_context.context_capacity import _close_capacity_worker

        async with _control_lock(self._state_lock):
            if self._state == "CREATED":
                await _close_capacity_worker(self._home)
                return
            if cancel_authorization:
                await self._cancel_authorization()
            self._state = "STOPPING"
            activation = self._activation_task
        stop_error: BaseError | None = None
        if cancel_fetch_runs:
            async with _control_lock(self._fetch_lock):
                active_runs: list[tuple[str, str]] = []
                for service_id, task in self._active_fetch_run_tasks.items():
                    if task.done():
                        continue
                    identity = self._fetch_run_identity.get(service_id)
                    if identity is not None:
                        active_runs.append((service_id, cast(str, identity["run_id"])))
                for event in self._fetch_stop_events.values():
                    event.set()
                tasks = set(self._fetch_tasks.values()) | set(self._manual_fetch_tasks.values())
                tasks.update(self._active_fetch_run_tasks.values())
                for task in tasks:
                    if not task.done():
                        task.cancel()
            if active_runs:
                # Fetch cancellation queues rollback behind the active Pipeline
                # event. Cancel that event before waiting for fetch cleanup.
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*(self._cancel_pipeline_run(*run) for run in active_runs)),
                            timeout=min(_PIPELINE_CANCEL_GRACE_SECONDS, remaining),
                        )
                    except asyncio.TimeoutError:
                        logger.warning("PersonalContext collection pipeline cancellation grace exceeded")
                    except BaseError as exc:
                        stop_error = exc
        if activation is not None and not activation.done():
            activation.cancel()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining > 0:
                try:
                    await asyncio.wait_for(asyncio.shield(activation), timeout=remaining)
                except asyncio.TimeoutError:
                    stop_error = _error(
                        StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "PersonalContext activation stop timed out"
                    )
                    activation.cancel()
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                except Exception as exc:
                    stop_error = _state_error("PersonalContext activation failed while stopping")
                    stop_error.__cause__ = exc
            else:
                stop_error = _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "PersonalContext stop timed out")
                activation.cancel()
        service_ids = sorted(set(self._fetch_tasks) | set(self._manual_fetch_tasks) | set(self._active_fetch_run_tasks))
        if service_ids:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                stop_error = _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "PersonalContext stop timed out")
            else:
                stop_tasks = [
                    asyncio.create_task(
                        self.stop_fetch_service(service_id, timeout_seconds=remaining),
                        name=f"personal-context-fetch-stop-{service_id}",
                    )
                    for service_id in service_ids
                ]
                try:
                    done, pending = await asyncio.wait(stop_tasks, timeout=remaining)
                except asyncio.CancelledError:
                    for task in stop_tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*stop_tasks, return_exceptions=True)
                    raise
                if pending:
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    stop_error = _error(StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "PersonalContext stop timed out")
                for task in done:
                    try:
                        task.result()
                    except BaseError as exc:
                        stop_error = stop_error or exc
        pipeline = self._pipeline_service
        if pipeline is not None:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                stop_error = stop_error or _error(
                    StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "PersonalContext stop timed out"
                )
            else:
                pipeline_stop_task = asyncio.create_task(
                    pipeline.stop(timeout_seconds=remaining), name="personal-context-pipeline-stop"
                )
                try:
                    await asyncio.wait_for(asyncio.shield(pipeline_stop_task), timeout=remaining)
                except asyncio.TimeoutError:
                    pipeline_stop_task.cancel()
                    await asyncio.sleep(0)
                    if pipeline_stop_task.done():
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            pipeline_stop_task.exception()
                    stop_error = stop_error or _error(
                        StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "PersonalContext stop timed out"
                    )
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        pipeline_stop_task.cancel()
                        raise
                    stop_error = stop_error or _error(
                        StatusCode.CONTEXT_PROACTIVE_RUNTIME_TIMEOUT, "pipeline stop was cancelled"
                    )
                except BaseError as exc:
                    stop_error = stop_error or exc
        pipeline_running = False
        await _close_capacity_worker(self._home)
        if pipeline is not None:
            try:
                pipeline_running = pipeline.is_running()
            except Exception:
                # If the runtime cannot report its state, retain it so a
                # subsequent stop can still attempt cleanup.
                pipeline_running = True
        activation_running = activation is not None and not activation.done()
        if not pipeline_running:
            self._pipeline_service = None
        if not activation_running and self._activation_task is activation:
            self._activation_task = None
        active_tasks = []
        for matched_task in (
            *self._fetch_tasks.values(),
            *self._manual_fetch_tasks.values(),
            *self._active_fetch_run_tasks.values(),
        ):
            if matched_task.done():
                continue
            active_tasks.append(matched_task)
        remaining_tasks = active_tasks
        runtime_still_running = bool(remaining_tasks) or pipeline_running or activation_running
        async with _control_lock(self._state_lock):
            self._state = "FAILED" if stop_error is not None or runtime_still_running else "STOPPED"
            if stop_error is not None:
                self._set_last_error(stop_error, operation="deactivate_runtime")
            elif runtime_still_running:
                self._set_last_error(
                    _state_error("PersonalContext runtime stop did not complete"), operation="deactivate_runtime"
                )
        if stop_error is not None:
            raise stop_error

    async def _cancel_authorization(self, *, clear_error: bool = False) -> None:
        async with _control_lock(self._authorization_lock):
            tasks = [task for task in (self._authorization_start_task, self._authorization_task) if task is not None]
            self._authorization_start_task = None
            self._authorization_task = None
            self._authorization_challenge = None
            if clear_error:
                self._authorization_error = None
                self._authorization_error_step = None
            for task in tasks:
                if not task.done():
                    task.cancel()
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=_CONTROL_LOCK_TIMEOUT_SECONDS)
            for task in done:
                _consume_authorization_task(task)
            for task in pending:
                task.add_done_callback(_consume_authorization_task)

    def _set_bilibili_audio_transcriber(self, transcriber, configuration_key) -> None:
        """Inject Host speech services without a dependency from Core to its Host."""
        self._bilibili_audio_transcriber = transcriber
        self._bilibili_audio_configuration_key = configuration_key
        for provider in self._fetch_providers.values():
            if isinstance(provider, BilibiliReaderFetchService):
                provider.audio_transcriber = transcriber
                provider.audio_configuration_key = configuration_key

    def _create_fetch_provider(self, config: PersonalContextFetchServiceConfig) -> ContextFetchService:
        provider_type = _PROVIDER_TYPES.get(config.provider)
        if provider_type is None:
            raise _error(StatusCode.CONTEXT_PROACTIVE_CONFIG_INVALID, "unsupported fetch provider")
        if provider_type is BilibiliReaderFetchService:
            return provider_type(config, home=self._home, audio_transcriber=self._bilibili_audio_transcriber,
                                 audio_configuration_key=self._bilibili_audio_configuration_key)
        provider = provider_type(config, home=self._home)
        if isinstance(provider, LocalFilesFetchService):
            provider.set_audio_transcriber(self._audio_transcriber)
        return provider

    def _start_fetch_run_task(
        self,
        service_id: str,
        provider: ContextFetchService,
        *,
        trigger: str,
    ) -> asyncio.Task[None]:
        """Create and register one round while the caller holds ``_fetch_lock``."""

        existing = self._active_fetch_run_tasks.get(service_id)
        if existing is not None and not existing.done():
            raise _state_error(f"fetch service is already running: {service_id}")
        stop_event = asyncio.Event()
        run_id = uuid4().hex
        self._fetch_run_identity[service_id] = {"run_id": run_id, "started_at": _utc_now(), "finished_at": None}
        self._fetch_run_progress[service_id] = _fetch_run_status(service_id, run_state="running")
        task = asyncio.create_task(
            self._run_fetch_once(
                service_id,
                provider,
                stop_event=stop_event,
                run_id=run_id,
                retry_quarantined=trigger == "manual",
            ),
            name=f"personal-context-fetch-{trigger}-run-{service_id}",
        )
        self._active_fetch_run_tasks[service_id] = task
        self._active_fetch_run_stop_events[service_id] = stop_event
        return task

    async def _discard_fetch_run_task(self, service_id: str, task: asyncio.Task[None]) -> None:
        """Retain history without holding the scheduling lock, then forget the task."""

        if task.done():
            await self._retain_fetch_run(service_id)
        if self._active_fetch_run_tasks.get(service_id) is task:
            self._active_fetch_run_tasks.pop(service_id, None)
            self._active_fetch_run_stop_events.pop(service_id, None)

    async def _run_fetch_service(self, service_id: str, stop_event: asyncio.Event) -> None:
        config = self._service_config(service_id)
        interval = config.interval_seconds
        try:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                    return
                except asyncio.TimeoutError:
                    pass
                if stop_event.is_set():
                    return
                async with _control_lock(self._fetch_lock):
                    if service_id in self._fetch_running:
                        continue
                    provider = self._fetch_providers[service_id]
                    self._fetch_running.add(service_id)
                    if self._fetch_states.get(service_id) != "STOPPING":
                        self._fetch_states[service_id] = "RUNNING"
                    run_task = self._start_fetch_run_task(service_id, provider, trigger="scheduled")
                try:
                    await run_task
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                except Exception as exc:
                    async with _control_lock(self._fetch_lock):
                        if self._fetch_states.get(service_id) != "STOPPING":
                            self._fetch_states[service_id] = "FAILED"
                        self._fetch_errors[service_id] = _redact_text(exc)
                else:
                    async with _control_lock(self._fetch_lock):
                        if self._fetch_states.get(service_id) != "STOPPING":
                            self._fetch_states[service_id] = "RUNNING"
                            self._fetch_errors.pop(service_id, None)
                finally:
                    await self._discard_fetch_run_task(service_id, run_task)
                    async with _control_lock(self._fetch_lock):
                        self._fetch_running.discard(service_id)
        finally:
            current = asyncio.current_task()
            async with _control_lock(self._fetch_lock):
                if self._fetch_tasks.get(service_id) is current:
                    self._fetch_tasks.pop(service_id, None)
                    self._fetch_stop_events.pop(service_id, None)
                    self._fetch_providers.pop(service_id, None)
                if service_id not in self._fetch_running:
                    self._fetch_states[service_id] = "STOPPED"

    async def _run_manual_fetch_once(
        self,
        service_id: str,
        run_task: asyncio.Task[None],
    ) -> None:
        try:
            await run_task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        except Exception as exc:
            async with _control_lock(self._fetch_lock):
                if self._fetch_states.get(service_id) != "STOPPING":
                    self._fetch_states[service_id] = "FAILED"
                self._fetch_errors[service_id] = _redact_text(exc)
        else:
            async with _control_lock(self._fetch_lock):
                if self._fetch_states.get(service_id) != "STOPPING":
                    scheduler = self._fetch_tasks.get(service_id)
                    self._fetch_states[service_id] = (
                        "RUNNING" if scheduler is not None and not scheduler.done() else "STOPPED"
                    )
                    self._fetch_errors.pop(service_id, None)
        finally:
            await self._discard_fetch_run_task(service_id, run_task)
            async with _control_lock(self._fetch_lock):
                current = asyncio.current_task()
                if self._manual_fetch_tasks.get(service_id) is current:
                    self._manual_fetch_tasks.pop(service_id, None)
                self._fetch_running.discard(service_id)

    async def get_fetch_run_status(
        self,
        service_id: str | None = None,
        *,
        run_id: str | None = None,
    ) -> dict[str, object]:
        """Return one identified round or bounded per-service run history."""
        if run_id is not None:
            if service_id is None or not isinstance(run_id, str) or not run_id.strip():
                raise _state_error("run_id requires service_id and a non-empty string")
        async with _control_lock(self._state_lock):
            ids = [service.service_id for service in self._config.fetch_services] if self._config else []
            if service_id is not None:
                service_id = _safe_service_id(service_id)
                if service_id not in ids:
                    raise _state_error("unknown fetch service")
                ids = [service_id]
            groups: list[dict[str, object]] = []
            for item in ids:
                records = [_collection_run_view(record) for record in self._fetch_run_history.get(item, [])]
                identity = self._fetch_run_identity.get(item)
                if identity is not None and self._fetch_run_progress[item]["run_state"] != "idle":
                    current = _collection_run_view({**self._fetch_run_progress[item], **identity}, current=True)
                    records = [current] + [entry for entry in records if entry["run_id"] != identity["run_id"]]
                groups.append({"service_id": item, "runs": records})
                if run_id is not None:
                    for record in records:
                        if record["run_id"] == run_id:
                            return record
                    raise _state_error("fetch run not found or expired")
            return groups[0] if service_id is not None else {"services": groups}

    def _run_history_path(self, service_id: str) -> Path:
        path = self._home / "state" / "run-history" / f"{service_storage_segment(_safe_service_id(service_id))}.json"
        _assert_no_symlink_chain(path)
        return path

    @staticmethod
    def _collection_view_path(history: Path) -> Path:
        return history.with_suffix(".collection-view-v1")

    def _read_run_history(self, service_id: str) -> list[dict[str, object]]:
        path = self._run_history_path(service_id)
        if not path.exists():
            return []
        try:
            if path.stat().st_size > 128 * 1024:
                raise ValueError("history exceeds size limit")
            data = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(data, dict)
                or set(data) != {"schema_version", "runs"}
                or data["schema_version"] not in {1, 2, 3, 4, 5}
            ):
                raise ValueError("invalid history schema")
            schema_version = data["schema_version"]
            records = data["runs"]
            if not isinstance(records, list) or len(records) > 5:
                raise ValueError("invalid history retention")
            seen: set[str] = set()
            progress_fields = set(_fetch_run_status(service_id, run_state="idle"))
            required_fields = progress_fields | {"run_id", "started_at", "finished_at"}
            optional_fields = {
                "capacity_maintenance", "vision_processing",
                "collection_coverage", "phase", "collection_audit",
            }
            for record in records:
                if isinstance(record, dict) and schema_version == 1:
                    record.setdefault("failed_items", 0)
                    record.setdefault("quarantined_items", 0)
                    record.setdefault("item_errors", [])
                    record.setdefault("omitted_item_errors", 0)
                result_fields = {"created_node_count", "updated_node_count", "no_new_content"}
                if not isinstance(record, dict):
                    raise ValueError("invalid history fields")
                if set(record) - optional_fields not in (
                    required_fields,
                    required_fields | {"actual_profile"},
                    required_fields | result_fields,
                    required_fields | result_fields | {"actual_profile"},
                ):
                    raise ValueError("invalid history fields")
                if record.get("actual_profile") is not None and record["actual_profile"] not in {
                    "agent",
                    "balanced",
                    "rules",
                    "deterministic",
                }:
                    raise ValueError("invalid history profile")
                record_progress_fields = progress_fields | (
                    (result_fields | optional_fields)
                    & record.keys()
                )
                PersonalContextStatus.validate_fetch_run_progress(
                    {service_id: {key: record[key] for key in record_progress_fields}}
                )
                if record["run_state"] not in {"succeeded", "partial_succeeded", "failed", "cancelled"}:
                    raise ValueError("history must be terminal")
                identifier = record["run_id"]
                if (
                    not isinstance(identifier, str)
                    or not re.fullmatch(r"[a-f0-9]{32}", identifier)
                    or identifier in seen
                ):
                    raise ValueError("invalid history run_id")
                seen.add(identifier)
                for field in ("started_at", "finished_at"):
                    timestamp = datetime.fromisoformat(record[field])
                    if timestamp.tzinfo is None:
                        raise ValueError("history timestamp must include timezone")
            if records:
                # A separate receipt keeps the original history schema readable by older Core versions.
                with contextlib.suppress(OSError, BaseError):
                    view_path = self._collection_view_path(path)
                    _assert_no_symlink_chain(view_path)
                    with view_path.open("rb") as handle:
                        stored_id = handle.read(33)
                    if stored_id == records[0]["run_id"].encode("ascii"):
                        records[0][_COLLECTION_VIEW_MARKER] = True
            return records
        except Exception as exc:
            raise _file_error("fetch run history is invalid", cause=exc) from exc

    def _write_run_history(self, service_id: str, records: list[dict[str, object]]) -> None:
        path = self._run_history_path(service_id)
        temporary: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            history = [
                {key: value for key, value in record.items() if key not in {"token_usage", _COLLECTION_VIEW_MARKER}}
                for record in records
            ]
            schema = 5 if any("collection_coverage" in record for record in history) else 4
            encoded = json.dumps({"schema_version": schema, "runs": history}, ensure_ascii=False).encode("utf-8")
            if len(encoded) > 128 * 1024:
                raise ValueError("history exceeds size limit")
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except Exception as exc:
            raise _file_error("fetch run history write failed", cause=exc) from exc
        finally:
            if temporary is not None:
                with contextlib.suppress(FileNotFoundError):
                    temporary.unlink()

        if records and records[0].get(_COLLECTION_VIEW_MARKER):
            try:
                view_path = self._collection_view_path(path)
                _assert_no_symlink_chain(view_path)
                _atomic_write(view_path, cast(str, records[0]["run_id"]).encode("ascii"))
            except (OSError, BaseError) as exc:
                # The completed round and its raw result stay valid if this optional receipt fails.
                logger.warning("PersonalContext collection view receipt deferred (%s)", type(exc).__name__)

    def remove_fetch_run_history(self, service_id: str) -> list[dict[str, object]]:
        """Remove one service's terminal records, returning a rollback snapshot."""
        records = self._read_run_history(service_id)
        summaries = {
            entry["run_id"]: entry["token_usage"]
            for entry in self._fetch_run_history.get(service_id, []) if "token_usage" in entry
        }
        for record in records:
            if record["run_id"] in summaries:
                record["token_usage"] = summaries[record["run_id"]]
        history_path = self._run_history_path(service_id)
        history_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError, BaseError):
            view_path = self._collection_view_path(history_path)
            _assert_no_symlink_chain(view_path)
            view_path.unlink(missing_ok=True)
        self._fetch_run_history.pop(service_id, None)
        self._fetch_run_identity.pop(service_id, None)
        return records

    def restore_fetch_run_history(self, service_id: str, records: list[dict[str, object]]) -> None:
        self._write_run_history(service_id, records)
        self._fetch_run_history[service_id] = deepcopy(records)
        self._load_run_token_usage(service_id)

    def _load_run_token_usage(self, service_id: str) -> None:
        if not self._fetch_run_history.get(service_id):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def merge(summaries: dict[str, object]) -> None:
            records = self._fetch_run_history.get(service_id)
            if records is None:
                return
            merged = []
            for record in records:
                summary = summaries.get(cast(str, record["run_id"]))
                merged.append({**record, "token_usage": summary}
                              if summary is not None and "token_usage" not in record else record)
            self._fetch_run_history[service_id] = merged

        def load(deadline: float) -> None:
            summaries = read_usage_summaries(self._home, service_id)
            if summaries and time.monotonic() < deadline:
                loop.call_soon_threadsafe(merge, summaries)

        submit_usage_io(load)

    def _discard_run_token_usage(self, service_id: str) -> None:
        """Schedule removal after the Host's service deletion is committed."""
        submit_usage_io(functools.partial(delete_run_usage, self._home, service_id), cleanup=True)

    async def _run_fetch_once(
        self, service_id: str, provider: ContextFetchService, *,
        stop_event: asyncio.Event | None = None, run_id: str | None = None,
        retry_quarantined: bool = False,
    ) -> None:
        """Share five running slots with the independent serial maintenance lane."""
        run_id = run_id or uuid4().hex
        self._fetch_run_progress[service_id] = _fetch_run_status(service_id, run_state="running", phase="queued")
        acquired = False
        started = False
        acquire = asyncio.create_task(self._work_slots.acquire())
        stopping = asyncio.create_task(stop_event.wait()) if stop_event is not None else None
        try:
            waiters = {acquire} | ({stopping} if stopping is not None else set())
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if stopping is not None and stopping.done():
                return
            acquired = await acquire
            started = True
            await self._execute_fetch_run(service_id, provider, stop_event=stop_event, run_id=run_id,
                                          retry_quarantined=retry_quarantined)
        finally:
            if not acquire.done():
                acquire.cancel()
            acquire_result, = await asyncio.gather(acquire, return_exceptions=True)
            if stopping is not None:
                stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)
            if acquired or (not isinstance(acquire_result, BaseException) and acquire_result):
                self._work_slots.release()
            if not started:
                current = self._fetch_run_progress[service_id]
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id, current, run_state="cancelled", total_items=0, completed_items=0)
                await self._retain_fetch_run(service_id)
            continuation = self._local_maintenance_inputs.pop((service_id, run_id), None)
            progress = self._fetch_run_progress.get(service_id, {})
            if continuation and progress.get("run_state") in {"succeeded", "partial_succeeded"}:
                # This detached optional handoff does not delay collection
                # results, history, cursor commit or releasing the run slot.
                async def register():
                    try:
                        await maintenance_queue.request(
                            self._knowledge_maintenance,
                            "local", history=continuation.get("history"),
                            collection={"service_id": service_id, "run_id": run_id,
                                        "finished_at": progress.get("finished_at"),
                                        "source_ids": continuation.get("source_ids", []),
                                        "failed_source_ids": continuation.get("failed_source_ids", [])},
                        )
                    except Exception as exc:
                        logger.warning("PersonalContext optional local maintenance handoff failed (%s)",
                                       type(exc).__name__)
                task = asyncio.create_task(register(), name="personal-context-local-maintenance-handoff")
                task.add_done_callback(_consume_authorization_task)

    async def _execute_fetch_run(
        self,
        service_id: str,
        provider: ContextFetchService,
        *,
        stop_event: asyncio.Event | None = None,
        run_id: str | None = None,
        retry_quarantined: bool = False,
    ) -> None:
        run_id = run_id or uuid4().hex
        identity = self._fetch_run_identity.get(service_id)
        if identity is None or identity["run_id"] != run_id:
            identity = {"run_id": run_id, "started_at": _utc_now(), "finished_at": None}
            self._fetch_run_identity[service_id] = identity
        self._fetch_run_results[service_id] = {
            "created_node_count": 0,
            "updated_node_count": 0,
            "no_new_content": True,
        }
        self._fetch_run_progress[service_id] = _fetch_run_status(service_id, run_state="running")
        usage: RunUsage = {}
        self._fetch_run_usage[(service_id, run_id)] = usage
        try:
            with run_usage_scope(usage, "provider"):
                await self._execute_fetch_once(
                    service_id,
                    provider,
                    stop_event=stop_event,
                    run_id=run_id,
                    retry_quarantined=retry_quarantined,
                )
        except asyncio.CancelledError:
            if self._fetch_run_progress[service_id]["run_state"] in {"running", "stopping"}:
                current = self._fetch_run_progress[service_id]
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    current,
                    run_state="cancelled",
                    total_items=cast(int, current.get("total_items", 0)),
                    completed_items=cast(int, current.get("completed_items", 0)),
                )
            raise
        except Exception:
            if self._fetch_run_progress[service_id]["run_state"] in {"running", "stopping"}:
                current = self._fetch_run_progress[service_id]
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    current,
                    run_state="failed",
                    total_items=cast(int, current.get("total_items", 0)),
                    completed_items=cast(int, current.get("completed_items", 0)),
                    last_error="fetch run failed before processing",
                )
            raise
        finally:
            try:
                if stop_event is not None and stop_event.is_set():
                    self._fetch_stop_phases[service_id] = "history_write"
                await self._retain_fetch_run(service_id)
            finally:
                self._fetch_run_usage.pop((service_id, run_id), None)
                self._fetch_stop_phases.pop(service_id, None)
                self._invalidated_fetch_runs.discard((service_id, run_id))

    async def _retain_fetch_run(self, service_id: str) -> None:
        # Stop and scheduler cleanup can observe the same settled run. Share its
        # write instead of holding the global scheduling lock across disk I/O.
        task = self._history_write_tasks.get(service_id)
        if task is None:
            if self._fetch_run_identity.get(service_id) is None:
                return
            task = asyncio.create_task(self._retain_fetch_run_impl(service_id))
            self._history_write_tasks[service_id] = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        finally:
            if task.done() and self._history_write_tasks.get(service_id) is task:
                self._history_write_tasks.pop(service_id, None)

    async def _retain_fetch_run_impl(self, service_id: str) -> None:
        identity = self._fetch_run_identity.get(service_id)
        if identity is None:
            return
        progress = self._fetch_run_progress[service_id]
        if progress["run_state"] in {"running", "stopping"}:
            progress = _terminal_fetch_run_status(
                service_id,
                progress,
                run_state="cancelled",
                total_items=cast(int, progress.get("total_items", 0)),
                completed_items=cast(int, progress.get("completed_items", 0)),
            )
            self._fetch_run_progress[service_id] = progress
        identity["finished_at"] = _utc_now()
        result = self._fetch_run_results.pop(service_id, None)
        if result is not None:
            progress.update(result)
            progress["no_new_content"] = result["no_new_content"] is True and progress["run_state"] == "succeeded"
        run_id = cast(str, identity["run_id"])
        usage = self._fetch_run_usage.pop((service_id, run_id), {})
        usage_snapshot = None
        with contextlib.suppress(Exception):
            usage_snapshot = summarize_run_usage(usage)
            progress["token_usage"] = usage_snapshot[0]
        record = {**progress, **identity, _COLLECTION_VIEW_MARKER: True}
        actual_profile = self._fetch_run_profile.pop(service_id, None)
        if actual_profile is not None:
            record["actual_profile"] = actual_profile
        previous = [
            entry for entry in self._fetch_run_history.get(service_id, []) if entry["run_id"] != identity["run_id"]
        ]
        retained = [record, *previous[:4]]
        self._fetch_run_history[service_id] = retained
        writer = asyncio.create_task(asyncio.to_thread(self._write_run_history, service_id, retained))
        try:
            await asyncio.shield(writer)
            if (service_id, cast(str, identity["run_id"])) in self._invalidated_fetch_runs:
                latest = self._fetch_run_progress.get(service_id)
                if latest is not None and latest.get("run_state") == "failed" and record.get("run_state") != "failed":
                    retained[0] = {**record, **latest}
                    # An optional history load may have finished during the write.
                    current_history = self._fetch_run_history.get(service_id, retained)
                    self._fetch_run_history[service_id] = [retained[0], *current_history[1:]]
                    corrected = asyncio.create_task(
                        asyncio.to_thread(self._write_run_history, service_id, retained[:5])
                    )
                    try:
                        await asyncio.shield(corrected)
                    except asyncio.CancelledError:
                        await corrected
                        raise
        except asyncio.CancelledError:
            await writer
            raise
        finally:
            self._fetch_run_identity.pop(service_id, None)
            writer_finished = writer.done() and not writer.cancelled()
            if usage_snapshot is not None and writer_finished and writer.exception() is None:
                summary, groups = usage_snapshot
                retained_ids = tuple(cast(str, entry["run_id"]) for entry in retained)
                submit_usage_io(functools.partial(
                    save_run_usage, self._home, service_id, run_id, retained_ids, summary, groups,
                ))

    async def _execute_fetch_once(
        self,
        service_id: str,
        provider: ContextFetchService,
        *,
        stop_event: asyncio.Event | None = None,
        run_id: str,
        retry_quarantined: bool = False,
    ) -> None:
        normal_started = asyncio.get_running_loop().time()
        # Prepare the optional helper while collection runs. Never await its imports here.
        try:
            from .context_capacity import _warm_capacity_worker

            _warm_capacity_worker(self._home)
        except Exception as exc:
            logger.warning("PersonalContext capacity warmup deferred (%s)", type(exc).__name__)
        config = self._service_config(service_id)
        # Model selection is immutable for this run, including partial retention.
        visual_config = self._config
        from .context_usage import context_update_lock
        from .visual_input import resolve_visual_config

        async def resolve_run_visual_config() -> PersonalContextConfig:
            nonlocal visual_config
            if visual_config is None:
                raise _fetch_error("visual input pipeline is unavailable")
            visual_config = await resolve_visual_config(visual_config, model_factory=self._model_factory)
            return visual_config

        try:
            journal = self._home / "state" / "context-publication"
            if journal.exists() or journal.is_symlink():
                async with context_update_lock(self._home):
                    pass  # Recover an interrupted publication before selecting this run.
        except asyncio.CancelledError:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await provider.abort_run(run_id=run_id)
            raise
        old_cursor = self._read_cursor(service_id)
        pending_resources = pending_candidate_resources(old_cursor)
        force_logical_ids: set[str] = set()
        run_started_at = datetime.now(UTC)
        last_cursor = dict(old_cursor) if old_cursor is not None else None
        saw_batch = False
        pipeline_work_enqueued = asyncio.Event()
        attempted_items = 0
        completed_items = 0
        failed_items = 0
        total_items = 0
        material_pending_resources: frozenset[str] | None = None
        prepared_candidates: tuple[dict[str, object], ...] = ()
        completed_batches: list[FetchBatch] = []
        completed_candidates: list[dict[str, object]] = []
        organization_candidates: dict[str, list[dict[str, object]]] = {}
        text_image_failures: dict[str, int] = {}
        organization_refs: dict[str, str] = {}
        organization_pending: list[dict[str, object]] = []
        organization_errors: list[dict[str, object]] = []
        organization_accounted = False
        auxiliary_error: str | None = None
        failed_candidates: list[dict[str, object]] = []
        failed_at = _utc_now()
        commit_completed = False
        self._fetch_run_progress[service_id] = _fetch_run_status(service_id, run_state="running")

        def round_diagnostics() -> dict[str, object]:
            provider_count = len(failed_candidates)
            examples = list(organization_errors[:_MAX_ITEM_DIAGNOSTICS])
            for failure in failed_candidates[:_MAX_ITEM_DIAGNOSTICS - len(examples)]:
                examples.append({
                    "item_ref": failure["item_ref"], "code": failure["code"],
                    "message": failure["message"], "failed_at": failed_at,
                    **({"detail": failure["detail"]} if "detail" in failure else {}),
                })
            return {
                "quarantined_items": provider_count,
                "item_errors": examples,
                "omitted_item_errors": provider_count + len(organization_errors) - len(examples),
            }

        def ensure_run_active() -> None:
            if (service_id, run_id) in self._invalidated_fetch_runs:
                raise asyncio.CancelledError

        async def abort_run(*, discard_new_source_metadata: bool = False) -> None:
            if stop_event is not None and stop_event.is_set():
                self._fetch_stop_phases[service_id] = "abort"
            if pipeline_work_enqueued.is_set():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    if discard_new_source_metadata:
                        await self._rollback_pipeline_run(service_id, run_id)
                    else:
                        await self._abort_pipeline_run(service_id, run_id)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await provider.abort_run(run_id=run_id)
            outcome = self._publication_plans.get((service_id, run_id), {}).get("outcome")
            if isinstance(outcome, dict):
                accept_organization_outcome(outcome)

        def bilibili_pending_resources(
            cursor: dict[str, object] | None, material_resources: frozenset[str] | None,
        ) -> set[str]:
            resources = pending_candidate_resources(cursor)
            if material_resources is not None:
                resources.update(material_resources)
            else:
                state = (cursor or {}).get("_bilibili", {})
                resources.update(_failure_resource_prefix(value["candidate"])
                                 for value in state.get("pending", {}).values() if not value.get("organization_only"))
            return resources

        def reference_failure_status(error: BaseError) -> dict[str, object]:
            failure = reference_failure_info(error)
            if failure is None:
                return {"last_error": _describe_error(error)}
            message, logical_id = failure
            if config.provider != "local_files":
                return {"last_error": message}
            item_diagnostics: list[dict[str, object]] = []
            proven_bad_items = 0
            versions = organization_candidates.get(logical_id, []) if logical_id is not None else []
            if len(versions) == 1:
                item_ref = safe_file_item_ref(versions[0].get("relative_path"))
                if item_ref is not None:
                    item_diagnostics.append(organization_diagnostic(error, item_ref=item_ref, failed_at=failed_at))
                    proven_bad_items = 1
            for candidate in failed_candidates:
                item_ref = safe_file_item_ref(candidate.get("item_ref"))
                if item_ref is not None:
                    item_diagnostics.append({
                        "item_ref": item_ref, "code": candidate["code"], "failed_at": failed_at,
                        "message": "PCS_LOCAL_FILE_RUN_CONVERSION_INVALID"
                        if candidate.get("message") == FILE_CONVERSION_INVALID else "PCS_LOCAL_FILE_RUN_READ_FAILED",
                    })
            # The run is aborted, not committed: these are observations, not cursor quarantine entries.
            combined_errors = (item_diagnostics + organization_errors)[:_MAX_ITEM_DIAGNOSTICS]
            return {
                "last_error": message,
                "failed_items": failed_items + proven_bad_items,
                "item_errors": combined_errors,
                "quarantined_items": 0,
                "omitted_item_errors": len(organization_errors) + len(item_diagnostics) - len(combined_errors),
            }

        def build_committed_cursor(
            cursor: dict[str, object] | None,
            successful_or_skipped: tuple[dict[str, object], ...],
            failures: tuple[dict[str, object], ...],
        ) -> dict[str, object]:
            committed_cursor = record_completed_candidates(cursor, successful_or_skipped)
            committed_cursor = record_pending_candidates(committed_cursor, tuple(organization_pending))
            if failures:
                committed_cursor = record_failed_candidates(
                    committed_cursor,
                    failures,
                    failed_at=failed_at,
                )
            normalized_cursor, _encoded = self._serialize_cursor(service_id, committed_cursor)
            if normalized_cursor is None:
                raise _file_error("cursor payload must be an object")
            return normalized_cursor

        def publication_cursor(completed_ids: set[str]) -> tuple[str, bytes]:
            successful = list(completed_candidates)
            pending = []
            for logical_id, versions in organization_candidates.items():
                (successful if logical_id in completed_ids else pending).extend(versions)
            cursor = record_completed_candidates(last_cursor, tuple(successful))
            cursor = record_pending_candidates(cursor, tuple(pending))
            if failed_candidates:
                cursor = record_failed_candidates(cursor, tuple(failed_candidates), failed_at=failed_at)
            _normalized, encoded = self._serialize_cursor(service_id, cursor)
            return f"state/cursors/{service_storage_segment(service_id)}.json", encoded

        def recovery_cursor() -> tuple[str, bytes]:
            pending = tuple(candidate for versions in organization_candidates.values() for candidate in versions)
            recovery = deepcopy(old_cursor) if old_cursor is not None else {}
            if config.provider == "bilibili" and last_cursor is not None and "_bilibili" in last_cursor:
                # A failed publication still needs the newly fetched historical
                # candidates; the old feed checkpoint may no longer enumerate them.
                recovery["_bilibili"] = deepcopy(last_cursor["_bilibili"])
            cursor = record_pending_candidates(recovery, pending)
            _normalized, encoded = self._serialize_cursor(service_id, cursor)
            return f"state/cursors/{service_storage_segment(service_id)}.json", encoded

        self._publication_plans[(service_id, run_id)] = {
            "cursor_builder": publication_cursor, "force_logical_ids": force_logical_ids,
            "recovery_cursor": recovery_cursor,
        }

        def accept_organization_outcome(outcome: dict[str, object] | None) -> None:
            nonlocal completed_items, failed_items, auxiliary_error, organization_accounted
            if organization_accounted:
                return
            completed_ids = (
                outcome.get("completed_ids", set()) if isinstance(outcome, dict) else set(organization_candidates)
            )
            visual_result = self._fetch_run_results.get(service_id, {}).get("vision_processing")
            if isinstance(visual_result, dict) and "text_succeeded_image_failed_items" in visual_result:
                visual_result["text_succeeded_image_failed_items"] = sum(
                    text_image_failures.get(logical_id, 0) for logical_id in completed_ids
                )
            errors = outcome.get("errors", {}) if isinstance(outcome, dict) else {}
            audit_status = outcome.get("collection_audit") if isinstance(outcome, dict) else None
            if audit_status is not None:
                self._fetch_run_results.setdefault(service_id, {})["collection_audit"] = audit_status
            for logical_id, versions in organization_candidates.items():
                if logical_id in completed_ids:
                    completed_candidates.extend(versions)
                    completed_items += len(versions)
                else:
                    organization_pending.extend(versions)
                    failed_items += len(versions)
                    error = errors.get(logical_id, _fetch_error("organization did not publish the item"))
                    organization_errors.extend(
                        organization_diagnostic(error, item_ref=organization_refs[logical_id], failed_at=failed_at)
                        for _ in versions
                    )
            if isinstance(outcome, dict) and outcome.get("auxiliary_errors"):
                auxiliary_error = organization_diagnostic(
                    outcome["auxiliary_errors"][0], item_ref="description.md", failed_at=failed_at,
                )["message"]
            organization_accounted = True

        async def commit_provider_and_cursor(committed_cursor: dict[str, object]) -> dict[str, object]:
            nonlocal commit_completed

            ensure_run_active()
            await provider.commit_run(run_id=run_id)
            ensure_run_active()
            self._write_cursor(service_id, committed_cursor)
            commit_completed = True
            if config.provider == "bilibili":
                state = committed_cursor.get("_bilibili", {})
                coverage = {"pending_items": len(bilibili_pending_resources(committed_cursor,
                                                                           material_pending_resources)),
                            "incomplete_lanes": list(dict.fromkeys(state.get("warnings", [])))[:24],
                            "speech_configuration_required": bool(state.get("speech_configuration_required"))}
                result = self._fetch_run_results.setdefault(service_id, {})
                result["collection_coverage"] = coverage
                if coverage["pending_items"] or coverage["incomplete_lanes"]:
                    result["no_new_content"] = False
            # Maintenance follows the durable source checkpoint, including no-change
            # and retained partial rounds. A maintenance failure never rolls it back.

            def maintenance_cancelled() -> bool:
                return (
                    (stop_event is not None and stop_event.is_set())
                    or (service_id, run_id) in self._invalidated_fetch_runs
                )

            if maintenance_cancelled():
                return committed_cursor
            if not pipeline_work_enqueued.is_set():
                from .context_guidance import try_refresh_guidance

                guidance_stopped = threading.Event()
                try:
                    await asyncio.to_thread(
                        try_refresh_guidance, self._home / "workspace" / "context", home=self._home,
                        source_root=self._home / "workspace" / "source-meta", unchanged=True, published=True,
                        max_subdirectories=self._config.max_subdirectories_per_directory,
                        cancelled=lambda: guidance_stopped.is_set() or maintenance_cancelled(),
                    )
                except asyncio.CancelledError:
                    # The source checkpoint is already durable. Presentation
                    # cannot turn this round into an abort or repeated commit.
                    return committed_cursor
                except Exception as exc:
                    logger.warning("PersonalContext root guidance deferred (%s)", type(exc).__name__)
                finally:
                    guidance_stopped.set()
            try:
                from openjiuwen.harness.personal_context.context_capacity import run_capacity_maintenance

                budget = min(_CAPACITY_MAX_SECONDS, (asyncio.get_running_loop().time() - normal_started) * 0.2)
                maintenance = await run_capacity_maintenance(
                    self._home, limit_bytes=self._config.max_context_size_mb * 1_000_000,
                    timeout=budget, cancelled=maintenance_cancelled,
                )
                if not maintenance_cancelled():
                    self._fetch_run_results.setdefault(service_id, {}).update(capacity_maintenance=maintenance)
            except asyncio.CancelledError:
                if not maintenance_cancelled():
                    self._fetch_run_results.setdefault(service_id, {}).update(
                        capacity_maintenance={"status": "failed", "reason": "CancelledError"},
                    )
            except Exception as exc:
                logger.warning("PersonalContext post-commit maintenance failed (%s)", type(exc).__name__)
                if not maintenance_cancelled():
                    self._fetch_run_results.setdefault(service_id, {}).update(
                        capacity_maintenance={"status": "failed", "reason": type(exc).__name__},
                    )
            return committed_cursor

        async def wait_for_commit_point(committed_cursor: dict[str, object]) -> tuple[bool, dict[str, object]]:
            """Commit provider and cursor despite caller cancellation."""

            commit_task = asyncio.create_task(
                commit_provider_and_cursor(committed_cursor),
                name=f"personal-context-fetch-commit-{service_id}",
            )
            cancellation_seen = False
            while not commit_task.done():
                try:
                    await asyncio.shield(commit_task)
                except asyncio.CancelledError:
                    if commit_task.cancelled():
                        raise
                    cancellation_seen = True
            return cancellation_seen, commit_task.result()

        try:
            if isinstance(provider, ContextFetchService):
                from openjiuwen.harness.personal_context.visual_input import vision_enabled

                provider.set_vision_enabled(visual_config is not None and vision_enabled(visual_config))
            prepared = await provider.prepare_run(
                run_id=run_id,
                run_started_at=run_started_at,
                cursor=old_cursor,
                include_failed=retry_quarantined,
            )
            ensure_run_active()
            candidates = _copy_run_candidates(prepared)
            prepared_candidates = candidates
            total_items = len(candidates)
            if config.max_items_per_run is not None and total_items > config.max_items_per_run:
                raise _fetch_error("prepare_run exceeded max_items_per_run")
            self._fetch_run_progress[service_id] = _fetch_run_status(
                service_id,
                run_state="running",
                total_items=total_items,
                **round_diagnostics(),
            )
            batches = provider.fetch(
                run_id=run_id,
                cursor=old_cursor,
                candidates=candidates,
            )
            async for batch in batches:
                ensure_run_active()
                if not isinstance(batch, FetchBatch):
                    raise _fetch_error("provider yielded an invalid batch")
                if any(item.images for item in batch.items):
                    pipeline = self._pipeline_service
                    if pipeline is None or visual_config is None:
                        raise _fetch_error("visual input pipeline is unavailable")
                    batch, visual_result = await pipeline.prepare_visual_batch(
                        batch, config=visual_config, service_id=service_id, run_id=run_id,
                        resolve_config=resolve_run_visual_config,
                    )
                    ensure_run_active()
                    for logical_id in visual_result.pop("_text_image_failed_ids", ()):
                        text_image_failures[logical_id] = text_image_failures.get(logical_id, 0) + 1
                    if visual_result["images_total"]:
                        result = self._fetch_run_results.setdefault(service_id, {})
                        previous_visual = result.get("vision_processing", {})
                        result["vision_processing"] = _merge_visual_results(previous_visual, visual_result)
                saw_batch = True
                batch_start = attempted_items
                batch_end = batch_start + batch.attempted_count
                if config.max_items_per_run is not None and batch_end > config.max_items_per_run:
                    raise _fetch_error("fetch service exceeded max_items_per_run")
                if batch_end > total_items:
                    raise _fetch_error("provider yielded more items than its prepared candidates")
                batch_candidates = prepared_candidates[batch_start:batch_end]
                if len(batch_candidates) != batch.attempted_count:
                    raise _fetch_error("provider batch does not match its prepared candidates")
                batch_completed_candidates = []
                subtitle_dependencies: dict[str, list[dict[str, object]]] = {}
                for offset in batch.skipped_offsets:
                    candidate = batch_candidates[offset]
                    dependency = (provider.subtitle_dependency(candidate)
                                  if isinstance(provider, LocalFilesFetchService) else None)
                    if dependency is not None:
                        if dependency not in organization_candidates:
                            raise _fetch_error("subtitle dependency was not accepted for organization")
                        subtitle_dependencies.setdefault(dependency, []).append(candidate)
                    else:
                        batch_completed_candidates.append(candidate)
                batch_material_resources = (
                    provider.pending_material_resources if isinstance(provider, BilibiliReaderFetchService) else None
                )
                deferred_resources: set[str] = set()
                if config.provider == "bilibili":
                    deferred_resources = bilibili_pending_resources(batch.next_cursor, batch_material_resources)
                    batch_completed_candidates = [candidate for candidate in batch_completed_candidates
                                                  if _failure_resource_prefix(candidate) not in deferred_resources]
                batch_failed_candidates: list[dict[str, object]] = []
                for failure in batch.failures:
                    offset = cast(int, failure["offset"])
                    batch_failed_candidates.append(
                        {
                            **batch_candidates[offset],
                            "item_ref": failure["item_ref"],
                            "code": failure["code"],
                            "message": failure["message"],
                            **({"detail": failure["detail"]} if "detail" in failure else {}),
                        }
                    )
                # Providers emit an empty batch to advance a no-change cursor.
                # It still participates in commit_run, but must not wake the
                # Processing/Filesystem Agent pipeline with no work.
                if batch.items:
                    await self._submit_batch(service_id, run_id, batch, enqueued=pipeline_work_enqueued)
                    ensure_run_active()
                attempted_items = batch_end
                for logical_id, versions in subtitle_dependencies.items():
                    organization_candidates[logical_id].extend(versions)
                for raw_item, offset in zip(batch.items, batch.success_offsets, strict=True):
                    organization_candidates.setdefault(raw_item.logical_id, []).append(batch_candidates[offset])
                    organization_refs[raw_item.logical_id] = f"item-{batch_start + offset + 1}"
                    if _failure_resource_prefix(batch_candidates[offset]) in pending_resources:
                        force_logical_ids.add(raw_item.logical_id)
                completed_candidates.extend(batch_completed_candidates)
                failed_candidates.extend(batch_failed_candidates)
                completed_items += len(batch_completed_candidates)
                deferred_count = sum(_failure_resource_prefix(batch_candidates[offset]) in deferred_resources
                                     for offset in batch.skipped_offsets)
                failed_items += len(batch.failures) + deferred_count
                if deferred_count:
                    organization_errors.extend(
                        {"item_ref": f"item-{batch_start + offset + 1}",
                         "code": StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR.code,
                         "message": "Bilibili source material is pending; automatic retry is retained",
                         "failed_at": failed_at}
                        for offset in batch.skipped_offsets
                        if _failure_resource_prefix(batch_candidates[offset]) in deferred_resources
                    )
                last_cursor = dict(batch.next_cursor) if batch.next_cursor is not None else None
                # Advance coverage only with the cursor accepted by Core. A later
                # batch cancelled during submit must not change retained results.
                material_pending_resources = batch_material_resources
                completed_batches.append(batch)
                self._fetch_run_progress[service_id] = _fetch_run_status(
                    service_id,
                    run_state="running",
                    progress_percent=5 + min(15, attempted_items * 15 // max(1, total_items)),
                    total_items=total_items,
                    completed_items=completed_items,
                    failed_items=failed_items,
                    **round_diagnostics(),
                )
            if not saw_batch and total_items > 0:
                raise _fetch_error("provider produced no batch")
            if attempted_items != total_items:
                raise _fetch_error("provider did not yield every prepared candidate")
            # Reject invalid provider cursors before model work or publication.
            self._serialize_cursor(service_id, last_cursor)
            if pipeline_work_enqueued.is_set():
                self._fetch_run_progress[service_id] = _fetch_run_status(
                    service_id,
                    run_state="running",
                    total_items=total_items,
                    completed_items=completed_items,
                    failed_items=failed_items,
                    **round_diagnostics(),
                    phase="organizing",
                )
                outcome = await self._finish_pipeline_run(service_id, run_id)
                ensure_run_active()
                accept_organization_outcome(outcome)
            committed_cursor = build_committed_cursor(
                last_cursor, tuple(completed_candidates), tuple(failed_candidates),
            )
            self._fetch_run_progress[service_id] = _fetch_run_status(
                service_id,
                run_state="running",
                total_items=total_items,
                completed_items=completed_items,
                failed_items=failed_items,
                **round_diagnostics(),
                phase="committing",
            )
            cancelled_at_commit, committed_cursor = await wait_for_commit_point(committed_cursor)
            commit_completed = True
            if (service_id, run_id) in self._invalidated_fetch_runs:
                return
            if cancelled_at_commit:
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    self._fetch_run_progress.get(service_id, {}),
                    run_state="cancelled",
                    total_items=total_items,
                    completed_items=completed_items,
                    failed_items=failed_items,
                    **round_diagnostics(),
                )
                if stop_event is not None and stop_event.is_set():
                    return
                raise asyncio.CancelledError
            terminal_state = "succeeded"
            if failed_items:
                terminal_state = "partial_succeeded" if completed_items else "failed"
            coverage = self._fetch_run_results.get(service_id, {}).get("collection_coverage", {})
            if terminal_state == "succeeded" and (coverage.get("pending_items") or coverage.get("incomplete_lanes")):
                terminal_state = "partial_succeeded"
            terminal_progress = _fetch_run_status(
                service_id,
                run_state=terminal_state,
                total_items=total_items,
                completed_items=completed_items,
                failed_items=failed_items,
                **round_diagnostics(),
                last_error=auxiliary_error if terminal_state != "failed" else None,
            )
            if coverage:
                terminal_progress["collection_coverage"] = coverage
            self._fetch_run_progress[service_id] = terminal_progress
        except asyncio.CancelledError:
            if (service_id, run_id) in self._invalidated_fetch_runs:
                await abort_run(discard_new_source_metadata=True)
                return
            if commit_completed:
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    self._fetch_run_progress.get(service_id, {}),
                    run_state="cancelled",
                    total_items=total_items,
                    completed_items=completed_items,
                )
                raise
            if stop_event is None or not stop_event.is_set():
                await abort_run()
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    self._fetch_run_progress.get(service_id, {}),
                    run_state="cancelled",
                    total_items=total_items,
                    completed_items=completed_items,
                    failed_items=failed_items,
                )
                raise
            try:
                if not completed_batches:
                    await abort_run(discard_new_source_metadata=True)
                else:
                    if pipeline_work_enqueued.is_set():
                        self._fetch_stop_phases[service_id] = "retain_pipeline"
                        outcome = await self._retain_pipeline_run(service_id, run_id)
                        accept_organization_outcome(outcome)
                    ensure_run_active()
                    committed_cursor = build_committed_cursor(
                        last_cursor, tuple(completed_candidates), tuple(failed_candidates),
                    )
                    self._fetch_stop_phases[service_id] = "commit_cursor"
                    _cancelled_during_commit, committed_cursor = await wait_for_commit_point(committed_cursor)
                if (service_id, run_id) in self._invalidated_fetch_runs:
                    return
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    self._fetch_run_progress.get(service_id, {}),
                    run_state="cancelled",
                    total_items=total_items,
                    completed_items=completed_items,
                    failed_items=failed_items,
                    **round_diagnostics(),
                )
                return
            except asyncio.CancelledError:
                await abort_run(discard_new_source_metadata=True)
                if (service_id, run_id) in self._invalidated_fetch_runs:
                    return
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    self._fetch_run_progress.get(service_id, {}),
                    run_state="cancelled",
                    total_items=total_items,
                    completed_items=completed_items,
                )
                raise
            except BaseError as exc:
                logger.warning(
                    "PersonalContext fetch run cancellation finalization failed "
                    "service_id=%s run_id=%s total_items=%d completed_items=%d error=%s: %s",
                    service_id,
                    run_id,
                    total_items,
                    completed_items,
                    type(exc).__name__,
                    _describe_error(exc),
                )
                await abort_run(discard_new_source_metadata=True)
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    self._fetch_run_progress.get(service_id, {}),
                    run_state="failed",
                    total_items=total_items,
                    completed_items=completed_items,
                    last_error=_describe_error(exc),
                )
                raise
            except Exception as exc:
                logger.warning(
                    "PersonalContext fetch run cancellation finalization failed "
                    "service_id=%s run_id=%s total_items=%d completed_items=%d error=%s: %s",
                    service_id,
                    run_id,
                    total_items,
                    completed_items,
                    type(exc).__name__,
                    _describe_error(exc),
                )
                await abort_run(discard_new_source_metadata=True)
                self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                    service_id,
                    self._fetch_run_progress.get(service_id, {}),
                    run_state="failed",
                    total_items=total_items,
                    completed_items=completed_items,
                    last_error=_describe_error(exc),
                )
                raise _fetch_error("fetch run cancellation finalization failed", cause=exc) from exc
        except BaseError as exc:
            logger.warning(
                "PersonalContext fetch run failed service_id=%s run_id=%s "
                "total_items=%d completed_items=%d error=%s: %s",
                service_id,
                run_id,
                total_items,
                completed_items,
                type(exc).__name__,
                _describe_error(exc),
            )
            diagnostics = reference_failure_status(exc)
            await abort_run()
            self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                service_id,
                self._fetch_run_progress.get(service_id, {}),
                run_state="failed",
                total_items=total_items,
                completed_items=completed_items,
                **diagnostics,
            )
            raise
        except Exception as exc:
            logger.warning(
                "PersonalContext fetch run failed service_id=%s run_id=%s "
                "total_items=%d completed_items=%d error=%s: %s",
                service_id,
                run_id,
                total_items,
                completed_items,
                type(exc).__name__,
                _describe_error(exc),
            )
            await abort_run()
            self._fetch_run_progress[service_id] = _terminal_fetch_run_status(
                service_id,
                self._fetch_run_progress.get(service_id, {}),
                run_state="failed",
                total_items=total_items,
                completed_items=completed_items,
                last_error=_describe_error(exc),
            )
            raise _fetch_error("fetch run failed", cause=exc) from exc
        finally:
            self._publication_plans.pop((service_id, run_id), None)
            # This also covers runs that produced no pipeline items.
            from openjiuwen.harness.personal_context.visual_io import schedule_visual_cleanup

            try:
                schedule_visual_cleanup(self._home, service_id, run_id)
            except Exception:
                logger.warning("PersonalContext temporary image cleanup failed service_id=%s", service_id)

    async def _submit_batch(
        self,
        service_id: str,
        run_id: str,
        batch: FetchBatch,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> None:
        await self._submit_pipeline_event("batch", service_id, run_id, batch, enqueued=enqueued)

    async def _finish_pipeline_run(self, service_id: str, run_id: str) -> dict[str, object] | None:
        return await self._submit_pipeline_event(
            "finish", service_id, run_id, self._publication_plans.get((service_id, run_id)),
        )

    async def _retain_pipeline_run(self, service_id: str, run_id: str) -> dict[str, object] | None:
        return await self._submit_pipeline_event(
            "retain", service_id, run_id, self._publication_plans.get((service_id, run_id)),
        )

    async def _cancel_pipeline_run(self, service_id: str, run_id: str) -> None:
        pipeline = self._pipeline_service
        if pipeline is not None:
            await pipeline.cancel_run(service_id, run_id)

    async def _abort_pipeline_run(self, service_id: str, run_id: str) -> None:
        await self._submit_pipeline_event("abort", service_id, run_id, None)

    async def _rollback_pipeline_run(self, service_id: str, run_id: str) -> None:
        await self._submit_pipeline_event("rollback", service_id, run_id, None)

    async def _submit_pipeline_event(
        self,
        tag: str,
        service_id: str,
        run_id: str,
        payload: FetchBatch | dict[str, object] | None,
        *,
        enqueued: asyncio.Event | None = None,
    ) -> dict[str, object] | None:
        completion = asyncio.get_running_loop().create_future()
        item = (tag, service_id, run_id, payload, completion)
        try:
            await self._pipeline_queue.put(item)
            if enqueued is not None:
                enqueued.set()
            return await asyncio.shield(completion)
        except asyncio.CancelledError:
            if not completion.done():
                completion.cancel()
            raise

    def remove_fetch_cursor(self, service_id: str) -> bytes | None:
        """Remove one cursor and return its unmodified bytes for Host rollback."""

        safe_id = _safe_service_id(service_id)
        path = self._home / "state" / "cursors" / f"{service_storage_segment(safe_id)}.json"
        _assert_no_symlink_chain(path)
        try:
            with path.open("rb") as handle:
                opened = os.fstat(handle.fileno())
                if not stat.S_ISREG(opened.st_mode):
                    raise _file_error("cursor path is not a file")
                payload = handle.read(_MAX_CURSOR_BYTES + 1)
        except FileNotFoundError:
            return None
        except BaseError:
            raise
        except Exception as exc:
            raise _file_error("cursor removal failed", cause=exc) from exc
        if len(payload) > _MAX_CURSOR_BYTES:
            raise _file_error("cursor file is too large")
        try:
            _assert_no_symlink_chain(path)
            current = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode):
                raise _file_error("cursor path is not a file")
            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                raise _file_error("cursor file changed during removal")
            path.unlink()
        except BaseError:
            raise
        except Exception as exc:
            raise _file_error("cursor removal failed", cause=exc) from exc
        return payload

    def _delete_fetch_cursor_without_backup(self, service_id: str) -> None:
        safe_id = _safe_service_id(service_id)
        path = self._home / "state" / "cursors" / f"{service_storage_segment(safe_id)}.json"
        _assert_no_symlink_chain(path)
        try:
            initial = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(initial.st_mode):
                raise _file_error("cursor path is not a file")
            with path.open("rb") as handle:
                opened = os.fstat(handle.fileno())
                if not stat.S_ISREG(opened.st_mode):
                    raise _file_error("cursor path is not a file")
            if (initial.st_dev, initial.st_ino) != (opened.st_dev, opened.st_ino):
                raise _file_error("cursor file changed during deletion")
        except FileNotFoundError:
            return
        except BaseError:
            raise
        except Exception as exc:
            raise _file_error("cursor deletion failed", cause=exc) from exc
        try:
            _assert_no_symlink_chain(path)
            current = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode):
                raise _file_error("cursor path is not a file")
            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                raise _file_error("cursor file changed during deletion")
            path.unlink()
        except FileNotFoundError:
            return
        except BaseError:
            raise
        except Exception as exc:
            raise _file_error("cursor deletion failed", cause=exc) from exc

    def restore_fetch_cursor(self, service_id: str, payload: bytes | None) -> None:
        """Atomically restore cursor bytes removed by the current Host transaction."""

        safe_id = _safe_service_id(service_id)
        if payload is None:
            self._delete_fetch_cursor_without_backup(safe_id)
            return
        path = self._home / "state" / "cursors" / f"{service_storage_segment(safe_id)}.json"
        _assert_no_symlink_chain(path)
        if not isinstance(payload, bytes):
            raise _file_error("cursor restore payload must be bytes or null")
        if len(payload) > _MAX_CURSOR_BYTES:
            raise _file_error("cursor restore payload is too large")
        temporary: Path | None = None
        try:
            if path.exists() and not path.is_file():
                raise _file_error("cursor path is not a file")
            path.parent.mkdir(parents=True, exist_ok=True)
            _assert_no_symlink_chain(path)
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=path.parent,
                prefix=f".{path.name}.",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        except BaseError:
            raise
        except Exception as exc:
            raise _file_error("cursor restore failed", cause=exc) from exc
        finally:
            if temporary is not None:
                with contextlib.suppress(FileNotFoundError):
                    temporary.unlink()

    def _read_cursor(self, service_id: str) -> dict[str, object] | None:
        safe_id = _safe_service_id(service_id)
        config = self._service_config(safe_id)
        return self._read_cursor_for_config(config)

    def _read_cursor_for_config(
        self,
        config: PersonalContextFetchServiceConfig,
    ) -> dict[str, object] | None:
        safe_id = _safe_service_id(config.service_id)
        path = self._home / "state" / "cursors" / f"{service_storage_segment(safe_id)}.json"
        _assert_no_symlink_chain(path)
        if not path.exists():
            return None
        try:
            raw = path.read_bytes()
            if len(raw) > _MAX_CURSOR_BYTES:
                raise ValueError("cursor file is too large")
            data = json.loads(raw.decode("utf-8"))
        except BaseError:
            raise
        except Exception as exc:
            raise _file_error("cursor file is invalid", cause=exc) from exc
        if not isinstance(data, dict) or data.get("schema_version") != _CURSOR_SCHEMA_VERSION:
            raise _file_error("cursor schema is unsupported")
        if data.get("service_id") != safe_id or data.get("provider") != config.provider:
            raise _file_error("cursor service identity does not match configuration")
        if data.get("source_fingerprint") != _source_fingerprint(config):
            return None
        cursor = data.get("cursor")
        if cursor is None:
            return None
        if not isinstance(cursor, Mapping):
            raise _file_error("cursor payload must be an object or null")
        return dict(cursor)

    def _serialize_cursor(
        self,
        service_id: str,
        cursor: dict[str, object] | None,
    ) -> tuple[dict[str, object] | None, bytes]:
        safe_id = _safe_service_id(service_id)
        config = self._service_config(safe_id)
        if cursor is not None:
            if not isinstance(cursor, Mapping):
                raise _file_error("cursor payload must be an object or null")
            try:
                cursor_payload: object = compact_cursor(dict(cursor))
            except ValueError as exc:
                raise _file_error("cursor payload cannot be compacted safely", cause=exc) from exc
        else:
            cursor_payload = None
        data = {
            "schema_version": _CURSOR_SCHEMA_VERSION,
            "service_id": safe_id,
            "provider": config.provider,
            "source_fingerprint": _source_fingerprint(config),
            "cursor": cursor_payload,
            "committed_at": _utc_now(),
        }
        try:
            encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, OverflowError) as exc:
            raise _file_error("cursor payload is not JSON serializable", cause=exc) from exc
        if len(encoded) > _MAX_CURSOR_BYTES:
            raise _file_error("cursor payload is too large")
        return cast(dict[str, object] | None, cursor_payload), encoded

    def _write_cursor(self, service_id: str, cursor: dict[str, object] | None) -> None:
        safe_id = _safe_service_id(service_id)
        _cursor_payload, encoded = self._serialize_cursor(safe_id, cursor)
        path = self._home / "state" / "cursors" / f"{service_storage_segment(safe_id)}.json"
        _assert_no_symlink_chain(path)
        temporary: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        except BaseError:
            raise
        except Exception as exc:
            raise _file_error("cursor write failed", cause=exc) from exc
        finally:
            if temporary is not None:
                with contextlib.suppress(FileNotFoundError):
                    temporary.unlink()

    def _service_config(self, service_id: str) -> PersonalContextFetchServiceConfig:
        config = self._config
        if config is None:
            raise _state_error("PersonalContext has not been configured")
        for service in config.fetch_services:
            if service.service_id == service_id:
                return service
        raise _state_error("unknown fetch service")

    def _set_last_error(self, error: BaseError, *, operation: str) -> None:
        self._last_error = {
            "code": error.code,
            "status": error.status.name,
            "message": _redact_text(error.message),
            "operation": operation,
        }
