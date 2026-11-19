# 变量说明

生成变量仅用于生成流程；Live 不要求 topic、page_count 或 style_id。图片转换路由专用的 `{pptx_name}`、`{pptx_name_i}`、`{vision_verified}` 见 [图片转可编辑 PPT](../routes/image-to-pptx.md)，生成流程不消费。编辑模式、文件副本与绑定变量见 [编辑源契约](editing-source.md)。

| 变量 | 说明 | 示例 |
| --- | --- | --- |
| `{topic}` | 用户确认的主题 | "2025 年中国 AI 大模型市场分析" |
| `{page_count}` | 主控归一的目标内容页数（`研究需求：✅`），不含首尾和中间结构页；逐页清单按实际内容项数计 | 8 |
| `{includeCover}` / `{includeEnding}` | 是否预留空白首页 / 尾页，与 planner 使用同一选择 | true / false |
| `{bodyCount}` | 中间页位总数 N，含内容页与中间结构页；只供建壳，区别于 `page_count` | 13 |
| `{content_page_count}` | 内容性页面数（所有 `研究需求：✅` 页面数），仅用于统计研究页数；不决定研究级别或调度策略 | 5 |
| `{total_pages}` | 大纲中的最终总页数；`explicit_sequence` 时必须等于用户明确逐页清单的条目数 | 10 |
| `{page_structure_mode}` | 页面结构口径：`default` 使用默认封面/结束页与现有页数换算；`explicit_sequence` 表示用户给出有序逐页清单，清单就是总页数与顺序权威，不自动插入页面 | "default" / "explicit_sequence" |
| `{style_id}` | 用户确认的风格 ID；阶段 1 归一后为17 套预置之一或 `free`（未指定 → `business-classic`；明确自由发挥 → `free`） | "business-classic" |
| `{style_authority}` | preset 为对应人格文件（含九格样张路径与页型表）；free 为 `free（无预置模板）` | ".../user-style.md" |
| `{template_assets}` | 资产脚本回执：正式模板目录 `templateDir`、产物 `workingPath`、已有 `template.json` 路径及复制回执；仅预置通过该变量消费 `references/styles/<id>/template.pptx`、`template.json` 与字段清单；free 为空 | 脚本 JSON 回执 |
| `{user_requirements}` | preset 视觉参数：逐字保留用户视觉原话；自带版式参考图附阶段 2 实读的绝对路径和布局要点，main agent 直接用于本页，优先于预置。free 的视觉要求写本跑档 | "正文 16 号；参考图 /abs/ref.png：左图右卡" |
| `{audience}` | 目标受众描述 | "企业高管"、"技术团队"、"投资人" |
| `{presentation_purpose}` | 汇报目的，供演讲备注撰写使用（见 [演讲备注](../routes/notes.md) §3 入参表与 §8 prompt 骨架） | "工作汇报"、"产品展示"、"教学分享"、"auto" |
| `{notes_requirements}` | 用户对演讲备注的显式结构与内容要求（阶段 1 从用户原文提取，主控持有至备注阶段，不落 outline.md）；与 `{tone_rules}` 正交——后者管声口，本变量管结构/数量/风格约束 | "每页含核心知识点 + 3 个面向受众的问答；通俗避免术语、能直接用于线下培训" |
| `{tone_rules}` | 演讲备注的语调规则文本，主控经 `tone-style` 取得（降级时一句语调指引），随 outline-planner 派发传入；管声口，与 `{notes_requirements}` 正交 | tone-style 返回的规则文本 |
| `{outline_review}` | 是否在大纲处停下等用户确认（阶段 1 从用户原文捕获，默认 `false`，主控持有至阶段 2，不落 outline.md）。`false` 时阶段 2 门禁通过即进入逐页内容生成，不展示大纲、不提问；`true` 时走两个内容分支的「审阅」小节 | false |
| `{research_depth}` | 研究级别 L1/L2/L3（由 `search_mode`+素材充裕度+用户需求 定级，见 [content-research](../branches/content-research.md)），由 main agent 按 [pptx-writer](../pptx-writer.md) §五 的预算表快搜（L1 搜 ≤2 / 抓 ≤1，L2 ≤3 / ≤2，L3 ≤5 / ≤3） | "L1"、"L2"、"L3" |
| `{search_mode}` | 搜索模式 | "auto"、"no_search"、"force_search" |
| `{source_type}` | 输入类型 | "topic"、"outline"、"description" |
| `{additional_notes}` | 内容侧补充说明，仅传给 outline-planner；视觉要求 preset 走 `{user_requirements}`，free 按 [用户视觉层](../styles/user-style.md) 写 `{output_dir}/user-style.md`（完整八节）；不塞这里 | 用户的额外要求 |
| `{user_dimensions}` | 用户显式给出的分析维度列表（string[]），派发前按 [outline-planner](../outline-planner.md)「用户结构抽取」从用户原文抽取并清洗成干净名词短语；主控持有并透传，**不落 outline.md**。非空时优先于 `focus_areas` 自动推断；非空**且用户未指定页数**时触发扩展模式，页数门禁放宽为 `✅ 数 ≥ page_count`；用户指定页数时仍严格 `==`，维度须在页数内覆盖或报告冲突 | ["方法", "统计结果", "模型能力", "用户偏好"] |
| `{user_structure}` | 用户原文中表达结构意图的片段，**原样保留**（叙事顺序/页级规格/编号列表/"X、Y、Z 方面"等），阶段 1 §2.1.1 抽取，主控持有并透传给 outline-planner 入参与阶段 2 prompt，**不落 outline.md**；非空时作为大纲叙事骨架；非空**且用户未指定页数**时触发扩展模式 `✅ 数 ≥ page_count`，用户指定页数时仍严格 `==` | "先讲背景再讲方案最后讲效果" |
| `{doc_paths}` | 用户上传的内容文档路径与 HTTP(S) URL 列表（Main 的素材 bootstrap 一次调用 `parse-docs`；URL 在 CLI 内部落为本地 HTML 快照后转换，演示文稿文件默认不进入内容解析） | "- /path/to/report.docx\n- https://example.com/report" |
| `{doc_summary}` | Main 的素材 bootstrap 调用 `parse-docs` 后读取并回传的轻量文档摘要（无文档时为空）；Main/outline-planner/main agent 默认只消费该变量 | 文档摘要内容 |
| `{doc_raw_path}` | Main 的素材 bootstrap 调用 `parse-docs` 生成的完整原文存档路径；仅摘要不足时按需局部读取 | "/path/to/workspace/20260317_143052_000/doc_raw.md" |
| `{doc_manifest_path}` | Main 的素材 bootstrap 调用 `parse-docs` 生成的解析清单路径，用于判断 converted/skipped/error 状态 | "/path/to/workspace/20260317_143052_000/doc_manifest.json" |
| `{image_paths}` | 图片清单：阶段 1 为用户提供的图片路径（配图型素材，不触发 document-parser）；图片全局准备后为 stage 进 `{output_dir}/images/` 的本地图清单（含 `source_material_map.json` 已登记的文档内嵌图），由 main agent 直接消费，无图时为空列表 | ["/path/to/image.jpg", "./images/product.png"] |
| `{image_sources}` | 图片来源允许列表，值 ∈ local/wikimedia/network/ai，默认 `["local"]`；显式启用多个来源时固定优先级为 local → wikimedia → ai，`network` 仅作旧来源兼容且当前不可用 | ["local","wikimedia","ai"] |
| `{pptx_name}` | **图片转换路由专用**：单图与合并模式的最终交付文件名（不含扩展名）。用户显式指定时逐字采用并清洗；未指定时按 [图片转可编辑 PPT](../routes/image-to-pptx.md) §输出文件命名 归纳 | "支付系统整体架构" |
| `{pptx_name_i}` | **图片转换路由专用**：分别生成模式下第 `i` 张图的交付文件名（不含扩展名），按该图自身主题命名 | "订单流程图" |
| `{vision_verified}` | 本会话是否已确认存在可用的多模态视觉能力（原生多模态直接可用，或 VQA 探针命中探针图的三个元素）。图片转换路由的**前置门禁**：为 `false` 时不得识图并向用户提示配置多模态能力；仅图片转换路由使用，素材分支的 `--extract-images` 恒传、与本变量无关 | true / false |
| `{invocation_cwd}` | 调用 skill 时的工作目录，进入 `skills/pptx-craft/` 前记录；只用于推导 `{workspace_root}` | "/path/to/caller" |
| `{workspace_root}` | 未指定会话目录时，主控从调用 skill 的工作目录推导的绝对工作区根目录，固定为 `{invocation_cwd}/workspace/`；仅用于创建时间戳会话目录 | "/path/to/workspace" |
| `{output_dir}` | 产物输出目录（绝对路径） | "/path/to/workspace/20260317_143052_000" 或 "/user/specified/path" |
| `{sanitized_topic}` | 由 `{topic}` 清洗成的文件名（去掉路径分隔符与非法字符），用于产物 `{output_dir}/{sanitized_topic}.pptx` | "2025中国AI大模型市场分析" |
| `{skill_root}` | skills 目录路径 | `skills/` 父目录的绝对路径，内部必须包含 `pptx-craft/`；不得传 `pptx-craft/` 本身。OfficeAce 下 {skill_root} = skill_tool 返回的 skill_directory 的父目录；直接拿技能目录去拼会得到 `…/pptx-craft/pptx-craft/…`（不存在）。等价做法：直接用 `<技能目录>/packages/cli/dist/cli.js` |
| `{failure_reason}` | 上次失败原因（重试时） | "outline.md 缺少研究查询字段" |
| `{page_number}` | 当前 main agent 负责的页码（1-based） | 1, 2, 3, ..., N |
| `{page_reference_path}` | 风格文件有页型表时供 main agent 本页使用的合成图绝对路径：预置为 `references/styles/<id>/preview/sheet.png`，free 使用用户参考图绝对路径；用户自带图优先，无图则「无」 | "/abs/styles/tech-minimal/preview/sheet.png" |
| `{page_reference_cell}` | 预置风格文件有页型表时派发格号 1–9；free 或用户自带参考图为「无」 | 4 |
| `{page_reference_constraints}` | 与 `{page_reference_path}` 同一表行的 1–3 条可观察布局约束，由 main agent 在本页计划中保留；用户自带参考图时用用户图提炼的约束 | "中央 2×2 矩阵；右侧评分区；底部结论带" |

> 阶段 3 的执行入口与输入见 [SKILL.md](../../SKILL.md) 阶段 3 与 [pptx-writer](../pptx-writer.md)；除模板内变量外无需额外透传。不得把 URL、风格、页数或输出路径反复作为待决问题。

## 页面参数归一

主控在派出大纲前确定 `(includeCover, bodyCount, includeEnding)`，planner 与 MCP 使用同一组首尾选择。

| 用户输入 | 归一方式 |
| --- | --- |
| 有序逐页清单 | `explicit_sequence`；总页数等于条目数，首项是 cover 才含首页，末项是 ending 才含尾页，其余均计入 N；内容项数为 `page_count` |
| 指定总共 T 页 | 首尾按用户要求（默认都有），中间结构页按明确要求预留；`page_count = T - 首尾数 - 中间结构页数`，N = T - 首尾数。1 页任务无明确首尾要求时作为单张内容页；结构超出总数时报冲突 |
| 指定 K 个内容页 | `page_count=K`，N = K + 中间结构页数，总页数 = N + 首尾数 |
| 未指定页数 | 保留 `page_count=max(6,len(user_dimensions))`；按已有结构要求预建 N，大纲允许的自动扩页在门禁后仅补差额 |

首尾独立取值：明确不要封面则 `includeCover=false`，明确不要结束页则 `includeEnding=false`；逐页清单优先于默认值。中间结构页数量沿用 [outline-planner 的结构页规则](../outline-planner.md#中间结构页触发与默认数量规则)，不占内容页数。

`total_pages = Number(includeCover) + bodyCount + Number(includeEnding)`。例如 10 个内容页、3 个章节页及首尾，建壳传 `(true,13,true)`；合法自动扩页后按最终页数重算 N。结构页由 main agent 在已有中间页位上制作。
