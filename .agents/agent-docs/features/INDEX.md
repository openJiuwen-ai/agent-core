---
title: 实施与决策 F索引
author: sync_documents.py
generated: true
---

# 实施与决策 F索引

由 sync_documents.py 从文档 frontmatter 自动生成；请修改源文档后重新生成，不手工维护。

按模块分组；跨模块文档在各相关分组展示。

## 模块导航

| 模块 |
|---|
| [agent_teams](#module-agent_teams) |
| [harness](#module-harness) |

<a id="module-agent_teams"></a>

## agent_teams

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_60_native-harness-pause-abort-resume](agent_teams/F_60_native-harness-pause-abort-resume.md) | F | F_60 NativeHarness pause / abort / resume：iteration 级语义与原地续跑 | alan_cheng | 待核实 |
| [F_69_cwd-workspace-project-root-separation](agent_teams/F_69_cwd-workspace-project-root-separation.md) | F | cwd / workspace / project_root 三层解绑 | alan_cheng | 待核实 |
| [F_79_team-scoped-skill-library-and-visibility](agent_teams/F_79_team-scoped-skill-library-and-visibility.md) | F | Team 场景 Skill 单点化：一份库 + 可见性声明 | alan_cheng | 待核实 |
| [F_80_task-loop-timeout-contract](agent_teams/F_80_task-loop-timeout-contract.md) | F | F_80 Task-loop timeout contract | ldstyle8 | 待核实 |
| [F_81_agent-template-snapshot-loading](agent_teams/F_81_agent-template-snapshot-loading.md) | F | F_81 AgentTemplate 快照加载 | openJiuwen-bot | 待核实 |
| [F_81_disband-requires-explicit-intent](agent_teams/F_81_disband-requires-explicit-intent.md) | F | 解散团队只认显式意图 | alan_cheng | 待核实 |
| [F_81_session-file-data-store](agent_teams/F_81_session-file-data-store.md) | F | Session 文件数据存储（message/task 正文外置） | hwxiajing | 待核实 |
| [F_81_swarmflow-session-fork](agent_teams/F_81_swarmflow-session-fork.md) | F | SwarmFlow 有状态会话 fork（`agent_session` 上下文继承） | sodawlh | 待核实 |
| [F_82_evolvable-workspace](agent_teams/F_82_evolvable-workspace.md) | F | 可演进 workspace（A 提示词 / B DB 值 / C tool 描述 三类文本演进） | hwxiajing | 待核实 |
| [F_82_reassign-before-a-task-starts](agent_teams/F_82_reassign-before-a-task-starts.md) | F | 未开工的任务也能改派 | alan_cheng | 待核实 |
| [F_83_agent-tier-rail-split](agent_teams/F_83_agent-tier-rail-split.md) | F | agent 层 span 与 team 增量拆成两个独立 rail | alan_cheng | 待核实 |
| [F_83_session-ddl-under-write-lock](agent_teams/F_83_session-ddl-under-write-lock.md) | F | Session 动态表 DDL 收编进 DbSessions 写锁 | hwxiajing | 待核实 |
| [F_84_task-creation-starts-members](agent_teams/F_84_task-creation-starts-members.md) | F | 创建任务即拉起成员，round-idle 再对账一次 | alan_cheng | 待核实 |
| [F_85_block-c-member-directory-linker](agent_teams/F_85_block-c-member-directory-linker.md) | F | Block C：成员目录链接器（member-directory linker） | hwxiajing | 待核实 |
| [F_86_swarmflow-verify-primitive](agent_teams/F_86_swarmflow-verify-primitive.md) | F | Swarmflow 验证原语 verify()：把任务验收机制抽象为可脚本调用的原语 | sodawlh | 待核实 |
| [F_87_swarmflow-run-id-isolation-and-dual-budget](agent_teams/F_87_swarmflow-run-id-isolation-and-dual-budget.md) | F | Swarmflow run_id 隔离、缓存重建与双层 Budget | chenchunzhou | 待核实 |
| [F_88_swarmflow-relaunch-kind-and-seal-pause-semantics](agent_teams/F_88_swarmflow-relaunch-kind-and-seal-pause-semantics.md) | F | Swarmflow relaunch_kind 信号与 seal/pause 终态语义 | chenchunzhou | 待核实 |
| [F_89_team-shared-deliverables-outputs](agent_teams/F_89_team-shared-deliverables-outputs.md) | F | F_89：团队共享产物目录（outputs）与 .team 路由废止 | hwxiajing | 待核实 |
| [F_94_external-harness-protocol](agent_teams/F_94_external-harness-protocol.md) | F | Third-party Agent Harness Protocol | alan_cheng | 待核实 |
| [F_95_dsh-external-harness-adapter](agent_teams/F_95_dsh-external-harness-adapter.md) | F | DSH External Harness Adapter | 待确认 | 待核实 |
| [F_96_protocol-harness-providers-and-member-migration](agent_teams/F_96_protocol-harness-providers-and-member-migration.md) | F | Protocol Harness Providers 与 Claude Code / Codex 成员迁移 | alan_cheng | 待核实 |
| [F_96_swarmflow-worker-name-stability-and-isolation-sig](agent_teams/F_96_swarmflow-worker-name-stability-and-isolation-sig.md) | F | Swarmflow worker 成员名稳定化与 isolation 入签名 | hwxiajing | 待核实 |
| [F_97_native-harness-protocol-adapter](agent_teams/F_97_native-harness-protocol-adapter.md) | F | NativeHarness 公共协议适配 | alan_cheng | 待核实 |
| [F_98_native-checkpoint-and-endpoint-recovery](agent_teams/F_98_native-checkpoint-and-endpoint-recovery.md) | F | NativeHarness 冷恢复与原端点重连恢复 | alan_cheng | 待核实 |
| [F_99_dsh-composition-capabilities](agent_teams/F_99_dsh-composition-capabilities.md) | F | DSH 启动能力适配与 SDK 升级 | alan_cheng | 待核实 |

<a id="module-harness"></a>

## harness

| ID / 文档 | 类型 | 标题 | 作者 | 关联 D |
|---|---|---|---|---|
| [F_01_ask-user-otel-events](harness/F_01_ask-user-otel-events.md) | F | F_01 ask_user 跨中断 OTel 事件 | alan_cheng | 待核实 |
| [F_01_task-scoped-web-research](harness/F_01_task-scoped-web-research.md) | F | F_01 任务级 Web 检索配置 | l_x_d | 待核实 |
| [F_02_configured-paid-search](harness/F_02_configured-paid-search.md) | F | F_02 Configured Paid Search | m056838700 | 待核实 |
| [F_02_genai-semconv-tool-spans](harness/F_02_genai-semconv-tool-spans.md) | F | GenAI 工具 Span 标准化 | alan_cheng | 待核实 |
| [F_03_harness-providers-and-manifest-factory](harness/F_03_harness-providers-and-manifest-factory.md) | F | Harness Providers、DeepAgent IO Adapter 与 Manifest 工厂 | alan_cheng | 待核实 |
| [F_04_authoritative-terminal-stream](harness/F_04_authoritative-terminal-stream.md) | F | F_04 Authoritative Terminal Stream | m056838700 | 待核实 |
| [F_04_tool-result-llm-rendering](harness/F_04_tool-result-llm-rendering.md) | F | 工具结果面向模型的纯文本渲染 | alan_cheng | 待核实 |
| [F_05_browser-task-integrity](harness/F_05_browser-task-integrity.md) | F | F_05 Browser Task Integrity | m056838700 | 待核实 |
| [F_05_claude-turn-boundary-from-delivery-receipts](harness/F_05_claude-turn-boundary-from-delivery-receipts.md) | F | F_05 Claude Turn Boundaries from Delivery Receipts | alan_cheng | 待核实 |
| [F_06_browser-execution-and-completion](harness/F_06_browser-execution-and-completion.md) | F | Browser Execution and Completion Boundaries | m056838700 | 待核实 |
| [F_06_opt-in-stream-task-lifecycle](harness/F_06_opt-in-stream-task-lifecycle.md) | F | F_06 可选流式后台任务生命周期 | 待确认 | 待核实 |
| [F_07_browser-jev-policy](harness/F_07_browser-jev-policy.md) | F | Browser Jev Policy with LLM Fallback | 待确认 | 待核实 |
| [F_07_session-checkpointer-injection](harness/F_07_session-checkpointer-injection.md) | F | F_07 Session 级 checkpointer 注入 | 待确认 | 待核实 |
| [F_07_third-party-harness-provider-packages](harness/F_07_third-party-harness-provider-packages.md) | F | 第三方 Harness Provider 包：entry point 发现与生成 skill | alan_cheng | 待核实 |
| [F_08_browser-jev-handover](harness/F_08_browser-jev-handover.md) | F | Browser Jev Segmented Handover | 待确认 | 待核实 |
| [F_08_provider-owned-model-config](harness/F_08_provider-owned-model-config.md) | F | Provider 自有的模型映射：`ModelChoice` + `model_config` | alan_cheng | 待核实 |
| [F_09_auth-fallback-as-a-protocol-capability](harness/F_09_auth-fallback-as-a-protocol-capability.md) | F | 认证回退做成协议能力：`AUTH_FALLBACK` + 骨架统一流程 | alan_cheng | 待核实 |
| [F_09_browser-runtime-phase-contract](harness/F_09_browser-runtime-phase-contract.md) | F | Browser runtime phase contracts and verified handover | 待确认 | 待核实 |
| [F_10_browser-runtime-simplification](harness/F_10_browser-runtime-simplification.md) | F | Browser runtime simplification and shared execution facts | 待确认 | 待核实 |
| [F_10_hot-replacing-installed-providers](harness/F_10_hot-replacing-installed-providers.md) | F | 已安装 provider 的热替换：按 RECORD 指纹重新导入 | alan_cheng | 待核实 |
| [F_11_browser-p0-closure](harness/F_11_browser-p0-closure.md) | F | Browser P0 closure after runtime simplification | 待确认 | 待核实 |
| [F_12_browser-jev-shared-observation](harness/F_12_browser-jev-shared-observation.md) | F | Shared observation and bounded Jev coverage after September 24 replay | 待确认 | 待核实 |
| [F_13_browser-local-decision-loop](harness/F_13_browser-local-decision-loop.md) | F | Browser local decision loop and shared observation lifecycle | 待确认 | 待核实 |
| [F_14_browser-model-usage-summary](harness/F_14_browser-model-usage-summary.md) | F | Browser model usage at task completion | 待确认 | 待核实 |
| [F_15_browser-jev-decision-context](harness/F_15_browser-jev-decision-context.md) | F | Browser Jev decision context and handover repairs | 待确认 | 待核实 |
| [F_16_browser-lean-guards](harness/F_16_browser-lean-guards.md) | F | Browser lean guards: general guarantees instead of special cases | 待确认 | 待核实 |
| [F_17_browser-runtime-reduction](harness/F_17_browser-runtime-reduction.md) | F | Browser runtime reduction | 待确认 | 待核实 |
| [F_18_browser-receipts-and-local-continuity](harness/F_18_browser-receipts-and-local-continuity.md) | F | Browser receipts, observation reuse and local continuity | 待确认 | 待核实 |
| [F_19_browser-observation-first-results](harness/F_19_browser-observation-first-results.md) | F | Browser observation-first results | 待确认 | 待核实 |
| [F_20_react-iteration-limit](harness/F_20_react-iteration-limit.md) | F | F_20 ReAct 迭代耗尽后的结构化结果 | openJiuwen-bot | 待核实 |
| [F_21_browser-decision-observation-handoff](harness/F_21_browser-decision-observation-handoff.md) | F | Browser decision observation and local handoff | 待确认 | 待核实 |
| [F_21_cua-desktop-subagent](harness/F_21_cua-desktop-subagent.md) | F | cua_agent desktop subagent | kwangyyinc | 待核实 |
| [F_22_agent-template-card-and-async-loader](harness/F_22_agent-template-card-and-async-loader.md) | F | AgentTemplate 卡片与异步加载器 | alan_cheng | 待核实 |
| [F_22_browser-receipts-and-local-recovery](harness/F_22_browser-receipts-and-local-recovery.md) | F | Browser receipts and local recovery | 待确认 | 待核实 |
| [F_22_cli-jiuwen-memory-rail-mount-and-switch](harness/F_22_cli-jiuwen-memory-rail-mount-and-switch.md) | F | F_22 CLI 挂载 JiuwenMemoryRail 与启用开关 | huangyuzhe | 待核实 |
| [F_23_browser-reader-admission-and-stale-recovery](harness/F_23_browser-reader-admission-and-stale-recovery.md) | F | Browser reader admission and stale observation recovery | 待确认 | 待核实 |
| [F_23_progressive-tool-discovery-metadata](harness/F_23_progressive-tool-discovery-metadata.md) | F | 渐进式工具发现元数据 | MengHan18 | 无独立 D：复用现有渐进式工具发现架构，仅增加向后兼容的卡片元数据扩展点 |
| [F_24_browser-dispatch-facts-and-local-recovery](harness/F_24_browser-dispatch-facts-and-local-recovery.md) | F | Browser dispatch facts and local recovery | 待确认 | 待核实 |
| [F_25_browser-local-capabilities-and-recovery](harness/F_25_browser-local-capabilities-and-recovery.md) | F | Browser local capabilities and recovery | 待确认 | 待核实 |
| [F_26_browser-fact-handoff-and-stream-diagnostics](harness/F_26_browser-fact-handoff-and-stream-diagnostics.md) | F | Browser fact handoff and stream diagnostics | ShowHsiang | 待核实 |
| [F_26_prompt-attachment-event-agent-loop](harness/F_26_prompt-attachment-event-agent-loop.md) | F | Prompt Attachment Agent Loop 事件接入 | yangzequ | 待核实 |
| [F_27_browser-local-intent-and-reader-decisions](harness/F_27_browser-local-intent-and-reader-decisions.md) | F | Browser local intent continuity and reader decisions | ShowHsiang | 待核实 |
| [F_27_tool-registration-event-bridge](harness/F_27_tool-registration-event-bridge.md) | F | tool.register 启动工具登记桥接 | 待确认 | 待核实 |
| [F_28_browser-source-and-local-continuity](harness/F_28_browser-source-and-local-continuity.md) | F | Browser source retention and local continuity after develop integration | ShowHsiang | 待核实 |
| [F_28_subagent-registration-event-bridge](harness/F_28_subagent-registration-event-bridge.md) | F | agent.register 启动 SubAgent 登记桥接 | 待确认 | 待核实 |
| [F_29_browser-shared-state-and-source-delivery](harness/F_29_browser-shared-state-and-source-delivery.md) | F | Browser shared-state lifecycle and complete retained-source delivery | ShowHsiang | 待核实 |
