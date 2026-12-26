# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Managed isolated browser launcher for CDP attach."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse
from urllib.request import urlopen

from ..playwright_runtime.profiles import BrowserProfile


def _default_chrome_user_data_dir() -> str:
    """Return the platform-standard Chrome user data directory path.

    Does not guarantee the directory exists 鈥?only that this is where Chrome
    stores its default profile on the current OS.
    """
    if os.name == "nt":
        local_app_data = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return str(Path(local_app_data) / "Google" / "Chrome" / "User Data")
    if sys.platform == "darwin":
        return str(Path.home() / "Library" / "Application Support" / "Google" / "Chrome")
    return str(Path.home() / ".config" / "google-chrome")


def _kill_chrome_by_user_data_dir(user_data_dir: str) -> int:
    """Kill Chrome processes whose command line references user_data_dir.

    Returns the number of PIDs sent a kill signal. Failures are silently
    swallowed so a misconfigured environment never blocks startup.
    """
    normalized = str(Path(user_data_dir).expanduser().resolve()).lower().replace("\\", "/")
    killed = 0

    if os.name == "nt":
        ps_script = (
            "Get-WmiObject Win32_Process -Filter \"name='chrome.exe'\" "
            "| Select-Object -Property CommandLine,ProcessId "
            "| ConvertTo-Json -Depth 1"
        )
        try:
            powershell_bin = shutil.which("powershell")
            if powershell_bin:
                result = subprocess.run(
                    [powershell_bin, "-NoProfile", "-NonInteractive", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if result.returncode == 0 and result.stdout.strip():
                    items = json.loads(result.stdout.strip())
                    if isinstance(items, dict):
                        items = [items]
                    taskkill_bin = shutil.which("taskkill")
                    for item in items or []:
                        cmdline = str(item.get("CommandLine") or "").lower().replace("\\", "/")
                        pid = item.get("ProcessId")
                        if not pid or normalized not in cmdline:
                            continue
                        if taskkill_bin:
                            subprocess.run(
                                [taskkill_bin, "/F", "/PID", str(pid)],
                                capture_output=True,
                                timeout=10,
                            )
                        killed += 1
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            pgrep_bin = shutil.which("pgrep")
            if pgrep_bin:
                result = subprocess.run(
                    [pgrep_bin, "-f", f"--user-data-dir={user_data_dir}"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                kill_bin = shutil.which("kill")
                if result.returncode == 0 and kill_bin:
                    for line in result.stdout.strip().splitlines():
                        pid_str = line.strip()
                        if pid_str.isdigit():
                            subprocess.run([kill_bin, "-9", pid_str], capture_output=True, timeout=5)
                            killed += 1
        except Exception:  # noqa: BLE001
            pass

    return killed


def _cleanup_chrome_singleton_files(user_data_dir: str) -> None:
    """Remove stale Chrome singleton lock files left after a forced kill."""
    base = Path(user_data_dir).expanduser()
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        target = base / name
        try:
            if target.is_symlink() or target.exists():
                target.unlink(missing_ok=True)
        except OSError:
            pass


def _candidate_chrome_binaries() -> list[str]:
    names = [
        "chrome",
        "google-chrome",
        "google-chrome-stable",
    ]
    resolved = [shutil.which(name) for name in names]
    binaries = [item for item in resolved if item]

    if os.name == "nt":
        windows_roots = [
            os.getenv("LOCALAPPDATA"),
            os.getenv("ProgramFiles"),
            os.getenv("ProgramFiles(x86)"),
            os.getenv("ProgramW6432"),
            str(Path.home() / "AppData" / "Local"),
        ]
        install_paths = []
        for root in windows_roots:
            if not root:
                continue
            install_paths.append(str(Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    elif sys.platform == "darwin":
        install_paths = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ]
    else:
        install_paths = [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/opt/google/chrome/chrome",
        ]

    for path in install_paths:
        if Path(path).exists():
            binaries.append(path)

    # Preserve order and remove duplicates.
    unique: list[str] = []
    seen: set[str] = set()
    for candidate in binaries:
        if candidate in seen:
            continue
        seen.add(candidate)
        unique.append(candidate)
    return unique


def _is_chrome_identifier(value: str) -> bool:
    lowered = (value or "").strip().replace("\\", "/").lower()
    if not lowered:
        return False
    return "chrome" in Path(lowered).name


def allocate_free_port() -> int:
    """Reserve an OS-assigned free localhost TCP port for a managed Chrome launch."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _endpoint_port(endpoint: str, fallback: int = 0) -> int:
    try:
        port = int(urlparse(str(endpoint or "")).port or 0)
    except ValueError:
        port = 0
    return port or int(fallback or 0)


def _probe_cdp_payload(endpoint: str) -> Optional[dict]:
    base = str(endpoint or "").strip().rstrip("/")
    if not base:
        return None
    try:
        with urlopen(f"{base}/json/version", timeout=1.5) as response:  # nosec B310
            payload = json.loads(response.read().decode("utf-8", errors="ignore"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _endpoint_ready(payload: Optional[dict]) -> bool:
    return bool(payload and (payload.get("webSocketDebuggerUrl") or payload.get("Browser")))


def _is_electron_payload(payload: Optional[dict]) -> bool:
    if not payload:
        return False
    browser = str(payload.get("Browser") or "").strip().lower()
    user_agent = str(payload.get("User-Agent") or "").strip().lower()
    return browser.startswith("electron") or "electron/" in user_agent


def _normalize_for_match(value: str) -> str:
    text = str(value or "").replace('"', "").replace("'", "").replace("\\", "/")
    if os.name == "nt":
        text = text.lower()
    return text


def _cmdline_has_token(cmdline: str, token: str) -> bool:
    if not cmdline or not token:
        return False
    start = 0
    while True:
        index = cmdline.find(token, start)
        if index < 0:
            return False
        end = index + len(token)
        start_ok = index == 0 or cmdline[index - 1].isspace()
        end_ok = end == len(cmdline) or cmdline[end].isspace()
        if start_ok and end_ok:
            return True
        start = index + 1


def _windows_process_command_lines(port_flag: str) -> list[str]:
    powershell_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell_bin:
        return []
    script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$items = @(Get-CimInstance Win32_Process | "
        f"Where-Object {{ $_.CommandLine -like '*{port_flag}*' }} | "
        "ForEach-Object { $_.CommandLine }); "
        "ConvertTo-Json -InputObject $items -Compress"
    )
    try:
        result = subprocess.run(
            [powershell_bin, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15,
        )
    except Exception:  # noqa: BLE001
        return []
    if result.returncode != 0:
        return []
    try:
        payload = json.loads(result.stdout.strip() or "[]")
    except ValueError:
        return []
    if isinstance(payload, str):
        payload = [payload]
    elif isinstance(payload, dict):
        payload = [payload]
    return [str(item).strip() for item in payload or [] if str(item).strip()]


def _posix_process_command_lines(port_flag: str) -> list[str]:
    for args in (["ps", "-ww", "-ax", "-o", "command="], ["ps", "-ww", "-eo", "args="]):
        ps_bin = shutil.which(args[0])
        if not ps_bin:
            continue
        try:
            result = subprocess.run(
                [ps_bin, *args[1:]],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=10,
            )
        except Exception:  # noqa: BLE001
            continue
        if result.returncode == 0:
            lines = [line for line in result.stdout.splitlines() if port_flag in line]
            if lines:
                return lines
    return []


def _process_command_lines_for_port(port: int) -> list[str]:
    """Return command lines of local processes advertising the given CDP port."""
    if port <= 0:
        return []
    port_flag = f"--remote-debugging-port={port}"
    if os.name == "nt":
        return _windows_process_command_lines(port_flag)
    return _posix_process_command_lines(port_flag)


def is_managed_endpoint_owned(profile: BrowserProfile, endpoint: Optional[str] = None) -> bool:
    """Return True only when the CDP endpoint is launched with this profile's user-data-dir.

    Readiness is not ownership: other Chromium apps (an Electron host included)
    also expose /json/version on the same port.
    """
    raw_endpoint = str(endpoint or profile.cdp_url or "").strip().rstrip("/")
    port = _endpoint_port(raw_endpoint, profile.debug_port)
    if port <= 0:
        return False
    if not raw_endpoint:
        host = (profile.host or "127.0.0.1").strip() or "127.0.0.1"
        raw_endpoint = f"http://{host}:{port}"
    raw_dir = str(profile.user_data_dir or "").strip()
    if not raw_dir:
        return False
    expected_dir = _normalize_for_match(str(Path(raw_dir).expanduser()))
    payload = _probe_cdp_payload(raw_endpoint)
    if not _endpoint_ready(payload) or _is_electron_payload(payload):
        return False
    port_flag = f"--remote-debugging-port={port}"
    dir_flag = f"--user-data-dir={expected_dir}"
    for cmdline in _process_command_lines_for_port(port):
        normalized = _normalize_for_match(cmdline)
        if _cmdline_has_token(normalized, port_flag) and _cmdline_has_token(normalized, dir_flag):
            return True
    return False


class ManagedBrowserDriver:
    """Launch and manage a dedicated local Chrome process."""

    _OWNERSHIP_CACHE_TTL_S = 30.0

    def __init__(self, profile: BrowserProfile) -> None:
        self.profile = profile
        self._process: Optional[subprocess.Popen] = None
        self._owns_process: bool = False
        self._owned_endpoint: str = ""
        self._owned_at: float = 0.0

    @property
    def cdp_endpoint(self) -> str:
        host = self.profile.host or "127.0.0.1"
        return f"http://{host}:{int(self.profile.debug_port)}"

    @property
    def owns_process(self) -> bool:
        return self._owns_process

    def is_process_alive(self) -> bool:
        """Return True while the Chrome process launched by this driver is running."""
        return self._owns_process and self._process is not None and self._process.poll() is None

    def is_endpoint_ready(self) -> bool:
        return self._is_endpoint_ready()

    def mark_endpoint_owned(self) -> None:
        """Record that the current endpoint was just verified for this profile."""
        self._owned_endpoint = self.cdp_endpoint
        self._owned_at = time.monotonic()

    def is_endpoint_owned(self) -> bool:
        """Return True only when the CDP endpoint belongs to this managed profile."""
        endpoint = self.cdp_endpoint
        if self._owns_process and not self.is_process_alive():
            self._owned_endpoint = ""
            self._owned_at = 0.0
            return False
        now = time.monotonic()
        if self._owned_endpoint == endpoint and (now - self._owned_at) < self._OWNERSHIP_CACHE_TTL_S:
            return True
        owned = is_managed_endpoint_owned(self.profile, endpoint=endpoint)
        if owned:
            self._owned_endpoint = endpoint
            self._owned_at = now
        else:
            self._owned_endpoint = ""
            self._owned_at = 0.0
        return owned

    def _reallocate_port(self) -> None:
        self.profile.debug_port = allocate_free_port()
        self.profile.cdp_url = self.cdp_endpoint
        self._owned_endpoint = ""
        self._owned_at = 0.0

    def _resolve_binary(self) -> str:
        explicit = (self.profile.browser_binary or "").strip()
        if explicit:
            if _is_chrome_identifier(explicit):
                candidate = Path(explicit).expanduser()
                if candidate.is_file():
                    return str(candidate)
                resolved = shutil.which(explicit)
                if resolved:
                    return resolved
                raise RuntimeError(f"Configured Chrome binary not found: {explicit}")
            raise RuntimeError(
                "Managed mode supports Chrome only. "
                "Set BROWSER_MANAGED_BINARY to a Chrome executable."
            )

        candidates = _candidate_chrome_binaries()
        if not candidates:
            raise RuntimeError(
                "Chrome needs to be installed. No Chrome binary was found on this machine."
            )
        return candidates[0]

    def _build_args(self, binary: str) -> list[str]:
        user_data_dir = Path(self.profile.user_data_dir).expanduser()
        user_data_dir.mkdir(parents=True, exist_ok=True)

        host = (self.profile.host or "127.0.0.1").strip() or "127.0.0.1"
        port = int(self.profile.debug_port)
        if port <= 0:
            raise RuntimeError(f"Invalid debug port for managed browser profile: {port}")

        args = [
            binary,
            f"--remote-debugging-address={host}",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "about:blank",
        ]
        args.extend(self.profile.extra_args)
        return args

    def _is_endpoint_ready(self) -> bool:
        return _endpoint_ready(_probe_cdp_payload(self.cdp_endpoint))

    def start(
        self,
        timeout_s: float = 30.0,
        kill_existing: bool = False,
        *,
        allow_port_reallocation: bool = True,
    ) -> str:
        if self._process is not None and self._process.poll() is None:
            if self._is_endpoint_ready():
                return self.cdp_endpoint

        if self._is_endpoint_ready():
            if self.is_endpoint_owned():
                self._process = None
                self._owns_process = False
                return self.cdp_endpoint
            if not allow_port_reallocation:
                raise RuntimeError(f"Managed browser endpoint {self.cdp_endpoint} is owned by another process")
            self._reallocate_port()

        if kill_existing:
            user_data_dir = str(Path(self.profile.user_data_dir).expanduser())
            _kill_chrome_by_user_data_dir(user_data_dir)
            time.sleep(1.5)
            _cleanup_chrome_singleton_files(user_data_dir)

        binary = self._resolve_binary()
        self._owned_endpoint = ""
        self._owned_at = 0.0
        attempts = 3 if allow_port_reallocation else 1
        last_error = ""
        for attempt in range(attempts):
            if attempt > 0:
                self._reallocate_port()
            args = self._build_args(binary)
            self._process = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
            )
            self._owns_process = True

            deadline = time.time() + max(1.0, float(timeout_s))
            while time.time() < deadline:
                if self._process.poll() is not None:
                    last_error = f"Managed browser process exited early with code {self._process.returncode}"
                    break
                if self._is_endpoint_ready():
                    if self.is_endpoint_owned():
                        return self.cdp_endpoint
                    last_error = (
                        f"Managed browser port {int(self.profile.debug_port)} was taken by another CDP endpoint"
                    )
                    break
                time.sleep(0.25)
            else:
                last_error = f"Managed browser CDP endpoint not ready after {timeout_s:.1f}s: {self.cdp_endpoint}"

            self.stop(wait_timeout_s=2.0)
            if not allow_port_reallocation:
                raise RuntimeError(last_error)

        raise RuntimeError(last_error or f"Managed browser CDP endpoint not ready: {self.cdp_endpoint}")

    def stop(self, wait_timeout_s: float = 5.0) -> None:
        process = self._process
        self._process = None
        owns_process = self._owns_process
        self._owns_process = False
        self._owned_endpoint = ""
        self._owned_at = 0.0
        if process is None:
            return
        if not owns_process:
            return
        if process.poll() is not None:
            return

        try:
            process.terminate()
            process.wait(timeout=max(0.5, float(wait_timeout_s)))
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def clear(self):
        # Reap a Chrome child that exited (e.g. user closed the window) but
        # whose Popen handle still sits on the driver.
        if self._process is None:
            return
        process = self._process
        self._process = None
        self._owns_process = False
        self._owned_endpoint = ""
        self._owned_at = 0.0
        if process is None:
            return
        from openjiuwen.core.common.logging import logger as _logger
        _logger.info("ManagedBrowser: clear handle process")
        process.poll()
