#!/usr/bin/env node
// research-script.mjs — 大纲一次深抓，按页写出 research-P{N}.json
// 管抓/评/停，不搜索——搜索归 planner，来源由大纲的「已搜索来源」给。
// 不管哪句是结论；正文留给页 agent 抽主张。
//
// 用法：
//   node research-script.mjs --outline outline.md --out-dir DIR --depth L2 [--depths 5:L3]
//   node research-script.mjs --spec spec.json --out research-P5.json   # 单页重放
// 退出码：0 全部充分 / 2 有页不充分（产物仍写出）/ 1 参数非法

import { mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { lookup } from 'node:dns/promises';
import { BlockList, isIP } from 'node:net';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const BUDGET = {
  L1: { maxQueries: 3, maxFetch: 3, maxFacts: 8, minSources: 2 },
  L2: { maxQueries: 5, maxFetch: 5, maxFacts: 12, minSources: 3 },
  L3: { maxQueries: 8, maxFetch: 8, maxFacts: 16, minSources: 5 },
};
const MIN_CHARS = 500;
const REFILL_MAX = 5; // 槽位被空壳/失败占掉时，最多额外补抓多少条剩余已知源再放弃
// 边界要同时认 `/`、`-` 与结尾：实测 claude.ai 的空壳路径是 /login-Claude 而非 /login
const JUNK_PATH = /\/(login|log-in|signin|sign-in|signup|sign-up|register|auth|account)([-/?]|$)/i;
// 登录/注册/账户页抓回来必然是空壳，进池子只会白占名额
function junkUrl(u) {
  try { return JUNK_PATH.test(new URL(u).pathname); } catch { return true; }
}
const KEEP_CHARS = 2000;
const TEXT_CAP = 6000;
const PAGE_CONCURRENCY = 4;
const FETCH_MS = 15000;
const MAX_BYTES = 1_000_000;
const UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36';

// 相关判据：至少命中 2 个查询词。单个词命中一律不算——"2026"/"5.1" 这类含数字词在页脚、
// 版本号里随处可见，旧规则只要命中一个就当相关，会把营销页/首页判成有效来源。
function isRelevant(text, terms) {
  let hits = 0;
  const low = text.toLowerCase();
  for (const t of terms) {
    if (t && low.includes(t.toLowerCase()) && ++hits >= 2) return true;
  }
  return false;
}

// 国内站点常见 GBK/GB2312：先看响应头 charset，再嗅探 <meta charset>，都没有才按 UTF-8。
function decodeBody(buf, contentType) {
  const decode = (label) => {
    try { return new TextDecoder(label, { fatal: false }).decode(buf); } catch { return null; }
  };
  const fromHeader = /charset=["']?([\w-]+)/i.exec(contentType)?.[1];
  if (fromHeader) {
    const text = decode(fromHeader);
    if (text !== null) return text;
  }
  const head = new TextDecoder('latin1').decode(buf.slice(0, 2048));
  const fromMeta = /<meta[^>]+charset=["']?([\w-]+)/i.exec(head)?.[1];
  if (fromMeta) {
    const text = decode(fromMeta);
    if (text !== null) return text;
  }
  return decode('utf-8');
}

// ── SSRF 闸 ──────────────────────────────────────────────────────────────
// 已知来源来自大纲（模型产物），不可信：只放行解析到公网地址的 http(s)。BlockList 对 IPv4 规则
// 也会匹配 IPv4-mapped IPv6（含 ::ffff:7f00:1 十六进制写法），故 v4 段只登记一次。
// 残余风险：fetch 会再解析一次（DNS rebinding），无第三方依赖时无法把校验过的地址钉给 fetch。
const MAX_REDIRECTS = 3;
const BLOCKED = (() => {
  const list = new BlockList();
  for (const [net, bits] of [
    ['0.0.0.0', 8], ['10.0.0.0', 8], ['100.64.0.0', 10], ['127.0.0.0', 8], ['169.254.0.0', 16],
    ['172.16.0.0', 12], ['192.0.0.0', 24], ['192.168.0.0', 16], ['198.18.0.0', 15], ['224.0.0.0', 3],
  ]) list.addSubnet(net, bits, 'ipv4');
  list.addAddress('::', 'ipv6');
  list.addAddress('::1', 'ipv6');
  for (const [net, bits] of [['fc00::', 7], ['fe80::', 10], ['fec0::', 10], ['ff00::', 8]]) list.addSubnet(net, bits, 'ipv6');
  return list;
})();

function blockedAddress(address) {
  const family = isIP(address);
  if (!family) return true; // 不是合法 IP 一律拒
  return BLOCKED.check(address, family === 6 ? 'ipv6' : 'ipv4');
}

let resolveHost = lookup;
/** 测试注入点：用确定的解析结果替换真实 DNS，避免离线环境下用例随网络波动。 */
function setHostResolver(fn) {
  resolveHost = fn ?? lookup;
}

async function assertPublicUrl(raw) {
  let url;
  try { url = new URL(raw); } catch { throw new Error(`invalid url: ${raw}`); }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') throw new Error(`blocked scheme: ${url.protocol}`);
  if (url.username || url.password) throw new Error('blocked: credentials in url');
  const host = url.hostname.replace(/^\[|\]$/g, '');
  const addresses = isIP(host) ? [host] : (await resolveHost(host, { all: true, verbatim: true })).map((a) => a.address);
  if (!addresses.length) throw new Error(`dns: no address for ${host}`);
  const bad = addresses.find(blockedAddress);
  if (bad) throw new Error(`blocked non-public address: ${host} -> ${bad}`);
  return url;
}

// 边读边计数，到 MAX_BYTES 就取消流：arrayBuffer() 会先把整个响应读进内存。
async function readCapped(res) {
  const reader = res.body?.getReader?.();
  if (!reader) return new Uint8Array(await res.arrayBuffer()).slice(0, MAX_BYTES);
  const chunks = [];
  let size = 0;
  try {
    while (size < MAX_BYTES) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
      size += value.byteLength;
    }
  } finally {
    if (size >= MAX_BYTES) await reader.cancel().catch(() => {});
    else reader.releaseLock?.();
  }
  const out = new Uint8Array(Math.min(size, MAX_BYTES));
  let at = 0;
  for (const chunk of chunks) {
    const part = chunk.subarray(0, out.length - at);
    out.set(part, at);
    at += part.length;
    if (at >= out.length) break;
  }
  return out;
}

async function fetchText(startUrl) {
  const signal = AbortSignal.timeout(FETCH_MS);
  let url = startUrl;
  let res;
  // 手动跟跳：每一跳都重新过 SSRF 闸，公网页 302 到 127.0.0.1 / 元数据地址也拦得住。
  for (let hop = 0; ; hop++) {
    const checked = await assertPublicUrl(url);
    res = await fetch(checked.href, {
      headers: { 'User-Agent': UA, 'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8' },
      signal,
      redirect: 'manual',
    });
    if (!(res.status >= 300 && res.status < 400)) break;
    const location = res.headers.get('location');
    await res.body?.cancel?.().catch(() => {});
    if (!location) throw new Error(`HTTP ${res.status} without location`);
    if (hop >= MAX_REDIRECTS) throw new Error(`too many redirects (>${MAX_REDIRECTS})`);
    url = new URL(location, checked).href;
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const ct = res.headers.get('content-type') ?? '';
  if (!/text\/|json|xml|javascript/i.test(ct)) {
    await res.body?.cancel?.().catch(() => {});
    throw new Error(`non-text content-type: ${ct}`);
  }
  // content-length 只是声明，分块传输时没有，也可能撒谎：真正的上限由 readCapped 执行。
  const buf = await readCapped(res);
  const html = decodeBody(buf, ct);
  return ct.includes('html') || /<html|<body|<div/i.test(html.slice(0, 2000)) ? extractMain(html) : html;
}

function extractMain(html) {
  let s = html
    .replace(/<script[\s\S]*?<\/script>/gi, ' ').replace(/<style[\s\S]*?<\/style>/gi, ' ')
    .replace(/<(nav|header|footer|aside|noscript|svg|form)[\s\S]*?<\/\1>/gi, ' ');
  const main = s.match(/<(article|main)[\s\S]*?<\/\1>/i);
  if (main) s = main[0];
  return decodeEntities(s.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()).slice(0, TEXT_CAP);
}

function keepText(text, dataNeeds) {
  if (text.length <= KEEP_CHARS) return text;
  const windows = [];
  for (const need of dataNeeds) {
    if (!need) continue;
    const i = text.toLowerCase().indexOf(need.toLowerCase());
    if (i >= 0) windows.push(text.slice(Math.max(0, i - 200), i + need.length + 600));
  }
  if (!windows.length) return text.slice(0, KEEP_CHARS);
  return [...new Set(windows)].join(' … ').slice(0, KEEP_CHARS);
}

function extractFacts(text, dataNeeds, url, title) {
  const sentences = text.split(/(?<=[。！？；!?])\s*|\.\s+(?!\d)/).map((x) => x.trim())
    .filter((x) => x.length >= 20 && x.length <= 220 && /\d/.test(x));
  const seen = new Set();
  const scored = [];
  for (const sent of sentences) {
    const key = sent.slice(0, 60);
    if (seen.has(key)) continue;
    seen.add(key);
    let sc = 1;
    if (/[%‰]|百万|千万|亿|万|billion|million|trillion|倍|×|x(?=\d)/i.test(sent)) sc += 2;
    for (const need of dataNeeds) if (need && sent.toLowerCase().includes(need.toLowerCase())) sc += 2;
    if (sentences.indexOf(sent) < sentences.length * 0.3) sc += 1;
    scored.push({ text: sent, url, title, score: sc });
  }
  scored.sort((a, b) => b.score - a.score);
  return scored.slice(0, 6);
}

// 只从 planner 提供的已知来源构造槽位：脚本不再有候选池，因此不再有第二来源。
function pickSlots(knownSources, maxFetch) {
  const seen = new Set();
  const slots = [];
  for (const u of knownSources) {
    if (junkUrl(u)) continue;
    const k = normalizeUrl(u);
    if (seen.has(k)) continue;
    seen.add(k);
    slots.push({ url: u, title: '(指定来源)', snippet: '', pubDate: '' });
    if (slots.length >= maxFetch) break;
  }
  return slots;
}

// 已知源里前几个是空壳/抓取失败时，顺位启用剩下的已知源补齐有效来源数。
async function refillSlots(sources, remaining, terms, B, grab) {
  const usable = (s) => s.status === 'ok' && (s.fetchedChars ?? 0) >= MIN_CHARS && isRelevant(s._text ?? '', terms);
  const spent = new Set(sources.map((s) => normalizeUrl(s.url)));
  const pool = remaining.filter((u) => !spent.has(normalizeUrl(u)));
  const dead = sources.filter((s) => !usable(s)).length;
  let added = 0;
  while (sources.filter(usable).length < B.minSources && pool.length && added < REFILL_MAX) {
    const url = pool.shift();
    sources.push(await grab({ url, title: '(指定来源)', snippet: '', pubDate: '' }, B.maxFetch + added));
    added++;
  }
  return { added, dead };
}

async function researchPage(spec) {
  const depth = BUDGET[spec.depth] ? spec.depth : 'L2';
  const B = BUDGET[depth];
  const queries = (spec.queries ?? []).filter(Boolean).slice(0, B.maxQueries);
  const knownSources = (spec.knownSources ?? []).filter((u) => /^https?:\/\//.test(u));
  const dataNeeds = spec.dataNeeds ?? [];
  const result = {
    page: spec.page ?? null, depth, generatedAt: new Date().toISOString(), mode: spec.mode ?? 'search',
    // knownSources 留空，下面由 pickSlots 的**实际**槽位回填（junk/重复 URL 会被跳过，
    // 槽位数可能少于 B.maxFetch；用 B.maxFetch 预填会虚报）。
    queries, knownSources: [],
    sources: [], facts: [], sufficient: false, notes: [],
  };

  if (spec.mode === 'no_search') {
    result.mode = 'no_search';
    result.sufficient = true;
    result.notes.push('未检索，本页证据见 outline');
    return result;
  }
  if (!queries.length && !knownSources.length) {
    result.notes.push('无研究查询且无已搜索来源');
    return result;
  }

  if (!knownSources.length) {
    result.notes.push('无已搜索来源（planner 未提供）');
    return result;
  }

  const terms = [...new Set(queries.flatMap((q) => q.split(/\s+/)).concat(dataNeeds).filter((t) => t && t.length >= 2))];
  const slots = pickSlots(knownSources, B.maxFetch);
  result.knownSources = slots.map((s) => s.url);
  const knownSet = new Set(knownSources.map(normalizeUrl));
  const grab = async (it, si) => {
    const bonus = knownSet.has(normalizeUrl(it.url)) ? 2 : Math.max(0, 1 - si * 0.5);
    const row = { url: it.url, title: it.title, snippet: it.snippet, pubDate: it.pubDate, status: '', relevant: false };
    try {
      const raw = await fetchText(it.url);
      row.status = 'ok';
      row.fetchedChars = raw.length;
      row._text = raw;
      row._bonus = bonus;
    } catch (e) {
      row.status = `failed: ${String(e.message ?? e).slice(0, 120)}`;
    }
    return row;
  };
  result.sources = await Promise.all(slots.map((it, si) => grab(it, si)));

  const { added, dead } = await refillSlots(result.sources, knownSources.slice(B.maxFetch), terms, B, grab);
  // 分母用实际槽位数而非 B.maxFetch：pickSlots 会跳过 junk/重复 URL 且不超上限，
  // 已知源不足时用 B.maxFetch 会报出一个并不存在的槽位数。
  if (added) result.notes.push(`原 ${slots.length} 个槽位中 ${dead} 个是空壳/失败，补抓 ${added} 条已知来源`);

  const relevantSources = result.sources.filter((s) => {
    if (s.status !== 'ok' || !s._text) return false;
    s.relevant = isRelevant(s._text, terms);
    return s.relevant;
  });
  for (const s of result.sources) {
    if (s.relevant && s._text) {
      s.text = keepText(s._text, dataNeeds);
      result.facts.push(...extractFacts(s._text, dataNeeds, s.url, s.title || safeHost(s.url))
        .map((f) => ({ ...f, score: f.score + (s._bonus || 0) })));
    }
    delete s._text;
    delete s._bonus;
  }

  if (result.facts.length < 3) {
    for (const s of result.sources) {
      if (s.snippet && s.snippet.length >= 30) result.facts.push({ text: s.snippet.slice(0, 220), url: s.url, title: s.title, score: 0 });
    }
  }
  result.facts = result.facts.sort((a, b) => b.score - a.score)
    .filter((f, i, arr) => arr.findIndex((x) => x.text.slice(0, 60) === f.text.slice(0, 60)) === i)
    .slice(0, B.maxFacts);

  const valid = relevantSources.filter((s) => (s.fetchedChars ?? 0) >= MIN_CHARS);
  result.sufficient = valid.length >= B.minSources;
  if (!result.sufficient) {
    result.notes.push(`不充分：有效来源 ${valid.length}/${B.minSources}（相关且正文≥${MIN_CHARS}字）→ 证据受限`);
  }
  return result;
}

function field(block, name) {
  const m = block.match(new RegExp(`- \\*\\*${name}\\*\\*[：:]\\s*(.*)`));
  return m ? m[1].trim() : '';
}

function splitQueries(s) {
  if (!s || s.trim() === '-') return [];
  const quoted = [...s.matchAll(/"([^"]+)"/g)].map((m) => m[1].trim()).filter(Boolean);
  if (quoted.length) return quoted;
  return s.split(/[；;]/).map((x) => x.trim()).filter((x) => x && x !== '-');
}

function tokens(s) {
  return [...new Set(String(s).toLowerCase().split(/[^\p{L}\p{N}.-]+/u).filter((t) => t.length >= 2))];
}

function parseOutline(md) {
  const catalog = [];
  const srcPart = md.split(/##\s*已搜索来源/)[1] || '';
  for (const line of srcPart.split('\n')) {
    if (!line.includes('http')) continue;
    const cells = line.split('|').map((c) => c.trim()).filter((c) => c && !c.startsWith('---'));
    const url = cells.find((c) => /^https?:\/\//.test(c));
    if (!url) continue;
    // 表列序：来源名称 | 标题/描述 | URL | 简要评分 | 覆盖维度 —— 末列即覆盖维度。
    const coverage = cells.filter((c) => c !== url).pop() ?? '';
    catalog.push({ url, hay: cells.join(' '), coverage });
  }
  const pages = [];
  for (const m of md.matchAll(/### P(\d+):\s*([\s\S]*?)(?=### P\d+:|$)/g)) {
    const page = Number(m[1]);
    const block = m[2];
    const need = field(block, '研究需求');
    if (!need.includes('✅')) continue;
    const title = field(block, '标题');
    const queries = splitQueries(field(block, '研究查询'));
    const dataNeeds = splitQueries(field(block, '数据需求'));
    const pageTok = tokens([title, ...queries, ...dataNeeds].join(' '));
    const freq = {};
    for (const t of pageTok) freq[t] = catalog.filter((s) => s.hay.toLowerCase().includes(t)).length;
    const distinctive = pageTok.filter((t) => (freq[t] ?? 0) < Math.max(2, catalog.length * 0.5));
    const scored = catalog.map((s) => {
      const hay = s.hay.toLowerCase();
      return { ...s, score: distinctive.filter((t) => hay.includes(t)).length };
    }).sort((a, b) => b.score - a.score);
    // 第一优先：按「覆盖维度」列匹配本页词汇（planner 用它声明该来源服务哪一页）；
    // 无命中时回退到既有的标题/描述词重叠，避免 planner 漏写维度时整页失去来源。
    const pageBlob = [title, ...queries, ...dataNeeds].join(' ').toLowerCase();
    const byCoverage = catalog.filter((s) => s.coverage && tokens(s.coverage).some((t) => pageBlob.includes(t)));
    const knownSources = (byCoverage.length ? byCoverage : scored.filter((s) => s.score >= 1)).map((s) => s.url);
    const blob = `${title} ${queries.join(' ')}`;
    const cjk = (blob.match(/[一-鿿]/g) || []).length;
    const lat = (blob.match(/[A-Za-z]/g) || []).length;
    pages.push({ page, queries, dataNeeds, knownSources, lang: cjk >= lat ? 'zh' : 'en' });
  }
  // 先剥离 Markdown 强调标记再判：planner 会把加粗写在冒号内或只包标签，两种写法必须同判。
  const plain = md.replace(/\*\*|__/g, '');
  const mode = /搜索模式\s*[：:]\s*no_search/i.test(plain) ? 'no_search' : 'search';
  return { pages, mode };
}

function parseDepths(s) {
  const map = {};
  if (!s) return map;
  for (const part of s.split(',')) {
    const [k, v] = part.split(':').map((x) => x.trim());
    if (BUDGET[v] && /^\d+$/.test(k)) map[Number(k)] = v;
  }
  return map;
}

async function poolMap(items, n, fn) {
  const out = new Array(items.length);
  let i = 0;
  await Promise.all(Array.from({ length: Math.min(n, items.length) }, async () => {
    while (i < items.length) {
      const idx = i++;
      out[idx] = await fn(items[idx]);
    }
  }));
  return out;
}

// CLI 入口：仅在直接执行时运行，import 该模块（测试）不得触发任何抓取或 process.exit。
// 两侧都取 realpath 再比：派发模板经 `.claude/skills` 软链调用脚本，`import.meta.url` 是
// Node 解析软链后的真路径、`process.argv[1]` 是软链路径，直接比 URL 会失配 → 守卫为假
// → CLI 静默空转且退出码 0（而 0 的契约含义是「全部页充分」）。realpath 同时抹平
// Windows 反斜杠、空格/中文路径；`node -e` 下 argv[1] 缺失时走 catch 返回 false。
const isDirectRun = (() => {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
})();

if (isDirectRun) {
  const args = process.argv.slice(2);
  const get = (k) => { const i = args.indexOf(k); return i >= 0 ? args[i + 1] : undefined; };

  const specPath = get('--spec');
  const outPath = get('--out');
  const outlinePath = get('--outline');
  const outDir = get('--out-dir');
  const depthArg = get('--depth') || 'L2';
  const depthMap = parseDepths(get('--depths'));

  if (specPath && outPath) {
    let spec;
    try { spec = JSON.parse(readFileSync(specPath, 'utf8')); } catch (e) { console.error(`bad spec: ${e.message}`); process.exit(1); }
    const result = await researchPage(spec);
    writeFileSync(outPath, JSON.stringify(result, null, 2));
    console.log(summary(outPath, result));
    process.exit(result.sufficient ? 0 : 2);
  }

  if (!outlinePath || !outDir) {
    console.error('usage: node research-script.mjs --outline outline.md --out-dir DIR --depth L2 [--depths 5:L3]\n   or: node research-script.mjs --spec spec.json --out out.json');
    process.exit(1);
  }

  let md;
  try { md = readFileSync(outlinePath, 'utf8'); } catch (e) { console.error(`bad outline: ${e.message}`); process.exit(1); }
  mkdirSync(outDir, { recursive: true });
  const parsed = parseOutline(md);
  const defaultDepth = BUDGET[depthArg] ? depthArg : 'L2';

  const results = await poolMap(parsed.pages, PAGE_CONCURRENCY, async (p) => {
    const spec = {
      page: p.page,
      depth: depthMap[p.page] || defaultDepth,
      lang: p.lang,
      queries: p.queries,
      dataNeeds: p.dataNeeds,
      knownSources: p.knownSources,
      mode: parsed.mode,
    };
    const result = await researchPage(spec);
    const dest = join(outDir, `research-P${p.page}.json`);
    writeFileSync(dest, JSON.stringify(result, null, 2));
    console.log(summary(dest, result));
    return result;
  });

  if (!parsed.pages.length) {
    console.log('no ✅ pages');
    process.exit(0);
  }
  process.exit(results.every((r) => r.sufficient) ? 0 : 2);
}

// 汇总行说人话：ok/empty/failed 分开报，读到 "sufficient=false" 时不用再翻 JSON 数 status
function summary(dest, r) {
  const n = (f) => r.sources.filter(f).length;
  const ok = n((s) => s.status === 'ok');
  const empty = n((s) => s.status === 'ok' && (s.fetchedChars ?? 0) < MIN_CHARS);
  const failed = n((s) => s.status !== 'ok');
  const shells = r.sources.filter((s) => s.status !== 'ok' || (s.fetchedChars ?? 0) < MIN_CHARS);
  const why = shells.length ? ` shell=[${shells.map((s) => `${safeHost(s.url)} ${s.status === 'ok' ? s.fetchedChars : 'fail'}`).join('; ')}]` : '';
  return `written: ${dest} (sources=${r.sources.length} ok=${ok} empty=${empty} failed=${failed} relevant=${n((s) => s.relevant)} sufficient=${r.sufficient})${why}`;
}

function safeHost(u) { try { return new URL(u).host.replace(/^www\./, ''); } catch { return ''; } }
function normalizeUrl(u) {
  try {
    const x = new URL(u);
    x.hash = '';
    [...x.searchParams.keys()].filter((k) => /^utm_|^from$/i.test(k)).forEach((k) => x.searchParams.delete(k));
    return x.toString().replace(/\/$/, '');
  } catch { return u; }
}
function decodeEntities(s) {
  return s.replace(/&(#x?[0-9a-fA-F]+|[a-z]+);/g, (m, e) => {
    if (e[0] === '#') {
      const n = e[1] === 'x' || e[1] === 'X' ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10);
      return n > 31 && n < 65536 ? String.fromCodePoint(n) : m;
    }
    return { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' }[e] ?? m;
  });
}

export { parseOutline, researchPage, assertPublicUrl, setHostResolver, BUDGET };
