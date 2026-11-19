#!/usr/bin/env node
/**
 * 建包时产出 fill 契约：源稿 → fill/fill.json。
 *
 * 只读源稿，不改字节；不做页面裁剪（未用页由执行阶段按 fill-plan 删除）。
 * 输出：
 *   fill/fill.json       槽位契约
 *   fill/unused.json     被排除的页与原因
 *   fill/capacity.json   容量粗估（可重建）
 *   fill/template-fill.pptx  清洗后的版式骨架（占位符 + 灰色占位图）
 *   fill/assets/source-images/  源稿原图（装配时的首选素材，不生成新图）
 */
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { estimateCapacity } from './lib/capacity.mjs';
import { readImageSize } from './lib/image-size.mjs';
import { normalizeRelation, pageSignature } from './lib/plan.mjs';
import { readPptx, readZipEntries, readZipEntry } from './lib/pptx-read.mjs';
import { voidOfPage } from './lib/voids.mjs';
import { isPositionalNumber, normalizeTemplate, placeholderFor } from './lib/template-normalize.mjs';
import { writePreview } from './lib/preview.mjs';

const sha256 = (buf) => createHash('sha256').update(buf).digest('hex');
const readJson = (p) => JSON.parse(readFileSync(p, 'utf8'));

const areaOf = (box) => (box ? box.cx * box.cy : 0);
const overlaps = (a, b) => {
  const x = Math.max(0, Math.min(a.x + a.cx, b.x + b.cx) - Math.max(a.x, b.x));
  const y = Math.max(0, Math.min(a.y + a.cy, b.y + b.cy) - Math.max(a.y, b.y));
  return x * y;
};
const containsCenter = (container, box) => {
  const cx = box.x + box.cx / 2;
  const cy = box.y + box.cy / 2;
  return cx >= container.x && cx <= container.x + container.cx && cy >= container.y && cy <= container.y + container.cy;
};

const TOC_RE = /目录|agenda|contents|content\b/i;

/** 块的角色来自源形状类型：图片块、图表块、表格块与面板块在排版上不是一回事。 */
const BLOCK_ROLE = { picture: 'image', chart: 'chart', table: 'table', shape: 'panel' };

function loadSpec(packDir) {
  if (!packDir) return null;
  for (const name of ['template-spec.json', 'template-manifest.json']) {
    const path = join(packDir, name);
    if (existsSync(path)) {
      try {
        return readJson(path);
      } catch {
        /* 忽略不可读清单，回退几何推断 */
      }
    }
  }
  return null;
}

function layoutIndex(spec) {
  const map = new Map();
  for (const entry of spec?.layout_library ?? []) {
    const pages = entry.source_slides?.length ? entry.source_slides : [entry.source_slide];
    for (const page of pages) {
      if (!Number.isInteger(page)) continue;
      if (!map.has(page)) map.set(page, entry);
    }
  }
  return map;
}

function inferRole({ pageNo, total, textShapes, allText, hasVisual = false }) {
  if (pageNo === 1) return 'cover';
  if (pageNo === total) return 'closing';
  if (TOC_RE.test(allText) && textShapes.length >= 4) return 'toc';
  const maxPt = Math.max(0, ...textShapes.map((s) => s.fontSizePt ?? 0));
  // 章节页的判据不能只看文字形状数：带三列卡片的章节页文字很多，会被误判成 content。
  // 真正的章节页特征是“一个两位大数字 + 没有图表/图片”，大数字就是章节号。
  const bigTwoDigit = textShapes.some((s) => /^\d{2}$/.test(String(s.text ?? '').trim()) && (s.fontSizePt ?? 0) >= 60);
  if (bigTwoDigit && !hasVisual) return 'section';
  if (textShapes.length <= 2 && maxPt >= 28) return 'section';
  return 'content';
}

/** 语义槽位：目录页码和章节号不能被当成普通正文。 */
function semanticFor(shape, page) {
  const value = String(shape.text ?? '').trim();
  if (page.role === 'toc' && /^P?\s*\d{1,3}$/.test(value) && shape.box.x >= page.canvas.width * 0.8) {
    return 'tocPageRef';
  }
  if (page.role === 'section' && /^\d{2}$/.test(value) && (shape.fontSizePt ?? 0) >= 60) {
    return 'sectionNumber';
  }
  return undefined;
}

/** 把目录页同一行的 编号/标题/页码/描述 槽聚成条目，供计划阶段反算页码。 */
function buildTocEntries(slots) {
  const refs = slots
    .filter((s) => s.semantic === 'tocPageRef')
    .sort((a, b) => a.box[1] - b.box[1] || a.box[0] - b.box[0]);
  if (!refs.length) return null;
  const entries = refs.map((ref) => {
    const sameRow = slots.filter((s) => s.id !== ref.id && Math.abs(s.box[1] - ref.box[1]) <= 40);
    const title = sameRow
      .filter((s) => ['body', 'title'].includes(s.kind) && s.box[0] < ref.box[0])
      .sort((a, b) => b.box[0] - a.box[0])[0] ?? null;
    const num = sameRow
      .filter((s) => s.kind === 'body' && s.box[0] < (title?.box[0] ?? ref.box[0]))
      .sort((a, b) => a.box[0] - b.box[0])[0] ?? null;
    const desc = slots
      .filter((s) => s.id !== ref.id && s.box[0] >= (title?.box[0] ?? ref.box[0]) && Math.abs(s.box[1] - (ref.box[1] + 32)) <= 24)
      .sort((a, b) => a.box[1] - b.box[1])[0] ?? null;
    return { pageSlot: ref.id, titleSlot: title?.id ?? null, numSlot: num?.id ?? null, descSlot: desc?.id ?? null };
  });
  return { entries };
}

function classifyText(shape, page) {
  const maxPt = Math.max(0, ...page.texts.map((s) => s.fontSizePt ?? 0));
  const topZone = shape.box.y + shape.box.cy / 2 <= page.canvas.height * 0.42;
  if ((shape.fontSizePt ?? 0) >= maxPt * 0.9 && topZone && maxPt >= 18) return 'title';
  if ((shape.fontSizePt ?? 0) <= 11 && shape.box.y > page.canvas.height * 0.86) return 'page';
  if ((shape.fontSizePt ?? 0) <= 11 && shape.box.y > page.canvas.height * 0.8) return 'source';
  if ((shape.fontSizePt ?? 0) <= 11) return 'label';
  if ((shape.fontSizePt ?? 0) >= 24) return 'kpi';
  return 'body';
}

/** 固定文字的指纹：同一句文字 + 同一纵向带 = 跨页同一处家具。 */
const fixedKeyOf = (shape) => `${shape.text.trim()}@${Math.round(shape.box.y / 18)}`;

/** 跨页稳定的文字（眉标、栏目名、页码位）判为固定文字。 */
function findFixedText(pages) {
  const counts = new Map();
  for (const page of pages) {
    const seen = new Set();
    for (const shape of page.texts) {
      if (!shape.box) continue;
      const key = fixedKeyOf(shape);
      if (seen.has(key)) continue;
      seen.add(key);
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
  }
  const threshold = Math.max(3, Math.ceil(pages.length * 0.5));
  const fixed = new Set();
  for (const [key, count] of counts) if (count >= threshold) fixed.add(key);
  return fixed;
}

/**
 * @param {ReturnType<typeof readPptx>} deck
 * @param {object|null} spec
 */
export function buildContractFromDeck(deck, spec, { templateId, sourceFile, sourceSha256, canvas }) {
  const width = canvas.width;
  const height = canvas.height;
  const totalPages = deck.slides.length;
  const byLayout = layoutIndex(spec);

  const prepared = deck.slides.map((slide) => {
    const layout = byLayout.get(slide.index);
    // 只把真正的文字框当槽位：表格单元格、图表里的 a:t 也在 shape.text 里，
    // 但它们由 charts/tables 单独描述，混进 slots 会被当成可替换文字框去改 XML。
    const texts = slide.shapes.filter((s) => s.text.trim() && (s.kind === 'shape' || s.kind === 'text'));
    const allText = slide.shapes.map((s) => s.text).join('\n');
    const hasVisual = slide.shapes.some((s) => ['chart', 'table', 'picture'].includes(s.kind));
    return {
      slide,
      layout,
      texts,
      role: layout?.page_role ?? inferRole({ pageNo: slide.index, total: totalPages, textShapes: texts, allText, hasVisual }),
      relation: normalizeRelation(layout?.information_relation),
      canvas: { width, height },
    };
  });

  const usable = [];
  const unused = [];
  const seen = new Map();
  for (const page of prepared) {
    const { slide } = page;
    const visual = slide.shapes.some((s) => ['chart', 'table', 'picture'].includes(s.kind));
    if (slide.hidden) {
      unused.push({ sourcePageNo: slide.index, reason: 'hidden' });
      continue;
    }
    if (!page.texts.length && !visual) {
      unused.push({ sourcePageNo: slide.index, reason: 'no_editable_content' });
      continue;
    }
    const signature = pageSignature({ blocks: [], slots: slide.shapes.map((s) => ({ box: [s.box?.x ?? 0, s.box?.y ?? 0, s.box?.cx ?? 0, s.box?.cy ?? 0] })) });
    if (seen.has(signature)) {
      unused.push({ sourcePageNo: slide.index, reason: `duplicate_of_${seen.get(signature)}` });
      continue;
    }
    seen.set(signature, slide.index);
    usable.push(page);
  }

  const fixed = findFixedText(usable.filter((p) => p.role === 'content'));
  const canvasArea = width * height;

  const pages = usable.map((page, index) => {
    const { slide } = page;
    const slots = [];
    for (const shape of page.texts) {
      if (!shape.box) continue;
      // 版式家具（页脚 / 品牌条 / 栏目名）与跨页稳定文字不继承源稿文案：新稿要写自己的。
      // 但"清掉"不能只清不补——非槽位文字没有任何写入通道，骨架里的占位符会被终检判成
      // TEXT_PLACEHOLDER_REMAINS，且执行阶段没有任何 slot id 能把它补回来（等于死局）。
      // 所以统一登记成 label 槽：骨架里是〔标签〕，由本稿按 slot id 重写；不写就是占位符
      // 残留，照样被终检拦住。页码/序号例外（纯数字），它们由排版决定，保留原样。
      const furniture = fixed.has(fixedKeyOf(shape)) || blockLayoutFurniture(shape, page);
      if (furniture && isPositionalNumber(shape.text)) continue;
      const kind = furniture ? 'label' : classifyText(shape, page);
      const semantic = furniture ? undefined : semanticFor(shape, page);
      slots.push({
        id: `s${slots.length + 1}`,
        elementId: shape.id,
        kind,
        ...(semantic ? { semantic } : {}),
        box: [shape.box.x, shape.box.y, shape.box.cx, shape.box.cy],
        parent: null,
        required: !['page', 'source', 'label'].includes(kind) && !['tocPageRef', 'sectionNumber'].includes(semantic),
        sampleText: shape.text,
        capacity: estimateCapacity(shape.box, shape.fontSizePt ? (shape.fontSizePt * 96) / 72 : 18),
      });
    }

    const toc = page.role === 'toc' ? buildTocEntries(slots) : null;

    // 容器只认非文本形状：面积 3%–92% 的卡片/面板/图表/图片。文本盒本身不是容器，
    // 满画布背景也不是（那是铬层，不是内容块）。
    const containers = slide.shapes
      .filter((s) => ['picture', 'chart', 'table', 'shape'].includes(s.kind) && s.box && areaOf(s.box) >= canvasArea * 0.03 && areaOf(s.box) <= canvasArea * 0.92)
      .map((s) => ({ shape: s, box: { x: s.box.x, y: s.box.y, cx: s.box.cx, cy: s.box.cy }, area: areaOf(s.box) }))
      .sort((a, b) => a.area - b.area);

    const hostOf = new Map();
    for (const slot of slots) {
      const box = { x: slot.box[0], y: slot.box[1], cx: slot.box[2], cy: slot.box[3] };
      const host = containers.find((c) => containsCenter(c.box, box));
      if (host) hostOf.set(slot.id, host.shape.id);
    }

    const blockShapes = containers
      .filter((c) => [...hostOf.values()].includes(c.shape.id) || ['picture', 'chart', 'table'].includes(c.shape.kind))
      .sort((a, b) => a.box.y - b.box.y || a.box.x - b.box.x);
    let blocks = blockShapes.map((c, i) => ({
      id: `b${i + 1}`,
      role: BLOCK_ROLE[c.shape.kind] ?? 'panel',
      box: [c.box.x, c.box.y, c.box.cx, c.box.cy],
      slots: 0,
      parent: null,
      sourceElementId: c.shape.id,
    }));
    if (!blocks.length && slots.length) {
      const xs = slots.map((s) => s.box[0]);
      const ys = slots.map((s) => s.box[1]);
      const x2 = Math.max(...slots.map((s) => s.box[0] + s.box[2]));
      const y2 = Math.max(...slots.map((s) => s.box[1] + s.box[3]));
      blocks = [{ id: 'b1', role: 'panel', box: [Math.min(...xs), Math.min(...ys), x2 - Math.min(...xs), y2 - Math.min(...ys)], slots: slots.length, parent: null }];
    }
    const blockByShape = new Map(blocks.filter((b) => b.sourceElementId).map((b) => [b.sourceElementId, b.id]));
    const fallbackBlock = blocks.length === 1 && !blocks[0].sourceElementId ? blocks[0].id : null;
    for (const slot of slots) {
      const hostShape = hostOf.get(slot.id);
      slot.parent = (hostShape && blockByShape.get(hostShape)) ?? fallbackBlock;
    }
    for (const block of blocks) {
      block.slots = slots.filter((s) => s.parent === block.id).length;
      delete block.sourceElementId;
    }

    // 整页底图两种载体：p:bg 的 blipFill（readPptx 读成 kind:'background'），或满版 <p:pic>。
    // 判定只做这一次：底图不是内容槽，绝不能进 images[]——那里每一张都会被清洗成占位图、
    // 被视觉规划当成"待配新图"；而补图没有可达的原地替换路径，只能删图重加，层级跳到最上层。
    const bgShape = slide.shapes.find((s) => s.kind === 'background' && s.box);
    const fullBleed = bgShape
      ? null
      : slide.shapes.find((s) => s.kind === 'picture' && s.box && areaOf(s.box) >= canvasArea * 0.85);

    const images = slide.shapes
      .filter((s) => s.kind === 'picture' && s.box && s !== fullBleed)
      .map((s) => ({
        elementId: s.id,
        kind: 'illustration',
        box: [s.box.x, s.box.y, s.box.cx, s.box.cy],
        fillFromShape: Boolean(s.fillFromShape),
        // 替代执行方式：shape 可原位改填充+加字，pic 只能删元素重画。
        carrier: s.carrier ?? (s.fillFromShape ? 'shape' : 'pic'),
        reuse: 'optional',
      }));

    // 图片平台常把“渐变遮罩/图注”画成独立 shape/text，不在 images[] 里。
    // 替代成内容框时它们会留在原地露出来，所以把图片框内、属于图片的附件登记下来一起删。
    for (const image of images) {
      const [x, y, cx, cy] = image.box;
      const area = cx * cy;
      const inside = (box) => box.x >= x - 1 && box.y >= y - 1 && box.x + box.cx <= x + cx + 1 && box.y + box.cy <= y + cy + 1;
      const attachments = (slide.allShapes ?? slide.shapes)
        .filter((s) => s.id !== image.elementId && s.box && inside(s.box))
        .filter((s) => {
          if (!s.text.trim()) return s.kind === 'shape' && areaOf(s.box) <= area * 0.45;
          const slot = slots.find((sl) => sl.elementId === s.id);
          return Boolean(slot && ['source', 'page'].includes(slot.kind));
        })
        .map((s) => s.id);
      if (attachments.length) image.attachments = attachments;
    }

    // 底图单独登记：它不进 images[]（那不是可替换的内容槽），但必须让下游知道"这页本来有底图"，
    // 否则清洗掉之后再没有一步能补回来。elementId 是 'bg' 还是 'e_N' 就是载体区别。
    const bgBox = (b) => [b.x, b.y, b.cx, b.cy];
    const background = bgShape
      ? { elementId: 'bg', box: bgBox(bgShape.box), reuse: 'keep', sourceAvailable: false }
      : fullBleed
        ? { elementId: fullBleed.id, box: bgBox(fullBleed.box), reuse: 'keep', sourceAvailable: false }
        : null;

    const charts = slide.shapes
      .filter((s) => s.kind === 'chart' && s.box)
      .map((s) => ({ elementId: s.id, chartType: s.chartType ?? 'unknown', box: [s.box.x, s.box.y, s.box.cx, s.box.cy] }));

    const tables = slide.shapes
      .filter((s) => s.kind === 'table' && s.box)
      .map((s) => ({ elementId: s.id, rows: s.table?.rows ?? 0, cols: s.table?.cols ?? 0, merged: [], box: [s.box.x, s.box.y, s.box.cx, s.box.cy] }));

    const voids = [voidOfPage({ slots, blocks, charts, tables, images }, { width, height })].filter(Boolean);
    return {
      index,
      sourcePageNo: slide.index,
      role: page.role,
      relation: page.relation ?? (page.role !== 'content' ? page.role : charts.length ? 'chart' : 'text'),
      chartType: charts[0]?.chartType ?? 'none',
      blocks,
      slots,
      images,
      ...(toc ? { toc } : {}),
      // 模板页自己的大块空白：复用版式时会原样继承，选页阶段必须看得见。
      ...(voids.length ? { voids } : {}),
      ...(background ? { background } : {}),
      charts,
      tables,
    };
  });

  const kept = [];
  for (const page of pages) {
    // 正文页必须有"必填槽"才算可写：版式家具登记成 label 槽之后，只剩页脚/来源的页 slots
    // 不再为空，可它在成稿里就是一张空页——按必填槽判，才不会把空页带进页数。
    if (page.role === 'content' && !page.slots.some((slot) => slot.required)) {
      unused.push({ sourcePageNo: page.sourcePageNo, reason: 'no_editable_slots' });
      continue;
    }
    kept.push(page);
  }
  kept.forEach((page, index) => {
    page.index = index;
  });
  const contentPages = kept.filter((p) => p.role === 'content').length;
  return {
    schemaVersion: 1,
    templateId,
    source: { file: sourceFile, sha256: sourceSha256, pageCount: totalPages, canvas: { width, height, unit: 'px' } },
    reuse: { maxPerPage: 2, adjacentMustDiffer: true, contentPageCap: Math.min(14, contentPages * 2) },
    pages: kept,
    unused,
  };
}

/** 页眉页脚带：贴近画布上下边缘、跨页出现的短文字，按家具处理。 */
function blockLayoutFurniture(shape, page) {
  const top = shape.box.y + shape.box.cy <= page.canvas.height * 0.09;
  const bottom = shape.box.y >= page.canvas.height * 0.93;
  return (top || bottom) && shape.text.trim().length <= 24;
}

const SOURCE_IMAGE_LIMIT = 40;
// 底图单独计量：一页最多一张，且它是版式的一部分（不导出就只能交付纯色底），
// 不能跟内容图抢同一个 40 张预算——那会让最后一页（尾页）的底图正好撞上限。
const SOURCE_BACKGROUND_LIMIT = 24;
const SOURCE_IMAGE_MAX_BYTES = 12 * 1024 * 1024;
const SOURCE_IMAGE_EXT = new Set(['png', 'jpg', 'jpeg', 'webp', 'gif']);

/**
 * 把源稿里"被占位图替换掉"的原图导出成候选素材。
 *
 * 取图优先级是「用户显式目录 → 源稿原图 → 外网检索 → 图表/内容框替代」，
 * 源稿原图必须留在 fill/ 里，否则装配时只能去检索或落替代。
 */
export function exportSourceImages({ sourceBytes, deck, contract, outDir }) {
  const entries = readZipEntries(sourceBytes);
  const slideByIndex = new Map(deck.slides.map((slide) => [slide.index, slide]));
  const dir = join(outDir, 'assets', 'source-images');
  let exported = 0;
  let exportedBackgrounds = 0;
  let skipped = 0;

  /** 导出一张图；nameHint 为空时用 elementId 命名。返回是否落地成功。 */
  const exportOne = (slide, page, image, { nameHint, limit = SOURCE_IMAGE_LIMIT, used = exported - exportedBackgrounds } = {}) => {
    if (!slide) return false;
    const part = slide.imageParts?.[image.elementId];
    if (!part) {
      image.sourceAvailable = false;
      return false;
    }
    const ext = part.split('.').pop().toLowerCase();
    if (!SOURCE_IMAGE_EXT.has(ext)) {
      image.sourceAvailable = false;
      image.sourceSkipped = 'unsupported_format';
      skipped += 1;
      return false;
    }
    if (used >= limit) {
      image.sourceAvailable = false;
      image.sourceSkipped = 'budget';
      skipped += 1;
      return false;
    }
    const entry = entries.get(part);
    if (!entry) {
      image.sourceAvailable = false;
      skipped += 1;
      return false;
    }
    const data = readZipEntry(sourceBytes, entry);
    if (!data || data.length > SOURCE_IMAGE_MAX_BYTES) {
      image.sourceAvailable = false;
      image.sourceSkipped = 'too_large';
      skipped += 1;
      return false;
    }
    mkdirSync(dir, { recursive: true });
    // 文件名带"契约页序 + elementId"：装配时能直接从文件名看出它原本属于哪页哪个槽。
    const name = `p${page.index + 1}-${nameHint ?? image.elementId}.${ext}`;
    writeFileSync(join(dir, name), data);
    // 哈希留档：终检用它判断成稿的底图是"原样继承"还是"真的换过"，这是唯一能确定性
    // 区分"复核过"与"根本没人看"的信号（颜色/尺寸都会撞车，字节不会）。
    image.sourceSha256 = sha256(data);
    const size = readImageSize(join(dir, name));
    image.sourceFile = `assets/source-images/${name}`;
    image.sourceProvider = 'source-deck';
    image.sourceAvailable = true;
    if (size.width && size.height) {
      image.sourceSize = { width: size.width, height: size.height };
      image.sourceAspect = Number((size.width / size.height).toFixed(3));
    }
    exported += 1;
    return true;
  };

  // 先导底图：它有独立预算，且是"这页有没有底图"的唯一证据。
  for (const page of contract.pages ?? []) {
    if (!page.background) continue;
    const slide = slideByIndex.get(page.sourcePageNo);
    if (!slide) continue;
    if (exportOne(slide, page, page.background, { nameHint: 'bg', limit: SOURCE_BACKGROUND_LIMIT, used: exportedBackgrounds })) {
      exportedBackgrounds += 1;
    }
  }

  for (const page of contract.pages ?? []) {
    const slide = slideByIndex.get(page.sourcePageNo);
    if (!slide) continue;
    for (const image of page.images ?? []) exportOne(slide, page, image);
  }
  return { dir: 'assets/source-images', exported, backgrounds: exportedBackgrounds, skipped, limit: SOURCE_IMAGE_LIMIT };
}

function main() {
  const { values } = parseArgs({
    options: {
      pack: { type: 'string' },
      source: { type: 'string' },
      out: { type: 'string' },
      id: { type: 'string' },
      canvas: { type: 'string' },
      force: { type: 'boolean' },
      'no-normalize': { type: 'boolean' },
      'flatten-backgrounds': { type: 'boolean' },
      'keep-backgrounds': { type: 'boolean' },
      help: { type: 'boolean' },
    },
  });
  if (values.help || !values.source) {
    console.log('用法: build-fill-contract.mjs --source <源.pptx> [--pack <模板包目录>] [--out <fill目录>] [--id <模板id>] [--canvas 1280x720] [--force] [--no-normalize] [--flatten-backgrounds | --keep-backgrounds]');
    process.exit(values.help ? 0 : 2);
  }
  const sourcePath = resolve(values.source);
  if (!existsSync(sourcePath)) throw new Error(`源稿不存在：${sourcePath}`);
  const packDir = values.pack ? resolve(values.pack) : null;
  // 底图归属：fill-direct 是"这份稿的版式延续"，底图随骨架保留；
  // 模板包是要被反复复用的风格骨架，源稿的封面/尾页照片属于内容，默认抹平（--keep-backgrounds 可改）。
  const keepBackgrounds = values['keep-backgrounds'] === true
    ? true
    : values['flatten-backgrounds'] === true
      ? false
      : packDir === null;
  const outDir = values.out ? resolve(values.out) : join(packDir ?? dirname(sourcePath), 'fill');
  const contractPath = join(outDir, 'fill.json');
  if (existsSync(contractPath) && !values.force) {
    console.error(`已存在契约：${contractPath}（用 --force 覆盖）`);
    process.exitCode = 3;
    return;
  }
  const [w, h] = (values.canvas ?? '1280x720').split('x').map(Number);
  const canvas = { width: Number.isFinite(w) ? w : 1280, height: Number.isFinite(h) ? h : 720 };
  const spec = loadSpec(packDir);
  const deck = readPptx(sourcePath, canvas);
  const bytes = readFileSync(sourcePath);
  const templateId = values.id ?? spec?.style_name ?? basename(packDir ?? dirname(sourcePath));
  const contract = buildContractFromDeck(deck, spec, {
    templateId,
    sourceFile: basename(sourcePath),
    sourceSha256: sha256(bytes),
    canvas,
  });

  mkdirSync(outDir, { recursive: true });

  // 清洗成版式骨架：文本占位、图片占位、删未用页；底图默认保留（模板包默认抹平）。
  // 消费侧只复制这份，源稿本身不再进入生成链路。
  if (values['no-normalize'] !== true) {
    const normalizedPath = join(outDir, 'template-fill.pptx');
    const normalized = normalizeTemplate({ sourcePath, outPath: normalizedPath, contract, keepBackgrounds });
    contract.source = { file: 'template-fill.pptx', sha256: normalized.sha256, pageCount: normalized.pageCount, canvas: { width: canvas.width, height: canvas.height, unit: 'px' } };
    contract.normalized = { removedPages: normalized.removedPages, removedMedia: normalized.removedMedia, clearedText: normalized.clearedText, keepBackgrounds };
    // 缩略图跟着骨架走：源稿封面往往就是源主题照片，直接当预览会误导选模板的人。
    const previewPath = values.pack ? join(values.pack, 'slides', 'slide-001.png') : null;
    if (previewPath && existsSync(join(values.pack, 'slides'))) {
      const preview = writePreview(normalizedPath, previewPath, { width: canvas.width, height: canvas.height });
      contract.normalized.preview = preview;
    }
    for (const page of contract.pages) {
      for (const slot of page.slots) {
        // sourceText 保留源稿原文：终检的密度基线与「源稿文案残留」判定都要用它，
        // sampleText 从此只表示骨架里的占位符本身。
        if (slot.sourceText === undefined) slot.sourceText = slot.sampleText;
        slot.sampleText = placeholderFor(slot.kind);
        slot.placeholder = true;
      }
      for (const chart of page.charts ?? []) {
        // 清洗时已把图表数据清空，契约里显式标记，避免成稿沿用模板示例数字。
        chart.dataPlaceholder = true;
        chart.reuse = 'redraw';
      }
      for (const image of page.images) {
        // 小图标/装饰图在清洗时保留原样；只有内容级图片被换成占位块。
        if (image.placeholder === false) {
          image.kind = 'icon';
          image.reuse = 'removed';
          continue;
        }
        image.kind = 'placeholder';
        image.reuse = 'replace';
        image.placeholder = true;
      }
      // 底图被抹平的页必须显式记账：编排侧要么用 setBackground 落回一张图，要么在摘要里披露。
      if (page.background && !keepBackgrounds) page.background.flattened = true;
    }
  }

  contract.sourceAssets = exportSourceImages({ sourceBytes: bytes, deck, contract, outDir });

  writeFileSync(contractPath, `${JSON.stringify(contract, null, 2)}\n`);
  writeFileSync(join(outDir, 'unused.json'), `${JSON.stringify({ schemaVersion: 1, unused: contract.unused }, null, 2)}\n`);
  const capacity = { schemaVersion: 1, basis: 'estimated', pages: contract.pages.map((p) => ({ index: p.index, slots: Object.fromEntries(p.slots.map((s) => [s.id, s.capacity])) })) };
  writeFileSync(join(outDir, 'capacity.json'), `${JSON.stringify(capacity, null, 2)}\n`);

  console.log(JSON.stringify({
    contract: contractPath,
    templateId,
    pages: contract.pages.length,
    unused: contract.unused.length,
    slots: contract.pages.reduce((n, p) => n + p.slots.length, 0),
    sourceImages: contract.sourceAssets.exported,
    sourceBackgrounds: contract.sourceAssets.backgrounds,
    sourceImagesSkipped: contract.sourceAssets.skipped,
    backgroundsKept: contract.normalized?.keepBackgrounds ?? null,
    // 拿不到 box、无法登记成槽位而被清空的文字：正常应为 0，非 0 说明源稿有形状位置继承自版式。
    clearedText: contract.normalized?.clearedText ?? null,
    contentPageCap: contract.reuse.contentPageCap,
  }, null, 2));
  console.error(`FILL_CONTRACT: ${contractPath}`);
}

if (process.argv[1] && process.argv[1].endsWith('build-fill-contract.mjs')) {
  try {
    main();
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
