#!/usr/bin/env node
/**
 * 把用户上传/检索/兜底面板的文件登记进 visual-plan.json。
 *
 * 用法：
 *   node attach-visuals.mjs --plan visual-plan.json --manifest shots.json [--out visual-plan.json] [--strict]
 *
 * manifest 每项：{ outlinePage, slotId?, file, provider?, sourceUrl? }
 * provider 取 user | search（本技能不生成图片；缺图替代不走这里，它没有文件）。
 * - 不给 slotId 时按该页图片槽顺序依次填
 * - 比例偏离占位框 >15% 记 warning；--strict 下视为失败
 * - action 已是 chart / content 的槽不需要文件，不计入"缺图"
 *
 * 退出码：0 全部槽位都有图；1 仍有缺图（或 strict 下比例不符）；2 参数错误。
 */
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';

import { readImageSize } from './lib/image-size.mjs';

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
if (!args.plan || !args.manifest) {
  console.error('用法: attach-visuals.mjs --plan <visual-plan.json> --manifest <shots.json> [--out <file>] [--strict]');
  process.exit(2);
}

const plan = JSON.parse(readFileSync(args.plan, 'utf8'));
const manifest = JSON.parse(readFileSync(args.manifest, 'utf8'));
const shots = Array.isArray(manifest) ? manifest : manifest.shots ?? [];

const warnings = [];
const byPage = new Map();
for (const shot of shots) {
  if (!byPage.has(shot.outlinePage)) byPage.set(shot.outlinePage, []);
  byPage.get(shot.outlinePage).push(shot);
}

for (const page of plan.pages ?? []) {
  const pageShots = byPage.get(page.outlinePage) ?? [];
  let cursor = 0;
  for (const image of page.images ?? []) {
    let shot = image.slotId ? pageShots.find((s) => s.slotId && s.slotId === image.slotId) : undefined;
    if (!shot && cursor < pageShots.length) {
      // 没写 slotId 时按页面内顺序依次对应，避免要求调用方再抄一遍槽位 id。
      shot = pageShots[cursor];
      cursor += 1;
    }
    if (!shot) continue;
    if (!existsSync(shot.file)) {
      warnings.push(`第 ${page.outlinePage} 页 ${image.slotId}: 文件不存在 ${shot.file}`);
      continue;
    }
    const size = readImageSize(shot.file);
    if (!size.width || !size.height) {
      warnings.push(`第 ${page.outlinePage} 页 ${image.slotId}: 无法识别尺寸 ${shot.file}`);
      continue;
    }
    const actual = size.width / size.height;
    if (image.aspect && image.aspect.label !== 'custom' && Math.abs(actual - image.aspect.ratio) / image.aspect.ratio > 0.15) {
      warnings.push(`第 ${page.outlinePage} 页 ${image.slotId}: 比例 ${actual.toFixed(2)} 与占位 ${image.aspect.label} 不符`);
    }
    image.file = shot.file;
    image.provider = shot.provider ?? 'search';
    if (shot.sourceUrl) image.sourceUrl = shot.sourceUrl;
    image.size = size;
  }
}

const needsFile = (image) => image.action !== 'chart' && image.action !== 'content';
const total = plan.pages.reduce((n, p) => n + (p.images?.filter(needsFile).length ?? 0), 0);
const filled = plan.pages.reduce((n, p) => n + (p.images ?? []).filter((i) => i.file).length, 0);
const unresolved = plan.pages.reduce((n, p) => n + (p.images ?? []).filter((i) => needsFile(i) && !i.file).length, 0);
plan.summary = { ...plan.summary, images: total, imagesWithFile: filled };
const out = typeof args.out === 'string' ? args.out : args.plan;
mkdirSync(dirname(out), { recursive: true });
writeFileSync(out, `${JSON.stringify(plan, null, 2)}\n`);
console.log(JSON.stringify({ plan: out, filled, total, warnings }, null, 2));
const strictFail = args.strict === true && warnings.length > 0;
process.exit(unresolved || strictFail ? 1 : 0);
