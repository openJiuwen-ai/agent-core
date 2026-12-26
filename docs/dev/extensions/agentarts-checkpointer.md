# AgentArts Memory Checkpointer（`agentarts-memory`）

`agentarts-memory` 是一个把会话状态存储到 AgentArts Memory 远端的
checkpointer。沙箱或进程销毁后，仅凭原始 `session_id` 和凭据即可完整恢复
会话。存储域、diff / step 轨道、snapshot 重放全部复用 `jsonl`
checkpointer 的既有语义，只替换持久层。

## 快速开始

```python
import openjiuwen.extensions.checkpointer.agentarts  # 注册 provider

from openjiuwen.core.session.checkpointer.checkpointer import CheckpointerFactory, CheckpointerConfig

checkpointer = await CheckpointerFactory.create(CheckpointerConfig(
    type="agentarts-memory",
    conf={
        "base_url": "https://memory.cn-southwest-2.huaweicloud-agentarts.com",
        "space_id": "<your-space-id>",
        "api_key": "<dataplane-api-key>",
        # 可选：extract_enabled（记忆提取开关，默认 false）、part_limit（默认 10）、
        # max_segment_bytes / max_segment_events / timeout_seconds / idle_timeout_seconds
    },
))
```

## 恢复语义

- 远端 Session ID 等于原始 `session_id`，不做派生；session_id 超过 64
  字符时报错。agent 侧可直接用原始 id 精确过滤召回当前会话的记忆；
- 一帧一行（`hmsg-<seq>`），`prev_seq` 条件追加 + 幂等键重试确认；
- 每行 parts 由有序标准投影（0..N）和完整原生帧 data 分片组成。恢复只
  走 data 段 + CRC32；投影只服务记忆提取，单向，不影响恢复正确性；
- 格式标识为 `openjiuwen/v1`，只读写 `standard` 布局。遇到其他布局时，恢复会明确报错。

## 环境变量（jiuwenswarm 接线）

| 变量 | 作用 |
|---|---|
| `CHECKPOINT_TYPE=agentarts-memory` | 启用 |
| `AGENTARTS_MEMORY_DATA_ENDPOINT` | 数据面地址（HTTPS origin） |
| `AGENTARTS_MEMORY_SPACE_ID` | Space ID |
| `HUAWEICLOUD_SDK_MEMORY_API_KEY` | Bearer 凭据（SDK 原生名，非空优先） |
| `AGENTARTS_MEMORY_API_KEY` | 凭据回退（SDK 名未设或为空时使用） |
| `AGENTARTS_CHECKPOINTER_EXTRACT_ENABLED` | 记忆提取开关 true/false/1/0 |

完整编码映射、投影基线、预算与降级、回执核对等精确规则见
[CODEC.md](../../../openjiuwen/extensions/checkpointer/agentarts/CODEC.md)。

## 与记忆 provider 的配合（避免双上报）

开启 `extract_enabled` 后，会话日志流承担对话上报。此时若同时部署
`AgentArtsMemoryProvider`，应以 `sync_turn_enabled=False` 构造：
`sync_turn` 变为 no-op，同一份对话只上传一次；检索和 save 工具面不受
影响：

```python
from openjiuwen.core.memory.external.agentarts_memory_provider import AgentArtsMemoryProvider

provider = AgentArtsMemoryProvider(api_key=..., space_id=..., sync_turn_enabled=False)
```
