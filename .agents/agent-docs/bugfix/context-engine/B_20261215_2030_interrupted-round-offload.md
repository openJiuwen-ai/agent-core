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

复用 !4436 的字段修正与首轮保护。统一取最后一条 final assistant 与最后一条 user 消息
索引的较大值，再与 messages_to_keep 的边界取小值；无法确认旧轮时保留全部。
未采用按最后一条工具调用切分，因为它不能证明一个用户轮已经结束。

## 回归证据

Python 3.11、独立 worktree 环境；基线 5af06904c。通过 ContextEngine.create_context 装配
MessageOffloader，输入两组 user/assistant-tool/tool 消息且无 final，独立确认旧结果转换为
OffloadMixin 且保存原正文，当前结果保持原正文。既有单轮、prior-final、forked 覆盖一起运行：
`pytest tests/unit_tests/core/context_engine/test_message_offloader.py tests/unit_tests/core/context_engine/test_forked_message_offloader.py`，
60 passed。测试禁用默认 addopts/cache，未调用外部模型。后续改变消息角色或边界算法需重验。

## 遗留

无本条已知遗留；不代表其他 issue 条目或所有第三方 ContextEngine 消费方已验收。

## 2026-12-16 混合历史检视反馈

PR !4496 检视指出，更早的final会使仅在完全无final时应用的user边界失效。回归现同时覆盖
无final、旧final+中断工具轮+新user两种历史，以及无messages_to_keep/保留2条两种配置；
均通过真实ContextEngine确认旧结果卸载、原文可找回、当前工具轮不变。offloader/forked
组合63 passed，无外部模型调用。原先60项结果是首次修复证据，不代表当时已覆盖混合历史。
