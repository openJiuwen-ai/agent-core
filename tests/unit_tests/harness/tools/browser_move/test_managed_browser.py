#!/usr/bin/env python
# coding: utf-8

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.harness.tools.browser_move.drivers.managed_browser import (
    ManagedBrowserDriver,
    is_managed_endpoint_owned,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.profiles import (
    BrowserProfile,
)


def _make_profile(user_data_dir: str = ".") -> BrowserProfile:
    return BrowserProfile(
        name="test-profile",
        driver_type="managed",
        cdp_url="http://127.0.0.1:9333",
        user_data_dir=user_data_dir,
        debug_port=9333,
        host="127.0.0.1",
    )


def _make_driver() -> ManagedBrowserDriver:
    return ManagedBrowserDriver(_make_profile())


def test_start_reuses_existing_endpoint_without_spawning() -> None:
    driver = _make_driver()
    with patch.object(driver, "_is_endpoint_ready", return_value=True), patch.object(
        driver, "is_endpoint_owned", return_value=True
    ), patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen"
    ) as mock_popen:
        endpoint = driver.start()

    assert endpoint == "http://127.0.0.1:9333"
    assert driver.owns_process is False
    mock_popen.assert_not_called()


def test_managed_browser_start_rejects_foreign_cdp_endpoint() -> None:
    driver = _make_driver()
    process = MagicMock()
    process.poll.return_value = None
    with (
        patch.object(driver, "_is_endpoint_ready", side_effect=[True, True]),
        patch.object(driver, "is_endpoint_owned", side_effect=[False, True]),
        patch.object(driver, "_resolve_binary", return_value="C:/stub/chrome.exe"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.allocate_free_port",
            return_value=9444,
        ),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen",
            return_value=process,
        ) as mock_popen,
    ):
        endpoint = driver.start()

    assert endpoint == "http://127.0.0.1:9444"
    assert driver.profile.debug_port == 9444
    assert driver.owns_process is True
    mock_popen.assert_called_once()
    assert "--remote-debugging-port=9444" in mock_popen.call_args.args[0]


def test_start_refuses_foreign_endpoint_when_port_is_pinned() -> None:
    driver = _make_driver()
    with (
        patch.object(driver, "_is_endpoint_ready", return_value=True),
        patch.object(driver, "is_endpoint_owned", return_value=False),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen"
        ) as mock_popen,
        pytest.raises(RuntimeError, match="owned by another process"),
    ):
        driver.start(allow_port_reallocation=False)

    mock_popen.assert_not_called()


def test_is_managed_endpoint_owned_rejects_electron_payload() -> None:
    payload = {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/x",
        "Browser": "Chrome/128.0.0.0",
        "User-Agent": "Mozilla/5.0 Electron/32.0.0 Chrome/128.0.0.0 Safari/537.36",
    }
    cmdline = "chrome --remote-debugging-port=9333 --user-data-dir=/tmp/browser-profiles/test"
    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_cdp_payload",
        return_value=payload,
    ), patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._process_command_lines_for_port",
        return_value=[cmdline],
    ):
        assert is_managed_endpoint_owned(_make_profile("/tmp/browser-profiles/test")) is False


def test_is_managed_endpoint_owned_requires_matching_user_data_dir() -> None:
    payload = {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/x",
        "Browser": "Chrome/128.0.0.0",
        "User-Agent": "Mozilla/5.0 Chrome/128.0.0.0 Safari/537.36",
    }
    foreign_cmd = "chrome --remote-debugging-port=9333 --user-data-dir=/tmp/browser-profiles/other"
    owned_cmd = "chrome --remote-debugging-port=9333 --user-data-dir=/tmp/browser-profiles/test"
    profile = _make_profile("/tmp/browser-profiles/test")
    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_cdp_payload",
        return_value=payload,
    ):
        with patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._process_command_lines_for_port",
            return_value=[foreign_cmd],
        ):
            assert is_managed_endpoint_owned(profile) is False
        with patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._process_command_lines_for_port",
            return_value=[owned_cmd],
        ):
            assert is_managed_endpoint_owned(profile) is True


def test_stop_does_not_terminate_external_browser() -> None:
    driver = _make_driver()
    process = MagicMock()
    process.poll.return_value = None
    setattr(driver, "_process", process)
    setattr(driver, "_owns_process", False)

    driver.stop()

    process.terminate.assert_not_called()
    process.kill.assert_not_called()


def test_resolve_binary_uses_explicit_chrome_path(tmp_path: Path) -> None:
    chrome = tmp_path / "chrome.exe"
    chrome.write_bytes(b"")
    driver = _make_driver()
    driver.profile.browser_binary = str(chrome)

    assert driver._resolve_binary() == str(chrome)


def test_resolve_binary_autodetects_when_path_is_empty() -> None:
    driver = _make_driver()
    driver.profile.browser_binary = ""

    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._candidate_chrome_binaries",
        return_value=["detected-chrome"],
    ):
        assert driver._resolve_binary() == "detected-chrome"


def test_resolve_binary_does_not_fallback_for_invalid_explicit_path() -> None:
    driver = _make_driver()
    driver.profile.browser_binary = "C:/missing/chrome.exe"

    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._candidate_chrome_binaries",
        return_value=["detected-chrome"],
    ), pytest.raises(RuntimeError, match="Configured Chrome binary not found"):
        driver._resolve_binary()
