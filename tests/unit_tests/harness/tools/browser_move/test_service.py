#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Tests for BrowserService guardrails, retries, and worker conversation behavior."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import CallToolResult, ImageContent

from openjiuwen.harness.tools.browser_move.clients.stdio_client import BrowserMoveStdioClient
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import (
    BrowserInstanceConfig,
    BrowserRunGuardrails,
    build_playwright_mcp_config,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.profiles import BrowserProfile
from openjiuwen.harness.tools.browser_move.playwright_runtime.service import BrowserService

from openjiuwen.core.foundation.tool import McpServerConfig


def _make_service(*, retry_once: bool = False, runtime_cwd: str | None = None) -> BrowserService:
    mcp_cfg = McpServerConfig(
        server_id="test-playwright",
        server_name="test-playwright",
        server_path="stdio://playwright",
        client_type="stdio",
        params={"cwd": runtime_cwd or str(Path.cwd())},
    )
    return BrowserService(
        provider="openai",
        api_key="test-key",
        api_base="https://example.invalid/v1",
        model_name="test-model",
        mcp_cfg=mcp_cfg,
        guardrails=BrowserRunGuardrails(max_steps=3, max_failures=1, timeout_s=30, retry_once=retry_once),
    )


def _run(coro):
    return asyncio.run(coro)


async def _capture_initial_mcp_registration(service: BrowserService) -> dict:
    registered_params: list[dict] = []

    async def fake_add_mcp_server(config, *, tag: str):
        assert tag == "browser.service"
        registered_params.append(dict(config.params))
        return None

    with patch.object(service, "_acquire_registry_lease"), patch.object(
        service,
        "_ensure_managed_driver_started",
        AsyncMock(return_value=False),
    ), patch.object(service, "_ensure_screenshots_dir"), patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.browser_tools."
        "ensure_browser_runtime_client_patch"
    ), patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start",
        new=AsyncMock(),
    ), patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.service."
        "Runner.resource_mgr.add_mcp_server",
        new=AsyncMock(side_effect=fake_add_mcp_server),
    ), patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.service."
        "BROWSER_SERVICE_REGISTRY.activate_binding",
        return_value=False,
    ):
        await service.ensure_runtime_ready()

    assert len(registered_params) == 1
    return registered_params[0]


def test_failure_summary_is_reused_then_cleared() -> None:
    service = _make_service()
    observed_tasks: list[str] = []
    responses = [
        {
            "ok": False,
            "final": "Opened dashboard and attempted submit.",
            "page": {"url": "https://example.com/form", "title": "Form"},
            "screenshot": "screenshots/form.png",
            "error": "submit button not found",
        },
        {
            "ok": True,
            "final": "Submitted successfully.",
            "page": {"url": "https://example.com/done", "title": "Done"},
            "screenshot": None,
            "error": None,
        },
        {
            "ok": True,
            "final": "Confirmed completion.",
            "page": {"url": "https://example.com/done", "title": "Done"},
            "screenshot": None,
            "error": None,
        },
    ]

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del session_id, request_id
        observed_tasks.append(task)
        return responses[len(observed_tasks) - 1]

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ):
        first = _run(service.run_task(task="Submit onboarding form", session_id="session-1", request_id="req-1"))
        assert first["ok"] is False
        assert isinstance(first.get("failure_summary"), str)
        assert "submit button not found" in first["failure_summary"]
        assert "Previous failed attempt context:" not in observed_tasks[0]

        second = _run(service.run_task(task="Submit onboarding form", session_id="session-1", request_id="req-2"))
        assert second["ok"] is True
        assert second["failure_summary"] is None
        assert "Previous failed attempt context:" in observed_tasks[1]
        assert "submit button not found" in observed_tasks[1]

        third = _run(service.run_task(task="Submit onboarding form", session_id="session-1", request_id="req-3"))
        assert third["ok"] is True
        assert third["failure_summary"] is None
        assert "Previous failed attempt context:" not in observed_tasks[2]


def test_timeout_failure_generates_summary() -> None:
    service = _make_service()
    observed_tasks: list[str] = []
    calls = {"count": 0}

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del session_id, request_id
        observed_tasks.append(task)
        calls["count"] += 1
        if calls["count"] == 1:
            raise TimeoutError("simulated timeout")
        return {
            "ok": True,
            "final": "Recovered",
            "page": {"url": "https://example.com", "title": "Example"},
            "screenshot": None,
            "error": None,
        }

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ):
        failed = _run(service.run_task(task="Check status", session_id="session-timeout", request_id="req-timeout"))
        assert failed["ok"] is False
        assert "task_timeout:" in str(failed["error"])
        assert "task_timeout:" in str(failed["failure_summary"])

        recovered = _run(service.run_task(task="Check status", session_id="session-timeout", request_id="req-retry"))
        assert recovered["ok"] is True
        assert recovered["failure_summary"] is None
        assert len(observed_tasks) == 2
        assert "Previous failed attempt context:" in observed_tasks[1]


def test_retryable_runtime_error_retries_once() -> None:
    service = _make_service(retry_once=True)
    observed_tasks: list[str] = []
    calls = {"count": 0}
    restart_calls = {"count": 0}

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del session_id, request_id
        observed_tasks.append(task)
        calls["count"] += 1
        if calls["count"] == 1:
            return {
                "ok": False,
                "final": "### Error\nError: page.goto: Frame has been detached.",
                "page": {"url": "https://www.lazada.sg", "title": ""},
                "screenshot": None,
                "error": "tool execution failed",
            }
        return {
            "ok": True,
            "final": "Navigation recovered and task completed.",
            "page": {"url": "https://www.lazada.sg", "title": "Lazada"},
            "screenshot": None,
            "error": None,
        }

    async def fake_restart() -> None:
        restart_calls["count"] += 1
        return None

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ), patch.object(service, "_restart", fake_restart):
        result = _run(service.run_task(task="Open Lazada homepage", session_id="session-retry", request_id="req-retry"))
        assert result["ok"] is True
        assert result["attempt"] == 2
        assert result["failure_summary"] is None
        assert len(observed_tasks) == 2
        assert "Previous failed attempt context:" in observed_tasks[1]
        assert restart_calls["count"] == 1


def test_retry_attempts_share_one_task_timeout_budget() -> None:
    service = _make_service(retry_once=True)
    observed_timeouts: list[float] = []
    calls = 0

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(**kwargs):
        nonlocal calls
        del kwargs
        calls += 1
        if calls == 1:
            return {
                "ok": False,
                "final": "### Error\nError: page.goto: Frame has been detached.",
                "page": {"url": "", "title": ""},
                "screenshot": None,
                "error": "tool execution failed",
            }
        return {
            "ok": True,
            "final": "recovered",
            "page": {"url": "https://example.com", "title": "Example"},
            "screenshot": None,
            "error": None,
        }

    async def fake_wait_for(awaitable, timeout):
        observed_timeouts.append(float(timeout))
        return await awaitable

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ), patch.object(service, "_restart", AsyncMock()), patch.object(
        asyncio, "wait_for", fake_wait_for
    ):
        result = _run(
            service.run_task(
                task="Open example",
                session_id="session-shared-timeout",
                request_id="req-shared-timeout",
            )
        )

    assert result["ok"] is True
    assert calls == 2
    assert len(observed_timeouts) == 2
    assert observed_timeouts[1] <= observed_timeouts[0] <= 30.0


def test_max_iteration_failure_preserves_worker_output_without_progress_summary() -> None:
    service = _make_service()
    call_count = {"count": 0}

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del task, session_id, request_id
        call_count["count"] += 1
        return {
            "ok": False,
            "final": "Max iterations reached without completion",
            "page": {"url": "https://www.lazada.sg", "title": "Lazada"},
            "screenshot": None,
            "error": "max_iterations_reached",
        }

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ):
        result = _run(
            service.run_task(
                task="Add carbonara ingredients to cart",
                session_id="session-max-iter",
                request_id="req-max-iter",
            )
        )
        assert result["ok"] is False
        assert "Max iterations reached without completion" in result["final"]
        assert "Partial progress (recent tool steps):" not in result["final"]
        assert "Partial progress (recent tool steps):" not in str(result["failure_summary"])
        assert call_count["count"] == 1


def test_max_iteration_resume_requires_opt_in_guardrail() -> None:
    service = _make_service()
    service.guardrails.resume_on_max_iterations = True
    observed_tasks: list[str] = []
    call_count = {"count": 0}

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del session_id, request_id
        observed_tasks.append(task)
        call_count["count"] += 1
        if call_count["count"] == 1:
            return {
                "ok": False,
                "final": "Max iterations reached without completion",
                "page": {"url": "https://www.baidu.com", "title": "百度一下，你就知道"},
                "screenshot": None,
                "error": "max_iterations_reached",
            }
        return {
            "ok": True,
            "final": "Completed after continuation.",
            "page": {"url": "https://www.baidu.com", "title": "百度一下，你就知道"},
            "screenshot": None,
            "error": None,
        }

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ):
        result = _run(
            service.run_task(
                task="Open Baidu homepage",
                session_id="session-max-iter-resume",
                request_id="req-max-iter-resume",
            )
        )

    assert result["ok"] is True
    assert result["attempt"] == 2
    assert call_count["count"] == 2
    assert len(observed_tasks) == 2
    assert "Continuation context:" in observed_tasks[1]




def test_max_iteration_failure_includes_observed_tool_progress() -> None:
    service = _make_service()
    service._update_progress_from_tool_observation(
        session_id="session-progress",
        request_id="req-progress-1",
        tool_name="browser_click",
        tool_result={
            "message": "Clicked Add to cart",
            "page": {"url": "https://example.com/cart", "title": "Cart"},
        },
    )

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del task, session_id, request_id
        return {
            "ok": False,
            "final": "Max iterations reached without completion",
            "page": {"url": "https://example.com/cart", "title": "Cart"},
            "screenshot": None,
            "error": "max_iterations_reached",
        }

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ):
        result = _run(
            service.run_task(
                task="Add item to cart",
                session_id="session-progress",
                request_id="req-progress-1",
            )
        )

    assert result["ok"] is False
    assert "Known progress for continuation:" in str(result["failure_summary"])
    assert "Clicked Add to cart" in str(result["failure_summary"])
    assert result["progress_state"]["recent_tool_steps"][-1].startswith("browser_click:")


def test_structured_progress_is_reused_on_next_invocation() -> None:
    service = _make_service()
    observed_tasks: list[str] = []
    responses = [
        {
            "ok": False,
            "final": "Reached review page but coupon still not applied.",
            "page": {"url": "https://example.com/review", "title": "Review"},
            "screenshot": None,
            "error": "max_iterations_reached",
            "status": "partial",
            "progress": {
                "completed_steps": ["Opened cart", "Reached review page"],
                "remaining_steps": ["Apply coupon", "Submit order"],
                "next_step": "Open the coupon panel and apply the saved code",
                "missing_requirements": ["Coupon code not applied yet"],
            },
        },
        {
            "ok": True,
            "final": "Coupon applied and order submitted.",
            "page": {"url": "https://example.com/done", "title": "Done"},
            "screenshot": None,
            "error": None,
        },
    ]

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del session_id, request_id
        observed_tasks.append(task)
        return responses[len(observed_tasks) - 1]

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ):
        first = _run(service.run_task(task="Checkout cart", session_id="session-reuse", request_id="req-1"))
        second = _run(service.run_task(task="Checkout cart", session_id="session-reuse", request_id="req-2"))

    assert first["ok"] is False
    assert first["progress_state"]["status"] == "partial"
    assert "Opened cart" in first["progress_state"]["completed_steps"]
    assert second["ok"] is True
    assert second["failure_summary"] is None
    assert second["progress_state"] is None
    assert "Known progress for continuation:" in observed_tasks[1]
    assert "Opened cart" in observed_tasks[1]
    assert "Apply coupon" in observed_tasks[1]


def test_completed_status_overrides_false_ok_when_evidence_is_present() -> None:
    service = _make_service()

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del task, session_id, request_id
        return {
            "ok": False,
            "final": "The confirmation page shows order #12345.",
            "page": {"url": "https://example.com/done", "title": "Done"},
            "screenshot": None,
            "error": "worker_marked_incomplete",
            "status": "completed",
            "progress": {
                "completion_evidence": ["Confirmation page shows order #12345"],
                "missing_requirements": [],
            },
        }

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ):
        result = _run(service.run_task(task="Place order", session_id="session-complete", request_id="req-complete"))

    assert result["ok"] is True
    assert result["error"] is None
    assert result["failure_summary"] is None

def test_run_task_once_uses_fresh_worker_conversation_ids() -> None:
    service = _make_service()
    service.browser_agent = object()
    seen_conversation_ids: list[str] = []
    seen_request_ids: list[str] = []

    async def fake_run_agent(agent, inputs):
        del agent
        seen_conversation_ids.append(str(inputs["conversation_id"]))
        seen_request_ids.append(str(inputs["request_id"]))
        return {
            "output": (
                '{"ok": true, "final": "done", "page": {"url": "", "title": ""},'
                ' "screenshot": null, "error": null}'
            )
        }

    with patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.run_agent", fake_run_agent):
        first = _run(service.run_task_once(task="Open page", session_id="session-1", request_id="req-1"))
        second = _run(service.run_task_once(task="Open page", session_id="session-1", request_id="req-1"))

    assert first["ok"] is True
    assert second["ok"] is True
    assert len(seen_conversation_ids) == 2
    assert seen_conversation_ids[0] != seen_conversation_ids[1]
    assert all(isinstance(value, str) and value for value in seen_conversation_ids)
    assert seen_request_ids == ["req-1", "req-1"]


@pytest.mark.parametrize("image_input_supported", [False, True])
def test_worker_gets_screenshot_images_only_when_the_browser_model_accepts_images(
    image_input_supported: bool,
) -> None:
    # The worker that browser_task starts is a plain ReActAgent with no
    # BrowserRuntimeRail; the rail hands the service its image-support answer.
    service = _make_service()
    service.browser_agent = object()
    service.image_input_supported = image_input_supported
    client = BrowserMoveStdioClient(build_playwright_mcp_config())
    screenshot = CallToolResult(content=[ImageContent(type="image", data="iVBORw0KGgo=", mimeType="image/png")])
    client._session = SimpleNamespace(call_tool=AsyncMock(return_value=screenshot))
    worker_results = []

    async def worker_takes_screenshot(agent, inputs):
        del agent, inputs
        worker_results.append(await client.call_tool("browser_take_screenshot", {}))
        return {"output": '{"ok": true, "final": "done", "page": {"url": "", "title": ""}, "error": null}'}

    async def run_worker_then_call_outside_it():
        await service.run_task_once(task="Read the code on the page", session_id="session-1", request_id="req-1")
        return await client.call_tool("browser_take_screenshot", {})

    with patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.run_agent",
        worker_takes_screenshot,
    ):
        outside_result = _run(run_worker_then_call_outside_it())

    if image_input_supported:
        assert worker_results[0].data["multimodal"][0]["data_url"] == "data:image/png;base64,iVBORw0KGgo="
    else:
        assert worker_results[0] == "[image content: image/png, 12 base64 chars]"
    # Outside the worker run, the server config decides again.
    assert outside_result.data["multimodal"][0]["data_url"] == "data:image/png;base64,iVBORw0KGgo="


def test_ensure_managed_driver_started_reuses_healthy_existing_driver() -> None:
    async def _test():
        service = _make_service()
        setattr(service, "_driver_mode", "managed")
        healthy_driver = MagicMock()
        healthy_driver.is_endpoint_ready.return_value = True
        setattr(service, "_managed_driver", healthy_driver)

        with patch(
            "openjiuwen.harness.tools.browser_move.playwright_runtime.service.ManagedBrowserDriver"
        ) as mock_cls:
            await getattr(service, "_ensure_managed_driver_started")()

        assert getattr(service, "_managed_driver") is healthy_driver
        mock_cls.assert_not_called()

    _run(_test())


def test_ensure_managed_driver_started_replaces_stale_driver() -> None:
    async def _test():
        service = _make_service()
        setattr(service, "_driver_mode", "managed")
        stale_driver = MagicMock()
        stale_driver.is_endpoint_ready.return_value = False
        setattr(service, "_managed_driver", stale_driver)

        profile = BrowserProfile(
            name="jiuwenclaw",
            driver_type="managed",
            cdp_url="http://127.0.0.1:9333",
            user_data_dir=str(Path.cwd()),
            debug_port=9333,
            host="127.0.0.1",
        )
        new_driver = MagicMock()
        new_driver.start.return_value = "http://127.0.0.1:9333"
        profile_store = getattr(service, "_profile_store")

        with patch.object(profile_store, "get_profile", return_value=profile), patch.object(
            profile_store,
            "upsert_profile",
            side_effect=lambda browser_profile, select=False: browser_profile,
        ), patch(
            "openjiuwen.harness.tools.browser_move.playwright_runtime.service.ManagedBrowserDriver",
            return_value=new_driver,
        ):
            await getattr(service, "_ensure_managed_driver_started")()

        assert getattr(service, "_managed_driver") is new_driver
        new_driver.start.assert_called_once()

    _run(_test())


def test_ensure_runtime_ready_refreshes_mcp_binding_after_managed_browser_restart() -> None:
    async def _test():
        service = _make_service()
        setattr(service, "started", True)
        setattr(service, "_driver_mode", "managed")
        setattr(service, "_registered_cdp_endpoint", "http://127.0.0.1:9333")
        getattr(service, "_inject_cdp_endpoint")("http://127.0.0.1:9333")
        setattr(service, "_browser_agent", object())

        stale_driver = MagicMock()
        stale_driver.is_endpoint_ready.return_value = False
        setattr(service, "_managed_driver", stale_driver)

        profile = BrowserProfile(
            name="jiuwenclaw",
            driver_type="managed",
            cdp_url="http://127.0.0.1:9333",
            user_data_dir=str(Path.cwd()),
            debug_port=9333,
            host="127.0.0.1",
        )
        new_driver = MagicMock()
        new_driver.start.return_value = "http://127.0.0.1:9333"
        profile_store = getattr(service, "_profile_store")

        with patch.object(profile_store, "get_profile", return_value=profile), patch.object(
            profile_store,
            "upsert_profile",
            side_effect=lambda browser_profile, select=False: browser_profile,
        ), patch(
            "openjiuwen.harness.tools.browser_move.playwright_runtime.service.ManagedBrowserDriver",
            return_value=new_driver,
        ), patch.object(service, "_refresh_mcp_server_binding", AsyncMock()) as refresh_binding:
            await service.ensure_runtime_ready()

        refresh_binding.assert_awaited_once()
        assert getattr(service, "_managed_driver") is new_driver
        assert getattr(service, "_browser_agent") is None

    _run(_test())


def test_profile_store_defaults_to_runtime_workspace() -> None:
    expected_root = (Path.cwd() / "tmp-runtime-root").resolve()
    service = _make_service(runtime_cwd=str(expected_root))
    expected = expected_root / ".browser" / "profiles.json"
    assert getattr(service, "_profile_store").path.resolve() == expected


def test_validate_mcp_command_accepts_absolute_node_without_npx(tmp_path: Path) -> None:
    node = tmp_path / "Node Runtime" / ("node.exe" if os.name == "nt" else "node")
    node.parent.mkdir()
    node.write_text("test", encoding="utf-8")
    node.chmod(0o755)
    service = _make_service()
    service.mcp_cfg.params["command"] = str(node.resolve())

    with patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
        return_value=None,
    ):
        assert service._validate_mcp_command() == str(node.resolve())


def test_validate_mcp_command_reports_missing_configured_command() -> None:
    service = _make_service()
    service.mcp_cfg.params["command"] = "missing-playwright-command"

    with patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
        return_value=None,
    ), pytest.raises(RuntimeError, match="missing-playwright-command.*not found in PATH"):
        service._validate_mcp_command()


def test_ensure_runtime_ready_registers_expanded_tilde_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home_dir = tmp_path / "home"
    node = home_dir / "bin" / ("node.exe" if os.name == "nt" else "node")
    node.parent.mkdir(parents=True)
    node.write_text("test", encoding="utf-8")
    node.chmod(0o755)
    mcp_cwd = tmp_path / "mcp-cwd"
    mcp_cwd.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))

    service = _make_service(runtime_cwd=str(mcp_cwd))
    service.mcp_cfg.params["command"] = f"~/bin/{node.name}"

    registered_params = _run(_capture_initial_mcp_registration(service))

    expected_command = os.path.abspath(node)
    assert registered_params["command"] == expected_command
    assert service.mcp_cfg.params["command"] == expected_command
    assert registered_params["cwd"] == str(mcp_cwd)


def test_ensure_runtime_ready_registers_resolved_relative_command_with_custom_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup_cwd = tmp_path / "lookup-cwd"
    node = lookup_cwd / "bin" / ("node.exe" if os.name == "nt" else "node")
    node.parent.mkdir(parents=True)
    node.write_text("test", encoding="utf-8")
    node.chmod(0o755)
    mcp_cwd = tmp_path / "mcp-cwd"
    mcp_cwd.mkdir()
    monkeypatch.chdir(lookup_cwd)

    service = _make_service(runtime_cwd=str(mcp_cwd))
    relative_command = str(Path("bin") / node.name)
    service.mcp_cfg.params["command"] = relative_command

    registered_params = _run(_capture_initial_mcp_registration(service))

    expected_command = os.path.abspath(relative_command)
    assert registered_params["command"] == expected_command
    assert service.mcp_cfg.params["command"] == expected_command
    assert registered_params["cwd"] == str(mcp_cwd)
    assert Path(expected_command).parent != mcp_cwd


def test_build_managed_profile_defaults_user_data_dir_to_runtime_workspace() -> None:
    with patch.dict(os.environ, {"BROWSER_DRIVER": "managed"}, clear=False):
        expected_root = (Path.cwd() / "tmp-runtime-root").resolve()
        service = _make_service(runtime_cwd=str(expected_root))
    profile = getattr(service, "_build_managed_profile")()
    expected = expected_root / ".browser-profiles" / getattr(service, "_profile_name")
    assert Path(profile.user_data_dir).resolve() == expected


def test_build_managed_profile_prefers_instance_browser_binary() -> None:
    instance = BrowserInstanceConfig(
        driver_mode="managed",
        browser_binary="C:/configured/chrome.exe",
    )
    with patch.dict(
        os.environ,
        {"BROWSER_DRIVER": "managed", "BROWSER_MANAGED_BINARY": "C:/environment/chrome.exe"},
        clear=False,
    ):
        mcp_cfg = McpServerConfig(
            server_id="test-playwright",
            server_name="test-playwright",
            server_path="stdio://playwright",
            client_type="stdio",
            params={"cwd": str(Path.cwd())},
        )
        service = BrowserService(
            provider="openai",
            api_key="test-key",
            api_base="https://example.invalid/v1",
            model_name="test-model",
            mcp_cfg=mcp_cfg,
            guardrails=BrowserRunGuardrails(),
            instance=instance,
        )
        profile = service._build_managed_profile()

    assert profile.browser_binary == "C:/configured/chrome.exe"


def test_existing_profile_browser_binary_is_cleared_for_auto_detection() -> None:
    async def _test():
        service = _make_service()
        setattr(service, "_driver_mode", "managed")
        profile = BrowserProfile(
            name="jiuwenclaw",
            driver_type="managed",
            cdp_url="http://127.0.0.1:9333",
            browser_binary="C:/old/chrome.exe",
            user_data_dir=str(Path.cwd()),
            debug_port=9333,
            host="127.0.0.1",
        )
        new_driver = MagicMock()
        new_driver.start.return_value = "http://127.0.0.1:9333"
        profile_store = getattr(service, "_profile_store")

        with patch.dict(os.environ, {}, clear=True), patch.object(
            service,
            "_resolve_existing_cdp_profile",
            return_value=None,
        ), patch.object(
            profile_store,
            "get_profile",
            return_value=profile,
        ), patch.object(
            profile_store,
            "upsert_profile",
            side_effect=lambda browser_profile, select=False: browser_profile,
        ), patch(
            "openjiuwen.harness.tools.browser_move.playwright_runtime.service.ManagedBrowserDriver",
            return_value=new_driver,
        ):
            await service._ensure_managed_driver_started()

        assert profile.browser_binary == ""
        new_driver.start.assert_called_once()

    _run(_test())


def test_reset_stops_browser_without_eager_restart() -> None:
    async def _test():
        service = _make_service()
        service.started = True
        managed_driver = MagicMock()
        service._managed_driver = managed_driver
        service._heartbeat_task = asyncio.create_task(asyncio.sleep(60))

        with patch.object(service, "_remove_registered_mcp_server", AsyncMock()):
            await service.reset()

        managed_driver.stop.assert_called_once()
        assert service.started is False
        assert service._managed_driver is None
        assert service._heartbeat_task is None

    _run(_test())


def test_run_task_does_not_reset_browser_runtime_after_completion() -> None:
    service = _make_service()
    setattr(service, "_driver_mode", "managed")
    managed_driver = MagicMock()
    managed_driver.owns_process = True
    setattr(service, "_managed_driver", managed_driver)
    reset_calls = {"count": 0}

    async def fake_ensure_started() -> None:
        return None

    async def fake_run_task_once(*, task: str, session_id: str, request_id: str):
        del task, session_id, request_id
        return {
            "ok": True,
            "final": "done",
            "page": {"url": "https://www.baidu.com", "title": "Baidu"},
            "screenshot": None,
            "error": None,
        }

    async def fake_reset_browser_runtime() -> None:
        reset_calls["count"] += 1

    with patch.object(service, "ensure_started", fake_ensure_started), patch.object(
        service, "run_task_once", fake_run_task_once
    ), patch.object(service, "_reset_browser_runtime", fake_reset_browser_runtime):
        result = _run(service.run_task(task="Open Baidu", session_id="keep-after-task", request_id="req-keep"))

    assert result["ok"] is True
    assert reset_calls["count"] == 0


@pytest.mark.parametrize("output", ["Partial localized output", '{"ok": false, "final": "Partial"}'])
def test_structured_iteration_reason_reaches_browser_consumer(output):
    service = _make_service()
    service._browser_agent = MagicMock()
    with patch(
        "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.run_agent",
        new=AsyncMock(return_value={"output": output, "termination_reason": "max_iterations"}),
    ):
        result = _run(service._run_task_once(task="lookup", session_id="s", request_id="r"))
    assert service._is_max_iteration_result(result)
