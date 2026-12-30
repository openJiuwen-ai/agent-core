"""Read-only, task-scoped projection for the team panorama."""

from openjiuwen.agent_teams.delivery.store import DeliveryStore


def delivery_snapshot(store: DeliveryStore, team: str, session: str, task_id: str) -> dict | None:
    """Read only committed records. Never expose command lines, private roots or tokens."""
    reg = store.read_registration(task_id)
    if not reg or (reg.team_name, reg.session_id, reg.task_id) != (team, session, task_id):
        return None
    rounds = []
    for manifest, _ in store.list_candidates(task_id):
        if manifest.task_id != task_id:
            continue
        reviews = []
        opened = {}
        for reviewer in reg.reviewers:
            started = store.review_opened_at(manifest, reviewer)
            if started:
                opened[reviewer] = started
            row = store.read_findings(manifest, reviewer)
            if (row.get("digest"), row.get("review_round"), row.get("reviewer"), row.get("task_id")) != (
                manifest.candidate_digest,
                manifest.review_round,
                reviewer,
                task_id,
            ):
                continue
            checks = []
            for key, text in row.get("checks", {}).items():
                status, _, description = str(text).partition(" ")
                if key in reg.acceptance_plan and status in {"PASS", "FAIL", "ENV", "METHOD"}:
                    checks.append({"id": key, "status": status, "summary": description[:300]})
            reviews.append(
                {
                    "reviewer": reviewer,
                    "at": row.get("at"),
                    "checks": checks,
                    "attempt": 1 + len(row.get("history", [])),
                }
            )
        rounds.append(
            {
                "round": manifest.review_round,
                "candidateDigest": manifest.candidate_digest,
                "submittedAt": manifest.created_at,
                "fileCount": len(manifest.files),
                "openedAt": opened,
                "reviews": reviews,
            }
        )
    latest = rounds[-1] if rounds else None
    phase = "acceptance_frozen" if reg.acceptance_plan else "registered"
    if latest:
        phase = "review_started" if latest["openedAt"] else "candidate_submitted"
        if latest["reviews"]:
            statuses = {c["status"] for r in latest["reviews"] for c in r["checks"]}
            phase = "review_blocked" if statuses & {"ENV", "METHOD"} and "FAIL" not in statuses else "review_recorded"
    result = {
        "taskId": task_id,
        "writer": reg.assignee,
        "reviewers": reg.reviewers,
        "registeredAt": reg.registered_at,
        "validatorVersion": reg.validator_version,
        "contractVersion": reg.contract_version,
        "rounds": rounds,
        "currentRound": latest["round"] if latest else 0,
        "acceptance": [{"id": key, "requirement": value} for key, value in reg.acceptance_plan.items()],
    }
    outcome = store.read_outcome(task_id)
    matching_task = outcome and latest
    if (
        matching_task
        and outcome.task_id == task_id
        and (outcome.review_round, outcome.candidate_digest) == (latest["round"], latest["candidateDigest"])
    ):
        if outcome.status == "needs_rework":
            phase = "revision_requested"
        elif outcome.status in {"published", "partial_preserved", "unverified_preserved", "rejected_unsafe"}:
            phase = "finished"
            result["outcome"] = {
                "status": outcome.status,
                "at": outcome.created_at,
                "publishedPaths": outcome.published_paths,
                "blockingReasons": outcome.blocking_reasons,
            }
    result["phase"] = phase
    return result
