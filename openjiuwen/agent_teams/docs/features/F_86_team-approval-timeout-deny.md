# F_86 Team Approval Timeout DENY

## 元信息

| 项 | 值 |
|---|---|
| 类型 | feature |
| 关联模块 | openjiuwen/agent_teams/rails |
| 日期 | 2026-12-10 |
| 关联 bug | Bug 1210（专家团 ASK 后 leader 未 `approve_tool` 导致挂死） |
| 关联 spec | S_09_prompts-and-rails.md |

## 背景

Teammate 工具触发 permission ASK 时，`TeamApprovalOrchestrator` 向 leader 发 plain 消息并
`interrupt` 挂起调用。只有 leader 调用 `approve_tool`（写 `protocol=json` +
`ToolApprovalResultEvent`）才能 resume。历史上没有审批等待超时：若 leader 用
`send_message` 口头回复、或直接收口，成员会一直 pending，直到外层团队 stall
看门狗（~300s）整团打断。

## 行为变更

1. **P0-1 超时 DENY（默认 120s）**  
   `TeamApprovalOrchestrator` 在 ASK 发出后启动超时任务。到期且尚未
   `mark_resolved` 时，向成员注入与 `approve_tool(approved=false)` 同构的 resume
   （DB json + `ToolApprovalResultEvent`），feedback 为
   `approval timed out; denied by system`，并 plain 通知 leader。
2. **P0-2 软文案**  
   ASK 正文改为强制协议提示：必须调用 `approve_tool(...)`，`send_message` 不解挂。
3. **竞态防护**  
   - mailbox / event 承认审批时调用 `TeamApprovalOrchestrator.mark_resolved` 取消超时；  
   - 无 pending interrupt 时丢弃迟到的 approval json，不喂给模型。

`timeout_seconds <= 0` 可关闭超时（测试 / 显式运维）。装配点仍在宿主
（如 jiuwenswarm `member_rails`）；构造参数可选，默认即可止血。

## 投递修正（同 feature）

首次联调暴露两处 resume 投递漏洞，成员仍 defer：

1. **自发布 event 被 `_filter_self` 丢弃**：超时在 teammate 进程触发，
   `ToolApprovalResultEvent` 必须 stamp `sender_id=leader`，否则本地收不到。
2. **邮箱 `break` 挡死 approval json**：pending interrupt 时若队头是 plain
   `send_message`，旧逻辑直接 break，排在后面的 deny json 永不到达。改为
   defer 后 **continue 扫完本批**，找到 approval 再 resume。

## 非目标

- 不禁止 idle-nudge abandon 审批 interrupt（P0-3，另开）  
- 不把 `approve_tool` 加入 leader eager 列表（P1）  
- 不做 `timeout_action=allow|escalate_user`
