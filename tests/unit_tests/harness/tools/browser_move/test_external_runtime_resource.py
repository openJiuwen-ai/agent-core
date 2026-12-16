# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for M2 external runtime resource integration in browser_move."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm.schema.config import ModelRequestConfig
from openjiuwen.core.foundation.runtime_resource import (
    RuntimeResourceError,
    RuntimeResourceLease,
    RuntimeResourceNonRetryableError,
    SessionRuntimeResourceRegistry,
)
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.harness.subagents.browser_agent import create_browser_agent
from openjiuwen.harness.tools.browser_move.playwright_runtime import (
    browser_tools,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime import (
    config as browser_config,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.browser_state_context_processor import (
    BrowserStateContextProcessor,
    BrowserStateContextProcessorConfig,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import (
    BROWSER_MCP_RETRY_POLICY_PARAM,
    BrowserInstanceConfig,
    BrowserRunGuardrails,
    RuntimeSettings,
    build_playwright_mcp_config,
    derive_scoped_mcp_ids,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import (
    BrowserAgentRuntime,
    _parse_browser_tabs_list,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.service import (
    BrowserService,
    ExternalNoticeDeliveryError,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.service_registry import (
    BROWSER_SERVICE_REGISTRY,
)
from tests.unit_tests.core.foundation.runtime_resource.fake_provider import (
    FakeNoticeEmitter,
    FakeProvider,
    registry_isolation,
)


@pytest.fixture(autouse=True)
def _isolate_registries():
    BROWSER_SERVICE_REGISTRY.clear()
    with registry_isolation():
        yield
    BROWSER_SERVICE_REGISTRY.clear()


def _ok_result() -> SimpleNamespace:
    return SimpleNamespace(is_ok=lambda: True)


def _make_fake_model() -> SimpleNamespace:
    return SimpleNamespace(
        model_client_config=SimpleNamespace(
            client_provider="openai",
            api_key="test-key",
            api_base="https://api.example.invalid/v1",
        ),
        model_config=ModelRequestConfig(model="test-model"),
    )


def _make_external_runtime(
    *,
    provider_name: str = "fake",
    owner_scope: str = "sess-a",
    slot_key: str = "sess-a",
    command: str = "npx",
    tmp_cwd: Path | None = None,
    retry_once: bool = True,
) -> BrowserAgentRuntime:
    _, server_id, server_name = derive_scoped_mcp_ids(slot_key, revision=0)
    mcp_cfg = McpServerConfig(
        server_id=server_id,
        server_name=server_name,
        server_path="stdio://playwright",
        client_type="stdio",
        params={
            "command": command,
            "args": ["@playwright/mcp", "--caps=vision"],
            "cwd": str(tmp_cwd or Path.cwd()),
        },
    )
    instance = BrowserInstanceConfig(
        key=slot_key,
        resource_provider=provider_name,
        owner_scope=owner_scope,
    )
    return BrowserAgentRuntime(
        provider="openai",
        api_key="test-key",
        api_base="https://api.example.invalid/v1",
        model_name="test-model",
        mcp_cfg=mcp_cfg,
        guardrails=BrowserRunGuardrails(retry_once=retry_once),
        instance=instance,
    )


def _make_fake_mcp_tool(responses: Dict[str, Any]):
    """Build an async get_mcp_tool dispatcher backed by per-tool callbacks/values."""

    async def _get_mcp_tool(*, name: str, **kwargs: Any):
        del kwargs
        spec = responses[name]

        async def _invoke(inputs: Dict[str, Any]) -> Any:
            if callable(spec):
                result = spec(inputs)
                if asyncio.iscoroutine(result):
                    return await result
                return result
            return spec

        return SimpleNamespace(invoke=_invoke)

    return _get_mcp_tool


def _healthy_mcp_responses(
    *,
    tabs_text: str = "### Open tabs\n- 0: (current) [Example](https://example.com)",
    url: str = "https://example.com",
    title: str = "Example",
    dom: str = "- document: Example [ref=e1]",
    tabs_meta: list[dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    meta_payload = json.dumps(
        {
            "ok": True,
            "url": url,
            "title": title,
            "tabs": tabs_meta if tabs_meta is not None else [{"index": 0, "url": url, "title": title, "active": True}],
            "page_position": {"scrollY": 0},
        }
    )
    return {
        "browser_tabs": {"result": tabs_text, "is_error": False},
        "browser_snapshot": {"result": dom, "is_error": False},
        "browser_run_code_unsafe": {"result": meta_payload, "is_error": False},
    }


# ---------------------------------------------------------------------------
# 1. Config anti-pollution, dual-ID isolation & create_browser_agent
# ---------------------------------------------------------------------------
class TestConfigAndBrowserAgentIsolation:
    def test_external_template_strips_conflicting_env_and_args_without_mutating_environ(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BROWSER_DRIVER", "extension")
        monkeypatch.setenv("PLAYWRIGHT_MCP_EXTENSION", "true")
        monkeypatch.setenv("PLAYWRIGHT_MCP_EXTENSION_TOKEN", "ext-secret")
        monkeypatch.setenv("PLAYWRIGHT_MCP_CDP_ENDPOINT", "http://bad:9222")
        monkeypatch.setenv("PLAYWRIGHT_CDP_HEADERS", "Authorization: bad")
        monkeypatch.setenv("PLAYWRIGHT_MCP_DEVICE", "iPhone 15")
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.local:8080")
        monkeypatch.setenv(
            "PLAYWRIGHT_MCP_ARGS",
            "--extension --cdp-endpoint=http://bad:9222 --cdp-header Auth:bad "
            "--config /tmp/old.json --user-data-dir /tmp/prof --headless --isolated --caps=pdf",
        )
        monkeypatch.setenv(
            "PLAYWRIGHT_MCP_ENV_JSON",
            json.dumps(
                {
                    "PLAYWRIGHT_MCP_CDP_ENDPOINT": "http://bad2:9222",
                    "PLAYWRIGHT_MCP_EXTENSION": "true",
                    "CUSTOM_SAFE_KEY": "ok",
                }
            ),
        )
        env_before = dict(os.environ)

        cfg = build_playwright_mcp_config(
            BrowserInstanceConfig(key="sess-a", resource_provider="fake", owner_scope="sess-a")
        )

        assert dict(os.environ) == env_before
        args = cfg.params["args"]
        for forbidden in (
            "--extension",
            "--cdp-endpoint",
            "--cdp-header",
            "--config",
            "--user-data-dir",
            "--headless",
            "--isolated",
            "http://bad:9222",
            "Auth:bad",
            "/tmp/old.json",
            "/tmp/prof",
        ):
            assert all(forbidden not in arg for arg in args)
        assert any(arg.startswith("--caps=") and "pdf" in arg for arg in args)

        env = cfg.params.get("env") or {}
        assert env.get("HTTP_PROXY") == "http://proxy.local:8080"
        assert env.get("CUSTOM_SAFE_KEY") == "ok"
        for forbidden_key in (
            "BROWSER_DRIVER",
            "PLAYWRIGHT_MCP_EXTENSION",
            "PLAYWRIGHT_MCP_EXTENSION_TOKEN",
            "PLAYWRIGHT_MCP_CDP_ENDPOINT",
            "PLAYWRIGHT_CDP_HEADERS",
            "PLAYWRIGHT_MCP_DEVICE",
        ):
            assert forbidden_key not in env

    def test_derive_scoped_mcp_ids_isolates_slot_and_revision(self) -> None:
        s1, id1, name1 = derive_scoped_mcp_ids("tenant::sess-a", revision=1)
        s2, id2, name2 = derive_scoped_mcp_ids("tenant::sess-a", revision=2)
        s3, id3, name3 = derive_scoped_mcp_ids("tenant::sess-b", revision=1)
        # Length prefix prevents delimiter collision with '#'
        _, id_hash_a, _ = derive_scoped_mcp_ids("a#1", revision=2)
        _, id_hash_b, _ = derive_scoped_mcp_ids("a", revision=12)

        assert len({s1, s2, s3}) == 3
        assert len({id1, id2, id3}) == 3
        assert len({name1, name2, name3}) == 3
        assert id_hash_a != id_hash_b

        with pytest.raises(ValueError):
            derive_scoped_mcp_ids("   ")

    def test_create_browser_agent_isolates_shared_settings_and_requires_scope(self) -> None:
        shared_cfg = McpServerConfig(
            server_id="playwright_official_stdio",
            server_name="playwright-official",
            server_path="stdio://playwright",
            client_type="stdio",
            params={
                "command": "npx",
                "args": ["--extension", "--caps=vision"],
                "env": {"PLAYWRIGHT_MCP_EXTENSION": "true", "HTTP_PROXY": "http://p"},
            },
        )
        shared_settings = RuntimeSettings(
            provider="openai",
            api_key="k",
            api_base="https://api.example.invalid",
            model_name="m",
            mcp_cfg=shared_cfg,
            guardrails=BrowserRunGuardrails(),
            instance=BrowserInstanceConfig(
                resource_provider="fake",
                scope_namespace="tenant-1",
            ),
        )
        original_snapshot = copy.deepcopy(shared_settings)
        captured_runtimes: list[dict[str, Any]] = []

        def _fake_runtime(**kwargs: Any):
            captured_runtimes.append(kwargs)
            return SimpleNamespace(
                acquire_task_resources=AsyncMock(),
                release_task_resources=AsyncMock(),
                service=SimpleNamespace(mcp_cfg=kwargs["mcp_cfg"]),
            )

        with (
            patch(
                "openjiuwen.harness.subagents.browser_agent.BrowserAgentRuntime",
                side_effect=_fake_runtime,
            ),
            patch(
                "openjiuwen.harness.subagents.browser_agent.build_browser_runtime_tools",
                return_value=[],
            ),
            patch(
                "openjiuwen.harness.subagents.browser_agent.create_deep_agent",
                side_effect=lambda **kw: SimpleNamespace(
                    register_task_resource_cleanup=MagicMock(),
                    ability_manager=MagicMock(),
                ),
            ),
        ):
            create_browser_agent(_make_fake_model(), settings=shared_settings, parent_session_id="sess-A")
            create_browser_agent(_make_fake_model(), settings=shared_settings, parent_session_id="sess-B")

            with pytest.raises(RuntimeResourceError, match="Missing owner_scope/slot_key"):
                create_browser_agent(_make_fake_model(), settings=shared_settings, parent_session_id="   ")

        # Shared settings & shared mcp_cfg must remain untouched.
        assert shared_settings.mcp_cfg.server_id == original_snapshot.mcp_cfg.server_id
        assert shared_settings.mcp_cfg.server_name == original_snapshot.mcp_cfg.server_name
        assert shared_settings.mcp_cfg.params == original_snapshot.mcp_cfg.params
        assert shared_settings.instance == original_snapshot.instance

        rt_a, rt_b = captured_runtimes
        assert rt_a["instance"].owner_scope == "tenant-1::sess-A"
        assert rt_a["instance"].key == "tenant-1::sess-A"
        assert rt_b["instance"].owner_scope == "tenant-1::sess-B"
        assert rt_b["instance"].key == "tenant-1::sess-B"
        assert rt_a["mcp_cfg"].server_id != rt_b["mcp_cfg"].server_id
        assert rt_a["mcp_cfg"].server_name != rt_b["mcp_cfg"].server_name
        assert "--extension" not in rt_a["mcp_cfg"].params["args"]
        assert "PLAYWRIGHT_MCP_EXTENSION" not in (rt_a["mcp_cfg"].params.get("env") or {})

    @pytest.mark.asyncio
    async def test_browser_tool_scope_prepares_and_cleans_up_in_reverse_order(self) -> None:
        order: list[str] = []
        fake_tool = SimpleNamespace(card=SimpleNamespace(name="browser_probe_interactives"))

        class _FakeAbilityMgr:
            def add_ability(self, card: Any, tool: Any) -> None:
                del tool
                order.append(f"add_ability:{card.name}")

            def remove(self, name: str) -> None:
                order.append(f"remove_mcp:{name}")

            def remove_ability(self, name: str) -> None:
                order.append(f"remove_ability:{name}")

        prepares: list[Any] = []
        cleanups: list[Any] = []

        class _FakeAgent:
            def __init__(self) -> None:
                self.ability_manager = _FakeAbilityMgr()

            def register_task_resource_cleanup(self, cleanup: Any, *, prepare: Any = None) -> None:
                if prepare is not None:
                    prepares.append(prepare)
                cleanups.append(cleanup)

        async def _acquire() -> None:
            order.append("acquire_task_resources")

        async def _release() -> None:
            order.append("release_task_resources")

        mcp_cfg = McpServerConfig(
            server_id="playwright_official_stdio__s1",
            server_name="playwright-official-s1",
            server_path="stdio://playwright",
            client_type="stdio",
            params={"command": "npx", "args": []},
        )
        settings = RuntimeSettings(
            provider="openai",
            api_key="k",
            api_base="https://api.example.invalid",
            model_name="m",
            mcp_cfg=mcp_cfg,
            guardrails=BrowserRunGuardrails(),
            instance=BrowserInstanceConfig(resource_provider="fake"),
        )
        fake_backend = SimpleNamespace(
            acquire_task_resources=_acquire,
            release_task_resources=_release,
            service=SimpleNamespace(
                mcp_cfg=McpServerConfig(
                    server_id="playwright_official_stdio__s_rev1",
                    server_name="playwright-official-s_rev1",
                    server_path="stdio://playwright",
                    client_type="stdio",
                    params={},
                )
            ),
        )
        with (
            patch("openjiuwen.harness.subagents.browser_agent.BrowserAgentRuntime", return_value=fake_backend),
            patch("openjiuwen.harness.subagents.browser_agent.build_browser_runtime_tools", return_value=[fake_tool]),
            patch(
                "openjiuwen.harness.subagents.browser_agent.BrowserOffloadRecallTool",
                return_value=SimpleNamespace(card=SimpleNamespace(name="browser_offload_recall")),
            ),
            patch("openjiuwen.harness.subagents.browser_agent.create_deep_agent", return_value=_FakeAgent()),
        ):
            create_browser_agent(_make_fake_model(), settings=settings, parent_session_id="sess-tool")

        for fn in prepares:
            await fn()
        for fn in reversed(cleanups):
            await fn()

        assert order == [
            "acquire_task_resources",
            "add_ability:browser_probe_interactives",
            "add_ability:browser_offload_recall",
            "remove_mcp:playwright-official-s_rev1",
            "remove_ability:browser_probe_interactives",
            "remove_ability:browser_offload_recall",
            "release_task_resources",
        ]


# ---------------------------------------------------------------------------
# 2. Full lifecycle loop, cancellation, command check, direct run & identity
# ---------------------------------------------------------------------------
class TestExternalLifecycleAndReadiness:
    @pytest.mark.asyncio
    async def test_full_lifecycle_redacted_identity_no_managed_driver_and_custom_command(self, tmp_path: Path) -> None:
        provider = FakeProvider("fake")
        provider.script_acquire(
            {
                "lease_id": "cloud-b7",
                "use_id": "use-1",
                "revision": 1,
                "extra_args": ("--config", str(tmp_path / "secret-cfg.json")),
                "env": {"NODE_EXTRA_CA_CERTS": str(tmp_path / "ca.pem")},
            }
        )
        SessionRuntimeResourceRegistry.register("fake", provider)

        fake_node = tmp_path / "fake-node.exe"
        fake_node.write_text("stub", encoding="utf-8")
        if os.name != "nt":
            fake_node.chmod(0o755)

        runtime = _make_external_runtime(
            provider_name="fake",
            owner_scope="sess-a",
            slot_key="sess-a",
            command=str(fake_node),
            tmp_cwd=tmp_path,
        )
        added_cfgs: list[McpServerConfig] = []
        removed_ids: list[str] = []

        async def _add_mcp(cfg: McpServerConfig, **kwargs: Any):
            del kwargs
            added_cfgs.append(copy.deepcopy(cfg))
            return _ok_result()

        async def _remove_mcp(*, server_id: str, **kwargs: Any):
            del kwargs
            removed_ids.append(server_id)

        with (
            patch.object(
                runtime.service,
                "_ensure_managed_driver_started",
                AsyncMock(side_effect=AssertionError("managed driver must not start")),
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                side_effect=_add_mcp,
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                side_effect=_remove_mcp,
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
            patch.object(runtime.service, "_start_heartbeat", MagicMock()),
        ):
            await runtime.acquire_task_resources()
            await runtime.ensure_runtime_ready()
            # Calling ensure_runtime_ready again once delivered is a fast no-op.
            await runtime.ensure_runtime_ready()

            identity = runtime.service.lifecycle_identity
            assert identity.cdp_endpoint == "provider:fake"
            assert identity.user_data_dir == "provider:fake"
            assert identity.owner_scope == "sess-a"
            assert "secret-cfg.json" not in repr(identity)
            assert not (tmp_path / ".browser" / "profiles.json").exists()

            assert len(added_cfgs) == 1
            assert added_cfgs[0].params[BROWSER_MCP_RETRY_POLICY_PARAM] == "read_only_once"
            assert "--config" in added_cfgs[0].params["args"]
            assert added_cfgs[0].params["env"]["NODE_EXTRA_CA_CERTS"] == str(tmp_path / "ca.pem")

            await runtime.release_task_resources()

        assert removed_ids == [added_cfgs[0].server_id]
        assert provider.event_names() == [
            "acquire",
            "instance_created",
            "acquired",
            "mark_ready",
            "finish_use",
        ]

    @pytest.mark.asyncio
    async def test_cancellation_during_readiness_still_releases_and_finishes_use(self, tmp_path: Path) -> None:
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)
        runtime = _make_external_runtime(tmp_cwd=tmp_path)

        async def _cancel_tabs(_inputs: Dict[str, Any]) -> Any:
            raise asyncio.CancelledError()

        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ) as mock_remove,
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool({"browser_tabs": _cancel_tabs}),
            ),
        ):
            await runtime.acquire_task_resources()
            with pytest.raises(asyncio.CancelledError):
                await runtime.ensure_runtime_ready()
            await runtime.release_task_resources()

        assert mock_remove.await_count >= 1
        assert provider.is_delivered("sess-a") is False
        assert provider.current_use_id("sess-a") is None
        assert "mark_ready" not in provider.event_names()
        assert "finish_use" in provider.event_names()

    @pytest.mark.asyncio
    async def test_direct_run_browser_task_finishes_use_and_disables_whole_task_retry(self, tmp_path: Path) -> None:
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)
        runtime = _make_external_runtime(tmp_cwd=tmp_path, retry_once=True)

        run_once_mock = AsyncMock(
            return_value={
                "ok": False,
                "final": "",
                "page": {"url": "https://example.com", "title": "Example"},
                "screenshot": None,
                "error": "stream closed",
            }
        )
        restart_mock = AsyncMock()
        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
            patch.object(runtime.service, "_start_heartbeat", MagicMock()),
            patch.object(runtime.service, "ensure_started", AsyncMock()),
            patch.object(runtime.service, "run_task_once", run_once_mock),
            patch.object(runtime.service, "_restart", restart_mock),
        ):
            result = await runtime.run_browser_task("click submit", session_id="s1")

        assert result["ok"] is False
        assert run_once_mock.await_count == 1
        assert restart_mock.await_count == 0
        assert provider.current_use_id("sess-a") is None
        assert provider.event_names()[-1] == "finish_use"


# ---------------------------------------------------------------------------
# 3. Readiness checks (T07) & bounded single replacement
# ---------------------------------------------------------------------------
class TestReadinessValidationAndReplacement:
    @pytest.mark.parametrize(
        "scenario,responses",
        [
            (
                "tabs_is_error",
                {"browser_tabs": {"result": "CDP disconnected", "is_error": True}},
            ),
            (
                "tabs_empty",
                {"browser_tabs": {"result": "### Open tabs\n", "is_error": False}},
            ),
            (
                "capture_not_ok",
                {
                    "browser_tabs": {"result": "- 0: (current) [T](https://x)", "is_error": False},
                    "browser_snapshot": {"result": "snap error", "is_error": True},
                    "browser_run_code_unsafe": {
                        "result": json.dumps({"ok": True, "url": "https://x", "tabs": [{"url": "https://x"}]}),
                        "is_error": False,
                    },
                },
            ),
            (
                "capture_ok_but_empty_tabs",
                {
                    "browser_tabs": {"result": "- 0: (current) [T](https://x)", "is_error": False},
                    "browser_snapshot": {"result": "- document", "is_error": False},
                    "browser_run_code_unsafe": {
                        "result": json.dumps({"ok": True, "url": "https://x", "tabs": []}),
                        "is_error": False,
                    },
                },
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_unready_browser_never_marks_ready_and_replaces_at_most_once(
        self, tmp_path: Path, scenario: str, responses: Dict[str, Any]
    ) -> None:
        del scenario
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)
        runtime = _make_external_runtime(tmp_cwd=tmp_path)

        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(responses),
            ),
        ):
            await runtime.acquire_task_resources()
            with pytest.raises(RuntimeError):
                await runtime.ensure_runtime_ready()
            await runtime.release_task_resources()

        assert "mark_ready" not in provider.event_names()
        # Bounded to at most 1 replacement (2 acquires total, 1 invalidate).
        assert provider.event_names().count("acquire") == 2
        assert provider.event_names().count("invalidate") == 1
        assert provider.current_use_id("sess-a") is None
        assert BROWSER_SERVICE_REGISTRY.find_identities_by_owner_scope("sess-a") == ()

    @pytest.mark.asyncio
    async def test_undelivered_first_failure_replaces_once_without_leaking_registry_identity(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)
        runtime = _make_external_runtime(tmp_cwd=tmp_path)

        tabs_calls = 0

        def _tabs_side_effect(_inputs: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal tabs_calls
            tabs_calls += 1
            if tabs_calls == 1:
                return {"result": "", "is_error": False}
            return {"result": "- 0: (current) [Blank](about:blank)", "is_error": False}

        responses = _healthy_mcp_responses(url="about:blank", title="")
        responses["browser_tabs"] = _tabs_side_effect

        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ) as mock_remove,
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(responses),
            ),
            patch.object(runtime.service, "_start_heartbeat", MagicMock()),
        ):
            await runtime.acquire_task_resources()
            first_identity = runtime.service.lifecycle_identity
            await runtime.ensure_runtime_ready()
            second_identity = runtime.service.lifecycle_identity

            assert second_identity.server_id != first_identity.server_id
            # Old identity must have been released; only new identity remains.
            assert BROWSER_SERVICE_REGISTRY.find_identities_by_owner_scope("sess-a") == (second_identity,)

            # Single release_task_resources must drop ref count to 0 and clean new MCP.
            await runtime.release_task_resources()

        assert BROWSER_SERVICE_REGISTRY.find_identities_by_owner_scope("sess-a") == ()
        assert provider.is_delivered("sess-a") is True
        assert mock_remove.await_count == 2

    @pytest.mark.asyncio
    async def test_previously_delivered_failure_never_invalidates_binding(self, tmp_path: Path) -> None:
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)
        # Pre-deliver an instance on sess-a so previously_delivered=True on next acquire.
        first_rt = _make_external_runtime(tmp_cwd=tmp_path)
        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
            patch.object(first_rt.service, "_start_heartbeat", MagicMock()),
        ):
            await first_rt.acquire_task_resources()
            await first_rt.ensure_runtime_ready()
            await first_rt.release_task_resources()

        bound_lease_id = provider.binding_lease_id("sess-a")
        second_rt = _make_external_runtime(tmp_cwd=tmp_path)
        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(side_effect=RuntimeError("transient connect error")),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
        ):
            await second_rt.acquire_task_resources()
            with pytest.raises(RuntimeError, match="transient connect error"):
                await second_rt.ensure_runtime_ready()
            await second_rt.release_task_resources()

        assert "invalidate" not in provider.event_names()
        assert provider.binding_lease_id("sess-a") == bound_lease_id

    @pytest.mark.asyncio
    async def test_non_retryable_error_fails_immediately_without_replacement(self, tmp_path: Path) -> None:
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)
        runtime = _make_external_runtime(tmp_cwd=tmp_path)

        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(side_effect=RuntimeResourceNonRetryableError("auth failed")),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
        ):
            await runtime.acquire_task_resources()
            with pytest.raises(RuntimeResourceNonRetryableError, match="auth failed"):
                await runtime.ensure_runtime_ready()
            await runtime.release_task_resources()

        assert "invalidate" not in provider.event_names()
        assert provider.event_names().count("acquire") == 1


# ---------------------------------------------------------------------------
# 4. Recreated notice confirmation & context injection (T06)
# ---------------------------------------------------------------------------
class TestRecreatedNoticeConfirmation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("emitter_setup", ["missing", "returns_false", "raises"])
    async def test_unconfirmed_notice_aborts_delivery_and_keeps_pending_notice(
        self, tmp_path: Path, emitter_setup: str
    ) -> None:
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)

        # Deliver initial instance and simulate expiry.
        rt0 = _make_external_runtime(tmp_cwd=tmp_path)
        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
            patch.object(rt0.service, "_start_heartbeat", MagicMock()),
        ):
            await rt0.acquire_task_resources()
            await rt0.ensure_runtime_ready()
            await rt0.release_task_resources()

        provider.simulate_expired("sess-a", notice_id="notice-99", message="session recreated")

        if emitter_setup == "returns_false":
            SessionRuntimeResourceRegistry.register_notice_emitter(FakeNoticeEmitter(result=False))
        elif emitter_setup == "raises":
            SessionRuntimeResourceRegistry.register_notice_emitter(
                FakeNoticeEmitter(result=RuntimeError("push failed"))
            )

        rt1 = _make_external_runtime(tmp_cwd=tmp_path)
        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
        ):
            await rt1.acquire_task_resources()
            with pytest.raises(ExternalNoticeDeliveryError):
                await rt1.ensure_runtime_ready()
            await rt1.release_task_resources()

        assert provider.pending_notice_id("sess-a") == "notice-99"
        assert provider.is_delivered("sess-a") is False
        # Healthy rebuilt cloud instance must NOT have been invalidated due to emitter failure.
        assert "invalidate" not in provider.event_names()

    @pytest.mark.asyncio
    async def test_confirmed_notice_marks_ready_and_injects_context_block(self, tmp_path: Path) -> None:
        provider = FakeProvider("fake")
        emitter = FakeNoticeEmitter(result=True)
        SessionRuntimeResourceRegistry.register("fake", provider)
        SessionRuntimeResourceRegistry.register_notice_emitter(emitter)

        # Deliver initial instance and simulate expiry.
        rt0 = _make_external_runtime(tmp_cwd=tmp_path)
        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
            patch.object(rt0.service, "_start_heartbeat", MagicMock()),
        ):
            await rt0.acquire_task_resources()
            await rt0.ensure_runtime_ready()
            await rt0.release_task_resources()

        provider.simulate_expired("sess-a", notice_id="notice-100", message="Cloud browser was recreated.")
        rt1 = _make_external_runtime(tmp_cwd=tmp_path)
        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                AsyncMock(),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
            patch.object(rt1.service, "_start_heartbeat", MagicMock()),
        ):
            await rt1.acquire_task_resources()
            await rt1.ensure_runtime_ready()
            state = await rt1.capture_browser_state()
            await rt1.release_task_resources()

        assert emitter.calls == [("sess-a", "sess-a", "notice-100", "Cloud browser was recreated.")]
        assert provider.pending_notice_id("sess-a") is None
        assert provider.is_delivered("sess-a") is True
        assert state["recreated_notice"] == "Cloud browser was recreated."

        processor = BrowserStateContextProcessor(BrowserStateContextProcessorConfig(provider=rt1))
        formatted_with_notice = processor._format_state_text(state)
        assert "<browser_recreated_notice>" in formatted_with_notice
        assert "Cloud browser was recreated." in formatted_with_notice

        plain_state = {k: v for k, v in state.items() if k != "recreated_notice"}
        formatted_plain = processor._format_state_text(plain_state)
        assert "<browser_recreated_notice>" not in formatted_plain


# ---------------------------------------------------------------------------
# 5. Owner-scope batch local MCP close & zero vendor coupling (T10 / T12)
# ---------------------------------------------------------------------------
class TestOwnerScopeBatchCloseAndBoundaries:
    @pytest.mark.asyncio
    async def test_close_mcp_bindings_for_owner_only_closes_matching_owner(self, tmp_path: Path) -> None:
        provider = FakeProvider("fake")
        SessionRuntimeResourceRegistry.register("fake", provider)
        rt_alice = _make_external_runtime(owner_scope="team-a", slot_key="team-a::alice", tmp_cwd=tmp_path)
        rt_bob = _make_external_runtime(owner_scope="team-a", slot_key="team-a::bob", tmp_cwd=tmp_path)
        rt_other = _make_external_runtime(owner_scope="team-b", slot_key="team-b::carol", tmp_cwd=tmp_path)

        removed: list[str] = []

        async def _remove(*, server_id: str, **kwargs: Any):
            del kwargs
            removed.append(server_id)

        with (
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.shutil.which",
                return_value="/usr/bin/npx",
            ),
            patch("openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.start", AsyncMock()),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.add_mcp_server",
                AsyncMock(return_value=_ok_result()),
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.service.Runner.resource_mgr.remove_mcp_server",
                side_effect=_remove,
            ),
            patch(
                "openjiuwen.harness.tools.browser_move.playwright_runtime.runtime.Runner.resource_mgr.get_mcp_tool",
                side_effect=_make_fake_mcp_tool(_healthy_mcp_responses()),
            ),
            patch.object(rt_alice.service, "_start_heartbeat", MagicMock()),
            patch.object(rt_bob.service, "_start_heartbeat", MagicMock()),
            patch.object(rt_other.service, "_start_heartbeat", MagicMock()),
        ):
            for rt in (rt_alice, rt_bob, rt_other):
                await rt.acquire_task_resources()
                await rt.ensure_runtime_ready()
                browser_tools._client_registry[rt.service.mcp_cfg.server_id] = object()

            assert len(BROWSER_SERVICE_REGISTRY.find_server_ids_by_owner_scope("team-a")) == 2
            closed = await BrowserService.close_mcp_bindings_for_owner("team-a")
            assert closed == 2
            assert set(removed) == {rt_alice.service.mcp_cfg.server_id, rt_bob.service.mcp_cfg.server_id}
            assert rt_alice.service.started is False
            assert rt_bob.service.started is False
            assert rt_other.service.started is True
            assert browser_tools.get_registered_client(rt_alice.service.mcp_cfg.server_id) is None
            assert browser_tools.get_registered_client(rt_bob.service.mcp_cfg.server_id) is None
            assert browser_tools.get_registered_client(rt_other.service.mcp_cfg.server_id) is not None
            # Must NEVER invoke remote provider release.
            assert not any(e["event"].startswith("release_") for e in provider.events)

            await rt_other.release_task_resources()

    def test_tabs_parser_rejects_empty_and_parses_live_tabs(self) -> None:
        assert _parse_browser_tabs_list([]) == []
        assert _parse_browser_tabs_list([{}]) == []
        assert _parse_browser_tabs_list("") == []
        assert _parse_browser_tabs_list("### Open tabs\n") == []
        assert _parse_browser_tabs_list("No open tabs") == []

        parsed = _parse_browser_tabs_list(
            "### Open tabs\n- 0: (current) [Home](https://a.test)\n- 1: [Docs](https://b.test)"
        )
        assert len(parsed) == 2
        assert parsed[0]["current"] is True
        assert parsed[0]["url"] == "https://a.test"

    def test_m2_base_modules_contain_zero_vendor_tokens(self) -> None:
        from openjiuwen.harness.subagents import browser_agent
        from openjiuwen.harness.tools.browser_move.clients import stdio_client
        from openjiuwen.harness.tools.browser_move.playwright_runtime import (
            browser_state_context_processor,
            service_registry,
        )
        from openjiuwen.harness.tools.browser_move.playwright_runtime import (
            runtime as browser_runtime_mod,
        )
        from openjiuwen.harness.tools.browser_move.playwright_runtime import (
            service as browser_service_mod,
        )

        modules = [
            browser_config,
            browser_agent,
            service_registry,
            browser_tools,
            browser_service_mod,
            browser_runtime_mod,
            browser_state_context_processor,
            stdio_client,
        ]
        for mod in modules:
            text = Path(inspect.getfile(mod)).read_text(encoding="utf-8").lower()
            for token in ("agentarts", "huaweicloud", "jiuwenswarm", "automation_stream"):
                assert token not in text, f"Forbidden token {token!r} found in {mod.__name__}"

    @pytest.mark.asyncio
    async def test_relative_mcp_command_resolves_against_configured_cwd_legacy_and_external(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sys

        exe = Path(sys.executable).resolve()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PLAYWRIGHT_RUNTIME_MCP_CWD", str(exe.parent))
        monkeypatch.setenv("PLAYWRIGHT_MCP_COMMAND", f"./{exe.name}")
        monkeypatch.setenv("BROWSER_DRIVER", "remote")

        # 1. Legacy remote path
        legacy_cfg = browser_config.build_playwright_mcp_config()
        legacy_service = BrowserService(
            provider="openai",
            api_key="sk-test",
            api_base="https://api.example.com/v1",
            model_name="gpt-4o-mini",
            mcp_cfg=legacy_cfg,
            guardrails=BrowserRunGuardrails(),
        )

        class _ReachedPatch(Exception):
            pass

        with (
            patch.object(legacy_service, "_acquire_registry_lease"),
            patch.object(
                browser_tools,
                "ensure_browser_runtime_client_patch",
                side_effect=_ReachedPatch,
            ),
        ):
            with pytest.raises(_ReachedPatch):
                await legacy_service.ensure_runtime_ready()
        assert Path(legacy_service.mcp_cfg.params["command"]).resolve() == exe

        # 2. External resource provider path
        provider = FakeProvider(name="fake-rel-cmd")
        provider.script_acquire({"command": f"./{exe.name}", "extra_args": ("--flag",)})
        SessionRuntimeResourceRegistry.register("fake-rel-cmd", provider)
        ext_instance = BrowserInstanceConfig(
            key="s-rel",
            resource_provider="fake-rel-cmd",
            owner_scope="s-rel",
        )
        ext_cfg = browser_config.build_playwright_mcp_config(ext_instance)
        ext_service = BrowserService(
            provider="openai",
            api_key="sk-test",
            api_base="https://api.example.com/v1",
            model_name="gpt-4o-mini",
            mcp_cfg=ext_cfg,
            guardrails=BrowserRunGuardrails(),
            instance=ext_instance,
        )
        with (
            patch.object(ext_service, "_acquire_registry_lease"),
            patch.object(
                browser_tools,
                "ensure_browser_runtime_client_patch",
                side_effect=_ReachedPatch,
            ),
        ):
            with pytest.raises(_ReachedPatch):
                await ext_service.ensure_runtime_ready()
        assert Path(ext_service.mcp_cfg.params["command"]).resolve() == exe

        # 3. Bare command stays unchanged for PATH lookup
        bare_cmd, is_path_like = browser_config.resolve_mcp_command("npx", cwd=str(exe.parent))
        assert bare_cmd == "npx"
        assert is_path_like is False

    @pytest.mark.asyncio
    async def test_recreated_notice_fallback_id_stable_across_mark_ready_retry(self) -> None:
        provider = FakeProvider(name="fake-notice-fallback")
        emitter = FakeNoticeEmitter()
        SessionRuntimeResourceRegistry.register("fake-notice-fallback", provider)
        SessionRuntimeResourceRegistry.register_notice_emitter(emitter)

        provider.script_acquire(
            {
                "lease_id": "secret-lease-uuid-001",
                "use_id": "use-attempt-1",
                "revision": 2,
                "recreated_notice": "Browser recreated after idle timeout.",
                "metadata": {},
            },
            {
                "lease_id": "secret-lease-uuid-001",
                "use_id": "use-attempt-2",
                "revision": 2,
                "recreated_notice": "Browser recreated after idle timeout.",
                "metadata": {},
            },
        )
        instance = BrowserInstanceConfig(
            key="s-notice-fb",
            resource_provider="fake-notice-fallback",
            owner_scope="s-notice-fb",
        )
        service = BrowserService(
            provider="openai",
            api_key="sk-test",
            api_base="https://api.example.com/v1",
            model_name="gpt-4o-mini",
            mcp_cfg=browser_config.build_playwright_mcp_config(instance),
            guardrails=BrowserRunGuardrails(),
            instance=instance,
        )

        # First attempt: emit_notice succeeds, mark_ready fails
        await service.acquire_external_lease()
        with patch.object(provider, "mark_ready", AsyncMock(side_effect=RuntimeError("mark_ready boom"))):
            with pytest.raises(RuntimeError, match="mark_ready boom"):
                await service.mark_external_lease_ready()
        await service.finish_external_lease(reason="retry")

        # Second attempt: new use_id, same lease_id/revision -> same fallback notice_id
        await service.acquire_external_lease()
        await service.mark_external_lease_ready()
        await service.finish_external_lease(reason="done")

        assert len(emitter.calls) == 2
        first_notice_id = emitter.calls[0][2]
        second_notice_id = emitter.calls[1][2]
        assert first_notice_id == second_notice_id
        assert first_notice_id.startswith("recreated-")
        assert "secret-lease-uuid-001" not in first_notice_id
        assert len(emitter.shown) == 1

    @pytest.mark.asyncio
    async def test_direct_runtime_readiness_failure_releases_lease_refcount_and_registry(self) -> None:
        provider = FakeProvider(name="fake-direct-fail")
        SessionRuntimeResourceRegistry.register("fake-direct-fail", provider)
        runtime = _make_external_runtime(
            provider_name="fake-direct-fail",
            owner_scope="s-direct-fail",
            slot_key="s-direct-fail",
        )
        service = runtime.service

        with (
            patch.object(service, "_ensure_mcp_command_available", return_value="npx"),
            patch.object(browser_tools, "ensure_browser_runtime_client_patch"),
            patch("openjiuwen.core.runner.Runner.start", AsyncMock()),
            patch("openjiuwen.core.runner.Runner.resource_mgr.add_mcp_server", AsyncMock(return_value=None)),
            patch("openjiuwen.core.runner.Runner.resource_mgr.remove_mcp_server", AsyncMock(return_value=None)),
            patch.object(runtime, "_verify_external_page_ready", AsyncMock(side_effect=RuntimeError("no live tabs"))),
        ):
            with pytest.raises(RuntimeError, match="no live tabs"):
                await runtime.capture_browser_state()

        assert provider.current_use_id("s-direct-fail") is None
        assert service.active_lease is None
        assert service.has_active_task_binding is False
        assert service.started is False
        assert BROWSER_SERVICE_REGISTRY.find_identities_by_owner_scope("s-direct-fail") == ()

    def test_apply_lease_rejects_non_empty_headers_fail_fast(self) -> None:
        instance = BrowserInstanceConfig(
            key="s-headers",
            resource_provider="fake-headers",
            owner_scope="s-headers",
        )
        service = BrowserService(
            provider="openai",
            api_key="sk-test",
            api_base="https://api.example.com/v1",
            model_name="gpt-4o-mini",
            mcp_cfg=browser_config.build_playwright_mcp_config(instance),
            guardrails=BrowserRunGuardrails(),
            instance=instance,
        )
        lease = RuntimeResourceLease(
            lease_id="l-1",
            use_id="u-1",
            owner_scope="s-headers",
            slot_key="s-headers",
            provider_name="fake-headers",
            headers={"Authorization": "Bearer super-secret-token"},
        )
        with pytest.raises(RuntimeResourceNonRetryableError) as exc_info:
            service.apply_lease_to_mcp_config(lease)
        assert "super-secret-token" not in str(exc_info.value)

    def test_external_mcp_sanitization_strips_local_state_and_proxy_flags_and_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(
            "PLAYWRIGHT_MCP_ARGS",
            (
                "@playwright/mcp --caps=vision "
                "--storage-state /tmp/auth.json --secrets /tmp/sec.env "
                "--browser firefox --device iPhone --proxy-server http://127.0.0.1:8080 "
                "--proxy-bypass localhost --executable-path /usr/bin/chrome "
                "--user-agent custom-ua --cdp-timeout 5000 --viewport-size 1280x720"
            ),
        )
        monkeypatch.setenv(
            "PLAYWRIGHT_MCP_ENV_JSON",
            json.dumps(
                {
                    "PLAYWRIGHT_MCP_STORAGE_STATE": "/tmp/state.json",
                    "PLAYWRIGHT_MCP_SECRETS": "/tmp/sec.env",
                    "PLAYWRIGHT_MCP_BROWSER": "firefox",
                    "PLAYWRIGHT_MCP_USER_DATA_DIR": "/tmp/profile",
                    "PLAYWRIGHT_MCP_CONFIG": "/tmp/mcp.json",
                    "PLAYWRIGHT_MCP_HEADLESS": "1",
                    "PLAYWRIGHT_MCP_ISOLATED": "1",
                    "PLAYWRIGHT_MCP_PROXY_SERVER": "http://127.0.0.1:8080",
                    "PLAYWRIGHT_MCP_PROXY_BYPASS": "localhost",
                    "PLAYWRIGHT_MCP_EXECUTABLE_PATH": "/usr/bin/chrome",
                    "PLAYWRIGHT_MCP_USER_AGENT": "custom-ua",
                    "SAFE_CUSTOM_ENV": "keep-me",
                }
            ),
        )
        instance = BrowserInstanceConfig(
            key="s-clean",
            resource_provider="fake-clean",
            owner_scope="s-clean",
        )
        cfg = browser_config.build_playwright_mcp_config(instance)
        args = cfg.params.get("args") or []
        env = cfg.params.get("env") or {}

        for forbidden_flag in (
            "--storage-state",
            "--secrets",
            "--browser",
            "--device",
            "--proxy-server",
            "--proxy-bypass",
            "--executable-path",
            "--user-agent",
            "--cdp-timeout",
            "/tmp/auth.json",
            "firefox",
        ):
            assert forbidden_flag not in args
        assert "--viewport-size" in args
        assert "1280x720" in args

        for forbidden_env in (
            "PLAYWRIGHT_MCP_STORAGE_STATE",
            "PLAYWRIGHT_MCP_SECRETS",
            "PLAYWRIGHT_MCP_BROWSER",
            "PLAYWRIGHT_MCP_USER_DATA_DIR",
            "PLAYWRIGHT_MCP_CONFIG",
            "PLAYWRIGHT_MCP_HEADLESS",
            "PLAYWRIGHT_MCP_ISOLATED",
            "PLAYWRIGHT_MCP_PROXY_SERVER",
            "PLAYWRIGHT_MCP_PROXY_BYPASS",
            "PLAYWRIGHT_MCP_EXECUTABLE_PATH",
            "PLAYWRIGHT_MCP_USER_AGENT",
        ):
            assert forbidden_env not in env
        assert env.get("SAFE_CUSTOM_ENV") == "keep-me"

    def test_declarative_manifest_and_team_browser_elements_forward_external_fields(self) -> None:
        from openjiuwen.agent_teams.rails import subagent_elements
        from openjiuwen.harness.manifest import harness_elements

        for mod in (harness_elements, subagent_elements):
            empty_inp = mod.BrowserSubAgentInput()
            assert mod._browser_instance_dict(empty_inp) is None

            ext_inp = mod.BrowserSubAgentInput(
                browser_resource_provider="cloud-prov",
                browser_scope_namespace="tenant-1",
                browser_owner_scope="tenant-1::sess-9",
            )
            serialized = mod._browser_instance_dict(ext_inp)
            assert serialized is not None
            assert serialized["resource_provider"] == "cloud-prov"
            assert serialized["scope_namespace"] == "tenant-1"
            assert serialized["owner_scope"] == "tenant-1::sess-9"

    @pytest.mark.asyncio
    async def test_static_browser_key_isolated_across_parent_sessions(self) -> None:
        provider = FakeProvider(name="fake-static-key")
        SessionRuntimeResourceRegistry.register("fake-static-key", provider)

        shared_instance = BrowserInstanceConfig(
            key="alice",
            resource_provider="fake-static-key",
            scope_namespace="tenant-1",
        )
        shared_settings = RuntimeSettings(
            provider="openai",
            api_key="sk-test",
            api_base="https://api.example.invalid/v1",
            model_name="test-model",
            mcp_cfg=build_playwright_mcp_config(shared_instance),
            guardrails=BrowserRunGuardrails(),
            instance=shared_instance,
        )

        captured_runtimes: list[BrowserAgentRuntime] = []
        real_runtime_cls = BrowserAgentRuntime

        def _capture_runtime(*args: Any, **kwargs: Any) -> BrowserAgentRuntime:
            rt = real_runtime_cls(*args, **kwargs)
            captured_runtimes.append(rt)
            return rt

        with (
            patch(
                "openjiuwen.harness.subagents.browser_agent.BrowserAgentRuntime",
                side_effect=_capture_runtime,
            ),
            patch(
                "openjiuwen.harness.subagents.browser_agent.create_deep_agent",
                return_value=SimpleNamespace(
                    register_task_resource_prepare=MagicMock(),
                    register_task_resource_cleanup=MagicMock(),
                    ability_manager=MagicMock(),
                ),
            ),
        ):
            create_browser_agent(
                _make_fake_model(),
                settings=shared_settings,
                parent_session_id="sess-A",
            )
            create_browser_agent(
                _make_fake_model(),
                settings=shared_settings,
                parent_session_id="sess-B",
            )

        assert len(captured_runtimes) == 2
        svc_a = captured_runtimes[0].service
        svc_b = captured_runtimes[1].service
        assert svc_a.lifecycle_identity.owner_scope == "tenant-1::sess-A"
        assert svc_b.lifecycle_identity.owner_scope == "tenant-1::sess-B"
        assert svc_a.lifecycle_identity.browser_key == "tenant-1-sess-A-alice"
        assert svc_b.lifecycle_identity.browser_key == "tenant-1-sess-B-alice"
        assert svc_a.mcp_cfg.server_id != svc_b.mcp_cfg.server_id

        lease_a = await svc_a.acquire_external_lease()
        lease_b = await svc_b.acquire_external_lease()
        try:
            assert lease_a.slot_key == "tenant-1::sess-A::alice"
            assert lease_b.slot_key == "tenant-1::sess-B::alice"
            assert lease_a.lease_id != lease_b.lease_id
        finally:
            await svc_a.finish_external_lease(reason="done")
            await svc_b.finish_external_lease(reason="done")
