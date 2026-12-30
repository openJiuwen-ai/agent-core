"""Frozen reviewer plans and candidate-specific observations. No model-supplied code."""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any

from openjiuwen.agent_teams.delivery.freezer import PAYLOAD_DIR_NAME

STRUCTURED_VALIDATOR_EXTENSIONS = frozenset({
    ".json",
    ".csv",
    ".tsv",
    ".py",
    ".sql",
    ".yaml",
    ".yml",
    ".xml",
    ".xlsx",
    ".dot",
    ".toml",
})

EVIDENCE_FORMAT_HINT = '[ACCEPTANCE] {"checks":{"id":"required result in words"}} (no rule arrays)'
ACCEPTANCE_FORMAT_HINT = (
    '[ACCEPTANCE] {"validator":{"script":"_acceptance/validate.py",'
    '"positive_fixture":"_acceptance/good","negative_fixtures":["_acceptance/bad_1"]},'
    '"checks":{"A":"criterion and test method"}} '
    '(for non-structured prose/creative deliverables only, "validator" may be omitted).'
)


def requires_independent_validator(required_paths: list[str] | tuple[str, ...]) -> bool:
    """Return True when all declared deliverables are machine-verifiable structured/code files."""
    cleaned = [str(p).strip() for p in required_paths if str(p).strip()]
    if not cleaned:
        return False
    return all(PurePosixPath(p).suffix.lower() in STRUCTURED_VALIDATOR_EXTENSIONS for p in cleaned)


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate key {key}")
        result[key] = value
    return result


def _safe_relative_path(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty relative path")
    raw = value.strip()
    posix = PurePosixPath(raw)
    invalid_path = not posix.parts or posix.is_absolute() or ".." in posix.parts
    if invalid_path or "\\" in raw or "\x00" in raw:
        raise ValueError(f"unsafe {field_name} path: {raw!r}")
    return posix.as_posix()


def _resources(raw: dict, script: str, fixtures: list[str]) -> dict:
    items = raw.get("resources", [])
    if not isinstance(items, list) or len(items) > 32:
        raise ValueError("resources must be a list of at most 32 data files")
    paths = [_safe_relative_path(item, field_name="resources[]") for item in items]
    base = PurePosixPath(script).parent
    for name in paths:
        path = PurePosixPath(name)
        if base not in path.parents or name == script or any(path.is_relative_to(f) for f in fixtures):
            raise ValueError("resources must be under the script directory and separate from script and fixtures")
    if len(set(paths)) != len(paths):
        raise ValueError("duplicate resources")
    return {"resources": paths} if paths else {}


def _parse_validator_spec(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("validator must be a JSON object")
    script = _safe_relative_path(raw.get("script"), field_name="validator.script")
    positive = _safe_relative_path(
        raw.get("positive_fixture"), field_name="validator.positive_fixture"
    )
    negatives_raw = raw.get("negative_fixtures")
    if not isinstance(negatives_raw, list) or not (1 <= len(negatives_raw) <= 10):
        raise ValueError("validator.negative_fixtures must list 1-10 fixture paths")
    negatives = [
        _safe_relative_path(item, field_name="validator.negative_fixtures[]")
        for item in negatives_raw
    ]
    return {
        **_resources(raw, script, [positive, *negatives]),
        "script": script,
        "positive_fixture": positive,
        "negative_fixtures": negatives,
    }


def parse_acceptance_submission(
    text: str,
) -> tuple[dict[str, str | list[str]], dict[str, Any] | None]:
    """Parse ``[ACCEPTANCE]`` JSON into check plan and optional validator config."""
    raw = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(raw, dict):
        raise ValueError("expected 1-20 acceptance checks")
    raw_validator = raw.pop("validator", None)
    validator = _parse_validator_spec(raw_validator) if raw_validator is not None else None
    max_len = 4000 if validator is not None else 2000
    if len(text) > max_len:
        raise ValueError("expected 1-20 acceptance checks")

    if "checks" in raw:
        extra_keys = sorted(k for k in raw if k != "checks")
        if extra_keys:
            raise ValueError(
                f"unexpected top-level keys alongside 'checks': {extra_keys}; "
                "only 'validator' and 'checks' are allowed at top level"
            )
        if not isinstance(raw["checks"], dict):
            raise ValueError(
                "'checks' must be a JSON object mapping short ASCII IDs to criterion strings "
                '(e.g. {"A": "criterion"}), not a list'
            )
        plan = raw["checks"]
    else:
        plan = raw

    if not isinstance(plan, dict) or not 1 <= len(plan) <= 20:
        raise ValueError("expected 1-20 acceptance checks")
    for key, value in plan.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", key):
            raise ValueError("use short ASCII check IDs")
        if isinstance(value, list):
            if len(value) != 4 or not all(isinstance(x, str) for x in value):
                raise ValueError("expected [criterion, operation, relative file, selector]")
            value, op, path, selector = value
            if op not in {"sorted", "unique", "present", "number", "columns"}:
                raise ValueError(
                    "unsupported check operation (use a plain criterion string, or one of: "
                    "sorted, unique, present, number, columns)"
                )
            _safe_relative_path(path, field_name="check")
            suffix = PurePosixPath(path).suffix.lower()
            if suffix == ".csv" and op != "columns":
                raise ValueError(
                    f"{key}: CSV supports columns only, not {op}. Use a validator "
                    "or an independently verified manual criterion for row values."
                )
            if suffix == ".json" and op == "columns":
                raise ValueError(f"{key}: columns checks a CSV header, not JSON")
            if op == "columns" and any(not name.strip() for name in selector.split(",")):
                raise ValueError(f"{key}: expected comma-separated nonempty column names")
            if op in {"present", "sorted", "unique"} and selector and "" in selector.split("/"):
                raise ValueError(f"{key}: use a single JSON path without empty components")
            if op == "number" and selector:
                raise ValueError("invalid selector")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"missing criterion for {key}")
    return plan, validator


def parse_plan(text: str) -> dict:
    """Map stable check IDs to criteria and optional bounded, declarative tests."""
    plan, _ = parse_acceptance_submission(text)
    return plan


def parse_erratum(text: str) -> dict[str, Any]:
    """Parse one controlled ``[ACCEPTANCE_ERRATUM]`` payload."""
    if len(text) > 4000:
        raise ValueError("erratum payload too large")
    raw = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(raw, dict):
        raise ValueError("erratum must be a JSON object")
    reason = str(raw.get("reason") or "").strip()
    if not reason:
        raise ValueError("erratum requires a non-empty 'reason'")
    script = _safe_relative_path(raw.get("script"), field_name="erratum.script")
    positive = _safe_relative_path(
        raw.get("positive_fixture"), field_name="erratum.positive_fixture"
    )
    neg_raw = raw.get("negative_fixtures", [])
    if not isinstance(neg_raw, list) or len(neg_raw) > 10:
        raise ValueError("erratum.negative_fixtures must be a list of at most 10 paths")
    negatives = [
        _safe_relative_path(item, field_name="erratum.negative_fixtures[]")
        for item in neg_raw
    ]
    ruling_id = str(raw.get("ruling_id") or "").strip()
    if raw.get("superseded_negatives"):
        raise ValueError(
            "superseded_negatives is disabled: frozen v1 negative fixtures cannot be silently deleted; "
            "if a v1 negative fixture was factually valid under the frozen contract, use "
            "'reclassified_to_positive' with a dual-signed 'ruling_id' bound to v2_script_sha256"
        )
    reclass_raw = raw.get("reclassified_to_positive", [])
    if not isinstance(reclass_raw, list) or len(reclass_raw) > 10:
        raise ValueError("erratum.reclassified_to_positive must be a list of at most 10 names")
    reclassified = [str(item).strip() for item in reclass_raw if str(item).strip()]
    if reclassified and not ruling_id:
        raise ValueError("erratum.reclassified_to_positive requires a dual-signed 'ruling_id'")
    if reclassified and not negatives:
        raise ValueError(
            "erratum reclassifying a mistaken v1 negative fixture must include at least 1 new "
            "same-rule negative_fixture"
        )
    return {
        "reason": reason[:500],
        **_resources(raw, script, [positive, *negatives]),
        "script": script,
        "positive_fixture": positive,
        "negative_fixtures": negatives,
        "ruling_id": ruling_id[:64],
        "reclassified_to_positive": reclassified,
    }


def parse_ruling(text: str) -> dict[str, Any]:
    """Parse one Leader ``[RULING]`` arbitration payload."""
    if len(text) > 4000:
        raise ValueError("ruling payload too large")
    raw = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(raw, dict):
        raise ValueError("ruling must be a JSON object")
    reason = str(raw.get("reason") or "").strip()
    decision = str(raw.get("decision") or "").strip()
    if not reason or not decision:
        raise ValueError("ruling requires non-empty 'reason' and 'decision'")
    ruling_id = str(raw.get("ruling_id") or "").strip()
    if ruling_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", ruling_id):
        raise ValueError("ruling_id must be a short ASCII identifier")
    if raw.get("superseded_negatives"):
        raise ValueError(
            "superseded_negatives is disabled: use 'reclassified_to_positive' with 'v2_script_sha256'"
        )
    reclass_raw = raw.get("reclassified_to_positive", [])
    if not isinstance(reclass_raw, list) or len(reclass_raw) > 10:
        raise ValueError("ruling.reclassified_to_positive must be a list of at most 10 names")
    reclassified = [str(item).strip() for item in reclass_raw if str(item).strip()]
    v2_sha = str(raw.get("v2_script_sha256") or "").strip().lower()
    if v2_sha and not re.fullmatch(r"[0-9a-f]{64}", v2_sha):
        raise ValueError("ruling.v2_script_sha256 must be a 64-char hex SHA-256 digest")
    if reclassified and not v2_sha:
        raise ValueError(
            "ruling.reclassified_to_positive requires exact 'v2_script_sha256' for dual-signature binding"
        )
    return {
        "ruling_id": ruling_id,
        "reason": reason[:500],
        "decision": decision[:1000],
        "reclassified_to_positive": reclassified,
        "v2_script_sha256": v2_sha,
    }


def version(manifest):
    return f"r{manifest.review_round}:{manifest.candidate_digest[:12]}"


def parse_findings(plan, manifest, feedback, decision):
    """Results are reviewer attestations, distinct from runtime tool evidence."""
    text = (feedback or "").strip().removeprefix("[PATCH] ").removeprefix("[P1] ")
    token, _, raw = text.partition(" ")
    if token != version(manifest):
        raise ValueError(
            f"Use view_task then feedback '{version(manifest)} " + '{"ID":"PASS observed value or FAIL reproduction"}\''
        )
    values = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(values, dict) or set(values) != set(plan):
        raise ValueError(f"Recheck all frozen IDs: {list(plan)}")
    for key, value in values.items():
        if not isinstance(value, str) or not re.fullmatch(r"(PASS|FAIL) +\S.*", value, re.S):
            raise ValueError(f"{key} needs PASS or FAIL followed by an observation")
    if (decision == "pass") == any(v.startswith("FAIL ") for v in values.values()):
        raise ValueError("verdict contradicts the check results")
    return values


def evidence_version(reg, manifest):
    return f"{version(manifest)}:c{reg.contract_version}:v{reg.validator_version}"


def parse_evidence(reg, manifest, feedback, decision):
    """Freeze obligations, not the means of obtaining evidence."""
    token, _, raw = feedback.strip().partition(" ")
    expected = evidence_version(reg, manifest)
    if token != expected:
        raise ValueError(f"Read current version via view_task. Expected {expected}")
    values = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(values, dict) or set(values) != set(reg.acceptance_plan):
        raise ValueError(f"Recheck every frozen ID: {list(reg.acceptance_plan)}")
    statuses = set()
    for key, value in values.items():
        status, _, detail = value.partition(" ") if isinstance(value, str) else ("", "", "")
        method, _, observation = detail.partition("|")
        if status not in {"PASS", "FAIL", "METHOD", "ENV"} or not method.strip() or not observation.strip():
            raise ValueError(f"{key}: use PASS/FAIL/METHOD/ENV method | observation")
        if status == "PASS" and observation.strip().lower() in {"pass", "ok", "skip", "未验证", "未执行", "未测试", "通过"}:
            raise ValueError(f"{key}: record an actual observation")
        statuses.add(status)
    if (decision == "pass") != (statuses == {"PASS"}):
        raise ValueError("Verdict contradicts the evidence")
    return values


def review_note(store, reg, current, reviewer):
    history = []
    for m, path in store.list_candidates(reg.task_id):
        if m.review_round > current.review_round or m.task_id != reg.task_id or not m.safe:
            continue
        history.append(f"{version(m)} payload={path / PAYLOAD_DIR_NAME}")
        if 0 < m.review_round < current.review_round:
            history.append(json.dumps(store.read_findings(m, reviewer), ensure_ascii=False))
    return (
        f"Current {evidence_version(reg, current) if reg.evidence_review else version(current)}. Frozen plan: "
        + json.dumps(reg.acceptance_plan, ensure_ascii=False)
        + ("\nEach ID: PASS/FAIL/METHOD/ENV method | observation. Prior evidence: "
           + json.dumps(store.read_findings(current, reviewer).get("checks", {}), ensure_ascii=False)
           if reg.evidence_review else "")
        + "\nRead-only versions (old versions require fresh submission and review):\n"
        + "\n".join(history)
    )


def restore_source(store, reg, review_round):
    """An author can select a frozen starting point without overwriting their working tree."""
    from pathlib import Path
    from openjiuwen.agent_teams.delivery.freezer import compute_tree_digest

    marker = Path(reg.output_root) / ".restore-candidate"
    if not marker.exists() and not marker.is_symlink():
        return None
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 80:
        raise ValueError("Invalid restore marker")
    token = marker.read_text(encoding="ascii").strip()
    for old, directory in store.list_candidates(reg.task_id):
        if old.task_id != reg.task_id or not 0 <= old.review_round < review_round or version(old) != token:
            continue
        source = directory / PAYLOAD_DIR_NAME
        unsafe_candidate = not old.safe or old.blocking_reasons() or directory.is_symlink()
        invalid_location = (
            unsafe_candidate
            or source.is_symlink()
            or directory != store.candidate_dir(reg.task_id, old.review_round, old.candidate_digest)
        )
        if (
            invalid_location
            or source.resolve() != source.absolute()
            or compute_tree_digest(source) != old.candidate_digest
        ):
            raise ValueError("Unsafe or changed rollback source")
        return source, old.candidate_digest
    raise ValueError("Select a previous version shown by view_task, or remove .restore-candidate")
