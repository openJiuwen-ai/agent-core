# Copyright (c) Huawei Technologies Co., Ltd. 2026-2027. All rights reserved.
"""Several processes appending to one log file must not damage lines.

Ordinary writes never take a lock. Rotation takes one, so that only one
process at a time copies and truncates the shared file, and keeps what the
others appended meanwhile. Between copying the end of the file and emptying
it there is a short moment in which a line another process appends is lost;
those lines are the only ones that may be missing.
"""

import logging
import multiprocessing
import re
import time

_MAX_BYTES = 256 * 1024
_BACKUPS = 80
_SECONDS = 1.2
_LINE = re.compile(rb"^(P\d)-(\d{7})-x+\r?$")
# Lines another process may append in the moment between the copy of the end of
# the file and emptying it, for each rotation and each writer.
_LINES_THAT_MAY_BE_LOST_PER_ROTATION = 50


def _write_lines(log_file: str, tag: str, seconds: float, results) -> None:
    """Append numbered lines to ``log_file`` for ``seconds`` and report how many."""
    try:
        from openjiuwen.core.common.logging.default.default_impl import SafeRotatingFileHandler

        handler = SafeRotatingFileHandler(
            log_file, maxBytes=_MAX_BYTES, backupCount=_BACKUPS, encoding="utf-8"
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


def _reversed(items):
    return list(items)[::-1]


def _archives(log_dir):
    paths = [path for path in log_dir.glob("shared.log.*") if not path.name.endswith(".lock")]
    return sorted(paths, key=lambda path: int(path.name.rsplit(".", 1)[1]))


def test_three_processes_share_one_file_without_damaging_lines(tmp_path):
    log_file = str(tmp_path / "shared.log")
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    processes = [
        context.Process(target=_write_lines, args=(log_file, f"P{index}", _SECONDS, results))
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

    # The oldest archive has the highest number; the active file holds the newest lines.
    files = [*_reversed(_archives(tmp_path)), tmp_path / "shared.log"]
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

    rotations = len(_archives(tmp_path))
    lost = written - found
    assert lost <= _LINES_THAT_MAY_BE_LOST_PER_ROTATION * rotations, f"{lost} of {written} lines were lost"

    numbers = [int(path.name.rsplit(".", 1)[1]) for path in _archives(tmp_path)]
    assert numbers == list(range(1, len(numbers) + 1)), "archive numbering has gaps"
    # Every archive is a rotated full file: none was overwritten or truncated
    # by a second rotation of the same segment.
    assert all(path.stat().st_size >= _MAX_BYTES * 0.9 for path in _archives(tmp_path))
