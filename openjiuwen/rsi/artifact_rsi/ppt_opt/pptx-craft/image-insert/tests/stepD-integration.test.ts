import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, existsSync, readdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const stepD = join(here, '..', 'src', 'stepD-finalize.js');

// 写一个最简合法 JPEG（含 SOF 标记编码 w/h），并把文件填到 ~120 KB，避开 filesize 软告警阈值
function writePng(path, w, h) {
  // 0xFF 0xD8 = SOI
  // 0xFF 0xE0 + JFIF APP0 (可省略维度，简化掉)
  // 0xFF 0xDB DQT (DQT 可省略，简化掉)
  // 0xFF 0xC0 SOF0: 长度(2) + 精度(1) + 高度(2) + 宽度(2) + 通道(1)
  // 0xFF 0xC4 DHT (省略)
  // 0xFF 0xDA SOS + 扫描数据
  // 0xFF 0xD9 EOI
  const sof = Buffer.alloc(11);
  sof[0] = 0xff; sof[1] = 0xc0;
  sof.writeUInt16BE(8, 2);          // length = 8 (不含 marker 自身两字节)
  sof[4] = 8;                       // precision
  sof.writeUInt16BE(h, 5);
  sof.writeUInt16BE(w, 7);
  sof[9] = 3;                       // 颜色分量数
  sof[10] = 0x01;                   // 简单占位

  // 一个最小可解析的 SOS 段：marker + 长度 + 3 字节头 + 1 字节扫描数据
  const sos = Buffer.from([0xff, 0xda, 0x00, 0x03, 0x01, 0x00, 0x02, 0x00]);
  const eoi = Buffer.from([0xff, 0xd9]);
  const pad = Buffer.alloc(120 * 1024);
  writeFileSync(path, Buffer.concat([Buffer.from([0xff, 0xd8]), sof, sos, eoi, pad]));
}

test('stepD validates resolution, writes metadata.validation, cleans unused', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-'));
  const imagesDir = join(dir, 'images');
  mkdirSync(imagesDir, { recursive: true });

  writePng(join(imagesDir, 'page_3_net_1.jpg'), 300, 300);    // 短边低于 content 门槛 → 被剔 + 清理
  writePng(join(imagesDir, 'page_3_net_2.jpg'), 1000, 800);   // 合格、未被选 → 补位命中 → 保留

  // LLM 只选了不合格的 net_1
  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '3': [{ path: join(imagesDir, 'page_3_net_1.jpg'), type: 'network', sourceUrl: 'u1', score: 0.5, matchedKeywords: ['西湖'] }]
  }));
  // net_2 在描述池里但未被选中 → 成为补位候选（描述命中 2 个关键词，分数过地板线）
  writeFileSync(join(dir, 'net_image_info.json'), JSON.stringify({
    images: [
      { path: join(imagesDir, 'page_3_net_1.jpg'), sourceUrl: 'u1', description: '西湖' },
      { path: join(imagesDir, 'page_3_net_2.jpg'), sourceUrl: 'u2', description: '西湖与雷峰塔风光' }
    ]
  }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{ page: 3, type: 'content', needCount: 1, keywords: ['西湖', '雷峰塔'], visualStrategy: '' }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const map = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'));
  assert.ok(map.metadata.validation, 'metadata.validation present');
  assert.equal(map.metadata.validation.dropped.some(d => d.rule === 'resolution'), true);
  assert.equal(map.metadata.validation.fallbackFilled.some(f => f.page === 3), true);
  assert.equal(map['3'].some(i => i.filename === 'page_3_net_2.jpg'), true);
  assert.equal(existsSync(join(imagesDir, 'page_3_net_1.jpg')), false, 'dropped image cleaned up');
  assert.equal(existsSync(join(imagesDir, 'page_3_net_2.jpg')), true, 'filled image kept');
});

test('stepD routes type:ai through network-style branch + counts ai_images_used', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-ai-'));
  const imagesDir = join(dir, 'images');
  mkdirSync(imagesDir, { recursive: true });
  writePng(join(imagesDir, 'page_2_ai_1.jpg'), 1000, 800);

  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '2': [{ path: join(imagesDir, 'page_2_ai_1.jpg'), type: 'ai', description: 'AI 示意图', score: 0.9, matchedKeywords: ['西湖'] }]
  }));
  writeFileSync(join(dir, 'ai_plan.json'), JSON.stringify([{ page: 2, count: 1, slots: [{ slotId: 'portrait' }] }]));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{ page: 2, type: 'content', needCount: 1, keywords: ['西湖'], visualStrategy: '', imageSlots: [{ slotId: 'portrait', targetAspectRatio: '3:4', targetWidth: 1024, targetHeight: 1365, fit: 'cover', subjectPosition: 'top' }] }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const map = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'));
  assert.equal(map['2'][0].type, 'ai');
  assert.equal(map['2'][0].path, '../images/page_2_ai_1.jpg'); // 已重写为相对路径
  assert.equal(map['2'][0].filename, 'page_2_ai_1.jpg');
  assert.equal(map['2'][0].slotId, 'portrait');
  assert.equal(map['2'][0].targetAspectRatio, '3:4');
  assert.equal(map['2'][0].targetWidth, 1024);
  assert.equal(map['2'][0].targetHeight, 1365);
  assert.equal(map['2'][0].fit, 'cover');
  assert.equal(map['2'][0].subjectPosition, 'top');
  assert.equal(map['2'][0].usage, 'content');
  assert.equal(map.metadata.ai_images_used, 1);
  assert.equal(existsSync(join(imagesDir, 'page_2_ai_1.jpg')), true); // 被引用 → 保留
  assert.equal(existsSync(join(dir, 'page_image_info.json')), true);
  assert.equal(existsSync(join(dir, 'ai_plan.json')), true);
  assert.equal(existsSync(join(dir, 'temp_image_map.json')), true);
});

test('stepD drops stale temp assignments instead of emitting missing absolute paths', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-stale-'));
  mkdirSync(join(dir, 'images'), { recursive: true });
  const missingPath = join(dir, 'images', 'missing-ai.jpg');

  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '2': [{ path: missingPath, type: 'ai', slotId: 'hero', score: 0.9 }]
  }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{ page: 2, type: 'content', imageMode: 'desired', needCount: 1, keywords: ['西湖'] }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const map = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'));
  assert.equal(map['2'].length, 0);
  assert.equal(map.metadata.ai_images_used, 0);
  assert.equal(JSON.stringify(map).includes(missingPath), false);
});

test('stepD does not apply positional slot metadata to an unknown slotId', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-unknown-slot-'));
  const imagesDir = join(dir, 'images');
  const imagePath = join(imagesDir, 'page_2_ai_1.jpg');
  mkdirSync(imagesDir, { recursive: true });
  writePng(imagePath, 1000, 800);

  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '2': [{ path: imagePath, type: 'ai', slotId: 'stale-slot', score: 0.9 }]
  }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{
      page: 2,
      type: 'content',
      needCount: 1,
      keywords: ['西湖'],
      imageSlots: [{ slotId: 'portrait', targetAspectRatio: '3:4', fit: 'cover', subjectPosition: 'top' }]
    }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const image = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'))['2'][0];
  assert.equal(image.slotId, 'stale-slot');
  assert.equal(image.targetAspectRatio, undefined);
  assert.equal(image.fit, undefined);
  assert.equal(image.subjectPosition, undefined);
});

test('stepD removes forbidden page images and does not count empty pages as pages_with_images', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-forbidden-'));
  const imagesDir = join(dir, 'images');
  mkdirSync(imagesDir, { recursive: true });
  writePng(join(imagesDir, 'page_5_net_1.jpg'), 1000, 800);

  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '5': [{ path: join(imagesDir, 'page_5_net_1.jpg'), type: 'network', sourceUrl: 'u5', score: 0.9, matchedKeywords: ['流程'] }]
  }));
  writeFileSync(join(dir, 'net_image_info.json'), JSON.stringify({
    images: [{ path: join(imagesDir, 'page_5_net_1.jpg'), sourceUrl: 'u5', description: '流程示意图' }]
  }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{ page: 5, type: 'content', imageMode: 'forbidden', needCount: 0, keywords: ['流程'], userPrompt: '本页不要配图' }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const map = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'));
  assert.equal(Array.isArray(map['5']) ? map['5'].length : 0, 0);
  assert.equal(map.metadata.pages_with_images, 0);
  assert.equal(map.metadata.validation.dropped.some(d => d.page === 5 && d.rule === 'forbidden-page'), true);
  assert.equal(existsSync(join(imagesDir, 'page_5_net_1.jpg')), false);
});

test('stepD writes degraded_requirements for unsatisfied desired pages', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-desired-'));
  mkdirSync(join(dir, 'images'), { recursive: true });

  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({ '3': [] }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{
      page: 3,
      type: 'content',
      imageMode: 'desired',
      needCount: 1,
      keywords: ['产品实物'],
      userPrompt: '产品正面实物图，白底',
      imageStyle: '写实摄影'
    }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const map = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'));
  assert.equal(map.metadata.pages_with_images, 0);
  assert.equal(map.metadata.degraded_requirements.length, 1);
  assert.equal(map.metadata.degraded_requirements[0].page, 3);
  assert.equal(map.metadata.degraded_requirements[0].reason, 'no_available_source');
});

test('stepD backfills a missing network description before rewriting its path', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-network-description-'));
  const imagesDir = join(dir, 'images');
  const imagePath = join(imagesDir, 'page_4_net_1.jpg');
  mkdirSync(imagesDir, { recursive: true });
  writePng(imagePath, 1000, 800);

  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '4': [{ path: imagePath, type: 'network', sourceUrl: 'u4', score: 0.9, matchedKeywords: ['西湖'] }]
  }));
  writeFileSync(join(dir, 'net_image_info.json'), JSON.stringify({
    images: [{ path: imagePath, sourceUrl: 'u4', description: '西湖网络图片描述' }]
  }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{ page: 4, type: 'content', needCount: 1, keywords: ['西湖'], visualStrategy: '' }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const map = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'));
  assert.equal(map['4'][0].path, '../images/page_4_net_1.jpg');
  assert.equal(map['4'][0].description, '西湖网络图片描述');
});

test('stepD preserves Wikimedia provenance and counts the source separately', () => {
  const dir = mkdtempSync(join(tmpdir(), 'stepd-wikimedia-'));
  const imagesDir = join(dir, 'images');
  const imagePath = join(imagesDir, 'page_4_wikimedia_1.jpg');
  mkdirSync(imagesDir, { recursive: true });
  writePng(imagePath, 1600, 1000);

  writeFileSync(join(dir, 'temp_image_map.json'), JSON.stringify({
    '4': [{ path: imagePath, type: 'wikimedia', sourceUrl: 'https://upload.wikimedia.org/west-lake.jpg', score: 0.9, matchedKeywords: ['西湖'] }]
  }));
  writeFileSync(join(dir, 'wikimedia_image_info.json'), JSON.stringify({
    images: [{
      path: imagePath,
      type: 'wikimedia',
      provider: 'wikimedia-commons',
      sourceUrl: 'https://upload.wikimedia.org/west-lake.jpg',
      sourcePageUrl: 'https://commons.wikimedia.org/wiki/File:West_Lake.jpg',
      license: 'CC BY 4.0',
      licenseUrl: 'https://creativecommons.org/licenses/by/4.0/',
      licenseTier: 'attribution-required',
      author: 'Example artist',
      attribution: 'West Lake.jpg - Example artist, CC BY 4.0',
      description: '西湖风光'
    }]
  }));
  writeFileSync(join(dir, 'page_image_info.json'), JSON.stringify({
    pages: [{ page: 4, type: 'content', needCount: 1, keywords: ['西湖'], visualStrategy: '' }]
  }));

  execFileSync('node', [stepD, dir, '8'], { stdio: 'pipe' });

  const map = JSON.parse(readFileSync(join(dir, 'image_map.json'), 'utf-8'));
  assert.equal(map['4'][0].type, 'wikimedia');
  assert.equal(map['4'][0].path, '../images/page_4_wikimedia_1.jpg');
  assert.equal(map['4'][0].sourcePageUrl, 'https://commons.wikimedia.org/wiki/File:West_Lake.jpg');
  assert.equal(map['4'][0].licenseTier, 'attribution-required');
  assert.equal(map['4'][0].author, 'Example artist');
  assert.equal(map.metadata.wikimedia_images_used, 1);
});
