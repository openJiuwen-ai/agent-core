---
id: F_20261208_0936_background-tool-execution
title: 后台工具执行实施记录
type: F
author: dingchi
modules:
  - openjiuwen/core/foundation/tool
  - openjiuwen/core/single_agent
  - openjiuwen/core/sys_operation
  - openjiuwen/harness/tools/shell
files:
  - openjiuwen/core/single_agent/tool_registry.py
  - openjiuwen/core/single_agent/tool_runtime.py
  - openjiuwen/core/single_agent/ability_manager.py
  - openjiuwen/core/single_agent/background_notices.py
  - openjiuwen/core/single_agent/agents/react_agent.py
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/harness/schema/config.py
  - openjiuwen/harness/schema/interaction.py
  - openjiuwen/core/sys_operation/managed_shell.py
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - openjiuwen/harness/tools/shell/bash/_tool.py
  - openjiuwen/harness/prompts/tools/bash.py
  - openjiuwen/harness/tools/shell/powershell/_tool.py
  - openjiuwen/harness/prompts/tools/powershell.py
designs: []
design_note: 依据跨仓开发稿《后台工具执行与会话通知详细设计方案》v1.0；未登记正式 D 编号。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261208_0936_background-tool-execution.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 5ad4483715788655430833087d85dab032d51f59
  migration_sha256: bad75c47005bebce26f2c39706facd038cc531fb05a11e392f5839f83be9bdc0
migration_source: .agents/agent-docs/features/F_20261208_0936_background-tool-execution.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 5ad4483715788655430833087d85dab032d51f59
migration_sha256: bad75c47005bebce26f2c39706facd038cc531fb05a11e392f5839f83be9bdc0
---

# 后台工具执行实施记录

- 日期：2026-12-08
- 依据：工单 01–06；设计 §2.3、§3.2–3.3、§3.6、§4.1–4.2 与 ADR-0005。
- 当前契约：[S_05 工具契约](../specs/harness/S_05_tools-contract.md)。

## 决策

- 01 用仅框架可见的 `ToolCard.background` 声明策略，由 `AbilityManager` 在注册、替换和卸载时维护。
- 02 只接已通过原权限检查的本地 Bash 显式请求。用一个 `ToolExecutionHandle` 持有一次 `invoke()`；进程和管道就绪是交接点。按会话计并发，并在取消、丢弃回执或会话结束时等待清理。没有可接收回调的 host 保持旧 PID-only 路径。
- 复用 Windows Job / POSIX 进程组及 `execute_cmd` 的校验与启动逻辑；不先启动旧后台进程再迁移，不把同一进程同时放进两套进程表。两路管道持续排空，只保留有界尾部，不复用可能写出大文件的前台渲染器。
- 完成事件的两个条件互相独立：工具已完成并收好摘录，且宿主已确认回执写入。任务结束在先时暂存；取消、回执确认失败或会话代次失效时静默清理。

## 验证

- Windows / Python 3.11，按当前锁定依赖安装 `observability` extra 后运行定向 pytest。新回归通过真实本地命令验证只启动一次、双管道尾部、回执的两种先后顺序、容量、权限拒绝、交接前后的取消边界、会话结束和硬超时。
- 新增 1 个行为测试文件，5 个场景（包含真实子进程回收）。注册、旧 Bash 和 Shell 所有权定向回归合计 59 项通过；工具描述及输入参数测试另有 50 项通过。另一个旧用例 `test_timeout_returns_collected_output` 的 POSIX 语法在 Windows 自动模式下按 CMD 解释；在工单 01 基线复现，未夹带修改。
- 未运行全量 CI、其他操作系统的实际进程或真实会话通知。02 的测试回调模拟确认；PowerShell 和真实会话接线留在后续工单。

## 2026-12-08 工单 03：等待到期继续后台执行

- 按 ADR-0005，显式 `true` 立即请求交接，`false` 和缺省同样服从已配置阈值。等待从本地进程及管道就绪起算，不把权限等待算入阈值；原硬截止时间在交接时不重置。
- 只停止等待，不用 `wait_for` 取消原执行，也不重启进程。命令及管道已完成、硬截止已到、前台已取消时不交接；自动交接超限时只清理本次执行。未交接的结果使用原前台渲染，交接后只保留有界尾部。
- Windows / Python 3.11：复用 `test_bash_background_runtime.py`，共 10 个场景验证正常前台输出、同一 PID 与前后输出、硬截止先到或重合、交接后硬超时、以及交接前后取消和容量。不新增测试文件。同批 114 项定向回归通过；既有 Windows 超时用例仍按工单 02 的基线结论排除。

## 2026-12-08 工单 04：PowerShell 共用后台执行

- PowerShell 仅将既有 `background` 参数映射给 Runtime；Bash 仍使用自己的 `run_in_background`。两者复用本地后端准入、进程所有权、硬截止时间、交接及完成通知。保持原权限和命令校验；未挂载 Runtime 或没有回调时兼容原路径。
- 执行仍由 PowerShell 自己解释退出码。交接后使用同一有界输出摘录，不写完整输出文件；短命令保留原前台渲染。未实现真实会话通知，留在后续工单。
- Windows PowerShell 5.1 / Python 3.11：在原测试文件补充 5 个实机用例，覆盖显式与自动交接、PID 及任务 ID、退出码与有界双路输出、硬超时／单任务取消／会话结束的子进程清理；同时验证权限和本地命令约束。定向回归共 151 项通过、5 项跳过，排除工单 02 已确认的 1 项 Windows 基线失败。未运行全量 CI。

## 2026-12-08 工单 05：轮内后台通知

- 原回执写入后，完成回调将结果放进独立会话队列；ReAct 在已有 steer 后领取，不插入工具调用和对应结果之间。按照固定通知 ID 验证上下文写入，失败前未写入才释放。
- 在本轮仍有模型预算时，纯文本模型请求中到达的完成通知可促成一次新模型请求；已收尾或暂停时在原队列等待。结束交互时丢弃本代通知并清理进程。
- Windows / Python 3.11：3 个定向测试覆盖真实短任务回执、steer 与完成通知顺序，并模拟上下文写入前/后的异常；38 个 DeepAgent 交互回归通过。空闲唤醒留待工单 06。

## 2026-12-08 工单 06：空闲轮唤醒

- 完成回调唤醒已有 supervisor。普通待办和普通 follow-up 优先；后台系统工作只引用会话队列，由运行中的 ReAct 写入通知，不添加普通用户输入。审批／交互等待期间不主动开轮。
- 可跨轮读端直接承载；登记宿主回调的单请求读端结束原请求后，由宿主传稳定请求 ID 重新 attach。专用读端不承载普通排队工作，结束标记仍走原转发确认。
- 连续系统轮达到 `max_background_system_turns`（默认 8）后，本轮仍可通知但不再允许后台启动。用户输入或交互回复重置计数；停止会话清除通知、工作项及进程。
- Windows / Python 3.11：用真实本地 Bash 命令和测试模型验证 Core 复用读端及独立接流两条链路；58 个定向测试通过。未运行真实浏览器或外部模型。

## 2026-12-09 自动转后台开关

- Web 实测发现自动转后台因阈值默认 `None` 且无入口而从不生效。新增 `ToolBackgroundConfig.allow_auto_background`（默认 `False`），阈值默认改为 120000 ms；只有本地 Bash / PowerShell 卡片开启该开关，其他工具即使开启 `allow_background` 也只支持显式后台。
- 两个参数共同决定自动交接：开关关闭、阈值为 `None` 或非正数时一直前台等待。显式 `true` 不受开关影响；`false` 或不传仍服从 ADR-0005。命令 `timeout` 不晚于阈值时按硬超时处理。
- Windows / Python 3.11：在原 Bash / PowerShell 实机夹具中校验卡片默认值及开关关闭时不计算前台阈值；同批 254 项定向回归通过、10 项跳过，仅排除工单 02 已确认的 Windows 基线失败 `test_timeout_returns_collected_output`。未重启 Web 测试实例验证。

## 2026-12-10 PowerShell 后台参数统一

- 统一 Bash 和 PowerShell 的模型调用参数为 `run_in_background`。PowerShell 未传新名时仍识别旧名 `background`，但不在 schema 中同时暴露两个开关。两者冲突时以新名为准，包括显式 `false`。
- 受管交接、暂停启动检查、调用预算与仅返回 PID 的旧路径均按同一顺序读取参数。自动阈值、硬超时和权限契约不变。
- Windows / Python 3.11：本地 PowerShell 新旧参数均验证了受管回执、通知和暂停启动；另验证模型 schema、参数冲突与兼容 PID 路径。后台运行、PowerShell、工具输入 schema 与调用超时定向回归共 86 项通过、5 项跳过。

## 2026-12-10 后台回执与完成通知文案

- 显式和自动交接共用已有的工具回执，明确说明会自动通知，无需轮询、寻找输出文件或用 sleep 等待。完成提醒要求逐项汇报一次，与前台结果分开并注明任务 ID。
- 只替换模型可读文案，不以调度限制强制结束本轮。保留 `ToolMessage` / 内部 `UserMessage`、结果正文与转义、元数据、发出时机和原有去重机制。仅返回 PID 的兼容路径不承诺通知。
- Windows / Python 3.11：复用显式、自动交接用例核对回执全文，复用写入异常用例核对成功与失败合并通知的全文、角色、字段、转义和去重。含模型替身的 ReAct / DeepAgent 用例在内，Core 定向回归共 129 项通过、5 项跳过；跨仓运行 Swarm 后台通知测试 2 项通过。未用真实模型或浏览器验证文案对模型行为的影响。

## 2026-12-14 交互轮异常退出后的后台通知

- 审批生效后，模型报错或写流取消曾导致等待标志残留，空闲会话无法接收后台通知。反过来，初次中断已保存时取消写流，后台读端可能在审批前接入。
- DeepAgent 优先采用轮次明确返回的等待状态。轮次失败或取消且状态未知时，按会话的中断记录更新等待标志。读取失败时保留原状态，避免误清仍有效的审批。
- Windows / Python 3.11，使用测试模型和真实审批流程。新增 5 项回归，覆盖初次中断写流取消、回复处理前失败、审批后模型异常、写流报错和写流取消。原工作区 3 项失败，修复后 5 项通过。仍待审批时禁止后台接流，用户回复后工具只执行一次，通知只注入一次。后台通知、DeepAgent 交互及中断测试共 70 项通过。

## 2026-12-14 后台执行条件与通知回读

- 按会话、轮次和回执状态分步判断任务归属，保留前台中止、后台完成投递和空闲接流的原有顺序。仅内置本地 Shell 参与托管，沙箱和自定义子类不参与。
- 通知写入报错且无法回读时记录警告，保留原写入异常和待核对的通知。回读恢复后，已落入上下文的通知只确认，未写入的通知补写一次。
- Windows / Python 3.11 定向回归覆盖通知回读失败、Shell 后端选择、交互中断、工具超时及进程回收。原测试 194 项通过，5 项因环境无法调用 tasklist 核验子进程而失败。仅在本地用 Windows 进程句柄检查退出状态后重跑，199 项通过。

## 2026-12-21 自动转后台默认等待时间调整

- 为缩短长命令占用前台的时间，将本地 Bash 和 PowerShell 共用的自动转后台默认等待时间从 120 秒调至 60 秒。显式请求仍在进程就绪后立即交接，命令的硬超时、工具说明和通知格式保持原样。自定义阈值仍以工具卡片为准。
- Windows 实测两条 65 秒的命令，BashTool 使用 cmd 后端，PowerShellTool 使用本地 PowerShell。均省略后台参数，在 60.06 秒收到回执，随后原进程各完成一次并收到一次完成通知。
- 定向回归 34 项通过，另 5 项在 tasklist 查询处失败。用 Windows 进程句柄替换测试中的退出检查后，5 项均通过，另有 1 项活进程对照通过。

## 2026-12-21 PR 复查

- Bash 和 PowerShell 的中英文 `run_in_background` 参数说明已同步为默认 60 秒。测试直接核对 `ToolCard.tool_info()` 中的描述与卡片的自动转后台阈值。命令硬超时不变。
- Windows 宿主启动器下的进程归属修复和实测结果见[受管 Shell 启动故障记录](../bugfix/core_runtime/B_20261221_1957_windows-managed-shell-launcher.md)。

## 2026-12-21 宿主控制后台任务

- DeepAgent 允许宿主显式开启手动交接。前台命令启动后，原调用同时等待进程退出、前台等待到期或宿主信号。交接仅改变所有权，沿用进程、输出、计时与硬截止。前台候选与已交接任务分开返回。
- 进程清理后即可查询终态。展示记录、回执确认和模型通知分别管理，清空记录不阻止原会话续轮。取消单项等待进程树清理，若进程已退出则保留原终态。
- Windows / Python 3.11，基于 ce212f7af 的本地候选，Shell 后台执行、进程归属、通知和子 Agent 工具链定向回归 66 项通过。覆盖 Bash 与 PowerShell 同进程交接、并发与容量、退出竞态、硬超时和清空后的空闲续轮。模型使用测试替身，未运行全量 CI。

## 2026-12-24 面板读取完整任务快照

- `TaskUpdate` 只标记变化类型。查询时从运行表和有界终态记录读取当前任务，单列前台候选。去掉原有的快照和单项版本号，保留会话运行代次。清空返回移除条数；没有移除记录时不发送多余通知。
- Windows / Python 3.11，后台运行与会话通知 50 项、旧 PID 路径及前台超时 2 项通过。验证终态在确认回执前已可查询、清空不撤销模型通知、回执确认与归档不会把清除的记录放回列表。

## 2026-12-24 按任务 ID 删除已结束记录

- 07 面板改为按行删除。此前清空会同时移除用户需要保留的其他任务，现由 `DeepAgent.remove_background_task` 调用 `ToolRuntime.remove_finished_task`，在终态表中按 ID 定位并核对会话。仅实际删除时回调一次 `removed`。整会话回收仍由会话结束路径处理。
- Windows / Python 3.11，本地 Shell 运行时与会话通知定向测试 51 项通过。覆盖同会话保留其他终态、运行中或跨会话删除无效、重复删除静默、回执确认前删除仍按原路交付以及空闲续轮。未运行全量 CI。
