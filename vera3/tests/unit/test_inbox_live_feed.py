"""K4: лента входящих дашборда — шаги из колонок и попыток, необязательный шаг диспетчера, ручка и тема."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from dashboard.console import live_repo, live_topics
from dashboard.console.inbox import dispatch, live_feed
from dashboard.console.inbox.live_outcome import outcome
from dashboard.console.inbox.served_model import confirmed_model
from dashboard.console.studio_team import state as studio
from test_inbox_dispatch import event
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import InboxItemRow as Row
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import attempts as inbox_attempts
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def put(*, original=True, **values) -> int:
    base = {"source_kind": "event", "source": "telegram", "account": "tg", "received_at": utc_naive_now(),
            "status": "new", "steps": [], "summary": "Привет"}
    async with get_session() as s:
        if original and values.get("source_kind", "event") == "event":
            s.add(event(int(values["source_ref"]), source=values.get("source", "telegram")))
        row = Row(**{**base, **values})
        s.add(row)
        await s.commit()
        return row.id


def states(row: dict) -> dict[str, str]:
    return {s["step"]: s["state"] for s in row["steps"]}


async def test_empty_feed_is_honest(sqlite_db):
    page = await live_feed.feed()
    assert page["items"] == []


async def test_new_item_waits_and_dispatcher_is_optional(sqlite_db):
    await put(source_ref="1")
    row = (await live_feed.feed())["items"][0]
    assert states(row) == {"received": "done", "triage": "pending", "dispatch": "skipped", "decided": "pending"}
    assert [s["optional"] for s in row["steps"]] == [False, False, True, False]


async def test_rule_decision_without_dispatcher(sqlite_db):
    await put(source_ref="2", status="decided", decision="noise", decided_at=utc_naive_now(),
              decision_ms=420, decided_by="kv:receipt")
    row = (await live_feed.feed())["items"][0]
    assert states(row) == {"received": "done", "triage": "done", "dispatch": "skipped", "decided": "done"}
    assert row["steps"][3]["ms"] == 420
    assert row["steps"][3]["detail"] == "noise"
    assert row["outcome"]["label"] == "Действий не требуется"
    assert row["outcome"]["actor"] is None


async def test_deciding_item_with_model_attempt(sqlite_db):
    item = await put(source_ref="3", status="deciding", job_state="specialist")
    await inbox_attempts.add_attempt(item, queue="agent.server-dispatcher", step=2, provider="codex",
                                     model="gpt-x", ms=2100, outcome="ok")
    row = (await live_feed.feed())["items"][0]
    assert states(row) == {"received": "done", "triage": "done", "dispatch": "done", "decided": "pending"}
    assert "gpt-x" in row["steps"][2]["detail"]
    assert row["steps"][2]["ms"] == 2100


@pytest.mark.parametrize(("served", "expected"), [
    (None, "запрошена gemini/gemini-2.5-flash/gemini, провайдер не подтвердил модель ответа"),
    ("gemini-3.5-flash-lite", "ответила gemini-3.5-flash-lite, запрошена gemini/gemini-2.5-flash/gemini"),
    ("gemini-2.5-flash", "gemini/gemini-2.5-flash/gemini, шаг 1"),
])
async def test_dispatch_step_never_shows_requested_model_as_served(sqlite_db, served, expected):
    receipt = {"dispatcher_model_served": served} if served else {}
    item = await put(source_ref="30", status="decided", decision="noise", decided_at=utc_naive_now(),
                     kv_receipt=receipt)
    await inbox_attempts.add_attempt(item, queue="agent.office", step=1, provider="gemini",
                                     model="gemini/gemini-2.5-flash", ms=900, outcome="ok")
    # Fixture setup may take over one second on a busy CI runner. A valid receipt
    # belongs to this attempt, not to the time before inserting the fixture.
    async with get_session() as session:
        row = await session.get(Row, item)
        row.decided_at = utc_naive_now()
    detail = (await live_feed.feed())["items"][0]["steps"][2]["detail"]
    assert detail.startswith(expected)


async def _step_detail(ref: str, served: str, model: str | None, *, decided_ago: int = 0) -> str:
    item = await put(source_ref=ref, status="decided", decision="noise",
                     decided_at=utc_naive_now() - timedelta(seconds=decided_ago),
                     kv_receipt={"dispatcher_model_served": served})
    await inbox_attempts.add_attempt(item, queue="agent.office", step=1, provider="p", model=model,
                                     ms=900, outcome="ok")
    async with get_session() as session:
        row = await session.get(Row, item)
        row.decided_at = utc_naive_now() - timedelta(seconds=decided_ago)
    return (await live_feed.feed())["items"][0]["steps"][2]["detail"]


async def test_known_answer_is_shown_even_when_the_request_is_unknown(sqlite_db):
    assert (await _step_detail("31", "model-x", None)).startswith("ответила model-x,")


async def test_same_short_name_of_two_vendors_is_a_mismatch(sqlite_db):
    detail = await _step_detail("32", "vendor-b/generic", "vendor-a/generic")
    assert detail.startswith("ответила vendor-b/generic, запрошена vendor-a/generic")


async def test_reread_attempt_does_not_borrow_the_old_receipts_model(sqlite_db):
    detail = await _step_detail("33", "model-old", "model-new", decided_ago=3)
    assert "model-old" not in detail and "не подтвердил" in detail


def test_served_model_needs_both_dates():
    now = utc_naive_now()
    assert confirmed_model("m", now, now) == "m"
    assert confirmed_model("m", now, None) is None and confirmed_model("m", None, now) is None


async def test_failed_attempt_on_deciding_item_stays_active(sqlite_db):
    item = await put(source_ref="4", status="deciding")
    await inbox_attempts.add_attempt(item, queue="q", step=1, provider="p", model="m", ms=3000,
                                     outcome="error", error_kind="timeout")
    row = (await live_feed.feed())["items"][0]
    assert states(row)["dispatch"] == "active"
    assert "timeout" in row["steps"][2]["detail"]


async def test_newest_first_and_title_fallback(sqlite_db):
    await put(source_ref="5", summary=None, source="gmail", account="a@b", received_at=utc_naive_now())
    await put(source_ref="6", summary="Позже")
    titles = [r["title"] for r in (await live_feed.feed())["items"]]
    assert titles == ["Позже", "private 5"]


async def test_created_task_attributes_creation_and_live_claim_separately(sqlite_db):
    at = datetime(2026, 12, 19, 8, 6)
    await put(source_ref="10", summary="Не работает импорт", task_id="vera-inbox-10", status="decided",
              received_at=at - timedelta(minutes=5), decided_at=at + timedelta(minutes=2), decision="action",
              decided_by="queue:agent.server-dispatcher@1/1")
    async with get_session() as s:
        s.add(RoomTaskRow(room="main", task_id="vera-inbox-10", created_by="office_dashboard",
                          responsible="Будущий исполнитель", created_at=at))
    [row] = (await live_feed.feed())["items"]
    assert row["title"] == "Не работает импорт"
    assert row["outcome"] == {"label": "Создана задача №10", "reason": None, "actor": "Офис",
                              "at": "2026-12-19T08:06:00Z"}
    assert row["task"] == {"id": "vera-inbox-10", "room": "main", "state": "Ещё не взяли",
                           "holder": None, "reason": None}
    async with get_session() as s:
        task = await s.get(RoomTaskRow, ("main", "vera-inbox-10"))
        task.lease_holder, task.holder_session = "dot", "Реальная сессия"
        task.lease_until = utc_naive_now() + timedelta(minutes=1)
    [claimed] = (await live_feed.feed())["items"]
    assert claimed["task"]["holder"] == "Реальная сессия"
    assert claimed["outcome"] == row["outcome"]


async def test_hidden_source_never_contributes_a_summary(sqlite_db):
    await put(source_ref="10", summary="Закрытый источник", original=False)
    await put(source_ref="11", summary="Рабочая переписка", original=False)
    await put(source_ref="12", summary="Потерянный источник", original=False)
    await put(source_ref="13", summary="Доступный источник")
    async with get_session() as s:
        s.add_all([event(10, status="hidden"), event(11, project="itstep")])
    [row] = (await live_feed.feed())["items"]
    assert row["title"] == "Доступный источник"


async def test_final_specialist_result_keeps_decision_time_and_sla_separate(sqlite_db, monkeypatch):
    await put(source_ref="20", status="decided", reaction="no_action", decision="noise",
              decided_by="kv:receipt", decided_at=datetime(2026, 12, 19, 8, 0), job_state="specialist")
    initial = "2026-12-19T08:00:00Z"
    final = "2026-12-19T08:06:00Z"
    await studio.put("inbox_receipt", "20", {"decision": "pending", "at": initial, "decision_ms": 200})
    monkeypatch.setattr(studio, "clock", lambda: final)
    receipt = await dispatch.save_decision(20, "noise", "Рассылка")
    assert (receipt["at"], receipt["decision_ms"], receipt["outcome_at"]) == (initial, 200, final)
    [row] = (await live_feed.feed())["items"]
    assert row["outcome"]["at"] == final


async def test_route_requires_login_and_returns_etag(sqlite_db):
    await put(source_ref="7")
    app = console_app()
    async with client(app, signed_in=False) as anonymous:
        assert (await anonymous.get("/console/api/inbox/feed")).status_code in (401, 403)
    async with client(app) as owner:
        first = (await owner.get("/console/api/inbox/feed")).json()
        again = (await owner.get("/console/api/inbox/feed", params={"since": first["etag"]})).json()
    assert len(first["items"]) == 1
    assert again == {"unchanged": True, "etag": first["etag"]}


async def test_topic_cursor_moves_on_step(sqlite_db):
    assert "inbox_feed" in live_topics.PROBES
    item = await put(source_ref="8")
    async with get_session() as s:
        before = await live_repo.inbox_items_version(s)
    from vera_shared.inbox import repo
    await repo.add_step(item, "triage", "done")
    async with get_session() as s:
        assert await live_repo.inbox_items_version(s) != before


async def test_topic_cursor_moves_on_attempt_only(sqlite_db):
    item = await put(source_ref="9", status="deciding")
    async with get_session() as s:
        before = await live_repo.inbox_items_version(s)
    await inbox_attempts.add_attempt(item, queue="q", step=1, provider="p", model="m", ms=10, outcome="ok")
    async with get_session() as s:
        assert await live_repo.inbox_items_version(s) != before


async def test_topic_cursor_counts_attempts_only_of_the_latest_items(sqlite_db, monkeypatch):
    """Не полный подсчёт inbox_attempts: диапазон item_id по ключу, только у свежих строк ленты."""
    monkeypatch.setattr(live_repo, "FEED_ITEMS", 2)
    old, mid, new = [await put(source_ref=str(n), status="deciding") for n in (21, 22, 23)]
    async with get_session() as s:
        before = await live_repo.inbox_items_version(s)
    await inbox_attempts.add_attempt(old, queue="q", step=1, provider="p", model="m", ms=10, outcome="ok")
    async with get_session() as s:
        assert await live_repo.inbox_items_version(s) == before, "старше ленты — экран не будит"
    for item in (mid, new):
        await inbox_attempts.add_attempt(item, queue="q", step=1, provider="p", model="m", ms=10, outcome="ok")
        async with get_session() as s:
            assert await live_repo.inbox_items_version(s) != before
            before = await live_repo.inbox_items_version(s)


@pytest.mark.parametrize(("by", "reason"), [
    ("rule:context_unavailable", "Не удалось прочитать переписку"), ("rule:model_unavailable", "Модель не ответила")])
async def test_an_outage_is_named_by_its_cause(by, reason):
    item = SimpleNamespace(source_kind="event", source_ref="1", status="decided", reaction="needs_owner", reason=None,
                           decision="memory", decided_by=by, decided_at=None, job_state="fallback")
    assert outcome(item, None, {"dispatcher_by": by})["reason"] == reason
