# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded, killable PDF parsing orchestration for ReadFileTool.

The extraction worker lives in the lightweight ``openjiuwen.harness.pdf_extract``
module.  Source checkouts launch it in isolated mode with the loaded package
root injected explicitly; frozen hosts use the module entry without importing
the full tools package.  The parent sends PDF bytes on stdin, enforces a
wall-clock deadline by killing the worker, and bounds live workers per event
loop with ``PDF_WORKER_CONCURRENCY``.  Do not move parsing back into
``asyncio.to_thread``: cancelling a thread await leaves pdfminer consuming CPU
and memory in the sidecar process.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Any

import pdfplumber

import openjiuwen
from openjiuwen.core.common.logging import logger
from openjiuwen.harness.pdf_extract import (
    _RESULT_PREFIX,
    _TokenBudget,
    _estimate_tokens,
    _worker_main,
    extract_pdf_content,
    parse_pdf_page_range,
)

DEFAULT_PDF_PARSE_TIMEOUT_S: float = 60.0
PDF_PARSE_TIMEOUT_ENV = "OPENJIUWEN_PDF_PARSE_TIMEOUT_S"
PDF_PARSE_TIMEOUT_CODE = "PDF_PARSE_TIMEOUT"
DEFAULT_PDF_WORKER_CONCURRENCY: int = 2
PDF_WORKER_CONCURRENCY_ENV = "OPENJIUWEN_PDF_WORKER_CONCURRENCY"
_KILL_GRACE_S = 5.0
_WORKER_MODULE = "openjiuwen.harness.pdf_extract"
_WORKER_BOOTSTRAP = (
    "import runpy, sys; "
    "sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('openjiuwen.harness.pdf_extract', run_name='__main__', alter_sys=True)"
)

__all__ = [
    "DEFAULT_PDF_PARSE_TIMEOUT_S",
    "DEFAULT_PDF_WORKER_CONCURRENCY",
    "PDF_PARSE_TIMEOUT_CODE",
    "PDF_PARSE_TIMEOUT_ENV",
    "PDF_WORKER_CONCURRENCY",
    "PDF_WORKER_CONCURRENCY_ENV",
    "PdfParseTimeoutError",
    "_RESULT_PREFIX",
    "_TokenBudget",
    "_estimate_tokens",
    "_worker_main",
    "extract_pdf_content",
    "parse_pdf_page_range",
    "pdfplumber",
    "resolve_pdf_parse_timeout_s",
    "resolve_pdf_worker_concurrency",
    "run_pdf_extraction",
]


class PdfParseTimeoutError(TimeoutError):
    """Raised when the isolated PDF parser exceeds its wall-clock budget."""


def resolve_pdf_parse_timeout_s(explicit: float | None = None) -> float:
    """Resolve a positive finite timeout; invalid env values use the safe default."""
    raw: Any = explicit
    if raw is None:
        raw = os.environ.get(PDF_PARSE_TIMEOUT_ENV, DEFAULT_PDF_PARSE_TIMEOUT_S)
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_PDF_PARSE_TIMEOUT_S
    if not math.isfinite(value) or value <= 0:
        value = DEFAULT_PDF_PARSE_TIMEOUT_S
    return value


def resolve_pdf_worker_concurrency(explicit: Any = None) -> int:
    """Resolve the per-event-loop PDF worker cap; invalid env values use the default."""
    raw: Any = explicit
    if raw is None:
        raw = os.environ.get(PDF_WORKER_CONCURRENCY_ENV, DEFAULT_PDF_WORKER_CONCURRENCY)
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_PDF_WORKER_CONCURRENCY


PDF_WORKER_CONCURRENCY: int = resolve_pdf_worker_concurrency()
_PDF_WORKER_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)
_PDF_WORKER_SEMAPHORE_GUARD = threading.Lock()


def _get_pdf_worker_semaphore() -> asyncio.Semaphore:
    """Return the current event loop's semaphore bounding live PDF workers."""
    loop = asyncio.get_running_loop()
    with _PDF_WORKER_SEMAPHORE_GUARD:
        semaphore = _PDF_WORKER_SEMAPHORES.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(PDF_WORKER_CONCURRENCY)
            _PDF_WORKER_SEMAPHORES[loop] = semaphore
        return semaphore


def _timeout_error(timeout_s: float) -> PdfParseTimeoutError:
    return PdfParseTimeoutError(
        f"{PDF_PARSE_TIMEOUT_CODE}: PDF reading timed out after {timeout_s:g}s "
        "(pdfplumber parsing exceeded its isolated budget and the parser process was terminated). "
        "Retry with a smaller pages range (for example, 1-4 pages at a time), split the PDF, "
        "or extract pages with Python. Do not resend the same range unchanged."
    )


async def _close_worker_transport(proc: asyncio.subprocess.Process) -> None:
    # A completed communicate() does not own the subprocess transport. Close it
    # explicitly and yield once so proactor pipe transports finish closing
    # before the caller's event loop shuts down.
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        transport.close()
    await asyncio.sleep(0)


async def _terminate_worker(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_S)
    except (TimeoutError, ProcessLookupError):
        logger.warning("[PDFParse] worker pid=%s did not settle after kill within %.1fs", proc.pid, _KILL_GRACE_S)
    finally:
        # A timed-out communicate() cancels its pipe readers but does not own
        # the subprocess transport. Close it explicitly on Windows so killed
        # workers do not leak pipe handles/ResourceWarnings.
        await _close_worker_transport(proc)


def _parse_worker_output(stdout: bytes, stderr: bytes, returncode: int | None) -> str:
    """Decode the worker's LF-terminated JSON result frame."""
    # The worker always writes a single trailing "\n"; embedded line breaks are
    # escaped by json.dumps. str.splitlines() would also split on U+0085,
    # U+2028 and U+2029 in extracted text and hide the result prefix.
    lines = reversed(stdout.decode("utf-8", errors="replace").split("\n"))
    line = next((item for item in lines if item.startswith(_RESULT_PREFIX)), None)
    if line is None:
        errors = stderr.decode("utf-8", errors="replace").strip()
        detail = f"exit={returncode}"
        if errors:
            detail += f": {errors[-1000:]}"
        raise RuntimeError(f"PDF parser worker produced no result ({detail})")
    try:
        result = json.loads(line.removeprefix(_RESULT_PREFIX))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"PDF parser worker returned malformed result: {exc}") from exc
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error") or "Unknown PDF parsing error"))
    return str(result.get("content") or "")


def _worker_command(python: str, args: list[str]) -> list[str]:
    """Launch the worker from the loaded package, never from the workspace cwd."""
    if getattr(sys, "frozen", False):
        return [python, "-m", _WORKER_MODULE, *args]
    package_root = str(Path(next(iter(openjiuwen.__path__))).resolve().parent)
    return [python, "-I", "-c", _WORKER_BOOTSTRAP, package_root, *args]


async def run_pdf_extraction(
    content: bytes,
    pages: str | None,
    *,
    max_tokens: int,
    max_pages: int,
    inline_threshold: int,
    native_multimodal: bool,
    timeout_s: float | None = None,
) -> str:
    """Extract in a separate process and reap it on timeout or cancellation."""
    budget_s = resolve_pdf_parse_timeout_s(timeout_s)
    python = os.environ.get("OPENJIUWEN_PDF_WORKER_PYTHON") or sys.executable
    worker_args = [
        "--max-tokens",
        str(max_tokens),
        "--max-pages",
        str(max_pages),
        "--inline-threshold",
        str(inline_threshold),
    ]
    if pages is not None:
        worker_args.append(f"--pages={pages}")
    if native_multimodal:
        worker_args.append("--native-multimodal")
    cmd = _worker_command(python, worker_args)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    # Excess callers wait asynchronously here; queue time does not consume the
    # parser's wall-clock budget, and cancellation while waiting starts nothing.
    async with _get_pdf_worker_semaphore():
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise RuntimeError(f"{PDF_PARSE_TIMEOUT_CODE}: cannot start PDF parser worker: {exc}") from exc
        try:
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(input=content), timeout=budget_s)
            except TimeoutError:
                await _terminate_worker(proc)
                logger.warning(
                    "[PDFParse] timed out after %.1fs budget=%.1fs pid=%s pages=%s; worker terminated",
                    time.monotonic() - started,
                    budget_s,
                    proc.pid,
                    pages,
                )
                raise _timeout_error(budget_s) from None
            except asyncio.CancelledError:
                # The caller was interrupted (e.g. relay watchdog).  Reap the parser
                # before propagating cancellation so no orphan keeps consuming CPU.
                await _terminate_worker(proc)
                raise

            return _parse_worker_output(stdout, stderr, proc.returncode)
        finally:
            await _close_worker_transport(proc)
