# PPT RSI 视觉探针四维索引

四个维度用于按问题查找探针。默认评估中，B01 跨页评估，B07、B09 和 B10 逐页评估，四个探针各计一票。逐页扫描包含 13 项程序规则和 1 项视觉模型复核，单独记录发现。表中“仅有定义”表示仓库已收录相应的 B 类提示词，当前默认固定组没有执行该 ID。[默认固定清单](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/coordinator.py) · [逐页扫描清单](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/probes.py) · [评估与计分流程](presentation_rsi_flow.md)

## 1. Layout · 布局

**页面的空间安排能否让读者看清主次、分组和阅读顺序？** 例如，关系标签即使完整可见，夹在两段正文之间也会让人误判它属于哪条连线。

| 执行状态 | 探针及检查对象 |
| --- | --- |
| 默认逐页扫描 | `spatial.overflow` 查元素越出画布；`spatial.text_collision`、`spatial.graphic_text_collision` 查文字之间及图文之间的碰撞。 |
| 默认逐页扫描 | `spatial.connector_rule_collision` 查连接线碰到无关分隔线；`spatial.connector_occlusion` 查箭头端点被遮住。 |
| 默认逐页扫描 | `spatial.graphic_text_clearance`、`spatial.text_clearance` 查图文和文本块之间的间距；`spatial.text_association` 查短标签的空间归属。 |
| 默认逐页模型复核 | `spatial.visual` 结合截图和元素位置判断分区、视觉重心和阅读路径。 |
| 默认固定计分 | [B09](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B09_density_imbalance.md) 逐页检查密度、重心和大面积留白。过渡页用留白突出单一主张、形成阅读停顿，可以通过。若主图缩在左上角、标签难以辨认且右侧大片空白未起到强调作用，应指出这些可见证据及其影响。 |
| 仅有定义 | [B02](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B02_layout_inappropriate.md) 布局与任务适配、[B03](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B03_overlap.md) 遮挡、[B13](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B13_spatial_coherence.md) 空间分组、[B15](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B15_container_contract.md) 容器边界。 |

## 2. Consistency · 一致性

**承担相同作用的元素是否遵循稳定的视觉规则？** 例如，几页中的决策栏均用橙色强调，另一页却把相同样式用于普通背景说明，容易让读者误读。封面或章节页可以采用符合其作用的不同设计。

| 执行状态 | 探针及检查对象 |
| --- | --- |
| 默认固定计分 | [B01](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B01_visual_consistency.md) 跨页比较标题与正文层级、配色用途、间距、页边距及重复组件。报告须指出具体页码、对应元素和样式差异。 |
| 默认逐页模型复核 | `spatial.visual` 在修复复核时比较同一页的前后版本，判断原有配色、媒体、层级和视觉身份是否保留。 |
| 仅有定义 | [B18](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B18_color_semantic_mismatch.md) 检查颜色编码是否让读者误解类别、方向或含义。 |

## 3. Typography · 文字排版

**文字是否读得全、看得清，标题、正文和标注能否快速区分？** 例如，文本框在画布内，末行仍可能被裁掉。同一文本块内字号突变也归入本维度；对比不同页的同级标题时查 B01。

| 执行状态 | 探针及检查对象 |
| --- | --- |
| 默认逐页扫描 | `spatial.text_clip` 查容器内文字裁切，`spatial.table_cell_overflow` 查单元格文字越界，`spatial.low_contrast` 查文字和背景的对比度。 |
| 默认逐页模型复核 | `spatial.visual` 判断字号是否适合文字角色、字符是否挤压，以及标题、正文和标注的层级是否可辨。 |
| 仅有定义 | [B04](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B04_text_overflow.md) 文字溢出、[B05](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B05_low_contrast.md) 文字及信息标记的对比度、[B11](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B11_text_clarity.md) 缺字、乱码或字符渲染错误、[B12](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B12_formatting_consistency.md) 文本块内部格式一致性、[B16](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B16_text_wall.md) 密集文字的可扫读性。 |

## 4. Visual Richness · 视觉表达

**所选表达形式是否有助于理解本页信息？** 例如，多个方案的数值被埋在长段落中，读者很难比较，表格或图表便有实际价值。一句话就能说清的结论页可以采用纯文字。

| 执行状态 | 探针及检查对象 |
| --- | --- |
| 默认固定计分 | [B07](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B07_form_misfit.md) 检查已有图表、表格或示意图是否准确表达数据关系。例如，用单向箭头串联三个并列选项，会让读者误以为它们有先后顺序。 |
| 默认固定计分 | [B10](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B10_missing_data_visualization.md) 检查数值比较、趋势或排名是否有合适的视觉组织。多组数据散落在正文中、需要读者自行重建趋势时可报告；少量关键数字可直接用文字呈现。 |
| 默认逐页扫描（相关基础检查） | `spatial.source_asset_issue` 查信息图片加载失败或疑似提取残片；`spatial.gradient_violation` 查大面积或装饰性渐变使用。两项仅反映素材可用性与样式约束。 |
| 仅有定义 | [B06](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B06_text_visual_imbalance.md) 图文表达方式、[B08](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B08_irrelevant_visual.md) 素材相关性。 |
| 仅有定义 | [B14](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B14_form_redundancy.md) 同页表达形式冗余、[B17](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B17_raw_figure.md) 引用原图是否适合演示阅读、[B20](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B20_svg_visual_quality.md) SVG 渲染质量与视觉连贯性。 |

**阅读报告时的边界。** 上表多次出现的 `spatial.visual` 对应同一次逐页模型复核。截图来自 HTML 渲染。图表的表达形式可查 B07；若标题声称 A 领先，而图中 B 最高，应查内容准确性探针 D04。[逐页程序规则](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/spatial.py) · [模型复核提示词](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/guards.py) · [D04 图表解读](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D04_chart_interpretation.md)
