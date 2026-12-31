"""Strict, stored GitHub proof for the bounded mark-read pilot. No mail identifiers."""
from __future__ import annotations

from typing import Any

from vera_shared.office.mail_intake.ci_github import FAILED, REPO_NAME, SHA, RunFacts
from vera_shared.office.mail_intake.ci_rules import SUCCEEDED, SUPERSEDED, ci_key, parse_key

PROOF = "mark_read_proof"


def _identity(run: RunFacts) -> dict[str, Any] | None:
    if not run.identity_proven:
        return None
    return {"repo": run.provider_repo, "head_repo": run.head_repo, "workflow": run.workflow_id,
            "branch": run.head_branch, "run": run.run_id, "number": run.run_number,
            "attempt": run.run_attempt, "sha": run.head_sha, "event": run.event,
            "status": run.status, "conclusion": run.conclusion}


def _well_formed(value: Any) -> bool:
    return (isinstance(value, dict)
            and all(isinstance(value.get(k), str) and value[k]
                    for k in ("repo", "head_repo", "branch", "sha", "event", "status",
                              "conclusion"))
            and bool(SHA.fullmatch(value["sha"]))
            and all(REPO_NAME.fullmatch(value[k]) for k in ("repo", "head_repo"))
            and not any(char.isspace() for char in value["branch"])
            and all(type(value.get(k)) is int and value[k] > 0
                    for k in ("workflow", "run", "number", "attempt")))


def valid(data: dict[str, Any] | None, key: str, reason: str | None) -> bool:
    """Proof must bind the exact journal attempt and the actually returned matching green run."""
    proof = data.get(PROOF) if isinstance(data, dict) else None
    if (not isinstance(proof, dict) or type(proof.get("version")) is not int
            or proof["version"] != 1):
        return False
    source, green = proof.get("source"), proof.get("green")
    if not _well_formed(source) or not _well_formed(green):
        return False
    parts = parse_key(key)
    if parts not in ((source["repo"], source["run"], source["attempt"], source["sha"]),
                     (source["repo"], source["run"], source["attempt"], None)):
        return False
    if (source["status"] != "completed" or green["status"] != "completed"
            or green["conclusion"] != "success"
            or any(source[k] != green[k]
                   for k in ("repo", "head_repo", "workflow", "branch", "event"))):
        return False
    if reason == SUCCEEDED:
        return source == green and source["conclusion"] == "success"
    later_run = green["run"] > source["run"] and green["number"] > source["number"]
    later_attempt = (green["run"] == source["run"] and green["number"] == source["number"]
                     and green["attempt"] > source["attempt"] and green["sha"] == source["sha"])
    return reason == SUPERSEDED and source["conclusion"] in FAILED and (later_run or later_attempt)


def for_run(run: RunFacts, green: RunFacts | None, reason: str | None) -> dict[str, Any] | None:
    """No proof for older/malformed payloads, missing identities, or unsuccessful runs."""
    if green is None:
        return None
    data = {PROOF: {"version": 1, "source": _identity(run), "green": _identity(green)}}
    return data if valid(data, ci_key(run), reason) else None
