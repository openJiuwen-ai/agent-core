# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

import uuid
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

from openjiuwen.core.session.checkpointer.checkpointer import CheckpointerConfig


class MessageQueueType(str, Enum):
    PULSAR = "pulsar"
    FAKE = "fake"


class PulsarConfig(BaseModel):
    url: Optional[str] = None
    max_workers: int = 8

    def __repr__(self) -> str:
        from openjiuwen.core.common.utils.url_utils import redact_url_password

        url = redact_url_password(self.url) if self.url else None
        return f"PulsarConfig(url={url!r}, max_workers={self.max_workers})"

    def __str__(self) -> str:
        from openjiuwen.core.common.utils.url_utils import redact_url_password

        url = redact_url_password(self.url) if self.url else None
        return f"url={url!r} max_workers={self.max_workers}"


class MessageQueueConfig(BaseModel):
    """Message Queue Configuration"""

    type: str = MessageQueueType.PULSAR
    pulsar_config: Optional[PulsarConfig] = None
    wire_version: Literal[1, 2] = Field(
        default=1, description="Writer format; enable v2 only after upgrading receivers",
    )
    legacy_key_encoding: Literal["literal", "escaped"] = Field(
        default="literal", description="Explicit key format for unversioned reads and v1 writes",
    )


class DistributedConfig(BaseModel):
    """Distributed Configuration"""

    request_timeout: float = 30.0
    max_request_concurrency: int = 10000
    message_queue_config: MessageQueueConfig = Field(default_factory=MessageQueueConfig)
    agent_topic_template: str = "openjiuwen.single_agent.{agent_id}.{version}"
    reply_topic_template: str = "openjiuwen.reply.runner.{instance_id}"

    def get_agent_topic_template(self, env_prefix: str = "") -> str:
        """Get single_agent topic template with environment prefix"""
        if env_prefix:
            return f"{env_prefix}.{self.agent_topic_template}"
        return self.agent_topic_template

    def get_reply_topic_template(self, env_prefix: str = "") -> str:
        """Get reply topic template with environment prefix"""
        if env_prefix:
            return f"{env_prefix}.{self.reply_topic_template}"
        return self.reply_topic_template


class RunnerConfig(BaseModel):
    """Runner Global Configuration"""

    distributed_mode: bool = False
    distributed_config: Optional[DistributedConfig] = Field(default_factory=DistributedConfig)
    env_prefix: str = ""
    instance_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    checkpointer_config: Optional[CheckpointerConfig] = None
    enable_session_controller: bool = False
    enable_a2a: bool = False

    @model_validator(mode="after")
    def _check_a2a_needs_distributed(self):
        """A2A server is created inside AgentAdapter, which only exists in distributed mode."""
        if self.enable_a2a and not self.distributed_mode:
            raise ValueError("enable_a2a requires distributed_mode=True; A2A server only starts in distributed mode")
        return self

    def agent_topic_template(self) -> str:
        """Get single_agent topic template with environment prefix"""
        if self.distributed_config is None:
            return ""
        return self.distributed_config.get_agent_topic_template(self.env_prefix)

    def reply_topic_template(self) -> str:
        """Get reply topic template with environment prefix"""
        if self.distributed_config is None:
            return ""
        return self.distributed_config.get_reply_topic_template(self.env_prefix)


DEFAULT_RUNNER_CONFIG = RunnerConfig(
    distributed_mode=False,
    distributed_config=DistributedConfig(
        request_timeout=30.0,
        message_queue_config=MessageQueueConfig(
            type=MessageQueueType.FAKE,
        ),
    ),
)

_global_config: Optional[RunnerConfig] = None


def set_runner_config(cfg: RunnerConfig):
    global _global_config
    _global_config = cfg


def get_runner_config() -> RunnerConfig:
    global _global_config
    if _global_config is None:
        _global_config = DEFAULT_RUNNER_CONFIG.model_copy(deep=True)
    return _global_config
