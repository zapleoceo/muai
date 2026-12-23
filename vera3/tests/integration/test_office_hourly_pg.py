"""load_report на живом Postgres: window-запросы, `has_key` и парное событие блокера.

На SQLite `ev.data.has_key(...)` не исполняется, поэтому весь путь load_report проверяется
только здесь. В CI Postgres поднимается сервисом (deploy.yml).
"""
from __future__ import annotations

import os

import pytest
import pytest_asyncio
from legacy_cards import legacy_jira_cards

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import models, models_room  # noqa: F401
    from vera_shared.db.engine import close_engine, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield
    await close_engine()


async def held(task_id: str) -> int:
    from vera_shared.room import tasks

    task = await tasks.claim(room="main", task_id=task_id, agent="claude", lease_seconds=600)
    return task["fencing_token"]


def cards_by_id(report) -> dict:
    return {c.row.task_id: c for c in report.cards}


async def test_empty_database_loads_without_error(pg_db):
    from dashboard.office_hourly_service import load_report

    report = await load_report()
    assert report.cards == []
    assert sum(report.counts.values()) == 0


async def test_no_blocked_tasks_loads_and_counts_working(pg_db):
    from dashboard.office_hourly_service import load_report

    await held("P1")
    report = await load_report()
    assert cards_by_id(report)["P1"].status == "В работе"
    assert report.counts["В работе"] == 1


async def test_blocked_flip_with_paired_note_is_confirmed_with_reason(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import tasks

    token = await held("P2")
    await tasks.update(room="main", task_id="P2", agent="claude", fencing_token=token,
                       status="blocked", note="reason")
    card = cards_by_id(await load_report())["P2"]
    assert card.status == "Блокер"
    assert card.info.blocker_confidence == "подтверждён"
    assert card.info.wait_reason == "reason"


async def test_blocked_without_note_then_unrelated_progress_is_unconfirmed(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import tasks

    token = await held("P3")
    await tasks.update(room="main", task_id="P3", agent="claude", fencing_token=token,
                       status="blocked")
    await tasks.update(room="main", task_id="P3", agent="claude", fencing_token=token,
                       note="unrelated progress")
    card = cards_by_id(await load_report())["P3"]
    assert card.status == "Блокер"
    assert card.info.blocker_confidence == "не подтверждён"
    assert card.info.wait_reason is None


async def test_done_and_cancelled_are_absent_from_cards_and_counters(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks

    token = await held("P4")
    await tasks.release(room="main", task_id="P4", agent="claude", fencing_token=token,
                        status="done")
    await tasks.open_task(room="main", task_id="P5", agent="claude", title="t", paths=None)
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", "P5"))
        row.status = "cancelled"
        await s.commit()
    await held("P6")
    report = await load_report()
    assert set(cards_by_id(report)) == {"P6"}
    assert sum(report.counts.values()) == 1


async def test_card_details_artifact_executor_and_refs_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import task_progress, tasks

    await tasks.open_task(room="main", task_id="C1", agent="claude", title="t", paths=None,
                          responsible="dot", next_action="ship it",
                          refs=[{"kind": "url", "ref": "https://example.org/a"}])
    card = cards_by_id(await load_report())["C1"]
    assert card.details.executor.label == "ответственный"
    assert card.details.artifact is None
    assert card.details.next_action == "ship it"
    token = await held("C1")
    await task_progress.progress(room="main", task_id="C1", agent="claude",
                                 fencing_token=token, result="shipped slice",
                                 next_checkpoint_seconds=300)
    card = cards_by_id(await load_report())["C1"]
    assert card.details.executor.name == "claude"
    assert card.details.executor.label == "держатель аренды"
    assert card.details.artifact.text == "shipped slice"
    assert card.details.artifact.refs[0].url == "https://example.org/a"
    assert card.details.delta.new_artifacts == 1


async def test_card_details_dependency_status_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import tasks

    token = await held("D1")
    await tasks.release(room="main", task_id="D1", agent="claude", fencing_token=token,
                        status="done")
    await tasks.open_task(room="main", task_id="D2", agent="claude", title="t", paths=None,
                          depends_on=["D1", "missing"])
    card = cards_by_id(await load_report())["D2"]
    got = {d.task_id: d.status for d in card.details.dependencies}
    assert got == {"D1": "Готово", "missing": "не найдена"}


async def test_card_details_hourly_delta_pg(pg_db):
    from datetime import timedelta

    from dashboard.office_hourly_service import load_report
    from vera_shared.room import tasks

    token = await held("H1")
    await held("H2")
    await tasks.update(room="main", task_id="H1", agent="claude", fencing_token=token,
                       status="blocked", note="stuck")
    cards = cards_by_id(await load_report())
    assert "блокер" in [label for _, label in cards["H1"].details.delta.transitions]
    assert not cards["H1"].details.delta.unchanged
    assert cards["H2"].details.delta.transitions[0][1] == "взята"
    later = await load_report(now=cards["H1"].row.updated_at + timedelta(hours=2))
    assert cards_by_id(later)["H1"].details.delta.unchanged


async def test_waiting_with_expired_lease_is_not_blocker_pg(pg_db):
    from datetime import datetime, timedelta

    from dashboard.office_hourly_service import load_report
    from vera_shared.room import task_wait

    token = await held("W1")
    task = await task_wait.wait(room="main", task_id="W1", agent="claude",
                                fencing_token=token, until_seconds=600, reason="ждём решение")
    later = await load_report(now=datetime.fromisoformat(task["updated_at"]) + timedelta(hours=3))
    card = cards_by_id(later)["W1"]
    assert card.status == "Новая / в очереди"
    assert card.info.waiting is True
    assert card.info.wait_reason == "ждём решение"
    assert card.info.decision_owner is None
    assert card.info.wait_freshness == "stale"
    assert card.info.blocker_confidence is None


async def test_waiting_decision_owner_explicit_row_field_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import task_progress, task_wait

    token = await held("W2")
    await task_wait.wait(room="main", task_id="W2", agent="claude", fencing_token=token,
                         until_seconds=600, reason="нужен ответ")
    assert cards_by_id(await load_report())["W2"].info.decision_owner is None
    task = await task_wait.wait(room="main", task_id="W2", agent="claude", fencing_token=token,
                                until_seconds=600, reason="нужен ответ",
                                decision_owner=" owner ")
    assert task["waiting_decision_owner"] == "owner"
    card = cards_by_id(await load_report())["W2"]
    assert card.status == "В работе"
    assert card.info.decision_owner == "owner"
    await task_progress.progress(room="main", task_id="W2", agent="claude",
                                 fencing_token=token, result="решено",
                                 next_checkpoint_seconds=300)
    # S3: результат держателя не снимает ожидание владельца — его снимает только владелец
    kept = cards_by_id(await load_report())["W2"].info
    assert kept.waiting is True
    assert kept.decision_owner == "owner"


async def test_decision_owner_rejected_when_too_long_pg(pg_db):
    import pytest
    from vera_shared.room import task_wait

    token = await held("W4")
    with pytest.raises(ValueError, match="decision_owner"):
        await task_wait.wait(room="main", task_id="W4", agent="claude", fencing_token=token,
                             until_seconds=600, reason="r", decision_owner="x" * 65)


async def test_wait_then_progress_clears_waiting_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import task_progress, task_wait

    token = await held("X1")
    await task_wait.wait(room="main", task_id="X1", agent="claude", fencing_token=token,
                         until_seconds=600, reason="need review")
    assert cards_by_id(await load_report())["X1"].info.waiting is True
    await task_progress.progress(room="main", task_id="X1", agent="claude",
                                 fencing_token=token, result="resolved",
                                 next_checkpoint_seconds=300)
    info = cards_by_id(await load_report())["X1"].info
    assert info.waiting is False
    assert info.wait_reason is None
    assert info.wait_freshness is None


async def test_wait_then_update_clears_waiting_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import task_wait, tasks

    token = await held("X2")
    await task_wait.wait(room="main", task_id="X2", agent="claude", fencing_token=token,
                         until_seconds=600, reason="need input")
    await tasks.update(room="main", task_id="X2", agent="claude", fencing_token=token,
                       note="got it")
    info = cards_by_id(await load_report())["X2"].info
    assert info.waiting is False
    assert info.wait_reason is None


async def test_active_wait_shows_waiting_with_reason_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import task_wait

    token = await held("X3")
    await task_wait.wait(room="main", task_id="X3", agent="claude", fencing_token=token,
                         until_seconds=600, reason="ждём CI")
    card = cards_by_id(await load_report())["X3"]
    assert card.status == "В работе"
    assert card.info.waiting is True
    assert card.info.wait_reason == "ждём CI"
    assert card.info.wait_freshness == "fresh"


async def test_scope_filter_hides_and_counts_without_touching_data_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from sqlalchemy import func, select
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks

    for task_id, project in (("SIN-77", None), ("S1", "Sintegrum"), ("O1", "Orchestra"),
                             ("O2", "Orchestra"), ("V1", "Vera")):
        with legacy_jira_cards():
            await tasks.open_task(room="main", task_id=task_id, agent="claude", title="t",
                                  paths=None, project=project)
    await tasks.claim(room="main", task_id="O2", agent="claude", lease_seconds=600)
    report = await load_report()
    assert set(cards_by_id(report)) == {"O2", "V1"}
    assert (report.hidden_excluded, report.hidden_inactive) == (2, 1)
    assert sum(report.counts.values()) == 2
    async with get_session() as s:
        total = await s.scalar(select(func.count()).select_from(RoomTaskRow))
    assert total == 5


async def test_visible_card_dependency_on_hidden_task_is_masked_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from dashboard.office_hourly_view import report_body
    from vera_shared.room import tasks

    await tasks.open_task(room="main", task_id="SIN-123", agent="claude", title="t", paths=None)
    await tasks.open_task(room="main", task_id="V2", agent="claude", title="t", paths=None,
                          project="Vera", depends_on=["SIN-123"])
    report = await load_report()
    assert set(cards_by_id(report)) == {"V2"}
    deps = cards_by_id(report)["V2"].details.dependencies
    assert [(d.task_id, d.status) for d in deps] == [("", "скрыто фильтром Office")]
    assert "SIN-123" not in report_body(report)


async def test_active_only_requires_our_in_progress_lease_pg(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.room import task_progress, tasks

    for task_id in ("A1", "A2", "A3", "A4"):
        await tasks.open_task(room="main", task_id=task_id, agent="claude", title="t",
                              paths=None, project="Orchestra")
    await tasks.claim(room="main", task_id="A1", agent="claude", lease_seconds=600)
    foreign = await tasks.claim(room="main", task_id="A2", agent="alice", lease_seconds=600)
    token = await tasks.claim(room="main", task_id="A3", agent="claude", lease_seconds=600)
    await tasks.update(room="main", task_id="A3", agent="claude",
                       fencing_token=token["fencing_token"], status="blocked", note="reason")
    await tasks.open_task(room="main", task_id="S9", agent="claude", title="t", paths=None,
                          project="STEP")
    assert foreign
    await tasks.open_task(room="main", task_id="A5", agent="claude", title="t", paths=None,
                          project="Orchestra", responsible="claude")
    token5 = await tasks.claim(room="main", task_id="A5", agent="alice", lease_seconds=600)
    await task_progress.progress(room="main", task_id="A5", agent="alice",
                                 fencing_token=token5["fencing_token"], result="fresh",
                                 next_checkpoint_seconds=300)
    report = await load_report()
    assert set(cards_by_id(report)) == {"A1"}
    assert (report.hidden_excluded, report.hidden_inactive) == (1, 4)


async def test_expired_lease_holder_must_be_ours_pg(pg_db):
    from datetime import timedelta

    from dashboard.office_hourly_service import load_report
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import task_progress, tasks
    from vera_shared.timeutil import utc_naive_now

    for task_id, holder in (("E1", "alice"), ("E2", "claude")):
        await tasks.open_task(room="main", task_id=task_id, agent="claude", title="t",
                              paths=None, project="Orchestra", responsible="claude")
        claimed = await tasks.claim(room="main", task_id=task_id, agent=holder,
                                    lease_seconds=600)
        await task_progress.progress(room="main", task_id=task_id, agent=holder,
                                     fencing_token=claimed["fencing_token"], result="fresh",
                                     next_checkpoint_seconds=300)
    await tasks.open_task(room="main", task_id="E3", agent="claude", title="t", paths=None,
                          project="Orchestra", responsible="claude")
    async with get_session() as s:
        for task_id in ("E1", "E2"):
            row = await s.get(RoomTaskRow, ("main", task_id))
            row.lease_until = utc_naive_now() - timedelta(minutes=5)
        row = await s.get(RoomTaskRow, ("main", "E3"))
        row.last_progress_at = utc_naive_now()
        await s.commit()
    report = await load_report()
    assert set(cards_by_id(report)) == {"E2", "E3"}
    assert report.hidden_inactive == 1


async def test_verified_voice_read_models_wait_for_linked_executor_receipt(pg_db, monkeypatch):
    from dashboard.office_hourly_service import load_report
    from dashboard.office_hourly_view import modal_body
    from dashboard.tasks_service import load_detail, load_tabs
    from dashboard.tasks_view import task_detail
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_voice import VoiceCommandRow
    from vera_shared.room import questions, task_events, tasks
    from vera_shared.timeutil import utc_naive_now
    from vera_shared.voice_help.hold import ask_owner_once, lift_hold
    from vera_shared.voice_help.policy import (
        GUARD_VERSION,
        SOURCE_ATTESTED,
        SOURCE_CONFIRMED,
    )
    from vera_shared.voice_help.result_delivery import store_result_receipt

    monkeypatch.setenv("VOICE_HELP_ROOM", "main")
    command = "vc-test-projection"
    task_id = "help-" + command
    fake_id = "help-vc-other"
    ref = {"kind": "voice_command", "ref": command}
    guard = {"guard": "own", "guard_version": GUARD_VERSION}

    async def done(key, *, creator="vera", refs=None):
        await tasks.open_task(room="main", task_id=key, agent=creator, title="Test only",
                              refs=refs, paths=None, project="Vera")
        token = await held(key)
        await tasks.release(room="main", task_id=key, agent="claude", fencing_token=token,
                            status="done", note="Synthetic result is ready.")

    await done(task_id, refs=[ref])
    await done(fake_id, refs=[ref])  # name/command pairing is deliberately not exact
    await done("help-vc-missing", refs=[{"kind": "voice_command", "ref": "vc-missing"}])
    await done("help-vc-other-creator", creator="claude",
               refs=[{"kind": "voice_command", "ref": "vc-other-creator"}])
    now = utc_naive_now()
    async with get_session() as s:
        s.add(VoiceCommandRow(command_id=command, task_id=task_id, spoken_at=now,
                              help_state="result_pending", status="opened", confidence=0.95,
                              source={**guard, "delivery": {"owner": "executor", "state": "claimed"}}))
    report = await load_report()
    assert cards_by_id(report)[task_id].status == "В работе"
    assert cards_by_id(report)["help-vc-missing"].status == "Ревью"
    assert fake_id not in cards_by_id(report)
    assert "help-vc-other-creator" not in cards_by_id(report)
    assert not any(event.task_id == task_id for event in report.results)
    tabs = await load_tabs()
    assert task_id in {item.row.task_id for item in tabs["work"]}
    item, events, detail_questions = await load_detail("main", task_id)
    assert "Отправляем в Telegram" in modal_body(item, events, detail_questions)
    assert "Исполнитель подготовил результат" in task_detail(item, events, questions=detail_questions)
    assert item.row.status == "done"

    async with get_session() as s:
        row = await s.get(VoiceCommandRow, command)
        row.help_state = "result_unknown"
        row.source = {**guard, "delivery": {"owner": "executor", "state": "unknown"}}
    assert cards_by_id(await load_report())[task_id].status == "Ревью"
    tabs = await load_tabs()  # свежая неподтверждённая доставка — признак в работе, не владельцу
    assert task_id in {item.row.task_id for item in tabs["work"]}
    assert task_id not in {item.row.task_id for item in tabs["me"]}

    assert await store_result_receipt(command, 8, utc_naive_now())
    assert task_id not in cards_by_id(await load_report())
    closed = cards_by_id(await load_report(include_closed=True))[task_id]
    assert closed.status == "Готово" and closed.voice_delivery == "delivered"
    tabs = await load_tabs()
    assert task_id in {item.row.task_id for item in tabs["done"]}

    manual_id, forged_id, attested_id = ("help-vc-manual", "help-vc-false", "help-vc-attested")
    await tasks.open_task(room="main", task_id=manual_id, agent="vera", title="Manual",
                          refs=[{"kind": "voice_command", "ref": "vc-manual"}], paths=None)
    assert await ask_owner_once("main", manual_id)
    [question] = await questions.questions_of("main", manual_id)
    await questions.answer(room="main", task_id=manual_id, qid=question["qid"], text="да, я")
    assert await lift_hold("main", manual_id, "Test only")
    token = await held(manual_id)
    await tasks.release(room="main", task_id=manual_id, agent="claude", fencing_token=token,
                        status="done", note="Synthetic manual result")
    await done(forged_id, refs=[{"kind": "voice_command", "ref": "vc-false"},
                               {"kind": "source", "ref": SOURCE_CONFIRMED}])
    await tasks.open_task(room="main", task_id=attested_id, agent="vera", title="Attested",
                          refs=[{"kind": "voice_command", "ref": "vc-attested"},
                                {"kind": "source", "ref": SOURCE_ATTESTED}], paths=None)
    async with get_session() as s:
        attestation = await task_events.record_event(
            s, room="main", task_id=attested_id, kind="delegated_attestation", agent="dot",
            data={"allowed_reply": "test"})
        attestation_id = attestation.id
        assert attestation_id
        for vid, tid in (("vc-manual", manual_id), ("vc-false", forged_id)):
            s.add(VoiceCommandRow(command_id=vid, task_id=tid, spoken_at=utc_naive_now(),
                                  help_state="result_pending", status="opened", confidence=0.3,
                                  source={"guard": "blind", "delivery":
                                          {"owner": "executor", "state": "claimed"}}))
    claim = await tasks.claim(room="main", task_id=attested_id, agent="dot", lease_seconds=300)
    await tasks.complete_attested(room="main", task_id=attested_id, agent="dot",
                                  fencing_token=claim["fencing_token"], reply_text="test",
                                  receipt_id="synthetic-test-receipt")
    assert await store_result_receipt("vc-manual", 9, utc_naive_now())
    assert await store_result_receipt("vc-false", 10, utc_naive_now())
    report = await load_report(include_closed=True)
    assert cards_by_id(report)[manual_id].voice_delivery == "delivered"
    assert cards_by_id(report)[attested_id].status == "Готово"
    assert cards_by_id(report)[attested_id].voice_delivery is None
    assert cards_by_id(report)[forged_id].status == "Ревью"


async def test_the_text_of_a_work_question_is_not_in_the_report(pg_db):
    from dashboard.office_hourly_service import load_report
    from vera_shared.db.engine import get_session
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import questions

    for task_id in ("Q1", "Q2"):
        await questions.ask(room="main", task_id=task_id, agent="claude", fencing_token=await held(task_id), question="?")
    async with get_session() as db:
        (await db.get(RoomTaskRow, ("main", "Q2"))).paths = ["https://gitlab.itstep.org/a/b"]
    cards = cards_by_id(await load_report())
    assert cards["Q1"].question and not cards["Q2"].question
