/**
 * 本地图片处理模块
 * 支持读取本地图片文件并转换为可用的格式（Base64 Data URL 或复制到输出目录）
 */
import { readFileSync, writeFileSync, existsSync, statSync, mkdirSync } from 'fs';
import { dirname, basename, extname, join } from 'path';
import { fileURLToPath } from 'url';
import { normalizeLocalPath, ConcurrencyLimiter } from './utils.js';
const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
/**
 * 支持的图片格式
 */
const SUPPORTED_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp'];
/**
 * MIME 类型映射
 */
const MIME_TYPES = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.svg': 'image/svg+xml',
    '.bmp': 'image/bmp'
};
/**
 * 最大文件大小限制（10MB）
 */
const MAX_FILE_SIZE = 10 * 1024 * 1024;
/**
 * 判断路径是否为本地图片路径
 *
 * @param {string} path - 路径字符串
 * @returns {boolean} - 是否为本地图片路径
 */
export function isLocalImagePath(path) {
    if (!path || typeof path !== 'string') {
        return false;
    }
    // 绝对路径（Windows: C:\, D:\ 等；Unix: /）
    if (/^[A-Za-z]:[\\\/]/.test(path) || path.startsWith('/')) {
        const ext = extname(path).toLowerCase();
        return SUPPORTED_EXTENSIONS.includes(ext);
    }
    // 相对路径（./ 或 ../）
    if (path.startsWith('./') || path.startsWith('../')) {
        const ext = extname(path).toLowerCase();
        return SUPPORTED_EXTENSIONS.includes(ext);
    }
    // file:// 协议
    if (path.startsWith('file://')) {
        return true;
    }
    return false;
}
/**
 * 获取本地图片信息（增强版：包含尺寸信息）
 *
 * @param {string} imagePath - 图片路径
 * @returns {Object|null} - 图片信息，如果无效则返回 null
 */
export function getLocalImageInfo(imagePath) {
    const normalizedPath = normalizeLocalPath(imagePath);
    if (!normalizedPath || !existsSync(normalizedPath)) {
        console.log(`[LocalImage] File not found: ${imagePath}`);
        return null;
    }
    try {
        const stats = statSync(normalizedPath);
        // 检查是否为文件
        if (!stats.isFile()) {
            console.log(`[LocalImage] Not a file: ${imagePath}`);
            return null;
        }
        // 检查文件大小
        if (stats.size > MAX_FILE_SIZE) {
            console.log(`[LocalImage] File too large (${(stats.size / 1024 / 1024).toFixed(2)}MB): ${imagePath}`);
            return null;
        }
        const ext = extname(normalizedPath).toLowerCase();
        // 检查扩展名
        if (!SUPPORTED_EXTENSIONS.includes(ext)) {
            console.log(`[LocalImage] Unsupported format: ${ext}`);
            return null;
        }
        // 获取图片尺寸（通过读取文件头）
        const dimensions = getImageDimensions(normalizedPath);
        return {
            path: normalizedPath,
            originalPath: imagePath,
            filename: basename(normalizedPath),
            extension: ext,
            mimeType: MIME_TYPES[ext] || 'application/octet-stream',
            size: stats.size,
            exists: true,
            width: dimensions?.width || null,
            height: dimensions?.height || null
        };
    }
    catch (error) {
        console.log(`[LocalImage] Error reading file: ${error.message}`);
        return null;
    }
}
/**
 * 获取图片尺寸（通过读取文件头，无需完整解码）
 * 支持 JPEG、PNG、GIF、WebP、BMP
 *
 * @param {string} filePath - 图片文件路径
 * @returns {Object|null} - { width, height } 或 null
 */
function getImageDimensions(filePath) {
    try {
        const buffer = readFileSync(filePath);
        const ext = extname(filePath).toLowerCase();
        // PNG: IHDR chunk at offset 8-24
        if (ext === '.png') {
            if (buffer.length >= 24 && buffer.readUInt32BE(0) === 0x89504E47) {
                return {
                    width: buffer.readUInt32BE(16),
                    height: buffer.readUInt32BE(20)
                };
            }
        }
        // JPEG: SOF marker
        if (ext === '.jpg' || ext === '.jpeg') {
            if (buffer.length >= 2 && buffer[0] === 0xFF && buffer[1] === 0xD8) {
                let offset = 2;
                while (offset < buffer.length - 1) {
                    if (buffer[offset] !== 0xFF)
                        break;
                    const marker = buffer[offset + 1];
                    if (marker === 0xC0 || marker === 0xC2) {
                        if (offset + 9 < buffer.length) {
                            return {
                                height: buffer.readUInt16BE(offset + 5),
                                width: buffer.readUInt16BE(offset + 7)
                            };
                        }
                    }
                    const length = buffer.readUInt16BE(offset + 2);
                    offset += 2 + length;
                }
            }
        }
        // GIF: Logical Screen Descriptor
        if (ext === '.gif') {
            if (buffer.length >= 10 && buffer.slice(0, 6).toString() === 'GIF89a') {
                return {
                    width: buffer.readUInt16LE(6),
                    height: buffer.readUInt16LE(8)
                };
            }
        }
        // WebP: VP8/VP8L header
        if (ext === '.webp') {
            if (buffer.length >= 30 && buffer.slice(0, 4).toString() === 'RIFF') {
                const chunkType = buffer.slice(12, 16).toString();
                if (chunkType === 'VP8 ') {
                    return {
                        width: buffer.readUInt16LE(26),
                        height: buffer.readUInt16LE(28)
                    };
                }
                if (chunkType === 'VP8L') {
                    const bits = buffer.readUInt32LE(21);
                    return {
                        width: (bits & 0x3FFF) + 1,
                        height: ((bits >> 14) & 0x3FFF) + 1
                    };
                }
            }
        }
        // BMP: BITMAPFILEHEADER
        if (ext === '.bmp') {
            if (buffer.length >= 26 && buffer[0] === 0x42 && buffer[1] === 0x4D) {
                return {
                    width: buffer.readInt32LE(18),
                    height: Math.abs(buffer.readInt32LE(22))
                };
            }
        }
        return null;
    }
    catch (error) {
        return null;
    }
}
/**
 * 将本地图片转换为 Base64 Data URL
 *
 * @param {string} imagePath - 图片路径
 * @returns {Promise<Object>} - 转换结果 { success, dataUrl, info, error }
 */
export async function localImageToDataUrl(imagePath) {
    const info = getLocalImageInfo(imagePath);
    if (!info) {
        return {
            success: false,
            dataUrl: null,
            info: null,
            error: 'Invalid image file'
        };
    }
    try {
        const buffer = readFileSync(info.path);
        const base64 = buffer.toString('base64');
        const dataUrl = `data:${info.mimeType};base64,${base64}`;
        console.log(`[LocalImage] ✓ Converted to Data URL: ${info.filename} (${(info.size / 1024).toFixed(1)}KB)`);
        return {
            success: true,
            dataUrl,
            info,
            error: null
        };
    }
    catch (error) {
        console.log(`[LocalImage] ✗ Failed to convert: ${error.message}`);
        return {
            success: false,
            dataUrl: null,
            info,
            error: error.message
        };
    }
}
/**
 * 将本地图片复制到输出目录
 *
 * @param {string} imagePath - 源图片路径
 * @param {string} outputDir - 输出目录
 * @param {string} customName - 自定义文件名（可选）
 * @returns {Promise<Object>} - 复制结果 { success, outputPath, relativePath, info, error }
 */
export async function copyLocalImageToOutput(imagePath, outputDir, customName = null, directDir = null) {
    const info = getLocalImageInfo(imagePath);
    if (!info) {
        return {
            success: false,
            outputPath: null,
            relativePath: null,
            info: null,
            error: 'Invalid image file'
        };
    }
    try {
        // 如果指定了 directDir，直接复制到该目录；否则复制到 outputDir/images/
        const imagesDir = directDir || join(outputDir, 'images');
        if (!existsSync(imagesDir)) {
            mkdirSync(imagesDir, { recursive: true });
        }
        // 生成输出文件名
        const outputFilename = customName || `local_${Date.now()}_${info.filename}`;
        const outputPath = join(imagesDir, outputFilename);
        // 复制文件
        const buffer = readFileSync(info.path);
        writeFileSync(outputPath, buffer);
        const relativePath = directDir
            ? outputFilename
            : `images/${outputFilename}`;
        console.log(`[LocalImage] ✓ Copied to: ${outputPath}`);
        return {
            success: true,
            outputPath,
            relativePath,
            absolutePath: outputPath,
            info,
            error: null
        };
    }
    catch (error) {
        console.log(`[LocalImage] ✗ Failed to copy: ${error.message}`);
        return {
            success: false,
            outputPath: null,
            relativePath: null,
            info,
            error: error.message
        };
    }
}
/**
 * 处理本地图片（自动选择最佳方式，支持重试）
 *
 * @param {string} imagePath - 图片路径
 * @param {Object} options - 选项
 * @param {string} options.outputDir - 输出目录（如果提供，则复制文件；否则返回 Data URL）
 * @param {boolean} options.preferDataUrl - 优先使用 Data URL（默认 false）
 * @param {number} options.retries - 重试次数（默认 2）
 * @param {number} options.retryDelay - 重试延迟毫秒（默认 500）
 * @returns {Promise<Object>} - 处理结果
 */
export async function processLocalImage(imagePath, options = {}) {
    const { outputDir, preferDataUrl = false, retries = 2, retryDelay = 500 } = options;
    let lastError = null;
    for (let attempt = 0; attempt <= retries; attempt++) {
        try {
            // 如果有输出目录且不优先使用 Data URL，则复制文件
            if (outputDir && !preferDataUrl) {
                const result = await copyLocalImageToOutput(imagePath, outputDir, null, options.directDir || null);
                if (result.success) {
                    return {
                        ...result,
                        url: result.absolutePath,
                        source: 'local_file',
                        type: 'file',
                        attempts: attempt + 1
                    };
                }
                throw new Error(result.error || 'Copy failed');
            }
            // 否则转换为 Data URL
            const dataUrlResult = await localImageToDataUrl(imagePath);
            if (dataUrlResult.success) {
                return {
                    success: true,
                    url: dataUrlResult.dataUrl,
                    dataUrl: dataUrlResult.dataUrl,
                    info: dataUrlResult.info,
                    source: 'local_dataurl',
                    type: 'dataUrl',
                    error: null,
                    attempts: attempt + 1
                };
            }
            throw new Error(dataUrlResult.error || 'Data URL conversion failed');
        }
        catch (error) {
            lastError = error;
            if (attempt < retries) {
                console.log(`[LocalImage] Retry ${attempt + 1}/${retries} for ${imagePath}: ${error.message}`);
                await new Promise(resolve => setTimeout(resolve, retryDelay * (attempt + 1)));
            }
        }
    }
    // 所有重试都失败
    console.log(`[LocalImage] ✗ Failed after ${retries + 1} attempts: ${lastError?.message}`);
    return {
        success: false,
        url: null,
        info: null,
        source: 'local',
        error: lastError?.message || 'Unknown error',
        attempts: retries + 1
    };
}
/**
 * 批量处理本地图片（优化版：并行处理 + 并发控制）
 *
 * @param {Array<string>} imagePaths - 图片路径数组
 * @param {Object} options - 选项
 * @param {number} options.concurrency - 并发数（默认 3）
 * @returns {Promise<Array<Object>>} - 处理结果数组
 */
export async function processLocalImages(imagePaths, options = {}) {
    const { concurrency = 3 } = options;
    const limiter = new ConcurrencyLimiter(concurrency);
    const results = await Promise.all(imagePaths.map(imagePath => limiter.run(async () => {
        if (isLocalImagePath(imagePath)) {
            const result = await processLocalImage(imagePath, options);
            return {
                originalPath: imagePath,
                ...result
            };
        }
        else {
            return {
                originalPath: imagePath,
                success: false,
                url: null,
                source: 'local',
                error: 'Not a local image path'
            };
        }
    })));
    const successCount = results.filter(r => r.success).length;
    const failCount = results.length - successCount;
    console.log(`[LocalImage] Batch processed: ${successCount}/${imagePaths.length} success, ${failCount} failed`);
    if (failCount > 0) {
        const failedPaths = results.filter(r => !r.success).map(r => r.originalPath);
        console.log(`[LocalImage] Failed paths: ${failedPaths.slice(0, 5).join(', ')}${failedPaths.length > 5 ? '...' : ''}`);
    }
    return results;
}
/**
 * 从 ppt_plan.md 或 outline.md 中提取本地图片路径
 *
 * @param {string} content - 文件内容
 * @returns {Array<string>} - 本地图片路径数组
 */
export function extractLocalImagePaths(content) {
    const paths = [];
    // 1. 匹配 file:// 协议
    const fileProtocolPattern = /file:\/\/\/[^\s\)"'<>]+/gi;
    const fileProtocolMatches = content.match(fileProtocolPattern) || [];
    for (const match of fileProtocolMatches) {
        const cleanPath = match.split(/[)\]"']/)[0];
        if (!paths.includes(cleanPath)) {
            paths.push(cleanPath);
        }
    }
    // 2. 匹配 Windows 绝对路径: C:\path\image.jpg 或 C:/path/image.jpg
    const windowsPattern = /[A-Za-z]:[\\\/][^\s\)"'<>]+\.(jpg|jpeg|png|gif|webp|svg|bmp)/gi;
    const windowsMatches = content.match(windowsPattern) || [];
    for (const match of windowsMatches) {
        const cleanPath = match.split(/[)\]"']/)[0];
        if (!paths.includes(cleanPath)) {
            paths.push(cleanPath);
        }
    }
    // 3. 匹配相对路径: ./path/image.jpg 或 ../path/image.jpg
    const relativePattern = /\.\.?\/[^\s\)"'<>]+\.(jpg|jpeg|png|gif|webp|svg|bmp)/gi;
    const relativeMatches = content.match(relativePattern) || [];
    for (const match of relativeMatches) {
        const cleanPath = match.split(/[)\]"']/)[0];
        if (!paths.includes(cleanPath)) {
            paths.push(cleanPath);
        }
    }
    // 4. 匹配 Unix 绝对路径: /path/image.jpg
    // 先找出所有可能的 Unix 路径，然后过滤掉 URL 的一部分
    const unixPattern = /\/[a-zA-Z0-9_\-\.\/]+\.(jpg|jpeg|png|gif|webp|svg|bmp)/gi;
    const unixMatches = content.match(unixPattern) || [];
    for (const match of unixMatches) {
        const cleanPath = match.split(/[)\]"']/)[0];
        // 检查这个路径前面是否有 ://（即是否是 URL 的一部分）
        const pathIndex = content.indexOf(cleanPath);
        if (pathIndex > 2) {
            const beforePath = content.substring(Math.max(0, pathIndex - 10), pathIndex);
            // 如果前面有 ://，说明这是 URL 的一部分，跳过
            if (/:\/\//.test(beforePath))
                continue;
        }
        // 排除以 // 开头的路径
        if (cleanPath.startsWith('//'))
            continue;
        if (!paths.includes(cleanPath)) {
            paths.push(cleanPath);
        }
    }
    // 过滤并验证所有路径
    const validPaths = [];
    for (const path of paths) {
        // 排除明显的 URL 片段
        if (path.includes('://') && !path.startsWith('file://'))
            continue;
        if (path.startsWith('//'))
            continue;
        if (path.length < 5)
            continue; // 太短的路径无效
        // 排除看起来像域名的路径（如 /example.com/test.jpg）
        if (/^\/[^\/]+\.[a-z]{2,}\//i.test(path))
            continue;
        if (isLocalImagePath(path) && !validPaths.includes(path)) {
            validPaths.push(path);
        }
    }
    if (validPaths.length > 0) {
        console.log(`[LocalImage] Found ${validPaths.length} local image paths in content`);
    }
    return validPaths;
}
/**
 * 创建可用于 image_map.json 的图片对象（增强版：集成尺寸验证）
 *
 * @param {string} imagePath - 图片路径
 * @param {Object} options - 选项
 * @param {Object} options.page - 页面信息（用于相关性验证）
 * @param {boolean} options.skipDimensionCheck - 跳过尺寸验证（默认 false）
 * @param {number} options.minWidth - 最小宽度要求（默认 640）
 * @param {number} options.minHeight - 最小高度要求（默认 360）
 * @returns {Promise<Object|null>} - 图片对象，如果失败则返回 null
 */
export async function createImageMapEntry(imagePath, options = {}) {
    const { skipDimensionCheck = false, minWidth = 640, minHeight = 360 } = options;
    const result = await processLocalImage(imagePath, options);
    if (!result.success) {
        return null;
    }
    // 计算相关性分数（如果有页面信息）
    let relevanceScore = 50;
    let relevanceReason = '无页面信息，使用默认分数';
    if (options.page) {
        const relevance = validateLocalImageRelevance(imagePath, options.page);
        relevanceScore = relevance.score;
        relevanceReason = relevance.reason;
    }
    // 尺寸验证（新增）
    let dimensionWarning = null;
    if (!skipDimensionCheck && result.info?.width && result.info?.height) {
        const pageType = options.page?.type || 'content';
        const dimValidation = validateImageDimensions(result.info.width, result.info.height, pageType);
        if (!dimValidation.isSuitable) {
            dimensionWarning = dimValidation.issues.join('; ');
            console.log(`[LocalImage] ⚠️ Dimension warning: ${dimensionWarning}`);
            // 如果分辨率过低，返回 null
            if (result.info.width < minWidth || result.info.height < minHeight) {
                console.log(`[LocalImage] ✗ Image too small: ${result.info.width}x${result.info.height} < ${minWidth}x${minHeight}`);
                return null;
            }
        }
    }
    return {
        url: result.url,
        description: result.info?.filename || basename(imagePath),
        source: result.source,
        type: result.type,
        objectFit: 'contain',
        objectPosition: 'center center',
        localPath: result.info?.path || imagePath,
        size: result.info?.size || 0,
        mimeType: result.info?.mimeType || 'image/jpeg',
        width: result.info?.width || null,
        height: result.info?.height || null,
        relevanceScore,
        relevanceReason,
        dimensionWarning
    };
}
/**
 * 页面类型对应的图片偏好配置
 */
const PAGE_IMAGE_PREFERENCES = {
    cover: {
        preferredRatio: [16 / 9, 21 / 9],
        minResolution: { width: 640, height: 360 },
        keywords: ['cover', '封面', 'bg', 'background', 'banner', 'hero'],
        avoidKeywords: ['logo', 'icon', 'button', 'avatar']
    },
    chapter: {
        preferredRatio: [16 / 9, 4 / 3],
        minResolution: { width: 640, height: 360 },
        keywords: ['chapter', '章节', 'section', 'bg'],
        avoidKeywords: ['logo', 'icon']
    },
    team: {
        preferredRatio: [4 / 3, 3 / 2, 1 / 1],
        minResolution: { width: 400, height: 300 },
        keywords: ['team', '团队', 'person', 'staff', 'people', '员工', '人物'],
        avoidKeywords: ['landscape', '风景', 'product', '产品']
    },
    product: {
        preferredRatio: [1 / 1, 4 / 3, 3 / 4],
        minResolution: { width: 400, height: 400 },
        keywords: ['product', '产品', 'item', 'goods', '设备', 'device'],
        avoidKeywords: ['team', '团队', 'person']
    },
    content: {
        preferredRatio: [16 / 9, 4 / 3],
        minResolution: { width: 480, height: 360 },
        keywords: [],
        avoidKeywords: ['logo', 'icon', 'button']
    },
    final: {
        preferredRatio: [16 / 9, 4 / 3],
        minResolution: { width: 640, height: 360 },
        keywords: ['thank', '感谢', 'end', '结束', 'contact', '联系'],
        avoidKeywords: []
    }
};
/**
 * 从文件名提取关键词
 *
 * @param {string} filename - 文件名
 * @returns {Object} - { keywords, cleanName }
 */
export function extractKeywordsFromFilename(filename) {
    // 移除扩展名
    const name = basename(filename).replace(/\.[^.]+$/, '');
    // 分割关键词（支持中英文、数字、下划线、连字符、空格）
    const keywords = name
        .replace(/[_\-\s]+/g, ' ')
        .split(/\s+/)
        .filter(k => k.length >= 2);
    // 识别常见模式
    const patterns = {
        isCover: ['cover', '封面', 'bg', 'background', 'banner', 'hero'].some(p => name.toLowerCase().includes(p)),
        isTeam: ['team', '团队', 'person', 'staff', 'people', '员工'].some(p => name.toLowerCase().includes(p)),
        isProduct: ['product', '产品', 'item', 'goods', '设备'].some(p => name.toLowerCase().includes(p)),
        isLogo: ['logo', '标志', 'brand'].some(p => name.toLowerCase().includes(p)),
        isPhoto: ['photo', '照片', 'pic', 'img', 'image'].some(p => name.toLowerCase().includes(p))
    };
    return { keywords, cleanName: name, patterns };
}
/**
 * 从完整路径中提取关键词（包括目录名）
 *
 * @param {string} imagePath - 图片完整路径
 * @returns {Array<string>} - 提取的关键词列表
 */
export function extractKeywordsFromPath(imagePath) {
    if (!imagePath)
        return [];
    const keywords = [];
    // 1. 标准化路径分隔符
    const normalizedPath = imagePath.replace(/\\/g, '/');
    // 2. 分割路径各部分
    const pathParts = normalizedPath.split('/');
    // 3. 从每个路径部分提取关键词
    for (const part of pathParts) {
        // 跳过空字符串、盘符（如 C:）、常见无意义目录名
        if (!part || part.length < 2 || /^[A-Za-z]:$/.test(part))
            continue;
        // 跳过常见无意义目录名
        const ignoreDirs = ['images', 'photos', 'pictures', 'img', 'pic', 'assets',
            'static', 'public', 'media', 'resources', 'output', 'temp'];
        if (ignoreDirs.includes(part.toLowerCase()))
            continue;
        // 去除文件扩展名
        const cleanPart = part.replace(/\.[^.]+$/, '');
        // 按常见分隔符分割
        const subParts = cleanPart.split(/[_\-\s]+/);
        for (const sub of subParts) {
            // 过滤：纯数字、过短、过长（可能是哈希值）
            if (!sub || /^\d+$/.test(sub) || sub.length < 2 || sub.length > 30)
                continue;
            // 过滤：纯字母哈希值（如 a1b2c3d4e5f6）
            if (/^[a-f0-9]{8,}$/i.test(sub))
                continue;
            keywords.push(sub);
        }
    }
    // 去重
    return [...new Set(keywords)];
}
/**
 * 计算文件名与页面内容的相关性（增强版：包含路径关键词）
 *
 * @param {string} imagePath - 图片路径
 * @param {Object} page - 页面信息 { title, description, type }
 * @returns {Object} - { score, reason, details }
 */
export function validateLocalImageRelevance(imagePath, page) {
    const filename = basename(imagePath);
    const { keywords: filenameKeywords, patterns } = extractKeywordsFromFilename(filename);
    const pathKeywords = extractKeywordsFromPath(imagePath);
    // 合并关键词（路径关键词权重较低）
    const allKeywords = [...new Set([...filenameKeywords, ...pathKeywords])];
    const pageText = `${page.title || ''} ${page.description || ''}`.toLowerCase();
    const pageType = page.type || 'content';
    let score = 50; // 基础分
    const reasons = [];
    const details = { keywordMatches: [], patternMatches: [], pathKeywordMatches: [] };
    // 1. 文件名关键词匹配（权重 40%）
    let keywordScore = 0;
    for (const keyword of filenameKeywords) {
        const kwLower = keyword.toLowerCase();
        if (pageText.includes(kwLower)) {
            keywordScore += 15;
            details.keywordMatches.push(keyword);
        }
    }
    // 2. 路径关键词匹配（权重 20%）
    let pathKeywordScore = 0;
    for (const keyword of pathKeywords) {
        const kwLower = keyword.toLowerCase();
        if (pageText.includes(kwLower) && !details.keywordMatches.includes(keyword)) {
            pathKeywordScore += 8;
            details.pathKeywordMatches.push(keyword);
        }
    }
    score = score * 0.6 + Math.min(keywordScore, 40) + Math.min(pathKeywordScore, 20);
    if (details.keywordMatches.length > 0) {
        reasons.push(`文件名匹配: ${details.keywordMatches.join(', ')}`);
    }
    if (details.pathKeywordMatches.length > 0) {
        reasons.push(`路径匹配: ${details.pathKeywordMatches.join(', ')}`);
    }
    // 3. 页面类型匹配（权重 30%）
    const prefs = PAGE_IMAGE_PREFERENCES[pageType] || PAGE_IMAGE_PREFERENCES.content;
    // 正向模式匹配
    for (const [patternName, isMatch] of Object.entries(patterns)) {
        if (isMatch) {
            // 检查是否匹配页面类型的偏好
            const patternKey = patternName.replace('is', '').toLowerCase();
            if (prefs.keywords.some(k => k.toLowerCase().includes(patternKey))) {
                score += 15;
                reasons.push(`类型匹配: ${patternKey}`);
                details.patternMatches.push(patternKey);
            }
            // 检查是否应该避免
            if (prefs.avoidKeywords.some(k => k.toLowerCase().includes(patternKey))) {
                score -= 20;
                reasons.push(`类型不匹配: ${patternKey}`);
            }
        }
    }
    // 4. 文件名与标题直接匹配（权重 20%）
    const cleanName = filename.replace(/\.[^.]+$/, '').toLowerCase();
    const titleLower = (page.title || '').toLowerCase();
    if (titleLower && cleanName.includes(titleLower.substring(0, Math.min(titleLower.length, 10)))) {
        score += 20;
        reasons.push('文件名与标题匹配');
    }
    // 5. 序号匹配（如 P1_cover.jpg 对应第1页）
    const pageNumMatch = filename.match(/P(\d+)|page(\d+)|第(\d+)/i);
    if (pageNumMatch && page.pageNum) {
        const filePageNum = parseInt(pageNumMatch[1] || pageNumMatch[2] || pageNumMatch[3]);
        if (filePageNum === page.pageNum) {
            score += 25;
            reasons.push(`页码匹配: P${filePageNum}`);
        }
        else {
            score -= 15;
            reasons.push(`页码不匹配: 文件P${filePageNum} vs 页面P${page.pageNum}`);
        }
    }
    // 确保分数在 0-100 范围内
    score = Math.max(0, Math.min(100, score));
    return {
        score,
        reason: reasons.length > 0 ? reasons.join('; ') : '无特殊匹配',
        details
    };
}
/**
 * 对多个本地图片按相关性排序
 *
 * @param {Array<string>} imagePaths - 图片路径数组
  * @param {Object} page - 页面信息
 * @param {Object} deduplicator - 可选，跨页面去重器
 * @returns {Array<Object>} - 排序后的图片信息数组
 */
export function sortLocalImagesByRelevance(imagePaths, page, deduplicator = null) {
    const scored = imagePaths.map(path => {
        const relevance = validateLocalImageRelevance(path, page);
        const info = getLocalImageInfo(path);
        // 如果图片已被其他页面使用，大幅降低分数
        let finalScore = relevance.score;
        let usedInOtherPage = false;
        if (deduplicator && deduplicator.isUsed(path)) {
            usedInOtherPage = true;
            finalScore = 0; // 直接设为0，表示不可用
        }
        return {
            path,
            filename: basename(path),
            score: finalScore,
            originalScore: relevance.score,
            relevance,
            info,
            recommended: finalScore >= 60,
            usedInOtherPage
        };
    });
    // 按分数降序排序
    scored.sort((a, b) => b.score - a.score);
    // 输出排序结果
    console.log(`[LocalImage] Sorted ${scored.length} images by relevance:`);
    scored.forEach((item, i) => {
        let status = '○';
        if (item.usedInOtherPage) {
            status = '✗'; // 已被使用
        }
        else if (item.recommended) {
            status = '✓'; // 推荐
        }
        const usedInfo = item.usedInOtherPage ? ' [ALREADY USED]' : '';
        console.log(`  ${status} [${i + 1}] ${item.filename} (score: ${item.score}${usedInfo}, ${item.relevance.reason})`);
    });
    return scored;
}
/**
 * 验证图片尺寸是否适合 PPT
 *
 * @param {number} width - 图片宽度
 * @param {number} height - 图片高度
 * @param {string} pageType - 页面类型
 * @returns {Object} - { quality, issues, recommendation }
 */
export function validateImageDimensions(width, height, pageType = 'content') {
    const issues = [];
    let quality = 'good';
    const recommendations = [];
    // PPT 标准尺寸: 1280x720 (16:9)
    const targetRatio = 16 / 9;
    const actualRatio = width / height;
    // 检查分辨率
    if (width < 640 || height < 360) {
        issues.push(`分辨率过低 (${width}x${height})，可能模糊`);
        quality = 'low';
        recommendations.push('建议使用至少 1280x720 的图片');
    }
    else if (width >= 1920 && height >= 1080) {
        quality = 'high';
    }
    else if (width >= 1280 && height >= 720) {
        quality = 'good';
    }
    // 检查宽高比
    const ratioDiff = Math.abs(actualRatio - targetRatio) / targetRatio;
    if (ratioDiff > 0.3) {
        issues.push(`宽高比 ${actualRatio.toFixed(2)} 与 PPT 标准 16:9 差异较大`);
        if (actualRatio > 2) {
            recommendations.push('超宽图片，建议裁剪或使用背景布局');
        }
        else if (actualRatio < 0.8) {
            recommendations.push('竖长图片，建议使用左右分栏布局');
        }
    }
    // 根据页面类型检查
    const prefs = PAGE_IMAGE_PREFERENCES[pageType] || PAGE_IMAGE_PREFERENCES.content;
    if (prefs.minResolution) {
        if (width < prefs.minResolution.width || height < prefs.minResolution.height) {
            issues.push(`不满足 ${pageType} 页面最小分辨率要求 (${prefs.minResolution.width}x${prefs.minResolution.height})`);
        }
    }
    return {
        quality,
        issues,
        recommendations,
        width,
        height,
        ratio: actualRatio,
        isSuitable: issues.length === 0
    };
}
/**
 * 获取推荐的图片命名规范
 *
 * @returns {Object} - 命名规范说明
 */
export function getNamingGuidelines() {
    return {
        recommendedFormats: [
            'P{页码}_{描述}.{扩展名}', // 例: P1_cover.jpg, P2_team.jpg
            '{页面类型}_{描述}.{扩展名}', // 例: cover_科技.jpg, team_核心.jpg
            '{关键词}_{序号}.{扩展名}', // 例: 产品_01.jpg, 团队_02.jpg
        ],
        examples: {
            cover: ['P1_cover.jpg', 'cover_科技主题.jpg', 'bg_hero.png'],
            team: ['P3_team.jpg', 'team_核心成员.jpg', 'staff_01.png'],
            product: ['P5_product.jpg', 'product_主推.jpg', '设备_展示.png'],
            content: ['P4_案例.jpg', '案例_客户A.jpg', 'demo_01.png'],
            final: ['P8_thank.jpg', 'final_联系方式.jpg', 'end_contact.png']
        },
        avoidPatterns: [
            '避免使用纯数字命名 (如 001.jpg)',
            '避免使用特殊字符 (如 @#$%)',
            '避免使用过长的文件名 (建议 < 50 字符)',
            '避免使用空格 (建议用下划线或连字符替代)'
        ],
        supportedExtensions: SUPPORTED_EXTENSIONS,
        maxSize: `${MAX_FILE_SIZE / 1024 / 1024}MB`
    };
}
export default {
    isLocalImagePath,
    normalizeLocalPath,
    getLocalImageInfo,
    localImageToDataUrl,
    copyLocalImageToOutput,
    processLocalImage,
    processLocalImages,
    extractLocalImagePaths,
    createImageMapEntry,
    extractKeywordsFromFilename,
    extractKeywordsFromPath,
    validateLocalImageRelevance,
    sortLocalImagesByRelevance,
    validateImageDimensions,
    getNamingGuidelines,
    SUPPORTED_EXTENSIONS,
    MIME_TYPES,
    MAX_FILE_SIZE,
    PAGE_IMAGE_PREFERENCES
};
