# Checkpointer 检查点机制

Checkpointer（检查点）是 openJiuwen 框架中用于管理 Agent 和工作流状态持久化和恢复的核心机制。它支持在关键执行节点保存状态，并在需要时恢复状态，从而实现中断恢复、异常恢复等功能。

## 核心概念

### 检查点的作用

Checkpointer 主要负责以下功能：

1. **状态持久化**：在 Agent 和工作流执行的关键节点保存状态
2. **状态恢复**：在重新执行时恢复之前保存的状态
3. **中断恢复**：支持工作流和 Agent 的中断-恢复机制
4. **异常恢复**：在发生异常时保存状态，便于后续恢复

### 命名空间结构

Checkpointer 使用命名空间来组织不同类型的状态：

- **`SESSION_NAMESPACE_AGENT`** (`"agent"`)：Agent 状态在会话下的命名空间
- **`SESSION_NAMESPACE_WORKFLOW`** (`"workflow"`)：工作流状态在会话下的命名空间（工作流自身状态）
- **`WORKFLOW_NAMESPACE_GRAPH`** (`"workflow-graph"`)：图状态在工作流下的命名空间（与工作流自身状态分离）

键的构建格式为：`session_id:namespace:entity_id:suffix`

## 检查点类型

openJiuwen 提供了多种检查点实现：

### 1. InMemoryCheckpointer（内存检查点）

基于内存的检查点实现，所有状态保存在内存中，进程重启后状态会丢失。适用于开发和测试场景。

**特点**：

- 无需额外配置
- 性能高，适合快速开发
- 数据不持久化，进程重启后丢失

**使用示例**：

```python
from openjiuwen.core.session.checkpointer import InMemoryCheckpointer

# 创建内存检查点实例
checkpointer = InMemoryCheckpointer()

# 使用检查点进行状态管理
# checkpointer 会在 Agent 和工作流执行时自动保存和恢复状态
```

### 2. PersistenceCheckpointer（持久化检查点）

基于持久化存储的检查点实现，使用 `BaseKVStore` 接口进行状态持久化，支持任何实现了 `BaseKVStore` 的存储后端。

**支持的存储后端**：

- **SQLite**：基于 SQLite 数据库的存储
- **Shelve**：基于 Python shelve 模块的文件存储

**配置示例**：

```python
from openjiuwen.core.session.checkpointer import (
    CheckpointerFactory,
    CheckpointerConfig,
)

# 使用 SQLite 存储（基础配置）
config = CheckpointerConfig(
    type="persistence",
    conf={
        "db_type": "sqlite",
        "db_path": "checkpointer.db"
    }
)
checkpointer = await CheckpointerFactory.create(config)

# 使用 SQLite 存储（完整配置，推荐用于高并发场景）
config = CheckpointerConfig(
    type="persistence",
    conf={
        "db_type": "sqlite",
        "db_path": "checkpointer.db",
        "db_timeout": 30,        # SQLite 锁等待超时时间（秒），默认 30
        "db_enable_wal": True    # 启用 WAL 模式以提高写入性能，默认 True
    }
)
checkpointer = await CheckpointerFactory.create(config)
```

**SQLite 配置参数说明**：

- `db_type`: 存储后端类型，可选值 `"sqlite"` 或 `"shelve"`，默认为 `"sqlite"`
- `db_path`: 数据库文件路径，默认为 `"checkpointer"`
- `db_timeout`: SQLite 数据库锁等待超时时间（秒），默认 `30`
- `db_enable_wal`: 是否启用 SQLite WAL（Write-Ahead Logging）模式，默认 `True`。WAL 模式可提高写入性能

# 使用 Shelve 存储

```
config = CheckpointerConfig(
    type="persistence",
    conf={
        "db_type": "shelve",
        "db_path": "checkpoint"
    }
)
checkpointer = await CheckpointerFactory.create(config)
```

### 3. RedisCheckpointer（Redis 检查点）

基于 Redis 的检查点实现，支持独立 Redis 和 Redis 集群模式。适用于生产环境，支持分布式部署。

**特点**：

- 支持独立 Redis 和 Redis 集群
- 支持 TTL（生存时间）配置
- 支持读取时刷新 TTL
- 适合分布式场景

**配置示例**：

```python
from openjiuwen.core.session.checkpointer import (
    CheckpointerFactory,
    CheckpointerConfig,
)

# 独立 Redis
config = CheckpointerConfig(
    type="redis",
    conf={
        "connection": {
            "url": "redis://localhost:6379"
        }
    }
)
checkpointer = await CheckpointerFactory.create(config)

# Redis 集群模式
config = CheckpointerConfig(
    type="redis",
    conf={
        "connection": {
            "url": "redis://localhost:7000",
            "cluster_mode": True
        }
    }
)
checkpointer = await CheckpointerFactory.create(config)

# 带 TTL 配置
config = CheckpointerConfig(
    type="redis",
    conf={
        "connection": {
            "url": "redis://localhost:6379"
        },
        "ttl": {
            "default_ttl": 5,  # TTL 为 5 分钟
            "refresh_on_read": True  # 读取时刷新 TTL
        }
    }
)
checkpointer = await CheckpointerFactory.create(config)
```

### 4. JsonlCheckpointer（JSONL 事件日志检查点）

基于 JSONL 事件溯源日志的检查点实现，按会话维度独立落盘为 `<root>/<session_id>.jsonl`：写入时以只追加方式记录带 CRC32 校验的语义增量事件，恢复时自动截断受损尾帧并按序重放重建执行状态。

**特点**：

- **Session 级独立物理文件隔离**：与默认 SQLite（同一域内所有会话共用单一 `checkpoint.db`，依赖 key 前缀逻辑区分）以及共享 Redis（多会话/多租户共享同一物理实例与 keyspace，依赖 key 前缀逻辑分区）不同，`JsonlCheckpointer` 为每个会话维护独立物理文件 `<root>/<session_id>.jsonl` 与独立锁文件 `<root>/<session_id>.lock`，天然消除云盘 / NFS / K8s PVC 场景下的跨会话字节锁争用与 `sqlite3.OperationalError: disk I/O error`；多租户场景可通过部署侧为各租户配置不同 `root` 目录实现物理级隔离
- **双阈值自动分段与段首 `op="snapshot"` 基线**：当本段自 `op="snapshot"` 之后的净增量字节数达到 `max_segment_bytes`（默认 `1048576` = 1 MiB）或事件条数达到 `max_segment_events`（默认 `1000` 条）时，自动将旧段归档为 `<session_id>.YYYYMMDD_HHMMSS.jsonl`（同秒冲突顺延 `_1`/`_2`），并在新活跃段首行写入全实体基线快照事件（`op="snapshot"`），恢复只需读取最新有效分段即可还原完整状态
- **JSON-first 与坏尾自动截断修复**：常规上下文与状态以明文 JSON 落盘，不可直接 JSON 化的叶子对象（如 `InteractiveInput`、`ToolInterruptionState`、`GraphState` 异常等）自动类型化安全回退编解码；崩溃重启时按 `\n` 行边界与 CRC32 校验自动 `os.truncate` 至上一合法帧末尾
- **跨平台单写者保护与空闲句柄池**：通过 `<root>/<session_id>.lock` 实现跨平台非阻塞排他锁（POSIX `fcntl.flock` / Windows `msvcrt.locking`），同一 `session_id` 在已打开持锁期间再次打开会被直接拒绝；内置 LRU / 空闲超时句柄回收（仅释放文件描述符与锁，不删除磁盘数据）
- **内置自动注册**：通过 `CheckpointerFactory.create()` 或 `Runner.start()` 自动加载注册 `type="jsonl"`，无需手工导入 Provider

**配置示例**：

```python
from openjiuwen.core.session.checkpointer import (
    CheckpointerFactory,
    CheckpointerConfig,
)

# 基础配置（使用默认 1 MiB / 1000 条双阈值与 fsync=True）
config = CheckpointerConfig(
    type="jsonl",
    conf={
        "root": ".checkpoint",
    },
)
checkpointer = await CheckpointerFactory.create(config)

# 完整配置
config = CheckpointerConfig(
    type="jsonl",
    conf={
        "root": ".checkpoint",
        "max_segment_bytes": 1048576,    # 1 MiB（按本段 snapshot 后净增量计）
        "max_segment_events": 1000,      # 1000 条（与字节阈值取 OR 触发）
        "fsync": True,                   # 同步刷盘
        "max_open_handles": 128,         # 句柄池容量上限
        "idle_timeout_seconds": 300.0,   # 空闲超时（<=0 或 None 禁用定时驱逐）
    },
)
checkpointer = await CheckpointerFactory.create(config)
```

**可选产品侧 YAML 配置片段**（如在 JiuwenSwarm 中配置）：

```yaml
checkpointer:
  type: jsonl
  conf:
    root: ".checkpoint/"          # 也可通过环境变量 CHECKPOINT_JSONL_ROOT 覆盖
    max_segment_bytes: 1048576    # 1 MiB（按本段 snapshot 后净增量计）
    max_segment_events: 1000      # 1000 条（与字节阈值取 OR 触发）
    fsync: true
    max_open_handles: 128
    idle_timeout_seconds: 300.0
```

**配置参数说明**（`conf` 实行严格白名单校验，传入未知键会抛出 `ValueError`）：

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `root` | `str \| Path` | 必填 | JSONL 检查点存储根目录（不得指向已有普通文件） |
| `max_segment_bytes` | `int` | `1048576`（1 MiB） | 单段滚动净增量字节阈值（正整数，按本段 `op="snapshot"` 后净增量计） |
| `max_segment_events` | `int` | `1000` | 单段滚动事件条数阈值（正整数，与 `max_segment_bytes` 取 OR 触发） |
| `fsync` | `bool` | `True` | 是否在每次落盘后执行 `flush + os.fsync` |
| `max_open_handles` | `int` | `128` | 进程内同时保持打开的会话句柄池上限（正整数，超限按 LRU 淘汰空闲句柄） |
| `idle_timeout_seconds` | `float \| None` | `300.0` | 会话句柄空闲回收超时（秒）；设为 `<= 0` 或 `None` 时禁用定时驱逐 |

> **运行约束**：`JsonlCheckpointer` 提供单写者保护（防止同一会话被意外重复打开），**不支持多进程同时向同一 `session_id` 并发写入**。进程优雅退出时可调用 `await checkpointer.close()` 主动释放所有文件描述符与 `.lock` 锁。

## 检查点生命周期

### Agent 检查点生命周期

Agent 检查点在以下时机进行状态管理：

1. **`pre_agent_execute`**：Agent 执行前，恢复 Agent 状态
2. **`interrupt_agent_execute`**：Agent 需要中断等待用户交互时，保存 Agent 状态
3. **`post_agent_execute`**：Agent 执行完成后，保存 Agent 状态

**执行流程**：

```text
开始执行 Agent
    ↓
pre_agent_execute (恢复状态)
    ↓
执行 Agent 逻辑
    ↓
如果需要中断 → interrupt_agent_execute (保存状态)
    ↓
执行完成 → post_agent_execute (保存状态)
```

### 工作流检查点生命周期

工作流检查点在以下时机进行状态管理：

1. **`pre_workflow_execute`**：工作流执行前，恢复或清理工作流状态
2. **`post_workflow_execute`**：工作流执行后，保存或清理工作流状态

**执行流程**：

```text
开始执行工作流
    ↓
pre_workflow_execute
    ├─ 如果是 InteractiveInput → 恢复工作流状态
    └─ 如果不是 InteractiveInput → 检查状态
        ├─ 状态存在且未启用强制删除 → 抛出异常
        └─ 状态存在且启用强制删除 → 清理状态
    ↓
执行工作流逻辑
    ↓
post_workflow_execute
    ├─ 发生异常 → 保存状态并抛出异常
    ├─ 正常完成 → 清理状态
    └─ 需要中断 → 保存状态
```

## 使用检查点

### 在 Runner 中配置检查点

Runner 是 openJiuwen 框架的核心执行器，在 Runner 启动时会自动初始化配置的检查点。这是推荐的使用方式，因为 Runner 会统一管理检查点实例，确保所有 Agent 和工作流使用相同的检查点配置。

#### 配置方式

通过 `RunnerConfig` 的 `checkpointer_config` 字段配置检查点：

```python
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.runner_config import RunnerConfig
from openjiuwen.core.session.checkpointer import CheckpointerConfig

# 创建 Runner 配置
runner_config = RunnerConfig()

# 配置检查点
runner_config.checkpointer_config = CheckpointerConfig(
    type="in_memory",  # 或 "persistence"、"jsonl"、"redis"
    conf={}
)

# 设置 Runner 配置
Runner.set_config(runner_config)

# 启动 Runner（会自动初始化检查点）
await Runner.start()
```

#### 使用内存检查点

适用于开发和测试环境：

```python
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.runner_config import RunnerConfig
from openjiuwen.core.session.checkpointer import CheckpointerConfig

runner_config = RunnerConfig()
runner_config.checkpointer_config = CheckpointerConfig(
    type="in_memory",
    conf={}
)
Runner.set_config(runner_config)
await Runner.start()
```

#### 使用持久化检查点（SQLite）

适用于单机生产环境，使用 SQLite 作为存储后端：

```python
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.runner_config import RunnerConfig
from openjiuwen.core.session.checkpointer import CheckpointerConfig

runner_config = RunnerConfig()
runner_config.checkpointer_config = CheckpointerConfig(
    type="persistence",
    conf={
        "db_type": "sqlite",
        "db_path": "checkpointer.db",  # SQLite 数据库文件路径
        "db_timeout": 30,               # 锁等待超时时间（秒），默认 30
        "db_enable_wal": True           # 启用 WAL 模式以提高写入性能，默认 True，推荐启用
    }
)
Runner.set_config(runner_config)
await Runner.start()
```

**注意**：在高并发场景下（如多个任务同时执行），建议：

- 保持 `db_enable_wal: True`（默认已启用）以启用 WAL 模式，提高写入性能
- 根据实际情况调整 `db_timeout`，可以适当增大该值（如 60 秒）

#### 使用持久化检查点（Shelve）

使用 Python shelve 模块作为存储后端：

```python
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.runner_config import RunnerConfig
from openjiuwen.core.session.checkpointer import CheckpointerConfig

runner_config = RunnerConfig()
runner_config.checkpointer_config = CheckpointerConfig(
    type="persistence",
    conf={
        "db_type": "shelve",
        "db_path": "checkpoint"  # Shelve 文件路径（不含扩展名）
    }
)
Runner.set_config(runner_config)
await Runner.start()
```

#### 使用 Redis 检查点

适用于分布式生产环境，支持独立 Redis 和 Redis 集群：

```python
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.runner_config import RunnerConfig
from openjiuwen.core.session.checkpointer import CheckpointerConfig

# 独立 Redis
runner_config = RunnerConfig()
runner_config.checkpointer_config = CheckpointerConfig(
    type="redis",
    conf={
        "connection": {
            "url": "redis://localhost:6379"
        }
    }
)
Runner.set_config(runner_config)
await Runner.start()

# Redis 集群模式
runner_config = RunnerConfig()
runner_config.checkpointer_config = CheckpointerConfig(
    type="redis",
    conf={
        "connection": {
            "url": "redis://localhost:7000",
            "cluster_mode": True
        }
    }
)
Runner.set_config(runner_config)
await Runner.start()

# 带 TTL 配置的 Redis
runner_config = RunnerConfig()
runner_config.checkpointer_config = CheckpointerConfig(
    type="redis",
    conf={
        "connection": {
            "url": "redis://localhost:6379"
        },
        "ttl": {
            "default_ttl": 60,  # 60 分钟过期
            "refresh_on_read": True  # 读取时刷新 TTL
        }
    }
)
Runner.set_config(runner_config)
await Runner.start()
```

#### 使用 JSONL 事件日志检查点

适用于云盘 / NFS / K8s PVC 部署或需要 session 级物理文件隔离的场景：

```python
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.runner_config import RunnerConfig
from openjiuwen.core.session.checkpointer import CheckpointerConfig

runner_config = RunnerConfig()
runner_config.checkpointer_config = CheckpointerConfig(
    type="jsonl",
    conf={
        "root": ".checkpoint",
        "max_segment_bytes": 1048576,  # 默认 1 MiB（按本段 snapshot 后净增量计）
        "max_segment_events": 1000,    # 默认 1000 条
        "fsync": True,
        "max_open_handles": 128,
        "idle_timeout_seconds": 300.0,
    },
)
Runner.set_config(runner_config)
await Runner.start()
```

#### Runner 初始化流程

Runner 在启动时会执行以下步骤：

1. **检查配置**：检查 `RunnerConfig.checkpointer_config` 是否配置
2. **懒加载 Provider**：对于 `redis` 类型，会懒加载导入 Redis checkpointer provider 以确保注册
3. **创建实例**：通过 `CheckpointerFactory.create()` 创建检查点实例
4. **设置为默认**：将创建的检查点设置为默认检查点，供所有 Agent 和工作流使用
5. **日志记录**：记录检查点初始化成功或失败的信息

**注意事项**：

- 如果配置了 `redis` 类型但未安装 Redis 依赖，Runner 启动会失败并提示安装依赖
- 检查点初始化失败会导致 Runner 启动失败
- 一旦 Runner 启动成功，所有通过 Runner 执行的 Agent 和工作流都会自动使用配置的检查点
- **Provider 注册机制**：Runner 会自动处理 provider 的注册，无需手动导入

### 在 Agent 中使用

Agent 会自动使用 Runner 配置的检查点进行状态管理。如果 Runner 已配置检查点，Agent 无需额外配置：

```python
from openjiuwen.core.application import LLMAgent
from openjiuwen.core.runner import Runner

# Runner 已配置检查点并启动
# 创建 Agent（会自动使用 Runner 配置的检查点）
agent = LLMAgent(...)
# Agent 执行时会自动使用检查点进行状态管理
```

如果需要在 Runner 外部单独使用检查点：

```python
from openjiuwen.core.application import LLMAgent
from openjiuwen.core.session.checkpointer import (
    CheckpointerFactory,
    CheckpointerConfig,
)

# 如果使用 Redis checkpointer，需要先导入以注册 provider
# from openjiuwen.extensions.checkpointer.redis import checkpointer  # noqa: F401

# 配置检查点
checkpointer_config = CheckpointerConfig(
    type="in_memory",  # 或 "persistence"、"redis"
    conf={}
)
checkpointer = await CheckpointerFactory.create(checkpointer_config)
CheckpointerFactory.set_default_checkpointer(checkpointer)

# 创建 Agent（检查点会自动集成）
agent = LLMAgent(...)
# Agent 执行时会自动使用检查点进行状态管理
```

### 在工作流中使用

工作流也会自动使用 Runner 配置的检查点进行状态管理。如果 Runner 已配置检查点，工作流无需额外配置：

```python
from openjiuwen.core.workflow import Workflow
from openjiuwen.core.runner import Runner

# Runner 已配置检查点并启动
# 创建工作流（会自动使用 Runner 配置的检查点）
workflow = Workflow()
# 工作流执行时会自动使用检查点进行状态管理
```

如果需要在 Runner 外部单独使用检查点：

```python
from openjiuwen.core.workflow import Workflow
from openjiuwen.core.session.checkpointer import (
    CheckpointerFactory,
    CheckpointerConfig,
)

# 如果使用 Redis checkpointer，需要先导入以注册 provider
# from openjiuwen.extensions.checkpointer.redis import checkpointer  # noqa: F401

# 配置检查点
checkpointer_config = CheckpointerConfig(
    type="persistence",
    conf={
        "db_type": "sqlite",
        "db_path": "workflow_checkpoint.db"
    }
)
checkpointer = await CheckpointerFactory.create(checkpointer_config)
CheckpointerFactory.set_default_checkpointer(checkpointer)

# 创建工作流
workflow = Workflow()
# 工作流执行时会自动使用检查点进行状态管理
```

### 手动管理检查点

你也可以手动管理检查点。**重要**：如果使用扩展的 checkpointer（如 Redis），需要先导入相应的模块以确保 provider 注册。

#### 使用内置 Checkpointer（自动注册）

`in_memory`、`persistence` 和 `jsonl` 类型的 provider 会在调用 `CheckpointerFactory.create()` 或导入对应模块时自动注册：

```python
from openjiuwen.core.session.checkpointer import (
    CheckpointerFactory,
    CheckpointerConfig,
    InMemoryCheckpointer,
)

# 使用内存检查点（自动注册）
checkpointer = InMemoryCheckpointer()
CheckpointerFactory.set_default_checkpointer(checkpointer)

# 或通过工厂创建
config = CheckpointerConfig(type="in_memory", conf={})
checkpointer = await CheckpointerFactory.create(config)
CheckpointerFactory.set_default_checkpointer(checkpointer)

# 使用持久化检查点（自动注册）
config = CheckpointerConfig(
    type="persistence",
    conf={"db_type": "sqlite", "db_path": "checkpoint.db"}
)
checkpointer = await CheckpointerFactory.create(config)
CheckpointerFactory.set_default_checkpointer(checkpointer)

# 使用 JSONL 事件日志检查点（自动注册）
config = CheckpointerConfig(
    type="jsonl",
    conf={"root": ".checkpoint"}
)
checkpointer = await CheckpointerFactory.create(config)
CheckpointerFactory.set_default_checkpointer(checkpointer)
```

#### 使用扩展 Checkpointer（需要提前导入）

对于扩展的 checkpointer（如 Redis），需要先导入相应的模块以确保 provider 注册：

```python
from openjiuwen.core.session.checkpointer import (
    CheckpointerFactory,
    CheckpointerConfig,
)

# 重要：必须先导入 Redis checkpointer 模块以注册 provider
from openjiuwen.extensions.checkpointer.redis import checkpointer  # noqa: F401

# 现在可以使用 Redis checkpointer
config = CheckpointerConfig(
    type="redis",
    conf={"connection": {"url": "redis://localhost:6379"}}
)
checkpointer = await CheckpointerFactory.create(config)
CheckpointerFactory.set_default_checkpointer(checkpointer)
```

**Provider 注册机制说明**：

- **内置 Provider**（`in_memory`、`persistence`、`jsonl`）：在调用 `CheckpointerFactory.create()` 时自动注册，无需额外手工导入
- **扩展 Provider**（`redis`）：需要显式导入相应的模块才能注册
  - 导入方式：`from openjiuwen.extensions.checkpointer.redis import checkpointer`
  - 导入时装饰器 `@CheckpointerFactory.register("redis")` 会执行，完成注册
- **在 Runner 中使用**：Runner 会自动处理 provider 的注册，无需手动导入

#### 手动管理检查点实例

```python
from openjiuwen.core.session.checkpointer import CheckpointerFactory

# 获取检查点
checkpointer = CheckpointerFactory.get_checkpointer()

# 检查会话是否存在
exists = await checkpointer.session_exists("session_id")

# 释放会话资源
await checkpointer.release("session_id")

# 释放特定 Agent 的资源
await checkpointer.release("session_id", agent_id="agent_id")
```

## 中断恢复机制

Checkpointer 支持工作流和 Agent 的中断恢复机制。

### 工作流中断恢复

当工作流需要用户交互时，会触发中断并保存状态：

```python
from openjiuwen.core.workflow import WorkflowComponent
from openjiuwen.core.session import InteractiveInput

class InteractiveNode(WorkflowComponent):
    async def invoke(self, inputs, session, context):
        # 触发中断，等待用户输入
        user_input = await session.interact("请输入您的选择：")
        return {"result": user_input}

# 首次执行，触发中断
output = await workflow.invoke({"input": "test"}, session)

# 恢复执行，提供用户输入
user_input = InteractiveInput(raw_inputs="用户选择")
output = await workflow.invoke(user_input, session)
```

### Agent 中断恢复

Agent 也支持中断恢复机制：

```python
# Agent 执行过程中触发中断
# 检查点会自动保存 Agent 状态

# 恢复执行时，检查点会自动恢复 Agent 状态
```

## 最佳实践

### 1. 选择合适的检查点类型

- **开发/测试环境**：使用 `InMemoryCheckpointer`，简单快速，进程退出即清理
- **单机本地磁盘生产环境**：使用 `PersistenceCheckpointer` 配合 SQLite 或 Shelve（同一域内所有会话共用单一 `checkpoint.db`，通过 key 前缀逻辑区分）
- **云盘 / NFS / K8s PVC 或需 session 级物理隔离环境**：优先使用 `JsonlCheckpointer`。每个会话独立落盘为 `<root>/<session_id>.jsonl`，无单库并发字节锁争用与 `disk I/O error` 风险，且支持双阈值自动分段（`op="snapshot"` 段首基线）与坏尾截断自愈；适合单写者会话场景（不支持多进程同时并发写入同一 `session_id`）
- **多节点分布式共享生产环境**：使用 `RedisCheckpointer`，支持集群模式与 TTL 过期管理（共享 Redis 实例依赖 key 前缀做逻辑分区）

### 2. 配置 TTL（仅 Redis）

对于 Redis 检查点，建议配置 TTL 以避免数据无限增长：

```python
config = CheckpointerConfig(
    type="redis",
    conf={
        "connection": {"url": "redis://localhost:6379"},
        "ttl": {
            "default_ttl": 60,  # 60 分钟过期
            "refresh_on_read": True  # 读取时刷新，保持活跃会话
        }
    }
)
```

### 3. 异常处理

检查点会在异常发生时自动保存状态，但你需要确保：

- 异常发生后能够正确恢复状态
- 定期清理过期或无效的状态
- 监控检查点存储的使用情况

### 4. 状态清理

定期清理不再需要的状态：

```python
# 释放特定会话的资源
await checkpointer.release("session_id")

# 释放特定 Agent 的资源
await checkpointer.release("session_id", agent_id="agent_id")
```

## 故障排查

### 常见问题

1. **Provider 未注册错误**
   - **问题**：使用 `CheckpointerFactory.create()` 时提示 provider 不存在
   - **原因**：扩展的 checkpointer（如 Redis）需要先导入模块才能注册 provider
   - **解决方法**：

     ```python
     # 对于 Redis checkpointer，需要先导入
     from openjiuwen.extensions.checkpointer.redis import checkpointer  # noqa: F401
     
     # 然后再创建
     config = CheckpointerConfig(type="redis", conf={...})
     checkpointer = await CheckpointerFactory.create(config)
     ```

   - **注意**：在 Runner 中使用时，Runner 会自动处理导入，无需手动操作

2. **状态恢复失败**
   - 检查检查点配置是否正确
   - 检查存储后端是否正常运行
   - 检查会话 ID 是否正确
   - 检查 provider 是否已正确注册

3. **状态未保存**
   - 检查检查点是否正确配置
   - 检查是否在正确的执行节点调用保存方法
   - 检查存储后端是否有写入权限
   - 检查 provider 是否已正确注册

4. **状态冲突**
   - 确保同一会话 ID 不会并发执行
   - 检查是否有多个检查点实例同时操作同一会话

### 调试技巧

```python
# 检查会话是否存在
exists = await checkpointer.session_exists("session_id")
print(f"Session exists: {exists}")

# 获取图状态存储
graph_store = checkpointer.graph_store()
# 可以进一步检查图状态
```

## 参考

- [Checkpointer API 文档](../API文档/openjiuwen.core/session/checkpointer.md)
- [Redis Checkpointer API 文档](../API文档/openjiuwen.extensions/checkpointer/checkpointer.md)
- [Session 状态管理](./Session/状态管理.md)
- [Session 中断恢复](./Session/中断恢复.md)
