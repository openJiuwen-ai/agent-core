#!/usr/bin/env node
/**
 * 准备 fill 工作副本：校验源稿与契约一致，再走已有的 prepare-pptx-copy（字节复制 + 回执）。
 *
 *   prepare-fill-copy.mjs --contract <fill.json> [--source <源.pptx>] --output <绝对路径.pptx> --request-id <id>
 *
 * `--source` 缺省取契约所在目录下的 `source.file`。
 */
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, isAbsolute, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const sha256 = (buf) => createHash('sha256').update(buf).digest('hex');

function main() {
  const { values } = parseArgs({
    options: {
      contract: { type: 'string' },
      source: { type: 'string' },
      output: { type: 'string' },
      'request-id': { type: 'string' },
      help: { type: 'boolean' },
    },
  });
  if (values.help || !values.contract || !values.output || !values['request-id']) {
    console.log('用法: prepare-fill-copy.mjs --contract <fill.json> [--source <源.pptx>] --output <绝对路径.pptx> --request-id <id>');
    process.exit(values.help ? 0 : 2);
  }
  const contractPath = resolve(values.contract);
  const contract = JSON.parse(readFileSync(contractPath, 'utf8'));
  const source = values.source ? resolve(values.source) : resolve(dirname(contractPath), contract.source?.file ?? '');
  if (!existsSync(source)) throw new Error(`源稿不存在：${source}`);
  if (!isAbsolute(values.output)) throw new Error('--output 必须是绝对路径');
  const actual = sha256(readFileSync(source));
  if (contract.source?.sha256 && actual !== contract.source.sha256) {
    throw new Error('源稿与契约 sha256 不一致，模板可能已被修改；请重新生成模板');
  }
  const cli = fileURLToPath(new URL('../../packages/cli/dist/cli.js', import.meta.url));
  const copied = spawnSync(process.execPath, [cli, 'prepare-pptx-copy', '--source', source, '--output', resolve(values.output), '--request-id', values['request-id']], { encoding: 'utf8' });
  if (copied.error) throw copied.error;
  if (copied.status !== 0) throw new Error(copied.stderr.trim() || copied.stdout.trim() || '复制失败');
  const receipt = JSON.parse(copied.stdout);
  console.log(JSON.stringify({
    workingPath: receipt.workingPath,
    requestId: values['request-id'],
    receiptPath: receipt.receiptPath,
    reused: receipt.reused,
    opened: false,
    templateId: contract.templateId,
    pageCount: contract.pages?.length ?? 0,
  }, null, 2));
}

try {
  if (process.argv[1] && process.argv[1].endsWith('prepare-fill-copy.mjs')) main();
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
