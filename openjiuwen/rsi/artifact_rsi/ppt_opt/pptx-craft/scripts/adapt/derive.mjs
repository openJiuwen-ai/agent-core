import { bestOn, contrast, ensureContrast, hue, luminance, mix, saturation } from './color.mjs';

/**
 * 适配器纯函数层：色板 / 字阶 / 字体映射 / 页型表 / 九格选格。
 *
 * 这些函数只做确定性派生，不做视觉判断：视觉相关的结论（第 k 格骨架描述）
 * 宁可标注“由结构事实生成、未做视觉复核”，也不臆造。
 */

// ── 字体映射 ────────────────────────────────────────────────────────────
export const WESTERN_ALLOWED = [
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
];
export const CHINESE_ALLOWED = ['MiSans', 'SimSun', 'KaiTi', 'Microsoft YaHei'];

/** 去掉 Light/Semibold 等权重后缀，保留基础族名。 */
export function baseFamily(family) {
  return (
    String(family ?? '')
      .replace(/\b(Light|SemiLight|Regular|Medium|SemiBold|ExtraBold|UltraLight|Thin|Black|Heavy|Book)\b/gi, '')
      .trim() || 'Calibri'
  );
}

const WESTERN_ALIAS = {
  Calibri: 'Calibri',
  Arial: 'Arial',
  Helvetica: 'Arial',
  ArialMT: 'Arial',
  'Times New Roman': 'Times New Roman',
  Georgia: 'Georgia',
  Cambria: 'Cambria',
  'Segoe UI': 'Segoe UI',
  Tahoma: 'Tahoma',
  Verdana: 'Verdana',
  'Trebuchet MS': 'Trebuchet MS',
  Consolas: 'Consolas',
  'Courier New': 'Courier New',
  MiSans: 'MiSans',
  'Microsoft YaHei': 'Microsoft YaHei',
};

/**
 * 把模板包里的字体映射到白名单族名。
 * 中文族名一律落到 MiSans（模板包最常出现的是 MiSans / 思源系）。
 */
export function mapFont(family, lang) {
  const base = baseFamily(family);
  const allowed = lang === 'east' ? CHINESE_ALLOWED : WESTERN_ALLOWED;
  if (allowed.includes(base)) return { family: base, mapped: false };
  if (lang === 'east') return { family: 'MiSans', mapped: true };
  const alias = WESTERN_ALIAS[base];
  if (alias) return { family: alias, mapped: alias !== base };
  return { family: 'Calibri', mapped: true };
}

// ── 字号归一 ────────────────────────────────────────────────────────────
export const FLOOR_BODY_PX = 13.3;
export const FLOOR_NOTE_PX = 12;

/**
 * 把模板包的字阶抬到下游运行期地板，保留原始比例（统一缩放 + 逐项地板）。
 * 返回 { scale, roles: [{ role, rawPx, px }] }。
 */
export function normalizeScale(entries) {
  const body = entries.find((e) => e.role === '正文');
  const scale = body && body.px > 0 ? Math.max(1, FLOOR_BODY_PX / body.px) : 1;
  const roles = entries.map((e) => {
    const floor = e.role === '来源' || e.role === '注释' ? FLOOR_NOTE_PX : e.role === '正文' ? FLOOR_BODY_PX : 0;
    const px = Math.max(floor, Math.round(e.px * scale * 10) / 10);
    return { ...e, rawPx: e.px, px };
  });
  return { scale, roles };
}

// ── 色板派生 ────────────────────────────────────────────────────────────
const REQUIRED_ROLES = [
  'primary',
  'kpi',
  'accent',
  'bg',
  'surface',
  'textPrimary',
  'textMuted',
  'hairline',
  'series1',
  'series2',
  'series3',
  'series4',
  'series5',
  'series6',
  '风险 / 负向',
  'onPrimary',
  'onPrimaryMuted',
  'onAccent',
];

function pickSeries(allowed, seed, count) {
  const pool = allowed
    .map((hex) => ({ hex, s: saturation(hex), l: luminance(hex) }))
    .filter((c) => c.s >= 0.35 && c.l > 0.03 && c.l < 0.85)
    .sort((a, b) => b.s - a.s);
  const out = [seed];
  for (const cand of pool) {
    if (out.length >= count) break;
    if (out.some((h) => contrast(h, cand.hex) < 1.25 && hue(h) === hue(cand.hex))) continue;
    const far = out.every(
      (h) => Math.min(Math.abs(hue(h) - hue(cand.hex)), 360 - Math.abs(hue(h) - hue(cand.hex))) > 28,
    );
    if (far) out.push(cand.hex);
  }
  for (const cand of pool) {
    if (out.length >= count) break;
    if (!out.includes(cand.hex)) out.push(cand.hex);
  }
  while (out.length < count) out.push(out[out.length % Math.max(1, out.length - 1)] ?? seed);
  return out.slice(0, count);
}

/**
 * 从 template-spec.json 派生预置形态的色板。
 * 优先使用模板包已有的语义映射（semantic_roles / semantic），只在缺角色时派生，
 * 不按面积重新映射已有角色。
 */
export function derivePalette(spec) {
  const colors = spec.colors ?? {};
  const semantic = colors.semantic ?? {};
  const allowed = (colors.allowed ?? []).filter((h) => /^#[0-9A-Fa-f]{6}$/.test(h)).map((h) => h.toUpperCase());
  const _facts = colors.fact_tokens ?? spec.fact_registry?.tokens ?? [];
  const notes = [];

  const primary = (colors.primary ?? semantic.title ?? '#333333').toUpperCase();
  const bg = (colors.background ?? '#FFFFFF').toUpperCase();
  const accent = (semantic.accent_primary ?? semantic.accent_secondary ?? primary).toUpperCase();
  let textPrimary = ensureContrast((semantic.text_primary ?? colors.text ?? primary).toUpperCase(), bg, 4.5);

  // surface：allowed 里比 bg 略深/略浅、接近白的中性色；没有就按 bg 微调
  const neutrals = allowed
    .filter((h) => saturation(h) <= 0.12 && contrast(h, bg) > 1.03 && contrast(h, bg) < 1.6)
    .sort((a, b) => contrast(a, bg) - contrast(b, bg));
  const surface = neutrals[0] ?? mix(bg, luminance(bg) > 0.5 ? '#000000' : '#FFFFFF', 0.04);
  if (!neutrals.length) notes.push('surface 由 bg 微调派生（allowed 中无合适中性色）');

  const rawMuted = (colors.text_palette ?? []).find((t) => /secondary|muted/i.test(t.role ?? ''))?.hex?.toUpperCase();
  let textMuted = ensureContrast(rawMuted ?? mix(textPrimary, bg, 0.35), bg, 4.5);
  if (rawMuted && contrast(rawMuted, bg) < 4.5)
    notes.push(`textMuted 原值 ${rawMuted} 对比度不足，已加深至 ${textMuted}`);
  // textMuted 必须同时在 surface 上达标：surface 可能比 bg 更暗（如近白暖灰），
  // 只对 bg 达标会让 textMuted/surface 掉到 4.5 以下并被下游对比度门禁拦下。
  if (contrast(textMuted, surface) < 4.5) {
    const lifted = ensureContrast(textMuted, surface, 4.5);
    notes.push(`textMuted 对 surface ${surface} 对比度不足，已加深至 ${lifted}`);
    textMuted = lifted;
  }
  // textPrimary 同理：只对 bg 达标时，surface 若比 bg 更接近文字亮度，会把 textPrimary/surface
  // 压到 4.5 以下并被下游对比度门禁拦下（实测出现 4.31）。这里与 textMuted 同口径兜底。
  if (contrast(textPrimary, surface) < 4.5) {
    const lifted = ensureContrast(textPrimary, surface, 4.5);
    notes.push(`textPrimary 对 surface ${surface} 对比度不足，已调整至 ${lifted}`);
    textPrimary = lifted;
  }

  const hairline =
    allowed
      .filter((h) => saturation(h) <= 0.15 && contrast(h, bg) >= 1.15 && contrast(h, bg) <= 2.2)
      .sort((a, b) => contrast(b, bg) - contrast(a, bg))[0] ?? mix(bg, '#9A9A9A', 0.28);

  const kpi = (semantic.kpi ?? accent).toUpperCase();
  const series = pickSeries(allowed, accent, 6);
  const redBand = allowed.filter((h) => {
    const hu = hue(h);
    return (hu >= 345 || hu <= 8) && saturation(h) >= 0.5;
  });
  const riskRaw = redBand.sort((a, b) => saturation(b) - saturation(a))[0] ?? '#FB2C36';
  const negative = ensureContrast(mix(riskRaw, '#000000', 0.45), bg, 4.5);

  const onPrimary = bestOn(primary);
  const onPrimaryMuted = ensureContrast(mix(primary, onPrimary, 0.45), primary, 4.5, onPrimary);
  const onAccent = bestOn(accent);

  const values = {
    primary,
    kpi,
    accent,
    bg,
    surface,
    textPrimary,
    textMuted,
    hairline,
    series1: series[0],
    series2: series[1],
    series3: series[2],
    series4: series[3],
    series5: series[4],
    series6: series[5],
    negative,
    onPrimary,
    onPrimaryMuted,
    onAccent,
  };
  const missing = REQUIRED_ROLES.filter((r) => !values[r === '风险 / 负向' ? 'negative' : r]);
  if (missing.length) throw new Error(`色板派生缺少角色: ${missing.join(', ')}`);

  const checks = [
    ['onPrimary', 'primary'],
    ['onPrimaryMuted', 'primary'],
    ['onAccent', 'accent'],
    ['textPrimary', 'bg'],
    ['textPrimary', 'surface'],
    ['textMuted', 'bg'],
    ['textMuted', 'surface'],
  ].map(([fg, bgRole]) => {
    const a =
      fg === 'onPrimary'
        ? onPrimary
        : fg === 'onPrimaryMuted'
          ? onPrimaryMuted
          : fg === 'onAccent'
            ? onAccent
            : values[fg];
    const ratio = contrast(a, values[bgRole]);
    return { fg, bg: bgRole, ratio };
  });
  const failed = checks.filter((c) => c.ratio < 4.5);
  if (failed.length)
    throw new Error(`色板对比度不达标: ${failed.map((f) => `${f.fg}/${f.bg}=${f.ratio.toFixed(2)}`).join(', ')}`);

  return { values, checks, notes };
}

// ── 页型表 ──────────────────────────────────────────────────────────────
export const PAGE_TYPES = [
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

/**
 * 页型 → 首选格 / 备选格。约束（与 check-style.mjs 一致）：
 * 封面/结束用第 1/2 格且备选为 —；内容页型两格不同且都落在 3–9；3–9 每格至少被引用一次。
 *
 * 有 layout_library 证据时用它决定首选格，否则退到默认分配表。
 */
export function derivePageTypeTable(layoutLibrary = [], cellPage = new Map()) {
  const byType = new Map();
  for (const layout of layoutLibrary) {
    const t = String(layout.semantic_type ?? '');
    if (!byType.has(t)) byType.set(t, []);
    byType.get(t).push(layout);
  }
  const cellOfSourcePage = (page) => {
    for (const [cell, p] of cellPage.entries()) if (p === page) return cell;
    return null;
  };
  const firstCell = (type) => {
    const hit = (byType.get(type) ?? []).map((l) => cellOfSourcePage(l.source_slide)).find(Boolean);
    return hit ?? null;
  };

  const semanticToPageType = {
    data_dominant: '数据对比/趋势',
    structure_split: '分层/架构',
    multi_block: '多图表组合看板/构成趋势',
    parallel: '关系网络/协同枢纽',
    data_led: '指标焦点/大数字',
    comparison_led: '矩阵/评分',
    process_led: '流程/路径',
    case_led: '文字要点/论证',
  };

  const defaults = {
    '数据对比/趋势': [6, 8],
    '流程/路径': [3, 4],
    '矩阵/评分': [5, 9],
    '分层/架构': [4, 7],
    '指标焦点/大数字': [9, 6],
    '关系网络/协同枢纽': [7, 4],
    '多图表组合看板/构成趋势': [8, 6],
    '文字要点/论证': [6, 3],
  };
  const rows = [];
  const used = new Set();
  for (const [sem, pageType] of Object.entries(semanticToPageType)) {
    const c = firstCell(sem);
    if (c !== null && c >= 3 && c <= 9 && defaults[pageType][0] !== c) {
      const alt = defaults[pageType][0] === c ? defaults[pageType][1] : defaults[pageType][0];
      defaults[pageType] = [c, alt === c ? (c === 9 ? 8 : c + 1) : alt];
    }
  }
  for (const type of PAGE_TYPES) {
    if (type === '封面') {
      rows.push({ type, first: 1, second: null });
      used.add(1);
      continue;
    }
    if (type === '结束') {
      rows.push({ type, first: 2, second: null });
      used.add(2);
      continue;
    }
    const [f, s] = defaults[type];
    rows.push({ type, first: f, second: s });
    used.add(f);
    used.add(s);
  }
  const unused = [3, 4, 5, 6, 7, 8, 9].filter((c) => !used.has(c));
  if (unused.length) {
    // 把未引用的内容格挂到某个内容页型的备选位上，保证 3–9 全覆盖
    let i = 0;
    for (const row of rows) {
      if (i >= unused.length) break;
      if (row.second === null) continue;
      row.second = unused[i++];
    }
  }
  // 补引用改写的是 row.second，所以把它同步回 used——下面的「未被任何页型引用」检查读的
  // 就是这个集合，不同步的话，一旦补引用真的生效，它刚补上的格子会被立刻误报为未引用。
  // 按当前 defaults 这段补引用不可达：firstCell 重映射把每条 row 换成 [c, 旧 first]，而八个
  // 旧 first 恰好覆盖 3..9，故 unused 恒为空（20 万次组合暴力验证未见告警）。留作防御性
  // 不变量——若将来 defaults 让两条 row 共用同一个 first，这里就是唯一的兜底。
  for (const row of rows) {
    if (row.second !== null) used.add(row.second);
  }
  const problems = [];
  for (const row of rows) {
    if (row.second === null) {
      if (!['封面', '结束'].includes(row.type)) problems.push(`${row.type} 缺备选格`);
      continue;
    }
    if (row.first === row.second) problems.push(`${row.type} 首选与备选相同`);
    if (row.first < 3 || row.first > 9 || row.second < 3 || row.second > 9) problems.push(`${row.type} 内容格越界`);
  }
  for (let c = 3; c <= 9; c++) if (!used.has(c)) problems.push(`第 ${c} 格未被任何页型引用`);
  return { rows, problems };
}
