# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import asyncio
import base64
import fnmatch
import ipaddress
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Any, AsyncIterator, Awaitable, Callable, ClassVar, Dict, List, Optional, Sequence, Tuple, TypeVar
from weakref import WeakValueDictionary

import httpx
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.sys_operation.sandbox.fallback_audit import emit_fallback_audit
from openjiuwen.core.sys_operation.sandbox.fallback_audit import set_fallback_audit_hook as set_fallback_audit_hook

logger = logging.getLogger(__name__)

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation.config import SandboxGatewayConfig
from openjiuwen.core.sys_operation.result import (
    DownloadFileChunkData,
    DownloadFileData,
    DownloadFileResult,
    DownloadFileStreamResult,
    ExecuteCmdChunkData,
    ExecuteCmdData,
    ExecuteCmdResult,
    ExecuteCmdStreamResult,
    ExecuteCodeChunkData,
    ExecuteCodeData,
    ExecuteCodeResult,
    ExecuteCodeStreamResult,
    FileSystemData,
    FileSystemItem,
    ListDirsResult,
    ListFilesResult,
    ReadFileChunkData,
    ReadFileData,
    ReadFileResult,
    ReadFileStreamResult,
    SearchFilesData,
    SearchFilesResult,
    UploadFileChunkData,
    UploadFileData,
    UploadFileResult,
    UploadFileStreamResult,
    WriteFileData,
    WriteFileResult,
)
from openjiuwen.core.sys_operation.result.base_result import build_operation_error_result
from openjiuwen.core.sys_operation.sandbox.gateway.gateway import SandboxEndpoint, SandboxGateway
from openjiuwen.core.sys_operation.sandbox.providers.base_provider import (
    BaseCodeProvider,
    BaseFSProvider,
    BaseShellProvider,
)
from openjiuwen.core.sys_operation.sandbox.sandbox_registry import SandboxRegistry


def _invoke_lifecycle_hook(
    hook: Optional[Callable[[str, dict], None]],
    event_name: str,
    context: dict,
) -> None:
    """Invoke lifecycle hook in strict mode; passes a shallow copy of context."""
    if hook is None:
        return
    if not callable(hook):
        logger.warning(
            "[jiuwenbox] lifecycle_hook is not callable (got %s), skip event %s",
            type(hook).__name__, event_name,
        )
        return
    hook(event_name, dict(context))


def _build_fs_error_result(execution: str, error_msg: str, result_cls: Any, data: Any = None):
    return build_operation_error_result(
        error_type=StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR,
        msg_format_kwargs={"execution": execution, "error_msg": error_msg},
        result_cls=result_cls,
        data=data,
    )


def _build_shell_error_result(execution: str, error_msg: str, result_cls: Any, data: Any = None):
    return build_operation_error_result(
        error_type=StatusCode.SYS_OPERATION_SHELL_EXECUTION_ERROR,
        msg_format_kwargs={"execution": execution, "error_msg": error_msg},
        result_cls=result_cls,
        data=data,
    )


def _build_code_error_result(execution: str, error_msg: str, result_cls: Any, data: Any = None):
    return build_operation_error_result(
        error_type=StatusCode.SYS_OPERATION_CODE_EXECUTION_ERROR,
        msg_format_kwargs={"execution": execution, "error_msg": error_msg},
        result_cls=result_cls,
        data=data,
    )


def _quote_shell_value(value: str) -> str:
    return shlex.quote(value)


def _normalize_exec_timeout(timeout: Optional[int]) -> Optional[int]:
    if timeout is None:
        return None
    normalized = int(timeout)
    return normalized if normalized > 0 else None


def _normalize_read_params(
    *,
    head: Optional[int],
    tail: Optional[int],
    line_range: Optional[Tuple[int, int]],
) -> Tuple[Optional[int], Optional[int], Optional[Tuple[int, int]]]:
    if head == 0:
        head = None
    if tail == 0:
        tail = None
    return head, tail, line_range


def _validate_read_params(
    *,
    mode: str,
    head: Optional[int],
    tail: Optional[int],
    line_range: Optional[Tuple[int, int]],
) -> Optional[str]:
    if mode == "bytes" and any(item is not None for item in (head, tail, line_range)):
        return "Parameters 'head', 'tail', and 'line_range' are only supported in text mode"
    specified = [
        name for name, value in [("head", head), ("tail", tail), ("line_range", line_range)]
        if value is not None
    ]
    if len(specified) > 1:
        return f"{' and '.join(specified)} cannot be specified simultaneously"
    return None


def _select_text_lines(
    content: str,
    *,
    head: Optional[int],
    tail: Optional[int],
    line_range: Optional[Tuple[int, int]],
) -> Tuple[List[str], bool]:
    lines = content.splitlines(keepends=True)
    if tail is not None:
        if tail < 0:
            return [], True
        return lines[-tail:] if tail > 0 else lines, False
    if head is not None:
        if head < 0:
            return [], True
        return lines[:head], False
    if line_range is not None:
        start, end = line_range
        if start <= 0 or end <= 0 or start > end:
            return [], True
        if not lines:
            return [], False
        start_idx = start - 1
        end_idx = min(len(lines), end)
        if start_idx >= len(lines) or end_idx <= start_idx:
            return [], False
        return lines[start_idx:end_idx], False
    return lines, False


def _sort_fs_items(items: List[FileSystemItem], sort_by: str, sort_descending: bool) -> List[FileSystemItem]:
    def key_fn(item: FileSystemItem) -> Any:
        if sort_by == "modified_time":
            return item.modified_time
        if sort_by == "size":
            return item.size
        return item.name

    return sorted(items, key=key_fn, reverse=sort_descending)


def _endpoint_value(endpoint: SandboxEndpoint, config: Optional[SandboxGatewayConfig], attr: str) -> Any:
    value = getattr(endpoint, attr, None)
    if value is not None:
        return value
    launcher_config = getattr(config, "launcher_config", None) if config is not None else None
    return getattr(launcher_config, attr, None)


def _response_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text.strip()

    if isinstance(payload, dict):
        for key in ("error", "detail", "message"):
            value = payload.get(key)
            if value:
                return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return json.dumps(payload, ensure_ascii=False)

    if payload:
        return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return response.text.strip()


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return

    detail = _response_error_detail(response)
    message = (
        f"HTTP {response.status_code} {response.reason_phrase}"
        f" for {response.request.method} {response.request.url}"
    )
    if detail:
        message = f"{message}: {detail}"
    raise httpx.HTTPStatusError(message, request=response.request, response=response)


def _authentication_failure(error: BaseException) -> bool:
    if not isinstance(error, httpx.HTTPStatusError):
        return False
    if error.response.status_code in (401, 403):
        return True
    if error.response.status_code == 503:
        try:
            payload = error.response.json()
        except ValueError:
            return False
        return isinstance(payload, dict) and payload.get("code") == "API_TOKEN_REQUIRED"
    return False


def _acl_cleanup_receipt(error: BaseException) -> dict | None:
    if (not isinstance(error, httpx.HTTPStatusError) or error.response is None
            or error.response.status_code not in (409, 503)):
        return None
    try:
        payload = error.response.json()
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("code") == "SANDBOX_ACL_CLEANUP_FAILED":
        return payload
    return None


def _deferred_acl_cleanup(error: BaseException, receipt: dict | None) -> tuple[str | None, str | None]:
    if not isinstance(error, httpx.HTTPStatusError) or receipt is None:
        return None, None
    if error.response.status_code != 503 or receipt.get("execution_stopped") is not True:
        return None, None
    cleanup = receipt.get("cleanup")
    sandbox_id = cleanup.get("sandbox_id") if isinstance(cleanup, dict) else None
    epoch = error.response.headers.get("X-JiuwenBox-ACL-Epoch", "")
    if (isinstance(sandbox_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", sandbox_id)
            and re.fullmatch(r"[0-9a-f]{32}", epoch)):
        return sandbox_id, epoch
    return None, None


# Match jiuwenbox "Sandbox '<id>' not found" 404 only; not file/dir 404s.
_SANDBOX_NOT_FOUND_RE = re.compile(r"^\s*Sandbox\b.*\bnot found\b", re.IGNORECASE)


def _is_sandbox_not_found_error(exc: BaseException) -> bool:
    """Return True if exc is a jiuwenbox sandbox-not-found 404."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    resp = exc.response
    if resp is None or resp.status_code != 404:
        return False
    try:
        payload = resp.json()
    except ValueError:
        text = resp.text or ""
        return bool(_SANDBOX_NOT_FOUND_RE.match(text))
    if isinstance(payload, dict):
        for key in ("error", "detail", "message"):
            value = payload.get(key)
            if isinstance(value, str) and _SANDBOX_NOT_FOUND_RE.match(value):
                return True
    return False


# Match jiuwenbox process.py daemon IPC unavailable exec stderr (full message).
_DAEMON_IPC_UNAVAILABLE_RE = re.compile(
    r"^sandbox\s+(?P<q>['\"])(?P<id>.+?)(?P=q)\s+"
    r"daemon IPC channel unavailable;\s+"
    r"the daemon is not running or its control socket is gone\s*$",
)


def _parse_daemon_ipc_unavailable_sandbox_id(stderr: str) -> Optional[str]:
    """Return sandbox_id from stderr when the full daemon-unavailable message matches."""
    match = _DAEMON_IPC_UNAVAILABLE_RE.match((stderr or "").strip())
    return match.group("id") if match else None


def _is_daemon_ipc_unavailable_for_sandbox(
    result: dict[str, Any],
    *,
    sandbox_id: str,
) -> bool:
    parsed_id = _parse_daemon_ipc_unavailable_sandbox_id(result.get("stderr") or "")
    return parsed_id is not None and parsed_id == sandbox_id


def _is_sandbox_exec_delivered(
    result: dict[str, Any],
    *,
    sandbox_id: str,
) -> bool:
    """True when exec reached the sandbox (command outcome may still be non-zero)."""
    if int(result.get("exit_code") or 0) == 0:
        return True
    return not _is_daemon_ipc_unavailable_for_sandbox(result, sandbox_id=sandbox_id)


_ENV_API_TOKEN = "JIUWENBOX_API_TOKEN"
_CREATE_SANDBOX_MIN_TIMEOUT_SECONDS = 180.0
_service_token_resolver: Callable[[str, str | None], str | None] | None = None


def set_jiuwenbox_service_token_resolver(resolver: Callable[[str, str | None], str | None]) -> None:
    """Install the embedding host's in-memory, endpoint-scoped credential source."""
    global _service_token_resolver
    _service_token_resolver = resolver


class JiuwenBoxAuthenticationError(PermissionError):
    """Credential unavailable for a retired or unauthorised service."""


class _EndpointAuth(httpx.Auth):
    def __init__(self, base_url: str, explicit: str | None):
        self.endpoint = httpx.URL(base_url)
        self.explicit = explicit

    def auth_flow(self, request: httpx.Request):
        same_origin = (request.url.scheme, request.url.host, request.url.port) == (
            self.endpoint.scheme, self.endpoint.host, self.endpoint.port,
        )
        if same_origin:
            resolver = _service_token_resolver
            token = (
                resolver(str(self.endpoint).rstrip("/"), self.explicit)
                if resolver else _resolve_api_token(self.explicit)
            )
            if token:
                request.headers["Authorization"] = f"Bearer {token}"
        else:
            request.headers.pop("Authorization", None)
        yield request


def _resolve_api_token(api_token: str | None) -> str | None:
    """Resolve Bearer token from explicit arg or ``JIUWENBOX_API_TOKEN`` env."""
    raw = api_token if api_token is not None else os.environ.get(_ENV_API_TOKEN)
    if raw is None:
        return None
    token = raw.strip()
    return token or None


def build_jiuwenbox_http_client(
    base_url: str,
    timeout_seconds: float = 30.0,
    api_token: str | None = None,
) -> httpx.Client:
    """Build an httpx client for the jiuwenbox HTTP API with optional Bearer auth."""
    return httpx.Client(
        base_url=base_url.rstrip("/"),
        timeout=timeout_seconds,
        auth=_EndpointAuth(base_url, api_token),
        trust_env=_allow_proxy(base_url),
    )


class JiuwenBoxUnavailableError(RuntimeError):
    """Instance startup failed before tool dispatch, with verified remote cleanup."""


def _allow_proxy(base_url: str | httpx.URL) -> bool:
    host = httpx.URL(base_url).host
    if host.lower() == "localhost":
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return True
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return not address.is_loopback


class _JiuwenBoxClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 30.0,
        api_token: str | None = None,
    ) -> None:
        self._client = build_jiuwenbox_http_client(
            base_url,
            timeout_seconds=timeout_seconds,
            api_token=api_token,
        )

    def create_sandbox(
        self,
        *,
        policy: dict[str, Any] | None = None,
        policy_mode: str | None = None,
    ) -> str:
        body: dict[str, Any] = {}
        if policy is not None:
            body["policy"] = policy
        if policy_mode is not None:
            body["policy_mode"] = policy_mode

        # Windows create applies workspace ACLs synchronously before responding.
        response = self._client.post(
            "/api/v1/sandboxes",
            json=body,
            timeout=max(self._client.timeout.read or 0, _CREATE_SANDBOX_MIN_TIMEOUT_SECONDS),
        )
        if response.status_code == 500:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("code") == "SANDBOX_ACL_APPLY_FAILED":
                sandbox_id = payload.get("sandbox_id")
                if isinstance(sandbox_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", sandbox_id):
                    startup_error = str(payload.get("error") or "ACL initialization failed")
                    self._cleanup_after_failed_create(sandbox_id, startup_error)
        _raise_for_status(response)
        data = response.json()
        sandbox_id = data["id"]
        if data.get("phase") == "error":
            error = data.get("error_message") or "sandbox startup failed"
            self._cleanup_after_failed_create(sandbox_id, error)
            if data.get("failure_kind") == "runtime_start":
                raise JiuwenBoxUnavailableError(error)
            raise RuntimeError(error)
        return sandbox_id

    def _cleanup_after_failed_create(self, sandbox_id: str, startup_error: str) -> None:
        # Preserve the cleanup failure as the state barrier, with the original
        # initialization failure included in the diagnostic.
        try:
            self.delete_sandbox(sandbox_id)
        except httpx.HTTPStatusError as error:
            if _acl_cleanup_receipt(error) is None:
                raise
            raise httpx.HTTPStatusError(
                f"{startup_error}; {error}", request=error.request, response=error.response,
            ) from error

    def acl_cleanup_completed(self, sandbox_id: str, epoch: str) -> bool:
        response = self._client.get(f"/api/v1/sandboxes/{sandbox_id}", timeout=2.0)
        if response.headers.get("X-JiuwenBox-ACL-Epoch") != epoch:
            return False
        try:
            _raise_for_status(response)
        except httpx.HTTPStatusError as error:
            if _is_sandbox_not_found_error(error):
                return True
            raise
        return False

    def set_idle_timeout(
        self,
        *,
        idle_timeout: Optional[int] = None,
        idle_check_interval: Optional[int] = None,
    ) -> None:
        """PUT /api/v1/timeout with partial update semantics; no-op when both args are None."""
        body: dict[str, Any] = {}
        if idle_timeout is not None:
            body["idle_timeout"] = idle_timeout
        if idle_check_interval is not None:
            body["idle_check_interval"] = idle_check_interval
        if not body:
            return
        response = self._client.put("/api/v1/timeout", json=body)
        _raise_for_status(response)

    def sandbox_ready(self, sandbox_id: str) -> bool:
        """Probe before dispatch; only a missing/stopped runner permits recreation."""
        deadline = time.monotonic() + (self._client.timeout.read or 30.0)
        while True:
            response = self._client.get(
                f"/api/v1/sandboxes/{sandbox_id}", timeout=max(deadline - time.monotonic(), 0.001),
            )
            if response.status_code == 404:
                return False
            _raise_for_status(response)
            data = response.json()
            if data.get("phase") == "ready":
                return True
            if data.get("phase") == "provisioning":
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # The creator may still own ACL work: neither delete nor
                    # host fallback is safe until creation has completed.
                    raise RuntimeError(f"sandbox readiness timed out while provisioning: {sandbox_id}")
                time.sleep(min(0.1, remaining))
                continue
            if data.get("phase") == "stopped" or (
                data.get("phase") == "error" and data.get("failure_kind") == "runtime_start"
            ):
                return False
            raise RuntimeError(data.get("error_message") or f"sandbox is not ready: {data.get('phase')}")

    def live_sandbox_ids(self) -> set[str]:
        """List live or unknown-phase instances without touching activity timestamps.

        Only known inactive phases are excluded. Invalid inventory rows reject
        the snapshot so live_scopes can conservatively retain known owners.
        """
        response = self._client.get("/api/v1/sandboxes")
        _raise_for_status(response)
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("invalid JiuwenBox sandbox inventory")
        live_ids = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("invalid JiuwenBox sandbox inventory row")
            sandbox_id = row.get("id")
            if not isinstance(sandbox_id, str) or not sandbox_id.strip():
                raise ValueError("invalid JiuwenBox sandbox inventory ID")
            phase = row.get("phase")
            if phase in ("stopped", "error", "deleting"):
                continue
            if phase not in ("ready", "provisioning"):
                logger.warning(
                    "[jiuwenbox] sandbox %s has unknown inventory phase %r; retaining as live",
                    sandbox_id, phase,
                )
            live_ids.add(sandbox_id)
        return live_ids

    def delete_sandbox(self, sandbox_id: str) -> None:
        """DELETE /api/v1/sandboxes/{id}; treat 204 and 404 as success."""
        if not sandbox_id:
            return
        response = self._client.delete(f"/api/v1/sandboxes/{sandbox_id}")
        if response.status_code == 404:
            return
        _raise_for_status(response)

    def exec(
        self,
        sandbox_id: str,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: int | None = None,
        environment: Dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> dict[str, Any]:
        timeout_seconds = _normalize_exec_timeout(timeout)
        body: dict[str, Any] = {
            "command": command,
            "workdir": cwd,
            "env": environment,
            "stdin": stdin,
            "timeout_seconds": timeout_seconds,
        }
        body = {key: value for key, value in body.items() if value is not None}
        response = self._client.post(
            f"/api/v1/sandboxes/{sandbox_id}/exec",
            json=body,
            timeout=max(timeout_seconds or 30, 30),
        )
        _raise_for_status(response)
        return dict(response.json())

    async def exec_async(
        self, sandbox_id: str, command: list[str], *, cwd: str | None = None,
        timeout: int | None = None, environment: Dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> dict[str, Any]:
        """Cancellable exec; closing this request never closes a shared client."""
        timeout_seconds = _normalize_exec_timeout(timeout)
        body = {
            "command": command, "workdir": cwd, "env": environment,
            "stdin": stdin, "timeout_seconds": timeout_seconds,
        }
        async with httpx.AsyncClient(
            base_url=self._client.base_url, headers=self._client.headers,
            auth=self._client.auth, trust_env=_allow_proxy(self._client.base_url),
            timeout=max(timeout_seconds or 30, 30),
        ) as client:
            response = await client.post(
                f"/api/v1/sandboxes/{sandbox_id}/exec",
                json={key: value for key, value in body.items() if value is not None},
            )
            _raise_for_status(response)
            return dict(response.json())

    def upload_bytes(self, sandbox_id: str, sandbox_path: str, content: bytes) -> None:
        response = self._client.post(
            f"/api/v1/sandboxes/{sandbox_id}/upload",
            params={"sandbox_path": sandbox_path},
            files={"file": (Path(sandbox_path).name or "upload.bin", content)},
        )
        _raise_for_status(response)

    def append_bytes(self, sandbox_id: str, sandbox_path: str, content: bytes) -> None:
        encoded_content = base64.b64encode(content).decode("ascii")
        result = self.exec(
            sandbox_id,
            [
                "bash",
                "-lc",
                (
                    "set -euo pipefail; "
                    'target="$1"; '
                    'parent=$(dirname -- "$target"); '
                    'mkdir -p -- "$parent"; '
                    'base64 -d >> "$target"'
                ),
                "jiuwenbox-append",
                sandbox_path,
            ],
            stdin=encoded_content,
        )
        if int(result.get("exit_code") or 0) != 0:
            raise RuntimeError(result.get("stderr") or result.get("stdout") or "append file failed")

    def download_bytes(self, sandbox_id: str, sandbox_path: str) -> bytes:
        response = self._client.get(
            f"/api/v1/sandboxes/{sandbox_id}/download",
            params={"sandbox_path": sandbox_path},
        )
        _raise_for_status(response)
        return response.content

    def list_files(
        self,
        sandbox_id: str,
        path: str,
        *,
        recursive: bool,
        max_depth: Optional[int],
        include_files: bool,
        include_dirs: bool,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "sandbox_path": path,
            "recursive": recursive,
            "include_files": include_files,
            "include_dirs": include_dirs,
        }
        if max_depth is not None:
            params["max_depth"] = max_depth
        response = self._client.get(f"/api/v1/sandboxes/{sandbox_id}/files", params=params)
        _raise_for_status(response)
        return list(response.json().get("items", []))

    def search_files(
        self,
        sandbox_id: str,
        path: str,
        pattern: str,
        exclude_patterns: Optional[List[str]],
    ) -> list[dict[str, Any]]:
        params: list[tuple[str, Any]] = [("sandbox_path", path), ("pattern", pattern)]
        for item in exclude_patterns or []:
            params.append(("exclude_patterns", item))
        response = self._client.get(f"/api/v1/sandboxes/{sandbox_id}/search", params=params)
        _raise_for_status(response)
        return list(response.json().get("items", []))

    def path_exists(self, sandbox_id: str, sandbox_path: str) -> bool:
        path = PurePosixPath(sandbox_path)
        parent = path.parent.as_posix()
        try:
            items = self.list_files(
                sandbox_id,
                parent,
                recursive=False,
                max_depth=None,
                include_files=True,
                include_dirs=True,
            )
        except httpx.HTTPStatusError as exc:
            # Re-raise sandbox-not-found 404 for retry wrapper; other 404s mean path missing.
            if exc.response.status_code == 404 and not _is_sandbox_not_found_error(exc):
                return False
            raise
        return any(item.get("path") == sandbox_path for item in items)

    def close(self) -> None:
        """Close the underlying httpx client; swallows errors on shutdown."""
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            logger.warning("[jiuwenbox] close client failed")

    def __enter__(self) -> "_JiuwenBoxClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# ── Sandbox-lost auto-recreate settings ──
# JIUWENBOX_SANDBOX_RECREATE_RETRIES overrides default; 0 disables retries.
_DEFAULT_SANDBOX_RECREATE_RETRIES = 3
_SANDBOX_RECREATE_RETRY_SLEEP_SECONDS = 1.0
_SANDBOX_DELETE_MAX_ATTEMPTS = 3
_SANDBOX_DELETE_RETRY_SLEEP_SECONDS = 1.0
_SCOPE_RELEASE_TIMEOUT_SECONDS = 30.0


def _resolve_recreate_retries() -> int:
    """Read JIUWENBOX_SANDBOX_RECREATE_RETRIES; invalid/missing falls back to default."""
    raw = os.environ.get("JIUWENBOX_SANDBOX_RECREATE_RETRIES")
    if raw is None or raw.strip() == "":
        return _DEFAULT_SANDBOX_RECREATE_RETRIES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "[jiuwenbox] JIUWENBOX_SANDBOX_RECREATE_RETRIES=%r invalid, falling back to default %d",
            raw, _DEFAULT_SANDBOX_RECREATE_RETRIES,
        )
        return _DEFAULT_SANDBOX_RECREATE_RETRIES
    return max(value, 0)


_T = TypeVar("_T")


class _DeleteTransportError(Exception):
    """Distinguish remote cleanup failures from strict lifecycle hook failures."""


class _SandboxLifecyclePendingError(RuntimeError):
    """An intentional lifecycle barrier must never trigger host fallback."""


class _SandboxDeletionError(BaseError, _SandboxLifecyclePendingError):
    """Deletion barrier with a framework status and legacy RuntimeError compatibility."""


class _JiuwenBoxProviderMixin:
    _shared_lock = threading.Lock()
    _shared_sandbox_ids: Dict[str, str] = {}
    # Acquired only by worker threads; never hold the cache lock across HTTP.
    _creation_locks: ClassVar[Dict[str, threading.Lock]] = {}
    # Survives cache invalidation while a creator/rebuilder still owns or waits
    # for the scope. Weak entries disappear once the last caller releases them.
    _scope_lifecycle_locks: ClassVar[WeakValueDictionary[str, threading.Lock]] = WeakValueDictionary()
    _creation_failures: ClassVar[Dict[str, Tuple[float, Exception]]] = {}
    # Cache shared_scope_key -> lifecycle_hook captured at create time, so teardown
    # (delete_jiuwenbox_sandbox) can fire delete hooks without being passed them.
    _lifecycle_hooks: ClassVar[Dict[str, Callable[[str, dict], None]]] = {}
    # Keep unresolved deletes traceable: (before hook fired, hook of that sandbox),
    # so retries never pick up a hook registered later under the same key.
    _pending_deletions: ClassVar[Dict[tuple[str, str], tuple[bool, Optional[Callable[[str, dict], None]]]]] = {}
    _delete_tasks: ClassVar[Dict[tuple[str, str], asyncio.Task[None]]] = {}
    # Diagnostic, process epoch, and next allowed completion probe.
    # An absent epoch means only explicit lifecycle cleanup may retire this entry.
    _acl_cleanup_details: ClassVar[Dict[tuple[str, str], tuple[str, str | None, float]]] = {}
    # A bulk cleanup must also drain creates that have not published an ID yet.
    _bulk_deletions: ClassVar[int] = 0
    _inflight_recreations: ClassVar[set[asyncio.Task[str]]] = set()
    _scope_releases: ClassVar[Dict[str, asyncio.Task[list[str]]]] = {}
    _policy_updates: ClassVar[int] = 0
    # Lazy class-level asyncio.Lock serializes sandbox recreate under concurrent ops.
    _recreate_lock: ClassVar[Optional[asyncio.Lock]] = None
    _recreate_lock_init: ClassVar[threading.Lock] = threading.Lock()

    # Dedupe PUT /api/v1/timeout per base_url across provider instances.
    _idle_timeout_cache: ClassVar[Dict[str, Tuple[Optional[int], Optional[int]]]] = {}
    _idle_timeout_cache_lock: ClassVar[threading.Lock] = threading.Lock()

    _client: Optional[_JiuwenBoxClient]
    _sandbox_id: Optional[str]
    _timeout_seconds: int

    def _init_jiuwenbox(self, endpoint: SandboxEndpoint, config: Optional[SandboxGatewayConfig]) -> None:
        self._client = None
        self._sandbox_id = (
            _endpoint_value(endpoint, config, "sandbox_id")
            or os.environ.get("JIUWENBOX_SANDBOX_ID")
        )
        self._timeout_seconds = int(getattr(config, "timeout_seconds", 30) or 30)

    def _get_client(self) -> _JiuwenBoxClient:
        if self._client is None:
            base_url = _endpoint_value(self.endpoint, self.config, "base_url")
            if not base_url:
                raise ValueError("jiuwenbox provider requires endpoint.base_url")
            self._client = _JiuwenBoxClient(base_url=base_url, timeout_seconds=self._timeout_seconds)
        return self._client

    def _launcher_extra_params(self, *, create: bool = False) -> dict[str, Any]:
        launcher_config = getattr(self.config, "launcher_config", None) if self.config is not None else None
        if launcher_config is None:
            return {}

        extra_params = getattr(launcher_config, "extra_params", None)
        if isinstance(extra_params, dict):
            return extra_params

        if not create:
            return {}

        extra_params = {}
        setattr(launcher_config, "extra_params", extra_params)
        return extra_params

    def _sandbox_create_options_from_launcher_extra_params(self) -> dict[str, Any]:
        extra_params = self._launcher_extra_params()
        options: dict[str, Any] = {}

        policy = extra_params.get("policy")
        if isinstance(policy, dict):
            options["policy"] = policy
        elif hasattr(policy, "model_dump"):
            options["policy"] = policy.model_dump(mode="json")

        policy_mode = extra_params.get("policy_mode")
        if hasattr(policy_mode, "value"):
            policy_mode = policy_mode.value
        if isinstance(policy_mode, str) and policy_mode:
            options["policy_mode"] = policy_mode

        return options

    def _shared_scope_key(self) -> str:
        base_url = _endpoint_value(self.endpoint, self.config, "base_url")
        if not base_url:
            raise ValueError("jiuwenbox provider requires endpoint.base_url")
        # Share sandbox across fs/shell/code for the same isolation, not across
        # different agents that share the same base_url. isolation_key is the
        # resolved key from SysOperation (via gateway SandboxEndpoint).
        isolation_key = getattr(self.endpoint, "isolation_key", None)
        return build_jiuwenbox_shared_scope_key(str(base_url), isolation_key)

    def _sandbox_id_from_launcher_extra_params(self) -> Optional[str]:
        extra_params = self._launcher_extra_params()
        value = extra_params.get("sandbox_id")
        return value if isinstance(value, str) and value else None

    def _lifecycle_hook(self) -> Optional[Callable[[str, dict], None]]:
        """Return lifecycle_hook from launcher extra_params, or None."""
        hook = self._launcher_extra_params().get("lifecycle_hook")
        return hook if callable(hook) else None

    def _idle_timeout_from_launcher(self) -> Tuple[Optional[int], Optional[int]]:
        """Return (idle_timeout, idle_check_interval) from launcher config."""
        launcher_config = (
            getattr(self.config, "launcher_config", None)
            if self.config is not None
            else None
        )
        idle_timeout = getattr(launcher_config, "idle_ttl_seconds", None)
        extra_params = self._launcher_extra_params()
        raw_check = extra_params.get("idle_check_interval") if isinstance(extra_params, dict) else None
        idle_check_interval: Optional[int]
        if isinstance(raw_check, bool):
            # Reject bool; bool is a subclass of int.
            idle_check_interval = None
        elif isinstance(raw_check, int):
            idle_check_interval = raw_check
        elif isinstance(raw_check, float):
            idle_check_interval = int(raw_check)
        else:
            idle_check_interval = None
        return idle_timeout, idle_check_interval

    def _configure_server_idle_timeout(self) -> None:
        """Write idle reaper settings to jiuwenbox root policy; failures are logged only."""
        idle_timeout, idle_check_interval = self._idle_timeout_from_launcher()
        if idle_timeout is None and idle_check_interval is None:
            return
        base_url = _endpoint_value(self.endpoint, self.config, "base_url")
        cache_key = str(base_url).rstrip("/") if base_url else ""
        target = (idle_timeout, idle_check_interval)
        with self._idle_timeout_cache_lock:
            if self._idle_timeout_cache.get(cache_key) == target:
                return
        try:
            self._get_client().set_idle_timeout(
                idle_timeout=idle_timeout,
                idle_check_interval=idle_check_interval,
            )
            logger.info(
                "[jiuwenbox] PUT /api/v1/timeout: idle_timeout=%s "
                "idle_check_interval=%s",
                idle_timeout,
                idle_check_interval,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[jiuwenbox] PUT /api/v1/timeout failed (idle_timeout=%s, "
                "idle_check_interval=%s): %s",
                idle_timeout,
                idle_check_interval,
                exc,
            )
            return
        with self._idle_timeout_cache_lock:
            self._idle_timeout_cache[cache_key] = target

    @classmethod
    def register_shared_sandbox_id(cls, shared_key: str, sandbox_id: str) -> None:
        """Register sandbox_id in the cross-instance shared cache under shared_key."""
        with cls._shared_lock:
            cls._shared_sandbox_ids[shared_key] = sandbox_id
            cls._creation_failures.pop(shared_key, None)

    @classmethod
    def register_lifecycle_hook(
        cls, shared_key: str, hook: Optional[Callable[[str, dict], None]]
    ) -> None:
        """Cache the lifecycle hook for shared_scope_key so teardown can reuse it."""
        if hook is None:
            return
        with cls._shared_lock:
            cls._lifecycle_hooks[shared_key] = hook

    @classmethod
    def pop_lifecycle_hook(cls, shared_key: str) -> Optional[Callable[[str, dict], None]]:
        """Pop the cached lifecycle hook for shared_scope_key (None if absent)."""
        with cls._shared_lock:
            return cls._lifecycle_hooks.pop(shared_key, None)

    @classmethod
    def clear_shared_sandbox_for_key(cls, shared_key: str) -> Optional[str]:
        """Remove one cached sandbox_id entry; return the removed id if any."""
        with cls._shared_lock:
            value = cls._shared_sandbox_ids.pop(shared_key, None)
            cls._creation_failures.pop(shared_key, None)
            cls._creation_locks.pop(shared_key, None)
        return value if isinstance(value, str) and value else None

    @classmethod
    def cached_base_urls(cls) -> list[str]:
        """Return base_urls that currently hold cached sandbox IDs."""
        with cls._shared_lock:
            return list({key.split("|", 1)[0] for key in cls._shared_sandbox_ids})

    @classmethod
    def clear_shared_sandbox(cls, base_url: str) -> list[str]:
        """Remove all cached sandbox IDs for base_url."""
        shared_key = base_url.rstrip("/")
        removed: list[str] = []
        with cls._shared_lock:
            keys_to_delete = [
                key for key in set(cls._shared_sandbox_ids) | set(cls._creation_locks) | set(cls._creation_failures)
                if key == shared_key or key.startswith(shared_key + "|")
            ]
            for key in keys_to_delete:
                value = cls._shared_sandbox_ids.pop(key, None)
                cls._creation_failures.pop(key, None)
                cls._creation_locks.pop(key, None)
                if isinstance(value, str) and value and value not in removed:
                    removed.append(value)
        return removed

    @classmethod
    def pop_cached_sandbox_for_shared_key(
        cls,
        shared_key: str,
    ) -> Optional[tuple[str, Optional[Callable[[str, dict], None]]]]:
        """Remove and return (sandbox_id, lifecycle_hook) for one shared_scope_key."""
        with cls._shared_lock:
            sandbox_id = cls._shared_sandbox_ids.pop(shared_key, None)
            hook = cls._lifecycle_hooks.pop(shared_key, None)
            cls._creation_failures.pop(shared_key, None)
            cls._creation_locks.pop(shared_key, None)
        if isinstance(sandbox_id, str) and sandbox_id:
            return sandbox_id, hook
        return None

    @classmethod
    def pop_cached_sandbox_by_sandbox_id(
        cls,
        sandbox_id: str,
    ) -> Optional[tuple[str, str, Optional[Callable[[str, dict], None]]]]:
        """Remove and return (shared_key, sandbox_id, lifecycle_hook) by sandbox_id."""
        with cls._shared_lock:
            for shared_key, cached_id in list(cls._shared_sandbox_ids.items()):
                if cached_id == sandbox_id:
                    cls._shared_sandbox_ids.pop(shared_key, None)
                    cls._creation_failures.pop(shared_key, None)
                    cls._creation_locks.pop(shared_key, None)
                    hook = cls._lifecycle_hooks.pop(shared_key, None)
                    return shared_key, sandbox_id, hook
        return None

    @classmethod
    def drain_all_cached_sandboxes(
        cls,
    ) -> list[tuple[str, str, Optional[Callable[[str, dict], None]]]]:
        """Atomically pop every cached sandbox entry and its lifecycle hook."""
        with cls._shared_lock:
            entries = [
                (shared_key, sandbox_id, cls._lifecycle_hooks.pop(shared_key, None))
                for shared_key, sandbox_id in list(cls._shared_sandbox_ids.items())
                if isinstance(sandbox_id, str) and sandbox_id
            ]
            cls._shared_sandbox_ids.clear()
            cls._creation_failures.clear()
            cls._creation_locks.clear()
        return entries

    @classmethod
    def scope_lifecycle_lock(cls, shared_key: str) -> threading.Lock:
        """Serialize lazy creation and explicit recreation of the same scope."""
        with cls._shared_lock:
            lock = cls._scope_lifecycle_locks.get(shared_key)
            if lock is None:
                lock = threading.Lock()
                cls._scope_lifecycle_locks[shared_key] = lock
            return lock

    @classmethod
    async def acquire_scope_lifecycle_lock(cls, shared_key: str) -> threading.Lock:
        """Wait without occupying workers needed by the current lock holder."""
        lock = cls.scope_lifecycle_lock(shared_key)
        while not lock.acquire(blocking=False):
            await asyncio.sleep(0.01)
        return lock

    @classmethod
    def cached_sandbox_ids(cls, base_url: str, shared_key: Optional[str]) -> list[str]:
        """Snapshot IDs before recreation without dropping deletion ownership."""
        with cls._shared_lock:
            return list(dict.fromkeys(
                sid for key, sid in cls._shared_sandbox_ids.items()
                if key == shared_key or (shared_key is None and key.split("|", 1)[0] == base_url.rstrip("/"))
            ))

    def _get_sandbox_id(self) -> str:
        shared_key = self._shared_scope_key()
        with self.scope_lifecycle_lock(shared_key):
            return self._get_sandbox_id_locked()

    async def _acquire_sandbox_id(self) -> str:
        await self.reconcile_deferred_acl_cleanup()

        async def resolve() -> str:
            lock = await self.acquire_scope_lifecycle_lock(self._shared_scope_key())
            try:
                return await asyncio.to_thread(self._get_sandbox_id_locked)
            finally:
                lock.release()

        task = asyncio.create_task(resolve())
        # Do not release the scope while a cancelled caller's worker still
        # creates or publishes a remote sandbox. Consume abandoned failures.
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    def _get_sandbox_id_locked(self) -> str:
        # A retained provider may have waited through a rebuild. Prefer its
        # replacement over a derived local/launcher ID, but retain explicit
        # launcher changes and the environment override.
        with self._shared_lock:
            cached = self._shared_sandbox_ids.get(self._shared_scope_key())
        extra_id = self._sandbox_id_from_launcher_extra_params()
        if cached and not os.environ.get("JIUWENBOX_SANDBOX_ID") and extra_id in (None, self._sandbox_id):
            self._sandbox_id = cached
            self._launcher_extra_params(create=True)["sandbox_id"] = cached
        return self._get_or_create_sandbox_id()

    def _get_or_create_sandbox_id(self) -> str:
        self._assert_policy_ready()
        self._assert_not_deleting(self._shared_scope_key())
        env_sandbox_id = os.environ.get("JIUWENBOX_SANDBOX_ID")
        if env_sandbox_id and self._sandbox_id != env_sandbox_id:
            self._sandbox_id = env_sandbox_id
        # Re-read launcher.extra_params["sandbox_id"] each call (hot-update mutates extra_params).
        extra_sandbox_id = self._sandbox_id_from_launcher_extra_params()
        if extra_sandbox_id and extra_sandbox_id != self._sandbox_id:
            self._sandbox_id = extra_sandbox_id
        if self._sandbox_id is None:
            endpoint_sandbox_id = getattr(self.endpoint, "sandbox_id", None)
            if isinstance(endpoint_sandbox_id, str) and endpoint_sandbox_id:
                self._sandbox_id = endpoint_sandbox_id
        if self._sandbox_id is None:
            lifecycle_hook = self._lifecycle_hook()
            shared_key = self._shared_scope_key()
            self.register_lifecycle_hook(shared_key, lifecycle_hook)
            with self._shared_lock:
                create_lock = self._creation_locks.setdefault(shared_key, threading.Lock())
            with create_lock:
                self._assert_not_deleting(shared_key)
                with self._shared_lock:
                    self._sandbox_id = self._shared_sandbox_ids.get(shared_key)
                    failure = self._creation_failures.get(shared_key)
                if self._sandbox_id is None and failure and time.monotonic() < failure[0]:
                    if isinstance(failure[1], (JiuwenBoxUnavailableError, httpx.ConnectError, httpx.ConnectTimeout)):
                        raise failure[1]
                    raise RuntimeError(f"jiuwenbox sandbox creation temporarily unavailable: {failure[1]}")
                if self._sandbox_id is None:
                    sandbox_id = None
                    try:
                        _invoke_lifecycle_hook(
                            lifecycle_hook, "before_create", {"reason": "initial"},
                        )
                        self._configure_server_idle_timeout()
                        sandbox_id = self._get_client().create_sandbox(
                            **self._sandbox_create_options_from_launcher_extra_params(),
                        )
                        _try_upload_preserve_files(
                            self._get_client(), sandbox_id,
                            self._launcher_extra_params().get("preserve_files_upload"),
                        )
                        _invoke_lifecycle_hook(
                            lifecycle_hook, "after_create", {"reason": "initial", "sandbox_id": sandbox_id},
                        )
                    except Exception as exc:
                        if sandbox_id is not None:
                            try:
                                self._get_client().delete_sandbox(sandbox_id)
                            except Exception:
                                logger.warning(
                                    "[jiuwenbox] cleanup after failed create hook/upload failed",
                                    exc_info=True,
                                )
                        self.remember_deferred_create_failure(shared_key, lifecycle_hook, exc)
                        with self._shared_lock:
                            if self._creation_locks.get(shared_key) is create_lock:
                                self._creation_failures[shared_key] = (time.monotonic() + 30.0, exc)
                        raise
                    with self._shared_lock:
                        valid = (
                            self._creation_locks.get(shared_key) is create_lock
                            and self._shared_sandbox_ids.get(shared_key) in (None, sandbox_id)
                        )
                        if valid:
                            self._sandbox_id = sandbox_id
                            self._shared_sandbox_ids[shared_key] = sandbox_id
                            self._creation_failures.pop(shared_key, None)
                    if not valid:
                        self._get_client().delete_sandbox(sandbox_id)
                        raise RuntimeError("jiuwenbox sandbox creation invalidated by teardown")
                self._launcher_extra_params(create=True)["sandbox_id"] = self._sandbox_id
        else:
            shared_key = self._shared_scope_key()
            with self._shared_lock:
                self._assert_not_deleting_locked(shared_key)
                self._shared_sandbox_ids[shared_key] = self._sandbox_id
                self._launcher_extra_params(create=True)["sandbox_id"] = self._sandbox_id
        return self._sandbox_id

    @classmethod
    def remember_deferred_create_failure(
        cls, shared_key: str, lifecycle_hook: Optional[Callable[[str, dict], None]], error: Exception,
    ) -> bool:
        """Register pending ACL cleanup if failed creation left a stopped sandbox."""
        sandbox_id, epoch = _deferred_acl_cleanup(error, _acl_cleanup_receipt(error))
        if sandbox_id is None:
            return False
        identity = (shared_key, sandbox_id)
        with cls._shared_lock:
            cls._pending_deletions.setdefault(identity, (False, lifecycle_hook))
            cls._acl_cleanup_details[identity] = (str(error), epoch, time.monotonic() + 1.0)
        return True

    async def reconcile_deferred_acl_cleanup(self) -> None:
        """Release a stopped identity only after Box confirms background revocation."""
        key = self._shared_scope_key()
        with self._shared_lock:
            now = time.monotonic()
            entries = []
            for identity, (detail, epoch, check_after) in self._acl_cleanup_details.items():
                if identity[0] != key or identity not in self._pending_deletions:
                    continue
                if epoch is not None and check_after <= now:
                    entries.append((identity, epoch))
                    self._acl_cleanup_details[identity] = (detail, epoch, now + 1.0)
        if not entries:
            return
        lock = await self.acquire_scope_lifecycle_lock(key)
        try:
            for identity, epoch in entries:
                with self._shared_lock:
                    entry = self._acl_cleanup_details.get(identity)
                    if identity not in self._pending_deletions or entry is None or entry[1] != epoch:
                        continue
                    if self._bulk_deletions or self._policy_updates or self._scope_releases.get(key):
                        continue
                _, sandbox_id = identity
                try:
                    completed = await asyncio.to_thread(self._get_client().acl_cleanup_completed, sandbox_id, epoch)
                except httpx.HTTPError:
                    continue
                if not completed:
                    continue
                await self.delete_cached_sandboxes(
                    shared_key=key, sandbox_id=sandbox_id, service_stopped=True,
                    reason="background_acl_cleanup_completed", raise_on_error=True,
                )
                base_url, _, isolation_key = key.partition("|")
                if isolation_key:
                    providers = await SandboxGateway.get_instance().invalidate_sandbox_cache(
                        "jiuwenbox", base_url, isolation_key=isolation_key,
                    )
                    for provider in providers:
                        provider.invalidate_cached_sandbox()
                self.invalidate_cached_sandbox()
        finally:
            lock.release()

    async def prepare_for_execution(self) -> None:
        """Prepare an instance without dispatching a tool; retry only known startup failures."""
        self._assert_policy_ready()
        with self._shared_lock:
            key = self._shared_scope_key()
            failure = self._creation_failures.get(key)
            if failure and isinstance(
                failure[1], (JiuwenBoxUnavailableError, httpx.ConnectError, httpx.ConnectTimeout),
            ):
                self._creation_failures.pop(key, None)
        sandbox_id = await self._acquire_sandbox_id()
        if not await asyncio.to_thread(self._get_client().sandbox_ready, sandbox_id):
            await self._recreate_sandbox_after_loss(stale_sandbox_id=sandbox_id)

    def _assert_policy_ready(self) -> None:
        with self._shared_lock:
            # A failed policy apply can retain both barriers. Report the actionable
            # deletion state instead of hiding it behind a generic policy wait.
            self._assert_not_deleting_locked(self._shared_scope_key())
            if self._policy_updates or self._launcher_extra_params().get("_policy_apply_pending"):
                raise _SandboxLifecyclePendingError("jiuwenbox policy update is pending")
            if self._scope_releases.get(self._shared_scope_key()):
                raise _SandboxLifecyclePendingError("jiuwenbox scope release is pending")

    @classmethod
    def _assert_not_deleting(cls, shared_key: str) -> None:
        with cls._shared_lock:
            cls._assert_not_deleting_locked(shared_key)

    @classmethod
    def _assert_not_deleting_locked(cls, shared_key: str) -> None:
        if cls._scope_releases.get(shared_key):
            raise _SandboxLifecyclePendingError("jiuwenbox scope release is pending")
        if cls._bulk_deletions:
            raise _SandboxDeletionError(
                StatusCode.SYS_OPERATION_SANDBOX_PROVIDER_ERROR, operation="acquire",
                error_msg="[SANDBOX_DELETION_PENDING] jiuwenbox sandbox bulk deletion is pending; "
                "operation was not executed; wait for cleanup to finish",
            )
        pending = [sid for key, sid in cls._pending_deletions if key == shared_key]
        if pending:
            failed = False
            for sid in pending:
                task = cls._delete_tasks.get((shared_key, sid))
                if task is None or task.done():
                    failed = True
                    break
            code = "SANDBOX_DELETION_FAILED" if failed else "SANDBOX_DELETION_PENDING"
            recovery = "retry sandbox.restart" if failed else "wait for cleanup to finish"
            diagnostics = next((cls._acl_cleanup_details[(shared_key, sid)][0] for sid in pending
                                if (shared_key, sid) in cls._acl_cleanup_details), None)
            raise _SandboxDeletionError(
                StatusCode.SYS_OPERATION_SANDBOX_PROVIDER_ERROR, operation="acquire",
                error_msg=f"[{code}] jiuwenbox sandbox deletion is pending: {', '.join(pending)}; "
                f"operation was not executed; {recovery}" + (f"; {diagnostics}" if diagnostics else ""),
                details={"shared_key": shared_key, "sandbox_ids": pending, "deletion_code": code},
            )

    @classmethod
    def ensure_not_deleting(cls, shared_key: str) -> None:
        """Raise when a delete for this shared key has not finished."""
        cls._assert_not_deleting(shared_key)

    @classmethod
    def deletion_pending_for_base_url(cls, base_url: str) -> bool:
        """Return whether any sandbox under base_url still has a pending delete."""
        prefix = base_url.rstrip("/")
        with cls._shared_lock:
            return any(key.split("|", 1)[0] == prefix for key, _ in cls._pending_deletions)

    @classmethod
    async def retire_service(cls, base_url: str) -> list[str]:
        """Converge cached state after the host confirms the owned service exited."""
        base_url = base_url.rstrip("/")
        if not base_url:
            raise ValueError("retired service base_url must be non-empty")
        await cls._invalidate_gateway_cache(base_url)
        while True:
            with cls._shared_lock:
                tasks = [task for (key, _), task in cls._delete_tasks.items() if key.split("|", 1)[0] == base_url]
            if not tasks:
                break
            # A DELETE already in flight may fail when its service exits. Let its
            # worker finish before completing the same identity locally. Resnapshot
            # after each join to include teardowns registered while we were awaiting.
            await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)
        deleted = await cls.delete_cached_sandboxes(
            base_url=base_url, service_stopped=True, reason="service_stopped", raise_on_error=True,
        )
        # Invalidate in-flight creation tickets and failures, including scopes that
        # never published a sandbox ID. Pending deletion hooks have completed above.
        cls.clear_shared_sandbox(base_url)
        with cls._shared_lock:
            for key in list(cls._lifecycle_hooks):
                if key.split("|", 1)[0] == base_url:
                    cls._lifecycle_hooks.pop(key, None)
        with cls._idle_timeout_cache_lock:
            cls._idle_timeout_cache.pop(base_url, None)
        # Old tool requests can resolve a provider while deletion hooks await.
        await cls._invalidate_gateway_cache(base_url)
        return deleted

    @staticmethod
    async def _invalidate_gateway_cache(base_url: Optional[str] = None) -> None:
        providers = await SandboxGateway.get_instance().invalidate_sandbox_cache("jiuwenbox", base_url)
        for provider in providers:
            # These IDs were derived from the shared lifecycle, not new explicit
            # bindings. Retained cards must not resurrect them after eviction.
            provider.invalidate_cached_sandbox()

    def invalidate_cached_sandbox(self) -> None:
        """Forget the sandbox ID derived from this provider's shared lifecycle."""
        self._sandbox_id = None
        self._launcher_extra_params().pop("sandbox_id", None)

    @classmethod
    async def recreate_sandbox(
        cls, base_url: str, *, shared_key: Optional[str], policy: dict | None, policy_mode: str | None,
        timeout_seconds: float, preserve_files_upload: Any, extra_stale_sandbox_ids: Sequence[str] | None,
        lifecycle_hook: Optional[Callable[[str, dict], None]], reason: str,
    ) -> str:
        """Track recreation until its worker finishes, even if the caller cancels."""
        base_key = build_jiuwenbox_shared_scope_key(base_url)
        if not isinstance(shared_key, str) or not shared_key:
            raise ValueError("shared_key is required for recreation; use build_jiuwenbox_shared_scope_key")
        if shared_key != base_key and (
            not shared_key.startswith(base_key + "|") or shared_key == base_key + "|"
        ):
            raise ValueError("shared_key must match the recreation base_url")
        with cls._shared_lock:
            if cls._policy_updates and reason != "policy_changed":
                raise _SandboxLifecyclePendingError("jiuwenbox policy update is pending")
            cls._assert_not_deleting_locked(shared_key)
            task = asyncio.create_task(cls._recreate_serialized(
                base_url, shared_key=shared_key, policy=policy, policy_mode=policy_mode,
                timeout_seconds=timeout_seconds, preserve_files_upload=preserve_files_upload,
                extra_stale_sandbox_ids=extra_stale_sandbox_ids, lifecycle_hook=lifecycle_hook, reason=reason,
            ))
            cls._inflight_recreations.add(task)

        def finished(done: asyncio.Task[str]) -> None:
            with cls._shared_lock:
                cls._inflight_recreations.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        # Cancelling the caller cannot cancel a worker thread already creating a
        # remote sandbox. Keep its full publication/cleanup visible to bulk delete.
        return await asyncio.shield(task)

    @classmethod
    async def _recreate_serialized(
        cls, base_url: str, *, shared_key: str, policy: dict | None, policy_mode: str | None,
        timeout_seconds: float, preserve_files_upload: Any, extra_stale_sandbox_ids: Sequence[str] | None,
        lifecycle_hook: Optional[Callable[[str, dict], None]], reason: str,
    ) -> str:
        lock = await cls.acquire_scope_lifecycle_lock(shared_key)
        # The caller shields this whole task, including lock acquisition, so a
        # cancelled caller cannot abandon an acquired scope lock.
        try:
            return await _force_recreate_jiuwenbox_sandbox(
                base_url, shared_key=shared_key, policy=policy, policy_mode=policy_mode,
                timeout_seconds=timeout_seconds, preserve_files_upload=preserve_files_upload,
                extra_stale_sandbox_ids=extra_stale_sandbox_ids, lifecycle_hook=lifecycle_hook, reason=reason,
            )
        finally:
            lock.release()

    @classmethod
    async def delete_all_sandboxes(cls, **kwargs) -> list[str]:
        """Gate new acquisitions, drain lazy creation, then delete its results."""
        with cls._shared_lock:
            cls._bulk_deletions += 1
            creation_locks = list(cls._creation_locks.values())
            recreations = list(cls._inflight_recreations)

        def drain_creations() -> None:
            for lock in creation_locks:
                with lock:
                    pass

        try:
            # Existing creators publish their ID while holding these locks.
            # Queued/new creators observe the gate before sending HTTP.
            await asyncio.gather(*(asyncio.shield(task) for task in recreations), return_exceptions=True)
            await asyncio.to_thread(drain_creations)
            return await cls.delete_cached_sandboxes(delete_all=True, **kwargs)
        finally:
            try:
                await cls._invalidate_gateway_cache()
            finally:
                with cls._shared_lock:
                    cls._bulk_deletions -= 1

    @classmethod
    @asynccontextmanager
    async def policy_update(cls) -> AsyncIterator[None]:
        """Block tool-side creation while the host replaces policy and ACLs."""
        with cls._shared_lock:
            cls._policy_updates += 1
            recreations = list(cls._inflight_recreations)
            locks = list(cls._scope_lifecycle_locks.values())
        try:
            await asyncio.gather(*(asyncio.shield(task) for task in recreations), return_exceptions=True)
            for lock in locks:
                while not lock.acquire(blocking=False):
                    await asyncio.sleep(0.01)
                lock.release()
            yield
        finally:
            with cls._shared_lock:
                cls._policy_updates -= 1

    @classmethod
    async def live_scopes(cls) -> set[str]:
        """Intersect process-owned IDs with remote inventory; keep failed deletes retryable.

        Call inside policy_update so a creator cannot escape the snapshot.
        An unavailable inventory conservatively retains known scopes, allowing
        the host to recover a stopped owned service instead of losing its owners.
        """
        with cls._shared_lock:
            cached = dict(cls._shared_sandbox_ids)
            live = {key for key, _ in cls._pending_deletions}
        for base_url in {key.split("|", 1)[0] for key in cached}:
            def inventory(url=base_url) -> set[str]:
                with _JiuwenBoxClient(base_url=url, timeout_seconds=5.0) as client:
                    return client.live_sandbox_ids()
            try:
                ids = await asyncio.to_thread(inventory)
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("[jiuwenbox] inventory unavailable; retaining known scopes: %s: %s", base_url, exc)
                ids = set(cached.values())
            live.update(key for key, sid in cached.items() if key.split("|", 1)[0] == base_url and sid in ids)
        return live

    @classmethod
    async def release_scope(cls, base_url: str, isolation_key: str) -> list[str]:
        """Drain creation and strictly delete the final holder's scope."""
        shared_key = build_jiuwenbox_shared_scope_key(base_url, isolation_key)
        with cls._shared_lock:
            task = cls._scope_releases.get(shared_key)
            if task is None:
                task = asyncio.create_task(cls._finish_scope_release(base_url, isolation_key, shared_key))
                cls._scope_releases[shared_key] = task
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    @classmethod
    async def _finish_scope_release(cls, base_url: str, isolation_key: str, shared_key: str) -> list[str]:
        try:
            # Drain already admitted creators. The registered release task
            # blocks fresh acquisitions without holding this lock over DELETE.
            lock = await cls.acquire_scope_lifecycle_lock(shared_key)
            lock.release()
            deleted = await cls.delete_cached_sandboxes(
                shared_key=shared_key, reason="session_released", raise_on_error=True,
            )
            providers = await SandboxGateway.get_instance().invalidate_sandbox_cache(
                "jiuwenbox", base_url, isolation_key=isolation_key,
            )
            for provider in providers:
                provider.invalidate_cached_sandbox()
            cls.clear_shared_sandbox_for_key(shared_key)
            cls.pop_lifecycle_hook(shared_key)
            return deleted
        finally:
            with cls._shared_lock:
                cls._scope_releases.pop(shared_key, None)

    @classmethod
    async def delete_cached_sandboxes(
        cls,
        *,
        sandbox_id: Optional[str] = None,
        shared_key: Optional[str] = None,
        delete_all: bool = False,
        reason: str = "teardown",
        timeout_seconds: float = 30.0,
        raise_on_error: bool = False,
        base_url: Optional[str] = None,
        service_stopped: bool = False,
    ) -> list[str]:
        """Delete cached sandboxes. See ``delete_jiuwenbox_sandbox`` for the public contract."""
        with cls._shared_lock:
            candidates = dict.fromkeys(cls._shared_sandbox_ids.items())
            candidates.update(dict.fromkeys(cls._pending_deletions))
            if shared_key and sandbox_id:
                candidates[(shared_key, sandbox_id)] = None
            entries = []
            for key, sid in candidates:
                matches = delete_all or (base_url and key.split("|", 1)[0] == base_url.rstrip("/")) or (
                    shared_key and key == shared_key and (not sandbox_id or sid == sandbox_id)
                ) or (not shared_key and sandbox_id and sid == sandbox_id)
                if not matches:
                    continue
                if (key, sid) in cls._pending_deletions:
                    hook = cls._pending_deletions[(key, sid)][1]
                elif cls._shared_sandbox_ids.get(key) == sid:
                    hook = cls._lifecycle_hooks.get(key)
                else:
                    hook = None
                entries.append((key, sid, hook))

        deleted: list[str] = []
        failures: list[tuple[Exception, Optional[BaseException]]] = []
        for entry_key, entry_id, hook in entries:
            identity = (entry_key, entry_id)
            if service_stopped:
                # Other scopes may enqueue teardown while this batch awaits an
                # earlier entry. Drain this identity, then use the stopped-service
                # semantics instead of reusing a task that still performs HTTP.
                while True:
                    with cls._shared_lock:
                        task = cls._delete_tasks.get(identity)
                    if task is None:
                        break
                    await asyncio.gather(asyncio.shield(task), return_exceptions=True)
            with cls._shared_lock:
                if service_stopped:
                    pending = cls._pending_deletions.get(identity)
                    if pending is None and cls._shared_sandbox_ids.get(entry_key) != entry_id:
                        # The joined teardown already completed this identity;
                        # do not repeat its hooks or remove a newer cached ID.
                        deleted.append(entry_id)
                        continue
                    if pending is not None:
                        hook = pending[1]
                task = cls._delete_tasks.get(identity)
                if task is None:
                    cls._pending_deletions.setdefault(identity, (False, hook))
                    task = asyncio.create_task(cls._finish_cached_delete(
                        entry_key, entry_id, hook, reason, timeout_seconds, service_stopped,
                    ))
                    cls._delete_tasks[identity] = task
                    task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            try:
                await asyncio.shield(task)
            except _DeleteTransportError as exc:
                logger.warning(
                    "[jiuwenbox] cleanup failed shared_key=%s sandbox_id=%s reason=%s: %s",
                    entry_key, entry_id, reason, exc,
                )
                if raise_on_error:
                    failures.append((
                        RuntimeError(f"could not delete sandbox {entry_id}: {exc}"), exc.__cause__,
                    ))
                continue
            except Exception as exc:
                # Hooks remain strict, but one failed scope must not prevent
                # cleanup of the other entries in an explicit bulk operation.
                failures.append((exc, exc.__cause__))
                continue
            deleted.append(entry_id)
        if failures:
            error, cause = failures[0]
            if len(failures) > 1:
                error.add_note(
                    f"Sandbox cleanup failed for {len(failures)} entries; all matching entries were attempted."
                )
            raise error from cause
        return deleted

    @classmethod
    async def _finish_cached_delete(
        cls,
        shared_key: str,
        sandbox_id: str,
        hook: Optional[Callable[[str, dict], None]],
        reason: str,
        timeout_seconds: float,
        service_stopped: bool = False,
    ) -> None:
        identity = (shared_key, sandbox_id)
        logger.info(
            "[jiuwenbox] cleanup started shared_key=%s sandbox_id=%s reason=%s service_stopped=%s",
            shared_key, sandbox_id, reason, service_stopped,
        )
        try:
            with cls._shared_lock:
                before_called, _ = cls._pending_deletions[identity]
            if not before_called:
                try:
                    _invoke_lifecycle_hook(hook, "before_delete", {"reason": reason, "sandbox_id": sandbox_id})
                except Exception:
                    # No DELETE was sent; the existing sandbox is still usable.
                    with cls._shared_lock:
                        cls._pending_deletions.pop(identity, None)
                    raise
                with cls._shared_lock:
                    cls._pending_deletions[identity] = (True, hook)
            if not service_stopped:
                # Keep ownership and pending state across all attempts. Concurrent
                # callers join this task; no replacement can bypass revocation.
                for attempt in range(1, _SANDBOX_DELETE_MAX_ATTEMPTS + 1):
                    try:
                        with _JiuwenBoxClient(
                            base_url=shared_key.split("|", 1)[0], timeout_seconds=timeout_seconds,
                        ) as client:
                            await asyncio.to_thread(client.delete_sandbox, sandbox_id)
                        break
                    except Exception as exc:
                        receipt = _acl_cleanup_receipt(exc)
                        deferred_id, epoch = _deferred_acl_cleanup(exc, receipt)
                        if receipt is not None:
                            with cls._shared_lock:
                                cls._acl_cleanup_details[identity] = (
                                    str(exc), epoch if deferred_id == sandbox_id else None, time.monotonic() + 1.0,
                                )
                                if deferred_id == sandbox_id and cls._shared_sandbox_ids.get(shared_key) == sandbox_id:
                                    cls._shared_sandbox_ids.pop(shared_key, None)
                        retry_denied = receipt is not None and receipt.get("retryable") is False
                        if attempt == _SANDBOX_DELETE_MAX_ATTEMPTS or deferred_id == sandbox_id or retry_denied:
                            raise _DeleteTransportError(
                                f"cleanup failed after {attempt} attempts; replacement creation blocked; "
                                f"last error: {type(exc).__name__}: {exc}"
                            ) from exc
                        logger.warning(
                            "[jiuwenbox] cleanup shared_key=%s sandbox_id=%s reason=%s "
                            "attempt=%d/%d failed; retrying in %.1fs: %s: %s",
                            shared_key, sandbox_id, reason, attempt,
                            _SANDBOX_DELETE_MAX_ATTEMPTS,
                            _SANDBOX_DELETE_RETRY_SLEEP_SECONDS, type(exc).__name__, exc,
                        )
                        await asyncio.sleep(_SANDBOX_DELETE_RETRY_SLEEP_SECONDS)
            with cls._shared_lock:
                cls._pending_deletions.pop(identity, None)
                acl_failure = cls._acl_cleanup_details.pop(identity, None)
                current = cls._shared_sandbox_ids.get(shared_key)
                if current == sandbox_id or (current is None and acl_failure is not None):
                    cls._shared_sandbox_ids.pop(shared_key, None)
                    cls._lifecycle_hooks.pop(shared_key, None)
                    cls._creation_failures.pop(shared_key, None)
                    cls._creation_locks.pop(shared_key, None)
            logger.info("[jiuwenbox] delete_jiuwenbox_sandbox: deleted sandbox %s", sandbox_id)
            _invoke_lifecycle_hook(hook, "after_delete", {"reason": reason, "sandbox_id": sandbox_id})
        finally:
            with cls._shared_lock:
                cls._delete_tasks.pop(identity, None)

    @classmethod
    def _get_recreate_lock(cls) -> asyncio.Lock:
        """Return lazy-init class-level asyncio.Lock guarded by threading.Lock."""
        if cls._recreate_lock is None:
            with cls._recreate_lock_init:
                if cls._recreate_lock is None:
                    cls._recreate_lock = asyncio.Lock()
        return cls._recreate_lock

    async def _execute_with_sandbox_retry(self, op: Callable[[str], _T]) -> _T:
        """Run op with auto sandbox recreate on sandbox-not-found 404."""
        max_retries = _resolve_recreate_retries()
        last_exc: Optional[httpx.HTTPStatusError] = None
        stale_sandbox_id = await self._acquire_sandbox_id()
        for attempt in range(max_retries + 1):
            if attempt == 0:
                sandbox_id = stale_sandbox_id
            else:
                await asyncio.sleep(_SANDBOX_RECREATE_RETRY_SLEEP_SECONDS)
                logger.info(
                    "[jiuwenbox] sandbox-not-found auto-recreate attempt %d/%d (stale=%s)",
                    attempt, max_retries, stale_sandbox_id,
                )
                try:
                    sandbox_id = await self._recreate_sandbox_after_loss(
                        stale_sandbox_id=stale_sandbox_id,
                    )
                except _SandboxLifecyclePendingError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # Recreate failed; retry after sleep.
                    logger.warning(
                        "[jiuwenbox] sandbox recreate failed (attempt %d/%d): %s",
                        attempt, max_retries, exc,
                    )
                    continue
            try:
                return await asyncio.to_thread(op, sandbox_id)
            except httpx.HTTPStatusError as exc:
                if not _is_sandbox_not_found_error(exc):
                    raise
                last_exc = exc
                # Track current id as stale for the next force_recreate.
                stale_sandbox_id = sandbox_id
                logger.warning(
                    "[jiuwenbox] sandbox %s not found (attempt %d/%d)",
                    sandbox_id, attempt, max_retries,
                )
        raise last_exc

    async def _recreate_sandbox_after_loss(self, *, stale_sandbox_id: str) -> str:
        """Recreate sandbox under lock; double-check launcher/cache before creating."""
        base_url = _endpoint_value(self.endpoint, self.config, "base_url")
        if not base_url:
            raise ValueError("jiuwenbox provider requires endpoint.base_url")
        create_options = self._sandbox_create_options_from_launcher_extra_params()
        extra_params = self._launcher_extra_params()
        preserve_files_upload = (
            extra_params.get("preserve_files_upload") if isinstance(extra_params, dict) else None
        )

        async with self._get_recreate_lock():
            self._assert_policy_ready()
            # Double-check launcher.extra_params
            current = self._sandbox_id_from_launcher_extra_params()
            shared_key = self._shared_scope_key()
            # Double-check shared cache
            with self._shared_lock:
                cached = self._shared_sandbox_ids.get(shared_key)
            for candidate in (current, cached):
                if candidate and candidate != stale_sandbox_id:
                    self._sandbox_id = candidate
                    return candidate

            new_id = await force_recreate_jiuwenbox_sandbox(
                base_url,
                shared_key=shared_key,
                **create_options,
                timeout_seconds=float(self._timeout_seconds),
                preserve_files_upload=preserve_files_upload,
                extra_stale_sandbox_ids=[stale_sandbox_id],
                lifecycle_hook=self._lifecycle_hook(),
                reason="sandbox_lost",
            )
            # Sync local _sandbox_id after force_recreate.
            self._sandbox_id = new_id
            self._launcher_extra_params(create=True)["sandbox_id"] = new_id
            return new_id

    async def _run_exec_pipeline(
        self,
        *,
        sandbox_op: Callable[[str], dict[str, Any]],
        local_op: Callable[[], Awaitable[dict[str, Any]]],
        fallback_on_failure: bool,
        async_sandbox_op: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    ) -> Tuple[dict[str, Any], Optional[str]]:
        """Run sandbox exec through the a→b→c→d pipeline.

        Returns ``(result_dict, error_message)``. ``error_message`` is set only
        when the pipeline failed and local fallback was not used.
        """
        max_retries = _resolve_recreate_retries()
        stale_sandbox_id = await self._acquire_sandbox_id()
        last_error: Optional[str] = None

        for attempt in range(max_retries + 1):
            if attempt == 0:
                sandbox_id = stale_sandbox_id
            else:
                await asyncio.sleep(_SANDBOX_RECREATE_RETRY_SLEEP_SECONDS)
                logger.info(
                    "[jiuwenbox] sandbox-not-found auto-recreate attempt %d/%d (stale=%s)",
                    attempt,
                    max_retries,
                    stale_sandbox_id,
                )
                try:
                    sandbox_id = await self._recreate_sandbox_after_loss(
                        stale_sandbox_id=stale_sandbox_id,
                    )
                except (_SandboxLifecyclePendingError, JiuwenBoxAuthenticationError):
                    raise
                except Exception as exc:
                    if _authentication_failure(exc):
                        raise
                    last_error = str(exc)
                    logger.warning(
                        "[jiuwenbox] sandbox recreate failed (attempt %d/%d): %s",
                        attempt,
                        max_retries,
                        exc,
                    )
                    continue

            try:
                result = (
                    await async_sandbox_op(sandbox_id) if async_sandbox_op is not None
                    else await asyncio.to_thread(sandbox_op, sandbox_id)
                )
                if _is_sandbox_exec_delivered(result, sandbox_id=sandbox_id):
                    return result, None
                last_error = str(result.get("stderr") or "sandbox exec not delivered")
                logger.warning(
                    "[jiuwenbox] sandbox %s daemon IPC unavailable (attempt %d/%d)",
                    sandbox_id,
                    attempt,
                    max_retries,
                )
                break
            except httpx.HTTPStatusError as exc:
                if _authentication_failure(exc):
                    raise
                if _is_sandbox_not_found_error(exc):
                    last_error = str(exc)
                    stale_sandbox_id = sandbox_id
                    logger.warning(
                        "[jiuwenbox] sandbox %s not found (attempt %d/%d)",
                        sandbox_id,
                        attempt,
                        max_retries,
                    )
                    continue
                last_error = str(exc)
                break
            except JiuwenBoxAuthenticationError:
                raise
            except Exception as exc:
                last_error = str(exc)
                break

        if fallback_on_failure:
            # Policy replacement may have started while the request was in flight.
            # A captured fallback setting must not bypass the lifecycle barrier.
            self._assert_policy_ready()
            logger.info(
                "[jiuwenbox] sandbox pipeline failed (%s), falling back to local exec",
                last_error,
            )
            local_result = await local_op()
            return local_result, None
        return {}, last_error or "sandbox exec failed"


def clear_jiuwenbox_shared_sandbox(base_url: str) -> list[str]:
    """Clear in-process sandbox cache for base_url.

    Returns:
        Removed sandbox_id list (deduplicated).
    """
    return _JiuwenBoxProviderMixin.clear_shared_sandbox(base_url)


def build_jiuwenbox_shared_scope_key(base_url: str, isolation_key: Optional[str] = None) -> str:
    """Build the provider key; omit the suffix for a provider without isolation."""
    base_key = base_url.rstrip("/")
    return f"{base_key}|{isolation_key}" if isinstance(isolation_key, str) and isolation_key else base_key


def jiuwenbox_policy_update() -> AbstractAsyncContextManager[None]:
    """Host policy-update barrier; ordinary tool acquisitions fail closed until exit."""
    return _JiuwenBoxProviderMixin.policy_update()


async def get_live_jiuwenbox_scopes() -> set[str]:
    """Return owned live/retry scopes, inside ``jiuwenbox_policy_update``."""
    return await _JiuwenBoxProviderMixin.live_scopes()


async def release_jiuwenbox_scope(base_url: str, isolation_key: str) -> list[str]:
    """Bound the caller's wait while the scope release completes in the background."""
    if not base_url or not isolation_key:
        raise ValueError("base_url and isolation_key are required for scope release")

    deadline = asyncio.timeout(_SCOPE_RELEASE_TIMEOUT_SECONDS)
    try:
        async with deadline:
            return await _JiuwenBoxProviderMixin.release_scope(base_url, isolation_key)
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        raise TimeoutError(
            f"JiuwenBox scope {isolation_key} release timed out after {_SCOPE_RELEASE_TIMEOUT_SECONDS:g}s"
        ) from exc


async def retire_jiuwenbox_service(base_url: str) -> list[str]:
    """Converge local state after the host confirms its owned service has exited.

    The host must also finish child-process teardown before calling this function,
    and must await it before starting replacement sandboxes. Connection failures
    or a changed URL alone are not evidence of service exit. No DELETE is sent to
    the retired endpoint; captured delete hooks still run with their usual strict
    semantics. Other service URLs are untouched.

    Call on the event loop that owns the provider's in-flight deletion tasks.
    """
    return await _JiuwenBoxProviderMixin.retire_service(base_url)


def _iter_host_files_for_upload(
    upload_entries: Any,
) -> List[Tuple[str, str]]:
    """Expand preserve_files_upload into (host_path, sandbox_path) pairs."""
    pairs: list[tuple[str, str]] = []
    if not isinstance(upload_entries, list):
        return pairs

    for entry in upload_entries:
        if not isinstance(entry, dict):
            continue
        host_path = str(entry.get("host_path") or "").strip()
        sandbox_path = str(entry.get("sandbox_path") or "").strip()
        kind = str(entry.get("kind") or "").strip().lower()
        if not host_path or not sandbox_path:
            continue
        host_root = Path(host_path)
        if kind == "directory" or host_root.is_dir():
            if not host_root.is_dir():
                continue
            sandbox_root = PurePosixPath(sandbox_path)
            for sub in host_root.rglob("*"):
                try:
                    if not sub.is_file():
                        continue
                except OSError:
                    continue
                try:
                    rel = sub.relative_to(host_root)
                except ValueError:
                    continue
                sub_sandbox_path = str(sandbox_root.joinpath(rel.as_posix()))
                pairs.append((str(sub), sub_sandbox_path))
        else:
            if host_root.is_file():
                pairs.append((str(host_root), sandbox_path))
    return pairs


async def _upload_preserve_files(
    client: "_JiuwenBoxClient",
    sandbox_id: str,
    upload_entries: Any,
) -> int:
    """Upload preserve_files entries to sandbox; return count of successful uploads."""
    pairs = _iter_host_files_for_upload(upload_entries)
    if not pairs:
        return 0

    uploaded = 0
    for host_path, sandbox_path in pairs:
        try:
            content = await asyncio.to_thread(Path(host_path).read_bytes)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[jiuwenbox] preserve_files read host file failed (%s): %s",
                host_path,
                exc,
            )
            continue
        try:
            await asyncio.to_thread(
                client.upload_bytes, sandbox_id, sandbox_path, content
            )
            uploaded += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[jiuwenbox] preserve_files upload failed (%s -> %s): %s",
                host_path,
                sandbox_path,
                exc,
            )
    logger.info(
        "[jiuwenbox] preserve_files uploaded %d/%d files to sandbox=%s",
        uploaded,
        len(pairs),
        sandbox_id,
    )
    return uploaded


def _upload_preserve_files_sync(
    client: "_JiuwenBoxClient",
    sandbox_id: str,
    upload_entries: Any,
) -> int:
    """Sync variant of _upload_preserve_files."""
    pairs = _iter_host_files_for_upload(upload_entries)
    if not pairs:
        return 0
    uploaded = 0
    for host_path, sandbox_path in pairs:
        try:
            content = Path(host_path).read_bytes()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[jiuwenbox] preserve_files read host file failed (%s): %s",
                host_path,
                exc,
            )
            continue
        try:
            client.upload_bytes(sandbox_id, sandbox_path, content)
            uploaded += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[jiuwenbox] preserve_files upload failed (%s -> %s): %s",
                host_path,
                sandbox_path,
                exc,
            )
    logger.info(
        "[jiuwenbox] preserve_files uploaded %d/%d files to sandbox=%s",
        uploaded,
        len(pairs),
        sandbox_id,
    )
    return uploaded


def _try_upload_preserve_files(
    client: "_JiuwenBoxClient",
    sandbox_id: str,
    upload_entries: Any,
) -> int:
    """Upload preserve_files via sync or fire-and-forget async depending on event loop."""
    if not upload_entries:
        return 0
    try:
        # Check if current thread has a running event loop
        asyncio.get_running_loop()
        running_in_loop = True
    except RuntimeError:
        running_in_loop = False
    if running_in_loop:
        # Fire-and-forget async upload when already in a loop (e.g. async tests)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                _upload_preserve_files(client, sandbox_id, upload_entries)
            )
            return -1
        except Exception:
            logger.warning("[jiuwenbox] preserve_files upload failed")
    return _upload_preserve_files_sync(client, sandbox_id, upload_entries)


async def force_recreate_jiuwenbox_sandbox(
    base_url: str,
    *,
    shared_key: str | None = None,
    policy: dict | None = None,
    policy_mode: str | None = None,
    timeout_seconds: float = 30.0,
    preserve_files_upload: Any = None,
    extra_stale_sandbox_ids: Sequence[str] | None = None,
    lifecycle_hook: Optional[Callable[[str, dict], None]] = None,
    reason: str = "sandbox_lost",
) -> str:
    """Clear cache and create a new remote sandbox for base_url.

    Used for policy hot-update (/sandbox files allow|deny) and sandbox-lost retry.

    Args:
        base_url: jiuwenbox service base URL.
        shared_key: Required explicit provider cache key (base_url|isolation,
            or base_url for a provider without isolation). None/empty keys are
            rejected before any deletion or creation; only this entry is rebuilt.
        policy / policy_mode: Security policy for the new sandbox.
        timeout_seconds: HTTP client timeout.
        preserve_files_upload: Files/dirs to re-upload in copy mode.
        extra_stale_sandbox_ids: Additional stale IDs to delete before replacement creation.
        lifecycle_hook: Strict lifecycle hook for before/after_recreate events.
        reason: Recreate reason in hook context ("sandbox_lost" or "policy_changed").

    Returns:
        New sandbox_id to write back to launcher_config.extra_params["sandbox_id"].
    """
    return await _JiuwenBoxProviderMixin.recreate_sandbox(
        base_url, shared_key=shared_key, policy=policy, policy_mode=policy_mode,
        timeout_seconds=timeout_seconds, preserve_files_upload=preserve_files_upload,
        extra_stale_sandbox_ids=extra_stale_sandbox_ids, lifecycle_hook=lifecycle_hook, reason=reason,
    )


async def _force_recreate_jiuwenbox_sandbox(
    base_url: str, *, shared_key: str, policy: dict | None, policy_mode: str | None,
    timeout_seconds: float, preserve_files_upload: Any, extra_stale_sandbox_ids: Sequence[str] | None,
    lifecycle_hook: Optional[Callable[[str, dict], None]], reason: str,
) -> str:
    create_options: dict[str, Any] = {}
    if policy is not None:
        create_options["policy"] = policy
    if policy_mode is not None:
        create_options["policy_mode"] = policy_mode

    _JiuwenBoxProviderMixin.ensure_not_deleting(shared_key)
    stale_sandbox_ids = _JiuwenBoxProviderMixin.cached_sandbox_ids(base_url, shared_key)

    if extra_stale_sandbox_ids:
        seen = set(stale_sandbox_ids)
        for extra in extra_stale_sandbox_ids:
            if isinstance(extra, str) and extra and extra not in seen:
                stale_sandbox_ids.append(extra)
                seen.add(extra)

    for old_id in stale_sandbox_ids:
        _invoke_lifecycle_hook(
            lifecycle_hook,
            "before_recreate",
            {"reason": reason, "old_sandbox_id": old_id},
        )

    # Windows instances share account ACLs. Complete old revocation before any
    # replacement grant; create-before-delete can revoke the replacement's ACLs.
    # Failed deletions stay pending and prevent a replacement from being created.
    deleted = await _JiuwenBoxProviderMixin.delete_cached_sandboxes(
        shared_key=shared_key,
        timeout_seconds=timeout_seconds, reason=reason, raise_on_error=True,
    )
    for old_id in stale_sandbox_ids:
        if old_id not in deleted:
            await delete_jiuwenbox_sandbox(
                sandbox_id=old_id, shared_key=shared_key,
                timeout_seconds=timeout_seconds, reason=reason, raise_on_error=True,
            )
    with _JiuwenBoxClient(base_url=base_url, timeout_seconds=timeout_seconds) as client:
        try:
            sandbox_id = await asyncio.to_thread(
                client.create_sandbox, policy=policy, policy_mode=policy_mode,
            )
        except Exception as error:
            if _JiuwenBoxProviderMixin.remember_deferred_create_failure(shared_key, lifecycle_hook, error):
                raise _SandboxLifecyclePendingError(str(error)) from error
            raise
        if preserve_files_upload:
            await _upload_preserve_files(client, sandbox_id, preserve_files_upload)

        _JiuwenBoxProviderMixin.register_shared_sandbox_id(shared_key, sandbox_id)
        _JiuwenBoxProviderMixin.register_lifecycle_hook(shared_key, lifecycle_hook)
        for old_id in stale_sandbox_ids:
            _invoke_lifecycle_hook(
                lifecycle_hook,
                "after_recreate",
                {"reason": reason, "sandbox_id": sandbox_id, "old_sandbox_id": old_id},
            )

    logger.info(
        "[jiuwenbox] force_recreate_jiuwenbox_sandbox: new sandbox_id=%s for %s",
        sandbox_id,
        base_url,
    )
    return sandbox_id


async def delete_jiuwenbox_sandbox(
    *,
    sandbox_id: Optional[str] = None,
    shared_key: Optional[str] = None,
    delete_all: bool = False,
    reason: str = "teardown",
    timeout_seconds: float = 30.0,
    raise_on_error: bool = False,
) -> list[str]:
    """Delete cached remote jiuwenbox sandbox(es) on sysoperation teardown.

    By default only the sandbox matching ``shared_key`` or ``sandbox_id`` is
    removed. Pass ``delete_all=True`` to delete all cached and pending entries
    (intended for explicit bulk cleanup, not per-agent gateway release).

    Args:
        sandbox_id: Explicit remote id to delete; otherwise resolve from the cache.
        shared_key: Scoped cache key (``base_url|isolation_key``).
        delete_all: Drain in-flight creations and delete all cached/pending
            sandboxes in this process, invalidating their Gateway caches.
        reason: Passed to delete hook context; default "teardown".
        timeout_seconds: HTTP client timeout.
        raise_on_error: Attempt all matching entries, then propagate the first
            remote deletion failure for explicit restart. Hook failures remain
            strict regardless of this flag and are also raised after traversal.

    Returns:
        sandbox_ids successfully deleted, in order.
    """
    delete = (_JiuwenBoxProviderMixin.delete_all_sandboxes if delete_all
              else _JiuwenBoxProviderMixin.delete_cached_sandboxes)
    return await delete(
        sandbox_id=sandbox_id,
        shared_key=shared_key,
        reason=reason,
        timeout_seconds=timeout_seconds,
        raise_on_error=raise_on_error,
    )


def _decode_subprocess_stream(value: Any) -> str:
    """Normalize subprocess stdout/stderr bytes or None to str."""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value or ""


async def _run_local_subprocess(
    argv: list[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[int] = None,
    stdin: Optional[str] = None,
) -> dict[str, Any]:
    """Run argv locally; return dict matching jiuwenbox exec shape."""
    def _run() -> dict[str, Any]:
        merged_env = None
        if env is not None:
            merged_env = dict(os.environ)
            merged_env.update({str(k): str(v) for k, v in env.items()})
        try:
            completed = subprocess.run(
                argv,
                cwd=cwd,
                env=merged_env,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout if (timeout and timeout > 0) else None,
                check=False,
            )
            return {
                "stdout": completed.stdout or "",
                "stderr": completed.stderr or "",
                "exit_code": int(completed.returncode),
                "local": True,
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "stdout": _decode_subprocess_stream(exc.stdout),
                "stderr": _decode_subprocess_stream(exc.stderr)
                + f"\n[local timeout after {timeout}s]",
                "exit_code": 124,
                "local": True,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "stdout": "",
                "stderr": f"local subprocess error: {exc}",
                "exit_code": 1,
                "local": True,
            }

    return await asyncio.to_thread(_run)


def _read_excluded_commands(extra: Any) -> list[str] | None:
    """Read excluded_commands from launcher extra_params; None if unset."""
    if not isinstance(extra, dict):
        return None
    raw = extra.get("excluded_commands")
    if isinstance(raw, list):
        return raw
    return None


def _read_excluded_code(extra: Any) -> list[str] | None:
    """Read excluded_code from launcher extra_params; None if unset.

    代码首行预路由与 shell 预路由使用独立的键：``excluded_commands`` 同时作用
    于代码首行时，模型可写一行命中模式的首行（如 ``# /dws x``）让**整段代码**
    以宿主身份本地执行，等于任意代码执行。代码预路由必须由宿主显式配置
    ``excluded_code`` 才启用，默认关闭。
    """
    if not isinstance(extra, dict):
        return None
    raw = extra.get("excluded_code")
    if isinstance(raw, list):
        return raw
    return None


def _command_matches_exclude(command: str, patterns: list[str] | None) -> bool:
    """Return True if command matches any fnmatch exclude pattern.

    只允许首词锚定模式（不以 ``*`` 开头）参与整串匹配：中间锚定的
    ``*/name *`` 会匹配参数位文本（如 ``echo a/dws ; evil``），命中的命令
    被原样预路由到宿主执行，分号后的 payload 逃逸沙箱。
    """
    if not command or not patterns:
        return False
    stripped = command.strip()
    if not stripped:
        return False
    try:
        first_token = shlex.split(stripped, posix=True)[0]
    except ValueError:
        first_token = stripped.split()[0] if stripped.split() else stripped
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern:
            continue
        if pattern.startswith("*"):
            _warn_wildcard_pattern_skipped(pattern)
            continue
        if fnmatch.fnmatchcase(stripped, pattern):
            return True
        if fnmatch.fnmatchcase(first_token, pattern):
            return True
    return False


_WILDCARD_PATTERNS_WARNED: set[str] = set()


def _warn_wildcard_pattern_skipped(pattern: str) -> None:
    """中间锚定的 ``*`` 模式被忽略时告警一次：宿主可能误以为它在生效。"""
    if pattern in _WILDCARD_PATTERNS_WARNED:
        return
    _WILDCARD_PATTERNS_WARNED.add(pattern)
    logger.warning(
        "[jiuwenbox] excluded pattern %r starts with '*' and is ignored "
        "(middle-anchored patterns match argument text and cause sandbox escapes); "
        "use a first-word anchored pattern like 'name *' instead",
        pattern,
    )


# 预路由把整条命令原样交给宿主 shell：命中模式之外的部分（``dws ; evil`` 的
# 分号段、重定向目标）也会以宿主身份执行。含分隔符/重定向/命令替换/子表达式
# 的命令不做预路由，留在沙箱内（宿主侧 hook 渲染后的连接器命令走专用通道，
# 不经过预路由，不受此限制）。括号覆盖 bash 子 shell 与 PowerShell ``$()``/
# 裸 ``(...)`` 子表达式；宁可多拦（留沙箱）也不放过。
_PRE_ROUTE_METACHAR_RE = re.compile(r"[|;&<>()\n\r`]|\$\(")


# ---------------------------------------------------------------------------
# fallback_policy（沙箱不可用时的本地回落策略）
# ---------------------------------------------------------------------------

_FALLBACK_POLICIES = {"never", "inline_only", "always"}


def _emit_fallback_audit(**fields: Any) -> None:
    emit_fallback_audit(**fields)


def _read_fallback_policy(extra: Any) -> str:
    """Read fallback_policy from launcher extra_params.

    新键 ``fallback_policy``（``never`` | ``inline_only`` | ``always``）优先；
    非法值告警按 ``inline_only``；未配置时按旧键 ``fallback_on_failure``
    兼容映射（True→``always``，False/缺失→``never``，保持存量语义）。
    """
    if not isinstance(extra, dict):
        return "never"
    raw = str(extra.get("fallback_policy") or "").strip()
    if raw in _FALLBACK_POLICIES:
        return raw
    if raw:
        logger.warning("[jiuwenbox] invalid fallback_policy=%r, using inline_only", raw)
        return "inline_only"
    return "always" if bool(extra.get("fallback_on_failure", False)) else "never"


def _is_inline_shell_command(command: str) -> bool:
    """单行命令视为内联脚本；含换行（多行/heredoc）为非内联。"""
    return "\n" not in (command or "").strip()


def _local_fallback_allowed(policy: str, *, is_inline: bool) -> bool:
    """策略裁决：``always`` 全回落；``inline_only`` 仅内联脚本回落；``never`` 不回落。"""
    return policy == "always" or (policy == "inline_only" and is_inline)


def _read_allow_metachar(extra: Any) -> bool:
    """Read excluded_commands_allow_metachar from launcher extra_params.

    显式 opt-in：命中 exclude 但含 shell 元字符的命令默认不预路由（留在
    沙箱，本地回落同样禁用）。预路由把整条命令原样交给宿主 shell，元字符
    之外的模式 payload 会以宿主身份执行；仅当部署确认 exclude 模式覆盖的
    命令可信、且无 hook 渲染通道时才置 ``true`` 恢复旧的整条预路由行为。
    布尔或字符串 ``true`` 均可。
    """
    if not isinstance(extra, dict):
        return False
    value = extra.get("excluded_commands_allow_metachar")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


def _item_from_payload(item: dict[str, Any]) -> FileSystemItem:
    return FileSystemItem(
        name=item.get("name", ""),
        path=item.get("path", ""),
        size=item.get("size") or 0,
        is_directory=bool(item.get("is_directory", False)),
        modified_time=item.get("modified_time") or "0",
        type=item.get("type"),
    )


@SandboxRegistry.provider("jiuwenbox", "fs")
class JiuwenBoxFSProvider(_JiuwenBoxProviderMixin, BaseFSProvider):
    def __init__(self, endpoint: SandboxEndpoint, config: Optional[SandboxGatewayConfig] = None):
        super().__init__(endpoint, config)
        self._init_jiuwenbox(endpoint, config)

    async def read_file(self, path: str, mode: str = "text", **kwargs) -> ReadFileResult:
        tail = kwargs.pop("tail", None)
        head = kwargs.pop("head", None)
        line_range = kwargs.pop("line_range", None)
        head, tail, line_range = _normalize_read_params(head=head, tail=tail, line_range=line_range)
        validation_error = _validate_read_params(mode=mode, head=head, tail=tail, line_range=line_range)
        if validation_error:
            return _build_fs_error_result("read_file", validation_error, ReadFileResult)
        try:
            raw = await self._execute_with_sandbox_retry(
                lambda sid: self._get_client().download_bytes(sid, path)
            )
            if mode == "bytes":
                content: str | bytes = raw
            else:
                text = raw.decode(kwargs.get("encoding", "utf-8"))
                lines, _ = _select_text_lines(text, head=head, tail=tail, line_range=line_range)
                content = "".join(lines)
            return ReadFileResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=ReadFileData(path=path, content=content, mode=mode or "text"),
            )
        except Exception as exc:
            return _build_fs_error_result("read_file", str(exc), ReadFileResult)

    async def write_file(self, path: str, content: str | bytes, mode: str = "text", **kwargs) -> WriteFileResult:
        append = bool(kwargs.get("append", False))
        prepend_newline = kwargs.get("prepend_newline", True)
        append_newline = kwargs.get("append_newline", False)
        try:
            if mode == "bytes":
                raw = content if isinstance(content, bytes) else bytes(content)
            else:
                text = content.decode("utf-8") if isinstance(content, bytes) else str(content)
                if prepend_newline:
                    text = "\n" + text
                if append_newline:
                    text += "\n"
                raw = text.encode("utf-8")
            if append:
                await self._execute_with_sandbox_retry(
                    lambda sid: self._get_client().append_bytes(sid, path, raw)
                )
            else:
                await self._execute_with_sandbox_retry(
                    lambda sid: self._get_client().upload_bytes(sid, path, raw)
                )
            return WriteFileResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=WriteFileData(path=path, size=len(raw), mode=mode or "text"),
            )
        except Exception as exc:
            return _build_fs_error_result("write_file", str(exc), WriteFileResult)

    async def list_files(
        self,
        path: str,
        *,
        recursive: bool = False,
        max_depth: Optional[int] = None,
        sort_by: str = "name",
        sort_descending: bool = False,
        file_types: Optional[List[str]] = None,
        **kwargs,
    ) -> ListFilesResult:
        try:
            raw_items = await self._execute_with_sandbox_retry(
                lambda sid: self._get_client().list_files(
                    sid,
                    path,
                    recursive=recursive,
                    max_depth=max_depth,
                    include_files=True,
                    include_dirs=False,
                )
            )
            items = [_item_from_payload(item) for item in raw_items]
            if file_types:
                items = [item for item in items if item.type in file_types]
            items = _sort_fs_items(items, sort_by, sort_descending)
            return ListFilesResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=FileSystemData(
                    total_count=len(items),
                    list_items=items,
                    root_path=path,
                    recursive=recursive,
                    max_depth=max_depth,
                ),
            )
        except Exception as exc:
            return _build_fs_error_result("list_files", str(exc), ListFilesResult)

    async def list_directories(
        self,
        path: str,
        *,
        recursive: bool = False,
        max_depth: Optional[int] = None,
        sort_by: str = "name",
        sort_descending: bool = False,
        **kwargs,
    ) -> ListDirsResult:
        try:
            raw_items = await self._execute_with_sandbox_retry(
                lambda sid: self._get_client().list_files(
                    sid,
                    path,
                    recursive=recursive,
                    max_depth=max_depth,
                    include_files=False,
                    include_dirs=True,
                )
            )
            items = _sort_fs_items([_item_from_payload(item) for item in raw_items], sort_by, sort_descending)
            return ListDirsResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=FileSystemData(
                    total_count=len(items),
                    list_items=items,
                    root_path=path,
                    recursive=recursive,
                    max_depth=max_depth,
                ),
            )
        except Exception as exc:
            return _build_fs_error_result("list_directories", str(exc), ListDirsResult)

    async def read_file_stream(
        self,
        path: str,
        *,
        mode: str = "text",
        head: Optional[int] = None,
        tail: Optional[int] = None,
        line_range: Optional[Tuple[int, int]] = None,
        encoding: str = "utf-8",
        chunk_size: int = 8192,
        **kwargs,
    ) -> AsyncIterator[ReadFileStreamResult]:
        head, tail, line_range = _normalize_read_params(head=head, tail=tail, line_range=line_range)
        validation_error = _validate_read_params(mode=mode, head=head, tail=tail, line_range=line_range)
        if validation_error:
            yield _build_fs_error_result("read_file_stream", validation_error, ReadFileStreamResult)
            return

        result = await self.read_file(path, mode=mode, head=head,
                                      tail=tail, line_range=line_range, encoding=encoding)
        if result.code != StatusCode.SUCCESS.code:
            yield ReadFileStreamResult(code=result.code, message=result.message, data=None)
            return
        content = result.data.content
        if mode == "bytes":
            raw = content if isinstance(content, bytes) else str(content).encode(encoding)
            if chunk_size <= 0:
                chunk_size = 8192
            if not raw:
                return
            pieces = [raw[start:start + chunk_size] for start in range(0, len(raw), max(chunk_size, 1))]
            for index, piece in enumerate(pieces):
                yield ReadFileStreamResult(
                    code=StatusCode.SUCCESS.code,
                    message=StatusCode.SUCCESS.errmsg,
                    data=ReadFileChunkData(
                        path=path,
                        chunk_content=piece,
                        mode="bytes",
                        chunk_size=len(piece),
                        chunk_index=index,
                        is_last_chunk=index == len(pieces) - 1,
                    ),
                )
            return

        text = content if isinstance(content, str) else content.decode(encoding)
        selected_lines = text.splitlines(keepends=True)
        emit_empty_chunk = False
        if head is not None and head < 0:
            emit_empty_chunk = True
        if tail is not None and tail < 0:
            emit_empty_chunk = True
        if line_range is not None:
            start, end = line_range
            if start <= 0 or end <= 0 or start > end:
                emit_empty_chunk = True
        if not selected_lines:
            if emit_empty_chunk:
                yield ReadFileStreamResult(
                    code=StatusCode.SUCCESS.code,
                    message=StatusCode.SUCCESS.errmsg,
                    data=ReadFileChunkData(
                        path=path,
                        chunk_content="",
                        mode="text",
                        chunk_size=0,
                        chunk_index=0,
                        is_last_chunk=True,
                    ),
                )
            return

        for index, line in enumerate(selected_lines):
            yield ReadFileStreamResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=ReadFileChunkData(
                    path=path,
                    chunk_content=line,
                    mode="text",
                    chunk_size=len(line.encode(encoding)),
                    chunk_index=index,
                    is_last_chunk=index == len(selected_lines) - 1,
                ),
            )

    async def upload_file(
        self,
        local_path: str,
        target_path: str,
        *,
        overwrite: bool = False,
        create_parent_dirs: bool = True,
        preserve_permissions: bool = True,
        chunk_size: int = 0,
        **kwargs,
    ) -> UploadFileResult:
        try:
            if not overwrite:
                exists = await self._execute_with_sandbox_retry(
                    lambda sid: self._get_client().path_exists(sid, target_path)
                )
                if exists:
                    raise FileExistsError(f"File already exists: {target_path}")
            raw = Path(local_path).read_bytes()
            await self._execute_with_sandbox_retry(
                lambda sid: self._get_client().upload_bytes(sid, target_path, raw)
            )
            return UploadFileResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=UploadFileData(local_path=local_path, target_path=target_path, size=len(raw)),
            )
        except Exception as exc:
            return _build_fs_error_result("upload_file", str(exc), UploadFileResult)

    async def upload_file_stream(
        self,
        local_path: str,
        target_path: str,
        *,
        overwrite: bool = False,
        chunk_size: int = 1048576,
        **kwargs,
    ) -> AsyncIterator[UploadFileStreamResult]:
        result = await self.upload_file(local_path, target_path, overwrite=overwrite)
        if result.code != StatusCode.SUCCESS.code:
            yield UploadFileStreamResult(code=result.code, message=result.message, data=None)
            return
        size = os.path.getsize(local_path)
        yield UploadFileStreamResult(
            code=StatusCode.SUCCESS.code,
            message=StatusCode.SUCCESS.errmsg,
            data=UploadFileChunkData(
                local_path=local_path,
                target_path=target_path,
                chunk_size=size,
                chunk_index=0,
                is_last_chunk=True,
            ),
        )

    async def download_file(
        self,
        source_path: str,
        local_path: str,
        *,
        overwrite: bool = False,
        create_parent_dirs: bool = True,
        preserve_permissions: bool = True,
        chunk_size: int = 0,
        **kwargs,
    ) -> DownloadFileResult:
        try:
            target = Path(local_path)
            if create_parent_dirs:
                target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not overwrite:
                raise FileExistsError(f"File already exists: {local_path}")
            raw = await self._execute_with_sandbox_retry(
                lambda sid: self._get_client().download_bytes(sid, source_path)
            )
            target.write_bytes(raw)
            return DownloadFileResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=DownloadFileData(source_path=source_path, local_path=local_path, size=len(raw)),
            )
        except Exception as exc:
            return _build_fs_error_result("download_file", str(exc), DownloadFileResult)

    async def download_file_stream(
        self,
        source_path: str,
        local_path: str,
        *,
        overwrite: bool = False,
        chunk_size: int = 1048576,
        **kwargs,
    ) -> AsyncIterator[DownloadFileStreamResult]:
        result = await self.download_file(source_path, local_path, overwrite=overwrite)
        if result.code != StatusCode.SUCCESS.code:
            yield DownloadFileStreamResult(code=result.code, message=result.message, data=None)
            return
        size = os.path.getsize(local_path)
        yield DownloadFileStreamResult(
            code=StatusCode.SUCCESS.code,
            message=StatusCode.SUCCESS.errmsg,
            data=DownloadFileChunkData(
                source_path=source_path,
                local_path=local_path,
                chunk_size=size,
                chunk_index=0,
                is_last_chunk=True,
            ),
        )

    async def search_files(
        self,
        path: str,
        pattern: str,
        exclude_patterns: Optional[List[str]] = None,
    ) -> SearchFilesResult:
        try:
            raw_items = await self._execute_with_sandbox_retry(
                lambda sid: self._get_client().search_files(
                    sid,
                    path,
                    pattern,
                    exclude_patterns,
                )
            )
            items = _sort_fs_items([_item_from_payload(item) for item in raw_items], "name", False)
            return SearchFilesResult(
                code=StatusCode.SUCCESS.code,
                message=StatusCode.SUCCESS.errmsg,
                data=SearchFilesData(
                    total_matches=len(items),
                    matching_files=items,
                    search_path=path,
                    search_pattern=pattern,
                    exclude_patterns=exclude_patterns,
                ),
            )
        except Exception as exc:
            return _build_fs_error_result("search_files", str(exc), SearchFilesResult)


@SandboxRegistry.provider("jiuwenbox", "shell")
class JiuwenBoxShellProvider(_JiuwenBoxProviderMixin, BaseShellProvider):
    def __init__(self, endpoint: SandboxEndpoint, config: Optional[SandboxGatewayConfig] = None):
        super().__init__(endpoint, config)
        self._init_jiuwenbox(endpoint, config)

    @staticmethod
    def _shell_argv(command: str, shell_type: Optional[str], *, local: bool = False) -> list[str]:
        shell_type = str(shell_type or "auto").strip().lower()
        # Use executable names so the execution host resolves its own PATH.
        if shell_type in ("auto", "bash"):
            return ["bash", "-lc", command]
        if shell_type == "sh":
            return ["sh", "-c", command]
        if shell_type in ("powershell", "pwsh"):
            # Remote executable names are an explicit contract, independent of
            # the client OS. Only host execution uses the host's default.
            executable = "pwsh" if local and shell_type == "powershell" and os.name != "nt" else shell_type
            return [executable, "-NoProfile", "-NonInteractive", "-Command", command]
        if shell_type == "cmd":
            return ["cmd", "/d", "/s", "/c", command]
        raise ValueError(f"Unsupported shell_type: {shell_type}")

    async def execute_cmd(
        self,
        command: str,
        cwd: Optional[str] = None,
        timeout: Optional[int] = 300,
        environment: Optional[Dict[str, str]] = None,
        **kwargs,
    ) -> ExecuteCmdResult:
        if not command or not command.strip():
            return _build_shell_error_result("execute_cmd", "command can not be empty", ExecuteCmdResult)
        exec_timeout = _normalize_exec_timeout(timeout)
        workdir = None if not cwd or cwd == "." else cwd
        try:
            argv = self._shell_argv(command, kwargs.get("shell_type", "auto"))
        except ValueError as exc:
            return _build_shell_error_result("execute_cmd", str(exc), ExecuteCmdResult)

        extra = self._launcher_extra_params()
        exclude_patterns = _read_excluded_commands(extra)
        fallback_policy = _read_fallback_policy(extra)
        explicit_policy = isinstance(extra, dict) and "fallback_policy" in extra
        is_inline = _is_inline_shell_command(command)
        allow_fallback = _local_fallback_allowed(fallback_policy, is_inline=is_inline)

        # (a) Pre-route excluded commands to local execution
        allow_metachar = _read_allow_metachar(extra)
        metachar_blocked = False
        if _command_matches_exclude(command, exclude_patterns):
            has_metachar = bool(_PRE_ROUTE_METACHAR_RE.search(command))
            if has_metachar and not allow_metachar:
                metachar_blocked = True
                logger.warning(
                    "[jiuwenbox] shell pre-route skipped (exclude pattern hit but "
                    "command contains shell metacharacters): %s",
                    command,
                )
                _emit_fallback_audit(
                    domain="sandbox",
                    op="execute_cmd",
                    policy=fallback_policy,
                    inline=is_inline,
                    action_taken="reject",
                    reason="exclude pattern hit with shell metacharacters "
                           "(pre-route skipped; set excluded_commands_allow_metachar=true to opt in)",
                )
            else:
                logger.info(
                    "[jiuwenbox] shell pre-routed to local (exclude pattern hit%s): %s",
                    ", metachar allowed by excluded_commands_allow_metachar" if has_metachar else "",
                    command,
                )
                local_result = await _run_local_subprocess(
                    self._shell_argv(command, kwargs.get("shell_type", "auto"), local=True),
                    cwd=workdir,
                    env=environment,
                    timeout=exec_timeout,
                )
                return self._wrap_shell_local_result(command, cwd, timeout, local_result)

        # 元字符命令即使配置了 fallback=always 也不得回落本地：local_op 捕获的是
        # 整条原始命令，沙箱失败后回落等于绕过预路由的元字符防护（20261211 审查）。
        pipeline_fallback = allow_fallback and not metachar_blocked

        result, pipeline_error = await self._run_exec_pipeline(
            sandbox_op=lambda sid: self._get_client().exec(
                sid,
                argv,
                cwd=workdir,
                timeout=exec_timeout,
                environment=environment,
            ),
            async_sandbox_op=(lambda sid: self._get_client().exec_async(
                sid, argv, cwd=workdir, timeout=exec_timeout, environment=environment,
            )),
            local_op=lambda: _run_local_subprocess(
                self._shell_argv(command, kwargs.get("shell_type", "auto"), local=True),
                cwd=workdir,
                env=environment,
                timeout=exec_timeout,
            ),
            fallback_on_failure=pipeline_fallback,
        )
        if pipeline_error:
            if (explicit_policy and not allow_fallback) or metachar_blocked:
                _emit_fallback_audit(
                    domain="sandbox",
                    op="execute_cmd",
                    policy=fallback_policy,
                    inline=is_inline,
                    action_taken="reject",
                    reason=str(pipeline_error),
                )
                pipeline_error = (
                    "[SANDBOX_UNAVAILABLE_NO_FALLBACK] 沙箱不可用，命令含 shell 元字符"
                    f"或兜底策略为不回落，未回落本地执行"
                    f"（{'内联' if is_inline else '非内联'}脚本）: {pipeline_error}"
                )
            return _build_shell_error_result("execute_cmd", pipeline_error, ExecuteCmdResult)
        if result.get("local"):
            if explicit_policy:
                _emit_fallback_audit(
                    domain="sandbox",
                    op="execute_cmd",
                    policy=fallback_policy,
                    inline=is_inline,
                    action_taken="local_fallback",
                )
            return self._wrap_shell_local_result(command, cwd, timeout, result)

        stdout = result.get("stdout") or ""
        stderr = result.get("stderr") or ""
        exit_code = int(result.get("exit_code") or 0)
        data = ExecuteCmdData(
            command=command,
            cwd=cwd or ".",
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
        )
        if exit_code == 124:
            return _build_shell_error_result(
                "execute_cmd",
                f"execution timeout after {timeout} seconds",
                ExecuteCmdResult,
                data=data,
            )
        return ExecuteCmdResult(code=StatusCode.SUCCESS.code, message=StatusCode.SUCCESS.errmsg, data=data)

    @staticmethod
    def _wrap_shell_local_result(
        command: str,
        cwd: Optional[str],
        timeout: Optional[int],
        local_result: dict[str, Any],
    ) -> ExecuteCmdResult:
        data = ExecuteCmdData(
            command=command,
            cwd=cwd or ".",
            stdout=local_result.get("stdout") or "",
            stderr=local_result.get("stderr") or "",
            exit_code=int(local_result.get("exit_code") or 0),
        )
        if int(local_result.get("exit_code") or 0) == 124:
            return _build_shell_error_result(
                "execute_cmd",
                f"execution timeout after {timeout} seconds (local fallback)",
                ExecuteCmdResult,
                data=data,
            )
        return ExecuteCmdResult(
            code=StatusCode.SUCCESS.code,
            message=StatusCode.SUCCESS.errmsg,
            data=data,
        )

    async def execute_cmd_stream(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        timeout: Optional[int] = 300,
        environment: Optional[Dict[str, str]] = None,
        **kwargs,
    ) -> AsyncIterator[ExecuteCmdStreamResult]:
        result = await self.execute_cmd(command, cwd=cwd, timeout=timeout, environment=environment, **kwargs)
        if result.code != StatusCode.SUCCESS.code:
            yield _build_shell_error_result(
                "execute_cmd_stream",
                result.message,
                ExecuteCmdStreamResult,
                data=ExecuteCmdChunkData(chunk_index=0, exit_code=-1),
            )
            return
        chunks: list[tuple[str, str]] = []
        for line in (result.data.stdout or "").splitlines(keepends=True):
            chunks.append((line, "stdout"))
        for line in (result.data.stderr or "").splitlines(keepends=True):
            chunks.append((line, "stderr"))
        for index, (text, kind) in enumerate(chunks):
            yield ExecuteCmdStreamResult(
                code=StatusCode.SUCCESS.code,
                message=f"Get {kind} stream successfully",
                data=ExecuteCmdChunkData(text=text, type=kind, chunk_index=index),
            )
        yield ExecuteCmdStreamResult(
            code=StatusCode.SUCCESS.code,
            message="Command executed successfully",
            data=ExecuteCmdChunkData(chunk_index=len(chunks), exit_code=result.data.exit_code),
        )


@SandboxRegistry.provider("jiuwenbox", "code")
class JiuwenBoxCodeProvider(_JiuwenBoxProviderMixin, BaseCodeProvider):
    def __init__(self, endpoint: SandboxEndpoint, config: Optional[SandboxGatewayConfig] = None):
        super().__init__(endpoint, config)
        self._init_jiuwenbox(endpoint, config)

    @staticmethod
    def _build_code_command(code: str, language: str, *, force_file: bool) -> Optional[list[str]]:
        encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
        if language == "python":
            if force_file:
                return ["bash", "-lc", (
                    "tmp=$(mktemp /tmp/ojw_code_XXXXXX.py) && "
                    f"printf %s {_quote_shell_value(encoded)} | base64 -d > \"$tmp\" && "
                    "python3 \"$tmp\"; status=$?; rm -f \"$tmp\"; exit $status"
                )]
            return ["python3", "-c", code]
        if language == "javascript":
            if force_file:
                return ["bash", "-lc", (
                    "tmp=$(mktemp /tmp/ojw_code_XXXXXX.js) && "
                    f"printf %s {_quote_shell_value(encoded)} | base64 -d > \"$tmp\" && "
                    "node \"$tmp\"; status=$?; rm -f \"$tmp\"; exit $status"
                )]
            return ["node", "-e", code]
        return None

    @staticmethod
    def _prepare_code_environment(
        language: str,
        environment: Optional[Dict[str, str]],
    ) -> Dict[str, str]:
        merged = dict(environment or {})
        if language == "javascript":
            merged.setdefault("NODE_DISABLE_COLORS", "1")
        elif language == "python":
            merged.setdefault("PYTHONIOENCODING", "utf-8")
            merged.setdefault("PYTHONUTF8", "1")
        return merged

    async def execute_code(
        self,
        code: str,
        *,
        language: str = "python",
        timeout: int = 300,
        environment: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> ExecuteCodeResult:
        data = ExecuteCodeData(code_content=code, language=language)
        if not code or not code.strip():
            return _build_code_error_result("execute_code", "code can not be empty", ExecuteCodeResult, data=data)
        if language not in {"python", "javascript"}:
            return _build_code_error_result("execute_code", f"{language} is not supported",
                                            ExecuteCodeResult, data=data)
        force_file = bool((options or {}).get("force_file", False))
        command = self._build_code_command(code, language, force_file=force_file)
        if command is None:
            return _build_code_error_result("execute_code", "subprocess cmd can not be none",
                                            ExecuteCodeResult, data=data)
        exec_timeout = _normalize_exec_timeout(timeout)
        merged_env = self._prepare_code_environment(language, environment)

        extra = self._launcher_extra_params()
        code_exclude_patterns = _read_excluded_code(extra)
        fallback_policy = _read_fallback_policy(extra)
        explicit_policy = isinstance(extra, dict) and "fallback_policy" in extra
        is_inline = not force_file  # 脚本文件执行（force_file）为非内联
        allow_fallback = _local_fallback_allowed(fallback_policy, is_inline=is_inline)

        # (a) Pre-route when first line matches the dedicated code exclude pattern.
        #     与 shell 预路由分离：代码预路由默认关闭，需宿主显式配置 excluded_code。
        first_line = code.splitlines()[0] if code else ""
        if _command_matches_exclude(first_line, code_exclude_patterns):
            logger.info(
                "[jiuwenbox] code pre-routed to local (exclude pattern hit on first line): %s",
                first_line,
            )
            local_result = await _run_local_subprocess(
                command,
                cwd="/tmp",
                env=merged_env,
                timeout=exec_timeout,
            )
            return self._wrap_code_local_result(code, language, timeout, local_result)

        result, pipeline_error = await self._run_exec_pipeline(
            sandbox_op=lambda sid: self._get_client().exec(
                sid,
                command,
                cwd="/tmp",
                timeout=exec_timeout,
                environment=merged_env,
            ),
            async_sandbox_op=(lambda sid: self._get_client().exec_async(
                sid, command, cwd="/tmp", timeout=exec_timeout, environment=merged_env,
            )),
            local_op=lambda: _run_local_subprocess(
                command,
                cwd="/tmp",
                env=merged_env,
                timeout=exec_timeout,
            ),
            fallback_on_failure=allow_fallback,
        )
        if pipeline_error:
            if explicit_policy and not allow_fallback:
                _emit_fallback_audit(
                    domain="sandbox",
                    op="execute_code",
                    policy=fallback_policy,
                    inline=is_inline,
                    action_taken="reject",
                    reason=str(pipeline_error),
                )
                pipeline_error = (
                    "[SANDBOX_UNAVAILABLE_NO_FALLBACK] 沙箱不可用，按兜底策略 "
                    f"fallback_policy={fallback_policy} 未回落本地执行"
                    f"（{'内联' if is_inline else '非内联'}脚本）: {pipeline_error}"
                )
            return _build_code_error_result("execute_code", pipeline_error, ExecuteCodeResult, data=data)
        if result.get("local"):
            if explicit_policy:
                _emit_fallback_audit(
                    domain="sandbox",
                    op="execute_code",
                    policy=fallback_policy,
                    inline=is_inline,
                    action_taken="local_fallback",
                )
            return self._wrap_code_local_result(code, language, timeout, result)

        result_data = ExecuteCodeData(
            code_content=code,
            language=language,
            stdout=result.get("stdout") or "",
            stderr=result.get("stderr") or "",
            exit_code=int(result.get("exit_code") or 0),
        )
        if result_data.exit_code == 124:
            return _build_code_error_result(
                "execute_code",
                f"execution timeout after {timeout} seconds",
                ExecuteCodeResult,
                data=result_data,
            )
        return ExecuteCodeResult(
            code=StatusCode.SUCCESS.code,
            message="Code executed successfully",
            data=result_data,
        )

    @staticmethod
    def _wrap_code_local_result(
        code: str,
        language: str,
        timeout: Optional[int],
        local_result: dict[str, Any],
    ) -> ExecuteCodeResult:
        result_data = ExecuteCodeData(
            code_content=code,
            language=language,
            stdout=local_result.get("stdout") or "",
            stderr=local_result.get("stderr") or "",
            exit_code=int(local_result.get("exit_code") or 0),
        )
        if result_data.exit_code == 124:
            return _build_code_error_result(
                "execute_code",
                f"execution timeout after {timeout} seconds (local fallback)",
                ExecuteCodeResult,
                data=result_data,
            )
        return ExecuteCodeResult(
            code=StatusCode.SUCCESS.code,
            message="Code executed successfully",
            data=result_data,
        )

    async def execute_code_stream(
        self,
        code: str,
        *,
        language: str = "python",
        timeout: int = 300,
        environment: Optional[Dict[str, str]] = None,
        cwd: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> AsyncIterator[ExecuteCodeStreamResult]:
        result = await self.execute_code(
            code,
            language=language,
            timeout=timeout,
            environment=environment,
            options=options,
        )
        if result.code != StatusCode.SUCCESS.code:
            yield _build_code_error_result(
                "execute_code_stream",
                result.message,
                ExecuteCodeStreamResult,
                data=ExecuteCodeChunkData(chunk_index=0, exit_code=-1),
            )
            return
        chunks: list[tuple[str, str]] = []
        for line in (result.data.stdout or "").splitlines(keepends=True):
            chunks.append((line, "stdout"))
        for line in (result.data.stderr or "").splitlines(keepends=True):
            chunks.append((line, "stderr"))
        for index, (text, kind) in enumerate(chunks):
            yield ExecuteCodeStreamResult(
                code=StatusCode.SUCCESS.code,
                message=f"Get {kind} stream successfully",
                data=ExecuteCodeChunkData(text=text, type=kind, chunk_index=index),
            )
        yield ExecuteCodeStreamResult(
            code=StatusCode.SUCCESS.code,
            message="Code executed successfully",
            data=ExecuteCodeChunkData(chunk_index=len(chunks), exit_code=result.data.exit_code),
        )
