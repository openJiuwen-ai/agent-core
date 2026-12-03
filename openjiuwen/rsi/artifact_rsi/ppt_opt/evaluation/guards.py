"""ReDeck semantic and layout guards."""

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, NamedTuple

_TOKEN_RE = re.compile(r"--(?:surface|accent|ink)-[\w-]+\s*:\s*([^;}]+)", re.IGNORECASE)

_CSS_DECIMAL = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_FONT_RE = re.compile(rf"font-size\s*:\s*({_CSS_DECIMAL})px(?![\w.])", re.IGNORECASE)

_FONT_SHORTHAND_RE = re.compile(rf"font\s*:\s*[^;}}]*?(?<![\w.+-])({_CSS_DECIMAL})px\s*/", re.IGNORECASE)


class _SemanticParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.media: list[tuple[str, str, str]] = []
        self._ignored = 0
        self.structure: list[tuple] = []
        self._svg_depth = 0
        self._svg_text = None
        self._can_break_merge = False
        self._merge_break = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "br" and not attrs and self._svg_text is None:
            self._merge_break = self._can_break_merge
            return
        self._can_break_merge = False
        self._merge_break = False
        if tag in {"style", "script"}:
            self._ignored += 1
            return
        attributes = dict(attrs)
        if tag == "svg":
            self._svg_depth += 1
        if tag == "text" and self._svg_depth:
            self._svg_text = []
        layout_span = (
            tag == "tspan"
            and self._svg_text is not None
            and set(attributes)
            <= {"x", "y", "dx", "dy", "font-size", "font-family", "font-weight", "letter-spacing", "xml:space"}
        )
        if layout_span:
            if "x" in attributes or "y" in attributes or attributes.get("dy", "0") not in {"0", "0px", ""}:
                self._svg_text.append("\n")
            return
        classes = tuple(sorted((attributes.get("class") or "").split()))
        if tag not in {"style", "script"}:
            self.structure.append(
                (
                    tag,
                    classes,
                    attributes.get("id", ""),
                    attributes.get("aria-label", ""),
                    tuple(attributes.get(key, "") for key in ("role", "data-level", "data-style-role", "data-ink")),
                )
            )
        if tag in {"img", "video", "audio", "source"}:
            self.media.append((tag, attributes.get("src", ""), attributes.get("alt", "")))

    def handle_endtag(self, tag):
        if tag.lower() == "br":
            return
        self._can_break_merge = False
        self._merge_break = False
        if tag.lower() == "text" and self._svg_text is not None:
            value = " ".join("".join(self._svg_text).split())
            if value:
                self.text.append(value)
            self._svg_text = None
        if tag.lower() == "svg":
            self._svg_depth = max(0, self._svg_depth - 1)
        if tag.lower() in {"style", "script"} and self._ignored:
            self._ignored -= 1

    def handle_data(self, data):
        if not self._ignored:
            if self._svg_text is not None:
                self._svg_text.append(data)
                return
            value = " ".join(data.split())
            if value:
                if self._merge_break:
                    self.text[-1] += " " + value
                else:
                    self.text.append(value)
                self._merge_break = False
                self._can_break_merge = True


def semantic_signature(source: str) -> dict:
    parser = _SemanticParser()
    parser.feed(source)
    return {
        "visible_text": parser.text,
        "media": parser.media,
        "palette": _TOKEN_RE.findall(source),
        "structure": parser.structure,
    }


def font_sizes(source: str) -> list[float]:
    values = [float(value) for value in _FONT_RE.findall(source)]
    values.extend(float(value) for value in _FONT_SHORTHAND_RE.findall(source))
    return sorted(value for value in values if value > 0)


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) / 2


def hard_issue_count(validity: dict) -> int:
    count_fields = (
        "overflow_count",
        "text_clip_count",
        "table_cell_overflow_count",
        "text_collision_count",
        "graphic_text_collision_count",
        "connector_rule_collision_count",
        "connector_occlusion_count",
        "graphic_text_clearance_count",
        "text_clearance_count",
        "text_association_count",
        "low_contrast_count",
        "gradient_violation_count",
    )
    return sum(int(validity.get(key, 0) or 0) for key in count_fields)


def issue_counts(validity: dict) -> dict:
    raw = hard_issue_count(validity)
    style = int(validity.get("gradient_violation_count", 0) or 0)
    readability = int(validity.get("low_contrast_count", 0) or 0)
    return {
        "geometry": raw - style - readability,
        "readability": readability,
        "style_advisory": style,
        "repair_blocking": raw - style,
        "raw_total": raw,
    }


@dataclass(frozen=True)
class RepairGuardResult:
    accepted: bool
    reasons: tuple[str, ...]
    audit: dict


class _FontRule(NamedTuple):
    selector: str
    size: float


def _font_rules(source: str) -> list[_FontRule]:
    """Extract comparable explicit px font declarations by CSS selector."""
    rules = []
    css = "\n".join(re.findall(r"<style\b[^>]*>(.*?)</style\s*>", source, flags=re.IGNORECASE | re.DOTALL))
    for selector, declarations in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        selector = " ".join(selector.split())
        sizes = _FONT_RE.findall(declarations)
        sizes.extend(_FONT_SHORTHAND_RE.findall(declarations))
        for value in sizes:
            size = float(value)
            if size > 0:
                rules.append(_FontRule(selector, size))
    return rules


def font_scale_audit(original: str, candidate: str) -> dict:
    """Report aggregate and selector-matched typography changes."""
    old_fonts = font_sizes(original)
    new_fonts = font_sizes(candidate)
    old_rules = _font_rules(original)
    new_by_selector = {rule.selector: rule.size for rule in _font_rules(candidate)}
    matched: list[dict[str, Any]] = []
    for rule in old_rules:
        new_size = new_by_selector.get(rule.selector)
        if new_size is None:
            continue
        matched.append(
            {
                "selector": rule.selector,
                "before_px": rule.size,
                "after_px": new_size,
                "ratio": round(new_size / rule.size, 3),
            }
        )
    return {
        "max_ratio": round(max(new_fonts) / max(old_fonts), 3) if old_fonts and new_fonts else None,
        "median_ratio": round(_median(new_fonts) / _median(old_fonts), 3) if old_fonts and new_fonts else None,
        "largest_selector_reductions": sorted(
            (item for item in matched if item["ratio"] < 1), key=lambda item: item["ratio"]
        )[:8],
    }


def validate_repair(original: str, candidate: str) -> RepairGuardResult:
    """Check semantic safety; rendered typography must be checked before selection."""
    before = semantic_signature(original)
    after = semantic_signature(candidate)
    reasons = []
    if before["visible_text"] != after["visible_text"]:
        reasons.append("visible text changed")
    if before["media"] != after["media"]:
        reasons.append("media sources or alt text changed")
    if before["palette"] != after["palette"]:
        reasons.append("theme palette changed")
    if before["structure"] != after["structure"]:
        reasons.append("DOM structure or semantic roles changed")

    audit = font_scale_audit(original, candidate)
    audit["requires_rendered_validation"] = True
    return RepairGuardResult(not reasons, tuple(reasons), audit)
