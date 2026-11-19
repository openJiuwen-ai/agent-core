/**
 * 从源 .pptx 现读页眉/页脚家具（`header_furniture` / `footer_furniture` 的等价物）。
 *
 * 存在理由：模板包的 `source_shape_policy.header_furniture` 只有**部分构建**会产出
 * （2026-10-25 那批包 12/18 页有；2026-10-28 这批 0/157 页有），而 `footer_furniture`
 * 从来没实现过。结果是 `chrome.fields.section` / `.source` 在多数真实模板上都发不出来，
 * 内容页丢掉「栏目归属」和「数据出处」两个固定位，只能由写手即兴排。
 *
 * 适配阶段本来就带 `--source <源.pptx>`（`enrichElementPaint` 已经在读它），所以这里
 * 直接面向源稿量测：跨页稳定的顶部小字 = 眉标，底部非页码文本 = 来源行。
 * 只认**稳定性**（≥60% 内容页出现）与**几何**（分带），不猜颜色、不猜文案。
 */

/** 顶部带的判定上限：y+h 落在这里的文本才可能是眉标。 */
const TOP_BAND_MAX_BOTTOM_PCT = 22;
/** 眉标自身起点上限：标题占 3.8%~10.5% 时，眉标一般在 2%~8%。 */
const TOP_BAND_MAX_TOP_PCT = 12;
/** 底部带的判定下限。 */
const BOTTOM_BAND_MIN_TOP_PCT = 86;
/** 跨页出现率门槛。 */
const STABLE_RATIO = 0.6;

/**
 * 页码的常见写法：`-12-`、`[PAGE]`、`12/30`、`第 12 页`、`PAGE 12`、`P12`。
 *
 * 少认一种写法，它就会被当成「页脚来源行」参与聚类，进而发一个 `[SOURCE]` 槽
 * 压在页码上。只放行确定是页码的形态，不做「像数字就算」。
 */
const PAGE_NUMBER =
  /^(?:[-–—\s]*\d{1,3}[-–—\s]*|\[PAGE\]|\d+\s*[/／]\s*\d+|第\s*\d{1,3}\s*页|p(?:age)?\.?\s*\d{1,3})$/i;
/** 页脚来源行的文本身份：只在少数页出现也算「同一类家具」的证据。 */
const FOOTER_PREFIX = /^(来源|资料来源|数据来源|参考资料|引用|注[:：])/;

/** 把引擎元素归一成量测需要的最小形状。 */
export function normalizeSourceShapes(elements, canvas) {
  const shapes = [];
  for (const element of elements ?? []) {
    if (!element?.text) continue;
    const text = (element.text.paragraphs ?? [])
      .map((p) => (p.runs ?? []).map((r) => String(r.text ?? '')).join(''))
      .join('\n')
      .trim();
    if (!text) continue;
    const offset = element.transform?.offset ?? {};
    if (!offset.cx || !offset.cy) continue;
    const run = (element.text.paragraphs ?? []).flatMap((p) => p.runs ?? []).find((r) => r.fontSize);
    shapes.push({
      x: (offset.x / 914400) * 96,
      y: (offset.y / 914400) * 96,
      cx: (offset.cx / 914400) * 96,
      cy: (offset.cy / 914400) * 96,
      text,
      fontPt: run?.fontSize ?? null,
      canvas,
    });
  }
  return shapes;
}

function toPct(shape) {
  const { x, y, cx, cy } = shape;
  const { width, height } = shape.canvas ?? { width: 1280, height: 720 };
  return { x: (x / width) * 100, y: (y / height) * 100, w: (cx / width) * 100, h: (cy / height) * 100 };
}

/** 形状是否与标题盒重合（同一块标题不算眉标）。 */
function overlapsTitle(shape, titlePct) {
  if (!titlePct) return false;
  const box = toPct(shape);
  const overlapY = Math.min(box.y + box.h, titlePct.y + titlePct.h) - Math.max(box.y, titlePct.y);
  return box.y < titlePct.y + titlePct.h && overlapY > Math.min(box.h, titlePct.h) * 0.5;
}

/**
 * 跨页稳定聚类。
 *
 * 纯函数：`pages = [{ page, shapes }]`，shapes 形如 `{ x,y,cx,cy,text,fontPt,canvas }`。
 * 分组键取「取整到 2% 的 y/h + 字号」，命中页数 ≥ ceil(STABLE_RATIO * 页数) 才算家具；
 * 返回中位盒（px）。
 */
export function pickStableFurniture(pages, { band = 'top', titlePct = null } = {}) {
  const total = pages.length;
  if (!total) return null;
  const groups = new Map();
  for (const page of pages) {
    for (const shape of page.shapes ?? []) {
      const box = toPct(shape);
      if (band === 'top') {
        if (box.y > TOP_BAND_MAX_TOP_PCT || box.y + box.h > TOP_BAND_MAX_BOTTOM_PCT) continue;
        if (overlapsTitle(shape, titlePct)) continue;
      } else {
        if (box.y < BOTTOM_BAND_MIN_TOP_PCT) continue;
        if (PAGE_NUMBER.test(shape.text)) continue;
      }
      const key = `${Math.round(box.y / 2) * 2}|${Math.round(box.h / 2) * 2}|${shape.fontPt ?? 0}`;
      const bucket = groups.get(key) ?? {
        boxes: [],
        pages: new Set(),
        fontPt: shape.fontPt ?? null,
        sample: shape.text,
      };
      bucket.boxes.push(box);
      bucket.pages.add(page.page);
      groups.set(key, bucket);
    }
  }
  const needed = Math.ceil(total * STABLE_RATIO);
  const stable = [...groups.values()].filter((bucket) => bucket.pages.size >= needed);
  if (!stable.length) return null;
  // 取命中页数最多的那一组；并列时取更靠边的一侧（眉标最上、来源最下）。
  const winner = stable.sort((a, b) => {
    if (b.pages.size !== a.pages.size) return b.pages.size - a.pages.size;
    const ay = Math.min(...a.boxes.map((box) => box.y));
    const by = Math.min(...b.boxes.map((box) => box.y));
    return band === 'top' ? ay - by : by - ay;
  })[0];
  const median = (key) => {
    const values = winner.boxes.map((box) => box[key]).sort((m, n) => m - n);
    return values[Math.floor(values.length / 2)];
  };
  const canvas = pages[0]?.shapes?.[0]?.canvas ?? { width: 1280, height: 720 };
  return {
    box: {
      x: Math.round((median('x') / 100) * canvas.width),
      y: Math.round((median('y') / 100) * canvas.height),
      cx: Math.round((median('w') / 100) * canvas.width),
      cy: Math.round((median('h') / 100) * canvas.height),
    },
    pages: winner.pages.size,
    pagesTotal: total,
    fontPt: winner.fontPt,
    sample: winner.sample,
    source: 'derived-from-source',
  };
}

/**
 * 弱证据兜底：来源行常常只在**部分**页出现（有引用的页才有），达不到 60% 稳定门槛，
 * 但它有强烈的文本身份（"来源：/资料来源：/数据来源："）。这类按「出现≥2 页且占比≥25%」
 * 放宽，位置取中位盒，并标记 `derived-from-source-partial` 以示证据强度不同。
 */
export function pickPartialFooter(pages, { minRatio = 0.25 } = {}) {
  const total = pages.length;
  if (!total) return null;
  const groups = new Map();
  for (const page of pages) {
    for (const shape of page.shapes ?? []) {
      const box = toPct(shape);
      if (box.y < BOTTOM_BAND_MIN_TOP_PCT) continue;
      if (!FOOTER_PREFIX.test(String(shape.text ?? '').trim())) continue;
      const key = `${Math.round(box.y / 2) * 2}|${Math.round(box.h / 2) * 2}|${shape.fontPt ?? 0}`;
      const bucket = groups.get(key) ?? {
        boxes: [],
        pages: new Set(),
        fontPt: shape.fontPt ?? null,
        sample: shape.text,
      };
      bucket.boxes.push(box);
      bucket.pages.add(page.page);
      groups.set(key, bucket);
    }
  }
  const needed = Math.max(2, Math.ceil(total * minRatio));
  const hit = [...groups.values()]
    .filter((bucket) => bucket.pages.size >= needed)
    .sort(
      (a, b) =>
        b.pages.size - a.pages.size || Math.max(...b.boxes.map((x) => x.y)) - Math.max(...a.boxes.map((x) => x.y)),
    )[0];
  if (!hit) return null;
  const median = (key) => {
    const values = hit.boxes.map((box) => box[key]).sort((m, n) => m - n);
    return values[Math.floor(values.length / 2)];
  };
  const canvas = pages[0]?.shapes?.[0]?.canvas ?? { width: 1280, height: 720 };
  return {
    box: {
      x: Math.round((median('x') / 100) * canvas.width),
      y: Math.round((median('y') / 100) * canvas.height),
      cx: Math.round((median('w') / 100) * canvas.width),
      cy: Math.round((median('h') / 100) * canvas.height),
    },
    pages: hit.pages.size,
    pagesTotal: total,
    fontPt: hit.fontPt,
    sample: hit.sample,
    source: 'derived-from-source-partial',
  };
}

/**
 * 标题带上方是否还有地方放眉标。
 *
 * `title` 是 `resolveHeaderFurniture` 给的标题盒（px）。眉标高按 20px、与标题留 4px 间隙，
 * 也就是标题必须 ≥ 24px 起步才放得下；贴顶（27px 起）的模板放不下——此时要么把标题带
 * 拆成两行（`splitTitleBand`），要么不发槽，不能硬塞。
 */
export function sectionSlotAboveTitle(title, canvas, { heightPx = 20, gapPx = 4, minTopPx = 12 } = {}) {
  if (!title) return null;
  // 除了「塞得下」，还要求眉标上沿离画布顶 ≥12px：贴到 3px 的眉标比没有更难看。
  if (title.y - heightPx - gapPx < minTopPx) return null;
  return {
    box: {
      x: title.x,
      y: title.y - heightPx - gapPx,
      cx: Math.min(Math.max(160, title.cx), (canvas?.width ?? 1280) - title.x),
      cy: heightPx,
    },
    source: 'derived-above-title',
  };
}

/**
 * 把标题带拆成两行：眉标占带顶 20px，标题整体下移 `heightPx + gapPx`。
 * 标题带贴顶时默认使用（可用 `--no-split-title-band` 关闭）——它会改变全本标题位置。
 */
export function splitTitleBand(title, { heightPx = 20, gapPx = 6, canvas } = {}) {
  if (!title) return null;
  return {
    section: {
      box: {
        x: title.x,
        y: title.y,
        // 与 sectionSlotAboveTitle 同口径：1280 只是缺省画布，不能把 1920 画布截窄。
        cx: Math.min(Math.max(160, title.cx), (canvas?.width ?? 1280) - title.x),
        cy: heightPx,
      },
      source: 'derived-title-band-split',
    },
    title: { ...title, y: title.y + heightPx + gapPx },
  };
}

/**
 * 读源稿、按角色聚类出眉标与页脚来源。
 *
 * 只量 `resolved_role === 'content'` 的页：封面/结束/目录的顶部文字结构与内容页不同，
 * 混进来会把「目录标题」误判成眉标。
 */
export async function deriveFurnitureFromSource({ engine, sourceBytes, spec, canvas, title = null }) {
  const pages = (spec?.page_appearance?.pages ?? []).filter((page) => page.resolved_role === 'content');
  if (!pages.length) return { eyebrow: null, source: null, pages: 0 };
  const opened = await engine.openPptx(sourceBytes);
  const shapesByPage = [];
  for (const page of pages) {
    const slide = opened.deck.slides[Number(page.page) - 1];
    if (!slide) continue;
    shapesByPage.push({
      page: Number(page.page),
      shapes: normalizeSourceShapes(slide.elements, canvas),
    });
  }
  const titlePct = title
    ? {
        x: (title.x / canvas.width) * 100,
        y: (title.y / canvas.height) * 100,
        w: (title.cx / canvas.width) * 100,
        h: (title.cy / canvas.height) * 100,
      }
    : null;
  return {
    eyebrow: pickStableFurniture(shapesByPage, { band: 'top', titlePct }),
    source: pickStableFurniture(shapesByPage, { band: 'bottom' }) ?? pickPartialFooter(shapesByPage),
    pages: shapesByPage.length,
  };
}
