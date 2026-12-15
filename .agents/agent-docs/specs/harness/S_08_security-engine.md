---
title: S_08 安全引擎
author: yangzequ
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_08_security-engine
type: S
modules:
- openjiuwen/harness
files: []
author_email: yangzequ1@huawei.com
---

# S_08 安全引擎

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/harness/security/`（宿主契约层，20 文件）、`openjiuwen/harness/rails/security/`；判定引擎 `agent_shield`（`openjiuwen-security` 包，另仓维护） |
| 最近一次修订日期 | 2026-12-14 |
| 关联 feature | F_21_cua-desktop-subagent |

## 范围 / 边界

本规约定义 harness 的安全引擎：权限模型、文件守卫、层级策略、宿主接口。
权限判定引擎在 `agent_shield`（`openjiuwen-security` 包，另仓维护：tiered policy /
file_guard / net_guard / shell AST / meta-tool 展开等判定组件）；core 的 `security/`
只保留宿主契约层（参数/结果适配、allow 合并、落盘与宿主协议），`rails/security/`
是把它挂接到 `S_04` rail 体系的桥。

具体覆盖（core 宿主契约层，经 `agent_shield.tool_permission` 消费引擎）：

- `security/models.py`：`PermissionConfirmResponse`、`ApprovalOverrideEntry` /
  `FileGuardPathEntry` / `FileGuardDefaults` / `FileGuardSection` / `NetGuardSection` /
  `ShellGuardSection` / `SoftDeleteSection` / `PermissionsSection` 等配置与结果形态
  （`PermissionLevel` / `PermissionResult` 由 agent_shield 提供）。
- `security/permission_checks.py`：`check_tool_permission`（判定入口适配）/
  `merge_permission_results`（多结果取最严）/ `fail_closed_permission_callback`。
- `security/approval_rules.py`：外部 allow 合并唯一路径（`merge_*` 系列）。
- `security/patterns.py`：`match_wildcard` / `PathMatcher` 通配匹配与权限落盘
  （`write_permissions_section_to_agent_config_yaml` / `persist_cli_trusted_directory`）。
- `security/host.py`：`ToolPermissionHost` / `PermissionConfirmationRequest` / `PermissionSceneHookInput`
  / `RequestPermissionConfirmationHook`。
- `security/factory.py`：`build_permission_interrupt_rail` 等装配。
- `security/builtin_rules.py`：包内内置权限数据（命令规则 / `sensitive_paths` /
  `net_urls`）的唯一读取入口，数据源 `harness/resources/builtin_rules.yaml`；
  只提供数据，不做 allow / ask / deny 判定。
- `security/permission_key.py` / `shell_path_context.py` / `tool_catalog.py` /
  `literal_shell.py` / `ask_presentation.py`：Manager key 装配、shell 路径上下文、
  工具目录、字面命令解析与确认呈现。
- `security/skill_authorization/`：skill 授权（grant_store / manifest / composer /
  schema / subagent_approval_registry）。
- `rails/security/`：`BaseSecurityRail` / `PermissionInterruptRail` / `SafetyPromptRail` /
  `SecurityRail`（决策类型见 `S_04`）。

不在本规约范围内：
- rail 基类与事件路由 —— `S_04`。
- 工具契约本身 —— `S_05`。
- 权限链路在 `deep_agent.py` 的具体挂点 —— `S_02` / `S_04`。

## 不变量

1. **权限三态唯一**：`PermissionLevel.ALLOW`（直接执行，无需确认）/ `ASK`（弹确认框，用户决定）/
   `DENY`（拒绝执行，返回错误）。任何权限决策最终落到这三态；`severity_to_decision` /
   `strictest` 是把规则 / 多轴折成单态的唯一工具。
2. **`PermissionEngine` 是权限求值唯一入口**：`async check_permission(...)` 返回
   `PermissionResult`；`check_tool_permission_directly` / `evaluate_global_policy_directly`
   是同步直查；`enabled()` 门控；`update_config` / `update_trusted_dirs` / `update_llm`
   运行时可改。
3. **`PermissionsSection` 是权限配置的唯一载入形态**；`update_config` 接受
   `PermissionsSection | dict`；`write_permissions_section_to_agent_config_yaml` 落盘；
   `merge_*_allow_into_permissions` 系列是外部 allow 合并的唯一路径。
4. **文件守卫是独立的第二决策轴**：`FileGuardChecker`（`security/file_guard.py`）基于
   `EffectiveFileGuardConfig` 求值工具访问路径；`normalize_path_guard_config` 是配置归一唯一
   入口（legacy = `_normalize_legacy`，native = `_normalize_native`）；`FileGuardAction` /
   `FileGuardMode` 定义 in 本模块。
5. **外部目录校验**：`ExternalDirectoryChecker.check_external_paths` 校验 shell 命令引用的
   外部路径；`merge_external_directory_allow_into_permissions` 把放行合并回权限。shell AST
   解析（`security/shell_ast.py`）是**唯一**从命令文本抽路径的途径。
6. **层级策略**：`tiered_policy.get_builtin_security_rules()` 从内置 YAML（`resources/
   builtin_rules.yaml` 同类机制）读取规则；`severity_to_decision(severity, permission_mode)`
   把严重度折成 `PermissionLevel`；`_tool_category` 给工具分类（`shell` / `path` /
   `network` / `os_control`，其余工具无类别）。内置规则路径经
   `get_package_builtin_rules_path()` 解析。
7. **宿主接口**：`ToolPermissionHost` 是工具的权限宿主协议；`RequestPermissionConfirmationHook`
   （`PermissionSceneHookInput` → `PermissionConfirmationResult`）是确认回调契约；
   `PermissionConfirmationRequest` 携带确认请求。
8. **到 rail 的桥唯一**：`security/factory.py:build_permission_interrupt_rail(...)` 构造
   `PermissionInterruptRail`；`deep_agent.py` 的 `build_permission_interrupt_rail` 导入路径
   一致。安全 rail 特性（`supported_events` / 静默降级）见 `S_04` 不变量 8。
9. **桌面控制类别 `os_control`**：`toolguard/tool_policy.py` 的 `_OS_CONTROL_TOOLS` 按模型可见名
   列出 cua 桌面工具中的 12 个变更型工具（`click` / `double_click` / `right_click` /
   `move_cursor` / `drag` / `type_text` / `press_key` / `hotkey` / `scroll` / `launch_app` /
   `kill_app` / `bring_to_front`）。只读观察工具不归类，由 defaults 决定。`os_control` 规则的
   `pattern` 为 `*` 时匹配该工具的任何调用；其他 pattern（精确 / glob / `re:`）匹配参数
   `text` / `name` / `bundle_id` / `value` / `key` / `keys` 中的字符串（列表参数以空格拼接后
   匹配）。这些名字是裸名，其他代理也可能有同名工具（如 mobile_gui 的 `type_text`）：类别本身
   不改变任何判定，只有指向这些工具的规则才生效，而桌面规则只合入 cua 代理自己的权限配置
   （见下文），不在包内置规则里。
10. **内置数据归 core、判定归 shield**：`security/builtin_rules.py` 持有包内数据，
    `PermissionInterruptRail.update_config` 发布给 manager 的**副本**附带这些数据供
    shield 计算——`rules` 以 `layer="builtin"` 置于用户规则之前、`builtin.sensitive_paths`
    与 `builtin.net_urls` 为路径 / URL 底线（shield 端以上游数据**替换**其内嵌兜底，
    用户 `net_guard.urls` 仍按 shield 原生叠加语义处理）；`package_builtin_rules`
    关闭时不附带。上游数据通道与开关解耦：宿主显式传的非空 `builtin.*` 数据在开关关闭时
    仍生效（开关只控制是否附带 / 回退包内兜底，不得静默丢弃宿主数据）。宿主快照 `_static_config` 保持宿主配置原样，内置数据不回流到宿主落盘与
    控制面：读回已发布配置的 `_registered_config()` 以 `_static_config` 为准，只有本 rail
    从未发布过时才回退 manager。宿主自带的 `builtin.sensitive_paths` 独有项与
    `layer="builtin"` 规则（shield 的 override 面）原样保留，同路径以包内底线为准。
    core 侧不做任何判定。

## 接口契约

```python
class PermissionLevel(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"

class PermissionEngine:
    def enabled(self) -> bool
    def update_config(self, config: PermissionsSection | dict[str, Any]) -> None
    def update_trusted_dirs(self, trusted_dirs: list[Path]) -> None
    def trusted_dirs(self) -> list[Path]
    def update_llm(self, llm: Any, model_name: str | None) -> None
    def set_permission_checks_active(self, fn: Callable[[], bool] | None) -> None
    def check_tool_permission_directly(self, ...) -> tuple[PermissionLevel | None, str | None]
    def evaluate_global_policy_directly(self, ...) -> tuple[PermissionLevel | None, str | None]
    async def check_permission(self, ...) -> PermissionResult

class PermissionInterruptRail:
    # 执行已确认的撤销命令前，按会话读取宿主权限快照，返回全局权限级别与命中规则。
    def evaluate_global_policy_directly(self, tool_name, tool_args, *, session_id=None) -> tuple[PermissionLevel | None, str | None]

class FileGuardChecker:
    def enabled(self) -> bool
    def mode(self) -> FileGuardMode
    def evaluate(self, ...) -> PermissionLevel
    def collect_ask_accesses(self, ...) -> list[Any]

class FileGuardPathRule: ...
class FileGuardAxisDefaults: ...
class EffectiveFileGuardConfig: ...
def normalize_path_guard_config(...) -> EffectiveFileGuardConfig

class ExternalDirectoryChecker:
    def check_external_paths(self, ...) -> Any

def build_permission_interrupt_rail(...) -> PermissionInterruptRail
def merge_permission_allow_rule_into_permissions(...) -> Any
def merge_external_directory_allow_into_permissions(...) -> Any
def merge_file_guard_access_allows(...) -> Any
def persist_cli_trusted_directory(...) -> None
def write_permissions_section_to_agent_config_yaml(...) -> None
```

错误 / 返回语义：

- `check_permission` 决出 `PermissionResult`（级别 + 原因），不抛业务异常。
- 外部目录校验失败 → 拒绝执行（`DENY` 路径），`check_external_paths` 返回可注入权限的
  放行集。
- `persist_cli_trusted_directory` 无写权限 → 抛（CLI 侧处理）。

## 数据结构

### PermissionsSection（关键字段族）

| 字段 | 语义 |
|---|---|
| `approval_overrides` | `ApprovalOverrideEntry` 列表（工具名 → 级别） |
| `file_guard` | `FileGuardSection` / `FileGuardDefaults` / `FileGuardPathEntry` |
| 外部 allow | `merge_*` 系列合并进来的放行规则 |
| 全局策略 | `evaluate_global_policy_directly` 消费的全局级规则 |

### 决策轴

| 轴 | 组件 | 输出 |
|---|---|---|
| 工具权限 | `PermissionEngine.check_permission` | `PermissionResult` |
| 文件路径 | `FileGuardChecker.evaluate` | `PermissionLevel` |
| 外部路径 | `ExternalDirectoryChecker.check_external_paths` | 放行集 / 拒绝 |
| 内置规则 | `tiered_policy` YAML | `severity → PermissionLevel` |
| 宿主确认 | `RequestPermissionConfirmationHook` | `PermissionConfirmationResult` |

### cua 代理的 os_control 规则（`subagents/cua_agent.py` 的 `CUA_PERMISSION_RULES`）

| id | 工具 | severity | action |
|---|---|---|---|
| `cua_desktop_force_terminate_app` | `kill_app` | CRITICAL | deny |
| `cua_desktop_launch_app` | `launch_app` | HIGH | ask |
| `cua_desktop_type_text` | `type_text` | HIGH | ask |

三条规则都用 `pattern: "*"`。调用方给 cua 代理传入 `permissions` 时，`create_cua_agent` 把它们
深拷贝后追加到该配置的 `rules`（调用方的原字典不被修改）；不传 `permissions` 时 cua 代理不启用
权限引擎。它们以用户层规则合入，不标 `layer: builtin`：带 builtin 层规则的配置会被引擎视为已内联
包内置规则，从而跳过包内置的 shell 规则。用户层 DENY 先于 `approval_overrides` 与 `tools` /
`defaults` 判定，所以调用方的 allow 配置无法放开 `kill_app`。

## 自然 tool.check 与权限轨

自然 `tool.check` 由 `AbilityManager.execute()` 的单工具入口统一触发，位于所有 `BEFORE_TOOL_CALL`
rails 之前，不以权限轨启用为前提。CORE 默认 `allow`，表示扩展准入；扩展拒绝不执行工具，扩展
`ask` 通过现有工具中断/答复机制请求本次确认。批准仍须经过原有 SDK/Swarm 权限检查，不能覆盖内置拒绝。
`PermissionInterruptRail.resolve_interrupt()` 只执行原有权限判断与确认流程，不再触发自然事件。
显式 `ops.tool.check()` 继续通过事件执行独立的只读权限查询，不执行工具或请求审批。
普通审批恢复沿用现有答复上下文；本次不修改中断 Handler。
外层包装调用没有自身恢复条目时，可能再次触发事件，不为此新增空答复条目或恢复状态。
实施与验证见 `F_20261130_1226_tool-check-execution-entry`。

## 与其它 spec 的关系

- 安全 rail（`BaseSecurityRail` / `PermissionInterruptRail`）挂接 rail 体系 —— `S_04`
  （含 `S_04` 不变量 8 的静默降级坑）。
- 工具执行走权限链 —— `S_05`；权限挂在 `DeepAgent` 的 `permissions` / `permission_host`
  配置字段 —— `S_01`。
- 内置规则 YAML 与 `resources/builtin_rules.yaml` 同型 —— `S_13` 的资源加载。
- shell AST 抽取路径供 `ExternalDirectoryChecker` 使用，与 `BashTool` / `PowerShellTool`
  的 shell 工具定义配套 —— `S_05`。
- 与 `agent_teams` 的 `tools/AGENTS.md` 权限体系是同一 `core` 权限基座的不同宿主面，
  各自独立维护。
