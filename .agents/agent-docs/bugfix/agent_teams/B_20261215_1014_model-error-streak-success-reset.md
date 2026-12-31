---
id: B_20261215_1014_model-error-streak-success-reset
title: after_model_call 不区分成败、每次失败都清零连续失败 streak，连续模型错误告警永远无法触发
type: B
author: zxy12_zxy
author_email: 419500457@qq.com
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/reliability/signals.py
- openjiuwen/agent_teams/reliability/rail.py
- openjiuwen/agent_teams/reliability/detectors/base.py
- openjiuwen/agent_teams/reliability/detectors/model_error.py
- tests/unit_tests/agent_teams/reliability/test_detectors.py
- tests/unit_tests/agent_teams/reliability/test_rail_lifecycle.py
designs: []
design_note: "属 S_19_reliability-framework 检测器契约（连续失败 streak 清零语义）的缺陷修复。"
---

# after_model_call 不区分成败、每次失败都清零连续失败 streak 修复记录

## 现象与影响

`ModelStreamErrorDetector`（`reset_kind=AFTER_MODEL_CALL`）的连续失败告警（`consecutive_threshold`）
永远触发不了。`@rail` 装饰器契约要求 `after_model_call` 在每次模型调用后都触发——包括失败与将被
重试的调用（`CancellationRail` 等依赖它）；而 `ErrorBurstDetector.observe` 把任意
`AFTER_MODEL_CALL` 都当作一次成功、立即把连续失败计数清 0。结果每次失败后 streak 立刻归零，
`consecutive_threshold` 达不到，持续模型错误只能靠窗口 rate 阈值（`rate_threshold`）兜底，
"连续失败"这一专门告警通道失效。

## 关联设计与当前契约

无独立 D。`ReliabilityRail.after_model_call` 只记录输出 / 思考长度，无法区分成败；
`ErrorBurstDetector` 的"reset_kind 信号即成功、清零 streak"是 S_19 检测器表的既有语义。本次修复
在 `Signal` 上新增 `success` 字段、让 `after_model_call` 显式携带成败，并收紧 streak 清零条件——
契约修订已同步进 S_19（检测器表 + `Signal` 数据结构）。

## 根因与修复决策

根因是"reset_kind 信号"与"成功"被等价处理：`after_model_call` 拿不到成败信息，检测器只能把每一次
`AFTER_MODEL_CALL` 都当成成功清零 streak。

修复保持"每次 attempt 都触发 after_model_call"的 rail 契约不变，改为：

- `Signal` 新增 `success: bool | None = None` 字段；未填该字段的生产者保持旧语义，兼容其它信号源。
- `ReliabilityRail.after_model_call` 填入 `success=ctx.exception is None`（有异常即失败）。
- `ErrorBurstDetector.observe` 仅在 `signal.success is False` 时跳过清零（显式失败不清 streak）；
  `success is True` 与 `success is None` 都清零，保留旧行为。
- 同步 `ModelStreamErrorDetector` 的 docstring（明确只有成功的 `AFTER_MODEL_CALL` 清零 streak）。

**拒绝的备选**：

- 失败时不触发 `after_model_call`：违背 rail 契约，依赖"每次 attempt 都回调"的 `CancellationRail`
  等上游会崩。
- 新增独立的"成功"信号 kind：引入新枚举值需要所有检测器 / 装配点同步过滤，改动面大且无收益；
  `success` 字段是更小、向后兼容的增量。

## 回归证据与适用范围

- 单元测试 `tests/unit_tests/agent_teams/reliability/test_detectors.py`：
  - `test_model_error_only_a_successful_after_call_resets_streak`：三态全覆盖——`success=False` 不清零
    （连续失败仍触发告警）、`success=True` 清零、`success=None`（不带该字段的旧生产者）清零兼容路径。
  - `test_model_error_consecutive_triggers` 等既有用例保持通过。
- `test_rail_lifecycle.py::test_real_model_failures_reach_consecutive_threshold` 由 strict xfail 转正为
  通过——两次真实模型失败后连续失败告警被触发。
- PR 全量验证见 PR 描述：`pytest tests/unit_tests/agent_teams/reliability` 127 passed / 1 xfailed
  （该 xfail 为独立问题 #4238）。

## 防错模式与资料同步

- 模式："reset 类信号 ≠ 成功"。任何"某类生命周期信号到来即清零连续失败计数"的检测器，若该信号在
  失败路径上也会触发，就必须让信号携带显式成败标志、清零前判 `success is False`，否则连续失败通道
  必然失效。
- S_19 检测器表 `ModelStreamErrorDetector` 行与 `Signal` 数据结构已同步；本次为缺陷修复，无新增 F。

## 遗留与后续

无。`success=None` 兼容旧信号源语义，本次为纯增量字段，不破坏既有调用方。