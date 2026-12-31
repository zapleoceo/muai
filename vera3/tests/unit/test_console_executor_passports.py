"""Паспорт исполнителя на карточке: что не записано, то неизвестно."""
from datetime import timedelta

import pytest
from dashboard.console import executor_passports
from dashboard.console.queue_view import board_view
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def _instance(ident, principal, session, label=None, **info):
    return RoomLeaseInstanceRow(instance_id=ident, principal=principal, label=label, epoch=1, secret_sha256="0" * 64,
                                client_info={"session": session, **info})


async def test_holder_and_responsible_come_from_their_own_passports(sqlite_db):
    now = utc_naive_now()

    def card(ident, responsible, **lease):
        return RoomTaskRow(room="main", task_id=ident, title=ident, created_by="owner", status="in_progress" if lease else "open",
                           responsible=responsible, **({"lease_until": now + timedelta(hours=1), "holder_epoch": 1, **lease} if lease else {}))

    async with sqlite_db() as db:
        db.add_all([_instance("li_a", "claude", "Acer_Project_Cleanup", executor_model="claude-opus-5-6", label="Порядок в Projects"),
                    _instance("li_b", "codex", "Asus_Build"),
                    _instance("li_c", "claude", "Twin", executor_model="claude-opus-5-6"),
                    _instance("li_d", "codex", "Twin", executor_model="gpt-6.1-sol")])
        await db.flush()
        db.add(OfficeExecutorRow(executor_id="li_a", principal="claude", epoch=1, runtime="Claude Code", machine="ACER-NITRO"))
        db.add_all([card("one", "asus_build", lease_holder="claude", holder_session="Acer_Project_Cleanup", holder_instance="li_a"),
                    card("two", "Twin"), card("three", "Nobody"),
                    card("four", None, lease_holder="codex", holder_session="Twin")])
        await db.commit()
    board = {item.task_id: item for item in (await board_view(now)).items}
    assert board["one"].holder.passport.model_dump() == {"name": "Claude, Acer: Порядок в Projects", "model": "Claude Opus 5.6"}
    assert board["one"].assignee.model_dump() == {"name": "Codex, Asus", "model": None}
    assert board["two"].assignee is None  # имя носят двое, угадывать нельзя
    assert board["three"].assignee is None
    assert board["four"].holder.passport.model == "GPT-6.1 Sol"


async def test_names_are_built_only_for_the_shown_logins(sqlite_db, monkeypatch):
    """Сотня прошлых входов под одной учёткой: на карточках последний вход и держатель, остальные не разбираются."""
    now, built = utc_naive_now(), []
    monkeypatch.setattr(executor_passports, "_view", lambda e, real=executor_passports._view: built.append(e.instance_id) or real(e))
    async with sqlite_db() as db:
        for n in range(100):
            db.add(_instance(f"li_{n}", "codex", None, executor_model="gpt-6.1-sol", label=f"Codex Acer: Разбор {'я' * (n % 9 + 1)}"))
        await db.flush()
        for n in range(100):
            (await db.get(RoomLeaseInstanceRow, f"li_{n}")).last_seen_at = now - timedelta(minutes=n)
        db.add_all([RoomTaskRow(room="main", task_id=f"t{n}", title="t", created_by="owner", responsible="codex",
                                **({"status": "in_progress", "lease_holder": "codex", "holder_instance": "li_7", "holder_epoch": 1,
                                    "lease_until": now + timedelta(hours=1)} if n < 3 else {"status": "open"})) for n in range(6)])
        await db.commit()
    items = (await board_view(now)).items
    assert {item.holder.passport.name for item in items if item.holder} == {"Codex, Acer: Разбор яяяяяяяя"}
    assert {item.assignee.name for item in items} == {"Codex, Acer: Разбор я"}
    assert sorted(built) == ["li_0", "li_7"]


async def test_server_agent_shows_the_model_of_its_run(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add(_instance("li_s", "broker-claude", None))
        await db.flush()
        db.add(OfficeExecutorRow(executor_id="li_s", principal="broker-claude", epoch=1, runtime="aibroker-claude", machine="server",
                                 model={"declared": "claude-opus-5-6"}, hardware={"name": "Hetzner"}))
        db.add_all([RoomTaskRow(room="main", task_id=ident, title=ident, created_by="owner", status="in_progress", lease_holder="broker-claude",
                                holder_instance="li_s", holder_epoch=1, fencing_token=2, lease_until=now + timedelta(hours=1))
                    for ident in ("run", "idle")])
        db.add_all([RoomTaskEventRow(room="main", task_id=ident, kind="progress", agent="broker-claude", fencing_token=fence, at=now,
                                     data={"broker_run": {"state": "started", "model": {"launched": model}}})
                    for ident, fence, model in (("run", 2, "claude-sonnet-5"), ("idle", 1, "claude-haiku-5"))])
        await db.commit()
    board = {item.task_id: item.holder.passport.model_dump() for item in (await board_view(now)).items}
    assert board["run"] == {"name": "Claude, сервер", "model": "Claude Sonnet 5"}
    assert board["idle"]["model"] == "Claude Opus 5.6"  # прогон прошлой аренды не считается


async def test_a_released_card_names_who_goes_on_not_the_earlier_label(sqlite_db):
    """Выдали broker-codex, делал broker-claude и отпустил на проверку: на карточке он, поле не меняется."""
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add(_instance("li_s", "broker-claude", None))
        await db.flush()
        db.add_all([RoomTaskRow(room="main", task_id=ident, title=ident, created_by="owner", status=status,
                                responsible="broker-codex", holder_instance=instance, holder_epoch=1 if instance else None)
                    for ident, status, instance in (("sent", "blocked", "li_s"), ("new", "open", None))])
        await db.commit()
    board = {item.task_id: item for item in (await board_view(now)).items}
    assert board["sent"].responsible == "broker-claude" and board["sent"].assignee.name == "Claude, сервер"
    assert board["new"].responsible == "broker-codex"  # ещё никто не брал: назначение видно
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "sent"))).responsible == "broker-codex"


async def test_a_release_request_renames_only_the_card_it_is_still_about(sqlite_db):
    """Просьба о выпуске меняет только показ: не у готовой, не у открытой и не после нового взятия."""
    now = utc_naive_now()
    asked, later = now - timedelta(hours=1), now - timedelta(minutes=1)
    cards = {"legit": "blocked", "stale": "blocked", "open": "open", "done": "done"}
    async with sqlite_db() as db:
        db.add_all([RoomTaskRow(room="main", task_id=ident, title=ident, created_by="owner", status=status,
                                responsible="broker-codex",
                                holder_session="broker-claude" if status == "blocked" else None)
                    for ident, status in cards.items()])
        db.add_all([RoomMessageRow(room="main", message_id=f"office-release:{n}", from_agent="broker-claude",
                                   to_agent="claude-duet", task_id=ident, status="request", body="x", created_at=asked)
                    for n, ident in enumerate(cards)])
        db.add(RoomTaskEventRow(room="main", task_id="stale", kind="claimed", agent="broker-claude", at=later))
        await db.commit()
    board = {"done": "broker-codex"} | {item.task_id: item.responsible for item in (await board_view(now)).items}
    assert board == {"legit": "claude-duet", "stale": "broker-claude", "open": "broker-codex", "done": "broker-codex"}
    async with sqlite_db() as db:
        assert {(await db.get(RoomTaskRow, ("main", ident))).responsible for ident in cards} == {"broker-codex"}
