---
title: Persistent Agent F_25 历史设计输入
type: reference
author: yan_zj
author_email: yanzhijun5@huawei.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_25_group-sharing-confirmation
---

# Persistent Agent F_25 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 群历史检索与分享确认。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_25_group-sharing-confirmation](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_25_group-sharing-confirmation.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 背景、范围与约束

群历史搜索命中其他群时，宿主先冻结候选，Core 仅收到不透明审批 ID。
本特性覆盖 Core 的安全异常、事件关联、原生暂停恢复、两阶段答复持久化及终止请求清理。
候选、审批人鉴权、永久授权、投递复核由宿主负责；full_access 不免除业务分享同意。

## 方案与关键决策

1. `GroupMessageApprovalRequired(approval_id=...)` 转为 native confirm；固定 owner 与
   `metadata.kind=group_share` 区分普通工具许可。只从 `find_own_answer` 消费自己的答复。
2. 新回复按 interrupt ID 定址，旧 ConfirmReply 的 tool_call_id 路径保留。
   先前工具许可通过白名单 codec 往返 `carried_answers`，避免分享再次暂停后丢失批准。
3. `discard_persistent_confirmation(backend, *, agent_id, session_id, request_id,
   spec_fingerprint) -> bool` 只结清匹配的等待现场。宿主先持久化失败并持有 Session 执行权。
   保留真实结果、窗口/归档元数据、Session 记住的工具许可，缺失结果只补未知结果占位。
4. 只给目标 tool_intent rail 增加中断不记完成的分支，保留 state 拆分与 call/digest 校验。

## 替代方案与排除理由

模型先读取正文再征求同意会提前披露；复用原提问者的普通工具许可会混淆审批主体。
删除整个窗口会丢失真实结果；宿主直接修改 Core JSON 会形成第二套状态实现，均不采用。

