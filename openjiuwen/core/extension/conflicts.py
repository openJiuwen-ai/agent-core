# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Core-owned system package conflicts and their durable host snapshots."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import portalocker

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.extension.errors import ExtensionFailure
from openjiuwen.core.extension.install_state import InstallState
from openjiuwen.core.extension.package_manager import _assert_no_symlinks
from openjiuwen.core.extension.schema.manifest import Manifest
from openjiuwen.core.extension.versions import parse_version, specifier_matches


class StartupConflictPendingError(ValueError):
    """A new install cannot proceed until both hosts finish startup conflicts."""

    def __init__(self) -> None:
        super().__init__(self.message())

    @staticmethod
    def message(locale: str = "zh") -> str:
        """Return a user-facing reason without an internal error code."""
        return (
            "Please resolve the plugin conflicts found at startup first."
            if locale.lower().startswith("en")
            else "请先处理启动时发现的插件冲突。"
        )


class EnableConflictPendingError(ValueError):
    """Another activation already awaits the user's conflict decision."""

    def __init__(self) -> None:
        super().__init__(self.message())

    @staticmethod
    def message(locale: str = "zh") -> str:
        return ("Please resolve the current plugin conflict first." if locale.lower().startswith("en")
                else "请先处理当前插件冲突。")


@dataclass(frozen=True, slots=True)
class ConflictIssue:
    """A conflict the user must resolve by disabling or removing an option."""

    issue_id: str
    domain: str
    package_ids: tuple[str, ...]
    options: tuple[str, ...]
    message_zh: str
    message_en: str
    package_names: tuple[tuple[str, str], ...] = ()
    bundles: Mapping[str, Mapping[str, str | bool]] = field(default_factory=dict, hash=False)
    package_names_en: tuple[tuple[str, str], ...] = ()

    def public(self, locale: str = "zh") -> dict[str, Any]:
        """Expose a localized reason, never an internal status or error code."""
        english = locale.lower().startswith("en")
        names = dict(self.package_names)
        if english:
            names.update(self.package_names_en)
        bundles = {key: dict(value) for key, value in self.bundles.items()}
        for bundle in bundles.values():
            english_name = bundle.pop("name_en", None)
            if english and english_name:
                bundle["name"] = english_name
        return {
            "id": self.issue_id,
            "message": self.message_en if english else self.message_zh,
            "packages": list(self.package_ids),
            "options": list(self.options),
            "domain": self.domain,
            "package_names": names,
            "bundles": bundles,
        }

    def stored(self) -> dict[str, Any]:
        return {
            "id": self.issue_id, "domain": self.domain,
            "packages": list(self.package_ids), "options": list(self.options),
            "message_zh": self.message_zh, "message_en": self.message_en,
            "package_names": dict(self.package_names),
            "package_names_en": dict(self.package_names_en),
            "bundles": {key: dict(value) for key, value in self.bundles.items()},
        }

    @classmethod
    def from_stored(cls, value: Mapping[str, Any]) -> ConflictIssue:
        return cls(
            str(value["id"]), str(value["domain"]), tuple(value["packages"]),
            tuple(value["options"]), str(value["message_zh"]), str(value["message_en"]),
            tuple(value.get("package_names", {}).items()),
            _option_bundles(value["options"], value.get("bundles", {})),
            tuple(value.get("package_names_en", {}).items()),
        )


def _option_bundles(
    options: Sequence[str], bundles: Mapping[str, Mapping[str, str | bool]],
) -> dict[str, dict[str, str | bool]]:
    """Expose only the container affected by each available uninstall action."""
    return {
        key: {
            **{name: bundles[key][name] for name in ("id", "name", "version", "staged")},
            **({"name_en": bundles[key]["name_en"]} if bundles[key].get("name_en") else {}),
        }
        for key in options if key in bundles
    }


def _with_context(
    issue: ConflictIssue, selected: Mapping[str, Manifest], bundles: Mapping[str, Mapping[str, str | bool]],
) -> ConflictIssue:
    options = _option_bundles(issue.options, bundles)
    issue_id = issue.issue_id
    if options:
        # A choice that discards an uploaded candidate must never be replayed
        # against an installed bundle, even when its member version matches.
        scope = [(key, row["id"], row["version"], row["staged"]) for key, row in sorted(options.items())]
        issue_id = hashlib.sha256(json.dumps((issue_id, scope)).encode("utf-8")).hexdigest()[:24]
    names = tuple((key, _name(selected[key]) if key in selected else key) for key in issue.package_ids)
    english_names = tuple((key, _name_en(selected[key])) for key, name in names
                          if key in selected and _name_en(selected[key]) != name)
    return replace(issue, issue_id=issue_id, package_names=names, package_names_en=english_names, bundles=options)


def _issue(
    kind: str, owner: Manifest, related: Sequence[str], options: Sequence[str],
    detail: str, message_zh: str, message_en: str,
) -> ConflictIssue:
    facts = (kind, owner.domain, owner.package_id, owner.version, *related, detail)
    issue_id = hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
    return ConflictIssue(
        issue_id, owner.domain or "", tuple(dict.fromkeys((owner.package_id, *related))),
        tuple(dict.fromkeys(options)), message_zh, message_en,
    )


def _name(manifest: Manifest) -> str:
    return manifest.display_name or manifest.package_id


def _name_en(manifest: Manifest) -> str:
    return manifest.display_name_en or _name(manifest)


def detect_conflicts(
    manifests: Sequence[Manifest], host_versions: Mapping[str, str | None],
    *, domain: str | None = None, bundles: Mapping[str, Mapping[str, str | bool]] | None = None,
) -> tuple[ConflictIssue, ...]:
    """Inspect valid system packages without importing plugin code.

    Hosts provide the selected bundle id, name, version and staged flag per
    member. Runtime callers pass the effective version of each installed package.
    """
    selected: dict[str, Manifest] = {}
    for manifest in manifests:
        if manifest.domain is None:
            continue
        old = selected.get(manifest.package_id)
        if old is None or parse_version(manifest.version) > parse_version(old.version):
            selected[manifest.package_id] = manifest

    issues: list[ConflictIssue] = []
    graph: dict[str, list[str]] = {}
    for manifest in selected.values():
        if not manifest.enable:
            continue
        graph[manifest.package_id] = []
        report_owner = domain is None or manifest.domain == domain
        name = _name(manifest)
        english_name = _name_en(manifest)
        required_host = manifest.requires_host
        if report_owner and required_host:
            current = host_versions.get(manifest.domain)
            try:
                host_matches = current is not None and specifier_matches(current, required_host)
            except ValueError:
                host_matches = False
            if not host_matches:
                current_zh = current or "未知"
                current_en = current or "unknown"
                issues.append(_issue(
                    "host", manifest, (), (manifest.package_id,), f"{required_host}:{current}",
                    f"「{name}」需要宿主版本 {required_host}，当前为 {current_zh}。",
                    f"{english_name} requires host version {required_host}. Current version: {current_en}.",
                ))
        for requirement in manifest.requires_packages:
            dependency = selected.get(requirement.package_id)
            dependency_name = _name(dependency) if dependency else requirement.package_id
            dependency_en = _name_en(dependency) if dependency else requirement.package_id
            if dependency is not None and dependency.enable:
                if specifier_matches(dependency.version, requirement.version):
                    # Cycles can cross host domains, even when only one host reports.
                    graph[manifest.package_id].append(requirement.package_id)
                    continue
            if not report_owner:
                continue
            if dependency is None:
                issues.append(_issue(
                    "missing", manifest, (requirement.package_id,), (manifest.package_id,),
                    requirement.version,
                    f"「{name}」需要「{dependency_name}」，但未找到这个插件。",
                    f"{english_name} requires {dependency_en}, but it was not found.",
                ))
            elif not dependency.enable:
                issues.append(_issue(
                    "disabled", manifest, (requirement.package_id,), (manifest.package_id,),
                    f"{requirement.version}:{dependency.version}",
                    f"「{name}」需要「{dependency_name}」，但它尚未开启。",
                    f"{english_name} requires {dependency_en}, but it is not enabled.",
                ))
            else:
                issues.append(_issue(
                    "version", manifest, (requirement.package_id,), (manifest.package_id,),
                    f"{requirement.version}:{dependency.version}",
                    f"「{name}」需要「{dependency_name}」版本 {requirement.version}，当前为 {dependency.version}。",
                    f"{english_name} requires {dependency_en} version {requirement.version}. "
                    f"Current version: {dependency.version}.",
                ))

    # Report one mutually dependent group instead of enumerating every path:
    # dense graphs can contain exponentially many individual cycles.
    for members in _cyclic_components(graph):
        owner = selected[members[0]]
        if domain is not None and all(selected[item].domain != domain for item in members):
            continue
        names = "、".join(f"「{_name(selected[item])}」" for item in members)
        english = ", ".join(_name_en(selected[item]) for item in members)
        facts = [
            (item, selected[item].version, selected[item].domain,
             sorted((dependency.package_id, dependency.version)
                    for dependency in selected[item].requires_packages))
            for item in members
        ]
        issues.append(_issue(
            "cycle", owner, members[1:], members, json.dumps(facts),
            f"{names}依赖自身，无法开启。" if len(members) == 1 else f"{names}存在循环依赖，无法同时开启。",
            f"{english} depends on itself and cannot be enabled." if len(members) == 1
            else f"{english} have a dependency cycle and cannot all be enabled.",
        ))
    contextual = (_with_context(issue, selected, bundles or {}) for issue in issues)
    return tuple(sorted(contextual, key=lambda item: item.issue_id))


def _cyclic_components(graph: Mapping[str, Sequence[str]]) -> tuple[tuple[str, ...], ...]:
    """Find strongly connected groups without recursion or path enumeration."""
    visited: set[str] = set()
    finished: list[str] = []
    reverse: dict[str, list[str]] = {key: [] for key in graph}
    for source, targets in graph.items():
        for target in targets:
            reverse[target].append(source)
    for start in sorted(graph):
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, iter(graph[start]))]
        while stack:
            node, targets = stack[-1]
            target = next(targets, None)
            if target is None:
                finished.append(node)
                stack.pop()
            elif target not in visited:
                visited.add(target)
                stack.append((target, iter(graph[target])))
    visited.clear()
    result: list[tuple[str, ...]] = []
    for start in reversed(finished):
        if start in visited:
            continue
        visited.add(start)
        members: list[str] = []
        pending = [start]
        while pending:
            node = pending.pop()
            members.append(node)
            for target in reverse[node]:
                if target not in visited:
                    visited.add(target)
                    pending.append(target)
        if len(members) > 1 or start in graph[start]:
            result.append(tuple(sorted(members)))
    return tuple(sorted(result))


class ConflictDiagnostics:
    """Persist each host's pending issues next to the shared install report."""

    def __init__(self, report_path: Path, *, install_state: InstallState | None = None) -> None:
        # Keep staging files and the diagnostics lock next to the report. Only the
        # JSON payload moves, so staged operations survive a host migration.
        self.install_state = install_state
        path = Path(report_path).expanduser().resolve()
        self.path = path.with_name(path.stem + "-conflicts.json")

    def _read(self) -> dict[str, Any]:
        if self.install_state is not None:
            data = self.install_state.read().get("conflicts", {"domains": {}})
        elif self.path.is_file():
            with self.path.open("r", encoding="utf-8") as stream:
                data = json.load(stream)
        else:
            return {"domains": {}}
        if not isinstance(data, dict) or not isinstance(data.get("domains"), dict):
            raise ValueError("invalid conflict diagnostics snapshot")
        return data

    def _write(self, data: Mapping[str, Any]) -> None:
        if self.install_state is not None:
            self.install_state.update(lambda state: state.update(conflicts=data))
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def replace_domain(
        self, domain: str, issues: Sequence[ConflictIssue], *, resolved_issue_id: str | None = None,
    ) -> None:
        """Publish one scan and retire only the confirmed choice from a duplicate peer snapshot."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            data = self._read()
            data["domains"][domain] = [issue.stored() for issue in issues]
            # Both hosts can report the same startup issue. A successful action
            # must not offer it again while the other host awaits its next scan.
            if resolved_issue_id and all(issue.issue_id != resolved_issue_id for issue in issues):
                for peer, rows in data["domains"].items():
                    if peer != domain:
                        data["domains"][peer] = [row for row in rows if row["id"] != resolved_issue_id]
            self._write(data)

    def set_host_version(
        self, domain: str, version: str | None, *, install_dir: Path | None = None,
    ) -> None:
        """Record the running host and, after workspace preparation, its installation root."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            data = self._read()
            data.setdefault("host_versions", {})[domain] = version
            if install_dir is not None:
                data["workspace_install_dir"] = str(install_dir.expanduser().resolve())
            self._write(data)

    def set_startup_pending(self, domain: str, pending: bool) -> None:
        """Persist one host's startup conflict barrier without clearing another."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            data = self._read()
            data.setdefault("startup_pending", {})[domain] = pending
            self._write(data)

    def startup_pending(self) -> bool:
        """Return whether either host still has unresolved startup conflicts."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            return any(self._read().get("startup_pending", {}).values())

    def set_pending_enable(self, domain: str, package_id: str, version: str) -> None:
        """Remember an enable request by identity, without storing machine paths."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            data = self._read()
            pending = data.setdefault("pending_enable", {})
            request = {"package_id": package_id, "version": version}
            if domain in pending and pending[domain] != request:
                raise EnableConflictPendingError()
            pending[domain] = request
            self._write(data)

    def pending_enables(self) -> dict[str, dict[str, str]]:
        """Return pending enable requests from all hosts."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            return dict(self._read().get("pending_enable", {}))

    def clear_pending_enable(self, domain: str, package_id: str) -> bool:
        """Clear only the matching request, preserving other hosts' work."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            data = self._read()
            pending = data.setdefault("pending_enable", {})
            if pending.get(domain, {}).get("package_id") != package_id:
                return False
            pending.pop(domain)
            self._write(data)
            return True

    def host_versions(self) -> dict[str, str | None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            return dict(self._read().get("host_versions", {}))

    def issues(self) -> tuple[ConflictIssue, ...]:
        """Return the merged deduplicated snapshot, including after restart."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            domains = self._read()["domains"]
        unique: dict[str, ConflictIssue] = {}
        for rows in domains.values():
            for row in rows:
                issue = ConflictIssue.from_stored(row)
                unique[issue.issue_id] = issue
        return tuple(unique[key] for key in sorted(unique))

    def public_issues(self, locale: str = "zh") -> list[dict[str, Any]]:
        return [issue.public(locale) for issue in self.issues()]

    def stage(self, domain: str, sources: Sequence[tuple[Manifest, Path]]) -> tuple[Path, ...]:
        """Keep verified candidate roots outside the accepted install store."""
        containers = tuple((root, ((manifest, root),), {}) for manifest, root in sources)
        return self.stage_containers(domain, containers)

    def stage_containers(
        self, domain: str,
        containers: Sequence[tuple[Path, Sequence[tuple[Manifest, Path]], Mapping[str, str]]],
    ) -> tuple[Path, ...]:
        """Stage entire standalone or bundle trees with their member identities."""
        staged: list[tuple[Path, list[dict[str, str]]]] = []
        staging_dir = self.path.parent / "conflict-staging"
        if staging_dir.resolve() != staging_dir:
            raise ExtensionFailure(StatusCode.EXTENSION_SOURCE_INVALID, reason="redirected staging directory")
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            for source, members, metadata in containers:
                source = Path(source).resolve()
                _assert_no_symlinks(source)
                target = staging_dir / uuid.uuid4().hex
                if target.is_relative_to(source):
                    raise ExtensionFailure(StatusCode.EXTENSION_SOURCE_INVALID, reason="staging overlaps the source")
                rows: list[dict[str, str]] = []
                # Track ownership before copying, so partial copy failures are
                # cleaned up along with fully materialized candidates.
                staged.append((target, rows))
                for manifest, member_root in members:
                    member_root = Path(member_root).resolve()
                    if not member_root.is_relative_to(source):
                        raise ValueError("candidate member escapes its container")
                    rows.append({
                        **dict(metadata),
                        "package_id": manifest.package_id,
                        "root": str(target / member_root.relative_to(source)),
                        "container_root": str(target),
                    })
                    if self.install_state is not None and not manifest.enable:
                        rows[-1]["disabled"] = "1"
                shutil.copytree(source, target)
            with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
                data = self._read()
                # Another host may discover a startup conflict while these
                # files are being copied. Check under the same lock as commit.
                if any(data.get("startup_pending", {}).values()):
                    raise StartupConflictPendingError()
                candidates = data.setdefault("candidates", {})
                # A lost temporary copy can no longer be replayed. Its stale
                # identity must not block a later upload of the same package.
                for owner, pending in candidates.items():
                    candidates[owner] = list(self._valid_candidate_rows(pending))
                current = candidates.setdefault(domain, [])
                identities = {row["package_id"] for rows in candidates.values() for row in rows}
                for _, rows in staged:
                    for row in rows:
                        package_id = row["package_id"]
                        if package_id in identities:
                            raise ExtensionFailure(
                                StatusCode.EXTENSION_PACKAGE_EXISTS,
                                package_id=package_id, display_name=package_id,
                            )
                        identities.add(package_id)
                current.extend(row for _, rows in staged for row in rows)
                self._write(data)
        except BaseException:
            for root, _ in staged:
                shutil.rmtree(root, ignore_errors=True)
            raise
        return tuple(root for root, _ in staged)

    def _candidate_rows(self, domain: str) -> tuple[dict[str, str], ...]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            rows = self._read().get("candidates", {}).get(domain, ())
            return self._valid_candidate_rows(rows)

    def _valid_candidate_rows(self, rows: Sequence[dict[str, str]]) -> tuple[dict[str, str], ...]:
        staging_dir = self.path.parent / "conflict-staging"
        valid = []
        for row in rows:
            container_root = Path(row.get("container_root", row["root"]))
            root = Path(row["root"])
            if container_root.parent != staging_dir or not root.is_relative_to(container_root):
                continue
            if root.resolve() != root or not root.is_dir():
                continue
            valid.append(row)
        return tuple(valid)

    def candidates(self, domain: str) -> tuple[tuple[str, Path], ...]:
        return tuple((row["package_id"], Path(row["root"]).resolve())
                     for row in self._candidate_rows(domain))

    def candidate_containers(self, domain: str) -> tuple[tuple[Path, Mapping[str, str]], ...]:
        unique: dict[Path, Mapping[str, str]] = {}
        for row in self._candidate_rows(domain):
            unique[Path(row.get("container_root", row["root"])).resolve()] = row
        return tuple(unique.items())

    def candidate_container(self, domain: str, package_id: str) -> Path | None:
        """Find the staged container holding one selected package."""
        row = self.candidate_metadata(domain, package_id)
        return Path(row.get("container_root", row["root"])).resolve() if row else None

    def candidate_metadata(self, domain: str, package_id: str) -> dict[str, str] | None:
        """Return the staged member and its original workflow metadata."""
        rows = [row for row in self._candidate_rows(domain) if row["package_id"] == package_id]
        if len(rows) > 1:
            raise ValueError("multiple staged copies have the same package identity")
        if not rows:
            return None
        return dict(rows[0])

    def clear_candidates(
        self, domain: str, roots: Sequence[Path] | None = None, *, cancelled: bool = False,
    ) -> None:
        """Remove only the replayed containers, retaining concurrently staged work."""
        selected = {Path(root).resolve() for root in roots} if roots is not None else None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            data = self._read()
            rows = data.setdefault("candidates", {}).get(domain, [])
            removed: set[Path] = set()
            retained = []
            for row in rows:
                root = Path(row.get("container_root", row["root"]))
                if selected is None or root in selected:
                    removed.add(root)
                else:
                    retained.append(row)
            data["candidates"][domain] = retained
            if cancelled:
                outcomes = data.setdefault("cancelled_operations", [])
                outcomes.extend(root.name for root in sorted(removed) if root.name not in outcomes)
                data["cancelled_operations"] = outcomes[-1024:]
            self._write(data)
        staging_dir = self.path.parent / "conflict-staging"
        for root in removed:
            if root.parent == staging_dir and root.resolve() == root:
                shutil.rmtree(root, ignore_errors=True)

    def cancelled_operations(self) -> tuple[str, ...]:
        """Return recently cancelled candidate identifiers for reconnecting clients."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            return tuple(self._read().get("cancelled_operations", ()))

    def disable_candidate(self, domain: str, package_id: str) -> bool:
        """Disable a staged copy without editing the uploaded source.

        With shared install state, the host reads the candidate's disabled marker
        through its switch policy on replay. Legacy hosts use the staged manifest.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(str(self.path) + ".lock", mode="a+b", timeout=5):
            data = self._read()
            rows = self._valid_candidate_rows(data.get("candidates", {}).get(domain, ()))
            matches = [Path(row["root"]).resolve() for row in rows if row["package_id"] == package_id]
            if len(matches) > 1:
                raise ExtensionFailure(
                    StatusCode.EXTENSION_PACKAGE_EXISTS, package_id=package_id, display_name=package_id,
                )
            if not matches:
                return False
            if self.install_state is not None:
                for row in rows:
                    if row["package_id"] == package_id:
                        row["disabled"] = "1"
                self._write(data)
                return True
            root = matches[0]
            manifest_path = root / "manifest.json"
            with manifest_path.open("r", encoding="utf-8-sig") as stream:
                document = json.load(stream)
            document["enable"] = False
            descriptor, name = tempfile.mkstemp(prefix="manifest.", suffix=".tmp", dir=root)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(document, stream, ensure_ascii=False, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, manifest_path)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            return True
