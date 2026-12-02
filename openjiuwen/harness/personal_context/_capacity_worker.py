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


def serve(startup_seconds: float) -> None:
    output = sys.stdout
    # Agent imports may log to stdout. Keep them off this private JSON stream.
    sys.stdout = sys.stderr
    deadline = [time.monotonic() + startup_seconds]
    active_state = [None]

    def watchdog():
        while True:
            current = deadline[0]
            publication_pending = (
                active_state[0] is not None and _publication_waiting(active_state[0])
            )
            if publication_pending or (current is not None and time.monotonic() >= current):
                # A stuck filesystem operation cannot defer its own deadline.
                os.kill(os.getpid(), signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
            time.sleep(0.005 if current is not None else 0.05)

    threading.Thread(target=watchdog, name="pcs-capacity-deadline", daemon=True).start()
    # Editable installs can live in a meta_path finder absent from sys.path.
    # Append this script's package root without shadowing the parent's paths.
    package_root = str(Path(__file__).resolve().parents[3])
    if package_root not in sys.path:
        sys.path.append(package_root)
    # File-path startup avoids importing the Agent runtime for an under-limit scan.
    worker_root = str(Path(__file__).resolve().parent)
    if worker_root not in sys.path:
        sys.path.append(worker_root)
    from _capacity_commit import _markdown_sizes, _publication_waiting, commit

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
            job_deadline[0] = overall_deadline
            send({"event": "commit_finished"})

    job_deadline = deadline
    deadline[0] = None  # Idle stdin owns no filesystem or usage/publication lock.
    send({"ready": True})
    for line in sys.stdin:
        try:
            request = json.loads(line)
            deadline[0] = request["deadline"]
            active_state[0] = Path(request["home"]) / "state"
            before_bytes = sum(_markdown_sizes(Path(request["home"]) / "workspace/context").values())
            result = {
                "status": "succeeded", "limit_bytes": request["limit_bytes"], "before_bytes": before_bytes,
                "after_bytes": before_bytes, "removed_count": 0, "oversized_count": 0,
            }
            if before_bytes > request["limit_bytes"]:
                from openjiuwen.harness.personal_context import context_capacity as capacity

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
