"""Проход правил по истории на Postgres: курсор, повтор, отмена, отзыв, слияние карточек и решение человека."""
from __future__ import annotations

import asyncio
import json
import os
import runpy
from pathlib import Path

import pytest
import pytest_asyncio
from knowledge_pg_kit import (
    FACTS_PASS,
    FACTS_PASS_DOWN,
    MAILBOX,
    add_event,
    add_mailbox,
    drain,
    knowledge_base,
    run_sql,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.graph.merge import merge_entities
from vera_shared.knowledge import extraction, facts_pass, facts_report
from vera_shared.knowledge.answers import load_questions
from vera_shared.knowledge.candidates import (
    FactMoved,
    NoSuchFact,
    decide,
    load_candidates,
)
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.extraction import RULE
from vera_shared.knowledge.facts_pass import (
    NoSuchRun,
    PassFailed,
    run_pass,
    undo_run,
)
from vera_shared.knowledge.facts_report import format_report, read_report
from vera_shared.knowledge.facts_worker import run_facts
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.queue import revision_of
from vera_shared.knowledge.wiki import load_wiki
from vera_shared.office.intake_common import office_room

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
VALUE = "Выбран новый поставщик"
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "knowledge_facts_pilot.py"


@pytest_asyncio.fixture
async def db(monkeypatch, pg_schema_reset):
    async with knowledge_base(monkeypatch, pg_schema_reset) as conn:
        for name in ("KNOWLEDGE_FACTS", "KNOWLEDGE_FACTS_SINCE"):
            monkeypatch.delenv(name, raising=False)
        await conn.execute("INSERT INTO link_cursor (name, event_id) VALUES ('forward', 1000000000)")
        yield conn


async def _said(db, number: int, text: str = "Решили сменить поставщика", *, reply: int | None = None,
                value: str | None = VALUE, project: str | None = "veranda", **more) -> int:
    row = await add_event(db, f"tg:1:{number}", text, project=project,
                          metadata={"msg_id": number, "reply_to_msg_id": reply}, **more)
    if value:
        signals = json.dumps({"signals": [{"type": "decision", "summary": value}]}, ensure_ascii=False)
        await db.execute("UPDATE events SET triage_metadata = $2::jsonb WHERE id = $1", row, signals)
    return row


async def _facts(db) -> list[tuple]:
    return [tuple(r) for r in await db.fetch(
        "SELECT e.event_id, f.value, f.status, f.version FROM knowledge_facts f JOIN knowledge_events e USING (event_key)"
        " ORDER BY e.event_row_id, f.version")]


async def _waiting() -> list:
    return list((await load_candidates()).items)


def _id(statement) -> str:
    return statement.key.removeprefix("fact:")


async def test_the_pass_goes_down_the_history_and_continues(db):
    rows = [await _said(db, n) for n in range(1, 6)]
    await drain()
    first = await run_pass(2)
    assert (first.from_id, first.next_id, first.counts["facts"]) == (10**9, rows[3] - 1, 2)
    assert {f[0] for f in await _facts(db)} == {"tg:1:4", "tg:1:5"}
    second = await run_pass(2)
    assert (second.from_id, second.counts["events"]) == (first.next_id, 2)
    last = await run_pass(2)
    assert (last.counts["events"], last.next_id) == (1, 0), "история кончилась"
    fresh = await _said(db, 9)
    await drain()
    again = await run_pass(50)
    assert (again.counts["events"], again.counts["facts"]) == (1, 1), "сверху берётся только новое"
    assert len(await _facts(db)) == 6 and fresh > rows[-1]


async def test_one_run_spans_batches_and_keeps_its_bound(db, monkeypatch):
    monkeypatch.setattr(facts_pass, "BATCH", 2)
    for n in range(1, 8):
        await _said(db, n)
    await drain()
    run = await run_pass(5)
    assert (run.counts["events"], len(await _facts(db))) == (5, 5)
    for wrong in (0, facts_pass.MAX_EVENTS + 1):
        with pytest.raises(ValueError):
            await run_pass(wrong)


async def test_a_repeat_and_two_runs_at_once_write_nothing_twice(db):
    for n in range(1, 6):
        await _said(db, n)
    await drain()
    await asyncio.gather(run_pass(10), run_pass(10))
    before = await _facts(db)
    await run_pass(10, from_id=10**9)
    assert await _facts(db) == before and len(before) == 5


async def test_a_new_rule_reads_everything_again_and_keeps_human_verdicts(db, monkeypatch):
    for n in range(1, 4):
        await _said(db, n)
    await drain()
    await run_pass(10)
    one, two, _ = await _waiting()
    await decide(_id(one), one.version, True, "test")
    await decide(_id(two), two.version, False, "test")
    _next_rule(monkeypatch)
    run = await run_pass(10)
    assert run.counts["events"] == 3
    assert sorted((f[2], f[3]) for f in await _facts(db)) == [
        ("confirmed", 2), ("proposed", 1), ("proposed", 1), ("proposed", 2), ("rejected", 2), ("superseded", 1)]
    assert len(await _waiting()) == 1 and (await read_report()).candidates == 1


def _next_rule(monkeypatch) -> None:
    for module in (extraction, facts_pass, facts_report):
        monkeypatch.setattr(module, "RULE", "rules-next")


async def test_undo_after_a_new_rule_brings_the_replaced_back(db, monkeypatch):
    rows = [await _said(db, n) for n in range(1, 6)]
    await drain()
    await run_pass(10)
    first = {st.event_id: st for st in await _waiting()}
    _next_rule(monkeypatch)
    # Первому новое правило даёт другое значение, второму — ничего.
    await db.execute("UPDATE events SET triage_metadata = replace(triage_metadata::text, 'новый', 'другой')::jsonb"
                     " WHERE id = $1", rows[0])
    await db.execute("UPDATE events SET triage_metadata = '{}' WHERE id = $1", rows[1])
    run = await run_pass(10)
    now = {st.event_id: st for st in await _waiting()}
    assert now[rows[0]].text == "Выбран другой поставщик" and rows[1] not in now
    await decide(_id(now[rows[2]]), now[rows[2]].version, False, "test")
    await db.execute("UPDATE events SET content_text = 'Другое' WHERE id = $1", rows[3])
    await drain()
    assert await undo_run(run.id) == (3, 5, 3)
    back = {st.event_id: st for st in await _waiting()}
    assert {row: st.text for row, st in back.items()} == {rows[0]: VALUE, rows[1]: VALUE, rows[4]: VALUE}
    assert {st.key for st in back.values()} <= {st.key for st in first.values()}
    assert await db.fetchval("SELECT count(*) FROM knowledge_facts WHERE current AND status = 'proposed'"
                             " AND rule = $1", RULE) == 3


async def test_undo_does_not_bring_back_an_undone_run(db, monkeypatch):
    await _said(db, 1)
    await drain()
    old = await run_pass(10)
    _next_rule(monkeypatch)
    new = await run_pass(10)
    await undo_run(old.id)
    assert await undo_run(new.id) == (1, 1, 0) and await _waiting() == []


async def test_a_wrong_confirmation_is_recalled(db):
    await _said(db, 1)
    await drain()
    await run_pass(10)
    [st] = await _waiting()
    await decide(_id(st), st.version, True, "test")
    [shown] = (await load_wiki()).topics[0].statements
    await decide(_id(shown), shown.version, False, "test")
    assert (await load_wiki()).topics == () and (await read_report()).verdicts == {"rejected": 1}
    [again] = (await load_candidates(rejected=True)).items
    await decide(_id(again), again.version, True, "test")
    assert len((await load_wiki()).topics) == 1


async def test_personal_waits_unmarked_and_a_code_is_examined(db):
    rows = [await _said(db, 1), await _said(db, 2), await _said(db, 3, "Решили, код 482913"), await _said(db, 4)]
    for row, mark in ((rows[0], True), (rows[1], None), (rows[3], False)):
        await db.execute("INSERT INTO inbox_items (source_kind, source_ref, status, steps, personal)"
                         " VALUES ('event', $1, 'new', '[]', $2)", str(row), mark)
    await drain()
    run = await run_pass(10)
    assert (run.counts["personal"], run.counts["code"], run.counts["facts"]) == (2, 1, 1)
    assert await db.fetch("SELECT event_row_id FROM knowledge_events WHERE facts_rule IS NULL ORDER BY 1") == [
        (rows[0],), (rows[1],)]
    await db.execute("UPDATE inbox_items SET personal = false")
    assert (await run_pass(10)).counts["facts"] == 2


async def test_undo_returns_the_events_but_not_the_verdicts(db):
    for n in range(1, 4):
        await _said(db, n)
    await drain()
    run = await run_pass(2)
    kept = (await _waiting())[0]
    await decide(_id(kept), kept.version, True, "test")
    assert await undo_run(run.id) == (1, 2, 0)
    assert await _waiting() == [] and len((await load_wiki()).topics) == 1
    with pytest.raises(NoSuchRun):
        await undo_run(run.id)
    again = await run_pass(10)
    assert again.counts["events"] == 3 and len(await _waiting()) == 2
    assert len((await load_wiki()).topics[0].statements) == 1


@pytest.mark.parametrize("confirmed", [False, True])
async def test_a_retracted_or_edited_event_takes_its_fact_away(db, confirmed):
    gone, edited = await _said(db, 1), await _said(db, 2)
    await drain()
    await run_pass(10)
    for st in await _waiting() if confirmed else []:
        await decide(_id(st), st.version, True, "test")
    await db.execute("UPDATE events SET triage_status = 'hidden' WHERE id = $1", gone)
    await db.execute("UPDATE events SET content_text = 'Просто текст' WHERE id = $1", edited)
    await drain()
    assert await _waiting() == [], "ещё до прохода"
    await run_pass(10)
    status = await db.fetch("SELECT e.event_row_id, f.status FROM knowledge_facts f JOIN knowledge_events e"
                            " USING (event_key) WHERE f.current")
    assert {tuple(r) for r in status} == {(gone, "retracted"), (edited, "superseded")}
    assert (await load_wiki()).topics == ()


async def test_an_answer_needs_its_question(db):
    asked = await _said(db, 1, "Едем в четверг?", value=None)
    hidden = await _said(db, 2, "Скрытый вопрос?", value=None, status="hidden")
    await _said(db, 3, "Да", reply=1, value=None)
    await _said(db, 4, "Да", reply=2, value=None)
    await _said(db, 5, reply=77)
    await _said(db, 6, "Да", value=None)
    await drain()
    run = await run_pass(10)
    assert run.counts["no_question"] == 2, "исходного сообщения не видно"
    [st] = await _waiting()
    assert (st.label, st.text, st.question_id) == ("ответ", "Едем в четверг? — да", asked) and hidden
    await decide(_id(st), st.version, True, "test")
    await db.execute("UPDATE events SET content_text = 'Едем в пятницу?' WHERE id = $1", asked)
    await drain()
    assert (await load_wiki()).topics == (), "вопрос стал другим"
    await run_pass(10, from_id=10**9)
    [st] = await _waiting()
    assert st.text == "Едем в пятницу? — да"


async def test_a_slack_thread_answers_its_root(db):
    async def say(ts: str, text: str, root: str | None = None, value: str | None = None,
                  project: str = "veranda") -> int:
        row = await add_event(db, f"C1:{ts}", text, source="slack", account="team/me", project=project, metadata={
            "channel_id": "C1", "ts": ts, "thread_ts": root, "in_thread": bool(root) and root != ts})
        if value:
            signals = json.dumps({"signals": [{"type": "decision", "summary": value}]}, ensure_ascii=False)
            await db.execute("UPDATE events SET triage_metadata = $2::jsonb WHERE id = $1", row, signals)
        return row

    await db.execute("INSERT INTO slack_auth (team_id, team_name, user_id, username, token_enc, is_active)"
                     " VALUES ('T1', 'team', 'U1', 'me', 'x', TRUE)")
    asked = await say("1.1", "Едем в четверг?", "1.1")
    await say("1.2", "Да", "1.1")
    plain = await say("2.1", "Обсудим поставку", "2.1")
    await say("2.2", "Решили сменить поставщика", "2.1", VALUE)
    await say("3.2", "Да", "3.1")
    await say("4.1", "Обсудим поездку", "4.1", project="family")
    await say("4.2", "Решили сменить поставщика", "4.1", VALUE)
    await drain()
    run = await run_pass(10)
    assert run.counts["no_question"] == 1, "корня ветки нет"
    assert run.counts["personal"] == 2, "личный корень закрывает и ответ, хотя вопроса в нём нет"
    assert {(st.text, st.question_id) for st in await _waiting()} == {("Едем в четверг? — да", asked), (VALUE, plain)}


async def test_a_code_in_the_message_answered_closes_the_reply(db):
    """Вопроса в исходном сообщении нет, личной отметки тоже."""
    await _said(db, 1, "Пароль от стенда лежит у дежурного", value=None)
    await _said(db, 2, reply=1)
    await _said(db, 3, "Обсудим поставку", value=None)
    kept = await _said(db, 4, reply=3)
    await _said(db, 5, "Да", reply=3, value=None)
    await drain()
    run = await run_pass(10)
    assert (run.counts["code"], run.counts["facts"], run.counts["review"]) == (2, 1, 1)
    assert [st.event_id for st in await _waiting()] == [kept]


@pytest.mark.parametrize(("change", "outcome"), [
    ("content_text = 'Пароль от стенда лежит у дежурного'", "code"), ("triage_status = 'hidden'", "no_question")])
async def test_a_changed_message_closes_the_stored_reply(db, change, outcome):
    root = await _said(db, 1, "Обсудим поставку", value=None)
    await _said(db, 2, reply=1)
    await drain()
    await run_pass(10)
    [st] = await _waiting()
    await decide(_id(st), st.version, True, "test")
    await db.execute(f"UPDATE events SET {change} WHERE id = $1", root)
    await drain()
    assert (await load_wiki()).topics == (), "ещё до прохода"
    run = await run_pass(10, from_id=10**9)
    assert run.counts[outcome] >= 1 and run.counts["facts"] == 0
    assert (await load_wiki()).topics == () and await _waiting() == []


async def test_messages_answered_are_read_with_the_same_queries(db):
    """Число запросов не зависит от числа сообщений и от вопроса в них."""
    for n in range(1, 4):
        await _said(db, n, f"Обсудим поставку {n}", value=None)
    replies = [await _said(db, 10 + n, reply=n) for n in range(1, 4)]
    await drain()
    asked = []
    async with get_session() as s:
        views = await load_views(s, replies, lambda *_: True)
        real = s.execute

        async def counted(*args, **kwargs):
            asked.append(args[0])
            return await real(*args, **kwargs)

        s.execute = counted
        found = await load_questions(s, views, lambda *_: True)
    assert [found[row].text for row in replies] == [f"Обсудим поставку {n}" for n in range(1, 4)]
    assert len(asked) == 8, "четыре запроса из восьми — поиск явно личного у исходных вопросов"


async def _personal_card(db, row: int) -> None:
    await db.execute("INSERT INTO inbox_items (source_kind, source_ref, personal, task_id, occurred_at, created_at,"
                     " updated_at) VALUES ('event', $1, false, 'own-card', now(), now(), now())", str(row))
    async with get_session() as s:
        s.add(RoomTaskRow(room=office_room(), task_id="own-card", title="t", created_by="dot", personal=True, refs=[]))


async def test_a_question_of_a_personal_card_gives_no_fact(db):
    root = await _said(db, 1, "Меняем поставщика?", value=None)
    await _said(db, 2, "да", reply=1, value=None)
    await _personal_card(db, root)
    await drain()
    run = await run_pass(10)
    assert (run.counts["facts"], await _facts(db)) == (0, [])


async def test_a_candidate_is_not_confirmed_after_its_question_got_a_personal_card(db):
    root = await _said(db, 1, "Меняем поставщика?", value=None)
    await _said(db, 2, "да", reply=1, value=None)
    await drain()
    await run_pass(10)
    [st] = await _waiting()
    await _personal_card(db, root)
    with pytest.raises(FactMoved):
        await decide(_id(st), st.version, True, "test")


async def test_a_closed_source_waits_for_its_turn(db):
    await add_mailbox(db)
    await _said(db, 1, source="gmail", account=MAILBOX)
    await drain()
    await db.execute("UPDATE gmail_accounts SET is_active = false")
    run = await run_pass(10)
    assert (run.counts["closed"], run.next_id, await _facts(db)) == (1, 0, [])
    assert (await read_report()).coverage["gmail"].closed == 1
    await db.execute("UPDATE gmail_accounts SET is_active = true")
    await run_pass(10)
    assert [f[2] for f in await _facts(db)] == ["proposed"]


async def test_a_merged_card_is_read_again_without_a_second_fact(db):
    keep, drop = [await db.fetchval("INSERT INTO entities (type, name, attributes) VALUES ('person', $1, '{}')"
                                    " RETURNING id", name) for name in ("Анна", "Аня")]
    row = await _said(db, 1, project=None)
    await db.execute("INSERT INTO event_entities (event_id, entity_id, role, token, source_of_link, confidence, scope_ok,"
                     " created_at) VALUES ($1, $2, 'author', 'x', 'test', 1, true, now())", row, drop)
    await drain()
    run = await run_pass(10)
    await merge_entities(keep, [drop], "test")
    [st] = await _waiting()
    assert st.topic == entity_key(keep)
    await undo_run(run.id)
    await run_pass(10)
    [again] = await _waiting()
    assert (again.key, again.topic) == (st.key, st.topic)
    assert await db.fetchval("SELECT count(DISTINCT fact_id) FROM knowledge_facts") == 1
    await decide(_id(again), again.version, True, "test")


async def test_a_verdict_is_about_what_was_seen(db):
    row = await _said(db, 1)
    other = await _said(db, 2)
    await drain()
    await run_pass(10)
    by_event = {st.event_id: st for st in await _waiting()}
    st, moved = by_event[row], by_event[other]
    with pytest.raises(NoSuchFact):
        await decide("нет", 1, True, "test")
    with pytest.raises(FactMoved):
        await decide(_id(st), st.version + 1, True, "test")
    both = await asyncio.gather(decide(_id(st), 1, True, "a"), decide(_id(st), 1, False, "b"), return_exceptions=True)
    assert sum(isinstance(r, FactMoved) for r in both) == 1
    # Правка уже есть, а очередь о ней ещё не знает.
    await db.execute("UPDATE events SET content_text = 'Другое' WHERE id = $1", other)
    with pytest.raises(FactMoved):
        await decide(_id(moved), moved.version, True, "test")
    await decide(_id(moved), moved.version, False, "test")


async def test_a_mark_personal_blocks_a_project_fact(db):
    row = await _said(db, 1)
    await drain()
    await run_pass(10)
    [st] = await _waiting()
    await db.execute("INSERT INTO inbox_items (source_kind, source_ref, status, steps, personal)"
                     " VALUES ('event', $1, 'new', '[]', true)", str(row))
    assert await _waiting() == []
    with pytest.raises(FactMoved):
        await decide(_id(st), st.version, True, "test")


async def test_the_report_counts_precision_from_verdicts(db):
    for n in range(1, 5):
        await _said(db, n)
    await _said(db, 5, "Решили поднять до 500", value="Поднять до 700")
    await drain()
    assert "решений ещё нет" in format_report(await read_report())
    await run_pass(10)
    waiting = await _waiting()
    for st, confirm in zip(waiting[:3], (True, True, False), strict=True):
        await decide(_id(st), st.version, confirm, "test")
    # Правка после решения снимает факт, но решение для точности остаётся.
    await db.execute("UPDATE events SET content_text = 'Другое' WHERE id = $1", waiting[0].event_id)
    await drain()
    await run_pass(10)
    report = await read_report()
    assert (report.candidates, report.reviewed, report.verdicts["confirmed"]) == (4, 3, 2)
    assert report.precision == pytest.approx(2 / 3)
    assert report.coverage["vera_chat"].examined == 5
    text = format_report(report)
    assert "67% = 2 подтверждённых из 3 решённых" in text and VALUE not in text


async def test_facts_of_the_model_stay_even_when_the_rules_see_noise(db):
    await _said(db, 1)
    await drain()
    await run_pass(10)
    await db.execute("UPDATE knowledge_facts SET rule = NULL, run_id = NULL")
    await db.execute("UPDATE knowledge_events SET facts_rule = NULL")
    await db.execute("UPDATE events SET metadata = metadata || '{\"chat_title\": \"x\", \"bulk\": [\"list-unsubscribe\"]}',"
                     " triage_metadata = '{}', content_text = 'Скидка для всех друзей'")
    await db.execute("UPDATE knowledge_events SET revision = $1", revision_of("Скидка для всех друзей", ""))
    run = await run_pass(10)
    assert run.counts["model"] == 1 and [f[2] for f in await _facts(db)] == ["proposed"]


async def test_the_loop_does_not_repeat_the_pass(db, monkeypatch):
    await _said(db, 1)
    await drain()
    await run_pass(10)
    monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
    monkeypatch.setenv("KNOWLEDGE_FACTS", "rules")
    monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", "2020-01-01")
    assert (await run_facts(10))["facts"] == 1, "проход строку очереди не закрывал"
    assert len(await _facts(db)) == 1


async def test_the_migration_goes_back_and_forth(db):
    await _said(db, 1)
    await drain()
    await run_pass(10)
    [st] = await _waiting()
    await decide(_id(st), st.version, False, "test")
    await run_sql(db, FACTS_PASS_DOWN)
    assert await db.fetchval("SELECT count(*) FROM knowledge_facts WHERE status = 'superseded'") == 1
    await run_sql(db, FACTS_PASS)
    await run_sql(db, FACTS_PASS)
    assert not await db.fetchval("SELECT has_table_privilege('vera_ro', 'knowledge_fact_runs', 'SELECT')"
                                 " FROM pg_roles WHERE rolname = 'vera_ro'")


async def test_the_command_runs_reports_and_undoes(db, capsys):
    await _said(db, 1)
    await drain()
    main = runpy.run_path(str(SCRIPT))["main"]
    assert [await main(args.split()) for args in ("run --events 5", "report", "undo --run 1", "undo --run 1")] == [
        0, 0, 0, 1]
    out = capsys.readouterr().out
    assert "Кандидатов 1." in out and "ждут 1, подтверждено 0" in out and "снято кандидатов 1" in out
    assert VALUE not in out
    for wrong in ("run", "run --events 0", "run --events 5000"):
        with pytest.raises(SystemExit):
            await main(wrong.split())
    await run_sql(db, FACTS_PASS_DOWN)
    assert await main(["report"]) == 1
    assert "миграцию 150" in capsys.readouterr().err


async def test_a_database_error_is_named_without_its_values(db, capsys):
    await _said(db, 1)
    await drain()
    await db.execute("ALTER TABLE knowledge_facts ADD CONSTRAINT broken CHECK (value = '') NOT VALID")
    with pytest.raises(PassFailed) as failed:
        await run_pass(5)
    assert failed.value.run_id == 1 and failed.value.__cause__ is None and VALUE not in str(failed.value)
    assert await runpy.run_path(str(SCRIPT))["main"](["run", "--events", "5"]) == 1
    shown = capsys.readouterr()
    assert "запуск 2: IntegrityError 23514" in shown.err and VALUE not in shown.err + shown.out
    await db.execute("ALTER TABLE knowledge_facts DROP CONSTRAINT broken")
