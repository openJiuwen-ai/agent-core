# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tool images in a Responses request: each one placed with its call, and fitted to the provider.

ReActAgent shows the images of a batch of tool results in one user message after the tool
messages, and maps each image part to the call that made it (``OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA``).
The stored message keeps that layout, so Chat mode, the shown-once step and sessions saved earlier
are unaffected. Only while a request is built does each image move into its call's
``function_call_output``, as an ``[input_text, input_image]`` list, where the request plan says so.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import ImageLimits
from openjiuwen.core.foundation.llm.utils.image_fit import fit_image

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm.utils.responses_plan import ResponsesRequestPlan

# The texts ReActAgent writes around tool images.
IMAGE_LABEL_PREFIX = "Image loaded from "
_IMAGES_SUMMARY_PREFIX = "Images loaded by tool results:"


def tool_image_content(
    message: dict[str, Any],
    inputs: list[dict[str, Any]],
    plan: ResponsesRequestPlan,
) -> Optional[Any]:
    """The content to send for the user message ``message``; None when none of it is left.

    A message without the call-id key is returned unchanged. In one with it, every tool image is
    fitted to the rules row's ``image_limits``. Where tool images go inside, an image whose call
    output is already in ``inputs`` moves there with its label, and the summary of all images is
    dropped. An image whose call output isn't in this request (trimmed from the window, say) stays.
    """
    content = message.get("content")
    metadata = message.get("metadata")
    call_ids = metadata.get(OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA) if isinstance(metadata, dict) else None
    if not isinstance(call_ids, dict) or not isinstance(content, list):
        return content

    outputs = _call_outputs(inputs) if _images_inside(plan) else {}
    kept: list[tuple[int, Any]] = []
    moved = False
    for index, part in enumerate(content):
        call_id = call_ids.get(str(index))
        if call_id is None:
            kept.append((index, part))
            continue
        if isinstance(part, dict) and part.get("type") == "image":
            image = agent_image_part(part)
            if image is None:
                kept.append((index, part))
                continue
            part = {"type": "image_url", "image_url": image["image_url"]}
        part = _fitted(part, plan.rules.image_limits)
        output = outputs.get(call_id)
        is_note = isinstance(part, dict) and part.get("type") == "text"
        if output is None or not (is_note or _image_url(part)):
            kept.append((index, part))
            continue
        has_label = kept and kept[-1][0] == index - 1 and _starts_with(kept[-1][1], IMAGE_LABEL_PREFIX)
        _add_to_output(output, kept.pop()[1] if has_label else None, part)
        moved = True
    parts = [part for _, part in kept if not (moved and _starts_with(part, _IMAGES_SUMMARY_PREFIX))]
    return parts or None


def has_tool_images(messages: Any) -> bool:
    """Whether ``messages`` hold a picture message with tool images (one with the call-id map)."""
    if not isinstance(messages, list):
        return False
    for message in messages:
        metadata = message.get("metadata") if isinstance(message, dict) else getattr(message, "metadata", None)
        if isinstance(metadata, dict) and metadata.get(OPENJIUWEN_TOOL_IMAGE_CALL_IDS_METADATA):
            return True
    return False


def _images_inside(plan: ResponsesRequestPlan) -> bool:
    placement = plan.options.tool_image_placement
    return placement == "inside" or (placement == "auto" and plan.rules.tool_result_images)


def _call_outputs(inputs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        str(item["call_id"]): item
        for item in inputs
        if isinstance(item, dict) and item.get("type") == "function_call_output" and item.get("call_id")
    }


def agent_image_part(part: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Convert agent-core's ``{"type": "image", ...}`` part to a Responses ``input_image`` part.

    The image is ``data_url``, or a ``source`` dict of type ``base64`` (``media_type`` and ``data``)
    or ``url``. Without a usable image the part is dropped.
    """
    image_url = part.get("data_url")
    source = part.get("source")
    if not image_url and isinstance(source, dict):
        if source.get("type") == "base64" and source.get("media_type") and source.get("data"):
            image_url = f"data:{source['media_type']};base64,{source['data']}"
        elif source.get("type") == "url":
            image_url = source.get("url")
    if not isinstance(image_url, str) or not image_url:
        return None
    return {"type": "input_image", "image_url": image_url}


def _fitted(part: Any, limits: Optional[ImageLimits]) -> Any:
    """``part`` with its image fitted to ``limits``, or a text note in its place."""
    url = _image_url(part)
    if limits is None or not url.startswith("data:"):
        return part
    fit = fit_image(url, limits)
    if fit.note is not None:
        return {"type": "text", "text": fit.note}
    if fit.data_url == url:
        return part
    image_url = part["image_url"]
    fitted = {**image_url, "url": fit.data_url} if isinstance(image_url, dict) else fit.data_url
    return {"type": "image_url", "image_url": fitted}


def _add_to_output(output: dict[str, Any], label: Any, part: Any) -> None:
    """Append ``label`` and ``part`` to a ``function_call_output``, turning a text output into a list."""
    value = output.get("output")
    if not isinstance(value, list):
        value = [{"type": "input_text", "text": str(value)}] if value else []
        output["output"] = value
    if label is not None:
        value.append({"type": "input_text", "text": label["text"]})
    url = _image_url(part)
    if not url:
        # A note in the image's place: one from fitting, or the shown-once note.
        value.append({"type": "input_text", "text": str(part.get("text") or "") if isinstance(part, dict) else ""})
        return
    image: dict[str, Any] = {"type": "input_image", "image_url": url}
    detail = part["image_url"].get("detail") if isinstance(part["image_url"], dict) else None
    if detail:
        image["detail"] = detail
    value.append(image)


def _image_url(part: Any) -> str:
    """The URL of a Chat-style ``image_url`` part; empty for any other part."""
    if not isinstance(part, dict) or part.get("type") != "image_url":
        return ""
    image_url = part.get("image_url")
    url = image_url.get("url") if isinstance(image_url, dict) else image_url
    return url if isinstance(url, str) else ""


def _starts_with(part: Any, prefix: str) -> bool:
    return isinstance(part, dict) and part.get("type") == "text" and str(part.get("text") or "").startswith(prefix)
