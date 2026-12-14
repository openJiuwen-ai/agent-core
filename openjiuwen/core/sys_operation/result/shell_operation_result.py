# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from typing import Optional, Literal, Dict, Any

from pydantic import BaseModel, Field, ConfigDict

from openjiuwen.core.sys_operation.result import BaseResult


class ExecuteCmdData(BaseModel):
    """Data structure for execute cmd"""

    command: str = Field(..., description="Original shell command executed")
    cwd: str = Field(default=".", description="Current working directory")
    exit_code: Optional[int] = Field(default=None, description="Command exit code")
    timed_out: bool = Field(default=False, description="The launched command timed out; its effects are unknown")
    stdout: str = Field(default="", description="The command's standard output (stdout) stream")
    stderr: str = Field(default="", description="The command's standard error (stderr) stream")
    task_id: Optional[str] = Field(default=None, description="Task identifier for a detached command")
    pid: Optional[int] = Field(default=None, description="Process ID of a detached command")
    stdout_path: Optional[str] = Field(default=None, description="File path capturing stdout")
    stderr_path: Optional[str] = Field(default=None, description="File path capturing stderr")
    detached: bool = Field(default=False, description="True when the command continues in the background")
    detach_reason: Optional[Literal["timeout", "shell_exited"]] = Field(
        default=None,
        description="Why a detached command continues in the background",
    )
    shell_exit_code: Optional[int] = Field(
        default=None,
        description="Exit code of the foreground shell when it exited but left detached descendants",
    )

    model_config = ConfigDict(arbitrary_types_allowed=True)


class ExecuteCmdChunkData(BaseModel):
    """Data structure for chunked execute cmd"""

    text: str = Field(default="", description="Raw content of the output chunk")
    type: Optional[Literal["stdout", "stderr"]] = Field(default=None, description="Type of the output chunk")
    chunk_index: int = Field(..., description="Index of current chunk (starting from 0)")
    exit_code: Optional[int] = Field(default=None, description="Command exit code")
    metadata: Optional[Dict[str, Any]] = Field(default=None, description="Data for command")

    model_config = ConfigDict(arbitrary_types_allowed=True)


class ExecuteCmdBackgroundData(BaseModel):
    """Data structure for background execute cmd"""

    command: str = Field(..., description="Original shell command executed")
    cwd: str = Field(default=".", description="Current working directory")
    ownership_receipt: str | None = Field(default=None, exclude=True, repr=False)
    pid: Optional[int] = Field(default=None, description="Process ID of the background process")
    task_id: Optional[str] = Field(default=None, description="Task identifier for the background process")
    stdout_path: Optional[str] = Field(default=None, description="File path capturing stdout")
    stderr_path: Optional[str] = Field(default=None, description="File path capturing stderr")

    model_config = ConfigDict(arbitrary_types_allowed=True)


class ExecuteCmdResult(BaseResult[ExecuteCmdData]):
    """ExecuteCmdResult"""
    pass


class ExecuteCmdStreamResult(BaseResult[ExecuteCmdChunkData]):
    """ExecuteCmdStreamResult"""
    pass


class ExecuteCmdBackgroundResult(BaseResult[ExecuteCmdBackgroundData]):
    """ExecuteCmdBackgroundResult"""
    pass
