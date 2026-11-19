import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, readFileSync, unlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const aiPlan = join(here, '..', 'src', 'ai-plan.js');

function setup(opts) {
  const dir = mkdtempSync(join(tmpdir(), 'aiplan-'));
  writeFileSync(join(dir, 'imagegen_status.json'), JSON.stringify({ supported: opts.supported }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [
      { page: 1, type: 'cover', needCount: 1, keywords: ['封面'], imageSlots: [{ slotId: 'hero', targetAspectRatio: '16:9', fit: 'cover', subjectPosition: 'center' }] },
      {
        page: 3,
        type: 'content',
        needCount: 3,
        keywords: ['西湖', '雷峰塔'],
        imageMode: 'desired',
        userPrompt: '雷峰塔与西湖的写实照片',
        imageStyle: '低饱和写实摄影',
        colorTone: 'blue-green',
        avoid: ['卡通'],
        requirementSource: 'user',
        imageSlots: [
          { slotId: 'image-1', prompt: '西湖超宽横条', targetAspectRatio: '6:1', fit: 'cover', subjectPosition: 'center' },
          { slotId: 'image-2', prompt: '雷峰塔竖图', targetAspectRatio: '3:4', fit: 'cover', subjectPosition: 'top' },
          { slotId: 'image-3', prompt: '断桥方图', targetAspectRatio: '1:1', fit: 'cover', subjectPosition: 'center' }
        ]
      }
    ]
  }));
  const assignedPath = join(dir, 'x.jpg');
  writeFileSync(assignedPath, 'assigned image');
  // 第3页已分配 1 张 legacy 图片 → 按数组顺序认领第一个槽；第1页缺口 1
  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '3': [{ path: assignedPath, type: 'network' }]
  }));
  return dir;
}

test('ai-plan emits per-page capped plan when ai enabled+capable', () => {
  const dir = setup({ supported: true });
  execFileSync('node', [aiPlan, dir, 'local,ai'], { stdio: 'pipe' });
  const plan = JSON.parse(readFileSync(join(dir, 'ai_plan.json'), 'utf-8'));
  const byPage = Object.fromEntries(plan.map(p => [p.page, p.count]));
  assert.equal(byPage[1], 1);
  assert.equal(byPage[3], 2);
  assert.equal(plan.find(p => p.page === 1).usage, 'cover');
  assert.equal(plan.find(p => p.page === 3).usage, 'content');
  const page3 = plan.find(p => p.page === 3);
  assert.equal(page3.userPrompt, '雷峰塔与西湖的写实照片');
  assert.equal(page3.imageStyle, '低饱和写实摄影');
  assert.equal(page3.colorTone, 'blue-green');
  assert.deepEqual(page3.avoid, ['卡通']);
  assert.equal(page3.requirementSource, 'user');
  assert.deepEqual(page3.slots.map(slot => slot.slotId), ['image-2', 'image-3']);
  assert.equal(page3.slots[0].targetAspectRatio, '3:4');
  assert.equal(page3.slots[0].subjectPosition, 'top');
  assert.equal(plan.find(p => p.page === 1).slots[0].slotId, 'hero');
});

test('ai-plan emits empty plan when capability false', () => {
  const dir = setup({ supported: false });
  execFileSync('node', [aiPlan, dir, 'local,ai'], { stdio: 'pipe' });
  assert.deepEqual(JSON.parse(readFileSync(join(dir, 'ai_plan.json'), 'utf-8')), []);
});

test('ai-plan emits empty plan when ai not in sources', () => {
  const dir = setup({ supported: true });
  execFileSync('node', [aiPlan, dir, 'local,network'], { stdio: 'pipe' });
  assert.deepEqual(JSON.parse(readFileSync(join(dir, 'ai_plan.json'), 'utf-8')), []);
});

test('ai-plan skips forbidden pages even with a nonzero needCount', () => {
  const dir = mkdtempSync(join(tmpdir(), 'aiplan-forbidden-'));
  writeFileSync(join(dir, 'imagegen_status.json'), JSON.stringify({ supported: true }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [
      { page: 5, type: 'content', imageMode: 'forbidden', needCount: 1, keywords: ['topic'], userPrompt: 'no content image' }
    ]
  }));
  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({}));
  execFileSync('node', [aiPlan, dir, 'ai'], { stdio: 'pipe' });
  assert.deepEqual(JSON.parse(readFileSync(join(dir, 'ai_plan.json'), 'utf-8')), []);
});

test('ai-plan ignores stale assignments whose image file no longer exists', () => {
  const dir = setup({ supported: true });
  unlinkSync(join(dir, 'x.jpg'));
  execFileSync('node', [aiPlan, dir, 'local,ai'], { stdio: 'pipe' });
  const page3 = JSON.parse(readFileSync(join(dir, 'ai_plan.json'), 'utf-8')).find(p => p.page === 3);
  assert.equal(page3.count, 3);
  assert.deepEqual(page3.slots.map(slot => slot.slotId), ['image-1', 'image-2', 'image-3']);
});

test('ai-plan does not let an unknown slotId claim a positional slot', () => {
  const dir = setup({ supported: true });
  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '3': [{ path: join(dir, 'x.jpg'), type: 'network', slotId: 'stale-slot' }]
  }));
  execFileSync('node', [aiPlan, dir, 'local,ai'], { stdio: 'pipe' });
  const page3 = JSON.parse(readFileSync(join(dir, 'ai_plan.json'), 'utf-8')).find(p => p.page === 3);
  assert.equal(page3.count, 3);
  assert.deepEqual(page3.slots.map(slot => slot.slotId), ['image-1', 'image-2', 'image-3']);
});
