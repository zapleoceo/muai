"""Is this exactly the submitted revision, and which CI run proves it. Facts from GitHub, no I/O."""
from __future__ import annotations

import re
from typing import Any

from vera_shared.room import qa
from vera_shared.room.qa_landing import LANDING, release_branch

#: The workflow whose result on the pull request is the CI of the project.
WORKFLOWS = {"muai": "deploy", "sniffer": "quality", "AIbroker": "deploy", "veranda_my": "ci"}
Row = dict[str, Any]
#: the broker's patch of the files a server executor may only propose (AIbroker, executor_publish.py)
PROPOSED_PATCH = re.compile(r"office-proposed/run-[0-9]+\.patch")
_DIFFED_PATCH = re.compile(rf"^diff --git a/({PROPOSED_PATCH.pattern}) b/\1\n(?!deleted file)", re.MULTILINE)


def unapplied(names: list[str]) -> str | None:
    """Why a change that still carries a proposal patch cannot be accepted; None without one."""
    found = sorted(name for name in names if PROPOSED_PATCH.fullmatch(name))
    if not found:
        return None
    return (f"В PR лежит неприменённый патч {', '.join(found)}: прочитайте, выполните git apply --index, "
            "удалите файл, дождитесь CI и сдайте новый SHA.")


def unapplied_in_diff(diff: str) -> str | None:
    return unapplied(_DIFFED_PATCH.findall(diff))


def _full_name(side: Row | None) -> str:
    return str((side or {}).get("full_name") or "").lower()


def pull_problem(item: Row, pull: Row) -> str | None:
    """Why this pull request is not the submitted revision; None if it is.

    A merged pull request counts only with the facts of `qa_landing.with_landing`."""
    repository = f"zapleoceo/{item['repo']}".lower()
    head, base = pull["head"], pull["base"]
    if _full_name(head.get("repo")) != repository or _full_name(base.get("repo")) != repository:
        return f"Ветка и база PR должны быть в {repository}."
    branch = release_branch(item["repo"])
    if base["ref"] != branch or not qa.SHA.fullmatch(base["sha"]):
        return f"PR направлен в {base['ref']}, а нужен PR в {branch}."
    if head["sha"] != item["sha"]:
        return f"Сдан не последний SHA этого PR. Последний: {head['sha']}."
    if pull["state"] == "open":
        return None
    if pull.get("merged") is not True:
        return "PR закрыт без слияния. Сдайте открытый или слитый PR."
    return str(pull.get(LANDING, f"Не проверено, что слияние дошло до {branch}.")) or None


def moved_head(item: Row, pull: Row) -> str | None:
    """The last SHA of the submitted pull request when it is not the submitted one; the review follows it."""
    repository, head = f"zapleoceo/{item['repo']}".lower(), pull["head"]
    own = _full_name(head.get("repo")) == repository == _full_name(pull["base"].get("repo"))
    return head["sha"] if own and head["sha"] != item["sha"] and qa.SHA.fullmatch(head["sha"]) else None


def own_run(item: Row, run: Row) -> bool:
    """The run belongs to the project CI of this pull request revision."""
    if item.get("review_base"):
        links = run.get("pull_requests") or []
        if not any(p.get("number") == item["pr"] and (p.get("head") or {}).get("sha") == item["sha"]
                   and (p.get("base") or {}).get("sha") == item["review_base"] for p in links):
            return False
        if not qa.SHA.fullmatch((run.get("head_commit") or {}).get("tree_id") or ""):
            return False
    return (run.get("head_sha") == item["sha"] and run.get("event") == "pull_request"
            and _full_name(run.get("head_repository")) == f"zapleoceo/{item['repo']}".lower()
            and run.get("path") == f".github/workflows/{WORKFLOWS[item['repo']]}.yml")


def latest_run(item: Row, runs: list[Row]) -> Row | None:
    """The newest own run: a later attempt or run replaces the earlier result."""
    own = [run for run in runs if own_run(item, run)]
    return max(own, key=lambda r: (r["run_number"], r.get("run_attempt") or 1), default=None)



def latest_linked_run(item: Row, runs: list[Row]) -> Row | None:
    """Newest own run linked to the exact PR and source; its base needs checkout verification."""
    def linked(r):
        return any(p.get("number") == item["pr"] and (p.get("head") or {}).get("sha") == item["sha"]
                   for p in r.get("pull_requests") or [])
    # An explicitly different PR can be ignored, an unlinked newer run cannot.
    latest = latest_run(item, [r for r in runs if not r.get("pull_requests") or linked(r)])
    return latest if latest and linked(latest) else None


def landed_run(item: Row, pull: Row, runs: list[Row]) -> Row | None:
    """Newest own run of a merged pull request. GitHub drops its PR link after the merge, the branch and the SHA stay.

    What the run checked out still has to come from its checkout receipt."""
    branch = pull["head"].get("ref")
    if pull.get("merged") is not True or not branch:
        return None
    ours = [r for r in runs if not (links := r.get("pull_requests") or [])
            or any(p.get("number") == item["pr"] and (p.get("head") or {}).get("sha") == item["sha"] for p in links)]
    latest = latest_run(item, ours)
    return latest if latest and latest.get("head_branch") == branch else None
