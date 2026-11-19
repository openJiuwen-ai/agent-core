# 错误处理与重试

### 下游执行者失败处理

预置模板 `open_pptx` 失败时按错误修正复制回执的同一 `requestId`，或将 `output_dir` 放进宿主授权范围后重新 `prepare-assets` 复制并打开；修正后最多再试一次。两次仍失败即报告未完成，**不得退回 `createIfMissing` 多页空白 deck**。`prepare_slide_shell` 报当前页数不是 1 时，先打开单页模板副本再建壳。

预置实例记录中应保留铬层的普通模板内容页失败，优先按 [原生页面实例与恢复记录](../page-preparation.md#3-大纲门禁后补差额) 由主控恢复现有铬层，再由 main agent 在当前页重试；失败页保持原 ID 和页位，继续处理其余页面。

| 失败场景 | 检测方式 | 处理策略 |
| --- | --- | --- |
| 素材 bootstrap/parse-docs 未生成 doc_summary.md / doc_manifest.json | Main 检查两个文件不存在，或 manifest 没有 converted 文档 | 用同一命令重试 `parse-docs` 一次；仍失败则告知用户文档解析失败，询问是否手动提供主题和内容 |
| 素材 bootstrap/parse-docs 的 anydoc 运行时缺失 | CLI 错误含 `anydoc runtime asset missing`；或 `doc_manifest.json` 的 `parserRuntime.anydoc.available` 为 false | 属部署包不完整（`packages/core/assets/anydoc/` 未随包发出）。由 Main 报告缺失路径并提示重新部署 skill；没有可回退的第二引擎——markitdown 与 Python 子系统已移除 |
| outline-planner 未生成 outline.md | 检查 outline.md 是否存在 | 使用当前可用执行者重试一次，仍失败则告知用户；outline.md 缺失时不进入阶段 3 |
| main agent 中断/上下文恢复 | 当前调用中断，或下一次继续时只有部分页面完成 | 读取当前文档、实际页序和 `native_progress.json`，只续做未完成页；不清页、不重放已完成页；缺少回执先核对实际状态 |
| main agent 单页失败（首笔拒绝或 回执 `layoutAudit` 非通过） | main agent 读取当前页后仍无法通过检查 | 在当前对象上按 §七修复，单页首笔与修复合计最多两轮；仍失败记未完成页并继续后续页，不删除页面、不降级 stub |
| 页面仍未完成 | main agent 的页级循环达到预算 | 记录未完成原因，继续后续页面，并在交付摘要披露 |
| 图片全局准备失败（来源探测或本地图 stage 异常） | §2.3 各步回执 | 重试 1 次；仍失败则记录警告，阶段 3 降级为无图片布局，不阻断流程 |
| 用户期望型图片要求无法满足 | 图片全局准备回执中的降级说明 | 不中断 PPT 流程；main agent 使用无图片或替代表达布局，并保留降级原因 |
| 用户禁配图页出现内容图片 | main agent 的当前页检查 | 在当前页删除图片对象并提交无图布局修复；不能通过时记未完成并继续后续页 |
| `compose_slide` / `apply_ops` 的 op 被拒（guided error） | 返回 guided error，指出非法 op 名或越界字段 | **op 契约是边界**：按 `describe_ops` 给的签名改该 op 后重试该页；阶段 3 只有这一条路 |
| 元素坐标越界 / 结构字段非法 | guided error，或 `layoutAudit` 直接报出界 | 改该元素的 `offset` / 布局参数后重试该页 |
| 单页 `layoutAudit` 报溢出 | `compose_slide` 返回的 `layoutAudit` 含非 minor issue | 只在当前页对象上按序修复：① `execute_slide_script` 的 `setBox(id,{y,h})` 定点放大或移位 → ② `apply_ops` 改该元素 `offset`；结构性问题无法在预算内修复时记录未完成并继续后续页，不删除或重建该页 |
| 单页审计修复超过 2 轮 | 同一页连续 2 轮修复回执仍有 issue | 跳过该页继续其余页，**在交付摘要中明确列出未完成页**，不静默降级。修页只调版式：不缩字号、不裁切、不遮盖溢出 |
| `save_pptx` 失败 | `save_pptx` 报错 / 未返回 saved | 用刚核对的 `revision` 重试 1 次；仍失败则报告失败阶段，未落盘的 PPTX 不交付 |
| 工具列表看不到 `open_pptx` | 本次请求的工具列表 | **停下，报告「本次请求未注册 PPT 打开工具」**。不得改用别的工具拼 PPTX，不得自建 MCP 客户端，不得 curl 或手搓 HTTP 直连 `:27201`。PPT 工具按请求注册；用户连接器列表没有 `pptx-mcp` 不代表服务未启动。由维护者检查本次请求的 MCP 字段与注册日志，不提示 `/mcp reconnect pptx-mcp`。绑定前编辑与读取类工具名只是未绑定桩（调用返回不可重试的失败），真实编辑工具在 `open_pptx` 成功绑定后才注册 |
| 编辑工具返回「未绑定」契约（本请求没有绑定文稿） | 编辑/读取工具返回 `jiuwenswarm.non_retryable.v1` 契约，`retryable:false` 且 `suggested_tool` 为 `open_pptx` | **这是未绑定，不是工具缺失**：用本会话副本的 `workingPath` 与 `requestId` 重新 `open_pptx` 完成绑定后继续。不要重试该工具（契约本身不可重试），不要改用手写脚本（python-pptx 等）拼 deck，也不要据此判定本宿主没有原生能力 |
| `open_pptx` 报 `already opened another copy` | 工具错误信息含该句 | 说明 live MCP 已绑定另一个副本——**通常正是运行中的桌面应用本身**（桌面应用与 `dev:pptx` 共用同一个 Electron 与 `:27201`，二者只能活一个）。处置：先 `close_pptx` 关闭其它副本再重试；目标 deck 已在应用内打开时，改用 `POST /rebind`（带 `OFFICE_CLAW_PPTX_PROCESS_TOKEN`）指向该副本。**不要**为此执行 `pnpm dev:pptx --restart` / `--restart --force`：只有在能确证占端口的是 `dev:pptx` 自己的 standalone 宿主时才会替换；识别为运行中的应用（含安装包形态）、未知进程或非本项目的监听者时一律拒绝并 exit 1，既不解绑副本，也不替你杀掉占用者。需要清理残留时，先确认 `:27201` 上不是应用、也没有正在服务的 MCP，再由维护者人工停掉残留进程 |
| `open_pptx` / 绑定失败（`NO_BOUND_PPT_SESSION` 或文档失效） | 工具返回上述错误码 | 重新 `open_pptx` 绑定，读取新的文档身份、revision 和页序，再由 main agent 继续；不得把绑定失败当成普通页失败 |
| 写入请求未知结果 | 请求超时、连接重置或回执不完整 | 先读取实际文档和目标页，确认是否已经提交；同一会话内未知结果可用原参数和原 `requestId` 重试，确认已提交后不得重复创建 |

### 重试机制

- main agent 单页：首笔与修复合计最多两轮，仍失败记未完成页并在交付摘要披露，继续后续页。
- 普通分支单页构图：每页最多两轮布局修复，检查入口按 pptx-writer §七；超限记未完成，不静默降级。
- main agent：中断或上下文恢复后读取当前文档和进度续做；不从完整空壳重放已完成页。
- 其他未特指的阶段任务最多重试 1 次（总共 2 次机会）。
- 恢复时重新读取对应执行规范，由 main agent 续做；不创建 PPTX 绘制子代理。

```
上次生成失败：{failure_reason}
本次须避免同类问题。
```

### 产物验证清单

Main Agent 在每个下游任务完成后执行验证：

- **素材 bootstrap 完成后**：检查 `{output_dir}/doc_summary.md`、`{output_dir}/doc_raw.md`、`{output_dir}/doc_manifest.json` 是否存在，且 manifest 至少包含一个 `converted` 文档；Main Agent 只读取 CLI 产出的 summary、manifest 与路径，不读取完整 raw。若 `imageStats.kept > 0`，还必须在 document-image-understander 回填后验收 map 中没有 `visionSource:"pending"`。
- **outline-planner 完成后**：检查 `{output_dir}/outline.md` 是否存在且非空。
- **阶段 3 完成后**：main agent 已记录每页布局检查回执、对象映射和未完成原因；完成或明确部分交付后保存当前结果并披露未完成页。
- **图片全局准备完成后**：确认 `{image_sources}` 可用性结论与本地图 stage 结果；失败时重试一次，仍失败则继续无图片布局，并记录图片要求降级信息；若用户禁配图页被安排了内容图片，视为准备失败并重试一次
- **阶段 3 交付前**：`get_deck_outline` 核对当前页序和 revision → `save_pptx({expectedRevision: revision})`；不重放已完成页面；未完成页与原因记入交付摘要；`speaker_notes: true` 时把缺 `- **演讲备注**：` 行的页号记入未完成清单。
- **阶段 3 pptx构建（提交与交付）完成后**：`save_pptx` 返回 saved，落盘路径为绑定路径。
