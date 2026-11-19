#!/usr/bin/env node
/**
 * L3 终检：交付稿 vs 计划 vs 契约。
 *
 *   check-deck-fill.mjs --deck <交付.pptx> --contract <fill.json> --plan <fill-plan.json>
 *
 * 检查：残留文本、构图指纹、内容密度、内容是否越出画布、图表与表格数据一致、
 *       底图是否落回/是否复核过。compose 页同样参与越界检查（编外页也最容易溢出）。
 * 退出码：0 通过 / 1 阻断 / 3 仅告警 / 2 配置错误。
 */
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { pageSignature } from './fill/lib/plan.mjs';
import { readPptx, readZipEntries, readZipEntry, slideEmuPerPx } from './fill/lib/pptx-read.mjs';
import { planPageOverflow } from './fill/lib/template-normalize.mjs';
import { voidOfShapes } from './fill/lib/voids.mjs';

const readJson = (p) => JSON.parse(readFileSync(p, 'utf8'));
const norm = (s) =>
  String(s ?? '')
    .replace(/\s+/g, ' ')
    .trim();
const sha256 = (buf) => createHash('sha256').update(buf).digest('hex');

// 骨架占位符的封闭集合：只认这些 token，避免把用户正文里的〔〕误判成残留。
const PLACEHOLDER_TOKENS = [
  '标题',
  '副标题',
  '正文',
  '数字',
  '要点',
  '标签',
  '来源',
  '页码',
  '内容',
  '文字',
  '单元格',
  '图表标题',
  '类别',
];
const PLACEHOLDER_PATTERN = `〔(?:${PLACEHOLDER_TOKENS.join('|')})〕`;
const PLACEHOLDER_RE = new RegExp(PLACEHOLDER_PATTERN, 'g');
// 注意：带 g 的正则 test() 会推进 lastIndex，判断"是否占位"必须用无 g 的副本。
const PLACEHOLDER_TEST = new RegExp(PLACEHOLDER_PATTERN);
const isPlaceholder = (text) => PLACEHOLDER_TEST.test(String(text ?? ''));

// 模板里能原样保留的原生图表类型。`addChart` 只能生成 INSERTABLE_CHART_TYPES 里的那些：
// bubble 只能靠模板页本身就是原生图表来承载，规划里声明了它、交付稿却只有图片时，
// 不能叫模型去 addChart（那会静默落成柱状图），提示要另说。
// sankey / sunburst 没有原生类型，允许 compose 形状或显式登记例外，不在强制集合里。
export const NATIVE_CHART_TYPES = new Set([
  'bar',
  'line',
  'area',
  'pie',
  'doughnut',
  'scatter',
  'radar',
  'bubble',
  'comboBarLine',
  'pie3D',
  'bar3D',
]);

/** `addChart` 真正能生成的类型（与 pptx-engine 的 `NEW_CHART_KINDS` 对齐；技能侧不能 import，靠注释守）。 */
const INSERTABLE_CHART_TYPES = new Set([
  'bar',
  'line',
  'area',
  'pie',
  'doughnut',
  'scatter',
  'radar',
  'comboBarLine',
  'pie3D',
  'bar3D',
]);

/**
 * 交付稿里"声明了图表、却只交了图片"的判定。
 * 这是这次"圆环是一张残缺 PNG、图内文字重叠"的根治点：声明了可原生渲染的图表类型，
 * 就必须在 slide XML 里看到 c:chart，而不是一张烘死文字的栅格图。
 */
export function chartAsPictureFinding(planned, slide) {
  const chartType = planned?.chartType;
  if (!chartType || !NATIVE_CHART_TYPES.has(chartType)) return null;
  if ((slide?.shapes ?? []).some((shape) => shape.kind === 'chart')) return null;
  const insertable = INSERTABLE_CHART_TYPES.has(chartType);
  return {
    code: 'CHART_AS_PICTURE',
    outlinePage: planned.outlinePage,
    chartType,
    hint: insertable
      ? '该页声明了可原生渲染的图表类型，但交付稿里只有图片：deleteElement + addChart 原位替换'
      : `该页声明了 ${chartType} 图表，但交付稿里只有图片：addChart 不支持 ${chartType}，只能保留模板里原有的原生图表页；模板这一区本来就是图片时改用 compose_slide 画形状，并在交付摘要登记例外`,
  };
}

/**
 * 图片槽是否"既没有图、也没有替代"。
 *
 * 替代会删掉占位图，PLACEHOLDER_REMAINS 从此查不到"这槽被删了却没放东西"：
 * 判据是槽位 box 上有 ≥60% 面积被真实图片/图表/带字形状覆盖。
 */
export function imageSlotUnresolved(template, slide) {
  const shapes = slide?.shapes ?? [];
  return (template?.images ?? [])
    .filter((image) => image.placeholder !== false)
    .filter((image) => {
      const slot = { x: image.box[0], y: image.box[1], cx: image.box[2], cy: image.box[3] };
      const slotArea = Math.max(1, slot.cx * slot.cy);
      return !shapes.some((shape) => {
        if (!shape.box) return false;
        const w = Math.min(shape.box.x + shape.box.cx, slot.x + slot.cx) - Math.max(shape.box.x, slot.x);
        const h = Math.min(shape.box.y + shape.box.cy, slot.y + slot.cy) - Math.max(shape.box.y, slot.y);
        if (w <= 0 || h <= 0) return false;
        const overlap = (w * h) / slotArea;
        const text = String(shape.text ?? '').trim();
        if (overlap < 0.6) {
          // text-only 替代：不加卡片的文字版式只占槽顶部，不能按“覆盖 60%”判空；
          // 用“顶部 + 足量文本 + 至少 8% 重叠”区分正文替代与底部图注。
          const topAligned = shape.box.y <= slot.y + slot.cy * 0.35;
          return Boolean(text) && topAligned && text.length >= 12 && overlap >= 0.08;
        }
        if (shape.kind === 'chart' || shape.kind === 'picture') return true;
        return text.length > 0;
      });
    })
    .map((image) => image.elementId);
}

const DARK_BACKGROUND_LUMINANCE = 0.35;

/** WCAG relative luminance of #RRGGBB, same cut-off as chart-text-color.ts's dark-slide test. */
function srgbLuminance(hex) {
  const linear = [0, 2, 4].map((start) => {
    const c = Number.parseInt(hex.slice(start, start + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
}

/**
 * 深底页上的"无显式色文字"。
 *
 * 表格单元格没有 `<a:solidFill>` 的 run 会回落到主题文字色（通常是深色），落在近黑底上就是
 * 不可读。2026-11 两份交付稿都栽在这里：20 个单元格只剩 `<a:rPr/>`，文字 1.13:1 兑在底色里，
 * 而当时所有门禁（图表/表格计数、文字相似度、越界）全都放行。
 *
 * 带 `tableStyleId` 的表格跳过：那种表格的字色可能来自表样式而非 run 本身，判不准就不判。
 */
export function darkSlideBareTextFinding(slideXml, outlinePage) {
  const background = /<p:bg>[\s\S]*?<a:srgbClr val="([0-9A-Fa-f]{6})"/.exec(slideXml)?.[1];
  if (!background || srgbLuminance(background) >= DARK_BACKGROUND_LUMINANCE) return null;
  const bare = [];
  for (const table of slideXml.matchAll(/<a:tbl>[\s\S]*?<\/a:tbl>/g)) {
    if (/<a:tableStyleId>/.test(table[0])) continue;
    for (const cell of table[0].matchAll(/<a:tc>[\s\S]*?<\/a:tc>/g)) {
      for (const paragraph of cell[0].matchAll(/<a:p>[\s\S]*?<\/a:p>/g)) {
        // 段落级字色同样可读：<a:pPr><a:defRPr><a:solidFill> 与 <a:endParaRPr><a:solidFill>
        // 都是给整段文字上色。只认 run 级会把这种正常稿判成"无显式色"，再用一条硬门禁拦下来。
        const paragraphXml = paragraph[0];
        const pPr = /<a:pPr\b[\s\S]*?<\/a:pPr>/.exec(paragraphXml)?.[0] ?? '';
        const endPara =
          /<a:endParaRPr\b[^>]*\/>|<a:endParaRPr\b[^>]*>[\s\S]*?<\/a:endParaRPr>/.exec(paragraphXml)?.[0] ?? '';
        const paragraphColored = /<a:defRPr\b[\s\S]*?<a:solidFill>/.test(pPr) || /<a:solidFill>/.test(endPara);
        for (const run of paragraphXml.matchAll(/<a:r>[\s\S]*?<\/a:r>/g)) {
          if (paragraphColored || /<a:solidFill>/.test(run[0])) continue;
          const text = (/<a:t>([\s\S]*?)<\/a:t>/.exec(run[0])?.[1] ?? '').trim();
          if (text) bare.push(text.slice(0, 24));
        }
      }
    }
  }
  if (!bare.length) return null;
  return {
    code: 'TEXT_ON_DARK_NO_FILL',
    outlinePage,
    cells: bare.length,
    samples: bare.slice(0, 3),
    hint: '深底页的表格单元格没有显式字色，会回落到主题深色而不可读；用 setTableCell 带 srcPara/srcRun 重写，或给 run 补 color',
  };
}

function jaccard(a, b) {
  const A = new Set(
    String(a ?? '')
      .split('|')
      .filter(Boolean),
  );
  const B = new Set(
    String(b ?? '')
      .split('|')
      .filter(Boolean),
  );
  if (!A.size || !B.size) return 0;
  let inter = 0;
  for (const x of A) if (B.has(x)) inter += 1;
  return inter / (A.size + B.size - inter);
}

function slideSignature(slide) {
  return slide.shapes
    .filter((s) => s.box && !(s.box.cx >= 1200 && s.box.cy >= 680))
    .map(
      (s) =>
        `${Math.round(s.box.x / 8) * 8},${Math.round(s.box.y / 8) * 8},${Math.round(s.box.cx / 8) * 8},${Math.round(s.box.cy / 8) * 8}`,
    )
    .sort()
    .join('|');
}

// 老契约没有 elementId：按槽位盒回找交付稿里的形状，仍然做"槽内是否原句"判定。
function shapeAtBox(slide, box) {
  if (!Array.isArray(box) || box.length !== 4) return undefined;
  const key = box.map((value) => Math.round(value / 8)).join(',');
  return slide.shapes.find(
    (shape) =>
      shape.box &&
      [shape.box.x, shape.box.y, shape.box.cx, shape.box.cy].map((value) => Math.round(value / 8)).join(',') === key,
  );
}

/**
 * 底图在交付稿里的媒体 part。
 *
 * 两种载体：`p:bg` 的 `bg`、满版 `<p:pic>` 的 `e_N`——一律按契约 `elementId` 取。写死
 * `'bg'` 会让满版照片底图永远取不到 part，`partHash(undefined)` 恒为 null，
 * `BACKGROUND_INHERITED` 从此静默失效。
 */
export function backgroundPartOf(slide, background) {
  return slide?.imageParts?.[background?.elementId ?? 'bg'] ?? null;
}

function main() {
  const { values } = parseArgs({
    options: {
      deck: { type: 'string' },
      contract: { type: 'string' },
      plan: { type: 'string' },
      help: { type: 'boolean' },
    },
  });
  if (values.help || !values.deck || !values.contract || !values.plan) {
    console.log('用法: check-deck-fill.mjs --deck <交付.pptx> --contract <fill.json> --plan <fill-plan.json>');
    process.exit(values.help ? 0 : 2);
  }
  const contract = readJson(resolve(values.contract));
  const plan = readJson(resolve(values.plan));
  const deckPath = resolve(values.deck);
  const deck = readPptx(deckPath);
  const contractPages = new Map(contract.pages.map((p) => [p.index, p]));
  // 整包读一次：占位图扫描与底图哈希都要用同一份 zip 视图。
  const deckBuf = readFileSync(deckPath);
  const deckEntries = readZipEntries(deckBuf);
  const presentationEntry = deckEntries.get('ppt/presentation.xml');
  const presentationXml = presentationEntry ? readZipEntry(deckBuf, presentationEntry).toString('utf8') : '';
  const partHash = (part) => {
    const entry = part ? deckEntries.get(part) : undefined;
    return entry ? sha256(readZipEntry(deckBuf, entry)) : null;
  };

  const hard = [];
  const soft = [];
  const pages = plan.pages ?? [];
  if (deck.slides.length !== pages.length) {
    soft.push({ code: 'PAGE_COUNT_DIFFERS', deck: deck.slides.length, plan: pages.length });
  }

  pages.forEach((planned, i) => {
    const slide = deck.slides[i];
    if (!slide) {
      hard.push({ code: 'PAGE_MISSING', outlinePage: planned.outlinePage });
      return;
    }
    const template = planned.templateIndex === null ? null : contractPages.get(planned.templateIndex);

    // 交付稿里仍有"内容被页边切掉"：说明该页的越界既没被骨架自愈（整簇上移），也没走
    // compose 重排，或者成稿自己写超了。放在 compose 判断之前：新构页同样会把内容画出画布，
    // 而它们恰恰是最该查的一类。
    // 内容口径与骨架自愈共用 planPageOverflow（含承载文字的无文字容器）；整页底图出血是
    // 设计，按契约 page.background.elementId 豁免。
    const canvasPx = contract.source?.canvas ?? { width: 1280, height: 720 };
    const slideEntry = deckEntries.get(slide.part);
    const slideXml = slideEntry ? readZipEntry(deckBuf, slideEntry).toString('utf8') : '';
    const overflow = slideXml
      ? planPageOverflow(slideXml, canvasPx, {
          backgroundIds: template?.background?.elementId ? [template.background.elementId] : [],
          emuPerPx: slideEmuPerPx(presentationXml, canvasPx.width),
        })
      : null;
    if (overflow) {
      const finding = {
        code: 'CONTENT_OFF_CANVAS',
        outlinePage: planned.outlinePage,
        maxPx: overflow.maxPx,
        shapes: overflow.elements.slice(0, 5).map((e) => e.name),
      };
      if (overflow.maxPx > 19) hard.push(finding);
      else soft.push(finding);
    }

    // 深底页 + 无显式字色 = 文字撞底：这是"整格重写把格式清空"唯一能机械兜住的信号。
    const bareText = slideXml ? darkSlideBareTextFinding(slideXml, planned.outlinePage) : null;
    if (bareText) hard.push(bareText);

    // 声明了原生可渲染的图表类型，就必须真的交 c:chart。放在 compose 判断之前：
    // 新构页同样可能把图表画成图片，而它恰恰是最容易绕过模板契约的一类。
    const chartAsPicture = chartAsPictureFinding(planned, slide);
    if (chartAsPicture) hard.push(chartAsPicture);

    // 模板页自带的大块空白会被原样继承：交付稿上这块还是空的，就是"照抄留白"。
    // 内容页 >=18% 画布阻断（逼补内容或换页），10–18% 只告警；封面/章节/尾页不查。
    const voidRole = planned.role ?? template?.role;
    const contentShapes = (slide.shapes ?? []).filter((s) => s.kind !== 'background').length;
    // 只有 1–4 个形状的页是"稀疏页"（标题+一句正文）：大片空白是版式本意，
    // 由 DENSITY_LOW 管，不能算"模板空洞"。
    if (voidRole === 'content' && contentShapes >= 5) {
      const voidInfo = voidOfShapes(slide.shapes, { width: canvasPx.width, height: canvasPx.height });
      if (voidInfo) {
        const finding = {
          code: 'CONTENT_VOID',
          outlinePage: planned.outlinePage,
          pct: voidInfo.pct,
          box: voidInfo.box,
          hint: '这一块在交付稿里仍是空白：用 apply_ops 在 box 内补图表/卡片，或换一个没有空洞的模板页',
        };
        if (voidInfo.pct >= 0.18 && voidInfo.box[2] >= 240 && voidInfo.box[3] >= 120) hard.push(finding);
        else if (voidInfo.pct >= 0.1) soft.push(finding);
      }
    }

    if (!template) return;

    const deckText = norm(slide.shapes.map((s) => s.text).join(' '));
    const shapeById = new Map(slide.shapes.map((s) => [s.id, s]));
    const plannedTexts = Object.values(planned.texts ?? {}).map(norm);
    for (const slot of template.slots ?? []) {
      const placeholder = norm(slot.sampleText);
      const source = norm(slot.sourceText);
      const plannedText = norm(planned.texts?.[slot.id]);
      // 骨架契约里 sampleText 已被换成占位符，源稿原文在 sourceText；老契约（没有
      // sourceText、sampleText 即原文）两者只能取后者。占位符本身是否残留由下面的
      // 全篇扫描统一判定（表格单元格/图表标题不在 slots 里），这里只管源稿原文。
      const skeleton = slot.placeholder === true || isPlaceholder(placeholder);
      const baseline = skeleton ? source : placeholder;
      if (baseline.length < 6) continue;
      if (plannedText === baseline) continue;
      // 残留只认“该槽自己的形状里还是源稿原句”，不按整页子串判：新文案在源句上
      // 加前后缀、或整页引用原句时，页面上的原句是计划声明的，不是残留。
      // 老契约没有 elementId 时按槽位盒回找形状；两者都定位不到才退回整页子串，
      // 并豁免计划里已声明的原句。
      const slotShape = slot.elementId ? shapeById.get(slot.elementId) : shapeAtBox(slide, slot.box);
      const currentText = slotShape ? norm(slotShape.text) : null;
      const residue =
        currentText === null
          ? deckText.includes(baseline) && !plannedTexts.some((text) => text.includes(baseline))
          : currentText === baseline;
      if (residue) {
        hard.push({
          code: 'RESIDUE',
          outlinePage: planned.outlinePage,
          slot: slot.id,
          sampleText: baseline.slice(0, 32),
        });
      }
    }

    const expected = pageSignature({
      blocks: (template.blocks ?? []).map((b) => ({ box: b.box })),
      slots: (template.slots ?? []).map((s) => ({ box: s.box })),
    });
    const actual = slideSignature(slide);
    const similarity = jaccard(expected, actual);
    if (similarity < 0.9)
      soft.push({
        code: 'FIDELITY_LOW',
        outlinePage: planned.outlinePage,
        similarity: Math.round(similarity * 100) / 100,
      });

    // 密度基线必须取源稿原文：sampleText 在骨架契约里已是 4 字占位符，用它当基线
    // 会让「低于模板 70%」永远成立不了。
    const templateChars = (template.slots ?? []).reduce((n, s) => n + norm(s.sourceText ?? s.sampleText).length, 0);
    const deckChars = slide.shapes.reduce((n, s) => n + norm(s.text).length, 0);
    if (templateChars > 0 && deckChars < templateChars * 0.7) {
      soft.push({ code: 'DENSITY_LOW', outlinePage: planned.outlinePage, deckChars, templateChars });
    }

    // 交付稿里仍有"内容被页边切掉"：说明该页的越界既没被骨架自愈（整簇上移），也没走 compose 重排。
    // 直接读 slide XML 判，不能只用 readPptx 的形状清单——那里剪掉了无文字的卡片/色块带，
    // 而"底卡被切"恰恰是最常见的一种切边。装饰出血（无文字且不成组）仍不算。
    // 这段已上移到 compose 判断之前，见上方 CONTENT_OFF_CANVAS。

    const deckCharts = slide.shapes.filter((s) => s.kind === 'chart');
    const expectedCharts = template.charts ?? [];
    if (deckCharts.length !== expectedCharts.length) {
      hard.push({
        code: 'CHART_COUNT_MISMATCH',
        outlinePage: planned.outlinePage,
        deck: deckCharts.length,
        expected: expectedCharts.length,
      });
    } else {
      for (const [k, chart] of expectedCharts.entries()) {
        const actualType = deckCharts[k]?.chartType;
        if (actualType && chart.chartType && actualType !== chart.chartType) {
          hard.push({
            code: 'CHART_TYPE_CHANGED',
            outlinePage: planned.outlinePage,
            expected: chart.chartType,
            deck: actualType,
          });
        }
      }
    }

    const expectedTables = template.tables ?? [];
    const deckTables = slide.shapes.filter((s) => s.kind === 'table');
    if (deckTables.length !== expectedTables.length) {
      hard.push({
        code: 'TABLE_COUNT_MISMATCH',
        outlinePage: planned.outlinePage,
        deck: deckTables.length,
        expected: expectedTables.length,
      });
    }

    // 图片槽必须有交代：真实图片、图表或带字的内容框。替代会删掉占位图，
    // PLACEHOLDER_REMAINS 从此查不到"这槽被删了却没放东西"——这条是替代方案的网底。
    const unresolved = imageSlotUnresolved(template, slide);
    if (unresolved.length) {
      hard.push({
        code: 'IMAGE_SLOT_UNRESOLVED',
        outlinePage: planned.outlinePage,
        slots: unresolved,
        hint: '图片槽既没有图，也没有图表/带字内容框覆盖：按 nativePlan 补写回，或改用替代',
      });
    }

    // 底图缺失按"风格层可忽略"处理：不再要求 setBackground 落图，也不告警。
    // 底图还在的情况仍要复核——那是错图风险，不是缺图。

    // 底图原样继承：字节与源稿一致 = 这一页的底图根本没人看过。参考稿封面常常是源主题照片
    // （实测有把乘用跑车放进商用车报告封面的），所以"沿用"必须是一次显式决策，不能是默认滑过去。
    if (template.background && template.background.flattened !== true && template.background.sourceSha256) {
      if (partHash(backgroundPartOf(slide, template.background)) === template.background.sourceSha256) {
        soft.push({
          code: 'BACKGROUND_INHERITED',
          outlinePage: planned.outlinePage,
          hint: '底图与参考稿字节一致（未做主题复核）：先 visual_question_answering 核一次，结论写进交付摘要；与本页主题不符就换图或改用 setBackground 渐变底',
        });
      }
    }
  });

  // 文本占位没写完：表格单元格、图表标题都不在 slots 里，必须全篇扫一遍。〔文字〕是
  // 旧骨架的遗留 token（当时非槽位文字会被抹成它），留着是为了让旧模板包照样被拦住。
  {
    const leftover = [];
    deck.slides.forEach((slide, i) => {
      const text = slide.shapes.map((s) => s.text).join(' ');
      const hits = [...new Set(text.match(PLACEHOLDER_RE) ?? [])];
      if (hits.length) leftover.push({ page: i + 1, tokens: hits });
    });
    if (leftover.length) {
      hard.push({ code: 'TEXT_PLACEHOLDER_REMAINS', slides: leftover.map((l) => l.page), detail: leftover });
    }
  }

  // 图片占位没写回：图生成了却漏掉装配时，交付稿会整页灰块。
  const placeholders = [];
  for (const [name, entry] of deckEntries) {
    const hit = /^ppt\/slides\/slide(\d+)\.xml$/.exec(name);
    if (!hit) continue;
    if (readZipEntry(deckBuf, entry).toString('utf8').includes('rIdFillPlaceholder')) placeholders.push(Number(hit[1]));
  }
  if (placeholders.length) {
    hard.push({ code: 'PLACEHOLDER_REMAINS', slides: placeholders, hint: '先跑 assemble-visuals.mjs 把图片写回' });
  }

  const result = { ok: hard.length === 0, hard, soft };
  console.log(JSON.stringify(result, null, 2));
  if (hard.length) process.exitCode = 1;
  else process.exitCode = soft.length ? 3 : 0;
}

try {
  if (process.argv[1] && process.argv[1].endsWith('check-deck-fill.mjs')) main();
} catch (error) {
  console.error(error.message);
  process.exitCode = 2;
}
