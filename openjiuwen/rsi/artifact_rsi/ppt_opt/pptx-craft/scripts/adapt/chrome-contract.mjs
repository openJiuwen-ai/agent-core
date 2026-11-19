/**
 * 铬层契约：从模板包派生「内容区 + 页眉家具 + 外围字段 + 装饰基元」。
 *
 * 模板包自己就声明了内容页的页眉家具与装饰件：
 *   - `html_template_guides[content].editable_regions` 有 `content_title`(page_title) 与 `main_content`；
 *   - `source_shape_policy.header_furniture` 是 ppt-template-generate 抽出的 eyebrow / 标题文本框几何
 *     （这两个都是无填充的纯文本框，形状候选过滤看不到它们）；
 *   - `source_shape_policy.elements` 带 `style` / `shape_geom`（装饰件）；
 *   - `source_shape_policy.components` 带 `style` / `shape_geom`（标题下 accent 短横、编号徽章）。
 *
 * 旧实现只取 `main_content` 当整块正文区，`content_title` 与页眉家具一律丢弃，
 * `fields` 还是写死的空对象。于是 `.md` 既没说标题放在哪、也没说装饰件长什么样，
 * 绘制端只能把标题压在正文区上沿（实测每张内容页顶部 0–21% 全空），
 * 并用纯色矩形顶替本该有的 accent 短横与强调面板。
 *
 * 本模块只做确定性派生，不做任何拦截式校验：证据缺失就退到下一级回退，最后不发射。
 */

const round = (value) => Math.round(value);

function pctToPx(pct, total) {
  return round((Number(pct) / 100) * total);
}

/** `{x,y,w,h}` 百分比 → 预置风格惯用的 `{x,y,cx,cy}` 像素盒。 */
export function boxFromPct(bboxPct, canvas) {
  return {
    x: pctToPx(bboxPct.x, canvas.width),
    y: pctToPx(bboxPct.y, canvas.height),
    cx: pctToPx(bboxPct.w, canvas.width),
    cy: pctToPx(bboxPct.h, canvas.height),
  };
}

const EMU_PER_PX = 9525;
const BBOX_TOL_PX = 2;

/** 引擎元素的画布像素盒；读不到就返回 null。 */
function elementPx(element) {
  const offset = element?.transform?.offset;
  if (!offset) return null;
  return [offset.x / EMU_PER_PX, offset.y / EMU_PER_PX, offset.cx / EMU_PER_PX, offset.cy / EMU_PER_PX];
}

/** 元素填充 → `#RRGGBB`；非纯色（无填充 / 渐变 / 图片）返回 null。 */
function solidHex(fill) {
  if (!fill || fill.type !== 'solid') return null;
  const hex = String(fill.color ?? '').toUpperCase();
  if (/^#[0-9A-F]{6}$/.test(hex)) return hex;
  // `<a:alpha>` 会让 color.ts 产出 #RRGGBBAA；只取前 6 位，纯色判定不因透明度丢失。
  return /^#[0-9A-F]{8}$/.test(hex) ? hex.slice(0, 7) : null;
}

/**
 * 用源 .pptx 现读的画法证据补齐 `elements[]` / `components[]`。
 *
 * 为什么需要：pack 的 `source_shape_policy.elements[]` 是否带 `style`/`shape_geom` 取决于
 * **建包侧的构建版本**（实测 `86ed2eec` 带、`e7d9ec9a` 不带），而原始
 * `temp/source-layout-skeletons.json` 的 slot 一直都带 —— 这本来只是建包侧漏搬字段，
 * 不该让下游的卡片基元整类消失（`resolveStylePrimitives` 的 panel 分支要求 `style.fill`，
 * 于是内容页一张卡片都画不出来，正是「容器内留白 / 丰富度差」的直接来源）。
 *
 * 适配器本来就打开了源 .pptx：按 bbox ±2px 把元素对回引擎元素、读它真实的填充与几何即可。
 * 于是「能不能画出源稿的卡片」不再取决于装的是哪个建包构建。
 */
export async function enrichElementPaint(engine, sourceBytes, spec, report) {
  const { openPptx } = engine;
  if (!openPptx || !sourceBytes) return { elements: 0, components: 0 };
  const canvas = { width: spec.slide_size.width_px, height: spec.slide_size.height_px };
  const opened = await openPptx(sourceBytes);
  const slides = opened.deck?.slides ?? [];
  let filledElements = 0;
  let filledComponents = 0;

  const paintOf = (page, bboxPct) => {
    const slide = slides[Number(page) - 1];
    if (!slide || !bboxPct) return null;
    const want = [
      (Number(bboxPct.x) / 100) * canvas.width,
      (Number(bboxPct.y) / 100) * canvas.height,
      (Number(bboxPct.w) / 100) * canvas.width,
      (Number(bboxPct.h) / 100) * canvas.height,
    ];
    for (const element of slide.elements ?? []) {
      const box = elementPx(element);
      if (!box) continue;
      if (!box.every((value, axis) => Math.abs(value - want[axis]) <= BBOX_TOL_PX)) continue;
      const fill = solidHex(element.fill);
      const geom = element.presetGeometry ?? null;
      const adj = element.adjust && Object.keys(element.adjust).length ? { ...element.adjust } : null;
      if (!fill && !geom && !adj) return null;
      return { fill, geom, adj };
    }
    return null;
  };

  for (const page of spec.page_appearance?.pages ?? []) {
    const policy = page.source_shape_policy ?? {};
    const elementList = policy.elements ?? [];
    for (const element of [...elementList, ...(policy.components ?? [])]) {
      const hasFill = /^#[0-9A-F]{6}$/.test(String(element.style?.fill ?? '').toUpperCase());
      if (hasFill && element.shape_geom) continue;
      const paint = paintOf(page.page, element.bbox_pct);
      if (!paint) continue;
      if (paint.fill && !hasFill) {
        element.style = { ...(element.style ?? {}), fill: paint.fill, fill_type: 'solid' };
        if (elementList.includes(element)) filledElements += 1;
        else filledComponents += 1;
      }
      if (paint.geom && !element.shape_geom) element.shape_geom = paint.geom;
      if (paint.adj && !element.shape_adjustments) element.shape_adjustments = paint.adj;
    }
  }
  if (filledElements || filledComponents) {
    report.notes.push(
      `pack 未携带 paint 证据（建包构建较旧），已从源 .pptx 现读补齐 ${filledElements} 个元素 / ${filledComponents} 个构件的填充与几何`,
    );
  }
  return { elements: filledElements, components: filledComponents };
}

/** content 角色的源页：优先用 variants 声明的源页，缺则按角色解析结果兜底。 */
function contentPages(spec) {
  const pages = spec.page_appearance?.pages ?? [];
  const declared = (spec.page_appearance?.variants ?? []).find(
    (variant) => variant.page_role === 'content',
  )?.source_pages;
  const wanted = new Set(declared ?? []);
  const hit = wanted.size ? pages.filter((page) => wanted.has(page.page)) : [];
  return hit.length ? hit : pages.filter((page) => page.resolved_role === 'content');
}

function contentEditableRegion(spec, ...ids) {
  const guide = (spec.html_template_guides ?? []).find(
    (item) => item.page_role === 'content' && item.editable_regions?.length,
  );
  return (guide?.editable_regions ?? []).find((region) => ids.includes(region.id) || ids.includes(region.role)) ?? null;
}

/**
 * 页内位置决定角色：eyebrow 在上、标题在下。
 *
 * 模板包给出的 `kind` 只作提示 —— 抽取器把部分源页的标题判成了 `subtitle`
 * （实测页 11/16/17 的标题就是 `subtitle`），只按 kind 取角色会得到两个 eyebrow、
 * 没有标题。只有当页面上恰好有一个 `kind: title` 时才采信它，否则取最下面那个
 * 页眉文本当标题；标题以下的文本不当作页眉家具。
 */
export function assignHeaderRoles(items = []) {
  const sorted = [...items].sort((a, b) => Number(a.bbox_pct?.y) - Number(b.bbox_pct?.y));
  if (!sorted.length) return [];
  const explicit = sorted.filter((item) => String(item.kind) === 'title');
  const titleIndex = explicit.length === 1 ? sorted.indexOf(explicit[0]) : sorted.length - 1;
  return sorted.map((item, index) => ({
    item,
    role: index === titleIndex ? 'title' : index < titleIndex ? 'eyebrow' : 'header_text',
  }));
}

/** 取各源页同一角色的中位盒：单页取整误差不会把页眉带整体上移或下移。 */
function medianBox(boxes) {
  const at = (key) => {
    const values = boxes.map((box) => Number(box[key])).sort((a, b) => a - b);
    return values[Math.floor(values.length / 2)];
  };
  return { x: at('x'), y: at('y'), w: at('w'), h: at('h') };
}

/**
 * 内容页页眉家具（eyebrow / 标题）。
 *
 * 优先用 `header_furniture` 的实测几何；包里还没有该字段（旧包）时退到
 * `content_title` 可编辑区，再退到 `source_title_guides.content`。
 * 三级证据都缺就返回空对象 —— 不臆造页眉位置。
 */
export function resolveHeaderFurniture(spec, canvas) {
  const collected = new Map();
  let pagesWithFurniture = 0;
  for (const page of contentPages(spec)) {
    const items = (page.source_shape_policy?.header_furniture ?? []).filter((item) => item.bbox_pct);
    if (!items.length) continue;
    pagesWithFurniture += 1;
    for (const { item, role } of assignHeaderRoles(items)) {
      if (role === 'header_text') continue;
      const bucket = collected.get(role) ?? { boxes: [], pages: 0, kind: item.kind, style: item.style };
      bucket.boxes.push(item.bbox_pct);
      bucket.pages += 1;
      collected.set(role, bucket);
    }
  }

  const declared =
    contentEditableRegion(spec, 'content_title', 'page_title') ??
    (spec.source_title_guides?.content ? { bbox_pct: spec.source_title_guides.content.bbox_pct } : null);
  if (!collected.has('title') && declared?.bbox_pct) {
    collected.set('title', { boxes: [declared.bbox_pct], pages: 0, kind: 'title', declared: true });
  }

  const furniture = {};
  for (const [role, bucket] of collected) {
    furniture[role] = {
      ...boxFromPct(medianBox(bucket.boxes), canvas),
      role,
      kind: bucket.kind ?? role,
      pages: bucket.pages,
      pages_with_furniture: pagesWithFurniture,
      source: bucket.declared ? 'editable_region' : 'header_furniture',
      ...(bucket.style ? { style: bucket.style } : {}),
    };
  }
  return furniture;
}

/**
 * 正文安全区。
 *
 * 预置风格一致把「标题 + 副标题 + 正文」都放进 `contentRegion`
 * （见 `references/styles/*.md`），而模板包声明的 `main_content` 只圈了标题以下的部分。
 * 这里保留包声明的下沿，把上沿抬到标题带顶部；没有标题带证据就原样返回。
 */
export function resolveContentRegion(spec, canvas, header = {}) {
  const main = contentEditableRegion(spec, 'main_content');
  const titleGuide = spec.source_title_guides?.content?.bbox_pct ?? null;
  if (!main?.bbox_pct && !titleGuide) return null;
  const base = main?.bbox_pct
    ? boxFromPct(main.bbox_pct, canvas)
    : {
        x: pctToPx(titleGuide.x, canvas.width),
        y: pctToPx(titleGuide.y, canvas.height),
        cx: pctToPx(titleGuide.w, canvas.width),
        cy: canvas.height - pctToPx(titleGuide.y, canvas.height),
      };
  if (!header.title) return base;
  const bottom = base.y + base.cy;
  const y = Math.min(base.y, header.title.y);
  return { ...base, y, cy: Math.max(0, bottom - y) };
}

/**
 * 外围字段：有证据的家具照发，没有证据的**除页码外一律不编造**。
 *
 * 键名沿用预置风格既有词汇（全部 17 套里 `section` 出现 16 次）。
 * - `section` / `source`：只在源稿内容页确有对应家具时发射（`source: 'evidence'`）；
 * - `page`：无论有无证据都发一个**规范化位置**（`source: 'derived'`）。页码是文档标准件、
 *   不是源稿的设计语言，而 `pptx-writer` 已规定"仅用户点名时填"——没有几何时绘制端只能现编，
 *   实测过同一件页脚在全书出现三种处理。
 */
export function buildChromeFields(header = {}, context = {}) {
  const fields = {};
  if (header.eyebrow) {
    const { x, y, cx, cy } = header.eyebrow;
    // source 如实传递：'evidence' = 源稿实测，'derived-*' = 本应用派生（见 furniture-from-source）。
    fields.section = { placeholder: '[SECTION]', box: { x, y, cx, cy }, source: header.eyebrow.source ?? 'evidence' };
  }
  if (header.source) {
    const { x, y, cx, cy } = header.source;
    fields.source = { placeholder: '[SOURCE]', box: { x, y, cx, cy }, source: header.source.source ?? 'evidence' };
  }
  const region = context.contentRegion ?? null;
  if (region) {
    const cx = 96;
    const cy = 22;
    let x = region.x + Math.max(0, region.cx - cx);
    let y = region.y + region.cy + 6;
    // 内容区可能一直延伸到画布底（如退到 source_title_guides.content 时 cy = 画布高 - y），
    // 「区下方 6px」就落到页外：夹回画布内（留 4px 边距）。
    const canvas = context.canvas;
    if (canvas?.width > 0 && canvas?.height > 0) {
      x = Math.min(Math.max(0, x), Math.max(0, canvas.width - cx - 4));
      y = Math.min(Math.max(0, y), Math.max(0, canvas.height - cy - 4));
    }
    fields.page = { placeholder: '[PAGE]', box: { x, y, cx, cy }, source: 'derived' };
  }
  return fields;
}

/** 收集内容页里所有可作装饰基元的条目（元素 + 组件），带上各自的画法证据。 */
function decorationEvidence(spec) {
  const evidence = [];
  for (const page of contentPages(spec)) {
    const policy = page.source_shape_policy ?? {};
    for (const element of policy.elements ?? []) {
      evidence.push({
        page: page.page,
        kind: element.reason === 'unbound_thin_accent' ? 'thin_accent' : 'panel',
        bbox_pct: element.bbox_pct,
        style: element.style,
        shape_geom: element.shape_geom,
        shape_adjustments: element.shape_adjustments,
        classification: element.classification,
      });
    }
    for (const component of policy.components ?? []) {
      evidence.push({
        page: page.page,
        kind: component.kind === 'underline' ? 'underline' : 'badge',
        bbox_pct: component.bbox_pct,
        style: component.style,
        shape_geom: component.shape_geom,
        shape_adjustments: component.shape_adjustments,
        classification: 'component',
      });
    }
  }
  return evidence;
}

function solidFill(style) {
  const fill = String(style?.fill ?? '').toUpperCase();
  return /^#[0-9A-F]{6}$/.test(fill) ? fill : null;
}

/**
 * 装饰基元：绘制端该复用的家具画法（不复制样张文字与数据）。
 *
 * 只输出跨内容页稳定、且与主题无关的基元：
 *   - `title_rule`：标题下的 accent 短横（页眉带内、填充等于色板 accent）；
 *   - `badge`：编号徽章（component kind=label）；
 *   - `panel` / `accent_panel`：卡片与强调面板的填充与几何。
 *
 * 源稿里的实景照片是主题绑定的，包内 reusable-style-assets 已判定不可移植，
 * 因此这里刻意只产出原生图形基元，不把源主题照片塞进新主题。
 */
export function resolveStylePrimitives(spec, canvas, { accent, header = {} } = {}) {
  const evidence = decorationEvidence(spec);
  const contentPageCount = Math.max(1, contentPages(spec).length);
  const accentHex = String(accent ?? '').toUpperCase();
  const headerBottom = header.title ? header.title.y + header.title.cy : 0;
  const primitives = [];

  const underlines = evidence.filter((item) => item.kind === 'underline');
  const rules = underlines.filter((item) => {
    const fill = solidFill(item.style);
    const box = boxFromPct(item.bbox_pct ?? {}, canvas);
    if (!fill) return false;
    if (accentHex && fill !== accentHex) return false;
    // 标题短横一定落在页眉带内（标题下沿附近），面板内的分隔线不算。
    return box.y >= headerBottom - box.cy - 8 && box.y <= headerBottom + Math.max(24, box.cy * 8);
  });
  if (rules.length) {
    const rule = rules[0];
    const box = boxFromPct(rule.bbox_pct, canvas);
    const pages = new Set(rules.map((item) => item.page)).size;
    primitives.push({
      id: 'title-rule',
      role: '标题下 accent 短横',
      fill: solidFill(rule.style),
      ...(rule.shape_geom ? { shape_geom: rule.shape_geom } : {}),
      bbox_pct: rule.bbox_pct,
      height_px: box.cy,
      width_px: box.cx,
      align: 'left',
      pages: [...new Set(rules.map((item) => item.page))].sort((a, b) => a - b),
      pages_seen: pages,
      pages_total: contentPageCount,
    });
  }

  const badges = evidence.filter((item) => item.kind === 'badge' && solidFill(item.style));
  const badgePages = new Set(badges.map((item) => item.page)).size;
  if (badges.length && badgePages >= 2) {
    const box = boxFromPct(badges[0].bbox_pct, canvas);
    primitives.push({
      id: 'badge',
      role: '编号徽章',
      // The source badge carries a brand monogram inside the shape (extracted as
      // text_length, not as glyphs), so its pixels can never be proven brand-free.
      // Reuse the fill/size/geometry only — never the source's lettering.
      brand_risk: true,
      fills: [...new Set(badges.map((item) => solidFill(item.style)))],
      ...(badges[0].shape_geom ? { shape_geom: badges[0].shape_geom } : {}),
      bbox_pct: badges[0].bbox_pct,
      width_px: box.cx,
      height_px: box.cy,
      pages: [...new Set(badges.map((item) => item.page))].sort((a, b) => a - b),
      pages_seen: badgePages,
      pages_total: contentPageCount,
    });
  }

  // 面板只在带 style 的新包里可见（旧包 elements 没有 paint 证据）。
  const panels = evidence.filter(
    (item) => item.kind === 'panel' && item.classification === 'content_container' && solidFill(item.style),
  );
  const byFill = new Map();
  for (const item of panels) {
    const fill = solidFill(item.style);
    const bucket = byFill.get(fill) ?? { fill, pages: new Set(), sample: item };
    bucket.pages.add(item.page);
    byFill.set(fill, bucket);
  }
  const ranked = [...byFill.values()].sort((a, b) => b.pages.size - a.pages.size);
  const accentBucket = ranked.find((bucket) => accentHex && bucket.fill === accentHex);
  const neutralBucket = ranked.find((bucket) => !accentHex || bucket.fill !== accentHex);
  if (neutralBucket) {
    primitives.push({
      id: 'panel',
      role: '内容卡片',
      fill: neutralBucket.fill,
      ...(neutralBucket.sample.shape_geom ? { shape_geom: neutralBucket.sample.shape_geom } : {}),
      bbox_pct: neutralBucket.sample.bbox_pct,
      ...(neutralBucket.sample.shape_adjustments?.adj !== undefined
        ? { corner_adjustment: neutralBucket.sample.shape_adjustments.adj }
        : {}),
      pages: [...neutralBucket.pages].sort((a, b) => a - b),
      pages_seen: neutralBucket.pages.size,
      pages_total: contentPageCount,
    });
  }
  if (accentBucket) {
    primitives.push({
      id: 'accent-panel',
      role: '强调面板',
      fill: accentBucket.fill,
      ...(accentBucket.sample.shape_geom ? { shape_geom: accentBucket.sample.shape_geom } : {}),
      bbox_pct: accentBucket.sample.bbox_pct,
      pages: [...accentBucket.pages].sort((a, b) => a - b),
      pages_seen: accentBucket.pages.size,
      pages_total: contentPageCount,
    });
  }
  return primitives;
}

// ── 九格施工图 ──────────────────────────────────────────────────────────────
//
// 人格文件里每个格子原本只有一句话：「第 6 格（页 8）… 结构：12 个内容容器 / 4 个文本件」，
// 加一张 3×3 缩略图要绘制端肉眼估。12 个容器里哪几个是面板、哪几个是 KPI 小卡、谁套着谁、
// 右栏那张橙卡在哪 —— 全靠猜。同一份契约下两个 run 因此差了 6 倍：一个标题落在 10.8%、
// 短横复用 12/13 页；另一个标题落在 21%、短横 0/13 页、右半页几乎空白。
//
// 而这些几何**已经抽出来了**（`source_shape_policy.elements` 带 bbox_pct / fill /
// text_regions，`components` 带徽章，`header_furniture` 带页眉带）。这里把它按格子聚合成
// 一份「有哪些矩形、各承担什么角色、留几个文本槽位」的施工图，让绘制端只填内容、不定版式。

/** 格子对应的源页元素 / 组件。 */
function policyOfPage(spec, page) {
  const entry = (spec.page_appearance?.pages ?? []).find((item) => item.page === page);
  return {
    elements: entry?.source_shape_policy?.elements ?? [],
    components: entry?.source_shape_policy?.components ?? [],
    headerFurniture: entry?.source_shape_policy?.header_furniture ?? [],
    role: entry?.resolved_role ?? 'content',
  };
}

/** 盒子占容器的比例（用于还原父子嵌套）。 */
function containment(outer, inner) {
  const ix = Math.max(0, Math.min(outer[0] + outer[2], inner[0] + inner[2]) - Math.max(outer[0], inner[0]));
  const iy = Math.max(0, Math.min(outer[1] + outer[3], inner[1] + inner[3]) - Math.max(outer[1], inner[1]));
  return (ix * iy) / Math.max(1, inner[2] * inner[3]);
}

/**
 * 角色只由几何与填充决定，不做视觉判断：
 * 强调色大块 = 强调卡；窄而矮 = KPI 小卡；宽而扁 = 列表行；其余 = 面板。
 */
function blockRole(box, fill, canvas, accent) {
  if (fill && accent && String(fill).toUpperCase() === String(accent).toUpperCase()) return 'accent-card';
  if (box[3] <= canvas.height * 0.17 && box[2] <= canvas.width * 0.26) return 'kpi-card';
  if (box[2] / Math.max(1, box[3]) >= 4 && box[3] <= canvas.height * 0.13) return 'list-row';
  return 'panel';
}

/**
 * 源页实测占版：容器内文本区覆盖了多少容器面积（纵向权重 0.7、横向 0.3，按容器面积加权）。
 *
 * 旧实现把参考稿（A）的 62%/12% 当常数贴到每一格、每一个模板 —— 源稿本身达不到时，
 * 这个数字既不可达也不可验。改成按格实测后，成稿目标是"该格源页实测的九成、且不低于 40%"，
 * 常数只作夹取边界与全本底线。
 */
function measureOccupancy(boxes, canvas) {
  let containerArea = 0;
  let weighted = 0;
  let measured = 0;
  const inks = [];
  for (const entry of boxes) {
    const [x, y, cx, cy] = entry.box;
    const area = cx * cy;
    containerArea += area;
    const regions = (entry.raw.text_regions ?? [])
      .map((region) => {
        const pct = region.bbox_pct ?? {};
        if (pct.x === undefined || pct.y === undefined) return null;
        return {
          left: (Number(pct.x) / 100) * canvas.width,
          top: (Number(pct.y) / 100) * canvas.height,
          right: ((Number(pct.x) + Number(pct.w)) / 100) * canvas.width,
          bottom: ((Number(pct.y) + Number(pct.h)) / 100) * canvas.height,
        };
      })
      .filter((region) => region && region.bottom >= y && region.top <= y + cy);
    if (!regions.length) continue;
    const top = Math.min(...regions.map((region) => region.top));
    const bottom = Math.max(...regions.map((region) => region.bottom));
    const left = Math.min(...regions.map((region) => region.left));
    const right = Math.max(...regions.map((region) => region.right));
    const vertical = Math.min(1, (bottom - top) / cy);
    const horizontal = Math.min(1, (right - left) / cx);
    weighted += area * (vertical * 0.7 + horizontal * 0.3);
    measured += 1;
    inks.push(vertical * 100);
  }
  if (!containerArea || !measured) return null;
  const inkPcts = inks.slice().sort((a, b) => a - b);
  return {
    coveragePct: Math.round((weighted / containerArea) * 100),
    containers: boxes.length,
    measured,
    // 逐容器墨迹（容器内文本的垂直并集 / 容器高）：这是「大卡小内容」的直接度量
    inkMedianPct: inkPcts.length ? Math.round(inkPcts[Math.floor(inkPcts.length / 2)]) : null,
    inkMinPct: inkPcts.length ? Math.round(inkPcts[0]) : null,
    inkSamples: inkPcts.length,
  };
}

/** 一格的施工图：页眉带 + 主体矩形树 + 占版率目标。 */
export function resolveCellSkeleton(spec, canvas, cell, page, accent) {
  const { elements, components, headerFurniture, role } = policyOfPage(spec, page);
  const header = {};
  if (headerFurniture.length) {
    for (const { item, role: headerRole } of assignHeaderRoles(headerFurniture.filter((i) => i.bbox_pct))) {
      if (headerRole === 'header_text') continue;
      header[headerRole] = boxFromPct(item.bbox_pct, canvas);
    }
  }
  if (header.title) {
    const rule = components.find(
      (c) =>
        c?.kind === 'underline' &&
        c?.bbox_pct &&
        Math.abs(
          ((Number(c.bbox_pct.y) + Number(c.bbox_pct.h)) / 100) * canvas.height - (header.title.y + header.title.cy),
        ) <= 26,
    );
    if (rule) header.rule = { ...boxFromPct(rule.bbox_pct, canvas), fill: rule.style?.fill ?? null };
  }

  const boxes = elements
    .filter((e) => e?.bbox_pct && e.classification === 'content_container')
    .map((e) => ({
      raw: e,
      box: [
        Math.round((Number(e.bbox_pct.x) / 100) * canvas.width),
        Math.round((Number(e.bbox_pct.y) / 100) * canvas.height),
        Math.round((Number(e.bbox_pct.w) / 100) * canvas.width),
        Math.round((Number(e.bbox_pct.h) / 100) * canvas.height),
      ],
    }))
    // 阅读顺序（先上后下、先左后右）：施工图按绘制顺序读，parent 索引仍按包含关系解析，与顺序无关
    .sort((a, b) => a.box[1] - b.box[1] || a.box[0] - b.box[0]);

  const blocks = boxes.map((entry, index) => {
    const parent = boxes.findIndex(
      (other, otherIndex) =>
        otherIndex !== index &&
        other.box[2] * other.box[3] > entry.box[2] * entry.box[3] &&
        containment(other.box, entry.box) >= 0.92,
    );
    const badgeBox = components
      .filter((c) => c?.kind === 'label' && c?.bbox_pct)
      .map((c) => [
        (Number(c.bbox_pct.x) / 100) * canvas.width,
        (Number(c.bbox_pct.y) / 100) * canvas.height,
        (Number(c.bbox_pct.w) / 100) * canvas.width,
        (Number(c.bbox_pct.h) / 100) * canvas.height,
      ])
      .find(
        (candidate) =>
          containment(entry.box, candidate) >= 0.9 &&
          // 只挂最内层：子块也包着它时留给子块，父子不重复标注
          !boxes.some(
            (other) =>
              other !== entry && containment(entry.box, other.box) >= 0.92 && containment(other.box, candidate) >= 0.9,
          ),
      );
    const badge = badgeBox ? { x: badgeBox[0], y: badgeBox[1], cx: badgeBox[2], cy: badgeBox[3] } : null;
    return {
      role: blockRole(entry.box, entry.raw.style?.fill, canvas, accent),
      box: entry.box,
      fill: entry.raw.style?.fill ?? null,
      slots: (entry.raw.text_regions ?? []).length,
      parent: parent >= 0 ? parent : null,
      ...(badge ? { badge } : {}),
    };
  });

  const main = boxes.reduce(
    (acc, entry) => ({
      x: Math.min(acc.x, entry.box[0]),
      y: Math.min(acc.y, entry.box[1]),
      r: Math.max(acc.r, entry.box[0] + entry.box[2]),
      b: Math.max(acc.b, entry.box[1] + entry.box[3]),
    }),
    { x: Number.POSITIVE_INFINITY, y: Number.POSITIVE_INFINITY, r: 0, b: 0 },
  );
  const mainRegion = Number.isFinite(main.x)
    ? [Math.round(main.x), Math.round(main.y), Math.round(main.r - main.x), Math.round(main.b - main.y)]
    : null;

  const measured = measureOccupancy(boxes, canvas);
  const clamp = (value, lo, hi) => Math.min(hi, Math.max(lo, value));
  // 结构页（封面/结束/章节）没有内容容器，不做占版自查；只有正文页才有"该格实测基准"。
  const occupancy =
    role !== 'content'
      ? { minFillPct: null, maxEmptyRectPct: 12, basis: 'structural' }
      : measured
        ? {
            // 成稿目标 = 该格源页实测覆盖的九成，下限 40%（源稿本身稀时不给无效目标）
            minFillPct: clamp(Math.round(measured.coveragePct * 0.9), 40, 100),
            // 文本容器目标：源页墨迹中位数的 80%，夹在 50%–60%。
            // 下限对齐引擎自己的稀疏卡线（卡内填充 <50% 即被引擎报 sparse card），
            // 上限防堆砌——目标只比引擎的线高一点点，不去追源稿最满的那一页。
            minInkPct: measured.inkMedianPct === null ? 50 : clamp(Math.round(measured.inkMedianPct * 0.8), 50, 60),
            maxEmptyRectPct: 12,
            basis: 'source-page',
            sourcePage: page,
            measured,
          }
        : { minFillPct: 62, maxEmptyRectPct: 12, basis: 'fallback' };

  return { cell, sourcePage: page, role, header, mainRegion, blocks, occupancy };
}

/** 全部九格的施工图，顺序与 `planCells().cellPages` 一致。 */
export function resolveCellSkeletons(spec, canvas, cellPages = [], accent) {
  return cellPages.map((page, index) => resolveCellSkeleton(spec, canvas, index + 1, page, accent));
}
