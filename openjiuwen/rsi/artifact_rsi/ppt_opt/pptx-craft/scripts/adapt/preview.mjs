/**
 * A4：九格样张的选格与描述。
 *
 * 选格与描述都由**结构事实**驱动（内容容器数 / 文本件数 / 背景层数 / layout_library 语义），
 * 不做视觉判断。check-style.mjs 要求第 3–9 格每格至少被页型表引用一次，
 * 这里保证给出 9 格（1 封面、2 结束、3–9 内容母版），内容格优先取 content 角色页。
 *
 * 除骨架外，这里还把模板包里**已经算好却一直被丢弃**的布局指导（信息关系 / 槽位结构 /
 * 选择规则 / 布局要点 / 禁止项）一并带出：人格文件据此给出可执行约束，而不是只给几何。
 */
import { policyOf } from './chrome.mjs';

function classificationCounts(spec, page) {
  const counts = {};
  for (const e of policyOf(spec, page)) counts[e.classification] = (counts[e.classification] ?? 0) + 1;
  return counts;
}

function describeCell(spec, page, cell) {
  const role = (spec.page_appearance?.pages ?? []).find((p) => p.page === page)?.resolved_role ?? 'content';
  const counts = classificationCounts(spec, page);
  const containers = policyOf(spec, page).filter((e) => e.classification === 'content_container');
  const box = containers.length
    ? containers.reduce(
        (acc, e) => ({
          x: Math.min(acc.x, e.bbox_pct.x),
          y: Math.min(acc.y, e.bbox_pct.y),
          r: Math.max(acc.r, e.bbox_pct.x + e.bbox_pct.w),
          b: Math.max(acc.b, e.bbox_pct.y + e.bbox_pct.h),
        }),
        { x: 100, y: 100, r: 0, b: 0 },
      )
    : null;
  const layout = role === 'content' ? (spec.layout_library ?? []).find((l) => l.source_slide === page) : null;
  const bits = [];
  if (layout?.semantic_type) bits.push(`版面关系：${layout.semantic_type}`);
  if (box) bits.push(`主区 ${Math.round((box.r - box.x) * 10) / 10}%×${Math.round((box.b - box.y) * 10) / 10}%`);
  bits.push(
    `结构：${containers.length} 个内容容器 / ${counts.text_component ?? 0} 个文本件 / ${counts.fixed_background ?? 0} 个背景层`,
  );
  if ((spec.page_appearance?.variants ?? []).find((v) => v.page_role === role)?.layers?.some((l) => l.kind === 'image'))
    bits.push('整页实景底 + 遮罩');
  return `按本页骨架重建（第 ${cell} 格）。${bits.join('；')}。`;
}

/** 该源页在 layout_library 里的条目，原样搬运不做解释；封面/结束页没有则为 null。 */
export function layoutForPage(spec, page) {
  const entry = (spec.layout_library ?? []).find((item) => item.source_slide === page) ?? null;
  if (!entry) return null;
  return {
    id: entry.id ?? null,
    source: entry.source ?? null,
    semanticType: entry.semantic_type ?? null,
    scenario: entry.content_scenario ?? null,
    relation: entry.information_relation ?? null,
    slots: entry.slot_structure ?? [],
    rule: entry.selection_rule ?? null,
    points: entry.layout_points ?? [],
    avoid: entry.avoid_rules ?? [],
  };
}

/**
 * 全书占版纪律：模板包里只有内置通用版式带完整的布局要点与禁止项，而它们恰好
 * 就是"卡片被拉大、内容被拉稀"这类问题的对症条款，所以按语义去重后汇总成一段。
 */
export function collectDensityDiscipline(spec, max = 6) {
  const builtin = (spec.layout_library ?? []).filter((item) => item.source === 'builtin');
  const pool = [
    ...builtin.flatMap((item) => item.layout_points ?? []),
    ...builtin.flatMap((item) => item.avoid_rules ?? []),
  ];
  const seen = new Set();
  const out = [];
  for (const line of pool) {
    const text = String(line).trim();
    if (!text) continue;
    const key = text.replace(/\s+/g, '').slice(0, 40);
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(text);
    if (out.length >= max) break;
  }
  return out;
}

/**
 * 骨架签名与多样性度量。
 *
 * 只按"骨架形状"判定：顶层块数 / 列锚点数 / 是否有强调卡。源稿内容页常常只是同一个两栏
 * 骨架的微变体（本案例 9 个 cell 全部是 panel×N + accent-card、2 列锚点），签名相同即同构，
 * 与"这页放了什么数据"无关。
 */
export function skeletonSignature(cell) {
  const blocks = cell?.skeleton?.blocks ?? [];
  const top = blocks.filter((block) => block.parent === null || block.parent === undefined);
  if (!top.length) return 'empty';
  return JSON.stringify([
    top.length,
    new Set(top.map((block) => Math.round((block.box?.[0] ?? 0) / 24))).size,
    top.some((block) => block.role === 'accent-card') ? 'accent' : 'plain',
  ]);
}

/** 内容格（第 3 格起）的骨架多样性；`threshold` 以下判 low（同质化风险高）。 */
export function analyzeDiversity(cells, threshold = 4) {
  const groups = new Map();
  for (const cell of cells) {
    if (!cell || Number(cell.cell) < 3 || !cell.skeleton) continue;
    const key = skeletonSignature(cell);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(cell.cell);
  }
  const groupList = [...groups.values()];
  return {
    contentPages: cells.filter((cell) => cell && Number(cell.cell) >= 3).length,
    distinctSkeletons: groupList.length,
    level: groupList.length >= threshold ? 'ok' : 'low',
    groups: groupList,
  };
}

/**
 * 规划九格：先按结构签名去重挑多样骨架，再用未入选内容页补足。
 * 返回 { cellPages, cells }，cellPages[i] ↔ 第 i+1 格。
 */
export function planCells(spec) {
  const variants = spec.page_appearance?.variants ?? [];
  const pages = spec.page_appearance?.pages ?? [];
  if (!pages.length) throw new Error('template-spec.json 缺少 page_appearance.pages，无法规划九格样张');
  const cover = variants.find((v) => v.page_role === 'cover')?.source_pages?.[0] ?? 1;
  const closing = variants.find((v) => v.page_role === 'closing')?.source_pages?.[0] ?? pages.at(-1).page;
  const contentPages = pages.filter((p) => p.resolved_role === 'content').map((p) => p.page);
  const signature = (page) => JSON.stringify(classificationCounts(spec, page));
  const picked = [...new Set(contentPages.map(signature))]
    .map((sig) => contentPages.find((p) => signature(p) === sig))
    .filter((p) => p !== undefined);
  // 页型表与 check-style 都按固定 9 格（3–9 为内容格）引用；内容页不足 7 页时循环复用，
  // 否则第 8/9 格悬空，适配必挂。没有 content 角色页时退到封面/结束以外的任意页。
  let pool = [...picked, ...contentPages.filter((p) => !picked.includes(p))];
  if (!pool.length) pool = pages.map((p) => p.page).filter((p) => p !== cover && p !== closing);
  if (!pool.length) throw new Error('模板包没有封面/结束以外的源页，无法规划第 3–9 内容格');
  const cellPages = [cover, closing, ...Array.from({ length: 7 }, (_, i) => pool[i % pool.length])];
  return {
    cellPages,
    cells: cellPages.map((page, i) => ({
      cell: i + 1,
      page,
      text: describeCell(spec, page, i + 1),
      layout: layoutForPage(spec, page),
    })),
  };
}
