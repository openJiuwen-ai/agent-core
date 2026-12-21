# S_02 Registry 与 Bus 发布规约

## 元信息

| 项 | 值 |
| --- | --- |
| 类型 | spec |
| 编号 / slug | `S_02 / registry-and-bus` |
| 关联模块 | `openjiuwen/core/extension/`；九类事件登记模块在 `openjiuwen/core/events/builtins/` |
| 最近一次修订日期 | 2026-12-16 |
| 关联 feature | [F_03](../../../../../.agents/agent-docs/feature-impl/F_20261021_extension_registry.md)、[F_04](../../../../../.agents/agent-docs/feature-impl/F_20261021_extension_bus-wiring.md)、[F_06](../../../../../.agents/agent-docs/feature-impl/F_20261108_extension_package-enable.md) |
| 设计依据 | [开发计划](../designs/extension-development-plan.md)、[架构](../designs/extension-architecture.md) |

本规约维护 Registry 入口、candidate 发布到 EventBus、以及九类包管理事件的输入输出与完成依据。控制面不变量仍以 [S_01](S_01_package-loading.md) 为准。

## 1. 范围与责任

- **本规约定义：** `Registry` 行为；九类事件名与 Core Handler 完成条件；Runtime 发布/替换/移除 Handler 的语义；`PackageMetadata` 在登记时的填入规则。
- **本规约不定义：** EventBus 匹配与洋葱链（Events S_01）；manifest 与排序（本模块 S_01）。
- **依赖方向：** `extension → events`。builtins 模块不得在导入时加载 extension；可在 Handler 运行时延迟导入。

## 2. Registry

### 2.1 init

1. 接收已经初始化的 EventBus。九类管理事件及其 Core Handler 在 EventBus 初始化时登记，`init` 不再登记它们。
2. 执行宿主传入的事件与 Handler 登记回调，登记宿主自身的事件与能力。
3. 绑定本 Registry 使用的 `PackageManager` / `Orchestrator` / `Runtime`。
4. 不读取用户 manifest，不安装扩展。宿主回调返回后触发一次 `ops.build`。
5. 同一实例重复 `init` → 失败，不留下半套登记。

### 2.2 便捷方法

| 方法 | 触发事件 | 结果 |
| --- | --- | --- |
| `install(source)` | `package.install` | 每个包一个 `ActivationReport` |
| `uninstall(package_id)` | `package.uninstall` | 一个 `ActivationReport` |
| `reload(package_id)` | `package.reload` | 一个 `ActivationReport` |
| `set_enabled(package_id, enabled, *, root=None)` | 内部复用安装或卸载编排 | 一个 `ActivationReport` |

`set_enabled` 复用现有管理事件。返回的 `operation` 为 `enable` 或 `disable`。

| 操作 | 开关与运行状态 |
| --- | --- |
| 启用，开关由宿主保存 | 先检查依赖并准备插件，保存开关后才向 Bus 注册处理函数。保存失败时返回失败，插件不会接收请求。注册失败时恢复原开关。若恢复写入也失败，报告存储错误，插件保持未发布 |
| 再次启用正在运行的插件 | 宿主记录已开启时直接成功。若记录仍为关闭，只补写正在运行的那个版本，写入失败会返回失败 |
| 启用，开关由清单保存 | 沿用原流程，先修改安装副本，再按安装流程发布。失败时恢复禁用 |
| 关闭 | 先检查依赖和在途调用，再注销、清理资源并保存关闭状态。保留安装副本 |

只有显式启用宿主管理的插件时，`ApplyRequest.previous_host_enable` 才携带原开关值。正常安装、启动加载和重载都使用默认值 `None`，不会借此修改用户选择。

宿主若限定了已接纳的安装副本，可传入 `root=独立包根目录`，避免运行期间新复制的同名高版本被选中。宿主负责判断副本是否已接纳。Core 校验目录、清单、包身份和宿主域。目标为组合包成员、目标与已注册成员共用同一 ID 和版本、或其他副本正在运行时，拒绝操作并保留原状态。不传 `root` 时按 ID 选版。启用冲突检测后，若无运行实例且最高版本已关闭、旧版仍开启，按 ID 关闭会返回 `EXTENSION_PACKAGE_BUSY`，要求指定副本。所有副本都已关闭时重复关闭仍成功。

`init(event_bus, *, host_event_types=None, host_handlers=None, store=None, states=None,`
`state_dependencies=None, cleanup_callbacks=())`
接收 EventBus 和可选宿主服务。store 是 `JsonStore`，目录完全由宿主选择；Build 前绑定到当前 Bus。
`cleanup_callbacks` 是按顺序执行的异步 `PackageResourceCleanup(package_id, generation, reason)` 回调，
类型从 `openjiuwen.core.extension` 导入。宿主回调在 Core store 清理前执行，必须幂等；异常和取消不能吞掉。
初始化失败或取消时撤销本次存储绑定和管理上下文。

2026-11-03：states 是宿主显式配置目录的 JsonState，state_dependencies 是可选 StateDependencies。
二者在 Build 前绑定；宿主资源回调先执行，随后清理 Core state/store 数据。
只有 uninstall 删除持久文件和相应数据依赖；reload/shutdown 保留值与版本。
State 契约见 [Events State 规约](../../../events/docs/specs/S_03_state.md)。

重载保持热切换。新代发布后旧代已开始的 Handler 和嵌套 state 操作可继续完成；
Runtime 按 Ops 记录其原代，旧代退出后异步执行 reason=reload 的清理回调。
回调失败保留后台任务并退避重试，不回滚已经发布的新代。宿主停止 Runtime 时调用
`stop_retirements()`，随后按原 shutdown 顺序释放资源。清理回调必须按 generation 隔离旧代资源。

`open_install_dir` 在 `init` 之后异步调用，返回 None：

```python
async def open_install_dir(
    self, install_dir: Path, *, report_path: Path, host_version: str | None = None,
    domain: str | None = None, allowed_domains: Collection[str] | None = None,
    poll_interval: float = 0.5, dependency_timeout: float = 300.0, lock_timeout: float = 5.0,
    conflict_detection: bool = False,
) -> None: ...

async def load_installed(
    self, roots: Sequence[Path | str] | None = None,
) -> tuple[ActivationReport, ...]: ...
async def begin_shutdown(self) -> None: ...
async def close(self) -> None: ...
```

报告路径必传，时间单位均为秒。open 完成运行锁与进程登记，不安装包。load 默认从根目录完整发现，也可接收宿主在启动时截取的安装副本快照。快照项可为 Path 或字符串，必须指向当前受管目录下的 `<package.id>/<version>` 或已经注册的组合包成员根。越界或经符号链接重定向的路径按包级失败拒绝且不写回。随后选版、稳定排序，再筛出当前域逐包激活。传入快照后 Core 不重新扫描目录。

默认沿用原来的依赖等待策略。设置 `conflict_detection=True` 后，只有进入启动计划的操作才会轮询等待依赖。比如 Gateway 已启动，AgentServer 的依赖包在共享计划中但尚未开始加载，Gateway 默认每 0.5 秒查询一次，最多等待 300 秒。依赖不在计划中且未生效、已明确失败或版本不符时，直接返回失败。运行中的安装、重新开启和重载只检查当前状态，依赖仍在等待或加载时立即返回未满足。关闭和卸载仍检查其他包对目标的依赖。启用条件与组合包注册规则见 [S_01](S_01_package-loading.md)。
`domain=None` 保留全量加载；不能和按域实例混用同一报告。每个执行范围只允许一个存活执行者。
宿主停机先 begin_shutdown 拒绝新操作并结束在途管理任务，撤销本地 Handler 和资源后 close 释放运行锁。
报告读写、依赖占用及重启规则见 [F_05](../../../../../.agents/agent-docs/feature-impl/F_extension_domain-install-report.md)。

`open_install_dir` 不触发 `ops.build`。`init` 在宿主回调返回后触发一次。调用方不再单独触发。

## 3. 九类包管理事件

事件名：`package.install`、`package.uninstall`、`package.reload`、`package.parse`、`package.resolve`、`package.query`、`extension.plan`、`extension.apply`、`extension.rollback`。

| 事件 | 成功时 | 主要失败 |
| --- | --- | --- |
| `package.parse` | 返回候选包声明与根路径 | 来源/manifest 非法 |
| `package.resolve` | 可装集合与包序，或卸载是否允许 | 依赖/冲突/忙/被依赖 |
| `extension.plan` | 可信 `ExtensionPlan` | 包内环、未生效等 |
| `extension.apply` | `ActivationReport`；安装/重载已发布或卸载已移除 | 加载失败、忙等 |
| `extension.rollback` | candidate 已丢掉 | 清理残留须写入结果 |
| `package.install` | 汇总各包 Report | 子事件失败按依赖跳过规则 |
| `package.uninstall` | 注册移除且安装副本删除 | `PACKAGE_BUSY` / `PACKAGE_IN_USE` |
| `package.reload` | 该包 Handler 已热切换 | 依赖方不兼容、准备失败 |
| `package.query` | 本地 active/installed/inflight/published 与共享 packages | 报告不可读时明确失败 |

### 3.1 宿主包生命周期事件

宿主加载 bundle 成员时，`package.install` 可以承载 `HostPackageInstallRequest`（`package_id`、`version`、`operation`、`container_id`、`container_version`）；Core Handler 将它交给该 Bus 注册的宿主 install 回调，不在本进程执行 Registry 安装。回调结果统一为 `PackageInstallOutcome`，再以 `package.install_finish` / `package.install_failed` 发布给同一 Bus 的宿主 outcome 回调。

- 回调异常或返回非 `PackageInstallOutcome` 时，Core 生成 failed outcome 并发布失败事件，不让成员静默停留 pending。
- 监听器失败只记录日志，不改变已得到的加载结果；未知事件类型的旧 Bus 按未知事件忽略。
- 解析阶段没有合法 `package_id` 的失败条目不发布 outcome，避免把源路径当成包标识；已解析包的失败 outcome 正常发布。
- 这两个事件是宿主通知语义，不属于本规约的 Registry 管理事件编排。模型、注册与导出契约见 Events S_01；宿主容器自行维护成员状态与启动恢复。

管理写操作先由报告登记 operation_id，并取得 `PackageOperationToken`。`PlanRequest.operation_token` 与 `ApplyRequest.operation_token` 必须显式携带该 token；Handler 按 token 校验包、操作、进程和 operation_id。token 随事件请求传递，因此计划和 apply 可以跨异步任务调度，不依赖发起任务的上下文变量，也不能单独绕过报告执行。apply 在校验后自行进入操作范围，文件写入仍由该范围授权。依赖等待不持报告锁；发布前再次校验。

完成本地动作后提交报告失败时，不覆盖已经得到的 `ActivationReport`，也不中断同批其它包；共享行保留 pending/unknown 并记录异常。查询可以用已完成的本地 Runtime 发布补正报告，不重新执行扩展代码。其它编排步骤遵循架构第 4.1、5 节；内部步骤不另增事件。

## 4. Bus 发布

1. `publish(candidate, plan, bus, *, manifest=...)`：对每条声明调用 `bus.register_event_handler(..., handler_level=..., package_metadata=plan.package)`；任一条失败则注销本批已登记 id，并 `abort(candidate)`。`manifest` 用于写入生效记录中的 `requires_packages`（`PackageMetadata` 本身不含该字段）。
2. `replace_published`（重载）：登记新批成功后，再注销该 `package_id` 旧 id；新批失败则只清新批。
3. `unpublish(package_id, bus, *, keep_record=False)`：内部复核依赖与在途调用，停止新调用，
   注销该包全部 handler_id。注销失败保留失败 ID 和包记录；默认成功后 `drop_active`，
   卸载编排传 `keep_record=True`，清理完成后才移除记录。
4. 写入前业务 `trigger` 不得看见 candidate 中的 Handler。
5. `PackageMetadata.root` 为解析后的绝对包根。
6. 扩展侧若登记了同步 handler，发布时包装为 awaitable，以符合 EventBus 约定。

### 4.1 store 卸载清理

管理 apply 持包级锁，其他同包管理操作返回 `EXTENSION_PACKAGE_BUSY`。
Runtime 发布的 Handler 自动计入 begin/end；Ops 发起的 store 调用另外计数，后台已开始的 store
即使原 Handler 返回也仍阻止卸载。取消等待文件线程退出后才释放计数。

卸载依次执行：复核卸载条件、记住已验证的安装版本、unpublish 保留记录、
清理已声明的 MCP 连接、
`await Runtime.cleanup_package_resources(package_id, generation, reason="uninstall")`、
删除全部受管理安装副本及其 `<install_dir>/<package.id>` 目录、撤销 MCP 声明、最后 drop_active。宿主资源回调先执行，Core store JSON 删除随后执行。
MCP 清理失败保留声明和 store，不继续执行宿主回调或数据删除。
任何一步失败返回 FAILED，并保留记录与未完成版本供同一条链重试；未注销 Handler 阻止新使用。
部分副本删除后 manifest 已不存在时，`remove_installed(..., missing_ok=True)` 仍可完成既知目录的重试。

只有安装副本但未激活的包也由 `package.uninstall` 处理，复用相同清理与副本删除步骤；
此时回调 generation 为 0，不伪造生效记录，不建立另一类清理计划。
待清理包不能 reload，也不能作为新加载包的可用依赖。

重载不调用 uninstall，不删除 store。宿主可在旧代调用结束后，调用相同清理接口并传
`reason="reload"`，停机传 `reason="shutdown"`；Core store 对这两种原因保留文件。
WebUI 仍由宿主清理回调负责；Registry.begin_shutdown/close 负责管理任务和报告运行锁，不代替宿主撤销资源。
store 细节及本次验证见 [Events F_14](../../../../../.agents/agent-docs/feature-impl/F_20261102_events_ops-store.md)。

## 5. 验证索引

| 主题 | 测试文件 |
| --- | --- |
| Registry | `tests/unit_tests/core/extension/test_registry.py` |
| 九类事件编排 | `tests/unit_tests/core/extension/test_package_events.py` |
| Bus 发布 | `tests/unit_tests/core/extension/test_bus_wiring.py` |
