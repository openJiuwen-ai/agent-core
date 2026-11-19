#!/usr/bin/env node
/**
 * 容量度量：按槽位重算上限；给了 fill-plan 时逐槽判定实际文本是否装得下。
 *
 *   measure-capacity.mjs --contract <fill.json> [--plan <fill-plan.json>] [--out <capacity.json>]
 *
 * 输出写回 fill/capacity.json，并把 fits 结果并入 plan 校验。
 */
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { parseArgs } from 'node:util';
import { estimateCapacity, fitsText } from './lib/capacity.mjs';

const readJson = (p) => JSON.parse(readFileSync(p, 'utf8'));

function main() {
  const { values } = parseArgs({
    options: {
      contract: { type: 'string' },
      plan: { type: 'string' },
      out: { type: 'string' },
      help: { type: 'boolean' },
    },
  });
  if (values.help || !values.contract) {
    console.log('用法: measure-capacity.mjs --contract <fill.json> [--plan <fill-plan.json>] [--out <capacity.json>]');
    process.exit(values.help ? 0 : 2);
  }
  const contract = readJson(resolve(values.contract));
  const capacity = { schemaVersion: 1, basis: 'estimated', pages: [] };
  const failures = [];
  const plan = values.plan ? readJson(resolve(values.plan)) : null;
  const planByOutline = new Map((plan?.pages ?? []).map((p) => [p.outlinePage, p]));

  for (const page of contract.pages) {
    const slots = {};
    for (const slot of page.slots ?? []) {
      const box = { x: slot.box[0], y: slot.box[1], cx: slot.box[2], cy: slot.box[3] };
      const size = slot.capacity?.fontSizePx ?? 18;
      const measured = estimateCapacity(box, size);
      const base = { ...slot.capacity, ...measured, basis: 'estimated' };
      const planned = [...planByOutline.values()].find((p) => p.templateIndex === page.index);
      const text = planned?.texts?.[slot.id];
      if (text !== undefined) {
        const fit = fitsText(text, box, size);
        base.fits = fit.fits;
        base.overflowPx = fit.overflowPx;
        if (!fit.fits && slot.required) failures.push({ outlinePage: planned.outlinePage, templateIndex: page.index, slot: slot.id, overflowPx: fit.overflowPx });
      }
      slots[slot.id] = base;
      slot.capacity = base;
    }
    capacity.pages.push({ index: page.index, slots });
  }

  const out = values.out ? resolve(values.out) : null;
  // 文档里的输出目录是 {output_dir}/_work，调用方不会先建目录。
  if (out) {
    mkdirSync(dirname(out), { recursive: true });
    writeFileSync(out, `${JSON.stringify(capacity, null, 2)}\n`);
  }
  console.log(JSON.stringify({ out, pages: capacity.pages.length, failures }, null, 2));
  process.exitCode = failures.length ? 1 : 0;
}

try {
  if (process.argv[1] && process.argv[1].endsWith('measure-capacity.mjs')) main();
} catch (error) {
  console.error(error.message);
  process.exitCode = 2;
}
