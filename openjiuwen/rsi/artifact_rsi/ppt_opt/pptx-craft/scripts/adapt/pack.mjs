/**
 * 模板包读取与通用工具：定位同仓库的 pptx-engine、读写 JSON、读取模板包 spec。
 *
 * pptx-engine 在仓库里没有 workspace 链接（技能目录 node_modules 下不存在 @relay/pptx-engine），
 * 因此按目录向上找 packages/pptx-engine/dist/index.js。
 */
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

// ── 定位同仓库的 pptx-engine（无 workspace 链接，按目录向上找）────────────
export async function loadEngine(startDir) {
  let dir = resolve(startDir);
  for (let i = 0; i < 8; i += 1) {
    const candidate = join(dir, 'packages', 'pptx-engine', 'dist', 'index.js');
    if (existsSync(candidate)) return import(pathToFileURL(candidate).href);
    const parent = dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  throw new Error('找不到 packages/pptx-engine/dist/index.js；请先 pnpm build');
}

export const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');
export const readJson = async (p) => JSON.parse(await readFile(p, 'utf8'));
export const writeJson = async (p, data) => {
  await mkdir(dirname(p), { recursive: true });
  await writeFile(p, `${JSON.stringify(data, null, 2)}\n`, 'utf8');
};

export const die = (message) => {
  throw new Error(message);
};

// ── A1：读取模板包 ──────────────────────────────────────────────────────
export async function loadPack(packDir) {
  const specPath = join(packDir, 'template-spec.json');
  if (!existsSync(specPath)) die(`模板包缺少 template-spec.json：${packDir}`);
  const spec = await readJson(specPath);
  if (!spec.slide_size) die('template-spec.json 缺少 slide_size');
  if (!spec.page_appearance?.variants?.length) die('template-spec.json 缺少 page_appearance.variants');
  return spec;
}
