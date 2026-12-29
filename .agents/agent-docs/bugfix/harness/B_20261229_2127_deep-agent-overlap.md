---
id: B_20261229_2127_deep-agent-overlap
title: DeepAgent 任务循环拒绝重叠调用
type: B
author: xry
author_email: hsueiichi@gmail.com
modules: [harness]
files:
- openjiuwen/harness/deep_agent.py
- tests/unit_tests/harness/test_deep_agent.py
designs: []
design_note: 局部缺陷修复，沿用已有任务循环和运行时错误码，无独立设计。
---

# DeepAgent 任务循环拒绝重叠调用

## 现象与根因

[#4663](https://github.com/openJiuwen-ai/agent-core/issues/4663) 中，同一实例复用控制器。
同会话的第二轮准备会取消尚未完成的 Future，切换会话则会停止原控制器，两者都可能使完成事件无法送达。
入口原本只在会话绑定后设置活动标志，未检查已有调用。

## 修复与防错

按 [S_02](../../specs/harness/S_02_deep-agent-architecture.md) 在首次等待前检查并设置活动标志，
由进入成功的调用在清理结束后释放。任务循环启用时立即拒绝重叠入口，避免等待自身的重入调用，
也无需拆分控制器、回调与会话状态。并行任务应使用独立实例。

## 回归证据与遗留

Windows、Python 3.11.14，基于 e94868363。使用 Event 暂停内部执行或流初始化。
基线首批 5 例均失败。修复后补齐双流场景，6 例均通过，覆盖同会话、跨会话、原调用结果、取消和顺序复用。
DeepAgent、终态流、自动调用、交互及外循环共 189 通过、1 失败。
外循环 test_multiple_follow_ups_consumed_in_order 在基线和修复后均为 3 轮而非预期 4 轮，未改动该逻辑。
本次验证限于同一事件循环，未验证跨线程使用。
