# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import codecs
import os
import tempfile
from datetime import (
    datetime,
    timezone,
)
from enum import Enum
from typing import (
    AsyncGenerator,
    Dict,
    Optional,
    Union,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
)

from openjiuwen.core.common.logging import sys_operation_logger, LogEventType
from openjiuwen.core.sys_operation.shell_process_registry import terminate_shell_process


class StreamEventType(str, Enum):
    """Enumeration of stream event types for async process output monitoring."""
    STDOUT = "stdout"
    STDERR = "stderr"
    EXIT = "exit"
    ERROR = "error"


class StreamEvent(BaseModel):
    """Data model for async process stream events."""
    type: StreamEventType = Field(
        ...,
        description="Type of the stream event, must be one of StreamEventType values"
    )
    data: Union[str, int] = Field(
        ...,
        description="Event payload data with type dependent on event type: "
                    "stdout/stderr = text output string, exit = integer exit code, "
                    "error = error message string"
    )
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="UTC datetime timestamp when the event was created (auto-generated)"
    )


class InvokeData(BaseModel):
    """Structured return model for one-time async subprocess execution via invoke() method."""
    stdout: str = Field(
        ...,
        description="Complete standard output string captured from the subprocess execution"
    )
    stderr: str = Field(
        ...,
        description="Complete standard error string captured from the subprocess execution"
    )
    exit_code: int = Field(
        ...,
        description="Exit code returned by the subprocess (0 for successful execution, non-zero for errors)"
    )
    exception: Optional[Exception] = Field(
        default=None,
        description="Record exception during subprocess execution"
    )

    model_config = ConfigDict(arbitrary_types_allowed=True)


def _decode_stream_output(data: bytes, fallback_encoding: str) -> str:
    """Decode subprocess output by sniffing the actual byte encoding.

    Shell children emit either UTF-8 (node, git-bash tools, ``python -X utf8``)
    or the ANSI code page — cp936/GBK on Chinese Windows (cmd builtins, legacy
    console programs). Which encoding arrives depends on the grandchild process,
    not the shell, so no single fixed encoding decodes both correctly. Try
    strict UTF-8 first: real GBK text is almost never valid UTF-8, so falling
    back to *fallback_encoding* (the detected locale encoding) is reliable in
    practice. Bytes invalid in both are decoded with ``errors="replace"``.
    """
    if not data:
        return ""
    for encoding in ("utf-8", fallback_encoding):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


class _SniffingIncrementalDecoder:
    """Incremental decoder that sniffs UTF-8 vs the configured fallback encoding.

    Leading bytes are buffered (up to ``_SNIFF_LIMIT``) and probed as strict
    UTF-8. A probe failure that is not a trailing truncated sequence locks the
    stream to the fallback encoding; a buffer that stays valid up to the limit
    locks UTF-8. After locking, decoding is delegated to the chosen incremental
    decoder so multi-byte sequences split across chunks still reassemble.
    """

    _SNIFF_LIMIT = 1024

    def __init__(self, fallback_encoding: str) -> None:
        self._fallback_encoding = fallback_encoding
        self._buffer = bytearray()
        self._locked = None

    def decode(self, data: bytes, final: bool = False) -> str:
        if self._locked is not None:
            return self._locked.decode(data, final=final)
        self._buffer.extend(data)
        # ASCII bytes mean the same in UTF-8 and in ANSI code pages, so the
        # leading ASCII run can be emitted before the encoding is known instead
        # of withholding the whole stream until sniffing finishes.
        ascii_len = 0
        while ascii_len < len(self._buffer) and self._buffer[ascii_len] < 0x80:
            ascii_len += 1
        head = self._buffer[:ascii_len].decode("ascii")
        del self._buffer[:ascii_len]
        try:
            self._buffer.decode("utf-8")
            valid_prefix = True
        except UnicodeDecodeError as exc:
            valid_prefix = exc.reason == "unexpected end of data"
        if not valid_prefix or len(self._buffer) >= self._SNIFF_LIMIT or final:
            chosen = "utf-8" if valid_prefix else self._fallback_encoding
            self._locked = codecs.getincrementaldecoder(chosen)(errors="replace")
            text = head + self._locked.decode(bytes(self._buffer), final=final)
            self._buffer.clear()
            return text
        return head


class AsyncProcessHandler:
    """Handler for monitoring asyncio subprocess output and state."""

    def __init__(self,
                 process: asyncio.subprocess.Process,
                 chunk_size: int = 1024,
                 encoding: str = "utf-8",
                 timeout: int = 300):
        self._process = process
        self._chunk_size = chunk_size
        self._encoding = encoding
        self._overall_timeout = timeout
        self._queue: asyncio.Queue[StreamEvent] = asyncio.Queue()
        self._is_executed = False
        self._background_tasks: set[asyncio.Task[str]] = set()

    def _kill_process_tree(self) -> None:
        """Stop the owned execution, even if its original command already exited."""
        terminate_shell_process(self._process)

    @staticmethod
    def _flush_withheld(stdout_decoder: "_SniffingIncrementalDecoder",
                        stderr_decoder: "_SniffingIncrementalDecoder") -> tuple[str, str]:
        """Decode text withheld during sniffing at end-of-stream (final=True)."""
        return (stdout_decoder.decode(b"", final=True),
                stderr_decoder.decode(b"", final=True))

    async def invoke(self) -> InvokeData:
        """One-time execution to get structured subprocess result by wrapping stream().

        Returns:
            InvokeData - Structured result containing stdout, stderr and exit code

        Raises:
            RuntimeError: If invoke() or stream() has already been executed
            Exception: If any ERROR event is captured from the stream (timeout/reader/loop error)
        """
        if self._is_executed:
            raise RuntimeError(
                "AsyncProcessHandler: invoke() and stream() are mutually exclusive, only one can be executed once")

        self._is_executed = True
        # Drain stdout/stderr continuously into buffers instead of communicate():
        # communicate()'s internally buffered data is lost when its wait_for is
        # cancelled (timeout or user cancel), so output written before the kill
        # would vanish. Reading into our own buffers keeps it recoverable.
        stdout_buf = bytearray()
        stderr_buf = bytearray()

        async def _drain(stream, buf: bytearray) -> None:
            if stream is None:
                return
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)

        readers = [
            asyncio.create_task(_drain(self._process.stdout, stdout_buf)),
            asyncio.create_task(_drain(self._process.stderr, stderr_buf)),
        ]

        def _decode(buf: bytearray) -> str:
            return _decode_stream_output(buf, self._encoding)

        async def _finish_readers(grace: float) -> None:
            try:
                await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), timeout=grace)
            except asyncio.TimeoutError:
                for reader in readers:
                    if not reader.done():
                        reader.cancel()

        try:
            await asyncio.wait_for(self._process.wait(), timeout=self._overall_timeout)
        except asyncio.CancelledError:
            # WARNING: Do NOT swallow CancelledError here.
            # Outer anyio.fail_after relies on CancelledError propagation
            # to correctly convert it to TimeoutError. Swallowing it would
            # break the timeout contract for callers (e.g. AbilityManager).
            sys_operation_logger.warning(
                "Process cancelled by user, killing subprocess tree",
                event_type=LogEventType.SYS_OP_ERROR,
                metadata={"pid": self._process.pid},
            )
            self._kill_process_tree()
            await _finish_readers(5)
            await asyncio.wait_for(self._process.wait(), timeout=5)
            raise
        except asyncio.TimeoutError as ori_ex:
            sys_operation_logger.error("Get process result time out",
                                       event_type=LogEventType.SYS_OP_ERROR,
                                       error_message=f"Process timed out after {self._overall_timeout} seconds",
                                       exception=ori_ex,
                                       metadata={"timeout": self._overall_timeout})
            self._kill_process_tree()
            # Killing closes the pipes; collect whatever was written before the kill.
            await _finish_readers(30)
            # Reap the killed child so it leaves no zombie and reports its exit
            # code: pipe EOF can arrive before the child watcher records the exit.
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5)
            except asyncio.TimeoutError:
                sys_operation_logger.warning(
                    "Killed process did not exit within the reap grace period",
                    event_type=LogEventType.SYS_OP_ERROR,
                    metadata={"pid": self._process.pid},
                )
            return InvokeData(
                stdout=_decode(stdout_buf),
                stderr=_decode(stderr_buf),
                exit_code=self._process.returncode if self._process.returncode is not None else -1,
                exception=ori_ex
            )

        # Normal completion: ensure both drainers have read through to EOF.
        await asyncio.gather(*readers, return_exceptions=True)
        final_exit_code = self._process.returncode if self._process.returncode is not None else -1
        return InvokeData(
            stdout=_decode(stdout_buf),
            stderr=_decode(stderr_buf),
            exit_code=final_exit_code
        )

    async def stream(self) -> AsyncGenerator[StreamEvent, None]:
        """Async generator for emitting process stream events in order.

        Yields:
            StreamEvent: Sequential stream events (STDOUT/STDERR/ERROR/EXIT)
        """
        if self._is_executed:
            raise RuntimeError(
                "AsyncProcessHandler: invoke() and stream() are mutually exclusive, only one can be executed once")

        self._is_executed = True
        # Decoders live in this scope (not inside _reader) so the cancel/timeout
        # paths can flush text withheld during sniffing instead of dropping it.
        stdout_decoder = _SniffingIncrementalDecoder(self._encoding)
        stderr_decoder = _SniffingIncrementalDecoder(self._encoding)
        tasks = [
            asyncio.create_task(self._reader(self._process.stdout, StreamEventType.STDOUT, stdout_decoder)),
            asyncio.create_task(self._reader(self._process.stderr, StreamEventType.STDERR, stderr_decoder))
        ]

        try:
            start_time = asyncio.get_event_loop().time()
            total_num = 0
            while any(not task.done() for task in tasks) or not self._queue.empty():
                if self._overall_timeout > 0:
                    elapsed_time = asyncio.get_event_loop().time() - start_time
                    if elapsed_time >= self._overall_timeout:
                        sys_operation_logger.error("Stream execution time out",
                                                   event_type=LogEventType.SYS_OP_ERROR,
                                                   metadata={"timeout": self._overall_timeout})
                        raise asyncio.TimeoutError
                try:
                    event = await asyncio.wait_for(self._queue.get(), timeout=0.1)
                    yield event
                    self._queue.task_done()
                    total_num += 1
                    sys_operation_logger.debug("Success to get stream queue item",
                                               event_type=LogEventType.SYS_OP_STREAM,
                                               metadata={"total_num": total_num,
                                                         "returncode": self._process.returncode,
                                                         "queue_size": self._queue.qsize()})
                except asyncio.TimeoutError:
                    sys_operation_logger.debug("Get stream queue time out",
                                               event_type=LogEventType.SYS_OP_STREAM,
                                               metadata={"timeout": 0.1})
                    continue
        except GeneratorExit:
            self._kill_process_tree()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.wait_for(self._process.wait(), timeout=5)
            raise
        except asyncio.CancelledError:
            sys_operation_logger.warning(
                "Stream cancelled by user, killing subprocess tree",
                event_type=LogEventType.SYS_OP_ERROR,
                metadata={"pid": self._process.pid},
            )
            self._kill_process_tree()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.wait_for(self._process.wait(), timeout=5)
            tail_out, tail_err = self._flush_withheld(stdout_decoder, stderr_decoder)
            if tail_out:
                yield StreamEvent(type=StreamEventType.STDOUT, data=tail_out)
            if tail_err:
                yield StreamEvent(type=StreamEventType.STDERR, data=tail_err)
            yield StreamEvent(
                type=StreamEventType.ERROR,
                data="Execution cancelled by user"
            )
            return
        except asyncio.TimeoutError:
            self._kill_process_tree()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.wait_for(self._process.wait(), timeout=5)
            tail_out, tail_err = self._flush_withheld(stdout_decoder, stderr_decoder)
            if tail_out:
                yield StreamEvent(type=StreamEventType.STDOUT, data=tail_out)
            if tail_err:
                yield StreamEvent(type=StreamEventType.STDERR, data=tail_err)
            yield StreamEvent(
                type=StreamEventType.ERROR,
                data=f"execution timeout after {self._overall_timeout} seconds"
            )
        except Exception as e:
            self._kill_process_tree()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.wait_for(self._process.wait(), timeout=5)
            sys_operation_logger.error("Stream execution error",
                                       event_type=LogEventType.SYS_OP_ERROR,
                                       exception=e)
            tail_out, tail_err = self._flush_withheld(stdout_decoder, stderr_decoder)
            if tail_out:
                yield StreamEvent(type=StreamEventType.STDOUT, data=tail_out)
            if tail_err:
                yield StreamEvent(type=StreamEventType.STDERR, data=tail_err)
            yield StreamEvent(
                type=StreamEventType.ERROR,
                data=f"stream loop error: {str(e)}"
            )

        # Cancel any unfinished reader tasks to prevent orphaned coroutines
        canceled_num = 0
        for task in tasks:
            if not task.done():
                task.cancel()
                canceled_num += 1

        sys_operation_logger.info(f"Finished canceling reader tasks",
                                  event_type=LogEventType.SYS_OP_STREAM,
                                  metadata={"total_tasks": len(tasks),
                                            "canceled_tasks": canceled_num,
                                            "done_tasks": len(tasks) - canceled_num})
        results = await asyncio.gather(*tasks, return_exceptions=True)
        # Emit ERROR events for any reader task exceptions
        for result in results:
            if isinstance(result, Exception) and not isinstance(result, asyncio.CancelledError):
                yield StreamEvent(
                    type=StreamEventType.ERROR,
                    data=f"reader task error: {str(result)}"
                )

        try:
            await self._queue.join()
            # A command can close both output pipes before it exits. The same
            # execution deadline must also cover this final wait.
            remaining = None
            if self._overall_timeout > 0:
                remaining = max(0, self._overall_timeout - (asyncio.get_event_loop().time() - start_time))
            if self._process.returncode is None:
                await asyncio.wait_for(self._process.wait(), timeout=remaining)
        except asyncio.CancelledError:
            self._kill_process_tree()
            await asyncio.wait_for(self._process.wait(), timeout=5)
            raise
        except Exception as e:
            self._kill_process_tree()
            await asyncio.wait_for(self._process.wait(), timeout=5)
            sys_operation_logger.error("Release process error",
                                       event_type=LogEventType.SYS_OP_ERROR,
                                       exception=e)
            yield StreamEvent(
                type=StreamEventType.ERROR,
                data=f"process wait error: {str(e)}"
            )
            return
        yield StreamEvent(
            type=StreamEventType.EXIT,
            data=self._process.returncode if self._process.returncode is not None else -1
        )

    async def _drain_background_stderr(self, limit: int = 8192) -> str:
        """Drain stderr without allowing retained diagnostics to grow without bound."""
        if self._process.stderr is None:
            return ""

        retained = bytearray()
        truncated = False
        while True:
            chunk = await self._process.stderr.read(self._chunk_size)
            if not chunk:
                break
            remaining = limit - len(retained)
            if remaining > 0:
                retained.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True

        message = _decode_stream_output(retained, self._encoding).strip()
        if truncated:
            message = f"{message}\n[stderr truncated]" if message else "[stderr truncated]"
        return message

    async def background(self, grace: float = 3.0) -> tuple[int, Optional[str]]:
        """Launch process in background and wait briefly for early failure detection.

        Args:
            grace: Seconds to wait before declaring the process successfully started.

        Returns:
            (pid, error): pid is the process ID; error is None if still running after
                          grace period, or an error message if process exited early with
                          non-zero code.

        Raises:
            RuntimeError: If invoke() or stream() has already been executed
        """
        if self._is_executed:
            raise RuntimeError(
                "AsyncProcessHandler: invoke() and stream() are mutually exclusive, only one can be executed once")

        self._is_executed = True
        pid = self._process.pid
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(grace, 0)
        stderr_task = asyncio.create_task(self._drain_background_stderr())
        self._background_tasks.add(stderr_task)
        stderr_task.add_done_callback(self._background_tasks.discard)
        while self._process.returncode is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                # Subprocess exit notification can be queued in the same loop
                # turn that expires grace. Yield once before declaring success.
                await asyncio.sleep(0)
                if self._process.returncode is None:
                    return pid, None  # still running after grace period — success
                break
            await asyncio.sleep(min(0.05, remaining))

        code = self._process.returncode
        if code is None:
            return pid, None
        if code != 0:
            # A descendant may keep the inherited stderr write end open after
            # the direct child exits. Only wait for the grace period's remaining
            # time, while leaving the task alive to keep draining the pipe.
            remaining = max(0, deadline - loop.time())
            done, _ = await asyncio.wait({stderr_task}, timeout=remaining)
            stderr = stderr_task.result() if stderr_task in done else ""
            error = f"process exited early with code {code}"
            if stderr:
                error = f"{error}: {stderr}"
            return pid, error
        return pid, None

    async def _reader(self, stream: asyncio.StreamReader, stream_type: StreamEventType,
                      decoder: "_SniffingIncrementalDecoder"):
        """Background stream reader coroutine for stdout/stderr.

        Args:
            stream: Asyncio StreamReader instance to read from (stdout/stderr)
            stream_type: Corresponding StreamEventType (STDOUT/STDERR) for the stream
        """
        try:
            total_num = 0
            while True:
                chunk = await stream.read(self._chunk_size)
                # Terminate loop when stream has no more data
                if not chunk:
                    # Flush any bytes buffered by the incremental decoder so a
                    # multi-byte sequence split across chunks is not dropped.
                    tail = decoder.decode(b"", final=True)
                    if tail:
                        await self._queue.put(StreamEvent(type=stream_type, data=tail))
                    sys_operation_logger.info("Receive stream eof",
                                              event_type=LogEventType.SYS_OP_STREAM,
                                              metadata={"total_num": total_num,
                                                        "returncode": self._process.returncode,
                                                        "queue_size": self._queue.qsize()})
                    break
                data = decoder.decode(chunk)
                if not data:
                    # All bytes of this chunk belong to a character that is
                    # still incomplete; carry them over to the next chunk.
                    continue
                event = StreamEvent(type=stream_type, data=data)
                await self._queue.put(event)
                total_num += 1
                sys_operation_logger.debug("Success to put stream queue item",
                                           event_type=LogEventType.SYS_OP_STREAM,
                                           metadata={"total_num": total_num,
                                                     "returncode": self._process.returncode,
                                                     "queue_size": self._queue.qsize()})
        except Exception as e:
            sys_operation_logger.error("Stream read error",
                                       event_type=LogEventType.SYS_OP_ERROR,
                                       exception=e,
                                       metadata={"stream_type": stream_type.value,
                                                 "chunk_size": self._chunk_size,
                                                 "encoding": self._encoding})
            await self._queue.put(StreamEvent(
                type=StreamEventType.ERROR,
                data=f"{stream_type.value} reader error: {str(e)}"
            ))


class OperationUtils:
    """Utility class for common subprocess operation helper methods."""

    @staticmethod
    async def create_tmp_file(file_content: str, file_suffix: str) -> str:
        """Asynchronously creates a unique temporary file and writes content to it.

        Args:
            file_content: Content to be written into the temporary file (UTF-8 encoded)
            file_suffix: Suffix of the temporary file, must start with dot (e.g. '.py', '.sh', '.txt')

        Returns:
            str: Absolute and unique path of the created temporary file
        """

        def _sync_create_tmp():
            try:
                with tempfile.NamedTemporaryFile(suffix=file_suffix, delete=False,
                                                 mode='w', encoding='utf-8') as tmp_file:
                    tmp_file.write(file_content)
                    return tmp_file.name
            except Exception as e:
                sys_operation_logger.warning("Failed to create tmp file",
                                             event_type=LogEventType.SYS_OP_ERROR,
                                             exception=e)
                return None

        return await asyncio.to_thread(_sync_create_tmp)

    @staticmethod
    async def delete_tmp_file(file_path: str) -> bool:
        """Asynchronously deletes the specified temporary file (auxiliary method).

        Args:
            file_path: Absolute path of the temporary file to be deleted

        Returns:
            bool: True if the file is deleted successfully, False if deletion fails
        """

        def _sync_delete_tmp():
            if not os.path.exists(file_path) or not os.path.isfile(file_path):
                return False
            try:
                os.remove(file_path)
                return True
            except Exception as e:
                sys_operation_logger.warning("Failed to delete tmp file",
                                             event_type=LogEventType.SYS_OP_ERROR,
                                             exception=e)
                return False

        return await asyncio.to_thread(_sync_delete_tmp)

    @staticmethod
    def prepare_environment(custom_env: dict[str, str | None] | None = None) -> Dict[str, str]:
        """Create a merged environment dictionary for subprocess execution.

        Args:
            custom_env: Optional custom environment variables to add/override

        Returns:
            Merged environment dictionary (OS env + custom env)
        """
        from openjiuwen.core.sys_operation.execution_environment import (
            apply_environment_overlay,
            execution_environment_overlay,
        )

        return apply_environment_overlay(os.environ, execution_environment_overlay(custom_env))

    @staticmethod
    def create_handler(process: asyncio.subprocess.Process,
                       chunk_size: int = 1024,
                       encoding: str = "utf-8",
                       timeout: int = 300) -> AsyncProcessHandler:
        """Factory method to create an AsyncProcessHandler instance.

        Args:
            process: asyncio subprocess process instance to monitor and handle
            chunk_size: Max byte size for each stream read operation (default: 1024)
            encoding: Fallback text encoding for decoding stream binary data to string.
                Output is sniffed as strict UTF-8 first and this encoding is used
                only when the bytes are not valid UTF-8 (default: utf-8)
            timeout: Overall timeout duration (in seconds) for the entire stream processing loop,
                prevents infinite blocking of the handler (default: 300)

        Returns:
            Initialized AsyncProcessHandler instance
        """
        return AsyncProcessHandler(process, chunk_size, encoding, timeout)
