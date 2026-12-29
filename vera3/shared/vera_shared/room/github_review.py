"""The decision of the reviewers written on GitHub for one exact revision of a pull request. No I/O."""
from __future__ import annotations

from typing import Any

Row = dict[str, Any]
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
PUBLISHED = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")


def _decision(review: Row) -> str | None:
    text = review.get("body") or ""
    lines = set(text.splitlines())
    if review.get("state") == "CHANGES_REQUESTED" or "VERDICT: BLOCK" in lines:
        return "block"
    if "VERDICT: PASS" in lines:
        return "pass"
    return None


def last_decision(reviews: list[Row], sha: str) -> tuple[str, str]:
    """(pending, pass or block; the text of the review that decided it). The last decision on this SHA counts."""
    result = ("pending", "")
    for review in reviews:
        if (review.get("commit_id") != sha or review.get("state") not in PUBLISHED
                or review.get("author_association") not in TRUSTED):
            continue
        if decided := _decision(review):
            result = (decided, (review.get("body") or "").strip())
    return result


def verdict(reviews: list[Row], sha: str) -> str:
    """The release train requires a whole verdict line on this exact revision."""
    return last_decision(reviews, sha)[0]
