"""The verdict belongs to the SHA, and any registered agent but the author may give it."""
from __future__ import annotations

from datetime import timedelta

import pytest
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import (
    handoff,
    owner_task_actions,
    qa,
    qa_no_code,
    qa_queue,
    qa_release,
    qa_submit,
    qa_take,
    qa_verdict,
    recovery,
    tasks,
)
from vera_shared.room.lease_check import StaleInstance
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.qa_independence import LEASE, RESERVE, authors_of, same_worker
from vera_shared.room.task_events import record_event
from vera_shared.room.task_progress import progress

pytestmark = pytest.mark.asyncio
KEY = {"room": "main", "task_id": "indep"}
SHA, NEW, BASE = "a" * 40, "e" * 40, "b" * 40
PROOF = {"sha": SHA, "ci": 2, "ci_status": "success", "base": BASE}


async def hello(principal="claude"):
    return (await register_instance(principal=principal))["instance"]


async def claimed(instance, agent="claude"):
    return (await tasks.claim(**KEY, agent=agent, lease_seconds=14400, instance=instance))["fencing_token"]


async def developer(sqlite_db):
    author = await hello()
    await claimed(author)
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})
    return author


async def submit(instance, token=1, agent="claude", sha=SHA):
    return await qa_submit.submit(**KEY, agent=agent, fencing_token=token, repo="muai", pr=12, sha=sha, instance=instance)


async def take(revision, instance, agent="claude"):
    return (await qa_take.take(**KEY, revision=revision, sha=SHA, reviewer=agent, instance=instance))["revision"]


async def verdict(revision, instance, agent="claude", approved=True):
    return await qa_verdict.finish(**KEY, revision=revision, approved=approved, reason="Проверено", reviewer=agent,
                                   instance=instance, evidence=PROOF)


async def close(instance, token, agent="claude"):
    return (await tasks.release(**KEY, agent=agent, fencing_token=token, status="done", instance=instance))["status"]


async def refused(sqlite_db, why):
    """The verdict is not about this work. Closing the card does not ask for it."""
    async with sqlite_db() as db:
        with pytest.raises(tasks.TaskBusy, match=why):
            await qa_release.require_review(db, await db.get(RoomTaskRow, ("main", "indep")))


async def expire(sqlite_db):
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "indep"))).lease_until = qa.utc_naive_now() - timedelta(seconds=1)


async def older(sqlite_db, revision, by):
    async with sqlite_db() as db:
        (await db.get(RoomTaskEventRow, revision)).at -= by


async def test_same_account_is_told_apart_by_the_instance():
    assert same_worker(("claude", "a"), ("claude", "a"))
    assert not same_worker(("claude", "a"), ("claude", "b"))
    assert same_worker(("claude", None), ("claude", "b"))  # not proven to be another session
    assert not same_worker(("codex", None), ("claude", None))


async def test_another_session_of_the_same_account_reviews(sqlite_db):
    author, peer, third = await developer(sqlite_db), await hello(), await hello()
    revision = (await submit(author))["revision"]
    for own in (author, None):
        assert not await qa_queue.pending("main", reviewer="claude", instance=own)
        with pytest.raises(tasks.TaskBusy, match="Свою работу"):
            await take(revision, own)
    assert [i["revision"] for i in await qa_queue.pending("main", reviewer="claude", instance=peer)] == [revision]
    with pytest.raises(StaleInstance):
        await take(revision, "li_x~forged")
    taken = await take(revision, peer)
    assert not await qa_queue.pending("main", reviewer="claude", instance=third)
    with pytest.raises(tasks.TaskBusy, match="записана на claude"):
        await verdict(taken, third)
    assert (await verdict(taken, peer))["status"] == "qa_passed"
    async with sqlite_db() as db:
        data = (await db.get(RoomTaskEventRow, taken)).data
    assert data["recipient_instance"] == peer.split("~")[0]  # the id only, never the secret of the handle
    assert await close(author, 1) == "done"


async def test_new_lease_number_and_new_holder_keep_the_verdict_and_new_sha_drops_it(sqlite_db):
    author, codex = await developer(sqlite_db), await hello("codex")
    passed = await verdict(await take((await submit(author))["revision"], codex, "codex"), codex, "codex")
    await expire(sqlite_db)
    other = await hello()
    assert await claimed(other) == 2
    assert await submit(other, 2) == passed
    await submit(other, 2, sha=NEW)
    await refused(sqlite_db, "room_task_qa_submit")


async def test_reviewer_who_then_contributed_cannot_pass_the_verdict_on(sqlite_db):
    author, codex = await developer(sqlite_db), await hello("codex")
    await verdict(await take((await submit(author))["revision"], codex, "codex"), codex, "codex")
    await expire(sqlite_db)
    assert await claimed(codex, "codex") == 2
    await progress(**KEY, agent="codex", instance=codex, fencing_token=2, result="Исправил файл")
    await expire(sqlite_db)
    assert await claimed(author) == 3
    await refused(sqlite_db, "участник разработки")
    assert (await submit(author, 3))["status"] == "qa_submitted"


async def test_reviewer_who_took_the_card_cannot_rely_on_his_own_word(sqlite_db):
    author, codex = await developer(sqlite_db), await hello("codex")
    passed = await verdict(await take((await submit(author))["revision"], codex, "codex"), codex, "codex")
    await expire(sqlite_db)
    assert await claimed(codex, "codex") == 2
    await refused(sqlite_db, "заключение дал сам держатель")
    again = await submit(codex, 2, "codex")
    assert again["status"] == "qa_submitted" and again["revision"] != passed["revision"]
    # the first author wrote this code too
    with pytest.raises(tasks.TaskBusy, match="Свою работу"):
        await take(again["revision"], author)


async def test_review_waits_for_the_next_holder_instead_of_being_lost(sqlite_db):
    author, codex = await developer(sqlite_db), await hello("codex")
    taken = await take((await submit(author))["revision"], codex, "codex")
    await expire(sqlite_db)
    with pytest.raises(tasks.TaskBusy, match="Сдача сохранена"):
        await verdict(taken, codex, "codex")
    other = await hello()
    token = await claimed(other)
    assert (await verdict(taken, codex, "codex"))["status"] == "qa_passed"
    assert await close(other, token) == "done"


async def test_reserve_of_a_person_ends_and_another_takes_the_review(sqlite_db):
    author, first, second = await developer(sqlite_db), await hello("codex"), await hello("dot")
    taken = await take((await submit(author))["revision"], first, "codex")
    with pytest.raises(tasks.TaskBusy, match="уже взял codex"):
        await take(taken, second, "dot")
    await older(sqlite_db, taken, RESERVE)
    item, = await qa_queue.pending("main", reviewer="dot", instance=second)
    assert "manual_until" not in item
    again = await take(taken, second, "dot")
    with pytest.raises(tasks.TaskBusy, match="Состояние ОТК изменилось"):
        await verdict(taken, first, "codex")
    assert (await verdict(again, second, "dot"))["status"] == "qa_passed"


async def test_silent_automatic_review_and_technical_offer_do_not_hold_the_card(sqlite_db):
    author, peer = await developer(sqlite_db), await hello()
    revision, _, _ = await qa_take.start(**KEY, revision=(await submit(author))["revision"], ci=1, base=BASE, tree=NEW)
    with pytest.raises(tasks.TaskBusy, match="уже взял office-qa"):
        await take(revision, peer)
    with pytest.raises(tasks.TaskBusy, match="ОТК уже проверяет версию"):
        await submit(author, sha=NEW)
    await older(sqlite_db, revision, LEASE)
    assert [i["revision"] for i in await qa_queue.pending("main", reviewer="claude", instance=peer)] == [revision]
    offer = (await qa_verdict.finish(**KEY, revision=revision, approved=None, reason="Лимит"))["revision"]
    await older(sqlite_db, offer, RESERVE)
    assert not await qa_queue.pending("main", review_only=True)  # the model would fail again, a person decides
    assert (await submit(author, sha=NEW))["status"] == "qa_submitted"


async def step(sqlite_db, text):
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "indep"))).next_action = text


async def test_work_without_code_needs_another_name(sqlite_db):
    author, twin, codex = await developer(sqlite_db), await hello(), await hello("codex")
    for own in (author, twin):
        with pytest.raises(tasks.TaskBusy, match="Свою работу"):
            await qa_no_code.confirm_no_code(**KEY, reviewer="claude", reason="Готово", instance=own)
    await qa_no_code.confirm_no_code(**KEY, reviewer="codex", reason="Проверено", instance=codex)
    assert await close(author, 1) == "done"


@pytest.mark.parametrize("text", ["Выдать доступ бухгалтеру", "Поменять пароль базы", "Вернуть оплату клиенту"])
async def test_money_secrets_and_access_need_another_name(sqlite_db, text):
    author, twin, codex = await developer(sqlite_db), await hello(), await hello("codex")
    await step(sqlite_db, text)
    # the author rewrites the step, the first wording still counts
    await tasks.update(**KEY, agent="claude", fencing_token=1, next_action="Поправить отчёт", instance=author)
    revision = (await submit(author))["revision"]
    assert not await qa_queue.pending("main", reviewer="claude", instance=twin)
    with pytest.raises(tasks.TaskBusy, match="с другим именем"):
        await take(revision, twin)
    assert await qa_queue.pending("main", reviewer="codex", instance=codex)
    assert (await verdict(await take(revision, codex, "codex"), codex, "codex"))["status"] == "qa_passed"


@pytest.mark.parametrize("worked", [True, False])
async def test_holder_who_returned_the_card_is_an_author_only_after_work(sqlite_db, worked):
    first, author = await hello("codex"), await hello()
    await claimed(first, "codex")
    if worked:
        await progress(**KEY, agent="codex", fencing_token=1, result="Написал половину", instance=first)
    await tasks.release(**KEY, agent="codex", fencing_token=1, status="open", instance=first)
    await claimed(author)
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})
    revision = (await submit(author, 2))["revision"]
    if worked:
        with pytest.raises(tasks.TaskBusy, match="Свою работу"):
            await take(revision, first, "codex")
    else:
        assert await take(revision, first, "codex")


@pytest.mark.parametrize("worked", [True, False])
async def test_sender_of_a_handoff_is_an_author_only_after_work(sqlite_db, worked):
    dot, author = await hello("dot"), await hello()
    await claimed(dot, "dot")
    if worked:
        await progress(**KEY, agent="dot", fencing_token=1, result="Начал", instance=dot)
    await handoff.offer(**KEY, agent="dot", fencing_token=1, to_agent="claude", instance=dot)
    await handoff.accept(**KEY, agent="claude", instance=author)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "indep"))
        authors = (await authors_of(db, [row]))["indep"]
    assert (("dot", dot.split("~")[0]) in authors) is worked


async def test_holder_who_lost_the_card_in_silence_is_an_author(sqlite_db):
    author, codex = await developer_after_silence(sqlite_db), await hello("codex")
    revision = (await submit(author, 2))["revision"]
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "indep"))
        names = {name for name, _ in (await authors_of(db, [row]))["indep"]}
    assert names == {"gemini", "claude"}
    assert await take(revision, codex, "codex")


async def developer_after_silence(sqlite_db):
    await claimed(await hello("gemini"), "gemini")
    await expire(sqlite_db)
    author = await hello()
    assert await claimed(author) == 2
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})
    return author


async def test_technical_refusal_does_not_lock_the_sha_and_a_judged_one_does(sqlite_db):
    author, codex, other = await developer(sqlite_db), await hello("codex"), await hello()
    first = (await submit(author))["revision"]
    assert (await qa_verdict.reject_source("main", "indep", first, "GitHub не ответил"))["status"] == "qa_rejected"
    again = await submit(author)
    assert again["status"] == "qa_submitted" and again["revision"] != first
    running, _, _ = await qa_take.start(**KEY, revision=again["revision"], ci=None, base=BASE, tree=None)
    assert (await qa_verdict.finish(**KEY, revision=running, approved=None, reason="Лимит"))["status"] == "qa_rejected"
    third = await submit(author)
    assert third["status"] == "qa_submitted"
    refused = await verdict(await take(third["revision"], codex, "codex"), codex, "codex", approved=False)
    assert await submit(author) == {**refused, "reason": "Проверено"}
    await expire(sqlite_db)
    assert await claimed(other) == 2
    assert await submit(other, 2) == {**refused, "reason": "Проверено"}


async def test_card_returned_for_rework_drops_the_old_verdict(sqlite_db):
    author, codex, other = await developer(sqlite_db), await hello("codex"), await hello()
    passed = await verdict(await take((await submit(author))["revision"], codex, "codex"), codex, "codex")
    await tasks.release(**KEY, agent="claude", fencing_token=1, status="open", instance=author)
    assert await claimed(other) == 2
    await refused(sqlite_db, "вернули в очередь")
    same = await submit(other, 2)  # the code did not change, nobody reviews it twice
    assert same["status"] == "qa_passed" and same["revision"] != passed["revision"]
    assert await close(other, 2) == "done"


@pytest.mark.parametrize("way", ["release", "offer"])
async def test_text_of_a_returned_or_offered_card_makes_its_holder_an_author(sqlite_db, way):
    first, author = await hello("codex"), await hello()
    await claimed(first, "codex")
    if way == "release":
        await tasks.release(**KEY, agent="codex", fencing_token=1, status="open", note="Код написан", instance=first)
        await claimed(author)
    else:
        await handoff.offer(**KEY, agent="codex", fencing_token=1, to_agent="claude", note="Код написан", instance=first)
        await handoff.accept(**KEY, agent="claude", instance=author)
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})
    revision = (await submit(author, 2))["revision"]
    assert not await qa_queue.pending("main", reviewer="codex", instance=first)
    with pytest.raises(tasks.TaskBusy, match="Свою работу"):
        await take(revision, first, "codex")
    # nobody else is free: the server still reviews it, and the card is closed
    assert [i["revision"] for i in await qa_queue.pending("main", review_only=True)] == [revision]
    await server_approves(revision)
    assert await close(author, 2) == "done"


async def server_approves(revision):
    running, _, _ = await qa_take.start(**KEY, revision=revision, ci=1, base=BASE, tree=NEW)
    assert (await qa_verdict.finish(**KEY, revision=running, approved=True, reason="Проверено"))["status"] == "qa_passed"


async def test_offer_text_written_for_the_owner_does_not_make_the_holder_an_author(sqlite_db):
    dot, author = await hello("dot"), await hello()
    await claimed(dot, "dot")
    await handoff.offer(**KEY, agent="dot", fencing_token=1, to_agent="claude", instance=dot,
                        note="Предложение по решению владельца", owner_check=lambda row: None)
    await handoff.accept(**KEY, agent="claude", instance=author)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "indep"))
        assert {name for name, _ in (await authors_of(db, [row]))["indep"]} == {"claude"}


async def back_to_work(sqlite_db, way):
    if way == "pm_requeue":  # PM leaves submitted cards alone today, so only its journal entry is repeated
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, ("main", "indep"))
            row.status, row.lease_holder, row.lease_until = "open", None, None
            await record_event(db, **KEY, kind="watchdog_action", agent="watchdog", fencing_token=1,
                               data={"action": "pm_requeue", "previous_holder": "claude"})
        return
    await expire(sqlite_db)
    if way == "continue":
        assert (await owner_task_actions.continue_by_owner(**KEY, reason="Доделать"))["changed"]
    else:
        row = await recovery.recover(**KEY, expected_fencing_token=1, stop_source="session_closed_observed",
                                     effects="нет", residual_risk_ack=True, run_ref="r")
        await recovery.start(**KEY, expected_fencing_token=row["fencing_token"], status="open")


@pytest.mark.parametrize("way", ["continue", "pm_requeue", "recovered"])
async def test_card_back_in_work_needs_a_new_submission(sqlite_db, way):
    """Money card, and codex is the only other name: he reviews both versions."""
    author, codex, other = await developer(sqlite_db), await hello("codex"), await hello()
    await step(sqlite_db, "Вернуть оплату клиенту")
    await verdict(await take((await submit(author))["revision"], codex, "codex"), codex, "codex")
    await back_to_work(sqlite_db, way)
    token = await claimed(other)
    await refused(sqlite_db, "вернули в очередь")
    assert (await submit(other, token))["status"] == "qa_passed"  # the same code is confirmed at once
    fresh = await submit(other, token, sha=NEW)
    assert fresh["status"] == "qa_submitted"
    assert [i["revision"] for i in await qa_queue.pending("main", reviewer="codex", instance=codex)] == [fresh["revision"]]
    taken = (await qa_take.take(**KEY, revision=fresh["revision"], sha=NEW, reviewer="codex", instance=codex))["revision"]
    await qa_verdict.finish(**KEY, revision=taken, approved=True, reason="Проверено", reviewer="codex", instance=codex,
                            evidence={**PROOF, "sha": NEW})
    assert await close(other, token) == "done"


async def test_server_alone_reviews_the_card_back_in_work(sqlite_db):
    author = await developer(sqlite_db)
    await server_approves((await submit(author))["revision"])
    await back_to_work(sqlite_db, "continue")
    token = await claimed(author)
    await server_approves((await submit(author, token, sha=NEW))["revision"])
    assert await close(author, token) == "done"


@pytest.mark.parametrize("again", [None, "same", "other"])
async def test_verdict_closes_the_card_at_once_and_after_the_term_ran_out(sqlite_db, again):
    author, codex = await developer(sqlite_db), await hello("codex")
    await verdict(await take((await submit(author))["revision"], codex, "codex"), codex, "codex")
    holder, token = author, 1
    if again:
        await expire(sqlite_db)
    if again == "other":
        holder = await hello()
        token = await claimed(holder)
    assert await close(holder, token) == "done"
