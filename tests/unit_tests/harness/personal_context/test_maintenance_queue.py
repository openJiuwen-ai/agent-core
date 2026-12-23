from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from openjiuwen.harness.personal_context import knowledge_maintenance as work
from openjiuwen.harness.personal_context import _maintenance_queue as maintenance_queue
from openjiuwen.harness.personal_context.personal_context import PersonalContext

from tests.unit_tests.harness.personal_context.test_knowledge_maintenance import _config


def _host(tmp_path, monkeypatch):
    owner = PersonalContext(home=tmp_path)
    owner._config = _config()
    lane = owner._knowledge_maintenance
    lane.enabled = True
    lane.automatic = lambda: True
    async def initialize(_home):
        pass
    monkeypatch.setattr(work, "initialize_legacy_levels", initialize)
    monkeypatch.setattr(work, "scan", lambda *args, **kwargs: [{"path": "研发"}])
    return owner


def _lane(tmp_path, monkeypatch):
    return _host(tmp_path, monkeypatch)._knowledge_maintenance


@pytest.mark.asyncio
async def test_local_unavailable_leaves_no_history_and_releases_collection_slot(tmp_path, monkeypatch):
    lane = _lane(tmp_path, monkeypatch)
    async def probe(*args):
        raise RuntimeError("synthetic model unavailable")
    monkeypatch.setattr(work, "probe", probe)
    await maintenance_queue.request(lane, "local", scope=["研发"])
    await lane.task
    assert lane.current is None and not lane.queue and not lane.history
    assert lane.work_slots()._value == 5


@pytest.mark.asyncio
async def test_auto_off_cancels_even_a_request_still_in_discovery(tmp_path, monkeypatch):
    lane = _lane(tmp_path, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    async def initialize(_home):
        entered.set()
        await release.wait()
    monkeypatch.setattr(work, "initialize_legacy_levels", initialize)
    calls = []
    async def forbidden(*args):
        calls.append(True)
    monkeypatch.setattr(work, "probe", forbidden)
    await maintenance_queue.request(lane, "local", scope=["研发"])
    task = lane.task
    await entered.wait()
    lane.automatic = lambda: False
    await maintenance_queue.options_changed(lane)
    lane.automatic = lambda: True
    await maintenance_queue.options_changed(lane)
    release.set()
    await task
    assert not calls and not lane.history and not lane.queue


@pytest.mark.asyncio
async def test_periodic_rechecks_idle_after_model_probe(tmp_path, monkeypatch):
    lane = _lane(tmp_path, monkeypatch)
    busy = False
    lane.foreground_busy = lambda: busy
    entered, release = asyncio.Event(), asyncio.Event()
    async def probe(*args):
        nonlocal busy
        entered.set()
        await release.wait()
        busy = True
    monkeypatch.setattr(work, "probe", probe)
    await maintenance_queue.request(lane, "periodic")
    task = lane.task
    await entered.wait()
    release.set()
    await task
    assert not lane.history
    assert not work.read_state(tmp_path).get("last_auto_day")
    assert lane.work_slots()._value == 5


@pytest.mark.parametrize("during_probe", [False, True])
@pytest.mark.asyncio
async def test_manual_is_unique_and_next_while_all_maintenance_stays_serial(tmp_path, monkeypatch, during_probe):
    lane = _lane(tmp_path, monkeypatch)
    started, release = asyncio.Event(), asyncio.Event()
    order = []
    async def probe(*args):
        if during_probe and not order:
            started.set()
            await release.wait()
    async def run(**kwargs):
        request = kwargs["request"]
        order.append(request["kind"])
        if len(order) == 1 and not during_probe:
            started.set()
            await release.wait()
        return {**kwargs["report"], "status": "completed"}
    monkeypatch.setattr(work, "probe", probe)
    monkeypatch.setattr(work, "run_round", run)
    await maintenance_queue.request(lane, "local", scope=["研发"])
    task = lane.task
    await started.wait()
    await maintenance_queue.request(lane, "local", scope=["研发"])
    await maintenance_queue.request(lane, "manual")
    await maintenance_queue.request(lane, "manual")
    assert len([r for r in lane.queue if r["kind"] == "manual"]) == 1
    assert lane.work_slots()._value == 4
    release.set()
    await task
    assert order == (["manual", "local", "local"] if during_probe else ["local", "manual", "local"])
    assert lane.work_slots()._value == 5


@pytest.mark.asyncio
async def test_stopping_a_fetch_waiter_never_starts_provider_or_leaks_slot(tmp_path, monkeypatch):
    owner = PersonalContext(home=tmp_path)
    owner._work_slots = asyncio.Semaphore(0)
    stopped = asyncio.Event()
    retained = []
    async def retain(service):
        retained.append(service)
    async def forbidden(*args, **kwargs):
        raise AssertionError("a queued stopped run must not fetch")
    monkeypatch.setattr(owner, "_execute_fetch_run", forbidden)
    monkeypatch.setattr(owner, "_retain_fetch_run", retain)
    task = asyncio.create_task(owner._run_fetch_once("sample", object(), stop_event=stopped, run_id="run"))
    stopped.set()
    await task
    assert retained == ["sample"]
    assert owner._fetch_run_progress["sample"]["run_state"] == "cancelled"
    assert owner._work_slots._value == 0


@pytest.mark.asyncio
async def test_shared_slots_allow_collection_while_maintenance_is_waiting_for_model(tmp_path, monkeypatch):
    lane = _lane(tmp_path, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    async def probe(*args):
        entered.set()
        await release.wait()
        raise RuntimeError("maintenance model unavailable")
    monkeypatch.setattr(work, "probe", probe)
    await maintenance_queue.request(lane, "local", scope=["研发"])
    task = lane.task
    await entered.wait()
    # These are real shared admission slots, not a second host semaphore.
    async with lane.work_slots():
        assert lane.work_slots()._value == 3
    release.set()
    await task
    assert lane.work_slots()._value == 5 and not lane.history


@pytest.mark.asyncio
async def test_queue_persistence_cannot_overwrite_a_newer_handoff(tmp_path, monkeypatch):
    from openjiuwen.harness.personal_context import _maintenance_queue as queues
    lane = _lane(tmp_path, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    original = queues._cancel_safe_to_thread
    calls = []
    async def controlled(function, *args, **kwargs):
        if function is work.update_state:
            calls.append(True)
            if len(calls) == 1:
                entered.set()
                await release.wait()
        return await original(function, *args, **kwargs)
    monkeypatch.setattr(queues, "_cancel_safe_to_thread", controlled)
    lane.queue = [{"id": "one", "kind": "local"}]
    first = asyncio.create_task(maintenance_queue.persist(lane))
    await entered.wait()
    lane.queue.append({"id": "two", "kind": "local"})
    second = asyncio.create_task(maintenance_queue.persist(lane))
    release.set()
    await asyncio.gather(first, second)
    assert [request["id"] for request in work.read_state(tmp_path)["queue"]] == ["one", "two"]


@pytest.mark.asyncio
async def test_idle_index_does_not_gate_periodic_maintenance(tmp_path, monkeypatch):
    owner = _host(tmp_path, monkeypatch)
    lane = owner._knowledge_maintenance
    calls = []

    async def warm(idle):
        calls.append(idle())

    async def due(_lane):
        return ready

    monkeypatch.setattr(maintenance_queue, "due", due)
    owner._pipeline_service = SimpleNamespace(_warm_publication_index=warm)
    ready = True
    assert await PersonalContext._automatic_knowledge_maintenance_due(owner)
    assert not calls
    ready = False
    assert not await PersonalContext._automatic_knowledge_maintenance_due(owner)
    assert calls == [True]
    lane.foreground_busy = lambda: True
    assert not await PersonalContext._automatic_knowledge_maintenance_due(owner)
    assert calls == [True]


def test_host_factory_exposes_five_bound_controls_without_sharing_instances(tmp_path):
    first = PersonalContext(home=tmp_path / "first")
    second = PersonalContext(home=tmp_path / "second")
    operations = {
        "set_access": "_set_knowledge_maintenance_access",
        "automatic_due": "_automatic_knowledge_maintenance_due",
        "start": "_start_knowledge_maintenance",
        "stop": "_stop_knowledge_maintenance",
        "status": "_knowledge_maintenance_status",
    }
    for owner in (first, second):
        controls = owner.knowledge_maintenance_for_host()
        assert vars(controls).keys() == operations.keys()
        for name, implementation in operations.items():
            action = getattr(controls, name)
            assert action == getattr(owner, implementation)
            assert action.__self__ is owner
            assert inspect.iscoroutinefunction(action) == (name != "set_access")


@pytest.mark.asyncio
async def test_host_controls_do_not_issue_work_for_an_unconfigured_core(tmp_path):
    owner = PersonalContext(home=tmp_path)
    controls = owner.knowledge_maintenance_for_host()
    assert await controls.automatic_due() is False
    assert (await controls.status())["history"] == []
    assert (await controls.stop())["running"] is None
