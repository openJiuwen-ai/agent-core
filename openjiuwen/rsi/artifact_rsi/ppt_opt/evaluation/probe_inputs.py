"""Read and scope the shared fixed and dynamic probe evidence."""

import json
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation._source.modules.source_store.anchored_doc import (
    AnchoredDocumentBuilder,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import APPROVED_CONTEXT_FILE
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import file_hash

PROBE_INPUT_VERSION = "shared_html_review_v2"


def verify_inputs(request):
    source_dir = Path(request["source_dir"])
    for filename, expected in request["source_hashes"].items():
        if file_hash(source_dir / filename) != expected:
            raise invalid(f"Source hash mismatch: {filename}")
    for page in request["pages"]:
        if file_hash(page["source"]) != page["html_sha256"] or file_hash(page["png"]) != page["png_sha256"]:
            raise invalid(f"Page changed during evaluation: {page['slide_id']}")


def read_sources(request):
    """Load the source evidence and the separately labeled coverage reference."""
    directory = Path(request["source_dir"])
    approved = {}
    if APPROVED_CONTEXT_FILE in request["source_hashes"]:
        approved = json.loads((directory / APPROVED_CONTEXT_FILE).read_text(encoding="utf-8"))
    blocks, assets, tables, anchored = AnchoredDocumentBuilder().build(directory)
    metadata = {
        f"{kind}/{path.name}": json.loads(path.read_text(encoding="utf-8"))
        for kind in ("figures", "tables")
        for path in sorted((directory / kind).glob("*.json"))
    }
    materials = anchored + "\n\nOriginal source asset metadata (not slide claims):\n" + json.dumps(
        metadata, ensure_ascii=False,
    )
    return (blocks, assets, tables, anchored), materials, approved


def scoped_approved_context(approved, scope, full_deck):
    scoped = {}
    for name, field in (("outline", "slides"), ("content", "pages")):
        if name in approved:
            document = approved[name]
            entries = [item for item in document[field] if full_deck or item["index"] in scope]
            if entries:
                scoped[name] = {**document, field: entries}
    return scoped


def coverage_obligations(blueprint, scope):
    return [
        {
            "slide_id": slide["slide_id"],
            "primary_proposition": slide["primary_proposition"],
            "must_cover_subset": slide.get("must_cover_subset", []),
        }
        for slide in blueprint["slides"]
        if slide["slide_id"] in scope
    ]
