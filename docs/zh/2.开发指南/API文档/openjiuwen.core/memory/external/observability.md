# 外接记忆可观测性

外接记忆插件直接使用 OpenTelemetry。`initialize` 只接收业务参数。框架负责创建和结束以下 Span，插件在方法执行期间补充业务结果。

| 方法 | 写入目标 | 获取方式 |
|---|---|---|
| `prefetch` | 每个预取任务一条 `jiuwen.memory.prefetch`，重试共用同一条 | `trace.get_current_span()` |
| `sync_turn` | 实际执行后台保存时创建的 `jiuwen.memory.sync_turn` | `trace.get_current_span()` |
| `handle_tool_call` | 框架已建立的工具 Span | 调用 `openjiuwen.extensions.observability.span_context.get_current_tool_span()` 并校验工具名与请求归属 |

Rail 在调度时保留本轮请求根，在执行时用它指定父级。预取和保存的 Span 携带请求编号、会话编号和 Agent 模式。预取 Span 的名称为 `jiuwen.memory.prefetch`，操作属性仍为 `gen_ai.operation.name=search_memory`。插件可以直接写事件。需要单独计时时，使用共享的 `get_tracer(MEMORY_TRACER_NAME)` 创建并结束自己的子 Span。

## 在当前操作上写事件

| 插件方法 | 目标 Span | 取得方式 | 建议补充的业务信息 |
|---|---|---|---|
| `prefetch` | `jiuwen.memory.prefetch` | `trace.get_current_span()` | 查询命中、未命中、内部失败或业务跳过 |
| `handle_tool_call` | 对应的 `tool.<工具名>` | `get_current_tool_span()`，按工具名、Trace 和请求编号校验 | 实际召回条数、筛选后保留条数 |
| `sync_turn` | `jiuwen.memory.sync_turn` | `trace.get_current_span()` | 是否发起提交、是否收到回执、跳过或失败 |

工具调用先取得绑定根和当前任务中仍在记录的工具 Span。工具 Span 的 `gen_ai.tool.name` 必须等于本次 `tool_name`，`trace_id` 必须与根相同，已有 `openjiuwen.request.id` 必须与根一致。请求编号优先取根属性，根没有时回退 `get_current_request_id()`。校验通过后先给工具 Span 补齐缺少的 `openjiuwen.session.id`、`openjiuwen.request.id` 和 `openjiuwen.agent.mode`，不能覆盖已有值。工具 Span 不存在、已结束、校验失败或读取出错时跳过采集，业务仍只执行一次，不创建孤儿记录，也不改写或结束框架 Span。

```python
from contextlib import suppress
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_TOOL_NAME,
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.extensions.observability.span_context import (
    get_bound_root_span,
    get_current_request_id,
    get_current_tool_span,
)

def match_tool_span(tool_name):
    with suppress(Exception):
        root = get_bound_root_span()
        tool = get_current_tool_span()
        if root is None or tool is None or not tool.is_recording():
            return None
        attrs = tool.attributes
        root_attrs = root.attributes
        request_attrs = {
            OJ_SESSION_ID: root_attrs.get(OJ_SESSION_ID, ""),
            OJ_REQUEST_ID: root_attrs.get(OJ_REQUEST_ID) or get_current_request_id(),
            OJ_AGENT_MODE: root_attrs.get(OJ_AGENT_MODE, ""),
        }
        if (
            tool.get_span_context().trace_id != root.get_span_context().trace_id
            or attrs.get(GEN_AI_TOOL_NAME) != tool_name
            or (
                attrs.get(OJ_REQUEST_ID)
                and attrs[OJ_REQUEST_ID] != request_attrs[OJ_REQUEST_ID]
            )
        ):
            return None
        for key, value in request_attrs.items():
            if value and not attrs.get(key):
                tool.set_attribute(key, value)
        return tool
    return None

async def handle_tool_call(self, tool_name, args):
    hits = await self.search(args)
    kept = self.filter(hits)
    tool = match_tool_span(tool_name)
    if tool is not None:
        with suppress(Exception):
            tool.add_event("jiuwen.memory.recall", {"count": len(hits)})
            tool.add_event("jiuwen.memory.filtered", {"count": len(kept)})
    return self.format_result(kept)
```

只保护采集语句。插件每次进入 `prefetch` 可以记录本次结果。预取抛错或超时后，Rail 可能重试。插件若捕获异常并返回空串，Rail 会按正常返回处理，需由插件在返回前区分查询失败和未命中。写入结果按服务回执记录。

## 为内部步骤单独计时

用 `openjiuwen.extensions.observability.setup.get_tracer` 与 `MEMORY_TRACER_NAME` 获取与宿主共用的原生 Tracer。该名称用于识别需要保留到任务结束的记忆 Span。生产插件不要配置全局 TracerProvider，也不要自行刷新或关闭导出器。

自建子 Span 时显式传入 `context=trace.set_span_in_context(parent)`，同时只从直接父级复制非空的 `openjiuwen.request.id`、`openjiuwen.session.id` 和 `openjiuwen.agent.mode`。使用 `attributes={k: parent.attributes[k] for k in (OJ_REQUEST_ID, OJ_SESSION_ID, OJ_AGENT_MODE) if parent.attributes.get(k)}`，不复制全部属性，也不猜值。工具内使用按上节校验得到的工具 Span 作父级，预取和同步内使用当前记录 Span 作父级。JiuwenSwarm 现有 `SpanRegistryProcessor` 维持 dev-stable 行为，不做记忆专用继承和自动补挂。父级不可记录或不存在时跳过子 Span，不改变原有业务调用次数。

```python
from contextlib import ExitStack, suppress
from opentelemetry import trace
from openjiuwen.extensions.observability.semconv import (
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.extensions.observability.setup import get_tracer
from openjiuwen.extensions.observability.span_context import MEMORY_TRACER_NAME

async def search_with_scope(self, query, parent):
    recording = False
    with suppress(Exception):
        recording = parent is not None and parent.is_recording()
    if not recording:
        return await self.search_rows(query)
    with ExitStack() as scopes:
        child = None
        with suppress(Exception):
            child = scopes.enter_context(get_tracer(MEMORY_TRACER_NAME).start_as_current_span(
                "vector_search",
                context=trace.set_span_in_context(parent),
                attributes={
                    k: parent.attributes[k]
                    for k in (OJ_REQUEST_ID, OJ_SESSION_ID, OJ_AGENT_MODE)
                    if parent.attributes.get(k)
                },
                record_exception=False,
                set_status_on_exception=False,
            ))
        rows = await self.search_rows(query)
        if child is not None:
            with suppress(Exception):
                child.set_attribute("jiuwen.memory.candidates", len(rows))
    return rows
```

`start_as_current_span` 在退出时结束子 Span 并恢复上一层。`start_span` 不切换当前操作，需要插件在 `finally` 中自行 `end()`，创建时同样显式传入父级和三个非空字段。插件只结束自己创建的 Span，不要结束请求、预取、工具或同步 Span。

## 没有有效目标或采集失败时

预取和同步缺少有效父级、未采样或创建 Span 失败时，Rail 临时屏蔽外层 Span 和请求绑定，退出时恢复。插件发现当前 Span 的 `is_recording()` 为假时，继续执行业务并跳过采集。

工具调用中的当前 Span 可能是 Agent。若找不到有效工具 Span、工具名不符、请求归属冲突或读取属性失败，跳过采集。保持原有调用次数、返回值和异常行为。

预取重试耗尽、保存抛错或运行中的任务取消，都会使对应的 Span 标为 `ERROR`。前台等待 0.3 秒后结束等待不会改变预取的状态。

## 数据约束

使用固定的操作名和事件名，只写必要的计数、布尔量、耗时和有限状态。不要写查询原文、记忆正文、个人标识、凭据、原始异常或堆栈，也不要拼进名字。不要改写框架的请求编号、会话编号、模式、工具调用编号和状态。原生接口不提供字段过滤。需要强制脱敏时，须同时检查本地存储与远端导出两条路径。
