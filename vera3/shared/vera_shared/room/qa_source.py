"""Is this exactly the submitted revision, and which CI run proves it. Facts from GitHub, no I/O."""
from __future__ import annotations

from typing import Any

from vera_shared.room import qa
from vera_shared.room.qa_landing import LANDING

#: The workflow whose result on the pull request is the CI of the project.
WORKFLOWS = {"muai": "deploy", "sniffer": "quality", "AIbroker": "deploy"}
Row = dict[str, Any]


def _full_name(side: Row | None) -> str:
    return str((side or {}).get("full_name") or "").lower()


def pull_problem(item: Row, pull: Row) -> str | None:
    """Why this pull request is not the submitted revision; None if it is.

    A merged pull request counts only with the facts of `qa_landing.with_landing`."""
    repository = f"zapleoceo/{item['repo']}".lower()
    head, base = pull["head"], pull["base"]
    if _full_name(head.get("repo")) != repository or _full_name(base.get("repo")) != repository:
        return f"Ветка и база PR должны быть в {repository}."
    if base["ref"] != "master" or not qa.SHA.fullmatch(base["sha"]):
        return f"PR направлен в {base['ref']}, а нужен PR в master."
    if head["sha"] != item["sha"]:
        return f"Сдан не последний SHA этого PR. Последний: {head['sha']}."
    if pull["draft"]:
        return "PR ещё черновик."
    if pull["state"] == "open":
        return None
    if pull.get("merged") is not True:
        return "PR закрыт без слияния. Сдайте открытый или слитый PR."
    return str(pull.get(LANDING, "Не проверено, что слияние дошло до master.")) or None


def own_run(item: Row, run: Row) -> bool:
    """The run belongs to the project CI of this pull request revision."""
    return (run.get("head_sha") == item["sha"] and run.get("event") == "pull_request"
            and _full_name(run.get("head_repository")) == f"zapleoceo/{item['repo']}".lower()
            and run.get("path") == f".github/workflows/{WORKFLOWS[item['repo']]}.yml")


def latest_run(item: Row, runs: list[Row]) -> Row | None:
    """The newest own run: a later attempt or run replaces the earlier result."""
    own = [run for run in runs if own_run(item, run)]
    return max(own, key=lambda r: (r["run_number"], r.get("run_attempt") or 1), default=None)
