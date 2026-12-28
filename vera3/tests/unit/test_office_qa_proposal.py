from __future__ import annotations

import base64

import pytest
from vera_shared.room.qa_proposal import dropped_unapplied, proposed_changes

pytestmark = pytest.mark.asyncio

NEW, OLD, ZERO = "a" * 40, "b" * 40, "0" * 40
FLOW, SCRIPT, PATCH = ".github/workflows/x.yml", ".github/scripts/y.py", "office-proposed/run-7.patch"
TEXT = (f"diff --git a/{FLOW} b/{FLOW}\nindex {OLD}..{NEW} 100644\n--- a/{FLOW}\n+++ b/{FLOW}\n@@ -1 +1 @@\n"
        f"diff --git a/{SCRIPT} b/{SCRIPT}\ndeleted file mode 100755\nindex {OLD}..{ZERO}\n")
BASE_FILES = {FLOW: (OLD, "100644"), SCRIPT: (OLD, "100755")}
APPLIED = {FLOW: (NEW, "100644")}
PULL = {"head": {"ref": "office/office/run-7", "sha": "head"}, "commits": 2}


def _github(*, before=BASE_FILES, after=APPLIED, **override):
    def tree(files):
        return {"truncated": False, "tree": [{"path": path, "sha": sha, "mode": mode, "type": "blob"}
                                             for path, (sha, mode) in files.items()]}

    answers = {
        "/r/commits": [{"sha": "drop"}, {"sha": "pub"}],
        "/r/pulls/1/commits": [{"sha": "pub"}, {"sha": "drop"}],
        "/r/commits/pub": {"files": [{"filename": PATCH, "status": "added"}]},
        "/r/commits/drop": {"files": [{"filename": PATCH, "status": "removed"}]},
        "/r/git/trees/pub": tree(before | {PATCH: ("patch", "100644")}),
        "/r/git/trees/head": tree(after),
        "/r/git/blobs/patch": {"content": base64.b64encode(TEXT.encode()).decode()},
    } | {key.replace("_", "/"): value for key, value in override.items()}

    async def read(path: str, _params: dict):
        return answers[path]

    return read


def test_the_patch_names_each_file_before_and_after() -> None:
    assert proposed_changes(TEXT) == {FLOW: ((OLD, "100644"), (NEW, "100644")), SCRIPT: ((OLD, "100755"), None)}
    added = f"diff --git a/{FLOW} b/{FLOW}\nnew file mode 100644\nindex {ZERO}..{NEW}\n"
    assert proposed_changes(added) == {FLOW: (None, (NEW, "100644"))}
    mode = f"diff --git a/{FLOW} b/{FLOW}\nold mode 100644\nnew mode 100755\n"
    assert proposed_changes(mode) == {FLOW: ((None, "100644"), (None, "100755"))}
    assert proposed_changes(f"diff --git a/{FLOW} b/{FLOW}\nold mode 100644\n") is None
    assert proposed_changes("diff --git a/x b/y\n") is None
    assert proposed_changes("") is None


async def test_the_reviewed_revision_holds_exactly_the_proposal() -> None:
    assert await dropped_unapplied(_github(), "/r", 1, PULL) is None


@pytest.mark.parametrize("after", [
    {FLOW: (OLD, "100644")},                                  # not applied
    {},                                                       # the edited file is gone
    {FLOW: (NEW, "100755")},                                  # another mode
    {FLOW: ("c" * 40, "100644")},                             # changed after the patch was applied
    APPLIED | {SCRIPT: (OLD, "100755")},                      # the deletion did not happen
])
async def test_another_final_tree_is_refused(after) -> None:
    assert "не совпадает" in await dropped_unapplied(_github(after=after), "/r", 1, PULL)


async def test_a_patch_that_does_not_start_from_its_tree_is_refused() -> None:
    before = BASE_FILES | {FLOW: ("c" * 40, "100644")}
    assert "исходному" in await dropped_unapplied(_github(before=before), "/r", 1, PULL)


@pytest.mark.parametrize("override", [
    {"_r_commits": None},
    {"_r_commits": [{"sha": "pub"}] * 100},
    {"_r_pulls_1_commits": [{"sha": "pub"}]},
    {"_r_commits_pub": {"files": [{"filename": "a", "status": "added"}] * 300}},
    {"_r_commits_drop": {"files": [{"filename": PATCH, "status": "modified"}]}},
    {"_r_git_trees_head": {"truncated": True, "tree": []}},
    {"_r_git_blobs_patch": None},
], ids=["no-history", "full-history-page", "missing-commits", "cut-files", "edited-patch", "cut-tree", "no-blob"])
async def test_what_cannot_be_read_in_full_is_refused(override) -> None:
    assert "office-proposed/" in await dropped_unapplied(_github(**override), "/r", 1, PULL)


@pytest.mark.parametrize("mode_only", [False, True])
@pytest.mark.parametrize("continues", [True, False])
async def test_a_second_proposal_of_a_file_must_continue_the_first(continues: bool, mode_only: bool) -> None:
    start = NEW if continues else OLD
    last, mode = (start, "100755") if mode_only else ("d" * 40, "100644")
    change = "old mode 100644\nnew mode 100755" if mode_only else f"index {start}..{last} 100644"
    second = f"diff --git a/{FLOW} b/{FLOW}\n{change}\n"
    tree = [{"path": FLOW, "sha": start, "mode": "100644"}, {"path": "office-proposed/run-8.patch",
                                                            "sha": "second", "mode": "100644"}]
    read = _github(
        after={FLOW: (last, mode)},
        _r_commits=[{"sha": "pub"}, {"sha": "again"}],
        _r_pulls_1_commits=[{"sha": "pub"}, {"sha": "again"}],
        _r_commits_again={"files": [{"filename": "office-proposed/run-8.patch", "status": "added"}]},
        _r_git_trees_again={"truncated": False, "tree": tree},
        _r_git_blobs_second={"content": base64.b64encode(second.encode()).decode()})
    answer = await dropped_unapplied(read, "/r", 1, PULL)
    assert answer is None if continues else "не продолжает" in answer


async def test_a_deleted_file_that_became_a_directory_is_refused() -> None:
    after = APPLIED | {SCRIPT: ("e" * 40, "040000")}
    assert "не совпадает" in await dropped_unapplied(_github(after=after), "/r", 1, PULL)


async def test_commits_outside_the_pull_request_and_other_branches_are_ignored() -> None:
    elsewhere = [{"sha": "one"}, {"sha": "two"}]
    assert await dropped_unapplied(_github(after={}, _r_pulls_1_commits=elsewhere), "/r", 1, PULL) is None
    assert await dropped_unapplied(_github(_r_commits=[]), "/r", 1, PULL) is None
    for other in ({"head": {"ref": "claude/x", "sha": "head"}, "commits": 2}, {**PULL, "commits": 1}):
        assert await dropped_unapplied(_github(after={}), "/r", 1, other) is None
