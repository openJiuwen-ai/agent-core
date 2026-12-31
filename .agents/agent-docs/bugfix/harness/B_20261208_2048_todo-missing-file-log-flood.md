---
id: B_20261208_2048_todo-missing-file-log-flood
title: 本地后端读取尚未创建的会话 todo.json 时大量打出 ERROR 级日志
type: B
author: nawenyu139
modules:
  - openjiuwen/harness/rails
  - openjiuwen/harness/tools
files:
  - openjiuwen/harness/tools/todo.py
  - openjiuwen/harness/rails/task_planning_rail.py
  - tests/unit_tests/harness/tools/test_todo_missing_file.py
designs: []
design_note: 常规缺陷修复，未归档独立设计；修复口径为 local 后端读侧宿主前置判定，sandbox 行为不变，无新增公开 API。关联 issue #2626。
---

# 本地后端读取尚未创建的会话 todo.json 时 ERROR 日志洪峰

## 现象与影响

DeepAgent 长会话（尤其带定时任务/多轮 cron 会话的部署）中，应用日志被以下 ERROR 刷屏：

```
Failed to execute read_file ... File not found: <workspace>/todo/<session_id>/todo.json
Failed to execute list_files ... Path is not a directory: <workspace>/todo/<session_id>
```

生产实测（下游 jiuwenswarm 部署，2026-12-07/08）：单次进程生命周期内 `read_file` 相关
ERROR 累计 1084 条、`list_files` 相关 ERROR 474 条，全部来自 todo.json 的探测读取，
淹没真实错误并使告警失真。

## 根因

会话的 `todo.json` 是懒创建的——只在第一次 `todo_write` 时才落盘。但读侧在每次模型
调用前都会探测它：

1. `openjiuwen/harness/rails/task_planning_rail.py` 的 `_read_todo_file` →
   `tool.fs.read_file(path)`；读不到再走 `_probe_todo_file` →
   `tool.fs.list_files(dirname)`。文件不存在是正常状态（"还没有 todo"），却每次都下探 fs。
2. `openjiuwen/harness/tools/todo.py` 的 `_read` → `fs.read_file(path, mode="bytes")`，
   同样对未创建文件直接下探。

本地后端（`OperationMode.LOCAL`）的 fs 实现
`openjiuwen/core/sys_operation/local/fs_operation.py` 对失败的 `read_file`/`list_files`
无条件打 ERROR 级 sys_operation 日志（`_create_error_result` →
`sys_operation_logger.error(...)`）。调用侧已把"文件不存在"容错为正常分支，但 fs 层
的 ERROR 日志已经打出——"正常状态"被放大成日志洪峰。

sandbox 后端不受影响（虚拟路径本就该由 fs 探测）；问题只在本地后端 + 懒创建文件的组合。

## 修复决策（最小改动）

在 local（非 SANDBOX）后端 + 绝对宿主路径下，读侧先用宿主文件系统判定"文件确实不
存在"，直接走"无 todo"分支，不再下探 fs（同时消除 read_file 与 list_files 两路 ERROR）：

1. `TodoWriteTool` 新增 `_host_path_missing(path)` 前置判定；`_read` 入口短路返回
   `([], None)`。
2. `TaskPlanningRail._read_todo_file` 以 `getattr(tool, "_host_path_missing", None)`
   容错旧工具对象，命中即短路返回 `(False, "")`。

边界不变量：

- sandbox 模式行为完全不变（虚拟路径宿主无法 stat，仍由 fs 探测）；
- 相对路径不短路（无法保证宿主路径语义）；
- 文件已存在时照常走 fs 读；
- JSON decode 失败等真实错误仍保留 ERROR 语义，不被吞掉。

被拒绝的方案：首轮发布即创建空 `[]` 文件（宿主侧预建）——会改变 `todo_write` 首次
写入的 revision 冲突语义（预建文件使"省略 revision 的首写"从必然成功变为可能冲突），
属于写协议行为变更，超出日志修复范围；留待上游按需讨论。

## 回归证据

`tests/unit_tests/harness/tools/test_todo_missing_file.py`（8 例）：

- local 缺失文件：`_read` 与 `_read_todo_file` 均 0 次 fs 调用，返回空结果；
- local 已存在文件：照常经 fs 读取并解析；
- sandbox 缺失文件：fs 照常探测（read + 父目录 probe 各 1 次）；
- 相对路径不短路；无 `_host_path_missing` 的旧工具对象回落 fs 路径。

回归运行（develop 基线 + 本修复，pytest）：新增 8 例全过；既有
`tests/unit_tests/harness/tools/test_todo.py`、`tests/unit_tests/harness/test_task_planning_rail.py`、
`tests/unit_tests/harness/rails/test_task_planning_step_todo.py` 全数通过（合计 95 passed）。

下游生产验证（jiuwenswarm，2026-12-08）：同口径读侧容错上线后 75s 观测窗 0 条此类
ERROR；cron 会话 todo.json 于首次 todo_write 正常创建。

## 已知遗留

- fs 层对"文件不存在"仍会打 ERROR（其他调用方直接探测缺失文件时同样刷屏）。更彻底的
  修法是把 `fs_operation.py` 的 missing-file 类失败降为 INFO/WARN 或引入结果级静默标志，
  涉及 sys_operation 语义变更，未随本修复实施。
- 关联 issue：#2626。