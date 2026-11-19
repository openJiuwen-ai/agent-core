# 图片确定性规则（被 pptx-writer.md §八 引用）

> 本文件只保留页级取图需要的确定性规则。页面级需求分析、全局匹配与三阶段编排在main agent 逐页执行时已移除：取图流程见 [pptx-writer](./pptx-writer.md) §八，主控全局准备见 [图片全局准备](./branches/visual-image.md)。

## 1. 图片类型检测（强制执行）

**目的**：排除不适合作为 PPT 配图的图片类型，保证配图质量。

**无效图片类型**：

| 类型 | 定义 | 排除原因 |
| --- | --- | --- |
| 纯文字图片 | 代码截图、表格截图、文档截图、扫描件 | 文字内容应在 PPT 中直接编辑，非图片呈现 |
| PPT 截图 | 幻灯片缩略图、编辑模式界面、演示视图 | 循环嵌套，不适合作为独立配图 |
| 文档截图 | 合同扫描、发票截图、证件照片 | 属于文档资料，非演示配图 |

**检测方法**：
- 基于多模态图片描述的文本分析
- 特征词匹配（纯文字特征、PPT 界面特征、文档特征）
- 有效视觉元素验证

`isValid: false` 的图片直接排除，不参与匹配。

## 2. 语义匹配方法

**同义词/近义词匹配**，解决「AI≠人工智能」问题：

```javascript
SYNONYM_GROUPS = {
  'AI': ['人工智能', '机器学习', '深度学习', '大模型', 'LLM'],
  '团队': ['成员', '员工', '人员', '组织'],
  '产品': ['商品', '设备', '方案', '解决方案'],
  // ...
}
```

**场景识别**：根据页面内容识别场景，匹配对应图片类型：

| 场景 | 匹配元素 |
| --- | --- |
| 城市宣传 | 地标、天际线、景点、夜景 |
| 产品发布 | 产品、设备、特写、展示 |
| 团队介绍 | 人物、团队、合影、办公 |
| 数据分析 | 图表、仪表盘、趋势、对比 |

**匹配原则**：
1. **语义优先**：理解语义关系（「雷峰夕照需要雷峰塔的图片」），而非简单字符串匹配
2. **准确性**：避免错误匹配（如「苏堤春晓」→「灵隐寺」），匹配分数 ≥ 70 分才接受
3. **约束遵守**：同一图片不得重复使用，严格遵守数量限制
4. **不可臆测**：无成功视觉理解结果时不得按文件名、序号、路径或周边文字推断主题

**关键词去重与覆盖（强制执行）**：
- 同一页内同一个关键词只保留一张最高分图片
- 多张图片匹配同一关键词时，仅保留得分最高者
- 优先匹配未使用的关键词，已使用的关键词不再参与后续匹配

## 3. 分辨率过滤（强制执行）

| 用途 | 最小分辨率 |
| --- | --- |
| cover（封面/章节） | 1280×720 |
| content（内容配图） | 800×600 |

不符合要求的图片直接排除，不参与匹配。阈值集中于 `image-insert/src/image-config.ts`。

**按用途的质量建议**：

| 用途 | 建议分辨率 | 最小文件大小 |
| --- | --- | --- |
| background | 1920×1080（硬门槛 1280×720） | 300KB |
| product | 1200×1200 | 200KB |
| portrait | 600×600 | 100KB |
| content | 800×600 | 100KB |

## 4. 降级规则（强制执行）

**图片识别优先级**：

| 优先级 | 方式 | 说明 |
| --- | --- | --- |
| 1 | 模型内置多模态 | 直接读取图片，输出 description 和 entities |
| 2 | MCP 图片识别工具 | 调用具有图片识别能力的工具 |
| 3 | 无可用视觉结果 | 标记 `verificationStatus:"unverified"`、`entities = []`；不得依据文件名、序号、路径或周边文字推断内容，且不得进入匹配 |

**MCP 图片识别工具**：
- **发现方式**：检查当前环境中可用的工具列表，查找具有图片识别/视觉理解能力的工具
- **常见工具名特征**：`understand_image`、`vision`、`image_analyze`、`describe_image`、`multimodal` 等
- **调用方式**：`{discovered_tool_name}(prompt, image_source)`；image_source 为本地图片路径或 URL
- **支持格式**：JPEG、PNG、WebP（具体取决于发现的工具）

**最终降级（所有方式都失败时）**：
- `description = 文件名去除扩展名和序号`（如 `product_iphone.jpg` → `"product iphone"`），`entities = []`
- 禁止任何推断、想象、补充内容；禁止仅凭路径臆测场景
- 未验证图片默认不使用；无合适图时该槽位留无图布局，不勉强分配

## 5. stage-ai-image 精确复制校验用法

生图工具返回本地源文件后，立即调用统一 CLI 精确复制并校验：

```bash
node {skill_root}/pptx-craft/packages/cli/dist/cli.js stage-ai-image \
  --source "<生图工具返回的完整绝对路径>" \
  --output-dir "{output_dir}" --page {page_number} --index {i}
```

- 底层为 Node `fs.copyFileSync`，拒绝 `*`/`?` 通配符，强制比对字节数与 SHA-256
- 非零退出或输出中 `verified` 非 `true` 视为该槽位失败
- 禁止自行用 Windows `copy`、通配符 `cp` 或拼接 shell 搬运图片
- 插图时使用该 CLI 输出的 `images/` 内绝对路径

## 6. wikimedia 用法与许可白名单

**许可白名单**：只接受 Public Domain、CC0、CC BY、CC BY-SA；拒绝 NC、ND、保留版权和未知许可。CC BY / CC BY-SA 为 `attribution-required`，必须携带同页可见的 `attribution`（作者与来源页）。

**候选硬性要求**：
- JPEG、PNG 或 WebP，且满足 cover 1280×720 / content 800×600 的最小尺寸
- 相关性达到脚本阈值，且 deck 内未被其他页面占用

**预算**：每份 deck 最多 18 次唯一搜索、18 次下载、2 路并发；相同 query 缓存复用。探测、检索或下载失败不阻断流程，记录原因后交后续已启用来源或无图布局。

### 6.1 来源探测（主控，阶段 2.3）

```bash
node {skill_root}/pptx-craft/image-insert/scripts/wikimedia-search.js {output_dir} {image_sources_csv}
```

探测结果写 `{output_dir}/image_source_status.json`；无 `page_image_info.json` 时脚本探测完即返回（逐页执行时本就不产该文件），检索下载阶段不会执行。

### 6.2 页级检索（main agent，逐槽）

整本 CLI 的检索阶段依赖已废弃的 `page_image_info.json`，**页级不要直接跑整本 CLI**；用模块导出函数逐槽检索：

```bash
node --input-type=module -e "
import { buildQueryProgression, searchCommons } from '{skill_root}/pptx-craft/image-insert/scripts/wikimedia-search.js';
for (const q of buildQueryProgression('<本槽查询词>')) {
  const candidates = await searchCommons(q);
  if (candidates.length) { console.log(JSON.stringify(candidates.slice(0, 3), null, 2)); break; }
}
"
```

返回候选已按许可白名单过滤，含 `downloadUrl` / `author` / `sourcePageUrl` / `licenseTier` / 宽高。取定后：

```bash
curl -L -o {tmp_path} "<downloadUrl>"
node {skill_root}/pptx-craft/packages/cli/dist/cli.js stage-ai-image \
  --source "{tmp_path}" --output-dir "{output_dir}" --page {page_number} --index {i}
```

`licenseTier` 为 `attribution-required`（CC BY / CC BY-SA）时，同页必须有可见署名（作者 + 来源页）。

## 7. 限制与约束

| 约束 | 值 | 说明 |
| --- | --- | --- |
| 最大本地图片数 | 100 | 超过时截断 |
| 描述最大长度 | 100 字 | 超过时截断加 `...` |
| 单页最大图片数 | 10 | 平衡丰富度与布局，需确保布局合理无溢出 |
