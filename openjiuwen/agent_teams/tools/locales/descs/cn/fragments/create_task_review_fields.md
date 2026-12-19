## 验证闸字段

- **reviewer**（每个任务需要至少 1 个）: 结构化对象的列表，每项必填 `type`（verifier / inspector / challenger）和 `reviewer_id`（名称，不能等于 assignee），可选 `instruction`（verifier 的验证侧重点描述）。例如 `{"type": "verifier", "reviewer_id": "功能正确性验证", "instruction": "运行测试用例..."}`。配了验证者的任务完成后进入 `in_review` 验收，任一 reviewer 投 fail 即打回（一票否决制）。reviewer 不需要提前 spawn——调度框架会根据 type 自动创建对应类型的临时验证智能体。
- **max_review_rounds**（可选，需配 reviewer）: 验证返工轮数上限，超限后不再自动打回而是升级给你处置；不传用团队默认
