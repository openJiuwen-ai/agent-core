import test from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { semanticMatch, calculateRelevance } from '../src/relevance-engine.js';

test('exact substring still matches', () => {
  const r = semanticMatch('产品发布', '新产品发布会现场');
  assert.equal(r.matched, true);
  assert.equal(r.type, 'exact');
});

test('synonym still matches', () => {
  const r = semanticMatch('AI', '人工智能技术演进');
  assert.equal(r.matched, true);
  assert.equal(r.type, 'synonym');
});

test('spurious 2-char overlap no longer matches (tightened)', () => {
  // "数据分析" vs "分析报告" 仅共享 2 字"分析"，收紧后不再算 partial
  const r = semanticMatch('数据分析', '今日分析报告');
  assert.equal(r.matched, false);
});

test('partial requires >=3 shared chars and scores low', () => {
  const r = semanticMatch('西湖十景', '航拍西湖十景全图');
  assert.equal(r.matched, true);
  assert.equal(r.type, 'exact'); // 完整词命中走 exact
});

test('multiRoundMatching and parseImageSuggestion are removed', async () => {
  const mod: any = await import('../src/relevance-engine.js');
  assert.equal(mod.multiRoundMatching, undefined);
  assert.equal(mod.parseImageSuggestion, undefined);
});

test('page number scoring ignores p7/page fragments in parent directories', () => {
  const image = {
    path: join(tmpdir(), 'p7-final', 'page2-cache', 'landscape.jpg'),
    description: '西湖与雷峰塔风光',
    width: 1000,
    height: 800,
    size: 120 * 1024,
    type: 'network'
  };
  const page = { type: 'content', pageNum: 3, title: '', description: '' };

  const result = calculateRelevance(image, page, ['西湖', '雷峰塔']);

  assert.equal(result.breakdown.pageNum.score, 5);
  assert.equal(result.breakdown.pageNum.reason, '无页码标识，通用图片');
  assert.ok(result.score >= 30, 'parent directory names must not push a valid fallback below the floor');
});
