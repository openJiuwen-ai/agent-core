"""Exercise configured Runtime entry points with local inventory and native-model doubles."""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.symphony import (
    CapabilityDescriptor, EvolutionSubmitResult, FingerprintService, SymphonyConfig, SymphonyRuntime,
)
from openjiuwen.symphony.discovery import CapabilityCandidate


def make_config(tmp_path, **overrides):
    return SymphonyConfig.model_validate({
        "capability": {"sources": [{"type": "skill", "root": str(tmp_path / "capabilities")}]},
        "storage": {"artifact_root": str(tmp_path / "runtime")},
        **overrides,
    })


def write_capability(tmp_path, name="alpha", description="Process invoice documents"):
    root = tmp_path / "capabilities" / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n# {name}\nInvoice processing instructions.\n")
    return root


@pytest.mark.asyncio
async def test_constructor_is_lazy_isolated_and_does_not_close_host_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    model = SimpleNamespace(invoke=AsyncMock(), aclose=AsyncMock())
    config = SymphonyConfig(
        capability={"sources": [{"type": "skill", "root": "capabilities"}]},
        storage={"artifact_root": "runtime"},
    )
    runtime = SymphonyRuntime(model, config)
    config.retrieval.prompt.preferred_capability_ids.append("external-mutation")
    assert "external-mutation" not in runtime.config.retrieval.prompt.preferred_capability_ids
    assert runtime.config.capability.sources[0].root == str(tmp_path / "capabilities")
    assert runtime.config.storage.artifact_root == str(tmp_path / "runtime")
    assert not (tmp_path / "runtime").exists()
    assert not hasattr(runtime, "graph_engine") and not hasattr(runtime, "flow_engine")
    await runtime.aclose()
    await runtime.aclose()
    model.invoke.assert_not_called()
    model.aclose.assert_not_called()
    assert not (tmp_path / "runtime").exists()


def test_runtime_validates_every_source_before_creating_artifacts(tmp_path):
    config = make_config(tmp_path, capability={"sources": [
        {"type": "skill", "root": str(tmp_path / "skills")},
        {"type": "expert", "root": str(tmp_path / "runtime" / "experts")},
    ]})
    with pytest.raises(ValueError, match=r"capability\.sources\.1\.root"):
        SymphonyRuntime(None, config)
    assert not (tmp_path / "runtime").exists()


@pytest.mark.asyncio
async def test_independent_disabled_capabilities_are_queryable_but_reject_execution(tmp_path):
    runtime = SymphonyRuntime(None, make_config(tmp_path, retrieval={"enabled": False}, orchestration={"enabled": False}))
    assert runtime.retrieval.status()["enabled"] is False
    assert runtime.orchestration.status().enabled is False
    assert runtime.flow.status()["enabled"] is False
    for operation in (runtime.retrieval.build, runtime.orchestration.build):
        with pytest.raises(RuntimeError, match="disabled"):
            await operation()
    with pytest.raises(RuntimeError, match="disabled"):
        runtime.retrieval.read()
    with pytest.raises(RuntimeError, match="disabled"):
        runtime.retrieval.bind_search(config=runtime.config.retrieval.model_copy(update={"enabled": True}))
    with pytest.raises(RuntimeError, match="disabled"):
        await runtime.retrieval.search(query="invoice")
    with pytest.raises(RuntimeError, match="disabled"):
        await runtime.flow.start()
    await runtime.aclose()
    assert not (tmp_path / "runtime").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("orchestration", [{}, {"enabled": False, "experience": {"enabled": True}}])
async def test_disabled_experience_rejects_all_new_evidence_without_creating_storage(tmp_path, orchestration):
    runtime = SymphonyRuntime(None, make_config(tmp_path, orchestration=orchestration))
    try:
        assert not runtime.flow.enabled
        assert await runtime.submit_evolution(
            None, {}, session_id="session", capture_mode="agent",
        ) == EvolutionSubmitResult(None)
        with pytest.raises(RuntimeError, match="disabled"):
            runtime.orchestration.submit_observation(None)
        with pytest.raises(RuntimeError, match="disabled"):
            await runtime.flow.start()
        assert not (tmp_path / "runtime").exists()
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("with_skill", [True, False])
@pytest.mark.asyncio
async def test_host_mcp_catalog_binds_independently_of_directory_readers(tmp_path, with_skill):
    # A valid Skill inside the MCP package must stay out of the static inventory.
    write_capability(tmp_path / "mcp", "package-only")
    sources = [{"type": "mcp", "root": str(tmp_path / "mcp" / "capabilities")}]
    expected = []
    if with_skill:
        write_capability(tmp_path)
        sources.append({"type": "skill", "root": str(tmp_path / "capabilities")})
        expected = ["alpha"]
    runtime = SymphonyRuntime(None, make_config(tmp_path, capability={"sources": sources}))
    catalog = AsyncMock(return_value=[CapabilityCandidate(
        CapabilityDescriptor(capability_type="mcp", capability_id="office", name="Office", description="ledger"),
    )])
    try:
        runtime.retrieval.bind_search(catalog_candidates=catalog)
        tool, = runtime.retrieval.get_tools()
        assert tool.card.name == "capability_search"
        selector = tool.card.input_params["properties"]["type"]
        assert selector["type"] == "array" and selector["items"]["enum"] == ["skill", "expert", "mcp"]
        result = await tool.invoke({"type": "mcp", "query": ["ledger"], "top_k": 2})
        assert [(item["type"], item["id"]) for item in result["matches"]] == [("mcp", "office")]
        catalog.assert_awaited_once_with("mcp")
        with pytest.raises(ValueError, match="type must be one of"):
            await runtime.retrieval.search("ledger", type="connector")
        result = await runtime.retrieval.search(type=["skill"], operation="list")
        assert result.detailed_output["observed_skill_ids"] == expected
        assert runtime.retrieval.status()["counts"]["capability_count"] == len(expected)
        if with_skill:
            assert runtime.retrieval.artifact_root == tmp_path / "runtime" / "tree"
            assert (await runtime.retrieval.build())["success"]
            assert runtime.retrieval.status()["indexed_count"] == 1
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_discovery_skips_invalid_manifest_and_preserves_published_index(tmp_path):
    write_capability(tmp_path)
    write_capability(tmp_path, "broken")
    runtime = SymphonyRuntime(None, make_config(tmp_path, retrieval={"use_existing_index": True}))
    try:
        built = await runtime.retrieval.build()
        assert built["success"], built
        fingerprint = tmp_path / "runtime" / "cache" / "fingerprints" / "fingerprint.json"
        published_fingerprint = fingerprint.read_bytes()
        write_capability(tmp_path, "broken", "Unquoted key: value")

        tool, = runtime.retrieval.get_tools()
        assert tool.card.name == "capability_search"
        result = await tool.invoke({"type": ["skill"], "query": "invoice"})
        assert result.detailed_output["observed_skill_ids"] == ["alpha"]

        status = runtime.retrieval.status()
        assert status["index_exists"] and status["version"] == built["version"]
        assert not status["fresh"]
        assert any(
            diagnostic.get("code") == "invalid_frontmatter" and diagnostic.get("path") == "broken/SKILL.md"
            for diagnostic in status["diagnostics"]
        )
        with pytest.raises(ValueError, match=r"invalid_frontmatter.*broken/SKILL\.md"):
            await runtime.retrieval.build()
        assert runtime.retrieval.read()["version"] == built["version"]
        assert fingerprint.read_bytes() == published_fingerprint

        write_capability(tmp_path, "broken")
        result = await tool.invoke({"type": ["skill"], "query": "invoice"})
        assert set(result.detailed_output["observed_skill_ids"]) == {"alpha", "broken"}
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_no_model_discovery_and_fallback_build_with_real_directory(tmp_path):
    write_capability(tmp_path)
    runtime = SymphonyRuntime(None, make_config(tmp_path, retrieval={"prompt": {"context_window_tokens": 4000}, "output": {"max_results": 2}}))
    directory = runtime.retrieval.bind_search(session_scope="test")
    settings = directory.settings
    assert settings == runtime.config.retrieval
    assert settings is not runtime.config.retrieval
    runtime.config.retrieval.prompt.preferred_capability_ids.append("runtime-mutation")
    assert "runtime-mutation" not in settings.prompt.preferred_capability_ids
    assert [r.worker_id for r in directory.records()] == ["alpha"]
    assert settings.prompt.candidate_budget_tokens == 40
    result = await runtime.retrieval.search(query="invoice")
    assert "alpha" in str(result)
    built = await runtime.retrieval.build()
    assert built["success"], built
    assert runtime.retrieval.read() is not None
    assert json.loads((tmp_path / "runtime" / "runtime.json").read_text())["schema_version"] == "symphony.runtime.v1"
    with pytest.raises(ValueError, match="requires a model"):
        await runtime.orchestration.build()
    with pytest.raises(ValueError, match="requires a model"):
        await runtime.orchestration.plan("invoice", type="skill")
    await runtime.aclose()


@pytest.mark.asyncio
async def test_live_session_visibility_and_additional_directory_do_not_enter_config(tmp_path):
    write_capability(tmp_path, "alpha")
    overlay = tmp_path / "session"
    write_capability(overlay, "session-only")
    disabled = set()
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    directory = runtime.retrieval.bind_search(
        session_scope="overlay", capability_directories=[tmp_path / "capabilities", overlay / "capabilities"],
        disabled_capability_ids=lambda: disabled, visible_capability_ids=lambda: {"alpha", "session-only"},
    )
    assert set(directory.selection_cards()) == {"alpha", "session-only"}
    disabled.add("session-only")
    assert set(directory.selection_cards(refresh=True)) == {"alpha"}
    assert runtime.config.capability.sources[0].root == str(tmp_path / "capabilities")
    await runtime.aclose()


@pytest.mark.asyncio
async def test_layout_rejects_legacy_and_different_collection_without_deleting_files(tmp_path):
    write_capability(tmp_path)
    legacy = tmp_path / "runtime"
    legacy.mkdir()
    old = legacy / "old.json"
    old.write_text("historical")
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    with pytest.raises(ValueError, match="layout|populated"):
        await runtime.retrieval.build()
    assert old.read_text() == "historical"
    await runtime.aclose()
    old.unlink()
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    assert (await runtime.retrieval.build())["success"]
    await runtime.aclose()
    other = SymphonyRuntime(None, make_config(tmp_path, capability={
        "sources": [{"type": "skill", "root": str(tmp_path / "other")}],
    }))
    with pytest.raises(ValueError, match="different collection"):
        other.retrieval.read()
    await other.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_snapshot_before_first_build_leaves_runtime_unbound(tmp_path, force):
    write_capability(tmp_path)
    root = tmp_path / "runtime"
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    try:
        with pytest.raises(FileNotFoundError, match="static graph must be published"):
            runtime.capture_graph_snapshot()
        assert not root.exists()
        assert not runtime.orchestration.status().exists

        built = await runtime.orchestration.build(force=force)
        assert (root / "runtime.json").is_file()
        assert runtime.capture_graph_snapshot()["static_revision"] == built.version
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_lock", [False, True])
@pytest.mark.parametrize("with_finder_metadata", [False, True])
async def test_first_graph_build_recovers_snapshot_scaffold(tmp_path, with_lock, with_finder_metadata):
    write_capability(tmp_path)
    root = tmp_path / "runtime"
    graph = root / "graph"
    graph.mkdir(parents=True)
    if with_lock:
        (graph / ".publish.lock").touch()
    finder_metadata = graph / ".DS_Store"
    if with_finder_metadata:
        finder_metadata.write_bytes(b"finder metadata")
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    try:
        assert not runtime.orchestration.status().exists
        assert not (root / "runtime.json").exists()

        built = await runtime.orchestration.build()
        assert runtime.orchestration.status().version == built.version
        assert (root / "runtime.json").is_file()
        if with_finder_metadata:
            assert finder_metadata.read_bytes() == b"finder metadata"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["lstat", "iterdir"])
async def test_graph_build_recovers_when_snapshot_scaffold_disappears(tmp_path, monkeypatch, operation):
    write_capability(tmp_path)
    root = tmp_path / "runtime"
    graph = root / "graph"
    graph.mkdir(parents=True)
    read_directory = getattr(type(graph), operation)

    def remove_before_read(path):
        if path == graph:
            graph.rmdir()
        return read_directory(path)

    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(type(graph), operation, remove_before_read)
            assert not runtime.orchestration.status().exists
        assert not graph.exists()
        assert not (root / "runtime.json").exists()

        built = await runtime.orchestration.build()
        assert runtime.orchestration.status().version == built.version
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_first_graph_build_preserves_unreadable_directory_error(tmp_path, monkeypatch):
    write_capability(tmp_path)
    root = tmp_path / "runtime"
    graph = root / "graph"
    graph.mkdir(parents=True)
    list_directory = type(graph).iterdir

    def deny_graph_listing(path):
        if path == graph:
            raise PermissionError("cannot list the graph directory")
        return list_directory(path)

    monkeypatch.setattr(type(graph), "iterdir", deny_graph_listing)
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    try:
        with pytest.raises(PermissionError, match="cannot list the graph directory"):
            await runtime.orchestration.build()
        assert not (root / "runtime.json").exists()
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [
    "current.json", "versions", "lock-directory", "nonempty-lock", "lock-symlink", "finder-directory", "finder-symlink",
])
async def test_graph_binding_rejects_other_contents_in_unbound_graph_dir(tmp_path, entry):
    write_capability(tmp_path)
    root = tmp_path / "runtime"
    graph = root / "graph"
    graph.mkdir(parents=True)
    if entry == "versions":
        (graph / entry).mkdir()
    elif entry == "lock-directory":
        (graph / ".publish.lock").mkdir()
    elif entry == "finder-directory":
        (graph / ".DS_Store").mkdir()
    elif entry in {"lock-symlink", "finder-symlink"}:
        filename = ".publish.lock" if entry == "lock-symlink" else ".DS_Store"
        target = tmp_path / "outside-graph"
        target.touch()
        try:
            (graph / filename).symlink_to(target)
        except OSError:
            pytest.skip("Creating a symlink requires filesystem support")
    else:
        filename = ".publish.lock" if entry == "nonempty-lock" else entry
        (graph / filename).write_text("historical", encoding="utf-8")
    original_entries = sorted(item.name for item in graph.iterdir())
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    try:
        with pytest.raises(ValueError, match="Unsupported Symphony artifact layout"):
            runtime.orchestration.status()
        with pytest.raises(ValueError, match="populated before collection binding"):
            await runtime.orchestration.build()
        assert not (root / "runtime.json").exists()
        assert sorted(item.name for item in graph.iterdir()) == original_entries
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_graph_build_binds_root_with_catalog_fingerprints_and_finder_metadata(tmp_path):
    write_capability(tmp_path)
    experts = tmp_path / "experts"
    experts.mkdir()
    root = tmp_path / "runtime"
    fingerprints = root / "cache" / "fingerprints"
    catalog_files = []
    for kind in ("expert", "connector", "mcp"):
        cache = fingerprints / kind / "fingerprint.json"
        cache.parent.mkdir(parents=True)
        cache.write_text("{}")
        catalog_files.append(cache)
    finder_files = [directory / ".DS_Store" for directory in (root, root / "cache", fingerprints)]
    config = make_config(tmp_path, capability={"sources": [
        {"type": "skill", "root": str(tmp_path / "capabilities")},
        {"type": "expert", "root": str(experts)},
    ]})
    runtime = SymphonyRuntime(GraphModel(), config)
    try:
        taxonomy_root = runtime.retrieval.artifact_root.parent
        taxonomy_root.mkdir(parents=True)
        finder_files.append(taxonomy_root / ".DS_Store")
        for path in finder_files:
            path.write_bytes(b"finder metadata")

        assert not runtime.orchestration.status().exists
        assert not (root / "runtime.json").exists()

        built = await runtime.orchestration.build(force=True)
        assert runtime.orchestration.status().version == built.version
        assert runtime.orchestration.read()["schema_version"] == "2.0"
        assert (root / "runtime.json").is_file()
        assert (taxonomy_root / "runtime.json").is_file()
        assert all(path.read_text() == "{}" for path in catalog_files)
        assert all(path.read_bytes() == b"finder metadata" for path in finder_files)
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_graph_binding_rejects_unowned_skill_fingerprints_alongside_catalog_cache(tmp_path):
    write_capability(tmp_path)
    root = tmp_path / "runtime"
    fingerprints = root / "cache" / "fingerprints"
    (fingerprints / "connector").mkdir(parents=True)
    legacy = fingerprints / "fingerprint.json"
    legacy.write_text("historical")
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    try:
        with pytest.raises(ValueError, match="Unsupported Symphony artifact layout"):
            runtime.orchestration.status()
        with pytest.raises(ValueError, match="populated before collection binding"):
            await runtime.orchestration.build()
        assert not (root / "runtime.json").exists()
        assert legacy.read_text() == "historical"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_async_prepare_hook_cancel_cannot_publish_or_leak_worker(tmp_path):
    write_capability(tmp_path)
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def prepare(_path):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            exited.set()

    task = asyncio.create_task(runtime.retrieval.build(prepare_artifact=prepare))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    await asyncio.wait_for(exited.wait(), 5)
    assert not (tmp_path / "runtime" / "tree" / "index" / "commit.json").exists()
    await runtime.aclose()


@pytest.mark.asyncio
async def test_tree_status_is_read_only_and_build_metadata_tracks_reuse(tmp_path):
    write_capability(tmp_path)
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    initial = runtime.retrieval.status()
    assert initial["counts"]["added_count"] == 1
    assert initial["version"] == ""
    assert not (tmp_path / "runtime").exists()
    first = await runtime.retrieval.build()
    assert first["success"] and first["build_id"] and first["version"]
    assert first["counts"]["added_count"] == 1
    assert first["counts"]["reused_count"] == 0
    reused = await runtime.retrieval.build()
    assert reused["build_id"] != first["build_id"]
    assert reused["version"] == first["version"]
    assert reused["counts"]["reused_count"] == 1
    assert reused["counts"]["added_count"] == 0
    assert runtime.retrieval.read()["version"] == first["version"]
    assert runtime.retrieval.status()["version"] == first["version"]
    await runtime.aclose()


@pytest.mark.asyncio
async def test_cancel_wrong_tree_build_id_does_not_cancel_current_build(tmp_path):
    write_capability(tmp_path)
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()

    async def prepare(_path):
        entered.set()
        await release.wait()

    task = asyncio.create_task(runtime.retrieval.build(prepare_artifact=prepare))
    await asyncio.wait_for(entered.wait(), 5)
    status = await runtime.retrieval.cancel_build(build_id="another-request")
    assert status["status"] == "running"
    assert not task.done()
    release.set()
    assert (await asyncio.wait_for(task, 5))["success"]
    await runtime.aclose()


class GraphModel:
    def __init__(self):
        self.calls = 0

    async def invoke(self, messages, **kwargs):
        self.calls += 1
        try:
            payload = json.loads(messages[-1]["content"])
        except json.JSONDecodeError:
            names = re.findall(r"^### (.+)$", messages[-1]["content"], re.MULTILINE)
            return SimpleNamespace(content=json.dumps({"skills/documents": names}), finish_reason="stop")
        return SimpleNamespace(content=json.dumps({"matches": [
            {"id": item["id"], "direction": next(iter(item["directions"])), "confidence": 0.95}
            for item in payload.get("candidates", [])
        ]}))


@pytest.mark.asyncio
@pytest.mark.parametrize("first, second, force, extractions", [
    ("retrieval", "orchestration", False, 1),
    ("orchestration", "retrieval", True, 2),
])
async def test_concurrent_graph_and_tree_builds_wait_for_shared_skill_fingerprints(
    tmp_path, monkeypatch, first, second, force, extractions,
):
    write_capability(tmp_path)
    config = make_config(
        tmp_path,
        retrieval={"enabled": True},
        orchestration={"enabled": True},
        capability={
            "sources": [{"type": "skill", "root": str(tmp_path / "capabilities")}],
            "fingerprint": {"extraction": {"llm_enabled": True}},
        },
    )
    extracting, release, acquiring = asyncio.Event(), asyncio.Event(), asyncio.Event()
    acquire_process_lock = FingerprintService._acquire_process_lock

    async def observe_acquire(service):
        if extracting.is_set():
            acquiring.set()
        await acquire_process_lock(service)

    monkeypatch.setattr(FingerprintService, "_acquire_process_lock", observe_acquire)

    class Model(GraphModel):
        model_config = SimpleNamespace(model_name="fixture")
        extractions = 0

        async def invoke(self, messages, **kwargs):
            if "Extract a capability fingerprint" in messages[0]["content"]:
                self.extractions += 1
                extracting.set()
                await release.wait()
                return SimpleNamespace(content='{"semantic_profile": {"summary": "Invoice helper"}}')
            return await super().invoke(messages, **kwargs)

    model = Model()
    owner, waiter = SymphonyRuntime(model, config), SymphonyRuntime(model, config)
    owner_task = asyncio.create_task(getattr(owner, first).build())
    try:
        await asyncio.wait_for(extracting.wait(), 5)
        build = getattr(waiter, second).build
        cancelled = asyncio.create_task(build(force=force))
        await asyncio.wait_for(acquiring.wait(), 5)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not owner_task.done()

        acquiring.clear()
        pending = asyncio.create_task(build(force=force))
        await asyncio.wait_for(acquiring.wait(), 5)
        release.set()
        await asyncio.wait_for(asyncio.gather(owner_task, pending), 5)
        assert waiter.orchestration.status().exists and waiter.retrieval.status()["index_exists"]
        assert model.extractions == extractions
    finally:
        release.set()
        await asyncio.gather(owner_task, return_exceptions=True)
        await asyncio.gather(owner.aclose(), waiter.aclose())


@pytest.mark.asyncio
async def test_retrieval_build_and_graph_share_fingerprint_extraction(tmp_path):
    skill = write_capability(tmp_path) / "SKILL.md"

    class FingerprintModel(GraphModel):
        model_config = SimpleNamespace(model_name="fixture")
        extractions = 0

        async def invoke(self, messages, **kwargs):
            if "Extract a capability fingerprint" in messages[0]["content"]:
                self.extractions += 1
                return SimpleNamespace(content=json.dumps({
                    "semantic_profile": {"summary": "Invoice helper", "use_cases": ["escrowreconciliation"]},
                }))
            return await super().invoke(messages, **kwargs)

    config = make_config(tmp_path, orchestration={"enabled": False}).model_dump()
    config["capability"]["fingerprint"]["extraction"]["llm_enabled"] = True
    model = FingerprintModel()
    runtime = SymphonyRuntime(model, SymphonyConfig.model_validate(config))
    disabled = set()
    try:
        assert (await runtime.retrieval.build())["success"]
        assert model.extractions == 1
        runtime.retrieval.bind_search(disabled_capability_ids=lambda: disabled)
        tool, = runtime.retrieval.get_tools()
        result = await tool.invoke({"type": "skill", "query": "escrowreconciliation"})
        assert result.detailed_output["observed_skill_ids"] == ["alpha"]
        assert "Invoice helper" in result
        assert model.extractions == 1
    finally:
        await runtime.aclose()

    config["orchestration"]["enabled"] = True
    runtime = SymphonyRuntime(model, SymphonyConfig.model_validate(config))
    try:
        graph = await runtime.orchestration.build()
        assert graph.counts["reused_count"] == 1
        assert model.extractions == 1
        published = graph.graph_path.with_name("fingerprint.json")
        shared = tmp_path / "runtime" / "cache" / "fingerprints" / "fingerprint.json"
        assert published.read_bytes() == shared.read_bytes()
        runtime.retrieval.bind_search(disabled_capability_ids=lambda: disabled)
        disabled.add("alpha")
        hidden = await runtime.retrieval.search("escrowreconciliation", type="skill")
        assert not hidden.detailed_output["observed_skill_ids"]
        disabled.clear()
        skill.write_text(skill.read_text().replace("Process invoice documents", "Prepare payroll"))
        stale = await runtime.retrieval.search("escrowreconciliation", type="skill")
        assert not stale.detailed_output["observed_skill_ids"]
        current = await runtime.retrieval.search("payroll", type="skill")
        assert "Prepare payroll" in current
        assert (await runtime.retrieval.build())["success"]
        assert model.extractions == 2
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_experience_distills_on_third_success_and_planning_can_read_after_disabling_it(tmp_path):
    for name in ("alpha", "beta"):
        write_capability(tmp_path, name)
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path, orchestration={"experience": {"enabled": True}}))
    try:
        await runtime.orchestration.build()
        initial = runtime.capture_graph_snapshot()
        for index in range(3):
            trace_id = f"trace-{index}"
            execution = {
                "trace_id": trace_id, "query": "Process invoice documents", "outcome": "success",
                "graph_snapshot": initial,
                "graph": {
                    "id": trace_id, "type": "execution_graph", "directed": True,
                    "nodes": {
                        f"skill:{name}": {"label": "skill", "metadata": {
                            "capability_type": "skill", "version": "1.0.0", "skill_type": "skill",
                        }}
                        for name in ("alpha", "beta")
                    },
                    "edges": [{"source": "skill:alpha", "target": "skill:beta", "relation": "can_feed",
                               "metadata": {"success": True}}],
                },
            }
            result = await runtime.submit_evolution(None, execution, session_id=trace_id, capture_mode="agent")
            assert result.graph_receipt.status == "accepted"
            assert bool(result.new_candidates) == (index == 2)
        await asyncio.to_thread(runtime.orchestration.flush_observations)
        learned = runtime.capture_graph_snapshot()
        assert learned["observation_revision"] != initial["observation_revision"]
        assert len(runtime.flow.store.read_evidence()) == 3
    finally:
        await runtime.aclose()

    config = make_config(tmp_path, orchestration={"plan": {"dynamic_graph_enabled": True}})
    reader = SymphonyRuntime(GraphModel(), config)
    try:
        assert not reader.flow.enabled
        planned = (await reader.orchestration.plan("invoice", type="skill", candidate_ids=[])).to_dict()["planned_graph"]
        assert planned["graph_snapshot"]["observation_revision"] == learned["observation_revision"]
    finally:
        await reader.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fast", "beam"])
@pytest.mark.parametrize("candidates", [[], ["unavailable"]])
async def test_empty_or_unknown_candidate_set_never_expands_to_inventory(tmp_path, mode, candidates):
    write_capability(tmp_path)
    model = GraphModel()
    runtime = SymphonyRuntime(model, make_config(tmp_path, orchestration={"plan": {"mode": mode}}))
    await runtime.orchestration.build()
    calls_before = model.calls
    result = (await runtime.orchestration.plan("invoice", type="skill", candidate_ids=candidates)).to_dict()["planned_graph"]["graph"]
    assert result["metadata"]["status"] == "no_plan"
    assert result["nodes"] == {} and result["edges"] == []
    assert model.calls == calls_before
    await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["retrieval", "orchestration"])
async def test_inventory_change_in_prepare_hook_keeps_previous_version(tmp_path, kind):
    root = write_capability(tmp_path)
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    engine = getattr(runtime, kind)
    first = await engine.build()
    version = first["version"] if kind == "retrieval" else first.version

    def change(_path):
        path = root / "SKILL.md"
        path.write_text(path.read_text() + "\nChanged while building.\n")

    if kind == "retrieval":
        result = await engine.build(force=True, prepare_artifact=change)
        assert result["success"] is False
        assert "inventory changed" in result["result"]
        assert engine.status()["version"] == version
    else:
        with pytest.raises(RuntimeError, match="inventory changed"):
            await engine.build(force=True, prepare_artifact=change)
        assert engine.status().version == version
    await runtime.aclose()


@pytest.mark.asyncio
async def test_first_search_does_not_claim_unbound_storage(tmp_path):
    write_capability(tmp_path)
    runtime = SymphonyRuntime(None, make_config(tmp_path, retrieval={"use_existing_index": True}))
    result = await runtime.retrieval.search(query="invoice")
    assert [(row["type"], row["id"]) for row in result["matches"]] == [("skill", "alpha")]
    assert not (tmp_path / "runtime").exists()
    assert (await runtime.retrieval.build())["success"]
    await runtime.aclose()


@pytest.mark.asyncio
async def test_close_drains_graph_mutation_before_it_can_publish(tmp_path):
    write_capability(tmp_path)
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    original = await runtime.orchestration.build()
    write_capability(tmp_path, "beta")
    revision = runtime.orchestration._inventory.scan().source_snapshot.snapshot_id
    entered = asyncio.Event()

    async def prepare(_path):
        entered.set()
        await asyncio.Event().wait()

    runtime.orchestration._orchestration_service.prepare_artifact = prepare
    task = asyncio.create_task(runtime.orchestration.add_capabilities(
        ["beta"], request_id="close-test", source_revision=revision,
    ))
    await asyncio.wait_for(entered.wait(), 5)
    await asyncio.wait_for(runtime.aclose(), 5)
    assert task.done()
    with pytest.raises(asyncio.CancelledError):
        await task
    reader = SymphonyRuntime(None, make_config(tmp_path))
    assert reader.orchestration.status().version == original.version
    await reader.aclose()


@pytest.mark.asyncio
async def test_runtime_and_tool_share_search_limits_source_ids_and_cursors(tmp_path):
    for index in range(6):
        write_capability(tmp_path, f"object-{index}")
    path = tmp_path / "capabilities" / "object-0" / "SKILL.md"
    path.write_text(path.read_text().replace("name: object-0", "name: Display Name"))
    runtime = SymphonyRuntime(None, make_config(tmp_path, retrieval={"output": {"max_results": 2, "max_list_entries": 1}}))
    directory = runtime.retrieval.bind_search(source_by_id={"object-0": "session"})
    assert next(item for item in directory.records() if item.worker_id == "object-0").source == "session"
    listed = await runtime.retrieval.search(type=("skill",), operation="list")
    tool, = runtime.retrieval.get_tools()
    searched = await tool.invoke({"type": ["skill"], "query": ["invoice", "documents"]})
    assert listed.detailed_output["shown_count"] <= 1
    assert searched.detailed_output["shown_count"] <= 2
    next_page = await runtime.retrieval.search(cursor=searched.detailed_output["next_cursor"])
    assert next_page.detailed_output["observed_skill_ids"]
    assert set(searched.detailed_output["observed_skill_ids"]).isdisjoint(next_page.detailed_output["observed_skill_ids"])
    await runtime.aclose()


@pytest.mark.asyncio
async def test_rebinding_search_revokes_the_previous_tool_and_cursor(tmp_path):
    for name in ("alpha", "beta", "gamma"):
        write_capability(tmp_path, name)
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    other = SymphonyRuntime(None, make_config(tmp_path))
    try:
        previous = runtime.retrieval.bind_search(session_scope="first", visible_capability_ids={"alpha", "beta"})
        old_tool, = runtime.retrieval.get_tools()
        assert old_tool.is_bound_to(runtime.retrieval, previous, "first")
        assert not old_tool.is_bound_to(other.retrieval, previous, "first")
        first = await runtime.retrieval.search(type=["skill"], operation="list", top_k=1)
        cursor = first.detailed_output["next_cursor"]
        assert cursor

        current = runtime.retrieval.bind_search(session_scope="second", visible_capability_ids={"gamma"})
        tool, = runtime.retrieval.get_tools()
        assert tool.is_bound_to(runtime.retrieval, current, "second")
        assert not tool.is_bound_to(runtime.retrieval, previous, "first")
        assert not old_tool.is_bound_to(runtime.retrieval, previous, "first")
        with pytest.raises(RuntimeError, match="closed"):
            await old_tool.invoke({"operation": "list"})
        with pytest.raises(ValueError, match="cursor"):
            await runtime.retrieval.search(operation="list", cursor=cursor)
        result = await tool.invoke({"type": ["skill"], "operation": "list"})
        assert result.detailed_output["observed_skill_ids"] == ["gamma"]
    finally:
        await other.aclose()
        await runtime.aclose()


@pytest.mark.asyncio
async def test_runtime_close_drains_search_started_before_rebinding(tmp_path):
    write_capability(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def catalog(kind):
        started.set()
        await release.wait()
        return [CapabilityCandidate(CapabilityDescriptor(capability_type=kind, capability_id="first", name="first"))]

    runtime = SymphonyRuntime(None, make_config(tmp_path))
    runtime.retrieval.bind_search(catalog_candidates=catalog)
    pending = asyncio.create_task(runtime.retrieval.search("first", type="mcp"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        runtime.retrieval.bind_search()
        assert await runtime.retrieval.search("second", type="mcp") == {"matches": [], "next_cursor": None}
        closing = asyncio.create_task(runtime.aclose())
        done, _ = await asyncio.wait({closing}, timeout=0.05)
        assert not done
    finally:
        release.set()
        await runtime.aclose()
    assert [row["id"] for row in (await pending)["matches"]] == ["first"]
    await closing


@pytest.mark.asyncio
async def test_cancelled_close_waiter_still_drains_nested_graph_operation_and_flow(tmp_path):
    write_capability(tmp_path)
    config = make_config(tmp_path, orchestration={"experience": {"enabled": True}})
    runtime = SymphonyRuntime(GraphModel(), config)
    original = await runtime.orchestration.build()
    entered, release_flow = asyncio.Event(), asyncio.Event()
    flow = runtime.flow._get_engine()
    flow._worker_task = asyncio.create_task(release_flow.wait())

    async def prepare(_path):
        await runtime.orchestration.plan("invoice", type="skill", candidate_ids=[])
        entered.set()
        await asyncio.Event().wait()

    build = asyncio.create_task(runtime.orchestration.build(force=True, prepare_artifact=prepare))
    await asyncio.wait_for(entered.wait(), 5)
    first_close = asyncio.create_task(runtime.aclose())
    while not flow._closed:
        await asyncio.sleep(0)
    first_close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_close
    second_close = asyncio.create_task(runtime.aclose())
    await asyncio.sleep(0)
    assert not second_close.done()
    release_flow.set()
    await asyncio.wait_for(second_close, 5)
    with pytest.raises(asyncio.CancelledError):
        await build
    assert flow._worker_task.done()
    reader = SymphonyRuntime(None, config)
    assert reader.orchestration.status().version == original.version
    await reader.aclose()


@pytest.mark.asyncio
async def test_runtime_close_waits_for_graph_staging_thread(tmp_path, monkeypatch):
    import threading

    write_capability(tmp_path)
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    original = await runtime.orchestration.build()
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    store = runtime.orchestration._orchestration_service._store
    stage = store.stage

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        try:
            return stage(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(store, "stage", blocked)
    build = asyncio.create_task(runtime.orchestration.build(force=True))
    assert await asyncio.to_thread(entered.wait, 5)
    close = asyncio.create_task(runtime.aclose())
    await asyncio.sleep(0.02)
    assert not close.done() and not finished.is_set()
    release.set()
    await asyncio.wait_for(close, 5)
    with pytest.raises(asyncio.CancelledError):
        await build
    assert finished.is_set() and store.current_version() == original.version


@pytest.mark.asyncio
async def test_graph_progress_tail_keeps_build_identity_and_current_operation_counts(tmp_path):
    write_capability(tmp_path)
    runtime = SymphonyRuntime(GraphModel(), make_config(tmp_path))
    published, release = asyncio.Event(), asyncio.Event()

    async def progress(event):
        if event["event"] == "build_published":
            published.set()
            await release.wait()

    pending = asyncio.create_task(runtime.orchestration.build(progress=progress))
    await asyncio.wait_for(published.wait(), 5)
    active_id = runtime.orchestration.status().build_id
    with pytest.raises(RuntimeError, match="already running"):
        await runtime.orchestration.build()
    release.set()
    first = await pending
    assert first.build_id == active_id == runtime.orchestration.read()["build_id"]
    reused = await runtime.orchestration.build()
    assert reused.version == first.version and reused.build_id != first.build_id
    assert reused.counts["graph_reused_count"] == 1
    assert reused.counts["relation_resolved_count"] == 0
    await runtime.aclose()


@pytest.mark.asyncio
async def test_initial_bindings_share_only_raw_scan_and_never_cache_authorization(tmp_path, monkeypatch):
    from openjiuwen.symphony.inventory import DirectoryInventory

    write_capability(tmp_path, "alpha")
    write_capability(tmp_path, "beta")
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    scans = []
    original = DirectoryInventory._scan_source

    def count(self, source):
        scans.append(source.root)
        return original(self, source)

    monkeypatch.setattr(DirectoryInventory, "_scan_source", count)
    try:
        with runtime.retrieval.search_initialization():
            first = runtime.retrieval.bind_search(disabled_capability_ids=["alpha"])
            second = runtime.retrieval.bind_search(disabled_capability_ids=["beta"])
            assert set(first.selection_cards(refresh=False)) == {"beta"}
            assert set(second.selection_cards(refresh=False)) == {"alpha"}
            assert len(scans) == 1
        write_capability(tmp_path, "gamma")
        assert set(second.selection_cards()) == {"alpha", "gamma"}
        assert len(scans) == 2
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_build_and_cancel_read_index_and_inventory_off_loop(tmp_path, monkeypatch):
    from openjiuwen.symphony.inventory import DirectoryInventory, RuntimeStorage
    from openjiuwen.symphony.tree_engine import TreeEngine

    write_capability(tmp_path)
    runtime = SymphonyRuntime(None, make_config(tmp_path))
    reads = []

    def check_thread(method):
        def checked(*args, **kwargs):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            reads.append(method.__name__)
            return method(*args, **kwargs)

        return checked

    for owner, name in [(RuntimeStorage, "check"), (TreeEngine, "_status"), (DirectoryInventory, "_scan_source")]:
        monkeypatch.setattr(owner, name, check_thread(getattr(owner, name)))
    try:
        result = await runtime.retrieval.build()
        assert result["success"]
        assert {"_status", "check", "_scan_source"} <= set(reads)
        reads.clear()
        await runtime.retrieval.cancel_build(build_id="different-id")
        assert {"_status", "check", "_scan_source"} <= set(reads)
    finally:
        await runtime.aclose()
