"""Deterministic model responses for PPT probe tests."""

import json
import threading

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation import grade


def fixed_records(*, failed=(), missing=(), slides=(1, 2)):
    return [
        {"probe_id": key, "status": "failed" if key in failed else "passed", "scope_slide_ids": list(slides), "issues": []}
        for key in grade.DEFAULT_PROBES if key not in missing
    ]


class GradeJudge:
    def __init__(self, monkeypatch, *, failures=(), omit=None, verdicts=None):
        self.calls = []
        self.requests = []
        self.failures = set(failures)
        self.omit = omit
        self.verdicts = verdicts or {}
        self._lock = threading.Lock()
        monkeypatch.setattr(grade, "_judge", self.reply)

    def reply(self, model, prompt, content, **kwargs):
        with self._lock:
            visual = isinstance(content, list)
            payload = json.loads(content[0]["text"] if visual else content)
            if "previous_issues" in payload and "probes" not in payload:
                self.calls.append("triage")
                return {"previous_issue_verdicts": [
                    {"issue_id": item["issue_id"], "verdict": self.verdicts.get(item["issue_id"], "PERSISTED"),
                     "reasoning": "rechecked against the current slide"}
                    for item in payload["previous_issues"]
                ]}
            if "probes" not in payload:
                self.calls.append("generate")
                dimensions = [*grade.DIMENSIONS, "readability", "insight", "comprehensiveness"]
                return {"probes": [
                    {"dimension": key, "scope": "slide" if index in (5, 6) else "deck",
                     "focus": f"Condition {index}", "pass_if": f"Condition {index} is met",
                     "fail_if": f"Condition {index} is violated", "evidence_required": "Visible slide evidence"}
                    for index, key in enumerate(dimensions, 1)
                ]}
            pages = [int(page) for page in payload["slides"]]
            self.calls.append(pages[0] if visual else "text")
            self.requests.append((pages, list(payload["probes"])))
            return {"results": [
                {"probe_id": key, "issues": [{
                    "affected_slides": pages, "reason": f"Judgment from slide {pages[-1]}",
                    "evidence": f"Visible KPI card on slide {pages[-1]}", "anchor": f"KPI card {pages[-1]}",
                    "severity": "low", "impact": "The label is hidden", "suggestion": "Increase spacing",
                }] if (key, pages[-1]) in self.failures else []}
                for key in payload["probes"] if key != self.omit
            ]}
