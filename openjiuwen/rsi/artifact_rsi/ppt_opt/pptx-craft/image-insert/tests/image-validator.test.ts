import test from 'node:test';
import assert from 'node:assert/strict';
import { VALIDATION_CONFIG } from '../src/image-config.js';
import {
  physicalId, usageForPage, passesResolution, applyResolutionFloor, sourceRank
} from '../src/image-validator.js';

test('VALIDATION_CONFIG exposes tunable thresholds', () => {
  assert.equal(VALIDATION_CONFIG.resolutionFloors.cover.minWidth, 1280);
  assert.equal(VALIDATION_CONFIG.resolutionFloors.cover.minHeight, 720);
  assert.equal(VALIDATION_CONFIG.resolutionFloors.content.minWidth, 360);
  assert.equal(VALIDATION_CONFIG.resolutionFloors.content.minHeight, 360);
  assert.equal(VALIDATION_CONFIG.fallbackFloor, 30);
  assert.equal(VALIDATION_CONFIG.crossPageDedup, true);
  assert.equal(VALIDATION_CONFIG.softWarnings.fileSize.content, 100 * 1024);
});

test('physicalId prefers originalPath then sourceUrl then path', () => {
  assert.equal(physicalId({ originalPath: 'a', path: 'z' }), 'a');
  assert.equal(physicalId({ sourceUrl: 'u', path: 'z' }), 'u');
  assert.equal(physicalId({ path: 'z' }), 'z');
});

test('usageForPage: cover/chapter/page1 => cover, else content', () => {
  assert.equal(usageForPage({ type: 'cover' }, 4), 'cover');
  assert.equal(usageForPage({ type: 'chapter' }, 4), 'cover');
  assert.equal(usageForPage({ type: 'content' }, 1), 'cover'); // page 1
  assert.equal(usageForPage({ type: 'content' }, 3), 'content');
});

test('sourceRank keeps local ahead of Wikimedia, legacy network, and AI', () => {
  assert.equal(sourceRank({ type: 'local' }), 0);
  assert.equal(sourceRank({ type: 'wikimedia' }), 1);
  assert.equal(sourceRank({ type: 'network' }), 2);
  assert.equal(sourceRank({ type: 'ai' }), 3);
});

test('passesResolution: unknown dims are lenient', () => {
  const floors = { cover: { minWidth: 1920, minHeight: 1080 }, content: { minWidth: 360, minHeight: 360 } };
  assert.equal(passesResolution({}, 'content', floors), true);
  assert.equal(passesResolution({ width: 300, height: 800 }, 'content', floors), false);
  assert.equal(passesResolution({ width: 640, height: 1324 }, 'content', floors), true);
  assert.equal(passesResolution({ width: 800, height: 600 }, 'content', floors), true);
});

test('applyResolutionFloor drops under-floor and records reason', () => {
  const floors = { cover: { minWidth: 1920, minHeight: 1080 }, content: { minWidth: 360, minHeight: 360 } };
  const map = { '3': [
    { path: 'ok.jpg', width: 1000, height: 800 },
    { path: 'small.jpg', filename: 'small.jpg', width: 300, height: 800 }
  ] };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  applyResolutionFloor(map, {}, { resolutionFloors: floors }, report);
  assert.deepEqual(map['3'].map(i => i.path), ['ok.jpg']);
  assert.equal(report.dropped[0].rule, 'resolution');
  assert.equal(report.dropped[0].page, 3);
});

import { dedupKeyword, dedupCrossPage, applyCountCeiling, collectWarnings } from '../src/image-validator.js';

test('dedupKeyword keeps highest-score image per keyword within a page', () => {
  const map = { '2': [
    { path: 'a.jpg', score: 0.9, matchedKeywords: ['西湖'] },
    { path: 'b.jpg', filename: 'b.jpg', score: 0.4, matchedKeywords: ['西湖'] },
    { path: 'c.jpg', score: 0.5, matchedKeywords: ['雷峰塔'] }
  ] };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  dedupKeyword(map, report);
  assert.deepEqual(map['2'].map(i => i.path).sort(), ['a.jpg', 'c.jpg']);
  assert.equal(report.dropped[0].rule, 'dedup-keyword');
});

test('dedupKeyword keeps images with no keywords', () => {
  const map = { '2': [{ path: 'bg.jpg' }, { path: 'bg2.jpg' }] };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  dedupKeyword(map, report);
  assert.equal(map['2'].length, 2);
});

test('dedupCrossPage keeps the highest-score page, lowest page on tie', () => {
  const map = {
    '2': [{ originalPath: 'p.jpg', score: 0.5 }],
    '5': [{ originalPath: 'p.jpg', filename: 'p.jpg', score: 0.9 }]
  };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  dedupCrossPage(map, report);
  assert.equal(map['2'].length, 0);
  assert.equal(map['5'].length, 1);
  assert.equal(report.dropped[0].rule, 'dedup-page');
});

test('applyCountCeiling trims lowest-score extras to needCount', () => {
  const map = { '4': [
    { path: 'a', score: 0.2 }, { path: 'b', score: 0.9 }, { path: 'c', score: 0.5 }
  ] };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  applyCountCeiling(map, { '4': { needCount: 2 } }, report);
  assert.deepEqual(map['4'].map(i => i.path).sort(), ['b', 'c']);
  assert.equal(report.dropped[0].rule, 'count');
});

test('applyCountCeiling skips pages with unknown needCount', () => {
  const map = { '4': [{ path: 'a' }, { path: 'b' }] };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  applyCountCeiling(map, {}, report);
  assert.equal(map['4'].length, 2);
});

test('collectWarnings flags small files without dropping', () => {
  const map = { '3': [{ path: 'a', filename: 'a', width: 1000, height: 800, size: 30 * 1024 }] };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  collectWarnings(map, {}, VALIDATION_CONFIG, report);
  assert.equal(map['3'].length, 1);
  assert.equal(report.warnings[0].rule, 'filesize');
});

import { fillGaps } from '../src/image-validator.js';

const FLOORS = { cover: { minWidth: 1920, minHeight: 1080 }, content: { minWidth: 800, minHeight: 600 } };
const OPTS = { resolutionFloors: FLOORS, fallbackFloor: 30 };

test('fillGaps fills above floor, prefers local, records source', () => {
  const map = { '3': [] };
  const pageInfo = { '3': { type: 'content', needCount: 1, keywords: ['西湖', '雷峰塔'] } };
  const localPool = [
    { originalPath: 'L.jpg', filename: 'L.jpg', type: 'local',
      description: '西湖边的雷峰塔', width: 1000, height: 800, size: 200000 }
  ];
  const networkPool = [];
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  fillGaps(map, pageInfo, localPool, networkPool, OPTS, report);
  assert.equal(map['3'].length, 1);
  assert.equal(map['3'][0].originalPath, 'L.jpg');
  assert.equal(report.fallbackFilled[0].source, 'local');
});

test('fillGaps keeps Wikimedia behind local regardless of score', () => {
  const map = { '3': [] };
  const pageInfo = { '3': { type: 'content', needCount: 1, keywords: ['西湖'] } };
  const localPool = [{ originalPath: 'local.jpg', type: 'local', description: '西湖', width: 800, height: 600 }];
  const wikimediaPool = [{ path: 'commons.jpg', type: 'wikimedia', sourceUrl: 'commons-url', description: '西湖', width: 2400, height: 1800 }];
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  fillGaps(map, pageInfo, localPool, wikimediaPool, { ...OPTS, fallbackFloor: 0 }, report);
  assert.equal(map['3'][0].type, 'local');
});

test('fillGaps leaves gap (underfilled) when best candidate is below floor', () => {
  const map = { '3': [] };
  const pageInfo = { '3': { type: 'content', needCount: 1, keywords: ['西湖', '雷峰塔'] } };
  const localPool = [
    { originalPath: 'X.jpg', filename: 'X.jpg', type: 'local',
      description: '无关随机风景', width: 1000, height: 800, size: 200000 }
  ];
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  fillGaps(map, pageInfo, localPool, [], OPTS, report);
  assert.equal(map['3'].length, 0);
  assert.equal(report.underfilled[0].need, 1);
  assert.equal(report.underfilled[0].got, 0);
});

test('fillGaps skips pages with no keywords (degradation)', () => {
  const map = { '3': [] };
  const report = { dropped: [], fallbackFilled: [], underfilled: [], warnings: [], degradedRequirements: [] };
  fillGaps(map, { '3': { needCount: 2 } }, [{ originalPath: 'L', type: 'local', description: 'x', width: 900, height: 700 }], [], OPTS, report);
  assert.equal(map['3'].length, 0);
  assert.equal(report.underfilled.length, 0);
});

import { validateAndFill } from '../src/image-validator.js';

test('validateAndFill composes rules and returns report', () => {
  const pageImageMap = {
    '1': [{ originalPath: 'cov.jpg', type: 'local', score: 0.9, width: 1920, height: 1080, matchedKeywords: ['封面'] }],
    '3': [{ path: 'small.jpg', filename: 'small.jpg', type: 'network', sourceUrl: 's', score: 0.5, width: 300, height: 480, matchedKeywords: ['西湖'] }]
  };
  const pageInfo = {
    '1': { type: 'cover', needCount: 1, keywords: ['封面'] },
    '3': { type: 'content', needCount: 1, keywords: ['西湖', '雷峰塔'] }
  };
  const localPool = [{ originalPath: 'L.jpg', filename: 'L.jpg', type: 'local', description: '西湖边的雷峰塔', width: 1000, height: 800, size: 200000 }];
  const out = validateAndFill({ pageImageMap, pageInfo, localPool, networkPool: [], options: VALIDATION_CONFIG });
  // 第3页低分图被分辨率剔除，再由本地池补位
  assert.equal(out.report.dropped.some(d => d.rule === 'resolution'), true);
  assert.equal(out.report.fallbackFilled.some(f => f.page === 3), true);
  assert.equal(out.pageImageMap['3'][0].originalPath, 'L.jpg');
  // 不修改入参
  assert.equal(pageImageMap['3'][0].path, 'small.jpg');
});

test('validateAndFill degrades safely without pageInfo', () => {
  const pageImageMap = { '2': [{ path: 'a.jpg', type: 'local', width: 1000, height: 800 }] };
  const out = validateAndFill({ pageImageMap, pageInfo: {}, localPool: [], networkPool: [], options: VALIDATION_CONFIG });
  assert.equal(out.pageImageMap['2'].length, 1);
  assert.deepEqual(out.report.underfilled, []);
});

test('validateAndFill respects crossPageDedup=false', () => {
  const pageImageMap = {
    '2': [{ originalPath: 'p.jpg', type: 'local', score: 0.5, width: 1000, height: 800 }],
    '5': [{ originalPath: 'p.jpg', type: 'local', score: 0.9, width: 1000, height: 800 }]
  };
  const opts = { ...VALIDATION_CONFIG, crossPageDedup: false };
  const out = validateAndFill({ pageImageMap, pageInfo: {}, localPool: [], networkPool: [], options: opts });
  assert.equal(out.pageImageMap['2'].length, 1);
  assert.equal(out.pageImageMap['5'].length, 1);
});

test('validateAndFill clears images from forbidden pages', () => {
  const pageImageMap = {
    '5': [{ path: 'wrong.jpg', type: 'local', score: 0.9, width: 1000, height: 800 }],
    '6': [{ path: 'ok.jpg', type: 'local', score: 0.9, width: 1000, height: 800 }]
  };
  const pageInfo = {
    '5': { imageMode: 'forbidden', needCount: 0, keywords: ['不应配图'], userPrompt: '本页不要配图' },
    '6': { type: 'content', needCount: 1, keywords: ['正常'] }
  };
  const out = validateAndFill({ pageImageMap, pageInfo, localPool: [], networkPool: [], options: VALIDATION_CONFIG });
  assert.deepEqual(out.pageImageMap['5'], []);
  assert.equal(out.pageImageMap['6'].length, 1);
  assert.equal(out.report.dropped.some(d => d.page === 5 && d.rule === 'forbidden-page'), true);
  assert.deepEqual(pageImageMap['5'].map(i => i.path), ['wrong.jpg']);
});

test('validateAndFill does not backfill forbidden pages', () => {
  const pageImageMap = {
    '5': [{ path: 'wrong.jpg', type: 'local', score: 0.9, width: 1000, height: 800 }]
  };
  const pageInfo = {
    '5': { imageMode: 'forbidden', needCount: 1, keywords: ['topic'] }
  };
  const localPool = [{ originalPath: 'fallback.jpg', type: 'local', description: 'topic', width: 1000, height: 800 }];
  const out = validateAndFill({
    pageImageMap,
    pageInfo,
    localPool,
    networkPool: [],
    options: { ...VALIDATION_CONFIG, fallbackFloor: -1 }
  });

  assert.deepEqual(out.pageImageMap['5'], []);
  assert.equal(out.report.fallbackFilled.some(f => f.page === 5), false);
});

test('validateAndFill records degradation for unsatisfied desired requirements', () => {
  const pageImageMap: any = {};
  const pageInfo = {
    '3': {
      type: 'content',
      imageMode: 'desired',
      needCount: 1,
      keywords: ['产品实物'],
      userPrompt: '产品正面实物图，白底',
      imageStyle: '写实摄影',
      colorTone: 'blue-green',
      avoid: ['卡通']
    }
  };
  const out = validateAndFill({ pageImageMap, pageInfo, localPool: [], networkPool: [], options: VALIDATION_CONFIG });
  assert.equal(Array.isArray(out.pageImageMap['3']) ? out.pageImageMap['3'].length : 0, 0);
  assert.equal(out.report.degradedRequirements.length, 1);
  assert.deepEqual(out.report.degradedRequirements[0], {
    page: 3,
    mode: 'desired',
    requested: '产品正面实物图，白底',
    reason: 'no_available_source',
    expected: 1,
    got: 0,
    fallback: 'render_without_content_image'
  });
});
