---
id: F_20261204_1224_permission-engine-p4-final-removal
title: P4 第二批收尾：ask_presentation 宿主化与 permission_engine 整目录删除
type: F
author: GYHHelloworld
modules:
  - openjiuwen/harness/security
  - openjiuwen/harness/rails/security
files:
  - openjiuwen/harness/security/ask_presentation.py
  - openjiuwen/harness/security/__init__.py
  - openjiuwen/harness/security/patterns.py
  - openjiuwen/harness/security/host.py
  - openjiuwen/harness/rails/security/tool_security_rail.py
designs: []
design_note: "无独立 D：主 agent 裁决走方案 a（ask_presentation 原样迁宿主侧换 shield 数据源），延续 F_20261204_1005 的既定删除清单。"
path_date: '2026-12-04'
path_topic: permission-engine-p4-final-removal
path_date_note: 原稿 .agents/agent-docs/features/F_20261204_1224_permission-engine-p4-final-removal.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '12:24'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261204_1224_permission-engine-p4-final-removal.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 5163eb7efa075afd1c80e21edf072f2be9fa93b2
  migration_sha256: 879346b9c7a2c3c3e2ed8f568f6e411cffd7063081c8e14fc0b135f53e21a1d7
- migration_source: .agents/agent-docs/features/F_20261204_1224_permission-engine-p4-final-removal.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 5163eb7efa075afd1c80e21edf072f2be9fa93b2
  migration_sha256: 879346b9c7a2c3c3e2ed8f568f6e411cffd7063081c8e14fc0b135f53e21a1d7
migration_source: .agents/agent-docs/features/F_20261204_1224_permission-engine-p4-final-removal.md
migration_revision: 517d3dffb1a7368ed02e4a32b9d00109243743d0
migration_blob: 18820a511f3e5514d2edab74bf74e4c6cf2f15e9
migration_sha256: a8dd8dce1c72d8e009faedbc24518ba9e03bb72f911e5f4302c6aac6a787086f
---

# P4 第二批收尾：ask_presentation 宿主化与 permission_engine 整目录删除

## 关联依据

- 上批：[F_20261204_1005_permission-engine-p4-partial-removal](F_20261204_1005_permission-engine-p4-partial-removal.md)
  的停止项 1（ask_presentation）、停止项 3（patterns 过渡块）本批全部完成。
- 日期：2026-12-04。分支 restruct_dev_1203，未提交。
- 方案裁决：主 agent 选方案 a——ask_presentation 原样迁入 core 宿主侧，只换数据
  来源为 shield/契约层，不改 ASK 文案行为。

## ask_presentation 宿主化（方案 a）

新位置 `openjiuwen/harness/security/ask_presentation.py`（与 `shell_path_context.py`
同模式：宿主侧唯一事实源）。迁移为原样复制 + 依赖替换，文案与判定数据流不变：

| 引擎依赖 | 替换为 |
| --- | --- |
| `permission_engine.models.PermissionResult` | `openjiuwen.harness.security.models`（shield 版；无 findings 字段，getattr 防御降级到 matched_rule 路径，行为与引擎版一致） |
| `permission_engine.toolguard.tool_categories`（is_shell_tool / shell_tools_from_config） | `agent_shield.tool_permission.fileguard.tool_categories`（rail hint 已用此路径） |
| `permission_engine.toolguard.command_canonicalize.canonicalize_shell_command_for_permission` | `agent_shield.tool_permission.toolguard.command_canonicalize` |
| `permission_engine.netguard.net_guard.extract_fetch_url` | `agent_shield.tool_permission.netguard.component.extract_fetch_url`（差异：不做 `\\`→`/` 归一化、超长 URL 原样返回，仅影响展示字面量） |
| `permission_engine.fileguard.path_extract`（extract_shell_path_accesses / extract_accesses_native） | `agent_shield.tool_permission.fileguard.path_extract`（shield 版 `extract_accesses_native` 无 `include_cd_reads` 形参且不消费 analysis 候选集，见下方已知差异） |
| `permission_engine.shell_path_context.current_shell_path_analysis` | `openjiuwen.harness.security.shell_path_context`（宿主事实源） |

已知展示层差异（均只影响 ASK 文案里列出的访问清单，判定面不变，代码内注释标注）：
native analysis 在场时 shield 版 `extract_accesses_native` 走 shlex 全量抽取
（默认含 cd reads），且不以 `analysis.accesses`（file_io only）为候选、不按
`coverage == "complete"` 短路；ASK 摘要可能多列 cd 目录的 read 候选。

消费方切换：`tool_security_rail.py` 的 `_build_message` / `_build_interrupt_metadata`
改 import 新位置；`security/__init__.py` 删除 ask_presentation 过渡转出
（rail 是唯一消费方，顶层不再转出）。

## 删除清单与统计

- `openjiuwen/harness/security/permission_engine/` 整目录：26 个 .py
  （根 5 + approve 4 + fileguard 5 + netguard 3 + toolguard 7 + 各 `__init__.py`）。
- 5 个转发 shim：`core.py` / `checker.py` / `file_guard.py` / `shell_ast.py` /
  `tiered_policy.py`。
- `patterns.py` 过渡转出块删除：dev-stable 实现（approval_rules 转出 + 本文件
  matcher/persist）成为生效契约；`_WILDCARD_CHARS` 同步切换为引擎屏蔽集语义
  `[^;|&` `$()<>\\\n\r\x00]`（Issue #4814，`test_patterns.py` 行为锁恢复绿）。
- `host.py`：`PermissionSceneHookInput.engine` 字段保留，注释改为"字段恒为空、
  保留签名兼容"（jiuwenclaw policy_eval.py:211 显式传 engine=None，删字段会使其
  TypeError）。
- `models.py` shield 降级分支保留（上批验证仍成立）。
- 测试处置（27 个 import 引擎/shim 的文件）：21 个纯引擎测试删除；
  test_cua_agent.py 删 2 个引擎判定用例（os_control 规则为引擎专属语义）；
  test_ask_presentation / test_session_persist_hook / test_shell_path_context /
  test_permission_narrowing / test_native_interrupt_kinds 改造保留（改 import
  到 shield / 宿主侧，覆盖不砍）。

## 删除后核查

- `openjiuwen/` 内 `permission_engine` 引用仅剩 docstring/注释提及 7 处
  （skill_authorization_rail、security/__init__、shell_path_context、patterns、
  ask_presentation ×2、persistent_agent 设计文档）；非 docstring import = 0。
- `tests/` 内剩 2 处字符串提及（测试名/docstring）；tiered_policy shim import = 0。

## 行为差异与登记（本批新增 2 项）

1. **patterns matcher 生效面切换**：dev-stable allowlist 字符类（`[-\w \._/:"\'%+]`）
   不满足 Issue #4814 语义（中文/逗号/filename glob 被拒），已切回引擎屏蔽集。
   行为锁 `test_patterns.py` 全绿。
2. **persist 二次预检退化**：引擎版 `merge_permission_allow_rule_into_permissions`
   的 tiered 预检（仅当前判定为 ASK 才落规则）随引擎退场；agent_shield 判定入口
   （manager / engine）全部为 async，rail 同步 persist 路径无法原地复用，未引入
   私有 API 桥接。保障退化为判定层单层：persist 仅在 `resolve_interrupt` 的 ASK
   恢复分支触发，DENY 命令（如 shutdown，shield 判 `shell_allowlist:not_allowed`）
   不产生 ASK 卡片、无「记住」入口，persist 流程不可达。
   `test_builtin_deny_does_not_persist_session_allow` 改锁判定层 DENY 语义。
   遗留：若未来 shield 提供同步 tiered 评估入口，可在 `_persist_merged_allow`
   补回第二层预检。

另登记一处既有失败（非本批引入，stash 对照实验证明）：
`test_native_interrupt_kinds.py::test_skill_authorization_host_approval_lifecycle`
（2 个参数化）在 HEAD 测试 + 工作区生产代码（P2/P4 未提交改动）组合下即失败
（审批通过后 turn 提前结束、probe 未执行）；HEAD 生产代码下通过。根因在 P2
rail/harness 交互，本批以 `_SyncGateEngine` stub 维持测试可运行（rail 的 engine
注入路径要求同步 `evaluate_global_policy_directly`）。

## 跨仓跟进（jiuwenclaw 只读核查）

- jiuwenclaw **生产代码**（`jiuwenswarm/`）对引擎 / shim 零依赖：唯一命中
  `interface_deep.py:1795` 的 `init_permission_engine` 是其自定义 no-op 函数
  （返回 None），非引擎 import；`policy_eval.py` 的 `engine=None` 传参兼容
  （host.py 字段保留）。上批结论维持。
- jiuwenclaw **测试**有 4 处真实 import 将随本批删除失效，需其仓库适配
  （F_20261204_0808 已预告"届时复核"）：`tests/unit_tests/agentserver/
  permissions/` 下 `test_permission_runtime_contracts.py:33`（core shim →
  PermissionEngine）、`test_permission_storage_transaction.py:18`（tiered_policy
  shim → evaluate_tiered_policy）、`test_path_guard_exemptions.py:7`（引擎
  models → PermissionLevel）为模块级 import（collection error）；
  `test_native_path_alignment.py:451-452` 为子进程脚本内 import（运行时失败，
  同文件 676 行已有 importorskip 保护）。`test_remember_unavailable.py` 的
  importorskip 自动跳过，无需处理。

CUA os_control 规则（kill_app DENY 等）为旧引擎 `evaluate_tiered_policy` 专属
语义，agent_shield 判定层不消费 `match_type: "os_control"`（grep 零命中）；随
2 个引擎判定用例删除登记。生产影响面：CUA 桌面规则的判定兜底依赖判定层升级
（属 shield 侧功能缺口，非本批引入——P2 判定面切换后即已存在）。

## 验证证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-04 / ASK 文案关键路径 | 工作区（restruct_dev_1203，未提交） | `uv run pytest tests/unit_tests/harness/security/test_ask_presentation.py -q` | 22 passed（迁移后文案路径全绿；2 个用例因 shield slots PermissionResult / checker 不消费宿主 ContextVar 桥接改静态构造，见测试内注释） | 无 |
| 2026-12-04 / 删除前边界测试 | 同上 | 定向跑 5 个改造文件 | 60 passed（session_persist_hook / shell_path_context / permission_narrowing）+ native_interrupt_kinds 2 个既有失败（stash 实验证明非本批引入） | 2 个既有失败归 P2 遗留 |
| 2026-12-04 / 权限域定向回归 | 同上（删除完成后） | `uv run pytest tests/unit_tests/harness/security tests/unit_tests/harness/rails tests/unit_tests/agent_teams ... -q` | 6298-6299 passed / 13-14 failed / 35 skipped；13 个失败全部为已登记预存类（symlink WinError 1314 ×4、review/summary/shared_resources/coordination 波动、native_interrupt_kinds 既有 2）；patterns 2 个 + persist 1 个当批修复归零 | 无新增失败 |
| 2026-12-04 / 全量回归 | 同上 | `uv run pytest tests/unit_tests -q --ignore=tests/unit_tests/symphony/test_config.py` | 见下方全量小节 | symphony/test_config.py 环境性 INTERNALERROR 沿用 P2 口径排除 |

### 全量结果

两次全量运行（`uv run pytest tests/unit_tests -q --ignore=tests/unit_tests/symphony/test_config.py`）：
**111 failed / 29551 passed / 458 skipped**（2026-12-04 12:25，29 分 04 秒）与
**110 failed / 29552 passed / 458 skipped**（2026-12-04 12:56，30 分 34 秒），
两者相差 1 个用例（agent_teams 波动类，coordination poll timer 组两次运行间浮动，
与 P2 基线注记同一现象）。

与 P2 基线（118 / 29849 / 487）和上批（117 / 29854 / 487）对比：

- **passed 29854 → 29551（-303）**：全部来自删除用例——21 个引擎测试文件
  （300 用例）+ test_cua_agent 2 个引擎判定用例 + test_permission_narrowing
  1 个 shim 锁定用例；非删除性下降为零。
- **skipped 487 → 458（-29）**：删除测试文件内含的 29 个 skip 用例。
- **failed 117 → 110/111（-6/-7）**：上批 117 中已删文件贡献的 Windows 预存
  失败（literal_shell 等）随删除消失；现存文件无新增失败。

本次 110 个失败的文件级分布（完整清单见运行输出）：capacity 组 31
（JSONDecodeError，上批已 git stash 对照验证与本批无关）、agent_evolving 17、
harness/tools 9、agent_teams 9（symlink WinError 1314 ×3 + review/summary/
shared_resources 预存）、core 7、harness_providers 7（含 native_interrupt_kinds
既有 2，stash 实验证明非本批引入）、rsi 7、symphony 5（symlink WinError 1314）、
core/security_url 4、extensions 3、dev_tools 1。harness/security 与
harness/rails 判定与文案域**零失败**；patterns 2 个 + persist 1 个行为锁差异
当批修复归零。全部失败与本批改动文件无 import 交集，均落在上批已登记的
Windows 环境预存类内。

## 验证结论

- 已证明范围：ask_presentation 宿主化后 ASK 弹窗文案关键路径（title/summary/
  hint 渲染、category 路由、shell/path/network/tool 各摘要分支）有覆盖且全绿；
  permission_engine 目录、5 shim、patterns 过渡块删除后 openjiuwen/ 与 tests/
  无残留 import，全量无新增失败。
- P4 退出条件（上批 3.3 节第 1、2 条）达成：PermissionEngine 判定实现全部退出
  agent-core，判定面由 agent_shield manager 承接。
