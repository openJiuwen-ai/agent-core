---
id: F_20261204_1005_permission-engine-p4-partial-removal
title: P4 第二批删除旧内嵌权限引擎（部分完成，两处存活调用方停批）
type: F
author: GYHHelloworld
modules:
  - openjiuwen/harness/security
files:
  - openjiuwen/harness/security/factory.py
  - openjiuwen/harness/security/__init__.py
  - openjiuwen/harness/security/models.py
designs: []
design_note: "无独立 D：删除范围与裁决依据外部文档《shield整合-任务规划.md》P4 表 / 3.3 节完成标准 / 第 6 章硬约束与《P1-shield整合设计.md》§4.2 目标布局，属 P4 既定方案实施。"
path_date: '2026-12-04'
path_topic: permission-engine-p4-partial-removal
path_date_note: 原稿 .agents/agent-docs/features/F_20261204_1005_permission-engine-p4-partial-removal.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '10:05'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261204_1005_permission-engine-p4-partial-removal.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 2ea5069dff8a27dd9d7e224772caca6825aa56a0
  migration_sha256: 506499b79e2df4164a09525350c912411fa3b205f259f831953c9b23b8549cf2
- migration_source: .agents/agent-docs/features/F_20261204_1005_permission-engine-p4-partial-removal.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 2ea5069dff8a27dd9d7e224772caca6825aa56a0
  migration_sha256: 506499b79e2df4164a09525350c912411fa3b205f259f831953c9b23b8549cf2
migration_source: .agents/agent-docs/features/F_20261204_1005_permission-engine-p4-partial-removal.md
migration_revision: 487ba93977ef912a238b2eb166dc93c762e8f809
migration_blob: 2ea5069dff8a27dd9d7e224772caca6825aa56a0
migration_sha256: 506499b79e2df4164a09525350c912411fa3b205f259f831953c9b23b8549cf2
---

# P4 第二批删除旧内嵌权限引擎（部分完成，两处存活调用方停批）

## 关联依据

- 设计：无独立 D；依据外部任务规划 P4-1（删除 core `permission_engine/` 及残留导出，
  退出条件为 3.3 节第 1、2 条）与 P1 设计 §4.2 目标布局（approve/ 不迁，宿主按
  b1/b3/ask_accesses 重建）。
- 日期：2026-12-04。分支 restruct_dev_1203，未提交。
- 交接：续写 [F_20261204_0218_permission-rail-shield-cutover](F_20261204_0218_permission-rail-shield-cutover.md)
  （P2 第二批）遗留表的既定处置。

## 实际执行与删除清单

本批按任务清单逐项盘点后，仅执行了"无存活调用方"的三项编辑；整目录删除因两处
存活调用方按任务第 5 条停止，未删任何文件（0 目录 / 0 文件删除）：

1. **factory.py 删旧引擎兜底分支**：`permission_key not in signature` 分支为死代码
   （P2-2 后 rail `__init__` 已有 `permission_key` 形参，见 tool_security_rail.py:121），
   删除 develop 工厂回退路径与 `inspect` 导入。无测试锁定该分支。
2. **__init__.py 过渡块收缩**：删除 `PermissionEngine`、`get_package_builtin_rules_path`
   / `inline_package_command_rules` / `load_package_command_rules`、
   `load_package_sensitive_paths` / `merge_package_sensitive_paths` 五组顶层转出
   （openjiuwen 与 jiuwenclaw 均无非测试消费方，单测直接 import 引擎路径不受影响）；
   保留 `build_permission_ask_presentation` / `render_ask_presentation_message` 转出
   （rail ASK 展示消费，见停止项 1）。
3. **models.py 降级分支保留并更新注释**：任务要求验证"editable 虚拟包子进程不可见"
   在当前安装形态下是否仍适用。实测（2026-12-04，uv sync 后）：capacity worker 在
   Windows 经 `Path(sys.base_prefix)/python.exe` 启动（context_capacity.py spawn），
   该解释器不加载 venv site-packages；以 base_prefix python + 仅 repo 根 sys.path
   复现，`agent_shield` 仍 ModuleNotFoundError。降级原因仍成立，恢复硬依赖会破坏
   受限子进程，故保留（注释已更新为保留依据与验证日期）。

## 停止项（按任务第 5 条报告调用链，未强行处理）

1. **ask_presentation 存活调用链**：`tool_security_rail.py` 的 `_build_message` /
   `_build_interrupt_metadata`（约 1243-1273 行）经顶层转出消费
   `permission_engine/approve/ask_presentation.py`，后者依赖引擎 models /
   toolguard(tool_categories、command_canonicalize) / netguard(net_guard) /
   fileguard(path_extract) / shell_path_context 六个内部模块——保留它即需保留整个
   引擎目录，故 `permission_engine/`（52 文件）、5 个 shim（core/checker/file_guard/
   shell_ast/tiered_policy）、patterns.py 过渡块、引擎专属测试本批全部暂缓
   （shim 另被 test_permission_narrowing / test_native_interrupt_kinds 等 27 个测试
   文件 import）。shield 侧重建存在两个真实 API 差异：PermissionResult 无 `findings`
   字段（getattr 防御访问可降级到 matched_rule 路径）；`extract_accesses_native` 无
   `include_cd_reads` 形参（展示摘要的 cd-read 候选集会变化）。可选方案：
   (a) 原样迁宿主 security/ask_presentation.py 换 shield 源并适配 1 处调用（行为差异
   限于 ASK 文案，判定面不变）；(b) 按 P1 设计以 b1(path_hits)/b3(shell_summary)/
   ask_accesses 重写宿主展示。需用户定夺后下一批执行。
2. **host.py `PermissionSceneHookInput.engine` 字段**：标注 P4 删除，但 jiuwenclaw
   `policy_eval.py:211` 构造 hook_input 时仍显式传 `engine=None`，删字段将使其
   TypeError；jiuwenclaw 本批只读，字段保留（P3-5 swarm 改消费 `permission_key` 后
   方可删）。
3. **patterns.py 过渡块**：删除后 merge_*/matcher 生效面切到 dev-stable 实现
   （approval_rules 转出 + patterns 本文件），develop 的 tiered 预检与 suggestion
   细化退出生效面，属 P1 §4.2 既定目标态但伴随 persist 合并行为变化，需与
   ask_presentation 处置同批决策并跑行为锁测试确认。

## 删除后核查（当前状态，任务 3.3 第 2 条未达成）

- openjiuwen/ 内 `permission_engine` 引用 28 文件：引擎目录自身 21 + security/ 顶部
  5 shim 与 patterns 过渡块 + `__init__.py` 唯一存活 import（ask_presentation）+
  shell_path_context.py docstring + skill_authorization_rail.py docstring +
  persistent_agent 设计文档（后三处为提及，不算）。非 docstring 存活 import 仅
  ask_presentation 转出 1 处。
- tests/ 内直接 import 引擎或 shim 27 文件（引擎专属测试，随引擎删除同批处置）。
- jiuwenclaw 只读核查：对 core 引擎 / shim 无真实 import，残留均为字符串
  （policy_source 字面量）、日志 filter 与自建模块名。
- skill_authorization/（composer 等）与 agent_teams/security 不依赖引擎（grep 零命中）。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-04 / models 降级分支验证 | 工作区（restruct_dev_1203，未提交） | base_prefix python + 仅 repo 根 sys.path，import openjiuwen.harness.security.models | agent_shield ModuleNotFoundError（复现成立），主环境与清空 agent 条目的 sys.path 下 import 正常 | 无 |
| 2026-12-04 / 模块冒烟 | 同上 | `uv run python -c` import security 包 / factory | import-ok；顶层 `PermissionEngine` 已移除、ask_presentation 转出在位 | 无 |
| 2026-12-04 / 权限域定向回归 | 同上 | `uv run pytest tests/unit_tests/harness/security tests/unit_tests/harness/rails tests/unit_tests/agent_teams -q` | 6544 passed / 19 failed / 64 skipped；19 个失败均为 Windows 预存类（12 literal_shell 已登记类 + 4 symlink 特权 WinError 1314 + review/summary/shared_resources 预存 3 类），权限判定域零失败 | agent_teams 3 个非 symlink 失败与改动无 import 交集，静态判定为预存 |
| 2026-12-04 / 全量回归 | 同上 | `uv run pytest tests/unit_tests -q --ignore=tests/unit_tests/symphony/test_config.py` | 见下方全量小节 | symphony/test_config.py 环境性 INTERNALERROR 沿用 P2 口径排除 |

### 全量结果

全量运行结果：**117 failed / 29854 passed / 487 skipped**（后台命令 fuigbnizhh，
2026-12-04，31 分 16 秒）。与 P2 基线（118 failed / 29849 passed / 487 skipped）
对比：failed -1、passed +5、skipped 持平。passed 变化来源：本批未删任何测试文件
（引擎目录保留，引擎专属测试全部在位），passed 无删除性下降；+5 与 failed -1 来自
环境敏感组的运行间波动——P2 基线注记已登记同一现象（agent_rl/online、capacity、
symlink 特权等组两次运行间浮动）。本次 capacity worker recovery 组 25 个失败经
git stash 对照验证：改动前后该文件均为 25 failed / 7 passed（JSONDecodeError，
Windows 子进程握手环境问题），与本批改动无关。全部 117 个失败均落在已登记的
Windows 环境预存类内，权限域（harness/security、rails、agent_teams 判定面）零
新增失败。

## 验证结论

- 已证明范围：factory 死分支删除、顶层过渡转出收缩、models 降级保留依据，均不
  影响判定面与既有测试。
- 未覆盖：3.3 节第 1、2 条未达成（PermissionEngine 顶层实例化虽已从转出移除，
  但引擎目录、shim、patterns 过渡块、ask_presentation 转出仍在），P4 退出条件
  等待停止项 1 的方案决策后下一批完成。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| ask_presentation 宿主化（方案 a 迁移 / 方案 b 按 b1/b3 重写） | 两方案伴随不同展示行为差异，需用户定夺 | rail ASK 展示继续走 develop 实现，功能可用 | 用户选择方案后：迁/重写 + 引擎整目录删除 + 27 个引擎测试文件删除/适配 + patterns 过渡块切换 + 3.3 节 1/2 条核查 |
| host.py `engine` 字段删除 | jiuwenclaw policy_eval.py:211 显式传 `engine=None`（仓只读） | 字段保留，rail 传 None 行为不变 | P3-5 swarm hook 改消费 `permission_key` 后删除 |
| models.py 降级分支 | 验证确认受限子进程 agent_shield 不可见仍成立 | 保留，注释已记录验证方法与日期 | worker 改用 venv 解释器或 agent_shield 改常规安装后复验删除 |
