"""System package conflict facts are localized, stable, and durable."""

from dataclasses import replace
import json
import shutil

import pytest

from openjiuwen.core.extension.conflicts import (
    ConflictDiagnostics,
    StartupConflictPendingError,
    detect_conflicts,
)
from openjiuwen.core.extension.errors import ExtensionFailure
from openjiuwen.core.extension.manifest import load_manifest
from openjiuwen.core.extension.schema.manifest import PackageDependency

from tests.unit_tests.core.extension.conftest import make_manifest, write_package


def _system(package_id, *, domain="agentserver", **kwargs):
    return replace(make_manifest(package_id, **kwargs), domain=domain)


def test_disabled_packages_do_not_generate_conflicts() -> None:
    disabled = replace(
        _system("a", host=">=9.0.0", requires=(PackageDependency("b", ">=1.0.0"),)),
        enable=False,
    )
    assert detect_conflicts((disabled,), {"agentserver": "1.0.0"}) == ()


def test_missing_and_disabled_dependencies_have_distinct_localized_messages() -> None:
    owner = _system("A", requires=(PackageDependency("B", ""),))
    missing = detect_conflicts((owner,), {})[0]
    disabled = detect_conflicts((owner, replace(_system("B"), enable=False)), {})[0]
    assert missing.public()["message"] == "「A」需要「B」，但未找到这个插件。"
    assert missing.public("en")["message"] == "A requires B, but it was not found."
    assert disabled.public()["message"] == "「A」需要「B」，但它尚未开启。"
    assert disabled.public("en")["message"] == "A requires B, but it is not enabled."
    assert missing.issue_id != disabled.issue_id
    assert missing.options == disabled.options == ("A",)


def test_host_missing_version_and_cycle_messages_have_safe_options() -> None:
    a = _system("a", host=">=2.0.0", requires=(PackageDependency("b", ">=2.0.0"),))
    b = _system("b", version="1.0.0", requires=(PackageDependency("a", ">=1.0.0"),), domain="gateway")
    issues = detect_conflicts((a, b), {"agentserver": "1.0.0", "gateway": "1.0.0"})

    assert len(issues) == 2
    assert all(issue.options == ("a",) for issue in issues)
    assert any("当前为 1.0.0" in issue.message_zh for issue in issues)
    assert all("code" not in issue.public() for issue in issues)
    assert issues == detect_conflicts((b, a), {"agentserver": "1.0.0", "gateway": "1.0.0"})


def test_self_dependency_and_localized_names_survive_restart(tmp_path) -> None:
    root = tmp_path / "planner"
    write_package(root, "planner", requires=(PackageDependency("planner", ">=1.0.0"),))
    path = root / "manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["package"]["domain"] = "gateway"
    document["display"] = {"name": {"zh": "行程助手", "en": "Planner"}}
    path.write_text(json.dumps(document), encoding="utf-8")
    bundle = {"id": "suite", "name": "办公", "name_en": "Office", "version": "2.0.0", "staged": True}
    issues = detect_conflicts([load_manifest(root)], {}, bundles={"planner": bundle})
    report = tmp_path / "install-report.yaml"
    ConflictDiagnostics(report).replace_domain("gateway", issues)
    restored = ConflictDiagnostics(report)
    zh = restored.public_issues("zh")[0]
    en = restored.public_issues("en")[0]
    assert zh["id"] == en["id"]
    assert zh["message"] == "「行程助手」依赖自身，无法开启。"
    assert en["message"] == "Planner depends on itself and cannot be enabled."
    assert en["package_names"] == {"planner": "Planner"}
    assert zh["bundles"]["planner"]["name"] == "办公"
    assert en["bundles"]["planner"]["name"] == "Office"
    assert "name_en" not in en["bundles"]["planner"]


def test_resolved_duplicate_removed_only_after_successful_recheck(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "install-report.yaml")
    issue, peer = detect_conflicts([_system("a", host=">=2"), _system("b", host=">=2")], {})
    store.replace_domain("agentserver", [issue, peer])
    store.replace_domain("gateway", [issue], resolved_issue_id=issue.issue_id)
    assert len(store.issues()) == 2
    store.replace_domain("gateway", [])
    assert len(store.issues()) == 2
    store.replace_domain("gateway", [], resolved_issue_id=issue.issue_id)
    assert store.issues() == (peer,)


def test_cycle_can_disable_either_member() -> None:
    a = _system("a", requires=(PackageDependency("b", ">=1.0.0"),))
    b = _system("b", requires=(PackageDependency("a", ">=1.0.0"),), domain="gateway")
    issues = detect_conflicts((a, b), {})

    assert len(issues) == 1
    assert issues[0].options == ("a", "b")


def test_diagnostics_keep_both_domains_and_localize_on_read(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "install-report.yaml")
    a = _system("a", host=">=2.0.0")
    b = _system("b", domain="gateway", requires=(PackageDependency("absent", ">=1.0.0"),))
    first = detect_conflicts((a, b), {"agentserver": "1.0.0"}, domain="agentserver")
    second = detect_conflicts((a, b), {}, domain="gateway")

    store.replace_domain("agentserver", first)
    store.replace_domain("gateway", second)
    restarted = ConflictDiagnostics(tmp_path / "install-report.yaml")

    assert len(restarted.issues()) == 2
    assert all(row["message"] for row in restarted.public_issues("en"))
    assert all("code" not in row for row in restarted.public_issues("en"))
    restarted.replace_domain("agentserver", ())
    assert len(restarted.issues()) == 1


def test_workspace_marker_survives_another_hosts_version_update(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "report.yaml")
    install_dir = tmp_path / "packages"
    store.set_host_version("agentserver", "1.0.0", install_dir=install_dir)
    store.set_host_version("gateway", "2.0.0")
    snapshot = json.loads(store.path.read_text(encoding="utf-8"))
    assert snapshot["workspace_install_dir"] == str(install_dir.resolve())
    assert store.host_versions() == {"agentserver": "1.0.0", "gateway": "2.0.0"}


def test_unknown_host_version_is_a_conflict() -> None:
    manifest = _system("a", host=">=2.0.0")
    assert detect_conflicts((manifest,), {})[0].options == ("a",)
    assert detect_conflicts((manifest,), {"agentserver": "invalid"})[0].options == ("a",)


def test_cycle_identity_changes_when_another_members_version_changes() -> None:
    a = _system("a", requires=(PackageDependency("b", ">=1.0.0"),))
    b = _system("b", requires=(PackageDependency("a", ">=1.0.0"),), domain="gateway")
    original = detect_conflicts((a, b), {})[0]
    changed = detect_conflicts((a, replace(b, version="2.0.0")), {})[0]
    assert original.issue_id != changed.issue_id
    assert original == detect_conflicts((b, a), {})[0]


def test_dense_cycle_is_reported_as_one_mutually_dependent_group() -> None:
    ids = [f"plugin-{index:02}" for index in range(20)]
    manifests = tuple(
        _system(
            package_id,
            requires=tuple(PackageDependency(dependency, ">=1.0.0") for dependency in ids if dependency != package_id),
        )
        for package_id in ids
    )
    issues = detect_conflicts(manifests, {})
    assert len(issues) == 1
    assert issues[0].options == tuple(ids)


def test_snapshot_preserves_friendly_package_names(tmp_path) -> None:
    manifest = _system("a", display_name="My plugin", host=">=2.0.0")
    store = ConflictDiagnostics(tmp_path / "report.yaml")
    store.replace_domain("agentserver", detect_conflicts((manifest,), {}))
    assert store.public_issues("en")[0]["package_names"] == {"a": "My plugin"}


def test_bundle_uninstall_scope_survives_restart_and_changes_issue_identity(tmp_path) -> None:
    owner = _system("a", requires=(PackageDependency("b", ">=2.0.0"),))
    dependency = _system("b")
    bundle = {"id": "suite", "name": "Office", "version": "1.0.0", "staged": True}

    def detect(**changes):
        return detect_conflicts(
            (owner, dependency),
            {},
            bundles={
                "a": {**bundle, **changes, "path": "private"},
                "b": {"id": "unrelated", "name": "Other", "version": "1.0.0", "staged": False},
            },
        )[0]

    issue = detect()
    assert issue.issue_id == detect(name="Renamed").issue_id
    assert issue.issue_id != detect(staged=False).issue_id
    assert issue.issue_id != detect(version="2.0.0").issue_id
    assert issue.issue_id != detect(id="other").issue_id
    path = tmp_path / "report.yaml"
    ConflictDiagnostics(path).replace_domain("agentserver", (issue,))
    assert ConflictDiagnostics(path).public_issues()[0]["bundles"] == {"a": bundle}


def test_replay_cleanup_retains_newly_staged_candidates(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_package(first, "a")
    write_package(second, "b")
    replayed = store.stage("agentserver", ((_system("a"), first),))
    queued = store.stage("agentserver", ((_system("b"), second),))

    store.clear_candidates("agentserver", replayed)

    assert store.candidates("agentserver") == (("b", queued[0]),)
    assert not replayed[0].exists()
    assert queued[0].exists()
    assert first.exists()


def test_cancelled_staging_is_visible_after_restart(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    source = tmp_path / "source"
    write_package(source, "a")
    staged = store.stage("agentserver", ((_system("a"), source),))
    operation_id = staged[0].name
    store.clear_candidates("agentserver", staged, cancelled=True)
    assert operation_id in ConflictDiagnostics(tmp_path / "state" / "report.yaml").cancelled_operations()
    assert not staged[0].exists()


def test_duplicate_staged_identity_is_rejected_without_losing_original(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    source = tmp_path / "source"
    write_package(source, "a")
    roots = store.stage("agentserver", ((_system("a"), source),))

    with pytest.raises(ExtensionFailure) as error:
        store.stage("agentserver", ((_system("a", version="2.0.0"), source),))

    assert error.value.status.name == "EXTENSION_PACKAGE_EXISTS"
    assert store.candidates("agentserver") == (("a", roots[0]),)
    assert store.disable_candidate("agentserver", "a")
    assert json.loads((roots[0] / "manifest.json").read_text())["enable"] is False
    assert "enable" not in json.loads((source / "manifest.json").read_text())


def test_lost_staged_copy_does_not_block_a_new_upload(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    source = tmp_path / "source"
    write_package(source, "a")
    first = store.stage("agentserver", ((_system("a"), source),))
    shutil.rmtree(first[0])
    second = store.stage("agentserver", ((_system("a"), source),))
    assert store.candidates("agentserver") == (("a", second[0]),)


def test_redirected_staging_cannot_modify_another_workspace(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    source = tmp_path / "source"
    write_package(source, "a")
    first = store.stage("agentserver", ((_system("a"), source),))
    staging = first[0].parent
    outside = tmp_path / "other-workspace"
    staging.rename(outside)
    try:
        staging.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")
    assert not store.disable_candidate("agentserver", "a")
    with pytest.raises(ExtensionFailure, match="redirected staging"):
        store.stage("agentserver", ((_system("a"), source),))
    store.clear_candidates("agentserver")
    assert (outside / first[0].name / "manifest.json").is_file()


def test_failed_staging_removes_partial_copy(tmp_path, monkeypatch) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    source = tmp_path / "source"
    write_package(source, "a")

    def fail_copy(_source, target):
        target.mkdir()
        (target / "partial").write_text("partial")
        raise OSError("copy failed")

    monkeypatch.setattr("openjiuwen.core.extension.conflicts.shutil.copytree", fail_copy)
    with pytest.raises(OSError, match="copy failed"):
        store.stage("agentserver", ((_system("a"), source),))
    assert list((store.path.parent / "conflict-staging").iterdir()) == []
    assert store.candidates("agentserver") == ()


def test_startup_barrier_is_durable_and_owned_by_each_host(tmp_path) -> None:
    report = tmp_path / "state" / "report.yaml"
    swarm = ConflictDiagnostics(report)
    gateway = ConflictDiagnostics(report)
    assert not swarm.startup_pending()

    swarm.set_startup_pending("agentserver", True)
    assert gateway.startup_pending()
    gateway.set_startup_pending("gateway", True)
    swarm.set_startup_pending("agentserver", False)

    restarted = ConflictDiagnostics(report)
    assert restarted.startup_pending()
    restarted.set_startup_pending("gateway", False)
    assert not swarm.startup_pending()


def test_startup_barrier_rejects_new_staging_and_preserves_old_candidates(tmp_path) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    old = tmp_path / "old"
    new = tmp_path / "new"
    write_package(old, "old")
    write_package(new, "new")
    existing = store.stage("agentserver", ((_system("old"), old),))
    store.set_startup_pending("gateway", True)

    with pytest.raises(StartupConflictPendingError) as error:
        store.stage("agentserver", ((_system("new"), new),))

    assert str(error.value) == "请先处理启动时发现的插件冲突。"
    assert error.value.message("en") == "Please resolve the plugin conflicts found at startup first."
    assert store.candidates("agentserver") == (("old", existing[0]),)
    assert set((store.path.parent / "conflict-staging").iterdir()) == set(existing)
    assert new.is_dir()


def test_startup_barrier_is_checked_again_at_staging_commit(tmp_path, monkeypatch) -> None:
    store = ConflictDiagnostics(tmp_path / "state" / "report.yaml")
    source = tmp_path / "source"
    write_package(source, "a", module="extension.py")
    real_copy = shutil.copytree

    def discover_conflict_during_copy(source_root, target):
        result = real_copy(source_root, target)
        ConflictDiagnostics(tmp_path / "state" / "report.yaml").set_startup_pending("gateway", True)
        return result

    assert not store.startup_pending()
    monkeypatch.setattr("openjiuwen.core.extension.conflicts.shutil.copytree", discover_conflict_during_copy)
    with pytest.raises(StartupConflictPendingError):
        store.stage("agentserver", ((_system("a"), source),))
    assert store.startup_pending()
    assert store.candidates("agentserver") == ()
    assert list((store.path.parent / "conflict-staging").iterdir()) == []


def test_pending_enable_survives_reopening_and_keeps_other_domain(tmp_path) -> None:
    report = tmp_path / "report.yaml"
    diagnostics = ConflictDiagnostics(report)
    diagnostics.set_pending_enable("agentserver", "app", "1.0.0")
    diagnostics.set_pending_enable("gateway", "gateway.app", "2.0.0")
    reopened = ConflictDiagnostics(report)
    assert reopened.pending_enables() == {
        "agentserver": {"package_id": "app", "version": "1.0.0"},
        "gateway": {"package_id": "gateway.app", "version": "2.0.0"},
    }
    with pytest.raises(ValueError):
        reopened.set_pending_enable("agentserver", "another", "1.0.0")
    assert not reopened.clear_pending_enable("agentserver", "another")
    assert reopened.clear_pending_enable("agentserver", "app")
    assert "gateway" in reopened.pending_enables()
