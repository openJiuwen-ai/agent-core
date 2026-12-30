# Copyright (c) Huawei Technologies Co., Ltd. 2026-2027. All rights reserved.
"""Several processes must retain every line while appending and rotating."""

import logging
import multiprocessing
import re
import time
from pathlib import Path

import pytest

_MAX_BYTES = 256 * 1024
_BACKUPS = 80
_SECONDS = 1.2
_LINE = re.compile(rb"^(P\d)-(\d{7})-x+\r?$")


def _write_lines(log_file: str, tag: str, seconds: float, results, lock_mode: str) -> None:
    """Append numbered lines to ``log_file`` for ``seconds`` and report how many."""
    try:
        from openjiuwen.core.common.logging.default.default_impl import SafeRotatingFileHandler

        handler = SafeRotatingFileHandler(
            log_file, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8",
            log_lock_dir=Path(log_file).parent / "log-locks" if lock_mode == "centralized" else None,
            lock_on_log_file=lock_mode == "active",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger = logging.getLogger("rotation." + tag)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(handler)
        deadline = time.monotonic() + seconds
        written = 0
        while time.monotonic() < deadline:
            written += 1
            logger.info("%s-%07d-%s", tag, written, "x" * 70)
        handler.close()
        results.put(written)
    except BaseException as error:  # noqa: BLE001 - report the failure instead of hanging the parent
        results.put(error)


def _archives(log_dir):
    return sorted(log_dir.glob("shared_*.log"))


@pytest.mark.parametrize("lock_mode", ["legacy", "centralized", "active"])
def test_three_processes_share_one_file_without_damaging_lines(tmp_path, lock_mode):
    log_file = str(tmp_path / "shared.log")
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    processes = [
        context.Process(target=_write_lines, args=(log_file, f"P{index}", _SECONDS, results, lock_mode))
        for index in (1, 2, 3)
    ]
    for process in processes:
        process.start()
    counts = []
    for _ in processes:
        counts.append(results.get(timeout=120))
    for process in processes:
        process.join(30)

    assert all(isinstance(count, int) for count in counts), f"a writer failed: {counts}"
    written = sum(counts)

    # Timestamped archives sort oldest first; the active file holds the newest lines.
    archives = _archives(tmp_path)
    assert archives, "the test must trigger rotation"
    files = [*archives, tmp_path / "shared.log"]
    found = damaged = duplicates = 0
    last_number = {"P1": 0, "P2": 0, "P3": 0}
    seen = set()
    for path in files:
        for line in path.read_bytes().splitlines():
            if not line:
                continue
            matched = _LINE.match(line)
            if matched is None:
                damaged += 1
                continue
            found += 1
            if line in seen:
                duplicates += 1
            seen.add(line)
            tag, number = matched.group(1).decode(), int(matched.group(2))
            assert number > last_number[tag], f"the lines of {tag} are out of order"
            last_number[tag] = number

    assert damaged == 0, "a line was cut by a concurrent write or truncation"
    assert duplicates == 0, "a line was written to the file twice"

    assert found == written, f"{written - found} of {written} lines were lost"

    assert all(re.fullmatch(r"shared_[0-9]{8}_[0-9]{6}\.log", path.name) for path in archives)
    # Every archive is a rotated full file: none was overwritten or truncated
    # by a second rotation of the same segment.
    assert all(path.stat().st_size >= _MAX_BYTES * 0.9 for path in archives)
    if lock_mode == "centralized":
        lock_dir = tmp_path / "log-locks"
        assert len(list(lock_dir.glob("shared.log-*.lock"))) == 1
        assert not list(tmp_path.glob("*.lock"))
    elif lock_mode == "active":
        assert not list(tmp_path.rglob("*.lock"))
