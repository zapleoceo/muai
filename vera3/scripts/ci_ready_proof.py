"""Validate freshly fetched source metadata before ready CI may reuse exact proof."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

WORKFLOW = ".github/workflows/deploy.yml"
SHA = re.compile(r"[0-9a-f]{40}")


def eligible(
    run: dict[str, Any],
    attempt: dict[str, Any],
    artifacts: list[dict[str, Any]],
    *,
    repo: str,
    pr: int,
    checkout: tuple[str, str, str, str],
    now: datetime,
) -> bool:
    """Metadata prerequisite only; callers must also verify receipt contents and jobs.

    checkout is independently fetched merge/base/head/tree, never the event payload.
    run and attempt must be fetched again by every consumer, including release.
    """
    if (now.tzinfo is None or type(pr) is not int or pr <= 0
            or len(checkout) != 4
            or any(not isinstance(sha, str) or not SHA.fullmatch(sha) for sha in checkout)):
        return False
    merge, base, head, tree = checkout
    number, revision = run.get("id"), run.get("run_attempt")
    if any(type(value) is not int or value <= 0 for value in (number, revision)):
        return False
    for facts in (run, attempt):
        if (facts.get("id") != number or facts.get("run_attempt") != revision
                or facts.get("status") != "completed" or facts.get("conclusion") != "success"
                or facts.get("event") != "pull_request" or facts.get("path") != WORKFLOW
                or facts.get("head_sha") != head
                or not isinstance(facts.get("repository"), dict)
                or facts["repository"].get("full_name") != repo
                or not isinstance(facts.get("head_repository"), dict)
                or facts["head_repository"].get("full_name") != repo):
            return False
        pulls = facts.get("pull_requests")
        if (not isinstance(pulls, list) or len(pulls) != 1 or not isinstance(pulls[0], dict)
                or pulls[0].get("number") != pr):
            return False
    required = {
        f"qa-checkout-{revision}-{merge}-{base}-{head}-{tree}",
        f"qa-source-pr-{revision}-{pr}-{head}",
    }
    for name in required:
        matching = [item for item in artifacts if item.get("name") == name]
        if len(matching) != 1:
            return False
        artifact = matching[0]
        if (artifact.get("expired") is not False
                or type(artifact.get("id")) is not int or artifact["id"] <= 0
                or artifact.get("workflow_run", {}).get("id") != number):
            return False
        try:
            expires = datetime.fromisoformat(artifact["expires_at"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, TypeError, ValueError):
            return False
        if expires.tzinfo is None or expires <= now:
            return False
    return True
