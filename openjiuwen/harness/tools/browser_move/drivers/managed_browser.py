# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Managed isolated browser launcher for CDP attach."""

from __future__ import annotations

import json
import os
import shutil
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


def _browser_guid_from_url(url: str) -> str:
    """Return the DevTools browser GUID encoded in a webSocketDebuggerUrl."""
    path = urlparse(str(url or "")).path or ""
    prefix = "/devtools/browser/"
    if not path.startswith(prefix):
        return ""
    return path[len(prefix):].strip("/")


def _probe_browser_guid(endpoint: str) -> str:
    payload = _probe_cdp_payload(endpoint)
    if not _endpoint_ready(payload):
        return ""
    return _browser_guid_from_url(str(payload.get("webSocketDebuggerUrl") or ""))


def _read_devtools_listening_url(log_path: Path) -> str:
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    marker = "DevTools listening on "
    for line in text.splitlines():
        index = line.find(marker)
        if index < 0:
            continue
        value = line[index + len(marker):].strip()
        if value:
            return value.split()[0]
    return ""


def is_managed_endpoint_owned(profile: BrowserProfile, endpoint: Optional[str] = None) -> bool:
    """Return True only when the endpoint matches this profile's recorded browser GUID."""
    owner = str(getattr(profile, "cdp_owner_id", "") or "").strip()
    if not owner:
        return False
    base = str(endpoint or profile.cdp_url or "").strip()
    if not base:
        host = (profile.host or "127.0.0.1").strip() or "127.0.0.1"
        port = int(profile.debug_port or 0)
        if port <= 0:
            return False
        base = f"http://{host}:{port}"
    return _probe_browser_guid(base) == owner


class ManagedBrowserDriver:
    """Launch and manage a dedicated local Chrome process."""

    def __init__(self, profile: BrowserProfile) -> None:
        self.profile = profile
        self._process: Optional[subprocess.Popen] = None
        self._owns_process: bool = False

    @property
    def cdp_endpoint(self) -> str:
        host = self.profile.host or "127.0.0.1"
        return f"http://{host}:{int(self.profile.debug_port)}"

    @property
    def owns_process(self) -> bool:
        return self._owns_process

    def is_endpoint_ready(self) -> bool:
        return self._is_endpoint_ready()

    def is_endpoint_owned(self) -> bool:
        if int(self.profile.debug_port or 0) <= 0:
            return False
        return is_managed_endpoint_owned(self.profile, endpoint=self.cdp_endpoint)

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
        if port < 0:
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

    def start(self, timeout_s: float = 30.0, kill_existing: bool = False) -> str:
        if self._process is not None and self._process.poll() is None:
            if self.is_endpoint_owned():
                return self.cdp_endpoint
            self.stop(wait_timeout_s=2.0)

        if int(self.profile.debug_port or 0) > 0 and self._is_endpoint_ready():
            if self.is_endpoint_owned():
                self._process = None
                self._owns_process = False
                return self.cdp_endpoint
            raise RuntimeError(
                f"Managed browser port {int(self.profile.debug_port)} is occupied by another CDP endpoint"
            )

        if kill_existing:
            user_data_dir = str(Path(self.profile.user_data_dir).expanduser())
            _kill_chrome_by_user_data_dir(user_data_dir)
            time.sleep(1.5)
            _cleanup_chrome_singleton_files(user_data_dir)

        binary = self._resolve_binary()
        args = self._build_args(binary)
        log_path = Path(self.profile.user_data_dir).expanduser() / ".devtools-listen.log"
        try:
            log_path.unlink(missing_ok=True)
        except OSError:
            pass
        with open(log_path, "wb") as log_file:
            self._process = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=log_file,
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
            )
        self._owns_process = True

        requested_port = int(self.profile.debug_port or 0)
        host = (self.profile.host or "127.0.0.1").strip() or "127.0.0.1"
        deadline = time.time() + max(1.0, float(timeout_s))
        last_error = ""
        while time.time() < deadline:
            if self._process.poll() is not None:
                last_error = f"Managed browser process exited early with code {self._process.returncode}"
                break
            ws_url = _read_devtools_listening_url(log_path)
            if ws_url:
                parsed = urlparse(ws_url)
                try:
                    listening_port = int(parsed.port or 0)
                except ValueError:
                    listening_port = 0
                guid = _browser_guid_from_url(ws_url)
                if listening_port > 0 and guid:
                    if requested_port > 0 and listening_port != requested_port:
                        last_error = (
                            f"Managed browser bound port {listening_port}, expected {requested_port}"
                        )
                        break
                    endpoint = f"http://{host}:{listening_port}"
                    if _probe_browser_guid(endpoint) == guid:
                        self.profile.debug_port = listening_port
                        self.profile.cdp_url = endpoint
                        self.profile.cdp_owner_id = guid
                        return endpoint
            time.sleep(0.25)
        else:
            last_error = f"Managed browser CDP endpoint not ready after {timeout_s:.1f}s: {self.cdp_endpoint}"

        self.stop(wait_timeout_s=2.0)
        raise RuntimeError(last_error)

    def stop(self, wait_timeout_s: float = 5.0) -> None:
        process = self._process
        self._process = None
        owns_process = self._owns_process
        self._owns_process = False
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
        if process is None:
            return
        from openjiuwen.core.common.logging import logger as _logger
        _logger.info("ManagedBrowser: clear handle process")
        process.poll()
