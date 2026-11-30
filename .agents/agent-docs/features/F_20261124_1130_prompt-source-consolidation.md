---
id: F_20261124_1130_prompt-source-consolidation
title: Harness 提示词精简与待办接口统一
type: F
author: MengHan18
author_email: null
author_note: 按用户要求省略文档中的个人邮箱；保留公开 Git 署名。
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/prompts
- openjiuwen/harness/rails/subagent/subagent_rail.py
- openjiuwen/harness/tools/todo.py
- openjiuwen/harness/rails/task_planning_rail.py
designs: []
design_note: 沿用现有 Harness section、工具元数据及任务规划链路，无独立设计编号。
---

# Harness 提示词精简与待办接口统一

## 背景

减少系统规则、工具说明和动态 Agent 目录中的重复内容，并统一待办管理接口，降低模型理解和调用多套工具的负担。

## 实施与取舍

- 在原 section 和 ToolMetadataProvider 中直接维护简明英文，由共享消费者统一使用；保留用途、权限边界、上下文恢复及协作职责。
- 动态 Agent 目录按实际配置生成，保留类型用途、自定义说明和浏览器能力限制；不重复展开内置子工具清单。
- 合并四个 Todo 工具为 todo_write，配合框架提供的 todo_snapshot 读取当前状态；既有任务循环、模型选择、验证和活动展示同步迁移。
- 不维护第二套 brief 文案、文本指纹替换或冻结工具名单，避免源规则更新后出现两套描述不一致。

共享英文说明也会影响 Work 等消费者和 BM25 索引文本。保留 edit_file 空 old_string 的适用限制，以及共享 bash 的安全替代、hooks 和签名约束，避免短文案改变工具含义。

## 接口与兼容

Todo 是接口变更：旧工具类及工厂导出被移除，下游宿主需要配套迁移。完整写入、revision 冲突、持久化及快照契约见 [S_05 工具契约](../specs/harness/S_05_tools-contract.md)。提示词装配和语言边界见 [S_06 提示词与本地化](../specs/harness/S_06_prompts-and-l10n.md)。

其余说明精简不改变工具执行接口或权限机制。正式集成先合入 core，再更新宿主的官方依赖版本。

## 验证与边界

2026-11-28 合并上游后的候选，在 Python 3.11 下执行 todo_write、todo、TaskPlanningRail 和 prompt contracts 定向测试，72 项通过。本次文档整理未修改业务代码或测试，也未重跑这些用例。

定向测试不代表全仓、Linux 或 benchmark 已通过；共享说明的语义召回和真实任务质量仍需评估。历史抓包数字及多轮测试过程不作为当前接口契约维护。
