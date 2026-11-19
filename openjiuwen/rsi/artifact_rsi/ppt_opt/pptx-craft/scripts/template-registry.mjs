/**
 * 模板登记的**身份解析**：用 `template.json.id` 定位模板目录，而不是保存路径。
 *
 * 存在理由：一次真实会话里，finalize 把准备好的目录改名（`20261024_075417_016` →
 * `橙红灰行业调研报告`），而调用方记的是旧路径——于是它的清理动作对了一个已经不存在的目录，
 * 事后从日志完全看不出删没删成。会话目录也各层各造时间戳（一层用本地时间、一层用 UTC），
 * 同一棵树里出现两套时间基准。
 *
 * 病根是“路径即身份”。这里把身份换成 `template.json.id`（模板包本来就有，只是没人用它当身份），
 * 目录名只作展示。改名、换根、换机器都不影响解析。
 *
 * 用法：
 *   node scripts/template-registry.mjs list [--root <dir>]...
 *   node scripts/template-registry.mjs resolve <id> [--root <dir>]...
 */
import { existsSync, realpathSync } from 'node:fs';
import { readdir, readFile } from 'node:fs/promises';
import { isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

/** 默认搜索根：生产落位目录 + 仓库自带的 17 套预置。 */
export function defaultRoots(repoRoot) {
  return [
    join(repoRoot, '.office-claw', 'ppt-template'),
    join(repoRoot, 'office-claw-skills', 'pptx-craft', 'references', 'styles'),
  ];
}

/** 从脚本位置向上找仓库根（含 packages/pptx-engine 的那一层）。 */
export function findRepoRoot(startDir = fileURLToPath(new URL('.', import.meta.url))) {
  let dir = resolve(startDir);
  for (let i = 0; i < 8; i += 1) {
    if (existsSync(join(dir, 'packages', 'pptx-engine')) && existsSync(join(dir, 'office-claw-skills'))) return dir;
    const parent = resolve(dir, '..');
    if (parent === dir) break;
    dir = parent;
  }
  throw new Error('找不到仓库根（需同时含 packages/pptx-engine 与 office-claw-skills）');
}

/**
 * 读一个目录的 template.json；没有 template.json 就返回 null（不是模板目录）。
 * 文件存在但读不出/解析不了/缺字段时抛错——扫描方按目录兜住并记入 skipped。
 */
export async function readTemplateManifest(dir) {
  const manifestPath = join(dir, 'template.json');
  if (!existsSync(manifestPath)) return null;
  let manifest;
  try {
    manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  } catch (error) {
    throw new Error(`template.json 不可读：${manifestPath}（${error.message}）`);
  }
  if (!manifest?.id || !manifest?.chrome?.file) {
    throw new Error(`template.json 缺少 id 或 chrome.file：${manifestPath}`);
  }
  return manifest;
}

/** 扫描用：坏 template.json 不能拖垮整个列表，记一笔跳过继续扫。 */
async function tryReadManifest(dir, skipped) {
  try {
    return await readTemplateManifest(dir);
  } catch (error) {
    skipped.push({ dir, error: error.message });
    return null;
  }
}

/**
 * 列出搜索根下所有模板（按 id 去重）。
 *
 * 只下探两层：直接的 `<root>/<id>/` 与包一层命名空间的 `<root>/<group>/<id>/`。
 * 模板目录一定含 template.json，所以不需要更深的递归。
 */
export async function scanTemplates(roots) {
  const found = new Map();
  const skipped = [];
  for (const root of roots) {
    if (!existsSync(root)) continue;
    let entries = [];
    try {
      entries = await readdir(root, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
      const direct = join(root, entry.name);
      const manifest = await tryReadManifest(direct, skipped);
      if (manifest) {
        if (!found.has(manifest.id)) found.set(manifest.id, { id: manifest.id, dir: direct, manifest });
        continue;
      }
      let nested = [];
      try {
        nested = await readdir(direct, { withFileTypes: true });
      } catch {
        continue;
      }
      for (const inner of nested) {
        if (!inner.isDirectory() || inner.name.startsWith('.')) continue;
        const child = join(direct, inner.name);
        const childManifest = await tryReadManifest(child, skipped);
        if (childManifest && !found.has(childManifest.id)) {
          found.set(childManifest.id, { id: childManifest.id, dir: child, manifest: childManifest });
        }
      }
    }
  }
  return { templates: [...found.values()].sort((a, b) => a.id.localeCompare(b.id)), skipped };
}

/** 列出搜索根下所有可读模板（坏的跳过；要看跳过了哪些用 scanTemplates）。 */
export async function listTemplates(roots) {
  return (await scanTemplates(roots)).templates;
}

function describeSkipped(skipped) {
  return skipped.length ? `已跳过 ${skipped.length} 个不可用的模板目录：${skipped.map((one) => one.error).join('；')}。` : '';
}

/**
 * 用 id 解析模板目录。
 *
 * 解析不到时**列出实际可见的 id**——改名或换根之后，调用方需要知道现在有什么，
 * 而不是收到一句“找不到”。
 */
export async function resolveTemplateDir(id, { roots = defaultRoots(findRepoRoot()) } = {}) {
  const { templates: all, skipped } = await scanTemplates(roots);
  const hit = all.find((one) => one.id === id);
  if (hit) return hit;
  const visible = all.map((one) => one.id);
  throw new Error(
    `模板 id "${id}" 未在搜索根下找到。可见模板（${visible.length}）：${visible.join(', ') || '（无）'}。` +
      describeSkipped(skipped) +
      `搜索根：${roots.join(', ')}`,
  );
}

/** 解析目录参数：既接受模板 id，也接受一个已经是模板目录的绝对/相对路径。 */
export async function resolveTemplateArg(arg, options) {
  if (arg && (isAbsolute(arg) || arg.includes('/')) && existsSync(join(arg, 'template.json'))) {
    const manifest = await readTemplateManifest(arg);
    return { id: manifest.id, dir: resolve(arg), manifest };
  }
  return resolveTemplateDir(arg, options);
}

// ── CLI ─────────────────────────────────────────────────────────────────
function parseArgs(argv) {
  const roots = [];
  const rest = [];
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--root') {
      roots.push(resolve(argv[i + 1] ?? ''));
      i += 1;
    } else rest.push(argv[i]);
  }
  return { command: rest[0], id: rest[1], roots: roots.length ? roots : defaultRoots(findRepoRoot()) };
}

// 两侧都取 realpath 再转 URL 比：经 `.claude/skills` 软链调用时 argv[1] 是软链路径，
// 且手拼 `file://` 遇到 # / ? 会被当成 hash/query——两种情况都会让 CLI 静默空转并以 0 退出。
const isDirectRun = (() => {
  if (!process.argv[1]) return false;
  try {
    return pathToFileURL(realpathSync(process.argv[1])).href === pathToFileURL(realpathSync(fileURLToPath(import.meta.url))).href;
  } catch {
    return false;
  }
})();

if (isDirectRun) {
  const { command, id, roots } = parseArgs(process.argv.slice(2));
  try {
    if (command === 'list') {
      const { templates: all, skipped } = await scanTemplates(roots);
      for (const one of all) {
        console.log(`${one.id}\t${one.manifest.category ?? '-'}\t${one.dir}`);
      }
      for (const one of skipped) console.error(`跳过：${one.error}`);
      console.log(`共 ${all.length} 个模板；搜索根：${roots.join(', ')}`);
    } else if (command === 'resolve' && id) {
      const hit = await resolveTemplateDir(id, { roots });
      console.log(`${hit.id}\t${hit.dir}`);
    } else {
      console.error('用法: node template-registry.mjs list|resolve <id> [--root <dir>]...');
      process.exit(2);
    }
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
