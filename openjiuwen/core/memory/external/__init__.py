# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""External memory provider subsystem."""

from openjiuwen.core.memory.external.agentarts_memory_provider import AgentArtsMemoryProvider
from openjiuwen.core.memory.external.lakebase_memory_provider import LakeBaseMemoryProvider
from openjiuwen.core.memory.external.mem0_provider import Mem0MemoryProvider
from openjiuwen.core.memory.external.office_ace_memory_cloud_provider import OfficeAceMemoryCloudProvider
from openjiuwen.core.memory.external.office_ace_memory_pc_provider import OfficeAceMemoryPcProvider
from openjiuwen.core.memory.external.openjiuwen_memory_provider import OpenJiuwenMemoryProvider
from openjiuwen.core.memory.external.openviking_memory_provider import OpenVikingMemoryProvider
from openjiuwen.core.memory.external.provider import MemoryProvider
from openjiuwen.core.memory.external.recorder import NoopRecorder
from openjiuwen.core.memory.external.recorder import NoopSpanHandle
from openjiuwen.core.memory.external.recorder import Recorder
from openjiuwen.core.memory.external.recorder import SpanHandle

try:
    from openjiuwen.core.memory.external.jiuwen_memory_provider import JiuwenMemoryProvider
except ModuleNotFoundError as exc:
    if exc.name != "jiuwen_memory":
        raise
    JiuwenMemoryProvider = None

__all__ = [
    "MemoryProvider",
    "Recorder",
    "SpanHandle",
    "NoopRecorder",
    "NoopSpanHandle",
    "AgentArtsMemoryProvider",
    "OfficeAceMemoryCloudProvider",
    "OfficeAceMemoryPcProvider",
    "OpenJiuwenMemoryProvider",
    "OpenVikingMemoryProvider",
    "LakeBaseMemoryProvider",
    "Mem0MemoryProvider",
]

if JiuwenMemoryProvider is not None:
    __all__.append("JiuwenMemoryProvider")
