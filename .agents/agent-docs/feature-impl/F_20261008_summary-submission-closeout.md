---
title: Summary Submission Closeout
author: ZezeChang
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_116_summary-submission-closeout
type: F
modules:
- openjiuwen/agent_teams
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: changzeze@huawei.com
path_date: '2026-10-08'
path_topic: summary-submission-closeout
path_date_note: 原稿 .agents/agent-docs/features/agent_teams/F_116_summary-submission-closeout.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/agent_teams/F_116_summary-submission-closeout.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 6a60bec5bc6a44e3c53f2329bcbbce74e282b201
  migration_sha256: 3f9264f6d1827d48a6787884000dfb8aeaf213b04cef3148e7e0ae6d8c8bbaf5
- migration_source: .agents/agent-docs/features/agent_teams/F_116_summary-submission-closeout.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 6a60bec5bc6a44e3c53f2329bcbbce74e282b201
  migration_sha256: 3f9264f6d1827d48a6787884000dfb8aeaf213b04cef3148e7e0ae6d8c8bbaf5
migration_source: .agents/agent-docs/features/agent_teams/F_116_summary-submission-closeout.md
migration_revision: 3870f17801870294c8ebd18e61d7e481906344d6
migration_blob: 6a60bec5bc6a44e3c53f2329bcbbce74e282b201
migration_sha256: 3f9264f6d1827d48a6787884000dfb8aeaf213b04cef3148e7e0ae6d8c8bbaf5
---

# Summary Submission Closeout

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-10-08 |
| 范围 | `organization/runtime.py`、双语收尾模板 |
| 测试基线 | Organization 172、Swarm 相关 37、前端组织 13 个测试通过；前端构建通过 |

## 背景

汇总已形成草稿，但 Leader 在普通协作轮返回后没有调用 `org_summary_complete`。
仅增加收尾提示仍会让模型执行 shell、搜索错误目录或重复派发任务，并再次耗尽迭代预算。
阻塞通知读取了 `OrgTaskCreator` 不存在的 `leader_id`，导致收尾异常进入整轮重排队路径。

## 决策

- 同一运行时、同一执行最多一次自然暂停后的提交补偿，不修改旧任务数据或根任务领取规则。
- 补偿轮使用 request-local ContextVar，覆盖宿主激活与其异步 Agent 调用，并在退出时恢复。
  绑定时只为 Summary Leader 挂载 `_SummaryCloseoutRail`；正常协作轮和 Teammate 不受该工具集合限制。
  作用域辅助函数与独立 Rail 类集中在 `runtime.py`，作为内部实现，不新增公共导出。
- 模型窗口只披露 `read_file`、`org_summary_get_inputs`、`org_summary_complete`；
  工具执行入口再次拒绝其他工具，先于权限确认，防止旧上下文工具调用绕过披露过滤。
- 收尾模板包含当前成员真实工作区路径。正文通过正式提交写入任务，不强制提供可选文件 URI。
- 阻塞通知发往根任务 assignment，消息服务解析其已注册 Leader；通知异常只记日志，
  不重新执行 Summary。收件通知触发用户可见的 Root 交付轮，报告阻塞而非宣称完成。
- 前端切换入口独立于附件菜单；组件卸载保留缓存，真正删除会话才清理。
  Owner 空闲时仍进行可见页面轮询，并响应会话相关事件。

## 拒绝的方案

- 自动将草稿文件认作成功：不能证明内容符合要求，也绕过正式提交。
- 增加迭代次数或无限重试：不能消除错误工具路径与重复研究。
- 创建者自动认领根任务：创建者不一定具备最合适的能力，本次不改变领取机制。

## 成员迭代耗尽补充修复

2026-10-08 联调发现 delivery-drafter 在第 12 轮仍在读写和统计字数，没有交回草稿。
内部草稿任务未结束会阻止整个 Team 暂停，因此仅等待自然暂停的补偿不能覆盖该路径。
宿主仅对 Summary 错误帧调用运行时通知：第一次通过已有内部消息通道唤醒 Leader，
同一错误帧去重，再失败向根任务认领者报告阻塞，不自动重放模型输入。
Leader 初稿交接与定向修订合计最多两次，提交成功使用现有 force-finish 结束当前 Turn。
Summary Spec 继承宿主有限预算，缺省或非法值回退 200；仍保留一次提交补偿，普通 Team 不变。
拒绝无限重试、单纯提高上限和把磁盘草稿自动当作正式成果。

## 验证与边界

成员故障补充修复：Organization 177 项、Swarm Summary/专家转发 28 项测试通过。
覆盖有限配置预算及非法值回退、真实 ToolOutput 成功提交收尾、失败不收尾、修订次数及跨任务
切换不重置、错误帧去重、RUNNING 且任务板未收敛时通知、再次失败升级、普通 Team 隔离。
编译、Ruff 与 runtime/Summary Spec 定向类型检查通过；转发器原有类型错误未在此修复中改动。
未运行全仓覆盖率、真实模型联调或 Bandit（本地未安装）。

覆盖真实 `OrgTaskCreator`、创建者与认领者不同、通知异常不重排队、工具限制与退出恢复；
正式汇总正文持久化到已完成根任务后，调度 Root Leader 的验证交付轮。
前端覆盖菜单关闭时入口存在、Owner 空闲后发现新 Team、切换及卸载保留选择。
未进行真实模型联调；补偿预算仍为运行时本地状态，不跨进程保存。
