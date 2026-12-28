---
id: B_20261228_1020_browser-independent-queries
title: 同一轮内第二个独立浏览器查询被首个已完成任务阻断
type: B
author: xhyyxl
author_email: 1215937291@qq.com
modules:
  - openjiuwen/harness/tools/subagent
  - openjiuwen/harness/tools/browser_move/playwright_runtime
files:
  - openjiuwen/harness/tools/subagent/task_tool.py
  - openjiuwen/harness/rails/subagent/subagent_rail.py
  - openjiuwen/harness/browser_task_deadline.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/execution_journal.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_query_identity.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_fact_handoff.py
  - tests/unit_tests/harness/tools/test_task_tool.py
designs: []
design_note: 按现有工具说明和 S_05 的重复调用、定向纠正规则修复任务查找，保留原输入和返回格式。
---

# 同一轮内第二个独立浏览器查询被首个已完成任务阻断

## 现象与影响

[jiuwenswarm #9142](https://gitcode.com/openJiuwen/jiuwenswarm/issues/9142) 在一次用户请求中，先让
`browser_agent` 读取 `https://example.com/` 的标题，等返回后再独立读取 `https://www.iana.org/`。
两次都未传 `resume_task_id`。首个任务已经完成，第二次却收到 `browser_query_resume_not_allowed`
和 `result_not_retryable`，返回中的页面仍是第一个网站。外层 `success=True` 不能证明已派发。

## 根因与修复

父调用 ID 标识一轮执行。此前整轮只查一条记录，派发和超时预估都会拿到第一个任务的状态。
按照[工具契约](../../specs/harness/S_05_tools-contract.md)，新任务省略续跑 ID，纠正原结果用已有 ID。

- 查找预算和执行前检查使用同一条路径。保留首个任务的 ID，后续独立任务用轮次摘要和去除首尾空白的描述摘要定位。
- 显式纠正按当前父会话内的子会话 ID 查找，保留原期限和一次续跑上限。同轮省略 ID 时，仅相同描述可隐式续跑。
  不从自然语言猜测两段不同描述是否意图相同。调用方换一种说法纠正同一项时，须传原 `resume_task_id`。
- 初版要求本轮历史任务全部直接完成且近期操作均已分类。实际开标签和读取标题也会返回 `impact=unknown`，
  恢复后完成或已超时的任务也会误拦新任务。任务查找现在只根据身份选择记录，另行检查写入风险。
- 同轮存在业务写入、未决效果或待验证的操作时，直接阻止新任务，不将它的描述送进旧任务修复流程。
  由执行回执区分尚未确认的派发和已确认但未分类的交互。回执不等于业务成功证明。
- 没有调用 ID 时，描述散列仍用于查重，并发互斥按父会话判断。此前不同任务可同时持有旧记录快照，
  即使浏览器串行执行，较晚写回的快照也可能把已完成任务改回 running。现在写入时重读父会话，更新本任务记录。

## 回归证据与范围

以 `agent-core@d9b35d900` 为基线。新增用例先在原代码上验证第二次未执行，以及剩余 5 秒的首任务让
新任务的工具预算被压到 10 秒（含清理），而独立任务应有 185 秒。修复后两者通过。
回归覆盖两个网站、同描述重复、同描述隐式修复、改写指令显式续跑、跨轮显式纠正、错误 ID、写入回执、并发互斥和父层截止时间。

在 macOS arm64、Python 3.13 上，以隔离数据目录运行 `jiuwenswarm@e5fd048e9` 的 Gateway 和 AgentServer，
通过 `chat.send` 触发单 Agent 模式及真实浏览器。基线同轮只启动一个子任务。修复后同一父调用下两个不同子会话
分别导航到对应页面，实测标题为 Example Domain 和 Internet Assigned Numbers Authority。

下一轮重复查询当前已打开的同一页面时，基线和修复分支均观察到过子任务已启动但未执行新读取，
触发 `no_task_observation`。保留这项证据校验。初版未修改浏览器运行时或桌面安装包。

## 评审后复验

- 对 Odysseys 的 30 题逐次重建每个派发点之前的历史状态。59 次后续请求中，初版仍拒绝 52 次，
  修订后 37 次按新任务派发、2 次显式续跑、19 次因未决写入被保护、1 次显式续跑因原期限已过被拒绝。
  原先的 52 次拒绝中有 34 次改为独立派发。仅对照派发分支，不模拟后续网页结果或重新计分。
- 隔离 WorkSwarm 真实浏览器先开标签并执行只读 `browser_evaluate`，两条回执均为 unknown，
  随后独立读取 IANA 标题成功。另一轮先点击 Example Domain 的 Learn more，再独立访问 Python 官网成功。
- 在隔离实例把简单任务上限设为 2 秒、复杂任务上限设为 180 秒。第一项超时后，同轮第二项仍读取到
  Internet Assigned Numbers Authority。取消这些局部设置后，用户原配置保持不变。
- 对照连续运行三次无调用 ID 的重叠请求。修订前 A 和 B 完成后，A 的顶层状态回退到 running。
  修订后 B 在 A 执行期间收到 `browser_query_already_running`，A 结束后重新派发 B 成功。

## 超时中断标签操作的复验

上一版在开新标签的请求已发出、尚未返回时达到截止时间，会将该操作同时记录在 `recent` 和
`unresolved`。新描述被当成可能重放写入，返回的提示要求先核查，但同一条记录的期限已经用尽。

- 执行日志保留 `dispatched_unknown` 和未知的执行结果，按 `local_ui` 区分标签操作。父层也识别旧版
  回执中工具与单一步骤均为标签操作的记录。若另一条回执有风险，仍保护该写入。
- 原任务是否能显式恢复和拒绝时的提示共用期限、次数、状态判定。无法恢复时，最外层提示和内层
  `recommended_recovery`、`execution.recovery` 均停止引导重试。未决动作仍可供报告。
- 实测一次脚本在仅剩约 3 秒时被中断。运行时最后 15 秒只生成摘要，原先仍提示可以核查，
  耗掉一次续跑后子层还报告可再次重试。现在派发与运行时共用这个时间窗口，父层负责校准实际续跑额度。
- 在隔离 WorkSwarm 中，用本地脚本模型固定两次委派的顺序，实际运行网关、AgentServer 和无头浏览器。
  第一项开新标签访问延迟 28 秒的本地页面，20 秒后超时。上一版未请求第二页，修订版在独立子会话
  读取第二页，模型请求中出现了服务器为该次运行随机生成的标题。
- 以同一批 Odysseys 历史回执复验，59 个后续请求中有 50 个独立派发、2 个显式续跑、1 个显式续跑过期。
  其余 6 个涉及未获确认的脚本、滚轮或选项操作，仍保护可能的写入。相对上一版新增 13 个独立派发，
  涉及 8 题。这里只验证调度决定。回执未携带可证明任意脚本只读的依据。

## 无调用 ID 和检查点恢复

- 缺少调用 ID 时，旧版从描述生成的任务 ID 同时参与了轮次判断。换描述就会漏查同轮业务写入。
  现在父轮次有独立标识；直接调用 SDK 且没有父轮次时，仍能通过原散列查重，并检查同一父会话
  下的其他无轮次记录。只读任务继续独立派发。重复提交相同用户文本的新轮次不会复用上一轮的写入保护。
- 将执行中的父会话保存到临时 SQLite 检查点，随后用新会话和新工具恢复。旧版把仍有 300 秒预算
  的历史记录当作活跃任务，拒绝新一轮委派。现在通过进程内按父会话登记的执行状态判断占用，
  取消、异常和正常返回均释放登记。任务确实仍在执行时，重建的工具仍拒绝并发请求。
- 原测试复用了子任务的返回字典作为预期值。将未决回执中的影响类型原地改写后，旧断言仍通过。
  独立复制预期值、历史记录和模拟子任务返回值后，同一改写会让测试失败。回归同时核对返回值和保存的回执。
