/**
 * 确定性校验 + 兜底补位（纯函数，无 I/O）
 * 由 stepD-finalize.js 装配调用。
 */
import { basename } from 'node:path';
import { calculateRelevance } from './relevance-engine.js';
import { VALIDATION_CONFIG } from './image-config.js';
import type {
  FallbackValidationOptions,
  ImageEntry,
  ImageUsage,
  PageImageMap,
  PageInfoEntry,
  PageInfoMap,
  ResolutionFloor,
  ResolutionValidationOptions,
  ValidateAndFillInput,
  ValidationReport,
  ValidationResult,
  WarningValidationOptions
} from './types.js';

export function physicalId(img: ImageEntry): string {
  return img.originalPath || img.sourceUrl || img.path || '';
}

export function fileLabel(img: ImageEntry): string {
  return img.filename || basename(img.path || img.originalPath || img.sourceUrl || '');
}

export function usageForPage(pageInfoEntry: PageInfoEntry | undefined, pageNum: number): ImageUsage {
  const t = pageInfoEntry?.type;
  if (t === 'cover' || t === 'chapter' || pageNum === 1) return 'cover';
  return 'content';
}

function pageKeys(map: PageImageMap): string[] {
  return Object.keys(map).filter(k => k !== 'metadata');
}
function sortedPageKeys(map: PageImageMap): string[] {
  return pageKeys(map).sort((a, b) => parseInt(a) - parseInt(b));
}

export function isForbiddenPage(info: PageInfoEntry | undefined): boolean {
  return info?.imageMode === 'forbidden';
}

/** Lower rank wins: local -> Wikimedia Commons -> legacy network -> AI. */
export function sourceRank(image: ImageEntry): number {
  if (image.type === 'local') return 0;
  if (image.type === 'wikimedia') return 1;
  if (image.type === 'network') return 2;
  return 3;
}

function desiredRequirementText(info: PageInfoEntry | undefined): string {
  return info?.userPrompt || info?.content || info?.imageStyle || info?.colorTone || 'desired image requirement';
}

function ensureRequirementPageSlots(pageImageMap: PageImageMap, pageInfo: PageInfoMap): PageImageMap {
  for (const [key, info] of Object.entries(pageInfo || {})) {
    if (info?.imageMode !== 'desired') continue;
    if ((info.needCount || 0) <= 0) continue;
    if (!Array.isArray(pageImageMap[key])) pageImageMap[key] = [];
  }
  return pageImageMap;
}

export function applyForbiddenPages(
  pageImageMap: PageImageMap,
  pageInfo: PageInfoMap,
  report: ValidationReport
): PageImageMap {
  for (const key of sortedPageKeys(pageImageMap)) {
    if (!isForbiddenPage(pageInfo[key])) continue;
    const removed = pageImageMap[key] || [];
    for (const img of removed) {
      report.dropped.push({
        page: parseInt(key), file: fileLabel(img), rule: 'forbidden-page',
        reason: 'user requested no content image on this page'
      });
    }
    pageImageMap[key] = [];
  }
  return pageImageMap;
}

export function collectDegradedRequirements(
  pageImageMap: PageImageMap,
  pageInfo: PageInfoMap,
  report: ValidationReport
): ValidationReport['degradedRequirements'] {
  for (const [key, info] of Object.entries(pageInfo || {})) {
    if (info?.imageMode !== 'desired') continue;
    const expected = Math.max(0, info.needCount || 0);
    if (expected <= 0) continue;
    const got = Array.isArray(pageImageMap[key]) ? pageImageMap[key].length : 0;
    if (got >= expected) continue;
    report.degradedRequirements.push({
      page: parseInt(key),
      mode: 'desired',
      requested: desiredRequirementText(info),
      reason: 'no_available_source',
      expected,
      got,
      fallback: 'render_without_content_image'
    });
  }
  return report.degradedRequirements;
}

export function passesResolution(
  img: ImageEntry,
  usage: ImageUsage,
  floors: Record<ImageUsage, ResolutionFloor>
): boolean {
  const floor = floors[usage] || floors.content;
  if (!img.width || !img.height) return true; // 维度未知 → 宽松放行
  if (usage === 'content') {
    return Math.min(img.width, img.height) >= Math.min(floor.minWidth, floor.minHeight);
  }
  return img.width >= floor.minWidth && img.height >= floor.minHeight;
}

export function applyResolutionFloor(
  pageImageMap: PageImageMap,
  pageInfo: PageInfoMap,
  options: ResolutionValidationOptions,
  report: ValidationReport
): PageImageMap {
  const floors = options.resolutionFloors;
  for (const key of sortedPageKeys(pageImageMap)) {
    const usage = usageForPage(pageInfo[key], parseInt(key));
    const floor = floors[usage] || floors.content;
    pageImageMap[key] = pageImageMap[key].filter(img => {
      if (passesResolution(img, usage, floors)) return true;
      report.dropped.push({
        page: parseInt(key), file: fileLabel(img), rule: 'resolution',
        reason: `${img.width}x${img.height} < ${floor.minWidth}x${floor.minHeight}`
      });
      return false;
    });
  }
  return pageImageMap;
}

// 关键词去重：每页内，按分降序贪心占位；某图所有 matchedKeywords 都已被更高分图占用 → 剔除。
export function dedupKeyword(pageImageMap: PageImageMap, report: ValidationReport): PageImageMap {
  for (const key of sortedPageKeys(pageImageMap)) {
    const byScore = [...pageImageMap[key]].sort((a, b) =>
      (sourceRank(a) - sourceRank(b)) || ((b.score ?? 0) - (a.score ?? 0))
    );
    const claimed = new Set<string>();
    const keep = new Set<ImageEntry>();
    for (const img of byScore) {
      const kws = img.matchedKeywords || [];
      if (kws.length === 0) { keep.add(img); continue; }
      const fresh = kws.filter(k => !claimed.has(k));
      if (fresh.length === 0) {
        report.dropped.push({
          page: parseInt(key), file: fileLabel(img), rule: 'dedup-keyword',
          reason: `keywords already covered: ${kws.join(',')}`
        });
      } else {
        kws.forEach(k => claimed.add(k));
        keep.add(img);
      }
    }
    pageImageMap[key] = pageImageMap[key].filter(img => keep.has(img)); // 保持原始顺序
  }
  return pageImageMap;
}

// 跨页去重：同一物理图出现在多页 → 留分最高那页；分相同/缺失留页号最小者。
export function dedupCrossPage(pageImageMap: PageImageMap, report: ValidationReport): PageImageMap {
  const best = new Map<string, { key: string; score: number }>(); // id -> { key, score }
  for (const key of sortedPageKeys(pageImageMap)) {
    for (const img of pageImageMap[key]) {
      const id = physicalId(img);
      const s = img.score ?? 0;
      const cur = best.get(id);
      if (!cur || s > cur.score) best.set(id, { key, score: s });
    }
  }
  for (const key of sortedPageKeys(pageImageMap)) {
    pageImageMap[key] = pageImageMap[key].filter(img => {
      const winner = best.get(physicalId(img));
      if (winner.key === key) return true;
      report.dropped.push({
        page: parseInt(key), file: fileLabel(img), rule: 'dedup-page',
        reason: `same image kept on page ${winner.key}`
      });
      return false;
    });
  }
  return pageImageMap;
}

// 数量上限：超过 needCount → 保留分最高的 needCount 张，其余剔除。needCount 未知则跳过。
export function applyCountCeiling(
  pageImageMap: PageImageMap,
  pageInfo: PageInfoMap,
  report: ValidationReport
): PageImageMap {
  for (const key of sortedPageKeys(pageImageMap)) {
    const need = pageInfo[key]?.needCount;
    if (!need || need <= 0) continue;
    const imgs = pageImageMap[key];
    if (imgs.length <= need) continue;
    const keep = new Set([...imgs].sort((a, b) =>
      (sourceRank(a) - sourceRank(b)) || ((b.score ?? 0) - (a.score ?? 0))
    ).slice(0, need));
    pageImageMap[key] = imgs.filter(img => {
      if (keep.has(img)) return true;
      report.dropped.push({
        page: parseInt(key), file: fileLabel(img), rule: 'count',
        reason: `exceeds needCount=${need}`
      });
      return false;
    });
  }
  return pageImageMap;
}

// 软告警：文件过小 / 宽高比偏离。只记录，不剔除。
export function collectWarnings(
  pageImageMap: PageImageMap,
  pageInfo: PageInfoMap,
  options: WarningValidationOptions,
  report: ValidationReport
): ValidationReport {
  const { fileSize, aspectRatioTolerance } = options.softWarnings;
  for (const key of sortedPageKeys(pageImageMap)) {
    const usage = usageForPage(pageInfo[key], parseInt(key));
    for (const img of pageImageMap[key]) {
      if (img.size && img.size < (fileSize[usage] || fileSize.content)) {
        report.warnings.push({
          page: parseInt(key), file: fileLabel(img), rule: 'filesize',
          reason: `${Math.round(img.size / 1024)}KB`
        });
      }
      if (img.width && img.height) {
        const ratio = img.width / img.height;
        const ideal = usage === 'cover' ? 16 / 9 : 4 / 3;
        if (Math.abs(ratio - ideal) / ideal > aspectRatioTolerance) {
          report.warnings.push({
            page: parseInt(key), file: fileLabel(img), rule: 'aspect',
            reason: `ratio ${ratio.toFixed(2)}`
          });
        }
      }
    }
  }
  return report;
}

// 兜底补位：对 len < needCount 的页，从未占用候选池里取过地板线的图（本地优先）。
export function fillGaps(
  pageImageMap: PageImageMap,
  pageInfo: PageInfoMap,
  localPool: ImageEntry[],
  networkPool: ImageEntry[],
  options: FallbackValidationOptions,
  report: ValidationReport
): PageImageMap {
  const floors = options.resolutionFloors;
  const used = new Set<string>();
  for (const key of pageKeys(pageImageMap)) {
    for (const img of pageImageMap[key]) used.add(physicalId(img));
  }
  for (const key of sortedPageKeys(pageImageMap)) {
    const info = pageInfo[key];
    if (isForbiddenPage(info)) continue;
    const need = info?.needCount;
    const keywords = info?.keywords;
    if (!need || !keywords || keywords.length === 0) continue; // 无法打分 → 不补位
    let gap = need - (pageImageMap[key]?.length || 0);
    if (gap <= 0) continue;

    const usage = usageForPage(info, parseInt(key));
    const page = { type: info.type, pageNum: parseInt(key), title: '', description: '' };
    const candidates = [...localPool, ...networkPool]
      .filter(img => !used.has(physicalId(img)))
      .filter(img => passesResolution(img, usage, floors))
      .map(img => ({ img, score: calculateRelevance(img, page, keywords).score, sourceRank: sourceRank(img) }))
      .filter(c => c.score >= options.fallbackFloor)
      .sort((a, b) => (a.sourceRank - b.sourceRank) || (b.score - a.score));

    for (const c of candidates) {
      if (gap <= 0) break;
      if (!pageImageMap[key]) pageImageMap[key] = [];
      pageImageMap[key].push({ ...c.img, score: c.score, matchedKeywords: c.img.matchedKeywords || [] });
      used.add(physicalId(c.img));
      report.fallbackFilled.push({
        page: parseInt(key), file: fileLabel(c.img), score: Math.round(c.score), source: c.img.type
      });
      gap--;
    }
    if (gap > 0) {
      report.underfilled.push({ page: parseInt(key), need, got: pageImageMap[key]?.length || 0 });
    }
  }
  return pageImageMap;
}

// 顶层入口：拷贝入参 → 依次施加规则 → 返回新 map 与审计报告。
export function validateAndFill({
  pageImageMap,
  pageInfo = {},
  localPool = [],
  networkPool = [],
  options = VALIDATION_CONFIG
}: ValidateAndFillInput): ValidationResult {
  const report: ValidationReport = {
    dropped: [],
    fallbackFilled: [],
    underfilled: [],
    warnings: [],
    degradedRequirements: []
  };
  const map: PageImageMap = {};
  for (const key of pageKeys(pageImageMap)) map[key] = [...pageImageMap[key]];

  ensureRequirementPageSlots(map, pageInfo);
  applyForbiddenPages(map, pageInfo, report);
  applyResolutionFloor(map, pageInfo, options, report);
  dedupKeyword(map, report);
  if (options.crossPageDedup !== false) dedupCrossPage(map, report);
  applyCountCeiling(map, pageInfo, report);
  fillGaps(map, pageInfo, localPool, networkPool, options, report);
  collectDegradedRequirements(map, pageInfo, report);
  collectWarnings(map, pageInfo, options, report);

  return { pageImageMap: map, report };
}
