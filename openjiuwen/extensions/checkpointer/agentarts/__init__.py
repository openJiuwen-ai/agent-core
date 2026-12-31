# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentArts remote session-state checkpointer (``type="agentarts-memory"``).

Importing this package registers :class:`AgentArtsCheckpointerProvider` with
the ``CheckpointerFactory``. Unlike the built-in ``jsonl`` / ``persistence``
providers, this provider is not auto-imported by ``CheckpointerFactory.create``;
integrators (e.g. jiuwenswarm) must explicitly
``import openjiuwen.extensions.checkpointer.agentarts``.

Encoding rules and the test inventory live in ``CODEC.md`` in this directory.
"""

from openjiuwen.extensions.checkpointer.agentarts.checkpointer import (
    AgentArtsCheckpointer,
    AgentArtsCheckpointerOptions,
    AgentArtsCheckpointerProvider,
)
from openjiuwen.extensions.checkpointer.agentarts.client import (
    AgentArtsApiError,
    AgentArtsConflictError,
    AgentArtsMemoryClient,
    AgentArtsNotFoundError,
)
from openjiuwen.extensions.checkpointer.agentarts.engine import (
    AgentArtsEngineError,
    AgentArtsFrameTooLargeError,
    AgentArtsSessionEngine,
)
from openjiuwen.extensions.checkpointer.agentarts.message_codec import (
    FORMAT,
    decode_frame,
    encode_frame,
    idempotency_key,
    message_id,
    remote_session_id,
)

__all__ = [
    "FORMAT",
    "AgentArtsApiError",
    "AgentArtsCheckpointer",
    "AgentArtsCheckpointerOptions",
    "AgentArtsCheckpointerProvider",
    "AgentArtsConflictError",
    "AgentArtsEngineError",
    "AgentArtsFrameTooLargeError",
    "AgentArtsMemoryClient",
    "AgentArtsNotFoundError",
    "AgentArtsSessionEngine",
    "decode_frame",
    "encode_frame",
    "idempotency_key",
    "message_id",
    "remote_session_id",
]
