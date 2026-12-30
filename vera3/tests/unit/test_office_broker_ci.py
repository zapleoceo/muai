"""CI сданного PR до запроса на выпуск: зелёный, красный, снятый, отсутствующий прогон, новый SHA."""
from __future__ import annotations

import re
from datetime import timedelta

import httpx
import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from sqlalchemy import select, update
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    _ready,
    env,
)
from test_office_broker_rework import _past, fresh_lines  # noqa: F401
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors import (
    broker_continue,
    broker_pr,
    broker_runs,
)
from vera_shared.office.executors.broker_ci import CONFLICT, NO_CI, CiWatch
from vera_shared.office.executors.broker_ci_github import full_ci
from vera_shared.office.executors.broker_instructions import apply_first
from vera_shared.office.executors.broker_pr import OwnPull, PullRequest
from vera_shared.office.executors.broker_return_kinds import REWORK_LIMIT
from vera_shared.office.executors.broker_return_state import AUTHOR_FIRST, SUBMITTED
from vera_shared.office.mail_intake.ci_rules import refers_to, verified_targets
from vera_shared.room import ci_hand_in, release_queue
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

PR = "https://github.com/zapleoceo/muai/pull/833"
BRANCH, SHA, MERGED = "office/office/run-101", "a" * 40, "b" * 40
BASE = "c" * 40
SESSION, OWNER = "5f3c0000-0000-4000-8000-000000000001", "claude-duet"
SECRET = "ghp_" + "Z" * 36
TEST = "tests/unit/test_lists.py::test_empty"
LOG = "\n".join(f"2026-12-26T10:00:00.1234567Z {line}" for line in (
    "collected 5 items", "=========== short test summary info ============",
    f"FAILED {TEST} - AssertionError: token={SECRET}", "1 failed, 4 passed",
    "##[error]Process completed with exit code 1.", "Cleaning up orphan processes"))


class GitHub:
    """PR, его прогоны CI, журналы заданий и вливание master."""

    def __init__(self) -> None:
        self.head, self.state, self.runs, self.merge, self.merges = SHA, "open", [], 422, 0
        self.mergeable = None
        self.draft, self.files = False, [{"filename": "vera3/shared/a.py"}]
        self.headers: dict[str, str] = {}
        self.said = "There are no new commits on the base branch."

    def ci(self, conclusion: str | None, sha: str = SHA, *, pr: int = 833, base: str = BASE) -> None:
        number = len(self.runs) + 1
        self.runs.append({
            "id": number, "run_number": number, "run_attempt": 1, "event": "pull_request", "head_sha": sha,
            "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
            "head_repository": {"full_name": "zapleoceo/muai"}, "path": ".github/workflows/deploy.yml",
            "head_commit": {"tree_id": "e" * 40},
            "pull_requests": [{"number": pr, "head": {"sha": sha}, "base": {"sha": base}}]})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/repos/zapleoceo/muai/")
        assert request.headers["authorization"] == "Bearer t0ken"
        if path == "pulls/833/update-branch":
            self.merges += 1
            if self.merge == 0:
                raise httpx.ReadTimeout("cut", request=request)
            return httpx.Response(self.merge, json={"message": self.said}, headers=self.headers)
        if path == "pulls/833":
            return httpx.Response(200, json={"state": self.state, "head": {"sha": self.head}, "draft": self.draft,
                                             "base": {"sha": BASE, "ref": "master"}, "mergeable": self.mergeable})
        if path == "pulls/833/files":
            return httpx.Response(200, json=self.files)
        if path == "actions/runs":
            sha = request.url.params["head_sha"]
            return httpx.Response(200, json={"workflow_runs": [r for r in self.runs if r["head_sha"] == sha]})
        if re.fullmatch(r"actions/runs/\d+/attempts/1/jobs", path):
            return httpx.Response(200, json={"jobs": [
                {"id": 7, "name": "test-shard (1)", "conclusion": "failure"},
                {"id": 8, "name": "docs", "conclusion": "success"}]})
        assert path == "actions/jobs/7/logs"
        return httpx.Response(200, text=LOG)


@pytest.fixture
def github(monkeypatch, tmp_path) -> GitHub:
    fake, token = GitHub(), tmp_path / "token"
    token.write_text("t0ken", encoding="utf-8")
    monkeypatch.setenv(broker_pr.TOKEN_FILE_ENV, str(token))
    monkeypatch.setenv(broker_pr.REPOS_ENV, "office=zapleoceo/muai")

    async def opened(*_) -> PullRequest:
        return PullRequest(PR)

    async def previous(*_) -> OwnPull:
        return OwnPull(True, BRANCH, fake.head, "master", "c" * 40)

    async def fine(*_) -> None:
        return None

    async def target(_project) -> tuple[str, str]:
        return OWNER, "ok"

    monkeypatch.setattr(broker_runs, "open_pull_request", opened)
    monkeypatch.setattr(broker_runs, "handover_problem", fine)
    monkeypatch.setattr(broker_continue, "previous_pull", previous)
    return fake


async def _finish(ex, broker, run_id: int = 101) -> None:
    broker.emit(run_id, "session.assigned", session_id=SESSION)
    broker.emit(run_id, "workspace.published", project_key="office", branch=BRANCH, head_sha=SHA, files=1)
    broker.emit(run_id, "run.completed", final_text="done")
    await ex.tick()


async def _handed_in(db) -> tuple:
    broker = FakeBroker()
    ex = await _ready(db, broker)
    await open_task(db, "t1")
    await ex.tick()
    await _finish(ex, broker)
    return ex, broker


async def _look(github: GitHub) -> None:
    await CiWatch(httpx.MockTransport(github)).poke()


async def _card(db) -> RoomTaskRow:
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", "t1"))


async def _messages(db) -> list[RoomMessageRow]:
    async with db() as s:
        return list(await s.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))


async def _time_is_up(db) -> None:
    async with db() as s:
        await s.execute(update(RoomTaskRow).values(waiting_until=utc_naive_now() - timedelta(seconds=1)))
        await s.commit()


async def test_release_is_asked_only_after_a_green_ci(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.ci(None)
    await _look(github)
    card = await _card(sqlite_db)
    assert card.status == "blocked" and card.waiting_until and SHA[:7] in card.waiting_reason
    assert refers_to(card.refs, verified_targets("zapleoceo/muai", 1, 1, SHA, [833]))
    assert await _messages(sqlite_db) == []
    github.runs.clear()
    github.ci("success")
    await _look(github)
    await _look(github)
    assert await _messages(sqlite_db) == []
    card = await _card(sqlite_db)
    assert card.note.startswith("CI исходного PR зелёный")
    assert release_queue.queued(card) and release_queue.who(card) == "office-release"
    assert sum(link.get("ref") == PR for link in card.refs) == 1


@pytest.mark.parametrize("before, asked", [(None, True), ("vera3/shared/a.py", False)])
async def test_docs_only_pr_is_released_without_waiting_for_a_run(
        sqlite_db, pickup, github, before, asked) -> None:  # noqa: F811
    github.files = [{"filename": "vera3/docs/office-dispatch.md", **({"previous_filename": before} if before else {})}]
    await _handed_in(sqlite_db)
    await _look(github)
    async with sqlite_db() as s:
        row = await s.scalar(select(RoomTaskRow))
    assert ("CI не нужен" in (row.note or "")) is asked


async def test_a_red_ci_returns_the_card_to_the_same_session_and_branch(sqlite_db, pickup, github) -> None:  # noqa: F811
    ex, broker = await _handed_in(sqlite_db)
    github.ci("failure")
    await _look(github)
    past = await _past(sqlite_db)
    assert past.rework and past.reworks == 1 and await _messages(sqlite_db) == []
    now = utc_naive_now()
    assert past.refusal("broker-other", now) == AUTHOR_FIRST and past.refusal(PRINCIPAL, now) is None
    assert past.refusal("broker-other", now + timedelta(hours=2)) is None
    await ex.tick()
    again = broker.submitted[1]
    assert (again.session_id, again.base_branch, again.base_sha) == (SESSION, BRANCH, SHA)
    assert TEST in again.prompt and "test-shard (1)" in again.prompt and "1 failed" in again.prompt
    assert SECRET not in again.prompt and "Cleaning up" not in again.prompt
    assert "доработка №1, CI исходного PR красный" in again.prompt


async def test_a_red_ci_with_an_unapplied_patch_goes_to_the_reviewer(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    async def opened(*_) -> PullRequest:
        return PullRequest(PR, notice=apply_first(["office-proposed/run-101.patch"]))

    monkeypatch.setattr(broker_runs, "open_pull_request", opened)
    _, broker = await _handed_in(sqlite_db)
    github.ci("failure")
    await _look(github)
    assert await _messages(sqlite_db) == []
    assert "Нужно применить служебный патч" in (await _card(sqlite_db)).note
    assert (await _past(sqlite_db)).reworks == 0 and len(broker.submitted) == 1
    assert (await _card(sqlite_db)).note.startswith("CI красный до применения патча")


async def test_a_refused_session_starts_a_clean_one(sqlite_db, pickup, github) -> None:  # noqa: F811
    ex, broker = await _handed_in(sqlite_db)
    github.ci("failure")
    await _look(github)
    broker.keeps_sessions = False
    await ex.tick()
    assert broker.submitted[-1].session_id is None and broker.submitted[-1].base_branch == BRANCH
    assert len(ex.runs) == 1


async def test_the_fourth_red_in_a_row_goes_to_the_coordinator(sqlite_db, pickup, github) -> None:  # noqa: F811
    ex, broker = await _handed_in(sqlite_db)
    github.ci("failure")
    for number in range(1, REWORK_LIMIT + 1):
        await _look(github)
        assert (await _past(sqlite_db)).reworks == number
        await ex.tick()
        await _finish(ex, broker, 101 + number)
    await _look(github)
    await _look(github)
    (alert,) = await _messages(sqlite_db)
    assert alert.message_id.startswith("broker-reworks:") and TEST in alert.body
    assert len(broker.submitted) == REWORK_LIMIT + 1
    card = await _card(sqlite_db)
    assert card.status == "blocked" and card.waiting_until is None


async def test_master_is_merged_before_the_first_return(sqlite_db, pickup, github) -> None:  # noqa: F811
    """Причину могли уже исправить в master: возврат не тратится, судит CI нового SHA."""
    await _handed_in(sqlite_db)
    github.ci("failure")
    github.merge = 202
    await _look(github)
    await _look(github)
    assert github.merges == 1 and (await _past(sqlite_db)).reworks == 0
    github.head = MERGED
    await _look(github)
    past = await _past(sqlite_db)
    assert past.handed.sha == MERGED and past.submitted
    github.ci("success", MERGED)
    await _look(github)
    assert await _messages(sqlite_db) == []
    assert (await _past(sqlite_db)).handed.sha == MERGED
    assert release_queue.queued(await _card(sqlite_db)) and (await _past(sqlite_db)).reworks == 0


async def test_red_after_the_merge_is_returned_without_another_merge(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.ci("failure")
    github.merge = 202
    await _look(github)
    github.head = MERGED
    github.ci("failure", MERGED)
    await _look(github)
    await _look(github)
    past = await _past(sqlite_db)
    assert github.merges == 1 and past.reworks == 1 and past.handed.session == SESSION


async def test_a_conflict_with_master_keeps_the_submitted_branch(sqlite_db, pickup, github) -> None:  # noqa: F811
    ex, broker = await _handed_in(sqlite_db)
    github.ci("failure")
    github.said = "merge conflict between base and head"
    await _look(github)
    await ex.tick()
    assert broker.submitted[1].base_branch == BRANCH and CONFLICT in broker.submitted[1].prompt


@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "absent"])
async def test_no_finished_run_is_not_red_and_not_forever(sqlite_db, pickup, github, cancelled) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    if cancelled:
        github.ci("cancelled")
    await _look(github)
    past = await _past(sqlite_db)
    assert past.submitted and past.reworks == 0 and await _messages(sqlite_db) == []
    await _time_is_up(sqlite_db)
    await _look(github)
    assert await _messages(sqlite_db) == []
    assert release_queue.queued(await _card(sqlite_db))
    assert NO_CI in (await _card(sqlite_db)).note


async def test_a_cancelled_run_does_not_hide_the_finished_one(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.ci("success")
    github.ci("cancelled")
    await _look(github)
    assert await _messages(sqlite_db) == []
    assert NO_CI not in (await _card(sqlite_db)).note


async def test_a_new_sha_replaces_the_awaited_one(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.ci("failure")
    github.head = MERGED
    await _look(github)
    card = await _card(sqlite_db)
    assert card.waiting_reason.endswith(MERGED[:7]) and (await _past(sqlite_db)).reworks == 0
    github.ci("success", MERGED)
    await _look(github)
    assert await _messages(sqlite_db) == []
    assert release_queue.queued(await _card(sqlite_db))


async def test_a_taken_card_is_left_alone(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(
            status="in_progress", lease_holder=OWNER, lease_until=utc_naive_now() + timedelta(hours=1)))
        await s.commit()
    github.ci("failure")
    await _look(github)
    assert (await _past(sqlite_db)).reworks == 0 and (await _card(sqlite_db)).lease_holder == OWNER


async def test_a_closed_pull_request_ends_the_wait(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.state = "closed"
    await _look(github)
    assert (await _card(sqlite_db)).waiting_until is None and await _messages(sqlite_db) == []


async def test_a_person_still_reopens_a_waiting_card(sqlite_db, pickup, github) -> None:  # noqa: F811
    from vera_shared.room.source_kind import HUMAN
    from vera_shared.room.task_events import record_event

    await _handed_in(sqlite_db)
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="t1", kind="unblocked", source_kind=HUMAN)
        await s.commit()
    past = await _past(sqlite_db)
    assert past.rework and past.author is None and past.kept_for(utc_naive_now()) is None


async def test_the_wait_is_the_one_room_task_wait_writes(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    async with sqlite_db() as s:
        (found,) = await ci_hand_in.waiting(s, "main")
        event = await s.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "waiting"))
    assert found[1].id == event.id
    assert event.data["ci"] == {"repo": "muai", "pr": 833, "check": "test", "head_sha": SHA}
    past = await _past(sqlite_db)
    assert past.refusal(PRINCIPAL, utc_naive_now()) == SUBMITTED


async def test_a_project_without_a_known_ci_keeps_manual_review(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv(broker_pr.REPOS_ENV, "office=elsewhere/thing")
    assert full_ci("office", "https://github.com/elsewhere/thing/pull/1", SHA) is None
    await _handed_in(sqlite_db)
    assert await _messages(sqlite_db) == []
    card = await _card(sqlite_db)
    assert card.status == "blocked" and card.waiting_until is None and not release_queue.queued(card)


async def test_the_office_loop_looks_at_the_ci(sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    from vera_shared.office.executors.broker_runner import BrokerExecutors

    looked: list[int] = []

    async def poke(_self) -> None:
        looked.append(1)
        raise OSError("GitHub is down")

    monkeypatch.setattr(CiWatch, "poke", poke)
    office = BrokerExecutors(FakeBroker)
    ex = await _ready(sqlite_db, FakeBroker())

    async def running() -> dict:
        return {PRINCIPAL: ex}

    office.executors = await running()
    monkeypatch.setattr(office, "reconcile", running)
    await office.tick()  # сбой GitHub такт не роняет
    assert looked == [1]


async def test_a_wait_for_the_owner_is_not_replaced(sqlite_db, pickup, github) -> None:  # noqa: F811
    """Ожидание владельца важнее ожидания CI: запрос на выпуск уходит сразу, как раньше."""
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    await ex.tick()
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(waiting_decision_owner="owner", waiting_reason="решение",
                                                   waiting_until=utc_naive_now() + timedelta(days=1)))
        await s.commit()
    await _finish(ex, broker)
    card = await _card(sqlite_db)
    assert (card.status, card.waiting_reason) == ("blocked", "решение")
    assert await _messages(sqlite_db) == []


@pytest.mark.parametrize(("code", "said", "headers"), [
    (403, "You have exceeded a secondary rate limit", {}), (403, "Forbidden", {"x-ratelimit-remaining": "0"}),
    (403, "Forbidden", {"retry-after": "60"}), (429, "", {}), (502, "", {}), (0, "", {}),
], ids=["secondary", "remaining", "retry_after", "429", "5xx", "cut"])
async def test_a_passing_refusal_to_merge_is_repeated_and_spends_nothing(
        sqlite_db, pickup, github, code, said, headers) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.ci("failure")
    github.merge, github.said, github.headers = code, said, headers
    await _look(github)
    assert (await _card(sqlite_db)).status == "blocked" and (await _past(sqlite_db)).reworks == 0
    github.merge = 202
    await _look(github)
    assert github.merges == 2 and (await _past(sqlite_db)).reworks == 0
    assert await _messages(sqlite_db) == []


async def test_a_refusal_that_never_passes_ends_in_a_return(sqlite_db, pickup, github) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    github.ci("failure")
    github.merge = 502
    await _time_is_up(sqlite_db)
    await _look(github)
    assert (await _past(sqlite_db)).reworks == 1 and await _messages(sqlite_db) == []


@pytest.mark.parametrize("code", [403, 404])
async def test_a_missing_right_is_told_once_and_work_goes_on(sqlite_db, pickup, github, code) -> None:  # noqa: F811
    ex, broker = await _handed_in(sqlite_db)
    github.ci("failure")
    github.merge, github.said = code, "Resource not accessible by personal access token"
    for number in (1, 2):
        await _look(github)
        assert (await _past(sqlite_db)).reworks == number
        await ex.tick()
        await _finish(ex, broker, 101 + number)
    (told,) = await _messages(sqlite_db)
    assert told.message_id == "broker-merge-denied:muai" and "Pull requests: Read and write" in told.body


@pytest.mark.parametrize("conclusion", [None, "success", "failure"])
async def test_conflicting_pr_returns_in_one_tick_on_the_same_branch(
        sqlite_db, pickup, github, conclusion) -> None:  # noqa: F811
    ex, broker = await _handed_in(sqlite_db)
    if conclusion:
        github.ci(conclusion)
    github.mergeable = False
    await _look(github)
    card = await _card(sqlite_db)
    assert (card.status, card.lease_holder, card.waiting_until) == ("open", None, None)
    reason = "Возврат на доработку: PR #833 конфликтует с master, влей её и сдай снова"
    assert reason in card.note
    assert github.merges == 0
    await _look(github)
    assert (await _past(sqlite_db)).reworks == 1
    await ex.tick()
    again = broker.submitted[1]
    assert (again.session_id, again.base_branch, again.base_sha) == (SESSION, BRANCH, SHA)
    assert reason in again.prompt
