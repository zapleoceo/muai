"""Verify CI checkout receipts against the immutable Git commit."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

Row = dict[str, Any]
Read = Callable[[str, Row], Awaitable[Row]]
RECEIPT = re.compile(r"qa-checkout-([1-9][0-9]*)-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})")
JOB_RECEIPT = re.compile(r"qa-checkout-v2-([1-9][0-9]*)-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{64})")


def artifact_matches(artifact: Row, run: Row) -> bool:
    source = artifact.get("workflow_run") or {}
    return (not artifact.get("expired") and source.get("id") == run["id"]
            and source.get("head_sha") == run["head_sha"])


async def artifacts(read: Read, source: str, run: Row) -> list[Row] | None:
    page = await read(f"{source}/actions/runs/{run['id']}/artifacts", {"per_page": 100})
    rows = page["artifacts"]
    if not isinstance(rows, list) or page["total_count"] != len(rows):
        return None
    prefix, job_prefix = f"qa-checkout-{run['run_attempt']}-", f"qa-checkout-v2-{run['run_attempt']}-"
    if any(a["name"].startswith(prefix) and not RECEIPT.fullmatch(a["name"])
           or a["name"].startswith(job_prefix) and not JOB_RECEIPT.fullmatch(a["name"]) for a in rows):
        return None
    return rows


async def checked_tree(read: Read, source: str, sha: str, parts: tuple[str, ...]) -> tuple[str, str] | None:
    merge, base, head, tree = parts
    if head != sha:
        return None
    commit = await read(f"{source}/git/commits/{merge}", {})
    if commit.get("sha") != merge or [p["sha"] for p in commit["parents"]] != [base, head] or commit["tree"]["sha"] != tree:
        return None
    return base, tree


async def first_attempt(read: Read, item: Row, run: Row, *, historical: bool) -> tuple[str, str] | None:
    if type(run.get("run_attempt")) is not int or run["run_attempt"] != 1:
        return None
    source = f"/repos/zapleoceo/{item['repo']}"
    page = await artifacts(read, source, run)
    if page is None:
        return None
    current = [(row, match) for row in page if (match := RECEIPT.fullmatch(row["name"])) and match[1] == "1"]
    if len(current) != 1 or current[0][0].get("expired"):
        return None
    artifact, match = current[0]
    if historical and (artifact.get("expired") is not False or not artifact_matches(artifact, run)):
        return None
    return await checked_tree(read, source, item["sha"], match.groups()[1:])
