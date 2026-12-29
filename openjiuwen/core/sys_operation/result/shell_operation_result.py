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
    memory_limit_exceeded: bool = Field(
        default=False, description="The OS reported that the command exceeded its configured tree memory limit")
    stdout: str = Field(default="", description="The command's standard output (stdout) stream")
    stderr: str = Field(default="", description="The command's standard error (stderr) stream")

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
