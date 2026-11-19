#!/usr/bin/env node
/**
 * 分配规划：suggest / review / accept。
 *
 *   suggest  给每个大纲页 top-N 候选（分数、匹配、风险、槽位容量）
 *   review   裁决提案：硬项必改、软项可申辩
 *   accept   写 fill-plan.json；带 --auto 时对未通过的页兜底分配
 */
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { basename, dirname, resolve } from 'node:path';
import { parseArgs } from 'node:util';
import {
  autoAssign,
  buildPagePool,
  missingTexts,
  normalizeOutlinePage,
  resolvePlanSemantics,
  reviewProposal,
  suggestForPage,
  validatePlan,
} from './lib/plan.mjs';

const readJson = (p) => JSON.parse(readFileSync(p, 'utf8'));
const writeJson = (p, value) => {
  mkdirSync(dirname(p), { recursive: true });
  writeFileSync(p, `${JSON.stringify(value, null, 2)}\n`);
};

function loadOutline(path) {
  const outline = readJson(path);
  if (!Array.isArray(outline.pages) || !outline.pages.length) throw new Error('outline 需要非空 pages 数组');
  // 归一后带下 index/role/relation/chartType/blocks/title/points，并刻意丢掉 texts：
  // 大纲只负责要点，成稿文案在阶段 3 依槽位预算产生，旧大纲的句子不再有机会原样抄进槽位。
  return { pages: outline.pages.map((page, i) => normalizeOutlinePage(page, i)) };
}

function suggest({ contract, outline, top }) {
  const used = new Map();
  const pool = buildPagePool(contract);
  const contentPages = outline.pages.filter((p) => p.role === 'content').length;
  const notes = [];
  if (contentPages > pool.maxContentPages) {
    notes.push(
      `本模板最多支持 ${pool.maxContentPages} 页内容页（${pool.contentLayouts} 种版式 × 每格 ${pool.maxPerPage} 次），当前大纲有 ${contentPages} 页：请缩页或换模板。`,
    );
  }
  if (contentPages > 0 && contentPages === pool.contentLayouts) {
    notes.push('大纲内容页数与模板版式数相同：顺序直取模板页会退化成 1:1 复刻，建议复用/交错或调整页数。');
  }
  const pages = outline.pages.map((page) => {
    const candidates = suggestForPage({ pages: contract.pages, outlinePage: page, used, top });
    if (candidates[0]) used.set(candidates[0].templateIndex, (used.get(candidates[0].templateIndex) ?? 0) + 1);
    return { outlinePage: page.index, role: page.role, relation: page.relation, candidates };
  });
  return {
    schemaVersion: 1,
    templateId: contract.templateId,
    pool,
    capacity: { contentPages, maxContentPages: pool.maxContentPages },
    notes,
    pages,
  };
}

function buildPlan({ contract, outline, proposal, review, auto, toc }) {
  // 计划页带上大纲声明的图表类型：check-deck-fill 据此判"该页声明了图表、交付稿却只有图片"。
  const outlineChartType = new Map((outline.pages ?? []).map((p) => [Number(p.index), p.chartType ?? 'none']));
  const chartTypeOf = (outlinePage) => {
    const type = outlineChartType.get(Number(outlinePage));
    return type && type !== 'none' ? { chartType: type } : {};
  };
  const pages = review.chosen
    .slice()
    .sort((a, b) => a.outlinePage - b.outlinePage)
    .map((item) => {
      if (item.compose) {
        return {
          outlinePage: item.outlinePage,
          templateIndex: null,
          compose: item.compose,
          why: item.why ?? '',
          ...chartTypeOf(item.outlinePage),
          ...(item.autoAssigned ? { autoAssigned: true } : {}),
        };
      }
      const page = item.page;
      return {
        outlinePage: item.outlinePage,
        templateIndex: item.templateIndex,
        sourcePageNo: page.sourcePageNo,
        role: page.role,
        relation: page.relation,
        ...chartTypeOf(item.outlinePage),
        texts: item.texts ?? {},
        // 缺图替代的文案在阶段 3 定稿：写进计划才能被 check-fill-plan 校验、
        // 也才能让 assemble-visuals 直接落地（而不是到 5.5 才现编）。
        ...(Array.isArray(item.replacements) && item.replacements.length ? { replacements: item.replacements } : {}),
        ...(item.deviation && item.deviation !== 'none'
          ? { deviation: item.deviation, deviationWhy: item.deviationWhy }
          : {}),
        ...(item.why ? { why: item.why } : {}),
        ...(item.autoAssigned ? { autoAssigned: true } : {}),
      };
    });
  const reused = new Map();
  for (const page of pages) {
    if (page.templateIndex === null) continue;
    page.reused = (reused.get(page.templateIndex) ?? 0) > 0;
    reused.set(page.templateIndex, (reused.get(page.templateIndex) ?? 0) + 1);
  }
  // 目录 P 号/章节号在计划落盘前反算：proposal 只声明“这一节从哪个 outline 页开始”，
  // 不让模型手写 P 号，避免计划改页序后目录还停在旧页码。
  resolvePlanSemantics({ contract, plan: { pages }, toc: toc ?? proposal.toc });
  const usedIndexes = new Set(pages.map((p) => p.templateIndex).filter((v) => v !== null));
  return {
    schemaVersion: 1,
    engineVersion: 'fill-1',
    templateId: contract.templateId,
    templateSha256: contract.source?.sha256,
    source: contract.source,
    outline: { file: basename(outline.file ?? ''), pageCount: outline.pages.length },
    ...(Array.isArray(toc ?? proposal.toc) ? { toc: toc ?? proposal.toc } : {}),
    pages,
    proposal,
    verdict: {
      verdict: review.verdict,
      hard: review.hard,
      soft: review.soft,
      deck: review.deck,
      budget: review.budget,
    },
    revisions: proposal.revisions ?? 0,
    autoAssigned: pages.filter((p) => p.autoAssigned).map((p) => p.outlinePage),
    acceptedRisk: review.acceptedRisk ?? [],
    droppedTemplatePages: contract.pages.map((p) => p.index).filter((i) => !usedIndexes.has(i)),
    composeMax: review.budget?.composeMax ?? 0,
  };
}

function main() {
  const [command] = process.argv.slice(2);
  const { values } = parseArgs({
    args: process.argv.slice(3),
    options: {
      contract: { type: 'string' },
      outline: { type: 'string' },
      proposal: { type: 'string' },
      out: { type: 'string' },
      top: { type: 'string' },
      auto: { type: 'boolean' },
      help: { type: 'boolean' },
    },
    allowPositionals: true,
  });
  if (values.help || !command) {
    console.log(`用法:
  plan-fill.mjs suggest --contract <fill.json> --outline <outline.json> [--top 3] [--out suggestions.json]
  plan-fill.mjs review  --contract <fill.json> --outline <outline.json> --proposal <proposal.json> [--out verdict.json]
  plan-fill.mjs accept  --contract <fill.json> --outline <outline.json> --proposal <proposal.json> --out <fill-plan.json> [--auto]`);
    process.exit(values.help ? 0 : 2);
  }
  if (!values.contract || !values.outline) throw new Error('缺少 --contract 或 --outline');
  const contract = readJson(resolve(values.contract));
  const outline = loadOutline(resolve(values.outline));
  outline.file = resolve(values.outline);

  if (command === 'suggest') {
    const result = suggest({ contract, outline, top: Number(values.top ?? 3) });
    if (values.out) writeJson(resolve(values.out), result);
    console.log(JSON.stringify(result, null, 2));
    return;
  }

  if (!values.proposal) throw new Error('缺少 --proposal');
  const proposal = readJson(resolve(values.proposal));

  if (command === 'review') {
    const review = reviewProposal({ contract, outline, proposal });
    if (values.out) writeJson(resolve(values.out), review);
    console.log(
      JSON.stringify(
        { verdict: review.verdict, hard: review.hard, soft: review.soft, deck: review.deck, budget: review.budget },
        null,
        2,
      ),
    );
    process.exitCode = review.verdict === 'accept' ? 0 : 1;
    return;
  }

  if (command === 'accept') {
    if (!values.out) throw new Error('缺少 --out');
    let target = proposal;
    let review = reviewProposal({ contract, outline, proposal: target });
    // 漏页现在在 review 里就是硬项，所以 --auto 一定会在"有页没写"时触发：
    // 它只补选页（已有页原样保留），补不掉的硬项继续让 accept 退 1。
    if (review.hard.length && values.auto) {
      const composeMax = proposal.budget?.composeMax ?? Math.max(1, Math.ceil((outline.pages.length - 2) * 0.2));
      target = autoAssign({ contract, outline, existing: proposal, composeMax });
      target.revisions = (proposal.revisions ?? 0) + 1;
      review = reviewProposal({ contract, outline, proposal: target });
    }
    const plan = buildPlan({ contract, outline, proposal: target, review, toc: proposal.toc });
    // 写盘前自己过一遍和 check-fill-plan 完全相同的校验：否则会出现"accept 退 0、
    // 下一步门禁退 1"，调用方会以为计划已经可用。
    const gate = validatePlan({ contract, outline, plan });
    plan.verdict = {
      verdict: gate.ok ? 'accept' : 'revise',
      hard: gate.hard,
      soft: gate.soft,
      // 已处理的披露项单列：不影响 ok / 退出码，但必须能打印出来。
      disclosures: gate.disclosures ?? [],
      deck: gate.deck,
      budget: review.budget,
    };
    writeJson(resolve(values.out), plan);
    const needsText = missingTexts(gate.hard);
    console.log(
      JSON.stringify(
        {
          plan: resolve(values.out),
          verdict: plan.verdict.verdict,
          pages: plan.pages.length,
          autoAssigned: plan.autoAssigned,
          hard: gate.hard.length,
          soft: gate.soft.length,
          disclosures: (gate.disclosures ?? []).length,
          // 兜底只选页、不编正文：还缺 required 文案的页与槽必须点名，补完再跑一次 accept。
          ...(needsText.length ? { needsText } : {}),
        },
        null,
        2,
      ),
    );
    process.exitCode = gate.ok ? 0 : 1;
    return;
  }

  throw new Error(`未知子命令：${command}`);
}

try {
  if (process.argv[1] && process.argv[1].endsWith('plan-fill.mjs')) main();
} catch (error) {
  console.error(error.message);
  process.exitCode = 2;
}
