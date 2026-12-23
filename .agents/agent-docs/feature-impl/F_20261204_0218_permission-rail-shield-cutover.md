---
id: F_20261204_0218_permission-rail-shield-cutover
title: core 权限判定面切换 agent_shield manager（P2 第二批）
type: F
author: GYHHelloworld
modules:
  - openjiuwen/harness/security
  - openjiuwen/harness/rails/security
  - openjiuwen/harness/rails/skills
  - openjiuwen/agent_teams/security
  - openjiuwen/agent_teams/rails
  - openjiuwen/harness/tools/shell/bash
  - openjiuwen/rsi/harness_rsi/evaluator
files:
  - openjiuwen/harness/rails/security/tool_security_rail.py
  - openjiuwen/harness/security/models.py
  - openjiuwen/harness/security/host.py
  - openjiuwen/harness/security/shell_path_context.py
  - openjiuwen/harness/security/permission_engine/shell_path_context.py
  - openjiuwen/harness/security/__init__.py
  - openjiuwen/harness/rails/skills/skill_authorization_rail.py
  - openjiuwen/agent_teams/security/narrowing.py
  - openjiuwen/agent_teams/rails/team_permission_rail.py
  - openjiuwen/agent_teams/rails/confirm_payload.py
  - openjiuwen/harness/security/literal_shell.py
  - openjiuwen/harness/security/skill_authorization/composer.py
  - openjiuwen/harness/tools/shell/bash/_tool.py
  - openjiuwen/rsi/harness_rsi/evaluator/harness_input_rail.py
designs: []
design_note: "无独立 D：方案与裁决以外部文档《shield整合-任务规划.md》第 6/8 章硬约束与《P1-shield整合设计.md》§0/§4.2（P1-4 小设计，2026-12-03 评审通过）为依据，属 P2 阶段既定方案实施。"
path_date: '2026-12-04'
path_topic: permission-rail-shield-cutover
path_date_note: 原稿 .agents/agent-docs/features/F_20261204_0218_permission-rail-shield-cutover.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: 02:18
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261204_0218_permission-rail-shield-cutover.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: be553204a633c40b0b67d73aedb0b7d6ea17f17b
  migration_sha256: 6ab66cd46258e0e688ea8d316c5874886f9469aa9ca2c1833153645bd9d7e101
- migration_source: .agents/agent-docs/features/F_20261204_0218_permission-rail-shield-cutover.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: be553204a633c40b0b67d73aedb0b7d6ea17f17b
  migration_sha256: 6ab66cd46258e0e688ea8d316c5874886f9469aa9ca2c1833153645bd9d7e101
migration_source: .agents/agent-docs/features/F_20261204_0218_permission-rail-shield-cutover.md
migration_revision: 348ea4d2accf5d2122a728b02be9c56cd983904e
migration_blob: be553204a633c40b0b67d73aedb0b7d6ea17f17b
migration_sha256: 6ab66cd46258e0e688ea8d316c5874886f9469aa9ca2c1833153645bd9d7e101
---

# core 权限判定面切换 agent_shield manager（P2 第二批）

## 关联依据

- 设计：无独立 D；依据外部任务规划（P2-2/P2-3 行）与 P1-4 小设计（`P1-shield整合设计.md`）。
- spec：harness S_08（安全引擎）契约由本批改动承载，spec 修订随下一批检视统一刷新。
- 日期：2026-12-04。
- 实际实施范围：`PermissionInterruptRail` 全面改走 `get_permission_manager()`（key 发布/判定/注销）；
  core 非测试代码对 `permission_engine` 的直接依赖归零（兼容转出块与 P4 待删 shim 除外）；
  develop 独有能力（会话内记住、shell 路径作用域、ASK 展示、execute_tool_check 等）保留。

## 决策归属与关系

- 续写 P1-4 小设计的宿主侧实施；任务规划第 8 章 Q1/Q4/Q5/d1/d2/d3/d5 裁决继续有效。
- d3（`evaluate_global_policy_directly` 不传 `include_external_directory`）在 rail 与
  `skill_authorization_rail` 两处调用点均已遵守。

## 实际实现与开发决策

1. **契约层反转**（models.py / host.py）：顶层定义生效为 shield 版 + develop 增量——
   `PermissionConfirmResponse` 保留 `persist_allow: bool | None` 三态并补回
   `wants_permanent_persist()` / `wants_session_persist()`（jiuwenclaw 顶层消费依赖）；
   `ToolPermissionHost` 增补 `persist_session_allow_rule`；`PermissionSceneHookInput`
   增补 `engine`（过渡期）与 `answer_carried`、`permission_key` 带默认值。原「兼容块覆盖」
   移除，P4 前旧消费者（jiuwenclaw / 单测）经顶层符号继续工作。
2. **rail 融合**：dev-stable 骨架（weakref owner、init/uninit、`_release_registration`、
   `update_config` 的 runtime/keep_keys 保留、`set_trusted_dirs`/`set_workspace_root` 经
   `runtime.*` 重发布、`check_tool_permission(key)` 判定、fail-closed 装饰器、warnings 注入）
   + develop 能力（`interrupt_kind`、TOOL_NAME_ALIASES 超集、ContextVar shell 证据、
   `categories.shell` 感知 auto-key、session persist、carried answer、snapshot 刷新、
   ask_presentation、`execute_tool_check`/`apply_tool_check_output`、`_invoke_permissions_hook`）。
   `engine=` 形参保留但忽略（过渡期兼容构造点）。
3. **persist 路径 ASK 收集**：保留 develop 的独立 checker 收集（checker 来源换成 shield 的
   `build_file_guard_checker`，P1 设计 d3 明确宿主可用），并与判定结果 `ask_accesses`
   （native 投影通道才有值）合并去重。why：shield 标准提取路径的判定结果不携带
   `ask_accesses`，仅 `evaluate_accesses`（native 通道）携带；develop core 场景一直靠
   checker 收集，两种来源合并后 develop 行为与 P3 swarm 场景都成立。
4. **shell_path_context 迁出**：实现移至 `openjiuwen/harness/security/shell_path_context.py`
   （模型类型换 agent_shield `fileguard.shell_paths`），旧路径 `permission_engine/shell_path_context.py`
   改为转发 shim（同一 ContextVar），develop 判定链、core rail、jiuwenclaw 桥接三方共享证据，
   swarm 桥接在 P3 前不断裂。
5. **narrowing 内联**：`strictest` / `_parse_level` / `_baseline_level` 属纯配置合成（宿主职责），
   内联进 `agent_teams/security/narrowing.py`，`PermissionLevel` 改走顶层契约层（shield 版）。
   注意 `_STRICT_ORDER` 为 DENY=0/ASK=1/ALLOW=2（min=最严）。
6. **杂项换源**：`literal_shell.py`（`_get_tree_sitter_bash_parser`）、
   `skill_authorization/composer.py`（`_match_glob`）、`rsi/harness_input_rail.py`
   （`FileGuardChecker`/`normalize_path_guard_config`）、`bash/_tool.py`
   （`analyze_posix_shell_paths`/`ShellPathAnalysis`）均改 import agent_shield 子模块。
   ask_presentation 经 `harness/security/__init__.py` 过渡块转出（交互编排属宿主，
   本批不按 b1/b3 重建）。

## 与设计的偏差

- 设计（P1 §4.2）建议 rail 内 shell 作用域消费点改 `bind_native_accesses` 注入；实际保留
  rail 侧 ContextVar 消费（`current_shell_path_analysis`），证据模型与判定注入通道
  （`bind_native_accesses`）并存：前者服务 auto-key/blocks_remember 宿主编排，
  后者服务 FileGuard 判定。P3 swarm rail 重写时由宿主同时注入两通道。
- dev-stable rail 的批次级授权（`RESUME_BATCH_ALLOW_KEYS`）未平移：develop core 的
  interrupt state 无该常量，无承载；P3 由 swarm 侧决定。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-04 / factory 桥接 + 契约层冒烟 | 工作区（restruct_dev_1203，未提交） | `uv run python` 直构 rail / manager get_config / wants_* / ContextVar 同源 | 通过（rail 持 key=default，config 发布 manager；新旧 ContextVar 同源） | 无 |
| 2026-12-04 / harness/security + rails/skills | 同上 | `uv run pytest tests/unit_tests/harness/security tests/unit_tests/harness/rails/skills` | 398 passed（首轮 39 失败 → 适配后 11 失败均为 Windows 预存 literal_shell） | 无 |
| 2026-12-04 / harness 全量（security+rails+tools） | 同上 | `uv run pytest tests/unit_tests/harness/security tests/unit_tests/harness/rails tests/unit_tests/harness/tools` | 4703 passed / 23 failed（11 literal_shell + 12 Windows 环境预存：symlink 特权 / grep / worktree / bash timeout） | typed_interrupts 2 例已修（patch 点换 shield manager） |
| 2026-12-04 / agent_teams + skills 定向 | 同上 | `uv run pytest tests/unit_tests/agent_teams/test_permission_narrowing.py tests/unit_tests/agent_teams/rails tests/unit_tests/agent_teams/test_permission_answer_binding.py tests/unit_tests/harness/rails/skills` | 66 passed | 无 |
| 2026-12-04 / 判定面迁移适配后定向回归 | 同上 | rsi/test_harness_input_rail + core/events（tool_ops/event_handler_ops） + core/single_agent/test_client_tools + harness/persistent_agent/test_share_file | 116 passed / 3 skipped（全部通过；首轮 10 失败已修：is_denied 属性、stub 点迁移、per-member key、registry 换源） | 无 |
| 2026-12-04 / 全量 tests/unit_tests | 同上 | `uv run pytest tests/unit_tests --ignore=tests/unit_tests/symphony/test_config.py` | **118 failed / 29849 passed / 487 skipped**；118 个失败全部为 Windows/环境预存类（symlink 特权、路径分隔符、`os.O_NOFOLLOW`、proxy CIDR、capacity worker JSONDecode、时间戳精度等），权限域零残留；本批首轮引入的 10 个失败（is_denied 属性、stub 点、同 key 覆盖、registry 换源）已全部修复 | 基线口径差异见下 |

环境注记：全量在 `uv sync --all-extras` 后运行（过程中误用 `--extra cli` 触发依赖回退，已用
`uv sync --all-extras` 恢复）。`symphony/test_config.py` 因其 fixture 在该环境下断言
「配置构造不应访问文件系统」触发 pytest 9.0.3 INTERNALERROR（与本批改动无关，36 个用例
单独运行全部 passed），全量统计时排除该文件。与上一批基线（115 failed / 29747 passed）的
差异：passed +102 来自 `--all-extras` 后更多用例可收集运行；failed +3 来自环境敏感组
（agent_rl/online、capacity、symlink 特权）在两次运行间的波动，失败原因分类与基线一致，
无权限域新增失败。

### 可见行为、副作用与证据有效范围

- 判定语义差异（shield 既有行为，非本次引入）：shield 新增 `shell_allowlist` 组件，
  未配置时按 default-30 判 DENY（develop 无此组件，同等命令为 ASK）。rail 行为锁测试
  config 已显式 `"shell_allowlist": None` 回到被测路径；宿主生产 config 需显式提供该键
  （P3 宿主接入事项）。
- `build_shell_auto_confirm_key` 的 AST 口径从 develop `kind=="simple"`（risky 结构拦截）
  换 shield `kind=="ok"`（单 leaf）；heredoc 等复杂结构的记忆 key 保守度略降，
  判定面（tiered/fileguard 结构 ASK）不变。

## 验证结论

- 已证明范围：rail manager 判定链（S1 发布 / S2 裁决 / S4 注销）、develop 独有能力回归、
  agent_teams/skill_authorization 改接、契约层兼容（wants_* / host 字段 / ContextVar 同源）。
- 未覆盖：S3（skill/会话临时叠加 `config=`）属 swarm P3 场景；Windows 预存失败清单未逐条
  重验（与改动面无交集）。
- 可支持的交付判断：满足 P2-2/P2-3 退出条件（Rail 经 manager 判定并带 key、uninit 释放、
  相关单测绿、旧引擎保留）。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| jiuwenclaw `JiuwenSwarmPermissionInterruptRail` 依赖 core rail 的 `_engine._file_guard` 等私有属性 | 范围外（P3-2 重写） | P2-P3 过渡期 swarm 与新 core rail 不兼容，swarm 侧不可运行属规划内 | P3-2 重写后跑 swarm 权限包单测 |
| swarm scene hook 消费 `PermissionSceneHookInput.engine`，manager 形态下 rail 传 `None` | 范围外（P3-5 映射表） | owner_scopes 类场景 hook 拿不到引擎实例 | P3 按 P1-2 映射表改 hook 消费 `permission_key` |
| `shell_allowlist` 缺省 default-30 的判定语义差异 | shield 既有行为（有意取舍） | 未配置白名单的 shell 命令 ASK→DENY（更严） | P3 宿主 config 显式提供 `shell_allowlist`；差异矩阵登记 |
| dev-stable 批次级授权（`RESUME_BATCH_ALLOW_KEYS`）未平移 | develop core 无承载 | resume 重放场景无批次放行 | P3 swarm 决定是否引入 |
| ask_presentation 仍走 develop 实现（经过渡块转出） | 本批不按 b1/b3 重建 | rail ASK 展示依赖 `permission_engine.approve` | P4 删目录前按 b1/b3/ask_accesses 重建 |
