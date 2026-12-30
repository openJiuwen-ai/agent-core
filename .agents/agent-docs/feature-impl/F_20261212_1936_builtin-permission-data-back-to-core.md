---
id: F_20261212_1936_builtin-permission-data-back-to-core
title: 内置权限数据归回 core：loader 恢复与发布副本附带
type: F
author: GYHHelloworld
author_email: guoyihu1@huawei.com
modules:
  - openjiuwen/harness/security
  - openjiuwen/harness/rails/security
files:
  - openjiuwen/harness/security/builtin_rules.py
  - openjiuwen/harness/rails/security/tool_security_rail.py
  - tests/unit_tests/harness/security/test_builtin_rules.py
  - .agents/agent-docs/specs/harness/S_08_security-engine.md
designs: []
design_note: "无独立 D：用户口头确认架构定位——agent_shield 只做计算，内置权限数据与读取入口留在 core，宿主经 PermissionManager 的 config 传数据取结果。"
path_date: '2026-12-12'
path_topic: builtin-permission-data-back-to-core
path_date_note: 原稿 .agents/agent-docs/features/F_20261212_1936_builtin-permission-data-back-to-core.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '19:36'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261212_1936_builtin-permission-data-back-to-core.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 3a445c903b8895224839d45949760fa6d8ffcf0c
  migration_sha256: 34eb62a2b225737ce679c84888cc024f06cb38ef0ef2de888259da6c7294d036
- migration_source: .agents/agent-docs/features/F_20261212_1936_builtin-permission-data-back-to-core.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 3a445c903b8895224839d45949760fa6d8ffcf0c
  migration_sha256: 34eb62a2b225737ce679c84888cc024f06cb38ef0ef2de888259da6c7294d036
migration_source: .agents/agent-docs/features/F_20261212_1936_builtin-permission-data-back-to-core.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 3a445c903b8895224839d45949760fa6d8ffcf0c
migration_sha256: 34eb62a2b225737ce679c84888cc024f06cb38ef0ef2de888259da6c7294d036
---

# 内置权限数据归回 core：loader 恢复与发布副本附带

## 背景与定位

P4 删除 `openjiuwen/harness/security/permission_engine/` 后，包内内置权限数据
（命令规则 17 条 / `sensitive_paths` 18 条 / `net_urls` 4 条）只剩
`harness/resources/builtin_rules.yaml` 孤儿文件，无人读取；判定与数据都落在
agent_shield 内嵌常量上。三仓定位（用户确认，贯穿本批）：

- **agent-security / agent_shield = 纯计算方**：拿上层传入的配置算工具执行权限并返回
  `PermissionResult`，不持有业务配置数据（写死在代码里的常量可作兼容兜底）。
- **agent-core = 上层数据 + 契约层**：持有 `builtin_rules.yaml` 与 loader，不做判定。
- **jiuwenclaw = 宿主**：从 core 读数据，组装配置经 `get_permission_manager()` 传配置、取结果。

## 实现

### 1. 新增纯数据模块 `openjiuwen/harness/security/builtin_rules.py`

按线上（`remote_origin/develop`）实现恢复读取入口，数据源为包内
`harness/resources/builtin_rules.yaml`，**不含判定**：

| 函数 | 语义 |
| --- | --- |
| `package_builtin_rules_enabled(permissions)` | 整份包内数据的宿主开关，缺失默认 True |
| `get_package_builtin_rules_path()` | 包内 YAML 绝对路径 |
| `load_package_command_rules()` | 原始命令规则（`action` 来自 YAML，不按 severity 映射） |
| `inline_package_command_rules(permissions)` | 包内规则以 `layer="builtin"` 置于用户规则之前 |
| `load_package_sensitive_paths()` | 展开 `~/`、三轴同 `action`、`layer="builtin"` |
| `load_package_net_urls()` | `pattern -> allow/deny` |

线上 `merge_package_sensitive_paths` / `merge_package_net_urls` **不恢复**：路径底线由
shield 的 `merge_builtin_sensitive_paths` 合并；URL 底线经发布副本的 `builtin.net_urls`
显式通道交给 shield（见第 4 节双分支适配）。三个 loader 保留 mtime 缓存并返回副本。

### 2. `PermissionInterruptRail.update_config` 发布副本附带数据

`openjiuwen/harness/rails/security/tool_security_rail.py` 新增
`_with_package_builtin_data(config)`，只作用于**发布给 manager 的副本**：

- `rules`：包内规则带 `layer="builtin"` 前置（幂等：重复发布不重复叠加）；
- `builtin.sensitive_paths`：包内路径底线（shield 契约的宿主覆盖面）；
- `builtin.net_urls`：包内 URL 底线，shield 端以其替换内嵌兜底，宿主 `net_guard.urls`
  不被改写；
- `package_builtin_rules` 关闭时原样返回。

`self._static_config` 仍存宿主合并后的原配置：内置数据不回流到宿主落盘
（`permissions_persist`）与控制面（`permission_policy`），`installed_permission_config()`
等宿主快照保持既有语义；`_config_for_runtime_patch()` → `update_config()` 的运行时
补丁路径每次重新附带，幂等。

**读回路径（本地检视后修正）**：`_registered_config()` 原实现直接读 manager 注册配置
（已含注入数据），`_persist_merged_allow` 的 `base_cfg` / `prev_cfg` 会把内置规则带进
宿主 `persist_hook` 与 `write_permissions_section_to_agent_config_yaml`，并经
`update_config(cfg)` 污染 `_static_config`。现改为优先返回 `self._static_config`
（宿主已发布配置），仅在本 rail 从未发布过时才回退 manager。

**宿主 override 面保留（本地检视后修正）**：

- 宿主已有的 `builtin.sensitive_paths` 与包内底线**合并**（保留宿主独有项，同路径以包内
  底线为准，宿主不能把包内 deny 放宽成 ask），不再被覆盖；
- `inline_package_command_rules` 只剥离 core 注入的包内规则（`layer="builtin"` 且 id 命中
  包内规则），宿主自带的 `layer="builtin"` 规则原样保留。

覆盖首次发布（rail 构造 → `update_config`）与热更新（宿主 `rail.update_config` /
`set_trusted_dirs` / `set_workspace_root` / `set_skill_read_roots`）两条链路。

### 3. 跨仓

- **agent-security**：双分支适配见第 4 节（分支 `builtin_override_1214`）。shield 内嵌
  常量保留，角色为 dev-stable 宿主（只传 `package_builtin_rules` 开关、无宿主数据）的
  数据源 + 上游缺省时的兜底。
- **jiuwenclaw**：`jiuwenswarm/common/permission_policy.py` 与
  `tests/unit_tests/common/test_permission_policy.py` 的 import / monkeypatch 目标
  改指新模块（见其仓 F 文档）。

### 4. 双分支适配：上游数据替换内嵌兜底（2026-12-14）

dev-stable 宿主只传开关、无数据，shield 内嵌常量是其唯一底线来源；develop 宿主（本仓）
经发布副本传数据。shield 需要一套语义同时服务两种宿主（用户确认）：

> 各数据的上游 builtin 通道传了（非空且可用）→ 用上游的，内嵌兜底失效；没传 → 用内嵌兜底。

- **命令规则**：shield 既有语义已满足（注入 config 无任何 `layer="builtin"` 规则才回退内嵌，
  `toolguard/tiered.py`），零改动。
- **敏感路径**：shield `fileguard/component.py::_permissions_for_file_guard` 改为——宿主
  `builtin.sensitive_paths` 可用（归一化非空）即**整体替换**包内底线，且**不论开关取值**
  （2026-12-14 检视修订：上游数据通道与开关解耦——开关 False 只是不注入包内兜底，不再
  静默丢弃宿主显式数据）；空 / 不可用回退包内（需 `package_builtin_rules` 显式开启）。
- **URL**：shield `netguard` 新增 `builtin.net_urls` 显式通道——非空映射**替换**内嵌 URL 集
  （检视修订：不论开关取值）；空 / 缺省在 `include_package` 开启时回退内嵌；用户
  `net_guard.urls` 仍按 shield 原生语义叠加（同名键可覆盖 action，独立 pattern 取严）。
  `sandbox_projection` 同步消费同一有效集。
- **DLL runtime 例外（2026-12-14 committer 检视后细化）**：runtime 引擎（DLL 链路）的
  `builtin` 段按来源判别——`effective_runtime_config` 注入自身 `runtime/defaults.yaml`
  catalog 时打 `_runtime_profile_builtin` 标记，该引擎内全部 file_guard 组合路径
  （`self._files` 与 `_RuntimeEngine` 的 SDK `FileGuardComponent`）对注入段保持旧**并集**
  语义（包内底线如 `**/*.pem` deny 不丢）；宿主自带的 `builtin.sensitive_paths`
  （键已存在，视为宿主组合数据）与 SDK 引擎同样走**替换**语义。宿主自带的
  `builtin.net_urls` 为权威上游数据，defaults.yaml 的 URL floors（deny 与 loopback
  allow 同一规则）不再经 `net_guard.urls` 注入，避免同名覆盖盖掉/加回上游条目。当前
  jiuwenclaw 集成中 runtime 引擎快照来自宿主
  配置层、不含 rail 发布的 `builtin.*`，两引擎一致性是 shield 库层面的前瞻保证。
- core 发布副本对应调整：URL 底线从「并进 `net_guard.urls`（deny 胜出）」改为写
  `builtin.net_urls`；宿主 `net_guard.urls` 不再被改写。
- **「传了 = 非空」**：上游传空 / 不可用数据回退内嵌兜底（URL 与命令规则链在开关缺省时
  即回退；路径链回退需 `package_builtin_rules` 显式开启，缺省时路径底线不应用——预存的
  两链不对称，本批保留），core YAML 加载失败不会静默放宽 URL 与命令规则底线。
- dev-stable 三仓零改动（钉 PyPI `<0.1.0`，且从不填 `builtin.*`）。

## 行为差异

1. `file_guard` 路径底线：`package_builtin_rules` **缺失**时，shield 侧需显式开启才应用
   内嵌底线；本批起宿主发布副本默认附带 `builtin.sensitive_paths`（core 开关缺失默认
   True），与线上 develop 引擎「默认注入」语义一致。
2. `net_guard.urls`：宿主同名键叠加语义回归 shield 原生行为（可覆盖同名 action，含放宽），
   与 dev-stable 一致；控制面 `BUILTIN_READONLY`（jiuwenclaw 读 core loader）仍拦截用户经
   `permissions.policy.set` 写内置项。
3. 一次性 `config=` 判定（不经 rail 发布）不附带宿主数据，仍由 shield 内嵌兜底。
4. 上游 `builtin.*` 数据替换 shield 内嵌兜底（dev-stable 宿主不传时仍用内嵌）。

## 验证证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 | 实际结果 | 未覆盖项 |
| --- | --- | --- | --- | --- |
| 2026-12-12 / 新模块与发布副本（含检视修正） | 工作区（restruct_dev_1203，未提交） | `uv run pytest tests/unit_tests/harness/security/test_builtin_rules.py -q` | 14 passed | 无 |
| 2026-12-12 / 安全与 rail 域回归 | 同上 | `uv run pytest tests/unit_tests/harness/security tests/unit_tests/harness/rails -q` | 1437 passed | 无 |
| 2026-12-12 / 权限相关定向 | 同上 | `uv run pytest tests/unit_tests -q -k "permission or tool_security or builtin"` | 692 passed / 1 failed | 失败为 `harness/revert/test_revert_storage_and_scan.py` 目录权限位断言（Windows 环境预存，与本批无交集） |
| 2026-12-12 / shield 消费宿主数据 | 同上（临时脚本，未入库） | 构造宿主配置 → `_with_package_builtin_data` → `manager.check_permission` | `rm -rf /` 命中 `builtin[shell_fs_recursive_or_forced_delete]` → ask；开关关闭 → allow；不附带宿主数据 → shield 内嵌兜底同样 ask | file_guard / net_guard 在该临时配置下未触发（shield 既有行为，三种配置一致） |
| 2026-12-12 / jiuwenclaw 控制面与权限域 | jiuwenclaw 工作区 + 本仓源码（PYTHONPATH） | `pytest tests/unit_tests/common/test_permission_policy.py tests/unit_tests/agentserver/permissions -q --no-cov` | 2173 passed / 2 failed / 35 skipped | 2 个失败（`test_native_path_alignment`、`test_path_guard_exemptions[defaults]`）在 core 基线（cutover 提交 4a6f756a4 的独立 worktree）上同样复现，非本批引入 |
| 2026-12-14 / shield 双分支适配（import 规则 / netguard / fileguard / toolguard） | agent-security `builtin_override_1214` 工作区 | `uv run pytest agent_shield/tests/test_import_rules.py agent_shield/tests/tool_permission/netguard agent_shield/tests/fileguard agent_shield/tests/toolguard -q` | 634 passed | 其余目录由下一行覆盖 |
| 2026-12-14 / shield 全量组件与 runtime 共享配置（检视修复后） | 同上 | `uv run pytest agent_shield/tests/tool_permission agent_shield/tests/fileguard agent_shield/tests/toolguard agent_shield/tests/netguard agent_shield/tests/intercepts/dll_guard/test_runtime_guard_shared_config.py agent_shield/tests/test_import_rules.py -q` | 1816 passed / 12 skipped | ruff 改动文件全过（sandbox_projection 2 条 TRY004 为预存，未触碰） |
| 2026-12-14 / core 安全与 rail 域回归（本地 shield 源码） | restruct_dev_1203 + agent-security 挂 PYTHONPATH | `.venv\Scripts\python.exe -m pytest tests/unit_tests/harness/security tests/unit_tests/harness/rails -q` | 1438 passed | 一次性 `config=` 路径未注入数据（走 shield 内嵌兜底） |
| 2026-12-14 / shield 二轮检视修复（开关解耦 + runtime 双路径一致） | agent-security `builtin_override_1214` 工作区 | `uv run pytest agent_shield/tests/test_import_rules.py agent_shield/tests/tool_permission agent_shield/tests/toolguard agent_shield/tests/fileguard agent_shield/tests/netguard agent_shield/tests/hostguard -q` | 1786 passed / 12 skipped | `intercepts` 全量另有 82 个 dll_guard 原生用例失败（`process_guard.exe`/DLL 缺失），基线 commit 上同样复现，属预存环境问题 |
| 2026-12-14 / shield committer 五条意见修复 | agent-security `builtin_override_1214` 工作区 | `uv run pytest agent_shield/tests/tool_permission agent_shield/tests/toolguard agent_shield/tests/netguard agent_shield/tests/fileguard agent_shield/tests/test_import_rules.py -q` | 1787 passed / 12 skipped | 仅定向套件；hostguard 与 intercepts 未跑（本轮未触及） |

**检视结论（2026-12-14 subagent）**：P1（runtime 链路丢 `**/*.pem` deny）已修——`_permissions_for_file_guard`
新增 `builtin_replaces_package` 开关，runtime 调用点保持并集并补回归用例；P2（URL overlay 语义）经
证据核查维持 shield 既有「同名键可覆盖 action」契约：runtime profile 自身的 loopback 放宽
（`runtime/defaults.yaml` → `net_guard.urls`）依赖该契约，强行取严会破坏 runtime 缺省行为，
且 dev-stable 宿主同样依赖；用户面防护由 jiuwenclaw 控制面 `BUILTIN_READONLY` 承担。
该契约取舍已向用户报告待确认。

**检视结论（2026-12-14 二轮，三条意见全部采纳）**：意见 1/2（net_urls 与 sensitive_paths
的上游通道被 `package_builtin_rules` 绑定，开关 False 时宿主显式数据被静默丢弃 fail-open）
——解耦修复：上游数据不论开关都生效，开关只控制包内兜底回退；两个固化 fail-open 的旧测试
改写为解耦语义正例。意见 3（runtime 引擎仅 `self._files` 带 union 旗标，SDK
`FileGuardComponent` 路径漏加，同一引擎两套 floors）——`FileGuardComponent` 构造参数补
`builtin_replaces_package`，`_RuntimeEngine._build_components` 注入 union 旗标，并新增
引擎级用例断言 `package_builtin_rules=True` 时两条路径对 `**/*.pem` 判决一致。

**检视结论（2026-12-14 committer 五条意见）**：① 整份替换 vs 冲突优先——契约确认为
「上游下发完整目录，没写即明确不要」（core loader 全量下发，develop 恒为全集；冲突优先
将使上游无法下线包内条目），维持整份替换，补部分列表丢底线的契约钉子测试，三层语义
（builtin.* 替换 / file_guard.paths 叠加取严 / net_guard.urls 同名覆盖 action）写入
docstring 与 PR 描述。② 沙箱测试无效断言（裸 IP 恒不在 CIDR 列表）——已改为
`cidr(ipv4(127,0,0,1), 32)` 并补 `metadata.google.internal` 断言。③ SDK 与 DLL runtime
语义不一致——runtime 引擎改按 `_runtime_profile_builtin` 标记判别（注入 defaults 才并集、
宿主组合数据替换），宿主自带 `builtin.net_urls` 时 defaults.yaml 的 URL floors
（deny 与 loopback allow 同一规则）不注入 `net_guard.urls`，
补 2 个引擎级用例。④ URL 校验循环两遍——抽 `_iter_validated_rules` 共用（trim 前后均限长，
保留审计契约）。⑤ 部分列表丢底线与 URL/路径失败方式差异——补测试钉住并在 docstring
说明两侧失败语义差异（URL 错类型保护性回退 + 映射内条目响亮报错；路径丢非法留合法）。

## 遗留

- shield 内嵌常量（`toolguard/builtin_rules.py`、`fileguard/sensitive_paths.py`、
  `netguard/builtin_rules.py`）角色已定为「dev-stable 数据源 + 上游缺省兜底」；
  待 dev-stable 宿主也迁移 core 传参后才能删除。
- 一次性 `config=` 判定路径（`owner_scopes` / `interrupt_helpers`）未注入宿主数据，
  依赖 shield 内嵌兜底；如需与发布链路完全一致，需宿主侧显式附带。
- **已确认（2026-12-14 用户拍板）**：URL overlay 维持 shield 既有「同名键可覆盖 action」
  契约，不改取严；shield `runtime/defaults.yaml`（第四份数据）**留在 shield**——develop
  上层（core / jiuwenswarm 控制面）不读它，仅 shield 内部 DLL runtime 引擎自用，符合
  「上层要读的三份才归 core、传了就替换、没传用内置」的双分支策略。
