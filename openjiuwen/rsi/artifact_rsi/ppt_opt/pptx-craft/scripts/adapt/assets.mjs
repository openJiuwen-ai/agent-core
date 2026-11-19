/**
 * 装饰基元的**参考图**导出。
 *
 * 适配器从 `source_shape_policy` 派生的基元（标题下 accent 短横、编号徽章、内容卡片、
 * 强调面板）只是几何与填充值；绘制端要复现的是**源稿的长相**，不是一段颜色描述。
 * 这里把每个基元在原源页截图里的那一小块裁出来，落到 `<styleDir>/assets/`，
 * 由人格文件逐项引用 —— 这是本跑唯一可复制的"素材"，其余素材（源稿实景照片）
 * 已被 reusable-style-assets 判为主题绑定、不可移植，不复制。
 */
import { mkdir } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { join } from 'node:path';

import { cropRegion } from './media.mjs';

/** 裁剪时向外留出的边距（画布百分比），让短横/徽章周围带一点上下文。 */
const PADDING_PCT = 0.8;
const MIN_SIDE_PX = 24;
/** 放大倍数：基元本身只有几像素高，2× 才看得清。 */
const SCALE = 2;

function pageShot(packDir, page) {
  return join(packDir, 'slides', `slide-${String(page).padStart(3, '0')}.png`);
}

/** 基元出现在哪些源页上；取第一张有截图的页作为参考。 */
function referencePage(primitive, packDir, fallbackPages = []) {
  const pages = Array.isArray(primitive.pages) && primitive.pages.length ? primitive.pages : fallbackPages;
  return pages.find((page) => existsSync(pageShot(packDir, page))) ?? null;
}

/**
 * 为每个基元裁一张参考图。返回带 `asset_path` 的基元列表（原对象不修改）。
 * 源页截图缺失时跳过该基元，不阻断适配 —— 参考图是增强，不是前置条件。
 */
export async function exportPrimitiveAssets({ page, primitives, packDir, styleDir, canvas, report }) {
  if (!primitives?.length) return { primitives, exported: [] };
  const assetsDir = join(styleDir, 'assets');
  await mkdir(assetsDir, { recursive: true });
  const exported = [];
  const enriched = [];
  for (const primitive of primitives) {
    const sourcePage = referencePage(primitive, packDir);
    const box = primitive.bbox_pct;
    // A reference crop is a picture of the source, text and brand marks included.
    // For a primitive the extractor flags as brand-bearing, shipping that crop would
    // hand the drawing agent a copyable logo, so it is shape guidance only.
    if (primitive.brand_risk) {
      report?.notes?.push(`基元 ${primitive.id} 含源稿品牌字符，只发射画法与尺寸，不导出参考图`);
      enriched.push(primitive);
      continue;
    }
    if (!sourcePage || !box) {
      enriched.push(primitive);
      continue;
    }
    const paddingX = PADDING_PCT;
    const paddingY = PADDING_PCT;
    const xPct = Math.max(0, Number(box.x) - paddingX);
    const yPct = Math.max(0, Number(box.y) - paddingY);
    const wPct = Math.min(100 - xPct, Number(box.w) + paddingX * 2);
    const hPct = Math.min(100 - yPct, Number(box.h) + paddingY * 2);
    const xPx = (xPct / 100) * canvas.width;
    const yPx = (yPct / 100) * canvas.height;
    const wPx = Math.max(MIN_SIDE_PX, (wPct / 100) * canvas.width);
    const hPx = Math.max(MIN_SIDE_PX, (hPct / 100) * canvas.height);
    const file = `${primitive.id}.png`;
    try {
      await cropRegion(page, pageShot(packDir, sourcePage), join(assetsDir, file), {
        xPx,
        yPx,
        wPx,
        hPx,
        scale: SCALE,
      });
    } catch (error) {
      report?.warnings?.push(`基元参考图裁剪失败（${primitive.id}）：${error.message}`);
      enriched.push(primitive);
      continue;
    }
    const assetPath = `assets/${file}`;
    exported.push({ id: primitive.id, role: primitive.role, file: assetPath, sourcePage, bbox_pct: box });
    enriched.push({ ...primitive, asset_path: assetPath, source_page: sourcePage });
  }
  if (exported.length) {
    report?.notes?.push(`已导出 ${exported.length} 张基元参考图到 assets/（源页截图裁剪）`);
  }
  return { primitives: enriched, exported };
}
