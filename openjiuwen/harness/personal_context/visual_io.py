"""Bounded, run-owned image I/O, separate from ordinary tool executors."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from functools import partial
from pathlib import Path

from openjiuwen.harness.personal_context.path_safety import service_storage_segment

_SLOTS = threading.BoundedSemaphore(4)
_GUARD = threading.Lock()
_LOCAL = threading.local()
_RUNS: dict[tuple[str, str, str], dict] = {}


def _key(home: Path, service_id: str, run_id: str) -> tuple[str, str, str]:
    # No resolve/stat here; registration must not touch a possibly slow disk.
    return str(home.absolute()), service_storage_segment(service_id), run_id


@contextlib.contextmanager
def _guard():
    if not _GUARD.acquire(timeout=0.05):
        raise ValueError("visual I/O registration is busy")
    try:
        yield
    finally:
        _GUARD.release()


def check_visual_io() -> None:
    if visual_io_cancelled():
        raise ValueError("visual I/O cancelled")


def visual_io_cancelled() -> bool:
    cancellation = getattr(_LOCAL, "cancellation", None)
    return cancellation is not None and cancellation.is_set()


def visual_run_is_open(home: Path, service_id: str, run_id: str, *, storage_segment: bool = False) -> bool:
    with _guard():
        key = (str(home.absolute()), service_id, run_id) if storage_segment else _key(home, service_id, run_id)
        state = _RUNS.get(key)
        return state is not None and (not state["closed"] or bool(state["jobs"]))


def _trim_closed_runs() -> None:
    for key in list(_RUNS):
        if len(_RUNS) <= 128:
            break
        state = _RUNS[key]
        if state["closed"] and not state["jobs"]:
            del _RUNS[key]


def _cleanup(home: Path, service_id: str, run_id: str) -> None:
    from openjiuwen.harness.personal_context.visual_assets import cleanup_visual_inputs
    with contextlib.suppress(OSError, ValueError):
        cleanup_visual_inputs(home, service_id, run_id)


def schedule_visual_cleanup(home: Path, service_id: str, run_id: str) -> None:
    """Close immediately; never delete underneath a registered writer.

    Recent closed runs reject delayed calls; active worker records are never
    evicted. A cancelled worker also keeps its own cancellation flag.
    """
    key = _key(home, service_id, run_id)
    with _guard():
        state = _RUNS.get(key)
        if state is None:
            return  # Ordinary text runs never create a visual directory.
        state["closed"] = True
        for cancelled in state["jobs"]:
            cancelled.set()
        if state["jobs"]:
            return
        _trim_closed_runs()
    if not _SLOTS.acquire(blocking=False):
        return  # A later startup pass can remove this best-effort remainder.

    def clean():
        try:
            _cleanup(home, service_id, run_id)
        finally:
            _SLOTS.release()
    try:
        threading.Thread(target=clean, name="pcs-visual-cleanup", daemon=True).start()
    except Exception:
        _SLOTS.release()
        raise


def schedule_stale_visual_cleanup(home: Path) -> None:
    """Use the same bounded slots; active runs are excluded by the cleanup scan."""
    if not _SLOTS.acquire(blocking=False):
        return

    def clean():
        from openjiuwen.harness.personal_context.visual_assets import cleanup_stale_visual_inputs
        try:
            cleanup_stale_visual_inputs(home)
        finally:
            _SLOTS.release()
    try:
        threading.Thread(target=clean, name="pcs-visual-stale-cleanup", daemon=True).start()
    except Exception:
        _SLOTS.release()
        raise


async def run_visual_io(function, *args, home: Path, service_id: str, run_id: str,
                        timeout_seconds: float = 3.0, **kwargs):
    """Run an image operation without queuing or using the shared thread pool.

    The function receives home/service_id/run_id. Timeout/cancellation marks the
    worker before returning. Cleanup waits logically for its disk step to finish,
    without blocking the caller or the event loop.
    """
    key = _key(home, service_id, run_id)
    cancelled = threading.Event()
    if not _SLOTS.acquire(blocking=False):
        raise ValueError("visual I/O workers are busy")
    try:
        with _guard():
            state = _RUNS.setdefault(key, {"closed": False, "jobs": set()})
            if state["closed"]:
                raise ValueError("visual input run is closed")
            state["jobs"].add(cancelled)
    except Exception:
        _SLOTS.release()
        raise
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    invoke = partial(function, *args, home=home, service_id=service_id, run_id=run_id, **kwargs)

    def deliver(value, failure):
        if not result.done():
            result.set_exception(failure) if failure is not None else result.set_result(value)

    def work():
        _LOCAL.cancellation = cancelled
        value, failure = None, None
        try:
            check_visual_io()
            value = invoke()
            check_visual_io()
        except Exception as exc:
            failure = exc
        finally:
            _LOCAL.cancellation = None
            try:
                with _guard():
                    state["jobs"].discard(cancelled)
                    clean = state["closed"] and not state["jobs"]
                    _trim_closed_runs()
                if clean:
                    _cleanup(home, service_id, run_id)
            finally:
                _SLOTS.release()
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(deliver, value, failure)
    try:
        threading.Thread(target=work, name="pcs-visual-io", daemon=True).start()
    except Exception:
        with _guard():
            state["jobs"].discard(cancelled)
        _SLOTS.release()
        raise
    try:
        return await asyncio.wait_for(result, timeout=min(3.0, max(0.01, timeout_seconds)))
    except TimeoutError as exc:
        raise ValueError("visual I/O timed out") from exc
    finally:
        cancelled.set()
