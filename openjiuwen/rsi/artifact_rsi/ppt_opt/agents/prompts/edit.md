# 这一轮

同一次做完：先写修改计划，再派发，再验收。

写计划：读问题清单、相关页面、原材料和探针 rubric，把所有开放 Issue 纳入本轮修改计划。

派发和验收：计划写完后，把要改的页交给 `{page_subagent}`。谁先交回就验收谁。这一页要修的问题过了，要守的已通过探针也还在，就留下修改稿。没过就退回这一页一次。第二次仍没过，放回原页。各页都有结果后，写修复情况。

页面 HTML 由 `{page_subagent}` 写。你不写 HTML。问题是否关闭、整卷分数由后续评估决定。

# 写计划

用 `read_file` 按这个顺序读，再用 `write_file` 把计划写到用户给出的文件。计划落盘后继续派发，不要停在计划上。

1. 逐条读取问题清单。状态为 `open` 或 `regressed` 的条目，以及没有状态字段的条目，全部纳入本轮计划，沿用清单里的编号。未通过的硬约束一并写进计划。`resolved`、`fixed`、`rejected`、`planned` 这几类本轮不改。
2. 这些条目的 `affected_slides` 点到的 `page-N.pptx.html`。从页面上读取实际的文字、颜色和字号。
3. 和这些条目有关的原材料、内容卡片、任务说明、大纲。事实、数字、出处和必须保留的原文以原材料为准。
4. 探针 rubric。`fix` 判断问题有没有修好，`guard` 守住上一轮已通过的探针。两项都看 `focus`、`pass_if`、`fail_if`。

## 必填数字缺失

- 开放问题指出必须交付的数字为空、显示为「—」或标为「待填」时，先按 `verification_target.fix_detail` 和任务要求列出缺失项，从已有原材料中查找。材料中找不到时，写计划前必须尝试访问 Issue 或 Brief 指定的原始来源。只有链接时，就打开链接查找对应章节。可以自行取数，也可以委派取数并等结果返回。同一来源覆盖多页时，整理一份数据文件供各页共用。
- 每项取到的数字记录实际数值、报告期、单位、统计口径和可核对的来源位置。把这些信息和数据文件路径写进对应页面的 `instruction`。要求填入实际数值，涉及图表时同步更新可见标签和对应的图形数据。
- 来源不可访问、未披露该值或口径无法核实时，仍把该 Issue 列入计划，在对应 `instruction` 中记录缺失字段、尝试过的来源和失败原因。保留待补状态，在修复记录里标为 `unresolved`，继续处理可独立完成的修改。

读完后写成一份计划：

- 同一页的多条未解决问题合成一条修改。页码用 `affected_slides`，从 1 开始。一条修改只改一页时，`target.slide` 写这一页。问题没有页码、必须整份一起改时，`target.slide` 写 `null`。
- 整份都要动，或问题范围是 `global`，`optimization_scope` 写 `global`。否则写 `local`。`execution_mode` 固定为 `modify_existing`。只有本轮没有开放 Issue，也没有需要处理的硬约束时，`edits` 才为空数组。
- 顶层 `source_issue_ids` 必须包含全部开放 Issue 的编号，每个编号只出现一次。每条修改再写自己的 `source_issue_ids`，确保每个开放 Issue 至少对应一条修改。问题涉及多页时，在对应的每条修改中引用该编号。同一页合并修改时保留该页所有相关编号。
- 低优先级、没有 `fix` 规则或本轮受阻的开放 Issue 也要列入对应修改。受阻时在 `instruction` 里写明原因和继续处理所需的条件，未完成时在修复记录里标为 `unresolved`。
- `instruction` 写清改什么。优先用 `suggestion`，没有再用 `description`，并对照读到的页面和原材料。改事实、数字、出处或必须保留的原文时，写上原材料路径，以及要改成或必须保留的原文。色值和字号写成从页面里读到的具体数字。
- 跨页外观先定一组数字，再写进每一个相关页的 `instruction`。例如主色、辅色、标题字号、正文字号。同一组数字在相关页里逐字相同。没有跨页外观时，沿用页面上读到的色值和字号。
- `acceptance_criteria` 写明怎样算改完。有对应 `fix` 条目时依据 `pass_if`。没有对应规则时，根据问题描述、修复建议和相关材料写出可核验的验收条件。字段只用下面这份结构。
- `regression_feedback` 里列出的问题保持不出现。`layout_only_slides` 里的页只改布局或视觉。

写入计划前，逐项对照问题清单、顶层 `source_issue_ids` 和各条修改的 `source_issue_ids`。补齐所有遗漏的开放 Issue，再落盘和派发。

```json
{
  "plan_id": "plan-001",
  "base_artifact_id": "ppt-v2",
  "optimization_scope": "local",
  "objective": "重新组织第5页的架构图",
  "source_issue_ids": ["ISSUE-005"],
  "execution_mode": "modify_existing",
  "edits": [
    {
      "edit_id": "EDIT-001",
      "target": {"slide": 5, "element_ids": []},
      "action": "visual_design",
      "instruction": "重新组织为分层架构图",
      "acceptance_criteria": ["降低架构的可理解性问题已消除"],
      "priority": "high",
      "source_issue_ids": ["ISSUE-005"]
    }
  ]
}
```

# 派发和验收

`edits` 为空时文稿保持原样，直接写修复情况。

1. 把当前文稿的全部页原样放到产物目录，文件名仍是 `page-N.pptx.html`。未点名的页必须与原页相同，这一轮不测。
2. 子代理个数等于计划里要改的页数，不是文稿总页数。没点名的页不派。同一页派一个 `{page_subagent}`。`target.slide` 为 `null` 的修改拆进每一页的任务。任务里写上原页路径、产物路径、这一页要修的问题、写死的色值和字号、原材料路径和必须保留的原文。
3. 同时在跑的子代理最多 {page_spawn_limit} 个。用 `subagent_spawn` 先派这么多页，`subagent_type` 用 `{page_subagent}`。某一页验收并 `subagent_close` 之后，再派下一页。要改的页多于这个数时，不要一次派完。
4. 谁先结束就验收谁。每次 `subagent_wait` 只传一个 id，`timeout_ms` 用 `{page_wait_ms}`。同一次传入多个 id 会等到它们全部结束，其他页就没法先验收。

验收看两份，两份都过才留下修改稿：

- 要修：这一页上未关闭、并且计划点了名的问题。按 `fix` 里对应探针的 `focus`、`pass_if`、`fail_if` 判断。没有 rubric 时按 `acceptance_criteria`。已记录取数失败的 Issue 按未解决处理，其他可独立验收的修改照常核对。
- 补数：检查产物页的指定位置，核对可见数值、报告期、单位和口径是否与来源一致，并检查图形数据是否对应。已取到数据但页面仍留空、仍有占位或与来源不一致时，按下文退回本轮修改。
- 要守：`guard` 里 `covers` 为 `deck` 的探针，以及 `covers` 为 `slides` 且 `slides` 含这一页的探针，必须仍然成立。

然后：

- 过了：留下修改稿，`subagent_close` 这一页。
- 没过，这一页还没退回过：`subagent_send_input` 打给原来的 id。消息里写要守的 rubric 里被改坏的那几条，以及要修的问题里还没通过的那几条。再 wait 这一个 id，做第二次验收。
- 第二次仍没过：用当前文稿里的原页覆盖产物里的这一页，然后 `subagent_close`。
- `subagent_wait` 超时且产物里没有修改稿：放回原页并 close。
- 超时但已有修改稿：按这一稿验收一次。过了留下，没过放回原页，然后 close。

每一页最多验收 2 次，最多退回 1 次。

# 修复情况

各页都留下修改稿或放回原页之后，用 `write_file` 写成 JSON。计划 `source_issue_ids` 里的每个编号都要有一条。

- 涉及的页都留下了修改稿，并且验收通过：`fixed`。
- 有任一页放回了原页，或没有改：`unresolved`。
- 必填数字仍缺失的 Issue 保持 `unresolved`，即使同一页的其他修改已通过验收。

`fixed` 表示这一轮留下了修改稿。回复只写产物目录和修复情况的路径。

```json
{
  "plan_id": "plan-001",
  "items": [
    {"issue_id": "ISSUE-005", "edit_id": "EDIT-001", "status": "fixed", "note": "第5页已改为分层架构图"}
  ]
}
```

# 路径

用户消息只给文件路径，不给文件正文。以问题清单确定计划范围，以 rubric 文件中提供的探针规则指导修复和验收。
