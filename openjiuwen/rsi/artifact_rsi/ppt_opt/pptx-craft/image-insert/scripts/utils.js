/**
 * 公共工具模块
 * 提取自各模块的重复工具函数，统一维护
 */
import { resolve } from 'path';
/**
 * 带超时的 fetch（原分散在 image-search/image-distributor/image-accessibility 中）
 *
 * @param {string} url - 请求 URL
 * @param {Object} options - fetch 选项
 * @param {number} timeout - 超时毫秒数
 * @returns {Promise<Response>}
 */
export async function fetchWithTimeout(url, options = {}, timeout = 10000) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeout);
    try {
        const response = await fetch(url, {
            ...options,
            signal: controller.signal,
        });
        clearTimeout(timeoutId);
        return response;
    }
    catch (error) {
        clearTimeout(timeoutId);
        if (error.name === 'AbortError') {
            const timeoutError = new Error('Request timeout');
            timeoutError.code = 'TIMEOUT';
            throw timeoutError;
        }
        throw error;
    }
}
/**
 * 简单的 YAML 解析器（支持基本语法）
 * 原重复在 language-support.js 和 config-loader.js 中
 */
export function parseSimpleYaml(content) {
    const result = {};
    const lines = content.split('\n');
    const stack = [result];
    const indentStack = [-1];
    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        if (!line.trim() || line.trim().startsWith('#'))
            continue;
        const indent = line.search(/\S/);
        const trimmed = line.trim();
        if (trimmed.includes(':')) {
            const colonIndex = trimmed.indexOf(':');
            const key = trimmed.substring(0, colonIndex).trim();
            let value = trimmed.substring(colonIndex + 1).trim();
            while (indentStack.length > 1 && indent <= indentStack[indentStack.length - 1]) {
                stack.pop();
                indentStack.pop();
            }
            const current = stack[stack.length - 1];
            if (value === '' || value.startsWith('#')) {
                current[key] = {};
                stack.push(current[key]);
                indentStack.push(indent);
            }
            else if (value.startsWith('[') && value.endsWith(']')) {
                current[key] = value.slice(1, -1).split(',').map(s => s.trim().replace(/['"]/g, ''));
            }
            else if (value.startsWith("'") || value.startsWith('"')) {
                current[key] = value.slice(1, -1);
            }
            else if (value === 'true' || value === 'false') {
                current[key] = value === 'true';
            }
            else if (!isNaN(value)) {
                current[key] = Number(value);
            }
            else {
                current[key] = value;
            }
        }
        else if (trimmed.startsWith('- ')) {
            const value = trimmed.substring(2).trim();
            const current = stack[stack.length - 1];
            if (!Array.isArray(current)) {
                const parent = stack[stack.length - 2];
                const key = Object.keys(parent).find(k => parent[k] === current);
                parent[key] = [];
                stack[stack.length - 1] = parent[key];
            }
            stack[stack.length - 1].push(value.replace(/['"]/g, ''));
        }
    }
    return result;
}
/**
 * 检测文本语言（原 language-support.js 中 LanguageDetector.detectLanguage 的纯函数版本）
 *
 * @param {string} text - 待检测文本
 * @returns {string} 语言代码: 'chinese' | 'japanese' | 'korean' | 'english'
 */
export function detectLanguage(text) {
    if (!text || text.length === 0)
        return 'english';
    const totalChars = text.length;
    const chineseChars = (text.match(/[\u4e00-\u9fa5]/g) || []).length;
    if (chineseChars > totalChars * 0.3) {
        return 'chinese';
    }
    const japaneseChars = (text.match(/[\u3040-\u309f\u30a0-\u30ff]/g) || []).length;
    if (japaneseChars > totalChars * 0.1) {
        return 'japanese';
    }
    const koreanChars = (text.match(/[\uac00-\ud7af]/g) || []).length;
    if (koreanChars > totalChars * 0.1) {
        return 'korean';
    }
    return 'english';
}
/**
 * 规范化本地文件路径（原 local-image.js 中）
 *
 * 统一处理：
 * 1. file:// 协议
 * 2. Windows 反斜杠 → 正斜杠
 * 3. 冗余分隔符
 * 4. 相对路径解析
 *
 * @param {string} path - 原始路径
 * @returns {string|null} - 规范化后的路径
 */
export function normalizeLocalPath(path) {
    if (!path)
        return null;
    let normalized = path;
    // file:// 协议
    if (normalized.startsWith('file://')) {
        normalized = normalized.slice(7);
        if (normalized.startsWith('/') && normalized.length > 2 && normalized.charAt(2) === ':') {
            normalized = normalized.slice(1);
        }
    }
    // Windows 反斜杠 → 正斜杠
    normalized = normalized.replace(/\\/g, '/');
    // 去除冗余正斜杠
    normalized = normalized.replace(/([^:])\/+/g, '$1/');
    // 相对路径解析
    if (normalized.startsWith('./') || normalized.startsWith('../')) {
        try {
            normalized = resolve(process.cwd(), normalized).replace(/\\/g, '/');
        }
        catch {
            return null;
        }
    }
    if (normalized.length < 2)
        return null;
    return normalized;
}
/**
 * 并发控制类
 * 用于限制异步操作的并发数量
 */
export class ConcurrencyLimiter {
    maxConcurrent;
    running;
    queue;
    constructor(maxConcurrent) {
        this.maxConcurrent = maxConcurrent;
        this.running = 0;
        this.queue = [];
    }
    async run(fn) {
        if (this.running >= this.maxConcurrent) {
            await new Promise(resolve => this.queue.push(() => resolve()));
        }
        this.running++;
        try {
            return await fn();
        }
        finally {
            this.running--;
            if (this.queue.length > 0) {
                const next = this.queue.shift();
                next?.();
            }
        }
    }
}
