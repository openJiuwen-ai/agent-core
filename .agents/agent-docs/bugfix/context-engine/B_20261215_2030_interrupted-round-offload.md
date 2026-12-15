---
id: B_20261215_2030_interrupted-round-offload
title: 中断历史缺少最终回复时的旧轮卸载
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules: [context-engine]
files:
  - openjiuwen/core/context_engine/context/context_utils.py
  - openjiuwen/core/context_engine/processor/offloader/message_offloader.py
  - tests/unit_tests/core/context_engine/test_message_offloader.py
designs: []
design_note: 修复 keep_last_round 既有约束，无新增公开契约。
---

# 中断历史缺少最终回复时的旧轮卸载

## 现象与根因

Refs: #2776，原 PR !4436 / #2731。助手实际字段为 tool_calls；修正字段后，
只按 final assistant 寻找卸载边界会使从未出现最终回复的多用户轮历史全部失去卸载资格。
keep_last_round 应保护当前轮，不能无限保护已被新用户输入关闭的中断轮。

## 修复决策

集成 !4436 的字段修正与首轮保护。没有 final assistant 时，使用最后一条 user 消息索引，
与 messages_to_keep 的边界取小值；无法确认旧轮时保留全部。未采用按最后一条工具调用
切分，因为它不能证明一个用户轮已经结束。保留已有 final assistant 边界行为。

## 回归证据

Python 3.11、独立 worktree 环境；基线 5af06904c。通过 ContextEngine.create_context 装配
MessageOffloader，输入两组 user/assistant-tool/tool 消息且无 final，独立确认旧结果转换为
OffloadMixin 且保存原正文，当前结果保持原正文。既有单轮、prior-final、forked 覆盖一起运行：
`pytest tests/unit_tests/core/context_engine/test_message_offloader.py tests/unit_tests/core/context_engine/test_forked_message_offloader.py`，
60 passed。测试禁用默认 addopts/cache，未调用外部模型。后续改变消息角色或边界算法需重验。

## 遗留

无本条已知遗留；不代表其他 issue 条目或所有第三方 ContextEngine 消费方已验收。
