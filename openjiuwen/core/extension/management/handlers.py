# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""Core Handler orchestration for the nine package management events.

The flows follow the architecture document: ``package.install`` parses each
source, resolves the batch, and then plans and applies one package at a time;
``package.uninstall`` refuses a busy or required package before touching the
Bus; ``package.reload`` hot-switches a package without uninstalling it first.
Each step that is an operation of its own is a real event trigger, so a caller
can request it separately and read the same result.
"""

import asyncio
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, ValidationError
from openjiuwen.core.common.logging import logger
from openjiuwen.core.events.protocol import ExtensionEventBusProtocol
from openjiuwen.core.events.package_lifecycle import PackageInstallOutcome
from openjiuwen.core.events.types import Event
from openjiuwen.core.extension.bundle import is_bundle_document, read_bundle_json
from openjiuwen.core.extension.data.files import run_file_operation
from openjiuwen.core.extension.errors import ExtensionFailure, OperationError, operation_error
from openjiuwen.core.extension.install_report import PackageInstallReport, PackageOperationToken
from openjiuwen.core.extension.management.context import ManagementContext, context_for
from openjiuwen.core.extension.management.types import (
    EXTENSION_APPLY_EVENT,
    EXTENSION_PLAN_EVENT,
    EXTENSION_ROLLBACK_EVENT,
    PACKAGE_PARSE_EVENT,
    PACKAGE_RESOLVE_EVENT,
    ApplyRequest,
    InstallRequest,
    PackageOperationResult,
    ParsedPackage,
    ParseRequest,
    ParseResult,
    PlanOperation,
    PlanRequest,
    PlanResult,
    QueryRequest,
    QueryResult,
    ReloadRequest,
    ResolveRequest,
    ResolveResult,
    RollbackRequest,
    RollbackResult,
    UninstallRequest,
)
from openjiuwen.core.extension.manifest import has_manifest, load_manifest
from openjiuwen.core.extension.package_manager import OpenedSource, PackageManager
from openjiuwen.core.extension.runtime import ActivationCandidate, PublishResult
from openjiuwen.core.extension.schema.manifest import Manifest
from openjiuwen.core.extension.schema.mcp import McpServerSpec, declarations
from openjiuwen.core.extension.schema.records import ActivationReport, ActivePackageRecord, ExtensionPlan
from openjiuwen.core.extension.selection import check_host_compatibility, resolve_install_set
from openjiuwen.core.extension.versions import parse_version


def _management_context(bus: ExtensionEventBusProtocol) -> ManagementContext:
    context = context_for(bus)
    if context.package_manager is None or context.install_report is None:
        raise ExtensionFailure(StatusCode.EXTENSION_LOAD_FAILED, reason="install directory has not been provided")
    return context


def _unknown_event(error: Exception) -> bool:
    """Return True when a bus does not know the lifecycle event types."""
    return isinstance(error, ValidationError) and error.status is StatusCode.EVENTS_UNKNOWN_EVENT_INVALID


async def _open_source(manager: PackageManager, source: Path) -> OpenedSource:
    """Read the host switch off the event loop and release any extracted ZIP on cancellation."""
    if manager.switches is None:
        return manager.open_source(source)
    with ExitStack() as cleanup:
        opened = await run_file_operation(lambda: cleanup.enter_context(manager.open_source(source)))
        cleanup.pop_all()
        return opened


async def handle_package_parse(request: ParseRequest) -> ParseResult:
    """Read one local source: package root, manifest, and entry boundaries."""
    context = _management_context(request.bus)
    source = Path(request.source)
    try:
        opened = await _open_source(context.package_manager, source)
    except ExtensionFailure as exc:
        return ParseResult(source=source, error=exc.as_error())
    if is_bundle_document(read_bundle_json(opened.root)):
        opened.close()
        return ParseResult(
            source=source,
            error=operation_error(
                StatusCode.EXTENSION_SOURCE_INVALID,
                reason="a bundle root must be installed by the host container layer",
            ),
        )
    return ParseResult(
        source=source,
        package=ParsedPackage(
            manifest=opened.manifest,
            root=opened.root,
            source=source,
            opened=opened,
        ),
    )


async def handle_package_resolve(request: ResolveRequest) -> ResolveResult:
    """Decide the install order, or whether one package may be uninstalled."""
    context = _management_context(request.bus)
    if request.operation == "install":
        resolved = resolve_install_set(
            request.candidates,
            context.runtime.active_packages(),
            context.host_version,
            external_packages=tuple((await context.install_report.read_packages()).values()),
            conflict_detection=context.install_report.conflict_detection,
        )
        return ResolveResult(
            operation="install",
            ordered=resolved.ordered,
            rejected=resolved.rejected,
            fatal=resolved.fatal,
        )
    if request.operation == "uninstall":
        package_id = request.package_id or ""
        if context.runtime.get_active(package_id) is None:
            try:
                if context.runtime.uninstall_versions(package_id) or context.package_manager.managed_versions(
                    package_id
                ):
                    return ResolveResult(operation="uninstall")
            except ExtensionFailure as exc:
                return ResolveResult(operation="uninstall", error=exc.as_error())
        return ResolveResult(
            operation="uninstall",
            error=context.runtime.uninstall_decision(package_id),
        )
    return ResolveResult(
        operation=str(request.operation),
        fatal=operation_error(
            StatusCode.EXTENSION_LOAD_FAILED,
            reason=f"unsupported resolve operation: {request.operation!r}",
        ),
    )


async def handle_package_query(request: QueryRequest) -> QueryResult:
    """Report the facts the Runtime and the install store can confirm now."""
    context = _management_context(request.bus)
    runtime = context.runtime
    await context.install_report.reconcile_packages(
        runtime.active_packages(), cleanup_packages=frozenset(
            record.package_id for record in runtime.active_packages()
            if runtime.uninstall_versions(record.package_id)),
    )
    states = await context.install_report.read_packages(request.package_id)
    if request.package_id is not None and states:
        domain = context.package_manager.domain
        if domain is not None and states[request.package_id].domain != domain:
            raise ExtensionFailure(StatusCode.EXTENSION_DOMAIN_MISMATCH, reason="query belongs to another domain")
    active = runtime.active_packages()
    domain = context.package_manager.domain
    installed_roots: list[Path] = []
    roots = await run_file_operation(lambda: _package_roots(context.package_manager, request.package_id))
    for manifest, root in roots:
        if (request.package_id == manifest.package_id and domain is not None
                and manifest.domain != domain):
            raise ExtensionFailure(StatusCode.EXTENSION_DOMAIN_MISMATCH,
                                   reason="query belongs to another domain")
        if domain is None or manifest.domain == domain:
            installed_roots.append(root)
    installed = tuple(installed_roots)
    if request.package_id is not None:
        active = tuple(item for item in active if item.package_id == request.package_id)
    return QueryResult(
        active=active,
        installed=installed,
        packages=tuple(states.values()),
        inflight={item.package_id: runtime.inflight_count(item.package_id) for item in active},
        published={item.package_id: runtime.published_handlers(item.package_id) for item in active},
    )


async def handle_extension_plan(request: PlanRequest) -> PlanResult:
    """Order the extensions of one package for this operation."""
    context = _management_context(request.bus)
    context.package_manager.validate_manifest(request.manifest)
    await context.install_report.validate_operation(
        request.operation_token,
        request.manifest,
        request.operation,
    )
    previous = context.runtime.get_active(request.manifest.package_id)
    try:
        plan = context.orchestrator.build_plan(
            request.package_root,
            request.manifest,
            request.operation,
            previous,
        )
    except ExtensionFailure as exc:
        return PlanResult(error=exc.as_error())
    return PlanResult(plan=plan)


async def handle_extension_apply(request: ApplyRequest) -> ActivationReport:
    """Run one plan and report what actually happened."""
    context = _management_context(request.bus)
    token = request.operation_token
    await context.install_report.validate_operation(token, request.manifest, request.plan.operation)
    if (request.plan.package.package_id != request.manifest.package_id
            or request.plan.package.package_version != request.manifest.version):
        raise ExtensionFailure(StatusCode.EXTENSION_REPORT_FAILED, reason="plan package identity changed")
    with context.install_report.operation_scope(token):
        if request.plan.operation == "uninstall":
            return await _apply_uninstall(context, request)
        return await _apply_load(context, request)


async def handle_extension_rollback(request: RollbackRequest) -> RollbackResult:
    """Drop a candidate that never reached the Bus, and its own store copy."""
    context = _management_context(request.bus)
    plan = request.plan
    released: tuple[str, ...] = ()
    if request.candidate is not None:
        released = request.candidate.module_names
        context.runtime.abort(request.candidate)
    removed = False
    residue: OperationError | None = None
    if request.store_copy_created:
        package_id = plan.package.package_id
        version = plan.package.package_version or ""
        try:
            await run_file_operation(lambda: context.package_manager.remove_installed(package_id, version))
            removed = True
        except ExtensionFailure as exc:
            residue = exc.as_error()
    return RollbackResult(
        plan_id=plan.plan_id,
        package_id=plan.package.package_id,
        released_modules=released,
        removed_store_copy=removed,
        error=request.error,
        residue=residue,
    )


async def handle_package_install(request: InstallRequest) -> PackageOperationResult:
    """Install every source: parse, resolve the batch, then plan and apply."""
    context = _management_context(request.bus)
    bus = request.bus
    reports: list[ActivationReport] = []
    parsed: list[ParsedPackage] = []
    try:
        for source in request.paths:
            result = await bus.trigger(
                Event(PACKAGE_PARSE_EVENT, ParseRequest(bus=bus, source=Path(source)))
            )
            if not isinstance(result, ParseResult) or result.package is None:
                error = result.error if isinstance(result, ParseResult) else _invalid_result(PACKAGE_PARSE_EVENT)
                reports.append(_report(str(source), "install", error))
                continue
            parsed.append(result.package)
        if parsed:
            reports.extend(await _install_batch(context, request.bus, parsed, startup=request.startup))
    finally:
        for item in parsed:
            if item.opened is not None:
                item.opened.close()

    versions = {item.manifest.package_id: item.manifest.version for item in parsed}
    enabled = {item.manifest.package_id: item.manifest.enable for item in parsed}
    for report in reports:
        if report.package_id not in versions:
            # A parse failure reports its source path, not a package identity.
            continue
        success = report.status == "SUCCESS"
        error = getattr(getattr(report, "error", None), "message", None) or ""
        active = success and context.runtime.get_active(report.package_id) is not None
        outcome = Event(
            "package.install_finish" if success else "package.install_failed",
            PackageInstallOutcome(
                event_id="",
                operation="install",
                package_id=report.package_id,
                version=versions.get(report.package_id, ""),
                status="success" if success else "failed",
                active=active,
                enabled=active and enabled.get(report.package_id, False),
                error="" if success else str(error),
            ),
        )
        try:
            await bus.trigger(outcome)
        except Exception as exc:  # noqa: BLE001 - the install result is already committed
            if not _unknown_event(exc):
                logger.warning(
                    "could not publish package install outcome for %s",
                    report.package_id,
                    exc_info=True,
                )
    return PackageOperationResult(operation="install", reports=tuple(reports))


async def _handle_package_uninstall(
    request: UninstallRequest,
    token: PackageOperationToken,
) -> PackageOperationResult:
    """Remove one package from the Bus and delete its install copy."""
    context = _management_context(request.bus)
    bus = request.bus
    package_id = request.package_id
    resolved = await bus.trigger(
        Event(
            PACKAGE_RESOLVE_EVENT,
            ResolveRequest(bus=bus, operation="uninstall", package_id=package_id),
        )
    )
    if not isinstance(resolved, ResolveResult):
        return _single("uninstall", package_id, _invalid_result(PACKAGE_RESOLVE_EVENT))
    if resolved.error is not None:
        return _single("uninstall", package_id, resolved.error)
    record = context.runtime.get_active(package_id)
    if record is None:
        with context.install_report.operation_scope(token):
            return await _uninstall_inactive(context, package_id)
    return await _plan_and_apply(
        bus,
        "uninstall",
        _manifest_for_record(record),
        record.root,
        token,
    )


async def _handle_package_reload(
    request: ReloadRequest,
    token: PackageOperationToken,
) -> PackageOperationResult:
    """Hot-switch one package from the files currently in the install store."""
    context = _management_context(request.bus)
    bus = request.bus
    package_id = request.package_id
    record = context.runtime.get_active(package_id)
    if record is None:
        return _single(
            "reload",
            package_id,
            operation_error(
                StatusCode.EXTENSION_PACKAGE_NOT_INSTALLED,
                package_id=package_id,
                reason="package is not active; cannot reload",
            ),
        )
    root = context.package_manager.version_dir(package_id, record.version)
    if not has_manifest(root):
        root = record.root
    try:
        manifest = await run_file_operation(lambda: context.package_manager.read_manifest(root, require_domain=False))
    except ExtensionFailure as exc:
        return _single("reload", package_id, exc.as_error())
    error = context.runtime.check_reload(
        package_id, manifest, external_packages=tuple((await context.install_report.read_packages()).values()),
    )
    if error is not None:
        return _single("reload", package_id, error)
    return await _plan_and_apply(bus, "reload", manifest, root, token)


async def _plan_and_apply(
    bus: ExtensionEventBusProtocol,
    operation: PlanOperation,
    manifest: Manifest,
    package_root: Path,
    operation_token: PackageOperationToken,
    *,
    store_copy_created: bool = False,
) -> PackageOperationResult:
    """Trigger ``extension.plan`` and, when it holds, ``extension.apply``."""
    report = await _plan_and_apply_report(
        bus,
        operation,
        manifest,
        package_root,
        operation_token,
        store_copy_created=store_copy_created,
    )
    return PackageOperationResult(operation=operation, reports=(report,))


async def _plan_and_apply_report(
    bus: ExtensionEventBusProtocol,
    operation: PlanOperation,
    manifest: Manifest,
    package_root: Path,
    operation_token: PackageOperationToken,
    *,
    store_copy_created: bool = False,
    previous_host_enable: bool | None = None,
) -> ActivationReport:
    planned = await bus.trigger(
        Event(
            EXTENSION_PLAN_EVENT,
            PlanRequest(
                bus=bus,
                operation=operation,
                manifest=manifest,
                package_root=package_root,
                operation_token=operation_token,
            ),
        )
    )
    if not isinstance(planned, PlanResult) or planned.plan is None:
        error = planned.error if isinstance(planned, PlanResult) else _invalid_result(EXTENSION_PLAN_EVENT)
        return _report(manifest.package_id, operation, error)
    applied = await bus.trigger(
        Event(
            EXTENSION_APPLY_EVENT,
            ApplyRequest(
                bus=bus,
                plan=planned.plan,
                manifest=manifest,
                operation_token=operation_token,
                store_copy_created=store_copy_created,
                previous_host_enable=previous_host_enable,
            ),
        )
    )
    if not isinstance(applied, ActivationReport):
        return _report(manifest.package_id, operation, _invalid_result(EXTENSION_APPLY_EVENT))
    return applied


async def _install_batch(
    context: ManagementContext,
    bus: ExtensionEventBusProtocol,
    parsed: Sequence[ParsedPackage],
    *, startup: bool = False,
) -> list[ActivationReport]:
    """Resolve the parsed batch, then install the packages it allows."""
    resolved = await bus.trigger(
        Event(
            PACKAGE_RESOLVE_EVENT,
            ResolveRequest(
                bus=bus,
                operation="install",
                candidates=tuple(item.manifest for item in parsed),
            ),
        )
    )
    if not isinstance(resolved, ResolveResult):
        error = _invalid_result(PACKAGE_RESOLVE_EVENT)
        return [_report(item.manifest.package_id, "install", error) for item in parsed]
    if resolved.fatal is not None:
        for item in parsed:
            await context.install_report.reject_package(item.manifest, resolved.fatal)
        return [_report(item.manifest.package_id, "install", resolved.fatal) for item in parsed]

    sources = {item.manifest.package_id: item for item in parsed}
    reports: list[ActivationReport] = []
    failed: set[str] = set()
    for rejection in resolved.rejected:
        await context.install_report.reject_package(sources[rejection.package_id].manifest, rejection.error)
        failed.add(rejection.package_id)
        reports.append(_report(rejection.package_id, "install", rejection.error))
    for manifest in resolved.ordered:
        deferred = context.install_report.conflict_detection and not manifest.enable
        blocked = [] if deferred else sorted(
            item.package_id for item in manifest.requires_packages if item.package_id in failed
        )
        if blocked:
            failed.add(manifest.package_id)
            error = operation_error(
                StatusCode.EXTENSION_DEPENDENCY_NOT_MET, package_id=manifest.package_id,
                reason=f"dependency {', '.join(blocked)} failed in this batch",
            )
            await context.install_report.reject_package(manifest, error)
            reports.append(_report(manifest.package_id, "install", error))
            continue
        report = await _install_one(context, bus, sources[manifest.package_id], startup=startup)
        if report.status == "FAILED":
            failed.add(manifest.package_id)
        reports.append(report)
    return reports


async def _install_one(
    context: ManagementContext,
    bus: ExtensionEventBusProtocol,
    package: ParsedPackage,
    *, startup: bool = False,
) -> ActivationReport:
    """Reserve dependencies, copy only this source, and publish the local package."""
    manifest = package.manifest
    service = context.install_report
    token = None
    report = None
    created = False
    cleanup_pending = False
    try:
        context.package_manager.validate_manifest(manifest)
        if not startup:
            context.package_manager.require_mutable(manifest.package_id)
        token = await service.begin_operation(manifest, "install", startup=startup)
        await service.wait_for_dependencies(token)
        await service.validate_operation(token, manifest, "install")
        with service.operation_scope(token):
            root = await run_file_operation(lambda: context.package_manager.copy_into_store(package.root, manifest))
        created = root != package.root.resolve()
        if manifest.enable:
            report = await _plan_and_apply_report(
                bus,
                "install",
                manifest,
                root,
                token,
                store_copy_created=created,
            )
        else:
            report = ActivationReport(
                plan_id="",
                package_id=manifest.package_id,
                operation="install",
                status="SUCCESS",
                previous_generation=None,
                current_generation=None,
            )
        inactive = context.runtime.get_active(manifest.package_id) is None
        if report.status == "FAILED" and created and inactive:
            with service.operation_scope(token):
                try:
                    await run_file_operation(
                        lambda: context.package_manager.remove_installed(
                            manifest.package_id,
                            manifest.version,
                            missing_ok=True,
                        )
                    )
                except ExtensionFailure:
                    cleanup_pending = True
    except ExtensionFailure as exc:
        report = _report(manifest.package_id, "install", exc.as_error())
    finally:
        if token is not None:
            await _finish_operation(
                service,
                token,
                report=report,
                active=context.runtime.get_active(manifest.package_id),
                cleanup_pending=cleanup_pending,
            )
    return report


async def _managed_existing(
    request: UninstallRequest | ReloadRequest,
    operation: PlanOperation,
) -> PackageOperationResult:
    context = _management_context(request.bus)
    manager = context.package_manager
    service = context.install_report
    record = context.runtime.get_active(request.package_id)
    token = None
    result = None
    cleanup_pending = False
    try:
        manager.require_mutable(request.package_id)
        if record is not None:
            if operation == "uninstall":
                manifest = _manifest_for_record(record)
            else:
                manifest = await run_file_operation(lambda: manager.read_manifest(record.root))
        else:
            roots = await run_file_operation(lambda: _package_roots(manager, request.package_id))
            if not roots:
                states = await service.read_packages(request.package_id)
                state = states.get(request.package_id)
                if state is not None and operation == "uninstall":
                    manifest = Manifest(1, request.package_id, state.active_version or "0.0.0", None, None,
                                        None, (), (), domain=state.domain)
                else:
                    return _single(operation, request.package_id, operation_error(
                        StatusCode.EXTENSION_PACKAGE_NOT_INSTALLED, package_id=request.package_id,
                        reason="no package is installed"))
            else:
                manifest = max(roots, key=lambda item: parse_version(item[0].version))[0]
        if manifest.is_bundle:
            return _single(operation, request.package_id, operation_error(
                StatusCode.EXTENSION_SOURCE_INVALID,
                reason="a bundle root is managed by the host container layer",
            ))
        manager.validate_manifest(manifest)
        token = await service.begin_operation(manifest, operation)
        if operation == "reload":
            await service.wait_for_dependencies(token)
        await service.validate_operation(token, manifest, operation)
        if operation == "reload":
            if record is None and not manifest.enable:
                # A disabled installed copy has no Runtime record to hot-switch.
                # Its requested state is already on disk, so reload succeeds as
                # a no-op and must not turn the package back on.
                result = PackageOperationResult(
                    operation,
                    (ActivationReport("", request.package_id, operation, "SUCCESS", None, None),),
                )
            else:
                result = await _handle_package_reload(request, token)
        else:
            result = await _handle_package_uninstall(request, token)
        if operation == "uninstall" and _reports_not_installed(result):
            # Failed-only records have no installed resources; explicit uninstall releases the id.
            states = await service.read_packages(request.package_id)
            state = states.get(request.package_id)
            if state is not None and state.active_version is None:
                result = PackageOperationResult(
                    operation,
                    (ActivationReport("", request.package_id, operation, "SUCCESS", None, None),),
                )
        cleanup_pending = (result is None or not result.succeeded) and bool(
            context.runtime.uninstall_versions(request.package_id))
    except ExtensionFailure as exc:
        result = _single(operation, request.package_id, exc.as_error())
    finally:
        if token is not None:
            report = result.reports[0] if result is not None and result.reports else None
            await _finish_operation(
                service,
                token,
                report=report,
                active=context.runtime.get_active(request.package_id),
                cleanup_pending=cleanup_pending,
            )
    return result


async def _finish_operation(
    service: PackageInstallReport,
    token: PackageOperationToken,
    *,
    report: ActivationReport | None,
    active: ActivePackageRecord | None,
    cleanup_pending: bool,
) -> None:
    """Commit a completed package result without hiding that local result."""
    try:
        await service.finish_operation(
            token,
            report=report,
            active=active,
            cleanup_pending=cleanup_pending,
        )
    except ExtensionFailure:
        logger.exception("could not commit package operation result")


def _reports_not_installed(result: PackageOperationResult) -> bool:
    report = result.reports[0] if result.reports else None
    return (
        report is not None
        and report.error is not None
        and report.error.code == "EXTENSION_PACKAGE_NOT_INSTALLED"
    )


async def handle_package_uninstall(request: UninstallRequest) -> PackageOperationResult:
    return await _managed_existing(request, "uninstall")


async def handle_package_reload(request: ReloadRequest) -> PackageOperationResult:
    return await _managed_existing(request, "reload")


async def set_package_enabled(
    context: ManagementContext,
    bus: ExtensionEventBusProtocol,
    package_id: str,
    enabled: bool,
    *,
    root: Path | None = None,
) -> ActivationReport:
    """Enable or disable one installed package without deleting its copy.

    This Registry-facing function composes the existing install and uninstall
    lifecycles while preserving the install directory. A host that limits
    discovery to an accepted snapshot can pin an exact standalone root.
    """
    if not isinstance(enabled, bool):
        raise ExtensionFailure(StatusCode.EXTENSION_MANIFEST_INVALID, reason="enable must be a boolean")
    manager = context.package_manager
    manager.require_mutable(package_id)
    active = context.runtime.get_active(package_id)
    use_active = manager.switches is not None if enabled else context.install_report.conflict_detection
    if root is not None:
        root = manager.require_managed_root(root)
        manifest = await run_file_operation(lambda: manager.read_manifest(root))
        manager.validate_manifest(manifest)
        standalone = not manifest.is_bundle and not manager.is_managed_root(root)
        expected_root = manager.store / package_id / manifest.version
        matches_copy = standalone and manifest.package_id == package_id and root == expected_root
        if not matches_copy or manager.version_dir(package_id, manifest.version) != root:
            raise ExtensionFailure(
                StatusCode.EXTENSION_SOURCE_INVALID, reason="expected the selected standalone package copy",
            )
        if active is not None and active.root.resolve() != root:
            raise ExtensionFailure(
                StatusCode.EXTENSION_PACKAGE_BUSY, package_id=package_id, reason="another copy is active",
            )
    elif active is not None and use_active:
        # A newer installed copy may differ from the instance whose switch the user is changing.
        root = active.root
        manifest = await run_file_operation(lambda: manager.read_manifest(root))
        manager.validate_manifest(manifest)
        if manifest.package_id != package_id or manifest.version != active.version:
            raise ExtensionFailure(
                StatusCode.EXTENSION_MANIFEST_INVALID, reason="active package identity changed",
            )
    else:
        manifest, root = await run_file_operation(
            lambda: _installed_manifest(context, package_id, disabling=not enabled)
        )
    if active is not context.runtime.get_active(package_id):
        raise ExtensionFailure(
            StatusCode.EXTENSION_PACKAGE_BUSY, package_id=package_id, reason="active copy changed during lookup",
        )
    if enabled and active is not None:
        if manager.switches is None or manifest.enable:
            return _state_report(package_id, "enable", active.generation)
    if not enabled and active is None and not manifest.enable:
        return _state_report(package_id, "disable", None)
    if enabled:
        return await _enable_installed_package(context, bus, manifest, root, active=active)
    return await _disable_installed_package(context, bus, manifest)


def _package_roots(
    manager: PackageManager, package_id: str | None = None,
) -> list[tuple[Manifest, Path]]:
    """Return readable installed copies, matching the manifest package id."""

    result: list[tuple[Manifest, Path]] = []
    for root in manager.list_installed():
        try:
            manifest = manager.read_manifest(root)
        except ExtensionFailure:
            continue
        if package_id is not None and manifest.package_id != package_id:
            continue
        result.append((manifest, root))
    return result


def _installed_manifest(
    context: ManagementContext, package_id: str, *, disabling: bool,
) -> tuple[Manifest, Path]:
    """Return the highest verified managed version for one package identifier."""
    candidates: list[tuple[Manifest, Path]] = []
    for manifest, root in _package_roots(context.package_manager, package_id):
        if manifest.is_bundle:
            raise ExtensionFailure(
                StatusCode.EXTENSION_SOURCE_INVALID,
                reason="a bundle root is managed by the host container layer",
            )
        try:
            context.package_manager.validate_manifest(manifest)
        except ExtensionFailure:
            continue
        if manifest.version == root.name:
            candidates.append((manifest, root))
    if not candidates:
        raise ExtensionFailure(
            StatusCode.EXTENSION_PACKAGE_NOT_INSTALLED,
            package_id=package_id,
            reason="no managed install copy",
        )
    selected = max(candidates, key=lambda item: parse_version(item[0].version))
    if disabling and context.install_report.conflict_detection and not selected[0].enable:
        # No active instance and the highest version is already off. Lower
        # versions may be retained for rollback. Never rewrite them by guess.
        if any(manifest.enable for manifest, _ in candidates):
            raise ExtensionFailure(
                StatusCode.EXTENSION_PACKAGE_BUSY, package_id=package_id,
                reason="another installed version is enabled, specify its standalone root",
            )
    return selected


def _save_host_switch(manager: PackageManager, manifest: Manifest, enabled: bool) -> OperationError | None:
    """Preserve host errors and report unexpected storage failures without leaking file paths."""
    if manager.switches is None:
        return operation_error(StatusCode.EXTENSION_INSTALL_COPY_FAILED, reason="host switch policy is unavailable")
    try:
        manager.set_enabled(manifest.package_id, manifest.version, enabled)
    except ExtensionFailure as exc:
        return exc.as_error()
    except Exception:
        logger.exception("could not save the host switch for %s", manifest.package_id)
        return operation_error(StatusCode.EXTENSION_INSTALL_COPY_FAILED, reason="could not save the host switch")
    return None


async def _repair_active_switch(
    context: ManagementContext, active: ActivePackageRecord, manifest: Manifest, token: PackageOperationToken,
) -> ActivationReport:
    """Repair the saved choice without publishing the active generation a second time."""
    manager = context.package_manager
    current = context.runtime.get_active(manifest.package_id)
    if current is not active or manager.version_dir(manifest.package_id, manifest.version) != active.root:
        raise ExtensionFailure(
            StatusCode.EXTENSION_PACKAGE_BUSY, package_id=manifest.package_id, reason="active copy changed",
        )
    with context.install_report.operation_scope(token):
        error = await run_file_operation(lambda: _save_host_switch(manager, manifest, True))
    if error is not None:
        return _report(manifest.package_id, "enable", error)
    return _state_report(manifest.package_id, "enable", active.generation)


async def _enable_installed_package(
    context: ManagementContext,
    bus: ExtensionEventBusProtocol,
    manifest: Manifest,
    root: Path,
    *,
    skip_dependencies: bool = False,
    active: ActivePackageRecord | None = None,
) -> ActivationReport:
    service = context.install_report
    manager = context.package_manager
    if manifest.is_bundle:
        raise ExtensionFailure(
            StatusCode.EXTENSION_SOURCE_INVALID,
            reason="a bundle root is managed by the host container layer",
        )
    target_manifest = replace(manifest, enable=True)
    if service.conflict_detection:
        host_error = check_host_compatibility(target_manifest, context.host_version)
        if host_error is not None:
            return _report(target_manifest.package_id, "enable", host_error)
    token = None
    report = None
    enable_written = False
    try:
        # An existing instance needs the same ownership and dependency checks as a reload.
        operation: PlanOperation = "install" if active is None else "reload"
        token = await service.begin_operation(target_manifest, operation, skip_dependencies=skip_dependencies)
        await service.wait_for_dependencies(token)
        await service.validate_operation(token, target_manifest, operation)
        if active is not None:
            report = await _repair_active_switch(context, active, target_manifest, token)
            return report
        if manager.switches is None:
            with service.operation_scope(token):
                await run_file_operation(
                    lambda: manager.set_enabled(target_manifest.package_id, target_manifest.version, True)
                )
            enable_written = True
        report = await _plan_and_apply_report(
            bus,
            "install",
            target_manifest,
            root,
            token,
            previous_host_enable=manifest.enable if manager.switches is not None else None,
        )
        if report.status == "FAILED" and enable_written:
            with service.operation_scope(token):
                await run_file_operation(
                    lambda: context.package_manager.set_enabled(
                        target_manifest.package_id,
                        target_manifest.version,
                        False,
                    )
                )
            enable_written = False
    except asyncio.CancelledError as exc:
        if manager.switches is not None and context.runtime.get_active(manifest.package_id) is active:
            # No new generation reached the bus. Clear the reservation so a later attempt can run.
            error = operation_error(StatusCode.EXTENSION_LOAD_FAILED, reason="enable cancelled before publication")
            report = _report(manifest.package_id, "enable", error)
        raise exc
    except ExtensionFailure as exc:
        report = _report(target_manifest.package_id, "install", exc.as_error())
        if enable_written:
            with service.operation_scope(token):
                await run_file_operation(
                    lambda: context.package_manager.set_enabled(
                        target_manifest.package_id,
                        target_manifest.version,
                        False,
                    )
                )
    finally:
        if token is not None:
            await _finish_operation(
                service,
                token,
                report=report,
                active=context.runtime.get_active(target_manifest.package_id),
                cleanup_pending=False,
            )
    if report is None:
        raise ExtensionFailure(StatusCode.EXTENSION_LOAD_FAILED, reason="package enable produced no report")
    return replace(report, operation="enable")


async def _disable_installed_package(
    context: ManagementContext,
    bus: ExtensionEventBusProtocol,
    manifest: Manifest,
) -> ActivationReport:
    service = context.install_report
    token = None
    report = None
    try:
        token = await service.begin_operation(manifest, "uninstall")
        await service.validate_operation(token, manifest, "uninstall")
        report = await _deactivate_keep_copy(context, bus, manifest)
        if report.status == "SUCCESS":
            with service.operation_scope(token):
                await run_file_operation(
                    lambda: context.package_manager.set_enabled(
                        manifest.package_id,
                        manifest.version,
                        False,
                    )
                )
    except ExtensionFailure as exc:
        report = _report(manifest.package_id, "uninstall", exc.as_error())
    finally:
        if token is not None:
            await _finish_operation(
                service,
                token,
                report=report,
                active=context.runtime.get_active(manifest.package_id),
                cleanup_pending=False,
            )
    if report is None:
        raise ExtensionFailure(StatusCode.EXTENSION_LOAD_FAILED, reason="package disable produced no report")
    return replace(report, operation="disable")


async def _deactivate_keep_copy(
    context: ManagementContext,
    bus: ExtensionEventBusProtocol,
    manifest: Manifest,
) -> ActivationReport:
    """Remove published resources while retaining the verified install tree."""
    package_id = manifest.package_id
    record = context.runtime.get_active(package_id)
    if record is None:
        return ActivationReport("", package_id, "uninstall", "SUCCESS", None, None)
    lock = context.runtime.package_lock(package_id)
    if lock.locked():
        return _report(
            package_id,
            "uninstall",
            operation_error(
                StatusCode.EXTENSION_PACKAGE_BUSY,
                package_id=package_id,
                reason="another management operation is running",
            ),
        )
    async with lock:
        decision = context.runtime.uninstall_decision(package_id)
        if decision is not None:
            return _report(package_id, "uninstall", decision)
        try:
            context.runtime.unpublish(package_id, bus, keep_record=True)
            await _release_package_resources(context, package_id, record.generation)
            context.runtime.drop_active(package_id)
        except Exception as exc:
            return _report(package_id, "uninstall", _cleanup_error(exc))
    return ActivationReport("", package_id, "uninstall", "SUCCESS", record.generation, None)


def _state_report(package_id: str, operation: str, generation: int | None) -> ActivationReport:
    """Return a successful no-op state transition report."""
    return ActivationReport("", package_id, operation, "SUCCESS", generation, generation)


async def _apply_load(context: ManagementContext, request: ApplyRequest) -> ActivationReport:
    """Serialize publication against resource cleanup of the same package."""
    lock = context.runtime.package_lock(request.plan.package.package_id)
    if lock.locked():
        return _failed(
            request.plan,
            operation_error(
                StatusCode.EXTENSION_PACKAGE_BUSY,
                package_id=request.plan.package.package_id,
                reason="another management operation is running",
            ),
        )
    async with lock:
        if context.runtime.uninstall_versions(request.plan.package.package_id):
            return _failed(
                request.plan,
                operation_error(
                    StatusCode.EXTENSION_PACKAGE_BUSY,
                    package_id=request.plan.package.package_id,
                    reason="an unfinished uninstall must be retried first",
                ),
            )
        record = context.runtime.get_active(request.plan.package.package_id)
        generation = None if record is None else record.generation
        if generation != request.plan.previous_generation:
            return _failed(request.plan, _invalid_result("stale extension plan"), current_generation=generation)
        return await _apply_load_locked(context, request)


async def _publish_install(
    context: ManagementContext, request: ApplyRequest, candidate: ActivationCandidate,
) -> PublishResult:
    """Commit a host switch only after preparation and before the first handler becomes visible."""
    manifest = request.manifest
    saved = False

    def save_switch() -> OperationError | None:
        nonlocal saved
        error = _save_host_switch(context.package_manager, manifest, True)
        saved = error is None
        return error

    published = None
    restore_error = None
    try:
        if request.previous_host_enable is not None:
            error = await run_file_operation(save_switch)
            if error is not None:
                return PublishResult((), error)
        published = context.runtime.publish(candidate, request.plan, context.bus, manifest=manifest)
    finally:
        if published is None:
            context.runtime.abort(candidate)
        # The file worker can finish a write even when its caller was cancelled.
        failed = published is None or published.error is not None
        if saved and failed and request.previous_host_enable is False:
            restore_error = await run_file_operation(
                lambda: _save_host_switch(context.package_manager, manifest, False),
            )
            if restore_error is not None:
                logger.error("could not restore the switch for %s: %s", manifest.package_id, restore_error.message)
    if restore_error is not None:
        return PublishResult((), restore_error)
    return published


async def _apply_load_locked(context: ManagementContext, request: ApplyRequest) -> ActivationReport:
    """Load an install or reload plan and publish it in one pass."""
    plan = request.plan
    if any(context.runtime.uninstall_versions(item.package_id) for item in request.manifest.requires_packages):
        return _failed(
            plan,
            operation_error(
                StatusCode.EXTENSION_DEPENDENCY_NOT_MET,
                package_id=plan.package.package_id,
                reason="a dependency is being uninstalled",
            ),
        )
    prepared = context.runtime.prepare(plan)
    if prepared.candidate is None:
        return _failed(plan, prepared.error or _invalid_result("prepare"))
    if plan.operation == "reload":
        released = await _release_replaced_mcp(plan)
        if released is not None:
            context.runtime.abort(prepared.candidate)
            return _failed(plan, released)
    if plan.operation == "install":
        published = await _publish_install(context, request, prepared.candidate)
    else:
        published = context.runtime.replace_published(
            prepared.candidate,
            plan,
            context.bus,
            manifest=request.manifest,
        )
    if published.error is not None:
        await request.bus.trigger(
            Event(
                EXTENSION_ROLLBACK_EVENT,
                RollbackRequest(
                    bus=request.bus,
                    plan=plan,
                    candidate=prepared.candidate,
                    error=published.error,
                    store_copy_created=request.store_copy_created,
                ),
            )
        )
        return _failed(plan, published.error)
    _declare_mcp(plan.package.package_id, plan.mcp_servers)
    if plan.operation == "reload" and plan.previous_generation is not None:
        context.runtime.retire_generation(plan.package.package_id, plan.previous_generation)
    return ActivationReport(
        plan_id=plan.plan_id,
        package_id=plan.package.package_id,
        operation=plan.operation,
        status="SUCCESS",
        previous_generation=plan.previous_generation,
        current_generation=plan.target_generation,
    )


async def _apply_uninstall(context: ManagementContext, request: ApplyRequest) -> ActivationReport:
    """Hold the package lock through unregister, callbacks, and file removal."""
    plan = request.plan
    lock = context.runtime.package_lock(plan.package.package_id)
    if lock.locked():
        return _failed(
            plan,
            operation_error(
                StatusCode.EXTENSION_PACKAGE_BUSY,
                package_id=plan.package.package_id,
                reason="another management operation is running",
            ),
            current_generation=plan.previous_generation,
        )
    async with lock:
        return await _apply_uninstall_locked(context, request)


async def _apply_uninstall_locked(context: ManagementContext, request: ApplyRequest) -> ActivationReport:
    """Remove one package from the Bus, then delete its version directory."""
    plan = request.plan
    package_id = plan.package.package_id
    decision = context.runtime.uninstall_decision(package_id)
    if decision is not None:
        return _failed(plan, decision, current_generation=plan.previous_generation)
    try:
        record = context.runtime.get_active(package_id)
        if record is None or record.generation != plan.previous_generation:
            return _failed(plan, _invalid_result("stale uninstall plan"))
        active_version = plan.package.package_version or request.manifest.version
        known_versions = (*context.runtime.uninstall_versions(package_id), active_version)
        versions = context.package_manager.managed_versions(package_id, known_versions=known_versions)
        context.runtime.uninstall_versions(package_id, (*versions, active_version))
        context.runtime.unpublish(package_id, context.bus, keep_record=True)
        await _remove_package_resources(context, package_id, record.generation)
        context.runtime.drop_active(package_id)
    except Exception as exc:
        return _failed(plan, _cleanup_error(exc), current_generation=plan.previous_generation)
    return ActivationReport(
        plan_id=plan.plan_id,
        package_id=package_id,
        operation=plan.operation,
        status="SUCCESS",
        previous_generation=plan.previous_generation,
        current_generation=None,
    )


def _declare_mcp(package_id: str, specs: tuple[McpServerSpec, ...]) -> None:
    """Record a package's declarations after its handlers reached the Bus."""
    declarations.declare(package_id, specs)


async def _release_replaced_mcp(plan: ExtensionPlan) -> OperationError | None:
    """Drop connections whose declaration changed or disappeared on reload."""
    previous = declarations.specs_for(plan.package.package_id)
    current = {spec.name: spec for spec in plan.mcp_servers}
    stale = tuple(
        spec
        for spec in previous
        if spec.name not in current or current[spec.name].digest != spec.digest
    )
    return await _remove_mcp_servers(stale)


async def _remove_mcp_servers(specs: Sequence[McpServerSpec]) -> OperationError | None:
    """Close the servers in ``specs``; absence is not an error."""
    if not specs:
        return None
    manager = _resource_mgr_or_none()
    if manager is None:
        return None
    for spec in specs:
        try:
            removed = await manager.remove_mcp_server(
                spec.server_id,
                skip_if_tag_not_exists=True,
                ignore_exception=True,
            )
        except Exception as exc:
            return operation_error(
                StatusCode.EXTENSION_LOAD_FAILED,
                reason=f"cannot release MCP server {spec.server_name}: {exc}",
            )
        failure = _result_failure(removed)
        if failure is not None:
            return operation_error(
                StatusCode.EXTENSION_LOAD_FAILED,
                reason=f"cannot release MCP server {spec.server_name}: {failure}",
            )
    return None


def _result_failure(result: object) -> BaseException | None:
    """Return the first failed ``Result`` in one remove call, if any."""
    items = result if isinstance(result, list) else [result]
    for item in items:
        if item is not None and getattr(item, "is_err", lambda: False)():
            return item.msg()
    return None


def _resource_mgr_or_none() -> object | None:
    """Return the installed resource manager, or None when the host has none."""
    from openjiuwen.core.events.ops_impl.mcp.runtime import require_resource_mgr

    try:
        return require_resource_mgr()
    except RuntimeError:
        return None


async def _remove_package_resources(context: ManagementContext, package_id: str, generation: int) -> None:
    await _release_package_resources(context, package_id, generation)
    for version in context.runtime.uninstall_versions(package_id):
        await run_file_operation(lambda: context.package_manager.remove_installed(package_id, version, missing_ok=True))
    await run_file_operation(lambda: context.package_manager.remove_package_dir(package_id))


async def _release_package_resources(context: ManagementContext, package_id: str, generation: int) -> None:
    """Release runtime-owned resources without changing managed package files."""
    stripped = await _remove_mcp_servers(declarations.specs_for(package_id))
    if stripped is not None:
        raise ExtensionFailure(stripped.status, **stripped.params)
    await context.runtime.cleanup_package_resources(package_id, generation, reason="uninstall")
    declarations.withdraw(package_id)


async def _uninstall_inactive(context: ManagementContext, package_id: str) -> PackageOperationResult:
    lock = context.runtime.package_lock(package_id)
    if lock.locked():
        return _single(
            "uninstall",
            package_id,
            operation_error(
                StatusCode.EXTENSION_PACKAGE_BUSY,
                package_id=package_id,
                reason="another management operation is running",
            ),
        )
    async with lock:
        try:
            versions = context.package_manager.managed_versions(
                package_id,
                known_versions=context.runtime.uninstall_versions(package_id),
            )
            if not versions and not context.runtime.uninstall_versions(package_id):
                return _single(
                    "uninstall",
                    package_id,
                    operation_error(
                        StatusCode.EXTENSION_PACKAGE_NOT_INSTALLED,
                        package_id=package_id,
                        reason="no managed install copy",
                    ),
                )
            context.runtime.stop_package_calls(package_id)
            context.runtime.uninstall_versions(package_id, versions)
            await _remove_package_resources(context, package_id, 0)
            context.runtime.drop_active(package_id, missing_ok=True)
        except Exception as exc:
            return _single("uninstall", package_id, _cleanup_error(exc))
    return PackageOperationResult(
        operation="uninstall",
        reports=(
            ActivationReport(
                plan_id="",
                package_id=package_id,
                operation="uninstall",
                status="SUCCESS",
                previous_generation=None,
                current_generation=None,
            ),
        ),
    )


def _cleanup_error(failure: Exception) -> OperationError:
    if isinstance(failure, BaseError):
        params: dict[str, Any] = dict(failure.params)
        return operation_error(failure.status, **params)
    return operation_error(StatusCode.EXTENSION_LOAD_FAILED, reason=f"package cleanup failed: {failure}")


def _manifest_for_record(record: ActivePackageRecord) -> Manifest:
    """Describe an active package without depending on its files.

    Uninstall targets come from the Runtime records. The manifest is reread
    when it is still readable and still matches; otherwise the record itself
    carries everything an uninstall plan needs.
    """
    try:
        manifest = load_manifest(record.root)
    except ExtensionFailure:
        manifest = None
    if (
        manifest is not None
        and manifest.package_id == record.package_id
        and manifest.version == record.version
    ):
        return manifest
    return Manifest(
        schema_version=1,
        package_id=record.package_id,
        version=record.version,
        display_name=None,
        description=None,
        requires_host=None,
        requires_packages=record.requires_packages,
        extensions=(),
        domain=record.domain,
    )


def _failed(
    plan: ExtensionPlan,
    error: OperationError,
    *,
    current_generation: int | None = None,
) -> ActivationReport:
    return ActivationReport(
        plan_id=plan.plan_id,
        package_id=plan.package.package_id,
        operation=plan.operation,
        status="FAILED",
        previous_generation=plan.previous_generation,
        current_generation=current_generation,
        error=error,
    )


def _report(package_id: str, operation: str, error: OperationError | None) -> ActivationReport:
    """Build a FAILED report for a package that never reached a plan."""
    return ActivationReport(
        plan_id="",
        package_id=package_id,
        operation=operation,
        status="FAILED",
        previous_generation=None,
        current_generation=None,
        error=error or _invalid_result(operation),
    )


def _single(operation: str, package_id: str, error: OperationError) -> PackageOperationResult:
    return PackageOperationResult(
        operation=operation,
        reports=(_report(package_id, operation, error),),
    )


def _invalid_result(event_type: str) -> OperationError:
    return operation_error(
        StatusCode.EXTENSION_LOAD_FAILED,
        reason=f"{event_type} returned no usable result",
    )
