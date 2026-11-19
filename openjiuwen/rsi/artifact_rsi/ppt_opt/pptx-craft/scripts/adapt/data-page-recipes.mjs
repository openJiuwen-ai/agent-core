/**
 * 数据页配方：**有图表/表格时怎么把版面填满**。
 *
 * 背景：图表页的字数天然少（信息由图承载），所以密度不能按字数评价——按容器评价，而且
 * 图表容器与文本容器要用不同指标。这里给出四条配方，每条都带**可复制的槽位清单**：
 * 槽位几何相对「正文主区」（contentRegion 去掉标题带），换画布不用改数据。
 *
 * 边界：只用矩形 / 卡组 / 原生图表 / 原生表格，不引入新的配色、字体或图形语言。
 */

/** 正文主区：contentRegion 去掉顶部标题带（默认 16%）。 */
export function contentMainRegion(contentRegion, titleBandRatio = 0.16) {
  if (!contentRegion) return null;
  const band = Math.round(contentRegion.cy * titleBandRatio);
  return {
    x: contentRegion.x,
    y: contentRegion.y + band,
    cx: contentRegion.cx,
    cy: Math.max(0, contentRegion.cy - band),
  };
}

const rel = (main, xPct, yPct, wPct, hPct) => [
  Math.round(main.x + (xPct / 100) * main.cx),
  Math.round(main.y + (yPct / 100) * main.cy),
  Math.round((wPct / 100) * main.cx),
  Math.round((hPct / 100) * main.cy),
];

const RECIPES = [
  {
    id: 'recipe-a-chart-notes',
    label: '配方 A · 图 + 读图结论列',
    semanticType: 'data_led',
    appliesTo: ['数据对比/趋势', '指标焦点/大数字'],
    when: '一张主图承担核心数据，需要一个明确判断收束',
    slots: [
      { role: 'panel', box: [0, 0, 62, 62], content: '主图（原生图表）占左列上半；图形须占该容器 ≥70% 面积' },
      { role: 'kpi-card', box: [2, 64, 19, 18], content: '同口径关键值 1（数字 + 口径行）', parent: 0 },
      { role: 'kpi-card', box: [22, 64, 19, 18], content: '同口径关键值 2', parent: 0 },
      { role: 'kpi-card', box: [42, 64, 18, 18], content: '同口径关键值 3', parent: 0 },
      { role: 'panel', box: [64, 0, 36, 62], content: '读图结论列：3–4 条「这张图说明了什么」，每条必须带数字或口径' },
      { role: 'panel', box: [0, 68, 100, 32], content: '跨栏判断带：一句话结论或行动指向' },
    ],
    points: [
      '图表容器外的右列与底带必须写满：读图结论列 3–4 条、底带 1 句，不留空。',
      '两条结论之间按信息量分配高度，不得全部堆在列的顶部。',
    ],
    avoid: ['禁止图表独占整列、列尾留白。', '禁止把图表拉伸到列高来充当填充。'],
  },
  {
    id: 'recipe-b-chart-table',
    label: '配方 B · 图 + 数据表',
    semanticType: 'comparison_led',
    appliesTo: ['多图表组合看板/构成趋势', '矩阵/评分'],
    when: '数值需要被逐项核对（图表给形态，表格给口径）',
    slots: [
      { role: 'panel', box: [0, 0, 100, 46], content: '上半：主图（原生图表）' },
      {
        role: 'panel',
        box: [0, 50, 100, 50],
        content: '下半：同口径数据表（行数 = 系列数 × 2–3 口径；表头 surface 底 + primary 字）',
      },
    ],
    points: [
      '表格的自然高度不足时，其下必须再落一块（结论条、小指标带或时间轴），或把表格改整行通栏重排。',
      '块内下方留空与列尾留白同罪；拉伸容器不改变表格高度。',
    ],
    avoid: ['禁止单一表格或图表独占整列且列尾留白。'],
  },
  {
    id: 'recipe-c-two-charts',
    label: '配方 C · 双图 + KPI 带',
    semanticType: 'multi_block',
    appliesTo: ['关系网络/协同枢纽', '多图表组合看板/构成趋势'],
    when: '构成与趋势需要互证（左看结构、右看走势）',
    slots: [
      { role: 'panel', box: [0, 0, 48, 64], content: '左图：构成（环形 / 饼）' },
      { role: 'panel', box: [52, 0, 48, 64], content: '右图：趋势（折线 / 柱），口径必须与左图一致' },
      { role: 'kpi-card', box: [0, 70, 31, 30], content: 'KPI 卡 1（数字 + 口径行）' },
      { role: 'kpi-card', box: [34.5, 70, 31, 30], content: 'KPI 卡 2' },
      { role: 'kpi-card', box: [69, 70, 31, 30], content: 'KPI 卡 3' },
    ],
    points: ['两图口径一致；KPI 带必须与两图的结论对得上。', 'KPI 卡高度按内容收，不得拉满行高。'],
    avoid: ['禁止两图各自留大片空白。'],
  },
  {
    id: 'recipe-d-chart-cards',
    label: '配方 D · 图 + 对比小卡组',
    semanticType: 'parallel',
    appliesTo: ['关系网络/协同枢纽', '矩阵/评分'],
    when: '两个对象（或两种路径）需要逐项对照',
    slots: [
      { role: 'panel', box: [0, 0, 100, 52], content: '上半：对比图（条形对比 / 分组柱）或表格' },
      { role: 'panel', box: [0, 56, 48, 44], content: '对照卡 1：对象名 + 2 行关键差异' },
      { role: 'panel', box: [52, 56, 48, 44], content: '对照卡 2：对象名 + 2 行关键差异' },
    ],
    points: [
      '两卡信息量相当；一侧素材不足时把短侧并入结论带，不留短列。',
      '对照卡每张至少 2 行，只有标题的卡不算填满。',
    ],
    avoid: ['禁止两栏条目数悬殊导致一侧半空。'],
  },
];

/** 配方 → 骨架变体（供 `skeletonVariants` 使用，不新增格号）。 */
export function buildVariants(main, { limit = 3 } = {}) {
  if (!main) return [];
  return RECIPES.slice(0, limit).map((recipe) => ({
    id: recipe.id,
    label: recipe.label,
    synthetic: true,
    semanticType: recipe.semanticType,
    appliesTo: recipe.appliesTo,
    when: recipe.when,
    points: recipe.points,
    avoid: recipe.avoid,
    blocks: recipe.slots.map((slot, index) => ({
      role: slot.role,
      box: rel(main, slot.box[0], slot.box[1], slot.box[2], slot.box[3]),
      parent: slot.parent ?? null,
      synthetic: true,
      index,
    })),
  }));
}

/** 全部四条配方（含槽位几何与可复制槽位清单），供人格文件渲染。 */
export function buildDataPageRecipes(main) {
  if (!main) return [];
  return RECIPES.map((recipe) => ({
    ...recipe,
    blocks: recipe.slots.map((slot, index) => ({
      role: slot.role,
      box: rel(main, slot.box[0], slot.box[1], slot.box[2], slot.box[3]),
      parent: slot.parent ?? null,
      index,
    })),
  }));
}
