---
id: D-20261218-1029-swarmflow-standalone-experts
title: SwarmFlow 独立专家与第三方 Harness 接入方案
slug: swarmflow-standalone-experts
status: in-development
stage: active
author: wangcan103
author_email: wangcan103@huawei.com
reviewers: []
created: 2026-12-18
updated: 2026-12-25
approved-date: 2026-12-25
domain: core
type: D
modules: [swarmflow, agent-teams]
files:
  - openjiuwen/agent_teams/experts/
  - openjiuwen/agent_teams/tools/tool_expert.py
  - openjiuwen/agent_teams/tools/locales/descs/cn/workflow/swarmflow.md
  - openjiuwen/agent_teams/tools/locales/descs/en/workflow/swarmflow.md
  - openjiuwen/agent_teams/workflow/backends/expert_specs.py
  - openjiuwen/agent_teams/workflow/backends/worker_plan.py
  - openjiuwen/agent_teams/workflow/backends/team_worker_backend.py
  - openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py
  - openjiuwen/agent_teams/workflow/engine/primitives.py
  - openjiuwen/agent_teams/workflow/swarmflow_infra.py
  - tests/unit_tests/agent_teams/workflow/test_expert_targets.py
  - tests/unit_tests/agent_teams/workflow/test_external_experts.py
tags: [swarmflow, expert, agent-template, agent-group, harness, resume]
scope: 定义 SwarmFlow 按专家名称解析独立专家和专家团成员，并由专家模板选择原生或第三方 Harness。
related: [SDD-0030, SDD-0021]
---

# SwarmFlow 独立专家与第三方 Harness 接入方案

本文定义 SwarmFlow 工作流节点如何发现并调用独立专家、专家团成员，以及如何由专家模板选择原生、Codex 或 Claude Code Harness。

本文最初针对 agent-core 82ff036c6 的限制：SwarmFlow 可运行原生专家和显式 agent_type worker，但拒绝通过 agent_template 运行第三方 Harness 专家。当前实现事实和验证见 [F_20261222_1722_swarmflow-expert-catalog-targets](../../../feature-impl/F_20261222_1722_swarmflow-expert-catalog-targets.md)，当前契约见 [S_18](../../../specs/agent_teams/S_18_swarmflow-engine-and-worker.md)。

## 1. 专家引用与绑定规则

agent() 和 agent_session() 都通过 options.agent_template 选择专家。引用只能使用目录中的规范成员名，不使用 @ 前缀、显示名或文件路径。

| agent_template | 绑定专家团 | 未绑定专家团 |
| --- | --- | --- |
| reviewer | 当前绑定团的 reviewer | 独立专家 reviewer |
| `*/reviewer` | 独立专家 reviewer | 独立专家 reviewer |
| security/reviewer | security 团内的 reviewer | security 团内的 reviewer |

绑定只影响裸名的默认来源。显式独立来源和显式专家团来源在两种绑定状态下都按指定来源解析。裸名在所指来源中找不到时直接报错，不回退到同名的其他来源。leader 不能作为 worker。agent_template 与 agent_type 互斥，且 agent_template 仍放在 options 中。

示例：

    # 绑定 coding-team 时，裸名指向 coding-team/reviewer
    result = await agent("检查接口兼容性", options={"agent_template": "reviewer"})

    # 显式来源不受绑定状态影响
    standalone = await agent("检查代码风格", options={"agent_template": "*/reviewer"})
    group_member = await agent("评审交互", options={"agent_template": "design-team/ux-designer"})

未绑定会话可选择目录中可见的独立专家或显式指定可见专家团成员。具体可见性和授权由宿主目录服务执行；工作流不创建、安装或注册专家。

## 2. 专家发现与按需解析

Leader 通过宿主提供的 view_experts 和 view_expert_groups 发现专家名称。view_experts 查询独立专家或指定团成员，view_expert_groups 查询可用专家团。SwarmFlow 工具说明指导 Leader 将查询到的规范成员名写入 agent_template。查询用于发现候选，执行时，后端优先使用来源匹配的预装项或当前 run 的缓存，未命中时再查询宿主目录。

agent-core 通过宿主注入的 ExpertCatalog 读取目录，不依赖 JiuwenSwarm 实现。共享 ExpertTemplateResolver 负责读取模板；团成员可直接按团来源定位，无需另行安装为独立专家。目录按需查询，不要求会话初始化时冻结全量专家名单。成功解析可在当前 run 内按完整来源身份缓存，加载失败不缓存；新的 run 重新解析。

找不到专家团、指定团没有该成员、独立专家不存在、目录不可用或模板无效时，返回明确错误。预装表为空或目录缺成员不能改变引用来源。工作流不自动换专家，也不把独立专家转成团队队友。

## 3. 专家模板选择 Harness

解析出的专家模板决定实际运行时：

- 原生模板由现有原生 worker 执行，应用模板的人设及能力快照。
- 声明 Codex 或 Claude Code 的模板经团队已启用的对应 CLI Harness 执行，保留专家人设和 Skills，并复用已有外部 worker、会话、预算及资源清理机制。
- Harness 未启用、SDK 缺失、模型配置无效或模板声明不支持时，在启动执行前报错，不降级到原生 Harness，也不改派其他专家。
- 专家模板不能扩大团队配置的权限，不能放宽 Codex 审批或沙箱策略。
- 显式 agent_type 的普通 worker 沿原有入口执行，不读取专家目录。普通 worker 与 agent_template 不可在同一次调用中混用。

后端预检模板和模型后生成调用计划，执行器和进度事件消费同一计划。调用计划和部署凭据不写入 workflow journal。journal 保存可安全持久化的 worker 身份摘要；恢复时重新解析目录并核对来源、绑定上下文、模板版本、运行时和模型身份。身份无法核实时，不复用旧结果为当前专家的结果。

多轮 agent_session 在重放成功记录或保留已打开的专家会话时锁定来源和运行身份，后续轮次不能切换专家、Harness 或模型。同一会话的发送串行化。首轮失败时，仅当后端确认丢弃未提交的外部会话才释放该次占用；原生会话或已提交的外部会话仍保留身份。fork 建立独立会话身份；三方分支在真实发送时预检和物化。命中 journal 也要重新核验身份，核验通过后直接重放结果，不启动 worker。

## 4. 验收范围

专家与第三方 Harness 的验收覆盖：

- 裸名随绑定状态解析；`*/name` 和 `group/name` 在两种绑定状态下均按显式来源解析。
- 同名独立专家与团成员隔离；裸名缺失不跨来源回退；团、成员、独立包或模板不可用时明确失败。
- 原生、Codex、Claude Code 专家覆盖单轮、多轮和支持的恢复路径；Harness 未启用或模型无效时不启动执行器。
- 同一 run 内成功解析缓存、并发单次读取及失败后重试；journal 命中时重新核验身份，身份变化不得复用旧结果。
- 专家人设、Skills 与实际运行时一致；部署配置和团队权限不被模板扩大；普通 agent_type worker 原路径保持可用。

实际离线回归结果见关联 F。受控目录和替身执行器测试不代表真实 Codex / Claude Code 登录环境端到端验收。

## 5. 设计修订记录

### 2026-12-18

初稿覆盖独立专家、团成员与第三方 Harness 专家。

### 2026-12-21

当时的修订提出“绑定后只允许当前团”。该提案与之后确认并实现的显式来源语义不一致，现由 2026-12-24 修订替代。

### 2026-12-24 文档与实现核对

核对 agent-core 当前实现、S_18、SwarmFlow 工具说明和 test_expert_targets.py 后，统一当前规则：绑定只决定裸名来源；显式 `*/name` 和 `group/name` 在两种绑定状态下均指向显式来源。实际实现边界和回归结果记录在关联 F。

### 2026-12-25 方案确认

用户确认将独立专家、专家团成员与第三方 Harness 接入方案转入开发阶段。
