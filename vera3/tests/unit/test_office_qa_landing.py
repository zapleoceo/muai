"""A merged pull request counts only while its change is really in master."""
import pytest
from vera_shared.room import qa_landing, qa_source

pytestmark = pytest.mark.asyncio
SHA, MERGE, REVERT, OTHER = "a" * 40, "d" * 40, "e" * 40, "f" * 40
OWN = "9" * 40  # a commit of the pull request before its head
ITEM = {"repo": "muai", "pr": 7, "sha": SHA}
REPO = {"full_name": "zapleoceo/muai"}


def pull(**changes):
    return {"state": "open", "draft": False, "changed_files": 1, "base": {"ref": "master", "sha": "b" * 40, "repo": REPO},
            "head": {"sha": SHA, "repo": REPO}, **changes}


def merged(**changes):
    return pull(**{"number": 7, "state": "closed", "merged": True, "merge_commit_sha": MERGE, **changes})


def commit(sha, message="feat: x"):
    return {"sha": sha, "commit": {"message": message}}


def undo(sha, by=REVERT, title='Revert "feat: x"'):
    return commit(by, f"{title}\n\nThis reverts commit {sha}.")


class Master:
    """GitHub answers about the commits of master after the head of the pull request."""

    def __init__(self, *commits, behind=0, total=None):
        self.commits, self.behind, self.total, self.calls = list(commits), behind, total, []

    async def get(self, path, params):
        self.calls.append(path)
        at = (params["page"] - 1) * params["per_page"]
        if path == "/repos/zapleoceo/muai/pulls/7/commits":
            return [commit(OWN), commit(SHA)][at:]
        assert path in {f"/repos/zapleoceo/muai/compare/{sha}...master" for sha in (SHA, OTHER)}
        return {"behind_by": self.behind, "total_commits": self.total or len(self.commits),
                "commits": self.commits[at:at + params["per_page"]]}


async def problem(master, item=ITEM, **changes):
    return qa_source.pull_problem(item, await qa_landing.with_landing(master.get, "muai", merged(**changes)))


@pytest.mark.parametrize("master", [
    Master(commit(MERGE)),
    # a package: "Merge PR #7" in the release branch, then the merge of release/*, which GitHub names for PR 7
    Master(commit(OTHER, "Merge PR #7"), commit(MERGE, "Merge pull request #9 from zapleoceo/release/1")),
    Master(commit(MERGE), behind=2),  # squash: the head itself never enters master
    Master(commit(MERGE), undo(OTHER)),
    Master(commit(MERGE), commit(OTHER, 'Revert "fix (#77)"\n\nReverts zapleoceo/muai#77')),
    Master(commit(MERGE), undo(MERGE), undo(REVERT, OTHER, 'Revert "Revert "feat: x (#7)""')),
    Master(*[commit(f"{n:040x}") for n in range(150)], commit(MERGE)),
])
async def test_a_merge_that_is_in_master_is_accepted(master):
    assert await problem(master) is None


async def test_fast_forward_needs_the_head_in_master():
    assert await problem(Master(), merge_commit_sha=SHA) is None
    assert "нет в master" in await problem(Master(behind=1), merge_commit_sha=SHA)


@pytest.mark.parametrize("change", [
    undo(MERGE), undo(SHA), undo(OWN), undo(MERGE[:12]),
    commit(REVERT, 'Revert "Merge PR #7"\n\nno sha'), commit(REVERT, "undo\n\nReverts zapleoceo/muai#7"),
])
async def test_a_reverted_change_is_refused(change):
    master = Master(commit(MERGE), change)
    checked = await qa_landing.with_landing(master.get, "muai", merged())
    reason = qa_source.pull_problem(ITEM, checked)
    assert "отменён" in reason and REVERT in reason
    assert checked[qa_landing.LANDING_REVERT] == REVERT


async def test_a_revert_that_came_back_is_refused_again():
    third = undo(OTHER, "1" * 40)
    assert "отменён" in await problem(Master(commit(MERGE), undo(MERGE), undo(REVERT, OTHER), third))


async def test_a_revert_inside_the_package_counts():
    assert "отменён" in await problem(Master(commit(OTHER, "Merge PR #7"), undo(OTHER, title='Revert "Merge PR #7"'),
                                             commit(MERGE)))


async def test_a_merge_missing_from_master_is_refused():
    assert "нет в master" in await problem(Master(commit(OTHER)))


async def test_history_too_long_to_read_is_not_a_pass():
    master = Master(*[commit(MERGE)] * 1000, total=1001)
    assert "1000 коммитов" in await problem(master)
    assert len(master.calls) == qa_landing.PAGES


@pytest.mark.parametrize(("changes", "reason"), [
    ({"merged": False}, "закрыт без слияния"),
    ({"head": {"sha": OTHER, "repo": {"full_name": "zapleoceo/muai"}}}, f"Последний: {OTHER}"),
    ({"base": {"ref": "release/1", "sha": "b" * 40, "repo": {"full_name": "zapleoceo/muai"}}}, "release/1"),
    ({"head": {"sha": SHA, "repo": {"full_name": "fork/muai"}}}, "zapleoceo/muai"),
])
async def test_other_pull_requests_stay_refused_with_their_reason(changes, reason):
    assert reason in await problem(Master(commit(MERGE)), **changes)


async def test_merged_without_the_facts_of_master_is_refused():
    assert "Не проверено" in qa_source.pull_problem(ITEM, merged())


async def test_an_open_pull_request_costs_no_extra_request():
    master = Master()
    assert await qa_landing.with_landing(master.get, "muai", pull()) == pull() and not master.calls
