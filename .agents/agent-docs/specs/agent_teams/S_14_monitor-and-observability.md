---
title: Monitor and Observability
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_14_monitor-and-observability
type: S
modules:
- openjiuwen/agent_teams
files: []
author_email: chengshuo5@huawei.com
---

# Monitor and Observability

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/agent_teams/monitor/`、`openjiuwen/agent_teams/observability/`（agent 层 span 在 `openjiuwen/harness/observability/`） |
| 最近一次修订日期 | 2026-12-28 |
| 关联 feature | F_09_team-stream-logging.md、F_37_observability-otel-trace.md、F_83_agent-tier-rail-split.md、F_110_genai-semconv-canonicalization.md、B_01_team-root-adopts-foreign-session-root.md、F_112_harness-protocol-trajectory-observation.md、F_124_monitor-message-template-meta.md、F_20261103_0928_model-group-routed-model.md、B_20261105_0911_swarmflow-thirdparty-trajectory.md、B_20261225_1355_team-turn-root-request-id-adx-identity.md |

## 范围 / 边界

本规约只管两件事：

1. **`monitor/` 子模块**——团队运行态的**只读观察面**：
   - `TeamMonitor` 暴露给 SDK / CLI / 上层 UI 的查询 API（团队/成员/任务/邮箱）+ 实时事件流（`MonitorEvent` 异步迭代器），以及 `Runner.get_agent_team_monitor` 这个公共 facade。
   - `TeamStreamLogger`——`Runner.run_agent_team_streaming` 流式输出的**聚合诊断日志**处理对象：调用方用目标文件路径构造（`TeamStreamLogger(file_path=...)`）后经 `stream_logger` 入参注入，runner 把每个 chunk 喂给它，它**按 `(成员, 角色)` source 独立聚合** token 流再写入该文件。它是 `monitor/` 里唯一会主动写文件的设施，**不走 `team_logger`**（自管 open/write/flush/close），但仍是只读观察者——不碰 team 运行时状态。
2. **`observability/` 子模块**——OpenTelemetry trace 数据采集点。已上线，提供：
   - `setup.py`：`init_observability/shutdown_observability` 管理 OTel 生命周期
   - `config.py`：`ObservabilityConfig` 配置类
   - `span_context.py`：ContextVar 管理 span 上下文 + `cascade_close_children`（唯一级联排空来源）
   - `rail.py`：`TeamObservabilityRail`——team 专有增量（`agentteam.*` 身份块 + leader 轮次结果打到 team root）。agent span 本身不在这里：它归 `harness/observability/rail.py` 的 `AgentObservabilityRail`（`AgentSpanScope` 完整生命周期 + `before/after_task_iteration` 多轮 member + `before/after_invoke` 单轮 subagent 兜底），单 agent 与 team 成员共用同一份实现，team 层通过 `AgentSpanDecoration` 叠加而不是继承
   - `callback_handler.py`：LLM/Tool span 生命周期，tool span input 自动剥离 session
   - `monitor_handler.py`：Team/Task/Member/Message span 生命周期，`_event_span_io` 按事件语义拆分 input/output
   - `semconv.py` / `redaction.py`：属性常量 + 脱敏
   - `subagent_elements.py`：在 team 侧 subagent 工厂只注入 agent rail（`maybe_agent_observability_rail()`，idempotent）——subagent 不是 member，不挂 team rail，团队归属靠嵌在 member span 下体现

  Span 树结构、生命周期、ActiveSpanTracker 详细设计见 [F_37_observability-otel-trace.md](../../feature-impl/F_20260723_observability-otel-trace.md)。

**不管**的事情：

- **EventMessage 总线本身的传输 / 订阅**——那是 `messager/` + `coordination/event_bus.py` 的事。monitor 只是 leader `TeamAgent` 上的一个 listener 回调，不直接 subscribe topic。
- **结构化日志 / `team_logger`** 的字段定义——那是 `core/common/logging` 的事；监控关心的是把"发生了什么"暴露给外部观察者，不是"日志怎么落盘"。
- **EventBus / handler / dispatcher 的内部决策**——见 S_03。监控是 coordination 已经发出来的事件之上的**消费者**，决策不在这一层。
- **数据库 schema / `TeamDatabase` 内部表结构**——`MemberInfo / TaskInfo / MessageInfo` 是适配层，把内部 SQLModel 转成对外 Pydantic 模型，schema 漂移由 `from_internal` 吸收。
- **运行时控制面**（pause / stop / delete）——那是 `runtime/` 的事。`get_agent_team_monitor` 复用 runtime pool 寻址，但监控本身不参与生命周期决策。

## 不变量

下列断言在任意时刻必须为真，违反即设计退化。

1. **monitor 是只读视图**。`TeamMonitor` 的查询 API 与事件回调**绝不修改**任何运行时状态：不写 db、不发 messager、不动 `TeamAgent.state`、不触发 round。`_on_event` 把 `EventMessage` 转成 `MonitorEvent` 入队，没有第二条副作用。所有"看一眼"的操作走 monitor，所有"动一下"的操作走 runtime / interaction，两条路径不重叠。
2. **监控失败不阻断 team 运行**。`event_listeners` 在 `coordination/kernel.py:_filter_self` 里以 `try / except Exception` 包住 listener 调用并 `team_logger.error` 记录；listener 抛错只在日志里留痕，不会让 dispatcher 中断、不会丢事件、不会阻塞同 topic 的其它订阅者。`asyncio.Queue.put_nowait` 选择 nowait 而非 `await put`，是为了让监控队列拥塞不回压到事件总线。
3. **只能绑 leader**。`create_monitor` 校验 `team_agent.role == TeamRole.LEADER`，否则 `ValueError`。teammate / human-agent 不持完整 `TeamDatabase` 视图也不订阅 team-wide 事件总线，绑过去拿到的数据是片段。
4. **过滤白名单基于 `MonitorEventType`**。`MonitorEvent.from_event_message` 仅识别枚举里列出的事件类型；plan_approval / tool_approval / worktree / workspace_lock 等内部事件**静默丢弃**（返回 `None`，不入队）。新增对外可见事件 = 加 `MonitorEventType` 成员 + 在 `MonitorEvent` 上声明对应可选字段；不要让监控变成全量事件镜像。
5. **`MonitorEvent` 字段是扁平 + 全可选**。四类 payload（team / member / task / message）的字段全部展平为顶层可选字段，每种事件只填相关子集。这是为了 SDK 消费方一次 `model_dump()` 拿全字段、不必按 `event_type` 分支拆 payload。新增字段也在顶层加，不要嵌 `payload: dict`。
6. **db 查询走 `_bound_session`**。每个 query API 在调用 `TeamDatabase` 前用 `contextlib.contextmanager` 把 `self._session_id` 绑到 `agent_teams.context` 的 contextvar；离开 `with` 块即 `reset_session_id`。原因：per-session 动态表（`team_task_<hash>` 等）的真名靠这个 contextvar 哈希出来，CLI / SDK 调用方所在协程没设过这个值，不绑就会哈希空串、指向不存在的表。
7. **生命周期与 listener 注册成对**。`start()` 注册一次 listener 后置 `_started=True`；`stop()` 反注册并入队 `None` sentinel 终止 `events()` 迭代。重复 `start()` 幂等返回；未 `start` 直接 `stop()` 也幂等。`stop()` 不关 `_event_queue`，仅放哨兵——已 yield 的事件不会丢，迭代器自然 break。
8. **生命周期不携带状态**。`TeamMonitor` 实例本身不持久化任何东西：不写 checkpoint、不挂 db 表、不在 pool 留 entry。`Runner.get_agent_team_monitor` 每次调用都 `create_monitor(entry.agent)` 现造一个，调用方自管 `start` / `stop`。team release 后 leader entry 出 pool，下次 `get_agent_team_monitor` 直接返回 `None`，不需要"清理 monitor"。
9. **不直接订阅 EventBus / messager**。monitor 通过 `TeamAgent.add_event_listener(handler)` 挂在 leader 的 `event_listeners` 列表上；fan-out 在 `coordination/kernel.py:_filter_self` 里。这是有意为之的"事件已经过 dispatcher 粗筛"的二次消费点，避免监控自己再去 messager 上多订一份 topic、跟 EventBus 抢消息。
10. **`get_agent_team_monitor` 寻址语义与其它 lifecycle facade 一致**。Key 是 `(team_name, session_id)`；pool 里没匹配 entry 返回 `None`、不抛异常（与 `pause_agent_team` / `stop_agent_team` 的失败语义对齐，见 S_01）。
11. **`observability/` 不挂载 monitor**。即便后续 OTel 上线，监控数据流（`TeamMonitor.events()` 队列）与遥测数据流（OTel span / metrics）是**两条独立通路**。一边给"想看"的调用方，一边给 APM / 日志后端。不要让其中一条退化成另一条的派生。
12. **`TeamStreamLogger` 永不向流式路径抛异常**。`feed` / `flush` 整体被 `try / except Exception` 包住，失败时尽力把错误标记行写回自己的输出文件（写不进去就静默吞）——诊断 logger 挂掉绝不能搞挂它观察的 stream。`__init__` 不在此豁免范围：路径不可用直接抛，让调用方在构造时立刻发现。与不变量 2「监控失败不阻断 team 运行」同源。
13. **`TeamStreamLogger` 是一次性的、与单次 run 绑定**。每次 `run_agent_team_streaming` 调用配一个新实例：`__init__` 用调用方给的 `file_path` 以 append 模式打开文件，`flush()` 在 stream 结束时把所有 source 的尾段写完并 close 文件。`_llm_output_seen` 等去重门控、`_runs` 累积缓冲贯穿整个 run。runner 不构造、不复用——构造责任在调用方（CLI / SDK），runner 只 `feed` / `flush`，类型在 `TYPE_CHECKING` 下引用。
14. **聚合按 source 独立维护**。`_runs: dict[(member, role), _Run]`——每个 source 有自己的待定累积段；同一 source 切换 category 或遇到该 source 的离散 chunk 时 flush **该 source 的段**，**不同 source 的 chunk 交错不互相打断**。leader 与 teammate 在 inprocess fan-out 下 chunk 必然交错，单一游标模型会把每个 token 切成独立记录、彻底破坏聚合，故须按 source 分桶。
15. **`hide_dm` 是 monitor 实例级别的对称过滤**。`TeamMonitor(hide_dm=True)` 同时作用于 pull 与 push 两条路径：`get_messages` 把非广播消息（`MessageInfo.broadcast=False`）从结果中剔除——单收件人 DM 视图（带 `to_member_name`）直接返 `[]`，全 team 视图走 `get_team_messages(broadcast=True)` 下推到 DAO；`_on_event` 丢弃 `MonitorEventType.MESSAGE` 事件，`BROADCAST` 不动。两路必须一致：单边过滤会让"流里看不到 DM 但 query 仍能查到"或反之，破坏调用方对"hide_dm = DM 不可见"的语义预期。`hide_dm` 只屏蔽消息维度，team / member / task 事件不受影响。
16. **GenAI 标准键只有一套写入真相**。所有模型、工具、Codex/Claude bridge、trajectory、RL 与前端投影都使用 OpenTelemetry GenAI semantic conventions 的当前名称；后端类型不得改变字段形状。OpenJiuwen 关联信息只能写入 `openjiuwen.*`。旧 `gen_ai.prompt.*`、`gen_ai.completion.*`、`gen_ai.tool.input/output/id` 等不再有任何读取边界：历史轨迹不被读取，也不得重新引入回退。
17. **run root 只按 session 归属，绝不跨会话猜测**。单 Agent 与 Team 会话天然隔离：已知自身 session 的调用方（`_maybe_attach_observability`、`get_team_span(session_id=...)`、`get_or_create_team_span`）只能拿到本 session 的 root——`get_session_root_span(session_id)` 仅接受绑定 session 为空或相等的上下文 root，其余只查 `_root_registry[session_id]`，不走 ambient、不回退到其他 session。`get_root_span()` 在无 session 时只看上下文绑定的 root 与宿主显式设置的 ambient root，**不存在"注册表唯一存活 root"兜底**：进程里唯一在飞的 root 只是恰好在跑的那个会话，认领它会让本会话的 root 永远不被创建、整条轨迹静默丢失（见 B_01）。harness 的 `resolve_run_root_span` 同样只按 session 精确查自己的 `_ROOT_SPANS`（单 Agent run 和子 Agent 别名；Team root 不进入该表），它依赖 `DeepAgent.start()` 在派生 supervisor 等 task 之前绑定 observability session。订阅投递来的事件由 `CoordinationKernel` 在整个处理期间绑定订阅 topic 所属的 session（listener 分发和 per-session 表查询都在其中），所以 monitor handler / rail 里的 `get_team_span()` 总能按本会话解析。
18. **模型组调用的 span 以实际路由命名（F_20261103_0928）**：intelli_router 客户端在**每次尝试发送时**触发 `LLM_ROUTE_ATTEMPT`（早于任何响应），`OtelCallbackHandler` 据此把当前 LLM span 改名为 `chat <routed_model>`、同步 `gen_ai.request.model` 并记 `openjiuwen.model_group.id/route_id`；`LLM_ROUTE`（路由应答后）走同一处理。span 的最终名 = 最后一次尝试，failover 与被拒请求（如 401）同样可见。记录输入（`gen_ai.input.messages` / `gen_ai.system_instructions`）从**首次记录的原文**逐次重填为该次请求实际收到的内容（占位符替换后）。整通调用失败时客户端触发 `LLM_CALL_ERROR`，span 标 ERROR + `error.type`——与 openai / anthropic 客户端同款模式，杜绝"无输出却像成功"。选路 INFO 日志（含冷却跳过列表）覆盖无 trace 上下文的后台调用。

19. **内容寻址序列的查找与已取得对象的生命周期独立**。 observability 登记成功后，span 保存短引用。
    Registry 按哈希共享不可变正文和节点。快速查找 `lookup_sequence_head()` 只刷新命中的索引项，
    完整查找与可读导出刷新整条链。TTL 清理先移除过期项的独立查找资格，再释放从有效查找项无法到达的
    节点和正文。仍被有效后继持有的前缀继续计入 registry 容量，仅由消费者持有的内容从 registry 账目移除。
    已取得的头在清理或 reset 后仍可读取。超容量或登记失败时，handler 保留原内联值。
20. **窗口与 v2 顺序状态按主体归属。** Core 按 `(session_id, subject_id)` 分配 epoch 和序号。执行终态收尾用原令牌释放窗口，仍有生产者时延后。下一次执行从新 epoch 的基线继续。Core 配置或注入的 OTel exporter 跳过 `context.window.commit`，本地轨迹处理器继续接收。

21. **Team trace 在空闲 turn 边界独立导出与收尾**。首轮在请求上下文创建
    `team.<name>` root；interact 在成员、task board、后台 run 与 pending interrupt
    均空闲且 route request id 变化时切换 root，组织/首轮流式入口开启新 root；
    仍在运行中的 Team 收到后续输入沿用当前 root，避免强制关闭成员 span（重叠
    工作共享当前 trace，属 session 级单 root registry 的已知边界）；该 round 的
    `run_context` 或该 Team session 最近活跃的 route 身份会覆盖其 agent/Step/tool/
    LLM 子 span 上的 request/run/enduser 属性，以区分重叠 turn。结束 root 时
    按 `session_id` 解析 session registry（可跨 task），同时关闭 monitor task spans、
    flush 该 trace 的子 span，支持 `finalize_trace(..., session_id=...,
    expected_span=...)` 与 `finalize_team_trace(team_name, session_id=...)`，并拒绝
    结束属于其他 team 的 root。team-idle 标记到达且 leader 空闲、无 pending
    interrupt 与 active 后台 run 时收尾当前 turn root（不阻塞事件循环 force flush）。
    root 及其成员 agent / tool / LLM / event / trajectory context span 复制
    `openjiuwen.gateway.request_id`、`openjiuwen.request.id`、`openjiuwen.run.id`
    （Team root 同时写同样值）与 `enduser.id`（可得时）；LLM span 另以
    `openjiuwen.llm.request.id` 区分内部 call id，不得用内部 call id 充当 host
    请求 ID；LLM 属性驱逐后恢复 gateway/propagated request 与 enduser。无 route
    的后台 root 不继承上一 turn 身份。

## 接口契约

### `monitor/` 公共表面

`openjiuwen.agent_teams.monitor` 仅导出以下符号（来自 `monitor/__init__.py`）：

```python
__all__ = [
    "create_monitor",
    "MemberInfo",
    "MessageInfo",
    "MonitorEvent",
    "MonitorEventType",
    "TaskInfo",
    "TeamInfo",
    "TeamMonitor",
    "TeamStreamLogger",
]
```

#### 工厂

```python
def create_monitor(team_agent: TeamAgent, *, hide_dm: bool = False) -> TeamMonitor:
    """Create a TeamMonitor bound to a leader TeamAgent.

    Args:
        team_agent: A fully configured leader TeamAgent instance.
        hide_dm: When True, instructs the returned ``TeamMonitor`` to
            drop every non-broadcast message from both query results
            and the live event stream. Defaults to False.

    Raises:
        ValueError: team_agent.role != LEADER, or team_backend is None.
    """
```

直接构造 `TeamMonitor(...)` 不是公共路径——`team_name` / `session_id` / `db` 全靠 `create_monitor` 从 `TeamAgent` 上拉，绕过工厂自己拼参数容易拼错（特别是 `session_id` 必须取 contextvar 当前值）。

#### `TeamMonitor` lifecycle

```python
class TeamMonitor:
    @property
    def team_name(self) -> str: ...
    @property
    def session_id(self) -> str: ...
    @property
    def team_agent(self) -> TeamAgent:
        """Leader instance the listener is registered on (read-only)."""

    async def start(self) -> None:
        """Idempotent. Registers self._on_event on the leader."""

    async def stop(self) -> None:
        """Idempotent. Unregisters listener and terminates events() iterator."""
```

`team_agent` 暴露监听所挂的 leader 实例。runtime 被重建（如 `activate` 因模型选择变化 `stop_team` 后冷恢复）时 pool 里换成新的 leader，挂在旧实例上的 monitor 不会再收到事件、也不会收到结束 sentinel；宿主应在每次 runtime ready 时重新 `get_agent_team_monitor`，用 `is` 比较新旧 `team_agent`，不一致就 `stop()` 旧 monitor 并改挂新的。

#### `TeamMonitor` 查询 API

| 方法 | 入参 | 返回 | 说明 |
|---|---|---|---|
| `get_team_info()` | — | `TeamInfo \| None` | 团队基本信息；team 不存在返回 None |
| `get_members(status=None)` | 可选 `MemberStatus` 字符串 | `list[MemberInfo]` | 全成员 / 按状态过滤 |
| `get_member(member_name)` | `str` | `MemberInfo \| None` | 单成员；不存在返回 None |
| `get_tasks(status=None)` | 可选 `TaskStatus` 字符串 | `list[TaskInfo]` | 全任务 / 按状态过滤 |
| `get_messages(*, to_member_name=None, from_member_name=None)` | keyword-only | `list[MessageInfo]` | 邮箱消息；`to_member_name` 走单成员收件箱视图，否则全 team。`hide_dm=True` 时单成员视图直接返 `[]`，全 team 视图退化为广播仅留 |

所有查询 API 都在 `_bound_session()` 上下文管理器中执行——调用方协程不需要预先 `set_session_id`。

#### `TeamMonitor` 事件流

```python
async def events(self) -> AsyncIterator[MonitorEvent]:
    """Yields MonitorEvent until stop() is called."""
```

实现：内部 `asyncio.Queue[MonitorEvent | None]`，`stop()` 入队 `None` 哨兵；迭代器 `await queue.get()`，遇 `None` 退出。**典型用法**：

```python
monitor = await Runner.get_agent_team_monitor(team_name=..., session_id=...)
await monitor.start()
try:
    async for evt in monitor.events():
        ...   # consume
finally:
    await monitor.stop()
```

调用方负责并发安全：单个 `events()` 迭代器不可同时被多个 consumer 消费（队列是单端的，多 consumer 会瓜分事件）；要 fan-out 自己起 `asyncio.Task` + 复制队列，monitor 不替你做。

### `Runner.get_agent_team_monitor` 公共 facade

```python
@classmethod
async def Runner.get_agent_team_monitor(
    *,
    team_name: str,
    session_id: str,
    hide_dm: bool = False,
) -> TeamMonitor | None:
    """Return a TeamMonitor for the active TeamAgent runtime, if present.

    ``hide_dm`` forwards to ``TeamMonitor``; when True the monitor drops
    every non-broadcast message from both query results and the live
    event stream.
    """
```

行为（实现链：`Runner.get_agent_team_monitor` → `_RunnerImpl.get_agent_team_monitor` → `TeamRuntimeManager.get_monitor` → `_pool._resolve_entry` → `create_monitor(entry.agent)`）：

- pool 里有 `(team_name, session_id)` 匹配 entry → 返回新 `TeamMonitor`（**未 `start()`**，调用方自启）；
- 无匹配 → `None`；
- entry 存在但 leader 已不再是 `LEADER` 角色（理论不应出现）→ `create_monitor` 直接 `ValueError`，让上游早暴露。

### `TeamStreamLogger` 流式诊断日志

```python
class TeamStreamLogger:
    def __init__(self, file_path: str | Path) -> None:
        """Open ``file_path`` for appending aggregated stream records.
        Parent dirs are created if missing. Raises on an unusable path
        so the caller fails fast at construction time."""

    def feed(self, chunk: OutputSchema) -> None:
        """Consume one stream chunk: buffer it (token streams) or write
        it immediately (discrete chunks). Never raises."""

    def flush(self) -> None:
        """Flush every pending per-source run and close the file. Call
        once after the stream ends. Never raises."""
```

用法：调用方用目标文件路径构造一个实例，经
`Runner.run_agent_team_streaming(..., stream_logger=...)` 注入；runner 在 leader 路径上对每个
chunk 调 `feed`，并在 `finally` 里第一时间调 `flush`（关闭文件）。**logger 自管 open / write /
flush / close**，**不走 `team_logger`**。

**聚合模型**：`feed` 把 chunk 按 `type` 归到一个 *category*，再分两类处理——

- **累积型**（`llm_output` / `llm_reasoning`）：token 流缓冲到 `self._runs[(member, role)]`
  对应的 `_Run` 里。**每个 source 一个独立累积段**。同一 source 切换 category、该 source 出现
  离散 chunk、或 `flush()` 时，flush 该 source 的段为一条记录。
- **离散型**（`tool_call` / `tool_result` / `tool_update` / `__interaction__` /
  `controller_output` / `message` / `todo.updated` / 未知类型）：先 flush **该 source** 的
  待定累积段，再立即写一条。

按 source 分桶是不变量 14——单一游标会被不同成员的 chunk 交错打断成 token 级记录。

**级别标签**（写入 record 的明文 level，不再走 `team_logger` 的级别过滤）：文本输出
（`llm_output` / `answer`）→ `[INFO]`；思考（`llm_reasoning`）与工具调用（`tool_call` /
`tool_result` / `tool_update`）→ `[DEBUG]`；中断（`__interaction__`）与任务失败
（`controller_output`）→
`[WARN]`；其余（`message` / `todo.updated` / 未知）→ `[INFO]`。映射由 `_CATEGORY_LEVEL` 表
声明式给出。

**记录格式**：每条记录 = 一行 header + 每行加 `  | ` 前缀的原始内容块，换行原样保留，
多行 markdown 完整可读。append 写入目标文件，每条记录后跟一个换行分隔：

```
2026-05-15 10:13:10.534 [INFO] member=team_leader role=leader category=text
  | Here is the plan:
  |
  | 1. Research
  | 2. Implement
```

时间戳是 `feed` 调用时的本地时钟；首行带 `[LEVEL]` 标签 + `member=` / `role=` / `category=`。
内容里的字面 `{}` / `%s` 不会被任何 formatter 处理（直接 `file.write`），无注入面。

**与契约相关的细节**：

- chunk 上的 `source_member` / `role` 来自 `TeamOutputSchema`（S_05 / S_12）；**非
  `TeamOutputSchema`（裸 `OutputSchema`）的 chunk 直接跳过**——tracer span 等基础设施
  层通过 session 归一化漏进 stream 时全是裸 `OutputSchema`，不属于团队成员输出，留在日志
  里只会淹没真正的团队流程（chunk 计数仍 +1，只是不写记录）。
- `answer` chunk 在**同一 source** 已出现过 `llm_output` 时丢弃（per-source 去重，对齐 CLI
  renderer 的 `has_llm_output` 但按 source 维度）。
- `team.runtime_ready`（`message` chunk 且 `payload.event_type` 命中）单列为
  `runtime_ready` 类别。
- `tool_call` / `tool_result` 的 payload 在缺少标准 `tool_name` / `tool_args` /
  `tool_result` 字段时（非 `tool_tracker` 路径的不同 schema），fallback 为整个 payload 的
  capped 字符串——保证记录有实际内容而不是 `tool_name= tool_args=` 两个空字段。
- `tool_update` 是第三方 rail（如 `jiuwenclaw/stream_event_rail`）对一次 tool call 进度
  状态的通知，payload shape `{"tool_update": {"tool_name", "tool_call_id", "arguments",
  "status"}}`；logger 抽出内嵌字段写一行 `tool_name=… status=… tool_call_id=… arguments=…`，
  不再落到 `category=other` 里 dump 整个 payload。
- `tool_result` / `tool_args` 内容超阈值截断；模型文本输出（`llm_output` /
  `llm_reasoning` / `answer`）永不截断。
- `feed` / `flush` 内部出错时，best-effort 写一行 `[WARN] ... error: ...` 标记到同一文件；
  写不进去就静默吞。绝不让异常逃逸到 runner。

### `observability/` 边界

`observability/` 数据通路与 monitor 队列是**两条独立通路**（不变量 11）。Redaction 规则两路共享。

#### GenAI span 契约

- 模型 span 名称为 `chat {model}`，并设置 `gen_ai.operation.name = "chat"`；输入输出分别使用
  `gen_ai.system_instructions`、`gen_ai.input.messages`、`gen_ai.output.messages` 的结构化 JSON。
- assistant 发起的工具调用是 `gen_ai.output.messages` 中 `type = "tool_call"` 的 part，不另写
  顶层 tool-calls 属性；工具结果使用 `type = "tool_call_response"`。
- 工具 span 名称为 `execute_tool {name}`，属性仅使用 `gen_ai.tool.name`、
  `gen_ai.tool.call.id`、`gen_ai.tool.call.arguments`、`gen_ai.tool.call.result`。
- token 使用 `gen_ai.usage.input_tokens`、`output_tokens`、`cache_read.input_tokens`、
  `cache_write.input_tokens`、`reasoning.output_tokens`；不推导 total，也不按 exporter 扣减。
- 首包耗时以秒写入 `gen_ai.response.time_to_first_chunk`，结束原因写入数组
  `gen_ai.response.finish_reasons`。首包可能是不含输出的空 delta（如仅含 role 的首帧），
  因此首 token 耗时另以毫秒写入 `openjiuwen.gen_ai.response.time_to_first_token_ms`
  （首个含 content、reasoning 或 tool call 片段的 chunk），响应头到达耗时写入
  `openjiuwen.gen_ai.response.time_to_first_byte_ms`，SDK 传输层重试次数写入
  `openjiuwen.request.retry_count`；`openjiuwen.gen_ai.response.tpot_ms` 在首尾两个含输出的
  chunk 之间计算。以上耗时均以 LLM span 打开时刻为起点，属于客户端端到端测量。
- request id、消息计数、reasoning wall-clock 等非标准信息使用 `openjiuwen.*`，不得占用
  `gen_ai.*` 命名空间。外部 host 请求 ID 写入 `openjiuwen.gateway.request_id`（Team
  root、agent、tool、LLM 与 trajectory context span 复制）；LLM span 的
  `openjiuwen.request.id` 保留 call id 兼容语义并另写 `openjiuwen.llm.request.id`；
  host route 的 `user_id` 透传为 `enduser.id`。

#### 宿主请求身份输入契约

宿主在 `RunContext.extra["jiuwenswarm.session_messaging_route.v1"]` 中提供当前用户轮次的
session messaging route（`span_context.SESSION_MESSAGING_ROUTE_EXTRA_KEY`），字段为
`session_id`、`request_id`、`user_id`。该键名是跨仓库宿主输入契约，不是可省略的内部实现细节；
宿主必须使用该键传入请求身份。缺失或格式不合法时按无身份处理，不回退、不继承上一轮身份。
解析后的身份仅用于写入 Team root 及其成员 agent / tool / LLM / event / trajectory context span
的输出属性。

#### 三方 Harness 的 Swarmflow 轨迹归属

- Swarmflow 的三方单轮 `agent(options={"agent_type": ...})` 与有状态
  `agent_session(options={"agent_type": ...})`，必须在 external runtime `start()` 前绑定
  `HarnessTrajectoryRecorder`。协议事件由 recorder 转成 turn / inference / tool 轨迹；单纯设置
  `execution_subject_scope` 不会替代这条协议事件记录路径。
- 两种入口使用 `team_member_execution_subject`：subject 的 `session_id` 是外层 Team 产品会话，
  `team_name` 是所属 Team，`member_name` 是成员隔离身份；`label` 只作为 `display_name`。不得用
  label 充当 subject identity，也不得用 avatar 的 child session id 替代外层 Team session id。
- `HarnessTrajectoryRecorder` 为每个 member turn 建立独立 trace root；subject 负责按 Team session
  与 member lane 分类，绑定 recorder 不会自动把这些 turn span 变成 Team root 的子 span。观测未初始化时
  recorder 为 `None`，不影响执行。模型调用是否可见仍取决于 provider 是否实现并发出
  `ModelRequestEvent`。

## 数据结构

### `MonitorEventType`（事件白名单）

```python
class MonitorEventType(str, Enum):
    # Team lifecycle
    TEAM_CREATED, TEAM_CLEANED, TEAM_STANDBY

    # Member lifecycle
    MEMBER_SPAWNED, MEMBER_RESTARTED,
    MEMBER_STATUS_CHANGED, MEMBER_EXECUTION_CHANGED,
    MEMBER_SHUTDOWN, MEMBER_CANCELED

    # Task
    TASK_CREATED, TASK_UPDATED, TASK_CLAIMED,
    TASK_COMPLETED, TASK_CANCELLED, TASK_UNBLOCKED

    # Message
    MESSAGE, BROADCAST
```

枚举值与 `schema/events.py:TeamEvent` 的对应字符串常量**一一对齐**。`TeamEvent` 中存在但本枚举**有意排除**的：`PLAN_APPROVAL` / `TOOL_APPROVAL_RESULT` / `WORKTREE_*` / `WORKSPACE_*`——这些是协调内部信令，监控不暴露给外部。

### `MonitorEvent`（扁平事件）

```python
class MonitorEvent(BaseModel):
    # Common (always present)
    event_type: MonitorEventType
    team_name: str
    member_name: str | None
    timestamp: int                # monitor receive time (ms)

    # Team subset
    display_name: str | None
    leader_member_name: str | None
    created: int | None

    # Member subset
    old_status: str | None
    new_status: str | None
    reason: str | None
    restart_count: int | None
    force: bool | None

    # Task subset
    task_id: str | None
    status: str | None

    # Message subset
    message_id: str | None
    from_member_name: str | None
    to_member_name: str | None
```

每种事件只填相关子集，其余保持 `None`。`timestamp` 是**监控收到事件的本地时钟（毫秒）**，不是事件原始产生时间——后者在 db 行的 `updated_at` / `timestamp` 字段里，需要历史精确时刻请走 query API。

### 适配层 Pydantic 模型

| 模型 | `from_internal` 输入 | 关键字段 |
|---|---|---|
| `TeamInfo` | `Team` SQLModel | `team_name`, `display_name`, `leader_member_name`, `desc`, `created` (ms) |
| `MemberInfo` | `TeamMember` SQLModel | `member_name`, `team_name`, `display_name`, `desc`, `status`, `execution_status`, `mode` |
| `TaskInfo` | `TeamTaskBase` SQLModel | `task_id`, `team_name`, `title`, `content`, `status`, `assignee`, `updated_at` (ms, 与当前 `status` 绑定) |
| `MessageInfo` | `TeamMessageBase` SQLModel | `message_id`, `team_name`, `from_member_name`, `to_member_name`, `content`, `protocol` (`"plain"` 普通文本 / `"json"` 结构化 payload 如审批请求和结果), `timestamp` (ms), `broadcast`, `is_read`, `meta`（仅框架模板消息：`message_template.parse_meta` 解析出的 `{template, refs, params}`；此类行 `content` 恒空、正文投递时才渲染，观察者据 `meta` 自行组展示文案，见 F_124；普通 / 畸形行为 `None`） |

适配层的存在意义：让监控 API 与内部 db schema 解耦。新增 db 字段不会自动暴露给 monitor 消费方；要暴露需要**显式**在对应 `Info` 上加字段并改 `from_internal`。

### 数据更新路径

监控数据有两条互补的更新路径，目标是同一份"团队当前状态"：

```
                       ┌───────────────────────────────────┐
                       │  TeamDatabase (per-session tables)│
                       └─────────────▲─────────────────────┘
                                     │ query (pull)
                                     │   _bound_session() 绑 contextvar
                                     │
   leader EventBus / messager        │
   (coordination/_filter_self)       │
              │                      │
              ▼                      │
   event_listeners[handler]   <──────┴── TeamMonitor
              │   push (asyncio.Queue, nowait)
              ▼
   MonitorEvent.from_event_message
              │
              ▼
       events() async iterator
```

- **Pull**：`get_team_info / get_members / get_tasks / get_messages` 直接读 db，反映**当前快照**——同时也是 monitor 启动前已经发生事件的唯一回填手段。
- **Push**：`_on_event` 由 EventBus fan-out 触发，反映**启动后的增量**。增量过滤白名单见上文。

两条路径**不保证一致**：push 队列里可能积压未消费的事件，此时 db 已经是更新后的状态；不要假设 `event A 到达 → query 立刻能看见 A 的副作用`。需要"严格读你刚 push 的事件"语义，调用方自己拿 `event` 去 query。

### 监控数据生命周期

`TeamMonitor` 实例自身**无持久化**——它只是 leader `TeamAgent` 之上的一层观察者。生命周期由 leader 决定：

| 阶段 | leader pool entry 状态 | `Runner.get_agent_team_monitor` |
|---|---|---|
| spec 路径 `activate` 后 | `RUNNING` 或 `PAUSED`（pool 持有 entry） | 返回新 `TeamMonitor` |
| `stop_agent_team` 之后 | entry 出 pool | 返回 `None` |
| `release_session` / `delete_team` 之后 | entry 出 pool（且 db 数据视情况清理） | 返回 `None` |

调用方持有的 `TeamMonitor` 不会"自动失效"——`stop_agent_team` 不通知 monitor。listener 在 `TeamAgent` tear-down 路径中随 leader 一起释放（leader 销毁 = `event_listeners` 列表被回收 = listener 引用被自动移除）。**消费方应该 ScopeGuard 模式：拿到 monitor → `start` → 消费 → `finally: stop`**，不要长期持有跨 session 复用。

### EventBus / handlers 的边界

参考 `S_03_coordination-protocol`：

- monitor **不直接订阅 EventBus**，也不订阅 messager topic。
- 注入点是 `coordination/kernel.py:_filter_self` 中的循环：

  ```python
  for listener in host.state.event_listeners:
      try:
          await listener(event)
      except Exception as e:
          team_logger.error("Event listener error: {}", e)
  ```

  即"事件已经经过 messager subscribe → `_filter_self` 收到 → fan-out listener → 入 EventBus → dispatcher / handler"链上的**第一段 fan-out**。
- 顺序保证：listener 先于 `_event_bus.enqueue` 调用——监控看到事件时，handler 还没必然处理完。这意味着 monitor 看到的"事件已发生"**早于**该事件造成的状态副作用落库。需要"看到事件 + 状态都到位"的消费方自己 retry 一次 query 即可。

## 与其它 spec 的关系

- **S_01 Public API**：`Runner.get_agent_team_monitor` 是 lifecycle facade 之一，按 `(team_name, session_id)` 寻址、无匹配 entry 返回 `None`（与 `pause_agent_team` / `stop_agent_team` 同口径）。
- **S_02 TeamAgent Architecture**：`event_listeners` 字段属于 `TeamAgentState`（跨 operator 可变状态象限），由 `add_event_listener` / `remove_event_listener` 维护；monitor 是该字段的**唯一公共生产者**。
- **S_03 Coordination Protocol**：fan-out 实际入口在 `_filter_self`；监听器异常吞没策略由 coordination 提供，monitor 不感知。新增对外可见事件类型时同步动 `TeamEvent` + `MonitorEventType` + `MonitorEvent` 三处。
- **S_05 Member Spawn & Stream**：`TeamStreamLogger` 消费的就是 S_05 定义的 leader 路径流式 chunk——inprocess 模式下 teammate chunk 经 `StreamController` fan-out 已带 `source_member` / `role` 标签汇入 leader stream，logger 直接读这些标签归属成员，不自己再做寻址。
- **S_06 Runtime Pool & Dispatch**：`TeamRuntimeManager.get_monitor` 复用 pool 的 `_resolve_entry` 寻址；entry 不存在直接返回 `None`，不影响 dispatch / gate。`get_monitor` 只读 pool，不参与决策。
- **S_07 Interaction Views & HITT**：HumanAgent inbox 与 monitor 是两条独立观察通道——前者面向"扮演成员"的人类输入交互，后者面向"旁观团队运行"的纯读数据。共用 `TeamDatabase`，不共用任何 listener / 队列。
- **S_08 Team Tools Contract**：team tools 修改任务 / 邮箱时通过 `TeamMessageManager` / `TeamTaskManager` 发出 `TeamEvent.TASK_*` / `MESSAGE` / `BROADCAST` 事件，由 monitor 翻译为 `MonitorEvent`。工具与监控解耦：工具不知道有 monitor 在看。
