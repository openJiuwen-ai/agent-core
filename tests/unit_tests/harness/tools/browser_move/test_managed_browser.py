#!/usr/bin/env python
# coding: utf-8

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.harness.tools.browser_move.drivers.managed_browser import (
    ManagedBrowserDriver,
    _browser_guid_from_url,
    _read_devtools_listening_url,
    is_managed_endpoint_owned,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.profiles import (
    BrowserProfile,
)


def _make_profile(
    user_data_dir: str = ".",
    *,
    port: int = 9333,
    owner_id: str = "guid-1",
) -> BrowserProfile:
    return BrowserProfile(
        name="test-profile",
        driver_type="managed",
        cdp_url=f"http://127.0.0.1:{port}" if port > 0 else "",
        user_data_dir=user_data_dir,
        debug_port=port,
        host="127.0.0.1",
        cdp_owner_id=owner_id,
    )


def _write_listening_log(user_data_dir: Path, ws_url: str) -> None:
    (user_data_dir / ".devtools-listen.log").write_text(
        f"\nDevTools listening on {ws_url}\n",
        encoding="utf-8",
    )


def test_start_reuses_existing_endpoint_when_owned() -> None:
    driver = ManagedBrowserDriver(_make_profile())
    with (
        patch.object(driver, "_is_endpoint_ready", return_value=True),
        patch.object(driver, "is_endpoint_owned", return_value=True),
        patch("openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen") as mock_popen,
    ):
        endpoint = driver.start()

    assert endpoint == "http://127.0.0.1:9333"
    assert driver.owns_process is False
    mock_popen.assert_not_called()


def test_start_refuses_foreign_endpoint_on_pinned_port() -> None:
    driver = ManagedBrowserDriver(_make_profile())
    with (
        patch.object(driver, "_is_endpoint_ready", return_value=True),
        patch.object(driver, "is_endpoint_owned", return_value=False),
        patch("openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen") as mock_popen,
        pytest.raises(RuntimeError, match="occupied by another CDP endpoint"),
    ):
        driver.start()

    mock_popen.assert_not_called()


def test_start_auto_port_uses_zero_and_records_listening_guid(tmp_path: Path) -> None:
    profile = _make_profile(str(tmp_path / "profile"), port=0, owner_id="")
    driver = ManagedBrowserDriver(profile)
    process = MagicMock()
    process.poll.return_value = None
    ws_url = "ws://127.0.0.1:9444/devtools/browser/guid-auto"

    def fake_popen(args, **kwargs):
        _write_listening_log(tmp_path / "profile", ws_url)
        return process

    with (
        patch.object(driver, "_resolve_binary", return_value="C:/stub/chrome.exe"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen",
            side_effect=fake_popen,
        ) as mock_popen,
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_browser_guid",
            return_value="guid-auto",
        ),
    ):
        endpoint = driver.start()

    assert endpoint == "http://127.0.0.1:9444"
    assert profile.debug_port == 9444
    assert profile.cdp_url == "http://127.0.0.1:9444"
    assert profile.cdp_owner_id == "guid-auto"
    assert driver.owns_process is True
    assert "--remote-debugging-port=0" in mock_popen.call_args.args[0]


def test_start_pinned_port_records_listening_guid(tmp_path: Path) -> None:
    profile = _make_profile(str(tmp_path / "profile"), port=9555, owner_id="")
    driver = ManagedBrowserDriver(profile)
    process = MagicMock()
    process.poll.return_value = None
    ws_url = "ws://127.0.0.1:9555/devtools/browser/guid-pin"

    def fake_popen(args, **kwargs):
        _write_listening_log(tmp_path / "profile", ws_url)
        return process

    with (
        patch.object(driver, "_is_endpoint_ready", return_value=False),
        patch.object(driver, "_resolve_binary", return_value="C:/stub/chrome.exe"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen",
            side_effect=fake_popen,
        ) as mock_popen,
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_browser_guid",
            return_value="guid-pin",
        ),
    ):
        endpoint = driver.start()

    assert endpoint == "http://127.0.0.1:9555"
    assert profile.cdp_owner_id == "guid-pin"
    assert "--remote-debugging-port=9555" in mock_popen.call_args.args[0]


def test_start_raises_on_early_exit(tmp_path: Path) -> None:
    driver = ManagedBrowserDriver(_make_profile(str(tmp_path / "profile"), port=0, owner_id=""))
    process = MagicMock()
    process.poll.return_value = 3
    process.returncode = 3
    with (
        patch.object(driver, "_resolve_binary", return_value="C:/stub/chrome.exe"),
        patch(
            "openjiuwen.harness.tools.browser_move.drivers.managed_browser.subprocess.Popen",
            return_value=process,
        ),
        pytest.raises(RuntimeError, match="exited early with code 3"),
    ):
        driver.start()

    assert driver.owns_process is False
    assert getattr(driver, "_process") is None


def test_start_times_out_and_stops_process(tmp_path: Path) -> None:
    driver = ManagedBrowserDriver(_make_profile(str(tmp_path / "profile"), port=0, owner_id=""))
    process = MagicMock()
    process.poll.return_value = None
    with (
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
        driver.start(timeout_s=1.0)

    process.terminate.assert_called_once()


def test_devtools_listening_url_reads_ws_line(tmp_path: Path) -> None:
    log_path = tmp_path / "log"
    log_path.write_text("noise\nDevTools listening on ws://127.0.0.1:9444/devtools/browser/abc\n", encoding="utf-8")

    assert _read_devtools_listening_url(log_path) == "ws://127.0.0.1:9444/devtools/browser/abc"
    assert _read_devtools_listening_url(tmp_path / "missing") == ""


def test_browser_guid_from_url_extracts_browser_guid() -> None:
    assert _browser_guid_from_url("ws://127.0.0.1:9444/devtools/browser/abc-123") == "abc-123"
    assert _browser_guid_from_url("ws://127.0.0.1:9444/devtools/page/abc") == ""
    assert _browser_guid_from_url("") == ""


def test_is_managed_endpoint_owned_matches_recorded_guid() -> None:
    profile = _make_profile("/tmp/browser-profiles/test", owner_id="guid-1")
    owned_payload = {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/guid-1",
        "Browser": "Chrome/128.0.0.0",
    }
    foreign_payload = {
        "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/guid-2",
        "Browser": "Chrome/128.0.0.0",
    }
    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_cdp_payload",
        return_value=owned_payload,
    ):
        assert is_managed_endpoint_owned(profile) is True
    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_cdp_payload",
        return_value=foreign_payload,
    ):
        assert is_managed_endpoint_owned(profile) is False


def test_is_managed_endpoint_owned_rejects_legacy_profile_without_owner() -> None:
    profile = _make_profile("/tmp/browser-profiles/test", owner_id="")
    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_browser_guid",
        return_value="guid-1",
    ) as mock_probe:
        assert is_managed_endpoint_owned(profile) is False
    mock_probe.assert_not_called()


def test_is_managed_endpoint_owned_uses_requested_endpoint() -> None:
    profile = _make_profile("/tmp/browser-profiles/test", owner_id="guid-1")
    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._probe_cdp_payload",
        return_value={"webSocketDebuggerUrl": "ws://127.0.0.1:9444/devtools/browser/guid-1"},
    ) as mock_probe:
        assert is_managed_endpoint_owned(profile, endpoint="http://127.0.0.1:9444") is True

    mock_probe.assert_called_once_with("http://127.0.0.1:9444")


def test_stop_does_not_terminate_external_browser() -> None:
    driver = ManagedBrowserDriver(_make_profile())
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
    driver = ManagedBrowserDriver(_make_profile())
    driver.profile.browser_binary = str(chrome)

    assert driver._resolve_binary() == str(chrome)


def test_resolve_binary_autodetects_when_path_is_empty() -> None:
    driver = ManagedBrowserDriver(_make_profile())
    driver.profile.browser_binary = ""

    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._candidate_chrome_binaries",
        return_value=["detected-chrome"],
    ):
        assert driver._resolve_binary() == "detected-chrome"


def test_resolve_binary_does_not_fallback_for_invalid_explicit_path() -> None:
    driver = ManagedBrowserDriver(_make_profile())
    driver.profile.browser_binary = "C:/missing/chrome.exe"

    with patch(
        "openjiuwen.harness.tools.browser_move.drivers.managed_browser._candidate_chrome_binaries",
        return_value=["detected-chrome"],
    ):
        with pytest.raises(RuntimeError, match="Configured Chrome binary not found"):
            driver._resolve_binary()
