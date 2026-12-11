# openjiuwen.core.foundation.llm

`openjiuwen.core.foundation.llm` 是 openJiuwen 中统一的**大模型调用与管理模块**，负责：

- 提供 `Model` 统一调用入口，根据 `client_provider` 选择协议实现（OpenAI 兼容或 Anthropic），`api_mode="responses"` 时使用 OpenAI Responses API；
- 定义 `BaseModelClient` 抽象基类及 `OpenAIModelClient`、`ResponsesModelClient`、`AnthropicModelClient` 实现；旧厂商名是别名，见[LLM 协议收敛](../../../基础功能/LLM协议收敛.md)；
- 提供独立的轻量 `JevSystemOneClient`，用于 System One 类型化评估；
- 提供模型请求/客户端配置（`ModelRequestConfig`、`ModelClientConfig`）及消息、流式块、工具调用等 Schema；
- 提供输出解析器抽象（`BaseOutputParser`）及 `JsonOutputParser`实现。

---

## Jev System One 类型化评估

`JevSystemOneClient` 直接调用 `POST /v1/systemone`。System One 接收共享的 `state`，以及 `NoulQuestion`、`ChoiceQuestion` 或 `ScoreQuestion` 类型化问题，并返回对应的类型化答案。由于它不是“消息输入、AssistantMessage 输出”的聊天协议，因此客户端直接实例化，不通过 `Model`、`ModelClientConfig` 或模型客户端注册表选择。

```python
import os

from openjiuwen.core.foundation.llm.system_one import JevSystemOneClient, NoulQuestion


async def evaluate_request():
    async with JevSystemOneClient(api_key=os.environ["TYPESAFE_API_KEY"]) as client:
        response = await client.system_one(
            state="I was charged twice. Please help.",
            questions={
                "needs_refund": NoulQuestion(
                    instructions="Is the customer asking for a refund?",
                )
            },
        )
        return response.answers["needs_refund"]
```

默认端点为 TypeSafe（`https://api.typesafe.ai`），默认模型别名为 `jev-latest`。如需使用 OpenRouter 的 TypeSafe 兼容路由，设置 `api_base="https://openrouter.ai/api"`、`model_name="typesafe/jev-1.13"` 并提供 OpenRouter API key。客户端会对官方文档要求的 `429` 和 `529` 响应进行退避重试。

`endpoint_path` 默认 `/v1/systemone`，直接追加到 `api_base`，不隐式改写地址前缀。同一类型化客户端也支持 OpenRouter Decisions：设置 `api_base="https://openrouter.ai/api/alpha"`、`endpoint_path="/decisions"`。如果已有 TypeSafe base 以 `/v1` 结尾，设置 `endpoint_path="/systemone"`。该参数只能是绝对路径，不能包含源站、查询参数或片段。

响应采用严格类型解析，布尔值或字符串概率会被拒绝，不会先转换成数字。候选集合、概率分布和置信度阈值仍由调用方校验。使用共享任务 deadline 的应用可设置 `max_retries=0`，在 `system_one` 外统一实施有限重试和总预算，避免嵌套重试。注入的 HTTP 客户端始终由调用方负责关闭。

---

## class openjiuwen.core.foundation.llm.model.Model

```
class openjiuwen.core.foundation.llm.model.Model(model_client_config: ModelClientConfig, model_config: ModelRequestConfig = None)
```

统一的 LLM 调用入口：根据 `model_client_config.client_provider` 从注册表选择 ModelClient 实现并创建实例，将 `invoke`、`stream` 委托给该 ModelClient。

**参数**：

* **model_client_config**(ModelClientConfig)：客户端配置（api_key、api_base、client_provider、client_id 等）。若为 `None`，抛出 `JiuWenBaseException`。
* **model_config**(ModelRequestConfig，可选)：模型请求参数（model_name、temperature、top_p、max_tokens、stop 等）。默认值：`None`。

### async invoke(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, model: str = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, **kwargs) -> AssistantMessage

异步调用 LLM，返回完整助手消息。

**参数**：

* **messages**(Union[str, List[BaseMessage], List[dict]])：输入内容；可为单字符串、BaseMessage 列表或已序列化的 dict 列表。
* **tools**(Union[List[ToolInfo], List[dict], None]，可选)：工具列表。默认值：`None`。
* **temperature**(float，可选)：采样温度，控制模型输出的随机性。取值范围为[0, 1]。默认值：`None`，使用 model_config 中的值。
* **top_p**(float，可选)：top_p 采样参数。取值范围为[0, 1]。默认值：`None`。
* **max_tokens**(int，可选)：最大生成 token 数。默认值：`None`。
* **stop**(str，可选)：停止序列。默认值：`None`。
* **model**(str，可选)：模型名，优先于 model_config 中的 model_name。默认值：`None`。
* **output_parser**(BaseOutputParser，可选)：输出解析器，用于解析模型返回的内容。默认值：`None`。
* **timeout**(float，可选)：请求超时，单位：秒。默认值：`None`。
* **kwargs**：可变参数，透传给 ModelClient。

**返回**：

**AssistantMessage**，助手回复消息，包含 content、tool_calls、usage_metadata 等字段信息。

**异常**：

* **BaseError**：异常，当配置错误或模型调用失败时抛出。

**样例**：

```python
>>> import os
>>> import asyncio
>>> from openjiuwen.core.foundation.llm import (
>>>     Model,
>>>     ModelRequestConfig,
>>>     ModelClientConfig,
>>>     UserMessage,
>>>     AssistantMessage,
>>> )
>>> 
>>> async def demo_invoke():
>>>     # 1. 构造配置与 Model
>>>     model_config = ModelRequestConfig(
>>>         model_name="your_model_name",
>>>         temperature=0.7,
>>>         max_tokens=1024,
>>>     )
>>>     client_config = ModelClientConfig(
>>>         client_id="my_llm",
>>>         client_provider="OpenAI",
>>>         api_key=os.getenv("OPENAI_API_KEY", "your_api_key"),
>>>         api_base=os.getenv("OPENAI_API_BASE", "your_api_base"),
>>>     )
>>>     model = Model(model_client_config=client_config, model_config=model_config)
>>> 
>>>     # 2. 字符串输入调用
>>>     response: AssistantMessage = await model.invoke("你好，请用一句话介绍你自己。")
>>>     print(response.content)
>>> 
>>> asyncio.run(demo_invoke())
你好！我是一个AI助手，可以帮助你解答问题和完成各种任务。
```

### async stream(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, model: str = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, stream_events: bool = False, **kwargs) -> AsyncIterator[AssistantMessageChunk]

异步流式调用 LLM，逐块返回助手消息。

**参数**：

* **messages**(Union[str, List[BaseMessage], List[dict]])：输入内容；可为单字符串、BaseMessage 列表或已序列化的 dict 列表。
* **tools**(Union[List[ToolInfo], List[dict], None]，可选)：工具列表。默认值：`None`。
* **temperature**(float，可选)：采样温度，控制模型输出的随机性。取值范围为[0, 1]。默认值：`None`，使用 model_config 中的值。
* **top_p**(float，可选)：top_p 采样参数。取值范围为[0, 1]。默认值：`None`。
* **max_tokens**(int，可选)：最大生成 token 数。默认值：`None`。
* **stop**(str，可选)：停止序列。默认值：`None`。
* **model**(str，可选)：模型名，优先于 model_config 中的 model_name。默认值：`None`。
* **output_parser**(BaseOutputParser，可选)：输出解析器，用于解析模型返回的内容。默认值：`None`。
* **timeout**(float，可选)：请求超时，单位：秒。默认值：`None`。
* **stream_events**(bool，可选)：为 `True` 时，块还会携带类型化更新（`ModelStreamEvent`），并会出现只含更新的块（`carries_only_stream_events()`）：统计输出或为其计时时须跳过这类块。仅 OpenAI Responses API 模式支持；对其他客户端，`Model.stream` 会丢弃该参数，并为每个模型记录一条警告。默认值：`False`。
* **kwargs**：可变参数，透传给 ModelClient。

**返回**：

**AsyncIterator[AssistantMessageChunk]**，异步迭代器，每次 yield 一个 `AssistantMessageChunk`。

**异常**：

* **BaseError**：异常，当配置错误或模型调用失败时抛出。

**样例**：

```python
```python
>>> import os
>>> import asyncio
>>> from openjiuwen.core.foundation.llm import (
>>>     Model,
>>>     ModelRequestConfig,
>>>     ModelClientConfig,
>>>     UserMessage,
>>>     AssistantMessage,
>>> )
>>> 
>>> async def demo_stream():
>>>     # 1. 构造配置与 Model
>>>     model_config = ModelRequestConfig(
>>>         model_name="your_model_name",
>>>         temperature=0.7,
>>>         max_tokens=1024,
>>>     )
>>>     client_config = ModelClientConfig(
>>>         client_id="my_llm",
>>>         client_provider="OpenAI",
>>>         api_key=os.getenv("OPENAI_API_KEY", "your_api_key"),
>>>         api_base=os.getenv("OPENAI_API_BASE", "your_api_base"),
>>>     )
>>>     model = Model(model_client_config=client_config, model_config=model_config)
>>> 
>>>     # 2. 字符串输入调用
>>>     response: AssistantMessage = await model.stream("你好")
>>>     print(response.content)
>>> 
>>> asyncio.run(demo_stream())
你好
！有什么
我可以帮你的
吗？```
```

### async generate_image(...) -> ImageGenerationResponse

生成图像（文本生图或图生图）。**注意**：仅在 `client_provider="DashScope"` 或 `endpoint_profile="dashscope"` 时可用，由 `OpenAIModelClient` 实现（`api_mode="responses"` 时由 `ResponsesModelClient` 实现）。

### async generate_speech(...) -> AudioGenerationResponse

生成语音（文本转语音）。**注意**：仅在 DashScope 别名 / `endpoint_profile="dashscope"` 时可用。

### async generate_video(...) -> VideoGenerationResponse

生成视频（文本生视频或图生视频）。**注意**：仅在 DashScope 别名 / `endpoint_profile="dashscope"` 时可用。

---

## class openjiuwen.core.foundation.llm.model_clients.base_model_client.BaseModelClient

```
class openjiuwen.core.foundation.llm.model_clients.base_model_client.BaseModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

大模型客户端抽象基类，所有 ModelClient 实现需继承此类并实现 `invoke`、`stream` 等抽象方法；提供消息/工具转 dict、请求参数构建等辅助方法。开发者可基于此类扩展自定义的模型客户端。

**参数**：

* **model_config**(ModelRequestConfig)：模型请求参数（temperature、top_p、model_name 等）。
* **model_client_config**(ModelClientConfig)：客户端配置（api_key、api_base、timeout、verify_ssl、ssl_cert 等）。

### abstractmethod async invoke(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, model: str = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, **kwargs) -> AssistantMessage

异步调用 LLM，返回单条完整助手消息。子类必须实现此方法。

**参数**：

* **messages**(Union[str, List[BaseMessage], List[dict]])：输入内容；可为单字符串、BaseMessage 列表或已序列化的 dict 列表。
* **tools**(Union[List[ToolInfo], List[dict], None]，可选)：工具列表。默认值：`None`。
* **temperature**(float，可选)：采样温度，控制模型输出的随机性。取值范围为[0, 1]。默认值：`None`，使用 model_config 中的值。
* **top_p**(float，可选)：top_p 采样参数。取值范围为[0, 1]。默认值：`None`。
* **max_tokens**(int，可选)：最大生成 token 数。默认值：`None`。
* **stop**(str，可选)：停止序列。默认值：`None`。
* **model**(str，可选)：模型名，优先于 model_config 中的 model_name。默认值：`None`。
* **output_parser**(BaseOutputParser，可选)：输出解析器，用于解析模型返回的内容。默认值：`None`。
* **timeout**(float，可选)：请求超时，单位：秒。默认值：`None`。
* **kwargs**：可变参数，透传给 ModelClient。

**返回**：

**AssistantMessage**，模型响应消息。

### abstractmethod async stream(messages: Union[str, List[BaseMessage], List[dict]], *, tools: Union[List[ToolInfo], List[dict], None] = None, temperature: Optional[float] = None, top_p: Optional[float] = None, model: str = None, max_tokens: Optional[int] = None, stop: Union[Optional[str], None] = None, output_parser: Optional[BaseOutputParser] = None, timeout: float = None, **kwargs) -> AsyncIterator[AssistantMessageChunk]

异步流式调用 LLM，逐块返回助手消息。子类必须实现此方法。

**参数**：

* **messages**(Union[str, List[BaseMessage], List[dict]])：输入内容；可为单字符串、BaseMessage 列表或已序列化的 dict 列表。
* **tools**(Union[List[ToolInfo], List[dict], None]，可选)：工具列表。默认值：`None`。
* **temperature**(float，可选)：采样温度，控制模型输出的随机性。取值范围为[0, 1]。默认值：`None`，使用 model_config 中的值。
* **top_p**(float，可选)：top_p 采样参数。取值范围为[0, 1]。默认值：`None`。
* **max_tokens**(int，可选)：最大生成 token 数。默认值：`None`。
* **stop**(str，可选)：停止序列。默认值：`None`。
* **model**(str，可选)：模型名，优先于 model_config 中的 model_name。默认值：`None`。
* **output_parser**(BaseOutputParser，可选)：输出解析器，用于解析模型返回的内容。默认值：`None`。
* **timeout**(float，可选)：请求超时，单位：秒。默认值：`None`。
* **kwargs**：可变参数，透传给 ModelClient。

**返回**：

**AsyncIterator[AssistantMessageChunk]**，流式响应块的异步迭代器。

---

## apply_reasoning_plan(params: dict, plan: ReasoningPlan, *, override: bool = False) -> None

下面两个函数返回的 `ReasoningPlan` 包含 SDK 参数、额外请求字段和警告。`apply_reasoning_plan` 直接更新 `params`，默认保留已有值。传入 `override=True` 可用计划中的值覆盖同名参数。

---

## build_anthropic_effort_plan(template: str, value: str, *, disabled: bool = False) -> ReasoningPlan

自定义 Anthropic Messages 接口调用此函数选择推理格式。请按接口要求选择模板，避免同时指定其他推理控制项。使用服务端默认值时跳过此调用。

* `anthropic` 使用 `thinking.type=adaptive`，`anthropic-deepseek` 使用 `thinking.type=enabled`。两者都把档位写入 `output_config.effort`，保留顶层或 `extra_body` 中的 `output_config.format`。
* `anthropic-zai` 使用 `thinking.type=enabled`，档位写入请求体顶层的 `reasoning_effort`。
* `anthropic-budget` 使用 `thinking.type=enabled`，将无前导零的十进制字符串转换为整数 `thinking.budget_tokens`。预算须在 1024 至 999999999 之间，且小于请求的 `max_tokens`。
* `anthropic-qwen` 仅用于关闭推理。传入 `value="false", disabled=True`，请求体顶层发送布尔值 `enable_thinking=false`。
* `anthropic-qwen-budget` 将一至九位无前导零的正整数字符串转换为顶层整数 `thinking_budget`。该模板不支持关闭，也不添加 `thinking` 字段。

`anthropic`、`anthropic-deepseek`、`anthropic-zai` 和 `anthropic-budget` 都用 `value="disabled", disabled=True` 关闭推理，只发送 `thinking.type=disabled`。其他档位值限 1–64 位 ASCII 字母、数字、点、连字符或下划线。无效模板或值触发 `MODEL_INVOKE_PARAM_ERROR`。

```python
from openjiuwen.core.foundation.llm import ModelRequestConfig, apply_reasoning_plan, build_anthropic_effort_plan

params = {"model": "my-model"}
apply_reasoning_plan(params, build_anthropic_effort_plan("anthropic", "high"))
config = ModelRequestConfig(**params)
```

---

## build_chat_effort_plan(template: str, value: str, *, disabled: bool = False) -> ReasoningPlan

自定义 Chat Completions 接口可显式选择推理参数格式。模板不改变请求地址，也不按模型名改写档位。使用服务端默认值时跳过此调用，显式设置时避免同时指定其他推理控制项。

* `openai`、`openrouter`、`string-thinking` 分别写入 `reasoning_effort`、`reasoning.effort`、`thinking`。关闭时传入服务端约定的值。
* `deepseek`、`zai`、`qwen`、`together` 同时传入开关和 `reasoning_effort`。设置 `disabled=True` 时只发送开关，前两者要求 `value="disabled"`，后两者要求 `value="false"`。
* `vllm` 仅用于关闭推理。传入 `value="false", disabled=True`，发送 `chat_template_kwargs.enable_thinking=false`，合并顶层和 `extra_body` 中的 `chat_template_kwargs`，保留其他选项。该开关优先于模型的自动推理配置 `reasoning`。
* `thinking-budget` 将一至九位无前导零的正整数字符串转换为 `thinking_budget` 数字，不支持关闭。
* 其他模板的值限 1–64 位 ASCII 字母、数字、点、连字符或下划线。无效输入触发 `MODEL_INVOKE_PARAM_ERROR`。

下面的示例发送 `{"thinking":{"type":"enabled"},"reasoning_effort":"high"}`。

```python
from openjiuwen.core.foundation.llm import ModelRequestConfig, apply_reasoning_plan, build_chat_effort_plan

params = {"model": "my-model"}
apply_reasoning_plan(params, build_chat_effort_plan("deepseek", "high"))
config = ModelRequestConfig(**params)
```

---

## class openjiuwen.core.foundation.llm.model_clients.openai_model_client.OpenAIModelClient

```
class openjiuwen.core.foundation.llm.model_clients.openai_model_client.OpenAIModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

继承 `BaseModelClient`，对接兼容OpenAI格式的API，使用 `ModelClientConfig` 的 api_key、api_base、timeout、verify_ssl、ssl_cert 等；实现 `invoke`、`stream`，支持 tool_calls、output_parser。

该客户端维护进程级的长连接 HTTP 客户端缓存，按 `api_key`、`api_base`、`verify_ssl`、`ssl_cert` 分桶（Responses 模式下每个事件循环各一个），调用之间复用连接。可通过 `connection_key` 计算连接标识，通过 `aclose` / `aclose_connections` 关闭缓存的客户端；其他事件循环中仍打开的 Responses 客户端会交给其所属事件循环关闭（不等待关闭完成），所属事件循环已关闭的客户端只会被丢弃。设置 `use_shared_llm_http_client=False` 时，每次调用新建客户端并在调用结束后关闭。

**参数**：

* **model_config**(ModelRequestConfig)：模型请求参数。
* **model_client_config**(ModelClientConfig)：客户端配置。

---

## class openjiuwen.core.foundation.llm.model_clients.responses_model_client.ResponsesModelClient

```
class openjiuwen.core.foundation.llm.model_clients.responses_model_client.ResponsesModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

继承 `BaseModelClient`，调用 OpenAI Responses API（`POST {api_base}/responses`）；实现 `invoke`、`stream`，支持 tool_calls、output_parser。当 `client_provider="OpenAI"`（或映射到它的 provider 名称）且 `api_mode="responses"` 时，`Model` 使用该客户端；Anthropic 与 IntelliRouter 客户端忽略该模式。直接构造时，`api_mode` 须未设置或为 `"responses"`。它与 `OpenAIModelClient` 共用 HTTP 客户端缓存，在 DashScope 别名下提供 `generate_image`、`generate_speech` 与 `generate_video`，不支持 KV Cache 亲和。`OpenAIAccountModelClient` 继承以下全部行为。

`api_mode="responses"` 的 `OpenAIModelClient` 已弃用：它将调用交给本类，且不应用自身的重写；Responses 模式的重写请放在 `ResponsesModelClient` 的子类中。

流在结束事件之前中断（被截断、连接断开或事件损坏）时，调用以 `MODEL_CALL_FAILED` 错误失败，其原因为 `ResponsesStreamInterruptedError`。

使用 `Model.stream(..., stream_events=True)` 时，块还会携带类型化更新，见 `ModelStreamEvent`。

每次回复都会在 `metadata["responses_items"]` 中保存模型返回的输出项（`invoke` 返回的消息上，以及 `stream` 的结束块上）。Chat Completions 请求与模型日志不包含该值。

之后的请求会把每条较早回复的推理发回，放在它所引出的工具调用或文本之前。密封副本（`encrypted_content`）只发给生成它的模型；其他情况下以端点接受的形式发送可读文本，未知是否接收推理的服务端不会收到任何内容。发往 OpenAI、ChatGPT 登录或 OpenRouter 的推理请求还会请求可读摘要与密封副本，调用方自行设置的 `reasoning.summary` 保持不变。provider 拒绝客户端添加的摘要，或拒绝某个密封副本（例如在另一个账号下保存的副本）时，请求会去掉它（密封副本改为可读文本）再发送一次，此后客户端对该模型记住这一点。token 计数会计入发回的推理。设置 `extensions.responses.reasoning_replay: "off"` 会停止发回推理及上述请求。

为 Chat Completions 编写的设置会被转换：

* **思考开关**（`thinking`、`enable_thinking`、`reasoning_effort` 等）转换为 `reasoning`。调用优先于模型配置；在两者内部，`reasoning` 字典优先于开关，开关优先于 `ReasoningConfig`。
* **`max_completion_tokens`** 在未设置 `max_tokens` 时作为输出上限。
* **其他 Chat 字段**（`seed`、`logit_bias`、`presence_penalty`、`logprobs` 等）按原样发送。provider 拒绝其中某个字段时，请求会去掉它再发送一次，此后对该模型不再发送它。
* **从不发送**：`n` 与思考预算（`thinking_budget`、`thinking.budget_tokens` 等）。

类型不是 `function` 的工具（`web_search`、`mcp` 等）按原样发出；是否可用取决于 provider。

在 OpenAI 自己的 API、ChatGPT 登录与 Kimi 上，任务中途新增的函数工具放入 `additional_tools` 输入项，而不是顶层 `tools` 列表，因此提示已缓存的开头保持不变。每次回复的 `responses_items` 会记录工具的发送方式（`tool_layout`）。移除或修改工具、新增其他类型的工具，或历史与记录不再相符时，完整列表重新放在顶层发送。被拒绝的输入项与上文被拒绝的 Chat 字段一样重试，只是把这些工具放在顶层。设置 `extensions.responses.announce_tools: "off"` 可关闭此行为。

工具图片（见工具 API 文档“工具结果中的图片”）在接受它的端点（OpenAI、ChatGPT 登录、OpenRouter、DeepSeek、Kimi、Qwen 与 MiniMax）上放入对应调用的 `function_call_output`，在其他端点上放在工具结果之后的用户消息中。每张图片发送前先按 provider 的限制调整（OpenAI 与 ChatGPT 登录还缩小到最长边 1750 像素）：缩小、转为 PNG，无法发送时替换为一条简短说明。provider 拒绝把图片放在工具结果中时，请求会把图片放在用户消息中再发送一次，此后客户端对该模型记住这一点。`extensions.responses.tool_image_placement`（默认 `"auto"`，或 `"inside"`、`"separate"`）按模型设置放置方式。

工具返回的文件与视频（见工具 API 文档“工具结果中的文件、音频与视频”）在 provider 文档说明支持的地方放入对应调用的 `function_call_output`：OpenAI 与 ChatGPT 登录上为 OpenAI 所列的文件类型，OpenRouter 上为 PDF，MiniMax 上为视频。用户消息中，文件在 OpenAI、ChatGPT 登录、OpenRouter 与 GLM 上发送，音频在 OpenRouter、`qwen3.8-omni-flash` 与 `gpt-6.3-astra` 上发送，视频在 OpenRouter、MiniMax 与 `qwen3.8-omni-flash`（只接收视频链接）上发送。工具返回的音频（以及其他端点上的视频）按同样方式，放入紧跟工具结果之后的一条用户消息。在其他地方，以及文件无法读取、为空或超过 provider 的限制时，模型改为得到文件的文本或一条简短说明。若 provider 在请求打开时即拒绝工具返回的音频或视频（OpenRouter 对不接收它们的模型，OpenAI 以 `audio_too_large`），请求会把这些片段改为说明再发送一次，此后客户端记住这一点。ChatGPT 登录在响应流中报告 `audio_too_large`，因此在该登录上错误会直接抛出。Kimi 只接收 base64 图片，以链接给出的图片替换为一条说明。

`init_model(api_mode=...)` 与 `ReActAgentConfig.configure_model_client(api_mode=...)` 用于选择模式；未设置时为 Chat Completions。Responses 模式下，GLM 的 Chat Completions 地址（`open.bigmodel.cn` 或 `api.z.ai` 上的 `.../paas/v4`）在构造客户端时即被拒绝，错误信息会给出 GLM 的 Responses 地址。`/responses` 返回 404 或 405 时，错误信息会提示检查 `api_base`。

**参数**：

* **model_config**(ModelRequestConfig)：模型请求参数。
* **model_client_config**(ModelClientConfig)：客户端配置。

---

## SiliconFlowModelClient（已删除）

请使用 `Model` + `client_provider="SiliconFlow"`。实现为 `OpenAIModelClient` 别名映射。

---

## class openjiuwen.core.foundation.llm.model_clients.openai_account_model_client.OpenAIAccountModelClient

```
class openjiuwen.core.foundation.llm.model_clients.openai_account_model_client.OpenAIAccountModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

继承 `ResponsesModelClient`，对接 OpenAI 账户后端（`chatgpt.com/backend-api/codex`）。该 provider 不要求在 `ModelClientConfig` 中配置 `api_key`，而是在请求时通过 `OpenAIAccountAuthManager` 从本地 OAuth 凭据存储中解析访问令牌，并在令牌过期时自动刷新；实现 `invoke`、`stream`，支持 tool_calls、output_parser。

该客户端维护进程级 httpx 长连接客户端缓存，每个基础地址、`verify_ssl`、`ssl_cert`、令牌存储（`auth_path`）和事件循环各一个，因此位于不同令牌存储中的账户不会共用客户端。这些客户端不保存 Cookie，因此同一令牌存储改为登录其他账户后，不会发送前一账户的 Cookie。`connection_key`、`aclose`、`aclose_connections` 与 `use_shared_llm_http_client` 的用法与 `OpenAIModelClient` 相同。对于未配置 auth manager 的配置，`aclose_connections` 还会关闭默认令牌存储解析到其他文件时创建的客户端（例如 `OPENJIUWEN_AUTH_FILE` 或 `OPENJIUWEN_HOME` 变更之前创建的客户端，或相对路径在其他工作目录下解析时创建的客户端）。

**参数**：

* **model_config**(ModelRequestConfig)：模型请求参数。
* **model_client_config**(ModelClientConfig)：客户端配置，`client_provider` 需为 `"OpenAIAccount"`，`api_key` 可省略。

---

## DashScopeModelClient（已删除）

请使用 `Model` + `client_provider="DashScope"`。多模态接口由 `OpenAIModelClient`（`api_mode="responses"` 时由 `ResponsesModelClient`）在 DashScope 别名下提供。

---
## class openjiuwen.core.foundation.llm.schema.config.ProviderType

定义了支持的模型服务商类型。

* **OpenAI**：表示 OpenAI 服务商。
* **OpenAIAccount**：表示使用 OpenAI 账户 OAuth 凭据接入的服务商，无需 `api_key`。
* **SiliconFlow**：表示 SiliconFlow 服务商。

---

## class openjiuwen.core.foundation.llm.schema.config.ModelClientConfig

客户端配置数据类。

* **client_id**(str)：客户端唯一标识，用于在 Runner 中注册。默认值：由 `uuid.uuid4()` 自动生成。
* **client_provider**(Union[ProviderType, str])：服务商标识。枚举值：`OpenAI`、`OpenAIAccount`、`SiliconFlow`。
* **api_key**(str)：API 密钥。当 `client_provider` 为 `OpenAIAccount` 时可省略（默认值：`""`），其余内置 provider 均为必填。
* **api_base**(str)：API 基础 URL。对所有内置 provider（含 `OpenAIAccount`）均为必填，不会自动填充默认值。
* **timeout**(float)：请求超时，单位：秒。取值范围大于 0。默认值：`60.0`。
* **max_retries**(int)：最大重试次数。默认值：`3`。
* **verify_ssl**(bool)：是否验证 SSL 证书。默认值：`True`。
* **ssl_cert**(str，可选)：`SAFE_CERT_DIR` 内的额外 PEM CA 证书束。省略时，证书校验使用系统信任库。

---

## class openjiuwen.core.foundation.llm.schema.config.ModelRequestConfig

单次请求的模型参数配置数据类。

* **model_name**(str)：模型名称（别名 `model`）。默认值：`""`。
* **temperature**(float)：温度参数，控制输出的随机性。取值范围为[0, 1]。默认值：`0.95`。
* **top_p**(float)：top_p 采样参数。取值范围为[0, 1]。默认值：`0.95`。
* **max_tokens**(int，可选)：最大生成 token 数。默认值：`None`。
* **stop**(str，可选)：停止序列。默认值：`None`。

---

## class openjiuwen.core.foundation.llm.schema.message.BaseMessage

消息基类。

* **role**(str)：消息角色。
* **content**(Union[str, List[Union[str, dict]]])：消息内容。默认值：`""`。
* **name**(str，可选)：消息发送者名称。默认值：`None`。

---

## class openjiuwen.core.foundation.llm.schema.message.UserMessage

用户消息，继承自 `BaseMessage`。

* **role**(str)：固定为 `"user"`。

---

## class openjiuwen.core.foundation.llm.schema.message.SystemMessage

系统消息，继承自 `BaseMessage`。

* **role**(str)：固定为 `"system"`。

---

## class openjiuwen.core.foundation.llm.schema.message.AssistantMessage

助手消息，继承自 `BaseMessage`。

* **role**(str)：固定为 `"assistant"`。
* **tool_calls**(List[ToolCall]，可选)：工具调用列表。默认值：`None`。
* **usage_metadata**(UsageMetadata，可选)：用量元数据。默认值：`None`。
* **finish_reason**(str)：完成原因，可为 `"stop"` 或 `"tool_calls"`。默认值：`"null"`。
* **parser_content**(Any，可选)：经解析器处理后的内容。默认值：`None`。
* **reasoning_content**(str，可选)：推理内容（部分模型支持）。默认值：`None`。

---

## class openjiuwen.core.foundation.llm.schema.message.ToolMessage

工具消息，继承自 `BaseMessage`。

* **role**(str)：固定为 `"tool"`。
* **tool_call_id**(str)：对应的工具调用 ID。

---

## class openjiuwen.core.foundation.llm.schema.message.UsageMetadata

元数据。

* **code**(int)：响应状态码。默认值：`0`。
* **err_msg**(str)：错误消息。默认值：`""`。
* **prompt**(str)：提示词。默认值：`""`。
* **task_id**(str)：任务 ID。默认值：`""`。
* **model_name**(str)：模型名称。默认值：`""`。
* **total_latency**(float)：总延迟时间。默认值：`0.0`。
* **first_token_time**(str)：首 token 时间。默认值：`""`。
* **request_start_time**(str)：请求开始时间。默认值：`""`。
* **input_tokens**(int)：输入 token 数。默认值：`0`。
* **output_tokens**(int)：输出 token 数。默认值：`0`。
* **total_tokens**(int)：总 token 数。默认值：`0`。
* **cache_tokens**(int)：缓存 token 数。默认值：`0`。

---

## class openjiuwen.core.foundation.llm.schema.message_chunk.BaseMessageChunk

消息块基类，继承自 `BaseMessage`，支持合并内容操作（字符串或列表拼接）。

---

## class openjiuwen.core.foundation.llm.schema.message_chunk.AssistantMessageChunk

助手消息的流式块，继承自 `AssistantMessage` 和 `BaseMessageChunk`。支持与另一 `AssistantMessageChunk` 合并（content、tool_calls 按 id 合并片段，usage_metadata、finish_reason 等取后者或合并）。

`stream_events`（tuple[ModelStreamEvent, ...]）保存调用方通过 `Model.stream(stream_events=True)` 请求的类型化更新。它不出现在 `model_dump()` 与 `repr` 中，两个块相加时会被丢弃。`carries_only_stream_events()` 在块只含更新、不含其他内容时返回 `True`。

---

## class openjiuwen.core.foundation.llm.schema.stream_event.ModelStreamEvent

类型化的流式更新（不可变，但 `provider_event` 更新不可哈希）。使用 `Model.stream(..., stream_events=True)` 时，provider 事件的更新附在该事件对应的块上，位于 `AssistantMessageChunk.stream_events` 中；不产生文本、推理或工具调用的事件对应一个只含更新的块。流式超时计时不把这类块算作输出，轨迹也会跳过它们。块的其他字段与不开启该选项时相同。

更新携带 provider 原样返回的输出：修改块文本的 `LLM_STREAM_OUTPUT` 变换必须同时修改或丢弃该块的增量；基于 `model_dump()` 构建新块的变换必须把 `stream_events` 复制过去。

* **kind**(ModelStreamEventKind)：发生了什么，见下文。
* **response_id**、**model**(str，可选)：响应的 id 与模型。
* **item_id**、**item_type**、**output_index**(可选)：条目更新所属的输出项。函数调用还带有 **call_id**、**name** 与 **tool_call_index**（即其块中 `ToolCall.index` 的值）。
* **delta**(str)：增量添加的文本；**refusal**(bool) 标记拒答文本。
* **part**(`text` 或 `summary`)、**part_index**(int，可选)：推理增量来自哪一部分。
* **status**、**reason**、**message**(str，可选)：输出项或响应的状态、未完成或失败的原因，以及错误消息。
* **open_item_ids**(tuple[str, ...])：流失败时已开始但尚未结束的输出项。
* **event_type**、**data**：用于 `provider_event`，即事件类型及收到的原始事件。

`ModelStreamEventKind` 的取值按出现顺序为：

* `response_started`，一次。
* 每个输出项：
  * `item_started`。
  * 其 `reasoning_delta`、`text_delta` 或 `arguments_delta` 更新。仅在输出项结束时、或仅在结束事件的输出列表中才到达的文本、推理与参数，会作为一个增量发出，因此拼接各增量即得到合并后的块所含内容。
  * `item_done`，携带输出项的状态，不携带其内容。
* 最后是一个结束更新：
  * `response_done`，位于 `response.completed` 或 `response.incomplete` 对应的块上。
  * `response_failed`（`response.failed`、`error` 或 `response.cancelled`）或 `stream_interrupted`（带有 `ResponsesStreamInterruptedError` 的 `reason`）：先上报错误（`LLM_CALL_ERROR` 回调与错误日志），再单独用一个块发出该更新，然后抛出错误；在该更新处停止读取的调用方不会收到异常。

`Model.stream` 超时或调用方提前停止读取时，流结束时没有结束更新。`provider_event` 按流中的顺序携带解析器不读取的事件，例如 `response.metadata` 与托管工具事件；`content_part.*`、`reasoning_summary_part.*` 以及文本、推理与参数的 `.done` 事件不产生更新。

---

## class openjiuwen.core.foundation.llm.schema.tool_call.ToolCall

单次工具调用数据类。

* **id**(str，可选)：工具调用 ID。
* **type**(str)：工具调用类型。
* **name**(str)：工具名称。
* **arguments**(str)：工具参数（JSON 字符串）。
* **index**(int，可选)：工具调用索引，用于区分多次工具调用。默认值：`None`。
* **response_item_id**(str，可选)：部分协议中用于区分响应条目 ID 与工具调用 ID 的厂商响应条目 ID。默认值：`None`。

---

## class openjiuwen.core.foundation.llm.schema.generation_response.GenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.GenerationResponse()
```

生成响应基类，所有生成类响应（图像、语音、视频）的父类。

**字段**：

* **model**(str，可选)：使用的模型名称。默认值：`None`。

---

## class openjiuwen.core.foundation.llm.schema.generation_response.ImageGenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.ImageGenerationResponse()
```

图像生成响应类，继承自`GenerationResponse`。用于返回图像生成API的结果。

**字段**：

* **images**(List[str])：生成的图片URL列表。默认值：`None`。
* **images_base64**(List[str])：Base64编码的图片列表。默认值：`None`。
* **created**(int，可选)：创建时间戳。默认值：`None`。

**配置**：

* **model_config**：`ConfigDict(arbitrary_types_allowed=True)`，允许使用任意类型（如bytes等非标准类型）。

**样例**：

```python
>>> from openjiuwen.core.foundation.llm.schema.generation_response import ImageGenerationResponse
>>>
>>> response = ImageGenerationResponse(
>>>     model="qwen-image-max",
>>>     images=["https://example.com/image1.jpg"],
>>>     created=1704038400
>>> )
>>> print(response.model)
qwen-image-max
>>> print(response.images[0])
https://example.com/image1.jpg
```

---

## class openjiuwen.core.foundation.llm.schema.generation_response.AudioGenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.AudioGenerationResponse()
```

音频/语音生成响应类，继承自`GenerationResponse`。用于返回语音合成API的结果。

**字段**：

* **audio_url**(str，可选)：生成的音频URL。默认值：`None`。
* **audio_data**(bytes，可选)：音频二进制数据。默认值：`None`。
* **duration**(float，可选)：音频时长（秒）。默认值：`None`。
* **format**(str，可选)：音频格式（如`"mp3"`、`"wav"`等）。默认值：`"mp3"`。

**配置**：

* **model_config**：`ConfigDict(arbitrary_types_allowed=True)`，允许使用任意类型（如bytes等非标准类型）。

**样例**：

```python
>>> from openjiuwen.core.foundation.llm.schema.generation_response import AudioGenerationResponse
>>>
>>> response = AudioGenerationResponse(
>>>     model="qwen3-tts-flash",
>>>     audio_url="https://example.com/audio1.mp3",
>>>     duration=3.5,
>>>     format="mp3"
>>> )
>>> print(response.duration)
3.5
>>> print(response.format)
mp3
```

---

## class openjiuwen.core.foundation.llm.schema.generation_response.VideoGenerationResponse

```
class openjiuwen.core.foundation.llm.schema.generation_response.VideoGenerationResponse()
```

视频生成响应类，继承自`GenerationResponse`。用于返回视频生成API的结果。

**字段**：

* **video_url**(str，可选)：生成的视频URL。默认值：`None`。
* **video_data**(bytes，可选)：视频二进制数据。默认值：`None`。
* **duration**(float，可选)：视频时长（秒）。默认值：`None`。
* **resolution**(str，可选)：视频分辨率（如`"1920x1080"`）。默认值：`None`。
* **format**(str，可选)：视频格式（如`"mp4"`、`"avi"`等）。默认值：`"mp4"`。

**配置**：

* **model_config**：`ConfigDict(arbitrary_types_allowed=True)`，允许使用任意类型（如bytes等非标准类型）。

**样例**：

```python
>>> from openjiuwen.core.foundation.llm.schema.generation_response import VideoGenerationResponse
>>>
>>> response = VideoGenerationResponse(
>>>     model="wan2.6-t2v",
>>>     video_url="https://example.com/video1.mp4",
>>>     duration=5.0,
>>>     resolution="1280*720",
>>>     format="mp4"
>>> )
>>> print(response.duration)
5.0
>>> print(response.resolution)
1280*720
```

---

## class openjiuwen.core.foundation.llm.model_clients.anthropic_model_client.AnthropicModelClient

```
class openjiuwen.core.foundation.llm.model_clients.anthropic_model_client.AnthropicModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig)
```

继承 `BaseModelClient`，对接 Anthropic Messages API（Claude 系列模型）。实现 `invoke`、`stream`，支持 tool_calls、output_parser 与提示词缓存（`cache_control`）。

该客户端维护进程级 `AsyncAnthropic` 客户端缓存池，按 `api_key`、`api_base`、`verify_ssl`、`ssl_cert` 分桶复用 httpx 长连接；可通过 `connection_key` 计算连接标识，通过 `aclose` / `aclose_connections` 关闭连接池。`_normalize_base_url` 会自动剥离 `api_base` 末尾的 `/v1`，避免与 SDK 自动追加的 `/v1/messages` 重复拼接。

**参数**：

* **model_config**(ModelRequestConfig)：模型请求参数。
* **model_client_config**(ModelClientConfig)：客户端配置，`client_provider` 需为 `"Anthropic"`。

---

## 已删除的厂商客户端

`DeepSeekModelClient`、`AscendAffinityModelClient`、`InferenceAffinityModelClient`、`OpenRouterModelClient` 已删除。请使用 `Model` + 对应 `client_provider` 字符串。

---
## class openjiuwen.core.foundation.llm.model_clients.intelli_router_model_client.IntelliRouterModelClient

```
class openjiuwen.core.foundation.llm.model_clients.intelli_router_model_client.IntelliRouterModelClient(model_config: ModelRequestConfig, model_client_config: ModelClientConfig, router: Optional[ReliableRouter] = None)
```

继承 `BaseModelClient`，封装 `intelli_router.ReliableRouter`，提供 API 池化、智能路由、自动重试、流式输出与多模态生成（图像/语音/视频）。实现 `invoke`、`stream`；`generate_image` / `generate_speech` / `generate_video` 会解析 provider 并委托 DashScope 执行。

**参数**：

* **model_config**(ModelRequestConfig)：模型请求参数。
* **model_client_config**(ModelClientConfig)：客户端配置，`client_provider` 需为 `"intelli_router"`。路由相关参数从 `__pydantic_extra__` 提取（见下 `IntelliRouterClientConfig`）。
* **router**(ReliableRouter，可选)：外部传入已构造的 `ReliableRouter` 实例；未传时按配置自动从模块级缓存获取或创建。

> **依赖**：需安装 `intelli-router` 包，否则构造时抛出 `ModelError`（`MODEL_SERVICE_CONFIG_ERROR`）。

---

## class openjiuwen.core.foundation.llm.model_clients.intelli_router_model_client.IntelliRouterClientConfig

```
class IntelliRouterClientConfig(deployments: list[dict] = [], strategy: str = "simple-shuffle", num_retries: int = 3, timeout: float = 30.0, strategy_kwargs: dict = {}, enable_health_check: bool = False, health_check_interval: float = 300.0, verify_ssl: bool = True, enable_observability: bool = False, web_dashboard_port: int = 0)
```

从 `ModelClientConfig` 抽取的 IntelliRouter 类型化配置（`@dataclass`）。通过 `from_model_client_config(config)` 类方法从 `ModelClientConfig.__pydantic_extra__` 读取以下字段：

* `intelli_router_deployments`：部署列表，每个部署含 `id`、`model_name`、`api_key`、`api_base`、`provider`、`tpm`、`rpm` 等。
* `intelli_router_strategy`(默认 `"simple-shuffle"`)、`intelli_router_strategy_kwargs`：路由策略及其参数。
* `intelli_router_num_retries`(默认 `3`)、`intelli_router_timeout`(默认 `30.0`)：重试次数与超时。
* `intelli_router_enable_health_check`(默认 `False`)、`intelli_router_health_check_interval`(默认 `300.0`)：健康检查开关与间隔。
* `intelli_router_enable_observability`(默认 `False`)、`intelli_router_web_dashboard_port`(默认 `0`)：可观测性与 Web 仪表盘端口。

---

## class openjiuwen.core.foundation.llm.output_parsers.output_parser.BaseOutputParser

输出解析器抽象基类。开发者可基于此类实现自定义输出解析器。

### abstractmethod async parse(inputs) -> Any

异步解析 LLM 输出。

**参数**：

* **inputs**：AssistantMessage 或其 content 字符串。

**返回**：

解析后的结果。

### abstractmethod async stream_parse(streaming_inputs: AsyncIterator) -> AsyncIterator[Any]

异步流式解析 LLM 输出。

**参数**：

* **streaming_inputs**(AsyncIterator)：AsyncIterator[AssistantMessageChunk] 流式输入。

**返回**：

**AsyncIterator[Any]**，解析结果片段的异步迭代器。

---

## class openjiuwen.core.foundation.llm.output_parsers.json_output_parser.JsonOutputParser

JSON 输出解析器，继承自 `BaseOutputParser`。从 AssistantMessage 或字符串中提取 `` ```json ... ``` `` 代码块并解析为 JSON 对象；支持流式解析。

### async parse(llm_output: Union[str, AssistantMessage]) -> Any

解析 LLM 输出中的 JSON 内容。

**参数**：

* **llm_output**(Union[str, AssistantMessage])：LLM 输出，可为字符串或 AssistantMessage。

**返回**：

解析后的 JSON 对象，解析失败返回 `None`。

### async stream_parse(streaming_inputs: AsyncIterator[Union[str, AssistantMessageChunk]]) -> AsyncIterator[Optional[Dict[str, Any]]]

流式解析 JSON 内容。

**参数**：

* **streaming_inputs**(AsyncIterator)：流式输入。

**返回**：

**AsyncIterator[Optional[Dict[str, Any]]]**，解析结果的异步迭代器。

---

> **说明**：`model_client_config` 不可为 `None`；`client_provider` 当前支持 `"OpenAI"`、`"OpenAIAccount"`、`"SiliconFlow"`、`"DashScope"`、`"Anthropic"`、`"DeepSeek"`、`"AscendAffinity"`、`"OpenRouter"`、`"intelli_router"`，其他值会抛出异常并提示支持的类型。未传的 `temperature`、`top_p`、`max_tokens`、`stop` 等将使用 `model_config` 中的默认值。
