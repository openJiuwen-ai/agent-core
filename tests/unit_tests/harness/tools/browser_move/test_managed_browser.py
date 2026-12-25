#!/usr/bin/env python
# coding: utf-8

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.harness.tools.browser_move.drivers.managed_browser import (
    ManagedBrowserDriver,
    _process_command_lines_for_port,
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
    with (
        patch.object(driver, "_is_endpoint_ready", return_value=True),
        patch.object(driver, "is_endpoint_owned", return_value=True),
        patch("openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen") as mock_popen,
    ):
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
        patch("openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen") as mock_popen,
        pytest.raises(RuntimeError, match="owned by another process"),
    ):
        driver.start(allow_port_reallocation=False)

    mock_popen.assert_not_called()


def test_start_retries_after_early_exit_when_reallocation_allowed() -> None:
    driver = _make_driver()
    exited = MagicMock()
    exited.poll.return_value = 3
    running = MagicMock()
    running.poll.return_value = None
    with (
        patch.object(driver, "_is_endpoint_ready", side_effect=[False, True]),
        patch.object(driver, "is_endpoint_owned", return_value=True),
        patch.object(driver, "_resolve_binary", return_value="C:/stub/chrome.exe"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.allocate_free_port",
            return_value=9444,
        ),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen",
            side_effect=[exited, running],
        ) as mock_popen,
    ):
        endpoint = driver.start()

    assert endpoint == "http://127.0.0.1:9444"
    assert driver.profile.debug_port == 9444
    assert driver.owns_process is True
    assert mock_popen.call_count == 2
    assert "--remote-debugging-port=9444" in mock_popen.call_args_list[1].args[0]


def test_start_raises_after_retry_budget_exhausted() -> None:
    driver = _make_driver()
    processes = [MagicMock(), MagicMock(), MagicMock()]
    for index, process in enumerate(processes):
        process.poll.return_value = index + 1
        process.returncode = index + 1
    with (
        patch.object(driver, "_is_endpoint_ready", return_value=False),
        patch.object(driver, "_resolve_binary", return_value="C:/stub/chrome.exe"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.allocate_free_port",
            side_effect=[9444, 9555],
        ),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen",
            side_effect=processes,
        ) as mock_popen,
        pytest.raises(RuntimeError, match="exited early with code 3"),
    ):
        driver.start()

    assert mock_popen.call_count == 3
    assert driver.owns_process is False
    assert getattr(driver, "_process") is None


def test_start_times_out_without_reallocation() -> None:
    driver = _make_driver()
    process = MagicMock()
    process.poll.return_value = None
    with (
        patch.object(driver, "_is_endpoint_ready", return_value=False),
        patch.object(driver, "_resolve_binary", return_value="C:/stub/chrome.exe"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.time.time",
            side_effect=[0.0, 0.0, 2.0],
        ),
        patch("openjiuwen.harness.tools.browser_move.drivers.managed_browser.time.sleep"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen",
            return_value=process,
        ),
        pytest.raises(RuntimeError, match="not ready after"),
    ):
        driver.start(timeout_s=1.0, allow_port_reallocation=False)

    process.terminate.assert_called_once()


def test_process_command_lines_for_port_retries_ps_variant_when_first_empty() -> None:
    first = MagicMock(returncode=0, stdout="other process\n")
    second = MagicMock(
        returncode=0,
        stdout="chrome --remote-debugging-port=9444 --user-data-dir=/tmp/browser-profiles/test\n",
    )
    with (
        patch("openjiuwen.harness.tools.browser_move.drivers.managed_browser.os.name", "posix"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.shutil.which",
            return_value="/usr/bin/ps",
        ),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.run",
            side_effect=[first, second],
        ) as mock_run,
    ):
        lines = _process_command_lines_for_port(9444)

    assert lines == ["chrome --remote-debugging-port=9444 --user-data-dir=/tmp/browser-profiles/test"]
    assert mock_run.call_count == 2
    assert all("-ww" in call.args[0] for call in mock_run.call_args_list)


def test_is_managed_endpoint_owned_rejects_electron_payload() -> None:
    payload = {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/x",
        "Browser": "Chrome/128.0.0.0",
        "User-Agent": "Mozilla/5.0 Electron/32.0.0 Chrome/128.0.0.0 Safari/537.36",
    }
    cmdline = "chrome --remote-debugging-port=9333 --user-data-dir=/tmp/browser-profiles/test"
    with (
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_cdp_payload",
            return_value=payload,
        ),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._process_command_lines_for_port",
            return_value=[cmdline],
        ),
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


def test_is_managed_endpoint_owned_uses_requested_endpoint() -> None:
    payload = {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9444/devtools/browser/x",
        "Browser": "Chrome/128.0.0.0",
        "User-Agent": "Mozilla/5.0 Chrome/128.0.0.0 Safari/537.36",
    }
    profile = _make_profile("/tmp/browser-profiles/test")
    with (
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_cdp_payload",
            return_value=payload,
        ) as mock_probe,
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._process_command_lines_for_port",
            return_value=["chrome --remote-debugging-port=9444 --user-data-dir=/tmp/browser-profiles/test"],
        ) as mock_lines,
    ):
        assert is_managed_endpoint_owned(profile, endpoint="http://127.0.0.1:9444") is True

    mock_probe.assert_called_once_with("http://127.0.0.1:9444")
    mock_lines.assert_called_once_with(9444)


def test_windows_process_command_lines_uses_utf8_and_monitors_non_ascii_paths() -> None:
    payload = json.dumps(
        ["chrome --remote-debugging-port=9444 --user-data-dir=C:/用户/测试 profile"],
        ensure_ascii=False,
    )
    completed = MagicMock(returncode=0, stdout=payload)
    with (
        patch("openjiuwen.harness.tools.browser_move.drivers.managed_browser.os.name", "nt"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.shutil.which",
            return_value="powershell",
        ),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.run",
            return_value=completed,
        ) as mock_run,
    ):
        lines = _process_command_lines_for_port(9444)

    assert lines == ["chrome --remote-debugging-port=9444 --user-data-dir=C:/用户/测试 profile"]
    _, kwargs = mock_run.call_args
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert "[Console]::OutputEncoding" in mock_run.call_args.args[0][-1]


def test_driver_endpoint_ownership_checks_process_alive_and_caches() -> None:
    driver = _make_driver()
    process = MagicMock()
    process.poll.return_value = None
    setattr(driver, "_process", process)
    setattr(driver, "_owns_process", True)
    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser.is_managed_endpoint_owned",
        return_value=True,
    ) as mock_owned:
        assert driver.is_endpoint_owned() is True
        assert driver.is_endpoint_owned() is True
        assert mock_owned.call_count == 1
        process.poll.return_value = 1
        assert driver.is_endpoint_owned() is False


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
