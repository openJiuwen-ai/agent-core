/**
 * Build a cost-capped AI image plan after local assets have claimed page slots.
 * Usage: node ai-plan.js <output_dir> <sources_csv>
 * sources_csv is the comma-separated image source list, for example local,ai.
 * ai_plan.json carries both the legacy count and the remaining per-image slots.
 */
import { readFileSync, writeFileSync, existsSync } from 'fs';
import { isAbsolute, join, resolve } from 'path';
import { getImageGenSupported, IMAGEGEN_CONFIG } from './image-config.js';
import { aiEnabled, planAiGeneration, filterEnabledSources } from './source-cascade.js';
import { usageForPage } from './image-validator.js';
function normalizeSlot(raw, index, page, pageUsage) {
    const slot = raw && typeof raw === 'object' ? raw : {};
    const keywords = Array.isArray(slot.keywords) && slot.keywords.length > 0
        ? slot.keywords
        : (Array.isArray(page.keywords) ? page.keywords : []);
    return {
        slotId: slot.slotId || `image-${index + 1}`,
        usage: slot.usage || pageUsage,
        targetAspectRatio: slot.targetAspectRatio || slot.aspectRatio || (pageUsage === 'cover' ? '16:9' : '4:3'),
        targetWidth: Number.isFinite(Number(slot.targetWidth)) && Number(slot.targetWidth) > 0 ? Number(slot.targetWidth) : undefined,
        targetHeight: Number.isFinite(Number(slot.targetHeight)) && Number(slot.targetHeight) > 0 ? Number(slot.targetHeight) : undefined,
        fit: slot.fit === 'contain' ? 'contain' : 'cover',
        subjectPosition: slot.subjectPosition || 'center',
        prompt: slot.prompt || page.userPrompt || page.content || '',
        keywords
    };
}
function assignedImageExists(image, outputDir) {
    const rawPath = image?.path || image?.originalPath;
    if (typeof rawPath !== 'string' || !rawPath.trim())
        return false;
    const imagePath = rawPath.replace(/["']/g, '');
    const candidates = isAbsolute(imagePath)
        ? [imagePath]
        : [resolve(outputDir, imagePath), resolve(outputDir, 'pages', imagePath)];
    return candidates.some(candidate => existsSync(candidate));
}
function remainingSlotsForPage(page, assignedImages, pageUsage) {
    const rawSlots = Array.isArray(page.imageSlots) ? page.imageSlots : [];
    const requested = page.imageMode === 'forbidden'
        ? 0
        : Math.max(0, Number.isFinite(Number(page.needCount)) ? Number(page.needCount) : rawSlots.length);
    const slots = Array.from({ length: requested }, (_, index) => normalizeSlot(rawSlots[index], index, page, pageUsage));
    const knownIds = new Set(slots.map(slot => slot.slotId));
    const claimedIds = new Set(assignedImages
        .map(image => image?.slotId)
        .filter(slotId => typeof slotId === 'string' && knownIds.has(slotId)));
    let remaining = slots.filter(slot => !claimedIds.has(slot.slotId));
    const legacyAssignments = assignedImages.filter(image => !image?.slotId).length;
    if (legacyAssignments > 0) {
        remaining = remaining.slice(Math.min(legacyAssignments, remaining.length));
    }
    return remaining;
}
function main() {
    const args = process.argv.slice(2);
    if (args.length < 2) {
        console.error('Usage: node ai-plan.js <output_dir> <sources_csv>');
        process.exit(1);
    }
    const outputDir = args[0].replace(/["']/g, '');
    const rawSources = args[1].split(',').map(s => s.trim()).filter(Boolean);
    const sources = filterEnabledSources(rawSources);
    if (sources.length !== rawSources.length) {
        console.log(`[ai-plan] filtered sources: ${rawSources.join(',')} -> ${sources.join(',')} (network disabled)`);
    }
    const planPath = join(outputDir, 'ai_plan.json');
    // 1. AI must be requested and supported by the current runtime.
    if (!aiEnabled(sources, getImageGenSupported(outputDir))) {
        writeFileSync(planPath, JSON.stringify([], null, 2));
        console.log('[ai-plan] ai disabled (not in sources or no capability) -> empty plan');
        process.exit(0);
    }
    // 2. Load page-level image requirements.
    const pageInfoPath = join(outputDir, 'page_image_info.json');
    let pages = [];
    if (existsSync(pageInfoPath)) {
        try {
            pages = JSON.parse(readFileSync(pageInfoPath, 'utf-8')).pages || [];
        }
        catch (e) {
            console.log(`[ai-plan] Failed to parse page_image_info.json: ${e.message}`);
        }
    }
    // 3. Load images already assigned by earlier sources.
    const tempPath = join(outputDir, 'temp_image_map.json');
    let tempMapRaw = {};
    if (existsSync(tempPath)) {
        try {
            tempMapRaw = JSON.parse(readFileSync(tempPath, 'utf-8'));
        }
        catch (e) {
            console.log(`[ai-plan] Failed to parse temp_image_map.json: ${e.message}`);
        }
    }
    const tempMap = tempMapRaw.pageImageMap || tempMapRaw;
    // 4. Compute gaps from per-image slots; synthesize compatible slots for legacy inputs.
    const pageGaps = pages.map(page => {
        const assignedRaw = Array.isArray(tempMap[String(page.page)]) ? tempMap[String(page.page)] : [];
        const assigned = assignedRaw.filter(image => assignedImageExists(image, outputDir));
        if (assigned.length !== assignedRaw.length) {
            console.log(`[ai-plan] page ${page.page}: ignored ${assignedRaw.length - assigned.length} stale image assignment(s)`);
        }
        const usage = usageForPage(page, page.page);
        const slots = remainingSlotsForPage(page, assigned, usage);
        return {
            page: page.page,
            gap: slots.length,
            slots,
            keywords: page.keywords || [],
            usage,
            userPrompt: page.userPrompt || page.content || '',
            imageStyle: page.imageStyle || '',
            colorTone: page.colorTone || '',
            avoid: Array.isArray(page.avoid) ? page.avoid : [],
            requirementSource: page.requirementSource || ''
        };
    });
    // 5. Apply per-page and per-deck generation budgets.
    const plan = planAiGeneration(pageGaps, IMAGEGEN_CONFIG);
    writeFileSync(planPath, JSON.stringify(plan, null, 2));
    console.log(`[ai-plan] wrote ${plan.length} pages, ${plan.reduce((sum, item) => sum + item.count, 0)} images`);
}
try {
    main();
}
catch (e) {
    console.error(`[ai-plan] Error: ${e.message}`);
    process.exit(1);
}
