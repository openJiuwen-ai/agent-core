# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The offload write helper must honour the fs result code.

``SysOperation.fs().write_file`` reports a failed write by returning a
``WriteFileResult`` with a non-zero code; it does not raise. The helper has to
translate that code into ``False`` so callers keep (or offload to memory) the
messages they were about to replace with a file handle.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.context_engine.processor import base as plain_base
from openjiuwen.core.context_engine.processor.forked import base as forked_base
from openjiuwen.core.foundation.llm import UserMessage
from openjiuwen.core.sys_operation.result.fs_operation_result import WriteFileResult

PROCESSORS = (plain_base.ContextProcessor, forked_base.ContextProcessor)


def _sys_operation(write_result=None, error=None):
    write_file = AsyncMock(return_value=write_result, side_effect=error)
    return SimpleNamespace(fs=lambda: SimpleNamespace(write_file=write_file))


@pytest.mark.asyncio
@pytest.mark.parametrize("processor_cls", PROCESSORS)
async def test_write_returns_true_for_success_code(processor_cls):
    sys_operation = _sys_operation(
        WriteFileResult(code=0, message="success", data=None)
    )

    written = await processor_cls._write_offload_to_file(
        processor_cls(None),
        session_id="s1",
        offload_handle="h1",
        offload_path="offload/h1.json",
        messages=[UserMessage(content="hello")],
        sys_operation=sys_operation,
    )

    assert written is True


@pytest.mark.asyncio
@pytest.mark.parametrize("processor_cls", PROCESSORS)
async def test_write_returns_false_for_error_code(processor_cls):
    sys_operation = _sys_operation(
        WriteFileResult(code=1, message="permission denied", data=None)
    )

    written = await processor_cls._write_offload_to_file(
        processor_cls(None),
        session_id="s1",
        offload_handle="h1",
        offload_path="offload/h1.json",
        messages=[UserMessage(content="hello")],
        sys_operation=sys_operation,
    )

    assert written is False


@pytest.mark.asyncio
@pytest.mark.parametrize("processor_cls", PROCESSORS)
async def test_write_accepts_dict_results_and_treats_raises_as_failure(processor_cls):
    dict_ok = _sys_operation({"code": 0, "message": "success", "data": None})
    dict_ok_text = _sys_operation({"code": "0", "message": "success", "data": None})
    dict_error = _sys_operation({"code": 5, "message": "denied", "data": None})
    raised = _sys_operation(error=OSError("sandbox unavailable"))

    processor = processor_cls(None)
    common = dict(
        session_id="s1",
        offload_handle="h1",
        offload_path="offload/h1.json",
        messages=[UserMessage(content="hello")],
    )
    assert await processor_cls._write_offload_to_file(processor, sys_operation=dict_ok, **common) is True
    assert await processor_cls._write_offload_to_file(processor, sys_operation=dict_ok_text, **common) is True
    assert await processor_cls._write_offload_to_file(processor, sys_operation=dict_error, **common) is False
    assert await processor_cls._write_offload_to_file(processor, sys_operation=raised, **common) is False
