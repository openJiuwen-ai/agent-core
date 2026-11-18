# 用户指令遵从性评估

`check_instructions` 是独立的 LLM-as-Judge 评估入口。它读取已有产物与结构化要求，
逐条输出结果及独立的 `instruction_issues`，不拆解用户原始指令、不生成修改、不接受版本。

## 独立调用

```python
from openjiuwen.rsi.artifact_rsi.ppt_opt import check_instructions

report = check_instructions({
    "evaluation_id": "instruction-1",
    "requirements": [
        {"requirement_id": "R1", "requirement": "恰好 8 页", "category": "structure",
         "rule": {"type": "slide_count", "exact": 8}},
        {"requirement_id": "R2", "requirement": "必须包含风险分析", "category": "content"},
        {"requirement_id": "R3", "requirement": "采用简约商务风格", "category": "style"}
    ],
    "pages": [
        {"slide_id": 1, "html_path": "/server/deck/slide_01.html"}
    ],
    "deck_slide_ids": [1],
    "options": {"model": "YOUR_MODEL"},
    "output_dir": "/server/reviews/instruction-1"
})
```

输入仍为 HTML 及可选 PNG/state 缓存。渲染需要 `ppt-review` 可选依赖和 Chromium。
OpenAI 兼容模型通过 `OPENAI_API_KEY`、`OPENAI_BASE_URL` 配置；风格和视觉要求需要支持图片输入。
仅显式页数规则不需要浏览器或模型，校验实际提供且可读取的 HTML 页范围。

`source_run` 可选，其目录结构与现有 Review 一致。若提供，blueprint 用作整稿页码清单，
源材料仅作事实证据，不替代用户要求。若不提供，调用方可通过 `deck_slide_ids` 声明可信的整稿
页码清单；该清单应由上游解析产物得到。没有完整页码清单或只提供部分页面时，整稿要求为 incomplete。
`scope_slide_ids: [2,3]` 指定局部要求；省略或 null 表示整稿。

## 要求与判定

每条要求包含唯一 `requirement_id`、非空 `requirement` 和 `category`：
`visual_quality/style/content/structure/other`。

- `enforcement` 可显式指定 hard/soft；默认 style 为 soft，其余为 hard。
- visual_quality 只能为 hard；遮挡、越界、文字不可读属于视觉质量，风格喜好属于 style。
- 任一 hard 要求确认违反使指令评估失败。soft 不满足仍输出问题，`blocking=false`，允许通过。
- 所有要求都需要得到结果。执行失败、冲突或证据不足使覆盖不完整；不会以软偏好为理由掩盖模型错误。
- `requires_source=true` 表示必须提供源证据。未提供 source_run 时无法确认符合。
- `rule` 目前仅支持 `{"type":"slide_count","exact":8}` 或 min/max 范围；禁止从描述中猜测规则参数。
  exact 与 min/max 不能混用；相互冲突的硬页数规则均返回 incomplete。

每个模型任务使用专用 Prompt、当前要求、全部要求（用于发现冲突）、实际页面对象与阅读视图。
视觉及风格任务同时接收真实截图。模型不执行工具循环。
通过、失败及无法判断均需解释；文本通过结论要求实际对象引用，局部违反要求实际对象或图像证据。
全局内容缺失可使用完整检查范围作为缺失证据，不编造不存在的元素。
模型 JSON 或引用非法时最多补试一次；仍非法则该要求为 error，不能当作没有问题。

## 与现有入口集成

```python
quality_and_instructions = review_run(
    run_path, output_dir,
    options={"model": "CONTENT_MODEL", "instruction_model": "INSTRUCTION_MODEL"},
    requirements=requirements,
)
```

`check_turn` 和 `check_submission` 的请求对象同样接受可选 `requirements`，
可在 options 中设置 `instruction_model`，默认沿用内容模型。
spatial-only turn 无 source_run 时可提供 `deck_slide_ids`；缺少整稿范围证据的全局要求不会通过。
前置检查失败时指令报告明确记为未能评估，不伪造通过。

`check_step` 保持操作安全检查职责，不调用指令评估。
不传 requirements 时，原有报告版本及行为保持不变；显式传空列表会被拒绝。

传入 requirements 时返回 1.1 汇总报告：

- 原有 `issues` 继续只含质量问题，新增 `instruction_issues` 单独保存指令问题。
- `quality_status` 与 `instruction_status` 分别保存两类结论。
- `quality_report_path` 指向原始质量报告；`instruction_report_path` 指向独立指令报告。
- 任一质量失败或硬要求失败使整体 failed；全部适用检查完成且无阻断问题才 passed。
- 原生内容报告 1.0、联合报告 2.0 及原有视觉阻断规则保持各自含义。

指令报告为独立 1.0 协议，包含 `requirements`、`requirements_sha256`、`requirement_results`、
`instruction_issues`、`coverage_complete`、`snapshots` 和 `report_path`。
每条已确认的问题包含稳定的 `instruction:<requirement_id>` 标识、分类、hard/soft、blocking、
违反原因、修改建议及证据。incomplete/error 放在逐项结果中，不混入已确认的问题列表。
要求变化后重新评估；当前实现不复用指令判断缓存。

```text
output_dir/
  report.json                       # 集成时的 1.1 汇总
  quality_report.json               # 原质量协议
  native/ 或 native_content/        # 保留原生评估产物
  instruction/
    request.json
    instruction_report.json
    frozen/
    snapshots/
    judge/
      <hashed_requirement_id>_attempt_1.request.json
      <hashed_requirement_id>_attempt_1.response.txt
      <hashed_requirement_id>_attempt_1.usage.json
```

独立调用时，instruction_report.json、frozen、snapshots 和 judge 位于传入的 output_dir 下。
目录必须是新目录。输入与要求被冻结并计算哈希；执行期间修改文件会使结论失效。
报告无法落盘时抛出框架 BaseError，不返回不存在的报告路径。
模型凭证只从进程环境读取，不写入这些文件。

可运行 [JSON 请求示例程序](../../../examples/rsi/ppt_review/instruction_review_example.py)：

```powershell
python examples/rsi/ppt_review/instruction_review_example.py D:/reviews/instruction_request.json
```
