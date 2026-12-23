# F_91 Team 403 内容审核失败不重试

## 元信息

| 项 | 值 |
|---|---|
| 类型 | feature |
| 关联模块 | openjiuwen/agent_teams/agent/stream_controller.py |
| 日期 | 2026-12-23 |
| 关联 spec | S_05_member-spawn-and-stream.md、S_18_harness-interaction-contract.md |

## 背景

Team 成员的 DeepAgent 轮次失败会包成 `[181001] model call failed`。`StreamController._handle_retry`
把 181001 当作可重试瞬态错误，最多重驱 10 次。上游 MaaS 对输入审核拒绝时返回
`PermissionDeniedError: Error code: 403 - Input text may contain sensitive information`。
同一提示重试不会改变审核结果，却会把成员卡住约两分钟，外层再落到 thinking watchdog。

已有同类闸门：连续两次文本相同且包含 `Error code: 400` 的 181001 停止重试。
403 审核是确定性失败，应从第一次就透传 `task_failed`。

## 决策

1. **首次失败即透传**  
   181001 文本同时包含 `Error code: 403` 与已有审核措辞
   （`may contain sensitive information`，大小写不敏感；或结构化码 `ModelArts.81011`）时，
   `_handle_retry` 返回 False，不 `harness.send` 重试 query。
2. **复用现有审核措辞**  
   `may contain sensitive information` 同时覆盖 Input text / Input image 等 MaaS 审核句式，
   与 Relay `sensitive_input` 识别一致。
3. **不把所有 403 停掉**  
   裸 403 仍可能是鉴权、代理或权限问题，继续走原 181001 重试预算。

## 拒绝的方案

- **所有 403 都停重试**：会误伤非审核类 403，范围超出本次补丁。
- **等到第二次相同 403 再停**：审核失败第一次就已确定，再等一次只会重复调用。
- **改 LLMRetryRail**：调用层本身不重试 403；重复来自 Team forwarder 的 181001 重驱。

## 验证

2026-12-23：`uv run pytest tests/unit_tests/agent_teams/test_stream_controller.py tests/unit_tests/agent_teams/test_team_agent_retry.py`
共 72 passed。新增用例覆盖首次 403 审核文案透传、图片审核与 ModelArts.81011 透传、裸 403 仍重试；
既有相同 400 / 429 用例保持原行为。

## 已知遗留

Relay 侧成员 `chat.error` 仍可能被降成 `system_info`，本次只改 StreamController。
