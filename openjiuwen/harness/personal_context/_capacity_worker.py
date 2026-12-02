# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime-owned helper with terminable startup and whole maintenance jobs."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path


def _flock_held_by_other_process(priority: Path) -> bool | None:
    """Return whether another process holds flock on *priority*.

    Linux flock is per open file description, so FileLock(timeout=0) in this
    worker races its own cleanup/commit probes and looks like a publisher.
    Reading /proc/locks does not take the lock. None means it is unreadable.
    """
    try:
        info = priority.stat()
    except OSError:
        return False
    token = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    try:
        with open("/proc/locks", encoding="ascii") as fh:
            my_pid = os.getpid()
            for line in fh:
                if token not in line:
                    continue
                parts = line.split()
                if len(parts) < 5 or parts[1] != "FLOCK":
                    continue
                try:
                    pid = int(parts[4])
                except ValueError:
                    continue
                if pid != my_pid:
                    return True
        return False
    except OSError:
        return None


def serve(startup_seconds: float) -> None:
    output = sys.stdout
    # Agent imports may log to stdout. Keep them off this private JSON stream.
    sys.stdout = sys.stderr
    deadline = [time.monotonic() + startup_seconds]
    active_state = [None]
    publication_waiting = [lambda _state: False]

    def publication_pending() -> bool:
        state = active_state[0]
        if state is None:
            return False
        observed = _flock_held_by_other_process(Path(state) / "context_priority.lock")
        if observed is None:
            return publication_waiting[0](state)
        return observed

    def watchdog():
        while True:
            current = deadline[0]
            pending = publication_pending()
            if pending or (current is not None and time.monotonic() >= current):
                # A stuck filesystem operation cannot defer its own deadline.
                # Re-read after the probe so a finished commit that already
                # restored the overall budget is not killed on a stale snapshot.
                current = deadline[0]
                if publication_pending() or (current is not None and time.monotonic() >= current):
                    os.kill(os.getpid(), signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
            time.sleep(0.005 if current is not None else 0.05)

    threading.Thread(target=watchdog, name="pcs-capacity-deadline", daemon=True).start()
    # Editable installs can live in a meta_path finder absent from sys.path.
    # Append this script's package root without shadowing the parent's paths.
    package_root = str(Path(__file__).resolve().parents[3])
    if package_root not in sys.path:
        sys.path.append(package_root)
    from openjiuwen.harness.personal_context import context_capacity as capacity
    from openjiuwen.harness.personal_context._capacity_commit import _publication_waiting, commit
    publication_waiting[0] = _publication_waiting

    def send(message):
        output.write(json.dumps(message) + "\n")
        output.flush()

    def commit_in_process(manifest, *, deadline: float, cancelled):
        if cancelled() or time.monotonic() >= deadline:
            return {"status": "failed", "reason": "time_budget", "removed": []}
        overall_deadline = deadline

        def start_commit():
            # Snapshot validation remains under the overall job budget. The
            # short watchdog applies only when entering the publication lock.
            job_deadline[0] = min(deadline, time.monotonic() + capacity.COMMIT_LOCK_SECONDS)
            active_state[0] = Path(plan["lock"]).parent
            send({"event": "commit_started"})

        try:
            # No grandchild may retain a publication lock after we are killed.
            plan = json.loads(manifest.read_text(encoding="utf-8"))
            return commit(plan, seconds=capacity.COMMIT_LOCK_SECONDS, deadline=deadline, on_commit=start_commit)
        finally:
            # The write lock is already released. Keep this process alive long
            # enough to emit commit_finished and the later result line.
            job_deadline[0] = overall_deadline
            active_state[0] = None
            send({"event": "commit_finished"})

    job_deadline = deadline
    deadline[0] = None  # Idle stdin owns no filesystem or usage/publication lock.
    send({"ready": True})
    for line in sys.stdin:
        try:
            request = json.loads(line)
            deadline[0] = request["deadline"]
            active_state[0] = Path(request["home"]) / "state"
            result = capacity.maintain_capacity(
                Path(request["home"]), limit_bytes=request["limit_bytes"], deadline=request["deadline"],
                commit_candidate=commit_in_process,
            )
        except Exception as exc:
            result = {"status": "failed", "reason": type(exc).__name__}
        active_state[0] = None
        deadline[0] = None
        send({"result": result})


if __name__ == "__main__":
    sys.path[:] = json.loads(sys.argv[2])
    serve(float(sys.argv[1]))
