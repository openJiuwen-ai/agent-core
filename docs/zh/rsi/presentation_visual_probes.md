# PPT RSI 视觉与内容探针索引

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

## 文字内容探针索引

下表按检查对象归纳默认覆盖。12 个内容 fixed 探针各计一票，跨行引用表示同一探针覆盖多个检查对象。动态探针根据原始需求和已确认的 Brief 生成，四个动态维度每个最多 3 条，合计最多 12 条。同一版 Brief 的后续评估复用同一组定义，具体判据见该任务的 `briefs/revision-N.probes.json`。[默认固定清单](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/coordinator.py) · [动态生成规则](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/_shared/dynamic_generation.md)

| 内容维度 | 检查什么 | 默认 fixed | 默认动态 probe 的相关角度 |
| --- | --- | --- | --- |
| 叙事结构性 | 主旨是否清楚，开场是否交代背景，章节推进是否连贯，标题是否有本页内容支撑，结尾是否回应开场目标。 | [A01](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A01_thesis_clarity.md) 主旨、[A02](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A02_opening_context.md) 开场背景、[A03](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A03_logical_flow.md) 叙事顺序、[A04](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A04_title_content_alignment.md) 标题与内容一致、[A06](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A06_closing_closure.md) 首尾闭环。 | 通用叙事检查由 fixed 覆盖。 |
| 内容完整性 | 指定章节、必讲点和必需结论是否充分呈现，关键信息是否展开，依据是否支撑论点，是否交代影响判断的条件与代价。 | [C01](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C01_required_sections.md) 指定章节、[C02](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C02_must_cover_points.md) 必讲点、[C05](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C05_conclusions_present.md) 必需结论及相关限制。 | **全面性**（`comprehensiveness`）检查信息深度、数据与事实支持、多角度与平衡性。 |
| 洞察力 | 是否解释关键差异及其影响，建议是否回应已识别的问题，什么条件下需要调整下一步行动。 | [C05](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C05_conclusions_present.md) 检查必需结论或建议是否呈现。[D05](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D05_causality_check.md) 检查比较和因果推断是否有依据。 | **洞察力**（`insight`）检查分析深度、问题与方案匹配，以及适用时的后续影响和调整条件。 |
| 指令遵循 | 成稿是否直接回应用户目标，是否遵守明确的地域、时间、对象或交付形式等限制。 | [C01](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C01_required_sections.md)、[C02](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C02_must_cover_points.md)、[C05](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C05_conclusions_present.md) 覆盖明确指定的章节、要点和结论。 | **指令遵循**（`instruction_following`）每条检查一项可从成稿核验的任务目标或明确约束。 |
| 可读性 | **语言理解**检查拼写、语法和语言混用，以及语句衔接、指代和术语是否适合受众。**事实与图表解读**检查数值、单位、分母和计算是否正确，图表标签与文案结论是否符合数据，比较和因果表述是否有依据。 | [D06](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D06_spelling_terminology.md) 拼写、语法、缩写一致性及语言混用。[D02](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D02_numeric_accuracy.md) 数值与计算、[D04](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D04_chart_interpretation.md) 图表及示意图解读、[D05](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D05_causality_check.md) 比较与因果。 | **可读性**（`readability`）检查表达流畅性、指代和术语理解。数值、图表解读和因果核验由 fixed 覆盖。 |

### 默认计分之外的相关检查

| 执行状态 | 探针与检查对象 |
| --- | --- |
| 默认本地检查，单独记录 | [`content.editorial_copy`](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/editorial.py) 扫描内部规划标签、实现字段和 CSS 指令等残留。 |
| 已有定义，可显式选用 | [C03](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C03_evidence_included.md)、[C04](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C04_entities_present.md) 查关键证据和实体是否齐全。[D01](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D01_key_claims_correct.md)、[D03](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D03_entity_accuracy.md) 查关键主张和实体是否准确。[E01](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E01_traceability.md) 查来源可追溯性，[E02](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E02_no_fabrication.md) 查无依据新增，[E03](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E03_faithful_compression.md) 查压缩保真，[E04](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E04_non_misleading_omission.md) 查误导性遗漏。 |
| 仅有定义 | [A05](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A05_detail_allocation.md) 查细节分配，[A07](../../../openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A07_placeholder_slide.md) 查占位页。 |
