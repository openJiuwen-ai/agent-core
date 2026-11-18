"""ReDeck visual review and measurement helpers."""

import base64
import io
import json
import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.guards import parse_visual_review, visual_review_system_prompt
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import call_llm
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.typography import typography_audit, typography_constraints


def review_crop_box(rect: dict, width: int, height: int):
    """Clamp a contextual crop to the canvas; off-canvas findings still stay in diagnostics."""
    try:
        x, y, w, h = (float(rect[key]) for key in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in (x, y, w, h)) or w <= 0 or h <= 0:
        return None
    box = (
        max(0, math.floor(x - 110)),
        max(0, math.floor(y - 70)),
        min(width, math.ceil(x + w + 110)),
        min(height, math.ceil(y + h + 70)),
    )
    return box if box[2] > box[0] and box[3] > box[1] else None


def call_visual_review(client, model: str, original_png: Path, current_png: Path, validity: dict) -> dict:
    geometry = validity.get("text_geometry", []) + validity.get("graphic_geometry", [])
    identical = original_png.read_bytes() == current_png.read_bytes()
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "Original and CURRENT renders are identical; the single image shows both. Judge current only."
                if identical
                else "Original render, then CURRENT render. Judge current only."
            ),
        }
    ]
    seen_images = set()
    for path in (original_png, current_png):
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        if encoded in seen_images:
            continue
        seen_images.add(encoded)
        content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}})
    # Diagnostic crops retain neighboring context. They are derived only from
    # the current slide, never BAMS or a desired-result image.
    targets = []
    for key in (
        "table_cell_overflow_details",
        "connector_occlusion_details",
        "connector_rule_collision_details",
        "text_collision_details",
        "graphic_text_collision_details",
        "graphic_text_clearance_details",
        "text_clearance_details",
        "text_association_details",
    ):
        for issue in validity.get(key, []):
            target = next(
                (issue[name] for name in ("text", "label", "first") if isinstance(issue.get(name), dict)), issue
            )
            if target.get("rect"):
                targets.append(target)
    targets.extend(item for item in geometry if item.get("font_px", 0) >= 48)
    seen: set[tuple[int, int, int, int]] = set()
    with Image.open(current_png) as frame:
        for target in targets:
            box = review_crop_box(target["rect"], frame.width, frame.height)
            if box is None or box in seen or len(seen) >= 4:
                continue
            seen.add(box)
            buf = io.BytesIO()
            frame.crop(box).resize(((box[2] - box[0]) * 2, (box[3] - box[1]) * 2)).save(buf, format="PNG")
            content.append(
                {
                    "type": "text",
                    "text": f"CURRENT detail at {box}; target {target.get('selector')}. Includes surrounding context.",
                }
            )
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")},
                }
            )
    content.append(
        {"type": "text", "text": "Current text and graphic geometry:\n" + json.dumps(geometry, ensure_ascii=False)}
    )
    reference_path = original_png.with_suffix(".state.json")
    if reference_path.exists():
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import file_hash

        reference = json.loads(reference_path.read_text(encoding="utf-8"))
        if reference.get("png_sha256") != file_hash(original_png):
            raise invalid("Original typography reference does not match its image")
        original_validity = reference["validity"]
        content.append(
            {
                "type": "text",
                "text": "Immutable ORIGINAL-role typography contract and candidate audit:\n"
                + json.dumps(
                    {
                        "contract": typography_constraints(original_validity, validity),
                        "audit": typography_audit(original_validity, validity),
                    },
                    ensure_ascii=False,
                ),
            }
        )
    try:
        raw, _, _, _ = call_llm(
            client,
            model,
            visual_review_system_prompt(),
            content,
            max_output_tokens=8192,
            log_prefix=current_png.with_suffix(".visual_review"),
        )
        return parse_visual_review(
            raw, {item["selector"] for item in geometry}, require_scope=True, require_quality=True
        )
    except Exception as exc:
        # An unavailable reviewer is not a positive quality judgment.
        return {"verdict": "uncertain", "issues": [], "valid": False, "error": type(exc).__name__}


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
