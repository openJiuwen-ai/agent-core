# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Private maintenance lane owned by the existing PersonalContext runtime."""

from __future__ import annotations

import asyncio
import copy
import uuid
from functools import partial
from types import SimpleNamespace
from datetime import datetime, timedelta

from openjiuwen.core.common.logging import logger

from . import knowledge_maintenance as work
from .context_pipeline import _cancel_safe_to_thread
from .context_usage import context_update_lock


def _include_committed_batch(result, state):
    item = state.get("last_committed_result")
    if not isinstance(item, dict) or not item.get("saved") or item.get("round_id") != result.get("id"):
        return
    batches = result.setdefault("batches", [])
    if not any(batch.get("id") == item.get("id") for batch in batches):
        batches.append(copy.deepcopy(item))
    completed = [batch for batch in batches if batch.get("work_completed")]
    result["directory_count"] = len({batch["directory"] for batch in completed})
    result["document_count"] = len({path for batch in completed for path in batch.get("reviewed", [])})


def create_lane(*, home, config, work_slots, fetch_busy, pipeline, model_options):
    """Use only the runtime capabilities the lane needs, including the live collection slots."""
    return SimpleNamespace(
        home=home, config=config, work_slots=work_slots, fetch_busy=fetch_busy, pipeline=pipeline,
        model_options=model_options, queue=[], current=None, task=None, enabled=False,
        automatic=lambda: False, foreground_busy=lambda: False, stop_requested=False,
        loaded=False, initializing=asyncio.Lock(), persisting=asyncio.Lock(),
        history=[], admission_generation=0,
    )


async def load(lane):
    async with lane.initializing:
        if lane.loaded:
            return
        # Settle the publication journal before trusting its batch receipt.
        async with context_update_lock(lane.home):
            state = await _cancel_safe_to_thread(work.read_state, lane.home)
        lane.history = state.get("history", [])[-20:]
        for record in lane.history:
            _include_committed_batch(record, state)
        lane.queue = state.get("queue", [])
        for queued_item in lane.queue:
            queued_item["context_rebuilt"] = queued_item["kind"] == "local"
        running = state.get("running")
        if isinstance(running, dict):
            if running.get("status") == "queued":
                running["context_rebuilt"] = running["kind"] == "local"
                lane.queue.insert(0, running)
                running = None
        if isinstance(running, dict):
            # Publication's own journal settles whether the last batch was
            # committed. Never replay a running model or its sandbox.
            result = {**running, "status": "interrupted", "ended_at": work.now().isoformat(),
                      "reason": "service_restarted"}
            _include_committed_batch(result, state)
            lane.history.append(result)
        lane.loaded = True
        await persist(lane)


async def persist(lane):
    async with lane.persisting:
        pending = [{key: value for key, value in item.items() if key != "history"} for item in lane.queue]
        current = copy.deepcopy(lane.current)
        history = copy.deepcopy(lane.history[-20:])

        def change(state):
            state.update(queue=pending, running=current, history=history)

        try:
            await _cancel_safe_to_thread(work.update_state, lane.home, change)
        except Exception as exc:
            logger.warning("PersonalContext optional maintenance state write failed (%s)", type(exc).__name__)


async def request(lane, kind, *, scope=None, history=None, collection=None):
    await load(lane)
    if not lane.enabled or (kind != "manual" and not lane.automatic()):
        return
    if kind != "local" and any(item["kind"] == kind for item in lane.queue):
        return
    queued_item = {"id": uuid.uuid4().hex, "kind": kind, "registered_at": work.now().isoformat()}
    if scope is not None:
        queued_item["scope"] = list(scope)
    if collection is not None:
        queued_item["collection"] = collection
    if history:
        queued_item["history"] = history
    elif kind == "local":
        queued_item["context_rebuilt"] = True
    if kind == "manual":
        lane.queue.insert(0, queued_item)
    else:
        lane.queue.append(queued_item)
    await persist(lane)
    kick(lane)


def kick(lane):
    if not lane.enabled or not lane.queue:
        return
    if lane.task is None or lane.task.done():
        lane.task = asyncio.create_task(drive(lane), name="personal-context-maintenance-lane")
        lane.task.add_done_callback(partial(_settled, lane))


def _settled(lane, task):
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning("PersonalContext optional maintenance lane failed (%s)", type(exc).__name__)
    # A failure only settles this request. A subsequent independent request
    # must still be able to start; no occupied collection slot is retained.
    if lane.task is task:
        lane.task = None
    kick(lane)


def _kind_enabled(lane, kind):
    return lane.enabled and (kind == "manual" or lane.automatic())


def _admitted(lane, kind, generation):
    if not _kind_enabled(lane, kind):
        return False
    return kind == "manual" or generation == lane.admission_generation


async def options_changed(lane):
    await load(lane)
    if not lane.automatic():
        lane.admission_generation += 1
        lane.queue = [item for item in lane.queue if item["kind"] == "manual"]
        if lane.current and lane.current["kind"] != "manual":
            lane.stop_requested = True
    if not lane.enabled:
        lane.admission_generation += 1
        lane.queue.clear()
        lane.stop_requested = True
    queued = lane.current if lane.current and lane.current.get("status") == "queued" else None
    if queued and not _kind_enabled(lane, queued["kind"]):
        lane.current = None
        if lane.task is not None:
            lane.task.cancel()
    await persist(lane)
    kick(lane)


async def due(lane):
    await load(lane)
    if not lane.enabled or not lane.automatic() or lane.foreground_busy():
        return False
    state = await _cancel_safe_to_thread(work.read_state, lane.home)
    if state.get("last_auto_day") == work.now().date().isoformat():
        return False
    check = state.get("next_auto_check_at")
    if check and datetime.fromisoformat(check) > work.now():
        return False
    return not lane.fetch_busy()


def snapshot(lane):
    local_wait = None
    if lane.current is None and lane.queue and lane.queue[0]["kind"] == "local":
        local_wait = {key: value for key, value in lane.queue[0].items() if key != "history"}
        local_wait["status"] = "queued"
    manual_wait = next(({"id": item["id"], "kind": "manual", "status": "queued"}
                        for item in lane.queue if item["kind"] == "manual"), None)
    return {"supported": True, "enabled": lane.enabled, "automatic": lane.automatic(),
            "running": copy.deepcopy(lane.current), "local": local_wait,
            "manual": manual_wait, "history": copy.deepcopy(lane.history[-20:])}


def _should_stop(lane, item):
    return lane.stop_requested or not lane.enabled or (item["kind"] != "manual" and not lane.automatic())


async def drive(lane):
    while lane.enabled and lane.queue:
        queued_item = lane.queue[0]
        generation = lane.admission_generation
        if queued_item["kind"] != "manual" and not lane.automatic():
            lane.queue.pop(0)
            await persist(lane)
            continue
        if queued_item["kind"] == "periodic" and not await due(lane):
            # No formal task has begun. A later host tick may register it
            # again; a busy collection must not be delayed by this lane.
            lane.queue.pop(0)
            await persist(lane)
            continue
        if lane.foreground_busy():
            await asyncio.sleep(1)
            continue
        try:
            config = lane.config()
            if config is None:
                continue
            await work.initialize_legacy_levels(lane.home)
            if queued_item["kind"] != "manual" and generation != lane.admission_generation:
                continue
            if queued_item["kind"] == "local" and queued_item.get("collection"):
                scope, blocked = await _cancel_safe_to_thread(
                    work.local_scope, lane.home, queued_item["collection"],
                )
                queued_item.update(scope=scope, blocked_paths=blocked)
            todo = await _cancel_safe_to_thread(work.scan, lane.home, config,
                                               scope=queued_item.get("scope"), local=queued_item["kind"] == "local")
            if not todo:
                continue
            if queued_item["kind"] != "manual" and generation != lane.admission_generation:
                continue
            # Waiters don't own a slot. The current request is visible only
            # after discovery; later local requests remain just requests.
            lane.current = {key: value for key, value in queued_item.items() if key != "history"}
            lane.current.update(status="queued", directory_count=0, document_count=0)
            if lane.queue and lane.queue[0] is queued_item:
                lane.queue.pop(0)
            await persist(lane)
            async with lane.work_slots():
                if queued_item["kind"] != "manual" and any(item["kind"] == "manual" for item in lane.queue):
                    lane.queue.insert(1, queued_item)
                    continue
                if not _admitted(lane, queued_item["kind"], generation):
                    continue
                # Preflight is part of admission and uses only the model's
                # existing retry rail. It never makes a collection wait.
                try:
                    providers = lane.model_options()
                    await work.probe(config, providers["model_factory"], providers["model_retry_factory"])
                except Exception:
                    if queued_item["kind"] == "periodic":
                        next_check = (work.now() + timedelta(minutes=work.MODEL_RECHECK_MINUTES)).isoformat()
                        await _cancel_safe_to_thread(
                            work.update_state, lane.home,
                            lambda state, when=next_check: state.update(next_auto_check_at=when),
                        )
                    elif queued_item["kind"] == "manual":
                        lane.history.append({
                            **lane.current, "status": "model_unavailable", "ended_at": work.now().isoformat(),
                        })
                    continue
                if not _admitted(lane, queued_item["kind"], generation):
                    continue
                if queued_item["kind"] == "periodic" and not await due(lane):
                    continue
                # Re-read after waiting for both slot and preflight. A prior
                # collection/maintenance may already have solved the work.
                todo = await _cancel_safe_to_thread(work.scan, lane.home, config,
                                                   scope=queued_item.get("scope"), local=queued_item["kind"] == "local")
                if not todo:
                    continue
                if queued_item["kind"] != "manual" and generation != lane.admission_generation:
                    continue
                if queued_item["kind"] == "periodic" and not await due(lane):
                    continue
                if queued_item["kind"] != "manual" and any(item["kind"] == "manual" for item in lane.queue):
                    lane.queue.insert(1, queued_item)
                    continue
                lane.stop_requested = False
                lane.current.update(status="running", started_at=work.now().isoformat())
                if queued_item["kind"] == "periodic":
                    await _cancel_safe_to_thread(
                        work.update_state, lane.home,
                        lambda state: state.update(
                            last_auto_day=work.now().date().isoformat(), next_auto_check_at=None,
                        ),
                    )
                await persist(lane)

                async def progress(report):
                    lane.current = copy.deepcopy(report)
                    await persist(lane)

                result = await work.run_round(
                    home=lane.home, config=config, pipeline=lane.pipeline(),
                    request=queued_item, should_stop=partial(_should_stop, lane, queued_item), report=lane.current,
                    progress=progress, **lane.model_options(),
                )
                lane.history.append(result)
        except asyncio.CancelledError:
            if lane.current and lane.current.get("status") in {"running", "stopping"}:
                result = {**lane.current, "status": "interrupted", "ended_at": work.now().isoformat()}
                try:
                    async with context_update_lock(lane.home):
                        state = await _cancel_safe_to_thread(work.read_state, lane.home)
                    _include_committed_batch(result, state)
                except Exception as exc:
                    logger.warning("PersonalContext maintenance receipt deferred (%s)", type(exc).__name__)
                lane.history.append(result)
            raise
        except Exception as exc:
            if lane.current and lane.current.get("status") in {"running", "stopping"}:
                lane.history.append({
                    **lane.current, "status": "failed", "reason": type(exc).__name__,
                    "ended_at": work.now().isoformat(),
                })
            logger.warning("PersonalContext optional maintenance request failed (%s)", type(exc).__name__)
        finally:
            if lane.queue and lane.queue[0] is queued_item:
                lane.queue.pop(0)
            lane.current = None
            await persist(lane)


def stop(lane):
    if lane.current and lane.current.get("status") == "running":
        lane.stop_requested = True
        lane.current["status"] = "stopping"


async def close(lane):
    lane.enabled = False
    task = lane.task
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
