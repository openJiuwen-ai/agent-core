# PPTX 文件副本准备与打开

用户在 prompt 中指定 `.pptx` 路径、附件或文件引用时使用。只通过 Live MCP 编辑；不转换为 HTML。输入文件必须已在编辑器宿主可访问的位置，远程附件先由宿主落盘。

## 1. 确认能力与产物位置

先确认宿主提供的 MCP 工具中存在“按文件打开编辑器并将本任务绑定到该文档”的能力。OfficeClaw 提供 `open_pptx {workingPath, requestId}`；requestId 使用复制回执里的同一个标识。其他宿主以其公开 schema 为准。本仓库不实现编辑器服务；工具缺失时报告“缺少 MCP 打开并绑定 PPTX 的宿主能力”，不虚构调用、不退回 OfficeCLI、不要求用户把普通未打开文件请求改成手工操作。

沿用用户指定的产物目录，未指定时使用主控已确定的绝对 `{workspace_root}` 下独立任务目录。不要为文件编辑收集主题、页数或视觉风格；不要求 Chromium，也不创建 HTML pages。

## 2. 创建一次工作副本

`{skill_directory}` 直接取技能加载结果中的同名字段，即包含本技能 `SKILL.md` 的目录；它已经是 `pptx-craft` 包根。目录树首行 `pptx-craft/` 表示这个目录本身，不是额外子目录。打包 CLI 位于 `{skill_directory}/packages/cli/dist/cli.js`，不要再次追加 `pptx-craft/`。其他生成流程使用的 `{skill_root}` 是它的父级技能集合目录，本路由不需要通过该变量推导 CLI。

输出示例为 `{output_dir}/原文件名-编辑版.pptx`，尊重用户指定的输出文件名。调用：

```bash
node "{skill_directory}/packages/cli/dist/cli.js" prepare-pptx-copy \
  --source "{source_pptx}" \
  --output "{working_pptx}" \
  --request-id "{copy_request_id}"
```

成功 JSON 的 `workingPath` 是后续打开目标，`receiptPath` 是副本来源回执。首次 `reused:false` 时副本与原件的字节和 SHA-256 一致；`reused:true` 表示同一准备任务的副本已经存在，当前副本可能已经编辑，不能再次覆盖。`opened:false` 明确尚未打开。

这一步是 Live 文件边界的特定例外：只复制和校验字节，不解析或修改 OOXML。原件始终只读，目标必须是独立副本。命令报目标冲突、回执冲突或 `.lock` 残留时不得通过删除副本/回执/锁来强行重建。

后续轮次可以复用的只有三样：工作副本文件本身、`receiptPath` 回执和 `requestId`；它们留在磁盘与会话记录里，不需要重新复制一次。MCP 绑定**不能**复用：它按每条新消息重新建立。新一轮开始时只有 `open_pptx` 与一批未绑定桩——除 `open_pptx` / `switch_file` / `ping` 之外的编辑与读取类工具名（如 `get_deck_outline`、`apply_ops`）都只是桩；这些名字出现在工具列表里**不代表**本请求已绑定，调用它们只会返回“未绑定”的不可重试失败并提示改用 `open_pptx`，真实编辑工具要在本轮的 `open_pptx` 成功后才替换掉对应的桩。所以新消息在读取或编辑之前必须重新 `open_pptx`（沿用它自己的 `workingPath` 与 `requestId`）；历史里那些成功的编辑工具调用属于已经结束的请求，不能当作当前已绑定的依据。

## 3. 通过 MCP 打开并精确绑定

把回执的 `workingPath`（或宿主登记它的 artifactId）交给打开工具，携带该打开操作稳定的 requestId。打开原件、使用系统 `open` 命令或靠焦点切换都不满足此步骤。

等待宿主返回 ready；pending 时使用宿主返回的 operationId 查询同一操作，不重复创建窗口。成功结果需给出精确 `documentId`、最新 `revision` 及宿主 surface 引用，同时由连接器把该文档 capability 绑定到本次 Live MCP 通道。窗口创建/聚焦并不等于解析和绑定就绪。

随后执行 `get_deck_outline {detail:"compact"}`，其 documentId 必须与打开结果一致。不一致即停止写入；不能把当前焦点窗口当作副本。已有其他文档打开时保留其工作状态；本任务打开副本，不替换其他窗口的未保存文档。

## 4. 编辑、保存副本并交付

加载 [Live 编辑](edit-live-pptx.md)，使用返回的身份与最新 revision。核对内容和布局后，文件修改任务调用 `save_pptx` 保存绑定副本并核验成功；用户要求只预览/不保存或只读检查时不保存。

保存后交付 `workingPath`。不得把初始复制文件当成编辑产物；Live 编辑只能走 MCP 工具。失败时说明复制、打开、绑定、编辑或保存中的具体失败阶段，保留已有副本和恢复状态，不把原文件作为替代输出。
