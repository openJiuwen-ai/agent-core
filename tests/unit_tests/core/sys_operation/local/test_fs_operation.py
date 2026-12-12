# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import hashlib
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import pytest_asyncio
import filelock._async_read_write as _filelock_async_rw
from filelock import ReadWriteLock, Timeout as FileLockTimeout

from openjiuwen.core.runner import Runner
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation import SysOperationCard, OperationMode, LocalWorkConfig
from openjiuwen.core.sys_operation.local._async_read_write_lock import (
    HybridAsyncReadWriteLock,
    _ManagedAsyncReadWriteLock,
    _ManagedReadWriteLock,
)
from openjiuwen.core.sys_operation.local.fs_operation import FsOperation
from openjiuwen.core.sys_operation.local._rw_lock_manager import ReadWriteLockManager


@pytest.fixture
def work_dir():
    # Create a temporary directory for tests.
    # realpath resolves macOS /var -> /private/var symlink so the path
    # matches what SysOperation path security checks resolve to.
    temp_dir = os.path.realpath(tempfile.mkdtemp())
    yield temp_dir
    # Cleanup after tests
    shutil.rmtree(temp_dir)


@pytest_asyncio.fixture(autouse=True)
async def rw_lock_dir(monkeypatch):
    await ReadWriteLockManager.stop()
    lock_dir = Path(tempfile.mkdtemp())
    monkeypatch.setattr(ReadWriteLockManager, "_lock_dir", lock_dir)
    yield lock_dir
    await ReadWriteLockManager.stop()
    shutil.rmtree(lock_dir)


@pytest_asyncio.fixture(name="sys_op")
async def sys_op_fixture(work_dir):
    from openjiuwen.core.sys_operation.cwd import init_cwd
    init_cwd(work_dir)

    await Runner.start()
    try:
        card_id = "test_fs_op"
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
async def test_fs_read_write(sys_op, work_dir):
    """Test combined read and write operations."""
    # 1. Basic Write & Read
    file_name = "test_basics.txt"
    content = "Hello, world!\nLine 2"

    # Write
    write_res = await sys_op.fs().write_file(path=file_name, content=content, prepend_newline=False)
    assert write_res.code == StatusCode.SUCCESS.code

    # Read
    read_res = await sys_op.fs().read_file(path=file_name)
    assert read_res.code == StatusCode.SUCCESS.code
    assert read_res.data.content == content

    # 2. Append/Prepend
    append_file = "test_append.txt"
    await sys_op.fs().write_file(path=append_file, content="Initial", prepend_newline=False)
    res = await sys_op.fs().read_file(path=append_file)
    assert res.data.content == "Initial"
    # Prepend newline
    await sys_op.fs().write_file(path=append_file, content="Appended", mode="text", prepend_newline=True,
                                 append_newline=False)

    res = await sys_op.fs().read_file(path=append_file)
    assert res.data.content == "\nAppended"

    # 3. Binary
    bin_file = "test.bin"
    bin_data = b"\x00\x01\x02"
    await sys_op.fs().write_file(path=bin_file, content=bin_data, mode="bytes")
    read_bin = await sys_op.fs().read_file(path=bin_file, mode="bytes")
    assert read_bin.data.content == bin_data


@pytest.mark.asyncio
async def test_fs_read_head(sys_op, work_dir):
    """Test head operations for both normal and stream reading."""
    multi_line_file = "multi_line_test.txt"
    multi_content = "Line 1\nLine 2\nLine 3\nLine 4\nLine 5"
    await sys_op.fs().write_file(multi_line_file, multi_content, prepend_newline=False)

    # 1. Normal head tests
    # Head with more lines than exist
    res = await sys_op.fs().read_file(path=multi_line_file, head=10)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == multi_content

    # Head with exactly the number of lines
    res = await sys_op.fs().read_file(path=multi_line_file, head=5)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == multi_content

    # Head with fewer lines
    res = await sys_op.fs().read_file(path=multi_line_file, head=3)
    assert res.code == StatusCode.SUCCESS.code
    # Get the first 3 lines with original line endings
    expected_head = "Line 1\nLine 2\nLine 3\n"
    # Check if the content matches either with or without trailing newline
    assert res.data.content == expected_head

    # 2. Stream head tests with is_last_chunk validation
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, head=3):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append((chunk.data.chunk_content, chunk.data.is_last_chunk))
    assert len(chunks) == 3
    # Test that only the last chunk has is_last_chunk=True
    assert all(not is_last for _, is_last in chunks[:-1])
    assert chunks[-1][1] == True
    # Test that lines contain original line endings
    # Join chunks and test content
    assert ''.join(line for line, _ in chunks) == expected_head


@pytest.mark.asyncio
async def test_fs_read_tail(sys_op, work_dir):
    """Test tail operations for both normal and stream reading."""
    multi_line_file = "multi_line_test.txt"
    multi_content = "Line 1\nLine 2\nLine 3\nLine 4\nLine 5"
    await sys_op.fs().write_file(multi_line_file, multi_content, prepend_newline=False)

    # 1. Normal tail tests
    # Tail with more lines than exist (should return all lines)
    res = await sys_op.fs().read_file(path=multi_line_file, tail=10)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == multi_content

    # Tail with exactly the number of lines
    res = await sys_op.fs().read_file(path=multi_line_file, tail=5)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == multi_content

    # Tail with fewer lines
    res = await sys_op.fs().read_file(path=multi_line_file, tail=2)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "Line 4\nLine 5"

    # Tail on an empty file
    empty_file = "empty.txt"
    await sys_op.fs().write_file(empty_file, "", prepend_newline=False)
    res = await sys_op.fs().read_file(path=empty_file, tail=5)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    # Tail on a file with only 1 line
    single_line_file = "single_line.txt"
    await sys_op.fs().write_file(single_line_file, "Only one line", prepend_newline=False)
    res = await sys_op.fs().read_file(path=single_line_file, tail=5)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "Only one line"

    # 2. Stream tail tests with is_last_chunk validation
    # Stream tail with more lines than exist
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, tail=10):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append((chunk.data.chunk_content, chunk.data.is_last_chunk))
    assert len(chunks) == 5
    # Test that only the last chunk has is_last_chunk=True
    assert all(not is_last for _, is_last in chunks[:-1])
    assert chunks[-1][1] == True
    # Test that lines contain original line endings
    # Join chunks and test content
    assert ''.join(line for line, _ in chunks) == multi_content

    # Stream tail with fewer lines
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, tail=2):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append((chunk.data.chunk_content, chunk.data.is_last_chunk))
    assert len(chunks) == 2
    # Test that only the last chunk has is_last_chunk=True
    assert all(not is_last for _, is_last in chunks[:-1])
    assert chunks[-1][1] == True
    # Join chunks and test content
    assert ''.join(line for line, _ in chunks) == "Line 4\nLine 5"


@pytest.mark.asyncio
async def test_fs_read_line_range(sys_op, work_dir):
    """Test line range operations for both normal and stream reading."""
    multi_line_file = "multi_line_test.txt"
    multi_content = "Line 1\nLine 2\nLine 3\nLine 4\nLine 5"
    await sys_op.fs().write_file(multi_line_file, multi_content, prepend_newline=False)

    # 1. Normal line range tests
    # Line range within bounds
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(2, 4))
    assert res.code == StatusCode.SUCCESS.code
    expected_range = "Line 2\nLine 3\nLine 4\n"
    assert res.data.content == expected_range

    # Line range starting at 1
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(1, 3))
    assert res.code == StatusCode.SUCCESS.code
    expected_range = "Line 1\nLine 2\nLine 3\n"
    assert res.data.content == expected_range

    # Line range ending at last line
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(4, 5))
    assert res.code == StatusCode.SUCCESS.code
    expected_range = "Line 4\nLine 5"
    assert res.data.content == expected_range

    # Line range with start > end (should return empty)
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(4, 2))
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    # 2. Stream line range tests with is_last_chunk validation
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, line_range=(2, 4)):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append((chunk.data.chunk_content, chunk.data.is_last_chunk))
    assert len(chunks) == 3
    # Test that only the last chunk has is_last_chunk=True
    assert all(not is_last for _, is_last in chunks[:-1])
    assert chunks[-1][1] == True
    # Join chunks and test content
    assert ''.join(line for line, _ in chunks) == "Line 2\nLine 3\nLine 4\n"

    # 3. Boundary case: line_range exceeding file length
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(2, 10))
    assert res.code == StatusCode.SUCCESS.code
    # Should return lines 2-5 (all available lines from line 2 onwards)
    expected_range = "Line 2\nLine 3\nLine 4\nLine 5"
    assert res.data.content == expected_range

    # Stream version: line_range exceeding file length
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, line_range=(2, 10)):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append((chunk.data.chunk_content, chunk.data.is_last_chunk))
    assert len(chunks) == 4  # Lines 2-5
    # Last chunk should have is_last_chunk=True
    assert chunks[-1][1] == True
    assert ''.join(line for line, _ in chunks) == expected_range

    # 4. Boundary case: line_range starting beyond file end
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(10, 20))
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    # Stream version: line_range starting beyond file end
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, line_range=(10, 20)):
        chunks.append(chunk)
    # Should return no chunks (empty result)
    assert len(chunks) == 0

    # 5. Boundary case: single line range
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(3, 3))
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "Line 3\n"

    # Stream version: single line range
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, line_range=(3, 3)):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append((chunk.data.chunk_content, chunk.data.is_last_chunk))
    assert len(chunks) == 1
    assert chunks[0][1] == True  # Single chunk should be marked as last
    assert chunks[0][0] == "Line 3\n"

    # 6. Boundary case: range at exact file end
    res = await sys_op.fs().read_file(path=multi_line_file, line_range=(5, 5))
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "Line 5"

    # Stream version: range at exact file end
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=multi_line_file, line_range=(5, 5)):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append((chunk.data.chunk_content, chunk.data.is_last_chunk))
    assert len(chunks) == 1
    assert chunks[0][1] == True
    assert chunks[0][0] == "Line 5"

    # 7. Boundary case: range on empty file
    empty_file = "empty_range.txt"
    await sys_op.fs().write_file(empty_file, "", prepend_newline=False)
    res = await sys_op.fs().read_file(path=empty_file, line_range=(1, 5))
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    # Stream version: range on empty file
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=empty_file, line_range=(1, 5)):
        chunks.append(chunk)
    assert len(chunks) == 0


@pytest.mark.asyncio
@unittest.skip("skip perf test")
async def test_fs_list_search_non_blocking(sys_op, work_dir):
    # Setup many files
    for i in range(200):
        subdir = os.path.join(work_dir, f"dir_{i // 20}")
        os.makedirs(subdir, exist_ok=True)
        with open(os.path.join(subdir, f"file_{i}.txt"), "w") as f:
            f.write("x" * 1024)

    heartbeat_count = 0
    stop = False

    async def heartbeat():
        nonlocal heartbeat_count
        while not stop:
            heartbeat_count += 1
            await asyncio.sleep(0.01)  # 10ms

    hb_task = asyncio.create_task(heartbeat())

    try:
        start = asyncio.get_running_loop().time()

        list_res = await sys_op.fs().list_files(".", recursive=True)
        assert list_res.code == StatusCode.SUCCESS.code

        search_res = await sys_op.fs().search_files(".", "*.txt")
        assert search_res.code == StatusCode.SUCCESS.code

        elapsed = asyncio.get_running_loop().time() - start

    finally:
        stop = True
        await hb_task

    expected_ticks = elapsed / 0.01

    assert heartbeat_count >= expected_ticks * 0.3, (
        f"heartbeat too slow: {heartbeat_count} vs expected {expected_ticks}"
    )


@pytest.mark.asyncio
async def test_fs_security_and_streams(sys_op, work_dir):
    """Test error handling (security) and streams."""
    # 1. Security (Path Traversal)
    res = await sys_op.fs().read_file("../outside.txt")
    assert res.code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "Access denied" in res.message or "traverses outside" in res.message

    # 2. Streams
    stream_file = "stream.txt"
    await sys_op.fs().write_file(stream_file, "line1\nline2", prepend_newline=False)

    chunks = []
    async for chunk in sys_op.fs().read_file_stream(stream_file):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append(chunk.data.chunk_content)

    assert ''.join(chunks) == "line1\nline2"


@pytest.mark.asyncio
async def test_fs_read_file_mutually_exclusive_params(sys_op, work_dir):
    """Test that mutually exclusive parameters cannot be specified simultaneously."""
    # Create a test file with multiple lines
    test_file = "multi_line.txt"
    content = "line1\nline2\nline3\nline4\nline5"
    await sys_op.fs().write_file(test_file, content, prepend_newline=False)

    # Test 1: head and tail cannot be specified together
    res = await sys_op.fs().read_file(path=test_file, head=2, tail=2)
    assert res.code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "cannot be specified simultaneously" in res.message
    assert "head" in res.message
    assert "tail" in res.message

    # Test 2: head and line_range cannot be specified together
    res = await sys_op.fs().read_file(path=test_file, head=-1, line_range=(2, 4))
    assert res.code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "cannot be specified simultaneously" in res.message
    assert "head" in res.message
    assert "line_range" in res.message

    # Test 3: tail and line_range cannot be specified together
    res = await sys_op.fs().read_file(path=test_file, tail=2, line_range=(2, -1))
    assert res.code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "cannot be specified simultaneously" in res.message
    assert "tail" in res.message
    assert "line_range" in res.message

    # Test 4: Test mutually exclusive parameters in read_file_stream
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=test_file, head=-1, tail=2):
        chunks.append(chunk)
    assert len(chunks) == 1
    assert chunks[0].code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "cannot be specified simultaneously" in chunks[0].message
    assert "head" in chunks[0].message
    assert "tail" in chunks[0].message

    res = await sys_op.fs().read_file(path=test_file, head=0, tail=2)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "line4\nline5"


@pytest.mark.asyncio
async def test_fs_read_file_negative_zero_params(sys_op, work_dir):
    """Test handling of negative and zero values for read parameters."""
    # Create a test file with multiple lines
    test_file = "multi_line.txt"
    content = "line1\nline2\nline3\nline4\nline5"
    await sys_op.fs().write_file(test_file, content, prepend_newline=False)

    # Test 1: Negative head value should return empty content
    res = await sys_op.fs().read_file(path=test_file, head=-5)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    # Test 2: Negative tail value should return empty content
    res = await sys_op.fs().read_file(path=test_file, tail=-5)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    # Test 3: Zero head value should be treated as not passed (return full content)
    res = await sys_op.fs().read_file(path=test_file, head=0)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == content

    # Test 4: Zero tail value should be treated as not passed (return full content)
    res = await sys_op.fs().read_file(path=test_file, tail=0)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == content

    # Test 5: Zero line_range should return empty content
    res = await sys_op.fs().read_file(path=test_file, line_range=(0, 0))
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    res = await sys_op.fs().read_file(path=test_file, line_range=(1, -1))
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == ""

    # Test 6: Negative head in read_file_stream should return empty content
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=test_file, head=-5):
        chunks.append(chunk)
    assert len(chunks) == 1
    assert chunks[0].code == StatusCode.SUCCESS.code
    assert chunks[0].data.chunk_content == ""

    # Test 7: Negative tail in read_file_stream should return empty content
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=test_file, tail=-5):
        chunks.append(chunk)
    assert len(chunks) == 1
    assert chunks[0].code == StatusCode.SUCCESS.code
    assert chunks[0].data.chunk_content == ""

    # Test 8: Zero parameters in read_file_stream should be treated as not passed (return full content)
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=test_file, head=0):
        chunks.append(chunk)
    assert len(chunks) == 5  # Should return all 5 lines
    assert chunks[0].code == StatusCode.SUCCESS.code
    # Join chunks and test content
    assert ''.join(chunk.data.chunk_content for chunk in chunks) == content


@pytest.mark.asyncio
async def test_fs_read_file_binary_mode_parameters(sys_op, work_dir):
    """Test that text mode only parameters are not allowed in binary mode."""
    # Create a test file
    test_file = "binary_test.txt"
    content = "Hello, world!\nLine 2"
    await sys_op.fs().write_file(test_file, content, prepend_newline=False)

    # Test 1: read_file with head in binary mode should fail
    res = await sys_op.fs().read_file(path=test_file, mode="bytes", head=2)
    assert res.code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "only supported in text mode" in res.message

    # Test 2: read_file with tail in binary mode should fail
    res = await sys_op.fs().read_file(path=test_file, mode="bytes", tail=2)
    assert res.code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "only supported in text mode" in res.message

    # Test 3: read_file with line_range in binary mode should fail
    res = await sys_op.fs().read_file(path=test_file, mode="bytes", line_range=(1, 2))
    assert res.code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "only supported in text mode" in res.message

    # Test 4: read_file_stream with head in binary mode should fail
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=test_file, mode="bytes", head=2):
        chunks.append(chunk)
    assert len(chunks) == 1
    assert chunks[0].code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "only supported in text mode" in chunks[0].message

    # Test 5: read_file_stream with tail in binary mode should fail
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=test_file, mode="bytes", tail=2):
        chunks.append(chunk)
    assert len(chunks) == 1
    assert chunks[0].code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "only supported in text mode" in chunks[0].message

    # Test 6: read_file_stream with line_range in binary mode should fail
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=test_file, mode="bytes", line_range=(1, 2)):
        chunks.append(chunk)
    assert len(chunks) == 1
    assert chunks[0].code == StatusCode.SYS_OPERATION_FS_EXECUTION_ERROR.code
    assert "only supported in text mode" in chunks[0].message


@pytest.mark.asyncio
async def test_fs_large_binary_file(sys_op, work_dir):
    """Test large binary file read and write operations."""
    # Generate 1MB of random binary data
    large_bin_file = "large_test.bin"
    # 1MB = 1024 * 1024 bytes
    large_bin_data = os.urandom(1024 * 1024)

    # Write large binary file
    write_res = await sys_op.fs().write_file(path=large_bin_file, content=large_bin_data, mode="bytes")
    assert write_res.code == StatusCode.SUCCESS.code

    # Read large binary file
    read_res = await sys_op.fs().read_file(path=large_bin_file, mode="bytes", chunk_size=0)
    assert read_res.code == StatusCode.SUCCESS.code
    assert read_res.data.content == large_bin_data

    # Verify file size
    file_path = os.path.join(work_dir, large_bin_file)
    assert os.path.exists(file_path)
    assert os.path.getsize(file_path) == 1024 * 1024

    # Test streaming read of large binary file
    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=large_bin_file, mode="bytes", chunk_size=1024 * 64):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append(chunk.data.chunk_content)

    # Verify streamed data
    streamed_data = b""
    for chunk in chunks:
        streamed_data += chunk
    assert streamed_data == large_bin_data
    assert len(chunks) > 0  # Should have at least one chunk


@pytest.mark.asyncio
async def test_fs_upload_download(sys_op, work_dir):
    """Test upload and download operations for both normal and stream modes."""
    # Create test files
    test_file = "upload_test.txt"
    test_content = "Hello, upload and download!"
    await sys_op.fs().write_file(test_file, test_content, prepend_newline=False)

    # Use absolute paths for local_path
    absolute_test_file = os.path.join(work_dir, test_file)

    # Test 1: Normal upload and download
    upload_target = "uploaded_file.txt"
    upload_res = await sys_op.fs().upload_file(local_path=absolute_test_file, target_path=upload_target)
    assert upload_res.code == StatusCode.SUCCESS.code

    # Use work_dir for download target to ensure it's in the temporary directory
    download_target = os.path.join(work_dir, "downloaded_file.txt")
    download_res = await sys_op.fs().download_file(source_path=upload_target, local_path=download_target)
    assert download_res.code == StatusCode.SUCCESS.code

    # Verify downloaded content
    read_res = await sys_op.fs().read_file(download_target)
    assert read_res.code == StatusCode.SUCCESS.code
    assert read_res.data.content == test_content

    # Test 2: Streaming upload and download
    stream_upload_target = "stream_uploaded.txt"
    chunks = []
    async for chunk in sys_op.fs().upload_file_stream(local_path=absolute_test_file, target_path=stream_upload_target):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append(chunk)
    assert len(chunks) > 0

    # Use work_dir for stream download target
    stream_download_target = os.path.join(work_dir, "stream_downloaded.txt")
    download_chunks = []
    async for chunk in sys_op.fs().download_file_stream(source_path=stream_upload_target,
                                                        local_path=stream_download_target):
        assert chunk.code == StatusCode.SUCCESS.code
        download_chunks.append(chunk)
    assert len(download_chunks) > 0

    # Verify streamed download content
    # Read from the downloaded local file directly
    with open(stream_download_target, 'r') as f:
        stream_content = f.read()
    assert stream_content == test_content

    # Test 3: Boundary case - empty file
    empty_file = "empty.txt"
    await sys_op.fs().write_file(empty_file, "", prepend_newline=False)
    absolute_empty_file = os.path.join(work_dir, empty_file)

    empty_upload_target = "empty_uploaded.txt"
    empty_upload_res = await sys_op.fs().upload_file(local_path=absolute_empty_file, target_path=empty_upload_target)
    assert empty_upload_res.code == StatusCode.SUCCESS.code

    # Use work_dir for empty file download target
    empty_download_target = os.path.join(work_dir, "empty_downloaded.txt")
    empty_download_res = await sys_op.fs().download_file(source_path=empty_upload_target,
                                                         local_path=empty_download_target)
    assert empty_download_res.code == StatusCode.SUCCESS.code

    # Read from the downloaded local file directly
    with open(empty_download_target, 'r') as f:
        empty_content = f.read()
    assert empty_content == ""

    # Test 4: Test chunk_size with 0 and -1 (no limit - read entire file)
    # Create a test file
    large_file = "large_upload_test.txt"
    large_content = "x" * (1024 * 1024)  # 1MB file
    await sys_op.fs().write_file(large_file, large_content, prepend_newline=False)
    absolute_large_file = os.path.join(work_dir, large_file)

    # Test upload with chunk_size=0 (no limit)
    upload_target_0 = "uploaded_large_0.txt"
    upload_res_0 = await sys_op.fs().upload_file(local_path=absolute_large_file, target_path=upload_target_0,
                                                 chunk_size=0)
    assert upload_res_0.code == StatusCode.SUCCESS.code

    # Test upload with chunk_size=-1 (no limit)
    upload_target_neg1 = "uploaded_large_neg1.txt"
    upload_res_neg1 = await sys_op.fs().upload_file(local_path=absolute_large_file, target_path=upload_target_neg1,
                                                    chunk_size=-1)
    assert upload_res_neg1.code == StatusCode.SUCCESS.code

    # Test download with chunk_size=0 (no limit)
    download_target_0 = os.path.join(work_dir, "downloaded_large_0.txt")
    download_res_0 = await sys_op.fs().download_file(source_path=upload_target_0, local_path=download_target_0,
                                                     chunk_size=0)
    assert download_res_0.code == StatusCode.SUCCESS.code

    # Test download with chunk_size=-1 (no limit)
    download_target_neg1 = os.path.join(work_dir, "downloaded_large_neg1.txt")
    download_res_neg1 = await sys_op.fs().download_file(source_path=upload_target_neg1, local_path=download_target_neg1,
                                                        chunk_size=-1)
    assert download_res_neg1.code == StatusCode.SUCCESS.code

    # Verify downloaded content
    with open(download_target_0, 'r') as f:
        downloaded_content_0 = f.read()
    assert downloaded_content_0 == large_content

    with open(download_target_neg1, 'r') as f:
        downloaded_content_neg1 = f.read()
    assert downloaded_content_neg1 == large_content


@pytest.mark.asyncio
async def test_fs_list_operations(sys_op, work_dir):
    """Test list_files and list_directories operations."""
    # Create test directory structure
    os.makedirs(os.path.join(work_dir, "dir1"), exist_ok=True)
    os.makedirs(os.path.join(work_dir, "dir1", "subdir1"), exist_ok=True)
    os.makedirs(os.path.join(work_dir, "dir2"), exist_ok=True)

    # Create test files
    await sys_op.fs().write_file("file1.txt", "Content 1", prepend_newline=False)
    await sys_op.fs().write_file("dir1/file2.txt", "Content 2", prepend_newline=False)
    await sys_op.fs().write_file("dir1/subdir1/file3.txt", "Content 3", prepend_newline=False)
    await sys_op.fs().write_file("dir2/file4.txt", "Content 4", prepend_newline=False)

    # Test 1: list_files - normal mode
    list_res = await sys_op.fs().list_files(".")
    assert list_res.code == StatusCode.SUCCESS.code
    assert len(list_res.data.list_items) >= 1  # Should find at least file1.txt

    # Test 2: list_files - recursive
    recursive_res = await sys_op.fs().list_files(".", recursive=True)
    assert recursive_res.code == StatusCode.SUCCESS.code
    assert len(recursive_res.data.list_items) >= 4  # Should find all files

    # Test 3: list_files - with file types filter
    txt_files_res = await sys_op.fs().list_files(".", recursive=True, file_types=[".txt"])
    assert txt_files_res.code == StatusCode.SUCCESS.code
    assert len(txt_files_res.data.list_items) >= 4  # Should find all txt files

    # Test 4: list_directories - normal mode
    dirs_res = await sys_op.fs().list_directories(".")
    assert dirs_res.code == StatusCode.SUCCESS.code
    assert len(dirs_res.data.list_items) >= 2  # Should find dir1 and dir2

    # Test 5: list_directories - recursive
    recursive_dirs_res = await sys_op.fs().list_directories(".", recursive=True)
    assert recursive_dirs_res.code == StatusCode.SUCCESS.code
    assert len(recursive_dirs_res.data.list_items) >= 3  # Should find all directories

    # Test 6: Boundary case - empty directory
    empty_dir = "empty_dir"
    os.makedirs(os.path.join(work_dir, empty_dir), exist_ok=True)

    empty_list_res = await sys_op.fs().list_files(empty_dir)
    assert empty_list_res.code == StatusCode.SUCCESS.code
    assert len(empty_list_res.data.list_items) == 0

    empty_dirs_res = await sys_op.fs().list_directories(empty_dir)
    assert empty_dirs_res.code == StatusCode.SUCCESS.code
    assert len(empty_dirs_res.data.list_items) == 0


@pytest.mark.asyncio
async def test_fs_search_operations(sys_op, work_dir):
    """Test search_files operation with various patterns."""
    # Create test files
    await sys_op.fs().write_file("test1.txt", "Content 1", prepend_newline=False)
    await sys_op.fs().write_file("test2.txt", "Content 2", prepend_newline=False)
    await sys_op.fs().write_file("data1.csv", "CSV content", prepend_newline=False)
    await sys_op.fs().write_file("data2.csv", "More CSV", prepend_newline=False)

    # Create subdirectory with files
    os.makedirs(os.path.join(work_dir, "subdir"), exist_ok=True)
    await sys_op.fs().write_file("subdir/test3.txt", "Content 3", prepend_newline=False)

    # Test 1: Search for all txt files
    txt_search_res = await sys_op.fs().search_files(".", "*.txt")
    assert txt_search_res.code == StatusCode.SUCCESS.code
    assert len(txt_search_res.data.matching_files) >= 3  # Should find test1.txt, test2.txt, subdir/test3.txt

    # Test 2: Search for csv files
    csv_search_res = await sys_op.fs().search_files(".", "*.csv")
    assert csv_search_res.code == StatusCode.SUCCESS.code
    assert len(csv_search_res.data.matching_files) >= 2  # Should find data1.csv, data2.csv

    # Test 3: Search with exclude patterns
    exclude_search_res = await sys_op.fs().search_files(".", "*", exclude_patterns=["*.csv"])
    assert exclude_search_res.code == StatusCode.SUCCESS.code
    # Should find txt files but not csv files
    csv_files = [f for f in exclude_search_res.data.matching_files if f.name.endswith(".csv")]
    assert len(csv_files) == 0

    # Test 4: Boundary case - no matching files
    no_match_res = await sys_op.fs().search_files(".", "*.xyz")
    assert no_match_res.code == StatusCode.SUCCESS.code
    assert len(no_match_res.data.matching_files) == 0


@pytest.mark.asyncio
async def test_fs_write_file_append_text(sys_op, work_dir):
    """Test write_file with append=True for text mode."""
    append_file = "test_append_text.txt"

    await sys_op.fs().write_file(path=append_file, content="Line 1", prepend_newline=False, append=False)
    res = await sys_op.fs().read_file(path=append_file)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "Line 1"

    await sys_op.fs().write_file(path=append_file, content="Line 2", prepend_newline=False, append=True)
    res = await sys_op.fs().read_file(path=append_file)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "Line 1Line 2"

    await sys_op.fs().write_file(path=append_file, content="\nLine 3", prepend_newline=False, append=True)
    res = await sys_op.fs().read_file(path=append_file)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "Line 1Line 2\nLine 3"


@pytest.mark.asyncio
async def test_fs_write_file_append_binary(sys_op, work_dir):
    """Test write_file with append=True for binary mode."""
    append_bin_file = "test_append_binary.bin"

    await sys_op.fs().write_file(path=append_bin_file, content=b"\x00\x01", mode="bytes", append=False)
    res = await sys_op.fs().read_file(path=append_bin_file, mode="bytes")
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == b"\x00\x01"

    await sys_op.fs().write_file(path=append_bin_file, content=b"\x02\x03", mode="bytes", append=True)
    res = await sys_op.fs().read_file(path=append_bin_file, mode="bytes")
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == b"\x00\x01\x02\x03"

    await sys_op.fs().write_file(path=append_bin_file, content=b"\x04\x05", mode="bytes", append=True)
    res = await sys_op.fs().read_file(path=append_bin_file, mode="bytes")
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == b"\x00\x01\x02\x03\x04\x05"


@pytest.mark.asyncio
async def test_fs_write_file_append_new_file(sys_op, work_dir):
    """Test write_file with append=True on a non-existent file."""
    new_file = "test_append_new_file.txt"

    res = await sys_op.fs().write_file(path=new_file, content="First content", prepend_newline=False, append=True)
    assert res.code == StatusCode.SUCCESS.code

    res = await sys_op.fs().read_file(path=new_file)
    assert res.code == StatusCode.SUCCESS.code
    assert res.data.content == "First content"


@pytest.mark.asyncio
async def test_concurrent_read_file(sys_op, work_dir):
    """Test concurrent file reading (verify data consistency)"""
    # Define test file path and content
    test_file_path = "test_concurrent_read.txt"
    test_content = "line1\nline2\nline3\nline4\nline5"

    # Prepare test file with fixed content
    await sys_op.fs().write_file(
        path=str(test_file_path),
        content=test_content,
        mode="text",
        append=False,
        prepend_newline=False,
        create_if_not_exist=True
    )

    # Define single read task for concurrency
    async def read_task():
        result = await sys_op.fs().read_file(path=str(test_file_path), mode="text")
        assert result.code == StatusCode.SUCCESS.code
        assert result.data.content == test_content
        return result

    # Create 5 concurrent read tasks
    tasks = [read_task() for _ in range(5)]
    # Execute all read tasks concurrently
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_same_path_reuses_process_shared_lock(work_dir):
    """Equivalent paths share one coordinator and one singleton lock object."""
    file_path = Path(work_dir) / "shared_lock_target.txt"

    async with FsOperation._file_lock(file_path, "read", timeout=1.0):
        first = ReadWriteLockManager.get_lock(file_path)
        second = ReadWriteLockManager.get_lock(file_path.parent / "." / file_path.name)

        assert first is second
        assert first.file_lock is second.file_lock


def test_read_lock_supports_sqlite_without_schema_alias(work_dir, monkeypatch):
    """Read locking falls back to sqlite_master on SQLite versions before 3.33."""
    lock_file = Path(work_dir) / "legacy_sqlite_lock.db"

    def legacy_configure(self, mode, _timeout, **kwargs):
        # super() is monkeypatched to mimic filelock's real behaviour: the
        # BEGIN succeeds on the real connection, then the sqlite_schema probe
        # fails on pre-3.33. The fallback must then run the sqlite_master probe.
        assert mode == "read"
        self.__dict__["_con"].execute("BEGIN TRANSACTION;").close()
        raise sqlite3.OperationalError("no such table: sqlite_schema")

    monkeypatch.setattr(ReadWriteLock, "_configure_and_begin", legacy_configure)
    lock = _ManagedReadWriteLock(lock_file, is_singleton=False)
    try:
        lock.acquire_read(timeout=0, blocking=False)
        lock.release()
    finally:
        lock.close()


class _FakeLockConnection:
    """Fake connection injected into the lock for branch testing.

    ``execute`` returns self so the fallback's ``execute(...).close()``
    chaining works; branch tests assert exactly which SQL the fallback ran.
    """

    def __init__(self) -> None:
        self.executed_sql: list[str] = []
        self.closed = False

    def execute(self, sql: str):
        self.executed_sql.append(sql)
        return self

    def close(self) -> None:
        self.closed = True


def _make_compat_lock(work_dir, file_name):
    """Create a _ManagedReadWriteLock with a fake _con in its __dict__."""
    lock_file = Path(work_dir) / file_name
    lock = _ManagedReadWriteLock(lock_file, is_singleton=False)
    lock.__dict__["_con"] = _FakeLockConnection()
    return lock, lock.__dict__["_con"]


def test_compat_inner_lock_is_subclass_on_real_path(work_dir):
    """A _ManagedAsyncReadWriteLock instance holds a compat inner lock, while the
    filelock module global stays untouched (the fix is instance-level, not a
    process-wide rewrite)."""
    lock_file = Path(work_dir) / "real_path.db"
    adapter = _ManagedAsyncReadWriteLock(lock_file, is_singleton=False)
    try:
        assert type(adapter.__dict__["_lock"]) is _ManagedReadWriteLock
        assert _filelock_async_rw.ReadWriteLock is ReadWriteLock
    finally:
        adapter.__dict__["_lock"].close()


def test_compat_fallback_on_schema_error(work_dir, monkeypatch):
    """read + missing sqlite_schema -> fallback executes sqlite_master probe."""
    lock, fake_con = _make_compat_lock(work_dir, "fallback.db")

    def fake_super(self, mode, timeout, **kwargs):
        if mode == "read":
            raise sqlite3.OperationalError("no such table: sqlite_schema")

    monkeypatch.setattr(ReadWriteLock, "_configure_and_begin", fake_super)
    try:
        lock._configure_and_begin("read", 0, blocking=False, operation=(os.getpid(), time.perf_counter()))
        assert "SELECT name FROM sqlite_master LIMIT 1;" in fake_con.executed_sql
        assert fake_con.closed is True
    finally:
        lock.__dict__["_con"] = None


def test_compat_passthrough_when_schema_ok(work_dir, monkeypatch):
    """super() succeeds -> no fallback probe runs."""
    lock, fake_con = _make_compat_lock(work_dir, "passthrough.db")

    def fake_super(self, mode, timeout, **kwargs):
        pass

    monkeypatch.setattr(ReadWriteLock, "_configure_and_begin", fake_super)
    try:
        lock._configure_and_begin("read", 0, blocking=False, operation=(os.getpid(), time.perf_counter()))
        assert all("sqlite_master" not in s for s in fake_con.executed_sql)
    finally:
        lock.__dict__["_con"] = None


def test_compat_rejects_write_mode(work_dir, monkeypatch):
    """write-mode sqlite_schema error -> re-raised, no fallback."""
    lock, fake_con = _make_compat_lock(work_dir, "write.db")

    def fake_super(self, mode, timeout, **kwargs):
        raise sqlite3.OperationalError("no such table: sqlite_schema")

    monkeypatch.setattr(ReadWriteLock, "_configure_and_begin", fake_super)
    try:
        with pytest.raises(sqlite3.OperationalError, match="sqlite_schema"):
            lock._configure_and_begin("write", 0, blocking=False, operation=(os.getpid(), time.perf_counter()))
        assert all("sqlite_master" not in s for s in fake_con.executed_sql)
    finally:
        lock.__dict__["_con"] = None


def test_compat_reraises_unrelated_errors(work_dir, monkeypatch):
    """non-schema OperationalError -> re-raised, no fallback."""
    lock, fake_con = _make_compat_lock(work_dir, "unrelated.db")

    def fake_super(self, mode, timeout, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ReadWriteLock, "_configure_and_begin", fake_super)
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            lock._configure_and_begin("read", 0, blocking=False, operation=(os.getpid(), time.perf_counter()))
        assert all("sqlite_master" not in s for s in fake_con.executed_sql)
    finally:
        lock.__dict__["_con"] = None


def test_compat_module_import_has_no_global_side_effect():
    """Importing/reloading the module must NOT rewrite filelock's module-global
    ReadWriteLock: the compat subclass is applied per-instance, not process-wide."""
    repo_root = Path(__file__).resolve().parents[5]
    code = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "import openjiuwen.core.sys_operation.local._async_read_write_lock as mod\n"
        "import filelock, filelock._async_read_write as farr\n"
        "base = filelock.ReadWriteLock\n"
        "importlib.reload(mod)\n"
        "assert farr.ReadWriteLock is base, 'module import rewrote the filelock global'\n"
        "print('no_global_side_effect')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "no_global_side_effect" in result.stdout


def _age_file(path: Path, seconds: float) -> None:
    """Backdate a file's mtime by *seconds* so the orphan scan can see it."""
    aged = time.time() - seconds
    os.utime(path, (aged, aged))


def test_orphan_scan_only_picks_untracked_databases_past_the_orphan_ttl(rw_lock_dir):
    """Age selects candidates, and the bar is the orphan TTL -- not the idle one.

    ``_idle_ttl`` measures how long *this* process leaves its own lock unused.
    A database another process still holds for reads keeps its mtime frozen, so
    reusing that bar here would queue live locks for deletion.
    """
    stale = rw_lock_dir / "stale.db"
    recent = rw_lock_dir / "recent.db"
    tracked = rw_lock_dir / "tracked.db"
    unrelated = rw_lock_dir / "notes.txt"
    for path in (stale, recent, tracked, unrelated):
        path.write_bytes(b"")
    _age_file(stale, ReadWriteLockManager._orphan_ttl + 60)
    _age_file(tracked, ReadWriteLockManager._orphan_ttl + 60)
    _age_file(recent, ReadWriteLockManager._idle_ttl + 60)

    candidates, scanned = ReadWriteLockManager._collect_orphan_candidates(frozenset({tracked}))

    assert candidates == [stale]
    assert scanned == 4


def test_orphan_scan_stops_once_the_batch_is_full(rw_lock_dir, monkeypatch):
    """A backlog costs a bounded number of syscalls per tick, not one per file."""
    monkeypatch.setattr(ReadWriteLockManager, "_orphan_sweep_batch", 2)
    for index in range(5):
        orphan = rw_lock_dir / f"orphan{index}.db"
        orphan.write_bytes(b"")
        _age_file(orphan, ReadWriteLockManager._orphan_ttl + 60)

    candidates, scanned = ReadWriteLockManager._collect_orphan_candidates(frozenset())

    assert len(candidates) == 2
    assert scanned == 2


@pytest.mark.asyncio
async def test_orphan_sweep_queues_stale_databases_for_deletion(rw_lock_dir):
    """A database left by a dead process gets queued; a fresh one does not."""
    orphan = rw_lock_dir / "orphan.db"
    live = rw_lock_dir / "live.db"
    orphan.write_bytes(b"")
    live.write_bytes(b"")
    _age_file(orphan, ReadWriteLockManager._orphan_ttl + 60)

    await ReadWriteLockManager._sweep_orphan_databases()

    assert orphan in ReadWriteLockManager._idle_deadlines
    assert live not in ReadWriteLockManager._idle_deadlines


@pytest.mark.asyncio
async def test_last_local_lease_closes_process_shared_lock(work_dir):
    """The last local lease detaches and closes the process-shared lock."""
    file_path = Path(work_dir) / "recreated_lock_target.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        lock = ReadWriteLockManager.get_lock(file_path)

    assert lock._closed
    assert lock_file not in ReadWriteLockManager._locks

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        replacement = ReadWriteLockManager.get_lock(file_path)
        assert replacement is not lock


@pytest.mark.asyncio
async def test_process_shared_lock_allows_readers_then_writer(work_dir):
    """Local readers share the singleton while a writer waits for all readers."""
    file_path = Path(work_dir) / "reader_writer_target.txt"
    readers_entered = 0
    both_readers_entered = asyncio.Event()
    release_readers = asyncio.Event()
    writer_entered = asyncio.Event()

    async def reader():
        nonlocal readers_entered
        async with FsOperation._file_lock(file_path, "read", timeout=1.0):
            readers_entered += 1
            if readers_entered == 2:
                both_readers_entered.set()
            await release_readers.wait()

    async def writer():
        async with FsOperation._file_lock(file_path, "write", timeout=1.0):
            writer_entered.set()

    reader_tasks = [asyncio.create_task(reader()) for _ in range(2)]
    await asyncio.wait_for(both_readers_entered.wait(), timeout=1.0)
    writer_task = asyncio.create_task(writer())
    await asyncio.sleep(0.05)
    assert not writer_entered.is_set()

    release_readers.set()
    await asyncio.gather(*reader_tasks, writer_task)
    assert writer_entered.is_set()


@pytest.mark.asyncio
async def test_timed_out_writer_does_not_block_later_readers(work_dir):
    """A timed-out writer waiter must be removed from the RW lock queue."""
    file_path = Path(work_dir) / "test_cancelled_writer_lock.txt"

    async def wait_for_writer():
        async with FsOperation._file_lock(file_path, "write", timeout=0.05):
            pytest.fail("Writer unexpectedly acquired a lock held by a reader")

    async def acquire_reader():
        async with FsOperation._file_lock(file_path, "read", timeout=0.5):
            return True

    async with FsOperation._file_lock(file_path, "read", timeout=1.0):
        writer_task = asyncio.create_task(wait_for_writer())
        with pytest.raises(FileLockTimeout):
            await writer_task

        reader_task = asyncio.create_task(acquire_reader())
        assert await asyncio.wait_for(reader_task, timeout=0.5)


@pytest.mark.asyncio
async def test_cancelled_lock_waiter_is_released_after_acquiring(work_dir):
    """Cancellation must not leak a lock acquired later by the executor thread."""
    file_path = Path(work_dir) / "test_cancelled_lock_waiter.txt"

    async def wait_for_reader():
        async with FsOperation._file_lock(file_path, "read", timeout=1.0):
            pytest.fail("Cancelled reader unexpectedly entered the protected section")

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        waiter = asyncio.create_task(wait_for_reader())
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

    async with FsOperation._file_lock(file_path, "write", timeout=0.5):
        pass


@pytest.mark.asyncio
async def test_file_lock_blocks_another_process(work_dir):
    """The SQLite-backed lock must coordinate with a separate process."""
    file_path = Path(work_dir) / "test_cross_process_lock.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)
    child_code = """
import sys
from filelock import ReadWriteLock, Timeout

lock = ReadWriteLock(sys.argv[1], is_singleton=False)
try:
    lock.acquire_read(timeout=0.1)
except Timeout:
    print("timeout")
else:
    lock.release()
    print("acquired")
finally:
    lock.close()
"""

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", child_code, str(lock_file)],
            check=True,
            capture_output=True,
            text=True,
        )

    assert result.stdout.strip() == "timeout"


@pytest.mark.asyncio
async def test_idle_lock_cleanup_deletes_database(work_dir, monkeypatch):
    """Idle cleanup deletes a closed database after acquiring it exclusively."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 0.0)
    file_path = Path(work_dir) / "idle_lock_target.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        lock = ReadWriteLockManager.get_lock(file_path)

    assert lock_file.exists()
    assert lock_file not in ReadWriteLockManager._locks
    assert lock._closed

    await ReadWriteLockManager.cleanup_expired_locks()

    assert not lock_file.exists()


@pytest.mark.asyncio
async def test_idle_lock_cleanup_closes_probe_before_deleting_database(rw_lock_dir, monkeypatch):
    """Windows-compatible cleanup closes the SQLite probe before unlinking its database."""
    lock_file = rw_lock_dir / "closed_probe_before_delete.db"
    lock_file.touch()
    probe_closed = False
    original_close = HybridAsyncReadWriteLock.close
    original_unlink = Path.unlink

    async def tracked_close(lock):
        nonlocal probe_closed
        await original_close(lock)
        probe_closed = True

    def checked_unlink(path, *args, **kwargs):
        assert probe_closed
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(HybridAsyncReadWriteLock, "close", tracked_close)
    monkeypatch.setattr(Path, "unlink", checked_unlink)

    assert await ReadWriteLockManager._try_delete_database(lock_file)
    assert not lock_file.exists()


@pytest.mark.asyncio
async def test_due_lock_databases_are_processed_in_deadline_order(rw_lock_dir, monkeypatch):
    """Due databases are considered from the oldest heap deadline to the newest."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 0.0)
    newest = rw_lock_dir / "newest.db"
    oldest = rw_lock_dir / "oldest.db"
    middle = rw_lock_dir / "middle.db"
    processed = []

    for lock_file in (newest, oldest, middle):
        lock_file.touch()

    async def record_delete(_cls, lock_file):
        processed.append(lock_file)
        lock_file.unlink()
        return True

    monkeypatch.setattr(ReadWriteLockManager, "_try_delete_database", classmethod(record_delete))
    now = asyncio.get_running_loop().time()
    ReadWriteLockManager._schedule_idle_lock(newest, now - 1.0)
    ReadWriteLockManager._schedule_idle_lock(oldest, now - 3.0)
    ReadWriteLockManager._schedule_idle_lock(middle, now - 2.0)

    await ReadWriteLockManager.cleanup_expired_locks()

    assert processed == [oldest, middle, newest]


@pytest.mark.asyncio
async def test_repeated_lock_use_keeps_one_cleanup_entry_per_database(work_dir, monkeypatch):
    """Repeated leases do not grow the cleanup heap for the same database."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 60.0)
    file_path = Path(work_dir) / "repeated_cleanup_target.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)

    for _ in range(32):
        async with FsOperation._file_lock(file_path, "write", timeout=1.0):
            pass

    assert ReadWriteLockManager._idle_deadlines.keys() == {lock_file}
    assert len(ReadWriteLockManager._idle_heap) == 1


@pytest.mark.asyncio
async def test_due_cleanup_rechecks_latest_database_mtime(work_dir, monkeypatch):
    """A due heap entry is postponed when another process refreshed its mtime."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 60.0)
    file_path = Path(work_dir) / "refreshed_cleanup_target.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        pass

    ReadWriteLockManager._idle_heap[0] = (asyncio.get_running_loop().time() - 1.0, lock_file)
    ReadWriteLockManager._idle_deadlines[lock_file] = ReadWriteLockManager._idle_heap[0][0]
    await ReadWriteLockManager.cleanup_expired_locks()

    assert lock_file.exists()
    assert ReadWriteLockManager._idle_deadlines[lock_file] > asyncio.get_running_loop().time()


@pytest.mark.asyncio
async def test_idle_lock_cleanup_evicts_multiple_cached_locks(work_dir, monkeypatch):
    """Last leases close all resources before cleanup removes their databases."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 0.0)
    locks = []
    lock_files = []

    for index in range(32):
        file_path = Path(work_dir) / f"idle_lock_target_{index}.txt"
        lock_files.append(ReadWriteLockManager.get_lock_file(file_path))
        async with FsOperation._file_lock(file_path, "write", timeout=1.0):
            locks.append(ReadWriteLockManager.get_lock(file_path))

    assert not ReadWriteLockManager._locks
    assert all(lock._closed for lock in locks)

    await ReadWriteLockManager.cleanup_expired_locks()

    assert all(not lock_file.exists() for lock_file in lock_files)


@pytest.mark.asyncio
async def test_cleanup_skips_active_local_lock(work_dir, monkeypatch):
    """Cleanup leaves a database in place while a local business lease is active."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 0.0)
    file_path = Path(work_dir) / "active_cleanup_target.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)

    async with FsOperation._file_lock(file_path, "read", timeout=1.0):
        await ReadWriteLockManager.cleanup_expired_locks()
        assert lock_file.exists()

    await ReadWriteLockManager.cleanup_expired_locks()
    assert not lock_file.exists()


@pytest.mark.asyncio
async def test_cleanup_skips_other_process_reader(work_dir, monkeypatch):
    """Cleanup cannot delete a database while another process holds its read lock."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 0.0)
    file_path = Path(work_dir) / "cross_process_cleanup_target.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)
    child_code = """
import sys
from openjiuwen.core.sys_operation.local._async_read_write_lock import _ManagedReadWriteLock

lock = _ManagedReadWriteLock(sys.argv[1], is_singleton=False)
lock.acquire_read()
print("acquired", flush=True)
sys.stdin.readline()
lock.release()
lock.close()
"""

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        pass

    process = await asyncio.to_thread(
        subprocess.Popen,
        [sys.executable, "-c", child_code, str(lock_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        while (line := await asyncio.to_thread(process.stdout.readline)) != "acquired\n":
            if not line:
                pytest.fail(f"Reader subprocess exited before acquiring the lock, returncode={process.poll()}")
        await ReadWriteLockManager.cleanup_expired_locks()
        assert lock_file.exists()

        assert process.stdin is not None
        process.stdin.write("release\n")
        process.stdin.flush()
        assert await asyncio.to_thread(process.wait, 1.0) == 0

        await ReadWriteLockManager.cleanup_expired_locks()
        assert not lock_file.exists()
    finally:
        if process.stdin is not None:
            process.stdin.close()
        if process.poll() is None:
            process.kill()
            await asyncio.to_thread(process.wait, 1.0)


@pytest.mark.asyncio
async def test_stopping_cleanup_processes_final_due_locks(work_dir, monkeypatch):
    """Stopping the cleanup task processes final due heap entries."""
    monkeypatch.setattr(ReadWriteLockManager, "_idle_ttl", 0.0)
    file_path = Path(work_dir) / "final_cleanup_lock_target.txt"
    lock_file = ReadWriteLockManager.get_lock_file(file_path)

    async with FsOperation._file_lock(file_path, "write", timeout=1.0):
        pass

    assert lock_file.exists()
    await ReadWriteLockManager.stop()

    assert not lock_file.exists()


@pytest.mark.asyncio
async def test_concurrent_write_file(sys_op, work_dir):
    """Test concurrent file writing (verify that the locking mechanism prevents data overwriting)"""
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=6))
    # Define test file path and write parameters
    file_path = "test_concurrent_write.txt"
    write_count = 10
    per_write_content = "test_concurrent_write\n"

    # Define single write task for concurrency
    async def write_task():
        write_result = await sys_op.fs().write_file(
            path=file_path,
            content=per_write_content,
            mode="text",
            append=True,
            prepend_newline=False,
            create_if_not_exist=True
        )
        assert write_result.code == StatusCode.SUCCESS.code
        return write_result

    # Create multiple concurrent write tasks
    tasks = [write_task() for _ in range(write_count)]
    # Execute all write tasks concurrently
    await asyncio.gather(*tasks)

    # Verify final file content integrity
    result = await sys_op.fs().read_file(path=file_path, mode="text")
    assert result.code == StatusCode.SUCCESS.code
    assert len(result.data.content.strip().split("\n")) == write_count
    assert result.data.content == per_write_content * write_count


@pytest.mark.asyncio
async def test_conditional_write_rejects_stale_or_missing_content_without_modifying_file(sys_op, work_dir):
    file_path = "conditional_update.txt"
    original = b"observed bytes"
    await sys_op.fs().write_file(file_path, original, mode="bytes", prepend_newline=False)
    expected_hash = hashlib.sha256(original).hexdigest()

    result = await sys_op.fs().write_file(
        file_path,
        b"new bytes",
        mode="bytes",
        prepend_newline=False,
        options={"expected_content_sha256": "0" * 64},
    )

    conflict_code = getattr(StatusCode, "SYS_OPERATION_FILE_VERSION_CONFLICT", None)
    assert conflict_code is not None, "filesystem version conflict needs a stable status code"
    assert result.code == conflict_code.code
    assert (Path(work_dir) / file_path).read_bytes() == original

    (Path(work_dir) / file_path).unlink()
    deleted_target = await sys_op.fs().write_file(
        file_path,
        b"must not recreate",
        mode="bytes",
        prepend_newline=False,
        options={"expected_content_sha256": expected_hash},
    )
    assert deleted_target.code == conflict_code.code
    assert not (Path(work_dir) / file_path).exists()


@pytest.mark.asyncio
async def test_create_if_absent_distinguishes_empty_file_from_missing_file(sys_op, work_dir):
    file_path = "create_if_absent.txt"
    create_options = {"create_if_absent": True}

    created = await sys_op.fs().write_file(
        file_path, b"winner", mode="bytes", prepend_newline=False, options=create_options
    )
    assert created.code == StatusCode.SUCCESS.code
    assert (Path(work_dir) / file_path).read_bytes() == b"winner"

    existing = await sys_op.fs().write_file(
        file_path, b"loser", mode="bytes", prepend_newline=False, options=create_options
    )
    conflict_code = getattr(StatusCode, "SYS_OPERATION_FILE_VERSION_CONFLICT", None)
    assert conflict_code is not None, "filesystem version conflict needs a stable status code"
    assert existing.code == conflict_code.code
    assert (Path(work_dir) / file_path).read_bytes() == b"winner"

    empty_path = "existing_empty_file.txt"
    (Path(work_dir) / empty_path).write_bytes(b"")
    empty_target = await sys_op.fs().write_file(
        empty_path, b"not empty now", mode="bytes", prepend_newline=False, options=create_options
    )
    assert empty_target.code == conflict_code.code
    assert (Path(work_dir) / empty_path).read_bytes() == b""


@pytest.mark.asyncio
async def test_competing_create_if_absent_writes_do_not_overwrite_winner(sys_op, work_dir):
    file_path = "competing_create.txt"
    options = {"create_if_absent": True}

    first, second = await asyncio.gather(
        sys_op.fs().write_file(file_path, b"first", mode="bytes", prepend_newline=False, options=options),
        sys_op.fs().write_file(file_path, b"second", mode="bytes", prepend_newline=False, options=options),
    )

    conflict_code = getattr(StatusCode, "SYS_OPERATION_FILE_VERSION_CONFLICT", None)
    assert conflict_code is not None, "filesystem version conflict needs a stable status code"
    assert sorted((first.code, second.code)) == sorted((StatusCode.SUCCESS.code, conflict_code.code))
    winner = b"first" if first.code == StatusCode.SUCCESS.code else b"second"
    assert (Path(work_dir) / file_path).read_bytes() == winner


@pytest.mark.asyncio
async def test_local_filesystem_advertises_conditional_write_support(sys_op):
    assert sys_op.fs().supports_conditional_write is True


@pytest.mark.asyncio
async def test_concurrent_read_write_mixed(sys_op, work_dir):
    """Test mixed concurrent read/write (verify lock mechanism ensures data correctness)"""
    # Define test file path and task counts
    file_path = "test_concurrent_read_write.txt"
    write_task_count = 8
    read_task_count = 5
    write_content_template = "write_task_{}"

    # Initialize empty test file
    init_result = await sys_op.fs().write_file(
        path=str(file_path),
        content="",
        mode="text",
        append=False,
        prepend_newline=False,
        append_newline=False,
        create_if_not_exist=True,
        permissions="644"
    )
    assert init_result.code == StatusCode.SUCCESS.code, "Failed to initialize empty file"

    # Define concurrent write task with unique content
    async def write_task(task_id: int):
        content = write_content_template.format(task_id)
        result = await sys_op.fs().write_file(
            path=str(file_path),
            content=content,
            mode="text",
            append=True,
            prepend_newline=False,
            append_newline=True,
            create_if_not_exist=True,
            options={"lock_timeout": 30.0}
        )
        assert result.code == StatusCode.SUCCESS.code, f"Write task {task_id} failed"
        return task_id

    # Define concurrent read task with random delay
    async def read_task(task_id: int):
        # Random delay to simulate real concurrent scheduling
        await asyncio.sleep(random.uniform(0, 0.01))
        result = await sys_op.fs().read_file(
            path=str(file_path),
            mode="text",
            encoding="utf-8",
            options={"lock_timeout": 30.0}
        )
        assert result.code == StatusCode.SUCCESS.code, f"Read task {task_id} failed"

        # Validate read content is not corrupted
        lines = [line.strip() for line in result.data.content.split("\n") if line.strip()]
        for line in lines:
            assert line.startswith("write_task_"), f"Read task {task_id} got corrupted data: {line}"
        return len(lines)

    # Create read and write tasks
    write_tasks = [write_task(i) for i in range(write_task_count)]
    read_tasks = [read_task(i) for i in range(read_task_count)]
    mixed_tasks = write_tasks + read_tasks

    # Run mixed concurrent tasks
    await asyncio.gather(*mixed_tasks)

    # Final validation of complete file content
    final_read_result = await sys_op.fs().read_file(
        path=str(file_path),
        mode="text",
        encoding="utf-8"
    )
    assert final_read_result.code == StatusCode.SUCCESS.code, "Failed to read final content"

    # Verify no data loss after concurrent operations
    final_lines = [line.strip() for line in final_read_result.data.content.split("\n") if line.strip()]
    assert len(final_lines) == write_task_count, \
        f"Mixed read/write lost data: expected {write_task_count} lines, got {len(final_lines)} lines"

    # Ensure all write task records are complete
    written_task_ids = [int(line.replace("write_task_", "")) for line in final_lines]
    assert set(written_task_ids) == set(range(write_task_count)), \
        "Some write task content is missing in mixed read/write scenario"


@pytest.mark.asyncio
async def test_concurrent_upload_file(sys_op, work_dir):
    """Test concurrent file upload (verify lock and data integrity)"""
    # Prepare source file
    src_file = os.path.join(work_dir, "upload_source.txt")
    target_file = os.path.join(work_dir, "upload_target.txt")
    upload_content = "concurrent_upload_test_content"

    # Create source file
    await sys_op.fs().write_file(
        path=src_file,
        content=upload_content,
        mode="text",
        append=False,
        prepend_newline=False,
        create_if_not_exist=True
    )

    async def upload_task(task_id: int):
        """Single concurrent upload task"""
        result = await sys_op.fs().upload_file(
            local_path=src_file,
            target_path=target_file,
            overwrite=True,
            create_parent_dirs=True,
            preserve_permissions=True,
            options={"lock_timeout": 30.0}
        )
        assert result.code == StatusCode.SUCCESS.code, f"Upload task {task_id} failed"
        return result

    # Run 8 concurrent uploads
    upload_tasks = [upload_task(i) for i in range(8)]
    await asyncio.gather(*upload_tasks)

    # Verify final target content is correct
    final_result = await sys_op.fs().read_file(path=target_file, mode="text")
    assert final_result.data.content == upload_content, "Concurrent upload data corrupted"


@pytest.mark.asyncio
async def test_concurrent_download_file(sys_op, work_dir):
    """Test concurrent file download (verify data consistency)"""
    # Prepare source file
    src_file = os.path.join(work_dir, "download_source.txt")
    target_file = os.path.join(work_dir, "download_target.txt")
    download_content = "concurrent_download_test_content"

    # Create source file
    await sys_op.fs().write_file(
        path=src_file,
        content=download_content,
        mode="text",
        append=False,
        prepend_newline=False,
        create_if_not_exist=True
    )

    async def download_task(task_id: int):
        """Single concurrent download task"""
        result = await sys_op.fs().download_file(
            source_path=src_file,
            local_path=target_file,
            overwrite=True,
            create_parent_dirs=True,
            preserve_permissions=True,
            options={"lock_timeout": 30.0}
        )
        assert result.code == StatusCode.SUCCESS.code, f"Download task {task_id} failed"

        # Verify content not corrupted
        check = await sys_op.fs().read_file(path=target_file, mode="text")
        assert check.data.content == download_content, "Downloaded content corrupted"
        return result

    # Run 8 concurrent downloads
    download_tasks = [download_task(i) for i in range(8)]
    await asyncio.gather(*download_tasks)


@pytest.mark.asyncio
async def test_concurrent_upload_download_mixed(sys_op, work_dir):
    """Test mixed concurrent upload & download (verify lock ensures data safety)"""
    # Prepare files
    src_file = os.path.join(work_dir, "mixed_src.txt")
    dst_file = os.path.join(work_dir, "mixed_dst.txt")
    base_content = "initial_content"

    # Write initial source
    await sys_op.fs().write_file(
        path=src_file,
        content=base_content,
        mode="text",
        append=False,
        prepend_newline=False,
        create_if_not_exist=True
    )

    async def upload_task(task_id: int):
        """Upload task: overwrite source with new unique content"""
        new_content = f"upload_task_{task_id}"
        # Update source first
        await sys_op.fs().write_file(
            path=src_file,
            content=new_content,
            mode="text",
            append=False,
            prepend_newline=False
        )
        # Upload to destination
        result = await sys_op.fs().upload_file(
            local_path=src_file,
            target_path=dst_file,
            overwrite=True,
            options={"lock_timeout": 30.0}
        )
        assert result.code == StatusCode.SUCCESS.code, f"Upload task {task_id} failed"
        return task_id

    async def download_task(task_id: int):
        """Download task: read and validate content not broken"""
        await asyncio.sleep(random.uniform(0, 0.01))
        result = await sys_op.fs().download_file(
            source_path=src_file,
            local_path=dst_file,
            overwrite=True,
            options={"lock_timeout": 30.0}
        )
        assert result.code == StatusCode.SUCCESS.code, f"Download task {task_id} failed"

        # Ensure content is valid format (no corruption)
        check = await sys_op.fs().read_file(path=dst_file, mode="text")
        content = check.data.content.strip()
        assert content == "" or content.startswith("upload_task_") or content == base_content, \
            f"Download task {task_id} got invalid data: {content}"
        return result

    # Create mixed tasks
    upload_tasks = [upload_task(i) for i in range(6)]
    download_tasks = [download_task(i) for i in range(4)]
    mixed_tasks = upload_tasks + download_tasks

    await asyncio.gather(*mixed_tasks)

    # Final check: target file exists and content valid
    final_check = await sys_op.fs().read_file(path=dst_file, mode="text")
    final_content = final_check.data.content.strip()
    assert final_content != "", "Final content empty after mixed upload/download"
    assert final_content.startswith("upload_task_") or final_content == base_content, \
        "Final content corrupted after mixed concurrency"


@pytest.mark.asyncio
async def test_fs_read_auto_encoding_gbk_text(sys_op, work_dir):
    """encoding='auto' decodes GBK/ANSI text without changing the default."""
    file_path = os.path.join(work_dir, "gbk_auto.csv")
    expected = "id,客户名称,授信金额\n1,中国工商银行,1000\n"
    with open(file_path, "wb") as file:
        file.write(expected.encode("gbk"))

    result = await sys_op.fs().read_file(path=file_path, encoding="auto")
    assert result.code == StatusCode.SUCCESS.code
    assert result.data.content == expected

    selected = await sys_op.fs().read_file(
        path=file_path, encoding="auto", line_range=(2, 2)
    )
    assert selected.code == StatusCode.SUCCESS.code
    assert "中国工商银行" in selected.data.content
    assert "客户名称" not in selected.data.content

    head = await sys_op.fs().read_file(path=file_path, encoding="auto", head=1)
    assert head.code == StatusCode.SUCCESS.code
    assert "客户名称" in head.data.content
    assert "中国工商银行" not in head.data.content

    tail = await sys_op.fs().read_file(path=file_path, encoding="auto", tail=1)
    assert tail.code == StatusCode.SUCCESS.code
    assert "中国工商银行" in tail.data.content
    assert "客户名称" not in tail.data.content

    chunks = []
    async for chunk in sys_op.fs().read_file_stream(path=file_path, encoding="auto"):
        assert chunk.code == StatusCode.SUCCESS.code
        chunks.append(chunk.data.chunk_content)
    assert "".join(chunks) == expected


@pytest.mark.asyncio
async def test_fs_read_auto_encoding_big5_text(sys_op, work_dir):
    """encoding='auto' distinguishes Big5 from the wider GB18030 byte space."""
    file_path = os.path.join(work_dir, "big5_auto.csv")
    expected = "id,客戶名稱,授信金額\n1,中國工商銀行,1000\n"
    with open(file_path, "wb") as file:
        file.write(expected.encode("big5"))

    result = await sys_op.fs().read_file(path=file_path, encoding="auto")
    assert result.code == StatusCode.SUCCESS.code
    assert result.data.content == expected


@pytest.mark.asyncio
async def test_fs_read_auto_encoding_utf8_bom(sys_op, work_dir):
    """encoding='auto' strips a UTF-8 BOM and leaves UTF-8 content unchanged."""
    import codecs

    file_path = os.path.join(work_dir, "utf8_bom_auto.txt")
    expected = "第一行\n第二行\n"
    with open(file_path, "wb") as file:
        file.write(codecs.BOM_UTF8 + expected.encode("utf-8"))

    result = await sys_op.fs().read_file(path=file_path, encoding="auto")
    assert result.code == StatusCode.SUCCESS.code
    assert result.data.content == expected


@pytest.mark.asyncio
async def test_fs_read_default_encoding_stays_utf8(sys_op, work_dir):
    """The existing UTF-8 default is preserved for callers that do not opt in."""
    file_path = os.path.join(work_dir, "gbk_default.csv")
    with open(file_path, "wb") as file:
        file.write("中文内容".encode("gbk"))

    result = await sys_op.fs().read_file(path=file_path)
    assert result.code != StatusCode.SUCCESS.code
    assert "utf-8" in result.message.lower()


class _LineOnlyFile:
    """Async file double that supports line iteration but not a full read."""

    def __init__(self, lines):
        self._lines = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._lines)
        except StopIteration:
            raise StopAsyncIteration from None

    async def read(self, *args, **kwargs):
        raise AssertionError("a line-oriented read must not call read()")


class _OpenContext:
    def __init__(self, lines):
        self._file = _LineOnlyFile(lines)

    async def __aenter__(self):
        return self._file

    async def __aexit__(self, *exc_info):
        return False


def _open_line_double(lines):
    """open() double for the text-mode head reader; mode must stay line-oriented."""

    def _open(*args, **kwargs):
        assert kwargs.get("mode") == "r", f"head must open text mode (got {kwargs.get('mode')!r})"
        return _OpenContext(lines)

    return _open


def _open_binary_double(file_factory):
    """open() double for the chunked line_range scanner; mode must stay binary.

    ``file_factory`` builds a fresh file double per open, so each read starts
    from the beginning of the file.
    """

    def _open(*args, **kwargs):
        assert kwargs.get("mode") == "rb", f"scanner must open binary mode (got {kwargs.get('mode')!r})"
        return _BinaryOpenContext(file_factory())

    return _open


class _ChunkedBinaryFile:
    """Binary file double that only serves bounded ``read(size)`` chunks.

    ``read`` rejects unbounded requests and records every call, so a test can
    assert the number of reads is proportional to chunks, not to lines.
    """

    def __init__(self, data, max_chunk):
        self._data = data
        self._offset = 0
        self._max_chunk = max_chunk
        self.read_calls = 0

    async def read(self, size=-1):
        self.read_calls += 1
        if size is None or int(size) <= 0 or int(size) > self._max_chunk:
            raise AssertionError(f"the scanner must read bounded chunks (size={size!r})")
        chunk = self._data[self._offset : self._offset + int(size)]
        self._offset += len(chunk)
        return chunk


class _BinaryOpenContext:
    def __init__(self, file_double):
        self._file = file_double

    async def __aenter__(self):
        return self._file

    async def __aexit__(self, *exc_info):
        return False


@pytest.mark.asyncio
async def test_head_streams_instead_of_loading_the_file(monkeypatch):
    """A small head read must not materialize the whole file.

    ``_read_head`` used to ``read()`` the entire file and then slice it. On a
    large log this makes ``read_file(head=10)`` allocate the file size only to
    keep ten lines.
    """
    from openjiuwen.core.sys_operation.local import fs_operation as fs_operation_module

    lines = [f"line-{index}\n" for index in range(1, 6)]
    monkeypatch.setattr(
        fs_operation_module.aiofiles,
        "open",
        _open_line_double(lines),
    )

    head = [line async for line in FsOperation._read_head(Path("unused.txt"), 2, "utf-8")]
    assert head == lines[:2]


def _mixed_newline_bytes() -> bytes:
    """A file whose line endings cover every universal-newline case."""
    parts = [
        "line-1\n",
        "line-2\r\n",
        "\n",
        "line-4\r",
        "\r\n",
        "line-6\r\n\r\n",
        "line-8-no-eol",
    ]
    return "".join(parts).encode("utf-8")


@pytest.mark.asyncio
async def test_line_range_matches_text_mode_semantics(monkeypatch):
    """The chunked scanner must reproduce text-mode universal-newline reads.

    Ground truth is ``io.TextIOWrapper`` iteration (the same semantics a
    text-mode ``aiofiles`` open provides): ``\\r\\n``, ``\\r`` and ``\\n`` all
    end a line and are normalized to ``\\n``, the final unterminated segment
    is still a line, and a ``\\r\\n`` must not count as two breaks even when a
    chunk boundary falls between ``\\r`` and ``\\n``.
    """
    import io

    from openjiuwen.core.sys_operation.local import fs_operation as fs_operation_module

    data = _mixed_newline_bytes()
    ground_truth = list(io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))

    tiny_chunk = 4  # forces breaks between "\r" and "\n"
    monkeypatch.setattr(fs_operation_module, "_LINE_RANGE_SCAN_CHUNK_SIZE", tiny_chunk)
    monkeypatch.setattr(
        fs_operation_module.aiofiles,
        "open",
        _open_binary_double(lambda: _ChunkedBinaryFile(data, tiny_chunk)),
    )

    full = [line async for line in FsOperation._read_line_range(Path("unused.txt"), 1, 10**6, "utf-8")]
    assert full == ground_truth

    window = [line async for line in FsOperation._read_line_range(Path("unused.txt"), 3, 6, "utf-8")]
    assert window == ground_truth[2:6]

    beyond = [line async for line in FsOperation._read_line_range(Path("unused.txt"), 50, 60, "utf-8")]
    assert beyond == []


@pytest.mark.asyncio
async def test_line_range_gbk_encoding_matches_text_mode(monkeypatch):
    """The scanner decodes incrementally, so multi-byte encodings stay correct."""
    import io

    from openjiuwen.core.sys_operation.local import fs_operation as fs_operation_module

    text = "授信-1\n客户-2\n授信-3\n"
    data = text.encode("gbk")
    ground_truth = list(io.TextIOWrapper(io.BytesIO(data), encoding="gbk"))

    tiny_chunk = 3  # splits multi-byte GBK characters across chunks
    monkeypatch.setattr(fs_operation_module, "_LINE_RANGE_SCAN_CHUNK_SIZE", tiny_chunk)
    monkeypatch.setattr(
        fs_operation_module.aiofiles,
        "open",
        _open_binary_double(lambda: _ChunkedBinaryFile(data, tiny_chunk)),
    )

    selected = [line async for line in FsOperation._read_line_range(Path("unused.txt"), 2, 3, "gbk")]
    assert selected == ground_truth[1:3]


@pytest.mark.asyncio
async def test_line_range_large_start_reads_chunks_not_lines(monkeypatch):
    """Skipping to a large ``start`` costs chunk reads, not one read per line.

    The per-line implementation ran one executor round trip per skipped line;
    on a million-line skip that was minutes of cross-thread wakeups. The
    scanner must instead bound the read count by the chunk size.
    """
    from openjiuwen.core.sys_operation.local import fs_operation as fs_operation_module

    data = (b"x" * 63 + b"\n") * 20000
    chunk = 65536
    monkeypatch.setattr(fs_operation_module, "_LINE_RANGE_SCAN_CHUNK_SIZE", chunk)
    file_double = _ChunkedBinaryFile(data, chunk)
    monkeypatch.setattr(
        fs_operation_module.aiofiles,
        "open",
        _open_binary_double(lambda: file_double),
    )

    selected = [line async for line in FsOperation._read_line_range(Path("unused.txt"), 19995, 20000, "utf-8")]
    assert len(selected) == 6
    assert all(line == "x" * 63 + "\n" for line in selected)

    max_reads = -(-len(data) // chunk) + 1  # ceil division, plus the EOF probe
    assert file_double.read_calls <= max_reads


@pytest.mark.asyncio
async def test_line_range_invalid_encoding_raises_like_text_mode(monkeypatch):
    """A decoding error surfaces from the generator, as in text mode."""
    from openjiuwen.core.sys_operation.local import fs_operation as fs_operation_module

    data = "第一行\n".encode("utf-8") + b"\xff\xfe-broken\n"
    chunk = 64
    monkeypatch.setattr(fs_operation_module, "_LINE_RANGE_SCAN_CHUNK_SIZE", chunk)
    monkeypatch.setattr(
        fs_operation_module.aiofiles,
        "open",
        _open_binary_double(lambda: _ChunkedBinaryFile(data, chunk)),
    )

    with pytest.raises(UnicodeDecodeError):
        async for _ in FsOperation._read_line_range(Path("unused.txt"), 1, 10**6, "utf-8"):
            pass
