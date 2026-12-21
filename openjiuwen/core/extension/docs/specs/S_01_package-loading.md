# S_01 扩展包加载规约

## 元信息

| 项 | 值 |
| --- | --- |
| 类型 | spec |
| 编号 / slug | `S_01 / package-loading` |
| 关联模块 | `openjiuwen/core/extension/`；消费方包括管理事件 Core Handler 与宿主启动逻辑 |
| 最近一次修订日期 | 2026-12-16 |
| 关联 feature | [F_01](../../../../../.agents/agent-docs/feature-impl/F_20261019_extension_package-source.md)、[F_02](../../../../../.agents/agent-docs/feature-impl/F_20261019_extension_plan-runtime.md)、[F_06](../../../../../.agents/agent-docs/feature-impl/F_20261108_extension_package-enable.md) |
| 设计依据 | [设计概览](../designs/extension-overview.md)、[详细架构](../designs/extension-architecture.md)、[开发计划](../designs/extension-development-plan.md) |

本规约是扩展包**加载控制面**的唯一契约维护位置：声明与安装目录、依赖与排序、Plan 与 candidate、生效记录与卸载判断、错误码。对应 EX-01、EX-02。Registry、九类管理事件与 Bus 发布见 [S_02](S_02_registry-and-bus.md)。

## 1. 范围、术语与责任

### 1.1 责任范围

- **本规约定义：** `manifest.json` 字段与入口边界；安装目录布局与打开目录/zip；包级 / 包内扩展依赖与稳定排序；单包 Plan；prepare 产生 candidate 的成功/失败语义；受限登记可接受的 `handler_level`；Runtime 生效记录与卸载判断；`ActivationReport.error` 使用的 `StatusCode` 名称。
- **本规约不定义：** EventBus 的 `trigger` 语义、Bus 注册表快照、9 类管理事件的 Core Handler 时序、宿主配置解析、远程仓库与多版本同时生效。
- **宿主负责：** 确定安装目录，通过 `open_install_dir(install_dir: Path, ...)` 传入本模块；配置键和默认路径由宿主维护。宿主调用异步 `open_install_dir` 绑定安装根目录及必传的报告路径，再调用 `load_installed()`；需要固定启动时目录边界时，可把 Path 或字符串组成的受管安装副本快照传给 `load_installed(roots)`。发现或快照校验、选版和排序由 Core 完成。
- **Events 负责：** 注册表存储、调用快照与 Handler 执行。扩展包加载在发布 candidate 时写入 Bus（见 S_02）。

### 1.2 术语

| 术语 | 含义 |
| --- | --- |
| 包根 | 含有 `manifest.json` 的目录 |
| 安装副本 | `<install_dir>/<package.id>/<version>/` |
| bundle 根 | `manifest.json` 声明 `is_bundle: true` 的包根，携带 `members`；只作为容器，不由 Core 激活 |
| managed root | 宿主在安装目录内注册给 Core 的就地加载根；bundle 成员使用，Core 不复制、不删除 |
| 用户来源 | 调用方传入的原始目录或 zip |
| 生效记录 | Runtime 中的 `ActivePackageRecord`，供后续依赖与卸载判断 |
| candidate | 一次 prepare 收集齐的 Handler 声明与已加载模块；发布前对业务调用不可见 |
| Plan | 单包的有序扩展列表、MCP 声明与 generation |
| MCP 声明 | 包根 `mcp.json` 中的 `mcpServers` 条目，安装期只登记、事件期建连 |

### 1.3 事实归属

| 对象 | 事实持有者 | 修改入口 |
| --- | --- | --- |
| 安装副本文件 | 安装目录 / Package Manager | `copy_into_store` / `remove_installed` / `remove_package_dir` |
| 生效记录 | Runtime | 发布成功后的 `record_active`；允许卸载后的 `drop_active` |
| 在途调用计数 | Runtime | `begin_calls` / `end_calls`（由事件层或发布路径配合调用） |
| Bus 上的 Handler | EventBus | `extension.apply` 一次同步写入（见 S_02） |

## 2. 声明与安装目录

### 2.1 manifest 不变量

1. 一个包根只有一个 `manifest.json`，`package_type` 必须为 `extension`，`schemaVersion` 必须为 `1`。
2. `package.id` 匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`，且不含 `..`。`package.version` 为 `MAJOR.MINOR.PATCH`，可带预发布段（`a`/`alpha`、`b`/`beta`、`rc`）或后发布段（`post`/`fix`），段名后必须跟非负整数（如 `0.2.9b5`、`0.2.10-fix2`）。
3. `extensions[].module` 相对包根；解析后绝对路径必须落在包根内且文件存在。`runtime` 仅接受 `backend`。
4. `extensions[].requires` 只指向同一包内其它扩展 id，不得自依赖，不得引用外包扩展。
5. `requires.host` 可选；若存在，为空白分隔的版本条件，表示宿主版本要求，不参与包拓扑排序。
6. 通过检查的包落在安装副本路径；来源已是该路径时就地使用。
7. 解压 zip 使用新建临时目录；关闭打开结果时只删除该临时目录。ZIP 可将包根置于根目录，或经一层版本目录、两层包 ID/版本目录包装；包装链必须唯一，最多两层，`.DS_Store`、`._*` 和 `__MACOSX` 不参与包装层判定。其它多候选、夹带普通同级文件或更深包装均拒绝。任何安装失败清理与卸载都不删除用户来源。
8. 同一 ID 可以有多个磁盘版本，但只能属于一个 domain。默认启动时只在启用的版本中选最高合法版本。接入冲突检测的宿主先选最高合法版本，再判断它是否开启。仍存活进程中的包使用实际生效版本。选中版本失败不自动降级。显式安装批次中重复 ID 仍整批拒绝。
9. 可选的 `mcp.json` 与 `manifest.json` 同级。顶层只允许 `mcpServers`，其下每个 server 名匹配 `^[a-z][a-z0-9_-]{0,63}$`；条目允许 `client_type`、`server_path`、`params`、`auth_headers`、`auth_query_params`、`include_image_content`，未知字段或非法值使安装失败。`client_type` 默认 `sse`；`stdio` 必须提供非空 `params.command`，非 `stdio` 必须提供 `server_path`。文件缺失表示本包不使用 MCP。
10. `enable` 是可选布尔字段，省略时按 `true` 处理。它表示安装副本是否参与当前进程的加载与 Handler 发布；`false` 的包保留在安装目录中，但不导入包模块、不登记 Handler 或 MCP 声明。非布尔值使声明非法。

在未接入独立开关的宿主中，若安装来源省略 `enable`，安装副本会补写 `"enable": true`；启动扫描到的旧安装副本也会在加载前补写该字段。该补写只作用于受管安装副本，不修改用户提供的来源目录或 zip。

`package.domain` 为可选字符串；设置 `domain` 或 `allowed_domains` 后必须填写非空字符串。匹配保留大小写和首尾字符，不自动修正。`allowed_domains` 由宿主指定；SDK 不固定产品域名。显式安装归属不匹配报 `EXTENSION_DOMAIN_MISMATCH`，启动只过滤合法的其它域包。

#### 宿主如何接管开关和只读目录

宿主可通过 `PackageManager.switches` 保存普通插件的开关。读取结果必须是布尔值，字符串 `"false"` 等非法值会被拒绝。组合包根目录只描述成员，始终不参与加载，宿主的默认开启规则只作用于可运行的插件。未接入的宿主保持原有行为。

- `register_managed_root(..., read_only_store=...)` 校验目录边界、清单身份与版本，只登记明确选中的根目录。扫描目录或由宿主指定启动路径时，都先排除同 ID 的普通副本，再选版本。普通副本包括独立安装的插件和组合包中登记的成员。只读副本固定开启，管理接口不能覆盖、关闭或删除它。
- `InstallState.read()` 读取安装记录，`update(change)` 在同一把进程间锁内读取、修改并替换文件。修改方保留其他模块的字段。读取失败时不得用空记录覆盖。
- 宿主可给 `ConflictDiagnostics` 传入同一份 `install_state`，将冲突和暂存开关写入 `conflicts`。重新安装暂存副本时，宿主的 `switches.enabled` 按副本路径和 ID 读取 `disabled` 标记。原文件保持不变。未接入共享记录时继续用独立诊断文件和暂存副本中的开关。

#### 宿主如何接入冲突检测

宿主通过 `Registry.open_install_dir(..., conflict_detection=True)` 接入。自行管理安装报告、解析批次和组合包的宿主，应在 `PackageInstallReport`、`resolve_install_set`、`read_bundle_spec` 等相应入口显式传入同一参数。默认值为 `False`，旧宿主沿用原安装条件、启动选版和依赖等待规则。

接入后，`enable=false` 的包仍校验清单结构、包身份、宿主域和入口文件，但跳过 `requires.host`、包依赖可用性与版本、依赖环检查，也不导入模块。它不能作为其他包的可用依赖。重新开启时完整检查启用条件。关闭或卸载一个尚未加载的包时，它自身的依赖环不再阻止处理，其他生效包对它的依赖仍受保护。

同一 ID 有多个版本时，按 ID 关闭操作针对当前生效副本。没有运行实例、最高版本已关闭但旧版仍开启时，Core 要求宿主用 `root` 指定要关闭的独立副本，保留其他版本的开关。

卸载未运行的副本时，宿主可在 `begin_operation` 中传入 `retained_active`。Core 核对进程、宿主域、包 ID 和生效版本。若版本号也相同，必须用 `removal_root` 明确指定要删除的独立副本目录，并确认它与运行目录互不包含。例如组合包成员正在运行，可以删除同 ID、同版本的独立备用副本。缺少目录证明或指向运行副本时，拒绝操作。卸载完成后再次核对保留实例的版本和目录。卸载生效实例仍须通过反向依赖检查。

在组合包中，A 依赖已关闭的 B 时，保留 A 对 B 的依赖声明，先报告 B 尚未开启。即使 B 的版本偏低，也不会在读取组合包时提前失败。B 开启后再检查版本。未接入冲突检测的宿主沿用原有版本校验。

宿主在启动、安装和重新开启前调用 `conflicts.detect_conflicts`，对合法且准备启用的包检查宿主版本、依赖可用性、依赖版本和依赖环。基础校验失败不产生冲突问题。宿主调用 Core 的 `ConflictDiagnostics` 按宿主域持久化稳定问题 ID 和中英文简短原因，面向界面只提供本地化 `message`，不暴露错误码。此流程不增加插件可调用的 Ops 或普通事件。宿主负责暂存候选，并在用户选择关闭或卸载后重新检测。后续扩展能力涉及冲突时，应接入这套检测和诊断快照机制。

当 A 依赖 B 时，检测范围内没有 B 的清单就提示“未找到这个插件”。有 B 的清单但未开启时，提示“它尚未开启”。两种情况使用不同的问题 ID，且只能处理依赖方 A。

依赖环按相互依赖的包组上报，问题 ID 包含组内各包版本、宿主域和依赖要求。任一相关事实变化后，旧问题 ID 不再适用。快照可携带 `package_names` 供界面展示插件名称，名称变化不改变问题 ID。宿主版本缺失或无法解析时，声明了宿主要求的启用包仍需处理。启动选版包含关闭的版本，最高版本为关闭状态时不会回退加载较低版本。

暂存期间拒绝重复包身份，已丢失的候选目录不再阻止重新上传。暂存目录不能经符号链接重定向到其他工作区，复制失败时清理本次产生的部分目录。完成重放时按具体容器根清理，保留后来加入的候选。重放异常或取消时不得清空候选。

启动冲突未处理完时，宿主通过 `set_startup_pending(domain, true)` 持久化本域状态；`startup_pending()` 汇总所有宿主，任一域仍待处理就拒绝新安装，提示“请先处理启动时发现的插件冲突。”，英文为“Please resolve the plugin conflicts found at startup first.”。适配层将 `StartupConflictPendingError.message(locale)` 作为原因返回，不附内部错误码。暂存提交在同一文件锁内再次检查该状态，避免另一个宿主在复制期间发现启动冲突后仍接纳候选。各宿主只在自身启动冲突解决并完成启动加载后清除本域状态；失败或进程重启不能清除另一域的待处理事实。旧暂存候选保留，待两域启动冲突均处理完后再检测和恢复，不能混入启动目录快照来满足依赖。

共享诊断快照保存待开启插件的身份与版本、已取消的暂存操作标识。待开启请求不记录工作区绝对路径。用户目录被复制时，Core 只负责校验并重建自己的孤立安装报告。宿主须在打开报告前处理产品安装记录、组合包路径和恢复历史。宿主完成目录准备、打开报告后，再通过 `set_host_version(..., install_dir=当前安装目录)` 写入独立的 `workspace_install_dir` 标记，供下次启动识别工作区。

### 2.2 打开与复制

| 输入 | 行为 | 失败码 |
| --- | --- | --- |
| 目录 | 就地读 manifest；包树内不得含符号链接 | 声明非法：`EXTENSION_MANIFEST_INVALID`；符号链接：`EXTENSION_SOURCE_INVALID` |
| zip | 解压后从根、单层版本目录或两层包 ID/版本目录定位唯一包根，再读 manifest | 非法 zip、成员逃逸、符号链接成员、超限：`EXTENSION_SOURCE_INVALID`；包根不明确：`EXTENSION_MANIFEST_INVALID` |
| 其它路径 | 拒绝 | `EXTENSION_SOURCE_INVALID` |
| 复制到已存在的同版本目录 | 拒绝覆盖 | `EXTENSION_INSTALL_COPY_FAILED` |
| 复制/路径危险 | 拒绝，保留用户来源 | `EXTENSION_INSTALL_COPY_FAILED` |
| 删除时无该版本副本 | 拒绝 | `EXTENSION_PACKAGE_NOT_INSTALLED` |

本模块不读取配置文件；`install_dir` 由调用方传入。

### 2.3 zip 防护上限

实现使用下列上限（与 jiuwenswarm 同类防护对齐）。超出任一上限 → `EXTENSION_SOURCE_INVALID`，临时目录清理，用户 zip 不删。

| 上限 | 取值 |
| --- | --- |
| 成员文件数 | 10_000 |
| 单文件解压后大小 | 32 MiB |
| 全部解压后总大小 | 512 MiB |
| 成员路径深度（路径段数） | 32 |

另拒绝：成员名含 `..`、绝对路径、反斜杠路径段、Unix 符号链接属性。

### 2.4 公开入口（控制面）

| 符号 | 模块 | 作用 |
| --- | --- | --- |
| `load_manifest` / `parse_manifest_mapping` | `manifest` | 读并校验声明 |
| `PackageManager.open_source` | `package_manager` | 打开目录或 zip |
| `PackageManager.copy_into_store` / `remove_installed` / `remove_package_dir` / `list_installed` / `set_enabled` | `package_manager` | 安装副本读写、整包目录收尾与启用状态更新 |
| `PackageManager.managed_versions` | `package_manager` | 逐版本校验并枚举可确认的受管副本；单个损坏目录不阻断其它版本 |
| `build_startup_plan` | `selection` | 全目录选版、检查跨域依赖并稳定排序 |
| `resolve_install_set` | `selection` | 一批安装的接受、拒绝与包序 |
| `evaluate_reload` | `selection` | 重载版本是否仍被依赖方接受 |
| `order_key` / `topological_order` | `ordering` | 稳定排序与拓扑 |
| `Orchestrator.build_plan` | `orchestrator` | 单包 Plan |
| `Runtime.prepare` / `abort` / `record_active` / `drop_active` | `runtime` | candidate 与生效记录 |
| `Runtime.begin_calls` / `end_calls` / `uninstall_decision` / `check_reload` | `runtime` | 在途计数与生命周期判断 |
| `Registry.set_enabled` | `registry` | 保留安装副本地启用或禁用一个包 |
| `ExtensionFailure` / `OperationError` / `operation_error` | `errors` | 同步失败与 Report 错误 |

### 2.5 bundle 根与托管根

bundle 根与普通包共用 `<install_dir>/<package.id>/<version>/` 布局，但 `manifest.json` 必须声明 `is_bundle: true`，不得声明 `package.domain` 或非空 `extensions`，成员通过 `members[].path` 指向根内目录。

- 成员清单上限 50；成员路径必须是根内相对路径，不得含 `..` 或隐藏段，不得嵌套、重复 ID、使用符号链接，成员 ID 不得等于 bundle ID。成员之间按各自 `requires.packages` 做版本匹配、自依赖与环检测。
- Core 解析 bundle 根时放宽 domain 要求并强制 `enable=false`：启动能够发现该副本，但不会把它当作可加载包。`package.parse` 拒绝 bundle 根，bundle 只由宿主容器层安装。
- 成员不复制到独立安装副本。宿主把当前允许加载的成员根通过 `PackageManager.register_managed_root()` 注册为 managed root；`unregister_managed_root()` 释放。`list_installed()`、`version_dir()`、`managed_versions()` 与启动快照识别这些根，`copy_into_store()` 就地返回，`remove_installed()` 不删除宿主所有的副本。
- 启动快照和 `normalize_legacy_enable()` 接受已注册的深层 managed root；未注册的深层目录仍按非法启动根拒绝。宿主必须在 `load_installed()` 前完成注册。
- 需要共用跨域启动计划时，各宿主可通过 `register_managed_root(..., match_domain=False)` 注册对端成员。仍须满足 `allowed_domains`、路径及身份校验。对端成员只参与计划和依赖排序，本进程只加载本域成员。默认仍要求成员属于本域。
- 预检收集组合包成员时，可使用 `read_bundle_spec(..., validate_dependencies=False)` 暂缓成员间版本判断，保留清单、身份和路径校验。开启冲突检测后，关闭成员的依赖不参与版本判断和排序，重新启用前须重新读取清单。
- 宿主通过 `detect_conflicts(..., bundles=...)` 按成员 ID 传入所属组合包的 `id`、`name`、`version` 和 `staged`。快照只保留可处理选项对应的组合包。组合包身份、版本和是否暂存共同决定问题 ID，防止把放弃新安装的旧请求用于卸载已安装的版本。展示名变更不改变问题 ID。
- bundle 成员依赖由宿主容器层检查；宿主对已检查的成员调用 `begin_operation(..., skip_dependencies=True)` 时，Core 跳过安装报告中的依赖等待与校验。普通包不传该标记，依赖语义不变。

## 3. 依赖、排序与选择

### 3.1 不变量

1. 包序：先满足 `requires.packages` 的拓扑序；无边时按 `SHA-256(UTF-8 package.id)` 十六进制升序，再比 id。不用 `hash()`。
2. 包内扩展序：同样算法，键为 `extension.id`；uninstall Plan 使用反序。
3. 同批重复 `package.id` → 整批失败，`EXTENSION_DUPLICATE_PACKAGE_ID`。
4. id 已在生效记录中 → 该包 `EXTENSION_PACKAGE_EXISTS`，不替换；同批其它无关包可继续。
5. 宿主版本不满足 → `EXTENSION_HOST_VERSION_TOO_LOW`。
6. 依赖缺失、版本不匹配、或依赖方已拒绝 → `EXTENSION_DEPENDENCY_NOT_MET`。
7. 环上节点 → `EXTENSION_DEPENDENCY_CYCLE`；仅被环挡住的节点 → 依赖未满足。
8. 重载时，若某依赖方的版本条件不接受新版本 → `EXTENSION_DEPENDENT_INCOMPATIBLE`，生效记录不变。
9. 启动计划中，磁盘存在精确 `(package.id, version)` 时保留真实 manifest。报告只为尚未复制完成、但已登记的目标补临时节点；相同版本的 domain 或依赖与磁盘不一致时拒绝，不以报告覆盖磁盘事实。
10. bundle 成员之间的顺序由成员 `requires.packages` 决定；成员依赖的记录检查和激活由宿主容器层负责，Core 不把 bundle 根加入普通包依赖图。

### 3.2 版本条件

- 版本：`MAJOR.MINOR.PATCH`，可带预发布段（`a`/`alpha`、`b`/`beta`、`rc`）或后发布段（`post`/`fix`），段名后必须跟非负整数（如 `0.2.9b5`、`0.2.10-fix2`）；排序为预发布 < 正式 < 后发布。
- 说明符：空白分隔子句；每子句为可选运算符 `>= <= != == > <` 加版本；缺省运算符视为 `==`。
- 空说明符匹配任意版本。
- 非法说明符在读 manifest 时为 `EXTENSION_MANIFEST_INVALID`；在宿主比较路径上可为 `EXTENSION_HOST_VERSION_TOO_LOW`。

### 3.3 生效记录字段

`ActivePackageRecord` 包含 `package_id`、`version`、`root`、`generation`、`requires_packages` 和 `domain`。Package Manager 不持有生效记录。

## 4. Plan、candidate 与生命周期判断

### 4.1 Plan

| 字段 | 含义 |
| --- | --- |
| `plan_id` | 本次计划标识 |
| `operation` | `install` / `reload` / `uninstall` |
| `package` | 包名、版本、包根绝对路径 |
| `previous_generation` | 重载/卸载时的原 generation；纯新装可为 `None` |
| `target_generation` | 安装/重载成功后应达到的 generation；卸载等于 previous |
| `extensions` | 已按依赖排好序的入口列表 |
| `mcp_servers` | 本次安装/重载解析出的包内 MCP 声明；卸载为空 |

generation：进程内首次成功从 `1` 起；之后每次成功替换加 `1`；重启后重新从 `1`。卸载 Plan 不递增。

包内扩展成环 → `EXTENSION_DEPENDENCY_CYCLE`。uninstall 且无生效记录按安装副本与报告状态决定是否清理；reload 对
已安装且 `enable: false` 的包返回成功的空操作，保持禁用状态。其它无生效记录的 reload →
`EXTENSION_PACKAGE_NOT_INSTALLED`。install 且已传入生效记录 → `EXTENSION_PACKAGE_EXISTS`。

### 4.2 prepare 与登记

1. 一次 Plan 内所有扩展都成功加载并 `register` 后，才形成完整 candidate；否则清理本次模块并返回失败。
2. 每次 prepare 使用新的模块根名并执行入口文件当前内容；包根内相对导入必须可用。
3. 受限登记仅接受 `user`、`builtin`；其它值 → `EXTENSION_HANDLER_LEVEL_FORBIDDEN`。受限入口不提供 `PackageMetadata` 参数。
4. handler 不可调用或 `match_pattern` 非映射 → `EXTENSION_LOAD_FAILED`。
5. `abort` 只移除 candidate 模块，不删除安装副本或用户来源。

将 candidate 一次同步写入 Bus 注册表，由 `extension.apply` 完成（细则见 S_02）。写入时 Runtime 调用 `register_event_handler(..., package_metadata=...)`，传入 Plan 上已核实的 `PackageMetadata`（含 `package_id`、`package_version`、`root`）；业务 `trigger` 进入该 Handler 时，Ops 使用该登记信息。写入前业务 `trigger` 不得看见该 candidate。

`ExtensionPlan.package` 即 Events 的 `PackageMetadata`（含包根）。`ActivePackageRecord.root` 与之对应，供依赖与卸载判断。

### 4.3 卸载判断

| 条件 | StatusCode | 副作用 |
| --- | --- | --- |
| 未生效 | `EXTENSION_PACKAGE_NOT_INSTALLED` | 无 |
| 被其它生效包依赖 | `EXTENSION_PACKAGE_IN_USE` | 不删记录、不删目录 |
| `inflight_count > 0` | `EXTENSION_PACKAGE_BUSY` | 立即失败，不等待 |
| 通过 | — | 允许 `drop_active`；上层删除全部安装副本及受管 `<install_dir>/<package.id>` 目录 |

`begin_calls` / `end_calls` 成对维护在途数；无匹配的 `end_calls` → `EXTENSION_INFLIGHT_MISMATCH`。

### 4.4 报告状态

`ActivationReport.status` 只有 `SUCCESS` 与 `FAILED`。依赖未满足等业务失败写在 `error` 中。调用方未拿到 Report 时，用 `package.query` 核对生效记录；查询不补做安装。

### 4.5 错误码

错误码与消息模板定义在 `openjiuwen.core.common.exception.codes.StatusCode`，号段以代码枚举为准（本特性新增 `201021–201023`）。`OperationError.code` 使用**枚举成员名**。

| StatusCode | 适用情况 |
| --- | --- |
| `EXTENSION_PACKAGE_EXISTS` | 同 id 已生效，install 拒绝覆盖 |
| `EXTENSION_DUPLICATE_PACKAGE_ID` | 同批重复 id |
| `EXTENSION_HOST_VERSION_TOO_LOW` | 宿主版本不满足 |
| `EXTENSION_DEPENDENCY_NOT_MET` | 包依赖不满足 |
| `EXTENSION_DEPENDENCY_CYCLE` | 包或包内扩展成环 |
| `EXTENSION_DEPENDENT_INCOMPATIBLE` | 重载版本不被依赖方接受 |
| `EXTENSION_PACKAGE_IN_USE` | 卸载时仍被依赖 |
| `EXTENSION_PACKAGE_BUSY` | 有在途调用、管理占用、重复执行者或启动队列仍在执行 |
| `EXTENSION_DOMAIN_MISMATCH` | 请求交给了其它域的实例 |
| `EXTENSION_REPORT_FAILED` | 报告损坏、I/O/锁超时或操作身份失效 |
| `EXTENSION_DEPENDENCY_TIMEOUT` | 等待跨进程依赖超过配置上限 |
| `EXTENSION_PACKAGE_NOT_INSTALLED` | 未生效/未安装却要 reload、uninstall 或删除副本 |
| `EXTENSION_MANIFEST_INVALID` | 声明非法 |
| `EXTENSION_SOURCE_INVALID` | 来源非法 |
| `EXTENSION_LOAD_FAILED` | 加载或 register 失败 |
| `EXTENSION_HANDLER_LEVEL_FORBIDDEN` | 扩展试图登记 core |
| `EXTENSION_INSTALL_COPY_FAILED` | 安装目录复制或危险路径 |
| `EXTENSION_INFLIGHT_MISMATCH` | 在途计数不配对（无匹配的 `end_calls`） |
| `EXTENSION_HOST_VERSION_MISSING` | 包声明了 `requires.host` 但调用方未提供宿主版本 |

同步失败使用 `ExtensionFailure`；写入 Report 使用 `OperationError`。

## 5. 生命周期与资源责任

- 安装副本和直接父级 `<install_dir>/<package.id>` 目录的所有权在 Package Manager；用户来源永不由本模块删除。成功卸载删除该包的所有受管版本和整个包 ID 目录；目录删除失败则卸载失败并保留可重试事实。bundle 根和 managed root 由宿主容器层持有，Core 不复制、不删除。
- 生效记录在发布成功后写入；卸载判断通过并完成注册、资源和受管理副本清理后删除。
  清理失败保留记录供重试，具体编排见 [S_02 第 4.1 节](S_02_registry-and-bus.md#41-store-卸载清理)。
- prepare 失败或 `abort` 只清理本次 `sys.modules` 条目。
- MCP 声明随安装/重载登记；reload 时声明变化与卸载会移除对应连接。
- 旧 prepare 产生的函数对象在模块被 abort 后仍可执行其创建时的字节码；是否继续持有引用由调用方与事件层快照决定。

## 6. 适用限制与兼容性

- 每个 Registry 只把自己的包发布到自己的 Bus。共享报告用于同主机、同一安装空间的依赖和管理保护。
- 共享文件系统必须支持进程锁和原子替换；不提供远程拉包、同一 ID 多版本同时生效或前端 Runtime。
- 报告格式、运行锁和重启判断见 [F_05](../../../../../.agents/agent-docs/feature-impl/F_extension_domain-install-report.md)。
- 受管版本按目录独立校验；合法的其它域版本可参与全局判断，无法验证身份的旧目录只跳过。损坏目录只有在报告或 Runtime 已知其版本时才允许进入清理流程。
- 公共名称、错误码或不变量变更时，必须同步本规约与 `tests/unit_tests/core/extension/`。
- 本次 bundle/managed root 变更为新增能力：不注册 managed root、不声明 `is_bundle` 的旧宿主和旧包保持原行为；bundle 能力要求宿主注册根并在加载前完成配置。`is_bundle` 为保留字段，普通包不得使用。
- 启用、禁用仅控制本 Registry 及其绑定 Bus 中的加载结果。已开始的业务调用不回滚，调用方应按自身停止与资源释放约束处理。

## 7. 验证索引

| 主题 | 测试文件 |
| --- | --- |
| 按域启动、共享报告、锁、重启和真实子进程 | `tests/unit_tests/core/extension/test_install_report.py` |
| 声明、安装目录、zip 防护、依赖定序 | `tests/unit_tests/core/extension/test_package_source.py` |
| Plan、prepare、生效记录、卸载判断 | `tests/unit_tests/core/extension/test_plan_runtime.py` |
| `mcp.json` 解析与声明表 | `tests/unit_tests/core/extension/test_mcp_declarations.py` |
| bundle 清单、成员校验与依赖分层 | `tests/unit_tests/core/extension/test_bundle.py` |
| managed root 的存储视图、就地加载与启动快照 | `tests/unit_tests/core/extension/test_managed_roots.py` |
| 安装/重载/卸载的 MCP 声明生命周期 | `tests/unit_tests/core/extension/test_mcp_package_lifecycle.py` |

管理事件与 Bus 发布的验证在对应工作项（EX-03、EX-04）实现时建立，并引用本节控制面条款。
