/**
 * Step 3b: 下载图片脚本
 *
 * 功能：
 * 1. 读取 search_results.json（Step 3a 输出的搜索结果）
 * 2. 并行下载图片到 images/ 目录
 * 3. 数量达标立即停止
 *
 * 用法：node step3b-download.js <output_dir>
 */
import { readFileSync, writeFileSync, existsSync, mkdirSync, unlinkSync } from 'fs';
import { dirname, basename, extname, join } from 'path';
import { fileURLToPath } from 'url';
import { ConcurrencyLimiter } from './utils.js';
const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const DOWNLOAD_TIMEOUT = 15000;
const MAX_CONCURRENT = 3;
function log(msg) {
    console.log(`[Step3b] ${msg}`);
}
async function main() {
    const args = process.argv.slice(2);
    if (args.length < 1) {
        console.error('用法: node step3b-download.js <output_dir>');
        process.exit(1);
    }
    const outputDir = args[0].replace(/["']/g, '');
    const imagesDir = join(outputDir, 'images');
    const searchResultsPath = join(outputDir, 'search_results.json');
    const tempImageMapPath = join(outputDir, 'temp_image_map.json');
    const netImageInfoPath = join(outputDir, 'net_image_info.json');
    log(`Output dir: ${outputDir}`);
    // 1. 确保 images 目录存在
    if (!existsSync(imagesDir)) {
        mkdirSync(imagesDir, { recursive: true });
    }
    // 2. 读取 search_results.json
    if (!existsSync(searchResultsPath)) {
        log(`search_results.json not found, nothing to download`);
        process.exit(0);
    }
    const searchResults = JSON.parse(readFileSync(searchResultsPath, 'utf-8'));
    log(`Loaded search_results.json with ${searchResults.length} pages`);
    // 3. 读取 temp_image_map.json
    let tempImageMap = {};
    if (existsSync(tempImageMapPath)) {
        tempImageMap = JSON.parse(readFileSync(tempImageMapPath, 'utf-8'));
    }
    // 4. 读取已有的网络图片信息
    let netImageInfo = { images: [], total: 0 };
    if (existsSync(netImageInfoPath)) {
        try {
            netImageInfo = JSON.parse(readFileSync(netImageInfoPath, 'utf-8'));
        }
        catch (e) {
            netImageInfo = { images: [], total: 0 };
        }
    }
    // 5. 收集已使用的 URL
    // temp_image_map.json 结构: { usedPaths: [...], pageImageMap: {...} } 或直接页面映射
    const pageImageMap = tempImageMap.pageImageMap || tempImageMap;
    const usedUrls = new Set();
    for (const images of Object.values(pageImageMap)) {
        if (!Array.isArray(images))
            continue; // 跳过非数组字段
        for (const img of images) {
            if (img.sourceUrl)
                usedUrls.add(img.sourceUrl);
        }
    }
    // 6. 并行下载图片
    const downloadedImages = [];
    let imageIndex = netImageInfo.images?.length || 0;
    const limiter = new ConcurrencyLimiter(MAX_CONCURRENT);
    for (const pageResult of searchResults) {
        const { pageKey, need, urls } = pageResult;
        let downloaded = (pageImageMap[pageKey] || []).filter(i => i.type === 'network').length;
        log(`Page ${pageKey}: need ${need}, have ${downloaded}`);
        const downloadTasks = [];
        for (const urlInfo of urls) {
            if (downloaded >= need)
                break;
            if (usedUrls.has(urlInfo.url))
                continue;
            imageIndex++;
            const currentIndex = imageIndex;
            downloadTasks.push(limiter.run(async () => {
                const result = await downloadImage(urlInfo.url, imagesDir, pageKey, currentIndex);
                if (result) {
                    return {
                        pageKey,
                        pageNum: parseInt(pageKey),
                        path: result.path,
                        sourceUrl: urlInfo.url,
                        description: urlInfo.description || ''
                    };
                }
                return null;
            }));
        }
        const results = await Promise.all(downloadTasks);
        for (const result of results) {
            if (result && !usedUrls.has(result.sourceUrl)) {
                usedUrls.add(result.sourceUrl);
                downloadedImages.push(result);
                downloaded++;
                log(`  ✓ ${basename(result.path)} (${downloaded}/${need})`);
            }
        }
    }
    // 7. 更新 net_image_info.json
    for (const img of downloadedImages) {
        netImageInfo.images.push({
            path: img.path,
            sourceUrl: img.sourceUrl,
            description: img.description,
            pageNum: img.pageNum,
            descriptionSource: 'search'
        });
    }
    netImageInfo.total = netImageInfo.images.length;
    netImageInfo.processedAt = new Date().toISOString();
    writeFileSync(netImageInfoPath, JSON.stringify(netImageInfo, null, 2));
    // 8. 更新 temp_image_map.json
    // 注意：score 和 matchedKeywords 是临时值，会被 Step 5 更新
    for (const img of downloadedImages) {
        if (!pageImageMap[img.pageKey]) {
            pageImageMap[img.pageKey] = [];
        }
        pageImageMap[img.pageKey].push({
            path: img.path,
            type: 'network',
            sourceUrl: img.sourceUrl,
            description: img.description,
            score: 0.5, // 临时值，Step 5 会更新
            matchedKeywords: [] // 临时值，Step 5 会更新
        });
    }
    // 写入时保持原有结构
    const outputMap = tempImageMap.pageImageMap
        ? { ...tempImageMap, pageImageMap } // 保持 usedPaths
        : pageImageMap; // 直接页面映射
    writeFileSync(tempImageMapPath, JSON.stringify(outputMap, null, 2));
    // 9. 删除 search_results.json
    try {
        unlinkSync(searchResultsPath);
        log(`Deleted search_results.json`);
    }
    catch (e) { }
    log(`Step 3b completed: downloaded ${downloadedImages.length} images`);
}
async function downloadImage(url, imagesDir, pageKey, index) {
    const ext = extname(new URL(url).pathname).split('?')[0] || '.jpg';
    const validExt = ['.jpg', '.jpeg', '.png', '.gif', '.webp'].includes(ext.toLowerCase()) ? ext : '.jpg';
    const filename = `page_${pageKey}_net_${index}${validExt}`;
    const outputPath = join(imagesDir, filename);
    try {
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), DOWNLOAD_TIMEOUT);
        const response = await fetch(url, {
            headers: {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept': 'image/*'
            },
            signal: controller.signal
        });
        clearTimeout(timeoutId);
        if (!response.ok)
            return null;
        const buffer = Buffer.from(await response.arrayBuffer());
        if (buffer.length < 5 * 1024)
            return null;
        writeFileSync(outputPath, buffer);
        return { path: outputPath, filename, size: buffer.length };
    }
    catch (e) {
        return null;
    }
}
main().catch(e => {
    console.error(`[Step3b] Error: ${e.message}`);
    process.exit(1);
});
