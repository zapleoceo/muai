"""A merged pull request is reviewed like an open one, but only while its change is really in master."""
import httpx
import pytest
from dashboard.console import office_qa_github
from office_qa_legacy import legacy_review  # noqa: F401
from sqlalchemy import select
from test_office_qa_engine import (  # noqa: F401
    answer,
    card,
    drive,
    engine,
    events,
    file,
    github,
    poll,
    pull,
    run,
    state,
    submit,
)
from vera_mcp import qa_worker
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room import qa_landing, qa_source, qa_take, qa_verdict
from vera_shared.room.task_errors import TaskBusy

pytestmark = pytest.mark.asyncio
SHA, MERGE, REVERT, OTHER = "a" * 40, "d" * 40, "e" * 40, "f" * 40
OWN = "9" * 40  # a commit of the pull request before its head
ITEM = {"repo": "muai", "pr": 7, "sha": SHA}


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


# ── the engine ─────────────────────────────────────────────────────────

def _serve(github, *commits):  # noqa: F811
    """The engine's fake GitHub plus the history of master."""
    plain, github.pull = type(github).__call__, merged()

    def handle(request):
        path = request.url.path
        if path.endswith(f"/git/commits/{MERGE}"):
            return httpx.Response(200, json={"sha": MERGE, "tree": {"sha": getattr(github, "landed_tree", "c" * 40)},
                                             "parents": getattr(github, "parents", [])})
        if path.endswith("...master"):
            return httpx.Response(200, json={"behind_by": 0, "total_commits": len(commits), "commits": list(commits)})
        if path.endswith("/commits"):
            return httpx.Response(200, json=[commit(SHA)])
        return plain(github, request)
    return handle


@pytest.fixture
def served(monkeypatch, github):  # noqa: F811
    def use(*commits):
        handle, make = _serve(github, *commits), httpx.AsyncClient
        monkeypatch.setattr(qa_worker.ci_github, "client",
                            lambda *_: make(base_url="https://api.github.com", transport=httpx.MockTransport(handle)))
    return use


async def test_the_engine_reviews_a_merged_revision_once(engine, github, served):  # noqa: F811
    served(commit(MERGE))
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    assert passed.data["sha"] == SHA and passed.data["ci"] == run()["id"]
    assert (await submit())["status"] == "qa_submitted"  # validate GitHub evidence before reuse
    await poll()
    async with engine() as db:
        kinds = [e.kind for e in await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "code"))]
    assert kinds.count("qa_running") == kinds.count("qa_passed") == 2 and "qa_deployed" not in kinds
    assert (await events(engine, "qa_passed"))[-1].data["carried_from"] == passed.id


@pytest.mark.parametrize("linkless", [False, True, "stale_link"])
async def test_landed_repeat_preserves_historical_checkout(engine, github, served, linkless):  # noqa: F811
    served(commit(MERGE))
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    if linkless == "stale_link":
        github.runs[0]["pull_requests"][0]["base"] = {"ref": "master", "sha": OTHER}
    elif linkless:
        github.runs[0]["pull_requests"] = []
    github.pull = merged(base={**merged()["base"], "sha": OTHER})
    await submit()
    await poll()
    first, second = await events(engine, "qa_passed")
    assert second.data["carried_from"] == first.id
    assert second.data["base"] == "b" * 40 and second.data["tree"] == "c" * 40
    assert second.data["landed_merge"] == MERGE
    assert second.data["ci_attempt"] == first.data["ci_attempt"] == 1
    assert await state() == "qa_passed"


@pytest.mark.parametrize("obstacle", ["different_checkout", "different_landed_tree", "missing_attempt", "rerun",
                                      "wrong_run", "red", "missing_receipt", "foreign_receipt", "non_native_pass",
                                      "other_pr", "other_branch", "reverted"])
async def test_landed_repeat_does_not_carry_unproven_version(engine, github, served, obstacle):  # noqa: F811
    served(commit(MERGE))
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    if obstacle in ("different_checkout", "missing_attempt", "non_native_pass"):
        async with engine() as db:
            row = await db.get(RoomTaskEventRow, passed.id)
            data = dict(row.data)
            if obstacle == "different_checkout":
                data.update(base=OTHER, tree="1" * 40)
                github.runs = [run(head_commit={"tree_id": "1" * 40})]  # same complete diff, not the tested checkout
            elif obstacle == "missing_attempt":
                data.pop("ci_attempt")
            else:
                row.source_kind = "human"
            row.data = data
            await db.commit()
    if obstacle == "different_landed_tree":
        github.landed_tree = "1" * 40
    elif obstacle == "rerun":
        github.runs = [run(run_attempt=2)]
    elif obstacle == "wrong_run":
        github.runs[0]["id"] = 30
    elif obstacle == "red":
        github.runs[0]["conclusion"] = "failure"
    elif obstacle == "missing_receipt":
        github.no_receipt = True
    elif obstacle == "foreign_receipt":
        github.artifacts = [{"name": f"qa-checkout-1-{'e'*40}-{'b'*40}-{SHA}-{'c'*40}",
                             "expired": False, "workflow_run": {"id": 30, "head_sha": SHA}}]
    elif obstacle == "other_pr":
        github.runs[0]["pull_requests"][0]["number"] = 8
    elif obstacle == "other_branch":
        github.runs[0]["pull_requests"][0]["base"]["ref"] = "not-master"
    elif obstacle == "reverted":
        served(commit(MERGE), undo(MERGE))
    github.pull = merged(base={**merged()["base"], "sha": OTHER})
    await submit()
    await poll()
    assert len(await events(engine, "qa_passed")) == 1
    unproven = {"red": "qa_submitted", "missing_receipt": "qa_fallback", "foreign_receipt": "qa_fallback",
                "other_pr": "qa_fallback", "reverted": "qa_rejected"}
    assert await state() == unproven.get(obstacle, "qa_running")  # a proven build gets a fresh look


async def test_landed_repeat_with_same_base_and_other_tree_starts_independent_qa(engine, github, served):  # noqa: F811
    served(commit(MERGE))
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    github.landed_tree = "1" * 40
    await submit()
    await poll()
    assert len(await events(engine, "qa_passed")) == 1
    assert await state() == "qa_running"


@pytest.mark.parametrize("changed", ["rerun", "newer_preview", "revert"])
async def test_landed_repeat_rechecks_github_after_checkout(engine, github, served, monkeypatch, changed):  # noqa: F811
    served(commit(MERGE))
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    github.pull = merged(base={**merged()["base"], "sha": OTHER})
    await submit()
    original = office_qa_github.checkout_proof

    async def checkout(item, current, **kwargs):
        proof = await original(item, current, **kwargs)
        if kwargs.get("historical"):
            if changed == "rerun":
                github.runs = [run(run_attempt=2, status="in_progress", conclusion=None)]
            elif changed == "newer_preview":
                github.runs.append(run(id=30, run_number=6))  # a newer green run without the carried proof
            else:
                served(commit(MERGE), undo(MERGE))
        return proof

    monkeypatch.setattr(office_qa_github, "checkout_proof", checkout)
    await poll()
    assert len(await events(engine, "qa_passed")) == 1
    assert await state() == ("qa_running" if changed == "revert" else "qa_running" if changed == "newer_preview"
                             else "qa_fallback")
    if changed == "revert":
        await drive([answer()])
        assert await state() == "qa_rejected"


async def test_landed_pass_rechecks_independence_after_network_read(engine, github, served, monkeypatch):  # noqa: F811
    served(commit(MERGE))
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    async with engine() as db:
        old = await db.get(RoomTaskEventRow, passed.id)
        old.data = {**old.data, "reviewed_by": "claude-duet"}
        await db.commit()
    github.runs[0]["pull_requests"] = []  # _restore_landed performs the first network checkout read
    github.pull = merged(base={**merged()["base"], "sha": OTHER})
    await submit()
    original = office_qa_github.checkout_proof
    changed = False

    async def checkout(item, current, **kwargs):
        nonlocal changed
        proof = await original(item, current, **kwargs)
        if not changed:
            changed = True
            async with engine() as db:
                db.add(RoomTaskEventRow(room="main", task_id="code", kind="claimed", agent="claude-duet",
                                        fencing_token=2, data={}))
                db.add(RoomTaskEventRow(room="main", task_id="code", kind="progress", agent="claude-duet",
                                        fencing_token=2, data={}, text="Работал после проверки"))
                await db.commit()
        return proof

    monkeypatch.setattr(office_qa_github, "checkout_proof", checkout)
    await poll()
    assert changed and len(await events(engine, "qa_passed")) == 1
    assert await state() == "qa_fallback"


LINKLESS = {"exact": "qa_passed", "package": "qa_passed", "base": "qa_passed", "foreign": "qa_fallback",
            "checkout": "qa_fallback", "rerun": "qa_submitted", "newer": "qa_running", "race": "qa_running"}


@pytest.mark.parametrize("case", LINKLESS)
async def test_merge_drops_ci_link_during_review(engine, github, served, case, monkeypatch):  # noqa: F811
    await card(engine)
    await submit()
    await poll()
    assert await state() == "qa_running"
    served(commit(MERGE))
    github.parents = [{"sha": "b" * 40}, {"sha": SHA}]
    github.pull["head"] = {**github.pull["head"], "ref": "topic"}
    github.runs[0] |= {"pull_requests": [], "head_branch": "topic"}
    if case == "package":
        github.landed_tree = OTHER
    elif case == "base":
        github.pull["base"]["sha"] = OTHER
    elif case == "foreign":
        github.runs[0]["pull_requests"] = [{"number": 8, "head": {"sha": SHA}}]
    elif case == "checkout":
        github.checkout_base = OTHER
    elif case == "rerun":
        github.runs[0] |= {"run_attempt": 2, "run_started_at": "2026-12-27T15:43:27Z"}
    elif case == "newer":
        github.runs.append(run(id=30, run_number=6, pull_requests=[], head_branch="topic", conclusion="failure"))
    elif case == "race":
        original = office_qa_github.checkout_proof

        async def checkout(*args, **kwargs):
            proof = await original(*args, **kwargs)
            github.runs.append(run(id=30, run_number=6, pull_requests=[], head_branch="topic", status="in_progress"))
            return proof

        monkeypatch.setattr(office_qa_github, "checkout_proof", checkout)
    await drive([answer()])
    assert await state() == LINKLESS[case]
    if LINKLESS[case] == "qa_passed":
        [passed] = await events(engine, "qa_passed")
        # the tree of a package differs from the tested one, so it is not named as the landed proof
        assert passed.data.get("landed_merge") == (None if case == "package" else MERGE)


async def test_a_card_submitted_after_the_merge_is_reviewed_by_the_server(engine, github, served):  # noqa: F811
    served(commit(MERGE))
    github.pull = merged(base={**merged()["base"], "sha": OTHER}, head={**merged()["head"], "ref": "topic"})
    github.runs = [run(pull_requests=[], head_branch="topic")]
    github.landed_tree = OTHER
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    assert passed.data["base"] == "b" * 40 and passed.data["ci_attempt"] == 1
    assert not await events(engine, "qa_fallback")


async def test_the_engine_waits_for_green_ci_of_a_merged_revision(engine, github, served):  # noqa: F811
    served(commit(MERGE))
    github.runs = [run(conclusion="failure")]
    await card(engine)
    await submit()
    await poll()
    assert await state() == "qa_submitted"


async def test_a_revert_during_the_review_blocks_the_verdict(engine, github, served):  # noqa: F811
    served(commit(MERGE))
    await card(engine)
    await submit()
    await poll()
    served(commit(MERGE), undo(MERGE))
    await drive([answer()])
    [refused] = await events(engine, "qa_rejected")
    assert "отменён" in refused.text and not await events(engine, "qa_passed")


# ── the server reviewer and a person ───────────────────────────────────

async def test_the_server_reads_the_diff_of_a_merged_revision(github, served):  # noqa: F811
    served(commit(MERGE))
    async with qa_worker.ci_github.client() as http:
        assert await qa_worker.review_diff(http, ITEM) == ("b" * 40, file("a.py"))
        served(commit(MERGE), undo(MERGE))
    async with qa_worker.ci_github.client() as http:
        with pytest.raises(qa_worker.ReviewSourceMismatch, match="отменён"):
            await qa_worker.review_diff(http, ITEM)


async def test_a_person_accepts_a_merged_revision_but_never_the_own_one(engine, github, served, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OFFICE_QA_ENGINE", "0")
    plain = _serve(github, commit(MERGE))
    make = httpx.AsyncClient

    def handle(request):
        if request.url.path.endswith("/actions/runs/29"):
            return httpx.Response(200, json=github.runs[0])
        return plain(request)
    monkeypatch.setattr(qa_worker.ci_github, "client",
                        lambda *_: make(base_url="https://api.github.com", transport=httpx.MockTransport(handle)))
    await card(engine)  # the developer is dot
    revision = (await submit())["revision"]
    with pytest.raises(TaskBusy):
        await qa_take.take("main", "code", revision, SHA, "dot")
    with pytest.raises(TaskBusy):
        await qa_take.take("main", "code", revision, OTHER, "claude-duet")
    taken = await qa_take.take("main", "code", revision, SHA, "claude-duet")
    assigned = await qa_take.assignment("main", "code", taken["revision"], "claude-duet", SHA)
    github.runs = [run(conclusion="failure")]
    with pytest.raises(qa_worker.ReviewSourceMismatch, match="CI"):
        await qa_worker.manual_proof(assigned, 29, True)
    github.runs = [run()]
    github.no_receipt = True  # legacy CI without the checkout artifact remains independently reviewable
    proof = await qa_worker.manual_proof(assigned, 29, True)
    await qa_verdict.finish("main", "code", taken["revision"], True, "Проверено", reviewer="claude-duet", evidence=proof)
    assert await state() == "qa_passed"


@pytest.mark.parametrize("legacy", [False, True])
async def test_manual_checkout_fallback_records_the_tested_tree(engine, github, monkeypatch, legacy):  # noqa: F811
    plain = _serve(github, commit(MERGE))
    github.pull["head"]["ref"] = "topic"
    github.checkout_base = "5" * 40
    github.landed_tree = "6" * 40
    github.runs = [run(head_branch="topic", pull_requests=[], head_commit={"tree_id": OTHER})]
    github.no_receipt = True

    def handle(request):
        if request.url.path.endswith("/actions/runs/29"):
            return httpx.Response(200, json=github.runs[0])
        return plain(request)

    monkeypatch.setattr(qa_worker.ci_github, "client", lambda *_: httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(handle)))
    await card(engine)
    revision = (await submit())["revision"]
    if legacy:
        running, _, _ = await qa_take.start("main", "code", revision, 29, github.pull["base"]["sha"],
                                            "c" * 40, run="engine")
        await qa_verdict.finish("main", "code", running, None, "Проверить checkout",
                                evidence={"checkout_fallback": True})
    else:
        await qa_verdict.missing_checkout("main", "code", revision, github.pull["base"]["sha"])
    fallback = (await events(engine, "qa_fallback"))[-1]
    if legacy:
        async with engine() as db:
            technical = await db.get(RoomTaskEventRow, fallback.id)
            technical.data = {key: value for key, value in technical.data.items() if key != "checkout_fallback"}
            technical.text = "Привязка сборки не подтверждена."
            await db.commit()
    taken = await qa_take.take("main", "code", fallback.id, SHA, "claude-duet")
    if legacy:
        async with engine() as db:
            reserve = await db.get(RoomTaskEventRow, taken["revision"])
            assert reserve.data["submission"] == revision
            assert reserve.data["checkout_fallback"] is True
            reserve.data = {key: value for key, value in reserve.data.items() if key != "checkout_fallback"}
        with pytest.raises(TaskBusy, match="checkout"):
            await qa_verdict.finish("main", "code", taken["revision"], True, "Проверен исходный PR",
                                    reviewer="claude-duet", evidence={
                                        "ci": 29, "ci_status": "success", "sha": SHA,
                                        "base": github.pull["base"]["sha"], "tree": OTHER,
                                    })
    assigned = await qa_take.assignment("main", "code", taken["revision"], "claude-duet", SHA)
    assert assigned["checkout_fallback"] is True
    with pytest.raises(qa_worker.ReviewSourceMismatch, match="checkout"):
        await qa_worker.manual_proof(assigned, 29, True)
    assert await state() == "qa_fallback"

    github.no_receipt = False
    with pytest.raises(qa_worker.ReviewSourceMismatch, match="checkout"):
        await qa_worker.manual_proof(assigned, 29, True)
    github.pull["base"]["sha"] = github.checkout_base
    proof = await qa_worker.manual_proof(assigned, 29, True)
    await qa_verdict.finish("main", "code", taken["revision"], True, "Проверен исходный PR",
                            reviewer="claude-duet", evidence=proof)
    [passed] = await events(engine, "qa_passed")
    assert passed.data["base"] == github.checkout_base
    assert passed.data["tree"] == "c" * 40 and passed.data["ci_attempt"] == 1
    assert not await events(engine, "qa_deployed")
