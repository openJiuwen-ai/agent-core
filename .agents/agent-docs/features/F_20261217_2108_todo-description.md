---
id: F_20261217_2108_todo-description
title: 新增待办必须提供任务描述
type: F
author: huanghongyun
author_email: huanghongyun1@huawei.com
modules: [openjiuwen/harness]
files: [openjiuwen/harness/tools/todo.py, openjiuwen/harness/prompts/tools/todo.py]
designs: []
design_note: 修复 Jiuwenswarm 8347 暴露的工具输入契约缺口。
---

# 新增待办必须提供任务描述

模型可以省略可选描述，导致任务看板缺少详情。将描述列入模型输入必填字段，执行时按 ID 区分新增和更新。仅依赖 Schema 无法拒绝空白字符串。快照只返回摘要，更新时允许用空字符串保留描述，避免要求模型重写全部详情。已有 ID 不能再通过空字符串清除描述。历史文件无需迁移。

本分支 Core 定向测试 141 项通过。Jiuwenswarm 升级时需调整必填字段断言和取消测试的新增任务输入，临时适配后 62 项通过。未验证在线模型生成质量。
