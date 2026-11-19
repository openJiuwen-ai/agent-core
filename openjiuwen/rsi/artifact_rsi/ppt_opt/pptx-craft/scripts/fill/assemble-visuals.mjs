#!/usr/bin/env node
/**
 * 一步装配：判定每页是否需要图 → 取图/定替代 → 登记 → 出回执。
 *
 * 为什么要合并：之前"生成"和"写回"是两步，模型生成完就收尾，成品里留着占位块
 * （2026-10-30 的会话就是这样）。这里把写回变成固定收尾动作，并把"哪些页还需要图"
 * 直接算出来，不依赖执行者记忆。
 *
 * 用法：
 *   node assemble-visuals.mjs --contract fill.json --plan fill-plan.json --outline outline.json \
 *     --deck work.pptx --workdir _work [--no-search]
 *
 * 取图只看三处：用户显式目录 → 源稿同页原图 → 外网检索；三处都没有**不问用户**，
 * 按本页能力退成主题图表或内容框（text-only 文字版式 / card 小卡片 + 主题文字）。本脚本不生成图片。
 * 检索过一轮仍没取到时用 --no-search 重跑：尚未落地的槽会转成替代，而不是留灰占位。
 *
 * 退出码：0 每个图片槽都有图或已有替代；1 仍有缺图；2 参数错误。
 */
import { execFile } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

import { fitsText, measureText } from './lib/capacity.mjs';
import { pythonCandidates, resolvePython } from './lib/python.mjs';
import { buildVisualPlan } from './lib/visuals.mjs';

const execFileAsync = promisify(execFile);
const HERE = dirname(fileURLToPath(import.meta.url));

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (!arg.startsWith('--')) continue;
    const key = arg.slice(2);
    const next = argv[i + 1];
    if (!next || next.startsWith('--')) out[key] = true;
    else {
      out[key] = next;
      i += 1;
    }
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));
if (!args.contract || !args.plan || !args.outline || !args.deck) {
  console.error('用法: assemble-visuals.mjs --contract <fill.json> --plan <fill-plan.json> --outline <outline.json> --deck <work.pptx> [--workdir <dir>] [--no-search] [--offline-apply [--python <解释器>]]');
  process.exit(2);
}
// 旧调用方还在传 --fallback / --fallback-color：保留参数不报错，但不再有色块兜底。
if (args.fallback !== undefined || typeof args['fallback-color'] === 'string') {
  console.error('提示：--fallback / --fallback-color 已弃用，缺图改为图表或内容框替代（本次忽略）。');
}

const workdir = typeof args.workdir === 'string' ? args.workdir : dirname(args.deck);
mkdirSync(workdir, { recursive: true });
const read = (file) => JSON.parse(readFileSync(file, 'utf8'));

const allowSearch = args['no-search'] !== true;
const visual = buildVisualPlan({
  contract: read(args.contract),
  contractDir: dirname(resolve(args.contract)),
  plan: read(args.plan),
  outline: read(args.outline),
  imagesDir: typeof args.images === 'string' ? args.images : join(workdir, 'assets', 'images'),
  topic: typeof args.topic === 'string' ? args.topic : '',
  allowSearch,
});
const planPath = join(workdir, 'visual-plan.json');
// 已有计划里登记过的文件要继承，否则每次装配都会把上一轮取到的图丢掉。
const previous = new Map();
if (existsSync(planPath)) {
  try {
    for (const page of read(planPath).pages ?? []) {
      for (const image of page.images ?? []) {
        if (image.file || image.action === 'chart' || image.action === 'content') {
          previous.set(`${page.outlinePage}:${image.slotId}`, image);
        }
      }
    }
  } catch {
    // 旧文件损坏就忽略，重新算。
  }
}
for (const page of visual.pages) {
  for (const image of page.images ?? []) {
    const hit = previous.get(`${page.outlinePage}:${image.slotId}`);
    if (!hit) continue;
    // 本轮已经解析出图（用户图/源图）就以本轮为准。只有本轮没图时才继承上一轮的登记，
    // 这样用户补图后重跑装配，不会被上一轮的中间状态盖回去。
    if (image.file) continue;
    if (hit.file) {
      image.file = hit.file;
      image.provider = hit.provider;
      image.size = hit.size;
      if (hit.sourceUrl) image.sourceUrl = hit.sourceUrl;
      if (hit.action) image.action = hit.action;
      continue;
    }
    // 上一轮已经决定用替代：重跑装配不该把它翻回"待检索"，否则每次重跑都退 1。
    // 要重新检索就删掉 visual-plan.json 或先跑 plan-visuals。
    if (hit.action === 'chart' || hit.action === 'content') {
      image.action = hit.action;
      if (hit.replacement) image.replacement = hit.replacement;
    }
  }
}
writeFileSync(planPath, `${JSON.stringify(visual, null, 2)}\n`);

const needed = visual.pages.filter((page) => page.needsImage);
// 装配/替代按"有图片槽的页"算，不按 needsImage 算：needsImage 只决定值不值得检索，
// 而占位图不写回就是灰块——短文页也一样要被交代。
const imagePages = visual.pages.filter((page) => (page.images ?? []).length);
const isReplacement = (image) => !image.file && (image.action === 'chart' || image.action === 'content');

// 替代的文案来自阶段 3 提案（其次大纲要点）。容量在 check-fill-plan 里已校验过；
// 这里是兜底提醒，避免源图在主题复核阶段被否后又在没有预算的情况下进版式。
const overflow = [];
const underfill = [];
for (const page of imagePages) {
  for (const image of page.images ?? []) {
    if (image.action !== 'content' || !image.replacement?.text) continue;
    const [x, y, cx, cy] = image.replacement.replacementBox ?? image.box ?? [];
    if (!cx || !cy) continue;
    const fit = fitsText(image.replacement.text, { x, y, cx, cy }, 18);
    if (!fit.fits) {
      overflow.push({ outlinePage: page.outlinePage, slotId: image.slotId, overflowPx: fit.overflowPx });
    } else {
      const measured = measureText(image.replacement.text, { x, y, cx, cy }, 18);
      const fillRatio = Math.round((measured.height / Math.max(1, cy)) * 100) / 100;
      if (fillRatio < 0.35) underfill.push({ outlinePage: page.outlinePage, slotId: image.slotId, fillRatio });
    }
  }
}
if (overflow.length) {
  console.error(`内容框替代文本超出版面估算：${overflow.map((o) => `第 ${o.outlinePage} 页 ${o.slotId}`).join('、')}；交付摘要需说明，必要时回阶段 3 改短。`);
}
if (underfill.length) {
  console.error(`内容框替代文字偏少（卡片可能大面积空置）：${underfill.map((o) => `第 ${o.outlinePage} 页 ${o.slotId} ${Math.round(o.fillRatio * 100)}%`).join('、')}；按 layout: text-only 或补一条要点。`);
}

const applyScript = join(HERE, 'apply_visuals.py');
const missingImages = imagePages.reduce((n, page) => n + page.images.filter((image) => !image.file && !isReplacement(image)).length, 0);
const imageFiles = imagePages.reduce((n, page) => n + page.images.filter((image) => image.file).length, 0);
let applied = { written: 0, missing: 0 };
// 默认不落盘：绑定会话里带外改写会废掉绑定，图片要走 replace_image。
const nativePlan = mergedPagesForNative();
if (!args['offline-apply']) {
  applied = { written: 0, missing: 0, nativePending: nativePlan.length };
} else if (!imagePages.length || imageFiles === 0) {
  // 没有图片要写（全是替代，或本来就不需要图）时不要去探测解释器：
  // 那只会把"环境缺 python-pptx"报成一次假失败——替代本来就不走离线路径。
  applied = { written: 0, missing: 0 };
} else {
  // 解释器不能写死 python3（Windows 上没有这个名字）：失败原因必须进回执，
  // 否则 ENOENT 会被读成"图片没写进去"，让人跑去补图而不是修环境。
  const python = await resolvePython({ candidates: pythonCandidates(typeof args.python === 'string' ? args.python : undefined) });
  if (!python.cmd) {
    applied = {
      written: 0,
      missing: missingImages,
      error: 'PYTHON_UNAVAILABLE',
      detail: `找不到可用的 Python 解释器（需要能 import python-pptx）：${python.tried.map((t) => `${t.command} → ${t.reason}`).join('; ')}`,
      hint: '装好 python-pptx 后重跑，或用 --python / PYTHON 指定解释器；绑定会话可改用 replace_image 逐槽写回。',
    };
  } else {
    try {
      const { stdout } = await execFileAsync(python.cmd, [...python.prefix, applyScript, '--deck', args.deck, '--plan', planPath, '--allow-unbound'], { timeout: 300_000, maxBuffer: 16 << 20 });
      applied = JSON.parse(stdout);
    } catch (error) {
      // apply 退出码 1 时 stdout 仍是有效 JSON（存在 missing），不能当成硬失败丢掉统计。
      const out = String(error.stdout ?? '');
      try {
        applied = JSON.parse(out);
      } catch {
        applied = {
          written: 0,
          missing: missingImages,
          error: 'APPLY_FAILED',
          detail: `${python.command} 执行 apply_visuals.py 失败（退出码 ${error.code ?? '?'}）`,
          stderr: String(error.stderr ?? '').slice(-1200),
        };
      }
    }
  }
}

/**
 * 写回计划：图片走 replace_image，图表与内容框走原生 op。
 * 三类条目共用 elementId/box，执行方按 kind 分派——图片不再混进图表/形状的写回路径。
 */
function mergedPagesForNative() {
  const current = read(planPath);
  return current.pages
    .flatMap((page) => (page.images ?? []).map((image) => {
      const base = {
        outlinePage: page.outlinePage,
        deckIndex: page.deckIndex ?? page.templateIndex,
        elementId: image.elementId ?? image.slotId,
        slotId: image.slotId,
        box: image.replacement?.replacementBox ?? image.box,
        carrier: image.carrier ?? 'pic',
        ...(Array.isArray(image.attachments) && image.attachments.length ? { attachments: image.attachments } : {}),
      };
      if (image.file) return { kind: 'image', ...base, file: image.file };
      // 还在检索阶段（action:search）的槽不算替代：检索没跑完就落地，会让"有图就用图"失效。
      if (image.action !== 'chart' && image.action !== 'content') return null;
      if (image.replacement.kind === 'chart') {
        return {
          kind: 'chart',
          ...base,
          chartType: image.replacement.chart?.chartType ?? 'bar',
          data: image.replacement.chart?.data ?? null,
          reason: image.replacement.reason,
        };
      }
      return {
        kind: 'content',
        ...base,
        layout: image.replacement.layout ?? 'card',
        title: image.replacement.title ?? '',
        text: image.replacement.text ?? '',
        reason: image.replacement.reason,
        ...(overflow.some((o) => o.outlinePage === page.outlinePage && o.slotId === image.slotId) ? { overflow: true } : {}),
        ...(underfill.some((o) => o.outlinePage === page.outlinePage && o.slotId === image.slotId) ? { underfill: true } : {}),
      };
    }).filter(Boolean));
}

const merged = read(planPath);
const pending = merged.pages
  .filter((page) => (page.images ?? []).length)
  .map((page) => ({
    outlinePage: page.outlinePage,
    images: page.images.length,
    withFile: page.images.filter((image) => image.file).length,
    replacements: page.images.filter((image) => isReplacement(image)).length,
  }))
  .filter((page) => page.withFile + page.replacements < page.images);

const receipt = {
  schemaVersion: 1,
  deck: args.deck,
  templateId: merged.templateId,
  summary: {
    pagesNeedingImages: needed.length,
    imagesNeeded: imagePages.reduce((n, page) => n + page.images.length, 0),
    written: applied.written ?? 0,
    missing: applied.missing ?? 0,
    pagesStillPending: pending.length,
    unwritable: applied.missing ?? 0,
  },
  pending,
  ...(applied.unwritable?.length ? { unwritable: applied.unwritable } : {}),
  ...(args['offline-apply'] ? {} : { nativePlan, hint: '绑定会话按 nativePlan 分派：image → register_asset + replace_image；chart → deleteElement + addChart；content → carrier 为 shape 时原位 setFill+setText，为 pic 时 deleteElement + addElement + setText' }),
  ...(applied.unwritable?.some((slot) => slot.reason === 'slide_index_out_of_range')
    ? { hint: '副本页数少于计划：装配应在删除未用页之前完成；已删页则重新生成 fill-plan 后再装配。' }
    : {}),
  ...(applied.already ? { alreadyApplied: applied.already } : {}),
  ...(applied.error
    ? {
      // 写回失败必须显式出现在回执里：只有 missing 计数时，看起来像"图没生成"。
      applyError: {
        code: applied.error,
        detail: applied.detail ?? null,
        ...(applied.hint ? { hint: applied.hint } : {}),
        ...(applied.stderr ? { stderr: applied.stderr } : {}),
      },
    }
    : {}),
};
writeFileSync(join(workdir, 'visual-receipts.json'), `${JSON.stringify(receipt, null, 2)}\n`);
console.log(JSON.stringify(receipt, null, 2));

// 计划里都有图、但写回时有槽匹配不到占位（页面结构变了），同样算未完成。
const hasUnwritable = (applied.unwritable?.length ?? 0) > 0;
// 默认（绑定）模式下 nativePlan 非空是"还要按回执分派写回"，不是失败。
const applyFailed = Boolean(applied.error) || (applied.missing ?? 0) > 0 || hasUnwritable;
process.exit(pending.length || applyFailed ? 1 : 0);
