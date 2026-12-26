---
id: F_20261222_1722_swarmflow-expert-catalog-targets
title: SwarmFlow 运行时专家目录与来源身份
type: F
author: wangcan103
author_email: wangcan103@huawei.com
modules:
  - swarmflow
  - agent-teams
files:
  - openjiuwen/agent_teams/agent/agent_configurator.py
  - openjiuwen/agent_teams/rails/team_context.py
  - openjiuwen/agent_teams/tools/tool_expert.py
  - openjiuwen/agent_teams/tools/locales/descs/cn/workflow/swarmflow.md
  - openjiuwen/agent_teams/tools/locales/descs/en/workflow/swarmflow.md
  - openjiuwen/agent_teams/workflow/
  - tests/unit_tests/agent_teams/workflow/test_expert_targets.py
  - tests/unit_tests/agent_teams/workflow/test_worker_backend.py
designs:
  - D-20261218-1029-swarmflow-standalone-experts
migration_source: .agents/agent-docs/features/F_20261222_1722_swarmflow-expert-catalog-targets.md
migration_revision: 66d288902fbe1ab8efa252830ea83a732feedf1f
migration_blob: efa23c139d48e482bbb692bba682f8f1760b1091
migration_sha256: 033b2f2aad276fbad4cbfa69c1c330f297ce8f1d3075198cab5858ebebe89c84
---

# SwarmFlow 运行时专家目录与来源身份

## 范围与依据

日期：2026-12-22。Refs: #2829。

本次将 JiuwenSwarm 本地 `.venv/Lib/site-packages/openjiuwen` 中与专家解析、执行计划和恢复校验有关的改动移植到 core 源码。引用规则与方案设计见 [D-20261218-1029-swarmflow-standalone-experts](../designs/active/D-20261218-1029-swarmflow-standalone-experts/design.md)，有效契约维护于 [S_18](../specs/agent_teams/S_18_swarmflow-engine-and-worker.md)。已有三方执行链的历史实现和证据见 [F_20261214_1055_swarmflow-external-expert-workers](F_20261214_1055_swarmflow-external-expert-workers.md)；其早期绑定限制由当前设计和契约取代。

不移植安装包中无关的可靠性扩展、任务校验、会议事件等版本差异。三方 Harness 实际响应模型展示问题不在本次范围。

## 实际决策

- `agent_template` 仍仅通过 `options` 传入。绑定团时裸名只查本团，未绑定时裸名查独立专家。`*/reviewer` 始终选独立专家，`security/reviewer` 始终选指定团成员，显式引用不随绑定变化。裸名未命中不回退其他来源。
- 模板解析复用 `ExpertTemplateResolver`，通过宿主 `ExpertCatalog` 按需读取，不反向依赖 JiuwenSwarm；团成员无需另装成独立包。预装成员声明团来源，避免将同名团成员误判为独立专家。成功结果在 run 内按来源缓存，并发读取共享一次加载；失败不缓存。
- 运行计划与脚本 options 分离，包含来源身份、模板修订、人设及运行时/模型计划。模板选择原生或已启用的三方 Harness，三方继续复用既有执行器、技能合并、预算和清理；缺 SDK、未启用或互斥参数在执行前失败。模板不能扩大团队的 Codex 审批/沙箱策略。
- journal 增加 `worker_identity`，恢复时重新解析当前目录并比较来源、绑定上下文、修订、运行时和模型身份。不以同名替换旧目标；旧专家记录无法证明身份时要求新 run，普通 worker 的旧记录维持原语义。
- 多轮发送串行化，重放成功记录或保留已打开的专家会话时锁定身份，包括首轮失败后仍保留的原生会话和已提交的外部会话；后续 send/notify 不能切换来源或模型。fork 独立建锁，延迟物化三方分支，并保存分支凭据以供失败重试。尚无运行态的空会话仍可先 fork，实际发送时再校验。
- 专家展示沿用 `agent_template` 和 `display_name`，不新增来源事件字段；中英文工具正文告诉 Leader 使用现有 `view_experts` / `view_expert_groups` 查名称。

## 拒绝的方案

不整目录覆盖源码，因为安装包和仓库存在无关版本差异；不恢复旧版的“绑定后只能选本团”作为本次方案。保留现有并行取消和可靠性行为。

不把执行计划写进 options 或签名，也不通过显示名猜来源，否则同名独立专家与团成员会互相覆盖。失败不自动换专家，不为了执行节点创建真实团队队友。

不在 core 导入 JiuwenSwarm。

## 验证

当前源码定向行为回归：`662 passed, 2 warnings in 28.27s`。使用目标仓库 `.venv/Scripts/python.exe`，Windows/Python 3.11，从仓库源码导入；未运行格式化或静态检查。

```powershell
.venv/Scripts/python.exe -B -m pytest tests/unit_tests/agent_teams/workflow tests/unit_tests/agent_teams/tools/test_swarmflow_locales.py tests/unit_tests/agent_teams/tools/test_tool_expert.py tests/unit_tests/agent_teams/agent/test_agent_configurator.py tests/unit_tests/agent_teams/agent/test_swarmflow_infra.py tests/unit_tests/agent_teams/test_team_context_inject.py -q --override-ini addopts= -p no:cacheprovider -o log_cli=false --tb=short
```

覆盖裸名与显式来源、绑定/未绑定 × 原生/Codex/Claude 模板、同名来源隔离、团成员来源事件、并发一次加载、失败后重查、模板修订核验、真实脚本入口执行与 journal 重放不再派单，以及原有会话/fork/取消/预算/权限接线。空会话 fork 的运行态回归曾失败，已修正后纳入上述通过结果；新增 fixture 目录名与 manifest 名不一致的测试问题也已修正。两条警告来自既有 anyio/pytest 兼容及旧测试字符串转义。

文档同步已运行 `sync_documents.py --document`，本次索引新增行来自生成器；同步器同时试图删除旧目录区块和去重旧条目，这些无关删除已撤回，仅保留本次新增行。后续全仓 `--check` 返回 1，报告 44 项，包括保留旧索引造成的生成差异及旧跨仓链接缺失；未自动扩大范围清理这些资料。

按 `jw-review` 对当前工作区自检：核对宿主目录仅注入 Leader、共享 infra 传递团名、预装来源、engine 无业务导入、三方模型计划/恢复、事件 schema 与中英文说明。无独立代理检视或线上验收结论。安装包旧测试结果不作为当前候选通过证据。

## 遗留与重验条件

离线测试使用真实临时专家包与可控执行器，不能证明 Codex/Claude 的登录、真实 CLI 或前端端到端联调通过。模型展示修复继续按用户要求暂缓。源码、目录授权、模板格式或 provider 协议变化后重验相关场景。


## 2026-12-22 展示字段收简

用户要求前端沿用原有专家星标，取消本次为详细悬浮说明新增的四个展示字段。删除 engine progress、团队事件 schema、转换器中的 `expert_name/expert_group/expert_origin/expert_source`，同时删除仅供这些字段使用的 `describe_agent_identity` 与 `expert_progress_fields`。已有 `agent_template` / `display_name` 继续驱动前端标识。

内部运行计划和 journal 的来源身份仍用于同名专家隔离、会话锁定及恢复校验，保留这些实际执行数据，不再投影到消息。同步清理 JiuwenSwarm 的宿主透传、状态缓存、压缩摘要和本地安装包/overlay，core 不导入宿主代码。清理后重跑同一组源码回归：662 项通过（37.73 秒，2 条既有警告）；JiuwenSwarm 宿主及本地补丁 196 项通过（16.21 秒）。测试断言已有专家标识仍传递，四个展示字段不再出现在事件中；目录解析与 journal 重放覆盖继续通过。


## 2026-12-22 CodeCheck 导出问题修复

用户提供 `openJiuwen_agent-core_全量导出（未解决）_20261222192403.xlsx`，其中 9 条均来自本次新增实现：G.FMT.02 一条、G.CTL.03 三条、G.CLS.11 三条、G.EXP.04 一条、G.VAR.03 一条。

将 `discard_unsubmitted_session` 的会话查找、关闭和 provider 保留信息清理移至 `AvatarSessionManager`；`TeamWorkerBackend` 只通过公开方法委派，不访问另一类的受保护成员。已有会话管理器的正常关闭仍保留 fork 身份，只有明确未提交的丢弃路径清除此身份。

拆分模型显示返回分支、缓存来源匹配和恢复条件；专家身份字段名单先赋给局部 tuple，再用于单行生成器。内部 `_fork` 参数改为 `phase_override` 并补类型，公开 `fork(phase=...)` 契约保持不变。不增加忽略标记，不关闭规则，不用三元表达式或改名掩盖跨类访问。

定向行为回归首次 180 项通过，新增用例覆盖未提交外部会话清理、幂等清理、已提交会话和原生会话保留、backend 委派。相关函数同步至 JiuwenSwarm `.venv` 和 overlay。最终回归：core 666 项通过（40.06 秒，2 条既有警告），JiuwenSwarm 宿主与本地补丁 196 项通过（18.21 秒）。文档只读检查仍为既有 44 项索引/历史引用问题，本记录无新增诊断。依仓库禁止静态检查的约束，未在本地运行 CodeCheck/格式化器，服务端扫描结果需重跑确认。
