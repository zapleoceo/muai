"""Read-only evidence for one card's contribution to a package. Never use PR prose."""
from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass
from typing import Any

from vera_shared.office.mail_intake import ci_github
from vera_shared.room.qa import SHA
from vera_shared.room.qa_membership import Inventory, Source, inclusion, membership


def valid_branch(ref: object) -> bool:
    """Require a non-empty Git branch, never treat malformed evidence as an ordinary PR."""
    return (isinstance(ref, str) and bool(ref) and ref != "@" and not ref.startswith("-")
            and not ref.endswith(".") and ".." not in ref and "@{" not in ref
            and not re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\s", ref)
            and all(part and not part.startswith(".") and not part.endswith(".lock") for part in ref.split("/")))


def package_branch(ref: str) -> bool:
    """A conventional release branch needs evidence even on the first submission."""
    return bool(re.search(r"(?:^|/)(?:release|batch|train)(?:[-/]|$)", ref, re.I))


@dataclass(frozen=True)
class Snapshot:
    source: Source
    repo: str
    pr: int
    head: str
    tree: str
    fork: str
    included: bool

    def record(self) -> dict[str, Any]:
        return asdict(self)

    def decision(self, expected: Source) -> str:
        inventory = Inventory(self.repo, self.pr, self.head, self.tree, (self.source,) if self.included else ())
        return membership(source=expected, repo=self.repo, pr=self.pr, head=self.head, tree=self.tree,
                          verified=inventory, current_lease=True, paused_or_waiting=False)


def _sha(value: str) -> str:
    if not SHA.fullmatch(value):
        raise ValueError("invalid sha")
    return value


async def _pull(http, repo: str, pr: int) -> tuple[str, str, str, str | None]:
    full = f"zapleoceo/{repo}"
    pull = await ci_github.get(http, f"/repos/{full}/pulls/{pr}")
    head, base = pull["head"], pull["base"]
    if (type(pull["number"]) is not int or pull["number"] != pr or base["ref"] != "master"
            or not valid_branch(head["ref"])
            or any(side["repo"]["full_name"].casefold() != full.casefold() for side in (base, head))):
        raise ValueError("unverified pull")
    merge = _sha(pull["merge_commit_sha"]) if pull.get("merged") is True else None
    return _sha(head["sha"]), _sha(base["sha"]), head["ref"], merge


async def _tree(http, root: str, commit: str) -> tuple[str, dict[str, str]]:
    body = await ci_github.get(http, f"{root}/git/commits/{_sha(commit)}")
    tree = _sha(body["tree"]["sha"])
    data = await ci_github.get(http, f"{root}/git/trees/{tree}", {"recursive": 1})
    if (body["sha"] != commit or data["sha"] != tree or data["truncated"] is not False
            or not isinstance(data["tree"], list) or not data["tree"]):
        raise ValueError("incomplete tree")
    entries: dict[str, str] = {}
    modes = {"tree": ("040000",), "commit": ("160000",), "blob": ("100644", "100755", "120000")}
    seen = set()
    for entry in data["tree"]:
        path, kind, mode, oid = entry["path"], entry["type"], entry["mode"], _sha(entry["sha"])
        if not isinstance(path, str) or not path or path in seen or mode not in modes[kind]:
            raise ValueError("invalid git entry")
        seen.add(path)
        if kind != "tree":  # a sibling change alters the directory's object id
            entries[path] = f"{mode} {kind} {oid}"
    return tree, entries


async def standalone(pr: int, sha: str) -> bool:
    """An old unstamped submission on a release branch needs an explicit source before review."""
    try:
        async with asyncio.timeout(8), ci_github.client() as http:
            head, _, ref, _ = await _pull(http, "muai", pr)
            return sha == head and not package_branch(ref)
    except (ci_github.GithubUnavailable, TimeoutError, AttributeError, KeyError, TypeError, ValueError):
        return False


async def _snapshot(http, repo: str, pr: int, source: Source, fork: str | None,
                    delivered: str | None) -> Snapshot | None:
    root = f"/repos/zapleoceo/{repo}"
    target = await _pull(http, repo, pr)
    origin = await _pull(http, repo, source.pr)
    head, base, _, merge = target
    if package_branch(origin[2]) or source.pr == pr:
        return None
    if origin[0] != source.sha:
        # No diff verdict on a replacement revision. Preserve the old source identity for PM.
        tree, _ = await _tree(http, root, head)
        if origin != await _pull(http, repo, source.pr) or target != await _pull(http, repo, pr):
            return None
        return Snapshot(source, repo, pr, head, tree, fork or "", False)
    if not fork:
        diff = await ci_github.get(http, f"{root}/compare/{base}...{source.sha}", {"per_page": 1})
        if diff["base_commit"]["sha"] != base or diff["status"] not in ("ahead", "diverged"):
            return None
        fork = _sha(diff["merge_base_commit"]["sha"])
    (_, old), (_, changed), (tree, result) = await asyncio.gather(
        _tree(http, root, fork), _tree(http, root, source.sha), _tree(http, root, head))
    status = inclusion(old, changed, result, complete=True)
    if delivered and status == "included":
        if not merge:
            return None
        if delivered != merge:
            diff = await ci_github.get(http, f"{root}/compare/{merge}...{_sha(delivered)}", {"per_page": 1})
            if diff["status"] != "ahead" or diff["base_commit"]["sha"] != merge:
                return None
        _, final = await _tree(http, root, delivered)
        status = inclusion(old, changed, final, complete=True)
    if (status == "unknown" or origin != await _pull(http, repo, source.pr)
            or target != await _pull(http, repo, pr)):
        return None
    return Snapshot(source, repo, pr, head, tree, fork, status == "included")


async def read(repo: str, pr: int, source: Source, fork: str | None = None,
               delivered: str | None = None) -> Snapshot | None:
    """Bound the check under the card lock. Temporary failures leave the submission intact."""
    try:
        async with asyncio.timeout(12), ci_github.client() as http:
            return await _snapshot(http, repo, pr, source, fork, delivered)
    except (ci_github.GithubUnavailable, TimeoutError, AttributeError, KeyError, TypeError, ValueError):
        return None
