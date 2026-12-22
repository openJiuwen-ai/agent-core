# 外接记忆可观测性

`openjiuwen.core.memory.external` 不提供自定义采集接口。外接记忆插件直接使用原生 OpenTelemetry：框架在调用 `prefetch`、`handle_tool_call`、`sync_turn` 期间，把本次操作对应的 Span 临时设为当前 Span，方法退出时恢复上一层。插件用 `trace.get_current_span()` 补充事件或属性；需要单独计时时，用与宿主共用的追踪器创建子 Span，并自行结束。

预取、工具调用和后台同步的耗时与归属由框架记录，插件只补充内部步骤和业务结果。旧的自定义 `Recorder`、`SpanHandle` 及其空实现已移除，`MemoryProvider` 不再声明采集能力，`initialize` 只接收业务参数。

## 在当前操作上写事件

| 插件方法 | 框架激活的 Span | 建议补充的业务信息 |
|---|---|---|
| `prefetch` | `search_memory` | 查询命中、未命中、内部失败或业务跳过 |
| `handle_tool_call` | 对应的 `tool.<工具名>` | 实际召回条数、筛选后保留条数 |
| `sync_turn` | `jiuwen.memory.sync_turn` | 是否发起提交、是否收到回执、跳过或失败 |

```python
from contextlib import suppress
from opentelemetry import trace

async def handle_tool_call(self, tool_name, args):
    hits = await self.search(args)
    kept = self.filter(hits)
    with suppress(Exception):
        span = trace.get_current_span()
        if span.is_recording():
            span.add_event("jiuwen.memory.recall", {"count": len(hits)})
            span.add_event("jiuwen.memory.filtered", {"count": len(kept)})
    return self.format_result(kept)
```

只保护采集语句：业务调用、异常处理、返回值和重试策略保持不变。框架自行记录 `jiuwen.memory.attempt`、`jiuwen.memory.prefetch.wait` 和 `jiuwen.memory.sync.scheduled`，插件不要覆盖。写入结果按真实回执记录，方法正常返回只代表 `returned`。

## 为内部步骤单独计时

用 `openjiuwen.extensions.observability.setup.get_tracer` 与 `MEMORY_TRACER_NAME` 获取与宿主共用的原生 Tracer。该名称用于识别需要保留到任务结束的记忆 Span。生产插件不要配置全局 TracerProvider，也不要自行刷新或关闭导出器。

```python
from contextlib import ExitStack, suppress
from opentelemetry import trace
from openjiuwen.extensions.observability.setup import get_tracer
from openjiuwen.extensions.observability.span_context import MEMORY_TRACER_NAME

async def search_with_scope(self, query):
    with ExitStack() as scopes:
        child = None
        with suppress(Exception):
            if trace.get_current_span().is_recording():
                child = scopes.enter_context(get_tracer(MEMORY_TRACER_NAME).start_as_current_span(
                    "vector_search", record_exception=False, set_status_on_exception=False,
                ))
        rows = await self.search_rows(query)
        if child is not None:
            with suppress(Exception):
                child.set_attribute("jiuwen.memory.candidates", len(rows))
    return rows
```

`start_as_current_span` 在退出时结束子 Span 并恢复上一层；`start_span` 不切换当前操作，需要插件在 `finally` 中自行 `end()`。插件只结束自己创建的 Span，不要结束请求、预取、工具或同步 Span。

## 没有有效记录时

工具调用无法匹配、Span 未采样或激活失败时，框架在本次调用内同时屏蔽请求快照与原生当前 Span，离开作用域时恢复。此时 `trace.get_current_span()` 返回无效 Span，`is_recording()` 为假。业务方法仍只执行一次，异常与取消照常传播，插件不会因此触发额外重试。创建子 Span 前先检查 `is_recording()`，避免在没有父级时另起一条轨迹。

## 数据约束

使用固定的操作名和事件名，只写必要的计数、布尔量、耗时和有限状态。不要写查询原文、记忆正文、个人标识、凭据、原始异常或堆栈，也不要拼进名字。不要改写框架的请求编号、会话编号、模式、工具调用编号和状态。原生接口不提供字段过滤；需要强制脱敏时，须同时检查本地存储与远端导出两条路径。
