---
title: build_team 注册 leader 行漏传 role，落库恒为 teammate，查询链全员误标
author: zhanglongmin
author_email: zhanglongmin@huawei.com
id: B_20261130_2058_leader-row-role-teammate
type: B
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/tools/team.py
- openjiuwen/agent_teams/monitor/models.py
- tests/unit_tests/agent_teams/agent/test_lookup_role_db.py
designs: []
design_note: 方案经对话逐点确认（定性为漏参 bug 而非设计约定、宿主侧消费面核实后再动手），无独立 D。机制契约依据见 tools/AGENTS.md（build_team 注册语义）、monitor/models.py 的 MemberInfo 契约。宿主侧（jiuwenswarm）已核实无需配套改动。关联 issue：#2459。
---

# build_team 注册 leader 行漏传 role，落库恒为 teammate

## 现象与影响

转测用例 TC-TEAM-COMBO-03（ops.team 十方法成功查询）在 `members` 断言「数组存在 role="leader" 的行」失败：实测 leader 行 `role='teammate'`。

影响面是全部按 DB 行回显 role 的查询链：`MemberInfo`（ops.team members/member、TeamMonitor 只读视图、监控桥之外的查询面）把 leader 一律报成普通 teammate；冷恢复照读旧行，问题在团队整个生命周期内不可自愈。

## 关联设计与当前契约

无独立设计文档。涉及契约：`monitor/models.py` 的 `MemberInfo.role` 字段声明取值域含 `leader`（对 ops 查询的对外契约）；`build_team` 内其余角色的注册语义（HOST_MANAGED / PASSIVE_HUMAN / HUMAN_AGENT / 预定义 teammates 均显式传 role 落准确值）。暴露窗口与 B_20261128_1130（framework 建队事件修复）有先后关系：事件流修通后转测链路才走到 members 断言，暴露这个一直存在的矛盾——但两者无因果。

## 根因与修复决策

根因：`build_team` 注册 leader 时调 `spawn_member` **未传 `role=`**，落 `spawn_member` 的默认值 `TeamRole.TEAMMATE`（签名默认即 teammate）；全仓没有任何路径把成员行 role 写成/改成 `'leader'`，team 表 `leader_member_name` 是 leader 身份的唯一落库载体。

定性为**漏参 bug**（而非「设计如此、leader 身份只由 team 表表达」），三条依据：

1. **同函数一致性**：`build_team` 内 HOST_MANAGED、PASSIVE_HUMAN、HUMAN_AGENT、预定义 teammates 的注册全部显式传 role，唯独 leader 漏——是遗漏形态，不像设计；
2. **契约矛盾**：`MemberInfo.role` 取值域声明含 leader，落库与契约矛盾必须改一边；
3. **既有代码在等 leader 值**：群聊两个消费点显式写了 `TeamRole.LEADER.value` 分支——`group_chat/handler.py` 的 @ 提及拒绝（`target.role == TeamRole.LEADER.value or name == leader_member_name`）与 `team.py` `notify_group_member` 的不可通知名单（`member.role in (..., TeamRole.LEADER.value) or member_name == leader_name`）。修复前这些 role 分支是**等不到值的死分支**、靠 team 表兜底（`leader_member_name`）走同一条错误路径——死分支本身即漏参的证据。补值后走 role 分支，拒绝行为与错误消息前后逐字等价。

（初判时曾表述为「全仓无路径读成员行 role 做 leader 判定」——该结论来自截断的 grep 且未覆盖 `in (...)` 元组判定形态，是不准确的；上述两处消费点以双通道兜底掩盖了事实。修正于此，以免误导后续排查。）

拒绝的备选：**修 `MemberInfo` 注释使其与落库一致（移除 leader）**——与转测契约（COMBO-03/CHAIN-01 按 role='leader' 断言）和前端既有代码（多处分支已在等待 leader 值）相反，等于把数据缺陷固化为契约。

修复：`build_team` leader 注册补 `role=TeamRole.LEADER`；顺带把 `MemberInfo.role` 注释取值域补全 `host_managed`（host_managed 行实际落库回显 'host_managed'，注释枚举原本就漏了它）。

## 宿主侧（jiuwenswarm）核实结论：无需配套改动

- **handler 层原样透传**：`team_monitor_handler.py` 的 member 事件转换对 role 只有 `human_agent → mode="human"` 一个特判，无白名单，`'leader'` 值安全通过；
- **前端已在等待 leader 值**：`AgentGroupDetailPage.tsx` 的 `member.role === 'leader'` 渲染分支一直存在（此前从未被 DB 真值触发过）；`adapter.ts` 有 `raw.role === 'leader' || id === 'leader'` 的 member_name 兜底，修复后数据源对齐、兜底退居冗余；`historyRestore` / `useOrganizationEvents` / IDE webview 各分支均把 leader 当合法值处理；
- **后端运行时 role 判断不受影响**：jiuwenswarm 侧 30+ 处 `role == "leader"` 全部读运行时身份（`ctx.role` / spec 派生），与成员行 role 无关。

## 回归证据与适用范围

候选：本次修复的工作区改动，与本文档同批提交（B_20261130_2058）。环境：Windows 11，Python 3.11.9，pytest 9.2.0。Refs: #2459。

- 新增 `tests/unit_tests/agent_teams/agent/test_lookup_role_db.py::test_build_team_persists_leader_row_role`：真实 `TeamBackend` + `:memory:` SQLite，断言 leader 行落库 `role == 'leader'` 且 `MemberInfo.from_internal` 回显不变换；
- 既有各角色断言不回归：test_hitt（human_agent / passive_human）、test_host_managed（host_managed）等全部通过；
- 回归面：test_lookup_role_db / test_host_managed / test_hitt / monitor test_models / test_dispatch_choice / test_passive_tool_executor / bridge 2 文件 → 134 passed。
- **二次回归（转测报告 21 暴露后补齐）**：初版回归清单按「调用真实 build_team」的 grep 面圈定，漏了 `test_group_conversation.py` / `test_group_notification.py`（它们自建 backend 走 group_chat 路径）。三个用例的**前置自检断言**（`leader_row.role == TeamRole.TEAMMATE.value`，记录的是当时的落库现实而非被测契约）失败——已同步为 `TeamRole.LEADER.value`，过时的测试名 `test_build_team_leader_with_default_teammate_role_cannot_be_notified` 改为 `test_build_team_leader_row_cannot_be_notified`（旧名修饰的正是本次修掉的默认 teammate 行为）。核心行为断言（@leader 拒绝、notify leader 拒绝）在 role='leader' 下走前述双通道的 role 分支，原样通过。补跑三个文件 → 55 passed。
- 顺手修复 `test_group_conversation.py` 两处 `read_text()` 未指定 `encoding="utf-8"` 的既有缺陷——含中文 / ` ` 的用例在非 UTF-8 codepage 的 Windows 宿主上 `UnicodeDecodeError`（CI Linux 为 UTF-8 所以从未暴露）。
- 未验证范围：存量团队数据（见遗留）；插件侧转测复验依赖 jiuwenswarm 联调环境重建团队。

## 防错模式与资料同步

- 「**注册即落准确 role**」由本次测试固化：leader 行 role 断言落在 `test_lookup_role_db.py`（该文件主题即 DB-backed role 查询），任何再次漏传 role 的改动会在落库层被捕获，而非等到转测的展示层。
- 两条排错教训：**写了对某值的处理分支却长期等不到该值（死分支），本身就是上游漏参的信号**——`group_chat/handler.py` 与 `notify_group_member` 的 LEADER 分支等的就是这次修复；**回归面按「调用方 grep」圈定会漏掉自建 fixture 的测试路径**——按「被改变的字段」搜断言（grep `leader_row.role` / `TeamRole.TEAMMATE`）比按调用链圈文件更可靠。
- 本次检查过 `MemberInfo.role` 注释与实际落库值域的一致性并同步修正（补 host_managed）；ops 查询契约与落库自此对齐。
- 索引已由 `sync_documents.py --document` 刷新（见本次执行记录）。

## 遗留与后续

- **存量团队不自动修正**：补参只对新建团队生效；已建库的 leader 行仍是 `'teammate'`（冷恢复照读）。转测/联调环境**重建团队**即可拿到新值；仅当产品侧要求存量库也修正时才值得做数据迁移（纯展示层收益，暂不做）。
- 转测侧动作：COMBO-03 / CHAIN-01 可加回 `role='leader'` 断言；测试环境需重建团队产态（复用 COMBO-01 存量产态会仍见 'teammate'）。
