---
id: B_20261201_1844_team-memory-background-close
title: 团队收尾与记忆后台写入解耦
type: B
author: Wang Tao
author_email: zzyyww0808@gmail.com
modules:
- openjiuwen/harness
- openjiuwen/agent_teams
files:
- openjiuwen/harness/rails/memory/jiuwen_team_memory_rail.py
- openjiuwen/agent_teams/harness/native_harness.py
- openjiuwen/agent_teams/agent/coordination/kernel.py
- openjiuwen/agent_teams/memory/jiuwen.py
designs: []
design_note: 按已确认的缺陷修复方案调整 Team 清理，不新增持久化队列或抽取接口。
---

# 团队收尾与记忆后台写入解耦

## 现象与影响

Swarm #7434、#7195 反馈上一轮收尾未完成，下一条消息等待收尾超时。
受控验证确认：Team Rail 的慢写入会阻塞 Kernel.pause/stop 和成员销毁，
每项写入的超时不覆盖等锁时间，队列总耗时可能超过宿主的 60 秒等待预算。
历史日志支持该相关性，但不足以证明两项 issue 的每次失败都只有记忆这一原因。

## 契约与修复决策

当前契约维护于 S_04 Rails 和 S_18 Harness 交互契约。

- 对话仅负责交接已生成的记忆任务，不以抽取成功作为完成条件。
- Kernel 不再 drain Jiuwen 写入；原生 TeamMemoryManager 保持原有规则。
- 销毁、替换旧 Native 时，Team Rail 幂等发起后台清理；进程级引用保留到结束。
- 退役后拒绝新任务及重新挂载；已有来源、身份和 Provider 随后台任务保留。
- 复用原写入顺序及单项超时；失败不阻断下一项，最后释放 Provider。
- close_in_background 仅启动清理并返回 None，避免裸 Task 被调用方取消；
  显式 aclose 可等待同一清理任务，等待者取消或超时不会取消后台清理。
- 普通 Work/Coding 路线、记忆内容与抽取算法不变。

不采用仅删除 Kernel 等待的方案：成员销毁与下一轮重建仍会等待。
不采用立即释放 Provider 的方案：尚在 Rail 等锁的写入可能无法提交。
不采用批量并发或持久化重试队列：超出本次收尾解耦范围。

## 回归与适用范围

- 定向回归覆盖 Leader/Teammate 的 pause/stop、Native 销毁与替换、串行队列的成功/失败/超时、清理幂等、等待者取消及等待超时；Coding 既有用例通过。
- 宿主 SDK 集成覆盖 Team Work/Code 的真实装配与文档落盘；受控慢调用期间，停止与下一轮准入无需等待记忆，后续写入和资源释放正常。
- 两条宿主基线均使用真实 LLM 完成三成员任务及下一轮消息；该结果只证明所测连续对话链路，不保证所有模型、任务或其他收尾路径无超时。
- 重建用例为 stop 设置短等待预算，验证写入已受理，并确保等待或停止失败时仍释放阻塞写入。
- 本地验证脚本、模型配置、日志和页面记录不纳入提交。

## 遗留

记忆可能稍后可见或抽取失败；进程退出时内存任务不保证恢复。
SDK 已受理的操作在外层等待超时后仍可能继续，实际资源释放由宿主控制。
不新增全局积压上限、自动重试或跨进程可靠投递；原生记忆及其他收尾阻塞不在本次修复范围。
