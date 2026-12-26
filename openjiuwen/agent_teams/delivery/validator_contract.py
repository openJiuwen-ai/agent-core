"""Portable execution contract shared by reviewer instructions and sandbox runs."""
from __future__ import annotations

import shlex
from pathlib import Path

PREFLIGHT = "[ACCEPTANCE_PRECHECK]"


def command(script: Path | str, candidate: Path | str, inputs: Path | str) -> str:
    return shlex.join(["python3", "-B", str(script), "--candidate", str(candidate), "--inputs", str(inputs)])


def instructions(*, evidence_review: bool = False) -> str:
    note = ""
    if evidence_review:
        note = (
            'Freeze only text requirements: [ACCEPTANCE] {"checks":{"id":"required result"}}. '
            'No rule arrays. Use view_task Current token and every ID in verify_task feedback. '
            'Format: TOKEN {"id":"PASS method | observed result"}. FAIL for reproduced defects, '
            'METHOD for unsuitable checks, ENV for unavailable tools. Use decision=fail for any non-PASS. '
            'Retest blocked checks once on the same candidate. The script instructions below apply '
            'only if you explicitly attach a self-tested mandatory validator. '
        )
    return note + (
        "Protected delivery — independent reviewer only. Before [ACCEPTANCE], use team workspace paths. "
        f"Sandbox command: {command('SCRIPT', 'CANDIDATE_DIR', 'INPUT_DIR')}. Accept both flags even "
        "if unused. Exit 0 on valid candidates, nonzero with a diagnostic on invalid ones. "
        "The working directory is scratch. Script, candidate and inputs are read-only. "
        "Only the script and explicitly declared data files travel together. Embed constants or list "
        'validator.resources e.g. ["_acceptance/data/reference.json"] for _acceptance/validate.py. '
        "Paths are workspace-relative, inside the script directory, never fixtures or symlinks. "
        "Read resources relative to Path(__file__).parent, not cwd. "
        f"Optional local preflight: send_message to Leader with {PREFLIGHT} followed by the same JSON "
        "as [ACCEPTANCE]. Intercepted locally, no delivery or registration. Then send [ACCEPTANCE] "
        "plus one JSON object only. Never include prose after JSON."
    )


def diagnostic(output: str) -> str:
    if "FileNotFoundError" in output or "ModuleNotFoundError" in output:
        return "MISSING_DEPENDENCY: embed data or declare validator.resources relative to workspace. " + output[-200:]
    if "unrecognized arguments" in output or "usage:" in output:
        return "INVALID_ARGUMENTS: accept --candidate and --inputs. " + output[-200:]
    return output[-300:]
