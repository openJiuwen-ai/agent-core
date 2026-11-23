# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The issue list keeps identities across evaluation rounds."""

from __future__ import annotations

import json

from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import report_from_review
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.issue_list import note_repair, update_issue_list
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json


def _report(description: str, evaluation_id: str, issue_id: str = "probe-1"):
    return report_from_review(
        {
            "status": "failed",
            "issues": [{
                "issue_id": issue_id,
                "probe_id": "B03",
                "severity": "major",
                "affected_slides": [2],
                "description": description,
                "suggestion": "拉开标题和正文",
            }],
        },
        "ppt-v0",
        evaluation_id,
    )


def test_findings_keep_their_identity_across_rounds(tmp_path):
    first = update_issue_list(tmp_path, _report("标题和正文重叠", "eval-1"), turn=1)
    again = update_issue_list(tmp_path, _report("标题和正文重叠", "eval-1", issue_id="other"), turn=1)
    second = update_issue_list(tmp_path, _report("标题和正文重叠", "eval-2", issue_id="other"), turn=2)
    gone = update_issue_list(tmp_path, report_from_review({"status": "passed", "issues": []}, "ppt-v1", "eval-3"), turn=3)
    stays = update_issue_list(tmp_path, report_from_review({"status": "passed", "issues": []}, "ppt-v2", "eval-4"), turn=4)
    returned = update_issue_list(tmp_path, _report("标题和正文重叠", "eval-5"), turn=5)

    assert again["issues"][0]["persisted_turns"] == 0
    tracked = [document["issues"][0] for document in (first, second, gone, returned)]
    assert [item["issue_id"] for item in tracked] == ["probe-1", "probe-1", "probe-1", "probe-1"]
    assert [item["status"] for item in tracked] == ["open", "open", "resolved", "regressed"]
    assert second["issues"][0]["persisted_turns"] == 1
    assert gone["issues"][0]["resolved_at_turn"] == 3
    assert stays["issues"][0]["status"] == "resolved"
    assert stays["issues"][0]["resolved_at_turn"] == 3
    assert returned["issues"][0]["persisted_turns"] == 0


def test_a_new_finding_is_added_beside_the_old_one(tmp_path):
    update_issue_list(tmp_path, _report("标题和正文重叠", "eval-1"), turn=1)
    report = report_from_review(
        {
            "status": "failed",
            "issues": [
                {"probe_id": "B03", "severity": "major", "affected_slides": [2], "description": "标题和正文重叠"},
                {"probe_id": "C01", "severity": "major", "affected_slides": [3], "description": "缺了一段事实"},
            ],
        },
        "ppt-v1",
        "eval-2",
    )

    document = update_issue_list(tmp_path, report, turn=2)

    assert [item["status"] for item in document["issues"]] == ["open", "open"]
    assert document["issues"][0]["issue_id"] == "probe-1"
    assert document["issues"][1]["issue_id"] == "C01-2"


def test_repair_claim_does_not_close_the_issue(tmp_path):
    update_issue_list(tmp_path, _report("标题和正文重叠", "eval-1"), turn=1)
    write_json(tmp_path / "repair_status.json", {"items": [{"issue_id": "probe-1", "status": "fixed", "note": "已拉开"}]})

    noted = note_repair(tmp_path, tmp_path / "repair_status.json")

    assert noted["issues"][0]["status"] == "open"
    assert noted["issues"][0]["repair_claim"] == "fixed"
    saved = json.loads((tmp_path / "issue_list.json").read_text(encoding="utf-8"))
    assert saved["issues"][0]["repair_note"] == "已拉开"
