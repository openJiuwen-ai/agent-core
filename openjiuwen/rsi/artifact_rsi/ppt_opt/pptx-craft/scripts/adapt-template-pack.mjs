#!/usr/bin/env node
/**
 * 模板包 → 预置模板形态 适配器。
 *
 * 把 ppt-template-generate 的模板包（HTML 形态）转换成与
 * references/styles/<id>/ 同构的产物，让现有 PPT 生成下游链路零改动消费：
 *
 *   <out>/<id>.md                  人格文件（七节，可用 check-style.mjs 验收）
 *   <out>/<id>/template.pptx       单页原生铬层
 *   <out>/<id>/template.json       chrome 清单（category: preset）
 *   <out>/<id>/preview/sheet.png   3×3 九格合成样张
 *   <out>/<id>/preview/chrome.png  铬层预览
 *   <out>/<id>/appearance/         角色背景层栈 + 预裁背景资产（遮罩层场景）
 *
 * 用法：
 *   node adapt-template-pack.mjs --pack <模板包目录> --source <源.pptx> --out <输出根> \
 *     [--id <styleId>] [--name <中文名>] [--keep-accents] [--chrome-render <cmd>]
 */
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { copyFile, mkdir, mkdtemp, readdir, readFile, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, dirname, isAbsolute, join, relative, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { buildAppearance } from './adapt/appearance.mjs';
import { exportPrimitiveAssets } from './adapt/assets.mjs';
import { buildChromeDeck, renderViaSpire, resolveDefaultRendererScript } from './adapt/chrome.mjs';
import {
  buildChromeFields,
  enrichElementPaint,
  resolveCellSkeletons,
  resolveContentRegion,
  resolveHeaderFurniture,
  resolveStylePrimitives,
} from './adapt/chrome-contract.mjs';
import { buildDataPageRecipes, buildVariants, contentMainRegion } from './adapt/data-page-recipes.mjs';
import { derivePageTypeTable, derivePalette, mapFont, normalizeScale } from './adapt/derive.mjs';
import { deriveFurnitureFromSource, sectionSlotAboveTitle, splitTitleBand } from './adapt/furniture-from-source.mjs';
import { composeSheet, openBrowser } from './adapt/media.mjs';
import { die, loadEngine, loadPack, readJson, sha256, writeJson } from './adapt/pack.mjs';
import { analyzeDiversity, collectDensityDiscipline, planCells } from './adapt/preview.mjs';
import { describeLayer, renderStyleDoc } from './adapt/style-doc.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));

// ── 主流程 ──────────────────────────────────────────────────────────────
async function main() {
  const { values } = parseArgs({
    options: {
      pack: { type: 'string' },
      source: { type: 'string' },
      out: { type: 'string' },
      id: { type: 'string' },
      name: { type: 'string' },
      'keep-accents': { type: 'boolean' },
      'no-split-title-band': { type: 'boolean' },
      'chrome-render': { type: 'string' },
      'extend-skeletons': { type: 'boolean' },
      renderer: { type: 'string' },
      help: { type: 'boolean' },
    },
  });
  if (values.help || !values.pack || !values.out) {
    console.log(
      '用法: adapt-template-pack.mjs --pack <模板包目录> --source <源.pptx> --out <输出根> [--id --name --keep-accents]',
    );
    process.exit(values.help ? 0 : 2);
  }

  const packDir = resolve(values.pack);
  const outRoot = resolve(values.out);
  const id = values.id ?? `custom-${sha256(`${packDir}`).slice(0, 8)}`;
  // id 会拼进输出路径：只允许单段安全名，杜绝 ../ 把产物写出 --out 之外。
  if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(id)) {
    console.error(`--id 只能由字母、数字、下划线、连字符组成（首字符为字母或数字，最长 64 位）：${JSON.stringify(id)}`);
    process.exit(2);
  }
  const spec = await loadPack(packDir);
  const seedName = values.name ?? basename(packDir);
  const name = seedName.replace(/\s+/g, ' ').trim();
  const styleDir = join(outRoot, id);
  if (relative(outRoot, styleDir).startsWith('..') || isAbsolute(relative(outRoot, styleDir))) {
    console.error('输出目录必须位于 --out 之内');
    process.exit(2);
  }
  const report = { schema_version: 'ppt-template-adapter-report-v1', pack: packDir, id, name, warnings: [], notes: [] };

  const engine = await loadEngine(HERE);
  const sourcePath = values.source ? resolve(values.source) : null;
  const sourceBytes = sourcePath && existsSync(sourcePath) ? await readFile(sourcePath) : null;

  // A1.5 画法证据兜底：pack 里 elements 可能不带 style/shape_geom（取决于建包构建版本），
  // 而卡片基元与九格施工图都依赖它。从源 .pptx 现读补齐，且必须在任何派生之前。
  if (sourceBytes) await enrichElementPaint(engine, sourceBytes, spec, report);

  // A3 铬层清单（必须在 A2 之前：多页母版要把 chrome.fields 插成真占位文本框）
  const canvas = { width: spec.slide_size.width_px, height: spec.slide_size.height_px };
  const palette = derivePalette(spec);
  const furniture = resolveHeaderFurniture(spec, canvas);
  // 建包侧只在部分构建里产 header_furniture（且从未产 footer_furniture），包内证据缺失时
  // 直接量源稿补：跨页稳定的顶部小字 = 眉标，底部非页码文本 = 来源行。包内证据仍然优先。
  if (sourceBytes && (!furniture.eyebrow || !furniture.source)) {
    const derived = await deriveFurnitureFromSource({ engine, sourceBytes, spec, canvas, title: furniture.title });
    for (const [role, hit] of [
      ['eyebrow', derived.eyebrow],
      ['source', derived.source],
    ]) {
      if (furniture[role] || !hit) continue;
      furniture[role] = {
        ...hit.box,
        role,
        kind: role,
        pages: hit.pages,
        pages_with_furniture: hit.pagesTotal,
        // 证据强度如实保留：弱证据（部分页命中）标 derived-from-source-partial，
        // 不能在这里统一覆盖成 derived-from-source，否则人格文件会把 2/6 页说成「稳定命中」。
        source: hit.source ?? 'derived-from-source',
      };
      const weak = hit.source === 'derived-from-source-partial';
      report.notes.push(
        `包内缺 ${role} 家具证据，已从源稿实测补出（${hit.pages}/${hit.pagesTotal} 页${weak ? '弱证据命中' : '稳定命中'}，例：${String(hit.sample ?? '').slice(0, 24)}）`,
      );
    }
  }
  // 仍没有眉标时：标题带上方若有 24px，就按几何发一个确定性栏目槽；贴顶则不发（不臆造）。
  if (!furniture.eyebrow && furniture.title) {
    const above = sectionSlotAboveTitle(furniture.title, canvas);
    if (above) {
      furniture.eyebrow = { ...above.box, role: 'eyebrow', kind: 'eyebrow', pages: 0, source: above.source };
      report.notes.push('源稿无眉标证据，按「标题带上方 20px + 4px 间隙」派生 chrome.fields.section');
    } else if (!values['no-split-title-band']) {
      const split = splitTitleBand(furniture.title, { canvas });
      if (split) {
        furniture.eyebrow = {
          ...split.section.box,
          role: 'eyebrow',
          kind: 'eyebrow',
          pages: 0,
          source: split.section.source,
        };
        furniture.title = split.title;
        report.notes.push(
          '标题带贴顶且源稿无眉标：已按确定性规则拆为两行（眉标占带顶 20px、标题下移 26px）；如需保持原样加 --no-split-title-band',
        );
      }
    } else {
      report.warnings.push(
        '源稿内容页标题带贴顶且无眉标证据，且已用 --no-split-title-band 关闭拆分：不发射 chrome.fields.section（避免臆造）',
      );
    }
  }
  if (!furniture.source) {
    report.warnings.push('源稿内容页没有稳定的页脚来源行：不发射 chrome.fields.source（来源行交由人格文件的坐标规则）');
  }
  const contentRegion = resolveContentRegion(spec, canvas, furniture);
  if (!contentRegion) die('模板包缺少内容区证据：既没有 main_content 可编辑区，也没有 source_title_guides.content');
  const fields = buildChromeFields(furniture, { contentRegion, canvas });
  const placeholderFont = mapFont(spec.fonts?.body ?? 'MiSans', 'east');
  const placeholderFontWest = mapFont(spec.fonts?.body ?? 'MiSans', 'west');

  // A2 多页原生母版：每个页面角色一页，各自的背景层栈留在自己的页上
  let chromeDeck = null;
  if (sourceBytes) {
    chromeDeck = await buildChromeDeck({
      engine,
      sourceBytes,
      spec,
      outPath: join(styleDir, 'template.pptx'),
      keepAccents: Boolean(values['keep-accents']),
      fields,
      placeholderStyle: {
        fontSizePt: Math.max(
          8,
          Math.round(((spec.execution_font_scale?.find((r) => r.role === 'subsection_text')?.px ?? 12) * 3) / 4),
        ),
        color: palette.values.textMuted,
        fontFamily: placeholderFontWest.family,
        eaFont: placeholderFont.family,
      },
      report,
    });
  } else {
    report.warnings.push('未提供源 .pptx（或不存在），跳过 template.pptx 生成');
  }

  const pptxAbs = join(styleDir, 'template.pptx');

  // A7 角色背景层栈 + 预裁（层栈已烘进母版页；这里保留产物供缺 rolePages 的降级路径使用）
  const { variants } = await buildAppearance({ spec, packDir, styleDir, canvas, report, startDir: HERE });

  // A3 chrome 清单（palette / furniture / contentRegion / fields 已在 A2 之前派生）
  let primitives = resolveStylePrimitives(spec, canvas, { accent: palette.values.accent, header: furniture });
  if (furniture.title) {
    report.notes.push(
      `内容页标题带取自 ${furniture.title.source}（y=${furniture.title.y}px / 高 ${furniture.title.cy}px）：标题与副标题都放进 contentRegion，正文安全区上沿已抬到标题带顶部`,
    );
  }
  report.notes.push(
    furniture.eyebrow
      ? `内容页 eyebrow 带取自 header_furniture（${furniture.eyebrow.pages} 张内容源页一致），已按预置风格词汇发射为 chrome.fields.section`
      : '模板包未给出内容页 eyebrow 几何，不发射 chrome.fields.section（不臆造页眉位置）',
  );
  if (primitives.length) {
    report.notes.push(`内容页装饰基元 ${primitives.map((item) => item.id).join('、')} 已写入 chrome.primitives`);
  }

  // A4 / A5 预览
  const shotName = (page) => `slide-${String(page).padStart(3, '0')}.png`;
  const packShot = (page) => join(packDir, 'slides', shotName(page));
  const { cellPages, cells } = planCells(spec);
  // 九格施工图：把每格源页已抽出的矩形/角色/文本槽位落成可执行骨架。人格文件据此给出
  // 具体坐标，绘制端只填内容、不再逐页自行设计版式（那是两跑差 6 倍的根因）。
  const cellSkeletons = resolveCellSkeletons(spec, canvas, cellPages, palette.values.accent);
  const cellsWithSkeleton = cells.map((item) => ({
    ...item,
    skeleton: cellSkeletons.find((skeleton) => skeleton.cell === item.cell) ?? null,
  }));

  // 模板包默认只渲染部分源页（本样本 10 张）；缺的用「裁剪 + Spire」补齐。
  // 渲染器定位与解释器解析都归 chrome.mjs（它已拥有上限探针），这里只保留显式覆盖。
  const rendererScript = values.renderer ?? resolveDefaultRendererScript();
  const canRender = Boolean(sourceBytes) && existsSync(rendererScript);
  const missingShots = cellPages.filter((p) => !existsSync(packShot(p)));
  const extraDir = join(styleDir, 'slides');
  const renderedMap = new Map();
  let rendererUsed = null;
  if (missingShots.length && canRender) {
    try {
      const out = await renderViaSpire({
        engine,
        bytes: sourceBytes,
        keepPages: missingShots,
        outDir: extraDir,
        rendererScript,
      });
      out.pages.forEach((page, i) => {
        if (out.files[i]) renderedMap.set(page, out.files[i]);
      });
      rendererUsed = { script: rendererScript, slides: missingShots, watermark: out.watermark };
      report.warnings.push(
        `样张有 ${missingShots.length} 格由 Spire 免费版补渲染，带评估水印；如需无水印请改用仓库自带渲染链路`,
      );
    } catch (error) {
      report.warnings.push(`补齐源页截图失败（缺 ${missingShots.join(',')}）：${error.message}`);
    }
  } else if (missingShots.length) {
    report.warnings.push(`模板包缺 ${missingShots.length} 张源页截图，且无可用渲染器，样张将出现空格`);
  }
  const slideShot = (page) => (existsSync(packShot(page)) ? packShot(page) : (renderedMap.get(page) ?? null));
  const cellImages = cellPages.map((p) => slideShot(p));
  report.sheet = { cellPages, rendererUsed, missingAfterRender: cellPages.filter((p) => !slideShot(p)) };
  const { page: pw, close: closePw } = await openBrowser(HERE);
  let _sheetInfo = null;
  // 基元参考图在同一个浏览器会话里裁，避免二次启动 Chromium。
  let primitiveAssets = [];
  try {
    _sheetInfo = await composeSheet(pw, cellImages, join(styleDir, 'preview/sheet.png'), {
      cells: 9,
      cols: 3,
      cellW: canvas.width,
      cellH: canvas.height,
    });
    await mkdir(join(styleDir, 'preview'), { recursive: true });
    const exported = await exportPrimitiveAssets({
      page: pw,
      primitives,
      packDir,
      styleDir,
      canvas,
      report,
    });
    primitives = exported.primitives;
    primitiveAssets = exported.exported;
    const chromePng = join(styleDir, 'preview/chrome.png');
    const rendererPy = join(HERE, 'render_chrome_preview.py');
    const renderCmd = values['chrome-render'];
    if (renderCmd) {
      const { spawnSync } = await import('node:child_process');
      const r = spawnSync(renderCmd, ['--dir', styleDir], { encoding: 'utf8' });
      if (r.status !== 0) {
        const detail = r.error?.message || r.stderr || r.stdout || `退出码 ${r.status}`;
        report.warnings.push(`chrome 渲染命令失败：${String(detail).trim().slice(0, 200)}`);
      }
    } else if (existsSync(rendererPy)) {
      report.notes.push(`未指定 --chrome-render；如需真实铬层渲染请运行：python3 ${rendererPy} --dir ${styleDir}`);
    }
    if (!existsSync(chromePng) && existsSync(pptxAbs) && canRender) {
      // 语义正确：铬层预览就应该是 template.pptx 的渲染结果
      try {
        const out = await renderViaSpire({
          engine,
          bytes: await readFile(pptxAbs),
          keepPages: [1],
          outDir: await mkdtemp(join(tmpdir(), 'adapt-chrome-')),
          rendererScript,
        });
        if (out.files[0]) await copyFile(out.files[0], chromePng);
        report.chromePreview = {
          file: 'preview/chrome.png',
          source: 'template.pptx@spire',
          verified: true,
          watermark: out.watermark,
        };
        report.warnings.push(
          'chrome.png 由 template.pptx 渲染，带 Spire 免费版评估水印；如需无水印请改用 render_chrome_preview.py --dir',
        );
      } catch (error) {
        report.warnings.push(`chrome.png 渲染失败：${error.message}`);
      }
    }
    if (!existsSync(chromePng)) {
      report.chromePreview = { file: 'preview/chrome.png', source: 'none', verified: false };
      report.warnings.push('chrome.png 未能生成');
    } else if (!report.chromePreview) {
      report.chromePreview = { file: 'preview/chrome.png', source: 'chrome_renderer', verified: true };
    }
  } finally {
    await closePw();
  }

  const chromePngAbs = join(styleDir, 'preview/chrome.png');
  const chromeMeta = existsSync(chromePngAbs)
    ? {
        file: 'preview/chrome.png',
        sha256: sha256(await readFile(chromePngAbs)),
        width: canvas.width,
        height: canvas.height,
      }
    : null;
  const manifest = {
    schemaVersion: 1,
    id,
    name,
    format: 'slide-deck',
    usage: 'chrome-template',
    category: 'preset',
    chrome: {
      file: 'template.pptx',
      ...(existsSync(pptxAbs) ? { sha256: sha256(await readFile(pptxAbs)) } : {}),
      pageCount: chromeDeck?.pageCount ?? 1,
      slideIndex: 0,
      ...(chromeDeck?.rolePages ? { rolePages: chromeDeck.rolePages } : {}),
      canvas: { ...canvas, unit: 'px' },
      contentRegion: { ...contentRegion, unit: 'px', intentionalEmpty: true },
      fields,
      // 页码归属：'chrome-placeholder' 表示页码在 [PAGE] 槽里（下游按用户要求填或清空）；
      // 'master-slidenum' 表示源稿母版的活页码剥不掉，槽已不发、页码由母版自动渲染。
      pageNumberSource: chromeDeck?.pageNumberSource ?? 'chrome-placeholder',
      ...(primitives.length ? { primitives } : {}),
      ...(cellSkeletons.length ? { cells: cellSkeletons } : {}),
      ...(primitiveAssets.length ? { primitiveAssets } : {}),
      ...(chromeMeta ? { preview: chromeMeta } : {}),
    },
    // 背景层栈已烘进各自的角色母版页（chrome.rolePages）；这里保留产出，
    // 供 rolePages 缺失（无源 .pptx 等降级）时的运行期重放路径使用。
    roleBackgrounds: 'appearance/variants.json',
  };
  await writeJson(join(styleDir, 'template.json'), manifest);

  // A6 人格文件
  const fontMapSeen = new Set();
  const pick = (family) => {
    const w = mapFont(family, 'west');
    const e = mapFont(family, 'east');
    const note = `${family} → 西文 ${w.family} / 中文 ${e.family}`;
    if ((w.mapped || e.mapped) && !fontMapSeen.has(note)) fontMapSeen.add(note);
    return { west: w.family, east: e.family };
  };
  // 源字号可能是坏值（缺字段算出的 NaN，或非数值），而 `NaN ?? 32` 仍然是 NaN——
  // `??` 只对 null/undefined 回退。所以先把「可用的内容主标题字号」收敛成一个值，
  // 让 heading 与 kpi 都由它派生，避免两处各自带着坏值继续做算术。
  //
  // 必须取 **content** 的标题字号：它才是内容页标题（本样本 33.2px）。取 cover
  // （72px）会把内容主标题抬到 95.8pt、KPI 抬到 143.6pt，一页装不下标题+正文，
  // 绘制端只能每页自行缩小重排，于是跑与跑、页与页之间发散（实测两跑差 6 倍）。
  const contentTitleGuide = spec.source_title_guides?.content ?? null;
  const coverTitleGuide = spec.source_title_guides?.cover ?? null;
  const titlePx = Number.isFinite(contentTitleGuide?.font_size_px) ? contentTitleGuide.font_size_px : null;
  const rawScale = [
    { key: 'title', role: '封面主标题', px: coverTitleGuide?.font_size_px ?? 64 },
    {
      key: 'heading',
      role: '内容主标题',
      // typography_tokens 缺失时 `(undefined * 4) / 3` 得到的是 NaN，所以先判有限再做算术。
      px:
        titlePx ??
        (Number.isFinite(spec.typography_tokens?.heading_pt) ? (spec.typography_tokens.heading_pt * 4) / 3 : 32),
    },
    {
      key: 'subheading',
      role: '副标题',
      px: spec.execution_font_scale?.find((r) => r.role === 'section_title')?.px ?? 20,
    },
    { key: 'body', role: '正文', px: spec.execution_font_scale?.find((r) => r.role === 'body_text')?.px ?? 14 },
    { key: 'kpi', role: 'KPI', px: Math.round((titlePx ?? 32) * 1.5) },
    { key: 'label', role: '栏目', px: spec.execution_font_scale?.find((r) => r.role === 'subsection_text')?.px ?? 12 },
    { key: 'note', role: '注释', px: spec.execution_font_scale?.find((r) => r.role === 'note_text')?.px ?? 12 },
  ];
  const scale = normalizeScale(rawScale);
  const fonts = {
    title: pick(spec.fonts?.title ?? 'Calibri'),
    heading: pick(spec.fonts?.title ?? 'Calibri'),
    subheading: pick(spec.fonts?.body ?? 'MiSans'),
    body: pick(spec.fonts?.body ?? 'MiSans'),
    kpi: pick(spec.fonts?.title ?? 'Calibri'),
    label: pick(spec.fonts?.body ?? 'MiSans'),
    note: pick(spec.fonts?.body ?? 'MiSans'),
  };
  const pageTable = derivePageTypeTable(spec.layout_library ?? [], new Map(cells.map((c) => [c.cell, c.page])));
  // M4：骨架多样性度量（写进 manifest 与人格文件；低多样性时如实声明）。
  const diversity = analyzeDiversity(cellsWithSkeleton);
  // 合成变体默认关闭：产品侧要"只在模板风格内扩展版式"时才用 --extend-skeletons 打开。
  const mainRegion = contentMainRegion(contentRegion);
  // 数据页配方始终写进人格文件（它回答「图表页怎么填满」，与「要不要扩展骨架」无关）。
  const dataPageRecipes = buildDataPageRecipes(mainRegion);
  const skeletonVariants = values['extend-skeletons'] ? buildVariants(mainRegion, { limit: 3 }) : [];
  if (diversity.level === 'low') {
    report.notes.push(
      `内容页骨架多样性低：${diversity.distinctSkeletons} 种（分组 ${diversity.groups.map((g) => g.join('/')).join(' | ')}）`,
    );
  }
  if (pageTable.problems.length) report.warnings.push(...pageTable.problems.map((p) => `页型表：${p}`));
  const bookendVerification = chromeDeck?.bookendVerification ?? {};
  const bookends = variants
    .filter((v) => ['cover', 'section', 'closing'].includes(v.page_role))
    .map((v) => ({
      role: v.page_role,
      verification: bookendVerification[v.page_role] ?? null,
      summary: v.layers.map(describeLayer).join('；'),
    }));
  const mdPath = join(outRoot, `${id}.md`);
  // 风格权威落位与路由口径见 references/routes/template-pack.md：人格文件与风格目录同级，
  // 并由 template.json.chrome.styleDoc 显式登记，下游不必按目录名猜。
  const styleDocText = renderStyleDoc({
    id,
    name,
    palette,
    fonts,
    scale,
    cells: cellsWithSkeleton,
    pageTable,
    chrome: {
      canvas,
      contentRegion,
      fields,
      furniture,
      primitives,
      bookends,
      rolePages: chromeDeck?.rolePages,
      pageCount: chromeDeck?.pageCount ?? 1,
      pageNumberSource: chromeDeck?.pageNumberSource ?? 'chrome-placeholder',
    },
    discipline: collectDensityDiscipline(spec),
    diversity,
    skeletonVariants,
    dataPageRecipes,
    provenance: {
      packDir,
      sheetAbs: join(styleDir, 'preview/sheet.png'),
      reportAbs: join(styleDir, 'appearance/adapter-report.json'),
    },
    notes: { fontMap: [...fontMapSeen], ...palette.notes },
  });
  await writeFile(mdPath, styleDocText, 'utf8');
  const styleDocSha = sha256(Buffer.from(styleDocText, 'utf8'));
  // 清单先于人格文件写出，这里把 styleDoc 登记补写回去（保持既有写出顺序，避免大改流程）。
  manifest.chrome.styleDoc = { file: `${id}.md`, relativeTo: 'style-parent', sha256: styleDocSha };
  if (Object.keys(bookendVerification).length) manifest.chrome.bookendVerification = bookendVerification;
  manifest.chrome.diversity = diversity;
  manifest.chrome.dataPageRecipes = dataPageRecipes.map((recipe) => ({
    id: recipe.id,
    label: recipe.label,
    appliesTo: recipe.appliesTo,
    slots: recipe.slots.length,
  }));
  if (skeletonVariants.length) {
    manifest.chrome.skeletonVariants = skeletonVariants.map((variant) => ({
      id: variant.id,
      label: variant.label,
      synthetic: true,
      semanticType: variant.semanticType,
      appliesTo: variant.appliesTo,
      blocks: variant.blocks.length,
    }));
  }
  await writeJson(join(styleDir, 'template.json'), manifest);

  report.artifacts = {
    markdown: mdPath,
    styleAuthority: { file: `${id}.md`, relativeTo: 'style-parent', sha256: styleDocSha },
    styleDir,
    manifest: join(styleDir, 'template.json'),
    chromeRegion: contentRegion,
    headerFurniture: furniture,
    chromeFields: Object.keys(fields),
    chromePageCount: chromeDeck?.pageCount ?? 1,
    chromeRolePages: chromeDeck?.rolePages ?? null,
    bookendVerification,
    diversity,
    skeletonVariantIds: skeletonVariants.map((variant) => variant.id),
    primitives,
    primitiveAssets,
    cellSkeletons,
    fontScale: {
      scale: Math.round(scale.scale * 1000) / 1000,
      roles: scale.roles.map((r) => `${r.key}:${r.rawPx}→${r.px}`),
    },
    palette: palette.values,
    pageTypes: pageTable.rows.length,
    cells: cellPages,
  };
  await writeJson(join(styleDir, 'appearance/adapter-report.json'), report);

  console.log(
    'ADAPTER_RESULT_JSON: ' +
      JSON.stringify({
        ok: report.warnings.length === 0,
        id,
        styleDir,
        markdown: mdPath,
        warnings: report.warnings,
        chromePptx: report.chromePptx,
      }),
  );
  // 重开复核出问题的 template.pptx 不能当成功交付（problems 已并入 warnings）。
  if (chromeDeck?.problems?.length) process.exitCode = 1;
}

main().catch((error) => {
  console.error(`适配失败：${error.message}`);
  process.exitCode = 1;
});
