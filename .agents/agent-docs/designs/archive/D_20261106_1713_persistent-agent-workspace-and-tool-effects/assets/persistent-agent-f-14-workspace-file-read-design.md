---
title: Persistent Agent F_14 历史设计输入
type: reference
author: yan_zj
author_email: yanzhijun5@huawei.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_14_workspace-file-read
---

# Persistent Agent F_14 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 工作空间访问与工具副作用。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_14_workspace-file-read](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_14_workspace-file-read.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 背景、目标与范围

### 2.1 要解决的问题

同一个 Agent 可以服务多个 Session，公共办公文件可以共享，但一个 Session 的私有草稿不能因此被其他 Session 读取。Harness 已有 `Workspace`、`ReadFileTool`、`ListDirTool` 和通用权限机制；PA-14 补充的是当前 Execution 的业务授权，而不是新建文件系统或执行循环。

仅提供工作空间路径、相同 Agent 身份或提示词中的目录说明，不能证明当前主体具有读取权。授权无法确认时必须停止读取；模型提供的路径也不能直接成为任意主机路径。

### 2.2 可观察目标

在每次 `read_file` / `list_files` 调用前，取得宿主授权范围，核对调用身份和策略版本，检查逻辑路径与真实路径。授权通过后复用 Harness 工具，返回逻辑路径、来源引用和观察版本；拒绝时返回固定安全错误，不将宿主诊断交给模型。

| 场景 | 当前组件行为与目标边界 |
| --- | --- |
| 读取授权公共文件或当前 Session 草稿 | 委托原生读取工具，成功结果附来源及观察版本 |
| 列举授权目录 | 返回文件名和目录名；不提供分页，也不逐项过滤未授权子条目 |
| 越界、绝对路径、路径遍历、其他 Session 私有路径 | 在底层工具执行前拒绝 |
| 宿主返回 unknown、端口异常或身份 / 策略错配 | 返回 unknown，不按允许处理 |
| 已授权目标缺失或后端读取失败 | 区分 not_found 与 unavailable；分类限制见第 5.4 节 |

### 2.3 范围与责任

agent-core 负责端口及范围对象、能力校验、路径解析、受保护的读取 / 列举适配、调用生命周期和安全结果。JiuwenSwarm / AgentServer 负责可信主体、实时业务授权、目录部署、平台映射、旧目录迁移和实际文件系统边界。

本读取 Rail 只新增 `read_file`、`list_files`。它不注册写入、编辑、Shell、CLI、MCP 或上传能力，也不清空其他配置贡献的工具；不能将“只注册两个读取工具”理解为整个 Agent 已被限制成只读沙箱。

本特性不实现 PA-12 历史窗口归档检索、PA-15 写意图、PA-16 文件修改与写冲突、PA-18 未知效果查证、PA-22 上下文来源失效，也不负责查群成员、解析 Feishu 身份、上传文件或发消息。办公文件向群成员交接仍走 PA-08 候选输出和宿主投递；文件读到或保存成功不表示任务完成或群内可见。

## 3. 设计约束、开工条件与交付关系

### 3.1 最小硬前置与独立验证

- **开工硬前置：** 沿用开发计划的 PA-01，使用 Execution 身份和运行端口契约；PA-15、PA-16 不是只读组件开工前置。
- **装配条件：** `enabled_features` 含 `workspace_read`、`enable_sys_operation=True`、`PersistentPorts.workspace_access` 存在且 `resolve_read_scope` 为异步方法。配置和调用身份须满足 S_07。
- **独立验证条件：** 真实本地临时文件系统、Agent Session 和构造对象；宿主授权、底层工具及存储可以使用明确标识的测试替身。组件测试不要求真实群聊、Feishu 或生产授权服务。
- **独立验证入口：** 第 8 节四组已有单测及公共导入检查；没有独立前端，前端验收不适用。

`PersistentPorts.validate()` 只检查端口形状和存储类型；可选 `workspace_access` 即使未开启能力，只要提供也会检查异步方法。构造不查询授权端口或窗口后端，运行时每次读取才查询授权。工厂返回原生 `DeepAgent`，不启动业务执行。

### 3.2 并行开发与联合交付

PA-14 只读组件可与 PA-15 意图记账并行推进。PA-16 的开工仍依赖 PA-14、PA-15 的相应产物；本项已有测试不能替它们完成验收。


PA-14 独立只读交付须补齐公共入口 / 工具说明缺口，并验证真实宿主范围及实际工具链。持续使用可变或可撤权内容时，还须按开发计划的开放条件联调 PA-22；逐次文件鉴权不能证明已经进入窗口或派生摘要的旧内容已被撤回。

### 3.3 宿主必须成立的前提

宿主必须从可信身份和当前授权事实生成范围，落实原 Request 的启动上限、来源限制和当前授权收紧；组件不自行解释 `startup_scope` / `source_scope` 的业务含义。`policy_revision` 须关联本 Execution 的策略，不能用当前时间或 Agent `updated_at` 冒充，也不能仅复制 Execution 字段来证明查询结果新鲜。

范围对象目前不校验根目录的绝对性、布局包含关系或私有目录与 Session ID 的业务映射。宿主须提供稳定的绝对根路径，保证 `allowed_roots` 和当前 Session 根是实际获授权资源，排除凭证、MCP 配置、运行状态和归档。`current_session_root` 不是纯诊断字段：在 allowed 范围中会被路径策略额外视为可读根。

包装器在本进程使用 `exists`、`realpath` 和 `stat`。这些本地路径须与 SysOperation 后端访问同一文件系统视图；不能据此承诺远程或容器文件系统映射已自动适配。真实授权源、平台 Session 映射与目录布局仍待宿主实现和联调，不影响已有组件核对，但影响整项交付。

## 4. 总体方案与设计取舍

### 4.1 调用流程

每次工具调用重新取得授权，范围不缓存成跨 Session 或永久授权。路径检查是对既有权限链的补充；宿主 allowed 不代表原生 allow / ask / deny 已通过，直接调用包装器也不能证明执行了完整安全 Rail 链。

```mermaid
flowchart TD
    A["模型提供逻辑相对路径"] --> B["WorkspaceAccessPort：解析当前调用授权"]
    B --> C{"范围形态、身份、策略是否匹配？"}
    C -->|否或端口异常| U["unknown；不委托底层工具"]
    C -->|是| D{"授权状态"}
    D -->|unknown| U
    D -->|forbidden| F["forbidden；不委托底层工具"]
    D -->|allowed| E["词法允许根 / 私有边界检查，再检查 realpath"]
    E -->|越界或非法路径| F
    E -->|通过| G{"已授权目标是否存在？"}
    G -->|否| N["not_found"]
    G -->|是| H["委托 Harness ReadFileTool / ListDirTool"]
    H --> I["成功：逻辑路径、来源、观察版本、完整性"]
    H --> J["失败：not_found / unavailable 安全结果"]
```

图表示包装器内的调用顺序，不表示授权、读取和版本观察之间存在事务，也不包含完整原生权限 / 确认及 PA-15 事件链。

### 4.2 关键决策

| 决策 | 选择与依据 | 代价和成立条件 |
| --- | --- | --- |
| D-01 显式能力门控 | 默认 `enabled_features={construction}`；开启 workspace_read 才加读取 Rail，复用父 Spec 装配 | 必须提前提供 SysOperation 和端口；未开启不自动提供本保护 |
| D-02 宿主逐次授权 | agent-core 只消费不可变范围；宿主保留业务身份、渠道和资源判定 | 每次工具调用多一次授权查询；宿主须解决新鲜度和可信映射 |
| D-03 两层路径检查 | 先词法允许根 / 私有边界，再 realpath 边界，禁止模型任意主机路径 | 不提供 OS 沙箱或防检查后替换的原子文件打开 |
| D-04 包装原生文件工具 | 复用 ToolCard、读取格式及 SysOperation，补充结果来源和安全失败 | 继承读取上限、渲染和内部缓存行为；工具说明尚与相对路径约束冲突 |
| D-05 观察版本与读取完整性分开 | 返回 stat 摘要和显式范围标记，不虚构分页或写冲突令牌 | 不是内容快照；默认 complete 不能证明已覆盖底层截断前的全文件 |
| D-06 宿主迁移不侵入核心 | 目录初始化、旧路径迁移和平台 SDK 留在 JiuwenSwarm | 真正交付还须跨仓适配；历史组件位置不能冒充当前源码 |

### 4.3 拒绝的方案及原因

| 候选方案 | 排除原因 |
| --- | --- |
| 只按 workspace_root / 路径前缀授权 | 无法表达主体、Session 私有范围和动态业务授权 |
| 将 agent_id、owner_user_id、channel_chat_id 或同项目根当作凭证 | 配置归属、渠道定位与本次资源授权不同；共享 Agent 不授予跨 Session 草稿访问 |
| 构造时解析一次授权后复用静态范围 | 无法反映两个工具调用间的授权变化；应逐次取得当前范围 |
| 复制旧 agent_workspace.py 或整套 Persistent Runtime | 会把平台 SDK、目录产品约定、生命周期和渠道职责带入 agent-core |
| 重写 ReadFileTool / ListDirTool | 分叉现有格式、底层操作和维护路径，本项只需调用级保护 |
| 用 not_found 掩盖 forbidden / unknown | 混淆授权与存在性，可能泄露目标状态或误导后续处理 |
| 本阶段一并开放写入，或用读取成功证明可恢复 | 写入还需 PA-15、PA-16；只读来源和版本不证明写效果、交接或崩溃恢复 |

最后一项不表示读取没有工具事件：PA-15 接入后，正式执行中的只读调用也可产生 `tool.completed`，具体见第 5.6 节。

## 5. 详细设计与当前实现边界

### 5.1 模块分工与不变量

沿用 S_04 的 I-1～I-5：逐次授权、私有范围隔离、逻辑与真实路径受控、安全失败、只读适配边界。范围可信性由宿主负责，调用绑定由 S_07 负责，权限 / 确认由 Harness 负责，事件分类由 S_08 负责；每一层通过均不能替代其他层。

### 5.2 授权端口与范围数据

```python
async def resolve_read_scope(execution: ExecutionContext) -> WorkspaceReadScope:
    ...
```

`WorkspaceAccessPort` 为运行时可检查的 Protocol；`WorkspaceReadScope` 为 `frozen=True, kw_only=True` dataclass，不进入可序列化 Spec，不持有 Session、锁或取消状态。完整字段契约见 S_04，关键消费方式如下。

| 字段组 | 代码中的校验与消费 |
| --- | --- |
| status | 只允许 allowed / forbidden / unknown；路径解析先处理状态，unknown 不放行 |
| agent_id、session_id | 非空字符串，必须与 ExecutionContext 相同 |
| principal_ref | 可选，提供时必须非空并与 ExecutionContext 相同；省略不会触发主体等值检查，不代表宿主可省略主体授权 |
| workspace_root、allowed_roots | 字符串 / Path 转换为 Path，根集合转为 tuple；不查询文件系统，不验证业务授权或布局 |
| private_sessions_root、current_session_root | 字段须传入，可为 None；私有保护依赖宿主正确提供；allowed 时当前根即使不在 allowed_roots 中仍可读 |
| source_ref、policy_revision | 非空字符串；来源拼接逻辑路径，策略版本必须匹配 ExecutionContext |
| reason | 可选字符串，留作宿主诊断；包装器不直接交给模型 |

`validate_read_scope` 拒绝错误返回类型、Agent / Session 错配、提供的主体错配或策略错配；包装器把这类异常和端口异常转换为 unknown。相等的策略字符串只证明调用关联，不证明授权服务已经检查当前权限。

### 5.3 配置、路径与注册生命周期

`PersistentBuildContext.validate()` 校验能力依赖；`PersistentAgentSpec.resolve_parts()` 在父装配后再次检查并添加 `PersistentWorkspaceReadRail`。Rail priority 为 100，在 init 时用当前 SysOperation、语言和 Agent ID 创建两个包装器，注册到 AbilityManager；重复 init 不再添加，uninit 按工具名移除本 Rail 注册的能力并清空列表。调用 owner、构造失败及执行清理遵循 S_07。

工具沿用原 ToolCard：`read_file` 的路径键为 `file_path`，范围参数为 `offset` / `limit`，PDF 可使用 `pages`；`list_files` 的路径键为 `path`，缺省为 `.`，支持 `show_hidden`。包装器不另定义参数 Schema，stream 通过一次 invoke 交出一份 ToolOutput，并非底层内容逐块流式读取。

`resolve_read_path` 当前按以下规则执行：

1. 非字符串、NUL、POSIX 绝对路径、Windows 驱动器路径、UNC / 根路径及任何 `..` 段拒绝；反斜杠转换为斜杠，移除空段和 `.` 段。空字符串按 `.` 归一化；缺失 read_file 路径不会因此自动补为根。
2. 从 workspace_root 拼接词法候选。若处于 private_sessions_root 内且不处于 current_session_root 内，拒绝；再要求候选处于 allowed_roots 或当前 Session 根。
3. 对候选和各根做 realpath，重复相同的私有与允许根检查，阻止静态符号链接逃逸。
4. 保留请求的规范逻辑路径，生成 `source_ref.rstrip('/') + '/' + relative_path`；根路径不追加 `/.`。只有内部委托使用真实路径。

路径检查不硬编码 `sessions/<session_id>`，也不从目录名推导授权。提供 `current_session_root` 即代表宿主授予 allowed 状态下的本 Session 读取；未授权时应返回 forbidden / unknown，不能只清空 allowed_roots 后仍返回 allowed 和当前根。

### 5.4 失败状态与存在性检查

失败返回 `ToolOutput(success=False, data={status: ...}, error=固定安全说明)`；不回传原后端 error、端口异常或 scope.reason。

| status | 触发条件 | 当前边界 |
| --- | --- | --- |
| forbidden | scope 明确拒绝，非法路径，词法 / 真实路径越界或其他 Session 私有路径 | 不委托底层读取；词法拒绝发生在目标 exists / stat 前 |
| unknown | scope 未知，宿主异常，返回类型 / 身份 / 策略错配，路径解析的非预期异常 | 不委托底层读取；授权状态未知时不进入路径文件系统处理 |
| not_found | 授权后 `Path.exists()` 为 false，或底层失败后复查为 false | `_target_exists` 将 OSError 也视为 false，因此不是严格的 ENOENT 分类 |
| unavailable | 底层异常 / success=False 且目标仍存在，或返回对象不是 ToolOutput | 底层大小、格式等具体错误也可能被折叠；不暴露主机错误细节 |

成功 ToolOutput 的 data 若为 Mapping 则复制；None 变为空对象，其他值包装为 content。不能把所有非字典 data 都写成“非法后端形态”。检查 realpath 会涉及文件系统路径解析，不能把“不委托后端读取”扩大为“所有越权路径都完全无文件系统触碰”。

### 5.5 成功结果、渲染和观察版本

保留 Harness 内容或 `files` / `dirs` 数据，并补充以下字段。

| 字段 | 当前语义 |
| --- | --- |
| file_path / path | 工作空间逻辑相对路径，根为 `.` |
| source_refs | 单个引用，由宿主 source_ref 和请求逻辑路径生成；列表引用目录，不为每个条目另建授权来源 |
| version | 底层读取成功后 stat 的文件类型、大小、mtime_ns、ctime_ns 拼接值的 SHA-256；stat 失败为 None |
| status / completeness | read_file 非零 offset 或非 None limit 为 partial / partial；其余为 ok / complete；list_files 始终为 ok / complete |
| next_cursor | 固定 None；没有读取 / 列举游标协议 |
| content、line_count 或 files、dirs 等 | 原工具的数据，沿用格式、多模态处理和读取限制 |

partial 只按调用参数判定，不核对实际全文件覆盖。底层 ReadFileTool 默认最多 2000 行，还存在大小及内容类型限制；PDF pages 选择也不参与包装器 partial 判定。因此 complete 表示当前包装器未标记显式行范围，不是不可截断的全文件或历史完整性保证。ListDirTool 分别取得文件与目录名称、按名称排序，默认隐藏点号开头条目；两次列举不是目录快照。

路径清理递归处理 data 中的 `file_path`、`path`、`source_path`、`target_path`，只将匹配本次目标绝对路径的值换为逻辑路径；content、extracted_content、long_term_memory 字符串替换本次目标的原路径及斜杠拼写。其他路径、任意正文秘密和未知字段没有通用脱敏保证。包装器沿用底层 `render_for_llm`，尤其 list_files 默认渲染只是目录 / 文件名称；结构化来源和版本虽在 ToolOutput 中，也不能宣称一定展示到模型文本里。

version 在读取后观察，与返回正文不在同一个原子快照内；文件可在授权、解析、读取和 stat 之间变化。它不是内容哈希、条件更新令牌、持久事实或写冲突检测，不能据此自动恢复或授予下一次访问。后续 Execution 的来源依赖、更新和撤权传播由 PA-22 负责。

### 5.6 状态、副作用与相邻特性

PA-14 包装器不自行写 WindowStore、会话状态记录或执行日志，不产生写意图或写 operation_id，也不改 CommitPort 的契约。但复用的 ReadFileTool 会更新 Harness 进程内读取状态登记，供其写 / 编辑保护使用；“只读”指不修改办公文件，不表示执行完全没有内存状态变化。

当前 Spec 同时装配 PA-15 的 `PersistentToolIntentRail`。正式执行中 `read_file`、`list_files` 精确命中只读白名单，不记 tool.intent；通过 dispatch 后若有 emitter，最终调用结果仍可记 tool.completed，只读 operation_id 为 None。低层无 emitter 的白名单调用不产生持久事件。白名单不检查实现类，不能将它当作业务授权或保证同名自定义工具安全。

重试沿用原生 ToolCallResilienceRail，并由 PA-15 限制为 ToolCard 明确 `idempotent=True`；本项没有新重试循环，也不因只读分类自动赋予幂等声明。确认、停止、取消和执行日志可靠性引用 S_07 / S_08 及正式入口契约；成功读取不改变 Request 完成与投递判断。

### 5.7 关键类、函数与工具接口定义

以下补充 2026-10-12 当前实现，模块前缀为 `openjiuwen.harness.persistent_agent`。WorkspaceReadScope / WorkspaceAccessPort 列在外层 `__all__` 中，但文档重写时的导入失败属于目标分支修正前的历史结果，见第 8～9 节；内部工具有模块 `__all__` 不等于成为外层公共 API。

| 类 / 定义来源 | 变更、关系与构造定义 | 关键属性、作用域与资源责任 |
| --- | --- | --- |
| [workspace.access.WorkspaceReadScope](../../../../../../openjiuwen/harness/persistent_agent/workspace/access.py) | 新增 frozen、kw_only dataclass，完整字段构造见第 5.2 节及源码 | 必传 status、agent_id、session_id、workspace_root、allowed_roots、private_sessions_root、current_session_root、source_ref、policy_revision；principal_ref / reason 默认 None。构造归一化 Path / tuple，不访问文件系统；每次读取由宿主重新返回 |
| [workspace.path_policy.ResolvedWorkspacePath](../../../../../../openjiuwen/harness/persistent_agent/workspace/path_policy.py) | 新增内部 `@dataclass(frozen=True, slots=True)` | 必传 `path: Path`、`relative_path: str`、`source_ref: str`；组合后端真实路径与模型可见逻辑引用，不向模型公开 path |
| [workspace.path_policy.WorkspacePathError](../../../../../../openjiuwen/harness/persistent_agent/workspace/path_policy.py) | 新增内部 ValueError 子类；`__init__(self, status: PathDecisionStatus, reason: str = "workspace path is not readable")` | status 为 forbidden / unknown，原因使用安全说明；由路径函数抛出、包装工具转成安全 ToolOutput |
| [tools.workspace_read._PersistentWorkspaceReadTool](../../../../../../openjiuwen/harness/persistent_agent/tools/workspace_read.py) | 新增内部 Tool 子类；`__init__(self, *, base_tool: Any, execution: ExecutionContext, workspace_access: WorkspaceAccessPort) -> None` | 组合 `_base_tool`、固定 `_execution` 与 `_workspace_access`，复用底层 Card；无授权缓存，每次 invoke 授权 |
| [PersistentWorkspaceReadTool / PersistentWorkspaceListTool](../../../../../../openjiuwen/harness/persistent_agent/tools/workspace_read.py) | 新增内部包装类，均继承上述基类及构造器 | Read 的 `_path_key="file_path"`、缺省路径 None；List 的 `_path_key="path"`、`_default_path="."`。分别包装 ReadFileTool / ListDirTool，只开放模型已有只读参数 |
| [workspace.file_access.PersistentWorkspaceReadRail](../../../../../../openjiuwen/harness/persistent_agent/workspace/file_access.py) | 新增内部 DeepAgentRail 子类；`__init__(self, execution: ExecutionContext, workspace_access: WorkspaceAccessPort) -> None` | execution / workspace_access 固定，tools 初始空 list、priority=100；首次原生初始化构造两包装工具并注册，uninit 移除能力并清空 tools |

| 关键方法 / 完整源码签名 | 输入输出、调用条件及异常 / 副作用 |
| --- | --- |
| `WorkspaceReadScope.__post_init__(self) -> None` | 构造后校验形状并转换 Path / tuple；错误为 CONTEXT_PARAM_ERROR；不证明目录授权或当前存在 |
| `async _PersistentWorkspaceReadTool.invoke(self, inputs: Mapping[str, Any] \| None, **kwargs: Any) -> ToolOutput` | 先取逻辑路径、每次授权、路径校验、exists，再委托底层；只替换副本中的路径键，kwargs 透传。普通授权 / 后端异常按第 5.4 节转安全状态，底层成功按第 5.5 节装饰 |
| `async _PersistentWorkspaceReadTool.stream(self, inputs: Mapping[str, Any] \| None, **kwargs: Any) -> AsyncIterator[ToolOutput]` | 首次迭代执行同一 invoke，产出一个结果；没有第二套绕过授权的流式读取 |
| `_PersistentWorkspaceReadTool.render_for_llm(self, output: Any) -> str`（同步） | 有底层 renderer 时委托，否则调用 Tool 默认渲染；结构化来源 / 版本不保证进入模型文本 |
| `PersistentWorkspaceReadRail.init(self, agent) -> None` / `uninit(self, agent) -> None`（同步） | 原生 Rail 初始化 / 卸载调用；init 重复且 tools 非空时返回，缺 sys_operation 为 CONTEXT_PARAM_ERROR；uninit 移除能力，不能据此宣称完整后端资源或所有 Runner 注册都已释放 |

关键独立函数均为本特性新增内部函数，定义如下。路径检查既区分词法路径，也使用真实路径防止静态符号链接越界；没有承诺授权到实际读取之间的原子性。

| 函数 / 模块与完整签名（同步） | 输入、返回值、异常及副作用 |
| --- | --- |
| [access.validate_read_scope](../../../../../../openjiuwen/harness/persistent_agent/workspace/access.py)：`validate_read_scope(scope: WorkspaceReadScope, execution: ExecutionContext) -> WorkspaceReadScope` | 复核返回类型、Agent / Session、可选 principal 及 policy_revision；有效时返回原 scope，错配为 CONTEXT_PARAM_ERROR；不比较所有 Execution 字段、不查询授权 |
| [path_policy.resolve_read_path](../../../../../../openjiuwen/harness/persistent_agent/workspace/path_policy.py)：`resolve_read_path(scope: WorkspaceReadScope, requested_path: str) -> ResolvedWorkspacePath` | 只接受工作空间相对路径；失败抛 WorkspacePathError；realpath 涉及路径解析，函数不委托内容读取或目标 exists / stat |
| [path_policy.observe_version](../../../../../../openjiuwen/harness/persistent_agent/workspace/path_policy.py)：`observe_version(path: str \| os.PathLike[str]) -> str \| None` | 读取成功后观察 stat 元数据，返回 SHA-256 版本；OSError 返回 None；不散列正文，也不是条件写令牌 |
| [workspace_read._logicalize_path_metadata](../../../../../../openjiuwen/harness/persistent_agent/tools/workspace_read.py)：`_logicalize_path_metadata(value: Any, absolute_path: Any, relative_path: str, key: str \| None = None) -> Any` | 递归复制 Mapping / list / tuple，将指定路径键及 content 中匹配目标的路径替为逻辑路径；规则范围见第 5.5 节，不提供任意秘密脱敏 |

宿主授权接口完整定义为：

```python
@runtime_checkable
class WorkspaceAccessPort(Protocol):
    async def resolve_read_scope(self, execution: ExecutionContext) -> WorkspaceReadScope:
        ...
```

定义来源为 [workspace/access.py](../../../../../../openjiuwen/harness/persistent_agent/workspace/access.py)，宿主实现通过 PersistentPorts.workspace_access 注入，再由 Spec.resolve_parts 传入 Rail / 包装工具；构造仅检查异步方法形状。调用方每次读取 await 当前授权决定，不把上次 scope 缓存为授权；端口不读取文件。抛异常、类型或身份错配统一转 unknown，不把宿主异常细节透出。接口没有超时默认值、跨读取幂等保证或撤权原子锁。

模型可见接口仍是 `read_file` 与 `list_files`：完整 ToolCard 参数 Schema 复用 [ReadFileTool](../../../../../../openjiuwen/harness/tools/filesystem.py) / [ListDirTool](../../../../../../openjiuwen/harness/tools/filesystem.py)，包装器不新增让模型指定 Agent / Session / 宿主根目录的参数。invoke 成功返回 ToolOutput，安全失败状态及部分结果定义见第 5.4～5.5 节；每次重复调用都重新授权及读取，可得到新内容和版本。读取工具的内部状态变化、意图分类及清理由第 5.6 节与 F_03 / F_15 衔接。

