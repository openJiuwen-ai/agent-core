---
id: B_20261226_1710_round-crash-failure-to-leader
title: 重名装配失败后团队假死且 leader 无感
type: B
author: zhanglongmin
author_email: zhanglongmin@huawei.com
modules:
- agent-teams
files:
- openjiuwen/agent_teams/extensions/events.py
- openjiuwen/agent_teams/harness/native_harness.py
- openjiuwen/agent_teams/agent/stream_controller.py
- openjiuwen/agent_teams/agent/team_agent.py
- tests/unit_tests/agent_teams/agent/test_stream_controller_failure_report.py
- tests/unit_tests/agent_teams/harness/test_failure_retry.py
designs: []
design_note: 本次缺陷修复没有独立 D 文档，依据现有 reliability 与邮箱投递规约及 issue 中的修复决策。
---

# 重名装配失败后团队假死且 leader 无感

归档日期 2026-12-26

## 现象与证据

JiuwenSwarm [#8962](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8962)。探测插件 `probe.team-reliability-dup` 在 `team.build_reliability` 上故意追加与内置检测器同名的工厂贡献，`[132006] duplicate contribution names` 校验每次拒绝。日志时序：15:17:26 Leader 创建 `create-rn-txt` 指派 `file-operator-3`；15:17:28 成员两轮构建失败；15:27:57 巡检唤醒再次失败；15:32:32 用户取消后前端才收到 `is_processing=false`。

角色核查证实 leader 从未装配 Detector（重名 handler 匹配 `role=teammate`，leader 的构建链不拉这条工厂链），但成员的失败没有任何通道到达 leader：harness give-up 分支直接转 IDLE 不发 round 事件；`team.monitor_event` 枚举无 round failed 类型；escalate 停滞上报被秒死轮重置 idle 时钟（streak 封顶 1，凑不满 3 窗口）。任务板停在 pending 压住 team.idle，前端假死 15 分钟。

## 根因与修复决策

根因是失败信号在三层同时缺失，且互相不可替代：

1. **报错不可归因**：重名校验只报"有重名"不报哪些名字冲突，leader 即便收到也无法决策。
2. **give-up 不外发**：`native_harness` 重试耗尽的 give-up 分支直接 `_transition(IDLE)`，不上 `failed` round 事件——stream controller 无从得知。
3. **无 leader 通知**：三方成员有 `RuntimeReliabilityContext.finalize_failure` 邮箱直报，原生成员没有等价物。

修复沿三方成员的既有范式（`external/reliability.py` 的 best-effort 邮箱投递），不新增事件类型、不改 monitor 枚举、不动 idle 时钟、**不动扩展框架与 bus 本身**（bus.py 零改动）：

- `events.py` 重名校验报错列出冲突名集合；同一校验前置了贡献 name 的类型防御（非 str/空/unhashable 在构建点即拒，不再远处炸或裸 TypeError）。
- `native_harness.py` give-up 分支补发 `failed` round 事件，result 携带 `failure_kind=round_died` 与死因。与既有 crash 出口事件（`cmd.error` 路径行 1507 一带的 `_emit_round("failed", ..., cmd.result)`）叠加，give-up 轮会先后发出**两条** failed round 事件——这是有意保留的契约：第一条是既有 crash 报告（result 为原始 round 结果），第二条在 give-up 判定后晚绑定死因（死因要到确定"放弃重试"才存在）。消费端已核实安全：执行状态写入幂等（`member.py` 同状态重复写跳过），`round_died` 过滤保证死讯恰一条。
- `stream_controller.py` `_map_round` failed 分支新增上报：`failure_report_sink` 注入回调，best-effort 不抛。轮次唯一性由 harness 既有契约保证（每轮一次 settle、round id 单调递增），不做去重。
- `team_agent.py` 实现 sink：leader 角色跳过（防自环），`resolve_leader_member_name` 解析收件人，`message_manager.send_message(protocol="json")` 投递**自然语言正文**（与 escalate 停滞上报同款风格、同通道——文案经 `i18n.t("dispatcher.round_death_escalate")` 按团队语言渲染，中英双语条目在 i18n.py），死因文本（含冲突名）原样嵌入。走 MessageHandler 既有入站路径——与 escalate 同向（F_53 成员→leader），消息持久、leader busy 时躺邮箱。正文不含成员内部轮次号（leader 对成员 round 计数没有参照系，轮号对决策无信息量），改为投递时记 `team_logger.info`（含 round_id 与收发双方），运维可据此与 harness 轮次日志对齐。文案包含处置引导：改派/换人之外，明确提示可用 `update_task(status=cancelled)` 取消无法继续的任务并说明这是让看板进入终态的路径——8962 现场证明 leader 不知道 pending 任务压着 team.idle 与完成判定，这句因果提示补的正是该盲区。

被拒方案：改 idle 时钟豁免秒死轮（触碰全局计时契约，正常轮依赖"干活后重置"）；新增 `member_round_failed` monitor 事件（契约扩展，且 chunk 流 leader 不可见——leader 只消费邮箱与事件总线）；扩展框架 adapter 收集 handler provenance 随链传递、bus 增加注册表枚举入口（用户明确边界：扩展框架与 bus 均不动）；贡献模型增加可选 `source` 字段自声明来源（字段对插件自身无收益、无校验强制，遵从率必然漂移——归因不能建立在插件自觉上，撤回）。归因的现实路径：报错带冲突名（守规范插件的名字自带包前缀即可归因），不加前缀的插件靠宿主日志的 `Skipping failed handler: package_id=%s` 与二分排查。

## 回归证据与适用范围

`tests/unit_tests/agent_teams/agent/test_stream_controller_failure_report.py` 12 用例：冲突名列表断言、name 类型防御四参数化、round_died 恰一次上报、task_failed（模型错误）不触发上报、sink 异常不阻断状态机、无 sink 静默、leader 邮箱送达（收件人/发件人/协议/中英双语文案/正文无轮号）、leader 自身跳过。harness give-up 行为由 `tests/unit_tests/agent_teams/harness/test_failure_retry.py` 的 `test_give_up_emits_failed_round_with_death_cause` 真链路覆盖：真实 supervisor 驱动 `submit_round` 崩溃 → 重试一轮再死 → give-up，断言事件序列 `started/1, failed/1, started/2, failed/2, failed/2`（双 failed 契约钉死）、round_died 恰一条且带死因、内层 agent 零调用（证明死于 supervisor 层而非 task_failed 路径）。检视曾指出前版用例为自证式断言（monkeypatch + 手工重放产品代码调用、恒真表达式），已删除并重写为上述真链路用例。agent + extensions + reliability 全目录回归通过。

适用范围：原生成员任何重试耗尽的 crash 死亡（不止重名——任何让 harness 走到 give-up 的确定性失败同路到达 leader）。模型调用失败（task_failed）不在内：已有自己的瞬态重试与前转路径。本期不做：jiuwenswarm 侧 chat.error 前端终态收尾（issue 8962 后续项）、escalate 时钟修复（慢通道保留为兜底）。

## 遗留与后续

| 遗留项 | 性质 | 处置 |
| --- | --- | --- |
| jiuwenswarm 消费层把 round_failure 报告翻译为前端 chat.error 终态 | 宿主侧出口（`_consume_stream_with_query` 的 team 路径缺 `_run_failure` 同款翻译器） | issue 8962 后续项，非本次范围 |
| 秒死轮重置 idle 时钟（escalate streak 封顶 1） | 既有缺陷，主路修复后仅影响兜底通道的时延 | 待独立评估，不与本修复绑定 |
| 改派/取消的停手 steer 会唤醒确定性死亡的成员再烧一轮 | 实测（web_1a2c0711167 会话）：每名成员两条死讯 = 两次真实 give-up——第一次死亡后 leader 改派，`TASK_REVOKED` 停手 steer 把每轮必死的成员又唤醒一轮，产出第二条死讯 | 有界（每成员至多 2 条，收敛约 2.5 分钟，leader 正确诊断并 shutdown）；属 coordination 唤醒策略议题，独立评估 |
