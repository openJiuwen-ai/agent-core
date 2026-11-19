import test from 'node:test';
import assert from 'node:assert/strict';
import { aiEnabled, planAiGeneration, networkEnabled, filterEnabledSources, DEFAULT_IMAGE_SOURCES, wikimediaRequested } from '../src/source-cascade.js';

test('aiEnabled requires ai in list AND capability', () => {
  assert.equal(aiEnabled(['local', 'ai'], true), true);
  assert.equal(aiEnabled(['local', 'ai'], false), false);
  assert.equal(aiEnabled(['local', 'network'], true), false);
  assert.equal(aiEnabled([], true), false);
  assert.equal(aiEnabled(undefined, true), false);
});

test('network is disabled by default', () => {
  assert.equal(networkEnabled(['local', 'network']), false);
  assert.equal(networkEnabled(['network']), false);
});

test('filterEnabledSources removes legacy network and normalizes the Wikimedia cascade', () => {
  assert.deepEqual(filterEnabledSources(['local', 'network', 'wikimedia', 'ai']), ['local', 'wikimedia', 'ai']);
  assert.deepEqual(filterEnabledSources(['network']), []);
  assert.deepEqual(filterEnabledSources(['local', 'wikimedia', 'ai']), ['local', 'wikimedia', 'ai']);
  assert.deepEqual(filterEnabledSources([]), []);
  assert.deepEqual(filterEnabledSources(undefined), []);
  assert.deepEqual(filterEnabledSources(['ai', 'wikimedia', 'local']), ['local', 'wikimedia', 'ai']);
});

test('wikimedia is requested only when present in the source list', () => {
  assert.equal(wikimediaRequested(['local', 'wikimedia', 'ai']), true);
  assert.equal(wikimediaRequested(['local', 'ai']), false);
});

test('DEFAULT_IMAGE_SOURCES defaults to local only', () => {
  assert.deepEqual(DEFAULT_IMAGE_SOURCES, ['local']);
});

const CFG = { maxPerDeck: 12, maxPerPage: 4 };

test('planAiGeneration caps per page and skips zero/negative gaps', () => {
  const plan = planAiGeneration([
    { page: 1, gap: 1, keywords: ['a'], usage: 'cover' },
    { page: 2, gap: 6, keywords: ['b'], usage: 'content' }, // capped to 4
    { page: 3, gap: 0, keywords: ['c'], usage: 'content' }  // skipped
  ], CFG);
  assert.deepEqual(plan.map(p => [p.page, p.count]), [[1, 1], [2, 4]]);
});

test('planAiGeneration respects deck budget (stops when exhausted)', () => {
  const gaps = [];
  for (let p = 1; p <= 5; p++) gaps.push({ page: p, gap: 4, keywords: ['k'], usage: 'content' });
  const plan = planAiGeneration(gaps, CFG); // 4+4+4 = 12, then stop
  assert.equal(plan.reduce((s, p) => s + p.count, 0), 12);
  assert.equal(plan.length, 3);
});

test('planAiGeneration carries keywords/usage through', () => {
  const plan = planAiGeneration([{ page: 7, gap: 2, keywords: ['西湖'], usage: 'cover' }], CFG);
  assert.deepEqual(plan[0], {
    page: 7,
    count: 2,
    slots: [],
    keywords: ['西湖'],
    usage: 'cover',
    userPrompt: '',
    imageStyle: '',
    colorTone: '',
    avoid: [],
    requirementSource: ''
  });
});


test('planAiGeneration carries only budgeted image slots through', () => {
  const slots = [
    { slotId: 'wide', targetAspectRatio: '6:1', fit: 'cover' },
    { slotId: 'portrait', targetAspectRatio: '3:4', fit: 'cover' },
    { slotId: 'square', targetAspectRatio: '1:1', fit: 'contain' }
  ];
  const plan = planAiGeneration([{ page: 8, gap: 3, slots, keywords: ['k'], usage: 'content' }], { maxPerDeck: 2, maxPerPage: 2 });
  assert.equal(plan[0].count, 2);
  assert.deepEqual(plan[0].slots, slots.slice(0, 2));
});
