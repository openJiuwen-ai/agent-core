"""Read-only instruction compliance evaluation using frozen page evidence."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import budget_scope, current_budget
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import model_client
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import digest
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.checks import (
    check_slide_count,
    conflicting_count_ids,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.evidence import judge_content, validate_evidence
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.reporting import summarize
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid, public_boundary, write_json
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.runtime import request_scope
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.schema.instruction import InstructionDecision, InstructionRequest
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.source_context import FrozenInputs


def _unavailable(requirement, reason, status="incomplete", inspected=()):
    return {
        "requirement_id": requirement.requirement_id,
        "status": status,
        "reason": str(reason),
        "evidence": {
            "affected_slides": [],
            "inspected_slide_ids": list(inspected),
            "object_refs": [],
            "image_slide_ids": [],
        },
        "suggestion": "",
    }


def _judge(requirement, requirements, snapshots, source_text, options, directory):
    prompt = (Path(__file__).parent / "prompts/instruction_judge.md").read_text(encoding="utf-8")
    content = judge_content(requirement, requirements, snapshots, source_text)
    client = model_client.get_client(options.api).with_options(timeout=options.timeout)
    # Hash IDs to avoid interpreting user-controlled requirement IDs as file paths.
    name = digest(requirement.requirement_id)[:24]
    for attempt in range(2):
        prefix = directory / f"{name}_attempt_{attempt + 1}"
        write_json(prefix.with_suffix(".request.json"), {"model": options.model, "system": prompt, "content": content})
        raw, tokens_in, tokens_out, elapsed = model_client.call_llm(client, options.model, prompt, content)
        prefix.with_suffix(".response.txt").write_text(raw, encoding="utf-8")
        write_json(
            prefix.with_suffix(".usage.json"),
            {
                "input_tokens": tokens_in,
                "output_tokens": tokens_out,
                "elapsed_seconds": elapsed,
            },
        )
        try:
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
            decision = InstructionDecision.model_validate(json.loads(cleaned))
            validate_evidence(decision, requirement, snapshots)
            return decision.model_dump()
        except Exception as error:
            if attempt:
                raise invalid(f"Invalid instruction judge response: {error}") from error
            prompt += "\nYour previous output violated the evidence contract: " + str(error)
    raise invalid("Instruction judge did not produce a decision")


def _inventory(request):
    ids = request.deck_slide_ids
    if request.source_run:
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import source_context

        context = source_context(request.source_run, Path(__file__).parent)
        source_ids = [slide["slide_id"] for slide in context["blueprint"]["slides"]]
        if ids is not None and set(ids) != set(source_ids):
            raise invalid("deck_slide_ids must match the source blueprint inventory")
        ids = source_ids
    if ids is not None and not {page.slide_id for page in request.pages} <= set(ids):
        raise invalid("Pages contain slide IDs outside the deck inventory")
    return ids


@public_boundary
def check_instructions(request: dict) -> dict:
    """Evaluate structured requirements without editing or accepting the artifact."""
    parsed = InstructionRequest.model_validate(request)
    for page in parsed.pages:
        if not Path(page.html_path).is_file():
            raise invalid(f"Instruction input HTML is unavailable: {page.html_path}")
        with Path(page.html_path).open("rb") as stream:
            stream.read(1)
    deck_ids = _inventory(parsed)
    directory = Path(parsed.output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "request.json", parsed.model_dump())
    report = {
        "schema_version": "1.0",
        "evaluation_id": parsed.evaluation_id,
        "requirements_sha256": digest([item.model_dump() for item in parsed.requirements]),
        "requirements": [item.model_dump() for item in parsed.requirements],
        "snapshots": [],
        "report_path": str(directory / "instruction_report.json"),
    }
    frozen = FrozenInputs(directory / "frozen")
    snapshots, failures = {}, {}
    source_text = None
    source_failure = None
    if parsed.source_run:
        try:
            frozen_run = frozen.freeze_source(parsed.source_run)
            source_text = (frozen_run / "source_pack/paper_full.md").read_text(encoding="utf-8")
        except Exception as error:
            source_failure = str(error)
    # Reuse the established frozen snapshot implementation; no import cycle at module load.
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.checks import _snapshot

    for page in parsed.pages:
        needs_render = any(
            item.rule is None and (item.scope_slide_ids is None or page.slide_id in item.scope_slide_ids)
            for item in parsed.requirements
        )
        try:
            if needs_render:
                snapshots[page.slide_id] = _snapshot(page, frozen, report, use_cache=parsed.options.cache_enabled)
            else:
                frozen.copy_page(page.html_path, f"slide_{page.slide_id:02d}.html")
        except Exception as error:
            failures[page.slide_id] = f"{type(error).__name__}: {error}"
    available_ids = {page.slide_id for page in parsed.pages}
    conflicts = conflicting_count_ids(parsed.requirements)
    logs = directory / "judge"
    logs.mkdir()

    active_budget = current_budget()
    budget_dir = active_budget.directory if active_budget else None

    def evaluate(requirement):
        scope = set(requirement.scope_slide_ids) if requirement.scope_slide_ids is not None else set(deck_ids or [])
        if requirement.requirement_id in conflicts:
            return _unavailable(requirement, "Conflicting hard slide_count requirements")
        if not scope or not scope <= available_ids:
            return _unavailable(
                requirement,
                "Full requested scope is unavailable; provide a trusted deck inventory and all required pages",
            )
        if requirement.requires_source and (source_text is None or source_failure):
            return _unavailable(
                requirement,
                "Required source evidence is unavailable: " + str(source_failure or "source_run not provided"),
            )
        if requirement.rule:
            return check_slide_count(requirement, sorted(scope))
        if scope & set(failures):
            return _unavailable(requirement, {sid: failures[sid] for sid in sorted(scope & set(failures))}, "error")
        selected = [snapshots[sid] for sid in sorted(scope)]
        try:
            with (
                budget_scope(budget_dir),
                request_scope(directory.parent / "request_slots", parsed.options.request_limit),
            ):
                return _judge(requirement, parsed.requirements, selected, source_text, parsed.options, logs)
        except Exception as error:
            return _unavailable(requirement, f"{type(error).__name__}: {error}", "error", sorted(scope))

    with ThreadPoolExecutor(max_workers=parsed.options.workers) as pool:
        results = list(pool.map(evaluate, parsed.requirements))
    try:
        frozen.verify()
    except Exception as error:
        # Every conclusion was made against an invalidated evidence snapshot.
        results = [
            _unavailable(item, f"Input integrity verification failed: {error}", "error") for item in parsed.requirements
        ]
    report.update(summarize(parsed.requirements, results))
    report["input_hashes"] = {str(path.resolve()): value for path, value in frozen.hashes.items()}
    write_json(report["report_path"], report)
    return report


def evaluate_for_quality(requirements, pages, directory, options, source_run=None, deck_slide_ids=None):
    """Call the public checker on an existing quality evaluation's frozen pages."""
    return check_instructions(
        {
            "evaluation_id": "instruction-review",
            "requirements": [item.model_dump() for item in requirements],
            "pages": [
                {"slide_id": page["slide_id"], "html_path": page["source"], "png_path": page.get("png")}
                for page in pages
            ],
            "source_run": str(source_run) if source_run else None,
            "deck_slide_ids": deck_slide_ids,
            "options": {
                "model": options.get("instruction_model") or options.get("model", "gpt-5.5"),
                "api": options.get("api", "openai"),
                "workers": options.get("content_workers", 3),
                "request_limit": options.get("request_limit", 4),
                "cache_enabled": options.get("cache_enabled", True),
            },
            "output_dir": str(Path(directory) / "instruction"),
        }
    )


def review_with_instructions(pages, run_path, output_dir, options, requirements, *, baseline=None):
    """Evaluate both dimensions against one shared immutable input snapshot."""
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import review_pages
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.instruction.reporting import combine_reports

    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    frozen = FrozenInputs(directory / "frozen")
    shared_pages = [
        {**page, "source": str(frozen.copy_page(page["source"], f"slide_{page['slide_id']:02d}.html"))}
        for page in pages
    ]
    frozen_run = frozen.freeze_source(run_path)
    write_json(
        directory / "request.json",
        {
            "run_path": str(run_path),
            "requirements": [item.model_dump() for item in requirements],
            "options": {key: str(value) if isinstance(value, Path) else value for key, value in options.items()},
        },
    )
    quality = review_pages(
        shared_pages, directory / "native_content", {**options, "source_run": frozen_run}, baseline=baseline
    )
    # Reuse valid rendered caches if content evaluation produced them.
    request_file = directory / "native_content/request.json"
    if request_file.is_file():
        recorded = json.loads(request_file.read_text(encoding="utf-8"))
        shared_pages = recorded["pages"]
    instruction = evaluate_for_quality(requirements, shared_pages, directory, options, frozen_run)
    frozen.verify()
    return combine_reports(quality, instruction, directory)
