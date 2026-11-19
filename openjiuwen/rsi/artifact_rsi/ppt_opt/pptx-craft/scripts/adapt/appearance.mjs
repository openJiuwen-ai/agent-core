/**
 * A7：角色背景层栈 + 背景资产预裁。
 *
 * 封面 / 章节过渡 / 结束页是「底 + 全画布实景图 + 渐变遮罩」的多层叠加，
 * 单页 template.pptx 装不下（OOXML 的 p:bg 只接受一个 fill）。
 * 这里把模板包的 page_appearance.variants 原样落成机器可读配方，
 * 并把图片按画布比例预裁 —— 把 cover 裁切算术从运行期每页挪到适配期一次。
 */
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdir, writeFile } from 'node:fs/promises';
import { basename, dirname, join, relative, sep } from 'node:path';

import { coverCrop, openBrowser } from './media.mjs';

export async function buildAppearance({ spec, packDir, styleDir, canvas, report, startDir }) {
  const variants = [];
  const needCrop = [];
  // One cropped file per SOURCE image, keyed by source path: naming the crop after
  // the page role wrote a byte-identical copy per role, so cover/section/closing
  // that share a source image shipped the same picture two or three times.
  const cropBySource = new Map();
  for (const v of spec.page_appearance.variants) {
    const layers = v.layers.map((l) => ({ ...l }));
    for (const l of layers) {
      if (l.kind !== 'image' || !l.asset_path) continue;
      const abs = join(packDir, l.asset_path);
      if (existsSync(abs)) {
        const existing = cropBySource.get(abs);
        if (existing) {
          existing.roles.push(v.page_role);
          l.asset_path = existing.path;
        } else {
          // 名字带源路径（相对包目录，跨机器稳定、包内一一对应）的短哈希：images/cover/bg.jpg 与 images/section/bg.jpg（或 bg.jpg + bg.png）
          // 只按 basename 命名会落到同一个 bg.png，后裁的覆盖先裁的。
          const tag = createHash('sha256').update(relative(packDir, abs).split(sep).join('/')).digest('hex').slice(0, 8);
          const path = `appearance/backgrounds/${basename(abs).replace(/\.[^.]+$/, '')}-${tag}.png`;
          const entry = { path, from: abs, roles: [v.page_role] };
          cropBySource.set(abs, entry);
          needCrop.push(entry);
          l.asset_path = path;
        }
      } else {
        report.warnings.push(`背景图缺失，已置空：${l.asset_path}`);
      }
    }
    variants.push({
      page_role: v.page_role,
      appearance_signature: v.appearance_signature,
      source_pages: v.source_pages,
      layers,
    });
  }

  await mkdir(join(styleDir, 'appearance'), { recursive: true });
  if (needCrop.length) {
    const { page, close } = await openBrowser(startDir);
    try {
      for (const c of needCrop) {
        await coverCrop(page, c.from, join(styleDir, c.path), canvas.width, canvas.height);
      }
    } finally {
      await close();
    }
    report.appearance = {
      variants: variants.length,
      precropped: needCrop.map((c) => c.path),
      precropped_roles: needCrop.map((c) => ({ path: c.path, roles: c.roles })),
    };
  }

  const target = join(styleDir, 'appearance/variants.json');
  await mkdir(dirname(target), { recursive: true });
  await writeFile(
    target,
    `${JSON.stringify(
      {
        schema_version: 'ppt-role-backgrounds-v1',
        note: '角色背景层栈。下游按 layers 顺序在同一原子事务内重放：先 setBackground(solid)，再 addPicture 全画布，最后加渐变遮罩形状。',
        canvas,
        variants,
      },
      null,
      2,
    )}\n`,
    'utf8',
  );
  return { variants, precropped: needCrop.map((c) => c.path) };
}
