#!/usr/bin/env node
/**
 * L1 门禁：写任何内容之前校验 fill-plan。
 *
 *   check-fill-plan.mjs --contract <fill.json> --outline <outline.json> --plan <fill-plan.json>
 *
 * 判定与 plan-fill accept 共用 lib/plan.mjs 的 validatePlan：同一份计划在两处不可能
 * 得出不同结论（以前 accept 只看 review 的 hard，漏页 / 缺文案它都看不见）。
 *
 * 退出码：0 通过 / 1 阻断 / 3 仅告警 / 2 配置错误。
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { normalizeOutlinePage, validatePlan } from './fill/lib/plan.mjs';

const readJson = (p) => JSON.parse(readFileSync(p, 'utf8'));

function loadOutline(path) {
  const outline = readJson(path);
  if (!Array.isArray(outline.pages) || !outline.pages.length) throw new Error('outline 需要非空 pages 数组');
  return {
    file: resolve(path),
    // 与 plan-fill 同一份归一：大纲只给要点，不再带 texts（旧产物里的成稿句降级为要点）。
    pages: outline.pages.map((page, i) => normalizeOutlinePage(page, i)),
  };
}

function main() {
  const { values } = parseArgs({
    options: {
      contract: { type: 'string' },
      outline: { type: 'string' },
      plan: { type: 'string' },
      help: { type: 'boolean' },
    },
  });
  if (values.help || !values.contract || !values.outline || !values.plan) {
    console.log('用法: check-fill-plan.mjs --contract <fill.json> --outline <outline.json> --plan <fill-plan.json>');
    process.exit(values.help ? 0 : 2);
  }
  const result = validatePlan({
    contract: readJson(resolve(values.contract)),
    outline: loadOutline(resolve(values.outline)),
    plan: readJson(resolve(values.plan)),
  });
  console.log(JSON.stringify(result, null, 2));
  if (!result.ok) process.exitCode = 1;
  else process.exitCode = result.soft.length ? 3 : 0;
}

try {
  if (process.argv[1] && process.argv[1].endsWith('check-fill-plan.mjs')) main();
} catch (error) {
  console.error(error.message);
  process.exitCode = 2;
}
