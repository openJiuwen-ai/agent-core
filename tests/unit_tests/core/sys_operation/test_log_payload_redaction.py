# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""sys_operation log events must not carry file bodies in the clear.

write_file params and read_file results move whole file bodies; logging them
verbatim turns every log sink into a copy of the file -- and files like .env or
key material are secrets. Only the payload size belongs in the event.
"""

import logging
import os
import shutil
import tempfile
from pathlib import Path

import pytest
import pytest_asyncio

from openjiuwen.core.common.logging.events import LogEventType
from openjiuwen.core.sys_operation.base import BaseOperation, OperationMode
from openjiuwen.core.sys_operation.config import LocalWorkConfig

SECRET_MARKER = "SECRET-MARKER-123"


def _operation() -> BaseOperation:
    """A bare operation, enough to build events from."""
    return BaseOperation(
        name="fs",
        mode=OperationMode.LOCAL,
        description="local fs operation",
        run_config=LocalWorkConfig(),
    )


def test_write_file_content_is_redacted_in_event_params() -> None:
    content = f"{SECRET_MARKER}-file-body"
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_START,
        method_name="write_file",
        method_params={"path": "/tmp/secrets.env", "content": content},
    )

    assert event.method_params["content"] == f"[REDACTED: {len(content)} chars]"
    assert SECRET_MARKER not in str(event.method_params)


@pytest.mark.parametrize("method", ["execute_code", "execute_code_stream"])
def test_code_input_is_redacted_in_event_params(method: str) -> None:
    code = f"payload = {SECRET_MARKER!r}"
    params = {"code": code, "language": "python"}
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_START,
        method_name=method,
        method_params=params,
    )
    assert params["code"] == code
    assert event.method_params == {"code": f"[REDACTED: {len(code)} chars]", "language": "python"}


def test_read_file_content_is_redacted_in_event_result() -> None:
    content = f"{SECRET_MARKER}-file-body"
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_END,
        method_name="read_file",
        method_result={"code": 0, "message": "ok", "data": {"path": "/tmp/secrets.env", "content": content}},
    )

    assert event.method_result["data"]["content"] == f"[REDACTED: {len(content)} chars]"
    assert SECRET_MARKER not in str(event.method_result)


def test_chunk_and_code_content_are_redacted_in_event_result() -> None:
    chunk = f"{SECRET_MARKER}-chunk"
    code = f"{SECRET_MARKER}-code"
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_END,
        method_name="read_file_chunk",
        method_result={"data": {"chunk_content": chunk, "code_content": code}},
    )

    assert event.method_result["data"]["chunk_content"] == f"[REDACTED: {len(chunk)} chars]"
    assert event.method_result["data"]["code_content"] == f"[REDACTED: {len(code)} chars]"


def test_non_string_content_values_are_left_alone() -> None:
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_END,
        method_name="write_file",
        method_params={"content": None, "count": 3},
        method_result={"data": {"content": 128}},
    )

    assert event.method_params["content"] is None
    assert event.method_params["count"] == 3
    assert event.method_result["data"]["content"] == 128


def test_empty_content_is_left_alone() -> None:
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_START,
        method_name="write_file",
        method_params={"content": b""},
    )

    assert event.method_params["content"] == b""


def test_events_without_content_keys_are_unaffected() -> None:
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_END,
        method_name="execute_cmd",
        method_params={"cmd": "ls -la"},
        method_result={"data": {"exit_code": 0}},
    )

    assert event.method_params == {"cmd": "ls -la"}
    assert event.method_result == {"data": {"exit_code": 0}}


def test_environment_redaction_is_still_applied() -> None:
    event = _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_START,
        method_name="execute_cmd",
        method_params={"environment": {"API_KEY": SECRET_MARKER}, "content": "body"},
    )

    assert event.method_params["environment"] == {"API_KEY": "[REDACTED]"}
    assert event.method_params["content"] == "[REDACTED: 4 chars]"


def test_redaction_does_not_mutate_caller_payloads() -> None:
    """The same params dict is logged again on the end/error event; redaction must not consume it."""
    params = {"content": SECRET_MARKER}
    result = {"data": {"content": SECRET_MARKER}}

    _operation()._create_sys_operation_event(
        event_type=LogEventType.SYS_OP_START,
        method_name="write_file",
        method_params=params,
        method_result=result,
    )

    assert params["content"] == SECRET_MARKER
    assert result["data"]["content"] == SECRET_MARKER


@pytest.fixture
def work_dir():
    temp_dir = os.path.realpath(tempfile.mkdtemp())
    yield temp_dir
    shutil.rmtree(temp_dir)


@pytest_asyncio.fixture(autouse=True)
async def rw_lock_dir(monkeypatch):
    from openjiuwen.core.sys_operation.local._rw_lock_manager import ReadWriteLockManager

    await ReadWriteLockManager.stop()
    lock_dir = Path(tempfile.mkdtemp())
    monkeypatch.setattr(ReadWriteLockManager, "_lock_dir", lock_dir)
    yield lock_dir
    await ReadWriteLockManager.stop()
    shutil.rmtree(lock_dir)


@pytest_asyncio.fixture(name="sys_op")
async def sys_op_fixture(work_dir):
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.sys_operation import SysOperationCard
    from openjiuwen.core.sys_operation.cwd import init_cwd

    init_cwd(work_dir)
    await Runner.start()
    try:
        card_id = "test_log_payload_redaction"
        card = SysOperationCard(
            id=card_id, mode=OperationMode.LOCAL,
            work_config=LocalWorkConfig(sandbox_root=[work_dir], restrict_to_sandbox=True),
        )
        add_res = Runner.resource_mgr.add_sys_operation(card)
        assert add_res.is_ok()
        op = Runner.resource_mgr.get_sys_operation(card_id)
        yield op
    finally:
        Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
        await Runner.stop()


@pytest.mark.asyncio
async def test_real_write_file_log_does_not_contain_secret(sys_op, caplog):
    with caplog.at_level(logging.INFO, logger="sys_operation"):
        result = await sys_op.fs().write_file(
            path="secrets.env", content=f"{SECRET_MARKER}=1\n", prepend_newline=False
        )

    from openjiuwen.core.common.exception.codes import StatusCode

    assert result.code == StatusCode.SUCCESS.code
    assert SECRET_MARKER not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("buffer_type", [bytes, bytearray])
async def test_binary_write_preserves_bytes_and_redacts_payload(sys_op, caplog, buffer_type: type) -> None:
    payload = SECRET_MARKER.encode()
    with caplog.at_level(logging.INFO, logger="sys_operation"):
        result = await sys_op.fs().write_file(path="data.bin", content=buffer_type(payload), mode="bytes")
    assert result.code == 0
    read_result = await sys_op.fs().read_file(path="data.bin", mode="bytes")
    assert read_result.data.content == payload
    assert SECRET_MARKER not in caplog.text
    assert f"[REDACTED: {len(payload)} bytes]" in caplog.text
