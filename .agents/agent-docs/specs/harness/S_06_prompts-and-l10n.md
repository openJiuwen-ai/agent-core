---
title: S_06 Prompts 与 i18n
author: yangzequ
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_06_prompts-and-l10n
type: S
modules:
- openjiuwen/harness
files: []
author_email: yangzequ1@huawei.com
---

# S_06 Prompts 与 i18n

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/harness/prompts/`（67 文件） |
| 最近一次修订日期 | 2026-12-05 |
| 关联 feature | [F_26 Prompt Attachment Agent Loop 事件接入](../../feature-impl/F_20261107_prompt-attachment-event-agent-loop.md) |

## 范围 / 边界

本规约定义 harness 的 prompt 子系统：语言解析、prompt 装配、sections、附件、清洗、
report。`prompts/` 67 文件是 DeepAgent 的"输入面"，只定义契约，具体文案在语言模板里。

具体覆盖：

- `prompts/__init__.py` 的导出面：`SUPPORTED_LANGUAGES` / `DEFAULT_LANGUAGE` /
  `resolve_language` / `resolve_mode` / `PromptMode` / `PromptSection` / `PromptReport` /
  `SystemPromptBuilder` / 附件族 / sanitize 族。
- `SystemPromptBuilder`（`prompts/builder.py`）：mode 过滤 + sections 装配。
- `prompts/sections/` 20 个 section 模块。
- 附件机制 `PromptAttachmentManager`（`prompts/prompt_attachment_manager.py`）。
- 清洗 `sanitize_path` / `sanitize_user_content`。

不在本规约范围内：
- 具体 section 的文案内容 —— 语言模板文件。
- `resolve_language` 的消费方（factory / rails）—— `S_01` / `S_04`。
- team 侧 prompt（`agent_teams/prompts/`）—— 另一子系统。

## 不变量

1. **语言解析唯一**：`resolve_language(config_language=None)` 优先级
   `config 参数 in SUPPORTED_LANGUAGES` > `AGENT_PROMPT_LANGUAGE 环境变量` > `DEFAULT_LANGUAGE`。
   `DEFAULT_LANGUAGE` / `SUPPORTED_LANGUAGES` 在 `prompts/builder.py` 定义。
2. **mode 解析唯一**：`resolve_mode(config_mode=None)` 从配置解析 `PromptMode`；
   非法值回退 `PromptMode.FULL`。`PromptMode` 值：`FULL` / `MINIMAL` / `NONE`。
3. **`SystemPromptBuilder` 是 prompt 装配唯一入口**：`build() -> str` 产出完整 system prompt；
   `build_report() -> PromptReport` 产出分节诊断（每节名称/字数/hash）；`_get_sections_for_build`
   按 mode 过滤。MINIMAL 模式只保留 `IDENTITY` / `SAFETY` 等白名单节（`_MINIMAL_SECTIONS`）。
4. **sections 是唯一内容单元**：`prompts/sections/` 每模块定义一个 section（identity /
   safety / skills / memory / goal / todo / task / workspace / agent_mode / subagent_tools /
   session_tools / task_completion / progressive_tool_rail / heartbeat / coding_memory /
   compression_recall / external_memory / context / offload / reload）。
   新增 section = 新模块 + 注册进 builder。
5. **附件机制契约**：`PromptAttachment`（pydantic）是附件单元；`PromptAttachmentKind` 区分类型；
   `origin` 默认是 `{ "kind": "engine" }`，可显式提供 hook/plugin 的产生事件；
   `PromptAttachmentManager.bind_context(ctx)` 返回 `PromptAttachmentContextWriter`，按 session
   + section 落库 `add_section` / `clear_section`；`hash_rendered` / `hash_prompt_attachment`
   是内容指纹（sha256），且 `origin` 不参与 attachment 状态 hash。
6. **清洗唯一**：`sanitize_path(path)` 清洗路径字符串；`sanitize_user_content(content, max_len=2000)`
   截断用户内容。任何透传给 LLM 的用户内容必须先过这两道。
7. **`prompts/__init__.py` 的 `__all__` 是契约**；`from openjiuwen.harness.prompts import sections`
   暴露子包供引用（`# noqa: F401` 刻意）。

## 接口契约

```python
def resolve_language(config_language: Optional[str] = None) -> str
def resolve_mode(config_mode: Optional[str] = None) -> PromptMode

class PromptMode(str, Enum):
    FULL = "full"
    MINIMAL = "minimal"
    NONE = "none"

class SystemPromptBuilder(BaseSystemPromptBuilder):
    def build(self) -> str
    def build_report(self) -> PromptReport

def sanitize_path(path: str) -> str
def sanitize_user_content(content: str, max_len: int = 2000) -> str

class PromptAttachmentKind(str, Enum): ...
class PromptAttachment(BaseModel): ...
class PromptAttachmentUpdate(BaseModel): ...
class PromptAttachmentManager:
    def bind_context(self, ctx: Any) -> PromptAttachmentContextWriter
    async def add_section(self, ...) -> None
    async def clear_section(self, *, session_id: str, section: str) -> int
    async def get_by_id(self, prompt_attachment_id: str, *, session_id: str | None = None) -> PromptAttachment | None
    async def update_by_id(self, prompt_attachment_id: str, update: PromptAttachmentUpdate) -> PromptAttachment

class PromptAttachmentContextWriter:
    async def add_section(self, ...) -> None
    async def add_from_prompt_section(self, ...) -> None
    async def clear_section(self, section: str) -> int
```

`add_section()` 与两个 context writer 写入方法接受可选 `origin`；不传时保持 engine
默认值。`PromptAttachmentManager` 可选接收 live `ExtensionEventBus`，但 bus 不是
`PromptAttachment`、`DeepAgentConfig` 或 `DeepAgentSpec` 的序列化字段。

错误 / 返回语义：

- `resolve_language` 未知语言 → 回退 `DEFAULT_LANGUAGE`（不抛）。
- `resolve_mode` 非法 mode → `PromptMode.FULL`（不抛）。
- `PromptAttachmentManager.get_by_id` 未找到 → `None`；`update_by_id` 找不到 → 抛。
- `PromptAttachmentContextWriter.add_section` 无 session → 抛（`_require_session_id`）。

## 数据结构

### PromptSection（核心字段）

| 字段 | 语义 |
|---|---|
| `name` | section 名（`SectionName` 枚举，如 `IDENTITY` / `SAFETY`） |
| `content` | 渲染后文本 |
| `language` | 语言标签 |
| priority / order | 装配顺序（builder 侧） |

### PromptAttachment（事件相关字段）

| 字段 | 语义 |
|---|---|
| `kind` | attachment 类型，事件输入映射到 `type` |
| `content` | attachment 原文，事件输入映射到 `text` |
| `origin` | 产生通道：`engine`，或带上游事件名的 `hook` / `plugin`；默认 engine |
| `metadata` / `source` / `section` / `priority` / `content_kind` | 作为事件 `detail` 快照；不改变原有 renderer 语义 |

### prompt 附件生命周期

| 阶段 | 组件 | 说明 |
|---|---|---|
| 创建 | `PromptAttachment` + `PromptAttachmentUpdate` | 附件负载 + 更新描述 |
| 指纹 | `hash_prompt_attachment` / `hash_rendered` | sha256 内容指纹，供去重/变更检测 |
| 落库 | `PromptAttachmentManager.add_section` / `clear_section` | 按 session_id + section 组织 |
| 读取 | `get_by_id` / `update_by_id` | 单附件读/改 |
| 注入 | `PromptAttachmentContextWriter` | 绑定 ctx 后直接写 section |

### prompt.attachment Agent Loop 阶段

`sync_to_context()` 在原始 snapshot/delta changed 集合确定后、renderer 和
`context.add_messages()` 之前，为每个候选异步触发一次 `prompt.attachment`。有 bus 时批内
并发、收集结果保持原候选顺序；没有 bus 时直接走旧路径，不创建事件任务。事件输入是
独立只读 DTO，handler 可改写 `text`，返回 `text=None` 时省略本次渲染片段。

Agent Loop（含进程内 Team 成员）调用 `sync_to_context(context, session_id, agent_id=...)` 时
传入当前 Agent Session 的身份。事件输入和上下文使用同一 `agent_id`，直接调用管理器可省略该参数。

事件改写后的文本写入本次 history `UserMessage`，但 history metadata 中的 state 仍按原始
attachment 内容计算，因此改写不会制造新的 delta。异常 attachment 回退原文，取消继续向
调用方传播；只有整批事件完成后才写入 history。没有用户或内置 handler 时由 CORE 原样透传。

启用 `group_after_user_message` 时，ReAct 先写入用户输入，等 `before_model_call` Rails
完成后再同步附件。完整快照和后续增量按项目与记忆、运行时与任务、工具与技能的顺序
写入最多三条消息，每组复用既有的 Section 排序和包装。空组省略，分组超过原有整批正文上限时
回退为一条。分组消息携带同一批次标识。历史基线缺失或只保留批次的一部分时，从当前有效的
全部 Section 重建完整快照。历史基线完整时只追加变化和移除说明。限长渲染优先为整份移除说明保留空间。
移除说明超限时终止该批写入，保留原历史基线。未启用分组的调用方沿用
原有写入时机和单条消息格式。

摘要压缩确实替换上下文后，`context.compression_state` 的发送路径记录压缩操作 ID。
启用分组的会话按该 ID 建立新附件基线，即使历史仍保留上一批附件。正式请求从当前生产者恢复
完整内容，技能和延迟工具目录由原 Rail 重新生成全量。最终窗口只投影当前压缩后的有效附件，
重建回调只在本次请求的准备阶段有效。已压缩窗口的快照恢复允许一次额外准备。补写的快照绑定当前压缩 ID，
该次重建跳过读取窗口时可能改写上下文的处理器，再投影和校验附件。下一次普通请求照常运行上下文处理器。
重建或写入再次失败时保留原因并终止请求，最终窗口仍缺快照时也终止请求。普通增量同步失败仍记录告警。
用量预览只读，卸载、失败和无变化的压缩不切换基线。

启用技能目录附件时，`SkillUseRail` 在提交后保存实际展示的目录基线，供
`skills.runtime_changes` 计算新增、移除和同名摘要更新。当前目录为空时撤下旧附件。会话历史
无法提供目录基线时，重新按当前可见技能与预算生成 `skills.catalog`，保留适用的演进经验。
工具加载使用原有的会话技能基线。

## 与其它 spec 的关系

- 工具描述模板归属 `prompts/tools/` —— `S_05`；本节只锚定装配机制。
- rail 注入 / 移除 section（`heartbeat_rail` 等）消费 `SystemPromptBuilder` —— `S_04`。
- `resolve_language` 在 `factory.py` / `extension_resolver` 中消费 —— `S_01` / `S_13`。
- session 工具 section（`session_tools.py`）与 `SessionToolkit` 配套 —— `S_05`。
- 附件按 session 落库的 session 语义 —— `S_02`。

## 共享英文规则的原地维护

安全、工具发现、协作和上下文恢复等英文规则直接维护在原 section 模块；不存在额外的 brief 配置、构造开关或替换 Rail。已有 FULL / MINIMAL / NONE 仍只负责原来的 section 装配范围。各共享消费者采用同一套英文规则；除 Todo 规则随接口迁移外，中文规则和动态路径、目录更新、宿主 extension_content 及 section 的优先级保持原契约。

工具描述由原 metadata provider 生成；模型视图不再维护第二套描述。调用方依旧通过语言参数选择中英文。首次目录和后续 snapshot / delta 均保留工具用途与限制，更新及卸载语义不变。

Todo 的中英文规则均使用 todo_write，并从运行时 todo_snapshot 读取当前状态。输入、冲突及迁移约束统一见 [S_05 工具契约](S_05_tools-contract.md)，此处不重复维护。
