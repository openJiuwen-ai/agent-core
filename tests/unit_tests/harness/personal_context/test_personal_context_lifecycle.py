from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import openjiuwen.harness.personal_context.personal_context as personal_context_module
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.personal_context import PersonalContext
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error

_ALL_FEISHU_READ_SCOPES = {
    "calendar:calendar.event:read",
    "docs:document.content:read",
    "drive:file:download",
    "search:docs:read",
    "task:task:read",
    "wiki:node:retrieve",
}


def _config(
    *,
    collection_enabled: bool = True,
    agent_use_enabled: bool = False,
    service_enabled: bool = True,
) -> PersonalContextConfig:
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": collection_enabled,
            "agent_use_enabled": agent_use_enabled,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": "notes",
                    "provider": "local_files",
                    "enabled": service_enabled,
                    "interval_seconds": 60,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(Path.cwd())},
                    "credentials": {},
                }
            ],
        }
    )


def _feishu_config(*resources_by_service: tuple[str, ...]) -> PersonalContextConfig:
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": False,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": f"feishu-{index}",
                    "provider": "feishu",
                    "enabled": True,
                    "interval_seconds": 60,
                    "time_range": {"mode": "all"},
                    "source": {
                        "mode": "account",
                        "resources": list(resources),
                        **({"document_ids": ["doc-1"]} if "docs" in resources else {}),
                    },
                    "credentials": {},
                }
                for index, resources in enumerate(resources_by_service, start=1)
            ],
        }
    )


def _mock_authorization_io(
    monkeypatch: pytest.MonkeyPatch,
    *,
    granted_scopes: set[str],
) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    status = AsyncMock(return_value=(False, set(granted_scopes), True))
    begin = AsyncMock()
    finish = AsyncMock()
    monkeypatch.setattr(personal_context_module, "_lark_cli_auth_status", status)
    monkeypatch.setattr(personal_context_module, "_lark_cli_begin_authorization", begin)
    monkeypatch.setattr(personal_context_module, "_lark_cli_finish_authorization", finish)
    return status, begin, finish


def _cursor_path(home: Path, service_id: str = "notes") -> Path:
    return home / "state" / "cursors" / f"{service_id}.json"


def test_remove_and_restore_fetch_cursor_preserve_raw_bytes(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)
    cursor.parent.mkdir(parents=True)
    original = b"not-json\x00\xff\nraw-cursor"
    cursor.write_bytes(original)

    payload = personal_context.remove_fetch_cursor("notes")

    assert payload == original
    assert not cursor.exists()
    personal_context.restore_fetch_cursor("notes", payload)
    assert cursor.read_bytes() == original


def test_remove_and_restore_fetch_cursor_keep_missing_cursor_absent(
    tmp_path: Path,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)

    assert personal_context.remove_fetch_cursor("notes") is None
    personal_context.restore_fetch_cursor("notes", None)

    assert not cursor.exists()


def test_restore_fetch_cursor_none_removes_existing_regular_cursor(
    tmp_path: Path,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)
    cursor.parent.mkdir(parents=True)
    cursor.write_bytes(b"stale-cursor")

    personal_context.restore_fetch_cursor("notes", None)

    assert not cursor.exists()


def test_restore_fetch_cursor_none_removes_oversized_stale_cursor(
    tmp_path: Path,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)
    cursor.parent.mkdir(parents=True)
    cursor.write_bytes(b"x" * (personal_context_module._MAX_CURSOR_BYTES + 1))

    personal_context.restore_fetch_cursor("notes", None)

    assert not cursor.exists()
    assert list(cursor.parent.glob(f".{cursor.name}.*")) == []


def test_restore_fetch_cursor_accepts_exact_size_limit_and_rejects_oversize(
    tmp_path: Path,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)
    maximum = b"x" * personal_context_module._MAX_CURSOR_BYTES

    personal_context.restore_fetch_cursor("notes", maximum)
    assert personal_context.remove_fetch_cursor("notes") == maximum
    with pytest.raises(BaseError):
        personal_context.restore_fetch_cursor("notes", maximum + b"x")
    with pytest.raises(BaseError):
        personal_context.restore_fetch_cursor("notes", "not-bytes")  # type: ignore[arg-type]

    assert not cursor.exists()
    assert list(cursor.parent.glob(f".{cursor.name}.*")) == []


def test_remove_fetch_cursor_rejects_oversize_without_deleting_file(
    tmp_path: Path,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)
    cursor.parent.mkdir(parents=True)
    payload = b"secret-body" + b"x" * personal_context_module._MAX_CURSOR_BYTES
    cursor.write_bytes(payload)

    with pytest.raises(BaseError) as caught:
        personal_context.remove_fetch_cursor("notes")

    assert cursor.read_bytes() == payload
    assert "secret-body" not in str(caught.value)


def test_cursor_transaction_rejects_non_file_and_cleans_restore_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)
    cursor.mkdir(parents=True)

    with pytest.raises(BaseError):
        personal_context.remove_fetch_cursor("notes")
    with pytest.raises(BaseError):
        personal_context.restore_fetch_cursor("notes", b"raw")
    with pytest.raises(BaseError):
        personal_context.restore_fetch_cursor("notes", None)
    assert cursor.is_dir()

    cursor.rmdir()

    def fail_replace(_source: object, _target: object) -> None:
        raise OSError("sensitive cursor path")

    monkeypatch.setattr(personal_context_module.os, "replace", fail_replace)
    with pytest.raises(BaseError) as caught:
        personal_context.restore_fetch_cursor("notes", b"secret cursor body")

    assert not cursor.exists()
    assert list(cursor.parent.glob(f".{cursor.name}.*")) == []
    assert "secret cursor body" not in str(caught.value)
    assert str(cursor) not in str(caught.value)


def test_cursor_transaction_rejects_symlink_without_touching_target(
    tmp_path: Path,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    cursor = _cursor_path(tmp_path)
    cursor.parent.mkdir(parents=True)
    outside = tmp_path / "outside-secret.json"
    outside.write_bytes(b"outside-secret")
    try:
        cursor.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    with pytest.raises(BaseError) as remove_error:
        personal_context.remove_fetch_cursor("notes")
    with pytest.raises(BaseError) as restore_error:
        personal_context.restore_fetch_cursor("notes", b"replacement-secret")
    with pytest.raises(BaseError) as delete_error:
        personal_context.restore_fetch_cursor("notes", None)

    assert cursor.is_symlink()
    assert outside.read_bytes() == b"outside-secret"
    for error in (remove_error.value, restore_error.value, delete_error.value):
        assert "outside-secret" not in str(error)
        assert str(outside) not in str(error)


@pytest.mark.parametrize("service_id", ["", "   ", "a" * 501])
def test_cursor_transaction_rejects_invalid_service_id(
    tmp_path: Path,
    service_id: str,
) -> None:
    personal_context = PersonalContext(home=tmp_path)

    with pytest.raises(BaseError):
        personal_context.remove_fetch_cursor(service_id)
    with pytest.raises(BaseError):
        personal_context.restore_fetch_cursor(service_id, b"raw")

    assert not (tmp_path.parent / "escape.json").exists()


@pytest.mark.asyncio
async def test_construct_does_not_start_and_activate_requires_configuration(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    status = await personal_context.snapshot()
    assert status.state == "CREATED"
    assert not status.configured
    with pytest.raises(BaseError):
        await personal_context.activate_runtime()


@pytest.mark.asyncio
async def test_authorize_feishu_returns_authorized_when_lark_cli_scope_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import openjiuwen.harness.personal_context.personal_context as personal_context_module

    async def ready_auth_status(_scopes: tuple[str, ...]) -> tuple[bool, set[str], bool]:
        return _ready_auth_status()

    monkeypatch.setattr(personal_context_module, "_lark_cli_auth_status", ready_auth_status)
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(
        PersonalContextConfig.from_dict(
            {
                "collection_enabled": True,
                "agent_use_enabled": False,
                "strategy_profile": "rules",
                "fetch_services": [
                    {
                        "service_id": "feishu",
                        "provider": "feishu",
                        "enabled": True,
                        "interval_seconds": 60,
                        "time_range": {"mode": "all"},
                        "source": {"mode": "wiki_space", "wiki_space_id": "space-1"},
                        "credentials": {},
                    }
                ],
            }
        )
    )

    result = await personal_context.authorize_provider("feishu")

    assert result == {
        "provider": "feishu",
        "state": "authorized",
        "authorization_step": None,
        "verification_url": None,
        "expires_at": None,
        "error": None,
    }


@pytest.mark.asyncio
async def test_reauthorize_feishu_requires_boolean(
    tmp_path: Path,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config(("docs",)))

    with pytest.raises(PersonalContext.Error, match="reauthorize must be a boolean"):
        await personal_context.authorize_provider(  # type: ignore[arg-type]
            "feishu",
            reauthorize="true",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("granted_scopes", "authorization_error", "expected_state", "expected_step", "expected_error"),
    [
        (set(), None, "not_authorized", "device_authorization", None),
        (
            {"docs:document.content:read"},
            None,
            "authorization_required",
            "device_authorization",
            None,
        ),
        (
            set(_ALL_FEISHU_READ_SCOPES),
            None,
            "authorized",
            None,
            None,
        ),
        (
            set(_ALL_FEISHU_READ_SCOPES),
            "Feishu authorization failed",
            "authorization_failed",
            "device_authorization",
            "Feishu authorization failed",
        ),
    ],
)
async def test_get_authorization_status_normalizes_static_states_without_authorization_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    granted_scopes: set[str],
    authorization_error: str | None,
    expected_state: str,
    expected_step: str | None,
    expected_error: str | None,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config(("docs", "calendar")))
    personal_context._authorization_error = authorization_error
    if authorization_error is not None:
        personal_context._authorization_error_step = "device_authorization"
    status, begin, finish = _mock_authorization_io(monkeypatch, granted_scopes=granted_scopes)

    result = await personal_context.get_authorization_status("feishu")

    assert result == {
        "provider": "feishu",
        "state": expected_state,
        "authorization_step": expected_step,
        "verification_url": None,
        "expires_at": None,
        "error": expected_error,
    }
    if authorization_error is None:
        status.assert_awaited_once()
    else:
        status.assert_not_awaited()
    begin.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_authorization_status_reports_config_init_when_lark_cli_is_not_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config(("docs",)))
    status, begin, finish = _mock_authorization_io(monkeypatch, granted_scopes=set())
    status.return_value = (False, set(), False)

    result = await personal_context.get_authorization_status("feishu")

    assert result == {
        "provider": "feishu",
        "state": "not_authorized",
        "authorization_step": "config_init",
        "verification_url": None,
        "expires_at": None,
        "error": None,
    }
    begin.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_authorization_status_returns_stable_failure_when_read_only_status_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config(("docs",)))
    status, begin, finish = _mock_authorization_io(monkeypatch, granted_scopes=set())
    status.side_effect = RuntimeError(
        "token=top-secret device_code=device-secret https://example.invalid/auth?token=top-secret C:/private/user"
    )

    result = await personal_context.get_authorization_status("feishu")

    assert result == {
        "provider": "feishu",
        "state": "authorization_failed",
        "authorization_step": None,
        "verification_url": None,
        "expires_at": None,
        "error": "Feishu authorization status is unavailable",
    }
    serialized = repr(result)
    for secret in ("top-secret", "device-secret", "example.invalid", "C:/private/user"):
        assert secret not in serialized
    begin.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_authorization_status_requires_core_config_but_not_a_feishu_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    status, begin, finish = _mock_authorization_io(monkeypatch, granted_scopes=set())

    with pytest.raises(BaseError):
        await personal_context.get_authorization_status("feishu")
    await personal_context.set_configuration(_config(collection_enabled=False))
    with pytest.raises(BaseError):
        await personal_context.get_authorization_status("github")
    result = await personal_context.get_authorization_status("feishu")
    assert result["state"] == "not_authorized"
    assert result["authorization_step"] == "device_authorization"

    status.assert_awaited_once_with(tuple(sorted(_ALL_FEISHU_READ_SCOPES)))
    begin.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_authorize_feishu_config_init_failure_surfaces_sanitized_detail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config(("docs",)))
    status, begin, finish = _mock_authorization_io(monkeypatch, granted_scopes=set())
    status.return_value = (False, set(), False)
    begin_init = AsyncMock(
        side_effect=build_error(
            StatusCode.CONTEXT_PROACTIVE_FETCH_EXECUTION_ERROR,
            error_msg=(
                "lark-cli config init failed: app registration begin failed: "
                'Post "https://accounts.feishu.cn/oauth/v1/app/registration": dial tcp'
            ),
        )
    )
    monkeypatch.setattr(personal_context_module, "_lark_cli_begin_config_init", begin_init)

    result = await personal_context.authorize_provider("feishu")

    assert result["state"] == "authorization_failed"
    assert result["authorization_step"] == "config_init"
    assert result["verification_url"] is None
    assert result["expires_at"] is None
    error = result["error"]
    assert isinstance(error, str)
    assert error.startswith("Feishu authorization failed: ")
    assert "app registration begin failed" in error
    assert "accounts.feishu.cn" not in error
    assert "<redacted-url>" in error
    assert personal_context._authorization_task is None
    begin_init.assert_awaited_once()
    begin.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_authorize_feishu_config_init_hides_arbitrary_exception_detail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config(("docs",)))
    status, begin, finish = _mock_authorization_io(monkeypatch, granted_scopes=set())
    status.return_value = (False, set(), False)
    begin_init = AsyncMock(side_effect=RuntimeError("token=top-secret https://example.invalid/init C:/private/user"))
    monkeypatch.setattr(personal_context_module, "_lark_cli_begin_config_init", begin_init)

    result = await personal_context.authorize_provider("feishu")

    assert result == {
        "provider": "feishu",
        "state": "authorization_failed",
        "authorization_step": "config_init",
        "verification_url": None,
        "expires_at": None,
        "error": "Feishu authorization failed",
    }
    serialized = repr(result)
    for secret in ("top-secret", "example.invalid", "C:/private/user"):
        assert secret not in serialized
    begin.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_configuration_clears_old_authorization_failure_before_rechecking_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config(("docs",)))
    personal_context._authorization_error = "Feishu authorization failed"
    full_scopes = set(_ALL_FEISHU_READ_SCOPES)
    status, begin, finish = _mock_authorization_io(monkeypatch, granted_scopes=full_scopes)

    await personal_context.set_configuration(_feishu_config(("docs",), ("calendar",)))
    result = await personal_context.get_authorization_status("feishu")

    assert result["state"] == "authorized"
    assert personal_context._authorization_error is None
    status.assert_awaited_once_with(tuple(sorted(full_scopes)))
    begin.assert_not_awaited()
    finish.assert_not_awaited()


def _ready_auth_status() -> tuple[bool, set[str], bool]:
    return True, set(_ALL_FEISHU_READ_SCOPES), True


@pytest.mark.asyncio
async def test_disabled_configuration_does_not_create_runtime_tasks(tmp_path: Path) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(collection_enabled=False))
    await personal_context.activate_runtime()
    status = await personal_context.snapshot()
    assert status.state == "CONFIGURED"
    assert not status.pipeline_running
    assert personal_context._fetch_tasks == {}


@pytest.mark.asyncio
async def test_agent_use_switch_does_not_start_or_stop_collection_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RunningPipeline:
        def __init__(self, **_kwargs: object) -> None:
            self.running = False

        async def start(self) -> None:
            self.running = True

        async def stop(self, *, timeout_seconds: float) -> None:
            del timeout_seconds
            self.running = False

        def is_running(self) -> bool:
            return self.running

    monkeypatch.setattr(
        "openjiuwen.harness.personal_context.personal_context.ContextPipelineService",
        RunningPipeline,
    )
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config(collection_enabled=False, agent_use_enabled=False))

    await personal_context.start_agent_use()

    status = await personal_context.snapshot()
    assert status.state == "CONFIGURED"
    assert status.collection_enabled is False
    assert status.agent_use_enabled is True
    assert status.pipeline_running is False
    assert status.fetch_service_states == {"notes": "STOPPED"}
    assert personal_context._fetch_tasks == {}

    await personal_context.stop_agent_use()
    status = await personal_context.snapshot()
    assert status.collection_enabled is False
    assert status.agent_use_enabled is False


@pytest.mark.asyncio
async def test_feishu_authorization_without_service_uses_all_supported_read_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_feishu_config())
    status, begin, finish = _mock_authorization_io(
        monkeypatch,
        granted_scopes=set(_ALL_FEISHU_READ_SCOPES),
    )

    read_result = await personal_context.get_authorization_status("feishu")
    authorize_result = await personal_context.authorize_provider("feishu")

    assert read_result["state"] == "authorized"
    assert authorize_result["state"] == "authorized"
    assert status.await_count == 2
    assert all(set(call.args[0]) == _ALL_FEISHU_READ_SCOPES for call in status.await_args_list)
    begin.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_snapshot_reports_failed_when_running_pipeline_has_stopped(tmp_path: Path) -> None:
    class StoppedPipeline:
        def is_running(self) -> bool:
            return False

    personal_context = PersonalContext(home=tmp_path)
    await personal_context.set_configuration(_config())
    personal_context._state = "RUNNING"
    personal_context._pipeline_service = StoppedPipeline()  # type: ignore[assignment]
    status = await personal_context.snapshot()
    assert status.state == "FAILED"
    assert status.last_error is not None
    assert status.last_error["operation"] == "snapshot"


