---
path_date: '2026-10-19'
title: EX-02 单包 Plan、candidate 与生效记录
author: null
legacy_id: F_02_plan-runtime
author_note: 原稿正文及署名信息完整保留；结构化作者待核实，不在迁移时推断。
id: F_20261019_extension_plan-runtime
path_topic: extension_plan-runtime
path_date_note: 保留原文件名、稳定 ID 或正文建档日期；无可靠创建日期时不使用修订或迁移日期。
type: F
design_note: 历史原稿无已登记本仓 D 声明，保留未知状态；正文方案依据保持。
modules: []
files: []
designs: null
migration_previous_sources:
- migration_source: openjiuwen/core/extension/docs/features/F_02_plan-runtime.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 55f08213173de66b7321af36379e871e5ff697a6
  migration_sha256: e3710941cb4d892b90bf1c4a8bdeb9c5dc1a595f4a32fbff3166ad621b0fcf48
migration_source: openjiuwen/core/extension/docs/features/F_02_plan-runtime.md
migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
migration_blob: 55f08213173de66b7321af36379e871e5ff697a6
migration_sha256: e3710941cb4d892b90bf1c4a8bdeb9c5dc1a595f4a32fbff3166ad621b0fcf48
---

# EX-02 单包 Plan、candidate 与生效记录

## 1. 元信息

| 项 | 值 |
| --- | --- |
| 建档日期 | 2026-10-19 |
| 最近修订 | 2026-11-24 |
| 范围 | 单包 Plan、prepare candidate、生效记录、重载兼容与卸载判断 |
| 方案成熟度 | 已确认。契约以 [S_01](../../../openjiuwen/core/extension/docs/specs/S_01_package-loading.md) 第 4 节为准 |
| 计划条目 | [EX-02](../../../openjiuwen/core/extension/docs/designs/extension-development-plan.md#ex-02-单包-plancandidate-与生效记录) |
| 设计依据 | [概览](../../../openjiuwen/core/extension/docs/designs/extension-overview.md)、[架构](../../../openjiuwen/core/extension/docs/designs/extension-architecture.md)、[S_01](../../../openjiuwen/core/extension/docs/specs/S_01_package-loading.md) |
| 关联 feature | 前置 [F_01](F_20261019_extension_package-source.md)；Bus 发布见开发计划 EX-04 |
| 验证摘要 | `test_plan_runtime.py` 覆盖 EX-02-V-01～04。详见第 7 节 |

## 2. 背景、目标与范围

定序之后，需要为单个包生成执行计划、加载入口并收集 Handler 声明，同时记住哪些包已经生效，以便后续依赖检查和卸载判断。把 Handler 写进 EventBus 属于 EX-04，本项只做到 candidate 与生效事实。

| 场景 | 目标行为 |
| --- | --- |
| `Orchestrator.build_plan` | 得到有序扩展列表与 generation；卸载为反序 |
| `Runtime.prepare(plan)` | 成功则含 USER/BUILTIN 声明的 candidate；失败清理本次模块 |
| 卸载前 `uninstall_decision` | 被依赖或在途调用时给出稳定错误码，不删生效记录 |

**包含：** `orchestrator.py`、`runtime.py`、相关 schema。

**不包含：** Registry、`trigger`、candidate 写入 Bus。

## 3. 设计约束

- 生效记录只由 Runtime 维护；Package Manager 的 `list_installed()` 只反映磁盘副本。
- 每次 prepare 使用新的模块根名，包根内相对导入必须可用。
- 受限登记只接受 `user` / `builtin`；不接收 `PackageMetadata`（发布时由 Runtime 填入，见 EX-04）。
- 卸载遇在途调用立即失败，不等待。

## 4. 方案概览

```mermaid
flowchart LR
    Orch["Orchestrator\nbuild_plan"] --> RT["Runtime\nprepare"]
    RT --> Cand["candidate"]
    RT --> Active["生效记录"]
    Active --> Decide["重载 / 卸载判断"]
```

| 决策 | 选择 | 理由 |
| --- | --- | --- |
| D-01 | 生效记录归 Runtime | 避免「有目录即已生效」 |
| D-02 | prepare 用独立模块根名 | 相对导入可用；旧 callable 仍执行创建时的代码 |
| D-03 | 受限入口不收 `PackageMetadata` | 包身份由 Runtime 在发布时核实填入 |

## 5. 模块与主路径

| 模块 | 责任 | 不负责 |
| --- | --- | --- |
| `orchestrator.py` | 单包有序 Plan 与 generation | 执行 Plan、发布 Handler |
| `runtime.py` | prepare、生效记录、在途计数、卸载可否 | 管理事件 `trigger`、注册表提交 |

主路径：

1. 对可装包：`build_plan` → `prepare`。
2. 发布成功后由上层调用 `record_active`（发布在 EX-04）。
3. 重载前 `evaluate_reload` / `check_reload`；卸载前 `uninstall_decision`，通过后 `drop_active` 并由上层删安装副本及其受管包 ID 目录。

必须保证（完整条文见 S_01）：

- prepare 失败不留下本次模块。
- 成功 candidate 在发布前对业务 `trigger` 不可见（发布见 EX-04）。
- 卸载遇在途或反向依赖立即失败。

## 6. 影响面

| 位置 | 内容 |
| --- | --- |
| `orchestrator.py`、`schema/` | Plan 生成 |
| `runtime.py` | prepare、生效记录、卸载判断 |

## 7. 验证

| 验收 ID | 覆盖要点 | 测试文件 |
| --- | --- | --- |
| EX-02-V-01 | 扩展序、卸载反序、成环、install 已生效拒绝 | `test_plan_runtime.py` |
| EX-02-V-02 | USER/BUILTIN、CORE 拒绝、相对导入、非法登记 | 同上 |
| EX-02-V-03 | prepare 失败清模块、`abort` | 同上 |
| EX-02-V-04 | 忙/被依赖卸载、重载兼容 | 同上 |

| 日期 | 命令 | 结果 |
| --- | --- | --- |
| 2026-10-21 | `pytest tests/unit_tests/core/extension/ -q` | 51 passed, 1 skipped（与 F_01 同次执行） |

**结论：** Plan、candidate 与生效/卸载判断可按 S_01 使用。写入 EventBus 见开发计划 EX-04。


## 8. 2026-11-24 managed root 与依赖豁免

- 生效记录仍只由 Runtime 维护；bundle 成员的文件事实由宿主容器记录，Core 不持有成员状态。
- 宿主通过 `register_managed_root` 注册成员根后，`list_installed`、`version_dir`、`managed_versions` 和启动快照可识别深层根；`copy_into_store`、`remove_installed` 不改动宿主副本。
- `PackageOperationToken.skip_dependencies` 允许宿主在容器层完成成员依赖检查后跳过 Core 的报告等待；普通包不传该标记，依赖检查语义不变。
- 失败回滚、成员版本切换和冲突裁决由宿主负责；Core 只保证同 ID 单版本加载和报告事实。验证见 `test_managed_roots.py` 与宿主契约测试。
