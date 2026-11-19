/**
 * 相关性评分引擎 V2
 *
 * 优化点：
 * 1. 语义匹配（同义词、近义词）
 * 2. 场景匹配
 * 3. 多轮匹配机制
 * 4. 图片质量评估
 * 5. 配图建议智能解析
 */
import { basename } from 'node:path';
// ========== 语义匹配配置 ==========
/**
 * 同义词组（关键词 → 同义词列表）
 */
const SYNONYM_GROUPS = {
    'AI': ['人工智能', '机器学习', '深度学习', '大模型', 'LLM', 'GPT', '智能'],
    '团队': ['成员', '员工', '人员', '组织', '团队', '队伍', '小组'],
    '产品': ['商品', '设备', '方案', '解决方案', '系统', '平台'],
    '数据': ['统计', '指标', '数值', '分析', '报表', '报告'],
    '市场': ['行业', '领域', '赛道', '市场', '商业'],
    '技术': ['科技', '技术', '研发', '开发', '工程'],
    '客户': ['用户', '客户', '消费者', '受众', '群体'],
    '增长': ['增长', '提升', '发展', '扩张', '进步'],
    '创新': ['创新', '革新', '突破', '变革', '升级'],
    '战略': ['战略', '策略', '规划', '布局', '方向'],
    '案例': ['案例', '实例', '示例', '实践', '经验'],
    '流程': ['流程', '步骤', '环节', '阶段', '路径'],
    '趋势': ['趋势', '动向', '方向', '走向', '变化'],
    '优势': ['优势', '特点', '特色', '亮点', '强项'],
    '挑战': ['挑战', '问题', '难点', '困境', '障碍'],
    '未来': ['未来', '前景', '展望', '愿景', '规划'],
    '城市': ['城市', '都市', '地区', '区域', '地方'],
    '企业': ['企业', '公司', '机构', '组织', '单位'],
    '服务': ['服务', '业务', '功能', '能力', '支持'],
    '价值': ['价值', '意义', '作用', '贡献', '效益']
};
/**
 * 反向索引：每个词 → 所属同义词组的主词
 */
const SYNONYM_INDEX = {};
for (const [mainWord, synonyms] of Object.entries(SYNONYM_GROUPS)) {
    SYNONYM_INDEX[mainWord.toLowerCase()] = mainWord;
    for (const syn of synonyms) {
        SYNONYM_INDEX[syn.toLowerCase()] = mainWord;
    }
}
/**
 * 场景-图片类型映射
 */
const SCENE_IMAGE_MAP = {
    '城市宣传': ['地标', '天际线', '景点', '夜景', '建筑', '城市', '风景'],
    '产品发布': ['产品', '设备', '特写', '展示', '外观', '细节'],
    '团队介绍': ['人物', '团队', '合影', '办公', '员工', '成员'],
    '数据分析': ['图表', '仪表盘', '趋势', '对比', '数据', '统计'],
    '案例展示': ['案例', '现场', '实景', '应用', '效果', '成果'],
    '技术分享': ['架构', '流程', '代码', '技术', '原理', '结构'],
    '战略规划': ['愿景', '目标', '路线', '规划', '方向', '蓝图'],
    '市场分析': ['市场', '竞争', '份额', '规模', '增长', '趋势']
};
/**
 * 页面类型-图片需求配置
 */
const PAGE_IMAGE_RULES = {
    cover: {
        needImage: true,
        count: 1,
        type: 'background',
        reason: '封面必须有背景图',
        quality: { minWidth: 1920, minHeight: 1080 }
    },
    chapter: {
        needImage: true,
        count: 1,
        type: 'theme',
        reason: '章节页需要主题图',
        quality: { minWidth: 1280, minHeight: 720 }
    },
    team: {
        needImage: true,
        count: 1,
        type: 'portrait',
        reason: '团队介绍需要人物照',
        quality: { minWidth: 800, minHeight: 800 }
    },
    product: {
        needImage: true,
        count: 2,
        type: 'product',
        reason: '产品展示需要产品图',
        quality: { minWidth: 1200, minHeight: 1200 }
    },
    case: {
        needImage: true,
        count: 2,
        type: 'case',
        reason: '案例展示需要案例图',
        quality: { minWidth: 800, minHeight: 600 }
    },
    content: {
        needImage: false,
        count: 0,
        type: 'illustration',
        reason: '内容页可选配图',
        quality: { minWidth: 640, minHeight: 480 }
    },
    chart: {
        needImage: false,
        count: 0,
        type: null,
        reason: '数据图表页，优先图表',
        quality: null
    },
    flow: {
        needImage: false,
        count: 0,
        type: null,
        reason: '流程图页，优先绘制',
        quality: null
    },
    final: {
        needImage: false,
        count: 0,
        type: null,
        reason: '结束页可选图片',
        quality: null
    }
};
// ========== 语义匹配函数 ==========
/**
 * 语义匹配：检查关键词是否与文本匹配（支持同义词）
 *
 * @param {string} keyword - 关键词
 * @param {string} text - 目标文本
 * @returns {Object} - { matched: boolean, score: number, matchedWord: string }
 */
export function semanticMatch(keyword, text) {
    const kwLower = keyword.toLowerCase();
    const textLower = text.toLowerCase();
    // 1. 直接匹配
    if (textLower.includes(kwLower)) {
        return { matched: true, score: 1.0, matchedWord: keyword, type: 'exact' };
    }
    // 2. 同义词匹配
    const mainWord = SYNONYM_INDEX[kwLower];
    if (mainWord) {
        const synonyms = SYNONYM_GROUPS[mainWord] || [];
        for (const syn of synonyms) {
            if (textLower.includes(syn.toLowerCase())) {
                return { matched: true, score: 0.8, matchedWord: syn, type: 'synonym' };
            }
        }
    }
    // 3. 部分匹配（要求 ≥3 字连续公共子串，弱信号，低分）
    if (kwLower.length >= 3) {
        for (let len = kwLower.length; len >= 3; len--) {
            for (let i = 0; i + len <= kwLower.length; i++) {
                const sub = kwLower.substring(i, i + len);
                if (textLower.includes(sub)) {
                    return { matched: true, score: 0.3, matchedWord: sub, type: 'partial' };
                }
            }
        }
    }
    return { matched: false, score: 0, matchedWord: null, type: null };
}
/**
 * 批量语义匹配
 *
 * @param {string[]} keywords - 关键词数组
 * @param {string} text - 目标文本
 * @returns {Object} - { matches: [], totalScore: number }
 */
export function batchSemanticMatch(keywords, text) {
    const matches = [];
    let totalScore = 0;
    for (const keyword of keywords) {
        const result = semanticMatch(keyword, text);
        if (result.matched) {
            matches.push({
                keyword,
                matchedWord: result.matchedWord,
                score: result.score,
                type: result.type
            });
            totalScore += result.score;
        }
    }
    return { matches, totalScore };
}
// ========== 场景识别 ==========
/**
 * 识别页面场景
 *
 * @param {string} title - 页面标题
 * @param {string} description - 页面描述
 * @returns {string} - 场景名称
 */
export function detectScene(title, description) {
    const text = `${title} ${description}`.toLowerCase();
    const sceneKeywords = {
        '城市宣传': ['城市', '旅游', '景点', '地标', '形象', '宣传', '文旅'],
        '产品发布': ['产品', '发布', '新品', '功能', '特性', '介绍'],
        '团队介绍': ['团队', '成员', '员工', '组织', '人物', '介绍'],
        '数据分析': ['数据', '分析', '统计', '指标', '报表', '趋势'],
        '案例展示': ['案例', '实例', '实践', '应用', '效果', '成果'],
        '技术分享': ['技术', '原理', '架构', '实现', '方案', '开发'],
        '战略规划': ['战略', '规划', '目标', '愿景', '方向', '布局'],
        '市场分析': ['市场', '行业', '竞争', '份额', '规模', '分析']
    };
    for (const [scene, keywords] of Object.entries(sceneKeywords)) {
        for (const kw of keywords) {
            if (text.includes(kw)) {
                return scene;
            }
        }
    }
    return 'content';
}
/**
 * 场景匹配：检查图片描述是否匹配页面场景
 *
 * @param {string} imageDescription - 图片描述
 * @param {string} scene - 页面场景
 * @returns {Object} - { matched: boolean, score: number, matchedElements: [] }
 */
export function sceneMatch(imageDescription, scene) {
    const descLower = imageDescription.toLowerCase();
    const sceneElements = SCENE_IMAGE_MAP[scene] || [];
    const matchedElements = [];
    for (const element of sceneElements) {
        if (descLower.includes(element.toLowerCase())) {
            matchedElements.push(element);
        }
    }
    if (matchedElements.length === 0) {
        return { matched: false, score: 0, matchedElements: [] };
    }
    // 匹配比例作为分数
    const score = matchedElements.length / sceneElements.length;
    return { matched: true, score, matchedElements };
}
// ========== 图片质量评估 ==========
/**
 * 评估图片质量
 *
 * @param {Object} image - 图片信息 { width, height, size }
 * @param {string} usageType - 用途类型 (background/content/icon/product)
 * @returns {Object} - { score, issues, recommendation }
 */
export function evaluateImageQuality(image, usageType = 'content') {
    const { width = 0, height = 0, size = 0 } = image;
    const issues = [];
    const recommendations = [];
    // 用途决定质量要求
    const QUALITY_REQUIREMENTS = {
        background: { minWidth: 1920, minHeight: 1080, minSize: 300 * 1024, ratio: 16 / 9 },
        content: { minWidth: 800, minHeight: 600, minSize: 100 * 1024, ratio: 4 / 3 },
        icon: { minWidth: 64, minHeight: 64, minSize: 5 * 1024, ratio: 1 },
        product: { minWidth: 1200, minHeight: 1200, minSize: 200 * 1024, ratio: 1 },
        portrait: { minWidth: 600, minHeight: 600, minSize: 100 * 1024, ratio: 1 }
    };
    const req = QUALITY_REQUIREMENTS[usageType] || QUALITY_REQUIREMENTS.content;
    // 1. 分辨率检查
    let resolutionScore = 1;
    if (width < req.minWidth || height < req.minHeight) {
        resolutionScore = Math.min(width / req.minWidth, height / req.minHeight);
        issues.push(`分辨率不足: ${width}x${height} < ${req.minWidth}x${req.minHeight}`);
        recommendations.push(`建议使用至少 ${req.minWidth}x${req.minHeight} 的图片`);
    }
    // 2. 文件大小检查
    let sizeScore = 1;
    if (size < req.minSize) {
        sizeScore = size / req.minSize;
        issues.push(`文件过小: ${(size / 1024).toFixed(1)}KB，可能压缩过度`);
    }
    // 3. 宽高比检查
    let ratioScore = 1;
    if (width > 0 && height > 0 && req.ratio) {
        const actualRatio = width / height;
        const ratioDiff = Math.abs(actualRatio - req.ratio) / req.ratio;
        ratioScore = Math.max(0, 1 - ratioDiff);
        if (ratioDiff > 0.3) {
            issues.push(`宽高比 ${actualRatio.toFixed(2)} 与理想比例 ${req.ratio.toFixed(2)} 差异较大`);
        }
    }
    // 综合评分
    const score = resolutionScore * 0.5 + sizeScore * 0.3 + ratioScore * 0.2;
    return {
        score,
        issues,
        recommendations,
        details: { resolutionScore, sizeScore, ratioScore }
    };
}
// ========== 综合相关性评分 ==========
/**
 * 计算图片与页面的综合相关性
 *
 * @param {Object} image - 图片信息
 * @param {Object} page - 页面信息
 * @param {string[]} [pageKeywords] - 可选，Step 0 提取的关键词（推荐）
 * @returns {Object} - 评分结果
 */
export function calculateRelevance(image, page, pageKeywords) {
    const result = {
        score: 0,
        breakdown: {},
        matchedKeywords: [],
        matchedScene: null,
        qualityScore: 1,
        reasons: []
    };
    const pageText = `${page.title || ''} ${page.description || ''}`.toLowerCase();
    const imageDesc = (image.description || '').toLowerCase();
    const imagePath = (image.path || '').toLowerCase();
    // 1. 语义匹配（权重 40%）
    // 优先使用传入的 pageKeywords（来自 Step 0），否则降级为从页面文本提取
    const keywords = pageKeywords || page.keywords || extractPageKeywords(page);
    const semanticResult = batchSemanticMatch(keywords, imageDesc + ' ' + imagePath);
    result.breakdown.semantic = {
        score: Math.min(semanticResult.totalScore * 10, 40),
        matches: semanticResult.matches
    };
    result.matchedKeywords = semanticResult.matches.map(m => m.matchedWord);
    if (semanticResult.matches.length > 0) {
        result.reasons.push(`语义匹配: ${semanticResult.matches.map(m => `${m.keyword}→${m.matchedWord}`).join(', ')}`);
    }
    // 2. 场景匹配（权重 30%）
    const scene = detectScene(page.title, page.description);
    const sceneResult = sceneMatch(imageDesc, scene);
    result.breakdown.scene = {
        score: sceneResult.matched ? sceneResult.score * 30 : 0,
        scene,
        matchedElements: sceneResult.matchedElements
    };
    if (sceneResult.matched) {
        result.matchedScene = scene;
        result.reasons.push(`场景匹配: ${scene} (${sceneResult.matchedElements.join(', ')})`);
    }
    // 3. 页码匹配（权重 20%）
    const pageNumScore = calculatePageNumScore(image.filename || image.path, page.pageNum);
    result.breakdown.pageNum = pageNumScore;
    if (pageNumScore.score > 0) {
        result.reasons.push(pageNumScore.reason);
    }
    // 4. 图片质量（权重 10%）
    const pageType = page.type || 'content';
    const pageRule = PAGE_IMAGE_RULES[pageType] || PAGE_IMAGE_RULES.content;
    const usageType = pageRule.type || 'content';
    const qualityResult = evaluateImageQuality(image, usageType);
    result.breakdown.quality = qualityResult;
    result.qualityScore = qualityResult.score;
    if (qualityResult.issues.length > 0) {
        result.reasons.push(`质量问题: ${qualityResult.issues[0]}`);
    }
    // 5. 计算总分
    result.score =
        result.breakdown.semantic.score +
            result.breakdown.scene.score +
            result.breakdown.pageNum.score +
            qualityResult.score * 10;
    // 确保分数在 0-100 范围内
    result.score = Math.max(0, Math.min(100, result.score));
    return result;
}
/**
 * 计算页码匹配分数
 */
function calculatePageNumScore(filename, pageNum) {
    if (!filename || !pageNum) {
        return { score: 0, reason: '无页码信息' };
    }
    // 页码只能来自文件名本身，不能让父目录中的 p7/page2 等随机片段影响评分。
    const imageFilename = basename(filename);
    const pageNumMatch = imageFilename.match(/P(\d+)|page(\d+)|第(\d+)/i);
    if (!pageNumMatch) {
        return { score: 5, reason: '无页码标识，通用图片' };
    }
    const filePageNum = parseInt(pageNumMatch[1] || pageNumMatch[2] || pageNumMatch[3]);
    // 精确匹配
    if (filePageNum === pageNum) {
        return { score: 20, reason: `页码精确匹配: P${filePageNum}` };
    }
    // 相邻页面
    if (Math.abs(filePageNum - pageNum) <= 1) {
        return { score: 10, reason: `相邻页面: P${filePageNum} ≈ P${pageNum}` };
    }
    // 不匹配
    return { score: -5, reason: `页码不匹配: P${filePageNum} ≠ P${pageNum}` };
}
/**
 * 提取页面关键词
 */
function extractPageKeywords(page) {
    const keywords = [];
    const text = `${page.title || ''} ${page.description || ''}`;
    // 1. 引号内容
    const quotedPattern = /[""「」『』]([^""「」『』]+)[""「」『』]/g;
    let match;
    while ((match = quotedPattern.exec(text)) !== null) {
        keywords.push(match[1].trim());
    }
    // 2. 加粗内容
    const boldPattern = /\*\*([^*]+)\*\*/g;
    while ((match = boldPattern.exec(text)) !== null) {
        const word = match[1].trim();
        if (word.length <= 15 && !word.includes('。')) {
            keywords.push(word);
        }
    }
    // 3. 标题分词
    const titleWords = (page.title || '').split(/[：:，,、\s\-—]+/).filter(w => w.length > 1);
    keywords.push(...titleWords);
    return [...new Set(keywords)];
}
// ========== 导出 ==========
export { SYNONYM_GROUPS, SYNONYM_INDEX, SCENE_IMAGE_MAP, PAGE_IMAGE_RULES };
