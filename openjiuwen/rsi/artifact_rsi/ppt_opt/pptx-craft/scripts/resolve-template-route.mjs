#!/usr/bin/env node
/**
 * 模板源分支判定：把「模板包 / 模板复用 / 风格沿用」的分支收敛到唯一一处。
 *
 * 存在的理由：这两条路由原本是 SKILL.md 里的两行并列条件（模板目录含 template.json /
 * 包内含 fill/fill.json），同一判断又在 template-pack.md、template-fill.md、
 * editing-source.md 里各写了一遍，口径还互相打架——一个裸 .pptx 附件两行都不命中，
 * 于是同一句 prompt 在两个会话里走出两种结果（一次走模板建包、一次复制副本改文字）。
 * 判定只留一份代码：文档只贴命令，不描述门禁。
 *
 * 分支（顺序写死，见 template-pack.md §0）：
 *   ① fill-direct：给了原始 .pptx、包内无任何契约 → 现场 build-fill-contract
 *   ② fill      ：{pack}/fill/fill.json 存在 → template-fill
 *   ③ preset    ：{pack}/template.json 存在（C1 预置形态包）
 *   ④ adapt     ：只有 template-manifest.json（C2 存量 HTML 包）
 *   ⑤ error     ：既无契约又无可用源
 * ②③④ 先于 ① 里的"包优先"：模板包一律是视觉权威；新包可能同时留着
 * template-manifest.json（实测 .office-claw/ppt-template/中国红浅灰商务），
 * 所以 fill 必须先于 adapt 判，否则会把它当存量包重适配。
 *
 * 输出（stdout，单个 JSON）：
 *   { schemaVersion, branch, reason, packDir, sourcePath, fillDir, shape, next, warnings }
 * 退出码：0 有可执行分支；1 终止分支（error）；2 用法错误。
 */
import { existsSync, readFileSync, realpathSync, statSync } from 'node:fs';
import { isAbsolute, join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';

export const SCHEMA_VERSION = 1;

const PPTX_RE = /\.pptx$/i;
const UNSUPPORTED_RE = /\.(ppt|pot|potx|pptm|pdf)$/i;

const isDir = (p) => Boolean(p) && existsSync(p) && statSync(p).isDirectory();
const isFile = (p) => Boolean(p) && existsSync(p) && statSync(p).isFile();

function readCategory(templateJsonPath) {
  try {
    const parsed = JSON.parse(readFileSync(templateJsonPath, 'utf8'));
    return typeof parsed?.category === 'string' ? parsed.category : null;
  } catch {
    return null;
  }
}

/** 只读机器事实，不推测文件名。 */
export function detectTemplateShape({ packDir, sourcePath } = {}) {
  const pack = packDir ? resolve(packDir) : null;
  const source = sourcePath ? resolve(sourcePath) : null;
  const packExists = isDir(pack);
  return {
    packProvided: Boolean(pack),
    packExists,
    hasFillContract: packExists && isFile(join(pack, 'fill', 'fill.json')),
    hasTemplateJson: packExists && isFile(join(pack, 'template.json')),
    hasTemplateManifest: packExists && isFile(join(pack, 'template-manifest.json')),
    sourceProvided: Boolean(source),
    sourceExists: isFile(source),
    sourceIsPptx: Boolean(source) && PPTX_RE.test(source),
    sourceIsUnsupportedFormat: Boolean(source) && UNSUPPORTED_RE.test(source),
  };
}

const buildFillContractCmd = (source, fillDir) =>
  `node {skill_root}/pptx-craft/scripts/fill/build-fill-contract.mjs --source "${source}" --out "${fillDir}"`;

function route(branch, reason, payload) {
  return { schemaVersion: SCHEMA_VERSION, branch, reason, ...payload };
}

/**
 * @param {object} input
 * @param {string} [input.packDir]  模板目录（产品注入或用户点名）
 * @param {string} [input.sourcePath] 原始 .pptx（附件/路径）
 * @param {string} [input.outDir] 输出目录，用于给出 fillDir 与 next 命令
 * @returns {{schemaVersion:number,branch:'fill'|'fill-direct'|'preset'|'adapt'|'error',reason:string,packDir:string|null,sourcePath:string|null,fillDir:string|null,shape:object,next:string,warnings:string[]}}
 */
export function resolveTemplateRoute({ packDir, sourcePath, outDir } = {}) {
  const shape = detectTemplateShape({ packDir, sourcePath });
  const pack = shape.packProvided ? resolve(packDir) : null;
  const source = shape.sourceProvided ? resolve(sourcePath) : null;
  const out = outDir ? resolve(outDir) : null;
  const warnings = [];
  const base = { packDir: pack, sourcePath: source, shape, warnings };

  // ②③④ 包优先：模板包一律是视觉权威（顺序 ② > ③ > ④）
  const fromPack = shape.packExists ? branchFromPack({ pack, source, out, shape, warnings }) : null;
  if (fromPack) return route(fromPack.branch, fromPack.reason, { ...base, ...fromPack.payload });
  if (shape.packExists) {
    warnings.push('模板目录里没有 fill 契约、template.json 与 template-manifest.json，按裸源处理');
  }

  // ① 原始 .pptx 直连 fill 契约
  const fromSource = branchFromSource({ source, out, shape });
  if (fromSource) return route(fromSource.branch, fromSource.reason, { ...base, ...fromSource.payload });

  // ⑤ 都没有
  return route('error', 'missing_template_source', {
    ...base,
    fillDir: null,
    next: '既没有模板目录也没有原始 .pptx：先向用户要一份版式来源，再判定',
  });
}

/** 包内已有契约或形态清单时直接定位分支；都没有则返回 null（交给源分支或报错）。 */
function branchFromPack({ pack, source, out, shape, warnings }) {
  if (shape.hasFillContract) {
    const fillDir = join(pack, 'fill');
    const outPath = out ? join(out, '_work', 'capacity.json') : '{output_dir}/_work/capacity.json';
    return {
      branch: 'fill',
      reason: 'pack_has_fill_contract',
      payload: {
        fillDir,
        next: `node {skill_root}/pptx-craft/scripts/fill/measure-capacity.mjs --contract "${join(fillDir, 'fill.json')}" --out "${outPath}"`,
      },
    };
  }
  if (shape.hasTemplateJson) {
    const category = readCategory(join(pack, 'template.json'));
    if (category !== 'preset') {
      warnings.push(`template.json.category=${category ?? '(缺失)'}，不是 preset；按 C1 判定前先核对形态`);
    }
    const probe = out ? join(out, 'probe.pptx') : '{output_dir}/probe.pptx';
    return {
      branch: 'preset',
      reason: 'pack_has_template_json',
      payload: {
        fillDir: null,
        next: `node {skill_root}/pptx-craft/scripts/prepare-assets.mjs --template-dir "${pack}" --output "${probe}" --request-id template-pack-probe-001`,
      },
    };
  }
  if (shape.hasTemplateManifest) {
    if (!shape.sourceExists) {
      return {
        branch: 'error',
        reason: 'html_pack_without_source',
        payload: {
          fillDir: null,
          next: '模板包需要源 .pptx 才能生成原生铬层母版；向用户索取源稿后重跑，不得跳过模板直接用预置风格',
        },
      };
    }
    return {
      branch: 'adapt',
      reason: 'pack_has_template_manifest',
      payload: {
        fillDir: null,
        next: `node {skill_root}/pptx-craft/scripts/adapt-template-pack.mjs --pack "${pack}" --source "${source}" --out "${out ?? '{output_dir}'}"`,
      },
    };
  }
  return null;
}

/** 没有可用包时：原始 .pptx 走 fill-direct；格式/存在性问题直接终止。 */
function branchFromSource({ source, out, shape }) {
  if (!shape.sourceProvided) return null;
  if (!shape.sourceExists) {
    return {
      branch: 'error',
      reason: 'source_not_found',
      payload: { fillDir: null, next: `源文件不存在：${source}；确认路径或让用户重新上传` },
    };
  }
  if (!shape.sourceIsPptx) {
    return {
      branch: 'error',
      reason: 'unsupported_source_format',
      payload: {
        fillDir: null,
        next: 'fill 链路只支持 .pptx；.ppt/.pot/.pdf 先由用户转换，不在本技能内做格式转换',
      },
    };
  }
  const fillDir = out ? join(out, 'fill') : null;
  return {
    branch: 'fill-direct',
    reason: shape.packExists ? 'pack_has_no_contract' : 'raw_pptx_source',
    payload: {
      fillDir,
      next: buildFillContractCmd(source, fillDir ?? '{output_dir}/fill'),
    },
  };
}

function main(argv) {
  const { values } = parseArgs({
    args: argv,
    options: {
      pack: { type: 'string' },
      source: { type: 'string' },
      out: { type: 'string' },
      help: { type: 'boolean' },
    },
    allowPositionals: false,
  });
  if (values.help) {
    console.log(
      '用法: resolve-template-route.mjs [--pack <模板目录>] [--source <原始.pptx>] [--out <输出目录>]\n' +
        '输出 JSON：{ branch, reason, packDir, sourcePath, fillDir, shape, next, warnings }\n' +
        'branch ∈ fill | fill-direct | preset | adapt | error（退出码 0；error 为 1）',
    );
    return 0;
  }
  if (!values.pack && !values.source) {
    console.error('至少给 --pack 或 --source 之一（用 --help 看用法）');
    return 2;
  }
  for (const [flag, value] of [
    ['--pack', values.pack],
    ['--source', values.source],
    ['--out', values.out],
  ]) {
    if (value && !isAbsolute(value)) {
      console.error(`${flag} 需要绝对路径：${value}`);
      return 2;
    }
  }
  const result = resolveTemplateRoute({
    packDir: values.pack,
    sourcePath: values.source,
    outDir: values.out,
  });
  console.log(JSON.stringify(result, null, 2));
  return result.branch === 'error' ? 1 : 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  process.exitCode = main(process.argv.slice(2));
}
