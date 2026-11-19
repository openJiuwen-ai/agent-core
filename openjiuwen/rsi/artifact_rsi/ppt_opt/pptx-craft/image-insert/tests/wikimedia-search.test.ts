import test from 'node:test';
import assert from 'node:assert/strict';
import { buildQueryProgression, buildSlotQueryPlan, classifyLicense, parseSearchResults, rankCandidates } from '../src/wikimedia-search.js';

test('Wikimedia license filter accepts permissive licenses and rejects restricted/unknown ones', () => {
  assert.equal(classifyLicense('CC0 1.0'), 'no-attribution');
  assert.equal(classifyLicense('Public domain'), 'no-attribution');
  assert.equal(classifyLicense('CC BY 4.0'), 'attribution-required');
  assert.equal(classifyLicense('CC BY-SA 4.0'), 'attribution-required');
  assert.equal(classifyLicense('CC BY-NC 4.0'), null);
  assert.equal(classifyLicense('All rights reserved'), null);
  assert.equal(classifyLicense(''), null);
});

test('Wikimedia result parser keeps usable bitmap metadata and filters unsafe files', () => {
  const results = parseSearchResults({
    query: {
      pages: {
        '1': {
          pageid: 1,
          title: 'File:West Lake.jpg',
          imageinfo: [{
            url: 'https://upload.wikimedia.org/wikipedia/commons/w/w1/West_Lake.jpg',
            thumburl: 'https://upload.wikimedia.org/wikipedia/commons/thumb/w/w1/1600px-West_Lake.jpg',
            descriptionurl: 'https://commons.wikimedia.org/wiki/File:West_Lake.jpg',
            mime: 'image/jpeg', width: 2400, height: 1600, size: 512000,
            extmetadata: {
              LicenseShortName: { value: 'CC BY 4.0' },
              LicenseUrl: { value: 'https://creativecommons.org/licenses/by/4.0/' },
              Artist: { value: '<a href="https://example.test">Example artist</a>' },
              ImageDescription: { value: 'West Lake &amp; pagoda' }
            }
          }]
        },
        '2': {
          title: 'File:diagram.svg',
          imageinfo: [{ url: 'https://upload.wikimedia.org/diagram.svg', mime: 'image/svg+xml', width: 2000, height: 1000, extmetadata: { LicenseShortName: { value: 'CC0' } } }]
        },
        '3': {
          title: 'File:restricted.jpg',
          imageinfo: [{ url: 'https://upload.wikimedia.org/restricted.jpg', mime: 'image/jpeg', width: 2000, height: 1000, extmetadata: { LicenseShortName: { value: 'CC BY-NC 4.0' } } }]
        }
      }
    }
  });

  assert.equal(results.length, 1);
  assert.equal(results[0].title, 'West Lake.jpg');
  assert.equal(results[0].thumbnailUrl, 'https://upload.wikimedia.org/wikipedia/commons/thumb/w/w1/1600px-West_Lake.jpg');
  assert.equal(results[0].licenseTier, 'attribution-required');
  assert.equal(results[0].author, 'Example artist');
  assert.equal(results[0].description, 'West Lake & pagoda');
  assert.equal(results[0].size, 512000);
});

test('Wikimedia query progression preserves the exact query before simplifying', () => {
  assert.deepEqual(buildQueryProgression('West Lake high quality photo'), [
    'West Lake high quality photo',
    'West Lake',
    'West Lake',
    'West Lake'
  ].filter((query, index, all) => all.indexOf(query) === index));
});

test('Wikimedia query plan prioritizes explicit and built-in English entity aliases', () => {
  const plan = buildSlotQueryPlan({
    wikimediaQueries: ['Ancient Egypt'],
    keywords: ['金字塔', '法老', '象形文字'],
    prompt: '古埃及文明视觉资料'
  });

  assert.deepEqual(plan, ['Ancient Egypt', 'Egyptian pyramid', 'Egyptian pharaoh']);
});

test('Wikimedia ranking uses API file size and the attempted English query', () => {
  const candidates = [{
    title: 'Pyramid of Giza.jpg',
    sourcePageUrl: 'https://commons.wikimedia.org/wiki/File:Pyramid_of_Giza.jpg',
    downloadUrl: 'https://upload.wikimedia.org/pyramid.jpg',
    license: 'CC BY 4.0',
    licenseUrl: 'https://creativecommons.org/licenses/by/4.0/',
    licenseTier: 'attribution-required' as const,
    author: 'Example',
    description: 'Egyptian pyramid at Giza',
    width: 2400,
    height: 1600,
    size: 512000,
    mimeType: 'image/jpeg',
    pageId: '42'
  }];
  const ranking = rankCandidates(
    candidates,
    { page: 2, type: 'content', title: '古埃及文明' },
    { keywords: ['金字塔'], usage: 'content' },
    'Egyptian pyramid',
    new Set()
  );

  assert.equal(ranking.afterDimensions, 1);
  assert.equal(ranking.afterRelevance, 1);
  assert.ok(ranking.ranked[0].relevance.score >= 18);
});
