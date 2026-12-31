# MCP工具

MCP（Model Context Protocol）是一种用于在AI智能体与外部工具/服务之间进行通信的协议。openjiuwen框架提供了完整的MCP客户端实现，支持多种传输协议，使Agent能够调用任何符合MCP协议的工具服务。

## 1. 核心能力

| 能力 | 说明 |
|------|------|
| **多传输协议** | 支持 SSE、Stdio、Streamable-HTTP 三种标准协议 |
| **本地进程对接** | 通过 Stdio 与本地 MCP Server 通信 |
| **远程服务对接** | 通过 SSE/Streamable-HTTP 对接远程 MCP 服务 |
| **OpenAPI 转换** | 将 OpenAPI 规范自动转换为 MCP 工具 |
| **Playwright 支持** | 提供浏览器自动化 MCP 客户端 |
| **认证机制** | 支持 Header/Query 参数认证 |
| **工具发现** | 自动列出并注册 MCP 服务器提供的所有工具 |
| **生命周期管理** | MCP 服务器的添加、刷新、移除 |
| **工具缓存** | 支持 `expiry_time` 过期机制，定时刷新工具列表 |

## 2. 环境准备与核心依赖

SSE 和 Streamable HTTP 默认校验远端服务的 HTTPS 证书。若某个 MCP Server 需要例外，
可在它的 `McpServerConfig` 上设置 `params={"server_tls_verify": False}`。
此时客户端无法验证该服务的身份。删除该参数或设为 `True` 后，新建连接恢复校验。

### 安装依赖

```bash
pip install mcp httpx anyio
```

### 核心导入

```python
from openjiuwen.core.foundation.tool import (
    McpServerConfig,   # MCP服务器配置
    McpToolCard,       # MCP工具卡片
    MCPTool,           # MCP工具实例
)
from openjiuwen.core.runner import Runner
from openjiuwen.harness.schema.config import DeepAgentConfig
```

---

## 3. 快速接入指南

### 3.1 创建一个简单的MCP Server示例

本节演示一个最简单的 MCP Server：天气查询服务。该服务暴露一个 `get_weather` 工具，Agent 可以通过自然语言调用它来查询任意城市的天气。

**实现功能：**
- 工具名称：`get_weather`
- 输入参数：`city`（字符串，城市名）
- 返回内容：天气描述和温度

**代码示例：**

```python
# server.py
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("my-server")

@mcp.tool()
def get_weather(city: str) -> str:
    """获取城市天气"""
    return f"{city}的天气是晴天，25°C"

if __name__ == "__main__":
    mcp.run(transport="stdio")  # 使用stdio传输
```

### 3.2 在Agent中配置并调用MCP工具

本节演示如何在 DeepAgent 中配置并调用 3.1 创建的 MCP Server。通过在 `DeepAgentConfig` 中传入 `McpServerConfig`，Agent 启动时会自动连接 MCP 服务器并注册其提供的工具。

**实现功能：**
- 配置 MCP 服务器连接参数（server_id、server_name、server_path、client_type）
- 将 MCP 服务器挂载到 Agent
- 通过自然语言让 Agent 调用 MCP 工具

**代码示例：**

```python
# agent_example.py
import asyncio
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

# 注意：Model 需要提前配置好，参考 ModelClientConfig + ModelRequestConfig + Model 的标准创建流程

async def main():
    # 配置 MCP 服务器（对应 3.1 启动的本地 MCP Server）
    mcp_config = McpServerConfig(
        server_id="my-weather-server",
        server_name="my-server",
        server_path="python server.py",  # stdio 传输，指向 3.1 的 server.py
        client_type="stdio",
    )

    # 创建 Agent 配置并将 MCP 服务器挂载上去
    agent_config = DeepAgentConfig(
        model=model,  # 此处传入已配置好的 Model 实例
        card=AgentCard(name="assistant", description="助手"),
        mcps=[mcp_config],  # 传入 MCP 配置列表
    )

    agent = DeepAgent(agent_config.card).configure(agent_config)

    # Agent 启动后会：
    # 1. 自动连接 MCP 服务器（通过 stdio 启动 server.py 进程）
    # 2. 调用 list_tools() 获取工具列表（get_weather）
    # 3. 将工具注册为 Agent 可用能力

    result = await agent.invoke("北京今天的天气怎么样？")
    print(result)

asyncio.run(main())
```


## 4. 通讯协议 (Transports) 配置指南

### McpServerConfig 核心字段

McpServerConfig 包含以下核心配置项：

| 字段 | 类型 | 说明 |
|------|------|------|
| `server_id` | str | 服务器唯一标识（默认自动生成） |
| `server_name` | str | 服务器名称 |
| `server_path` | str | 服务器路径/地址/文件路径 |
| `client_type` | str | 传输类型：sse/stdio/streamable-http/openapi/playwright |
| `params` | dict | 额外参数（如 StdioServerParameters 的 command/args） |
| `auth_headers` | dict | HTTP认证Header（仅SSE/StreamableHttp） |
| `auth_query_params` | dict[str, str] | HTTP认证Query参数 |
| `allowed_tools` | list[str] \| None | 工具白名单（见 4.7） |

### 4.1 基于 SSE 的远程服务对接

SSE（Server-Sent Events）适用于可通过 HTTP GET 请求建立长连接的远程 MCP 服务。

```python
# SSE 配置示例
mcp_config = McpServerConfig(
    server_id="remote-weather-api",
    server_name="weather-service",
    server_path="https://api.example.com/mcp/sse",  # SSE端点
    client_type="sse",
    auth_headers={"Authorization": "Bearer xxx"},    # 可选：认证
)
```

### 4.2 基于 stdio 的本地进程对接

Stdio 适用于本地进程通信，启动子进程并通过标准输入输出通信。

```python
# stdio 配置示例
mcp_config = McpServerConfig(
    server_id="local-git-server",
    server_name="git-tools",
    server_path="python /path/to/mcp-git-server.py",  # 本地命令
    client_type="stdio",
    # params={"args": ["--verbose"]},  # 可选：传递额外参数给进程
)
```

### 4.3 基于 Streamable-HTTP 的对接

Streamable-HTTP 适用于支持流式 HTTP 的 MCP 服务。

```python
# Streamable-HTTP 配置示例
mcp_config = McpServerConfig(
    server_id="http-mcp-server",
    server_name="http-tools",
    server_path="https://api.example.com/mcp/streamable",
    client_type="streamable-http",
    auth_headers={"X-API-Key": "xxx"},  # 认证头
)
```

### 4.4 OpenAPI 转换客户端

将现有的 OpenAPI 规范转换为 MCP 工具：

```python
# OpenAPI 配置示例
mcp_config = McpServerConfig(
    server_id="openapi-converter",
    server_name="openapi-tools",
    server_path="openapi.json",
    client_type="openapi",
)
```

### 4.5 Playwright 浏览器自动化

Playwright 适用于需要浏览器自动化操作的 MCP 服务，如网页抓取、UI 测试等场景。

```python
# Playwright 配置示例
mcp_config = McpServerConfig(
    server_id="playwright-browser",
    server_name="browser-automation",
    server_path="http://localhost:9222",  # Playwright MCP Server 地址
    client_type="playwright",
)
```

### 4.6 工具调用超时配置

`call_timeout` 接受有限正数或 `None`；显式新字段优先于旧 `properties["resilience"]["timeout_s"]`。例如设为 120 秒时，客户端通信为 120 秒，框架外层为 132 秒。

MCP 工具调用有两层超时，理解二者关系可避免"长调用仍被掐断"的困惑（issue #1976）：

| 层级 | 配置方式 | 作用范围 | 默认值 |
|------|---------|---------|--------|
| **单次调用超时** | 客户端 `call_tool(..., timeout=秒)` | 单个工具调用，客户端内以 `asyncio.timeout` 包裹 | `NO_TIMEOUT`(-1)：**无单次上限**（与 Streamable HTTP 及 MCP SDK 默认一致）；stdio/playwright 配置了 `params["timeout_s"]` 时按配置值兜底；SSE 固定 60s 兜底 |
| **卡片级超时** | `ToolCard.call_timeout` | `tool.invoke` 的外层调用预算 | `DEFAULT_TOOL_CALL_TIMEOUT`（300s，可用环境变量覆盖）；`call_timeout: null` 表示豁免（仍受 `MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT`=3600s 硬上限约束） |

**解析顺序**：MCP 工具经 `AbilityManager` 执行时，先解析卡片级预算并转发给客户端的单次调用等待——客户端按确切预算抛出精确的超时错误。外层 `fail_after` 只是硬性兜底：它比转发的预算多一段清理余量（预算的 10%，限制在 5–60s），因此只要客户端超时后的清理在余量内完成，就由客户端的单次等待上报自己的超时；否则外层以通用文本终止调用。对于忽略 `timeout` 参数的客户端，外层仍会终止调用。上报的时长始终是卡片级预算；客户端有自己的消息时（stdio、playwright）追加在后，例如 `Tool 'solve' timed out after 300.0s (stdio call_tool 'solve' did not complete within 300s)`。客户端抛出的 `TimeoutError` 一律按调用预算到期解读；其他客户端失败保留各自的错误文本。豁免工具（`call_timeout: null`）不加余量：`MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT` 是绝对上限。两条执行路径（注册工具与 resource_mgr 回退）行为一致。直接使用客户端时，自行向 `call_tool` 传 `timeout`。

```python
# 长耗时工具示例：分钟级仿真求解。
# 1) 推荐：在卡片上声明一次预算（秒）。
card.call_timeout = 300

# 2) 或直接调用客户端时传单次超时。
result = await client.call_tool("solve_flowsheet", {"sim": "Sim 1"}, timeout=300.0)
```

**建议**：对合法运行数分钟的工具（仿真求解、批处理、模型推理），将 `call_timeout` 设为覆盖预期时长——短工具保持默认快速失败，长工具按配置的预算等待，而不是被连接级 HTTP 超时掐断。

### 4.7 工具白名单（allowed_tools）

一个 MCP 服务器可能托管大量工具，全部注入上下文会占用 token 且扩大误调用面。`allowed_tools` 控制**哪些工具进入模型上下文**：

- 填写**服务器上的底层工具名**（不带 `mcp_<server_name>_` 前缀）；
- `None`（默认）：加载服务器列出的全部工具，行为与历史版本完全一致；
- `[]`：一个工具都不加载；
- 白名单外的工具既不会出现在模型可见的工具列表中，被调用时也会被直接拦截报错；
- 配置了服务器上不存在的工具名会被静默忽略。

```python
mcp_config = McpServerConfig(
    server_id="power-grid-server",
    server_name="power-grid",
    server_path="http://127.0.0.1:8001/mcp",
    client_type="streamable-http",
    allowed_tools=["get_node_voltage"],  # 服务器上有 10 个工具，只暴露这一个
)
```

> 注意：`allowed_tools` 是 Agent 级（AbilityManager）过滤，工具仍会注册进全局资源注册表。
> 注册表存储的配置会剥离该字段（只保留连接身份），因此多个 Agent 共享同一 `server_id`
> 时可以各自配置不同的白名单、互不继承；仅 `allowed_tools` 不同的重复注册也不会触发
> 配置一致性校验报错（连接参数不同仍会报错）。对已挂载的同名 server 重复 `add()` 时，
> 挂载保持首个配置，但入参声明的白名单仍会生效——策略应用到已挂载 server 的
> `server_id` 上（`server_id` 缺省时会重新生成，故按入参 id 落键将不可见），可用于
> 收紧，且不会产生孤儿策略条目。

---

## 5. 行业客户"最佳实践"完整 Demo

### 场景：银行理财助手 Agent

本节演示金融行业场景：银行智能客服 Agent 通过 MCP 工具调用后台理财系统，帮助用户查询理财产品信息并完成购买。

**业务背景：**
- 用户希望通过自然语言查询理财产品、比较收益率
- 用户希望直接通过对话完成理财产品购买
- 银行后端系统以 MCP 工具形式提供服务能力

**实现功能：**
- 查询理财产品（名称、收益率、风险等级、起投金额）
- 购买指定理财产品（输入产品名称和金额）

**代码示例：**

```python
# financial_agent_demo.py
import asyncio
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

async def financial_agent_demo():
    # MCP 服务器列表（模拟银行理财系统）
    mcps = [
        # 理财产品查询服务（本地stdio）
        McpServerConfig(
            server_id="fin-product-query",
            server_name="financial-product-service",
            server_path="python fin_product_server.py",
            client_type="stdio",
        ),
        # 理财产品购买服务（远程SSE）
        McpServerConfig(
            server_id="fin-product-purchase",
            server_name="financial-purchase-service",
            server_path="https://api.bank.com/mcp/sse/purchase",
            client_type="sse",
            auth_headers={"X-Bank-Token": "bank-auth-token"},
        ),
    ]

    # 配置 Agent（Model 需要提前配置好）
    agent_config = DeepAgentConfig(
        model=model,  # 此处传入已配置好的 Model 实例
        card=AgentCard(
            name="bank-assistant",
            description="银行理财助手：查询理财产品、完成购买"
        ),
        mcps=mcps,
        max_iterations=15,
    )

    agent = DeepAgent(agent_config.card).configure(agent_config)

    # 自然语言调用 MCP 工具
    tasks = [
        "现在有什么稳健型理财产品，收益率是多少？",
        "我想购买50万的稳盈宝理财产品",
    ]

    for task in tasks:
        print(f"\n任务: {task}")
        result = await agent.invoke(task)
        print(f"结果: {result}")

asyncio.run(financial_agent_demo())
```

---

## 6. 常见问题排查 (FAQ)

### Q1: MCP 服务器连接失败

**现象：** Agent 启动时报连接超时、或提示无法建立连接。

**排查步骤：**
1. 检查 `server_path` 是否可访问（浏览器直接打开 URL 测试）
2. 确认 `client_type` 与服务器传输类型匹配（stdio 用 stdio，sse 用 sse）
3. 检查网络连通性（防火墙、代理、VPN）
4. 确认 MCP Server 服务已启动

**示例：**
```python
# 排查：确认 server_path 可访问
# SSE 场景
server_path = "https://api.example.com/mcp/sse"  # 用浏览器直接访问测试

# stdio 场景
server_path = "python /path/to/server.py"  # 手动运行确认无语法错误
```

### Q2: 认证 Token 过期或无效

**现象：** MCP 服务器返回 401/403 错误，或工具调用时返回认证失败。

**排查步骤：**
1. 检查 `auth_headers` 中的 Token 是否正确
2. 确认 Token 未过期
3. 检查 Token 格式是否与服务器要求一致（如 `Bearer xxx` vs 直接传 `xxx`）

**示例：**
```python
# 错误写法：Token 可能已过期
auth_headers={"Authorization": "Bearer old-token"}

# 正确写法：使用环境变量或最新 Token
import os
auth_headers={"Authorization": f"Bearer {os.getenv('MCP_API_TOKEN')}"}
```

### Q3: 如何动态刷新 MCP 工具列表

**现象：** MCP Server 运行时新增或删除了工具，但 Agent 仍然看到旧的工具列表。

**排查步骤：**
1. 确认 MCP Server 已正确启动并注册了目标工具
2. 调用 ResourceManager 的刷新接口，重新获取工具列表
3. 刷新后验证新工具是否已注册

**示例：**
```python
from openjiuwen.core.runner import Runner

# 按 server_id 刷新
result = await Runner.resource_mgr.refresh_mcp_server(server_id="my-server")
print(f"刷新结果: {result}")

# 或按名称刷新
result = await Runner.resource_mgr.refresh_mcp_server(server_name="my-server")

# 刷新后查看当前工具列表
# get_tool_infos() 是异步方法，返回 ToolInfo 列表（每个元素含 name、description、parameters 等字段）
# 传入 tool_type="mcp" 可只筛选 MCP 工具
tools = await Runner.resource_mgr.get_tool_infos(tool_type="mcp")
print(f"当前 MCP 工具: {[tool.name for tool in tools]}")

# 只需要某个 MCP Server 下已注册的工具 ID 时，使用同步方法 get_mcp_tool_ids()，返回 list[str]
tool_ids = Runner.resource_mgr.get_mcp_tool_ids(server_id="my-server")
print(f"my-server 的工具 ID: {tool_ids}")
```

### Q4: 工具调用返回结果不符合预期

**现象：** 工具调用成功，但返回结果为空、格式异常、或与预期不符。

**排查步骤：**
1. 检查 MCP Server 返回的数据格式是否符合预期
2. 确认 `inputSchema` 参数定义与实际传入参数匹配
3. 查看 MCP Server 日志，定位是 Server 端问题还是 Client 端问题
4. 如果是网络代理场景，确认代理未修改响应内容

**示例：**
```python
# 在调用处添加日志，打印完整返回
result = await agent.invoke("查询天气")
print(f"原始返回: {result}")  # 确认返回内容

# 检查是否是参数传递问题
# MCP Server 的 inputSchema 应与 Agent 传参一致
```

---

## 7. 扩展阅读

### MCP Protocol Specification
**官方协议规范文档**：https://modelcontextprotocol.io/docs/getting-started/intro  
涵盖 MCP 协议的核心概念、架构设计和快速入门指引。

### MCP Transport Specification
**传输层协议规范**：https://modelcontextprotocol.io/specification/2025-06-18/basic/transports  
详细定义 SSE、Stdio、HTTP Streamable 等传输协议的实现规范。

### @openjiuwen/agent-core
**源码仓库**：https://gitcode.com/openJiuwen/agent-core/tree/develop/openjiuwen/core/foundation/tool/mcp  
openjiuwen MCP 相关实现位于 `openjiuwen/core/foundation/tool/mcp/` 目录。
