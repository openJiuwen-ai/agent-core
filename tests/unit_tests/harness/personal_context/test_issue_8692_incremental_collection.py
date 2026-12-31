# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression for an updated source whose old citation is already in the knowledge base."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest
from openjiuwen.harness.personal_context import context_pipeline
from openjiuwen.harness.personal_context._collection_audit import review_collection
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.fetch import local_files
from openjiuwen.harness.personal_context.personal_context import PersonalContext
from openjiuwen.harness.personal_context.source_metadata import source_id_for_locator


@pytest.mark.asyncio
async def test_collection_audit_retries_unpublished_new_revision_despite_old_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swarm #8692: a known omitted new revision must not receive a completion receipt."""
    home, source = tmp_path / "pcs", tmp_path / "inputs"
    source.mkdir()
    paths = {name: source / f"{name}.md" for name in ("a", "b")}
    facts = {"a": "A supports protocol Z731. Only administrators may approve 37 records.",
             "b": "B now supports protocol R4826."}
    old = {name: f"# Prior {name}\n\nExisting {name} fact.\n" for name in paths}
    for name, path in paths.items():
        path.write_text(old[name], encoding="utf-8")
        os.utime(path, (1700000000, 1700000000))
    ids = {name: local_files._logical_id(source, path.name) for name, path in paths.items()}
    sid = {name: source_id_for_locator(str(path)) for name, path in paths.items()}
    context = home / "workspace/context"

    model_calls = []
    organizer_calls = []
    review_calls = []
    repair_calls = []

    def no_model(**_kwargs):
        model_calls.append(True)
        raise AssertionError("deterministic regression must not call a model")

    def pages():
        return [path.read_text(encoding="utf-8") for path in context.rglob("*.md")
                if path.name != "description.md"]

    def body():
        return "\n".join(pages())

    def old_a_is_cited():
        return any("Existing a fact." in text and sid["a"] in text for text in pages())

    def receipts():
        saved = json.loads((home / "state/cursors/local.json").read_bytes())["cursor"]["_selection"]
        return {(row["stable_id"], row["revision_id"]) for row in saved["completed"]}

    def current_receipt(name):
        p = paths[name]
        return (os.path.normcase(str(p.resolve())),
                hashlib.sha256(f"{p.stat().st_mtime_ns}:{p.stat().st_size}".encode()).hexdigest())

    async def collect(profile, phase):
        pc = PersonalContext(home=home, model_factory=no_model)
        config = dict(strategy_profile=profile, collection_enabled=True, agent_use_enabled=False,
                      fetch_services=[dict(service_id="local", provider="local_files", enabled=False,
                                           interval_seconds=86400, time_range={"mode": "all"},
                                           source={"root_dir": str(source)})])
        if profile == "agent":
            config.update(model_client={"client_provider": "OpenAI", "api_base": "https://example.invalid",
                                        "api_key": "not-a-key"},
                          model_request={"model": "never-call"})
        async def organize(*, sandbox_path, validate_result, audit_sources, audit_outcome, **_kwargs):
            organizer_calls.append(phase)
            assert phase in {"missing", "retry"}
            state, = pc._pipeline_service._run_states.values()
            selected = {str(row["logical_id"]): row["revision_id"] for row in audit_sources}
            expected = ("a", "b") if phase == "missing" else ("a",)
            assert selected == {ids[key]: hashlib.sha256(paths[key].read_bytes()).hexdigest()
                                for key in expected}
            baseline = tmp_path / f"before-{phase}"
            shutil.copytree(sandbox_path / "context", baseline / "context")
            candidate = sandbox_path / "context"
            target = candidate / "latest"
            target.mkdir(exist_ok=True)
            name = "b" if phase == "missing" else "a"
            token = state["source_alias_by_id"][sid[name]]
            (target / f"{name}.md").write_text(f"# Update {name}\n\n{facts[name]} {token}\n", encoding="utf-8")
            context_pipeline._render_context_navigation(candidate)
            assert not validate_result("done", sandbox_path)
            a_key = next(f"input:{i}" for i, row in enumerate(audit_sources) if row["logical_id"] == ids["a"])

            async def reviewer(prompt, _changes):
                review_calls.append(phase)
                items = json.loads(prompt.rsplit("\n", 1)[-1])
                rows = []
                for item in items:
                    key = item["id"]
                    original = key
                    while original.startswith("previous:"):
                        original = original.removeprefix("previous:")
                    missing = phase == "missing" and original == a_key
                    rows.append({"id": key, "verdict": "missing" if missing else "pass",
                                 "reason": "A new facts absent." if missing else "Synthetic reviewed evidence."})
                return json.dumps({"checklist": rows})

            async def repair(_prompt):
                repair_calls.append(phase)
                assert phase == "missing"  # A remains unprocessed after the bounded repair attempts.

            await review_collection(sandbox=sandbox_path, baseline=baseline, sources=audit_sources,
                                    invoke_review=reviewer, repair=repair, outcome=audit_outcome)
            return "done"

        try:
            await pc.set_configuration(PersonalContextConfig.from_dict(config))
            await pc.activate_runtime()
            with monkeypatch.context() as scoped:
                scoped.setattr(context_pipeline, "run_personal_context_agent", organize)
                await pc.run_fetch(service_id="local")
                task = pc._manual_fetch_tasks.get("local")
                if task is not None:
                    await task
                return (await pc.get_fetch_run_status("local"))["runs"][0]
        finally:
            try:
                await pc.deactivate_runtime()
            finally:
                pc.shutdown()

    first = await collect("rules", "seed")
    assert first["completed_items"] == 2 and first["failed_items"] == 0
    prior_a = current_receipt("a")
    assert prior_a in receipts() and old_a_is_cited()
    for i, (name, path) in enumerate(paths.items(), 1):
        path.write_text(old[name] + "\n" + facts[name] + "\n", encoding="utf-8")
        os.utime(path, (1700000060 + i, 1700000060 + i))

    new_a, new_b = current_receipt("a"), current_receipt("b")
    assert prior_a != new_a

    partial = await collect("agent", "missing")
    assert partial["run_state"] == "partial_succeeded"
    assert partial["actual_profile"] == "agent" and partial["collection_audit"] == "completed"
    assert partial["completed_items"] == 1 and partial["failed_items"] == 1
    assert facts["a"] not in body() and facts["b"] in body() and old_a_is_cited()
    assert new_a not in receipts() and new_b in receipts()

    recovered = await collect("agent", "retry")
    assert recovered["actual_profile"] == "agent" and recovered["collection_audit"] == "completed"
    assert recovered["total_items"] == recovered["completed_items"] == 1 and recovered["failed_items"] == 0
    assert facts["a"] in body() and facts["b"] in body()
    assert {new_a, new_b} <= receipts()

    repeat = await collect("agent", "repeat")
    assert repeat["total_items"] == repeat["completed_items"] == repeat["failed_items"] == 0
    assert organizer_calls == ["missing", "retry"]
    assert review_calls == ["missing", "missing", "missing", "retry"]
    assert repair_calls == ["missing", "missing"]
    assert not model_calls
