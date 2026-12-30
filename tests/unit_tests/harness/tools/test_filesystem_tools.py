# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import os
import base64
import hashlib
import json
import io
import shutil
import tempfile
import unittest
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from PIL import Image

from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import SysOperation, SysOperationCard, OperationMode, LocalWorkConfig
from openjiuwen.core.sys_operation.cwd import get_cwd, set_cwd, set_workspace
from openjiuwen.harness.prompts.tools.filesystem import (
    get_glob_input_params,
    get_grep_input_params,
)
from openjiuwen.harness.tools import (
    ReadFileTool, WriteFileTool, EditFileTool,
    GlobTool, ListDirTool, GrepTool,
)
from openjiuwen.harness.tools import filesystem as filesystem_module
from openjiuwen.harness.tools.filesystem import (
    _FILE_READ_REGISTRY,
    _TokenBudget,
    _coerce_file_tool_inputs,
    _extract_json_object,
    _first_unread_offset,
    _merge_range,
    _overlong_path_error,
    _ranges_cover,
    _resolve_tool_file_path,
)


@pytest.fixture
def temp_dir():
    dir_path = tempfile.mkdtemp()
    yield dir_path
    shutil.rmtree(dir_path)


@pytest.fixture
def sandboxed_sys_op(temp_dir):
    sandbox = os.path.join(temp_dir, "sandbox")
    os.makedirs(sandbox)
    card = SysOperationCard(
        id="test_ac10_sandbox_op",
        mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(sandbox_root=[sandbox], restrict_to_sandbox=True),
    )
    return SysOperation(card), sandbox


@pytest_asyncio.fixture(name="sys_op")
async def sys_op_fixture():
    await Runner.start()
    card_id = "test_filesystem_tools_op"
    card = SysOperationCard(id=card_id, mode=OperationMode.LOCAL, work_config=LocalWorkConfig(
        shell_allowlist=["echo", "ls", "dir", "cd", "pwd", "python", "python3", "pip", "pip3",
                         "npm", "node", "git", "cat", "type", "mkdir", "md", "rm", "rd", "cp",
                         "copy", "mv", "move", "grep", "rg", "find", "curl", "wget", "ps", "df", "ping"]
    ))
    Runner.resource_mgr.add_sys_operation(card)
    op = Runner.resource_mgr.get_sys_operation(card_id)
    yield op
    Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
    await Runner.stop()


@pytest.mark.asyncio
async def test_file_read_write(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)

    file_path = os.path.join(temp_dir, "test.txt")
    content = "第一行\n第二行\n第三行"

    write_res = await write_tool.invoke({"file_path": file_path, "content": content})
    assert write_res.success is True
    assert write_res.data["bytes_written"] > 0
    assert os.path.exists(file_path)

    read_res = await read_tool.invoke({"file_path": file_path})
    assert read_res.success is True
    assert "第一行" in read_res.data["content"]
    assert "第二行" in read_res.data["content"]
    assert "第三行" in read_res.data["content"]
    assert read_res.data["line_count"] == 3

    read_partial = await read_tool.invoke({"file_path": file_path, "offset": 1, "limit": 1})
    assert read_partial.success is True
    assert "第二行" in read_partial.data["content"]


def _workspace_context(tool_name, target, reads):
    access = filesystem_module.WorkspaceFileAccess(tool_name, target, reads)
    return SimpleNamespace(extra={filesystem_module.FILE_TOOL_WORKSPACE: access})


@pytest.mark.asyncio
async def test_workspace_callback_enables_atomic_file_writes(sys_op, tmp_path):
    target = str(tmp_path / "report.md")
    tool = WriteFileTool(sys_op)
    context = _workspace_context("write_file", target, {})
    backend = sys_op.fs()
    with patch.object(backend, "write_file", wraps=backend.write_file) as write:
        assert (await tool.invoke({"file_path": target, "content": "report"}, _tool_callback_context=context)).success
        assert write.call_args.kwargs["options"] == {"create_if_absent": True}
        assert (await tool.invoke({"file_path": str(tmp_path / "other"), "content": "other"},
                                  _tool_callback_context=context)).success
        assert "options" not in write.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
async def test_workspace_members_cannot_overwrite_an_unseen_version(sys_op, tmp_path, tool_name):
    path = tmp_path / "shared.txt"
    target = str(path)
    path.write_bytes(b"same v1")
    first, second = {}, {}
    read = ReadFileTool(sys_op)
    for member in (first, second):
        if member is second:
            original = path.stat()
            path.write_bytes(b"same v2")
            os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        ctx = _workspace_context("read_file", target, member)
        assert (await read.invoke({"file_path": target}, _tool_callback_context=ctx)).success
    assert target not in _FILE_READ_REGISTRY
    if tool_name == "write_file":
        tool, args = WriteFileTool(sys_op), {"file_path": {"file_path": target, "content": "updated"}}
    else:
        tool = EditFileTool(sys_op)
        args = {"file_path": json.dumps({"file_path": target, "old_string": "same", "new_string": "updated"})}
    stale = await tool.invoke(args, _tool_callback_context=_workspace_context(tool_name, target, first))
    assert not stale.success and stale.data["status"] == "version_conflict"
    assert path.read_bytes() == b"same v2"
    assert (await tool.invoke(args, _tool_callback_context=_workspace_context(tool_name, target, second))).success
    assert path.read_bytes().startswith(b"updated")


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [b"", b"  \r\n"])
async def test_workspace_edit_checks_existing_blank_file_version(sys_op, tmp_path, original):
    path = tmp_path / "blank.txt"
    path.write_bytes(original)
    ctx = _workspace_context("edit_file", str(path), {})
    args = {"file_path": str(path), "old_string": "", "new_string": "updated"}
    backend = sys_op.fs()
    with patch.object(backend, "write_file", wraps=backend.write_file) as write:
        assert (await EditFileTool(sys_op).invoke(args, _tool_callback_context=ctx)).success
        assert write.call_args.kwargs["options"] == {"expected_content_sha256": hashlib.sha256(original).hexdigest()}
    assert path.read_bytes() == b"updated"


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding,heading", [("gbk", "客户名称"), ("gb18030", "客户名称𠀀"), ("big5", "客戶名稱")])
async def test_workspace_preserves_text_encoding_and_raw_version(sys_op, tmp_path, encoding, heading):
    path = tmp_path / "report.csv"
    target, reads = str(path), {}
    text = f"id,{heading}\r\n1,1000\r\n"
    raw = text.encode(encoding)
    path.write_bytes(raw)
    ctx = _workspace_context("read_file", target, reads)
    result = await ReadFileTool(sys_op).invoke({"file_path": target}, _tool_callback_context=ctx)
    assert result.success and heading in result.data["content"]
    assert reads[target].content_sha256 == hashlib.sha256(raw).hexdigest()
    edit = _workspace_context("edit_file", target, reads)
    args = {"file_path": target, "old_string": "1000", "new_string": "2000"}
    assert (await EditFileTool(sys_op).invoke(args, _tool_callback_context=edit)).success
    assert path.read_bytes() == text.replace("1000", "2000").encode(encoding)
    assert reads[target].content_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert (await ReadFileTool(sys_op).invoke({"file_path": target}, _tool_callback_context=ctx)).success
    write = _workspace_context("write_file", target, reads)
    args = {"file_path": target, "content": text}
    assert (await WriteFileTool(sys_op).invoke(args, _tool_callback_context=write)).success
    assert path.read_bytes() == raw


@pytest.mark.asyncio
async def test_workspace_rejects_undecodable_text(sys_op, tmp_path):
    path = tmp_path / "bad.txt"
    path.write_bytes(b"\x81")
    reads = {}
    ctx = _workspace_context("read_file", str(path), reads)
    result = await ReadFileTool(sys_op).invoke({"file_path": str(path)}, _tool_callback_context=ctx)
    assert not result.success and "encoding" in result.error
    assert not reads


@pytest.mark.asyncio
async def test_workspace_cannot_combine_partial_reads_from_different_versions(sys_op, tmp_path):
    path = tmp_path / "report.txt"
    target, reads = str(path), {}
    ctx = _workspace_context("read_file", target, reads)
    stamp = tmp_path.stat().st_mtime_ns
    for offset, content in enumerate((b"v1\nend\n", b"v2\nend\n")):
        path.write_bytes(content)
        os.utime(path, ns=(stamp, stamp))
        args = {"file_path": target, "offset": offset, "limit": 1}
        assert (await ReadFileTool(sys_op).invoke(args, _tool_callback_context=ctx)).success
    write = _workspace_context("write_file", target, reads)
    result = await WriteFileTool(sys_op).invoke({"file_path": target, "content": "new"}, _tool_callback_context=write)
    assert not result.success and "not been fully read" in result.error
    assert path.read_bytes() == b"v2\nend\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_workspace_unc_write_never_falls_back(sys_op, monkeypatch, supported):
    target = r"\\host\share\report.txt"
    backend = sys_op.fs()
    monkeypatch.setattr(backend, "supports_conditional_write", supported)
    ctx = _workspace_context("write_file", target, {})
    with patch.object(backend, "write_file") as write:
        result = await WriteFileTool(sys_op).invoke({"file_path": target, "content": "new"}, _tool_callback_context=ctx)
        assert not result.success and "UNC" in result.error
        write.assert_not_called()


@pytest.mark.asyncio
async def test_read_file_image_returns_multimodal_payload(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "one_pixel.png")
    raw = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    )
    with open(file_path, "wb") as fh:
        fh.write(raw)

    read_res = await read_tool.invoke({"file_path": file_path})

    assert read_res.success is True
    assert "Image file read:" in read_res.data["content"]
    assert "base64," not in read_res.data["content"]
    assert read_res.data["multimodal"][0]["type"] == "image"
    assert read_res.data["multimodal"][0]["data_url"].startswith("data:image/")


@pytest.mark.asyncio
async def test_read_file_image_can_disable_multimodal_payload(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op, enable_image_multimodal=False)
    file_path = os.path.join(temp_dir, "one_pixel.png")
    raw = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    )
    with open(file_path, "wb") as fh:
        fh.write(raw)

    read_res = await read_tool.invoke({"file_path": file_path})

    assert read_res.success is True
    assert "Image file read:" in read_res.data["content"]
    assert "base64," not in read_res.data["content"]
    assert read_res.data["multimodal"] == []
    assert "native image multimodal input is disabled" in read_res.data["content"]


@pytest.mark.asyncio
async def test_read_file_image_resolves_multimodal_policy_per_call(sys_op, temp_dir):
    policy = {"enabled": False}
    read_tool = ReadFileTool(
        sys_op,
        enable_image_multimodal=lambda: policy["enabled"],
    )
    file_path = os.path.join(temp_dir, "dynamic_one_pixel.png")
    raw = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    )
    with open(file_path, "wb") as fh:
        fh.write(raw)

    disabled_result = await read_tool.invoke({"file_path": file_path})
    assert disabled_result.data["multimodal"] == []

    policy["enabled"] = True
    enabled_result = await read_tool.invoke({"file_path": file_path})
    assert enabled_result.data["multimodal"][0]["type"] == "image"


def test_estimate_base64_tokens_matches_actual_encoding():
    for length in (0, 1, 2, 3, 4, 5, 100, 1000, 123457):
        data = b"a" * length
        actual_tokens = max(1, int(len(base64.b64encode(data)) * 0.125))
        assert ReadFileTool._estimate_base64_tokens(length) == actual_tokens


def test_compress_image_does_not_mutate_source():
    img = Image.new("RGB", (500, 500), color="red")
    original_size = img.size

    result = ReadFileTool._compress_image(img, size=(100, 100), quality=50)

    assert result is not None
    assert img.size == original_size, "compression tiers must not mutate the shared source image"


@pytest.mark.asyncio
async def test_read_file_image_compresses_large_image_with_single_decode_and_encode(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "large_noise.png")

    # Random noise compresses poorly, guaranteeing the payload busts the
    # token budget and forces the aggressive-compression fallback tiers.
    width = height = 1800
    noise = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    noise.save(file_path, format="PNG")
    raw_size = os.path.getsize(file_path)

    with patch("PIL.Image.open", wraps=Image.open) as open_spy, \
         patch("openjiuwen.harness.tools.filesystem.base64.b64encode", wraps=base64.b64encode) as encode_spy:
        read_res = await read_tool.invoke({"file_path": file_path})

    assert read_res.success is True
    assert open_spy.call_count == 1, "image bytes must be decoded exactly once"
    assert encode_spy.call_count == 1, "the final payload must be base64-encoded exactly once"

    data_url = read_res.data["multimodal"][0]["data_url"]
    assert data_url.startswith("data:image/")
    encoded_payload = data_url.split(",", 1)[1]
    decoded = base64.b64decode(encoded_payload)
    assert len(decoded) < raw_size
    assert ReadFileTool._estimate_base64_tokens(len(decoded)) <= ReadFileTool.MAX_TOKENS


@pytest.mark.asyncio
async def test_write_file_tool_requires_read_before_overwrite(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    file_path = os.path.join(temp_dir, "existing.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("existing content")

    _FILE_READ_REGISTRY.pop(file_path, None)
    res = await write_tool.invoke({"file_path": file_path, "content": "replacement"})

    assert res.success is False
    assert "read" in res.error.lower()


@pytest.mark.asyncio
async def test_write_file_tool_updates_existing_file_after_read(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "rewrite.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("old content")

    await read_tool.invoke({"file_path": file_path})
    res = await write_tool.invoke({"file_path": file_path, "content": "new content\n"})

    assert res.success is True
    assert res.data["type"] == "update"
    assert res.data["created"] is False
    assert res.data["original_file"] == "old content"
    recorded = _FILE_READ_REGISTRY[file_path]
    assert recorded.content is None
    assert recorded.mtime_ns > 0
    assert recorded.size_bytes > 0


@pytest.mark.asyncio
async def test_write_file_tool_overwrites_existing_empty_file_after_read(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "empty.txt")
    with open(file_path, "wb") as fh:
        fh.write(b"")

    await read_tool.invoke({"file_path": file_path})
    res = await write_tool.invoke({"file_path": file_path, "content": "hello"})

    assert res.success is True, res.error
    assert res.data["type"] == "update"
    with open(file_path, "r", encoding="utf-8") as fh:
        assert fh.read() == "hello"


@pytest.mark.asyncio
async def test_write_file_tool_rejects_empty_file_that_gained_content_after_read(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "was_empty.txt")
    with open(file_path, "wb") as fh:
        fh.write(b"")

    await read_tool.invoke({"file_path": file_path})
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("written by someone else\n")
    res = await write_tool.invoke({"file_path": file_path, "content": "hello"})

    assert res.success is False
    with open(file_path, "r", encoding="utf-8") as fh:
        assert fh.read() == "written by someone else\n"


@pytest.mark.asyncio
async def test_write_file_tool_reads_existing_content_via_sys_operation_fs(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "rewrite_via_fs.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("old content")

    await read_tool.invoke({"file_path": file_path})

    fs = sys_op.fs()
    original_read_file = fs.read_file
    calls: list[tuple[str, str]] = []

    async def tracked_read_file(self, path: str, *args, **kwargs):
        calls.append((path, kwargs.get("mode", "text")))
        return await original_read_file(path, *args, **kwargs)

    fs.read_file = MethodType(tracked_read_file, fs)
    try:
        res = await write_tool.invoke({"file_path": file_path, "content": "new content"})
    finally:
        fs.read_file = original_read_file

    assert res.success is True
    assert (file_path, "bytes") in calls


@pytest.mark.asyncio
async def test_write_file_tool_rejects_externally_modified_existing_file(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "stale.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("before")

    await read_tool.invoke({"file_path": file_path})
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("changed externally")

    res = await write_tool.invoke({"file_path": file_path, "content": "replacement"})

    assert res.success is False
    assert res.data is None
    assert "modified since read" in res.error
    assert file_path not in _FILE_READ_REGISTRY


@pytest.mark.asyncio
async def test_write_file_tool_does_not_recreate_deleted_observed_file(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op, enable_conditional_writes=True)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "deleted_after_read.txt")
    await write_tool.invoke({"file_path": file_path, "content": "existing"})
    await read_tool.invoke({"file_path": file_path})
    os.remove(file_path)

    result = await write_tool.invoke({"file_path": file_path, "content": "must not recreate"})

    assert result.success is False
    assert result.data == {"status": "version_conflict"}
    assert not os.path.exists(file_path)


@pytest.mark.asyncio
async def test_write_file_tool_passes_hash_of_exact_observed_bytes(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    write_tool = WriteFileTool(sys_op, enable_conditional_writes=True)
    file_path = os.path.join(temp_dir, "raw_hash.txt")
    original = "工作空间旧内容".encode("utf-8")
    await sys_op.fs().write_file(file_path, original, mode="bytes", prepend_newline=False)
    await read_tool.invoke({"file_path": file_path})

    fs = sys_op.fs()
    original_write_file = fs.write_file
    seen_options = None

    async def capture_write(path, content, **kwargs):
        nonlocal seen_options
        seen_options = kwargs.get("options")
        return await original_write_file(path, content, **kwargs)

    fs.write_file = capture_write
    try:
        result = await write_tool.invoke({"file_path": file_path, "content": "替换后的内容"})
    finally:
        fs.write_file = original_write_file

    assert result.success is True
    assert seen_options == {"expected_content_sha256": hashlib.sha256(original).hexdigest()}


@pytest.mark.asyncio
async def test_personal_write_file_tool_keeps_unconditional_write_behavior(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    write_tool = WriteFileTool(sys_op)
    file_path = os.path.join(temp_dir, "personal_write.txt")
    await sys_op.fs().write_file(file_path, b"old", mode="bytes", prepend_newline=False)
    await read_tool.invoke({"file_path": file_path})

    fs = sys_op.fs()
    original_write_file = fs.write_file
    seen_options = object()

    async def capture_write(path, content, **kwargs):
        nonlocal seen_options
        seen_options = kwargs.get("options")
        return await original_write_file(path, content, **kwargs)

    fs.write_file = capture_write
    try:
        result = await write_tool.invoke({"file_path": file_path, "content": "replacement"})
    finally:
        fs.write_file = original_write_file

    assert result.success is True
    assert seen_options is None


@pytest.mark.asyncio
async def test_personal_edit_file_tool_preserves_existing_version_option(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "personal_edit.txt")
    original = b"old content"
    await sys_op.fs().write_file(file_path, original, mode="bytes", prepend_newline=False)
    await read_tool.invoke({"file_path": file_path})

    fs = sys_op.fs()
    original_write_file = fs.write_file
    seen_options = object()

    async def capture_write(path, content, **kwargs):
        nonlocal seen_options
        seen_options = kwargs.get("options")
        return await original_write_file(path, content, **kwargs)

    fs.write_file = capture_write
    try:
        result = await edit_tool.invoke(
            {"file_path": file_path, "old_string": "old", "new_string": "new"}
        )
    finally:
        fs.write_file = original_write_file

    assert result.success is True
    assert seen_options == {"expected_content_sha256": hashlib.sha256(original).hexdigest()}


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [False, None])
async def test_edit_file_tool_uses_plain_write_without_backend_support(sys_op, temp_dir, monkeypatch, capability):
    file_path = os.path.join(temp_dir, "plain_edit.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("old content")
    assert (await ReadFileTool(sys_op).invoke({"file_path": file_path})).success

    fs = sys_op.fs()
    original_write = fs.write_file
    writes = []
    monkeypatch.setattr(fs, "supports_conditional_write", capability)

    async def write_without_conditions(path, content, **kwargs):
        writes.append(kwargs)
        if (kwargs.get("options") or {}).get("expected_content_sha256") is not None:
            return SimpleNamespace(code=-1, message="ADX file.write does not support conditional writes")
        return await original_write(path, content, **kwargs)

    monkeypatch.setattr(fs, "write_file", write_without_conditions)
    result = await EditFileTool(sys_op).invoke(
        {"file_path": file_path, "old_string": "old", "new_string": "new"}
    )

    assert result.success is True, result.error
    assert len(writes) == 1 and "options" not in writes[0]
    with open(file_path, encoding="utf-8") as fh:
        assert fh.read() == "new content"


@pytest.mark.asyncio
@pytest.mark.parametrize("read_state", ["unread", "stale"])
async def test_edit_file_tool_plain_write_preserves_read_checks(sys_op, temp_dir, monkeypatch, read_state):
    file_path = os.path.join(temp_dir, "guarded_plain_edit.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("old content")
    monkeypatch.setattr(sys_op.fs(), "supports_conditional_write", False)
    expected = "old content"
    if read_state == "stale":
        assert (await ReadFileTool(sys_op).invoke({"file_path": file_path})).success
        expected = "old content changed externally"
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.write(expected)

    result = await EditFileTool(sys_op).invoke(
        {"file_path": file_path, "old_string": "old", "new_string": "new"}
    )

    assert result.success is False
    assert ("must be read before editing" if read_state == "unread" else "modified since read") in result.error
    with open(file_path, encoding="utf-8") as fh:
        assert fh.read() == expected


@pytest.mark.asyncio
async def test_edit_file_tool_required_conditional_write_does_not_fall_back(sys_op, temp_dir, monkeypatch):
    file_path = os.path.join(temp_dir, "required_conditional_edit.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("old content")
    assert (await ReadFileTool(sys_op).invoke({"file_path": file_path})).success
    fs = sys_op.fs()
    monkeypatch.setattr(fs, "supports_conditional_write", False)

    async def unexpected_write(*args, **kwargs):
        pytest.fail("An explicitly required conditional edit must not use a plain write")

    monkeypatch.setattr(fs, "write_file", unexpected_write)
    result = await EditFileTool(sys_op, enable_conditional_writes=True).invoke(
        {"file_path": file_path, "old_string": "old", "new_string": "new"}
    )

    assert result.success is False
    assert "Conditional writes are not supported" in result.error
    with open(file_path, encoding="utf-8") as fh:
        assert fh.read() == "old content"


@pytest.mark.asyncio
async def test_write_file_tool_uses_create_if_absent_for_new_files(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op, enable_conditional_writes=True)
    file_path = os.path.join(temp_dir, "atomic_create.txt")
    fs = sys_op.fs()
    original_write_file = fs.write_file
    seen_options = None

    async def capture_write(path, content, **kwargs):
        nonlocal seen_options
        seen_options = kwargs.get("options")
        return await original_write_file(path, content, **kwargs)

    fs.write_file = capture_write
    try:
        result = await write_tool.invoke({"file_path": file_path, "content": "created once"})
    finally:
        fs.write_file = original_write_file

    assert result.success is True
    assert seen_options == {"create_if_absent": True}


@pytest.mark.asyncio
async def test_write_file_tool_exposes_typed_conflict_without_overwriting_winner(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    write_tool = WriteFileTool(sys_op, enable_conditional_writes=True)
    file_path = os.path.join(temp_dir, "write_conflict.txt")
    with open(file_path, "wb") as fh:
        fh.write(b"observed")
    await read_tool.invoke({"file_path": file_path})

    fs = sys_op.fs()
    original_write_file = fs.write_file
    injected = False

    async def competing_write(path, content, **kwargs):
        nonlocal injected
        if not injected:
            injected = True
            with open(path, "wb") as fh:
                fh.write(b"winner")
        return await original_write_file(path, content, **kwargs)

    fs.write_file = competing_write
    try:
        result = await write_tool.invoke({"file_path": file_path, "content": "loser"})
    finally:
        fs.write_file = original_write_file

    assert result.success is False
    assert result.data == {"status": "version_conflict"}
    with open(file_path, "rb") as fh:
        assert fh.read() == b"winner"


@pytest.mark.asyncio
async def test_edit_file(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "edit.txt")
    content = "Hello Google DeepMind Antigravity"
    await write_tool.invoke({"file_path": file_path, "content": content})
    await read_tool.invoke({"file_path": file_path})

    edit_res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "Hello",
        "new_string": "Hell0",
        "replace_all": False
    })
    assert edit_res.success is True
    assert edit_res.data["replacements"] == 1

    read_res = await sys_op.fs().read_file(file_path)
    assert "Hell0 Google" in read_res.data.content


@pytest.mark.asyncio
async def test_glob_and_ls(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    glob_tool = GlobTool(sys_op)
    ls_tool = ListDirTool(sys_op)

    os.makedirs(os.path.join(temp_dir, "subdir"), exist_ok=True)
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "a.py"), "content": "1"})
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "subdir", "b.py"), "content": "2"})
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "c.txt"), "content": "3"})

    glob_res = await glob_tool.invoke({"pattern": "**/*.py", "path": temp_dir})
    assert glob_res.success is True
    assert glob_res.data["count"] == 2

    ls_res = await ls_tool.invoke({"path": temp_dir, "show_hidden": False})
    assert ls_res.success is True
    assert "subdir" in ls_res.data["dirs"]
    assert "a.py" in ls_res.data["files"]


@pytest.mark.asyncio
async def test_glob_tool_returns_structured_output(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    glob_tool = GlobTool(sys_op)

    os.makedirs(os.path.join(temp_dir, "subdir"), exist_ok=True)
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "a.py"), "content": "1"})
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "subdir", "b.py"), "content": "2"})
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "c.txt"), "content": "3"})

    glob_res = await glob_tool.invoke({"pattern": "**/*.py", "path": temp_dir})

    assert glob_res.success is True
    assert sorted(glob_res.data["filenames"]) == ["a.py", os.path.join("subdir", "b.py")]
    assert glob_res.data["numFiles"] == 2
    assert glob_res.data["count"] == 2
    assert glob_res.data["truncated"] is False
    assert isinstance(glob_res.data["durationMs"], int)
    assert len(glob_res.data["matching_files"]) == 2


@pytest.mark.asyncio
async def test_glob_tool_defaults_to_workdir_when_path_omitted(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    glob_tool = GlobTool(sys_op)

    await write_tool.invoke({"file_path": os.path.join(temp_dir, "a.py"), "content": "1"})

    original_workdir = get_cwd()
    set_cwd(temp_dir)
    try:
        glob_res = await glob_tool.invoke({"pattern": "*.py"})
    finally:
        set_cwd(original_workdir)

    assert glob_res.success is True
    assert glob_res.data["filenames"] == ["a.py"]
    assert glob_res.data["numFiles"] == 1


@pytest.mark.asyncio
async def test_glob_tool_truncates_results(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    glob_tool = GlobTool(sys_op)

    for idx in range(105):
        await write_tool.invoke({"file_path": os.path.join(temp_dir, f"file_{idx}.py"), "content": str(idx)})

    glob_res = await glob_tool.invoke({"pattern": "*.py", "path": temp_dir})

    assert glob_res.success is True
    assert glob_res.data["truncated"] is True
    assert glob_res.data["numFiles"] == 100
    assert glob_res.data["count"] == 100
    assert len(glob_res.data["filenames"]) == 100
    assert len(glob_res.data["matching_files"]) == 100


@pytest.mark.asyncio
async def test_grep_tool(sys_op, temp_dir):
    if not shutil.which("rg") and not shutil.which("grep"):
        pytest.skip("Neither rg nor grep found in PATH")

    write_tool = WriteFileTool(sys_op)
    grep_tool = GrepTool(sys_op)
    file_path = os.path.join(temp_dir, "grep_test.txt")
    content = "Target Line 1\nOther Line\nTarget Line 2\n"
    await write_tool.invoke({"file_path": file_path, "content": content})

    grep_res = await grep_tool.invoke({
        "pattern": "Target",
        "path": temp_dir,
        "ignore_case": False
    })
    assert grep_res.success is True
    assert grep_res.data["count"] == 2
    assert "Other Line" not in grep_res.data["stdout"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("options", "expected"), [
    ({}, "single file.txt:1:hello:7:world"),
    ({"-n": False}, "single file.txt:hello:7:world"),
    ({"-A": 1}, "single file.txt:1:hello:7:world\nsingle file.txt-2-context"),
    ({"output_mode": "count"}, "single file.txt:1"),
    ({"output_mode": "files_with_matches"}, "single file.txt"),
])
async def test_grep_tool_labels_single_file_results(sys_op, temp_dir, options, expected):
    if not shutil.which("rg"):
        pytest.skip("ripgrep not found in PATH")

    write_tool = WriteFileTool(sys_op)
    grep_tool = GrepTool(sys_op)
    file_path = os.path.join(temp_dir, "single file.txt")
    written = await write_tool.invoke({"file_path": file_path, "content": "hello:7:world\ncontext\n"})
    assert written.success

    result = await grep_tool.invoke({"pattern": "hello", "path": file_path, **options})

    assert result.success, result.error
    assert grep_tool.render_for_llm(result) == expected
    if options.get("output_mode") == "count":
        assert result.data["numMatches"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("show_line_numbers", [True, False])
async def test_grep_directory_context_uses_relative_paths(sys_op, temp_dir, show_line_numbers):
    if not shutil.which("rg"):
        pytest.skip("ripgrep not found in PATH")

    subdir = os.path.join(temp_dir, "logs")
    os.mkdir(subdir)
    filename = "report-2026-final.txt"
    written = await WriteFileTool(sys_op).invoke({
        "file_path": os.path.join(subdir, filename),
        "content": "before:8:detail\nneedle\nafter-9-detail\n",
    })
    assert written.success

    tool = GrepTool(sys_op)
    result = await tool.invoke({"pattern": "needle", "path": temp_dir, "-C": 1, "-n": show_line_numbers})

    assert result.success, result.error
    path = os.path.join("logs", filename)
    if show_line_numbers:
        assert tool.render_for_llm(result).splitlines() == [
            f"{path}-1-before:8:detail",
            f"{path}:2:needle",
            f"{path}-3-after-9-detail",
        ]
    else:
        assert tool.render_for_llm(result).splitlines() == [
            f"{path}-before:8:detail",
            f"{path}:needle",
            f"{path}-after-9-detail",
        ]


@pytest.mark.asyncio
async def test_grep_tool_content_mode_supports_pagination_and_glob(sys_op, temp_dir):
    if not shutil.which("rg") and not shutil.which("grep"):
        pytest.skip("Neither rg nor grep found in PATH")

    write_tool = WriteFileTool(sys_op)
    grep_tool = GrepTool(sys_op)

    await write_tool.invoke({"file_path": os.path.join(temp_dir, "a.py"), "content": "Target 1\nskip\nTarget 2\n"})
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "b.txt"), "content": "Target txt\n"})

    grep_res = await grep_tool.invoke({
        "pattern": "Target",
        "path": temp_dir,
        "glob": "*.py",
        "output_mode": "content",
        "head_limit": 1,
        "offset": 1,
    })

    assert grep_res.success is True
    assert grep_res.data["mode"] == "content"
    assert grep_res.data["numLines"] == 1
    assert grep_res.data["appliedOffset"] == 1
    assert "a.py" in grep_res.data["content"]
    assert "Target 2" in grep_res.data["content"]
    assert "Target txt" not in grep_res.data["content"]


@pytest.mark.asyncio
async def test_grep_tool_files_mode_excludes_vcs_directory(sys_op, temp_dir):
    if not shutil.which("rg") and not shutil.which("grep"):
        pytest.skip("Neither rg nor grep found in PATH")

    write_tool = WriteFileTool(sys_op)
    grep_tool = GrepTool(sys_op)

    git_dir = os.path.join(temp_dir, ".git")
    os.makedirs(git_dir, exist_ok=True)

    await write_tool.invoke({"file_path": os.path.join(temp_dir, "main.py"), "content": "needle\n"})
    await write_tool.invoke({"file_path": os.path.join(git_dir, "ignored.txt"), "content": "needle\n"})

    grep_res = await grep_tool.invoke({
        "pattern": "needle",
        "path": temp_dir,
        "output_mode": "files_with_matches",
    })

    assert grep_res.success is True
    assert grep_res.data["mode"] == "files_with_matches"
    assert grep_res.data["filenames"] == ["main.py"]
    assert grep_res.data["numFiles"] == 1


@pytest.mark.asyncio
async def test_grep_tool_defaults_to_content_mode(sys_op, temp_dir):
    if not shutil.which("rg") and not shutil.which("grep"):
        pytest.skip("Neither rg nor grep found in PATH")

    write_tool = WriteFileTool(sys_op)
    grep_tool = GrepTool(sys_op)

    await write_tool.invoke({"file_path": os.path.join(temp_dir, "main.py"), "content": "needle\n"})

    grep_res = await grep_tool.invoke({
        "pattern": "needle",
        "path": temp_dir,
    })

    assert grep_res.success is True
    assert grep_res.data["mode"] == "content"
    assert "main.py" in grep_res.data["content"]
    assert grep_res.data["numLines"] == 1


@pytest.mark.asyncio
async def test_grep_tool_count_mode_returns_structured_counts(sys_op, temp_dir):
    if not shutil.which("rg") and not shutil.which("grep"):
        pytest.skip("Neither rg nor grep found in PATH")

    write_tool = WriteFileTool(sys_op)
    grep_tool = GrepTool(sys_op)

    await write_tool.invoke({"file_path": os.path.join(temp_dir, "one.py"), "content": "hit\nhit\n"})
    await write_tool.invoke({"file_path": os.path.join(temp_dir, "two.py"), "content": "hit\n"})

    grep_res = await grep_tool.invoke({
        "pattern": "hit",
        "path": temp_dir,
        "glob": "*.py",
        "output_mode": "count",
    })

    assert grep_res.success is True
    assert grep_res.data["mode"] == "count"
    assert grep_res.data["numFiles"] == 2
    assert grep_res.data["numMatches"] == 3
    assert "one.py:2" in grep_res.data["content"]
    assert "two.py:1" in grep_res.data["content"]


def test_glob_input_params_keep_pattern_required_and_path_optional():
    schema = get_glob_input_params("en")

    assert schema["required"] == ["pattern"]
    assert "path" in schema["properties"]


def test_grep_input_params_expose_structured_fields():
    schema = get_grep_input_params("en")

    assert schema["required"] == ["pattern"]
    assert "output_mode" in schema["properties"]
    assert "glob" in schema["properties"]
    assert "head_limit" in schema["properties"]
    assert "offset" in schema["properties"]
    assert "-B" in schema["properties"]
    assert "-A" in schema["properties"]
    assert "-C" in schema["properties"]
    assert "context" in schema["properties"]
    assert "-n" in schema["properties"]
    assert "-i" in schema["properties"]
    assert "type" in schema["properties"]
    assert "multiline" in schema["properties"]


@pytest.mark.asyncio
async def test_edit_file_tool_requires_read_first(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "max_edit.txt")
    await write_tool.invoke({"file_path": file_path, "content": "hello world"})

    # Must fail without prior read_file call
    _FILE_READ_REGISTRY.pop(file_path, None)
    res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "hello",
        "new_string": "hi",
    })
    assert res.success is False
    assert "read" in res.error.lower()


@pytest.mark.asyncio
async def test_edit_file_tool_accepts_partial_read(sys_op, temp_dir):
    # A large file forces read_file into offset/limit (partial) reads; edit_file
    # must still allow editing once any read_file call has populated the registry —
    # otherwise files too big to read in one shot would be permanently uneditable.
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "partial_edit.txt")
    await write_tool.invoke({"file_path": file_path, "content": "line1\nline2\nline3"})

    read_res = await read_tool.invoke({"file_path": file_path, "offset": 1, "limit": 1})
    assert read_res.success is True
    assert _FILE_READ_REGISTRY[file_path].is_partial is True

    edit_res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "line2",
        "new_string": "line2-edited",
    })
    assert edit_res.success is True
    assert edit_res.data["replacements"] == 1


@pytest.mark.asyncio
async def test_edit_file_tool_editable_after_offset_paginated_reads_only(sys_op, temp_dir):
    # Reproduces the original deadlock: a file larger than MAX_LINES_TO_READ can
    # never produce a non-partial registry entry (default reads truncate and get
    # flagged partial; explicit offset/limit reads are always flagged partial too).
    # edit_file must still succeed once the file has been paginated through via
    # offset/limit alone, with no full read ever taking place.
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "big_file.txt")

    total_lines = ReadFileTool.MAX_LINES_TO_READ + 500
    lines = [f"line{i}" for i in range(total_lines)]
    lines[2400] = "TARGET_LINE"
    await write_tool.invoke({"file_path": file_path, "content": "\n".join(lines)})

    # Paginate through the file in chunks, mirroring how an agent would read a
    # file too large to fit in one call. Never issue a full (no offset/limit) read.
    page_size = 1000
    for offset in range(0, total_lines, page_size):
        page_res = await read_tool.invoke({"file_path": file_path, "offset": offset, "limit": page_size})
        assert page_res.success is True
    assert _FILE_READ_REGISTRY[file_path].is_partial is True

    edit_res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "TARGET_LINE",
        "new_string": "EDITED_LINE",
    })
    assert edit_res.success is True
    assert edit_res.data["replacements"] == 1


@pytest.mark.asyncio
async def test_edit_file_tool_partial_read_still_rejects_external_modification(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "partial_edit_stale.txt")
    await write_tool.invoke({"file_path": file_path, "content": "line1\nline2\nline3"})
    await read_tool.invoke({"file_path": file_path, "offset": 1, "limit": 1})

    # External modification after the partial read must still be detected.
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("line1\nCHANGED\nline3")

    res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "line2",
        "new_string": "line2-edited",
    })
    assert res.success is False
    assert res.data is None
    assert "modified since read" in res.error


@pytest.mark.asyncio
async def test_edit_file_tool_full_workflow(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "max_edit2.txt")
    content = "alpha beta gamma\nalpha delta"
    await write_tool.invoke({"file_path": file_path, "content": content})

    # Read populates the registry
    read_res = await read_tool.invoke({"file_path": file_path})
    assert read_res.success is True
    assert file_path in _FILE_READ_REGISTRY

    # Unique match succeeds
    edit_res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "beta gamma",
        "new_string": "beta GAMMA",
    })
    assert edit_res.success is True
    assert edit_res.data["replacements"] == 1

    # Registry refreshed after write
    assert file_path in _FILE_READ_REGISTRY

    # Verify content
    read2 = await read_tool.invoke({"file_path": file_path})
    assert "beta GAMMA" in read2.data["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("require_conditional_write", [False, True])
async def test_edit_file_tool_rejects_change_between_edit_read_and_write(sys_op, temp_dir, require_conditional_write):
    """The write-time compare-and-swap must prevent a lost concurrent update."""
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op, enable_conditional_writes=require_conditional_write)
    file_path = os.path.join(temp_dir, "concurrent_edit.txt")
    await write_tool.invoke({"file_path": file_path, "content": "alpha beta"})
    await read_tool.invoke({"file_path": file_path})

    fs = sys_op.fs()
    original_write_file = fs.write_file
    injected = False

    async def concurrent_write(path: str, content: str, **kwargs):
        nonlocal injected
        if not injected and kwargs.get("options", {}).get("expected_content_sha256"):
            injected = True
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("alpha changed-by-another-agent")
        return await original_write_file(path, content, **kwargs)

    fs.write_file = concurrent_write
    try:
        result = await edit_tool.invoke({
            "file_path": file_path,
            "old_string": "beta",
            "new_string": "gamma",
        })
    finally:
        fs.write_file = original_write_file

    assert result.success is False
    if require_conditional_write:
        assert "changed while preparing" in result.error
        assert result.data == {"status": "version_conflict"}
    else:
        assert "Write failed" in result.error
    assert injected is True
    with open(file_path, encoding="utf-8") as fh:
        assert fh.read() == "alpha changed-by-another-agent"


@pytest.mark.asyncio
async def test_edit_file_tool_waits_for_other_instance_and_edits_latest_content(sys_op, temp_dir):
    """Different agent tool instances share one per-file edit transaction."""
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    first_tool = EditFileTool(sys_op)
    second_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "shared_agent_edit.txt")
    await write_tool.invoke({"file_path": file_path, "content": "host=local\nlevel=debug"})
    await read_tool.invoke({"file_path": file_path})

    first_has_lock = asyncio.Event()
    release_first = asyncio.Event()
    second_entered = asyncio.Event()
    first_unlocked = first_tool._invoke_unlocked
    second_unlocked = second_tool._invoke_unlocked

    async def delayed_first(self, inputs, **kwargs):
        first_has_lock.set()
        await release_first.wait()
        return await first_unlocked(inputs, **kwargs)

    async def tracked_second(self, inputs, **kwargs):
        second_entered.set()
        return await second_unlocked(inputs, **kwargs)

    first_tool._invoke_unlocked = MethodType(delayed_first, first_tool)
    second_tool._invoke_unlocked = MethodType(tracked_second, second_tool)

    first_task = asyncio.create_task(first_tool.invoke({
        "file_path": file_path,
        "old_string": "host=local",
        "new_string": "host=production",
    }))
    await first_has_lock.wait()
    second_task = asyncio.create_task(second_tool.invoke({
        "file_path": file_path,
        "old_string": "level=debug",
        "new_string": "level=warn",
    }))
    await asyncio.sleep(0)
    assert not second_entered.is_set()

    release_first.set()
    first_result, second_result = await asyncio.gather(first_task, second_task)
    assert first_result.success is True
    assert second_result.success is True
    with open(file_path, encoding="utf-8") as fh:
        assert fh.read() == "host=production\nlevel=warn"


@pytest.mark.asyncio
async def test_edit_file_tool_reads_existing_content_via_sys_operation_fs(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "edit_via_fs.txt")
    with open(file_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("alpha\r\nbeta\r\n")

    await read_tool.invoke({"file_path": file_path})

    fs = sys_op.fs()
    original_read_file = fs.read_file
    calls: list[tuple[str, str]] = []

    async def tracked_read_file(self, path: str, *args, **kwargs):
        calls.append((path, kwargs.get("mode", "text")))
        return await original_read_file(path, *args, **kwargs)

    fs.read_file = MethodType(tracked_read_file, fs)
    try:
        res = await edit_tool.invoke({
            "file_path": file_path,
            "old_string": "beta",
            "new_string": "gamma",
        })
    finally:
        fs.read_file = original_read_file

    assert res.success is True
    assert (file_path, "bytes") in calls


@pytest.mark.asyncio
async def test_edit_file_tool_replace_all(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "max_replace_all.txt")
    await write_tool.invoke({"file_path": file_path, "content": "foo foo foo"})
    await read_tool.invoke({"file_path": file_path})

    # Multiple matches without replace_all → error
    res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "foo",
        "new_string": "bar",
    })
    assert res.success is False
    assert "3" in res.error

    # replace_all=True → replaces all
    res2 = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "foo",
        "new_string": "bar",
        "replace_all": True,
    })
    assert res2.success is True
    assert res2.data["replacements"] == 3


@pytest.mark.asyncio
async def test_edit_file_tool_new_file_creation(sys_op, temp_dir):
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "new_from_edit.txt")

    res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "",
        "new_string": "created by edit",
    })
    assert res.success is True
    assert res.data.get("created") is True
    assert os.path.exists(file_path)


@pytest.mark.asyncio
async def test_edit_file_tool_does_not_treat_existing_empty_file_as_absent(sys_op, temp_dir):
    edit_tool = EditFileTool(sys_op, enable_conditional_writes=True)
    file_path = os.path.join(temp_dir, "already_empty.txt")
    with open(file_path, "wb") as fh:
        fh.write(b"")

    result = await edit_tool.invoke({"file_path": file_path, "old_string": "", "new_string": "new content"})

    assert result.success is False
    assert result.data == {"status": "version_conflict"}
    with open(file_path, "rb") as fh:
        assert fh.read() == b""


@pytest.mark.asyncio
async def test_personal_edit_file_tool_preserves_empty_file_creation_behavior(sys_op, temp_dir):
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "personal_empty.txt")
    with open(file_path, "wb") as fh:
        fh.write(b"")

    result = await edit_tool.invoke({"file_path": file_path, "old_string": "", "new_string": "new content"})

    assert result.success is True
    with open(file_path, "rb") as fh:
        assert fh.read() == b"new content"


@pytest.mark.asyncio
async def test_edit_file_tool_rejects_identical_strings(sys_op, temp_dir):
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "noop.txt")
    res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "same",
        "new_string": "same",
    })
    assert res.success is False
    assert "identical" in res.error.lower()


@pytest.mark.asyncio
async def test_edit_file_tool_rejects_ipynb(sys_op, temp_dir):
    edit_tool = EditFileTool(sys_op)
    res = await edit_tool.invoke({
        "file_path": os.path.join(temp_dir, "notebook.ipynb"),
        "old_string": "x",
        "new_string": "y",
    })
    assert res.success is False
    assert "NotebookEdit" in res.error


@pytest.mark.asyncio
async def test_edit_file_tool_html_desanitization(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    edit_tool = EditFileTool(sys_op)
    file_path = os.path.join(temp_dir, "entities.txt")
    await write_tool.invoke({"file_path": file_path, "content": "a < b && c > d"})
    await read_tool.invoke({"file_path": file_path})

    # Pass HTML-escaped old_string (as the model might receive from XML tool calling)
    res = await edit_tool.invoke({
        "file_path": file_path,
        "old_string": "a &lt; b &amp;&amp; c &gt; d",
        "new_string": "x",
    })
    assert res.success is True


@pytest.mark.asyncio
async def test_read_file_tool_text(sys_op, temp_dir):
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "max.txt")
    content = "alpha\nbeta\ngamma\ndelta\n"
    await write_tool.invoke({"file_path": file_path, "content": content})

    first = await read_tool.invoke({"file_path": file_path, "offset": 1, "limit": 2})
    assert first.success is True
    assert first.data["content"].startswith("     2\tbeta")
    assert "     3\tgamma" in first.data["content"]

    # Second read of the same range always returns full content (no dedup).
    second = await read_tool.invoke({"file_path": file_path, "offset": 1, "limit": 2})
    assert second.success is True
    assert second.data["content"].startswith("     2\tbeta")
    assert "     3\tgamma" in second.data["content"]

    # Relative paths resolve against get_cwd(); the file is not in the default cwd.
    relative_missing = await read_tool.invoke({"file_path": "max.txt"})
    assert relative_missing.success is False

    # With cwd pointing at temp_dir, relative paths resolve correctly.
    set_cwd(temp_dir)
    relative_found = await read_tool.invoke({"file_path": "max.txt"})
    assert relative_found.success is True


@pytest.mark.asyncio
async def test_read_file_tool_rejects_large_text_without_explicit_limit(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "large.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("A" * (ReadFileTool.MAX_SIZE_BYTES + 1))

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is False
    assert "exceeds maximum allowed size" in result.error
    assert "offset/limit" in result.error


@pytest.mark.asyncio
async def test_read_file_tool_allows_large_text_with_explicit_limit(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "large_lines.txt")
    with open(file_path, "w", encoding="utf-8") as fh:
        for idx in range(30000):
            fh.write(f"line-{idx}\n")

    result = await read_tool.invoke({"file_path": file_path, "offset": 0, "limit": 2})

    assert result.success is True
    assert "line-0" in result.data["content"]
    assert "line-1" in result.data["content"]


@pytest.mark.asyncio
async def test_read_file_pages_keep_source_line_numbers_and_coverage(sys_op, temp_dir):
    file_path = os.path.join(temp_dir, "pages.txt")
    with open(file_path, "w", encoding="utf-8", newline="") as stream:
        stream.write("first\r\n\r\nthird\r\nfourth\r\nfifth\r\nsixth")
    tool = ReadFileTool(sys_op)
    for offset in (0, 2, 4):
        result = await tool.invoke({"file_path": file_path, "offset": offset, "limit": 2})
        assert result.success, result.error
        rows = result.data["content"].splitlines()
        assert rows[0].startswith(f"{offset + 1:>6}\t")
        assert rows[1].startswith(f"{offset + 2:>6}\t")
        assert len(rows) == result.data["line_count"] == 2
        original_data = dict(result.data)
        rendered = tool.render_for_llm(result)
        assert f"Showing lines {offset + 1}-{offset + 2}." in rendered
        assert f"use offset={offset + 2}." in rendered
        assert result.data == original_data
    assert _FILE_READ_REGISTRY[file_path].read_ranges == [(1, 6)] or (
        _FILE_READ_REGISTRY[file_path].read_ranges == [[1, 6]]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {"offset": -1}, {"offset": True}, {"offset": 1.5},
    {"limit": 0}, {"limit": -1}, {"limit": True}, {"limit": 1.5},
    {"offset": "-1"}, {"offset": "1.5"}, {"offset": ""}, {"offset": None},
    {"offset": False}, {"offset": 2.0}, {"offset": []},
    {"limit": "0"}, {"limit": "-1"}, {"limit": "1.5"}, {"limit": "two"},
    {"limit": False}, {"limit": 2.0}, {"limit": {}},
])
async def test_read_file_invalid_windows_return_tool_errors(sys_op, temp_dir, params):
    file_path = os.path.join(temp_dir, "window.txt")
    with open(file_path, "w", encoding="utf-8") as stream:
        stream.write("one\ntwo")
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path, **params})
    assert not result.success
    assert "integer" in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("offset,limit", [("2", "2"), (" 2 ", " 2 "), (2, "2"), ("2", 2)])
async def test_read_file_accepts_integer_strings_without_changing_pagination(sys_op, temp_dir, offset, limit):
    file_path = os.path.join(temp_dir, "numeric_window.txt")
    with open(file_path, "w", encoding="utf-8") as stream:
        stream.write("one\ntwo\nthree\nfour\nfive")
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path, "offset": offset, "limit": limit})
    assert result.success, result.error
    assert result.data["content"].splitlines()[:2] == ["     3\tthree", "     4\tfour"]
    assert result.data["start_line"] == 3
    assert result.data["end_line"] == result.data["next_offset"] == 4
    assert result.data["line_count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, "1"])
async def test_explicit_limit_cannot_bypass_selected_text_byte_cap(sys_op, temp_dir, limit):
    file_path = os.path.join(temp_dir, "long_chinese_line.txt")
    with open(file_path, "w", encoding="utf-8") as stream:
        stream.write("汉" * 99999)
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path, "limit": limit})
    assert not result.success
    assert "maximum allowed size" in result.error


@pytest.mark.asyncio
async def test_read_image_rejects_corrupt_bytes(sys_op, temp_dir):
    file_path = os.path.join(temp_dir, "corrupt.png")
    with open(file_path, "wb") as stream:
        stream.write(b"not an image")
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path})
    assert not result.success
    assert "decode image" in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,image_format,extension", [
    ("CMYK", "TIFF", ".tiff"), ("F", "TIFF", ".tif"),
    ("I;16", "TIFF", ".tiff"), ("I;16B", "TIFF", ".tif"),
    ("RGB", "BMP", ".bmp"), ("P", "GIF", ".gif"),
])
async def test_read_image_normalizes_nonstandard_modes(sys_op, temp_dir, mode, image_format, extension):
    file_path = os.path.join(temp_dir, "source" + extension)
    Image.new(mode, (12, 8)).save(file_path, format=image_format)
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path})
    assert result.success, result.error
    payload = result.data["multimodal"][0]
    assert payload["mime_type"] == "image/png"
    assert payload["data_url"].startswith("data:image/png;base64,")
    with Image.open(io.BytesIO(base64.b64decode(payload["data_url"].split(",", 1)[1]))) as image:
        image.load()
        assert image.format == "PNG"
        assert image.size == (12, 8)


@pytest.mark.asyncio
async def test_read_image_encoding_failure_is_not_reported_as_decode_failure(sys_op, temp_dir, monkeypatch):
    file_path = os.path.join(temp_dir, "valid.png")
    Image.new("RGB", (4, 4), "red").save(file_path)

    def fail_save(*args, **kwargs):
        raise OSError("encoder unavailable")

    monkeypatch.setattr(Image.Image, "save", fail_save)
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path})
    assert not result.success
    assert "encode image" in result.error
    assert "decode image" not in result.error
    assert result.data is None


@pytest.mark.asyncio
async def test_read_image_does_not_retain_small_oversized_original(sys_op, temp_dir):
    file_path = os.path.join(temp_dir, "small_wide.jpg")
    Image.new("RGB", (2000, 100), "white").save(file_path, quality=1, optimize=True)
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path})
    assert result.success, result.error
    encoded = result.data["multimodal"][0]["data_url"].split(",", 1)[1]
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
        assert max(image.size) <= ReadFileTool.IMAGE_MAX_EDGE


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute,cap", [("MAX_IMAGE_SIZE_BYTES", 8), ("MAX_IMAGE_PIXELS", 10)])
async def test_read_image_enforces_input_limits(sys_op, temp_dir, monkeypatch, attribute, cap):
    file_path = os.path.join(temp_dir, "limited.png")
    Image.new("RGB", (4, 4), "red").save(file_path)
    monkeypatch.setattr(ReadFileTool, attribute, cap)
    result = await ReadFileTool(sys_op).invoke({"file_path": file_path})
    assert not result.success
    assert "limit" in result.error


def test_read_file_tool_capability_flags_keep_backward_compatibility():
    assert ReadFileTool.is_read_only() is True
    assert ReadFileTool.is_concurrency_safe() is True
    assert ReadFileTool.check_permissions() == "allow"

    assert ReadFileTool.isReadOnly() is True
    assert ReadFileTool.isConcurrencySafe() is True
    assert ReadFileTool.checkPermissions() == "allow"


# ── _TokenBudget boundary semantics ─────────────────────────────────

def test_token_budget_initial_state_not_exhausted():
    budget = _TokenBudget(100)
    assert budget.spent == 0
    assert budget.exhausted is False


def test_token_budget_can_fit_within_budget():
    budget = _TokenBudget(100)
    assert budget.can_fit(100) is True


def test_token_budget_can_fit_exact_remaining():
    budget = _TokenBudget(100)
    budget.spend(60)
    assert budget.can_fit(40) is True


def test_token_budget_cannot_fit_over_budget():
    budget = _TokenBudget(100)
    assert budget.can_fit(101) is False


def test_token_budget_spend_accumulates():
    budget = _TokenBudget(100)
    budget.spend(30)
    budget.spend(20)
    assert budget.spent == 50


def test_token_budget_not_exhausted_below_max():
    budget = _TokenBudget(100)
    budget.spend(99)
    assert budget.exhausted is False


def test_token_budget_exhausted_at_exact_max():
    budget = _TokenBudget(100)
    budget.spend(100)
    assert budget.exhausted is True


def test_token_budget_exhausted_over_max():
    budget = _TokenBudget(100)
    budget.spend(150)
    assert budget.exhausted is True


def test_token_budget_cannot_fit_after_exhausted():
    budget = _TokenBudget(100)
    budget.spend(100)
    assert budget.can_fit(1) is False
    assert budget.can_fit(0) is True


def test_token_budget_zero_max_tokens_starts_exhausted():
    budget = _TokenBudget(0)
    assert budget.exhausted is True
    assert budget.can_fit(1) is False
    assert budget.can_fit(0) is True


# ── notebook / PDF progressive truncation ─────────────────────────────────

@pytest.mark.asyncio
async def test_read_file_tool_reads_ipynb_notebook(sys_op, temp_dir):
    """.ipynb files must not be rejected by the binary-file guard in invoke()."""
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "small.ipynb")
    notebook = {
        "cells": [
            {
                "cell_type": "code",
                "source": ["print('hello')\n"],
                "outputs": [{"output_type": "stream", "text": ["hello\n"]}],
            },
            {
                "cell_type": "markdown",
                "source": ["# Title\n"],
                "outputs": [],
            },
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    with open(file_path, "w", encoding="utf-8") as fh:
        json.dump(notebook, fh)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    assert "## Cell 1 [code]" in result.data["content"]
    assert "print('hello')" in result.data["content"]
    assert "## Cell 2 [markdown]" in result.data["content"]


@pytest.mark.asyncio
async def test_read_notebook_truncation_on_token_budget(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "big.ipynb")
    cell_source = "x = 1  # " + ("filler " * 80) + "\n"
    cells = [
        {"cell_type": "code", "source": [cell_source], "outputs": []}
        for _ in range(200)
    ]
    notebook = {"cells": cells, "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    with open(file_path, "w", encoding="utf-8") as fh:
        json.dump(notebook, fh)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    content = result.data["content"]
    assert "## Cell 1 [code]" in content
    assert "## Cell 200 [code]" not in content
    assert "truncated" in content
    assert "/200 cells extracted" in content
    assert f"{ReadFileTool.MAX_TOKENS}-token budget reached" in content


@pytest.mark.asyncio
async def test_read_pdf_truncation_on_token_budget(sys_op, temp_dir, monkeypatch):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "big.pdf")
    with open(file_path, "wb") as fh:
        fh.write(b"%PDF-1.4 fake content for mocked pdfplumber\n")

    class _FakePage:
        def __init__(self, text: str):
            self._text = text

        def extract_text(self):
            return self._text

    class _FakePdf:
        def __init__(self, pages):
            self.pages = pages

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

    page_text = "word " * 3000
    fake_pdf = _FakePdf([_FakePage(page_text) for _ in range(15)])
    monkeypatch.setattr(filesystem_module.pdfplumber, "open", lambda *_a, **_kw: fake_pdf)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    content = result.data["content"]
    assert "## Page 1" in content
    assert "## Page 15" not in content
    assert "truncated" in content
    assert "/15 pages extracted" in content
    assert f"{ReadFileTool.MAX_TOKENS}-token budget reached" in content


def _fake_pdfplumber_doc(page_texts):
    class _FakePage:
        def __init__(self, text):
            self._text = text

        def extract_text(self):
            return self._text

    class _FakePdf:
        def __init__(self, pages):
            self.pages = pages

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

    return _FakePdf([_FakePage(text) for text in page_texts])


@pytest.mark.asyncio
async def test_read_pdf_empty_pages_report_scan_note(sys_op, temp_dir, monkeypatch):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "scanned.pdf")
    with open(file_path, "wb") as fh:
        fh.write(b"%PDF-1.4 fake content for mocked pdfplumber\n")

    fake_pdf = _fake_pdfplumber_doc(["", "hello from page 2", "   \n", "visible text"])
    monkeypatch.setattr(filesystem_module.pdfplumber, "open", lambda *_a, **_kw: fake_pdf)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    content = result.data["content"]
    assert "## Page 1\n[no text on page 1 (scanned image?)]" in content
    assert "hello from page 2" in content
    assert "## Page 3\n[no text on page 3 (scanned image?)]" in content
    assert "visible text" in content
    assert (
        "[Pages without text: 1, 3. They are probably scanned images; "
        "use an image or OCR tool on them if their content is needed.]"
    ) in content


@pytest.mark.asyncio
async def test_read_pdf_text_pages_stay_unchanged(sys_op, temp_dir, monkeypatch):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "text.pdf")
    with open(file_path, "wb") as fh:
        fh.write(b"%PDF-1.4 fake content for mocked pdfplumber\n")

    fake_pdf = _fake_pdfplumber_doc(["alpha", "beta"])
    monkeypatch.setattr(filesystem_module.pdfplumber, "open", lambda *_a, **_kw: fake_pdf)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    content = result.data["content"]
    assert "## Page 1\nalpha" in content
    assert "## Page 2\nbeta" in content
    assert "no text on page" not in content
    assert "Pages without text" not in content


@pytest.mark.asyncio
async def test_read_pdf_parse_failure_names_file(sys_op, temp_dir, monkeypatch):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "broken.pdf")
    with open(file_path, "wb") as fh:
        fh.write(b"%PDF-1.4 truncated")

    def _raise_open(*_a, **_kw):
        raise Exception("Unexpected EOF")

    monkeypatch.setattr(filesystem_module.pdfplumber, "open", _raise_open)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is False
    assert result.error == (
        "Could not read broken.pdf: Unexpected EOF. "
        "The file may be damaged or incomplete."
    )


@pytest.mark.asyncio
async def test_read_pdf_page_extract_failure_names_file(sys_op, temp_dir, monkeypatch):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "damaged.pdf")
    with open(file_path, "wb") as fh:
        fh.write(b"%PDF-1.4 fake content for mocked pdfplumber\n")

    class _BoomPage:
        def extract_text(self):
            raise ValueError("broken stream")

    class _FakePdf:
        def __init__(self):
            self.pages = [_BoomPage()]

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

    monkeypatch.setattr(filesystem_module.pdfplumber, "open", lambda *_a, **_kw: _FakePdf())

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is False
    assert result.error == (
        "Could not read damaged.pdf: broken stream. "
        "The file may be damaged or incomplete."
    )


@pytest.mark.asyncio
async def test_read_pdf_too_many_pages_error_is_not_wrapped_as_damage(sys_op, temp_dir, monkeypatch):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "huge.pdf")
    with open(file_path, "wb") as fh:
        fh.write(b"%PDF-1.4 fake content for mocked pdfplumber\n")

    page_count = ReadFileTool.PDF_AT_MENTION_INLINE_THRESHOLD + 1
    fake_pdf = _fake_pdfplumber_doc(["ok"] * page_count)
    monkeypatch.setattr(filesystem_module.pdfplumber, "open", lambda *_a, **_kw: fake_pdf)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is False
    assert "too many to read at once" in result.error
    assert "damaged or incomplete" not in result.error


# ── history path construction ─────────────────────────────────


class TestWriteFileToolHistoryPath(unittest.TestCase):
    """Unit tests for WriteFileTool._build_history_path — no Runner required."""

    def _make_session(self, session_id: str, agent_id: str | None = None) -> MagicMock:
        mock = MagicMock()
        mock.get_session_id.return_value = session_id
        mock.agent_id.return_value = agent_id
        return mock

    def test_path_contains_agent_id_and_session_id(self):
        """History path embeds both agent_id and session_id."""
        session = self._make_session("sess_abc", agent_id="agent_xyz")
        tool = WriteFileTool(MagicMock())
        path = tool._build_history_path(session)
        assert "agent_xyz" in path
        assert "sess_abc" in path
        session.get_session_id.assert_called_once()

    def test_default_agent_id_used_when_none(self):
        """session.agent_id() returning None falls back to 'default'."""
        session = self._make_session("s1", agent_id=None)
        tool = WriteFileTool(MagicMock())
        path = tool._build_history_path(session)
        assert "default" in path

    def test_jiuwenswarm_data_dir_is_base_dir(self):
        """JIUWENSWARM_DATA_DIR is used as the base directory, not the project workspace."""
        session = self._make_session("s1", agent_id="a")
        workspace = tempfile.mkdtemp()
        data_dir = tempfile.mkdtemp()
        try:
            set_workspace(workspace)
            os.environ["JIUWENSWARM_DATA_DIR"] = data_dir
            tool = WriteFileTool(MagicMock())
            path = tool._build_history_path(session)
            assert path.startswith(os.path.realpath(data_dir))
            assert not path.startswith(os.path.realpath(workspace))
            assert ".agent_history" in path
        finally:
            os.environ.pop("JIUWENSWARM_DATA_DIR", None)
            shutil.rmtree(workspace, ignore_errors=True)
            shutil.rmtree(data_dir, ignore_errors=True)

    def test_filename_pattern(self):
        """Filename follows file_ops_{agent_id}_{session_id}.json pattern."""
        session = self._make_session("sess123", agent_id="myagent")
        tool = WriteFileTool(MagicMock())
        path = tool._build_history_path(session)
        filename = os.path.basename(path)
        assert filename == "file_ops_myagent_sess123.json"


class TestEditFileToolHistoryPath(unittest.TestCase):
    """Unit tests for EditFileTool._build_history_path — no Runner required."""

    def _make_session(self, session_id: str, agent_id: str | None = None) -> MagicMock:
        mock = MagicMock()
        mock.get_session_id.return_value = session_id
        mock.agent_id.return_value = agent_id
        return mock

    def test_path_contains_agent_id_and_session_id(self):
        """History path embeds both agent_id and session_id."""
        session = self._make_session("sess_abc", agent_id="agent_xyz")
        tool = EditFileTool(MagicMock())
        path = tool._build_history_path(session)
        assert "agent_xyz" in path
        assert "sess_abc" in path
        session.get_session_id.assert_called_once()

    def test_default_agent_id_used_when_none(self):
        """session.agent_id() returning None falls back to 'default'."""
        session = self._make_session("s1", agent_id=None)
        tool = EditFileTool(MagicMock())
        path = tool._build_history_path(session)
        assert "default" in path

    def test_jiuwenswarm_data_dir_is_base_dir(self):
        """JIUWENSWARM_DATA_DIR is used as the base directory, not the project workspace."""
        session = self._make_session("s1", agent_id="a")
        workspace = tempfile.mkdtemp()
        data_dir = tempfile.mkdtemp()
        try:
            set_workspace(workspace)
            os.environ["JIUWENSWARM_DATA_DIR"] = data_dir
            tool = EditFileTool(MagicMock())
            path = tool._build_history_path(session)
            assert path.startswith(os.path.realpath(data_dir))
            assert not path.startswith(os.path.realpath(workspace))
            assert ".agent_history" in path
        finally:
            os.environ.pop("JIUWENSWARM_DATA_DIR", None)
            shutil.rmtree(workspace, ignore_errors=True)
            shutil.rmtree(data_dir, ignore_errors=True)

    def test_filename_pattern(self):
        """Filename follows file_ops_{agent_id}_{session_id}.json pattern."""
        session = self._make_session("sess123", agent_id="myagent")
        tool = EditFileTool(MagicMock())
        path = tool._build_history_path(session)
        filename = os.path.basename(path)
        assert filename == "file_ops_myagent_sess123.json"


# ---------------------------------------------------------------------------
# WriteFileTool cumulative-coverage tests
#
# Mirror the EditFileTool partial-read tests above, but for the full-file
# overwrite tool. WriteFileTool overwrites the whole file, so a partial read
# (offset/limit) only seeing a window is NOT enough — unread content would be
# lost on overwrite. The guard therefore tracks the union of every read
# interval; when the union covers [1, total_lines] the file is "logically
# fully read" and write is allowed. This unblocks large files (which can only
# be read in partial windows) while still refusing to overwrite a file that
# was only partially read.
# ---------------------------------------------------------------------------


def test_merge_range_merges_overlapping_and_adjacent():
    assert _merge_range([(1, 5)], (3, 7)) == [(1, 7)]
    assert _merge_range([(1, 5)], (6, 9)) == [(1, 9)]  # adjacent
    assert _merge_range([(1, 5)], (7, 9)) == [(1, 5), (7, 9)]  # gap kept
    # Head-tail-middle insertion order still collapses to a single span.
    assert _merge_range([(1, 100), (2001, 3824)], (101, 2000)) == [(1, 3824)]


def test_ranges_cover_detects_full_and_partial_coverage():
    assert _ranges_cover([(1, 3824)], 1, 3824) is True
    assert _ranges_cover([(1, 2000), (2001, 3824)], 1, 3824) is True
    assert _ranges_cover([(1, 100), (2001, 3824)], 1, 3824) is False  # gap
    assert _ranges_cover([(1, 2000)], 1, 3824) is False  # tail unread
    assert _ranges_cover([], 1, 3824) is False


def test_first_unread_offset_finds_gap_then_tail():
    assert _first_unread_offset([]) == 0
    assert _first_unread_offset([(1, 2000)]) == 2000
    assert _first_unread_offset([(1, 100), (2001, 3824)]) == 100  # gap start


@pytest.mark.asyncio
async def test_write_file_rejects_partial_read_with_resumable_hint(sys_op, temp_dir):
    # A single partial read covers only a window — overwrite must be refused,
    # and the error must tell the agent where to resume so it doesn't loop blindly.
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "partial_write.txt")
    total_lines = ReadFileTool.MAX_LINES_TO_READ + 500
    lines = [f"line{i}" for i in range(total_lines)]
    await write_tool.invoke({"file_path": file_path, "content": "\n".join(lines)})

    _FILE_READ_REGISTRY.pop(file_path, None)
    await read_tool.invoke({"file_path": file_path, "offset": 0, "limit": 1000})

    res = await write_tool.invoke({"file_path": file_path, "content": "overwrite"})
    assert res.success is False
    assert "fully read" in res.error
    assert "offset=" in res.error
    state = _FILE_READ_REGISTRY[file_path]
    assert state.total_lines == total_lines
    assert _first_unread_offset(state.read_ranges) == 1000


@pytest.mark.asyncio
async def test_write_file_allows_after_paginated_read_covers_whole_file(sys_op, temp_dir):
    # Core deadlock fix: a file larger than MAX_LINES_TO_READ can be read end-to-end
    # via offset/limit pages alone; once the union covers the whole file, write is
    # allowed even though every individual read was partial.
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "big_overwrite.txt")
    total_lines = ReadFileTool.MAX_LINES_TO_READ + 500
    lines = [f"line{i}" for i in range(total_lines)]
    await write_tool.invoke({"file_path": file_path, "content": "\n".join(lines)})

    _FILE_READ_REGISTRY.pop(file_path, None)
    page_size = 1000
    for offset in range(0, total_lines, page_size):
        await read_tool.invoke({"file_path": file_path, "offset": offset, "limit": page_size})

    state = _FILE_READ_REGISTRY[file_path]
    assert _ranges_cover(state.read_ranges, 1, total_lines) is True

    res = await write_tool.invoke({"file_path": file_path, "content": "fully overwritten"})
    assert res.success is True
    assert res.data["type"] == "update"


@pytest.mark.asyncio
async def test_write_file_allows_after_head_tail_then_middle_fill(sys_op, temp_dir):
    # An agent may read head then tail, leaving a middle gap; write must stay
    # blocked until the gap is filled, then succeed. Verifies range merging.
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "gap_write.txt")
    total_lines = 3824
    lines = [f"line{i}" for i in range(total_lines)]
    await write_tool.invoke({"file_path": file_path, "content": "\n".join(lines)})

    _FILE_READ_REGISTRY.pop(file_path, None)
    await read_tool.invoke({"file_path": file_path, "offset": 0, "limit": 100})    # 1-100
    await read_tool.invoke({"file_path": file_path, "offset": 2000})              # 2001-3824, gap 101-2000

    res_gap = await write_tool.invoke({"file_path": file_path, "content": "blocked"})
    assert res_gap.success is False
    assert "offset=100" in res_gap.error

    await read_tool.invoke({"file_path": file_path, "offset": 100, "limit": 1900})  # fill 101-2000
    res_ok = await write_tool.invoke({"file_path": file_path, "content": "merged"})
    assert res_ok.success is True


@pytest.mark.asyncio
async def test_write_file_partial_read_still_blocks_after_external_modification(sys_op, temp_dir):
    # Coverage tracking must not weaken safety: after a partial read, an external
    # modification leaves the cached total/ranges stale. The write must still be
    # refused — the agent has to re-read before overwriting. (After the external
    # change, no new read happens, so the cached coverage is partial against the
    # old total; WriteFileTool blocks it as "not fully read". The next read_file
    # call detects the mtime/size change and recomputes coverage from scratch.)
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "stale_partial.txt")
    await write_tool.invoke({"file_path": file_path, "content": "\n".join(f"line{i}" for i in range(20))})

    await read_tool.invoke({"file_path": file_path, "offset": 0, "limit": 10})
    state_before = _FILE_READ_REGISTRY[file_path]
    assert state_before.total_lines == 20

    with open(file_path, "w", encoding="utf-8") as fh:
        fh.write("externally changed\n")

    res = await write_tool.invoke({"file_path": file_path, "content": "overwrite"})
    assert res.success is False  # still refused — safety preserved
    # The next read must recompute total/ranges because the file changed.
    await read_tool.invoke({"file_path": file_path, "offset": 0})
    state_after = _FILE_READ_REGISTRY[file_path]
    assert state_after.total_lines == 1  # file now has 1 line


@pytest.mark.asyncio
async def test_write_file_small_file_single_full_read_allows_overwrite(sys_op, temp_dir):
    # Backward compatibility: a small file read in one shot (no offset/limit)
    # is the old "non-partial" path — it must still be writable immediately,
    # now via the coverage path (union == [1, total]).
    write_tool = WriteFileTool(sys_op)
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "small.txt")
    await write_tool.invoke({"file_path": file_path, "content": "a\nb\nc"})

    _FILE_READ_REGISTRY.pop(file_path, None)
    await read_tool.invoke({"file_path": file_path})
    state = _FILE_READ_REGISTRY[file_path]
    assert _ranges_cover(state.read_ranges, 1, state.total_lines) is True

    res = await write_tool.invoke({"file_path": file_path, "content": "x\ny\nz"})
    assert res.success is True


def test_extract_json_object_strips_trailing_tool_xml() -> None:
    blob = (
        '{"file_path": "/app/src/rules/auto-toc.ts", "content": "export const x = 1;"}'
        '\nStderr: (empty)\nExit Code: 0</tool'
    )
    parsed = _extract_json_object(blob)
    assert parsed["file_path"] == "/app/src/rules/auto-toc.ts"
    assert parsed["content"] == "export const x = 1;"


def test_coerce_file_tool_inputs_unwraps_json_file_path() -> None:
    nested = {
        "file_path": "/app/src/rules/auto-toc.ts",
        "content": "export default class AutoToc {}\n",
    }
    coerced = _coerce_file_tool_inputs(
        {"file_path": json.dumps(nested), "content": ""}
    )
    assert coerced["file_path"] == "/app/src/rules/auto-toc.ts"
    assert "export default class AutoToc" in coerced["content"]


def test_overlong_path_error_rejects_json_blob_components() -> None:
    blob = '{"file_path": "/app/src/x.ts", "content": "' + ("a" * 400) + '"}'
    err = _overlong_path_error("/app/" + blob)
    assert err is not None
    assert "longer than" in err or "too long" in err


def test_resolve_tool_file_path_oserror_becomes_valueerror(temp_dir) -> None:
    original = get_cwd()
    set_cwd(temp_dir)
    try:
        with pytest.raises(ValueError, match="plain path"):
            _resolve_tool_file_path(
                MagicMock(),
                '{"file_path": "/app/src/auto-toc.ts", "content": "' + ("x" * 300) + '"}',
            )
    finally:
        set_cwd(original)


@pytest.mark.asyncio
async def test_write_file_unwraps_nested_json_file_path(sys_op, temp_dir) -> None:
    write_tool = WriteFileTool(sys_op)
    target = os.path.join(temp_dir, "auto-toc.ts")
    body = "export default class AutoToc {}\n"
    nested = {"file_path": target, "content": body}
    res = await write_tool.invoke(
        {
            "file_path": json.dumps(nested) + "\nStderr: (empty)\nExit Code: 0</tool",
            "content": "",
        }
    )
    assert res.success is True, res.error
    with open(target, encoding="utf-8") as fh:
        assert fh.read() == body


@pytest.mark.asyncio
async def test_write_file_overlong_path_returns_tool_error(sys_op) -> None:
    write_tool = WriteFileTool(sys_op)
    res = await write_tool.invoke(
        {
            "file_path": "/app/" + ("a" * 300) + ".ts",
            "content": "x",
        }
    )
    assert res.success is False
    assert "file_path" in (res.error or "").lower()


@pytest.mark.asyncio
async def test_read_file_auto_decodes_gbk_text(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "gbk_auto.csv")
    expected = "id,客户名称,授信金额\n1,中国工商银行,1000\n"
    with open(file_path, "wb") as file:
        file.write(expected.encode("gbk"))

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    assert "客户名称" in result.data["content"]
    assert "中国工商银行" in result.data["content"]


@pytest.mark.asyncio
async def test_read_file_decodes_big5_text(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "big5_auto.csv")
    expected = "id,客戶名稱,授信金額\n1,中國工商銀行,1000\n"
    with open(file_path, "wb") as file:
        file.write(expected.encode("big5"))

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    assert "客戶名稱" in result.data["content"]
    assert "中國工商銀行" in result.data["content"]


@pytest.mark.asyncio
async def test_read_file_unknown_binary_reports_decode_error(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "payload.dat")
    with open(file_path, "wb") as file:
        file.write(b"\x81\x40\x00\x01")

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is False
    assert "decode" in (result.error or "").lower()


@pytest.mark.asyncio
async def test_read_file_rejects_known_binary_extension(sys_op, temp_dir):
    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "artifact.pyc")
    with open(file_path, "wb") as file:
        file.write(b"\x81\x40\x00\x01")

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is False
    assert "Binary files cannot be read as text" in (result.error or "")


@pytest.mark.asyncio
async def test_read_file_xlsx_document(sys_op, temp_dir):
    from openpyxl import Workbook

    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "credit.xlsx")
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "授信"
    worksheet.append(["客户名称", "授信金额"])
    worksheet.append(["中国工商银行", 1000])
    workbook.save(file_path)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    content = result.data["content"]
    assert "## 授信" in content
    assert "客户名称" in content
    assert "中国工商银行" in content
    assert "1000" in content


@pytest.mark.asyncio
async def test_read_file_docx_document(sys_op, temp_dir):
    from docx import Document

    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "credit.docx")
    document = Document()
    document.add_heading("授信报告", level=1)
    document.add_paragraph("客户名称：中国工商银行")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "字段"
    table.cell(0, 1).text = "值"
    table.cell(1, 0).text = "授信金额"
    table.cell(1, 1).text = "1000"
    document.save(file_path)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    content = result.data["content"]
    assert "授信报告" in content
    assert "客户名称：中国工商银行" in content
    assert "| 字段 | 值 |" in content
    assert "| 授信金额 | 1000 |" in content


@pytest.mark.asyncio
async def test_read_file_xlsx_respects_offset_and_limit(sys_op, temp_dir):
    from openpyxl import Workbook

    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "credit_offset.xlsx")
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "授信"
    worksheet.append(["客户名称", "授信金额"])
    worksheet.append(["中国工商银行", 1000])
    workbook.save(file_path)

    result = await read_tool.invoke({"file_path": file_path, "offset": 1, "limit": 1})

    assert result.success is True
    assert "客户名称" in result.data["content"]
    assert "中国工商银行" not in result.data["content"]


@pytest.mark.asyncio
async def test_read_file_utf8_skips_encoding_detection(sys_op, temp_dir, monkeypatch):
    from openjiuwen.core.sys_operation.local import fs_operation as fs_operation_module

    read_tool = ReadFileTool(sys_op)
    file_path = os.path.join(temp_dir, "utf8_fast_path.txt")
    expected = "第一行\n第二行\n"
    with open(file_path, "w", encoding="utf-8") as file:
        file.write(expected)

    def _unexpected_detection(*args, **kwargs):
        raise AssertionError("UTF-8 reads must not pay for encoding detection")

    monkeypatch.setattr(fs_operation_module, "detect_text_encoding", _unexpected_detection)

    result = await read_tool.invoke({"file_path": file_path})

    assert result.success is True
    assert "第一行" in result.data["content"]


def _write_office_document(file_path: str, suffix: str, content: str) -> None:
    if suffix == ".docx":
        from docx import Document

        document = Document()
        document.add_paragraph(content)
        document.save(file_path)
        return

    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active.append([content])
    workbook.save(file_path)


@pytest.mark.parametrize("suffix", [".docx", ".xlsx"])
@pytest.mark.asyncio
async def test_read_file_office_document_rejects_outside_sandbox(sandboxed_sys_op, temp_dir, suffix):
    operation, _ = sandboxed_sys_op
    outside = os.path.join(temp_dir, "outside")
    os.makedirs(outside)
    file_path = os.path.join(outside, f"secret{suffix}")
    _write_office_document(file_path, suffix, "TOP-SECRET-OFFICE-CONTENT")

    result = await ReadFileTool(operation).invoke({"file_path": file_path})

    assert result.success is False
    assert "outside sandbox" in (result.error or "")
    assert "TOP-SECRET-OFFICE-CONTENT" not in str(result.data or "")


@pytest.mark.parametrize("suffix", [".docx", ".xlsx"])
@pytest.mark.asyncio
async def test_read_file_office_document_inside_sandbox(sandboxed_sys_op, suffix):
    operation, sandbox = sandboxed_sys_op
    file_path = os.path.join(sandbox, f"inside{suffix}")
    _write_office_document(file_path, suffix, "SANDBOX-OFFICE-CONTENT")

    result = await ReadFileTool(operation).invoke({"file_path": file_path})

    assert result.success is True
    assert "SANDBOX-OFFICE-CONTENT" in result.data["content"]


@pytest.mark.parametrize("suffix", [".docx", ".xlsx"])
@pytest.mark.asyncio
async def test_read_file_office_document_rejects_oversized(sandboxed_sys_op, monkeypatch, suffix):
    operation, sandbox = sandboxed_sys_op
    monkeypatch.setattr(ReadFileTool, "MAX_OFFICE_DOC_SIZE_BYTES", 16)
    file_path = os.path.join(sandbox, f"large{suffix}")
    _write_office_document(file_path, suffix, "OVERSIZED-OFFICE-CONTENT")

    result = await ReadFileTool(operation).invoke({"file_path": file_path})

    assert result.success is False
    assert "exceeds the maximum allowed size" in (result.error or "")
