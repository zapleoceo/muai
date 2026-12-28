from __future__ import annotations

import base64

import pytest
from vera_shared.room.qa_proposal import dropped_unapplied, proposed_blobs

pytestmark = pytest.mark.asyncio

NEW, OLD = "a" * 40, "b" * 40
FLOW, PATCH = ".github/workflows/x.yml", "office-proposed/run-7.patch"
TEXT = (f"diff --git a/{FLOW} b/{FLOW}\nindex {OLD}..{NEW} 100644\n--- a/{FLOW}\n+++ b/{FLOW}\n"
        f"diff --git a/.github/scripts/y.py b/.github/scripts/y.py\ndeleted file mode 100644\nindex {OLD}..{'0' * 40}\n")


def _github(applied: str | None, status: str = "removed", own: bool = True, deleted: bool = True):
    async def read(path: str, params: dict):
        if path == "/r/commits":
            return [{"sha": "drop"}]
        if path == "/r/pulls/1/commits":
            return [{"sha": "drop" if own else "other"}]
        if path == "/r/commits/drop":
            name = {"filename": "gone.txt", "previous_filename": PATCH} if status == "renamed" else {"filename": PATCH}
            return {"sha": "drop", "parents": [{"sha": "had"}], "files": [{**name, "status": status}]}
        if path == f"/r/contents/{PATCH}":
            assert params == {"ref": "had"}
            return {"content": base64.b64encode(TEXT.encode()).decode()}
        if path == f"/r/contents/{FLOW}":
            return {"sha": applied} if applied else None
        assert path == "/r/contents/.github/scripts/y.py"
        return None if deleted else {"sha": OLD}

    return read


PULL = {"head": {"ref": "office/office/run-7", "sha": "head"}, "commits": 2}


def test_the_patch_names_what_each_file_becomes() -> None:
    assert proposed_blobs(TEXT) == {FLOW: NEW, ".github/scripts/y.py": None}
    assert proposed_blobs(f"diff --git a/{FLOW} b/{FLOW}\nold mode 100644\n") is None
    assert proposed_blobs("") is None


@pytest.mark.parametrize("status", ["removed", "renamed"])
async def test_a_dropped_patch_counts_only_when_applied(status: str) -> None:
    assert await dropped_unapplied(_github(NEW, status), "/r", 1, PULL) is None
    for read in (_github(OLD, status), _github(None, status), _github(NEW, status, deleted=False)):
        assert PATCH in await dropped_unapplied(read, "/r", 1, PULL)


async def test_commits_outside_the_pull_request_and_a_clean_history_are_ignored() -> None:
    assert await dropped_unapplied(_github(OLD, own=False), "/r", 1, PULL) is None

    async def nothing(path: str, _params: dict):
        assert path == "/r/commits"
        return []

    assert await dropped_unapplied(nothing, "/r", 1, PULL) is None
    for other in ({"head": {"ref": "claude/x", "sha": "head"}, "commits": 2}, {**PULL, "commits": 1}):
        assert await dropped_unapplied(_github(OLD), "/r", 1, other) is None
