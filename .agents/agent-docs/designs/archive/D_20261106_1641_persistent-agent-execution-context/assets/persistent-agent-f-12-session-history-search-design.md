---
title: Persistent Agent F_12 历史设计输入
type: reference
author: yan_zj
author_email: yanzhijun5@huawei.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_12_session-history-search
---

# Persistent Agent F_12 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 上下文、窗口与会话历史。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_12_session-history-search](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_12_session-history-search.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 背景、目标与范围

### 2.1 背景与问题

PA-11 已在 agent-core 组件中实现窗口切换、完整旧窗口归档和可重建的归档索引。PA-12 已在 agent-core 增加 `WindowStore.search`、`list_archives(execution_id)` 过滤和 Persistent 专用 `search_session_history` 工具，使 Agent 能从同一 Session 的旧窗口归档中查找对话证据。组件测试不证明真实 JiuwenSwarm `BaseKVStore` 的持久性、隔离和跨重启行为；这些仍需跨仓验证。

归档内容是一组有顺序的模型消息。一次旧窗口切换到新窗口时，归档记录包含 `old_window_id`、`new_window_id` 以及旧窗口的 `messages`；`window_seq` 表示 Session 内窗口的先后次序。`execution_id` 则记录触发该次归档切换的 Execution，不能当作窗口 ID，也不代表归档里的每条消息都由该 Execution 产生。

### 2.2 目标与关键场景

| 场景 / 触发条件 | 当前行为 | 目标行为 / 可观察变化 |
| --- | --- | --- |
| 模型需要查找本 Session 较早窗口中的一句用户消息或模型回复 | 只能依赖当前窗口或 PA-11 新窗口交接要点；没有归档搜索工具 | 调用 `search_session_history`，获得匹配原文、消息角色和归档窗口来源 |
| 模型需要查找旧窗口中的工具操作及其结果 | 工具调用和结果保存在归档消息中，但不能按关键词查找 | 可搜索工具名称、调用参数和工具结果正文，并区分命中字段 |
| 关键词在所有已归档窗口中都不存在 | 当前没有确定性搜索结果 | 只有所有目标归档均成功扫描后才返回“确定没有匹配” |
| 某份归档读不到或结构损坏 | 当前没有搜索语义 | 返回“未查完”并说明结果不完整；不得把损坏或缺失当作无匹配 |
| PA-18 需要按某次 Execution 找到相关归档 | `list_archives` 目前只能按 Session 列出归档 | 扩展 `list_archives` 支持按归档记录中的 `execution_id` 过滤；这与模型的关键词搜索分开 |

### 2.3 本次范围与非目标

## 4. 总体方案与设计取舍

### 4.1 方案概览

模型调用 Persistent Agent 的只读历史工具。工具使用绑定的 `ExecutionContext` 取得当前 Agent 和 Session，再调用内部 `WindowStore.search`。`WindowStore` 通过 `BaseKVStore.get_by_prefix` 枚举该 Session 的实际归档键值，并与归档索引核对；逐项校验归档正文，再按关键词扫描消息文本字段。索引仅用于导航和完整性核对，搜索结论以实际可读归档为准。命中结果带原始消息片段及窗口来源；归档缺失、损坏或扫描中断时明确返回不完整状态。

PA-18 所需的 `list_archives(execution_id)` 是 WindowStore 的另一项内部查询：它按归档记录中“触发窗口切换的 Execution”过滤归档，不是 `search_session_history` 的输入参数。普通历史搜索不要求模型知道 `execution_id` 或 `window_id`；每条命中会返回归档的 `old_window_id` 和 `window_seq`，说明消息来自哪个旧窗口。

```mermaid
flowchart LR
    M["模型"] -->|"关键词、结果上限"| T["search_session_history\n绑定当前 ExecutionContext"]
    T -->|"agent_id、session_id、关键词"| W["WindowStore.search"]
    W --> I["Session 归档索引\n只负责定位"]
    I -->|"archive_ref / window_seq"| W
    W -->|"逐份读取并校验正文"| A[("BaseKVStore\nSession 归档")]
    W --> R["匹配原始消息字段\n用户 / 回复 / 工具调用 / 工具结果"]
    R -->|"命中 + 窗口来源 / 完整性状态"| T
    T --> M
    P["PA-18 续做逻辑"] -->|"list_archives(execution_id)"| W
```

图中的 `execution_id` 查询只供 PA-18 续做链路定位归档；模型搜索按工具绑定的当前 Session 执行。索引不是正文事实来源；只有已加载、校验的归档消息才参与匹配。

### 4.2 关键决策

#### D-01 搜索边界是当前 Session 的所有旧窗口归档

- 选择与依据：与 PA-12 开发计划一致，搜索范围由当前 `ExecutionContext` 中的 Agent / Session 身份确定；默认遍历该 Session 的已归档窗口。
- 代价与成立条件：搜索成本随该 Session 的归档数量和文本总量线性增长；依赖宿主按 Agent / Session 隔离 `BaseKVStore`，并保证同一 Session 单执行者。
- 实现体现：工具不接收 Agent / Session ID；命中记录返回 `archive_ref`、`old_window_id`、`old_window_seq` 和消息位置。
- 相关候选：按用户提供的 ID 搜索或跨 Session 搜索均会增加身份混淆和越权风险，不采用。

#### D-02 关键词检索原始消息内容，不以摘要作为证据

- 选择与依据：完整旧窗口已由 PA-11 归档；PA-12 验收要求不以摘要替代原文。工具调用和工具结果也是消息历史的一部分，应与用户消息和模型回复一样可检索。
- 代价与成立条件：结果可能包含较长或结构化的工具内容，必须限制输出并标明截断；附件二进制内容无法通过文本匹配覆盖。
- 实现体现：对每条消息的明确文本字段做不区分大小写字面匹配；返回原始来源字段的摘录，不生成模型摘要。
- 相关候选：对话摘要、向量索引和独立全文索引涉及新事实副本、更新与一致性维护，超出 PA-12 本期范围。

#### D-03 把“搜索是否完整”与“返回内容是否截断”分开

- 选择与依据：PA-12 必须区分确定无结果、搜索未完成和失败。返回条数上限导致的摘录展示截断，并不等于归档扫描没有完成。
- 代价与成立条件：结果需分别提供查询完整性和展示截断标记，不能只用一个 `status` 表达两种含义。
- 实现体现：只有完整扫描且无命中才返回 `empty`；扫描不完整返回 `incomplete`；命中数量超过展示上限时仍可返回 `found`，同时设置 `results_truncated=true`。
- 相关候选：把超过展示上限直接报告为“无结果”或“搜索完成且已返回全部命中”都会误导模型，拒绝。

#### D-04 按 Execution 查归档是独立于关键词搜索的内部接口

- 选择与依据：PA-12 计划明确要求 `list_archives` 按 `execution_id` 查归档供 PA-18 使用；该 ID 是触发窗口切换的 Execution 身份，不是窗口身份或每条消息的来源身份。
- 代价与成立条件：调用方必须把当前 Session 身份与目标 `execution_id` 一起传入，且只能在该 Session 的归档集合中筛选。
- 实现体现：扩展 `WindowStore.list_archives(agent_id, session_id, execution_id=None)`；`search_session_history` 不公开 `execution_id` 参数。
- 相关候选：让模型通过 `execution_id` 任意选取历史或把它与 `window_id` 混用，会混淆用途，拒绝。

### 4.3 替代方案与排除理由

| 候选 / 关联决策 | 候选目的与关键差异 | 拒绝或暂缓原因 | 重新评估条件 |
| --- | --- | --- | --- |
| R-01 / D-02 向量或语义检索 | 支持近义表达和概念召回 | 需要向量模型、索引更新与一致性策略；本期验收明确为关键词匹配 | 关键词检索经真实使用证明不足，并有独立需求及索引生命周期方案时 |
| R-02 / D-02 归档摘要 | 降低搜索和返回成本 | 摘要是派生内容，不能代替原文证据；引入摘要生成与更新成本 | 后续作为单独的派生视图能力设计，且仍保留可追溯原文 |
| R-03 / D-03 每个查询只返回有限归档并停止扫描 | 限制单次存储读取量 | 未扫描的归档无法证明“确定没有匹配”；需要游标及跨页快照契约，本期计划未要求 | 实测全量逐份扫描成本不可接受，并先设计安全续查游标与完整性语义 |

## 5. 详细设计

### 5.1 模块责任与关键不变量


### 5.2 关键类与函数设计

#### `WindowStore`

复用 [session_state.py](../../../../../../openjiuwen/harness/persistent_agent/execution/session_state.py) 中现有的内部 `WindowStore`，不新增存储端口或另一套归档管理器。

| 方法 | 目标签名 | 行为 |
| --- | --- | --- |
| `search` | `async def search(self, agent_id: str, session_id: str, query: str, *, limit: int = 50) -> SessionHistorySearchResult` | 从该 Session 的实际归档键值建立扫描集合，核对索引并逐项校验归档；按窗口序号和消息位置从新到旧返回；达到上限后仍继续扫描 |
| `list_archives` | `async def list_archives(self, agent_id: str, session_id: str, execution_id: str | None = None) -> list[RecordWindowArchive]` | 无过滤时返回该 Session 的归档；提供 `execution_id` 时只返回归档记录中该字段相同的项，顺序按 `old_window_seq` 递增 |

索引仅用于导航。搜索枚举 Session 实际归档键值后读取索引并核对集合；结构有效但漏项的索引不能用于宣称“没有匹配”。索引缺失、损坏或漏列仍存在的归档时，从全部可校验归档重建；索引引用了不存在的归档时返回 `incomplete`，不静默抹掉缺口。每条归档使用现有 `_parse_archive` 校验 Agent / Session 身份、归档序号、引用和结构；损坏归档不参与匹配。搜索命中来源中的 `old_window_id` 从已校验归档记录读取，而不是假设索引中有该字段。由于现有 `get_by_prefix` 返回完整键值映射，归档值会在一次后端读取中暂时驻留内存；逐项扫描不等于后端流式读取。

当前 `RecordArchiveIndexEntry` 已含 `archive_ref`、`old_window_seq`、`request_id`、`execution_id`、`created_at`；`RecordWindowArchive` 含旧 / 新窗口 ID 和完整消息。首版不改归档格式，也不要求给索引增加 `window_id`。`execution_id` 的过滤依据是归档本身记录的切换 Execution，不代表消息逐条归属该 Execution。

#### `PersistentSessionHistorySearchTool`

在 `tools/session_history.py` 新增 Persistent Agent 专用只读工具。它绑定构造时传入的 `ExecutionContext` 与 WindowStore，不在工具参数中暴露 Agent、Session 或存储身份。若内部搜索抛出存储异常，不把异常详情、key 或后端内容返回模型；按下文状态映射安全返回。

### 5.3 工具参数与结果契约

工具名固定为 `search_session_history`，输入参数为：

| 字段 | 类型、必填与默认值 | 约束 | 语义 |
| --- | --- | --- | --- |
| `query` | 字符串，必填 | 去除首尾空白后非空，最多 4096 字符 | 对归档消息文本做不区分大小写的字面关键词匹配 |
| `limit` | 正整数，可选，默认 50 | 最大 500 | 最多返回多少条命中；达到上限仍继续扫描，以区分“结果被截短”和“搜索没完成” |

结果至少包含：


工具结果的 JSON 字符数最多 32768；单条摘录最多 2048 字符。实现与测试按这两个上限约束模型可见输出；超出总字符上限时继续缩减命中展示并设置 `results_truncated=true`，不会把展示截断误报成扫描不完整。

每条命中的目标字段如下：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `archive_ref` | 字符串 | PA-11 分配的归档引用 |
| `old_window_id` / `old_window_seq` | 字符串 / 整数 | 这条消息所在的已归档窗口及其 Session 内顺序 |
| `message_index` | 非负整数 | 消息在该归档原始 `messages` 列表中的位置 |
| `role` | 字符串 | 消息角色，如 `user`、`assistant`、`tool` |
| `matched_field` | 字符串 | 命中的原始字段路径，例如 `content[0].text`、`tool_calls[1].function.arguments`、`tool_result.name` 或 `tool_result.content` |
| `tool_name` | 字符串或空 | 命中工具调用或结果时的工具名称 |
| `excerpt` / `excerpt_truncated` | 字符串 / 布尔值 | 原文连续摘录及是否因长度上限截断 |


`status` 的严格含义：



### 5.4 能力注册与只读分类

在 `PersistentAgentSpec.resolve_parts` 中注册保留名称 `search_session_history`，并将它加入 `READ_ONLY_TOOL_ALLOWLIST`，避免只读搜索被写工具意图门禁当成外部写操作。它依赖 Persistent Agent 已有的必需 `window_backend`，不新增 `enabled_features` 开关，不把工具挂到通用 `DeepAgentSpec` 或个人版 Agent。

若调用者配置了同名自定义工具，构造时按现有 Persistent 专用工具惯例拒绝覆盖；PersistentAgent 的工具定义在同一 Request 的 Execution 间保持稳定。工具构造只绑定已有后端，不在构造阶段扫描或读取归档。

### 5.5 正常执行流程


即使达到返回条数上限，仍继续完成归档扫描并确认是否有更多命中，最后通过 `results_truncated` 标记展示省略。这样“搜索完成”与“展示了全部命中”不会混为一谈。

### 5.6 持久化与索引恢复

- 不新增搜索结果持久化、全文索引或向量库。搜索只读归档正文和 Session 状态；索引缺失或失效时仅重建派生 `archive_index`，不改归档正文或 Session 状态。
- `archive_index` 仅作导航和完整性核对，不是消息内容来源。搜索先枚举 Session 下实际归档键值，再扫描已校验归档；索引缺失、结构损坏、重复或漏列现存归档时，从可校验归档重建。
- 搜索不得仅凭索引内容认定其覆盖完整。索引引用的归档在实际归档列表中不存在时返回 `incomplete`，不把该缺口静默当作无历史。
- 每份实际归档通过现有 `_parse_archive` 校验 Agent / Session 身份、序号、引用和结构后才参与匹配；损坏归档不参与匹配。
- `execution_id` 过滤同样以校验后的归档字段为最终依据；索引不是内容来源，也不能成为续做材料的内容来源。
- 不改变 PA-11 的“先归档旧窗口，再提交新活动窗口状态”顺序，也不提供 PA-11 尚未验证的宿主持久性保证。

### 5.7 异常与重试

## 6. 影响面与实施设计

### 6.1 修改点与实施顺序

| 实施项 | 模块 / 文件或符号 | 修改内容与责任 | 必要前置 / 独立验证产物 |
| --- | --- | --- | --- |
| I-01 | `schema/session_record.py` | 增加本 Session 搜索查询 / 命中 / 结果类型；不改 `RecordWindowArchive` 或归档索引版本 | PA-11 归档 DTO 已可用；模型校验和状态语义测试 |
| I-02 | `execution/session_state.py` 的 `WindowStore` | 增加逐份扫描 `search`；扩展 `list_archives` 的 `execution_id` 过滤，校验索引候选与归档正文 | PA-11 WindowStore 组件测试；索引重建、损坏与隔离测试 |
| I-03 | 新增 `tools/session_history.py` | 新增 Persistent 专用 `search_session_history` 只读工具，绑定当前执行身份并限制结果展示 | 工具 Schema、字段提取和安全错误测试 |
| I-04 | `schema/spec.py`、`tools/effect_policy.py` | PersistentAgentSpec 注册保留工具名，并标记为只读；不修改通用 Agent 装配 | 构造 / 工具门禁测试及个人版回归 |
| I-05 | `tests/unit_tests/harness/persistent_agent/` | 覆盖匹配、完整性、隔离、索引重建、执行过滤与个人版不受影响 | 组件测试通过 |
| I-06 | PA 文档 | 已将归档检索契约同步到 `S_03`，并在开发计划记录实现 / 验证证据 | 未修改架构或宿主端口；真实 JiuwenSwarm 验证仍待完成 |

建议顺序：先定稿消息字段提取与状态语义；再实现并测试 `WindowStore` 搜索和 `execution_id` 归档过滤；随后接入 Persistent 专用工具和只读白名单；最后运行 PA 定向测试与个人版回归。真实 JiuwenSwarm 验证使用现有 `BaseKVStore` 接入，不新增 JiuwenSwarm 搜索接口。

### 6.2 文档同步

- **spec：** 已同步 [S_03](../../../../../../openjiuwen/harness/persistent_agent/docs/specs/S_03_context-and-windows.md)，明确搜索字段、Session 边界、结果完整性和 `list_archives(execution_id)` 契约。
- **架构：** 当前不改变模块边界、宿主职责或端口，无需改详细架构；若实现发现必须增加宿主接口，再先重新评审范围。
- **开发计划：** 已将 PA-12 更新为“待验收”并记录组件实现与测试证据；不改变负责人、硬前置或完成数。真实 JiuwenSwarm 后端验证仍未完成。
- **JiuwenSwarm：** 不新增业务 API；宿主继续提供既有隔离、持久的 `BaseKVStore`。真实后端验证属于 PA-11 / 总体验收联调，不由 agent-core 组件测试替代。

## 7. 兼容与迁移

- 不改 PA-11 的 `RecordWindowArchive` 字段、键格式、`archive_index` schema_version 或 Session 状态记录；现有归档无需迁移。
- `RecordArchiveIndexEntry` 当前不含 `window_id`。搜索命中通过读取归档正文取得 `old_window_id`，无需给索引增加窗口 ID。
- 仅 Persistent Agent 构造链新增工具，不改变通用 Harness / 个人版 Agent 的工具列表、工具运行逻辑或历史上下文。
- `list_archives` 的原有无过滤调用保持行为；新增 `execution_id` 参数为可选过滤条件，未传时仍返回当前 Session 全部归档。

### 8.1 验证设计与通过条件

PA-12 的验收标准以[开发计划](../../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md#pa-12-检索本-session-的历史窗口归档)为唯一来源。以下场景验证工具和归档扫描的技术细节。

| 验证 ID | 场景 / 前置状态与输入 | 操作或验证入口 | 预期结果 / 通过条件 | 验证层级与环境 |
| --- | --- | --- | --- | --- |
| F_12-V-01 | 多个归档窗口中，用户消息或模型可见回复包含关键词 | 调用 `WindowStore.search` / 工具 | 返回原文摘录、消息角色、`old_window_id`、`old_window_seq` 和消息位置；不返回摘要代替原文 | agent-core 单元测试 |
| F_12-V-02 | 关键词分别出现在工具名称、工具调用参数和工具返回正文 | 分别调用搜索工具 | 三类字段均可命中，结果标明命中字段和工具名；不把 `reasoning_content` 当作模型回复 | agent-core 单元测试 |
| F_12-V-03 | 两个 Session 的消息含相同关键词 | 从 Session A 执行搜索 | 只返回 A 的归档；模型参数不能覆盖 Agent / Session 身份 | agent-core 单元测试 |
| F_12-V-04 | 全部归档完整且无匹配 | 调用搜索工具 | 返回 `empty` 且 `query_complete=true` | agent-core 单元测试 |
| F_12-V-05 | 索引缺失或损坏，但权威归档可读 | 删除 / 篡改测试索引后查询 | 从归档重建索引并完成搜索；不丢失命中 | agent-core 单元测试 |
| F_12-V-06 | 一个归档缺失、损坏或读取失败；其它归档有可验证命中 | 对指定归档注入故障后搜索 | 返回 `incomplete`，可带已校验部分命中；不得返回 `empty` 或声明查询完成 | agent-core 单元测试 |
| F_12-V-07 | `execution_id=E` 对应同一 Session 的一个或多个换窗归档 | 调用 `list_archives(..., execution_id=E)` | 只返回归档记录中切换 Execution 为 E 的归档；空结果不跨 Session 查找 | agent-core 单元测试 |
| F_12-V-08 | 在普通 / 个人版 Agent 中构造同类 ReAct 流程 | 运行现有单 Agent 工具与 ReAct 回归 | 不注册 PA-12 工具，不改变普通 Agent 行为 | core single-agent 回归 |
| F_12-V-09 | 真实 JiuwenSwarm BaseKVStore 持久化及 Session 隔离 | AgentServer 跨执行、重启后检索 | 归档仍可读且 Session 隔离成立；需记录真实 JiuwenSwarm 版本与后端 | 跨仓联调；当前未执行 |

