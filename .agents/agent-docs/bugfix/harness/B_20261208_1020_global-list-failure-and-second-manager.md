---
id: B_20261208_1020_global-list-failure-and-second-manager
title: 全局包清单读取失败时安装记录消失；一条命令用两个包管理器时只覆盖第一个
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/dependencies.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/tool.py
  - tests/unit_tests/harness/revert/test_revert_global_lists.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 全局包清单读取失败时安装记录消失；一条命令用两个包管理器时只覆盖第一个 修复记录

本文用到的词：
- **全局包清单**：调用前后各读一次的某个包管理器的全局安装列表（`npm ls -g`、`brew list` 等，`dependencies.list_global`）。两次相减得到这次调用装了、删了、改了什么，再据此生成卸载或重装命令。
- **缺口**：某个包管理器的清单读不到，它这次的变化无法确认，记在 `OperationRecord.generated_cannot` 里。

贯穿全文的例子：模型执行 `npm install -g fix5-multi-a.tgz && brew install fix5-brew-a`，事先已全局装有 `baseline-jq`。
npm 是真实 CLI，用隔离的全局前缀和离线本地包；brew 是测试替身（脚本把包记在一个目录里，`brew list` 列出目录内容）。工作区内没有文件变化。

## 现象与影响

- 实际（修复前）：
  - 调用前或调用后读不到 npm 的清单，这次安装从撤销清单里消失。模型申请撤销 #1 得到 `there is no operation #1`，而 `npm ls -g` 能查到包。
  - 同时用 npm 和 brew 的命令只列出排在前面的那个管理器；撤销只卸载它，另一个包还在，结果却是"全部完成"。
- 预期：读不到清单时保留操作编号，说明哪个包管理器、哪个阶段读不到，不猜卸载命令。多个管理器各自列清单、各自生成动作；只能撤一部分时，确认前列明，执行后如实报告剩下的效果。
- 影响：用户看不到确实发生过的全局安装；混合安装撤一半还报告成功。

## 关联设计与当前契约

设计 D-04 规定全局包安装"按调用前后的全局列表生成卸载命令"，没有说多个管理器和列表读不到的情况。本次在 D-04、§5.8 各补一条，S_20 新增不变量 21。

## 根因与修复决策

根因：
1. `dependencies.global_manager` 遇到第一个全局包管理器就返回，`_observe_before` 只列它的清单，后面的管理器不看。
2. 调用前读不到清单时不保存调用前清单，调用后读不到时跳过对比。两种情况都不产生变化，也不留原因。一次没有任何变化的调用不进撤销清单。

修复：

- `global_managers(command)` 按出现顺序返回命令里的每个全局包管理器（同一个只出现一次）。调用前后对每个管理器各列一次清单，分别生成动作，顺序与命令中一致。
- 某个管理器调用前或调用后读不到清单时，不为它生成命令，在 `generated_cannot` 里记一条原因，例如：
  `the npm global package list could not be read before the call, so what the call installed, removed or changed with npm is unknown and is not reverted`。
  这条原因会让操作留在清单里：
  - 这条命令只用了一个管理器时，看板上该项不可选并显示原因；模型的清单写 `#1 bash: … — cannot be reverted: <原因>`；申请撤销时拒绝并给出原因。
  - 其他管理器还有可撤的动作时，该项仍可选（`planning.refusals`：原因全是清单缺口、且还有可撤内容的操作不拒绝）。看板写"撤销后仍会留下：<原因>"，模型清单写 `— stays after the revert: <原因>`，确认单列"撤不了：<原因>"；执行后结果为"部分完成"，说明写"仍然有效、撤不回：<原因>"。
- 顺带修正：通过路径调用的 pip 原来只按程序名判断。相对路径或虚拟环境里的 pip 不再当作全局；绝对路径的非虚拟环境 pip 用同一个解释器列清单和卸载。

考虑过但没有采用：

- 读不到清单时按命令文本猜要卸载的包：包名、版本、依赖都可能与命令不同，用户要求"不能猜"。
- 有一侧读不到就整项拒绝：另一个管理器的安装明明可以撤，没必要连带不撤；把剩下的效果在确认前写清楚即可。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-undo` 的 8e3c00b27（修复）与 a9a50665f（测试）；看板显示"撤销后仍会留下"来自 jiuwenswarm-undo 的 7dce144be。

单元测试（`tests/unit_tests/harness/revert/test_revert_global_lists.py`，npm、brew 都是把包记在目录里的替身）：

- `test_an_install_whose_list_cannot_be_read_stays_listed_with_its_reason`：调用前、调用后两种；安装本身成功，操作 #1 在列且不可撤，原因写明管理器和阶段；模型清单相同；没有生成卸载命令；申请撤销被拒绝且带原因。
- `test_one_command_installing_with_two_managers_is_reverted_for_both`：npm 在前、brew 在前两种；两个动作的顺序与命令一致；撤销后两侧都只剩原有的包。
- `test_when_one_list_fails_the_other_manager_is_reverted_and_the_rest_is_reported`：brew 读不到、npm 读不到两种；操作可选并写明剩下的效果；确认单"cannot revert"；结果 `PARTIAL`；说明写"仍然有效、撤不回"；只有读得到的一侧被卸载。
- `test_each_global_manager_of_a_command_is_found_once_in_order`：多个管理器的顺序与去重；相对路径和虚拟环境里的 pip 不算全局，绝对路径的系统 pip 用该解释器。
- 修复前的代码上这些测试全部失败；变异检查新增 5 项（只列第一个管理器、读不到时丢弃另一侧、有缺口就整项拒绝、虚拟环境 pip 当全局、模型清单不写剩下的效果），全部被发现。

真实 WorkSwarm 链路（2026-12-08，临时实例）。页面操作是真实看板；清单读取失败是故障注入（在列清单的函数里按管理器、按第几次调用抛错，每次注入写进 `instruments.jsonl`）；npm 用 `npm ls -g --prefix <隔离前缀>` 核实，brew 替身用其目录核实。

| 场景 | 修复前（core 3939f4d9a） | 修复后（最终代码，会话 `f5fin-*`） |
| --- | --- | --- |
| 调用前读不到 npm 清单（`p1`） | 看板与模型清单都没有这次安装；模型撤 #1 得到 `there is no operation #1`；`npm ls -g` 有 `fix5-pre` | 看板 #1 在列、不可选，显示上面的原因；模型清单 `#1 bash: npm install -g … — cannot be reverted: the npm global package list could not be read before the call, …`；模型申请撤销得到 `#1 cannot be reverted: …`；`npm ls -g` 有 `fix5-pre`，没有被猜着卸载 |
| 调用后读不到 npm 清单（`p2`） | 同上，`fix5-post` 在 `npm ls -g` 里 | 同上，原因为 `… could not be read after the call, …` |
| npm 在前（`npm_first`） | 只列 npm，撤后"全部完成"，brew 的包还在 | 确认单依次 `npm uninstall -g fix5-multi-a`、`brew uninstall fix5-brew-a`；全部完成；`npm ls -g` 没有 `fix5-multi-a`，brew 目录只剩 `baseline-jq` |
| brew 在前（`brew_first`） | 只列 brew，撤后"全部完成"，npm 的包还在 | 确认单依次 `brew uninstall fix5-brew-b`、`npm uninstall -g fix5-multi-b`；全部完成；两侧都只剩原有的包 |
| 调用后读不到 brew 清单（`brew_fails`） | — | 看板该项可选，"撤销后仍会留下：the brew global package list could not be read after the call, …"；确认单只有 `npm uninstall -g fix5-multi-c`，另列"撤不了：…"；结果"部分完成"，"#1 bash: 部分撤销 … 没有撤销：…"；模型说明"部分撤销：已执行 npm uninstall -g fix5-multi-c；仍然有效、撤不回：the brew global package list …"；`fix5-multi-c` 已卸载，`fix5-brew-c` 还在 |
| 调用后读不到 npm 清单（`npm_fails`，brew 在前） | — | 与上一行对称：确认单只有 `brew uninstall fix5-brew-d`；结果"部分完成"，"没有撤销：the npm global package list could not be read after the call, …"；模型说明"仍然有效、撤不回：the npm global package list …"；`fix5-brew-d` 已卸载，`fix5-multi-d` 还在 `npm ls -g` 里 |

## 防错模式与资料同步

- 观测失败要变成记录里的一条原因，不能变成"什么也没发生"。
- 一条命令里出现几个外部系统，就分别观测几个；只能处理一部分时，确认前列出范围，执行后照实报告。
- 已同步：设计 D-04、§5.8、§10；S_20 不变量 21；`F_20261130_0350_tool-undo` 的实施演进。

## 遗留与后续

- 只认识 npm、pnpm、yarn、brew、pip、conda。其他全局安装方式（如 `cargo install`、`go install`）仍按普通 shell 效果处理，靠模型给 `reverse_command`。
- Homebrew 只用测试替身验收，没有在真实 Homebrew 上安装卸载。
