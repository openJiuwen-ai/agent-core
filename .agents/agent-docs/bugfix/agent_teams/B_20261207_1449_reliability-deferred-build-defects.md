---
id: B_20261207_1449_reliability-deferred-build-defects
title: 可靠性延迟构建的发布目标 / 绑定时序 / 配置透传 / 输出校验 / 快照隔离 / 失败中止缺陷
type: B
author: zhanglongmin
author_email: zhanglongmin@huawei.com
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/agent/agent_configurator.py
- openjiuwen/agent_teams/agent/team_agent.py
- openjiuwen/agent_teams/reliability/pending_rail.py
- openjiuwen/agent_teams/extensions/events.py
- openjiuwen/agent_teams/extensions/models.py
designs: [D-20261125-1052-team-reliability-harness-events]
---

# 可靠性延迟构建缺陷集修复记录（B_20261207_1449）

## 现象与影响

PR #4233 两轮检视发现 `team.build_reliability` 延迟构建（bus 路径）的七处缺陷，
全部只影响 bus 接线的宿主；无 bus 路径行为正确：

1. **发布目标错误（阻断级）**：`PendingReliabilityPlan.publish` 写共享的
   `spec.build_context.extras`，而成员 rail 工厂读的是派生时**复制解耦**的成员
   extras（`agent_configurator.py` 的 `dict(...)`）——复用槽永不生效，每次 rail
   重建重跑构建链、检测器窗口丢失，且成员间通过共享 dict 互相覆写组件。
2. **leader 绑定静默失效**：`_register_reliability_local_sink` 在 setup 期绑定
   （早于首次 invoke），`PendingReliabilityRail.bind_local_sink` /
   `bind_route_notice_source` 在 `_rail is None` 时静默丢弃；且该类不是
   `ReliabilityRail` 子类，`harness.find_rails(ReliabilityRail)` 根本找不到它——
   双重失效，leader 的异常上报与 route-notice 排空在 bus 路径整体失效。
3. **policy 丢失**：`TeamReliabilityContext` 未携带 `policy`
   （`severity_actions`），`_config_from` 重建视图时回落默认值——配置了自定义
   处置策略的团队在 bus 路径被静默替换，与 no-bus 路径（透传全量
   `ReliabilityConfig`）行为分叉。
4. **输出元素校验缺失**：构建入口只做容器级 isinstance；handler 返回裸字符串
   时 `contribution.name` 裸抛 `AttributeError`，违反"非法输出报
   `AGENT_TEAM_STATE_INVALID`"的既有契约。
5. **pending 计划不摘除**：构建成功后 `RELIABILITY_PENDING` 留在 extras，是
   留给未来"先查 pending 不查 components"读法的一次性计划陷阱。
6. **快照可变引用泄漏**（第二轮检视，CharlesWang2030）：`TeamReliabilityContext`
   的 docstring 承诺"nothing here is mutable by a handler"，`monitor_roles` 已做
   `tuple()` 保护，但 `detectors` / `policy` / `restart_intensity` 直接持有
   `spec.reliability` 上的可变 pydantic 对象——handler 执行
   `(await ops.team.reliability_context()).detectors.tool_error.enabled = False`
   即改写宿主 spec 配置本身，跨成员、跨构建持续生效，无日志。
7. **构建失败被回调框架吞掉**（第二轮检视，weichenhao）：
   `CallbackFramework.trigger` 的普通 `except Exception` 分支只记 metric /
   ERROR hook / 日志然后继续链（`framework.py:1251-1275`），只有 `AbortError`
   re-raise 打断（1226-1249）。`PendingReliabilityRail` 构建失败抛普通异常 →
   `_rail` 恒 None → 本轮照跑模型与工具、后续全部可靠性钩子静默 no-op——与类
   注释"fail loudly"相反。现实触发面：插件返回合法 factory 对象但
   `factory.create()` 抛错（事件链对 **handler** 异常有隔离语义，但 `create()`
   在链外、在 rail 内）。

## 关联设计与当前契约

D-20261125-1052 §4.1 与 F_20261125_1727 描述的设计本来就是正确形态（"构建产物
经 publish 写回复用槽——下一次 rail 重建直接复用"、"CORE 与 Handler 读同一份"
只读快照、"构建失败明确失败、不静默回退"），缺陷是实现未达到契约。`moa_rail.py:84` /
`skill_use_rail.py:932` 的 `raise AbortError(reason=..., cause=exc)` 是 must-fail
rail 的既有模式。本次修复即恢复已确认契约，不改变设计方向。

## 根因与修复决策

- **根因 1**（发布目标）：plan 在成员上下文派生**之前**构造，只能指向当时唯一
  存在的共享 extras。**修复**：把成员上下文派生上移到 reliability 段之前
  （两者无依赖，重排安全），publish 闭包直指 `member_build_context.extras`，
  并在同一次写入里 pop 掉 `RELIABILITY_PENDING`（缺陷 5 随手修复）。拒绝"占位
  publish + 派生后重绑"——间接层掩盖真实生命周期。
- **根因 2**（绑定）：绑定时刻（setup）与消费时刻（首次 invoke）之间存在必然
  的时间差，转发式绑定结构上无法覆盖。**修复**：pending rail 缓存
  `_local_sink` / `_route_notice_source` 为字段，`_build` 组装真 rail 后重放；
  `TeamAgent` 侧查找扩为 `(ReliabilityRail, PendingReliabilityRail)` 两个类型
  （`find_rails` 按 isinstance 过滤，pending 形态需显式覆盖）。拒绝"让
  PendingReliabilityRail 继承 ReliabilityRail"——它在构建前没有 components，
  继承只会构造出非法半成品。
- **根因 3**（policy）：快照字段集定稿时遗漏。**修复**：
  `TeamReliabilityContext` 增加 `policy` 字段（TYPE_CHECKING 引用，与既有
  `DetectorsConfig` 同模式），configurator 透传，`_config_from` 显式 None 判空
  后透传。
- **根因 4**（校验）：构建入口的名字抽取先于元素校验。**修复**：循环内
  per-element `isinstance(TeamReliabilityFactoryContribution) + callable(create)`
  后再抽取，报错走 `raise_error(AGENT_TEAM_STATE_INVALID)`。
- **根因 6**（快照）：`frozen=True` 只冻结字段重绑，不冻结字段指向的对象。
  **修复**：`TeamReliabilityContext.__post_init__` 对三个可变 config 段
  `model_copy(deep=True)`——类型自保证（任何构造点都隔离），拒绝"仅构造点
  拷贝"（依赖每个未来调用方记得）与"frozen pydantic"（改公共 config 生命
  周期，波及宿主侧合法变更）。快照深拷贝使 `_config_from` 透传的 policy 变为
  等值副本（身份断言相应改等值）。
- **根因 7**（中止）：构建边界是回调框架的普通异常吞点。**修复**：`_ensure_built`
  把 `_build` 的全部异常转 `AbortError(cause=exc)`——框架在 trigger 边界
  re-raise cause，invoke 以**原始异常**失败（含我们自己的 `BaseError` 类型
  不变），本轮不再运行。拒绝"只转 BaseError"——`factory.create()` 的任意
  插件异常是主要现实触发面。

## 回归证据与适用范围

- 候选：PR #4233 修复提交（develop-2，本地环境，Windows / Python 3.11）。
- 新增回归（缺陷 1/2/3/5）：
  - `test_agent_configurator.py::test_reliability_pending_publishes_to_member_extras_not_the_shared_context`
    ——publish 写入成员 extras、pending 摘除、共享 spec 上下文零写入（修前该
    断言全部失败：写入落在共享 dict）。
  - `test_pending_reliability_rail.py::test_bindings_cached_while_pending_reach_the_wrapped_rail`
    ——构建前绑定的 sink / route-notice 构建后到达真 rail 的 reporter（修前
    `find_rails` 找不到 + 绑定被丢弃，断言双重失败）。
  - `test_pending_reliability_rail.py::test_config_from_carries_the_policy_snapshot`
    ——policy 逐字段透传（修前回落默认）。
  - `test_build_reliability.py::test_non_contribution_factory_entries_fail_the_build`
    ——裸字符串报 `AGENT_TEAM_STATE_INVALID`（修前裸 `AttributeError`）。
- 新增回归（缺陷 6/7）：
  - `test_build_reliability.py::test_reliability_context_isolates_the_spec_config_sections`
    ——快照与原 config 非同一对象、改快照不改宿主 spec（修前者通过共享引用
    直接改写宿主）。
  - `test_pending_reliability_rail.py::test_failed_build_aborts_the_round_under_real_dispatch`
    ——按检视要求走**真实回调分发**（`AgentCallbackManager.execute` →
    `CallbackFramework.trigger`），坏 factory 的 `RuntimeError` 从 trigger 边界
    原样抛出、本轮中止、`_rail` 保持 None（修前：异常被吞、
    `manager.execute` 正常返回）。
- 回归：五目录 781 passed, 2 xfailed（排除的 `test_review_feedback_evolution.py`
  两个失败经裸基 `d17da5a59` 复现证实为远端基自带，与本修复无关）。
- 未验证：多成员并发首启的 publish 竞争（每成员的 plan 闭包各自指向自己的
  extras，无共享写点，结构上无竞争面）。

## 防错模式与资料同步

- **防错模式一**：闭包捕获的目标对象必须与消费方读取的是**同一个 dict**——
  "派生副本"与"共享原文"只差一行 `dict(...)`，却让写入静默失效。
- **防错模式二**：给跨时序的绑定（早于资源就绪）一律缓存重放，不做条件转发。
- **防错模式三**：声明"只读快照"的类型必须为自己持有的可变对象负责——
  `frozen` dataclass 深拷贝可变字段是标准姿势，逐构造点拷贝是反模式。
- **防错模式四**：在回调框架边界上"必须失败"的钩子一律转
  `AbortError(cause=...)`——普通异常 = 记录后继续是该框架的**正常语义**而非
  事故。
- 已同步：F_20261125_1727（接入表 publish 目标 / 绑定缓存 / 字段集定稿 /
  验证基线 9 + 6 用例）、`PendingReliabilityRail` 类 docstring、
  `TeamReliabilityContext` docstring。D-20261125-1052 无需修订（契约本就
  如此）。

## 遗留与后续

无。
