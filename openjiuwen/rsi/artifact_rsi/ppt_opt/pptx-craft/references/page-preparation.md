# 页面准备（主控）

在大纲派出后执行，与大纲生成并行；预置与 free 都先完成资产复制。预置的 `--template-dir` 是 `references/styles/<id>`（模板包路由则传模板目录绝对路径）；free 不复制模板，空白页由 main agent 准备铬层。

> **角色母版页模板**：`prepare-assets.mjs` 会把 `template.json` 复制到工作文件同目录，`prepare_slide_shell` 直接读它——`chrome.rolePages` 存在时，每个页位都**克隆它自己角色的母版页**（封面、尾页、以及按 `page-plan.json` 声明的目录 / 正文 / 章节页；背景层栈已烘在页上），而不是插空白页。预置模板清单没有 `rolePages`，因此封面 / 尾页仍是空白页、正文页仍从唯一那页复制，行为不变。预置调用 `scripts/prepare-assets.mjs --template-dir <目录> --output <output_dir/topic.pptx> --request-id <copy_id>`，其中 `--output` 必须是绝对路径（脚本会拒绝相对路径），保留 `{template_assets}` 回执。页面参数按 [变量说明](contracts/variables.md#页面参数归一) 归一。

## 1. 打开产物

| 可用资产 | 调用 |
| --- | --- |
| 已复制模板 PPTX | `open_pptx` 使用复制回执的 `workingPath` 与同一个 `requestId` |
| 无模板 PPTX | `open_pptx` 使用 `{output_dir}/{sanitized_topic}.pptx`、`createIfMissing:true`、新 `requestId`，创建单页空白文件 |

文件名去掉 `\ < > : " / | ? *` 和 Windows 保留名，首尾不用空格或句点，不超过 50 字。已有工作文件直接复用。打开错误按 [错误处理](contracts/error-handling.md) 执行。

预置模板副本打开失败时，依报错修正：复制回执 `requestId` 不同就用同一 `requestId` 重开；输出路径越过授权范围就把 `output_dir` 改到宿主授权范围内，重新复制模板并用新回执的 `workingPath` 与 `requestId` 打开。修正后再试一次；两次仍失败，报告页面准备未完成，**不得用 `createIfMissing` 新建空白页继续制作 preset**。`createIfMissing` 只适用于起初就没有模板的分支。若 `prepare_slide_shell` 报当前页数不是 1，先打开授权范围内的单页模板副本，不在多页空白 deck 上继续。

## 2. 并行预建

工具列表缺少 `prepare_slide_shell` 时报告当前 MCP 尚未加载建壳入口，按现有连接恢复流程处理。打开 ready 后调用 `prepare_slide_shell`，传 `includeCover`、`bodyCount`、`includeEnding` 和本次写入的 `requestId`、文档身份及最新 revision。此时参数来自用户需求，立即建壳。

**角色母版页模板**（`template.json` 有 `chrome.rolePages`）多一个输入：工作文件同目录的 `page-plan.json`。先读人格文件的《成品样张》与《页型表》，按**终稿**写全每一页的 `index` / `role`，内容页写 `cell`（3–9）与 `blocks`（该页参考块数，抄页型表的参考区间），正文至少 4 种格；计划可以比本次建壳长（增量补页不必重写），但不能短，尾页保持在最后一条。缺计划、页码不连续、格号不合格或 `blocks` 非法都会被 guided error 拒绝。建壳回执的 `pagePlanCells` 是本次实际页位 → 格号，`pagePlanBlocks` 是同页位 → 参考块数；逐页写入后 `apply_ops` 回执的 `pagePlanCheck` 会给出「参考块数 / 实际块数」，只告警——**按差额补真实内容，不得拆块凑数**。整本改用 `compose_deck` 落位时读同一份计划（页数与 `pages` 等长、`role` 逐页一致），不要另写。

工具内部按每批 ≤100 个操作顺序执行，首尾为空白页，中间页复用模板源页；无模板则复用空白页。返回真实 slide ID、页位、准备状态与 revision。保留回执；同一网络请求重发使用同一 `requestId` 和参数，接续失败批次用新 `requestId`。

## 3. 大纲门禁后补差额

按内容分支原有门禁验收大纲；`outline_review=true` 时沿用原有审阅流程。将最终总页数换算为 `bodyCount`，合法自动扩页调用同一工具，仅添加缺少的中间页，插在尾页前。已有页位与首尾选择保持一致；角色母版页模板若终稿页数变化，先更新 `page-plan.json` 再补差额（计划只能变长，不能短于本次建壳）。用户审阅后主动减少页数或改变首尾时，主控按最终大纲用 `apply_ops` 对齐页位（每批 ≤100，顺序执行）：减少时删除多余页；新增首尾用空白页；新增正文从保留的模板正文页复制。对齐后 `get_deck_outline` 重新读取实际 ID 与 revision，以该结果冻结页序，再记录实例，直接进入内容执行。

主控在 `prepare_slide_shell` 成功后，使用准备回执并调用 `get_deck_outline` / `read_slide` 写出 `{output_dir}/template-instance.json`，再由 main agent 直接读取。字段最小清单：`source.path`、`source.sha256`、`source.templateDir`；`slides[]` 中每页的真实 `slideId`、`slideIndex`、`role`；以及每个普通模板内容页的 `chrome.fields[field].elementId`、`placeholder`、`box`。记录 `preparedRevision` 和 `requestId`，让恢复时能把源文件、真实页位和外围字段一一对应。工具只负责正常预建与补差额，此类人工对齐后直接进入内容执行。

正常准备完成后冻结工具返回的实际页序。有模板时按实例记录保留恢复依据，main agent 读取资产复制回执中的 `templateDir` 与可用文件路径。

只有首尾的 N=0 空壳已移除模板源页；用户随后改成含正文时：有原生模板则由主控 `undo` 撤回这一次建壳（N=0 只用一批），恢复模板源页，再用 `apply_ops` 按最终大纲对齐；无原生模板则直接 `addBlankSlide`。服务进程重启而准备状态丢失时，也按当前实际页序和原有恢复记录对齐；工具会拒绝把无法识别的多页工作文件当成新模板。

## 4. 进入内容执行

读取最新 revision，确认文档身份和冻结页序后，main agent 直接执行 [pptx-writer](pptx-writer.md) 的逐页循环。普通生成不建立整本 `begin_ai_run`；每页写入、检查和进度更新独立完成，最终按交付流程执行 `save_pptx`。
