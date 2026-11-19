---
name: chart-native
description: Turn a chart that the image-to-SVG stage reconstructed with SVG primitives into a native, data-editable PowerPoint chart part (column/bar, line, area, pie, doughnut) instead of leaving it as drawn shapes. Use after svg2pptx when the source image contains a chart and the page has a chart anchor plus a chart spec.
---

# Chart → Native (image2pptx stage 5b)

The `image-to-editable-svg` stage redraws everything with primitives, so a chart in the source image ends up as rectangles, paths and text boxes:柱高不跟数据走、不能换图表类型、不能编辑数据。This stage replaces such a chart region with a real `ppt/charts/chartN.xml` (+ embedded workbook) while leaving every other shape on the slide byte-identical.

> 本目录是 OfficeClaw 仓内新增（不是 ppt-master 上游副本）。`image2pptx/image-to-editable-svg` 与 `image2pptx/svg2pptx` 保持上游逐字节原样，本阶段的所有适配都在这里完成，禁止改那两个目录。

## 契约：两个产物

### 1. SVG 锚点（几何唯一真相源）

图表本体照旧用 SVG 图元画（渲染复核才有东西可看），但要包进一个带标注的 `<g>`，并在其中放**一个可见的锚点矩形**：

```xml
<g id="chart-1" data-pptx-chart="1">
  <rect data-pptx-chart-anchor="1" x="120" y="180" width="640" height="300"
        fill="#FFFFFF" stroke="#D9D9D9" stroke-width="1"/>
  <!-- 柱/折线/扇区、网格线、轴刻度、类目标签、数据标签、图例 -->
</g>
```

- `data-pptx-chart="<id>"`：图表组。一张图一组，组内只放这一张图。
- `data-pptx-chart-anchor="<id>"`：锚点矩形，`id` 与组的 `data-pptx-chart` **逐字相同**。
- 锚点必须**可见**（有纯色 `fill` 或 `stroke`）：转换器会跳过不可渲染元素，不可见的锚点在 PPTX 里不存在，本阶段将无法定位该区域。
- 坐标必须是**用户单位绝对值**（不接受 `%`/`calc()`），且矩形落在 viewBox 内。
- 图表本体必须落在锚点内；图表**标题、单位说明、数据来源**留在锚点**外**（原生图表自带标题/轴名，避免重复）。
- 可选、但推荐：给每根柱/每个数据点加几何标注，G1′ 会用它做数值↔几何自洽校验
  （`data-pptx-chart-bar="<系列序号>:<类目序号>"` / `data-pptx-chart-point="<系列序号>:<类目序号>"`）。

### 2. Chart spec（sidecar JSON）

与 SVG 同级、由 Main Agent 分配路径（约定 `output-{i}.chart.json`；单图 `output.chart.json`）：

```json
{
  "version": 1,
  "source": "label",
  "charts": [{
    "anchor": "1",
    "type": "bar",
    "grouping": "clustered",
    "orientation": "vertical",
    "categories": ["2020", "2024", "2025E"],
    "series": [{ "name": "规模", "values": [8609, 9346, 9626] }],
    "axis": { "unit": "亿元", "min": 0, "max": 12000 },
    "colors": ["#D95B43"],
    "labels": { "show": true, "numberFormat": "General", "fontSize": 9 },
    "legend": { "show": false },
    "grid": { "value": true }
  }]
}
```

**数值来源优先级（硬约束，`source` 留痕）**

| 优先级 | 来源 | `source` | 说明 |
| --- | --- | --- | --- |
| 1 | 图上数据标签 | `label` | 逐字读取，禁止改写、取整、换算 |
| 2 | 轴刻度 + 像素探针反推 | `geometry` | 用已测的轴刻度与几何比例换算 |
| 3 | 都不可靠 | — | **不标注、不产出 spec**，该图按形状交付并在报告中说明 |

禁止编造数值；禁止把拼接口径的 `null` 空档图硬转成原生图表。

**支持集（超出即不转，按形状交付）**

| 支持 | 拒绝 |
| --- | --- |
| 柱/条形（分组、堆叠；`orientation` 纵/横）、折线、面积、饼、环形 | 散点/气泡/雷达/地图/3D、区间条 `[min,max]`、双数值轴、同图类型混合、含 `null`、渐变、对数轴、类目缺失或与数据长度不一致 |

## 工作流

1. 识图阶段按契约产出锚点与 spec（数值按上表优先级取，取不到就不产出）。
2. 跑 G1′ 预检（strict 预检之后、转换之前）：

   ```bash
   python3 scripts/validate_chart_spec.py --svg output.svg --spec output.chart.json
   ```

   退出码非 0 时：按 findings 修 SVG/spec 重跑；修不好就**撤掉该图的标注与 spec 条目**（该图退回形状交付），不得带着不一致的 spec 继续。

3. 转换（svg2pptx，`skipped 0`）后，跑 G3′ 注入：

   ```bash
   python3 scripts/inject_native_charts.py --pptx output.pptx --svg output.svg --spec output.chart.json
   ```

   注入在**每张图各自的单页 pptx**上执行（合并组页之前）。退出码 `0` 全部注入；`3` 部分跳过（原因见 JSON 报告，交付仍成立）；`1`/`2` 未执行注入——**保留注入前产物**，按形状交付该图并如实报告。

## 质量门（不满足不得交付）

- [ ] 每张已标注的图都有 spec 条目，`chart.anchor` 与 `data-pptx-chart` 一一对应。
- [ ] G1′ 退出码 0（或已撤掉该标注）。
- [ ] G3′ 后 `ppt/charts/*.xml` 与 `ppt/embeddings/*.xlsx` 数量 == 成功注入的图数。
- [ ] 锚点矩形之外的形状清单（name + 坐标尺寸）注入前后**逐条一致**——本阶段只替换锚点内区域。
- [ ] 原生图表可编辑：在 PowerPoint/WPS 中能「编辑数据」并看到类别与系列（工作簿内嵌）。
- [ ] 未转原生的图**仍然可见**（形状产物），报告中写明原因，不得静默丢图。

## 失败处理

| 现象 | 处理 |
| --- | --- |
| G1′ 报 `chart-*` 错误 | 修 SVG/spec；修不动就撤标注，按形状交付 |
| G3′ 报 `anchor-shape-not-found` | 锚点在 PPTX 中找不到（多半不可见被跳过）→ 该图跳过，检查锚点可见性后重转 |
| G3′ 报 `scale-mismatch` | SVG viewBox 与 slide 尺寸比例不一致 → 不改画布，该批不注入，报告 |
| 注入后形状清单不一致 | 脚本自行中止、不写盘（整批回退），报告并人工排查 |

## 输出

两个脚本都支持 `--json`，findings/report 为结构化 JSON，便于回归测试与 Main Agent 判定；人类可读模式逐行输出 `ERROR`/`WARNING`/`INFO`。
