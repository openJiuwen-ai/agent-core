# 外接记忆采集接口

`openjiuwen.core.memory.external` 提供 `Recorder`、`SpanHandle` 两个协议及其空实现。宿主提供具体采集能力，插件按需声明支持。预取、工具、后台同步的耗时由框架记录。插件只补充内部步骤和业务结果。

## 在初始化时接收 Recorder

在现有的 `MemoryProvider` 实现中声明并接收该参数。将它与需要序列化的业务配置分开。

```python
from openjiuwen.core.memory.external import NoopRecorder, Recorder

# 插件实现类中的成员
supports_memory_observability = True

async def initialize(self, *, recorder: Recorder | None = None, **config):
    self.recorder = recorder if recorder is not None else NoopRecorder()
    await self.init_client(**config)
```

未声明或声明为 `False` 时，初始化参数保持原样。可以在插件实例上保留 Recorder，当前调用的句柄应保存在局部变量中。

## 在当前操作下记录事件和耗时

```python
async def handle_tool_call(self, tool_name, args):
    with self.recorder.start_span("vector_search"):
        hits = await self.search(args)
    self.recorder.add_event("jiuwen.memory.recall", {"count": len(hits)})
    kept = self.filter(hits)
    self.recorder.add_event("jiuwen.memory.filtered", {"count": len(kept)})
    return self.format_result(kept)
```

`start_span(name, attributes=None)` 返回 `SpanHandle`，创建时开始计时。进入 `with` 后子 span 成为当前操作。退出时结束子 span 并恢复上一层。上例中召回和过滤事件均写入原工具 span。异常或取消继续向调用方传播。

## 手动结束

```python
handle = self.recorder.start_span("vector_search")
try:
    hits = await self.search(args)
    handle.add_event("jiuwen.memory.recall", {"count": len(hits)})
finally:
    handle.end()
```

手动方式不会切换当前操作。此时 `handle.add_event(name, attributes=None)` 指定子 span，`recorder.add_event(name, attributes=None)` 仍指向上层。使用 `handle.end(attributes=None)` 可以补充最终属性并结束计时。重复结束和向已结束的句柄追加事件均无效。

使用固定的操作名和事件名。只上报允许采集的计数、耗时、状态等结构化字段。插件应在取得业务回执后再记录写入结果。后台任务归属由框架管理，线程池工作建议回到原任务后再上报。宿主未注入采集器时，空句柄保持这两种写法均可运行。
