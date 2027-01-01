"""Ожидание CI: карточка возвращается по итогу проверки на том SHA, который записал сервер."""
from __future__ import annotations

import time
from datetime import timedelta

import httpx
import pytest
from ci_wait_kit import CI, NEW, SHA, ci_run, fake_github
from dashboard.console import office_qa_github
from dashboard.pm_self_pickup import free_ready_cards
from sqlalchemy import select
from test_waits_by_event import CARD, DAY, DEP, WHO, R, card, change, finish, held, wait
from vera_mcp.room_task_tools import room_task_wait
from vera_mcp.short_task_update import task_update
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room import owner_actions, questions, task_progress, task_wait, tasks
from vera_shared.room.task_errors import StaleLease, TaskNotFound
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture
def github(monkeypatch):
    return fake_github(monkeypatch)


async def ci_wait(key: str = CARD, **kw) -> dict:
    return await task_wait.wait(task_id=key, fencing_token=1, until_seconds=DAY, reason="жду тесты PR",
                                ci={**CI, **kw}, **WHO)


async def passes(minutes: int = 30) -> list[str]:
    """Проход сторожа, когда аренда уже кончилась, а срок ожидания ещё далеко."""
    return await free_ready_cards(utc_naive_now() + timedelta(minutes=minutes))


async def returns(key: str = CARD) -> list[tuple[str, dict]]:
    async with get_session() as s:
        found = await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == key, RoomTaskEventRow.kind == "watchdog_action"))
        return [(e.text, e.data) for e in found if e.data["action"] == "pm_requeue"]


@pytest.mark.parametrize("project,personal", [("muai", False), ("Vera", False), ("muai", True)])
async def test_green_check_returns_the_card_once(sqlite_db, github, project, personal):
    await held(CARD, project)
    assert (await ci_wait())["wait_ci"] == {**CI, "head_sha": SHA}
    await change(CARD, personal=personal)
    github.runs = [ci_run({}, status="in_progress")]
    assert await passes() == [] and (await card()).waiting_until
    github.runs = [ci_run()]
    assert await passes(36) == [CARD]
    row = await card()
    assert (row.status, row.lease_holder, row.waiting_until, row.waiting_reason) == ("open", None, None, None)
    assert await passes(42) == []
    [(text, data)] = await returns()
    assert "зелёный" in text and data["ci"] == {**CI, "head_sha": SHA, "outcome": "green", "conclusion": "success"}


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "neutral", "timed_out"])
async def test_any_other_result_returns_the_card_as_failed(sqlite_db, github, conclusion):
    await held(CARD)
    await ci_wait()
    github.runs = [ci_run({"test": conclusion})]
    assert await passes() == [CARD]
    [(text, data)] = await returns()
    assert f"Проверка упала ({conclusion})" in text and data["ci"]["outcome"] == "failed"


@pytest.mark.parametrize("conclusion", ["success", "cancelled"])
async def test_new_commit_makes_the_result_stale(sqlite_db, github, conclusion):
    await held(CARD)
    await ci_wait()
    github.runs, github.head = [ci_run({"test": conclusion})], NEW
    assert await passes() == [CARD]
    [(text, data)] = await returns()
    assert "SHA устарел" in text and "зелёный" not in text and data["ci"]["outcome"] == "stale"


RED, GOOD = {"test": "failure"}, {"test": "success"}


@pytest.mark.parametrize(("runs", "expected"), [
    # muai: `test` есть и в listener-tests.yml, а в deploy.yml появляется лишь после шардов
    ([ci_run(workflow="listener-tests", number=9)], None),
    ([ci_run(workflow="listener-tests", number=9), ci_run({"test-shard (1)": None}, status="in_progress")], None),
    ([ci_run(workflow="listener-tests", number=9), ci_run(RED)], "failed"),
    ([ci_run(RED, workflow="listener-tests", number=9), ci_run()], "green"),
    # перезапуск: пока вторая попытка идёт, итог первой не считается
    ([ci_run(GOOD, {}, status="queued")], None),
    ([ci_run(GOOD, {"test-shard (1)": None}, status="in_progress")], None),
    ([ci_run(RED, GOOD)], "green"),
    ([ci_run(GOOD, RED)], "failed"),
    # новый прогон того же workflow на том же SHA
    ([ci_run(number=1), ci_run({}, number=2, status="queued")], None),
    ([ci_run(number=1), ci_run(RED, number=2)], "failed"),
    ([ci_run(event="push")], None),
    ([], None),
])
async def test_only_the_last_attempt_of_the_project_ci_counts(sqlite_db, github, runs, expected):
    await held(CARD)
    await ci_wait()
    github.runs = runs
    assert await passes() == ([CARD] if expected else [])
    assert [data["ci"]["outcome"] for _, data in await returns()] == ([expected] if expected else [])


async def test_sniffer_push_run_does_not_answer_for_the_pull_request(sqlite_db, github):
    """На одном SHA два набора проверок с одинаковыми именами: от push и от PR."""
    await held(CARD)
    await ci_wait(repo="sniffer")
    push = ci_run(workflow="quality", repo="sniffer", event="push", number=9)
    github.runs = [push, ci_run({}, workflow="quality", repo="sniffer", status="in_progress")]
    assert await passes() == []
    github.runs = [push, ci_run(RED, workflow="quality", repo="sniffer")]
    assert await passes(36) == [CARD]
    assert [data["ci"]["outcome"] for _, data in await returns()] == ["failed"]


async def test_unknown_check_name_returns_the_card_when_the_run_is_over(sqlite_db, github):
    await held(CARD)
    await ci_wait(check="tests")
    github.runs = [ci_run(status="in_progress")]
    assert await passes() == []
    github.runs = [ci_run()]
    assert await passes(36) == [CARD]
    [(text, data)] = await returns()
    assert "нет проверки с таким именем" in text and data["ci"]["outcome"] == "absent"


async def test_limit_is_a_pause_shared_with_the_reviewer(sqlite_db, github):
    await held(CARD)
    await ci_wait()
    github.runs, github.refuse, github.calls = [ci_run()], httpx.Response(429, headers={"retry-after": "3000"}), []
    assert await passes() == [] and len(github.calls) == 1
    github.refuse = None
    assert await passes(40) == [] and len(github.calls) == 1
    with pytest.raises(office_qa_github.Later):
        await office_qa_github.pull("muai", 1)
    office_qa_github._blocked_until = 0.0
    assert await passes(50) == [CARD]


async def test_pause_of_the_reviewer_stops_the_question(sqlite_db, github, monkeypatch):
    await held(CARD)
    await ci_wait()
    github.runs, github.calls = [ci_run()], []
    monkeypatch.setattr(office_qa_github, "_blocked_until", time.time() + 3000)
    assert await passes() == [] and not github.calls
    assert (await card()).waiting_until


@pytest.mark.parametrize("who", [{"fencing_token": 2}, {"agent": "codex"}, {"task_id": "nope"}])
async def test_only_the_holder_makes_the_server_ask_github(sqlite_db, github, who):
    await held(CARD)
    with pytest.raises((StaleLease, TaskNotFound)):
        await task_wait.wait(**{"task_id": CARD, "fencing_token": 1, **WHO, **who}, until_seconds=DAY, reason="x", ci=CI)
    assert not github.calls


async def test_lease_lost_while_github_answers_sets_no_wait(sqlite_db, github, monkeypatch):
    await held(CARD)
    ask = task_wait.pin

    async def slow(**kw):
        found = await ask(**kw)
        await change(CARD, fencing_token=2)
        return found

    monkeypatch.setattr(task_wait, "pin", slow)
    with pytest.raises(StaleLease):
        await ci_wait()
    assert (await card()).waiting_until is None


@pytest.mark.parametrize("refuse", [
    httpx.Response(500), httpx.Response(404), httpx.Response(429), httpx.Response(200, text="<html>"),
    httpx.Response(200, json=[]), httpx.Response(200, json={"workflow_runs": [{}]}), httpx.ConnectTimeout("slow"),
], ids=["500", "404", "429", "html", "list", "shape", "timeout"])
async def test_github_failure_keeps_the_wait_and_its_time(sqlite_db, github, refuse):
    await held(CARD)
    await ci_wait()
    before = await card()
    github.runs, github.refuse = [ci_run()], refuse
    assert await passes() == []
    row = await card()
    assert (row.waiting_until, row.waiting_reason) == (before.waiting_until, before.waiting_reason)
    github.refuse, office_qa_github._blocked_until = None, 0.0
    assert await passes(36) == [CARD]


async def test_time_returns_the_card_when_github_stays_silent(sqlite_db, github):
    await held(CARD)
    await ci_wait()
    github.refuse = httpx.Response(500)
    assert await passes(24 * 60 + 1) == [CARD]
    [(text, data)] = await returns()
    assert "Истёк срок" in text and "ci" not in data


async def test_sent_sha_is_only_compared(sqlite_db, github):
    await held(CARD)
    with pytest.raises(ValueError, match="is not the head"):
        await ci_wait(head_sha=NEW)
    assert (await card()).waiting_until is None
    assert (await ci_wait(head_sha=SHA.upper()))["wait_ci"]["head_sha"] == SHA


@pytest.mark.parametrize("answer", [httpx.Response(404), httpx.Response(200, json={"head": {"sha": "abc"}})])
async def test_unknown_head_leaves_a_wait_for_time_only(sqlite_db, github, answer):
    await held(CARD)
    github.refuse = answer
    task = await ci_wait(head_sha=SHA)
    assert task["waiting_until"] and "wait_ci" not in task and "только по сроку" in task["wait_hint"]
    github.refuse, github.runs = None, [ci_run()]
    assert await passes() == []


@pytest.mark.parametrize("extra", [{"reason": f"depends_on={DEP}"}, {"reason": "x", "decision_owner": "dot"}])
async def test_a_wait_has_one_event(sqlite_db, github, extra):
    await held(CARD)
    with pytest.raises(ValueError, match="one event"):
        await task_wait.wait(task_id=CARD, fencing_token=1, until_seconds=DAY, ci=CI, **WHO, **extra)
    assert (await card()).waiting_until is None and not github.calls


async def test_live_lease_is_neither_asked_about_nor_lost(sqlite_db, github):
    await held(CARD)
    await ci_wait()
    github.runs, github.calls = [ci_run()], []
    assert await passes(1) == [] and not github.calls
    assert (await card()).lease_holder == "claude"


@pytest.mark.parametrize("case", ["owner_pause", "priority", "question", "review", "dependency",
                                  "work", "other_lease", "replaced"])
async def test_a_card_held_by_something_else_stays_and_costs_no_requests(sqlite_db, github, case):
    await held(CARD)
    if case == "question":
        await questions.ask(task_id=CARD, fencing_token=1, question="Какой?", **WHO)
    await ci_wait()
    if case == "owner_pause":
        await owner_actions.pause_by_owner(room=R, task_id=CARD, reason="r")
    if case == "review":
        await task_progress.set_state(task_id=CARD, fencing_token=1, state="review", reason="r", **WHO)
    if case == "dependency":
        await held(DEP)
    if case == "replaced":
        await wait("жду тесты PR")
    await change(CARD, **{"priority": {"priority": 3},
                          "dependency": {"depends_on": [DEP]},
                          "work": {"project": "itstep"}, "other_lease": {"fencing_token": 2}}.get(case, {}))
    github.runs, github.calls = [ci_run()], []
    assert await passes() == [] and not github.calls
    assert (await card()).waiting_until and not await returns()
    if case == "dependency":
        await finish()
        assert await passes(36) == [CARD]


async def test_one_check_is_asked_per_turn_and_answers_all_its_cards(sqlite_db, github):
    await held(CARD)
    await held("same")
    await held("other")
    await ci_wait()
    await ci_wait("same")
    await ci_wait("other", check="docs")
    github.runs, github.calls = [ci_run({}, status="in_progress")], []
    await change("same", lease_until=utc_naive_now())
    await change("other", lease_until=utc_naive_now())
    assert await passes(30) == [] and len(github.calls) == 1
    assert await passes(34) == [] and len(github.calls) == 1
    github.runs = [ci_run()]
    assert sorted(await passes(35)) == ["same", CARD] and len(github.calls) == 4


async def test_wait_replaced_while_github_answers_is_kept(sqlite_db, github, monkeypatch):
    from dashboard import ci_waits

    await held(CARD)
    await ci_wait()
    github.runs, ask = [ci_run()], ci_waits.verdict

    async def slow(check):
        found = await ask(check)
        await change(CARD, waiting_reason="жду доступ")
        return found

    monkeypatch.setattr(ci_waits, "verdict", slow)
    assert await passes() == []
    assert (await card()).waiting_reason == "жду доступ" and not await returns()


async def test_tools_take_the_check_and_name_the_sha(sqlite_db, github):
    from mcp.server.mcpserver.exceptions import ToolError
    from test_mcp_room_tools import CLAUDE
    from vera_mcp.room_common import WaitCi

    await tasks.open_task(room=R, task_id=CARD, agent="dot", title="t", paths=None, project="muai")
    await tasks.claim(task_id=CARD, lease_seconds=600, **WHO)
    want = WaitCi(**CI)
    old = (await room_task_wait(CARD, 1, CLAUDE, until_seconds=DAY, reason="CI", ci=want))["task"]
    new = await task_update(CARD, 1, CLAUDE, wait_seconds=DAY, wait_reason="CI", wait_ci=want)
    assert old["wait_ci"] == new["wait_ci"] == {**CI, "head_sha": SHA}
    with pytest.raises(ToolError, match="wait_seconds"):
        await task_update(CARD, 1, CLAUDE, wait_ci=want)
