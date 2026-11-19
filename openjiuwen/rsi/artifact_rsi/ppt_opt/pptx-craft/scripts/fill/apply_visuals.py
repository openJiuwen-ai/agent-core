#!/usr/bin/env python3
"""按 visual-plan.json 把真实图片写进占位槽。

占位图在骨架里是同一个图片部件，因此按"页面内占位图片的出现顺序"与计划里的
images 顺序一一对应（两者都来自同一份契约，顺序一致）。

用法：
  python3 apply_visuals.py --deck work.pptx --plan visual-plan.json [--dry-run]

退出码：0 全部写入；1 有槽位没有可用文件（保持占位，需补图）。
"""
import argparse
import json
import logging
import sys

from pptx import Presentation
from pptx.oxml.ns import qn

# 结果 JSON 必须留在 stdout：assemble-visuals.mjs 直接 JSON.parse(stdout)。
RESULT_LOGGER = logging.getLogger(f'{__name__}.result')
# 拦截与告警走 stderr，避免污染上面那条机器可读通道。
GUARD_LOGGER = logging.getLogger(f'{__name__}.guard')


def _configure_logging():
    """两条输出通道各挂一个 handler：stdout 只放结果，stderr 只放提示。"""
    for logger, stream in ((RESULT_LOGGER, sys.stdout), (GUARD_LOGGER, sys.stderr)):
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter('%(message)s'))
        logger.addHandler(handler)


def _unwritable_entry(page, item, reason):
    """一条"这个槽写不进去"的回执，字段顺序保持既有 JSON 契约。"""
    return {
        'outlinePage': page.get('outlinePage'),
        'slotId': item.get('slotId'),
        'reason': reason,
    }


def applied_picture_count(slide):
    """已经换成真实图片的图片数：用于识别"这页已经装配过"，而不是结构缺失。"""
    count = 0
    for pic in slide.element.iter(qn('p:pic')):
        blip = next(pic.iter(qn('a:blip')), None)
        if blip is None:
            continue
        rel = slide.part.rels.get(blip.get(qn('r:embed')))
        if rel is not None and not rel.target_part.partname.endswith('fill-placeholder.png'):
            count += 1
    return count


def placeholder_slots(slide):
    """按文档顺序收集本页占位槽：[(elementId, blips)]。

    契约与计划里的槽位身份是 elementId（cNvPr id），不是出现顺序：形状图片填充
    （p:sp + blipFill）与图片元素（p:pic）在文档里可能交错，先收 p:pic 再收 p:sp
    会把图换到相邻的另一个槽里。
    """
    slots = []
    for node in slide.element.iter():
        if node.tag not in (qn('p:pic'), qn('p:sp')):
            continue
        blips = []
        for blip in node.iter(qn('a:blip')):
            rel = slide.part.rels.get(blip.get(qn('r:embed')))
            if rel is not None and rel.target_part.partname.endswith('fill-placeholder.png'):
                blips.append(blip)
        if not blips:
            continue
        c_nv_pr = next(node.iter(qn('p:cNvPr')), None)
        element_id = c_nv_pr.get('id') if c_nv_pr is not None else None
        slots.append((element_id, blips))
    return slots


def take_slot(slots, element_id):
    """按 elementId 取槽。

    计划里给了 elementId 但页面上找不到时必须返回 None——退回"第一个剩余的槽"会把
    图换到相邻槽位，而且看起来像成功。只有计划完全没写 elementId 的旧格式才按顺序取。
    """
    key = str(element_id or '').strip()
    if key.startswith('e_'):
        key = key[2:]
    if key:
        for i, (slot_id, blips) in enumerate(slots):
            if str(slot_id) == key:
                return slots.pop(i)[1]
        return None
    return slots.pop(0)[1] if slots else None


def main():
    _configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument('--deck', required=True)
    parser.add_argument('--plan', required=True)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--allow-unbound', action='store_true',
                        help='确认当前副本未绑定编辑器；绑定会话中必须改用 replace_image')
    args = parser.parse_args()

    if not args.dry_run and not args.allow_unbound:
        GUARD_LOGGER.warning(
            '检测到本次是带外改写：编辑器绑定期间禁止用本脚本改工作副本（绑定会失效、拿不到编辑器回执）。'
            '绑定会话请改用 apply_ops 的 replace_image；确属未绑定的批量场景再加 --allow-unbound。')
        return 2
    with open(args.plan, encoding='utf-8') as fh:
        plan = json.load(fh)
    prs = Presentation(args.deck)
    slides = list(prs.slides)
    expected = plan.get('pageCount')
    if expected is not None and len(slides) != expected:
        RESULT_LOGGER.info(json.dumps({
            'deck': args.deck,
            'written': 0,
            'already': 0,
            'missing': sum(len(page.get('images', [])) for page in plan.get('pages', [])),
            'unwritable': [
                _unwritable_entry(page, item, 'deck_page_count_mismatch')
                for page in plan.get('pages', []) for item in page.get('images', [])
            ],
            'error': f'副本 {len(slides)} 页，计划 {expected} 页：先把页序执行完（删/复制/移动）再装配',
        }, indent=2))
        return 1

    missing = 0
    written = 0
    already = 0
    unwritable = []
    for page in plan.get('pages', []):
        wanted = [img for img in page.get('images', []) if img.get('file')]
        # 图表/内容框替代没有文件，由绑定会话的原生 op 落地；这里不能把它们当成缺图。
        pending_images = [
            img for img in page.get('images', [])
            if not img.get('file') and img.get('action') not in ('chart', 'content')
        ]
        if not wanted:
            missing += len(pending_images)
            for item in pending_images:
                unwritable.append(_unwritable_entry(page, item, 'no_image_file'))
            continue
        # deckIndex 是这一页在交付稿里的位置（计划页序）；templateIndex 是契约页序，
        # 复制/移动/删页之后两者不再相等，只有 deckIndex 能定位到正确的幻灯片。
        index = page.get('deckIndex', page.get('templateIndex'))
        if index is None:
            missing += len(wanted)
            for item in wanted:
                unwritable.append(_unwritable_entry(page, item, 'no_deck_index'))
            continue
        if index >= len(slides):
            # 计划的页序超出当前副本（删过页或换了副本），必须显式报出来。
            missing += len(wanted)
            for item in wanted:
                unwritable.append(_unwritable_entry(page, item, 'slide_index_out_of_range'))
            continue
        slide = slides[index]
        slots = placeholder_slots(slide)
        if not slots and applied_picture_count(slide) >= len(wanted):
            # 上一轮已经装配过，重跑时不要把它误报成"写不进去"。
            already += len(wanted)
            continue
        for item in wanted:
            blips = take_slot(slots, item.get('elementId') or item.get('slotId'))
            if blips is None:
                # 计划里有图、页面上却没有对应占位：通常是结构变了，或这页的图被当小图标删了。
                unwritable.append(_unwritable_entry(page, item, 'no_placeholder_on_slide'))
                missing += 1
                continue
            if args.dry_run:
                written += 1
                continue
            _image_part, r_id = slide.part.get_or_add_image_part(item['file'])
            for blip in blips:
                blip.set(qn('r:embed'), r_id)
            written += 1

    if not args.dry_run:
        prs.save(args.deck)
    RESULT_LOGGER.info(json.dumps({
        'deck': args.deck,
        'written': written,
        'already': already,
        'missing': missing,
        'unwritable': unwritable,
        'dryRun': args.dry_run,
    }, indent=2))
    return 1 if missing else 0


if __name__ == '__main__':
    sys.exit(main())
