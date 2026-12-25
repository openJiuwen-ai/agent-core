---
id: F_20261214_1055_swarmflow-external-expert-workers
title: Swarmflow 外部运行时专家执行
type: F
author: wangcan103
author_email: wangcan103@huawei.com
modules:
- swarmflow
files:
- openjiuwen/agent_teams/workflow/backends/team_worker_backend.py
- openjiuwen/agent_teams/workflow/backends/avatar_session_backend.py
- openjiuwen/agent_teams/workflow/backends/expert_specs.py
- openjiuwen/agent_teams/workflow/engine/primitives.py
- openjiuwen/agent_teams/tools/locales/descs/cn/workflow/swarmflow.md
- openjiuwen/agent_teams/tools/locales/descs/en/workflow/swarmflow.md
- tests/unit_tests/agent_teams/workflow/test_external_experts.py
- tests/unit_tests/agent_teams/workflow/test_worker_backend.py
- tests/unit_tests/agent_teams/tools/test_swarmflow_locales.py
designs: []
design_note: 移植用户已在当前会话确认的本地外部专家补丁；本仓未新建独立 D，未将外部文档标识冒充已登记设计。
migration_source: .agents/agent-docs/features/F_20261214_1055_swarmflow-external-expert-workers.md
migration_revision: 66d288902fbe1ab8efa252830ea83a732feedf1f
migration_blob: 998e6890303da0c09272ac0f0eefa407b754d435
migration_sha256: b6cccff4a4417754283c3f4401e019a268254af0605b05d675653216d2212a65
---

# Swarmflow 外部运行时专家执行

## 关联依据与范围

- 日期：2026-12-14。
- 契约：[S_18](../specs/agent_teams/S_18_swarmflow-engine-and-worker.md)，专家 worker 不变量 9。
- 历史决策：[F_118](F_20261014_swarmflow-agent-template-expert-worker.md)。仅替代外部专家暂不支持的阶段限制，保留原生专家、成员校验、参数互斥和 journal 签名语义；历史验证事实不改写。
- 实施范围：单次 worker、多轮 avatar、外部 CLI 配置/技能合并、专家 persona、SDK 门禁、进度身份、模型首锁、缓存重放及 fork 接线。移植目标是当前 agent-core 源码，不复制安装包整文件、不改变依赖版本。

## 实际实现与决策

1. 延续 `options={"agent_template": "ux-designer"}`，不增加顶层关键字；参数白名单原本由 backend 提供。中英文工具正文与使用引导明确参数位置，给出单次和多轮示例及顶层误传的 `TypeError`。
2. 外部专家保留 `spec=None`，由模板声明的运行时决定执行器。复用 `merge_external_cli_config`、external worker 和 avatar 链路，不另造 provider 或绕开团队启用列表；缺运行时、SDK、模型不兼容或与 `agent_type` 冲突时在资源分配前失败，不降级为原生 worker。
3. 引擎仅调用可选 backend 钩子来解析实际身份，不导入 agent-teams 业务模块，也不把推导的 `agent_type` 写回 options，避免改变既有 journal 缓存键。
4. persona 与 worker 交付协议一起传给外部运行时；模型选项沿用三方规则，预算、终态释放与清理复用原链路。多轮会话在身份预留时保存 provider，支持全缓存父会话后续 fork；模型锁按实际外部运行时计算。
5. 将旧“外部专家不支持”测试更新为“运行时未启用时拒绝”；新增离线外部运行时替身测试与真实工具描述渲染检查，不删除原生专家和直传 `agent_type` 的基线覆盖。

## 实际执行与证据

当前候选为本特性文件所列路径的工作区差异。测试通过源码入口加载当前仓库，通过 `run_workflow` / worker backend / avatar manager 观察结果、事件、预算和清理；CLI 调用由可控替身承接，外部 SDK 检测也有缺依赖负向测试。

- 首轮：217 项通过、1 项失败；失败为旧 fixture 的 `external_cli=object()` 不包含 `cli_agent`，已改为真实 `ExternalCliAgentSpec`，未放宽生产校验或跳过测试。
- 修正后定向回归：`218 passed, 1 warning in 18.44s`。
- 环境：Windows，目标仓库 `.venv/Scripts/python.exe`，pytest 从目标仓库源码加载；CLI 为离线替身，未执行真实模型调用。
- 命令：

```powershell
.venv\Scripts\python.exe -B -m pytest tests/unit_tests/agent_teams/workflow/test_external_experts.py tests/unit_tests/agent_teams/workflow/test_worker_backend.py tests/unit_tests/agent_teams/workflow/test_avatar_session_backend.py tests/unit_tests/agent_teams/workflow/test_agent_session_model_lock.py tests/unit_tests/agent_teams/workflow/test_external_fork.py tests/unit_tests/agent_teams/workflow/test_external_model.py tests/unit_tests/agent_teams/workflow/test_operator_options.py tests/unit_tests/agent_teams/workflow/test_journal.py tests/unit_tests/agent_teams/workflow/test_engine.py tests/unit_tests/agent_teams/tools/test_swarmflow_locales.py -q --override-ini addopts= -p no:cacheprovider -o log_cli=false --tb=short
```

覆盖外部专家的 Claude/Codex 单次执行、人设与技能配置合并、schema、预算、失败清理、未启用运行时/缺 SDK/错误模型/互斥参数的资源前拒绝、按需加载与事件身份、多轮会话/模型首锁/缓存后的 fork 与恢复、原生专家和原有 `agent_type`、journal 与 options、真实工具描述渲染及顶层关键字拒绝。

## 偏差、资料同步与已知遗留

- 在原本已确认补丁上补充明确的 `options.agent_template` 文案和相应回归，未扩展参数语义。
- 同步 S_18、F_118 的阶段限制和 workflow/AGENTS.md；保留既有文档作者，索引通过仓库同步工具生成。
- 旧 .venv 上的 152 项通过不作为本源码候选的通过证据；以本次实际执行结果为准。
- 未执行真实 Claude/Codex 登录、远程模型或前端端到端验证；离线结果只证明当前接线与状态行为。尚未提交、推送或执行独立代码检视；后续源码、依赖、装配与协议变化需重验受影响路径。

## 2026-12-14 索引内容保留修正

用户要求保留此前总索引中的旧目录。本次将原补丁中两份索引被删除的文本恢复，同时保留新增的外部专家记录；保留原作者和所有既有业务文档正文。该修正仅涉及索引和本记录，不改变已验证的运行时代码或测试。

按用户要求保留新旧目录，因此本次不执行会再次删除旧目录的写入同步。同步脚本本身未修改，后续全量重新生成仍可能清理旧目录；本次不宣称完整生成一致性检查通过。已核验修正后的索引同时包含修复前全部文本与本次新增文本，相对原业务补丁的两份索引均只有新增、没有删除。
