#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import asyncio
import importlib
import json
from typing import Any, Callable, Optional, cast

import pytest
import pytest_asyncio

from openjiuwen.core.runner import Runner
from openjiuwen.core.runner import runner as runner_module
from openjiuwen.core.runner.spawn import (
    ClassAgentSpawnConfig,
    Message,
    MessageType,
    SpawnConfig,
    SpawnedProcessHandle,
)
from openjiuwen.core.runner.spawn import child_process as child_process_module
from tests.unit_tests.core.runner.mock_agents import (
    MockSimpleAgent,
    MockStreamingAgent,
    MockLongRunningAgent,
    MockShutdownIgnoringAgent,
    MockGatedAgent,
)


def _class_agent_config(agent_cls: type, **init_kwargs: Any) -> ClassAgentSpawnConfig:
    return ClassAgentSpawnConfig(
        agent_module=agent_cls.__module__,
        agent_class=agent_cls.__name__,
        init_kwargs=init_kwargs,
    )


async def _wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    """Poll ``condition`` until it holds; fail instead of hanging past ``timeout``."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "condition was not met in time"
        await asyncio.sleep(0.01)


class _DummyHandle:
    def __init__(self) -> None:
        self.health_check_started = False

    async def start_health_check(self) -> None:
        self.health_check_started = True


@pytest.fixture(scope="class")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture
async def runner():
    await Runner.start()
    yield Runner
    await Runner.stop()


@pytest.mark.asyncio
class TestBasicSpawnAndCommunication:
    """Test basic spawn and async communication with mock agent."""

    async def test_spawn_agent_passes_logging_config_to_child(self, runner, monkeypatch):
        snapshot = {"backend": "loguru", "defaults": {"level": "INFO"}}
        captured: dict[str, Any] = {}
        handle = _DummyHandle()

        async def fake_spawn_process(*, agent_config, inputs, config):
            captured["agent_config"] = agent_config
            captured["inputs"] = inputs
            captured["config"] = config
            return handle

        monkeypatch.setattr(runner_module._RunnerImpl, "_get_spawn_logging_config", staticmethod(lambda: snapshot))
        monkeypatch.setattr(runner_module, "spawn_process", fake_spawn_process)

        result = await runner.spawn_agent(
            agent_config=_class_agent_config(MockSimpleAgent, sleep_time=0.1),
            inputs={"query": "test"},
        )

        assert result is handle
        assert captured["agent_config"]["logging_config"] == snapshot
        assert captured["agent_config"]["session_id"] == "default_session"
        assert handle.health_check_started is False

    async def test_prepare_spawn_agent_config_applies_logging_snapshot(self, monkeypatch):
        snapshot = {"backend": "loguru", "defaults": {"level": "DEBUG"}}
        applied_configs = []
        log_config_module = importlib.import_module("openjiuwen.core.common.logging.log_config")

        monkeypatch.setattr(log_config_module, "configure_log_config", applied_configs.append)

        agent_config = _class_agent_config(MockSimpleAgent).model_dump(mode="json")
        agent_config["logging_config"] = snapshot

        prepared = child_process_module._prepare_spawn_agent_config(agent_config)

        assert prepared is not None
        assert prepared.logging_config == snapshot
        assert applied_configs == [snapshot]

    async def test_spawn_simple_agent(self, runner):
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockSimpleAgent,
                sleep_time=0.1,
                output={"result": "test_output"},
            ),
            inputs={"query": "test"},
        )

        assert handle is not None
        assert handle.is_alive
        assert handle.pid is not None

        message = await handle.receive_message()
        assert message is not None
        assert message.type == MessageType.DONE

        exit_code = await handle.wait_for_completion()
        assert exit_code is not None
        assert not handle.is_alive

    async def test_spawn_agent_with_custom_output(self, runner):
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockSimpleAgent,
                sleep_time=0.05,
                output={"data": "custom"},
            ),
            inputs={"query": "test"},
        )

        message = await handle.receive_message()
        assert message is not None
        assert message.type == MessageType.DONE

        await handle.wait_for_completion()


@pytest.mark.asyncio
class TestAsyncStreamingCommunication:
    """Test async streaming communication."""

    async def test_spawn_streaming_agent(self, runner):
        received_chunks = []
        handle = None

        async for h, message in runner.spawn_agent_streaming(
            agent_config=_class_agent_config(
                MockStreamingAgent,
                chunks=[{"text": "chunk_1"}, {"text": "chunk_2"}, {"text": "chunk_3"}],
                sleep_between_chunks=0.02,
            ),
            inputs={"query": "test"},
        ):
            if handle is None:
                handle = h
                continue
            if message is not None:
                received_chunks.append(message)

        assert handle is not None
        assert len(received_chunks) > 0

        await handle.wait_for_completion()

    async def test_streaming_multiple_messages(self, runner):
        count = 0
        handle = None

        async for h, message in runner.spawn_agent_streaming(
            agent_config=_class_agent_config(
                MockStreamingAgent,
                chunks=[{"i": i} for i in range(5)],
                sleep_between_chunks=0.01,
            ),
            inputs={"query": "test"},
        ):
            if handle is None:
                handle = h
                continue
            if message is not None:
                count += 1

        assert count > 0

        if handle:
            await handle.wait_for_completion()


@pytest.mark.asyncio
class TestAsyncHealthCheck:
    """Test async health check mechanism."""

    async def test_health_check_enabled(self, runner):
        spawn_config = SpawnConfig(
            health_check_interval=0.2,
            health_check_timeout=1.0,
        )

        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockLongRunningAgent,
                duration=2.0,
            ),
            inputs={"query": "test"},
            spawn_config=spawn_config,
        )

        assert handle.is_alive
        assert handle.is_healthy

        await asyncio.sleep(0.5)

        assert handle.is_healthy

        await handle.shutdown(timeout=2.0)

        assert not handle.is_alive

    async def test_health_check_passes_during_execution(self, runner):
        spawn_config = SpawnConfig(
            health_check_interval=0.1,
            health_check_timeout=0.5,
        )

        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockSimpleAgent,
                sleep_time=0.3,
            ),
            inputs={"query": "test"},
            spawn_config=spawn_config,
        )

        await asyncio.sleep(0.2)

        assert handle.is_healthy

        await handle.wait_for_completion()


class _FakeStdin:
    """Stand-in for the child's stdin that records the messages written to it."""

    def __init__(self) -> None:
        self.messages: list[Message] = []

    def write(self, data: bytes) -> None:
        for raw in data.splitlines():
            if raw:
                self.messages.append(Message.from_dict(json.loads(raw)))

    async def drain(self) -> None:
        await asyncio.sleep(0)


class _FakeProcess:
    """Minimal stand-in for asyncio.subprocess.Process backed by in-memory pipes."""

    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()
        self.stdin = _FakeStdin()
        self.returncode: Optional[int] = None
        self.pid = 0

    def emit(self, message: Message) -> None:
        self.stdout.feed_data(json.dumps(message.to_dict()).encode("utf-8") + b"\n")

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0


def _fake_handle(process: _FakeProcess, config: Optional[SpawnConfig] = None) -> SpawnedProcessHandle:
    """Build a handle around the in-memory fake process."""
    return SpawnedProcessHandle(
        process_id="fake",
        process=cast(asyncio.subprocess.Process, process),
        config=config if config is not None else SpawnConfig(),
    )


@pytest.mark.asyncio
class TestStdoutDemultiplexing:
    """A single reader owns stdout: protocol replies go to their request, everything else to the caller."""

    async def test_health_check_reply_is_routed_to_its_request(self):
        process = _FakeProcess()
        handle = _fake_handle(process)

        receive_task = asyncio.create_task(handle.receive_message())
        await asyncio.sleep(0)
        health_task = asyncio.create_task(handle._perform_health_check())
        await _wait_until(lambda: bool(process.stdin.messages))

        request = process.stdin.messages[0]
        assert request.type == MessageType.HEALTH_CHECK
        # The business message lands before the reply; the health check must not swallow it.
        process.emit(Message(type=MessageType.OUTPUT, payload={"seq": 1}, message_id="out-1"))
        process.emit(
            Message(
                type=MessageType.HEALTH_CHECK_RESPONSE,
                payload={"status": "healthy"},
                message_id=request.message_id,
            )
        )

        assert await asyncio.wait_for(health_task, timeout=5.0) is True
        message = await asyncio.wait_for(receive_task, timeout=5.0)
        assert message is not None
        assert message.type == MessageType.OUTPUT
        assert message.payload == {"seq": 1}
        process.stdout.feed_eof()

    async def test_stale_health_check_reply_does_not_satisfy_next_check(self):
        process = _FakeProcess()
        handle = _fake_handle(process, SpawnConfig(health_check_timeout=0.1))

        assert await handle._perform_health_check() is False
        stale_reply_id = process.stdin.messages[0].message_id

        health_task = asyncio.create_task(handle._perform_health_check())
        await _wait_until(lambda: len(process.stdin.messages) == 2)
        process.emit(Message(type=MessageType.HEALTH_CHECK_RESPONSE, payload={}, message_id=stale_reply_id))
        # The marker proves the reader already processed the stale reply above.
        process.emit(Message(type=MessageType.OUTPUT, payload={"marker": True}))
        marker_task = asyncio.create_task(handle.receive_message())
        marker = await asyncio.wait_for(marker_task, timeout=5.0)
        assert marker is not None
        assert marker.payload == {"marker": True}
        assert not health_task.done()

        process.emit(
            Message(
                type=MessageType.HEALTH_CHECK_RESPONSE,
                payload={"status": "healthy"},
                message_id=process.stdin.messages[1].message_id,
            )
        )
        assert await asyncio.wait_for(health_task, timeout=5.0) is True
        process.stdout.feed_eof()

    async def test_eof_releases_every_pending_receiver(self):
        process = _FakeProcess()
        handle = _fake_handle(process)
        process.emit(Message(type=MessageType.OUTPUT, payload={"seq": 1}))
        process.emit(Message(type=MessageType.OUTPUT, payload={"seq": 2}))
        receive_tasks = [asyncio.create_task(handle.receive_message()) for _ in range(3)]
        await asyncio.sleep(0)

        process.stdout.feed_eof()

        results = await asyncio.wait_for(asyncio.gather(*receive_tasks), timeout=5.0)
        delivered = sorted(message.payload["seq"] for message in results if message is not None)
        assert delivered == [1, 2]
        assert results.count(None) == 1
        assert await asyncio.wait_for(handle.receive_message(), timeout=5.0) is None


@pytest.mark.asyncio
class TestHealthCheckWithConcurrentReceive:
    """Health checks overlap with a parent blocked in receive_message()."""

    async def test_health_check_passes_while_receive_is_pending(self, runner, tmp_path):
        gate = tmp_path / "release"
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(MockGatedAgent, gate_path=str(gate)),
            inputs={"query": "test"},
            spawn_config=SpawnConfig(health_check_interval=60.0, health_check_timeout=5.0),
        )
        receive_task = asyncio.create_task(handle.receive_message())
        await asyncio.sleep(0)

        assert await handle._perform_health_check() is True
        assert not receive_task.done()

        gate.touch()
        message = await asyncio.wait_for(receive_task, timeout=10.0)
        assert message is not None
        assert message.type == MessageType.DONE
        assert message.payload == {"result": {"gated": True}}
        await handle.wait_for_completion()

    async def test_background_health_checks_leave_business_messages_intact(self, runner, tmp_path, monkeypatch):
        gate = tmp_path / "release"
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(MockGatedAgent, gate_path=str(gate)),
            inputs={"query": "test"},
            spawn_config=SpawnConfig(health_check_interval=0.01, health_check_timeout=5.0),
        )
        outcomes: list[bool] = []
        original_check = handle._perform_health_check

        async def counting_health_check() -> bool:
            passed = await original_check()
            outcomes.append(passed)
            return passed

        monkeypatch.setattr(handle, "_perform_health_check", counting_health_check)

        receive_task = asyncio.create_task(handle.receive_message())
        await asyncio.sleep(0)
        # The child cannot finish before the gate is released, so every check
        # below overlaps with the pending business receive.
        await _wait_until(lambda: len(outcomes) >= 3)

        assert all(outcomes)
        assert handle.is_healthy
        assert handle._consecutive_failures == 0
        assert not receive_task.done()

        gate.touch()
        message = await asyncio.wait_for(receive_task, timeout=10.0)
        assert message is not None
        assert message.type == MessageType.DONE
        await handle.shutdown(timeout=5.0)

    async def test_shutdown_ack_is_not_consumed_by_pending_receive(self, runner):
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockLongRunningAgent,
                duration=30.0,
            ),
            inputs={"query": "test"},
        )
        receive_task = asyncio.create_task(handle.receive_message())
        await asyncio.sleep(0)

        assert await handle.shutdown(timeout=5.0) is True

        assert await asyncio.wait_for(receive_task, timeout=10.0) is None


@pytest.mark.asyncio
class TestParentInitiatedGracefulShutdown:
    """Test async parent-initiated graceful shutdown."""

    async def test_graceful_shutdown(self, runner):
        spawn_config = SpawnConfig(
            shutdown_timeout=2.0,
        )

        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockLongRunningAgent,
                duration=10.0,
            ),
            inputs={"query": "test"},
            spawn_config=spawn_config,
        )

        assert handle.is_alive

        await asyncio.sleep(0.3)

        graceful = await handle.shutdown(timeout=2.0)

        assert not handle.is_alive
        assert handle.exit_code is not None

    async def test_shutdown_with_ack(self, runner):
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockLongRunningAgent,
                duration=10.0,
            ),
            inputs={"query": "test"},
        )

        await asyncio.sleep(0.2)

        result = await handle.shutdown(timeout=3.0)

        assert not handle.is_alive


@pytest.mark.asyncio
class TestChildInitiatedGracefulExit:
    """Test async child-initiated graceful exit."""

    async def test_child_normal_exit(self, runner):
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockSimpleAgent,
                sleep_time=0.1,
                output={"status": "completed"},
            ),
            inputs={"query": "test"},
        )

        exit_code = await handle.wait_for_completion()

        assert exit_code is not None
        assert not handle.is_alive

    async def test_child_exit_with_result(self, runner):
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockSimpleAgent,
                sleep_time=0.05,
                output={"output": "success"},
            ),
            inputs={"query": "test"},
        )

        message = await handle.receive_message()

        assert message is not None
        assert message.type == MessageType.DONE

        await handle.wait_for_completion()


@pytest.mark.asyncio
class TestForceKillOnTimeout:
    """Test force kill on timeout scenario."""

    async def test_force_kill_after_timeout(self, runner):
        spawn_config = SpawnConfig(
            shutdown_timeout=0.5,
        )

        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockShutdownIgnoringAgent,
                duration=60.0,
            ),
            inputs={"query": "test"},
            spawn_config=spawn_config,
        )

        assert handle.is_alive

        graceful = await handle.shutdown(timeout=0.5)

        assert not graceful
        assert not handle.is_alive

    async def test_force_kill_immediate(self, runner):
        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockShutdownIgnoringAgent,
                duration=60.0,
            ),
            inputs={"query": "test"},
        )

        assert handle.is_alive

        await handle.force_kill()

        assert not handle.is_alive

    async def test_shutdown_timeout_triggers_force_terminate(self, runner):
        spawn_config = SpawnConfig(
            shutdown_timeout=0.3,
        )

        handle = await runner.spawn_agent(
            agent_config=_class_agent_config(
                MockShutdownIgnoringAgent,
                duration=60.0,
            ),
            inputs={"query": "test"},
            spawn_config=spawn_config,
        )

        await asyncio.sleep(0.1)

        result = await handle.shutdown(timeout=0.3)

        assert result is False
        assert not handle.is_alive
        assert handle.exit_code is not None
