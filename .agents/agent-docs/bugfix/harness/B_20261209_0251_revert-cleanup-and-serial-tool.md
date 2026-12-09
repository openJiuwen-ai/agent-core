---
id: B_20261209_0251_revert-cleanup-and-serial-tool
title: 撤销工具可与同一步其他调用并行；撤销模块的死代码与文档遗漏
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/tool.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/objects.py
  - openjiuwen/harness/revert/manifest.py
  - openjiuwen/harness/revert/workspace.py
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/AGENTS.md
  - tests/unit_tests/harness/revert/test_model_revert.py
  - tests/unit_tests/harness/revert/test_revert_effects.py
  - tests/unit_tests/harness/revert/test_revert_storage_and_scan.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销工具并行与模块清理 修复记录

本文用到的词：
- **同一步**：模型一次回复里同时发出的几个工具调用。core 默认并行执行它们，卡片标了 `parallel_safe=False` 的除外。
- **扫描**：撤销模块在每次可能有改动的调用前后各读一遍工作区，两次之差算作这次调用的改动；撤销自己执行时也这样扫描。

例子：模型在同一步发出 `bash: printf v2 > a.txt`（#5）和 `revert_operations(op_ids=[3])`。两者都要人确认（前者由权限 rail，后者由撤销确认），
人分别同意后一起恢复运行。

## 现象与影响

- **撤销与同一步的其他调用同时运行**：撤销工具不在"可能有改动"的工具里，卡片保持可并行。例子里 #5 和撤销同时运行，
  撤销前后的扫描把 `a.txt` 的变化算进撤销自己的记录；#5 的扫描也可能看到撤销写回的文件。设计 §5.9 写的是"同样受串行约束"。
- **死代码**：`ObjectStore.usage/unused_bytes/sweep/added_bytes`、`Manifest.same_content/skipped/build_outputs`、`EffectOutcome.KEPT/NOT_EMPTY`
  没有调用方；外部路径的副本另建了一个指向同一目录、不设上限的 `ObjectStore`，而外部备份本来就以不受上限的方式写入。
- **文档遗漏或过时**：`side_effect` 是必填、全局安装声明 `none`、`file_size_cap` 的实际含义、只豁免顶层 `.git`、`.tox` 不记录、
  硬链接与扩展属性不处理都没写；F 文档说 `unchecked` 不进签名（实际进）、I-06 一节还写着已不存在的 `PermissionInterruptRail.engine`；
  S_05 没写撤销对工具卡片的改动和 shell、cron 结果的新字段；B_0911 还按已删除的 `KEPT` 行为描述；S_20 与 harness AGENTS.md 的文件列表不全；
  副本路径写成 `<sha256 前两位>/<sha256>`（实际是其余 62 位）。

## 关联设计与当前契约

设计 D-05、§5.9（会写的调用逐个执行，模型的撤销同样串行），§9.2（已知限制）。S_20 范围、不变量 28、接口表、模型工具与数据表。
本次修订 S_20 上述各处、S_05 新增一节、设计 §9.2 与 §10、F 文档（I-06 后续、`unchecked` 更正、实施演进）、B_0911 两处后续说明、harness AGENTS.md 模块地图。

## 根因与修复决策

**撤销工具串行**。`prepare_agent` 只把"可能有改动"的工具改为串行，撤销工具自己记录、不在其中。在 `revert_operations` 的卡片上直接写
`parallel_safe=False`：它和会写的调用一样要前后扫描。

**删死代码**。上述方法、字段和枚举值都没有调用方，`build_outputs` 也不持久化。`KEPT`、`NOT_EMPTY` 自 2026-12-08 统一撤销逻辑起不再产生，
只出现在那之前开发版本存下的已完成撤销单里；这些撤销单只在"中途退出的撤销"那条路径上会被整体读取。功能尚未发布，不为开发数据保留兼容。

**外部副本共用工作区的对象存储**。两个存储指向同一目录，外部备份写入时本来就不检查上限（`capped=False`），第二个实例多余。

**小处**：`set_mode` 用第一次 `stat` 的结果判断是不是目录（含 Windows 的重解析点），不再 stat 第二次；
后台进程的判断改为"shell 调用、状态是 started，且本地 shell 的输出带着有效凭据"，其余情况照旧记 `NO_PROCESS_HANDLE`。

核对后不改的（审阅时认为有问题，查明不是）：

- 撤销命令执行前的注入检查不重复：bash/PowerShell 工具只在 `OPENJIUWEN_BASH_STRICT=1` 时自己检查，缺省不查；去掉后 `rm -r $(pwd)/cache` 这类反向命令会被直接执行（现有测试即失败）。
- 删除会话时先等首次扫描、再等备份任务不重复：首次扫描在开始拷贝文件之前（读旧基线）就可能被等待，那时备份任务还不存在。
- `simple_commands` 与 `parse_literal_shell` 用途不同：后者为授权而设，遇到管道、变量、多条命令就不给结果，也不支持 Windows；撤销需要对任意命令尽力拆分。
- `parse_args` 已复用运行工具时的解析（`AbilityManager._parse_tool_arguments_with_repair`），比 `PermissionInterruptRail.parse_tool_args` 多修复缺右括号的参数。
- `external._read_regular` 按父目录句柄（`dir_fd`）读取，symphony 的 `open_regular_file_no_follow` 按路径读取，且属于 symphony 内部，不跨包依赖。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-revert-pr` 上本次的修复与测试提交。swarm 前端仍有 `kept`、`not_empty` 的显示文字，在 swarm 单元里删除。

单元测试：

- `test_model_revert.py`：撤销工具卡片 `parallel_safe` 为 `False`（修复前为 `True`，失败）。
- `test_revert_effects.py`：后台进程没有可用凭据时不记 pid、记 `NO_PROCESS_HANDLE`（保护后台判断的改写）。
- `test_revert_storage_and_scan.py`：目录被换成链接时 `set_mode` 返回 `it is no longer a directory`，链接目标的权限不变（保护单次 stat 的改写）。

撤销模块、rail 事件路由与中断 rail 测试共 270 项通过。

## 防错模式与资料同步

- 自己记录、自己扫描的工具，并行约束要写在自己的卡片上，不能依赖"会写工具"名单。
- 已同步：S_20 范围、不变量 28、接口表、模型工具、数据表、文件列表；S_05 新增"工具撤销对工具的要求"；设计 §9.2、§10；
  `F_20261130_0350_tool-undo`；`B_20261208_0911_directory-permission-revert-does-nothing`；`openjiuwen/harness/AGENTS.md`。

## 遗留与后续

- `.tox` 里的测试环境不记录、不撤销；需要时可让扫描识别 `.tox/<env>` 这一层的环境。
- 用给人看的 `detail` 常量（`FROM_LISTS`、`MODEL_GIVEN`）区分命令来源，没有单独的字段；两处都引用同一常量，改字段要动撤销单结构和 swarm。
