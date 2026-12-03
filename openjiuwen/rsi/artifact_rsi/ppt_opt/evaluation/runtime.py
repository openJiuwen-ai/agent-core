"""Request-scoped concurrency limits and monotonic stage timing."""

import errno
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid

_REQUEST_LIMIT: ContextVar[tuple[Path, int] | None] = ContextVar("redeck_request_limit", default=None)
_SLOT_HELD: ContextVar[bool] = ContextVar("presentation_review_slot_held", default=False)


@contextmanager
def request_scope(directory, limit=4):
    if type(limit) is not int or limit < 1:
        raise invalid("Request limit must be a positive integer")
    token = _REQUEST_LIMIT.set((Path(directory), limit) if directory else None)
    try:
        yield
    finally:
        _REQUEST_LIMIT.reset(token)


def _lock(stream):
    if sys.platform == "win32":
        import msvcrt

        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def request_slot(timeout=600):
    settings = _REQUEST_LIMIT.get()
    started = time.monotonic()
    if not settings or _SLOT_HELD.get():
        yield 0.0
        return
    directory, limit = settings
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        for index in range(limit):
            stream = (directory / f"slot_{index:03d}.lock").open("a+b")
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            try:
                _lock(stream)
            except OSError as error:
                stream.close()
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                continue
            try:
                token = _SLOT_HELD.set(True)
                yield time.monotonic() - started
            finally:
                _SLOT_HELD.reset(token)
                stream.close()
            return
        if time.monotonic() - started >= timeout:
            raise invalid("Timed out waiting for a shared model request slot")
        time.sleep(0.025)


@contextmanager
def measure(timings, stage):
    started = time.monotonic()
    try:
        yield
    finally:
        timings[stage] = timings.get(stage, 0.0) + time.monotonic() - started
