# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The install ledger and read-only roots are opt-in host contracts."""

import asyncio
import json
import os
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.events.bus import ExtensionEventBus
from openjiuwen.core.extension.conflicts import ConflictDiagnostics
from openjiuwen.core.extension.errors import ExtensionFailure
from openjiuwen.core.extension.install_report import PackageInstallReport
from openjiuwen.core.extension.install_state import InstallState
from openjiuwen.core.extension.manifest import load_manifest
from openjiuwen.core.extension.package_manager import PackageManager
from openjiuwen.core.extension.registry import Registry
from openjiuwen.core.extension.schema.manifest import Manifest
from tests.unit_tests.core.extension.conftest import build_registry, call_business_event, write_package


def test_shared_state_preserves_concurrent_edits_and_pending_choices(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state = InstallState(path)
    diagnostics = ConflictDiagnostics(tmp_path / "report.yaml", install_state=state)
    diagnostics.set_pending_enable("gateway", "demo", "1.0.0")

    def increment(_: int) -> None:
        InstallState(path).update(lambda data: data.update(count=data.get("count", 0) + 1))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(increment, range(16)))
    assert state.read()["count"] == 16
    assert diagnostics.pending_enables()["gateway"]["version"] == "1.0.0"
    assert not diagnostics.path.exists()


def test_failed_change_and_unreadable_state_never_replace_previous_snapshot(tmp_path: Path) -> None:
    state = InstallState(tmp_path / "state.json")
    state.update(lambda data: data.update(enabled=True))
    with pytest.raises(TypeError):
        state.update(lambda data: data.update(invalid=object()))
    assert state.read() == {"enabled": True}
    assert not list(tmp_path.glob(".state.json.*.tmp"))
    state.path.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        state.update(lambda data: data.clear())
    assert state.path.read_text(encoding="utf-8") == "{"


@pytest.mark.parametrize("winerror, failures, attempts", [(5, 2, 3), (32, 5, 5), (None, 1, 1)])
def test_runtime_report_retries_only_transient_windows_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winerror: int | None, failures: int, attempts: int,
) -> None:
    report = PackageInstallReport(tmp_path / "report.yaml")
    report._write({"status": "pending"})
    replace = os.replace
    calls = 0

    def busy(source: Path, target: Path) -> None:
        nonlocal calls
        calls += 1
        if calls <= failures:
            error = PermissionError("file is in use")
            if winerror is not None:
                error.winerror = winerror
            raise error
        replace(source, target)

    monkeypatch.setattr(os, "replace", busy)
    if attempts > failures:
        report._write({"status": "success"})
        assert "success" in report.path.read_text()
    else:
        with pytest.raises(PermissionError):
            report._write({"status": "success"})
        assert "pending" in report.path.read_text()
    assert calls == attempts
    assert not list(tmp_path.glob(".install-report-*"))


def test_install_state_cleans_up_after_replace_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = InstallState(tmp_path / "state.json")
    state.update(lambda data: data.update(enabled=False))

    def denied(source: Path, target: Path) -> None:
        raise PermissionError("file is in use")

    monkeypatch.setattr(os, "replace", denied)
    with pytest.raises(PermissionError):
        state.update(lambda data: data.update(enabled=True))
    assert state.read() == {"enabled": False}
    assert not list(tmp_path.glob(".state.json.*.tmp"))


def test_staged_switch_never_edits_the_package(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    write_package(source, "demo")
    diagnostics = ConflictDiagnostics(tmp_path / "report.yaml", install_state=InstallState(tmp_path / "state.json"))
    diagnostics.stage("gateway", [(load_manifest(source), source)])
    root = diagnostics.candidates("gateway")[0][1]
    original = (root / "manifest.json").read_bytes()
    assert diagnostics.disable_candidate("gateway", "demo")
    assert diagnostics.candidate_metadata("gateway", "demo")["disabled"] == "1"
    assert (root / "manifest.json").read_bytes() == original


@pytest.mark.asyncio
async def test_read_only_package_is_loaded_in_place_and_cannot_be_managed(tmp_path: Path) -> None:
    store = tmp_path / "ordinary"
    builtin = tmp_path / "builtin"
    root = builtin / "demo" / "1.0.0"
    root.mkdir(parents=True)
    write_package(root, "demo")
    original = (root / "manifest.json").read_bytes()
    registry, _ = await build_registry(store)
    manager = registry.package_manager
    with pytest.raises(ExtensionFailure):
        manager.register_managed_root("demo", "1.0.0", root)
    manager.register_managed_root("demo", "1.0.0", root, read_only_store=builtin)
    other = builtin / "demo" / "2.0.0"
    write_package(other, "demo", "2.0.0")
    with pytest.raises(ExtensionFailure, match="already registered at another root"):
        manager.register_managed_root("demo", "2.0.0", other, read_only_store=builtin)
    with pytest.raises(ExtensionFailure):
        manager.require_managed_root(root.parent)
    reports = await registry.load_installed()
    assert [item.status for item in reports] == ["SUCCESS"]
    assert registry.runtime.get_active("demo").root == root.resolve()
    assert not (store / "demo").exists()
    with pytest.raises(ExtensionFailure):
        manager.set_enabled("demo", "1.0.0", False)
    with pytest.raises(ExtensionFailure):
        manager.remove_installed("demo", "1.0.0")
    assert (root / "manifest.json").read_bytes() == original


class Switches:
    def __init__(self, enabled: bool = True) -> None:
        self.value = enabled
        self.writes: list[bool] = []
        self.read_threads: set[int] = set()

    def enabled(self, root: Path, manifest: Manifest) -> bool:
        self.read_threads.add(threading.get_ident())
        return self.value

    def set_enabled(self, root: Path, manifest: Manifest, enabled: bool) -> None:
        self.writes.append(enabled)
        self.value = enabled


def test_external_switches_apply_to_new_and_installed_copies(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    write_package(source, "demo")
    manager = PackageManager(tmp_path / "store")
    manager.switches = Switches()
    with manager.open_source(source) as opened:
        installed = manager.copy_into_store(opened.root, opened.manifest)
    manager.normalize_legacy_enable()
    manager.set_enabled("demo", "1.0.0", False)
    assert not manager.read_manifest(installed).enable
    assert (installed / "manifest.json").read_bytes() == (source / "manifest.json").read_bytes()


@asynccontextmanager
async def running_registry(
    store: Path, switches: Switches | None = None, *, conflict_detection: bool = True,
) -> AsyncIterator[tuple[Registry, ExtensionEventBus]]:
    registry, bus = await build_registry(store, conflict_detection=conflict_detection)
    registry.package_manager.switches = switches
    try:
        yield registry, bus
    finally:
        await registry.begin_shutdown()
        for record in registry.runtime.active_packages():
            registry.runtime.unpublish(record.package_id, bus)
        await registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict_detection", [False, True])
async def test_host_default_never_activates_a_bundle_root(tmp_path: Path, conflict_detection: bool) -> None:
    store = tmp_path / "store"
    root = store / "bundle" / "1.0.0"
    member = root / "plugins" / "demo"
    write_package(member, "demo")
    bundle = {
        "schemaVersion": 1, "package_type": "extension", "is_bundle": True,
        "package": {"id": "bundle", "version": "1.0.0"}, "members": [{"path": "plugins/demo"}],
    }
    (root / "manifest.json").write_text(json.dumps(bundle), encoding="utf-8")
    switches = Switches()
    async with running_registry(store, switches, conflict_detection=conflict_detection) as (registry, bus):
        manager = registry.package_manager
        assert manager.read_manifest(root).enable is False
        assert not switches.read_threads
        manager.register_managed_root("demo", "1.0.0", member)
        reports = await registry.load_installed()
        assert [(item.package_id, item.status) for item in reports] == [("demo", "SUCCESS")]
        assert await call_business_event(bus) == 1
        assert "bundle" not in await registry.context.install_report.read_packages()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_read_only_root_wins_before_version_selection(tmp_path: Path, explicit: bool) -> None:
    store = tmp_path / "store"
    builtin = tmp_path / "builtin"
    chosen = builtin / "demo" / "1.0.0"
    regular = store / "demo" / "2.0.0"
    member = store / "bundle" / "1.0.0" / "plugins" / "demo"
    write_package(chosen, "demo", value="'builtin'")
    write_package(regular, "demo", "2.0.0")
    write_package(member, "demo", "3.0.0")
    original = (regular / "manifest.json").read_bytes()
    async with running_registry(store) as (registry, bus):
        manager = registry.package_manager
        manager.register_managed_root("demo", "3.0.0", member)
        manager.register_managed_root("demo", "1.0.0", chosen, read_only_store=builtin)
        roots = [regular, member, chosen] if explicit else None
        reports = await registry.load_installed(roots)
        assert [item.status for item in reports] == ["SUCCESS"]
        assert await call_business_event(bus) == "builtin"
        assert manager.list_installed() == [chosen.resolve()]
        assert (regular / "manifest.json").read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [ExtensionFailure, PermissionError])
async def test_host_switch_failure_keeps_plugin_off_and_allows_retry(
    tmp_path: Path, error_type: type[Exception],
) -> None:
    class FailOnce(Switches):
        def set_enabled(self, root: Path, manifest: Manifest, enabled: bool) -> None:
            if not self.writes:
                self.writes.append(enabled)
                if error_type is ExtensionFailure:
                    raise ExtensionFailure(StatusCode.EXTENSION_INSTALL_COPY_FAILED, reason="write failed")
                raise PermissionError("write failed")
            super().set_enabled(root, manifest, enabled)

    store = tmp_path / "store"
    root = store / "demo" / "1.0.0"
    write_package(root, "demo")
    original = (root / "manifest.json").read_bytes()
    switches = FailOnce(False)
    for restart in (False, True):
        async with running_registry(store, switches) as (registry, bus):
            await registry.load_installed()
            if not restart:
                failed = await registry.set_enabled("demo", True, root=root)
                assert failed.status == "FAILED" and failed.error.code == "EXTENSION_INSTALL_COPY_FAILED"
                assert not switches.value and registry.runtime.get_active("demo") is None
                assert await call_business_event(bus) == ("core", {"tool": "Bash"})
                row = (await registry.context.install_report.read_packages())["demo"]
                assert row.status == "failed" and row.active_version is None and row.pending is None
                assert (await registry.set_enabled("demo", True)).status == "SUCCESS"
                assert (await registry.set_enabled("demo", True, root=root)).status == "SUCCESS"
            assert switches.value and switches.writes == [True, True]
            assert await call_business_event(bus) == 1
            assert (root / "manifest.json").read_bytes() == original
            assert threading.get_ident() not in switches.read_threads


@pytest.mark.asyncio
async def test_broken_extension_does_not_write_the_host_switch(tmp_path: Path) -> None:
    store = tmp_path / "store"
    root = store / "demo" / "1.0.0"
    write_package(root, "demo", body="raise RuntimeError('broken extension')")
    switches = Switches(False)
    async with running_registry(store, switches, conflict_detection=False) as (registry, bus):
        await registry.load_installed()
        report = await registry.set_enabled("demo", True)
        assert report.status == "FAILED"
        assert not switches.value and not switches.writes
        assert await call_business_event(bus) == ("core", {"tool": "Bash"})


def test_invalid_host_switch_is_not_treated_as_enabled(tmp_path: Path) -> None:
    write_package(tmp_path, "demo")
    manager = PackageManager(tmp_path / "store")
    manager.switches = Switches()
    with patch.object(manager.switches, "enabled", return_value="false"):
        with pytest.raises(ExtensionFailure) as exc:
            manager.read_manifest(tmp_path)
    assert exc.value.status is StatusCode.EXTENSION_MANIFEST_INVALID


@pytest.mark.asyncio
async def test_failed_publication_restores_the_previous_switch(tmp_path: Path) -> None:
    store = tmp_path / "store"
    write_package(store / "demo" / "1.0.0", "demo")
    switches = Switches(False)
    async with running_registry(store, switches) as (registry, bus):
        await registry.load_installed()
        with patch.object(bus, "register_event_handler", side_effect=ValueError("publish refused")):
            report = await registry.set_enabled("demo", True)
        assert report.status == "FAILED"
        assert switches.writes == [True, False] and not switches.value
        assert await call_business_event(bus) == ("core", {"tool": "Bash"})
        assert (await registry.set_enabled("demo", True)).status == "SUCCESS"
        assert await call_business_event(bus) == 1


@pytest.mark.asyncio
async def test_failed_switch_restore_is_reported_without_publishing(tmp_path: Path) -> None:
    store = tmp_path / "store"
    write_package(store / "demo" / "1.0.0", "demo")
    switches = Switches(False)
    async with running_registry(store, switches) as (registry, bus):
        await registry.load_installed()
        with (
            patch.object(bus, "register_event_handler", side_effect=ValueError("publish refused")),
            patch.object(switches, "set_enabled", side_effect=[None, OSError("restore failed")]),
        ):
            report = await registry.set_enabled("demo", True)
        assert report.status == "FAILED" and report.error.code == "EXTENSION_INSTALL_COPY_FAILED"
        assert await call_business_event(bus) == ("core", {"tool": "Bash"})
        assert registry.runtime.get_active("demo") is None


@pytest.mark.asyncio
async def test_cancel_during_switch_write_never_exposes_a_handler(tmp_path: Path) -> None:
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class DelayedSwitches(Switches):
        def set_enabled(self, root: Path, manifest: Manifest, enabled: bool) -> None:
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(timeout=5):
                raise TimeoutError("The test did not release the switch writer")
            super().set_enabled(root, manifest, enabled)

    store = tmp_path / "store"
    write_package(store / "demo" / "1.0.0", "demo")
    switches = DelayedSwitches(False)
    async with running_registry(store, switches) as (registry, bus):
        await registry.load_installed()
        enable = asyncio.create_task(registry.set_enabled("demo", True))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert await call_business_event(bus) == ("core", {"tool": "Bash"})
            enable.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await enable
        assert switches.writes == [True, False] and not switches.value
        assert registry.runtime.get_active("demo") is None
        assert (await registry.set_enabled("demo", True)).status == "SUCCESS"
        assert await call_business_event(bus) == 1


@pytest.mark.asyncio
async def test_repeated_enable_repairs_only_the_active_copy(tmp_path: Path) -> None:
    store = tmp_path / "store"
    root = store / "demo" / "1.0.0"
    write_package(root, "demo")
    switches = Switches()
    async with running_registry(store, switches) as (registry, bus):
        await registry.load_installed()
        active = registry.runtime.get_active("demo")
        write_package(store / "demo" / "2.0.0", "demo", "2.0.0")
        switches.value = False
        with patch.object(switches, "set_enabled", side_effect=OSError("read-only storage")):
            assert (await registry.set_enabled("demo", True)).status == "FAILED"
        assert not switches.value
        with patch.object(switches, "set_enabled", wraps=switches.set_enabled) as save:
            assert (await registry.set_enabled("demo", True)).status == "SUCCESS"
            assert save.call_args.args[0] == root.resolve()
        assert switches.value and switches.writes == [True]
        assert registry.runtime.get_active("demo") is active
        assert await call_business_event(bus) == 1
