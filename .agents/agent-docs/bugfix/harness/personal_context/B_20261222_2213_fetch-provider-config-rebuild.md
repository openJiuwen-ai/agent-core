---
id: B_20261222_2213_fetch-provider-config-rebuild
title: Fetch 服务 time_range 热更新不生效
type: B
author: g_mi
author_email: g_mi@163.com
modules: [harness]
files:
  - openjiuwen/harness/personal_context/personal_context.py
  - tests/unit_tests/harness/personal_context/test_personal_context_fetch_runtime.py
designs: []
design_note: 无独立 D：修复 provider 配置快照不随 time_range 与 max_items_per_run 变化重建的问题，沿用既有 _create_fetch_provider 重建机制，不改 provider 接口契约。
---

# Fetch 服务 time_range 热更新不生效

## 现象与定位

JiuwenSwarm 侧实测反馈：本地文件夹采集服务将 time_range 从「最近 30 天」改为覆盖目标文件的固定区间后，手动触发采集仍过滤出 0 个候选，重启宿主进程后才生效。定位到 `_update_fetch_service_config` 仅在 `source` 变化时重建 provider，而 provider 在构造时持有配置快照，`prepare_run` 读取的是快照中的 `time_range` 与 `max_items_per_run`；调度字段更新后新值停留在持久化配置里，进程内 provider 一直沿用旧快照，直到下次进程重启。

## 处理

将 provider 重建条件由 `source` 变化扩展为 `source`、`time_range`、`max_items_per_run` 任一变化：调度字段变更时在 `_fetch_lock` 内经 `_create_fetch_provider` 原位替换缓存实例。进行中的采集运行继续持有旧 provider 引用执行至结束，下一次运行使用新配置；仅更新 `interval_seconds` 时不重建 provider，仍走既有的调度停止与重启路径，避免无意义的实例替换。

## 验证

在 agent-core develop 基线上补充并定向运行：`test_personal_context_fetch_runtime.py` 新增 time_range 变化触发重建、max_items_per_run 变化触发重建、仅 interval_seconds 变化不重建，以及重建后的 provider 按新 time_range 真实产出候选（旧窗口仅含新近文件、新窗口含全部文件）四项用例，连同原有回归共 15 项通过；关联的 `test_config.py`、`test_personal_context_fetch_outcomes.py`、`test_personal_context_fetch_persistence.py` 共 118 项通过。Windows Python 3.11 环境执行。
