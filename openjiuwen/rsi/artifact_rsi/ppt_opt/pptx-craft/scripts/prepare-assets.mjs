#!/usr/bin/env node
/** Copy a preset chrome PPTX through the idempotent CLI operation. */
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { constants, copyFileSync, existsSync, lstatSync, mkdirSync, readFileSync, realpathSync } from 'node:fs';
import { basename, dirname, extname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { parseArgs } from 'node:util';
import { fileURLToPath } from 'node:url';

const help = 'Usage: prepare-assets.mjs --template-dir <preset-directory> --output <absolute/topic.pptx> --request-id <id>';
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const contains = (parent, child) => { const part = relative(parent, child); return part === '' || (part !== '..' && !part.startsWith(`..${sep}`) && !isAbsolute(part)); };

// outputDir 可能还不存在：取最近的已存在祖先做 realpath 再拼回余下段，否则 /tmp → /private/tmp
// 这类软链会让 contains 失配，输出落进预置源目录。
function realpathOfNearest(path) {
  let head = path;
  const tail = [];
  while (!existsSync(head)) {
    const parent = dirname(head);
    if (parent === head) return path;
    tail.unshift(basename(head));
    head = parent;
  }
  return join(realpathSync(head), ...tail);
}

try {
  const { values } = parseArgs({ options: { 'template-dir': { type: 'string' }, output: { type: 'string' },
    'request-id': { type: 'string' }, help: { type: 'boolean' } } });
  if (values.help) { console.log(help); process.exit(0); }
  if (!values['template-dir'] || !values.output || !isAbsolute(values.output) || extname(values.output).toLowerCase() !== '.pptx' ||
      !/^[a-zA-Z0-9_-]{1,128}$/.test(values['request-id'] ?? '')) throw new Error(help);
  const templateDir = realpathSync(resolve(values['template-dir']));
  const outputDir = resolve(dirname(values.output));
  if (contains(templateDir, realpathOfNearest(outputDir))) throw new Error('Output must be separate from preset source.');
  const manifestPath = join(templateDir, 'template.json');
  const pptxPath = join(templateDir, 'template.pptx');
  const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
  if (manifest.category !== 'preset' || manifest.chrome?.file !== 'template.pptx' || manifest.style !== undefined)
    throw new Error('Expected a preset chrome manifest without a style declaration.');
  const chromeHash = hash(readFileSync(pptxPath));
  if (manifest.chrome.sha256 && manifest.chrome.sha256 !== chromeHash) throw new Error('Preset PPTX hash differs from template.json.');
  mkdirSync(outputDir, { recursive: true });
  const workingPath = join(realpathSync(outputDir), basename(values.output));
  const targetManifest = join(outputDir, 'template.json');
  if (existsSync(targetManifest)) {
    const info = lstatSync(targetManifest);
    if (!info.isFile() || info.nlink !== 1 || hash(readFileSync(targetManifest)) !== hash(readFileSync(manifestPath)))
      throw new Error(`Existing output asset differs or is linked: ${targetManifest}`);
  }
  const cli = fileURLToPath(new URL('../packages/cli/dist/cli.js', import.meta.url));
  const copied = spawnSync(process.execPath, [cli, 'prepare-pptx-copy', '--source', pptxPath,
    '--output', workingPath, '--request-id', values['request-id']], { encoding: 'utf8' });
  if (copied.error) throw copied.error;
  if (copied.status !== 0) throw new Error(copied.stderr.trim() || copied.stdout.trim() || 'PPTX copy failed');
  const pptx = JSON.parse(copied.stdout);
  if (!existsSync(targetManifest)) copyFileSync(manifestPath, targetManifest, constants.COPYFILE_EXCL);
  console.log(JSON.stringify({ templateDir, workingPath, requestId: values['request-id'], manifestPath: targetManifest, pptx }));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
