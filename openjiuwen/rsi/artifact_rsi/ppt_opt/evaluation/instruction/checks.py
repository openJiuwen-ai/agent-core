"""Deterministic checks for explicitly supplied machine-readable rules."""


def conflicting_count_ids(requirements):
    rules = [item for item in requirements if item.rule is not None and item.enforcement == "hard"]
    low, high = 1, float("inf")
    for item in rules:
        rule = item.rule
        low = max(low, rule.exact or rule.min or 1)
        high = min(high, rule.exact or rule.max or float("inf"))
    return {item.requirement_id for item in rules} if low > high else set()


def check_slide_count(requirement, page_ids):
    rule = requirement.rule
    count = len(page_ids)
    valid = (
        count == rule.exact
        if rule.exact is not None
        else (rule.min is None or count >= rule.min) and (rule.max is None or count <= rule.max)
    )
    return {
        "requirement_id": requirement.requirement_id,
        "status": "passed" if valid else "failed",
        "reason": f"Inspected {count} slides against explicit rule {rule.model_dump(exclude_none=True)}",
        "evidence": {"affected_slides": [], "inspected_slide_ids": page_ids, "object_refs": [], "image_slide_ids": []},
        "suggestion": "Adjust the slide count to match the requested rule" if not valid else "",
    }
