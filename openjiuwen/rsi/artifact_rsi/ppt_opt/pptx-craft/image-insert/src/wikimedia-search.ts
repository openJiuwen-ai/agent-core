/** Wikimedia Commons image source. No API key is required. */

import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { execFile } from 'node:child_process';
import { extname, join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { calculateRelevance } from './relevance-engine.js';
import { getLocalImageInfo } from './local-image.js';
import { DEFAULT_IMAGE_SOURCES } from './source-cascade.js';
import { fetchWithTimeout } from './utils.js';
import type { ImageEntry, PageImageMap } from './types.js';

export const WIKIMEDIA_API_URL = 'https://commons.wikimedia.org/w/api.php';
const SEARCH_TIMEOUT = 8000;
const DOWNLOAD_TIMEOUT = 15000;
const PROBE_TIMEOUT = 2000;
const MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024;
const MIN_DOWNLOAD_BYTES = 5 * 1024;
const MAX_QUERY_VARIANTS_PER_SLOT = 3;
const MAX_SEARCH_REQUESTS_PER_DECK = 18;
const MAX_DOWNLOAD_ATTEMPTS_PER_QUERY = 2;
const MAX_DOWNLOAD_ATTEMPTS_PER_DECK = 18;
const SEARCH_CONCURRENCY = 2;
const WIKIMEDIA_RELEVANCE_FLOOR = 18;
const ACCEPTED_EXTENSIONS = new Set(['.jpg', '.jpeg', '.png', '.webp']);
const NOISE_WORDS = new Set([
  'photo', 'photograph', 'photography', 'image', 'picture', 'background',
  'high', 'quality', 'resolution', 'professional', 'modern', 'natural'
]);
const execFileAsync = promisify(execFile);
const WIKIMEDIA_USER_AGENT = 'pptx-craft/2.0 (Wikimedia Commons image source)';

// Commons metadata is predominantly English. This deliberately small fallback
// covers common historical entities; Step 0 can provide precise aliases through
// imageSlots[].wikimediaQueries for every other subject.
const COMMONS_QUERY_ALIASES: Array<[string, string]> = [
  ['古埃及文明', 'Ancient Egypt'],
  ['古埃及', 'Ancient Egypt'],
  ['金字塔', 'Egyptian pyramid'],
  ['法老', 'Egyptian pharaoh'],
  ['象形文字', 'Egyptian hieroglyphs']
];

type TransportName = 'node' | 'system';
interface HttpResponse {
  status: number;
  body: Buffer;
  contentType: string;
}

let activeTransport: TransportName = 'node';

export interface WikimediaCandidate {
  title: string;
  sourcePageUrl: string;
  downloadUrl: string;
  thumbnailUrl?: string;
  license: string;
  licenseUrl: string;
  licenseTier: 'no-attribution' | 'attribution-required';
  author: string;
  description: string;
  width: number;
  height: number;
  size: number;
  mimeType: string;
  pageId: string;
}

function stripHtml(value: unknown): string {
  return String(value || '')
    .replace(/<[^>]*>/g, ' ')
    .replace(/&nbsp;/gi, ' ')
    .replace(/&amp;/gi, '&')
    .replace(/\s+/g, ' ')
    .trim();
}

function metadataValue(metadata: Record<string, any>, key: string): string {
  const value = metadata?.[key];
  return stripHtml(value && typeof value === 'object' ? value.value : value);
}

export function classifyLicense(license: string, licenseUrl = ''): WikimediaCandidate['licenseTier'] | null {
  const text = `${license} ${licenseUrl}`.toLowerCase();
  if (!text.trim()) return null;
  if (/by[- ]?nc|non[- ]commercial|by[- ]?nd|no derivatives|all rights reserved/.test(text)) return null;
  if (/cc0|public domain|publicdomain|pdm|creativecommons\.org\/publicdomain\//.test(text)) {
    return 'no-attribution';
  }
  if (/cc[- ]?by(?:[- ]?sa)?|creativecommons\.org\/licenses\/by(?:-sa)?\//.test(text)) {
    return 'attribution-required';
  }
  return null;
}

function acceptedExtension(title: string, mimeType: string): boolean {
  const extension = extname(title.split('?')[0]).toLowerCase();
  return ACCEPTED_EXTENSIONS.has(extension) || ['image/jpeg', 'image/png', 'image/webp'].includes(mimeType.toLowerCase());
}

export function parseSearchResults(payload: any): WikimediaCandidate[] {
  const pages = Object.values(payload?.query?.pages || {}) as any[];
  const candidates: WikimediaCandidate[] = [];
  for (const page of pages) {
    const info = page?.imageinfo?.[0];
    if (!info) continue;
    const title = String(page.title || '');
    const mimeType = String(info.mime || '').toLowerCase();
    if (!acceptedExtension(title, mimeType)) continue;

    const extmetadata = info.extmetadata || {};
    const license = metadataValue(extmetadata, 'LicenseShortName') || metadataValue(extmetadata, 'License');
    const licenseUrl = metadataValue(extmetadata, 'LicenseUrl');
    const licenseTier = classifyLicense(license, licenseUrl);
    const downloadUrl = String(info.url || '').trim();
    if (!licenseTier || !downloadUrl) continue;

    const width = Number(info.width) || 0;
    const height = Number(info.height) || 0;
    if (width <= 0 || height <= 0) continue;

    const cleanTitle = title.replace(/^File:/i, '').trim();
    const description = metadataValue(extmetadata, 'ImageDescription') || cleanTitle;
    candidates.push({
      title: cleanTitle,
      sourcePageUrl: String(info.descriptionurl || '').trim(),
      downloadUrl,
      thumbnailUrl: String(info.thumburl || '').trim() || undefined,
      license,
      licenseUrl,
      licenseTier,
      author: metadataValue(extmetadata, 'Artist'),
      description,
      width,
      height,
      size: Number(info.size) || 0,
      mimeType: mimeType || 'image/jpeg',
      pageId: String(page.pageid || '')
    });
  }
  return candidates;
}

export function buildQueryProgression(query: string): string[] {
  const raw = String(query || '').replace(/#[0-9a-f]{3,8}/gi, '').trim();
  if (!raw) return [];
  const words = raw.split(/\s+/).filter(Boolean);
  const useful = words.filter(word => !NOISE_WORDS.has(word.toLowerCase()));
  const base = useful.length > 0 ? useful : words;
  const queries = [raw, base.join(' '), base.slice(0, 3).join(' '), base.slice(0, 2).join(' ')];
  return [...new Set(queries.map(item => item.trim()).filter(Boolean))];
}

function normalizedQuery(value: unknown): string {
  return String(value || '').replace(/\s+/g, ' ').trim();
}

function aliasQueries(values: unknown[]): string[] {
  const queries: string[] = [];
  for (const value of values) {
    const text = normalizedQuery(value);
    if (!text) continue;
    for (const [source, alias] of COMMONS_QUERY_ALIASES) {
      if (text.includes(source)) queries.push(alias);
    }
  }
  return queries;
}

/**
 * Build a bounded Commons query plan. Explicit aliases take precedence because
 * Commons indexes English file metadata more reliably than Chinese text.
 */
export function buildSlotQueryPlan(slot: any): string[] {
  const keywords = Array.isArray(slot?.keywords) ? slot.keywords : [];
  const explicitAliases = Array.isArray(slot?.wikimediaQueries) ? slot.wikimediaQueries : [];
  const rawQuery = [...keywords, slot?.prompt].filter(Boolean).join(' ');
  const queries = [
    ...explicitAliases,
    ...aliasQueries([...keywords, slot?.prompt]),
    ...buildQueryProgression(rawQuery)
  ].map(normalizedQuery).filter(Boolean);
  return [...new Set(queries)].slice(0, MAX_QUERY_VARIANTS_PER_SLOT);
}

function queryKeywords(query: string): string[] {
  return normalizedQuery(query)
    .split(/[\s,;|/]+/)
    .map(word => word.trim())
    .filter(word => word.length >= 2);
}

async function nodeRequest(url: string, headers: Record<string, string>, timeout: number): Promise<HttpResponse> {
  const response = await fetchWithTimeout(url, { headers }, timeout);
  return {
    status: response.status,
    body: Buffer.from(await response.arrayBuffer()),
    contentType: String(response.headers.get('content-type') || '').toLowerCase()
  };
}

async function systemRequest(url: string, headers: Record<string, string>, timeout: number): Promise<HttpResponse> {
  const tempDir = mkdtempSync(join(tmpdir(), 'pptx-craft-wikimedia-'));
  const outputPath = join(tempDir, 'response.bin');
  const accept = headers.Accept || '*/*';
  const env = {
    ...process.env,
    PPTX_CRAFT_WIKIMEDIA_URL: url,
    PPTX_CRAFT_WIKIMEDIA_OUT: outputPath,
    PPTX_CRAFT_WIKIMEDIA_ACCEPT: accept,
    PPTX_CRAFT_WIKIMEDIA_TIMEOUT: String(Math.max(1, Math.ceil(timeout / 1000)))
  };

  try {
    if (process.platform === 'win32') {
      const script = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';$headers=@{'User-Agent'='pptx-craft/2.0 (Wikimedia Commons image source)';'Accept'=$env:PPTX_CRAFT_WIKIMEDIA_ACCEPT};Invoke-WebRequest -UseBasicParsing -Uri $env:PPTX_CRAFT_WIKIMEDIA_URL -Headers $headers -OutFile $env:PPTX_CRAFT_WIKIMEDIA_OUT -TimeoutSec ([int]$env:PPTX_CRAFT_WIKIMEDIA_TIMEOUT)";
      await execFileAsync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script], {
        env,
        windowsHide: true,
        timeout: timeout + 500
      });
    } else {
      await execFileAsync('curl', [
        '--location', '--fail', '--silent', '--show-error',
        '--max-time', String(Math.max(1, Math.ceil(timeout / 1000))),
        '--connect-timeout', String(Math.max(1, Math.ceil(timeout / 1000))),
        '--user-agent', WIKIMEDIA_USER_AGENT,
        '--header', `Accept: ${accept}`,
        '--output', outputPath,
        url
      ], { windowsHide: true, timeout: timeout + 500 });
    }
    return { status: 200, body: readFileSync(outputPath), contentType: '' };
  } catch (error: any) {
    if (error?.killed || error?.signal === 'SIGTERM' || /timed out|timeout/i.test(error?.message || '')) {
      throw new Error('System request timeout');
    }
    const detail = String(error?.stderr || error?.message || 'unknown error').trim();
    throw new Error(`System request failed: ${detail}`);
  } finally {
    rmSync(tempDir, { recursive: true, force: true });
  }
}

async function requestWithTransport(
  transport: TransportName,
  url: string,
  headers: Record<string, string>,
  timeout: number
): Promise<HttpResponse> {
  return transport === 'system'
    ? systemRequest(url, headers, timeout)
    : nodeRequest(url, headers, timeout);
}

interface CommonsSearchResult {
  rawCount: number;
  candidates: WikimediaCandidate[];
}

async function searchCommonsDetailed(query: string, timeout = SEARCH_TIMEOUT): Promise<CommonsSearchResult> {
  const params = new URLSearchParams({
    action: 'query',
    format: 'json',
    generator: 'search',
    gsrnamespace: '6',
    gsrsearch: `${query} filetype:bitmap`,
    gsrlimit: '12',
    prop: 'imageinfo',
    iiprop: 'url|size|extmetadata|mime',
    iiurlwidth: '1600',
    iiextmetadatafilter: 'LicenseShortName|License|LicenseUrl|Artist|ImageDescription'
  });
  const response = await requestWithTransport(activeTransport, `${WIKIMEDIA_API_URL}?${params}`, {
    'User-Agent': WIKIMEDIA_USER_AGENT,
    Accept: 'application/json'
  }, timeout);
  if (response.status < 200 || response.status >= 300) throw new Error(`Wikimedia API HTTP ${response.status}`);
  const payload = JSON.parse(response.body.toString('utf8'));
  return {
    rawCount: Object.keys(payload?.query?.pages || {}).length,
    candidates: parseSearchResults(payload)
  };
}

export async function searchCommons(query: string, timeout = SEARCH_TIMEOUT): Promise<WikimediaCandidate[]> {
  return (await searchCommonsDetailed(query, timeout)).candidates;
}

async function probeCommons(): Promise<{ enabled: boolean; reason: string; transport?: TransportName }> {
  const params = new URLSearchParams({ action: 'query', format: 'json', meta: 'siteinfo', siprop: 'general' });
  const probeUrl = `${WIKIMEDIA_API_URL}?${params}`;
  const headers = { 'User-Agent': WIKIMEDIA_USER_AGENT, Accept: 'application/json' };
  const failures: string[] = [];

  // One short attempt per transport. Do not retry a failed transport or probe again per image.
  for (const transport of ['node', 'system'] as TransportName[]) {
    try {
      const response = await requestWithTransport(transport, probeUrl, headers, PROBE_TIMEOUT);
      if (response.status < 200 || response.status >= 300) {
        failures.push(`${transport}: HTTP ${response.status}`);
        continue;
      }
      const body: any = JSON.parse(response.body.toString('utf8'));
      if (body?.query?.general) {
        activeTransport = transport;
        return { enabled: true, reason: `API probe succeeded (${transport})`, transport };
      }
      failures.push(`${transport}: invalid API response`);
    } catch (error: any) {
      failures.push(`${transport}: ${error?.message || 'probe failed'}`);
    }
  }

  activeTransport = 'node';
  return { enabled: false, reason: failures.join('; ') || 'API probe failed' };
}

function assignedImageExists(image: ImageEntry, outputDir: string): boolean {
  const rawPath = image?.path || image?.originalPath;
  if (typeof rawPath !== 'string' || !rawPath.trim()) return false;
  const imagePath = rawPath.replace(/["']/g, '');
  const candidates = /^[A-Za-z]:[\\/]/.test(imagePath) || imagePath.startsWith('/')
    ? [imagePath]
    : [resolve(outputDir, imagePath), resolve(outputDir, 'pages', imagePath)];
  return candidates.some(candidate => existsSync(candidate));
}

function normalizeSlots(page: any): any[] {
  const requested = page?.imageMode === 'forbidden' ? 0 : Math.max(0, Number(page?.needCount) || 0);
  const rawSlots = Array.isArray(page?.imageSlots) ? page.imageSlots : [];
  return Array.from({ length: requested }, (_, index) => {
    const raw = rawSlots[index] || {};
    return {
      slotId: raw.slotId || `image-${index + 1}`,
      prompt: raw.prompt || page.userPrompt || page.content || '',
      keywords: Array.isArray(raw.keywords) && raw.keywords.length > 0 ? raw.keywords : (page.keywords || []),
      wikimediaQueries: Array.isArray(raw.wikimediaQueries) && raw.wikimediaQueries.length > 0
        ? raw.wikimediaQueries
        : (Array.isArray(page.wikimediaQueries) ? page.wikimediaQueries : []),
      usage: raw.usage || (page.type === 'cover' || page.type === 'chapter' || page.page === 1 ? 'cover' : 'content'),
      targetAspectRatio: raw.targetAspectRatio || raw.aspectRatio,
      targetWidth: raw.targetWidth,
      targetHeight: raw.targetHeight,
      fit: raw.fit,
      subjectPosition: raw.subjectPosition
    };
  });
}

function remainingSlots(page: any, assigned: ImageEntry[]): any[] {
  const slots = normalizeSlots(page);
  const known = new Set(slots.map(slot => slot.slotId));
  const claimed = new Set(assigned.map(image => image.slotId).filter(slotId => known.has(slotId)));
  let remaining = slots.filter(slot => !claimed.has(slot.slotId));
  const legacyCount = assigned.filter(image => !image.slotId).length;
  if (legacyCount > 0) remaining = remaining.slice(Math.min(legacyCount, remaining.length));
  return remaining;
}

interface RankedCandidate {
  candidate: WikimediaCandidate;
  relevance: ReturnType<typeof calculateRelevance>;
}

interface RankSummary {
  ranked: RankedCandidate[];
  afterDimensions: number;
  afterRelevance: number;
}

export function rankCandidates(
  candidates: WikimediaCandidate[],
  page: any,
  slot: any,
  query: string,
  used: ReadonlySet<string>
): RankSummary {
  const usage = slot.usage === 'cover' ? 'cover' : 'content';
  const minWidth = usage === 'cover' ? 1280 : 800;
  const minHeight = usage === 'cover' ? 720 : 600;
  const rankingKeywords = [...new Set([
    ...(slot.keywords || page.keywords || []),
    ...queryKeywords(query)
  ].filter(Boolean))];
  const afterDimensions = candidates.filter(candidate =>
    !used.has(candidate.downloadUrl) && candidate.width >= minWidth && candidate.height >= minHeight
  );
  const scored = afterDimensions.map(candidate => ({
    candidate,
    relevance: calculateRelevance({
      description: `${candidate.title} ${candidate.description}`,
      width: candidate.width,
      height: candidate.height,
      size: candidate.size
    }, { ...page, pageNum: page.page }, rankingKeywords)
  }));
  const ranked = scored
    .filter(item => item.relevance.score >= WIKIMEDIA_RELEVANCE_FLOOR)
    .sort((a, b) => (b.relevance.score - a.relevance.score) || ((b.candidate.width * b.candidate.height) - (a.candidate.width * a.candidate.height)));
  return { ranked, afterDimensions: afterDimensions.length, afterRelevance: ranked.length };
}

async function runWithConcurrency<T, R>(items: T[], limit: number, worker: (item: T) => Promise<R>): Promise<R[]> {
  const results = new Array<R>(items.length);
  let nextIndex = 0;
  const workerCount = Math.min(Math.max(1, limit), items.length);
  await Promise.all(Array.from({ length: workerCount }, async () => {
    while (true) {
      const index = nextIndex++;
      if (index >= items.length) return;
      results[index] = await worker(items[index]);
    }
  }));
  return results;
}

async function downloadCandidate(candidate: WikimediaCandidate, outputPath: string): Promise<any | null> {
  try {
    const downloadUrl = candidate.thumbnailUrl || candidate.downloadUrl;
    const url = new URL(downloadUrl);
    if (url.protocol !== 'https:' || !url.hostname.endsWith('wikimedia.org')) return null;
    const response = await requestWithTransport(activeTransport, downloadUrl, {
      'User-Agent': WIKIMEDIA_USER_AGENT,
      Accept: 'image/*'
    }, DOWNLOAD_TIMEOUT);
    if (response.status < 200 || response.status >= 300) return null;
    const contentType = response.contentType;
    if (contentType && !contentType.startsWith('image/')) return null;
    const buffer = response.body;
    if (buffer.length < MIN_DOWNLOAD_BYTES || buffer.length > MAX_DOWNLOAD_BYTES) return null;
    writeFileSync(outputPath, buffer);
    const info = getLocalImageInfo(outputPath);
    if (!info) {
      unlinkSync(outputPath);
      return null;
    }
    return info;
  } catch {
    try { if (existsSync(outputPath)) unlinkSync(outputPath); } catch {}
    return null;
  }
}

function attributionFor(candidate: WikimediaCandidate): string {
  const author = candidate.author || 'Unknown author';
  const license = candidate.license || 'Wikimedia Commons license';
  return `${candidate.title} — ${author}, ${license}`;
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length < 1) {
    console.error('Usage: node wikimedia-search.js <output_dir> [sources_csv]');
    process.exit(1);
  }

  const outputDir = args[0].replace(/["']/g, '');
  const sources = args[1] === undefined
    ? [...DEFAULT_IMAGE_SOURCES]
    : args[1].split(',').map(item => item.trim()).filter(Boolean);
  const statusPath = join(outputDir, 'image_source_status.json');
  const localInfoPath = join(outputDir, 'local_image_info.json');
  const imagegenStatusPath = join(outputDir, 'imagegen_status.json');
  let localImageCount = 0;
  try {
    const localData = existsSync(localInfoPath) ? JSON.parse(readFileSync(localInfoPath, 'utf8')) : {};
    localImageCount = Array.isArray(localData.images) ? localData.images.length : 0;
  } catch {}
  let aiSupported = false;
  try {
    const imagegenData = existsSync(imagegenStatusPath) ? JSON.parse(readFileSync(imagegenStatusPath, 'utf8')) : {};
    aiSupported = imagegenData.supported === true;
  } catch {}
  const status: any = {
    local: {
      requested: sources.includes('local'),
      enabled: sources.includes('local') && localImageCount > 0,
      reason: sources.includes('local') ? `${localImageCount} candidate(s)` : 'not requested'
    },
    wikimedia: { requested: sources.includes('wikimedia'), enabled: false, reason: 'not requested' },
    ai: {
      requested: sources.includes('ai'),
      enabled: sources.includes('ai') && aiSupported,
      reason: sources.includes('ai') ? (aiSupported ? 'image generation supported' : 'image generation unsupported') : 'not requested'
    }
  };
  if (!sources.includes('wikimedia')) {
    writeFileSync(statusPath, JSON.stringify(status, null, 2));
    return;
  }

  const probe = await probeCommons();
  status.wikimedia = {
    requested: true,
    enabled: probe.enabled,
    reason: probe.reason,
    ...(probe.transport ? { transport: probe.transport } : {}),
    checkedAt: new Date().toISOString()
  };
  writeFileSync(statusPath, JSON.stringify(status, null, 2));
  if (!probe.enabled) return;

  const imagesDir = join(outputDir, 'images');
  mkdirSync(imagesDir, { recursive: true });
  const pageInfoPath = join(outputDir, 'page_image_info.json');
  const tempMapPath = join(outputDir, 'temp_image_map.json');
  const infoPath = join(outputDir, 'wikimedia_image_info.json');
  if (!existsSync(pageInfoPath)) return;

  const pages = JSON.parse(readFileSync(pageInfoPath, 'utf8')).pages || [];
  const tempRaw = existsSync(tempMapPath) ? JSON.parse(readFileSync(tempMapPath, 'utf8')) : {};
  const pageImageMap: PageImageMap = tempRaw.pageImageMap || tempRaw;
  const infoRaw = existsSync(infoPath) ? JSON.parse(readFileSync(infoPath, 'utf8')) : { images: [] };
  const wikimediaInfo: any[] = Array.isArray(infoRaw.images) ? infoRaw.images : [];
  const used = new Set<string>();
  for (const images of Object.values(pageImageMap)) {
    if (!Array.isArray(images)) continue;
    for (const image of images as ImageEntry[]) {
      if (image.sourceUrl) used.add(image.sourceUrl);
      if (image.path) used.add(image.path);
    }
  }

  const searchDiagnostics: any[] = [];
  const searchCache = new Map<string, Promise<CommonsSearchResult>>();
  let searchRequests = 0;
  let searchCacheHits = 0;
  let downloadAttempts = 0;
  let downloadedCount = 0;
  let fileSequence = 0;

  const getCachedSearch = (query: string): Promise<CommonsSearchResult> | null => {
    const cacheKey = normalizedQuery(query).toLowerCase();
    const cached = searchCache.get(cacheKey);
    if (cached) {
      searchCacheHits++;
      return cached;
    }
    if (searchRequests >= MAX_SEARCH_REQUESTS_PER_DECK) return null;
    searchRequests++;
    const request = searchCommonsDetailed(query);
    searchCache.set(cacheKey, request);
    return request;
  };

  const allocateOutputPath = (pageKey: string, candidate: WikimediaCandidate): { filename: string; outputPath: string } => {
    const extension = extname(new URL(candidate.downloadUrl).pathname).toLowerCase() || '.jpg';
    const safeExtension = ACCEPTED_EXTENSIONS.has(extension) ? extension : '.jpg';
    while (true) {
      fileSequence++;
      const filename = `page_${pageKey}_wikimedia_${fileSequence}${safeExtension}`;
      const outputPath = join(imagesDir, filename);
      if (!existsSync(outputPath)) return { filename, outputPath };
    }
  };

  const slotTasks: any[] = [];
  for (const page of pages) {
    if (page?.imageMode === 'forbidden' || !(Number(page?.needCount) > 0)) continue;
    const key = String(page.page);
    const assigned = (Array.isArray(pageImageMap[key]) ? pageImageMap[key] : []).filter(image => assignedImageExists(image, outputDir));
    const slots = remainingSlots(page, assigned);
    for (const slot of slots) {
      const variants = buildSlotQueryPlan(slot);
      if (variants.length > 0) slotTasks.push({ page, key, slot, variants, variantIndex: 0 });
    }
  }

  const attemptVariant = async (task: any): Promise<'selected' | 'retry' | 'budget'> => {
    const query = task.variants[task.variantIndex];
    const diagnostic: any = {
      page: task.page.page,
      slotId: task.slot.slotId,
      variant: task.variantIndex + 1,
      query,
      result: 'pending'
    };
    searchDiagnostics.push(diagnostic);
    const search = getCachedSearch(query);
    if (!search) {
      diagnostic.result = 'search_budget_exhausted';
      return 'budget';
    }

    let searchResult: CommonsSearchResult;
    try {
      searchResult = await search;
    } catch (error: any) {
      diagnostic.result = 'search_error';
      diagnostic.error = String(error?.message || error);
      return 'retry';
    }

    diagnostic.rawCandidates = searchResult.rawCount;
    diagnostic.parsedCandidates = searchResult.candidates.length;
    const rankSummary = rankCandidates(searchResult.candidates, task.page, task.slot, query, used);
    diagnostic.afterDimensions = rankSummary.afterDimensions;
    diagnostic.afterRelevance = rankSummary.afterRelevance;
    if (rankSummary.ranked.length === 0) {
      diagnostic.result = 'no_eligible_candidate';
      return 'retry';
    }

    const usage = task.slot.usage === 'cover' ? 'cover' : 'content';
    diagnostic.downloadCandidates = Math.min(rankSummary.ranked.length, MAX_DOWNLOAD_ATTEMPTS_PER_QUERY);
    for (const item of rankSummary.ranked.slice(0, MAX_DOWNLOAD_ATTEMPTS_PER_QUERY)) {
      if (downloadAttempts >= MAX_DOWNLOAD_ATTEMPTS_PER_DECK) {
        diagnostic.result = 'download_budget_exhausted';
        return 'budget';
      }
      const candidate = item.candidate;
      if (used.has(candidate.downloadUrl)) continue;
      used.add(candidate.downloadUrl); // Reserve before await so concurrent slots cannot pick the same asset.
      downloadAttempts++;
      const { filename, outputPath } = allocateOutputPath(task.key, candidate);
      const imageInfo = await downloadCandidate(candidate, outputPath);
      if (!imageInfo) {
        used.delete(candidate.downloadUrl);
        diagnostic.downloadFailed = (diagnostic.downloadFailed || 0) + 1;
        continue;
      }

      const entry: ImageEntry = {
        path: outputPath,
        type: 'wikimedia',
        provider: 'wikimedia-commons',
        sourceUrl: candidate.downloadUrl,
        sourcePageUrl: candidate.sourcePageUrl,
        license: candidate.license,
        licenseUrl: candidate.licenseUrl,
        licenseTier: candidate.licenseTier,
        author: candidate.author,
        attribution: attributionFor(candidate),
        retrievedAt: new Date().toISOString(),
        description: candidate.description,
        entities: task.slot.keywords || [],
        width: imageInfo.width,
        height: imageInfo.height,
        size: imageInfo.size,
        mimeType: imageInfo.mimeType,
        score: item.relevance.score / 100,
        matchedKeywords: item.relevance.matchedKeywords || [],
        slotId: task.slot.slotId,
        targetAspectRatio: task.slot.targetAspectRatio,
        targetWidth: task.slot.targetWidth,
        targetHeight: task.slot.targetHeight,
        fit: task.slot.fit,
        subjectPosition: task.slot.subjectPosition,
        usage
      };
      if (!pageImageMap[task.key]) pageImageMap[task.key] = [];
      pageImageMap[task.key].push(entry);
      wikimediaInfo.push({ ...entry, pageNum: task.page.page });
      used.add(outputPath);
      downloadedCount++;
      diagnostic.result = 'selected';
      diagnostic.score = item.relevance.score;
      return 'selected';
    }

    diagnostic.result = 'download_failed';
    return 'retry';
  };

  // Search each slot's preferred variant first. Fallback variants are queued only
  // after a complete ranking/download attempt failed, so one slot cannot block the deck.
  let pendingTasks = slotTasks;
  let budgetExhausted = false;
  while (pendingTasks.length > 0) {
    const outcomes = await runWithConcurrency(pendingTasks, SEARCH_CONCURRENCY, attemptVariant);
    const nextTasks: any[] = [];
    for (let index = 0; index < pendingTasks.length; index++) {
      const task = pendingTasks[index];
      const outcome = outcomes[index];
      if (outcome === 'budget') {
        budgetExhausted = true;
        continue;
      }
      if (outcome === 'retry' && task.variantIndex + 1 < task.variants.length) {
        task.variantIndex++;
        nextTasks.push(task);
      }
    }
    pendingTasks = nextTasks;
  }

  const outputMap = tempRaw.pageImageMap ? { ...tempRaw, pageImageMap } : pageImageMap;
  writeFileSync(tempMapPath, JSON.stringify(outputMap, null, 2));
  writeFileSync(infoPath, JSON.stringify({ images: wikimediaInfo, total: wikimediaInfo.length, processedAt: new Date().toISOString() }, null, 2));
  status.wikimedia = {
    ...status.wikimedia,
    downloaded: downloadedCount,
    slotsPlanned: slotTasks.length,
    searchRequests,
    searchCacheHits,
    uniqueQueries: searchCache.size,
    downloadAttempts,
    budgets: {
      maxSearchRequests: MAX_SEARCH_REQUESTS_PER_DECK,
      maxDownloadAttempts: MAX_DOWNLOAD_ATTEMPTS_PER_DECK,
      searchConcurrency: SEARCH_CONCURRENCY
    },
    budgetExhausted,
    searchDiagnostics
  };
  writeFileSync(statusPath, JSON.stringify(status, null, 2));
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => {
    console.error(`[wikimedia] Error: ${error.message}`);
    process.exit(1);
  });
}
