/**
 * 图片处理统一配置
 */
import { existsSync, readFileSync, writeFileSync } from 'fs';
import { join } from 'path';
// ========== 进程内存变量 ==========
let _multimodalSupported = null; // null=未读取, true/false=已读取
let _imagegenSupported = null; // null=未读取, true/false=已读取
// ========== 多模态状态管理 ==========
/**
 * 设置多模态支持状态（写入内存 + 文件）
 * Main Agent 检测后调用此函数写入文件
 */
export function setMultimodalSupported(supported, outputDir) {
    _multimodalSupported = supported;
    if (outputDir) {
        const statusPath = join(outputDir, 'multimodal_status.json');
        try {
            writeFileSync(statusPath, JSON.stringify({
                supported,
                detectedAt: new Date().toISOString()
            }, null, 2));
            console.log(`[Config] Multimodal status saved to: ${statusPath}`);
        }
        catch (e) {
            console.log(`[Config] Failed to write multimodal status: ${e.message}`);
        }
    }
}
/**
 * 获取多模态支持状态（内存优先 → 文件 → 默认false）
 * 进程启动时调用，从文件读取到内存
 */
export function getMultimodalSupported(outputDir = null) {
    // 1. 内存变量优先
    if (_multimodalSupported !== null) {
        return _multimodalSupported;
    }
    // 2. 从文件读取
    if (outputDir) {
        const statusPath = join(outputDir, 'multimodal_status.json');
        if (existsSync(statusPath)) {
            try {
                const status = JSON.parse(readFileSync(statusPath, 'utf-8'));
                _multimodalSupported = status.supported;
                console.log(`[Config] Multimodal status loaded: ${_multimodalSupported}`);
                return _multimodalSupported;
            }
            catch (e) {
                console.log(`[Config] Failed to read multimodal status: ${e.message}`);
            }
        }
    }
    // 3. 默认不支持
    return false;
}
/**
 * 设置生图能力状态（写入内存 + 文件），主 agent 检测后调用
 */
export function setImageGenSupported(supported, outputDir) {
    _imagegenSupported = supported;
    if (outputDir) {
        const statusPath = join(outputDir, 'imagegen_status.json');
        try {
            writeFileSync(statusPath, JSON.stringify({ supported, detectedAt: new Date().toISOString() }, null, 2));
            console.log(`[Config] ImageGen status saved to: ${statusPath}`);
        }
        catch (e) {
            console.log(`[Config] Failed to write imagegen status: ${e.message}`);
        }
    }
}
/**
 * 获取生图能力状态（内存优先 → 文件 → 默认 false）
 */
export function getImageGenSupported(outputDir = null) {
    if (_imagegenSupported !== null)
        return _imagegenSupported;
    if (outputDir) {
        const statusPath = join(outputDir, 'imagegen_status.json');
        if (existsSync(statusPath)) {
            try {
                const status = JSON.parse(readFileSync(statusPath, 'utf-8'));
                _imagegenSupported = status.supported;
                return _imagegenSupported;
            }
            catch (e) {
                console.log(`[Config] Failed to read imagegen status: ${e.message}`);
            }
        }
    }
    return false;
}
/**
 * AI 生图成本上限（可配）
 */
export const IMAGEGEN_CONFIG = {
    maxPerDeck: 12, // 每份胶片 AI 生成总张数上限
    maxPerPage: 4 // 单页 AI 生成张数上限
};
/**
 * 确定性校验/兜底层配置（image-validator.js 消费）
 */
export const VALIDATION_CONFIG = {
    resolutionFloors: {
        cover: { minWidth: 1280, minHeight: 720 },
        content: { minWidth: 360, minHeight: 360 }
    },
    fallbackFloor: 30, // 补位相关性地板线（calculateRelevance 0–100）
    crossPageDedup: true, // 跨页去重开关
    softWarnings: {
        fileSize: { cover: 300 * 1024, content: 100 * 1024 },
        aspectRatioTolerance: 0.3
    }
};
/**
 * 封面页图片决策规则
 */
export const COVER_IMAGE_RULES = {
    requiredKeywords: [
        '发布会', '路演', '宣传', '推介', '招商', '融资',
        '产品介绍', '产品发布', '品牌', '新品',
        '活动策划', '活动方案', '庆典', '典礼', '仪式',
        '节日', '春节', '中秋', '国庆', '圣诞', '元旦',
        '校园', '毕业', '开学', '校庆',
        '文旅', '旅游', '景点', '景区', '城市',
        '年度总结', '年终', '年度汇报', '年度报告',
        '企业文化', '团队建设', '公司文化',
        '演讲', '公开课', '分享会', '分享', '讲座',
        '比赛', '答辩', '竞赛',
        '创新', '未来', '愿景', '梦想', '成长',
        '团队', '协作', '共赢', '发展', '变革',
        '精品', '高级', '精致', '高端', '品质'
    ],
    optionalKeywords: [
        '正式', '严肃', '学术', '极简', '简约',
        '报告', '研究', '论文', '技术', '工程',
        '内部', '工作汇报', '项目汇报', '进度'
    ],
};
/**
 * 图片数量计算规则（简化版：实体驱动，无系数乘法）
 *
 * 核心原则：
 * 1. 实体 ≤ 10 → needCount = 实体数量（每个实体一张图）
 * 2. 实体 > 10 → needCount = 10（默认上限）
 * 3. 网格/拼贴布局 → 可以超过10（网格16，拼贴12）
 * 4. 页面类型约束 → intro=1, agenda=0, conclusion=8
 * 5. 视觉策略约束 → 大图/全景=1
 */
export const IMAGE_COUNT_RULES = {
    // 默认上限
    defaultLimit: 10,
    // 视觉策略上限（网格和拼贴可以超过10）
    visualStrategyLimits: {
        '网格': 16, // 网格布局：最多16张（4×4）
        '拼贴': 12, // 拼贴布局：最多12张
        '卡片': 8, // 卡片布局：最多8张
        '对比': 6, // 对比布局：最多6张
        '大图': 1, // 大图布局：固定1张
        '全景': 1, // 全景布局：固定1张
        '图表': 3 // 图表布局：最多3张
    },
    // 页面类型上限
    pageTypeLimits: {
        intro: 1, // 封面：固定1张
        agenda: 0, // 目录：不需要图片
        data: 16, // 数据页：最多16张
        trend: 12, // 趋势页：最多12张
        case: 12, // 案例页：最多12张
        conclusion: 8 // 结尾页：最多8张
    }
};
/**
 * 计算图片数量（简化版）
 * @param {string} pageType - 页面类型
 * @param {number} entityCount - 实体数量
 * @param {string} visualStrategy - 视觉策略
 * @param {number} availableImages - 可用图片数量（可选）
 * @returns {Object} - { count, reason }
 */
export function calculateImageCountLimit(pageType, entityCount, visualStrategy, availableImages) {
    // 参数校验
    if (entityCount <= 0) {
        return { count: 0, reason: '实体数量为0' };
    }
    // ===== 1. 核心规则：实体驱动 =====
    let count = Math.min(entityCount, IMAGE_COUNT_RULES.defaultLimit);
    let reason = `实体驱动：${entityCount}个实体 → ${count}张`;
    // ===== 2. 视觉策略上限（网格/拼贴可超过10） =====
    const strategy = visualStrategy?.toLowerCase() || '';
    let matchedStrategy = 'default';
    for (const [keyword, limit] of Object.entries(IMAGE_COUNT_RULES.visualStrategyLimits)) {
        if (strategy.includes(keyword.toLowerCase())) {
            matchedStrategy = keyword;
            // 如果是网格或拼贴，重新计算（可以超过10）
            if (keyword === '网格' || keyword === '拼贴') {
                count = Math.min(entityCount, limit);
                reason = `实体驱动 + ${keyword}布局：${entityCount}个实体 → ${count}张`;
            }
            else {
                // 其他视觉策略，应用上限
                count = Math.min(count, limit);
                reason = `实体驱动：${entityCount}个实体 → ${Math.min(entityCount, 10)}张，${keyword}上限${limit} → ${count}张`;
            }
            break;
        }
    }
    // ===== 3. 页面类型约束 =====
    const pageLimit = IMAGE_COUNT_RULES.pageTypeLimits[pageType] || 16;
    if (count > pageLimit) {
        count = pageLimit;
        reason += `，页面类型${pageType}限制 → ${count}张`;
    }
    // ===== 4. 可用图片约束（可选） =====
    if (availableImages !== undefined && count > availableImages) {
        count = availableImages;
        reason += `，可用图片限制 → ${count}张`;
    }
    return { count: Math.max(0, count), reason };
}
/**
 * 图片过滤配置（避免 PPT 截图等）
 */
export const FILTER_CONFIG = {
    slidePatterns: [
        /slide\d*[_-]?\d*/i,
        /ppt[_-]?\d*/i,
        /page[_-]?\d*/i,
        /screenshot/i,
        /screen[_-]?shot/i,
        /capture/i,
        /文档/i,
        /截图/i,
        /幻灯片/i,
        /演示文稿/i
    ],
    slideRatios: [1.78, 1.33],
    ratioTolerance: 0.1,
    smallWidthThreshold: 1000,
    textProneSources: ['doc', 'pdf', 'slide', 'presentation']
};
/**
 * 判断封面页是否需要图片
 */
export function shouldCoverHaveImage(title, description = '') {
    const text = `${title} ${description}`.toLowerCase();
    const matchedRequired = COVER_IMAGE_RULES.requiredKeywords.filter(kw => text.includes(kw.toLowerCase()));
    if (matchedRequired.length > 0) {
        return {
            needsImage: true,
            reason: `匹配关键词: ${matchedRequired.join(', ')}`,
            confidence: 'high',
            matchedKeywords: matchedRequired
        };
    }
    const matchedOptional = COVER_IMAGE_RULES.optionalKeywords.filter(kw => text.includes(kw.toLowerCase()));
    if (matchedOptional.length > 0) {
        return {
            needsImage: false,
            reason: `正式/学术场景: ${matchedOptional.join(', ')}`,
            confidence: 'medium',
            matchedKeywords: matchedOptional
        };
    }
    return {
        needsImage: true,
        reason: '封面页默认建议有图片',
        confidence: 'low',
        matchedKeywords: []
    };
}
/**
 * 获取配置（使用实际的多模态检测结果）
 */
export function getConfig(outputDir = null) {
    return {
        vlm: {
            provider: 'agent',
            enabled: getMultimodalSupported(outputDir),
        },
        bocha: {
            useMcp: true,
        },
    };
}
export default {
    COVER_IMAGE_RULES,
    FILTER_CONFIG,
    VALIDATION_CONFIG,
    shouldCoverHaveImage,
    getConfig,
    setMultimodalSupported,
    getMultimodalSupported,
    setImageGenSupported,
    getImageGenSupported,
    IMAGEGEN_CONFIG,
};
