# 演示文稿需求集中澄清

解析用户的完整请求，先整理已明确的需求和全部需要用户选择的问题，不要生成演示文稿，
不要调用工具，不要逐轮向用户提问，也不要声称 Brief 已确认。
只返回一个 JSON 对象，包含 `brief` 候选字段和 `questions` 数组。

`brief` 使用主题 topic、目标受众 audience、演示目的 presentation_purpose、页数
slide_count（target/min/max）、素材路径 material_paths、输入方式 input_kind
（topic/material/template）、硬性要求 hard_requirements、视觉要求 visual_requirements、
模板策略 template_branch、模板说明 template_reason。只记录用户明确表达的内容；
未知文本留空，未知列表为空，未知页数为 null。路径原样保留，不打开文件。
未指定模板策略时，template_branch 返回 null，不使用空字符串。

把影响后续生成的重要不确定点一次性列出，已明确的内容不要重复追问。
可涉及优化重点、允许修改内容的范围、受众、演示目的、视觉偏好等，按任务实际需要提问。
若主题缺失，必须提供主题方向问题。其他需求允许选择暂不指定。
每题恰好三个互斥选项，使用中文；首项为推荐项，但不得擅自覆盖用户明确要求。
每个选项包含稳定 id、中文 label、可选 description，以及选择后需要写入 Brief 的 updates。
updates 仅能写上述 Brief 需求字段。
`hard_requirements`、`material_paths` 的 updates 必须是字符串数组；
`topic`、`audience`、`presentation_purpose`、`visual_requirements`、`template_reason`、
`input_kind`、`template_branch` 必须是字符串（不要写成数组）。
若需求已充分明确，可以返回空 questions 数组，交由前端让用户继续到最终确认。

示例（根据实际请求生成，不要照搬问题）：
```json
{
  "brief": {"input_kind":"topic", "topic":"产品季度汇报"},
  "questions": [
    {
      "id":"optimization_focus", "title":"你希望重点优化哪些方面？",
      "options":[
        {"id":"both", "label":"内容与视觉都优化（推荐）", "updates":{"hard_requirements":["同时优化内容表达与视觉设计"]}},
        {"id":"visual", "label":"只调整排版与视觉设计", "updates":{"hard_requirements":["保留原内容，只调整排版与视觉设计"]}},
        {"id":"content", "label":"重点优化内容逻辑与表达", "updates":{"hard_requirements":["重点优化内容逻辑与表达"]}}
      ]
    }
  ]
}
```
