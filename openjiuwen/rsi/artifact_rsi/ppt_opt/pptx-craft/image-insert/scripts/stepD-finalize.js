/**
 * Step D: 最终汇总脚本
 *
 * 功能：
 * 1. 读取 temp_image_map.json（匹配结果）
 * 2. 复制本地图片到 images/ 目录并重命名
 * 3. 补充图片元信息（尺寸、大小、MIME类型）
 * 4. 设置 usage 字段（cover/content）
 * 5. 保留 entities 字段（用于语义匹配）
 * 6. 生成 image_map.json
 * 7. 清理中间文件
 * 8. 清理未使用的图片
 *
 * 用法：node stepD-finalize.js <output_dir> [total_pages]
 */
import { readFileSync, writeFileSync, existsSync, unlinkSync, mkdirSync, readdirSync, statSync } from 'fs';
import { dirname, basename, extname, isAbsolute, join, resolve } from 'path';
import { fileURLToPath } from 'url';
import { getLocalImageInfo } from './local-image.js';
import { validateAndFill } from './image-validator.js';
import { VALIDATION_CONFIG } from './image-config.js';
const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
function log(msg) {
    console.log(`[Step6] ${msg}`);
}
function imageEntryPathExists(image, outputDir) {
    const rawPath = image?.path || image?.originalPath;
    if (typeof rawPath !== 'string' || !rawPath.trim())
        return false;
    const imagePath = rawPath.replace(/["']/g, '');
    const candidates = isAbsolute(imagePath)
        ? [imagePath]
        : [resolve(outputDir, imagePath), resolve(outputDir, 'pages', imagePath)];
    return candidates.some(candidate => existsSync(candidate));
}
function main() {
    const args = process.argv.slice(2);
    if (args.length < 1) {
        console.error('用法: node step6-finalize.js <output_dir> [total_pages]');
        process.exit(1);
    }
    const outputDir = args[0].replace(/["']/g, '');
    const totalPages = args[1] ? parseInt(args[1]) : null;
    const imagesDir = join(outputDir, 'images');
    const tempImageMapPath = join(outputDir, 'temp_image_map.json');
    const localImageInfoPath = join(outputDir, 'local_image_info.json');
    const netImageInfoPath = join(outputDir, 'net_image_info.json');
    const wikimediaImageInfoPath = join(outputDir, 'wikimedia_image_info.json');
    const sourceStatusPath = join(outputDir, 'image_source_status.json');
    const pageImageInfoPath = join(outputDir, 'page_image_info.json');
    const searchResultsPath = join(outputDir, 'search_results.json');
    const imageMapPath = join(outputDir, 'image_map.json');
    log(`Output dir: ${outputDir}`);
    log(`Images dir: ${imagesDir}`);
    // 1. 确保 images 目录存在
    if (!existsSync(imagesDir)) {
        mkdirSync(imagesDir, { recursive: true });
        log(`Created images directory`);
    }
    // 2. 读取 temp_image_map.json
    if (!existsSync(tempImageMapPath)) {
        log(`temp_image_map.json not found, creating empty image_map.json`);
        const emptyMap = {
            metadata: {
                total_pages: totalPages || 0,
                pages_with_images: 0,
                local_images_used: 0,
                network_images_used: 0,
                wikimedia_images_used: 0,
                source_status: readSourceStatus(sourceStatusPath)
            }
        };
        writeFileSync(imageMapPath, JSON.stringify(emptyMap, null, 2));
        process.exit(0);
    }
    const tempImageMap = JSON.parse(readFileSync(tempImageMapPath, 'utf-8'));
    // 处理两种格式：{ usedPaths, pageImageMap } 或直接页面映射
    let pageImageMap = tempImageMap.pageImageMap || tempImageMap;
    log(`Loaded temp_image_map.json with ${Object.keys(pageImageMap).length} pages`);
    for (const [pageKey, images] of Object.entries(pageImageMap)) {
        if (!Array.isArray(images))
            continue;
        const validImages = images.filter(image => imageEntryPathExists(image, outputDir));
        if (validImages.length !== images.length) {
            log(`Warning: dropped ${images.length - validImages.length} stale image assignment(s) from page ${pageKey}`);
        }
        pageImageMap[pageKey] = validImages;
    }
    // 3. 读取本地图片信息（用于获取描述）
    const localImageInfo = {};
    if (existsSync(localImageInfoPath)) {
        try {
            const localData = JSON.parse(readFileSync(localImageInfoPath, 'utf-8'));
            if (localData.images) {
                for (const img of localData.images) {
                    localImageInfo[img.path] = img;
                }
            }
            log(`Loaded local_image_info.json with ${Object.keys(localImageInfo).length} images`);
        }
        catch (e) {
            log(`Warning: Failed to parse local_image_info.json: ${e.message}`);
        }
    }
    // 4. 读取网络图片信息
    const netImageInfo = {};
    if (existsSync(netImageInfoPath)) {
        try {
            const netData = JSON.parse(readFileSync(netImageInfoPath, 'utf-8'));
            if (netData.images) {
                for (const img of netData.images) {
                    netImageInfo[img.path] = img;
                }
            }
            log(`Loaded net_image_info.json with ${Object.keys(netImageInfo).length} images`);
        }
        catch (e) {
            log(`Warning: Failed to parse net_image_info.json: ${e.message}`);
        }
    }
    // 4.5 读取 Wikimedia Commons 图片信息
    const wikimediaImageInfo = {};
    if (existsSync(wikimediaImageInfoPath)) {
        try {
            const wikimediaData = JSON.parse(readFileSync(wikimediaImageInfoPath, 'utf-8'));
            if (wikimediaData.images) {
                for (const img of wikimediaData.images) {
                    wikimediaImageInfo[img.path] = img;
                }
            }
            log(`Loaded wikimedia_image_info.json with ${Object.keys(wikimediaImageInfo).length} images`);
        }
        catch (e) {
            log(`Warning: Failed to parse wikimedia_image_info.json: ${e.message}`);
        }
    }
    // 读取页面信息（{ pages: [...] } 格式），供 validator 与 usage 判定使用
    const pageInfo = {};
    if (existsSync(pageImageInfoPath)) {
        try {
            const raw = JSON.parse(readFileSync(pageImageInfoPath, 'utf-8'));
            for (const p of (raw.pages || [])) {
                pageInfo[String(p.page)] = {
                    type: p.type, needCount: p.needCount,
                    keywords: p.keywords || [], visualStrategy: p.visualStrategy || '',
                    imageMode: p.imageMode || p.mode || 'auto',
                    userPrompt: p.userPrompt || p.content || '',
                    content: p.content || '',
                    imageStyle: p.imageStyle || '',
                    colorTone: p.colorTone || '',
                    avoid: Array.isArray(p.avoid) ? p.avoid : [],
                    requirementSource: p.requirementSource || '',
                    imageSlots: Array.isArray(p.imageSlots) ? p.imageSlots : []
                };
            }
        }
        catch (e) {
            log(`Warning: failed to parse page_image_info.json: ${e.message}`);
        }
    }
    // ── 确定性校验 + 兜底补位 ──────────────────────────────
    // (a) 选中图补维度（validator 的分辨率硬规则需要 width/height）
    for (const key of Object.keys(pageImageMap)) {
        if (!Array.isArray(pageImageMap[key]))
            continue;
        for (const img of pageImageMap[key]) {
            if (!img.width || !img.height) {
                const src = img.type === 'local' ? (img.originalPath || img.path) : img.path;
                const info = getLocalImageInfo(src);
                if (info) {
                    img.width = info.width;
                    img.height = info.height;
                    img.size = info.size;
                }
            }
        }
    }
    // (b) 建未选中候选池
    const selectedIds = new Set();
    for (const imgs of Object.values(pageImageMap)) {
        if (!Array.isArray(imgs))
            continue;
        for (const img of imgs) {
            if (img.originalPath)
                selectedIds.add(img.originalPath);
            if (img.sourceUrl)
                selectedIds.add(img.sourceUrl);
            if (img.path)
                selectedIds.add(img.path);
        }
    }
    const localPool = [];
    for (const im of (JSON.parse(existsSync(localImageInfoPath) ? readFileSync(localImageInfoPath, 'utf-8') : '{}').images || [])) {
        if (selectedIds.has(im.path))
            continue;
        const info = getLocalImageInfo(im.path) || {};
        localPool.push({ originalPath: im.path, path: im.path, type: 'local', description: im.description, entities: im.entities, width: info.width, height: info.height, size: info.size });
    }
    const networkPool = [];
    for (const im of (JSON.parse(existsSync(netImageInfoPath) ? readFileSync(netImageInfoPath, 'utf-8') : '{}').images || [])) {
        if (selectedIds.has(im.path) || selectedIds.has(im.sourceUrl))
            continue;
        const info = getLocalImageInfo(im.path) || {};
        networkPool.push({ path: im.path, sourceUrl: im.sourceUrl, type: 'network', description: im.description, width: info.width, height: info.height, size: info.size });
    }
    for (const im of (JSON.parse(existsSync(wikimediaImageInfoPath) ? readFileSync(wikimediaImageInfoPath, 'utf-8') : '{}').images || [])) {
        if (selectedIds.has(im.path) || selectedIds.has(im.sourceUrl))
            continue;
        const info = getLocalImageInfo(im.path) || {};
        networkPool.push({
            ...im,
            path: im.path,
            type: 'wikimedia',
            width: im.width || info.width,
            height: im.height || info.height,
            size: im.size || info.size,
            mimeType: im.mimeType || info.mimeType
        });
    }
    // (c) 校验 + 补位
    const validation = validateAndFill({ pageImageMap, pageInfo, localPool, networkPool, options: VALIDATION_CONFIG });
    pageImageMap = validation.pageImageMap;
    const validationReport = validation.report;
    log(`Validation: dropped ${validationReport.dropped.length}, filled ${validationReport.fallbackFilled.length}, underfilled ${validationReport.underfilled.length}, warnings ${validationReport.warnings.length}`);
    // ───────────────────────────────────────────────────────
    // 5. 处理每页图片
    const localImageCopyMap = new Map();
    let copiedCount = 0;
    for (const [pageKey, images] of Object.entries(pageImageMap)) {
        if (!Array.isArray(images))
            continue;
        for (const img of images) {
            // 本地图片：复制到 images/ 目录
            // 支持两种字段：path 或 originalPath
            const imgPath = img.path || img.originalPath;
            if (img.type === 'local' && imgPath && !localImageCopyMap.has(imgPath)) {
                // 检查图片是否已在目标目录
                if (imgPath.includes(imagesDir)) {
                    log(`Image already in output dir: ${basename(imgPath)}, skip copy`);
                    localImageCopyMap.set(imgPath, { newPath: imgPath, info: getLocalImageInfo(imgPath) });
                    continue;
                }
                // 复制图片
                const copyResult = copyImage(imgPath, imagesDir, pageKey, copiedCount + 1);
                if (copyResult.success) {
                    localImageCopyMap.set(imgPath, { newPath: copyResult.outputPath, info: copyResult.info });
                    copiedCount++;
                    log(`Copied: ${basename(imgPath)} -> ${basename(copyResult.outputPath)}`);
                }
                else {
                    log(`Failed to copy: ${basename(imgPath)} - ${copyResult.error}`);
                }
            }
        }
    }
    log(`Copied ${copiedCount} local images`);
    // 6. 更新图片路径和元信息（保留 matchedKeywords 和 score）
    for (const [pageKey, images] of Object.entries(pageImageMap)) {
        if (!Array.isArray(images))
            continue;
        const pageNum = parseInt(pageKey);
        const info = pageInfo[pageKey];
        for (const [imageIndex, img] of images.entries()) {
            // Copy the per-image slot contract into image_map; explicit image fields take precedence.
            const configuredSlots = Array.isArray(info?.imageSlots) ? info.imageSlots : [];
            const slot = img.slotId
                ? configuredSlots.find(candidate => candidate?.slotId && candidate.slotId === img.slotId)
                : configuredSlots[imageIndex];
            if (slot) {
                img.slotId ||= slot.slotId || `image-${imageIndex + 1}`;
                img.targetAspectRatio ||= slot.targetAspectRatio;
                img.targetWidth ||= slot.targetWidth;
                img.targetHeight ||= slot.targetHeight;
                img.fit ||= slot.fit;
                img.subjectPosition ||= slot.subjectPosition;
            }
            // Fill page-level usage only when the image/slot did not provide one.
            if (!img.usage) {
                if (slot?.usage) {
                    img.usage = slot.usage;
                }
                else if (info?.type === 'cover' || info?.type === 'chapter' || pageNum === 1) {
                    img.usage = 'cover';
                }
                else {
                    img.usage = 'content';
                }
            }
            // Support both path and originalPath.
            const imgPath = img.path || img.originalPath;
            if (img.type === 'local' && imgPath && localImageCopyMap.has(imgPath)) {
                const copyData = localImageCopyMap.get(imgPath);
                // 保留原始路径
                if (!img.originalPath) {
                    img.originalPath = imgPath;
                }
                // 使用相对路径（相对于 pages 目录）
                img.path = `../images/${basename(copyData.newPath)}`;
                img.filename = basename(copyData.newPath);
                img.width = copyData.info?.width || null;
                img.height = copyData.info?.height || null;
                img.size = copyData.info?.size || null;
                img.mimeType = copyData.info?.mimeType || null;
                // 补充描述和实体
                if (!img.description && localImageInfo[img.originalPath]) {
                    img.description = localImageInfo[img.originalPath].description || '';
                }
                if (!img.entities && localImageInfo[img.originalPath]) {
                    img.entities = localImageInfo[img.originalPath].entities || [];
                }
            }
            else if (img.type === 'wikimedia' || img.type === 'network' || img.type === 'ai') {
                // 来源 metadata 以下载后的原始绝对路径为键；必须在改写相对路径前读取。
                const originalImagePath = img.path;
                const sourceMetadata = wikimediaImageInfo[originalImagePath] || netImageInfo[originalImagePath];
                const info = getLocalImageInfo(originalImagePath);
                if (info) {
                    img.filename = basename(img.path);
                    // 使用相对路径（相对于 pages 目录）
                    img.path = `../images/${img.filename}`;
                    img.width = info.width;
                    img.height = info.height;
                    img.size = info.size;
                    img.mimeType = info.mimeType;
                }
                // 补充描述
                if (!img.description && sourceMetadata) {
                    img.description = sourceMetadata.description || '';
                }
                if (img.type === 'wikimedia' && sourceMetadata) {
                    for (const field of ['provider', 'sourcePageUrl', 'license', 'licenseUrl', 'licenseTier', 'author', 'attribution', 'retrievedAt']) {
                        if (img[field] === undefined && sourceMetadata[field] !== undefined)
                            img[field] = sourceMetadata[field];
                    }
                }
            }
            // 确保必要字段存在
            if (!img.matchedKeywords)
                img.matchedKeywords = [];
            if (img.score === undefined)
                img.score = 0.5;
        }
    }
    // 7. 生成 metadata
    const pagesWithImages = Object.values(pageImageMap)
        .filter(images => Array.isArray(images) && images.length > 0)
        .length;
    const metadata = {
        total_pages: totalPages || inferTotalPages(pageImageMap),
        pages_with_images: pagesWithImages,
        local_images_used: 0,
        network_images_used: 0,
        wikimedia_images_used: 0,
        ai_images_used: 0
    };
    for (const images of Object.values(pageImageMap)) {
        if (!Array.isArray(images))
            continue;
        for (const img of images) {
            if (img.type === 'local')
                metadata.local_images_used++;
            else if (img.type === 'network')
                metadata.network_images_used++;
            else if (img.type === 'wikimedia')
                metadata.wikimedia_images_used++;
            else if (img.type === 'ai')
                metadata.ai_images_used++;
        }
    }
    const sourceStatus = readSourceStatus(sourceStatusPath);
    if (Object.keys(sourceStatus).length > 0)
        metadata.source_status = sourceStatus;
    metadata.validation = validationReport;
    metadata.degraded_requirements = validationReport.degradedRequirements || [];
    // 8. 写入 image_map.json
    const finalMap = { ...pageImageMap, metadata };
    writeFileSync(imageMapPath, JSON.stringify(finalMap, null, 2));
    log(`Saved image_map.json`);
    log(`Stats: ${metadata.pages_with_images}/${metadata.total_pages} pages, ${metadata.local_images_used} local, ${metadata.wikimedia_images_used} wikimedia, ${metadata.network_images_used} network, ${metadata.ai_images_used} ai`);
    // 9. 保留图片规划/分配产物，仅清理可重建缓存
    // Preserve page_image_info.json, ai_plan.json, and temp_image_map.json for fast image regeneration.
    const filesToDelete = [localImageInfoPath, netImageInfoPath, wikimediaImageInfoPath, searchResultsPath];
    for (const filePath of filesToDelete) {
        if (existsSync(filePath)) {
            try {
                unlinkSync(filePath);
                log(`Deleted: ${basename(filePath)}`);
            }
            catch (e) {
                log(`Warning: Failed to delete ${basename(filePath)}: ${e.message}`);
            }
        }
    }
    // 10. 清理 images/ 目录中未使用的图片
    cleanupUnusedImages(imagesDir, pageImageMap, localImageCopyMap);
    log(`Step 6 completed successfully`);
}
function readSourceStatus(statusPath) {
    if (!existsSync(statusPath))
        return {};
    try {
        const status = JSON.parse(readFileSync(statusPath, 'utf-8'));
        return status && typeof status === 'object' ? status : {};
    }
    catch {
        return {};
    }
}
function copyImage(srcPath, imagesDir, pageKey, index) {
    try {
        const normalizedPath = srcPath.replace(/["']/g, '');
        if (!existsSync(normalizedPath)) {
            return { success: false, error: 'Source file not found' };
        }
        const info = getLocalImageInfo(normalizedPath);
        if (!info) {
            return { success: false, error: 'Invalid image file' };
        }
        // 生成新文件名
        const ext = extname(normalizedPath);
        const newFilename = `page_${pageKey}_local_${index}${ext}`;
        const outputPath = join(imagesDir, newFilename);
        // 复制文件
        const buffer = readFileSync(normalizedPath);
        writeFileSync(outputPath, buffer);
        return { success: true, outputPath, info };
    }
    catch (e) {
        return { success: false, error: e.message };
    }
}
function inferTotalPages(pageImageMap) {
    const pageNumbers = Object.keys(pageImageMap).map(k => parseInt(k)).filter(n => !isNaN(n));
    if (pageNumbers.length === 0)
        return 0;
    return Math.max(...pageNumbers);
}
function cleanupUnusedImages(imagesDir, pageImageMap, localImageCopyMap) {
    if (!existsSync(imagesDir))
        return;
    const usedFilenames = new Set();
    for (const images of Object.values(pageImageMap)) {
        if (!Array.isArray(images))
            continue;
        for (const img of images) {
            if (img.filename)
                usedFilenames.add(img.filename);
            if (img.path)
                usedFilenames.add(basename(img.path));
            if (img.originalPath)
                usedFilenames.add(basename(img.originalPath));
        }
    }
    for (const copyData of localImageCopyMap.values()) {
        usedFilenames.add(basename(copyData.newPath));
    }
    let deletedCount = 0;
    for (const file of readdirSync(imagesDir)) {
        const filePath = join(imagesDir, file);
        try {
            if (statSync(filePath).isDirectory())
                continue;
        }
        catch (e) {
            continue;
        }
        if (!usedFilenames.has(file)) {
            try {
                unlinkSync(filePath);
                deletedCount++;
                log(`Deleted unused: ${file}`);
            }
            catch (e) { }
        }
    }
    if (deletedCount > 0)
        log(`Cleaned up ${deletedCount} unused images`);
}
main();
