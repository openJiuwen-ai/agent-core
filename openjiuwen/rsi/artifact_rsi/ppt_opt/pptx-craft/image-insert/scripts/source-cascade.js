/**
 * Pure helpers for source gating and AI image generation budgets.
 */
import { IMAGEGEN_CONFIG } from './image-config.js';
/** Default image sources. Preserve the current local-only image intent. */
export const DEFAULT_IMAGE_SOURCES = ['local'];
/** Fixed source priority for sources explicitly enabled by the caller. */
export const IMAGE_SOURCE_PRIORITY = ['local', 'wikimedia', 'ai'];
/** Network source gate. */
export function networkEnabled(imageSources) {
    // Revisit when a supported network image provider is available.
    return false;
}
/** Wikimedia Commons is enabled only when explicitly requested. */
export function wikimediaRequested(imageSources) {
    return Array.isArray(imageSources) && imageSources.includes('wikimedia');
}
/** AI is enabled only when requested and supported. */
export function aiEnabled(imageSources, imagegenSupported) {
    return Array.isArray(imageSources) && imageSources.includes('ai') && imagegenSupported === true;
}
/**
 * Filter unsupported image sources and normalize the enabled source priority.
 * @param {string[]} imageSources
 * @returns {string[]}
 */
export function filterEnabledSources(imageSources) {
    if (!Array.isArray(imageSources))
        return [];
    const requested = new Set(imageSources);
    return IMAGE_SOURCE_PRIORITY.filter(source => requested.has(source));
}
/**
 * Apply per-page/deck budgets while preserving the matching per-image slots.
 * @param {{page:number,gap:number,slots?:object[],keywords:string[],usage:string,userPrompt?:string,imageStyle?:string,colorTone?:string,avoid?:string[],requirementSource?:string}[]} pageGaps
 * @param {{maxPerDeck:number,maxPerPage:number}} config
 * @returns {{page:number,count:number,slots:object[],keywords:string[],usage:string,userPrompt:string,imageStyle:string,colorTone:string,avoid:string[],requirementSource:string}[]} entries with count > 0
 */
export function planAiGeneration(pageGaps, config = IMAGEGEN_CONFIG) {
    const plan = [];
    let deckBudget = config.maxPerDeck;
    for (const g of pageGaps) {
        if (deckBudget <= 0)
            break;
        const gap = Math.max(0, g.gap || 0);
        if (gap <= 0)
            continue;
        const count = Math.min(gap, config.maxPerPage, deckBudget);
        if (count <= 0)
            continue;
        plan.push({
            page: g.page,
            count,
            slots: Array.isArray(g.slots) ? g.slots.slice(0, count) : [],
            keywords: g.keywords || [],
            usage: g.usage || 'content',
            userPrompt: g.userPrompt || '',
            imageStyle: g.imageStyle || '',
            colorTone: g.colorTone || '',
            avoid: Array.isArray(g.avoid) ? g.avoid : [],
            requirementSource: g.requirementSource || ''
        });
        deckBudget -= count;
    }
    return plan;
}
