/**
 * 适配器媒体层：用 Chromium 做三件事，避免引入图像处理依赖。
 *
 *   1. 九格合成图（sheet.png）
 *   2. 背景图预裁成画布比例（object-fit: cover 语义与模板包声明一致）
 *   3. template.pptx 无法用 LibreOffice 渲染时的 chrome.png 兜底
 *
 * Chromium 经 playwright-core 取得；找不到就抛明确错误，不静默降级。
 */
import { existsSync } from 'node:fs';
import { mkdir, mkdtemp, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

/** 从 startDir 逐级向上找 playwright-core。 */
export async function loadPlaywright(startDir) {
  let dir = resolve(startDir);
  for (let i = 0; i < 8; i += 1) {
    for (const rel of ['node_modules/playwright-core/index.js', 'node_modules/playwright/index.js']) {
      const candidate = join(dir, rel);
      if (existsSync(candidate)) {
        const mod = await import(pathToFileURL(candidate).href);
        const pw = mod.default ?? mod;
        if (pw.chromium) return pw;
      }
    }
    const parent = dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  throw new Error('找不到 playwright-core；请先在技能目录执行 npm install');
}

const fileUrl = (p) => pathToFileURL(resolve(p)).href;

/** 打开一个离屏页面；用完必须 closeAll。 */
export async function openBrowser(startDir, deviceScaleFactor = 1) {
  const { chromium } = await loadPlaywright(startDir);
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage({ deviceScaleFactor });
  return {
    page,
    async close() {
      await browser.close();
    },
  };
}

async function shootHtml(page, html, outPath, width, height) {
  await mkdir(dirname(resolve(outPath)), { recursive: true });
  // 必须经 file:// 导航：setContent 的 about:blank 源无法加载 file:// 子资源（图片会静默变空白）
  const dir = await mkdtemp(join(tmpdir(), 'adapt-html-'));
  const file = join(dir, 'page.html');
  await writeFile(file, html, 'utf8');
  await page.setViewportSize({ width, height });
  await page.goto(pathToFileURL(file).href, { waitUntil: 'load' });
  await page.evaluate(() => document.fonts.ready);
  const failed = await page.evaluate(async () => {
    const imgs = Array.from(document.images);
    await Promise.all(
      imgs.map((img) =>
        img.complete
          ? null
          : new Promise((r) => {
              img.onload = r;
              img.onerror = r;
            }),
      ),
    );
    return imgs.filter((img) => !img.naturalWidth).map((img) => img.getAttribute('src'));
  });
  if (failed.length) throw new Error(`图片加载失败 ${failed.length} 张，首个：${failed[0]}`);
  await page.screenshot({ path: outPath, clip: { x: 0, y: 0, width, height } });
}

/**
 * 把 N 张源页截图拼成 3×3 合成样张。
 * 格号按左到右、上到下排列：1 封面、2 结束、3–9 内容母版。
 */
export async function composeSheet(page, images, outPath, { cells = 9, cols = 3, cellW = 1280, cellH = 720 } = {}) {
  const rows = Math.ceil(cells / cols);
  const width = cols * cellW;
  const height = rows * cellH;
  const tiles = [];
  for (let i = 0; i < cols * rows; i += 1) {
    const src = images[i];
    tiles.push(
      src
        ? `<div class="cell"><img src="${fileUrl(src)}" alt=""><span class="no">${i + 1}</span></div>`
        : `<div class="cell empty"><span class="no">${i + 1}</span></div>`,
    );
  }
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>
    *{margin:0;padding:0;box-sizing:border-box}
    body{width:${width}px;height:${height}px;display:grid;
      grid-template-columns:repeat(${cols},${cellW}px);grid-template-rows:repeat(${rows},${cellH}px);
      background:#fff;font-family:sans-serif}
    .cell{position:relative;overflow:hidden;border:1px solid #e2e8f0;background:#f8fafc}
    .cell img{width:100%;height:100%;object-fit:contain;display:block}
    .cell.empty::after{content:"（无源页）";position:absolute;inset:0;display:flex;
      align-items:center;justify-content:center;color:#94a3b8;font-size:28px}
    .no{position:absolute;left:10px;top:10px;min-width:34px;height:34px;border-radius:6px;
      background:rgba(15,23,42,.72);color:#fff;font-size:18px;font-weight:700;
      display:flex;align-items:center;justify-content:center;font-family:monospace}
  </style></head><body>${tiles.join('')}</body></html>`;
  await shootHtml(page, html, outPath, width, height);
  return { width, height };
}

/**
 * 按 object-fit: cover 语义把图片预裁成 width×height。
 * 模板包用 CSS object-fit 声明背景铺法，用同一语义预裁才不会走样。
 */
/**
 * Crop one sub-rectangle out of a rendered source page, at native resolution.
 *
 * The template pack ships a PNG per source page; the drawn decorations the adapter
 * derives (accent rule, numbered badge, panel) are only meaningful as *pictures* of
 * the source treatment. Cropping them here gives the drawing agent a look-at
 * reference next to each primitive instead of prose about a colour.
 */
export async function cropRegion(page, srcPath, outPath, { xPx, yPx, wPx, hPx, scale = 2 }) {
  const width = Math.max(1, Math.round(wPx * scale));
  const height = Math.max(1, Math.round(hPx * scale));
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>
    *{margin:0;padding:0;box-sizing:border-box}
    body{width:${width}px;height:${height}px;overflow:hidden;background:#FFFFFF}
    div{position:relative;width:${width}px;height:${height}px;overflow:hidden}
    /* translate first, then scale: source pixel (xPx,yPx) lands on the origin and
       the crop is magnified, instead of magnifying the viewport while the image
       stays at 1x (which cropped the wrong region entirely). */
    img{position:absolute;left:0;top:0;max-width:none;transform-origin:0 0;
        transform:scale(${scale}) translate(${-Math.round(xPx)}px, ${-Math.round(yPx)}px)}
  </style></head><body><div><img src="${fileUrl(srcPath)}" alt=""></div></body></html>`;
  await shootHtml(page, html, outPath, width, height);
  return { width, height };
}

export async function coverCrop(page, srcPath, outPath, width, height) {
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>
    *{margin:0;padding:0;box-sizing:border-box}
    body{width:${width}px;height:${height}px;overflow:hidden;background:#000}
    img{width:${width}px;height:${height}px;object-fit:cover;display:block}
  </style></head><body><img src="${fileUrl(srcPath)}" alt=""></body></html>`;
  await shootHtml(page, html, outPath, width, height);
  return { width, height };
}

