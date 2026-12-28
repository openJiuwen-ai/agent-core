# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Standalone POSIX exec helper; must not import or initialize the SDK."""

import errno
import os
import signal
import sys


def _open_terminal() -> int:
    flags = os.O_NOCTTY | os.O_NONBLOCK
    try:
        return os.open("/dev/tty", os.O_RDWR | flags, mode=0o600)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EACCES, errno.EROFS}:
            raise
        # A sandbox may deny write access before the kernel checks for a controlling tty.
        return os.open("/dev/tty", os.O_RDONLY | flags, mode=0o600)


def detach_terminal() -> None:
    """Drop only this non-session-leader's controlling terminal."""
    import fcntl
    import termios

    try:
        terminal = _open_terminal()
    except OSError as exc:
        if exc.errno not in {errno.ENXIO, errno.ENODEV, errno.ENOENT}:
            raise
        return  # The process has no usable controlling terminal.
    try:
        # TIOCNOTTY on a session leader would also detach the host's terminal.
        if os.getsid(0) == os.getpid():
            raise OSError("Refusing to detach a session leader's controlling terminal")
        fcntl.ioctl(terminal, termios.TIOCNOTTY)
    finally:
        os.close(terminal)


JOIN_PROCESS_GROUP_FLAG = "--join-process-group"


def take_join_process_group(arguments: list[str]) -> list[str]:
    """Join an existing process group, then return the command to exec.

    uvloop rejects the asyncio process_group kwarg, so the helper joins
    the guardian group itself before replacing this process.
    """
    if len(arguments) >= 2 and arguments[0] == JOIN_PROCESS_GROUP_FLAG:
        os.setpgid(0, int(arguments[1]))
        return arguments[2:]
    return arguments


def main() -> None:
    arguments = take_join_process_group(sys.argv[1:])
    detach_terminal()
    # Match Popen(restore_signals=True) after this interpreter's startup.
    for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, signal.SIG_DFL)
    os.execv(arguments[0], arguments)


if __name__ == "__main__":
    main()
