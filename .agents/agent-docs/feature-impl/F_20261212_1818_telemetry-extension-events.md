---
id: F_20261212_1818_telemetry-extension-events
title: 遥测 Event 与 Ops 扩展实施
type: F
author: zhanglongmin
author_email: zhanglongmin@huawei.com
modules: [core/events, extensions/observability]
files:
  - openjiuwen/core/events/telemetry.py
  - openjiuwen/core/events/builtins/event_types/telemetry.py
  - openjiuwen/core/events/builtins/handler_ops/telemetry.py
  - openjiuwen/core/events/__init__.py
  - openjiuwen/extensions/observability/config.py
  - openjiuwen/extensions/observability/telemetry_logs.py
  - openjiuwen/extensions/observability/runtime.py
  - openjiuwen/extensions/observability/setup.py
  - openjiuwen/extensions/observability/AGENTS.md
  - tests/unit_tests/core/events/test_telemetry_events.py
  - tests/unit_tests/extensions/observability/test_telemetry_logs.py
  - tests/unit_tests/core/events/test_events_contract.py
designs: [D-20261210-1020-telemetry-extension-events]
path_date: '2026-12-12'
path_topic: telemetry-extension-events
path_date_note: 保留原文件名、稳定 ID 或正文建档日期；固定 Git 原稿见 migration_revision / migration_blob。
path_time: '18:18'
path_time_note: 保留原稳定 ID 和原文件名的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261212_1818_telemetry-extension-events.md
  migration_revision: 4cab76da58e07e865b5425385f11385ee5222dc7
  migration_blob: 915cd871dad29b942d830f99e7beddf6946d933a
  migration_sha256: 26eee7093a6b0c67ef6010ae7b2a4f37bb857f1e4d1c0e829a18734c63826f9d
- migration_source: .agents/agent-docs/features/F_20261212_1818_telemetry-extension-events.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 915cd871dad29b942d830f99e7beddf6946d933a
  migration_sha256: 26eee7093a6b0c67ef6010ae7b2a4f37bb857f1e4d1c0e829a18734c63826f9d
migration_source: .agents/agent-docs/features/F_20261212_1818_telemetry-extension-events.md
migration_revision: 348ea4d2accf5d2122a728b02be9c56cd983904e
migration_blob: ea68cce908d754aed974507ae137c20b617aa98f
migration_sha256: ac5ee81f7e6d6820e7090aae7992b1fed8e36767d7dbd83939772050c5c9d760
---

# 遥测 Event 与 Ops 扩展实施

## 关联依据

- 设计：[D-20261210-1020-telemetry-extension-events](../designs/archive/D-20261210-1020-telemetry-extension-events/design.md)（公共契约、调用链、Logs 开关、来源字段与验收场景以设计为准）。
- spec：无新增。Events 公共机制（注册、匹配、链执行、ops.build）未变化，`core/events` 模块本地 spec 不涉及；新事件契约由设计文档承载。
- 日期：2026-12-12。
- 实际实施范围：`telemetry.log` / `telemetry.mark` 两个内置事件与 CORE、`ops.telemetry` 命名空间、遥测发起入口（插件 Ops 与平台业务入口共用）、按总线的 sink/gate 绑定、`extensions/observability` 的 OTel Logs 后端（OTLP gRPC / OTLP HTTP / 每日 JSONL 文件 / console 四种导出）与双开关门控。设计第 1 节声明的平台具体上报点（如压缩降级 `mark`）按设计"逐项接入"，本期未接入。

## 决策归属与关系

无既有实施记录；本文为该设计的首个实施归档。设计仍为唯一目标方案来源，本文记录落地决策与偏差。

## 实际实现与开发决策

- **装配采用"builtins 自动注册 + 宿主绑定"**（设计 4.2.1"专用注册入口一次登记"的落地解读，用户确认方案 B）：两个事件与 `ops.telemetry` 经 `register_builtins` 随总线构造自动注册；设计所述"专用注册入口"实现为 `bind_telemetry_backend(bus, backend, gate=...)`（`core/events/telemetry.py`，按总线 WeakKeyDictionary 绑定，须在 `ops.build` 前调用）。未绑定的总线 `ops.telemetry.*` 保持可调用并静默返回 `None`，与"开关关闭"行为一致。
- **遥测发起入口**：`emit_telemetry_log` / `emit_telemetry_mark` 是 Ops 与平台业务入口共用的唯一入口——先查 gate（未绑定 / gate 关闭即返回 `None`，不校验、不触发），再校验载荷，再以调用来源构造 `TelemetryCallSource` 经 `bus.trigger(..., trigger_context=source)` 触发事件。来源三分支：Handler 内 Ops 调用取 `ops.package_metadata`（`package`）、平台入口传 `component`（`platform`）、其余 `unknown`；`component` 与 `package_metadata` 互斥。
- **CORE**：复核输入（与 forward 校验同一组 `check_*` 函数）、把 `TelemetryEnumOption` 折叠为 `value`（`choices` 不导出）、从 `ops.trigger_context` / `ops.session_context` 取来源与会话，提交给绑定的 sink；sink 异常记日志不抛出（失败隔离）。
- **观测后端**：`telemetry_logs.py` 的 `TelemetryLogsBackend` 自持独立 `LoggerProvider` + `BatchLogRecordProcessor`（提交仅本地入队）；`mark` 的 `ok/sad/bad` 映射 severity `INFO/WARN/ERROR`；trace/span 关联在提交时从当前活跃 Span 读取（无有效 Span 省略）。`runtime.py` 在 `initialize` 时按 `telemetry_logs.enabled` 创建，`force_flush` / `shutdown` 级联到 Logs；trace provider 已被先占时（首初始化未开 Logs），后续初始化仍可开 Logs（LoggerProvider 独立于 trace 首占约定）。
- **文件导出**：`telemetry-<YYYY-MM-DD>.jsonl` 每行一条 JSON，键与 OTel 属性名一致（`event_name`/`feature`/`kind`/`reason`/`props.<key>`/`source.*`/`session.id`），另附 `timestamp`/`severity`/`trace_id`/`span_id`；按天分文件、追加锁、惰性保留期清理沿用 `file_exporter.py` 的模式。
- **console 导出（本地调试）**：对照 Claude Code 的 `OTEL_LOGS_EXPORTER=console` 后加入。走 `SimpleLogRecordProcessor` 同步直写（提交即可见，即时性是该通道的存在理由），输出到 **stderr** 而非 OTel SDK 默认的 stdout——stdout 是程序产物通道（管道/TUI 消费），遥测是诊断数据归 stderr，静默只需重定向 stderr。多值枚举选单通道（CC 支持逗号多选，本设计未引入）。
- **宿主接线**：`setup.attach_telemetry_to_bus(bus)` 绑定共享 runtime 的 sink 与 gate（gate = 配置存在且 `enabled` 且 `telemetry_logs.enabled`）。

## 与设计的偏差

- 设计 4.2.1 字面读法是"宿主经专用入口登记事件与 ops.build Handler"；实际事件注册走 builtins 自动扫描（方案 B，用户确认），专用入口只做 sink/gate 绑定。影响：未接线宿主上插件调用静默返回 `None` 而非报 unknown namespace——与设计 4.3"关闭时保持可调用返回 None"的外延一致。
- 设计验收"Handler 改写后引入不合法属性 → CORE 校验失败，记录不提交"的实际路径是 forward 边界校验拒绝改写输入，随后总线既有容错跳过该 Handler、**原始**记录继续提交；CORE 复核为纵深防御。改写后的记录确实不提交，"校验失败"发生位置与设计描述（CORE）不同但更早。
- 其余按设计实现，无偏差。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-12 新增事件与 Ops 单测 | 工作区 `feat_dev`；Windows + .venv（opentelemetry-sdk 1.45.2） | `uv run pytest tests/unit_tests/core/events/test_telemetry_events.py` | 通过（42 passed） | 无 |
| 2026-12-12 Logs 后端 / 导出 / 门控单测 | 同上 | `uv run pytest tests/unit_tests/extensions/observability/test_telemetry_logs.py` | 通过（12 passed） | OTLP gRPC 网络导出未执行（见遗留） |
| 2026-12-12 受影响模块回归 | 同上 | `uv run pytest tests/unit_tests/core/events/ tests/unit_tests/extensions/observability/ tests/unit_tests/agent_teams/extensions/` | 通过（690 passed，2 failed 为基线自带：grpc 导出器包未安装、时间戳精度 flake，经 `git stash` 后基线复现证实） | 无 |
| 2026-12-12 事件集成回归 | 同上 | `uv run pytest tests/unit_tests/agent/react_agent/test_*_event_*.py`（4 文件） | 通过（30 passed） | 无 |
| 2026-12-12 OTLP gRPC 真实导出回路 | 工作区 `feat_dev`；Windows + .venv（`uv sync --extra observability`，opentelemetry-sdk/exporter-grpc 1.45.2） | 进程内起 OTLP Logs gRPC 服务端（`opentelemetry.proto.collector.logs.v1`，insecure 本地端口），`TelemetryLogsBackend(exporter=otlp_grpc)` 提交 log+mark 各一条、`force_flush`，服务端反序列化断言 | 通过：1 次 `Export` 调用、2 条 LogRecord，全部字段（`event_name`/`props.*`/`source.*`/`session.id`/severity/`service.name`、无 Span 时 `trace_id` 为空）核对一致 | 未覆盖真实 Collector/后端联调 |
| 2026-12-20 OTLP HTTP 真实导出回路 | 工作区 `feat_dev`；同上环境（exporter-http 1.45.2） | 进程内起 HTTP 服务端，`TelemetryLogsBackend(exporter=otlp_http)` 提交 mark 一条、`force_flush`，服务端按 protobuf 解析请求体断言 | 通过：1 次 `POST /v1/logs`、请求体解码为 `ExportLogsServiceRequest`，`feature`/`kind`/`source.package_id`/severity 核对一致 | 同上 |

### 可见行为、副作用与证据有效范围

- 插件侧可见行为经真实 `ExtensionEventBus` + `ops.build` 链验证：`await ops.telemetry.log/mark(...)` 返回 `None`，fake sink / InMemory LogExporter / 文件 JSONL 三类独立读取点核对提交内容（事件名、feature/kind/reason、props 折叠、source 三分支、session、trace 关联有无）。
- 双开关矩阵经共享 runtime 实测（未初始化 / 总开关开 Logs 关 / 两开关全开 / shutdown 后）。
- 证据限定 opentelemetry-sdk 1.45.2；OTLP gRPC 分支经进程内 gRPC 服务端回路验证（见执行表），真实 Collector 联调未执行。候选版本升级或换宿主需重验 gRPC 分支。

## 验证结论

- 已证明范围：设计第 5 节验收场景全部有证据（含两类记录、三 kind、缺 reason 拒绝、props 全约束、Handler 匹配/短路/改写、两包同名事件按 `source.package_id` 区分、嵌套调用重定来源、平台/unknown 来源、双开关、file 导出目录与行内容、队列失败隔离、Span 有无关联）；OTLP gRPC 经进程内服务端回路验证（非真实 Collector）。
- 未覆盖或未通过的承诺：真实 Collector/后端联调；平台业务具体上报点（设计声明逐项接入，本期零接入属预期）。
- 可支持的交付判断：事件契约、Ops、门控、file 与 OTLP gRPC 导出管线满足设计验收；对接真实 Collector 属部署侧验证。

### 覆盖与资料同步

- 已盘点/理解：`core/events` 注册、匹配、链执行与 `ops.build` 机制；`extensions/observability` runtime / config / file_exporter 模式。
- 已检视：本次全部新增与修改文件；`core/events` 导出契约测试同步更新。
- 已验证：见上表。
- 资料同步：设计移入 `designs/active/`（stage/status/updated 更新）；`extensions/observability/AGENTS.md` Scope 补 `telemetry_logs.py` 条目；`core/events` 模块本地文档无涉及（公共机制未变）。Team / jiuwenswarm 宿主侧接线文档未更新——接线属宿主装配，不在本仓范围。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| OTLP gRPC 导出已本地验证、未进 CI | 验证以进程内 OTLP Logs gRPC 服务端回路执行（装 `--extra observability` 后），未固化为仓库测试 | gRPC 序列化/发送正确性有证据（1 次 Export、2 条记录、全字段核对） | 需要时可把该回路固化为 `--extra observability` 环境下的 opt-in 测试 |
| 宿主未接线 `attach_telemetry_to_bus` | 接线属平台（jiuwenswarm）初始化代码，本仓只提供入口 | Team / 单 Agent 进程不调用则 gate 恒关，Ops 静默 no-op（不破坏现有行为） | jiuwenswarm 在 `Registry.init(host_handlers=...)` 前调用 `attach_telemetry_to_bus(bus)` |
| 平台业务上报点零接入 | 设计第 1 节声明"按业务分析需求逐项接入" | 无压缩降级等平台 `mark` 数据 | 各业务入口按需调 `emit_telemetry_*`（component 绑定模块标识） |

## 实施演进与修订（发生时填写）

无。
