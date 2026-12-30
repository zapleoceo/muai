"""Find the last deployment attempt even when an older workflow run was retried."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx

from vera_shared.office.auto_release.config import is_deploy_run
from vera_shared.office.mail_intake import ci_github

PAGE = 100
MAX_RESULTS = 1000  # GitHub Actions limits filtered searches.
RETRY_WINDOW = timedelta(days=30)


def _started(run: dict[str, Any]) -> datetime | None:
    stamp = run.get("run_started_at")
    if not isinstance(stamp, str):
        return None
    try:
        value = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return value if value.tzinfo else None


async def latest_deploy(http: httpx.AsyncClient, repo: str, workflow: int, base: str,
                        failures: list[tuple[int, int]]) -> dict[str, Any] | None:
    """A complete window and a unique last start are required before accepting a receipt."""
    api = f"/repos/{repo}/actions"
    starts = []
    for run_id, attempt in failures:
        failed = await ci_github.get(http, f"{api}/runs/{run_id}/attempts/{attempt}")
        start = _started(failed)
        if not start or (failed.get("id"), failed.get("run_attempt")) != (run_id, attempt):
            return None
        starts.append(start)
    if not starts:
        return None
    cutoff = max(starts)
    # GitHub orders by original run, not by retry. Any run created during the
    # preceding 30 days could have been re-run after the incident.
    params = {"branch": base, "created": f">={(cutoff - RETRY_WINDOW).date()}", "per_page": PAGE}
    seen: set[int] = set()
    total = None
    candidates = []
    for page in range(1, MAX_RESULTS // PAGE + 1):
        body = await ci_github.get(http, f"{api}/workflows/{workflow}/runs", {**params, "page": page})
        runs = body.get("workflow_runs")
        if total is None:
            total = body.get("total_count")
        if (type(total) is not int or not 0 < total < MAX_RESULTS or body.get("total_count") != total
                or not isinstance(runs, list) or len(runs) != min(PAGE, total - len(seen))):
            return None
        for run in runs:
            if type(run.get("id")) is not int or run["id"] in seen or not run.get("event"):
                return None
            seen.add(run["id"])
            if not is_deploy_run(repo, run):
                continue
            start = _started(run)
            if not start or run.get("head_branch") != base or type(run.get("run_attempt")) is not int:
                return None
            if start > cutoff:
                candidates.append((start, run))
        if len(seen) == total:
            break
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    when, newest = candidates[0]
    if len(candidates) > 1 and candidates[1][0] == when:
        return None
    if (newest.get("status"), newest.get("conclusion")) != ("completed", "success"):
        return None
    return newest
