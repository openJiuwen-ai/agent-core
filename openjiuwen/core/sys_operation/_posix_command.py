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


KEEP_TERMINAL_FLAG = "--keep-terminal"
JOIN_CGROUP_FLAG = "--join-cgroup"
ADDRESS_SPACE_FLAG = "--address-space"


def take_option(arguments: list[str], flag: str) -> tuple[str | None, list[str]]:
    """Take one leading ``flag value`` pair emitted by wrap_posix_command."""
    if len(arguments) >= 2 and arguments[0] == flag:
        return arguments[1], arguments[2:]
    return None, arguments


def apply_limits(cgroup_procs: str | None, address_space: str | None) -> None:
    """Limit this process before exec, so that the command and its children inherit it."""
    if cgroup_procs is not None:
        with open(cgroup_procs, "w", encoding="ascii") as procs:
            procs.write("0")  # The writing process, independent of PID namespaces.
    if address_space is not None:
        import resource

        limit = int(address_space)
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def main() -> int:
    """Exec the command; return an exit code only when its limits cannot be applied."""
    arguments = take_join_process_group(sys.argv[1:])
    keep_terminal = arguments[:1] == [KEEP_TERMINAL_FLAG]
    if keep_terminal:
        arguments = arguments[1:]
    cgroup_procs, arguments = take_option(arguments, JOIN_CGROUP_FLAG)
    address_space, arguments = take_option(arguments, ADDRESS_SPACE_FLAG)
    if not keep_terminal:
        detach_terminal()
    # Match Popen(restore_signals=True) after this interpreter's startup.
    for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, signal.SIG_DFL)
    try:
        apply_limits(cgroup_procs, address_space)
    except (OSError, ValueError) as exc:
        import logging  # Only on failure, to keep command startup fast.

        logging.basicConfig(format="%(message)s")
        logging.error("Cannot apply shell resource limits, command was not started: %s", exc)
        return 126
    os.execv(arguments[0], arguments)
    return 0  # Not reached: execv replaces this process or raises.


if __name__ == "__main__":
    sys.exit(main())
