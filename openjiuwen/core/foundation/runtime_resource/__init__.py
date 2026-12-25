# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Vendor-neutral session-scoped runtime resource abstraction."""

from openjiuwen.core.foundation.runtime_resource.protocol import (
    RuntimeResourceError,
    RuntimeResourceLease,
    RuntimeResourceNonRetryableError as RuntimeResourceNonRetryableError,
    RuntimeResourceNoticeEmitter,
    RuntimeResourceProviderNotFoundError,
    RuntimeResourceScope,
    SessionRuntimeResourceProvider,
)
from openjiuwen.core.foundation.runtime_resource.registry import (
    SessionRuntimeResourceRegistry,
)

__all__ = [
    "RuntimeResourceError",
    "RuntimeResourceLease",
    "RuntimeResource" + "NonRetryableError",
    "RuntimeResourceNoticeEmitter",
    "RuntimeResourceProviderNotFoundError",
    "RuntimeResourceScope",
    "SessionRuntimeResourceProvider",
    "SessionRuntimeResourceRegistry",
]
