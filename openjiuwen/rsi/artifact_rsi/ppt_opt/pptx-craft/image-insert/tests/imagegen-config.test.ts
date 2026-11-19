import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { IMAGEGEN_CONFIG, setImageGenSupported, getImageGenSupported } from '../src/image-config.js';

test('IMAGEGEN_CONFIG exposes tunable caps', () => {
  assert.equal(IMAGEGEN_CONFIG.maxPerDeck, 12);
  assert.equal(IMAGEGEN_CONFIG.maxPerPage, 4);
});

test('getImageGenSupported defaults to false without status file', () => {
  const dir = mkdtempSync(join(tmpdir(), 'imagegen-none-'));
  assert.equal(getImageGenSupported(dir), false);
});

test('set/getImageGenSupported round-trips via imagegen_status.json', () => {
  const dir = mkdtempSync(join(tmpdir(), 'imagegen-'));
  setImageGenSupported(true, dir);
  assert.equal(existsSync(join(dir, 'imagegen_status.json')), true);
  const raw = JSON.parse(readFileSync(join(dir, 'imagegen_status.json'), 'utf-8'));
  assert.equal(raw.supported, true);
});
