---
id: F_20261221_1520_compose-experience
title: 编排经验与普通策略共用一次路由
type: F
author: lin-xiaoyu
author_email: xiaoyu.lin.work@outlook.com
modules: [symphony]
files:
  - openjiuwen/symphony/__init__.py
  - openjiuwen/symphony/graph_engine.py
  - openjiuwen/symphony/orchestration/__init__.py
  - openjiuwen/symphony/orchestration/contracts.py
  - openjiuwen/symphony/orchestration/routing.py
  - openjiuwen/symphony/orchestration/service.py
  - tests/unit_tests/symphony/test_task_tier_routing.py
  - openjiuwen/symphony/README.md
designs: [D-20261221-1454-compose-experience]
path_date: '2026-12-21'
path_topic: compose-experience
path_date_note: 保留原文件名、稳定 ID 或正文建档日期；固定 Git 原稿见 migration_revision / migration_blob。
path_time: '15:20'
path_time_note: 保留原稳定 ID 和原文件名的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261221_1520_compose-experience.md
  migration_revision: 0b0f253130d2b5d740661f2d6e62c51f5430825f
  migration_blob: e5ab89ed6d5a80f3521af52861b897b0cdac996d
  migration_sha256: 5aff8dcb9f969a4666960167a1849b206385dd3744ce4368cb911d1a6b4e825b
- migration_source: .agents/agent-docs/features/F_20261221_1520_compose-experience.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: e5ab89ed6d5a80f3521af52861b897b0cdac996d
  migration_sha256: 5aff8dcb9f969a4666960167a1849b206385dd3744ce4368cb911d1a6b4e825b
migration_source: .agents/agent-docs/features/F_20261221_1520_compose-experience.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: e5ab89ed6d5a80f3521af52861b897b0cdac996d
migration_sha256: 5aff8dcb9f969a4666960167a1849b206385dd3744ce4368cb911d1a6b4e825b
---

# 编排经验与普通策略共用一次路由

## 决策及交接

按 [D-20261221-1454-compose-experience](../designs/active/D-20261221-1454-compose-experience/design.md) 接入普通路由，契约见 S_02_compose-experience。保持 SkillPack 格式和沉淀流程，新增声明式经验候选、单一经验 ID 和可延迟的普通计划。为避免把模型消息当作执行凭据，普通计划在宿主本轮持有，快照保存任务和可见性摘要，回传后重新校验选择。执行前复核、成员权限及失败保护归 JiuwenSwarm。

## 2026-12-21 行为验证

以 2b1782dcd 为基线，在当前工作树加载源码、使用 Python 3.12.13 依赖，运行 pytest 的 test_task_tier_routing、test_orchestration_service、test_public_api、test_expert_task_planning、test_runtime_config_integration、test_orchestration_runtime、test_language、test_planning_modules 和 test_model，260 项通过。覆盖不可见、禁用、必选、无效输出修复、候选上限、输入变化、请求隔离、延迟构图及预算。Python 3.11 旧环境缺少测试公共导出需要的 OTLP exporter，改用 Swarm 已有环境完成测试，未升级共享环境。

## 真实模型路由对照

配置中的 deepseek-flash，合成旅行任务，每题每实现一次，交错顺序。固定已召回的候选与普通能力，旧路径先运行 Swarm 9df5cefce0 的独立匹配，未命中再调用原 Core 路由，新路径调用一次延迟规划。模型输入不含用户附件。计量包含模型返回的总 Token 和路由墙钟时间，不含本地召回、主智能体、用户等待、图生成或技能执行。旧版普通请求均调用编排用于可比，线上按需调用时不一定产生第二次调用。

| 场景 | 预期和两组实际结果 | 旧调用 | 新调用 | 旧 Token | 新 Token | 旧秒 | 新秒 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 杭州逐日天气与城市游 | weather-travel | 1 | 1 | 397 | 914 | 1.11 | 1.06 |
| 只查单日天气 | single_capability | 2 | 1 | 1052 | 918 | 3.55 | 0.60 |
| 行程还需机票实时报价 | capability_workflow | 2 | 1 | 1135 | 973 | 3.57 | 0.87 |
| 城市游和徒步包中选徒步 | weather-hiking | 1 | 1 | 545 | 1035 | 0.79 | 0.92 |
| 直接回答省份 | direct_answer | 2 | 1 | 1045 | 920 | 2.78 | 0.76 |
| 仅解释技能包 | direct_answer | 2 | 1 | 1069 | 927 | 1.84 | 0.57 |
| 首批小计 | 两组各 6/6 | 10 | 6 | 5243 | 5687 | 13.64 | 4.78 |
| 园林史专家独立核查讲解词 | single_expert | 2 | 1 | 1196 | 1021 | 3.75 | 2.44 |
| 园林史和无障碍出行分别审查 | multi_expert | 2 | 1 | 1369 | 1158 | 1.68 | 0.84 |
| 合计 | 两组各 8/8 | 14 | 8 | 7808 | 7866 | 19.07 | 8.06 |

首轮多包场景发生一次格式修复，在提示中给出经验专用返回示例后复测得到上表。首批六题 Token 增加 444（8.47%），整包命中时统一比较需附加其他能力。补测两道显式委派任务时，两组均提供相同的两位专家资料，并保留天气旅行候选。八题合计 Token 增加 58（0.74%）。耗时是单轮测量，不能推断线上端到端收益。模型对照未实际执行外部操作，Swarm 端用脚本模型验证调用边界。

## 提交前复验

基于上游 develop 的 28f043d4a，使用 Core 指定的 agent-security e6a70fb 和 Python 3.12.13，同一组 9 个测试文件通过 280 项。原基线 2b1782dcd 加本次改动复验通过 260 项。两次均无失败，计数差异来自上游已有用例变化。

JiuwenSwarm 9df5cefce0 加宿主配套改动，直接加载本次 Core 源码，554 项通过，依照仓库约定排除 6 项源码静态检查。另用 deepseek-flash 验证两种输入。按天气制定行程时选择 weather-travel 经验，只查天气时选择 weather 单项能力，均只调用一次路由模型且无图。这两次复验独立于上表。

## 交付限制

正式依赖锁需要可拉取的 Core 新提交。联调单独提取锁定版 5c6e67e39，确认涉及的六个 Python 文件与初次验证基线逐字节一致，仅替换这六个文件进行宿主回归。宿主依赖锁的更新由 JiuwenSwarm 后续提交。
