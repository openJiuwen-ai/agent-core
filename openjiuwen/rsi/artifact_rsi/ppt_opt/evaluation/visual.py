"""Deterministic layout regressions and screenshot differences."""

from pathlib import Path

from PIL import Image, ImageChops


def issue_regressions(before: dict, after: dict) -> list[str]:
    """Do not trade a new issue category for fewer old findings."""
    keys = (
        "overflow_count",
        "text_clip_count",
        "text_collision_count",
        "graphic_text_collision_count",
        "table_cell_overflow_count",
        "connector_rule_collision_count",
        "connector_occlusion_count",
        "source_asset_issue_count",
        "graphic_text_clearance_count",
        "text_clearance_count",
        "text_association_count",
        "low_contrast_count",
        "gradient_violation_count",
    )
    # Collision -> clearance is a meaningful partial improvement, not a new
    # category. Count the two stages of the same spatial defect together.
    groups = [
        ("graphic_text_collision_count", "graphic_text_clearance_count"),
        ("text_collision_count", "text_clearance_count", "text_association_count"),
    ]
    grouped = {key for group in groups for key in group}
    groups.extend((key,) for key in keys if key not in grouped)
    return [
        "/".join(group)
        for group in groups
        if sum(after.get(key, 0) for key in group) > sum(before.get(key, 0) for key in group)
    ]


def visual_change_audit(before_path: Path, after_path: Path, threshold: int = 12) -> dict:
    """Measure change extent; this is a review aid, never a beauty score."""
    before = Image.open(before_path).convert("RGB")
    after = Image.open(after_path).convert("RGB")
    difference = ImageChops.difference(before, after)
    bbox = difference.getbbox()
    changed = difference.convert("L").point(lambda value: 255 if value > threshold else 0)
    changed_pixels = changed.histogram()[255]
    canvas_pixels = before.width * before.height
    bbox_ratio = 0.0
    if bbox:
        bbox_ratio = ((bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) / canvas_pixels
    return {
        "changed_pixel_ratio": round(changed_pixels / canvas_pixels, 4),
        "changed_bbox_ratio": round(bbox_ratio, 4),
        "changed_bbox": list(bbox) if bbox else None,
    }
