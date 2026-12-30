---
id: B_20261225_1355_team-turn-root-request-id-adx-identity
title: Team 周期 root 复用、请求身份缺失与 ADX 客户端身份传播修复
type: B
author: yanzidi
author_email: yanzidi@huawei.com
modules:
- openjiuwen/agent_teams/observability
- openjiuwen/agent_teams/agent
- openjiuwen/agent_teams/runtime
- openjiuwen/core/runner
- openjiuwen/extensions/observability
- openjiuwen/extensions/sys_operation/sandbox
- openjiuwen/harness/observability
files:
- openjiuwen/agent_teams/observability/span_context.py
- openjiuwen/agent_teams/observability/setup.py
- openjiuwen/agent_teams/observability/rail.py
- openjiuwen/agent_teams/observability/monitor_handler.py
- openjiuwen/agent_teams/agent/team_agent.py
- openjiuwen/agent_teams/agent/stream_controller.py
- openjiuwen/agent_teams/runtime/background_task_controller.py
- openjiuwen/agent_teams/runtime/manager.py
- openjiuwen/core/runner/team_runner.py
- openjiuwen/extensions/observability/semconv.py
- openjiuwen/extensions/observability/output_text.py
- openjiuwen/extensions/observability/callback_handler.py
- openjiuwen/extensions/observability/span_context.py
- openjiuwen/extensions/observability/trajectory_events.py
- openjiuwen/harness/observability/rail.py
- openjiuwen/harness/observability/run_span.py
- openjiuwen/extensions/sys_operation/sandbox/providers/adx.py
- tests/unit_tests/agent_teams/observability/test_team_trace_identity.py
- tests/unit_tests/extensions/sys_operation/sandbox/test_adx_identity_headers.py
designs: []
design_note: 普通缺陷修复；沿用 S_14 与 AC-2/AC-3/AC-4 契约，无独立设计
---

# Team 周期 root、请求身份与 ADX 客户端身份修复记录

## 现象与影响

- Team 多轮运行只导出一个 root 或无 root：`finalize_trace` 只读 ContextVar 绑定，跨 task 收尾取不到 root；长驻 stream 跨 turn 复用同一 recording root；organization/interact 路径创建的 root 不能保证结束。
- Team root、agent、tool、LLM、事件与 trajectory context span 缺少 gateway 外部请求 ID；LLM span 用 `openjiuwen.request.id` 承载内部 call id，与外部请求 ID 混装。
- agent-core 的 ADX 客户端未发送 `X-AgentOS-Parent-Request-Id`/`X-AgentOS-Session-Id`/稳定操作请求 ID，CLIENT span 缺 `environment.id`/会话/父请求/响应 request id；create 无环境名/响应 environment id；冲突恢复重试错误复用已被 ADX 缓存的 create request id；继承上下文中的已结束 span 可能污染身份。

## 根因与修复决策

1. **Team root 生命周期**：`get_or_create_team_span` 支持 `run_context` 与 `isolated`；`ensure_team_root` 负责创建/轮换；`finalize_trace(session_id, expected_span)` 按 session registry 解析并可跨 task 收尾，关闭 monitor task spans、flush 子 span；`finalize_trace` 拒绝结束属于其他 team 的 root，并容忍无 attributes 的非 recording expected span。各 runner（stream/run/org/interact）仅在确实 attach 后收尾，reject 激活不触碰活跃 root；低层 `TeamRuntimeManager.run_organization_turn` 同样在 finally 收尾 Team root；interact 仅在三元（成员、task board、后台 run、pending interrupt）均空闲且新 route request id 时才轮换，轻量/无效交互不建 root，失败时清理本次新建 root；idle 标记在无 pending interrupt、无 active background run 时以 `flush=False` 收尾，避免在事件循环同步 force flush；stream/run 在 ready 前挂载首轮 root。
2. **请求身份与 LLM 拆分**：新增 `openjiuwen.gateway.request_id`、`openjiuwen.llm.request.id`、`enduser.id`；Team root 从 `RunContext.extra["jiuwenswarm.session_messaging_route.v1"]` 读取 `request_id/user_id`，写 gateway/request/run/enduser 属性；root 属性沿 agent/tool/LLM/event/trajectory context span 复制；LLM span 保留 `openjiuwen.request.id=call_id` 兼容语义并另写 `openjiuwen.llm.request.id`，外部 ID 写 gateway 字段（包括仅存在旧 `openjiuwen.request.id` 的 root 回退），并在属性驱逐后恢复 gateway/enduser。
3. **Team rail 与 monitor**：Team rail 从 `build_context.role`、build context team backend、execution subject、team root 解析 NativeHarness 身份，修正输出 stamping 与后台 root 创建；`extract_output_text` 将 `TeamOutputSchema`/结果 mapping 解包为答案文本，root 输出不再写对象 repr；仍在运行中的 Team 收到重叠 turn 时沿用共享 root，但按该 round 的 `run_context`（无 route 的成员 round 用本 session 最近活跃 route）覆盖 agent/Step/tool/LLM 子 span 的 request/run/enduser 属性；monitor 事件/task span 复制 root 身份，不为迟到事件私建未收尾 root。
4. **ADX 客户端**：`_trace_headers` 在 active client span 内解析当前 recording session/external request id 并发送 `X-AgentOS-Session-Id`/`X-AgentOS-Parent-Request-Id`；`_adx_request` 为 create/delete/invoke/state 发送稳定 `X-Request-Id`/`X-ADX-Request-ID`，invoke 重试复用同一操作 ID，resume 保留 `resume-*`，create 冲突恢复重试使用新操作 ID 避开 ADX 完成缓存；CLIENT span 写 `environment.id`/`adx.environment_id`/`environment.name`/`gen_ai.conversation.id`/`parent_request_id`/`adx.request_id`，解析响应 header/body requestId 与 create 结果 environmentId；身份解析只看 recording span，头部值拒绝非可见 ASCII。

## 回归证据与适用范围

- 验证对象：本 PR 分支（源 commit `a83e78c8b` cherry-pick 到 `develop`，并 rebase 到 `53e23602d`）的本地工作区；Linux WSL Ubuntu 24.04，Python 3.12。
- ADX 沙盒（本分支）：`pytest tests/unit_tests/extensions/sys_operation/sandbox/test_adx_identity_headers.py tests/unit_tests/extensions/sys_operation/sandbox/test_adx_trace_create.py`：`28 passed`。
- Team 轨迹与身份（本分支）：`pytest tests/unit_tests/agent_teams/observability/test_team_trace_identity.py`：`25 passed`。
- 可观测性与 Team 管理（本分支）：`pytest tests/unit_tests/agent_teams/runtime/test_manager.py tests/unit_tests/agent_teams/observability/test_observability.py`：`87 passed`；`pytest tests/unit_tests/harness/observability/test_run_span.py tests/unit_tests/agent_teams/observability/test_team_root_session_registry.py`：`21 passed`。
- 回调/轨迹/Harness 与成员运行（本分支）：`pytest tests/unit_tests/extensions/observability/test_callback_handler.py tests/unit_tests/extensions/observability/test_trajectory_events.py tests/unit_tests/harness/observability/test_rail.py`：`90 passed`；`pytest tests/unit_tests/agent_teams/agent/test_member_activity.py tests/unit_tests/agent_teams/test_stream_controller.py tests/unit_tests/agent_teams/test_runner_team_runtime.py`：`138 passed`。
- 合计：上述定向回归 `389 passed`。CI UT 报告（commit `cc386a181`，pytest-html，2026-12-28 10:52）：`33413 passed / 553 skipped / 0 failed / 0 errors / 1 expected failure`；唯一非通过项为既有 strict xfail `tests/unit_tests/agent_teams/reliability/test_detectors.py::test_repeat_detector_preserves_interleaved_parallel_calls`（RepeatToolCallDetector 已知缺陷，与本修复无关）。报告内未见本次改动相关测试失败；首次门禁失败原因未能从该报告定位，本地定向测试亦未复现。
- 新增/增强回归覆盖：route 身份写入与无 route 不继承；跨 task finalize 与 monitor task span 清理；reject 并发运行不结束活跃 root；interact 空闲轮换与忙碌/待审批/后台不轮换；失败 interact 清理新建 root；轻量 payload 不建 root；Team rail NativeHarness 团队/角色/输出 stamping（答案文本解包，不写对象 repr）与后台 root；低层 organization turn root finalize；重叠 turn 的 Leader/Step/teammate 身份覆盖与活跃 route 清理；LLM 内部/外部请求 ID 拆分、旧 root 回退与驱逐恢复；monitor/trajectory 身份复制；ADX 身份头、重试稳定/恢复新 ID、resume 保留、响应/环境 id、文件请求、已结束 span 不污染与非法头值过滤。
- 范围与限制：仅本地单测，未在 1.94.217.10 部署验证，未重放 152 Tempo fixture；同 session 并行多 Team 仍受 session 级单 root registry 限制（本次仅保证不跨 team 结束 root，严格隔离需 root registry 按 `(team, session)` 键化）；仍在运行的 Team 收到重叠新 turn 时共享当前 root（单 session registry 不保留两个 recording root），仅通过 route/活跃 route 覆盖子 span 身份与 turn 归属；外部 CLI/Swarmflow 轨迹 recorder 的 member turn root 身份不在本次改动范围；AC-3 的跨仓库验证需与 jiuwenswarm JWS-3/JWS-4（首轮 root/context、turn/环境上下文）和 ADX DX-4 接收端同批。
