"""One source-review contract; no second visual judge or repair orchestrator."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import current_attempt_id, current_budget, current_stop_event
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import APPROVED_CONTEXT_FILE, summarize_records
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.editorial import (
    EDITORIAL_PROBE_ID,
    content_remediation,
    editorial_probe,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import evaluation_worker_env
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.paths import resolve_cases_root, resolve_probe_root
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid, public_boundary, write_json
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import SNAPSHOT_SCHEMA, file_hash, load_snapshot

ROOT = Path(__file__).resolve().parent
DEFAULT_PROBES = (
    "A01", "A02", "A03", "A04", "A06", "B01", "B07", "B09", "B10",
    "C01", "C02", "C05", "D02", "D04", "D05", "D06",
)
SUPPORTED_PROBES = frozenset(DEFAULT_PROBES) | {"C03", "C04", "D01", "D03", "E01", "E02", "E03", "E04"}


def _validate_options(options):
    allowed = {
        "api",
        "cache_enabled",
        "content_workers",
        "request_limit",
        "timeout",
        "python",
        "probes",
        "open_issues",
        "turn_index",
    }
    if set(options) - allowed:
        raise invalid(f"Unknown options: {sorted(set(options) - allowed)}")
    if options.get("api", "openai") != "openai":
        raise invalid("Only openai compatible model transport is supported")
    workers = options.get("content_workers", 3)
    limit = options.get("request_limit", 4)
    timeout = options.get("timeout", 1800)
    if type(workers) is not int or not 1 <= workers <= 16:
        raise invalid("content_workers must be an integer in 1..16")
    if type(limit) is not int or limit < 1:
        raise invalid("request_limit must be a positive integer")
    if type(timeout) not in {int, float} or timeout <= 0:
        raise invalid("timeout must be positive")
    if "cache_enabled" in options and not isinstance(options.get("cache_enabled"), bool):
        raise invalid("cache_enabled must be boolean")
    if "turn_index" in options and (type(options["turn_index"]) is not int or options["turn_index"] < 0):
        raise invalid("turn_index must be a nonnegative integer")
    if "open_issues" in options and not isinstance(options["open_issues"], list):
        raise invalid("open_issues must be a list")
    selected = options.get("probes") or DEFAULT_PROBES
    if (
        not isinstance(selected, (list, tuple))
        or len(set(selected)) != len(selected)
        or set(selected) - SUPPORTED_PROBES
    ):
        raise invalid("probes must contain unique known content probe IDs")


def find_source_run(source):
    for parent in Path(source).resolve().parents:
        if (parent / "run_manifest.json").exists():
            return parent
    raise invalid("No generation run context; supply --source-run")


def manifest_path(value, run_path):
    path = Path(value)
    if path.is_absolute():
        return path
    local = run_path / path
    packaged = ROOT / path
    return local if local.exists() or not packaged.exists() else packaged


def source_context(run_path, probe_root):
    run_path = Path(run_path).resolve()
    manifest = json.loads((run_path / "run_manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest.get("case"), str) or not manifest["case"].strip():
        raise invalid("run_manifest.case must be a nonempty string")
    context_path = run_path / "judge_context.json"
    if context_path.exists():
        context = json.loads(context_path.read_text(encoding="utf-8"))
        blueprint = context["blueprint"]
        source_dir = manifest_path(context["source_dir"], run_path)
        if source_hashes(source_dir) != context["source_hashes"]:
            raise invalid("Source changed since generation")
    else:
        blueprint_path = manifest_path(manifest["blueprint"], run_path)
        blueprint = json.loads(blueprint_path.read_text(encoding="utf-8"))
        source_dir = manifest_path(
            manifest.get("source_dir", resolve_cases_root() / manifest["case"] / "source_pack"), run_path
        )
    if not (source_dir / "paper_full.md").is_file():
        raise invalid("Source paper_full.md is unavailable")
    slides = blueprint.get("slides") if isinstance(blueprint, dict) else None
    if not isinstance(slides, list) or not slides:
        raise invalid("blueprint.slides must be nonempty")
    ids = []
    for slide in slides:
        if not isinstance(slide, dict) or type(slide.get("slide_id")) is not int or slide["slide_id"] < 1:
            raise invalid("Blueprint slide IDs must be positive integers")
        if any(
            not isinstance(slide.get(key), str) or not slide[key].strip() for key in ("role", "primary_proposition")
        ):
            raise invalid("Blueprint slides require role and primary_proposition")
        ids.append(slide["slide_id"])
    if len(ids) != len(set(ids)):
        raise invalid("Blueprint slide IDs must be unique")
    return {
        "case_id": manifest["case"],
        "blueprint": blueprint,
        "source_dir": str(source_dir.resolve()),
        "source_hashes": source_hashes(source_dir),
        "context_origin": "generation-snapshot" if context_path.exists() else "legacy-manifest-adapter",
    }


def source_hashes(source_dir):
    source_dir = Path(source_dir)
    files = [source_dir / "paper_full.md"]
    approved = source_dir / APPROVED_CONTEXT_FILE
    if approved.is_file():
        files.append(approved)
    for directory in ("figures", "tables"):
        files.extend(path for path in (source_dir / directory).glob("*") if path.is_file())
    return {str(path.relative_to(source_dir)): file_hash(path) for path in sorted(files)}


def save_source_context(out_dir, source_dir, blueprint):
    payload = {
        "source_dir": str(Path(source_dir).resolve()),
        "blueprint": blueprint,
        "source_hashes": source_hashes(source_dir),
    }
    (Path(out_dir) / "judge_context.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def summarize_review(records, requested_probes):
    incomplete = [record for record in records if record["status"] not in {"passed", "failed"}]
    recorded_ids = [record["probe_id"] for record in records]
    complete = (
        set(requested_probes) == set(DEFAULT_PROBES)
        and not incomplete
        and len(recorded_ids) == len(set(recorded_ids))
        and set(recorded_ids) == set(requested_probes)
    )
    return summarize_records(records, complete)


def review_pages(pages, output_dir, options=None, baseline=None, *, reuse_artifact_snapshots=False):
    options = options or {}
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    requested = tuple(options.get("probes") or DEFAULT_PROBES)
    if len(set(requested)) != len(requested) or set(requested) - SUPPORTED_PROBES:
        raise invalid("Unknown or duplicate content probe IDs")
    report = {
        "schema_version": "1.0",
        "model": options.get("model", "gpt-5.5"),
        "requested_probes": list(requested),
        "requested_local_probes": [EDITORIAL_PROBE_ID],
        "scope_slide_ids": [page["slide_id"] for page in pages],
    }
    snapshots = []
    local_record = {
        "probe_id": EDITORIAL_PROBE_ID,
        "scope_slide_ids": report["scope_slide_ids"],
        "requires_source": False,
        "requires_vision": False,
        "status": "not_run",
        "execution": "not_run",
        "reason": "explicit judge-mode=off",
        "issues": [],
    }
    try:
        if options.get("mode", "content") == "off":
            report.update(
                summarize_review(
                    [
                        {"probe_id": probe, "status": "not_run", "reason": "explicit judge-mode=off", "issues": []}
                        for probe in requested
                    ],
                    requested,
                )
            )
        else:
            from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.source_context import FrozenInputs

            if not pages:
                raise invalid("No generated HTML snapshots available for content review")
            frozen = FrozenInputs(output_dir / "frozen")
            source_run = options.get("source_run") or find_source_run(pages[0]["source"])
            frozen_source = frozen.freeze_source(source_run)
            if not reuse_artifact_snapshots:
                pages = [
                    {**page, "source": str(frozen.copy_page(page["source"], f"slide_{page['slide_id']:02d}.html"))}
                    for page in pages
                ]
            options = {**options, "source_run": str(frozen_source)}
            probe_root = resolve_probe_root(options.get("probe_root"))
            default_python = sys.executable
            python = Path(options.get("python") or os.environ.get("REDECK_JUDGE_PYTHON", default_python))
            for page in pages:
                if reuse_artifact_snapshots:
                    frozen.track_snapshot(page)
                    snapshot = page
                elif _matches_page_snapshot(page):
                    snapshot = page
                else:
                    snapshot = load_snapshot(
                        page["source"],
                        page["png"],
                        fallback_png=output_dir / "snapshots" / f"slide_{page['slide_id']:02d}.png",
                    )
                snapshots.append({**snapshot, "slide_id": page["slide_id"]})
            source_run = options.get("source_run") or find_source_run(pages[0]["source"])
            context = source_context(source_run, probe_root)
            request = {
                **report,
                **context,
                "pages": snapshots,
                "artifact_html": reuse_artifact_snapshots,
                "budget_attempt_id": current_attempt_id(),
                "budget_dir": str(current_budget().directory) if current_budget() else None,
                "probe_root": str(probe_root),
                "api": options.get("api", "openai"),
                "baseline": baseline,
                "open_issues": options.get("open_issues") or [],
                "turn_index": int(options.get("turn_index") or 0),
                "content_workers": options.get("content_workers", 3),
                "request_limit": options.get("request_limit", 4),
                "request_limit_dir": str(options.get("request_limit_dir") or output_dir / "request_slots"),
                "cache_enabled": options.get("cache_enabled", True),
                "output_dir": str(output_dir),
            }
            request_path = output_dir / "request.json"
            write_json(request_path, request)
            local_record = editorial_probe(snapshots)
            command = [str(python), "-m", "openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.worker", str(request_path)]
            with (output_dir / "worker.log").open("w") as log:
                _run_probe_worker(command, log, options.get("timeout", 1800))
            result = json.loads((output_dir / "result.json").read_text(encoding="utf-8"))
            frozen.verify()
            report.update(result)
            report.update(summarize_review(result["probes"], requested))
    except Exception as error:
        if local_record["status"] == "not_run":
            local_record.update(status="error", execution="not_run", reason=f"{type(error).__name__}: {error}")
        report.update(
            summarize_review(
                [
                    {"probe_id": probe, "status": "error", "reason": f"{type(error).__name__}: {error}", "issues": []}
                    for probe in requested
                ],
                requested,
            )
        )
    report.update(
        summarize_records(
            [*report.get("probes", []), local_record],
            report.get("coverage_complete", False) and local_record["status"] in {"passed", "failed"},
        )
    )
    report["remediation"] = content_remediation(
        report.get("issues", []), report.get("coverage_complete", False), options.get("mode", "content") != "off"
    )
    report["report_path"] = str(output_dir / "report.json")
    write_json(output_dir / "report.json", report)
    return report


def _run_probe_worker(command, log, timeout):
    env = evaluation_worker_env()
    stop = current_stop_event()
    if stop is None:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=timeout, env=env)
        return
    if stop.is_set():
        raise InterruptedError("PPT evaluation stopped")
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env) as process:
        try:
            while not stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    exit_code = process.wait(timeout=min(remaining, 0.25))
                except subprocess.TimeoutExpired:
                    continue
                if exit_code:
                    raise subprocess.CalledProcessError(exit_code, command)
                return
            raise InterruptedError("PPT evaluation stopped")
        finally:
            if process.poll() is None:
                process.kill()


def _matches_page_snapshot(page):
    has_snapshot = page.get("schema_version") == SNAPSHOT_SCHEMA and "objects" in page
    return (
        has_snapshot
        and page.get("html_sha256") == file_hash(page["source"])
        and page.get("png_sha256") == file_hash(page["png"])
    )


@public_boundary
def review_run(
    run_path: str | Path, output_dir: str | Path, options: dict | None = None, *,
    baseline: dict | None = None,
    artifact_snapshots: list[dict] | None = None,
) -> dict:
    run_path = Path(run_path).resolve()
    options = {**(options or {}), "source_run": run_path}
    shared = {
        key: value
        for key, value in options.items()
        if key not in {"source_run", "mode", "model", "slides", "probe_root", "request_limit_dir"}
    }
    _validate_options(shared)
    if options.get("mode", "content") not in {"off", "content"}:
        raise invalid("mode must be content or off")
    requested = options.get("probes") or DEFAULT_PROBES
    if len(set(requested)) != len(requested) or set(requested) - SUPPORTED_PROBES:
        raise invalid("Unknown or duplicate probe IDs")
    if options.get("mode", "content") != "off":
        source_context(run_path, ROOT)
    selected = options.get("slides")
    invalid_selection = selected is not None and (
        not isinstance(selected, list) or
len(set(selected)) != len(selected) or
any((type(value) is not int or value < 1 for value in selected))
    )
    if invalid_selection:
        raise invalid("slides must contain unique positive integers")
    if artifact_snapshots is not None:
        pages = [page for page in artifact_snapshots if not selected or page["slide_id"] in selected]
        return review_pages(pages, output_dir, options, baseline=baseline, reuse_artifact_snapshots=True)
    pages = []
    for source in sorted((run_path / "slide_code").glob("slide_*.html")):
        match = re.fullmatch(r"slide_(\d+)", source.stem)
        if match and (not selected or int(match.group(1)) in selected):
            existing_png = run_path / "slide_png" / f"{source.stem}.png"
            png = Path(output_dir).resolve() / "snapshots" / f"{source.stem}.png"
            state_path = existing_png.with_suffix(".state.json")
            cache_enabled = options.get("mode", "content") != "off" and options.get("cache_enabled", True)
            if cache_enabled and state_path.exists() and existing_png.exists():
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    if (
                        state.get("schema_version") == SNAPSHOT_SCHEMA
                        and state.get("html_sha256") == file_hash(source)
                        and state.get("png_sha256") == file_hash(existing_png)
                    ):
                        png = existing_png
                except (ValueError, TypeError, AttributeError, OSError):
                    pass  # Corrupt PNG cache metadata is a cache miss.
            pages.append({"slide_id": int(match.group(1)), "source": str(source), "png": str(png)})
    if not pages:
        raise invalid("No matching HTML pages to review")
    if selected and {page["slide_id"] for page in pages} != set(selected):
        raise invalid("Some requested slide IDs have no generated HTML")
    if len({page["slide_id"] for page in pages}) != len(pages):
        raise invalid("Duplicate generated slide IDs")
    return review_pages(pages, output_dir, options, baseline=baseline)
