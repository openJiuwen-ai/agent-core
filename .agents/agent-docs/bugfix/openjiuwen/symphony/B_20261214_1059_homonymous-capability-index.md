---
id: B_20261214_1059_homonymous-capability-index
title: 同名专家和技能的分类树索引构建
type: B
author: lin-xiaoyu
author_email: xiaoyu.lin.work@outlook.com
modules:
- symphony
files:
- openjiuwen/symphony/retrieval/build/tree/one_shot.py
- tests/unit_tests/symphony/retrieval/build/tree/test_injected_model_build.py
- tests/unit_tests/symphony/test_mixed_taxonomy.py
designs: []
design_note: 按工单确认的方案恢复既有混合分类树契约。
---

# 同名专家和技能的分类树索引构建

JiuwenSwarm 的 [#8149](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8149) 报告 Windows 桌面包构建混合索引失败。在 Core 基线 `82ff036c6` 上，关闭回退后调用 `runtime.retrieval.build()`，同名的 `skill:ledger` 和 `expert:ledger` 会触发 `duplicate Skill name`。开启回退时，首次构建可能发布平铺树。

扫描阶段保留两项的类型和身份。一次性分类器用显示名称查重，并用名称匹配模型结果和叶子。修复后，当显示名称按大小写折叠产生冲突时，整批改用已有的 worker_id 作为分配键。模型仍能看到名称和描述。补分复用首次构建的键，编译叶子时用同一映射取回原始条目。

在 macOS 的临时能力目录中，定向回归覆盖首次发布、强制重建、指定分类的两项分别读回、模型失败后旧索引可读，以及大小写冲突时单项补分。Windows 包的桌面入口留待更新依赖后验证。
