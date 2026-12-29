"""The decision of the reviewers written on GitHub for one exact revision of a pull request. No I/O."""
from __future__ import annotations

from typing import Any

Row = dict[str, Any]
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")


def _counts(review: Row, sha: str) -> bool:
    return (review.get("commit_id") == sha and review.get("state") != "DISMISSED"
            and review.get("author_association") in TRUSTED)


def _decision(review: Row) -> str | None:
    text = review.get("body") or ""
    lines = set(text.splitlines())
    if review.get("state") == "CHANGES_REQUESTED" or "VERDICT: BLOCK" in lines:
        return "block"
    if "VERDICT: PASS" in lines:
        return "pass"
    return "block" if "BLOCK" in text else None


def verdict(reviews: list[Row], sha: str) -> str:
    """pending, pass or block. The release train requires a whole verdict line on this exact revision."""
    result = "pending"
    for review in reviews:
        if _counts(review, sha):
            result = _decision(review) or result
    return result


def stopped_by(reviews: list[Row], sha: str) -> str | None:
    """The text of the review that stops this SHA, None while nothing does. Only a whole verdict line or requested
    changes decide here: the word BLOCK inside a text holds a release, but sends nobody back to work."""
    text: str | None = None
    for review in reviews:
        if not _counts(review, sha):
            continue
        body = review.get("body") or ""
        lines = {line.strip() for line in body.splitlines()}
        if review.get("state") == "CHANGES_REQUESTED" or "VERDICT: BLOCK" in lines:
            text = body.strip()
        elif "VERDICT: PASS" in lines:
            text = None
    return text
