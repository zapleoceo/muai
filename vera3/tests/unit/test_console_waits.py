"""Поле waits_for доски: кого ждёт карточка, что главнее и чего ответ не раскрывает."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard.console.areas import WORK_PROJECTS_ENV
from dashboard.console.pult_dispatch import console_api
from dashboard.console.queue_changes import queue_changes
from dashboard.console.queue_view import board_view
from dashboard.console.wait_numbers import hide_numbers
from question_kit import for_the_owner
from sqlalchemy import event
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.pult_bridge import ACTOR, SEAT
from vera_shared.room import privacy
from vera_shared.room.owner_actions import pause_by_owner, resume_by_owner
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.room.task_attention import tasks_with_attention
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SECRET = "".join(["xo", "xb-", "1234567890-", "abcdefghijklmnop"])


def _card(key: str, now, **fields) -> RoomTaskRow:
    """Карточка в работе у claude/s-1, если поля не говорят иного."""
    return RoomTaskRow(**{
        "room": "main", "task_id": key, "title": f"Карточка {key}", "created_by": "codex",
        "status": "in_progress", "lease_holder": "claude", "holder_session": "s-1",
        "lease_until": now + timedelta(minutes=15), "last_progress_at": now - timedelta(minutes=5),
        "updated_at": now - timedelta(minutes=5), **fields})


def _event(key: str, kind: str, at, **fields) -> RoomTaskEventRow:
    return RoomTaskEventRow(room="main", task_id=key, kind=kind, at=at,
                            **{"agent": "claude", "session": "s-1", **fields})


def _message(ident: str, at, **fields) -> RoomMessageRow:
    return RoomMessageRow(**{"room": "main", "message_id": ident, "from_agent": "claude", "from_session": "s-1",
                             "to_agent": "codex", "task_id": "T", "status": "question", "body": "Какой порт?",
                             "created_at": at, **fields})


async def _seed(db_factory, *rows) -> None:
    async with db_factory() as db:
        for row in rows:
            db.add(row)
            await db.flush()  # порядок id сообщений совпадает с порядком строк


async def _board(now) -> dict:
    return {item.task_id: item for item in (await board_view(now)).items}


def _wait(item) -> dict | None:
    return item.waits_for.model_dump(exclude_none=True) if item.waits_for else None


async def test_delta_refreshes_a_card_when_only_its_dependency_finishes(sqlite_db):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("dep", now, status="done"), _card("parent", now, depends_on=["dep"]),
                _card("unrelated", now, depends_on=["dep-other"]), _event("dep", "released", now))
    delta = await queue_changes(0, now, active_only=True)
    assert [(item.task_id, item.waits_for) for item in delta.items] == [("parent", None)]


async def test_working_card_waits_for_nobody_and_tells_since_when(sqlite_db):
    now = utc_naive_now()
    taken = now - timedelta(minutes=40)
    await _seed(sqlite_db, _card("T", now), _event("T", "claimed", now - timedelta(days=1)),
                _event("T", "claimed", taken), _card("done", now, status="done"),
                _card("lost", now, lease_until=now - timedelta(minutes=1)), _event("lost", "claimed", taken))
    board = await _board(now)
    assert board["T"].waits_for is None
    assert board["T"].held_since == taken
    # Аренда кончилась: нынешнего держателя нет, время прежнего взятия не показываем.
    assert board["lost"].holder is None and board["lost"].held_since is None


async def test_owner_question(sqlite_db):
    now = utc_naive_now()
    asked = now - timedelta(minutes=48)
    await _seed(sqlite_db, _card("T", now), RoomTaskQuestionRow(
        room="main", task_id="T", asked_by="claude", question="Какой домен?", asked_at=asked))
    await for_the_owner()
    item = (await _board(now))["T"]
    assert item.asks_owner and _wait(item) == {"kind": "owner", "since": asked}


@pytest.mark.parametrize("name", ["owner", "Dima"])
async def test_declared_wait_for_the_owner_counts_from_its_event(sqlite_db, name):
    now = utc_naive_now()
    since = now - timedelta(minutes=30)
    await _seed(sqlite_db, _card("T", now, waiting_decision_owner=name, waiting_reason="выбор",
                                 waiting_until=now + timedelta(hours=1)), _event("T", "waiting", since))
    assert _wait((await _board(now))["T"]) == {"kind": "owner", "since": since}


async def test_recovery_and_owner_pause_wait_for_the_owner_and_snooze_waits_for_time(sqlite_db):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("hold", now, recovery_hold=True), _card("pause", now), _card("snooze", now))
    await pause_by_owner(room="main", task_id="pause", reason="подождать")
    await snooze_by_owner(room="main", task_id="snooze", reason="позже")
    board = await _board(utc_naive_now())
    assert board["hold"].waits_for.kind == "owner"
    assert _wait(board["pause"]) == {"kind": "owner"}
    assert _wait(board["snooze"]) == {"kind": "time"}
    assert board["pause"].attention_reason == "подождать"
    assert board["snooze"].attention_reason == "позже"


async def test_pause_reason_current_and_holder_wait_reason_preferred(sqlite_db):
    now = utc_naive_now()
    await _seed(
        sqlite_db, _card("holder", now, waiting_reason="Не начинать до согласованной даты.",
                         waiting_until=now + timedelta(hours=4)),
        _event("holder", "paused", now, data={"by": "holder"}, text="Неактуальная подпись"),
        _card("event-only", now, waiting_reason="  "),
        _event("event-only", "paused", now - timedelta(minutes=2), text="Прежняя пауза"),
        _event("event-only", "resumed", now - timedelta(minutes=1)),
        _event("event-only", "paused", now, text="Текущая пауза"),
        _card("resumed", now),
        _event("resumed", "paused", now - timedelta(minutes=1), text="Прежняя пауза"),
        _event("resumed", "resumed", now),
        _card("owner", now),
    )
    await pause_by_owner(room="main", task_id="owner", reason="Старая пауза")
    await resume_by_owner(room="main", task_id="owner", reason="Продолжить")
    await pause_by_owner(room="main", task_id="owner", reason="Новая пауза")
    board = await _board(utc_naive_now())
    assert board["holder"].attention_reason == "Не начинать до согласованной даты."
    assert board["event-only"].attention_reason == "Текущая пауза"
    assert board["resumed"].attention_reason is None
    assert board["owner"].attention_reason == "Новая пауза"
    for name in ("holder", "event-only"):
        assert board[name].board_stage == "paused" and board[name].owner_signal is None
        assert board[name].waiting_until is None and board[name].state == "paused"
    assert board["owner"].owner_signal == "deferred"


async def test_handoff_names_the_receiver_until_the_lease_ends(sqlite_db):
    now = utc_naive_now()
    offered = now - timedelta(minutes=12)
    await _seed(
        sqlite_db, _card("T", now, pending_handoff_to="dot"),
        _event("T", "handoff_offer", offered, data={"action": "offer", "to": "dot"}),
        _event("T", "handoff_offer", now, data={"action": "cancel", "to": "codex"}),
        _card("late", now, pending_handoff_to="dot", lease_until=now - timedelta(minutes=1)))
    board = await _board(now)
    assert _wait(board["T"]) == {"kind": "agent", "agent": "dot", "since": offered}
    assert board["late"].waits_for is None


async def test_question_to_an_agent_lasts_until_the_answer(sqlite_db):
    now = utc_naive_now()
    asked = now - timedelta(minutes=3)
    await _seed(sqlite_db, _card("T", now), _message("q", asked),
                _message("seen", now, from_agent="codex", from_session=None, to_agent="claude", status="ack",
                         in_reply_to="q"))
    assert _wait((await _board(now))["T"]) == {"kind": "agent", "agent": "codex", "since": asked}
    await _seed(sqlite_db, _message("a", now, from_agent="codex", from_session=None, to_agent="claude",
                                    status="info", task_id=None, in_reply_to="q"))
    assert (await _board(now))["T"].waits_for is None


@pytest.mark.parametrize("change", [
    {"created_at_ago": 10},                        # после вопроса держатель сделал шаг
    {"from_agent": "dot"},                         # спросил не держатель
    {"from_session": "s-2"},                       # спросила другая сессия
    {"to_agent": "claude"},                        # вопрос самому себе
    {"to_agent": None},                            # вопрос всей комнате
    {"status": "info"},                            # не вопрос
])
async def test_messages_that_are_not_an_open_question(sqlite_db, change):
    now = utc_naive_now()
    fields = dict(change)
    ago = fields.pop("created_at_ago", 3)
    await _seed(sqlite_db, _card("T", now), _message("q", now - timedelta(minutes=ago), **fields))
    assert (await _board(now))["T"].waits_for is None


async def test_time_and_card(sqlite_db):
    now = utc_naive_now()
    since = now - timedelta(minutes=20)
    await _seed(sqlite_db, _card("time", now, waiting_until=now + timedelta(hours=1)),
                _event("time", "waiting", since),
                _card("passed", now, waiting_until=now - timedelta(minutes=1)),
                _card("T", now, depends_on=["closed", "dep"]),
                _card("dep", now, lease_holder="codex", holder_session="s-9"), _card("closed", now, status="done"),
                _card("after-closed", now, depends_on=["closed", "missing"]),
                _card("self", now, depends_on=["self"]))
    board = await _board(now)
    assert _wait(board["time"]) == {"kind": "time", "since": since}
    assert _wait(board["T"]) == {"kind": "task"}  # the dependency has no public number
    for key in ("passed", "after-closed", "self", "dep"):
        assert board[key].waits_for is None, key


async def test_precedence_owner_agent_time_card(sqlite_db):
    now = utc_naive_now()
    until = now + timedelta(hours=1)
    every = {"depends_on": ["dep"], "waiting_until": until, "pending_handoff_to": "dot"}
    await _seed(sqlite_db, _card("dep", now), _card("owner", now, **every), _card("agent", now, **every),
                _card("time", now, **{**every, "pending_handoff_to": None}),
                RoomTaskQuestionRow(room="main", task_id="owner", asked_by="claude", question="Да?",
                                    asked_at=now))
    await for_the_owner()
    board = await _board(now)
    assert [board[key].waits_for.kind for key in ("owner", "agent", "time")] == ["owner", "agent", "time"]


async def test_card_of_another_area_is_not_named(sqlite_db, monkeypatch):
    monkeypatch.setenv(WORK_PROJECTS_ENV, "ClientWork")
    now = utc_naive_now()
    await _seed(sqlite_db, _card("hidden", now, project="ClientWork", lease_holder="codex", holder_session="s-9"),
                _card("open", now), _card("T", now, depends_on=["hidden"]),
                _card("both", now, depends_on=["hidden", "open"]),
                _card("same", now, project="ClientWork", depends_on=["hidden"]),
                _event("hidden", "created", now), _event("open", "created", now))
    board = await _board(now)
    assert _wait(board["T"]) == {"kind": "task"}
    assert board["both"].waits_for.task_id == "open"
    assert board["same"].waits_for.task_id == "hidden"


@pytest.mark.parametrize("actor,session,named", [
    (None, None, True), ("claude-duet", None, True), ("codex", "DOT", True), ("codex", "s-1", False), ("claude", None, False)])
async def test_number_of_the_awaited_card_follows_its_visibility(sqlite_db, actor, session, named):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("marked", now, personal=True, title="Личная проверка"),
                _card("open", now, status="blocked", title="Проверка результата"),
                _card("T", now, depends_on=["marked"]), _card("both", now, depends_on=["marked", "open"]),
                _event("marked", "created", now, id=31), _event("open", "created", now, id=32),
                _event("open", "progress", now, id=33))
    caller, seat = ACTOR.set(actor), SEAT.set({"session": session} if session else None)
    try:
        board = await _board(now)
    finally:
        ACTOR.reset(caller)
        SEAT.reset(seat)
    assert board["T"].waits_for.task_id == ("marked" if named else None)
    assert named or _wait(board["T"]) == {"kind": "task"}
    dependency = board["both"].waits_for
    assert (dependency.task_id, dependency.task_room, dependency.task_number,
            dependency.task_title, dependency.task_status) == (
        ("marked", "main", 31, "Личная проверка", "in_progress") if named else
        ("open", "main", 32, "Проверка результата", "blocked"))
    with privacy.reading_as(False):
        assert _wait((await _board(now))["T"]) == {"kind": "task"}


@pytest.mark.parametrize("actor,session,named", [
    ("claude-duet", None, True), ("codex", "DOT", True), ("codex", "s-1", False), ("claude", None, False)])
async def test_written_reason_follows_the_visibility_of_the_card(sqlite_db, actor, session, named):
    now = utc_naive_now()
    reason = "depends_on=marked\nЖдёт: marked, затем marked-2 и open."
    wait = {"waiting_until": now + timedelta(hours=1), "depends_on": ["marked"], "waiting_reason": reason}
    await _seed(sqlite_db, _card("marked", now, personal=True), _card("open", now), _card("marked-2", now),
                _card("T", now, lease_holder=None, lease_until=None, **wait),
                _event("T", "waiting", now, text=reason, data={"reason": reason}))

    async def read(operation: str, **path) -> str:
        call = {"kind": "call", "operation": operation, "path": path, "query": {}, "body": None, "offset": 0}
        if operation == "GET queue/changes":
            call["query"] = {"since": 0}
        data = (await console_api().run(actor, {**call, "seat": {"session": session} if session else None}))["data"]
        found = data if path else next(item for item in data["items"] if item["task_id"] == "T")
        return json.dumps(found, ensure_ascii=False)

    shown = [await read("GET queue/board"), await read("GET queue"), await read("GET queue/changes"),
             await read("GET tasks/{room}/{task_id}", room="main", task_id="T")]
    for text in shown:
        assert "затем marked-2 и open" in text
        assert ("Ждёт: marked," in text) == named == ("depends_on=marked" in text)
        assert named or "Ждёт: другая карточка," in text
    assert (await _board(now))["T"].attention_reason == reason  # владелец


@pytest.mark.parametrize("kind", ["blocked", "progress", "done"])
async def test_every_journal_entry_follows_the_visibility_of_the_card(sqlite_db, kind):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("marked", now, personal=True),
                _card("T", now, last_progress_text="Нужна marked", note="Нужна marked"),
                _event("T", kind, now, text="Нужна marked", data={"note": "после marked"}))
    call = {"kind": "call", "operation": "GET tasks/{room}/{task_id}", "path": {"room": "main", "task_id": "T"},
            "query": {}, "body": None, "offset": 0}
    card = (await console_api().run("claude", call))["data"]
    [entry] = card["events"]
    assert card["item"]["progress_text"] == card["note"] == "Нужна другая карточка"
    assert (entry["text"], entry["data"]["note"]) == ("Нужна другая карточка", "после другая карточка")
    [entry] = (await console_api().run("claude-duet", call))["data"]["events"]
    assert entry["text"] == "Нужна marked"


async def test_number_is_found_next_to_any_sign_and_longer_numbers_stay_whole(sqlite_db):
    now = utc_naive_now()
    longer = ["marked-2", "marked.2", "marked:2", "marked_2", "marked2", "un-marked"]
    await _seed(sqlite_db, _card("marked", now, personal=True), _card("own.er", now, personal=True),
                *(_card(key, now) for key in longer))
    signs = [f"{left}{{}}{right}" for left, right in (
        ("#", ""), ("/", "/"), ("", ":"), ("—", "—"), ("…", "…"), ("(", ")"), ("", "."), ("«", "»"), ("*", "|"))]
    text = " ".join([*(sign.format("marked") for sign in signs), "own.er", *longer])
    token = ACTOR.set("claude")
    try:
        found = await hide_numbers({"attention_reason": text, "title": text})
    finally:
        ACTOR.reset(token)
    hidden = " ".join([*(sign.format("другая карточка") for sign in signs), "другая карточка", *longer])
    assert found == {"attention_reason": hidden, "title": text}


async def test_secret_like_names_are_dropped(sqlite_db):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("handoff", now, pending_handoff_to=SECRET),
                _card("dep", now, holder_session=SECRET), _card("T", now, depends_on=["dep"]),
                _card(SECRET, now), _card("masked", now, depends_on=[SECRET]),
                _event("dep", "created", now, id=25), _event(SECRET, "created", now, id=26))
    board = await _board(now)
    assert _wait(board["handoff"]) == {"kind": "agent"}
    assert _wait(board["T"]) == {"kind": "task", "task_id": "dep", "agent": "claude", "task_room": "main",
                                 "task_number": 25, "task_title": "Карточка dep", "task_status": "in_progress"}
    assert _wait(board["masked"]) == {"kind": "task"}


@pytest.mark.parametrize("kinds,place", [
    (["qa_required"], None), (["qa_required", "qa_submitted"], "check"), (["qa_submitted", "qa_running"], "check"),
    (["qa_running", "qa_fallback"], "check"), (["qa_running", "qa_rejected"], None),
    (["qa_running", "qa_passed"], "passed"), (["qa_passed", "qa_submitted"], "check"),
])
async def test_review_place_is_the_last_word_of_the_reviewer(sqlite_db, kinds, place):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("T", now, fencing_token=7), _card("old", now, fencing_token=8), _card("none", now),
                *(_event(key, kind, now - timedelta(minutes=9 - n), fencing_token=7)
                  for key in ("T", "old") for n, kind in enumerate(kinds)))
    board = await _board(now)
    # Заключение относится к коду: новый номер аренды его не отменяет.
    assert (board["T"].review, board["old"].review, board["none"].review) == (place, place, None)
    assert "review" not in board["none"].model_dump()
    changed = next(i for i in (await queue_changes(0, now, active_only=True)).items if i.task_id == "T")
    assert changed.review == place
    stage = {"check": "check", "passed": "release", None: "work"}[place]
    assert board["T"].board_stage == changed.board_stage == stage


async def test_board_delta_and_room_distinguish_wait_review_release_and_pause(sqlite_db):
    now = utc_naive_now()
    before = now - timedelta(minutes=3)
    reviewed = {"repo": "muai", "pr": 51, "sha": "a" * 40, "project": "muai"}
    await _seed(sqlite_db,
                _card("event", now, waiting_until=now + timedelta(hours=2)), _event("event", "waiting", before),
                _card("owner", now, waiting_decision_owner="owner", waiting_reason="Нужен выбор",
                      waiting_until=now + timedelta(hours=2)), _event("owner", "waiting", before),
                _card("helper", now), RoomTaskQuestionRow(room="main", task_id="helper", asked_by="claude",
                                                          question="Какой домен?", asked_at=before),
                _event("helper", "question", before),
                _card("review", now), _event("review", "qa_fallback", before,
                                            data={"manual": True, "recipient": "reviewer"}),
                _card("expired", now), _event("expired", "qa_fallback", now - timedelta(minutes=21),
                                             data={"manual": True, "recipient": "former-reviewer"}),
                _card("queued", now), _event("queued", "qa_submitted", before),
                _card("engine", now), _event("engine", "qa_running", before, data={"run": "review-run"}),
                _card("release", now), _event("release", "qa_passed", before),
                _card("pack", now, project="muai", lease_holder=None, waiting_until=now + timedelta(hours=1),
                      waiting_reason="Выпуск PR https://github.com/zapleoceo/muai/pull/52"), _event("pack", "waiting", before),
                Snapshot(repo="muai", number=52, checked=now, attempted=now, facts={"ci": "success", "review": "pass"}),
                _card("moved", now, project="muai"), _event("moved", "qa_passed", before, data=reviewed),
                Snapshot(repo="muai", number=51, checked=now, attempted=now, facts={"sha": "b" * 40}),
                _card("pause", now), _event("pause", "qa_passed", before))
    await pause_by_owner(room="main", task_id="pause", reason="подождать")
    expected = {"event": "waiting", "owner": "me", "helper": "waiting",
                "review": "check", "expired": "check", "queued": "check", "engine": "check",
                "release": "release", "pack": "release", "moved": "check", "pause": "paused"}
    board = await _board(now)
    assert {key: item.board_stage for key, item in board.items()} == expected
    actions = {key: item.board_action.model_dump() for key, item in board.items()}
    assert actions["owner"]["actor"] == "owner" and board["owner"].asks_owner
    assert actions["helper"]["actor"] == board["helper"].question_with
    assert actions["helper"]["role"] == "Ответ" and not board["helper"].asks_owner
    assert actions["review"]["actor"] == "reviewer" and actions["review"]["availability"] == "reserved"
    assert actions["expired"]["actor"] is None and actions["expired"]["availability"] == "unknown"
    assert actions["queued"]["actor"] is None and actions["queued"]["availability"] == "unknown"
    assert actions["engine"]["actor"] == "Движок департаментов" and actions["engine"]["availability"] == "reserved"
    assert actions["release"]["role"] == "Координатор выпуска" and actions["release"]["actor"] is None
    assert actions["moved"]["condition"] == "Повторно проверить изменившийся SHA"
    assert actions["pause"]["actor"] == "owner"
    delta = await queue_changes(0, now, active_only=True)
    assert {item.task_id: item.board_stage for item in delta.items} == expected
    assert {item.task_id: item.board_action.model_dump() for item in delta.items} == actions
    async with sqlite_db() as db:
        rows = [await db.get(RoomTaskRow, ("main", key)) for key in expected]
        shown = await tasks_with_attention(db, rows, now)
    assert {card["task_id"]: card["attention"]["board_stage"] for card in shown} == expected
    assert {card["task_id"]: card["attention"]["board_action"] for card in shown} == actions


async def test_assignment_reason_belongs_to_the_current_pm_assignment(sqlite_db):
    now = utc_naive_now()
    for key, who, personal in (("matching", "Acer", False), ("reassigned", "Asus", False),
                               ("personal", "Acer", True)):
        await _seed(sqlite_db, _card(key, now, project="muai", responsible=who, personal=personal,
                                    refs=[{"kind": "source", "ref": "office_pm:" + key, "excerpt": ""}]),
                    _event(key, "metadata_updated", now),
                    ConsoleStudioItemRow(kind="office_pm", id=key, body={"project": "muai", "responsible": "Acer",
                                         "executor_reason": "Подходит модель и доступ к проекту"}))
    expected = {"matching": "Подходит модель и доступ к проекту", "reassigned": None, "personal": None}
    assert {key: item.assignment_reason for key, item in (await _board(now)).items()} == expected
    delta = await queue_changes(0, now, active_only=True)
    assert {item.task_id: item.assignment_reason for item in delta.items} == expected


async def test_delta_agrees_with_the_board(sqlite_db):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("T", now, pending_handoff_to="dot"), _event("T", "claimed", now),
                _event("T", "handoff_offer", now, data={"action": "offer", "to": "dot"}))
    changed = next(i for i in (await queue_changes(0, now, active_only=True)).items if i.task_id == "T")
    same = (await _board(now))["T"]
    assert changed.waits_for == same.waits_for and changed.waits_for.agent == "dot"
    assert changed.held_since == same.held_since == now


async def test_board_query_count_does_not_grow_with_cards(sqlite_db):
    now = utc_naive_now()

    def kinds(n: int) -> list:
        """По карточке на каждый путь: вопрос агенту, передача, срок, зависимость."""
        return [_card(f"q{n}", now), _message(f"m{n}", now, task_id=f"q{n}"),
                _card(f"h{n}", now, pending_handoff_to="dot"),
                _card(f"t{n}", now, waiting_until=now + timedelta(hours=1)),
                _card(f"d{n}", now, depends_on=[f"q{n}"])]

    async def count() -> int:
        calls: list[str] = []

        def capture(connection, cursor, statement, parameters, context, many):
            calls.append(statement)

        async with sqlite_db() as db:
            engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", capture)
        try:
            async with client(console_app()) as api:
                reply = await api.get("/console/api/queue/board")
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert reply.status_code == 200
        found = {i["task_id"]: i["waits_for"] for i in reply.json()["items"]}
        assert [found[key]["kind"] for key in ("q0", "h0", "t0", "d0")] == ["agent", "agent", "time", "task"]
        return len(calls)

    await _seed(sqlite_db, *kinds(0))
    await count()  # первый запрос может заполнять кэши процесса
    small = await count()
    await _seed(sqlite_db, *(row for n in range(1, 12) for row in kinds(n)))
    assert await count() == small


async def test_wait_for_a_named_card_shows_the_card_and_the_deadline(sqlite_db):
    now = utc_naive_now()
    until, since = now + timedelta(days=1), now - timedelta(minutes=30)
    wait = {"waiting_until": until, "depends_on": ["dep-1"]}
    await _seed(sqlite_db, _card("dep-1", now, lease_holder=None, lease_until=None),
                _card("T", now, waiting_reason="depends_on=dep-1", **wait), _event("T", "waiting", since),
                _card("other", now, waiting_reason="жду окно, не dep-1", **wait), _event("dep-1", "created", now, id=41))
    board = await _board(now)
    assert _wait(board["T"]) == {"kind": "task", "task_id": "dep-1", "since": since, "task_room": "main",
                                 "task_number": 41, "task_title": "Карточка dep-1", "task_status": "in_progress"}
    assert board["T"].waiting_until == until and _wait(board["other"]) == {"kind": "time"}

async def test_external_condition_is_not_an_agent_question(sqlite_db):
    now = utc_naive_now()
    await _seed(sqlite_db, _card("T", now, waiting_decision_owner="dot",
                               waiting_reason="Ждёт обычный кадр",
                               waiting_until=now + timedelta(hours=1)))
    board = await _board(now)
    assert board["T"].waits_for.kind == "external"
    assert board["T"].waits_for.agent == "dot"
