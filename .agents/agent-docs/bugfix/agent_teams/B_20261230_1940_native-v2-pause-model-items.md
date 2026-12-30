---
id: B_20261230_1940_native-v2-pause-model-items
title: native_v2 暂停时关闭模型流 item 并保留已用 ID
type: B
author: AlbertYulius
author_email: albert.yulius.ramahalim@huawei.com
modules:
- agent-teams
- harness
files:
- openjiuwen/agent_teams/harness/protocol_adapter.py
- openjiuwen/harness_providers/native/model_stream.py
- tests/unit_tests/agent_teams/harness/test_protocol_adapter.py
designs:
- D-20261127-1102-responses-native-support
---

# native_v2 暂停时关闭模型流 item 并保留已用 ID

## 现象与根因

宿主声明 `MODEL_STREAM_OBSERVATION` 后，在函数调用参数只到达一半时暂停，NativeHarness 会取消模型任务。
此时流可能没有收尾帧，原适配器直接发布 `PAUSED`。热恢复时，同一 provider ID 的参数增量会匹配到上次
未关闭的 item。冷恢复时，旧 item 在暂停边界缺少 `COMPLETED`，新 item 还能拿到同一信封 ID。

## 修复与契约

按 [Responses 设计](../../designs/active/D_20261127_1102_responses-native-support/design.md) 的流中断约定和
[S_18](../../specs/agent_teams/S_18_harness-interaction-contract.md) 的同一 Turn 恢复语义，
适配器收到 FIFO 中的暂停标记后先发送缓存的参数增量并关闭所有打开的模型 item，再进入 `PAUSED` 并导出快照。
快照的 `output_state` 只需为模型流保存已占用的 ID。恢复时重新预留这些 ID，避免重放中断事件或拼接旧参数。
旧版快照缺少该字段时按空列表读取，无法还原旧快照未记录的 ID。

## 回归验证

在 Linux、Python 3.12 下运行 `test_protocol_adapter.py` 中的
`test_pause_closes_model_item_before_retry_with_same_provider_id`，使用真实 supervisor、模拟模型和 JSON 快照。
修复前两条路径均失败。修复后，`fc_1` 在暂停前发出剩余参数并以 `interrupted` 关闭，
热恢复和冷恢复的 `fc_1#2` 均只收到本次参数，两个 item 各完成一次。
