---
id: F_20261221_1910_shell-background-execution-contract
title: Bash 与 PowerShell 前台超时转后台执行契约
type: F
author: Jiayuan Kang
author_email: kangjiayuan@huawei.com
modules:
  - openjiuwen/core/sys_operation
  - openjiuwen/harness
  - openjiuwen/harness/tools/shell
files:
  - openjiuwen/core/sys_operation/local/output_encoding.py
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - openjiuwen/core/sys_operation/local/utils.py
  - openjiuwen/core/sys_operation/result/shell_operation_result.py
  - openjiuwen/core/sys_operation/sandbox/shell_operation.py
  - openjiuwen/core/sys_operation/shell.py
  - openjiuwen/harness/prompts/tools/bash.py
  - openjiuwen/harness/prompts/tools/powershell.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/tools/shell/background.py
  - openjiuwen/harness/tools/shell/bash/_background.py
  - openjiuwen/harness/tools/shell/bash/_tool.py
  - openjiuwen/harness/tools/shell/powershell/_tool.py
  - openjiuwen/rsi/harness_rsi/evaluator/terminal_bench_runtime.py
  - pyproject.toml
designs: []
design_note: 无独立仓库内 D；从 !4331 移植后台执行契约并适配 develop 基线，可观察契约同步到 S_05。
---

# Bash 与 PowerShell 前台超时转后台执行契约

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-21 |
| 范围 | 本地/沙箱 shell operation、Bash/PowerShell 工具、prompt、revert 判定与 TerminalBench 适配 |
| 关联 spec | `S_05_tools-contract.md` |
| Refs | !4615 / Issue #2873 |

## 背景

此前 Bash / PowerShell 前台命令超时会直接杀死进程，后台启动的输出窗口不会落盘，模型也拿不到任务 id 与可回读的输出路径。本改动将原 !4331 的后台执行契约移植到 develop，同时保留 develop 的超时预算与现有权限/撤销机制。

## 契约变化

- `execute_cmd_background` 接受 `task_id` / `stdout_path` / `stderr_path`，后台输出写入调用方指定文件而非丢弃，并在 `ExecuteCmdBackgroundData` 中回显任务 id 与输出路径。
- 本地 `ShellOperation` 新增 `execute_cmd_with_background_fallback`：前台等待超时后不杀进程，返回 `detached=True`、`timed_out=True`、`pid`、`task_id`、输出路径、部分输出和 `detach_reason="timeout"`；shell 先退出但后代仍存活时同样按 detached 返回，`timed_out=False`、`detach_reason="shell_exited"` 并携带 `shell_exit_code`。
- `ExecuteCmdData` 新增 `detached` / `pid` / `task_id` / `stdout_path` / `stderr_path` / `detach_reason` / `shell_exit_code`。`render_for_llm` 对后台与 detached 结果渲染任务 id、输出路径、部分输出和退出码。
- 纯 `sleep` / `Start-Sleep` 命令不转后台；超时仍按失败返回。shell 工具的超时结果含结构化 `timed_out`，revert 只要识别到 shell `timed_out=True` 即判为 UNKNOWN。
- 输出解码采用 UTF-8 优先启发式（`output_encoding`），流式解码在换行、达到锁定阈值或 EOF 时冲刷，避免截断 UTF-8 被误判为 GBK；平台编码覆盖保留在 Windows `LANG` 设置。
- 捕获清理只删除工具自建的临时目录内文件；自建 `openjiuwen-cmd-*` 目录在 detached 后归调用方/宿主所有，宿主在任务停止、淘汰或会话结束时清理。SDK 进程关闭时注册表终止已跟踪后台进程，后台任务不跨 SDK 生命周期。
- 模型输入中的 `_task_id` / `_stdout_path` / `_stderr_path` 一律忽略；宿主通过 invoke kwargs `_background_capture` 注入可信捕获绑定。`ShellOperation` 入口校验 `task_id` 字符白名单及捕获路径（绝对路径、不含 `..`）。
- 沙箱 `ShellOperation` 显式声明不支持前台超时 fallback 并补齐后台签名透传；TerminalBench shell backend 兼容新后台参数。`psutil` 增加为依赖用于后代进程检查。

## 验证

- 覆盖后台启动与输出落盘、超时 detached 与部分输出、自后台化 `shell_exited`、纯 sleep 排除、捕获清理、UTF-8/GBK 启发式解码、注入键隔离与路径校验、revert 超时判定、prompt 文案与 Windows elevation 回归。
- 相关单测：`tests/unit_tests/harness/tools/test_bash/`、`tests/unit_tests/core/sys_operation/local/test_shell_operation.py`、`test_output_encoding.py`、`test_capture_cleanup.py`、`tests/unit_tests/harness/tools/test_shell_tools.py`、`test_tool_render_for_llm.py`、`tests/unit_tests/harness/revert/test_revert_confirmation_flow.py`、`tests/unit_tests/harness/prompts/test_tool_descriptions.py`、`tests/unit_tests/rsi/test_terminal_bench_runtime.py` 等；最终定向回归通过。

## 边界

- 未限制 detached 后后台进程的持续写盘体积；写入上限需改为管道 drain 模型，后续单独处理。
- 宿主配套 AI 审查中提到的 `bash_output` / `bash_kill` 工具由 jiuwenswarm 宿主提供，agent-core SDK 独立使用时仅保留通用输出查询指引。
