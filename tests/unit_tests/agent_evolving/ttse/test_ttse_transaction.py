# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared bank concurrency and durable induction receipts."""
import asyncio
import json
import multiprocessing

import pytest

from openjiuwen.agent_evolving.ttse.config import TTSEConfig
from openjiuwen.agent_evolving.ttse.stores import TTSERecordStore


def _write_in_process(path, key, ready):
    store = TTSERecordStore(TTSEConfig(store_path=path))
    ready.wait(timeout=60)

    async def run(stage):
        await stage.add_fact("actor " + key)
        await stage.add_tip("own workflow " + key)

    asyncio.run(store.induce_once(key, run))
    asyncio.run(store.add_fact("single " + key))


def test_process_writes_do_not_overwrite_other_actors(tmp_path):
    path = tmp_path / "bank.json"
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(3)
    children = [ctx.Process(target=_write_in_process, args=(str(path), key, barrier))
                for key in ("leader", "analyst", "checker")]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=90)
        assert child.exitcode == 0
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert len(disk["facts"]) == 6
    assert len(disk["tips"]) == 3
    assert set(disk["receipts"]) == {"leader", "analyst", "checker"}


@pytest.mark.asyncio
async def test_failed_and_revoked_inductions_are_not_acknowledged(tmp_path):
    path = tmp_path / "bank.json"
    store = TTSERecordStore(TTSEConfig(store_path=str(path)))

    async def run(stage):
        await stage.add_tip("check the header before parsing")

    async def fail(stage):
        await run(stage)
        raise TimeoutError()

    with pytest.raises(TimeoutError):
        await store.induce_once("s/r/l", fail)
    assert not await store.induce_once("s/r/l", run, lambda: False)
    assert not path.exists()
    assert await store.induce_once("s/r/l", run)
    assert not await store.induce_once("s/r/l", fail)
    store.reload_if_disk_newer()
    assert store.tips_texts() == ["check the header before parsing"]
    assert json.loads(path.read_text(encoding="utf-8"))["receipts"]["s/r/l"]["tips"] == store.tips_texts()


def test_same_bank_counts_a_team_round_once(tmp_path):
    from openjiuwen.agent_evolving.ttse.dream import bump_dream_session_count

    state = str(tmp_path / "dream-state.json")
    assert bump_dream_session_count(state, 2, round_id="r1") == (1, False)
    assert bump_dream_session_count(state, 2, round_id="r1") == (1, False)
    assert bump_dream_session_count(state, 2, round_id="r2") == (2, True)
    assert bump_dream_session_count(state, 2, round_id="r2") == (2, False)
