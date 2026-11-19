#!/usr/bin/env node
import { createHash } from 'node:crypto';
// Structural, asset and font validation for preset style documents.
import { existsSync, readdirSync, readFileSync, realpathSync } from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');
const readJson = (path) => JSON.parse(readFileSync(path, 'utf8'));

const SKILL_ROOT = fileURLToPath(new URL('../', import.meta.url));
const TYPES = [
  '封面',
  '结束',
  '数据对比/趋势',
  '流程/路径',
  '矩阵/评分',
  '分层/架构',
  '指标焦点/大数字',
  '关系网络/协同枢纽',
  '多图表组合看板/构成趋势',
  '文字要点/论证',
];
const HEX = /#[0-9a-fA-F]{6}\b/g;

/**
 * 外围字段 source 的允许集合。
 *
 * `evidence` = 预置包直接给的实测；`header_furniture` / `editable_region` = 模板包
 * 实测/声明的家具位；`derived` = 本应用规范化位置（页码）；`derived-*` = 从源稿聚类
 * 或按几何派生（`derived-from-source`、`derived-from-source-partial`、
 * `derived-title-band-split` …）。适配器会如实透传这些强度，门禁必须认识它们。
 */
function isFieldSourceMark(value) {
  return (
    value === 'evidence' ||
    value === 'header_furniture' ||
    value === 'editable_region' ||
    value === 'derived' ||
    (typeof value === 'string' && value.startsWith('derived-'))
  );
}

function luminance(hex) {
  const channels = [1, 3, 5]
    .map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((x) => (x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4));
  return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
}
export function contrast(a, b) {
  const [x, y] = [luminance(a), luminance(b)].sort((m, n) => n - m);
  return (x + 0.05) / (y + 0.05);
}

function section(source, heading) {
  const markdown = source.replace(/\r\n/g, '\n'); // CRLF 存档的人格文件也要能找到小节
  const start = markdown.indexOf(`## ${heading}\n`);
  if (start < 0) return '';
  const tail = markdown.slice(start + heading.length + 4);
  return tail.split(/^## /m)[0];
}

function paletteRows(markdown) {
  const rows = [];
  for (const line of section(markdown, '色板').split('\n')) {
    if (!line.startsWith('|')) continue;
    const cells = line
      .split('|')
      .slice(1, -1)
      .map((s) => s.trim());
    if (cells.length >= 2 && cells[0] !== '角色' && !/^[-: ]+$/.test(cells[0])) rows.push(cells);
  }
  return rows;
}

function palette(markdown, errors) {
  const values = {};
  const rows = paletteRows(markdown);
  for (const [label, value] of rows) {
    const colors = [...value.matchAll(HEX)].map((m) => m[0].toUpperCase());
    if (/#[^\s`|/（）)]+/.test(value) && !colors.length) errors.push(`invalid hex in palette: ${label}`);
    const names = label
      .replace(/（.*?）/g, '')
      .trim()
      .split(/\s*\/\s*/);
    if (names.length > 1 && names.length === colors.length)
      names.forEach((name, i) => {
        values[name] = colors[i];
      });
    else if (colors.length) values[names[0]] = colors[0];
    if (/series1/.test(label)) values.series1 = colors[0];
    if (/风险\s*\/\s*负向/.test(label)) values['风险 / 负向'] = colors[0];
  }
  for (const name of [
    'primary',
    'kpi',
    'accent',
    'bg',
    'surface',
    'textPrimary',
    'textMuted',
    'hairline',
    'series1',
    '风险 / 负向',
    'onPrimary',
    'onPrimaryMuted',
    'onAccent',
  ]) {
    if (!values[name]) errors.push(`missing palette role: ${name}`);
  }
  if (!rows.some(([label]) => label.includes('行高') && label.includes('字体')))
    errors.push('missing line-height/font palette row');
  for (const [role, bases] of [
    ['onPrimary', ['primary']],
    ['onPrimaryMuted', ['primary']],
    ['onAccent', ['accent']],
    ['textPrimary', ['bg', 'surface']],
    ['textMuted', ['bg', 'surface']],
  ]) {
    const color = values[role];
    if (!color) continue;
    for (const base of bases) {
      if (!values[base]) continue;
      const ratio = contrast(color, values[base]);
      if (ratio < 4.5) errors.push(`${role} on ${base}: ${ratio.toFixed(2)}:1 < 4.5:1`);
    }
    const row = rows.find(([label]) => label.includes(role));
    if (row && !/\d+(?:\.\d+)?:1/.test(row[1])) errors.push(`missing contrast declaration: ${role}`);
  }
  if (!section(markdown, '色板').includes('**系列**')) errors.push('missing series guidance');
  if (!section(markdown, '色板').includes('**压色文字**')) errors.push('missing on-color guidance');
  return values;
}

function tableRows(markdown) {
  const part = markdown.split('### 页型 → 首选格 + 备选格 + 布局约束')[1] ?? '';
  const rows = [];
  for (const line of part.split('\n')) {
    if (line.startsWith('## ')) break;
    if (!line.startsWith('|')) continue;
    const cells = line
      .split('|')
      .slice(1, -1)
      .map((s) => s.trim());
    if (cells.length === 4 && cells[0] !== '页型' && !/^[-: ]+$/.test(cells[0])) rows.push(cells);
  }
  return rows;
}

const WESTERN = new Set([
  'Microsoft YaHei',
  'MiSans',
  'Arial',
  'Calibri',
  'Cambria',
  'Georgia',
  'Times New Roman',
  'Segoe UI',
  'Segoe Print',
  'Consolas',
  'Courier New',
  'Tahoma',
  'Verdana',
  'Trebuchet MS',
  'Impact',
  'Arial Black',
  'Arial Narrow',
]);
const CHINESE = new Set(['MiSans', 'SimSun', 'KaiTi', 'Microsoft YaHei']);
const REQUIRED_FONT_ROLES = ['封面主标题', '内容主标题', '副标题', '正文', '数字', '栏目', '来源'];

function fonts(markdown, errors) {
  const part = section(markdown, '字体');
  if (!part) {
    errors.push('missing section: 字体');
    return;
  }
  const rows = part
    .split('\n')
    .filter((line) => line.startsWith('|'))
    .map((line) =>
      line
        .split('|')
        .slice(1, -1)
        .map((cell) => cell.trim()),
    );
  if (!rows.some((row) => row[0] === '用途' && row[1]?.includes('西文') && row[2]?.includes('中文')))
    errors.push('font table header missing');
  const data = rows.filter((row) => row.length >= 5 && row[0] !== '用途' && !/^[-: ]+$/.test(row[0]));
  for (const role of REQUIRED_FONT_ROLES)
    if (!data.some((row) => row[0].includes(role))) errors.push(`font role missing: ${role}`);
  const family = (value) =>
    value
      .replace(/[\x60*]/g, '')
      .split(/[（(,，/]/)[0]
      .trim();
  for (const [role, west, east] of data) {
    const w = family(west),
      e = family(east);
    if (/\b(?:Bold|Italic)\b/i.test(w) || /\b(?:Bold|Italic)\b/i.test(e))
      errors.push(`font family includes Bold/Italic: ${role}`);
    if (!WESTERN.has(w)) errors.push(`western font not allowed: ${role}: ${w}`);
    if (!CHINESE.has(e)) errors.push(`Chinese font not allowed: ${role}: ${e}`);
  }
}

/**
 * custom 档（模板中心上传 → 适配成预置形态）的附加断言。
 *
 * 整块按 id 前缀分档：17 套预置是出厂资产，没有"源页实测"这回事，
 * `pnpm check` 会对它们逐个跑 checkStyle，分档保证预置行为不变。
 */
export function customStyleErrors({ markdown, manifest, dir, assetDir, id }) {
  const errors = [];
  const sample = section(markdown, '成品样张');
  const chrome = section(markdown, '铬层');

  // 1) 全书占版纪律（模板包里已有、过去被丢弃的密度条款）
  const disciplinePart = sample.split('### 全书占版纪律')[1]?.split(/\n### /)[0] ?? '';
  if (!disciplinePart) errors.push('custom: 缺「### 全书占版纪律」小节');
  else if (disciplinePart.split('\n').filter((line) => line.startsWith('- ')).length < 3)
    errors.push('custom: 全书占版纪律不足 3 条');

  // 2) 九格中至少若干格带可执行的布局要点或禁止项
  const referencePart = sample.split('### 参考图')[1]?.split(/^### /m)[0] ?? '';
  const blocks = [...referencePart.matchAll(/^- 第\s*(\d+)\s*格[^\n]*\n((?: {2}- [^\n]*\n?)*)/gm)];
  const guided = blocks.filter(([, , body]) => /^ {2}- (布局要点|禁止项)：/m.test(body));
  if (guided.length < 3) errors.push(`custom: 九格中带布局要点/禁止项的不足 3 格（${guided.length}）`);

  // 3) 骨架分配与禁令
  if (!markdown.includes('### 内容页骨架分配')) errors.push('custom: 缺「### 内容页骨架分配」小节');
  if (!markdown.includes('不得新增第 10 种骨架')) errors.push('custom: 缺「不得新增第 10 种骨架」硬约束');
  if (!markdown.includes('同一格最多 2 次')) errors.push('custom: 缺「同一格最多 2 次」分配规则');

  // 4) 占版契约必须是该格源页实测，不得是贴到每一格的常数
  const cells = manifest?.chrome?.cells ?? [];
  const contentCells = cells.filter((cell) => Number(cell?.cell) >= 3);
  if (contentCells.length >= 5) {
    const measured = contentCells.filter((cell) => cell?.occupancy?.basis === 'source-page' && cell.occupancy.measured);
    if (measured.length !== contentCells.length)
      errors.push(`custom: ${contentCells.length - measured.length} 个内容格缺源页实测占版基准`);
    const inked = contentCells.filter((cell) => typeof cell?.occupancy?.minInkPct === 'number');
    if (inked.length !== contentCells.length)
      errors.push(`custom: ${contentCells.length - inked.length} 个内容格缺文本容器墨迹目标（minInkPct）`);
    const values = new Set(contentCells.map((cell) => cell?.occupancy?.minFillPct));
    if (values.size < 2) errors.push('custom: 内容格占版契约疑似同一个常数');
  }

  // 5) 外围字段：只发有证据的，另加一个规范化的页码位
  //
  // source 必须覆盖适配器真实会产出的全部证据强度：模板包实测（`header_furniture`）、
  // 包声明区（`editable_region`）、从源稿聚类派生的 `derived-from-source*`，以及按几何
  // 派生的 `derived-*`。早先只放行 `evidence` / `derived`，适配产物只要补出眉标或来源行
  // 就会报「缺 source 标记」——新证据越完整，反而越判不合格。
  const fields = manifest?.chrome?.fields ?? null;
  if (!fields) errors.push('custom: template.json 缺 chrome.fields（至少要规范化的页码位）');
  else {
    for (const [key, field] of Object.entries(fields)) {
      if (!['section', 'source', 'page'].includes(key)) errors.push(`custom: 未知外围字段 ${key}`);
      const source = field?.source;
      if (!isFieldSourceMark(source)) {
        errors.push(
          source === undefined
            ? `custom: 外围字段 ${key} 缺 source 标记`
            : `custom: 外围字段 ${key} 的 source「${source}」不在允许集合（evidence / header_furniture / editable_region / derived / derived-*）`,
        );
      }
    }
    // 页码单一来源：要么发 `[PAGE]` 槽（source=derived），要么明确交给母版活页码
    // （`chrome.pageNumberSource: 'master-slidenum'`）。后者的适配器会**故意**不写
    // fields.page（否则同一页出现两个号），硬门禁不能反过来要求它必须存在。
    if (!fields.page) {
      if (manifest?.chrome?.pageNumberSource !== 'master-slidenum')
        errors.push(
          'custom: 缺规范化页码字段 page（页码由母版 slidenum 提供时，须在 chrome.pageNumberSource 标 master-slidenum）',
        );
    } else if (fields.page.source !== 'derived') errors.push('custom: 页码字段应为 derived');
  }

  // 6) 清理规则（署名框 / 空文本框 / 宿主 AI 标识）
  if (!chrome.includes('不得复制源稿的署名')) errors.push('custom: 铬层缺「不得复制源稿署名/版权文本框」清理规则');
  if (!chrome.includes('AI生成')) errors.push('custom: 铬层缺「AI生成」标识处置规则');

  // 6b) 数据页配方与文本容器收口（G2/G3）：有图表时怎么填满版面，必须写清
  const recipePart = sample.split('### 数据页配方')[1]?.split(/^### /m)[0] ?? '';
  if (!recipePart) errors.push('custom: 缺「### 数据页配方」小节');
  else if (recipePart.split('\n').filter((line) => line.startsWith('- 配方 ')).length < 2)
    errors.push('custom: 数据页配方不足 2 条');
  if (!markdown.includes('### 文本容器收口')) errors.push('custom: 缺「### 文本容器收口」小节');
  if (!markdown.includes('卡高跟随内容')) errors.push('custom: 缺「卡高跟随内容」收口规则');
  if (!markdown.includes('全本清零')) errors.push('custom: 缺「空容器全本清零」规则');

  // 7) 骨架多样性：必须留痕；低多样性必须如实声明
  const diversity = manifest?.chrome?.diversity ?? null;
  if (!diversity || typeof diversity.distinctSkeletons !== 'number') {
    errors.push('custom: template.json 缺 chrome.diversity（骨架多样性度量）');
  } else if (diversity.distinctSkeletons < 4 && !markdown.includes('版式多样性')) {
    errors.push('custom: 骨架多样性低但人格文件没有多样性声明');
  }

  // 7b) 合成骨架变体：有就必须写清并逐条标记「（合成）」
  const variants = manifest?.chrome?.skeletonVariants ?? [];
  if (variants.length) {
    if (!markdown.includes('### 骨架变体（合成）'))
      errors.push('custom: 有合成骨架变体但人格文件缺「### 骨架变体（合成）」小节');
    for (const variant of variants) {
      if (!markdown.includes(variant.label)) errors.push(`custom: 合成变体未写进人格文件：${variant.label}`);
      if (variant.synthetic !== true) errors.push(`custom: 合成变体缺 synthetic 标记：${variant.id}`);
    }
  }

  // 7c) 书挡页背景验收（多候选选页的结果必须留痕）
  const rolePages = manifest?.chrome?.rolePages ?? {};
  const bookendVerification = manifest?.chrome?.bookendVerification ?? {};
  for (const role of Object.keys(rolePages)) {
    if (role === 'content') continue;
    const entry = bookendVerification[role];
    if (!entry) errors.push(`custom: 书挡角色 ${role} 缺背景验收记录`);
    else if (typeof entry.effectivePct !== 'number') errors.push(`custom: 书挡角色 ${role} 的验收记录缺 effectivePct`);
  }

  // 8) 风格权威落位登记
  const styleDoc = manifest?.chrome?.styleDoc ?? null;
  if (!styleDoc) errors.push('custom: template.json 缺 chrome.styleDoc（人格文件落位登记）');
  else {
    const base = styleDoc.relativeTo === 'style-dir' ? assetDir : dir;
    const docPath = join(base, styleDoc.file ?? `${id}.md`);
    if (!existsSync(docPath)) errors.push(`custom: styleDoc 指向的人格文件不存在：${docPath}`);
    else if (styleDoc.sha256 && sha256(readFileSync(docPath)) !== styleDoc.sha256)
      errors.push('custom: styleDoc sha256 与人格文件不符');
  }
  return errors;
}

export function checkStyle(path) {
  const file = resolve(path);
  const dir = dirname(file);
  const id = basename(file, '.md');
  const assetDir = join(dir, id);
  const manifestPath = join(assetDir, 'template.json');
  const manifest = existsSync(manifestPath) ? readJson(manifestPath) : null;
  const markdown = readFileSync(file, 'utf8').replace(/\r\n/g, '\n');
  const errors = [];
  for (const forbidden of ['P2 家具', 'fork 克隆', 'chrome-ops']) {
    if (markdown.includes(forbidden)) errors.push(`forbidden legacy chrome wording: ${forbidden}`);
  }
  if (!markdown.startsWith('# ') || !markdown.split('\n')[0].includes(`\`${id}\``))
    errors.push('title must include the style id');
  if (!markdown.includes('权威') || !markdown.includes('用户显式要求')) errors.push('missing authority statement');
  for (const heading of ['铁律', '起手', '色板', '成品样张', '铬层']) {
    if (!section(markdown, heading)) errors.push(`missing section: ${heading}`);
  }
  fonts(markdown, errors);
  const laws = section(markdown, '铁律')
    .split('\n')
    .filter((line) => line.startsWith('- '));
  if (laws.length < 3 || laws.length > 5) errors.push(`expected 3-5 iron laws, got ${laws.length}`);
  const start = section(markdown, '起手');
  for (const word of [
    '封面主标题',
    '内容主标题',
    '副标题',
    'KPI',
    '正文',
    '表格',
    '来源',
    '数据卡',
    '封面',
    '内容铬层',
  ]) {
    if (!start.includes(word)) errors.push(`start guidance missing: ${word}`);
  }
  if (!/中文回退|思源|Noto Sans CJK SC|微软雅黑/.test(start)) errors.push('font stack needs Chinese fallback');
  palette(markdown, errors);
  const sample = section(markdown, '成品样张');
  if (!sample.includes('### 参考图')) errors.push('missing reference-image subsection');
  if (!sample.includes('### 页型 → 首选格 + 备选格 + 布局约束')) errors.push('missing page-type table subsection');
  if (!sample.includes('样张只定骨架') || !sample.includes('同一格通常最多用 2 次') || !sample.includes('超额复用'))
    errors.push('missing shared sampling/allocation guidance');
  const referencePart = sample.split('### 参考图')[1]?.split('### 页型')[0] ?? '';
  const entries = [...referencePart.matchAll(/^- 第\s*(\d+)\s*格(?:（页\s*[^）\s]+）)?：/gm)].map((match) =>
    Number(match[1]),
  );
  if (entries.length !== 9) errors.push(`reference cell count ${entries.length} != sheet cell count 9`);
  for (let cell = 1; cell <= 9; cell++)
    if (entries[cell - 1] !== cell) errors.push(`reference cells must be continuous from 1: expected ${cell}`);
  const rows = tableRows(markdown);
  const tablePart = sample.split('### 页型 → 首选格 + 备选格 + 布局约束')[1] ?? '';
  if (!tablePart.includes('| 页型 | 首选格 | 备选格 | 布局约束 |') || !tablePart.includes('| --- | --- | --- | --- |'))
    errors.push('page-type table header or separator is missing');
  for (const type of TYPES) if (!rows.some(([name]) => name === type)) errors.push(`missing page type: ${type}`);
  const used = new Set();
  for (const [type, first, second] of rows) {
    const f = [...first.matchAll(/第\s*(\d+)\s*格/g)].map((match) => Number(match[1]));
    const s = [...second.matchAll(/第\s*(\d+)\s*格/g)].map((match) => Number(match[1]));
    const fixedEnd = ['封面', '结束'].includes(type);
    if (f.length !== 1 || (!fixedEnd && s.length !== 1)) errors.push(`invalid cell choice: ${type}`);
    if (fixedEnd && second !== '—') errors.push(`cover/closing alternate must be —: ${type}`);
    if (!fixedEnd && f[0] === s[0]) errors.push(`same first/alternate cell: ${type}`);
    for (const cell of [...f, ...s]) {
      if (cell < 1 || cell > 9) errors.push(`cell ${cell} does not exist: ${type}`);
      if (cell >= 3) used.add(cell);
    }
    if (!fixedEnd && (f[0] < 3 || f[0] > 9 || s[0] < 3 || s[0] > 9))
      errors.push(`content page type must use content cells: ${type}`);
  }
  for (let cell = 3; cell <= 9; cell++) if (!used.has(cell)) errors.push(`content cell ${cell} is unused`);
  if (!sample.includes('格号按左到右、上到下')) errors.push('missing cell order');
  if (!sample.includes('{skill_root}/pptx-craft/')) errors.push('reference path must use {skill_root}/pptx-craft/');
  const chrome = section(markdown, '铬层');
  if (
    !chrome.includes('template.pptx') ||
    !chrome.includes('chrome.contentRegion') ||
    !chrome.includes('chrome.fields') ||
    !/页码.*用户点名|用户点名.*页码/.test(chrome)
  )
    errors.push('incomplete chrome instructions');
  if (!manifest) errors.push('native chrome template.json is missing');
  else {
    if (manifest.category !== 'preset' || manifest.style !== undefined)
      errors.push('manifest must be a preset without style declaration');
    if (manifest.id !== id) errors.push('manifest id differs from style id');
    const pptx = join(assetDir, 'template.pptx');
    if (!existsSync(pptx)) errors.push('native chrome template.pptx is missing');
    else if (manifest.chrome?.sha256 && sha256(readFileSync(pptx)) !== manifest.chrome.sha256)
      errors.push('chrome hash differs from template.json');
    for (const field of Object.values(manifest.chrome?.fields ?? {}))
      if (!chrome.includes(field.placeholder)) errors.push(`chrome field not documented: ${field.placeholder}`);
    if (!existsSync(join(assetDir, 'preview/sheet.png'))) errors.push('composite sheet is missing');
    // 预览图必须**注册过**才能算过闸：只看文件是否存在，会放过「手工塞一张图进 preview/」
    // ——真实会话正是用一张手补的 chrome.png 让这里变绿的。
    const previewPath = join(assetDir, manifest.chrome?.preview?.file ?? 'preview/chrome.png');
    if (!existsSync(previewPath)) errors.push('chrome preview is missing');
    else if (!manifest.chrome?.preview?.sha256) {
      errors.push(
        'chrome preview is not registered in template.json (missing sha256); re-run render_chrome_preview.py or the adapter',
      );
    } else if (sha256(readFileSync(previewPath)) !== manifest.chrome.preview.sha256) {
      errors.push('chrome preview hash differs from template.json');
    }
  }
  if (id.startsWith('custom-')) {
    for (const error of customStyleErrors({ markdown, manifest, dir, assetDir, id })) errors.push(error);
  }
  return { id, path: file, errors };
}

// 两侧都取 realpath 再比：经 `.claude/skills` 软链调用时 import.meta.url 是真路径、argv[1] 是软链，
// 直接比会失配 → 硬闸静默空转并以 0 退出。
const isDirectRun = (() => {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
})();

if (isDirectRun) {
  const paths = process.argv.slice(2);
  if (paths.includes('--help')) {
    console.log('Usage: check-style.mjs [preset-style.md ...]');
    process.exit(0);
  }
  const files = paths.length
    ? paths
    : readdirSync(join(SKILL_ROOT, 'references/styles'))
        .filter((name) => name.endsWith('.md') && !['user-style.md', 'style-authoring-guide.md'].includes(name))
        .map((name) => join(SKILL_ROOT, 'references/styles', name));
  let failed = false;
  for (const file of files) {
    const result = checkStyle(file);
    if (result.errors.length) {
      failed = true;
      console.log(`${result.id}: FAIL (${result.errors.length})`);
      for (const error of result.errors) console.log(`  - ${error}`);
    } else console.log(`${result.id}: PASS`);
  }
  if (failed) process.exitCode = 1;
}
