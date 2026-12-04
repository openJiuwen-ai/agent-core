# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""JSONL session event log checkpointer (``type="jsonl"``).

Importing this package registers ``JsonlCheckpointerProvider`` with
``CheckpointerFactory`` (``CheckpointerFactory.create`` imports it on demand).
"""

from openjiuwen.core.session.checkpointer.jsonl.checkpointer import (
    JsonlCheckpointer,
    JsonlCheckpointerOptions,
    JsonlCheckpointerProvider,
    JsonlGraphStore,
)
from openjiuwen.core.session.checkpointer.jsonl.codec import (
    JsonlEnvelope,
    build_envelope,
    compute_crc,
    decode_line,
    encode_line,
)
from openjiuwen.core.session.checkpointer.jsonl.engine import (
    DEFAULT_FSYNC,
    DEFAULT_MAX_SEGMENT_BYTES,
    DEFAULT_MAX_SEGMENT_EVENTS,
    RecoverResult,
    SessionEngineBrokenError,
    SingleSessionJsonlEngine,
    SnapshotRequiredError,
)
from openjiuwen.core.session.checkpointer.jsonl.lock import (
    SessionFileLock,
    SessionLockConflictError,
)
from openjiuwen.core.session.checkpointer.jsonl.path_security import (
    SessionFilePaths,
    resolve_session_files,
    validate_session_id,
)
from openjiuwen.core.session.checkpointer.jsonl.serde import (
    JsonlSerdeError,
    from_json_safe,
    to_json_safe,
)

__all__ = [
    "DEFAULT_FSYNC",
    "DEFAULT_MAX_SEGMENT_BYTES",
    "DEFAULT_MAX_SEGMENT_EVENTS",
    "JsonlCheckpointer",
    "JsonlCheckpointerOptions",
    "JsonlCheckpointerProvider",
    "JsonlEnvelope",
    "JsonlGraphStore",
    "JsonlSerdeError",
    "RecoverResult",
    "SessionEngineBrokenError",
    "SessionFileLock",
    "SessionFilePaths",
    "SessionLockConflictError",
    "SingleSessionJsonlEngine",
    "SnapshotRequiredError",
    "build_envelope",
    "compute_crc",
    "decode_line",
    "encode_line",
    "from_json_safe",
    "resolve_session_files",
    "to_json_safe",
    "validate_session_id",
]
