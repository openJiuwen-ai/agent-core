/**
 * A6：把模板包派生的数据渲染成预置形态的人格文件。
 *
 * 结构必须逐项满足 scripts/check-style.mjs 的硬性断言（七节、色板角色与对比度、
 * 字体白名单表、九格连续、页型表 10 类、铬层关键词）。改动本文件后请重跑：
 *   node office-claw-skills/pptx-craft/scripts/check-style.mjs <产出目录>/<id>.md
 */

const FONT_ROWS = [
  ['封面主标题', 'title', '700'],
  ['内容主标题', 'heading', '650'],
  ['副标题', 'subheading', '500'],
  ['正文', 'body', '400'],
  ['数字与 KPI', 'kpi', '700'],
  ['栏目与页码', 'label', '500'],
  ['来源 / 注释', 'note', '400'],
];

const pct = (v) => `${Math.round(v * 10) / 10}%`;

/** 一格的施工图渲染。坐标一律画布像素，画布尺寸写在标题行里。 */
function cellSkeletonLines(skeleton, cell, canvas) {
  if (!skeleton) return [];
  const box = (b) => (Array.isArray(b) ? `${b[0]},${b[1]} ${b[2]}×${b[3]}` : '—');
  const lines = [];
  const headerBits = [];
  if (skeleton.header?.eyebrow)
    headerBits.push(
      `眉标 ${box([skeleton.header.eyebrow.x, skeleton.header.eyebrow.y, skeleton.header.eyebrow.cx, skeleton.header.eyebrow.cy])}`,
    );
  if (skeleton.header?.title)
    headerBits.push(
      `标题 ${box([skeleton.header.title.x, skeleton.header.title.y, skeleton.header.title.cx, skeleton.header.title.cy])}`,
    );
  if (skeleton.header?.rule)
    headerBits.push(
      `短横 ${box([skeleton.header.rule.x, skeleton.header.rule.y, skeleton.header.rule.cx, skeleton.header.rule.cy])}${skeleton.header.rule.fill ? ` \`${skeleton.header.rule.fill}\`` : ''}`,
    );
  if (headerBits.length) lines.push(`  - 页眉带：${headerBits.join('；')}`);
  if (skeleton.mainRegion) lines.push(`  - 主区：${box(skeleton.mainRegion)}`);
  for (const [index, block] of (skeleton.blocks ?? []).entries()) {
    const bits = [`${index}. ${block.role} ${box(block.box)}`];
    if (block.fill) bits.push(`填充 \`${block.fill}\``);
    if (block.slots) bits.push(`${block.slots} 个文本槽`);
    if (block.parent !== null && block.parent !== undefined) bits.push(`嵌于 ${block.parent}`);
    if (block.badge) bits.push(`徽章 ${box([block.badge.x, block.badge.y, block.badge.cx, block.badge.cy])}`);
    lines.push(`  - ${bits.join('，')}`);
  }
  lines.push(...occupancyLines(skeleton.occupancy));
  lines.push(...guidanceLines(cell));
  lines.push(`  - 坐标口径：画布 ${canvas.width}×${canvas.height}px，写法 \`x,y 宽×高\``);
  lines.push(
    '  - 复刻口径：以上是源页实测的**分区顺序、容器关系与占版比例**，照此复刻信息层级即可；' +
      '块的类型可按本页内容替换（卡组 ↔ 表格 ↔ 图表），**列数与分区关系必须与本格一致**——本格几栏就画几栏，' +
      '不得为了省事退回「标题 + 三栏卡 + 通栏结论带」这一套通用骨架。' +
      '**同一页型在不同页上要按内容换骨架**，不要每页套同一张图——同质化是本跑的验收红线之一。',
  );
  return lines;
}

/** 成稿自查：数字优先取该格源页实测基准，结构页不做自查，退化时才用全本兜底常数。 */
function occupancyLines(occupancy = {}) {
  const measured = occupancy.measured ?? null;
  if (occupancy.basis === 'structural') {
    return [`  - 占版自查：本格是结构页（封面 / 结束 / 章节），不做容器占版自查`];
  }
  if (occupancy.basis === 'source-page' && measured) {
    return [
      `  - 成稿自查（本格实测基准，源页 ${occupancy.sourcePage ?? '—'}）：容器内容覆盖 ≥ ${occupancy.minFillPct}%（源页实测 ${measured.coveragePct}%）；**文本容器墨迹 ≥ ${occupancy.minInkPct ?? 45}%**（源页中位 ${measured.inkMedianPct ?? '—'}%，共 ${measured.inkSamples ?? 0} 个容器）`,
      '  - 列尾不得留空：短列内容并入跨栏底带；卡高跟随内容，不许先画大再填（见「文本容器收口」）',
      `  - 全本底线：最大连续空白矩形 ≤ ${occupancy.maxEmptyRectPct}%`,
    ];
  }
  return [
    `  - 成稿自查：容器内容覆盖 ≥ ${occupancy.minFillPct}%（本格无源页实测，取全本兜底）`,
    `  - 全本底线：最大连续空白矩形 ≤ ${occupancy.maxEmptyRectPct}%`,
  ];
}

/** 源稿 layout_library 没有布局要点时，从该格骨架派生一条可执行要点。 */
function derivedPoints(cell) {
  const skeleton = cell?.skeleton;
  if (!skeleton?.blocks?.length) return [];
  const top = skeleton.blocks.filter((block) => block.parent === null || block.parent === undefined);
  if (!top.length) return [];
  const cols = new Set(top.map((block) => block.box?.[0])).size;
  const nested = skeleton.blocks.length - top.length;
  const shape = `本格 ${top.length} 个顶层容器 / ${cols} 栏锚点${nested ? ` / ${nested} 个嵌套块` : ''}`;
  return [`${shape}；每列至少 2 块，列尾不得留空；单列内容不足时并入跨栏底带或补真实内容块，不得拉大容器`];
}

/** 该格的布局指导（模板包 layout_library 里的信息关系 / 槽位 / 规则 / 要点 / 禁止项）。 */
function guidanceLines(cell) {
  const g = cell?.layout ?? null;
  if (!g) {
    // 源稿 layout_library 没有该格条目，但该格有源页骨架时，仍按骨架派生一条可执行要点。
    // 否则九格中只有少数几格带布局要点时，会被下游 check-style 的「至少 3 格」硬门禁拦下。
    const derived = derivedPoints(cell);
    return derived.length ? [`  - 布局要点：${derived.join('；')}`] : [];
  }
  const points = g.points?.length ? g.points : derivedPoints(cell);
  const rows = [
    ['信息关系', g.relation],
    ['槽位结构', g.slots?.length ? g.slots.join('；') : null],
    ['选择规则', g.rule],
    ['布局要点', points.length ? points.join('；') : null],
    ['禁止项', g.avoid?.length ? g.avoid.join('；') : null],
  ].filter(([, value]) => value);
  const out = rows.map(([label, value]) => `  - ${label}：${value}`);
  if (g.source === 'builtin') out.push('  - 适配说明：本格要点取自内置通用版式，源稿没有对应实测页。');
  return out;
}

/**
 * 从某一格的骨架派生「布局约束」。
 *
 * 旧版这里对所有页型输出同一句话（`沿用样张该格骨架；主区放本页证据，底部结论带收束。`），
 * 结果那句话被当成版式指令执行——每张内容页都长出一个位置相同的底部结论带。
 * 现在按该页型**首选格**的实际容器关系与列数生成，逐行不同，且只约束「信息关系」不约束坐标。
 */
function layoutConstraint(cell, canvas) {
  const sk = cell?.skeleton;
  if (!sk) return '主区放本页证据，按本页信息关系选用容器与图形。';
  const blocks = sk.blocks ?? [];
  const top = blocks.filter((block) => block.parent === null || block.parent === undefined);
  const nested = blocks.length - top.length;
  const guided = cell?.layout ?? null;
  const rel = guided?.relation ?? guided?.semanticType ?? /版面关系：([^；]+)；/.exec(cell.text ?? '')?.[1];
  const bits = [];
  if (rel) bits.push(`${rel} 关系`);
  const cols = new Set(top.map((block) => block.box?.[0])).size;
  if (cols) bits.push(`${cols} 栏`);
  const counts = top.reduce((acc, block) => {
    acc[block.role] = (acc[block.role] ?? 0) + 1;
    return acc;
  }, {});
  const shape = Object.entries(counts)
    .map(([role, count]) => (count > 1 ? `${count}×${role}` : role))
    .join(' + ');
  if (shape) bits.push(shape);
  if (nested) bits.push(`内含 ${nested} 个嵌套块`);
  if (Array.isArray(sk.mainRegion) && canvas?.width) {
    const share = (sk.mainRegion[2] * sk.mainRegion[3]) / (canvas.width * canvas.height);
    bits.push(`主区占版 ${Math.round(share * 100)}%`);
  }
  if (!bits.length) return '主区放本页证据，按本页信息关系选用容器与图形。';
  // 旧版把块数交给「按本页信息量增减」——七行内容页据此各画 3 张大卡（17 形状/页 vs 预置 28）。
  // 现在写成**参考区间**：该格实测容器数 × 0.75 起、× 1.2 止，只用于规划版心，不是配额。
  const measured = blocks.length;
  const floor = Math.max(4, Math.ceil(measured * 0.75));
  const ceiling = Math.max(floor, Math.ceil(measured * 1.2));
  // 块数只作**参考**，不是配额：实测把「不得少于 N 块」写成硬约束后，写手会为凑数把一块内容
  // 拆成 3–4 张 392×200 的半空卡（每张 45 字、填充 45%），比原来少几块更难看。
  const constraint = `按第 ${cell.cell} 格重建：${bits.join('、')}；**列数与分区关系不得改变**（本格几栏就画几栏）；**块数参考 ${floor}–${ceiling} 块**（本格实测 ${measured} 个容器）——宁可少而满，**不得为凑块数把一块内容拆成多张半空卡**；块类型可替换（卡组 ↔ 表格 ↔ 图表），替换后仍要落回本格的成稿自查数字。`;
  const points = (guided?.points ?? []).slice(0, 2);
  return points.length ? `${constraint} 布局要点：${points.join('；')}` : constraint;
}

/**
 * 页码规则：由 `chrome.pageNumberSource` 决定，不能写成一句通用话。
 *
 * 真实会话里两套规则打架：人格文件说「页码仅用户点名时才放」，而源稿母版的 slidenum
 * 每页都自动印——写手于是又画一个，双页码。槽在时要求「填数字或清空」，槽不在时要求
 * 「别自己画」。
 */
export function pageNumberRule(chrome = {}) {
  if (chrome.pageNumberSource === 'master-slidenum') {
    return '页码由母版的自动页码渲染，**每页右下角自动出现**，不要另画页码文本框，也不要复制 `[PAGE]` 之类占位字符。';
  }
  return '页码用 `chrome.fields.page` 的 `[PAGE]` 槽：用户点名页码时填入数字，否则**清空该文本框**——留着 `[PAGE]` 字样按不合格计。';
}

/** 把 `chrome.primitives` 的一条渲染成「画法」句子。 */
function describePrimitive(item) {
  const parts = [];
  if (item.fill) parts.push(`填充 \`${item.fill}\``);
  if (item.fills?.length) parts.push(`填充依次 ${item.fills.map((fill) => `\`${fill}\``).join(' ')}`);
  if (item.shape_geom) parts.push(`几何 ${item.shape_geom}`);
  if (item.corner_adjustment !== undefined) parts.push(`圆角 adj=${item.corner_adjustment}`);
  if (item.width_px && item.height_px) parts.push(`尺寸 ${item.width_px}×${item.height_px}px`);
  if (item.align) parts.push(`对齐 ${item.align}`);
  if (item.pages_seen) parts.push(`${item.pages_seen}/${item.pages_total} 张内容源页一致`);
  if (item.asset_path) parts.push(`参考图 \`${item.asset_path}\`（源页 ${item.source_page} 裁剪）`);
  // Brand-bearing primitives must be redrawn, not traced: the source lettering and
  // marks are the source organisation's, not this deck's.
  if (item.brand_risk) parts.push('源稿该处含品牌字符：只按填充、几何与尺寸重画，不得复用源稿文字或标识');
  return parts.length ? parts.join('，') : '按源稿同位置同尺寸复用';
}

function paletteTable(p) {
  const n = (v) => `\`${v}\``;
  const ratioOf = (role, base) => p.checks.find((c) => c.fg === role && c.bg === base)?.ratio.toFixed(2) ?? '—';
  const onRow = (label, role, hex, base) => `| ${label} | ${n(hex)}（${ratioOf(role, base)}:1） |`;
  const neutralRow = `| textPrimary / textMuted | ${n(p.values.textPrimary)}（${ratioOf('textPrimary', 'bg')}:1） / ${n(p.values.textMuted)}（${ratioOf('textMuted', 'bg')}:1） |`;
  return [
    '| 角色 | 值 |',
    '| --- | --- |',
    `| primary（标题 / 表头文字） | ${n(p.values.primary)} |`,
    `| kpi（KPI 大数字） | ${n(p.values.kpi)} |`,
    `| accent（杠 / 项目符 / 编号） | ${n(p.values.accent)} |`,
    `| bg / surface | ${n(p.values.bg)} / ${n(p.values.surface)} |`,
    neutralRow,
    `| hairline | ${n(p.values.hairline)} |`,
    `| series1 | ${n(p.values.series1)} |`,
    `| series2 | ${n(p.values.series2)} |`,
    `| series3 | ${n(p.values.series3)} |`,
    `| series4 | ${n(p.values.series4)} |`,
    `| series5 | ${n(p.values.series5)} |`,
    `| series6 | ${n(p.values.series6)} |`,
    `| 风险 / 负向 | ${n(p.values.negative)} |`,
    onRow('onPrimary（压在 primary 上的文字）', 'onPrimary', p.values.onPrimary, 'primary'),
    onRow('onPrimaryMuted', 'onPrimaryMuted', p.values.onPrimaryMuted, 'primary'),
    onRow('onAccent（压在 accent 上的文字）', 'onAccent', p.values.onAccent, 'accent'),
    '| 行高 / 字体 | 150% / 见「字体」节 |',
  ].join('\n');
}

function fontTable(fonts, scale) {
  const pxOf = (key) => scale.roles.find((r) => r.key === key)?.px ?? '';
  const rows = FONT_ROWS.map(([role, key, weight]) => {
    const f = fonts[key] ?? fonts.body;
    return `| ${role} | ${f.west} | ${f.east} | ${pxOf(key)} | ${weight} |`;
  });
  return ['| 用途 | 西文字体 | 中文字体 | 字号 px | 字重 |', '| --- | --- | --- | --- | --- |', ...rows].join('\n');
}

/** 层里是否有透明成分（层不透明度 < 100，或某个渐变停带 alpha / 逐停不透明度 < 100）。 */
function isTranslucent(l) {
  if (Number(l.fill_opacity_pct ?? 100) < 100) return true;
  const stops = l.fill?.gradient?.stops ?? [];
  if (!stops.length) return false;
  return stops.some((stop) => {
    const alpha = /^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})$/.exec(String(stop.color ?? ''));
    if (alpha) return Number.parseInt(alpha[1], 16) < 255;
    return typeof stop.opacity_pct === 'number' && stop.opacity_pct < 100;
  });
}

/**
 * 一条背景层的说明文字（进人格文件的「铬层」小节）。
 *
 * 实色层以前一律写成「底色 #FFFFFF」，于是 `fill_opacity_pct`（本例 93.7%/80%）与几何全丢，
 * 人格文件读不出那其实是一层遮罩；下游照着「底色」理解，就再也没人补得回这一层。
 * 判据统一成「有透明成分写遮罩、不透明且铺满画布写底色」，渐变与实色同一套。
 */
export function describeLayer(l) {
  if (l.kind === 'image') return `全画布实景图 ${l.asset_path}`;
  const box = l.bbox_pct ?? {};
  const full = Number(box.width_pct ?? 100) >= 99.5 && Number(box.height_pct ?? 100) >= 99.5;
  const coverage = `覆盖 左${box.left_pct ?? 0}% 上${box.top_pct ?? 0}% 宽${box.width_pct ?? 100}% 高${box.height_pct ?? 100}%`;
  if (l.kind === 'gradient') {
    const stops = (l.fill?.gradient?.stops ?? [])
      .map((stop) => `${stop.color}${stop.opacity_pct == null ? '' : ` ${stop.opacity_pct}%`}@${stop.position_pct}%`)
      .join(' → ');
    const paint = `${l.fill?.gradient?.angle_deg}° 渐变 ${stops}`;
    return isTranslucent(l) ? `渐变遮罩 ${paint}，${coverage}` : `底色 ${paint}${full ? '' : `，${coverage}`}`;
  }
  const opacity = Number(l.fill_opacity_pct ?? 100);
  if (opacity >= 100 && full) return `底色 ${l.fill?.color}`;
  return `实色遮罩 ${l.fill?.color} @ ${opacity}%，${coverage}`;
}

export function renderStyleDoc(input) {
  const {
    id,
    name,
    palette,
    fonts,
    scale,
    cells,
    pageTable,
    chrome,
    provenance,
    notes,
    discipline = [],
    diversity = null,
    skeletonVariants = [],
    dataPageRecipes = [],
  } = input;
  const L = [];
  const push = (...lines) => L.push(...lines);

  push(`# ${name}（\`${id}\`）`, '');
  push(`> 本文件是 \`style_id=${id}\` 这一跑的**色 + 人格唯一权威**。用户显式要求点名的项覆盖铁律与起手。`);
  push(`> 来源：由 \`ppt-template-generate\` 模板包适配生成（pack: \`${provenance.packDir}\`）。`);
  push('> 色板角色优先取自模板包的语义映射，缺角色时确定性派生；骨架描述由结构事实生成，未做视觉复核。', '');

  push('## 铁律', '');
  push(
    `- 底色以 \`bg\` \`${palette.values.bg}\` 为主，\`accent\` \`${palette.values.accent}\` 只用于强调；\`primary\` \`${palette.values.primary}\` 作标题与表头文字，不作大面积填充。`,
  );
  push('- 卡片、容器与色块用实色填充与描边，圆角与描边宽度在全本保持一致。');
  push(
    `- 正文与注释用 \`textPrimary\` \`${palette.values.textPrimary}\` 或 \`textMuted\` \`${palette.values.textMuted}\`；\`hairline\` \`${palette.values.hairline}\` 只作分隔线。`,
  );
  push(
    `- 压在 \`primary\` / \`accent\` 上的文字必须取 \`onPrimary\` / \`onAccent\`，不得直接用 \`primary\` 或深色角色压深色底。`,
  );
  push('- 封面与结束页沿用本跑的书挡页背景层栈（见「铬层」），不得另起配色。', '');

  push('## 起手', '');
  push('断言需要时可改；有卡才用卡。', '');
  push(
    `**字阶**（中文回退 MiSans / Microsoft YaHei，行高 1.5）：封面主标题 ${scale.roles.find((r) => r.key === 'title')?.px} / 内容主标题 ${scale.roles.find((r) => r.key === 'heading')?.px} / 副标题 ${scale.roles.find((r) => r.key === 'subheading')?.px} / KPI ${scale.roles.find((r) => r.key === 'kpi')?.px} / 正文 ${scale.roles.find((r) => r.key === 'body')?.px} / 来源 ${scale.roles.find((r) => r.key === 'note')?.px}。全局字号下限仍适用（正文 13.3、来源 12）。`,
    '',
  );
  push(
    `**数据卡**：\`surface\` 底 + \`hairline\` 描边；每页最多一张重点卡可用 \`accent\` 底并配 \`onAccent\` 白字，其他 KPI 用 \`kpi\` 数字或 \`accent\` 左条。`,
    '',
  );
  push(
    `**封面**：沿用模板原封面构图——背景层栈（实景图与遮罩，实色或渐变）已烘入同目录 \`template.pptx\` 的角色母版页，见「铬层」，标题只落在源稿标题位上；不得自行加层、改色或改遮罩。标题字号 ${scale.roles.find((r) => r.key === 'title')?.px}。`,
    '',
  );
  push('**表格**：表头用 `surface` 底 + `primary` 字，表体按单元格自身底色取字色，数值列右对齐。', '');
  push(
    '**图表**：原生图表必须显式给出系列色 `series1` … `seriesN`（饼图/环图给 `pointColors`），轴标用 `textPrimary`、网格线用 `hairline`。不要依赖主题默认色：主题 accent 来自源稿主题，不等于本套色板，不写就会画出与页面无关的默认蓝。',
    '',
  );
  push(
    `**内容铬层**：沿用 \`template.pptx\` 预制铬层；页内标题前可加 \`accent\` 短标，页脚来源用 \`textMuted\`。${pageNumberRule(chrome)}`,
    '',
  );

  push('## 色板', '');
  push(paletteTable(palette), '');
  push(
    `**系列**：需要 N 个互不相同的系列色时用 \`series1\` … \`seriesN\`。\`kpi\` 与 \`accent\` 同值，两者一起用会塌成一色；轴标 / 图例用 \`primary\` 或 \`textPrimary\`，网格线用 \`hairline\`。`,
    '',
  );
  push(
    `**压色文字**：压在 \`primary\` 填充上用 \`onPrimary\` / \`onPrimaryMuted\`；压在 \`accent\` 填充上用 \`onAccent\`。都 ≥4.5:1。`,
    '',
  );

  push('## 字体', '');
  push(fontTable(fonts, scale), '');
  if (notes.fontMap?.length)
    push(
      `> 字体映射：${notes.fontMap.join('；')}。粗体用 \`bold: true\`、斜体用 \`italic: true\`，族名不写 Bold / Italic。`,
      '',
    );
  push('');

  push('## 成品样张', '');
  push(
    `合成样张：本模板包内的 \`${provenance.sheetAbs}\`；在预置约定下等价写作 \`{skill_root}/pptx-craft/references/styles/${id}/preview/sheet.png\`。格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。`,
    '',
  );
  push(
    '以下为样张。只继承版式骨架、信息密度、占版比例与家具位置；色和字阶以本文件为准，不复制样张案例的文字或数据。',
    '',
  );
  if (discipline.length) {
    if (diversity?.level === 'low') {
      const detail = (diversity.groups ?? []).map((group) => `第 ${group.join('、')} 格`).join('；');
      push(
        `> **版式多样性声明**：本模板源稿的内容页只有 ${diversity.distinctSkeletons} 种骨架（${detail}），差异仅在块数与分行，同构风险高。生成时必须按「内容页骨架分配」轮换；同一格第二次出现时改用${skeletonVariants.length ? '该格变体（见「骨架变体」）' : '该页型的备选格'}。`,
        '',
      );
    }
    push('### 全书占版纪律（引擎不校验，成稿逐页自查）', '');
    for (const line of discipline) push(`- ${line}`);
    push('');
  }
  push('### 参考图', '');
  for (const c of cells) {
    push(`- 第 ${c.cell} 格（页 ${c.page}）：${c.text}`);
    for (const line of cellSkeletonLines(c.skeleton, c, chrome.canvas)) push(line);
  }
  push('');
  push(
    '样张只定骨架：图形用矩形、圆、连接线、箭头、原生图表或表格等引擎可画元素重建；不复制样张数据，也不为了像样张编数。',
    '',
  );
  push(
    'main agent 绘制前先列出全本内容页的「页码→格号」分配表，再按信息关系选格：同一格通常最多用 2 次，相邻内容页不用同一格，同一页型第二次出现改用备选格。只有合格格都已用满 2 次时，才允许第 3 次复用（仍不相邻）并在分配表注明「超额复用」。',
    '',
  );
  const cycle = [3, 6, 5, 4, 9, 7, 8].filter((n) => cells.some((c) => c.cell === n));
  if (cycle.length >= 2) {
    push('### 内容页骨架分配（绘制前先落表）', '');
    push(
      `按内容页序号顺序循环指派：${cycle.join(' → ')} →（回到第 ${cycle[0]} 格）。同一格最多 2 次；相邻内容页不用同一格；同一格第二次出现时，块数与块类型必须与第一次不同。`,
      '',
    );
    push(
      '**硬约束**：不得新增第 10 种骨架；列数不得变；**块数按页型表的参考区间**（不是配额——为凑数拆块会把一页做成多张半空卡）。块类型可替换（卡组 ↔ 表格 ↔ 图表），但**相邻内容页的主导块型不得相同**（卡组 / 表格 / 图表 / 时间轴 / 矩阵 / 流程 视为不同块型），且**每 2 页至少 1 页的主块必须是非纯文本**（图表 / 表格 / 时间轴 / 矩阵 / 流程）。任何偏离都必须落在该格的成稿自查数字内。',
      '',
    );
  }
  push('### 页型 → 首选格 + 备选格 + 布局约束', '');
  push('> 约束列说的是**信息关系与容器构成**，不是坐标；按本页内容取舍，不要照抄矩形。', '');
  push('| 页型 | 首选格 | 备选格 | 布局约束 |');
  push('| --- | --- | --- | --- |');
  const cellByNumber = new Map(cells.map((cell) => [cell.cell, cell]));
  for (const row of pageTable.rows) {
    const second = row.second === null ? '—' : `第 ${row.second} 格`;
    // 封面/结束是书挡页，块数由内容定，不套「块数参考区间」——那条只约束正文内容页。
    const constraint = STRUCTURE_PAGE_TYPES.has(row.type)
      ? '沿用该格版式；书挡页（封面/结束）不设块数参考，按内容定。'
      : (row.constraint ?? layoutConstraint(cellByNumber.get(row.first), chrome.canvas));
    push(`| ${row.type} | 第 ${row.first} 格 | ${second} | ${constraint} |`);
  }
  push('');

  if (skeletonVariants.length) {
    push('### 骨架变体（合成）', '');
    push(
      '> 源稿内容页骨架不足 4 种，以下变体由本应用按「数据主导 / 对比结论 / 流程阶段」三种信息关系合成：**只换骨架，配色、字阶、容器画法、装饰基元与九格一致**，不得引入新的图形语言；几何按正文主区的相对比例给出，换画布不用改。',
      '',
    );
    for (const variant of skeletonVariants) {
      push(`- ${variant.label}（合成）：适配页型 ${variant.appliesTo.join(' / ')}`);
      const main = variant.blocks.find((block) => block.parent === null || block.parent === undefined);
      if (main) push(`  - 主区：${main.box[0]},${main.box[1]} ${main.box[2]}×${main.box[3]}`);
      for (const block of variant.blocks) {
        const nested = block.parent === null || block.parent === undefined ? '' : `，嵌于 ${block.parent}`;
        push(
          `  - ${block.index}. ${block.role} ${block.box[0]},${block.box[1]} ${block.box[2]}×${block.box[3]}${nested}`,
        );
      }
      for (const point of variant.points) push(`  - 布局要点：${point}`);
      for (const avoid of variant.avoid) push(`  - 禁止项：${avoid}`);
    }
    push('');
    push('用法：同一格第二次出现时优先改用对应变体；变体只替换该格内部的容器关系，该格的成稿自查数字仍然生效。', '');
  }
  if (dataPageRecipes.length) {
    push('### 数据页配方（有图表 / 表格时按配方把版面填满）', '');
    push(
      '> 图表页的字数天然少，**不要按字数评价**：图表容器看「图形占容器面积 ≥70%」，文本容器看「墨迹覆盖」，两者分开算。每条配方都给了可复制的槽位清单，照单落位；只用矩形 / 卡组 / 原生图表 / 原生表格，不得引入新的配色、字体或图形语言。',
      '',
    );
    for (const recipe of dataPageRecipes) {
      push(`- ${recipe.label}：适配页型 ${recipe.appliesTo.join(' / ')}；适用：${recipe.when}`);
      for (const [index, slot] of recipe.slots.entries()) {
        const box = recipe.blocks[index]?.box;
        const geometry = box ? `${box[0]},${box[1]} ${box[2]}×${box[3]}` : '';
        const nested = slot.parent === undefined || slot.parent === null ? '' : `，嵌于槽位 ${slot.parent}`;
        push(`  - 槽位「${slot.content}」：${slot.role} ${geometry}${nested}`);
      }
      for (const point of recipe.points) push(`  - 布局要点：${point}`);
      for (const avoid of recipe.avoid) push(`  - 禁止项：${avoid}`);
    }
    push('');
  }
  push('### 文本容器收口（卡高跟随内容，不许先画大再填）', '');
  push(
    '1. **卡高按内容定**：数值卡的卡高 = 数字行 + 标签行（1–2 行）+ 上下内边距（建议 ≥16px）；不得把卡拉满列高。',
    '',
  );
  push('2. **列内多块分摊剩余高度**：一列有 2 块以上时按信息量分配剩余高度，不得全部留在最后一块下方。', '');
  push(
    '3. **内容不足先换版式，不是拉高**：按 ① 回补本页研究里已有的信息（口径注释、样本范围、同口径对比值）→ ② 与相邻同列块合并成跨栏底带 → ③ 在**本格列数内**拆成更小的块或 n 行列表 的顺序处理；不许靠拉大间距或拉高容器收口，也不许借这一步改变本格列数。',
    '',
  );
  push('4. **只有「数字 + 一句话」的卡必须补第二行**（口径 / 时间范围 / 对比基准），否则改为横向 3 列小卡。', '');
  push('### 块的尺寸公式与反空规则（先量后画）', '');
  push(
    '**公式**：块高 = 上下内边距（≥24px）+ 标题行高（字号 × 1.5）+ 正文行数 × 行高。**先写每块的行数，再由行数反推框高**；不许先画一个大框再把字填进去。',
    '',
  );
  push(
    '**反空**：任何「装内容的卡」墨迹覆盖 < 55% 时，只能二选一——① 拆成 2 个更小的块；② 去掉填充，改成「细线 + 文字」块。**不许靠拉大间距、拉高容器或加装饰凑满**。',
    '',
  );
  push(
    '**边界**：本文的「容器」只指装内容的卡。整版色块、底板、通栏底带属于版面构件，不受 55% 约束，但也不得靠它们假装密度。',
    '',
  );
  push('### 块数不够时的补块顺序（不是并入底带）', '');
  push(
    '按序优先，前一项能落就不做后一项：① KPI 小带（3–4 个数字 + 单位 + 口径）② 对照表（本页两方对象逐项比）③ 时间轴 / 阶段条 ④ 口径与定义注释条 ⑤ 关键数字孤块（大数字 + 一行解释）⑥ 来源引用条。**「并入跨栏底带」是最后手段**，且底带必须有 ≥2 行实质内容，不得只放一句总结。',
    '',
  );
  push('5. **空容器与空文本框全本清零**：任何「有框无字」的容器或文本框都不得留在页面上（含从母版克隆来的空框）。', '');
  push('## 铬层', '');
  const masterDesc =
    chrome.pageCount && chrome.pageCount > 1
      ? `多页原生母版，\`pageCount: ${chrome.pageCount}\`，每个页面角色一页`
      : '单页原生铬层，`pageCount: 1`';
  push(
    `铬层 = 底色、栏目、页脚、装饰。母版为同目录 \`template.pptx\`（${masterDesc}），由 \`prepare-assets.mjs\` 复制后经 MCP \`open_pptx\` 绑定、\`prepare_slide_shell\` 复制为正文页位。`,
    '',
  );
  push(
    `内容区 \`chrome.contentRegion\` = \`${JSON.stringify(chrome.contentRegion)}\`（画布 ${chrome.canvas.width}×${chrome.canvas.height}px）；**标题、副标题与正文都落在这个区内**，标题贴该区上沿，不得把标题压到区外或让区顶空出一条横带。`,
    '',
  );
  const furniture = chrome.furniture ?? {};
  if (furniture.title) {
    push(
      `标题带：源稿内容页标题盒为 x=${furniture.title.x} / y=${furniture.title.y} / 宽 ${furniture.title.cx} / 高 ${furniture.title.cy}px（证据：${fieldSourceLabel(furniture.title.source)}）。左对齐、粗体；不得居中，不得整体下移。`,
      '',
    );
  }
  if (furniture.eyebrow) {
    push(
      `eyebrow 带：${eyebrowLead(furniture.eyebrow)}盒为 x=${furniture.eyebrow.x} / y=${furniture.eyebrow.y} / 宽 ${furniture.eyebrow.cx} / 高 ${furniture.eyebrow.cy}px${eyebrowEvidenceNote(furniture.eyebrow)}；按 \`chrome.fields.section\` 填写。`,
      '',
    );
  }
  const fieldList = Object.entries(chrome.fields);
  if (fieldList.length) {
    push(
      `外围字段 \`chrome.fields\`：${fieldList.map(([key, f]) => `\`${f.placeholder}\`（${key}，${fieldSourceLabel(f.source)}）`).join('、')}。按本次项目、栏目、来源填写；无内容的可选字段清空，不得改位置；标「规范化位置」的字段源稿没有对应家具，全本务必使用同一位置，不得逐页另放；标「源稿实测」「源稿声明区」「源稿聚类派生」的字段位置有源稿依据，不得改位置。`,
      '',
    );
  } else {
    push(
      '外围字段 `chrome.fields`：本模板包没有给出内容页固定字段的几何证据，因此不发射占位字段；需要时由 main agent 按当页信息自行放置，不臆造固定位。',
      '',
    );
  }
  push(
    '清理规则（与字段无关，全本生效）：① 不得复制源稿的署名、版权或水印文本框当本稿页脚；② 任何「有框无字」的容器或空文本框都必须删除（含从母版克隆来的空框），不得留着占位；③ 宿主注入的「AI生成」标识由宿主扩展负责，不得复制、移动或删除。',
    '',
  );
  if (chrome.primitives?.length) {
    push(
      '装饰基元 `chrome.primitives`（源稿家具的画法，逐项复用；不要用无描边的纯色矩形顶替，也不要改颜色与尺寸）：',
      '',
    );
    for (const item of chrome.primitives) push(`- ${item.id}（${item.role}）：${describePrimitive(item)}`);
    push('');
  }
  push(pageNumberRule(chrome), '');
  if (chrome.bookends?.length) {
    push(
      '',
      chrome.rolePages
        ? `书挡页背景**已烘入同目录 \`template.pptx\` 的角色母版页**（\`chrome.rolePages\` = \`${JSON.stringify(chrome.rolePages)}\`）：建壳时相应页位克隆该角色的母版页，背景不需要重画。以下是各角色母版页上的层栈（供核对，不要另行 setBackground 覆盖）：`
        : '书挡页背景层栈（`appearance/variants.json`，`rolePages` 缺失时由下游确定性重放，不经 LLM 手绘）：',
      '',
    );
    for (const b of chrome.bookends) {
      const v = b.verification ?? null;
      // 验收句只说「图还剩多少」与「遮罩层是否保留」两件确定的事：verified 表示期望的层都在，
      // 与"好不好看"是两回事，不能拿它决定措辞（旧措辞把"有遮罩"说成"图不可见"）。
      const verdict = v
        ? `（背景验收：实景图有效可见度约 ${v.effectivePct}%，${
            v.effectivePct >= 10 ? '遮罩后仍可辨识' : '遮罩压得很重、整体接近纯色，视觉对比由文字与色块承担'
          }${v.maskLayers ? `；遮罩层 ${v.maskLayers} 层已按层栈保留` : ''}）`
        : '';
      push(`- ${b.role}：${b.summary}${verdict}`);
    }
  }
  push('');
  push(`> 适配报告：\`${provenance.reportAbs}\``);
  push('');
  return `${L.join('\n')}\n`;
}

export { FONT_ROWS, pct };

/** 书挡页型：不参与块数参考区间与块型轮换。 */
const STRUCTURE_PAGE_TYPES = new Set(['封面', '结束']);

/** 眉标的来历：源稿实测 / 源稿聚类 / 本应用派生，三种说法不能混。 */
export function eyebrowLead(eyebrow = {}) {
  const pages = Number(eyebrow.pages ?? 0);
  const source = String(eyebrow.source ?? '');
  if (pages > 0) {
    // 有源页命中就是源稿证据，无论它是包内实测还是我们从源稿聚类出来的；
    // 早先把 derived-from-source 一并说成「源稿无对应家具」，和下一句
    // 「N 张内容源页一致」自相矛盾。只有弱证据（部分页命中）要降调。
    if (source.startsWith('derived-from-source-partial')) return '源稿内容页标题上方有小号 accent 眉标（部分页命中），';
    return '源稿内容页标题上方有小号 accent 眉标，';
  }
  return '眉标为本应用派生（源稿无对应家具），';
}

/** 眉标证据说明：实测页数与派生来源要分开写，别把「派生」说成「源稿一致」。 */
export function eyebrowEvidenceNote(eyebrow = {}) {
  const pages = Number(eyebrow.pages ?? 0);
  const source = String(eyebrow.source ?? '');
  if (pages > 0) {
    const total = Number(eyebrow.pages_with_furniture ?? 0);
    if (source.startsWith('derived-from-source-partial') && total > pages)
      return `（${pages}/${total} 张内容源页命中，弱证据）`;
    return `（${pages} 张内容源页一致）`;
  }
  if (source.startsWith('derived')) return '（本应用按标题带派生，源稿无对应实测页）';
  return '';
}

/** `chrome.fields` 每条槽的证据来源标签。 */
export function fieldSourceLabel(source) {
  const value = String(source ?? '');
  if (value === 'evidence') return '源稿实测';
  // 模板包自带的 header_furniture 是逐页实测出来的家具；它不是本应用编的位置。
  if (value === 'header_furniture') return '源稿实测（header_furniture）';
  // editable_region 是模板包声明的可编辑区：有源稿依据，但不是逐页实测。
  if (value === 'editable_region') return '源稿声明区';
  // 部分页命中的聚类是弱证据，不能和「N 页一致」写成同一个标签。
  if (value === 'derived-from-source-partial') return '源稿聚类派生（弱证据）';
  if (value.startsWith('derived-from-source')) return '源稿聚类派生';
  // `derived` = 页码这类「本应用规范化位置」（源稿没有对应家具，但位置由契约固定）；
  // `derived-*` = 按几何派生出来的家具位（如标题带拆分）。
  if (value === 'derived') return '规范化位置';
  if (value.startsWith('derived')) return '本应用派生';
  return '本应用规范化位置';
}
