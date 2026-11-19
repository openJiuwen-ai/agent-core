#!/usr/bin/env node
/**
 * 生成视觉装配计划（visual-plan.json）。
 *
 * 用法：
 *   node plan-visuals.mjs --contract fill.json --plan fill-plan.json --outline outline.json \
 *     --out visual-plan.json [--images <用户图片目录>] [--topic "主题"] [--no-search]
 *
 * 退出码：0 计划完整（图片可取自用户或检索）；1 有槽位需要用户补图/补数据；2 参数错误。
 */
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { buildVisualPlan } from './lib/visuals.mjs';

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
if (!args.contract || !args.plan || !args.outline || !args.out) {
  console.error('用法: plan-visuals.mjs --contract <fill.json> --plan <fill-plan.json> --outline <outline.json> --out <visual-plan.json> [--images <dir>] [--topic <text>] [--no-search]');
  process.exit(2);
}

const read = (p) => JSON.parse(readFileSync(p, 'utf8'));
const plan = buildVisualPlan({
  contract: read(args.contract),
  contractDir: dirname(resolve(args.contract)),
  plan: read(args.plan),
  outline: read(args.outline),
  imagesDir: typeof args.images === 'string' ? args.images : undefined,
  topic: typeof args.topic === 'string' ? args.topic : '',
  allowSearch: args['no-search'] !== true,
});

mkdirSync(dirname(args.out), { recursive: true });
writeFileSync(args.out, `${JSON.stringify(plan, null, 2)}\n`);
console.log(JSON.stringify({ visualPlan: args.out, ...plan.summary }, null, 2));
if (plan.summary.unresolved > 0) {
  for (const issue of plan.issues) console.error(`${issue.code} outlinePage=${issue.outlinePage}${issue.slot ? ` slot=${issue.slot}` : ''}`);
  process.exit(1);
}
