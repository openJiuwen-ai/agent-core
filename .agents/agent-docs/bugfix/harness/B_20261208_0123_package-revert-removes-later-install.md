---
id: B_20261208_0123_package-revert-removes-later-install
title: 撤销一次包升级，卸载了之后独立安装的包
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/dependencies.py
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_revert_effects.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销一次包升级，卸载了之后独立安装的包 修复记录

本文用到的词：
- **包改动**：一次调用前后，同一环境里版本变了的包。记录为 `PACKAGE` 改动，键是 `<环境>::<包名>`，值是调用前和调用后的版本，不存在时为空。
- **调用前包列表**：`packages_before[环境]`，调用前这个环境的整份包列表。
- **恢复动作**：撤销单里的 `RESTORE_ENV` 动作。它的 `detail` 是给人看的说明。

贯穿全文的例子：已有的 `.venv` 预装 foo 1.0，没有 bar。同一会话依次执行五次调用，foo 和 bar 互不依赖：

| 操作 | 做了什么 |
| --- | --- |
| #1 | 新建 `订单.csv` |
| #2 | foo 从 1.0 升到 1.1 |
| #3 | 修改 `订单.csv`，新建 `备货单.csv` |
| #4 | 安装 bar 2.0 |
| #5 | 修改 `备货单.csv` |

## 现象与影响

- 实际：只勾选 #2。确认单只列出 #2，动作写"恢复 .venv"，没有提到 bar。执行返回 `completed`，
  但环境里 foo 回到 1.0，bar 也被卸载了，而 #4 仍显示未撤销。需求方在 WorkSwarm 上复现。
- 预期：foo 回到 1.0，bar 2.0 保留，#4 之后仍可单独撤销。
- 影响：在虚拟环境和 npm 项目里，撤销一次包调用会删掉之后其他调用装的包，或者把之后升级的包改回去。
  这些调用仍显示有效，看板和实际环境对不上。

## 关联设计与当前契约

设计 `D-20261129-1937-tool-undo` 前后矛盾：D-04 写的是"按改前的包列表重装 / 卸载"，§5.11 却按"环境 + 包名"判断两次调用是否相关。
结果是连带只看包名，执行却恢复整份列表。本次按需求方给的方向修订 D-04：只动这次调用改过的包。修订记在设计 §10。
契约 S_20 新增不变量 14。

## 根因与修复决策

根因：`manager._restore_env()` 拿 #2 的调用前包列表 {foo 1.0} 当目标，和当前的 {foo 1.1, bar 2.0} 比较，算出"装回 foo 1.0、卸载 bar"。
而连带规则按包名判断：#4 的对象是 `.venv::bar`，#2 的是 `.venv::foo`，两者不相关。所以 #4 不在撤销单里，执行时它装的 bar 却被删了。
确认单的动作只写环境名，人看不出会卸载 bar。

修复：

- 执行：虚拟环境和 npm 项目（`dependencies.by_list` 为真）改用 `restore_packages(root, env, before)`。
  `before` 取自这次调用记录的包改动（`planning.package_changes`）。
  - 调用前有版本的包，装回那个版本；调用前没有的包，卸载。
  - 已经是调用前状态的包跳过，不跑命令。
  - 其余包一概不动。
  - 执行后重读环境核对，不一致就返回错误，该动作记 `FAILED`。不只看包管理器的退出码。
- 确认单：`RESTORE_ENV` 的 `detail` 写出逐包变化，由 `planning.package_detail` 生成，例如 `foo 1.1 → 1.0`、`uninstall bar 2.0`、`reinstall x 1.0`。
  清单里的撤销摘要也带上它：`restore the packages of .venv: foo 1.1 → 1.0`。
- 模型收到的撤销说明同样带上逐包变化，例如"已撤销：恢复依赖 work/.venv（foo 1.1 → 1.0）"。
- 只能整体恢复的环境不变：pnpm/yarn 项目按锁文件、conda 环境按修订号。之后改过同一锁文件或修订号的调用，照原规则被连带，列在撤销单上。
  这类动作的说明写 `the whole environment, as before the call: …`。
- 包名和版本都取自记录，不写死任何包名。没有靠"把 #4 一起撤掉"来规避。

考虑过但没有采用的做法：

- 同一环境的调用一律连带（撤 #2 时带上 #4）：拒绝。需求方明确不要；foo 和 bar 无关，人只想撤 #2。
- 用"调用前列表加上之后各调用的改动"推算目标列表：拒绝。结果和只处理本次改过的包一样，却更复杂；
  调用之外的改动没有记录，推算反而会出错。
- 撤销前检查别的包是否依赖被撤回的版本：没有做，见"遗留与后续"。

## 回归证据与适用范围

候选：agent-core-undo 与 jiuwenswarm-undo 的 `feature/tool-undo` 分支，本次提交。swarm 看板的确认单显示动作说明。

单元测试（`tests/unit_tests/harness/revert/test_revert_effects.py`）：

- `test_reverting_an_upgrade_leaves_a_later_independent_install`：上面的五步例子，用真实的虚拟环境和 pip。
  - 撤销 #1 的撤销单顺序为 #5、#3、#1。
  - 只选 #2 时撤销单只有 #2，动作为 `(".venv", "foo 1.1 → 1.0")`。执行后环境为 {bar 2.0, foo 1.0}。
  - #2 已撤销，#4 仍可撤销。再单独撤销 #4，环境只剩 foo 1.0。
  - 修复前这条测试在动作说明处失败（说明为空）。只撤掉执行器的修复时，执行后 bar 被卸载（变异检查）。
- `test_reverting_an_npm_upgrade_leaves_a_later_independent_install`：npm 项目用 `--no-save` 安装，撤销后同样只回退 left-pad。
- `test_a_package_manager_that_claims_success_without_the_change_is_caught`：pip 返回成功却没改环境时报错；已是调用前状态的包不跑命令。
- 原有的 `test_a_package_install_in_the_workspace_environment_is_reverted` 改为断言带说明的摘要。
- 五步测试还断言模型收到的撤销说明含 `foo 1.1 → 1.0`、不含 bar。
- 变异检查新增 4 项：执行器仍按整份列表恢复、确认单不写包、给模型的说明不写包、相信 pip 的退出码。全部 22 项都被发现。
  revert 测试 43 个、MCP 注解测试 2 个通过。

真实 WorkSwarm 链路（2026-12-08）。临时实例使用独立 home、独立端口、本地假模型、本地 wheel 和 `PIP_NO_INDEX=1`，没有动需求方的测试实例：

1. `.venv` 预装 foo 1.0，`import bar` 报 `ModuleNotFoundError`。五步执行完后，`.venv/bin/python -m pip list` 显示 bar 2.0、foo 1.1。
2. 在看板上预览撤销 #1：顺序为 #5 → #3 → #1，然后取消。
3. 用无头 Chrome 在真实页面上只勾选 #2。确认单为"撤销 1 项操作；#2 bash: …pip install … foo==1.1；· 恢复依赖 work/.venv foo 1.1 → 1.0"。
   确认后显示"全部完成"。
4. `pip list` 显示 bar 2.0、foo 1.0；`import bar` 成功，版本 2.0。`订单.csv` 和 `备货单.csv` 的内容不变。
5. 操作历史：#2 `reverted_by=6`，不可再撤；#4 `reverted_by` 为空，可撤销。
6. 只勾选 #4。确认单为"恢复依赖 work/.venv uninstall bar 2.0"。执行后 `pip list` 只剩 foo 1.0，`import bar` 失败；#4 `reverted_by=7`。

未验证：conda、pnpm、yarn 的真实包管理器。它们仍走原来的整体恢复，本次没有改这部分。

## 防错模式与资料同步

- 连带范围和执行范围要用同一套对象：按包名判断相关，就只能按包执行；要按整个环境执行，就必须按整个环境连带。
- 包管理器返回成功不等于环境已经恢复，执行后要重读核对。
- 已同步：设计 D-04、§5.11、§9.2、§10；S_20 不变量 14 和动作顺序；`F_20261130_0350_tool-undo` 的实施演进；swarm 的 `F_20261130_1549_tool-undo-drawer`。

## 遗留与后续

- 只撤某个包时不检查依赖：之后装的包如果要求升级后的版本，撤销后它可能无法使用。已写进设计 §9.2。
- 调用之外改的包（例如人在终端里装的）没有记录。撤销时不会动它们，也不会提示。
- 普通的 `npm install`（不带 `--no-save`）会改 `package.json` 和 `package-lock.json`，所以同一项目的两次安装按文件相关，照样被连带。
  这是预期行为：这两个文件确实被两次调用都改过。
