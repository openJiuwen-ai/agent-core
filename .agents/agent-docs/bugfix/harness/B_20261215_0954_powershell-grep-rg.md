---
id: B_20261215_0954_powershell-grep-rg
title: Windows PowerShell 下 GrepTool 调用 ripgrep 失败
type: B
author: yangzequ
author_email: yangzequ1@huawei.com
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/tools/filesystem.py
- tests/unit_tests/harness/tools/test_rg_binary.py
designs: []
design_note: 明确的 Windows PowerShell 兼容性修复，属于现有 GrepTool 工具契约内的失败语义修正，未建立独立 D 文档。
---

# Windows PowerShell 下 GrepTool 调用 ripgrep 失败

## 现象与影响

Windows PowerShell 执行 `GrepTool` 的 ripgrep 分支时，命令以被引号包裹的可执行文件路径开头，
PowerShell 将其解析为字符串而不是命令调用，导致搜索失败。该失败的退出码为 1，原实现又把所有
退出码 1 视为“无匹配”，因此错误不会透传给模型。

## 关联设计与当前契约

本修复沿用 `S_05_tools-contract.md` 中 `ToolOutput` 的失败语义：工具错误返回
`success=False` 和 `error`，合法无匹配仍返回成功结果。无独立 D 文档。

## 根因与修复决策

- Windows 命令构造在引号包裹的 ripgrep 路径前增加 PowerShell 调用运算符 `&`。
- 退出码 0 始终成功；退出码 1 只有在 stdout 有匹配内容或 stderr 为空时才成功；stderr 非空时按工具错误处理。
- 不增加 `--no-ignore`，避免改变 GrepTool 现有的忽略规则语义。

## 回归证据与适用范围

在 Windows、Python 3.11.14 环境下，`test_rg_binary.py` 的 24 项测试通过，覆盖 Windows/POSIX 命令
前缀、合法无匹配、ripgrep 错误输出和错误透传。相关工具组合测试为 177 项通过、6 项跳过、1 项既有
`test_grep_tool` 失败；该用例的临时目录位于仓库内并被 ripgrep ignore 规则跳过，独立复现确认文件存在，
而同一 PowerShell 命令对仓库内普通文件可正常返回匹配，故未将该环境问题混入本修复。

## 防错模式与资料同步

本次将 PowerShell 的调用约定和 ripgrep 退出码 1 的 stderr 判定固化为单元回归。已新增本记录并将在
文档同步命令中刷新 bugfix 索引；未修改 S_05，因为工具统一返回契约没有变化。

## 遗留与后续

pytest 临时目录位于仓库内时的 ignore 规则交互仍需另行决定是否调整测试夹具；不属于本次 PowerShell
调用修复范围。
